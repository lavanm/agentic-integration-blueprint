"""Autonomous agents, each an independent A2A 1.0 service.

* **Finance agent**: ``credit-approval`` skill, backed by the CRM system (MCP).
* **Fulfillment agent**: ``reserve`` and ``release`` skills, backed by Inventory (MCP).
* **Order orchestrator**: ``process-order`` skill. Plans the integration (rules or LLM,
  always policy-checked), then runs it as a saga across the other agents and the ERP.

Agents exchange structured ``DataPart`` messages: ``{"skill": ..., "input": {...}}``.
Results come back as a data artifact. The A2A task state carries the outcome:
``completed`` (done), ``rejected`` (a business decision such as credit denied, never
retried), or ``failed`` (technical; the artifact says whether a retry may help).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx
from a2a.helpers import get_data_parts, new_data_part, new_task_from_user_message, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill, TaskState
from a2a.utils.constants import TransportProtocol
from gateway_guardrails import GuardrailMiddleware, Policy, RateLimiter
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .clients import A2APeer, McpToolClient
from .config import Settings
from .identity import TokenIssuer
from .models import Order
from .planner import LlmPlanner, Planner, RulePlanner
from .saga import DeadLetterSink, JournalEntry, Saga, SagaContext, SagaStatus, Step, StepError

logger = logging.getLogger("agentic_blueprint.agents")

TECHNICAL_CODES = {"unavailable", "rate_limited", "upstream_error", "unauthorized", "forbidden", "bad_request", "unexpected"}


@dataclass(frozen=True)
class SkillResult:
    data: dict[str, Any]
    status: str = "completed"
    """``completed``, ``rejected`` (business decision), or ``failed`` (technical)."""


SkillHandler = Callable[[dict[str, Any], "SkillCall"], Awaitable[SkillResult]]


@dataclass
class SkillCall:
    context_id: str
    updater: TaskUpdater


class SkillExecutor(AgentExecutor):
    """Dispatches ``{"skill": ..., "input": ...}`` messages to handlers."""

    def __init__(self, name: str, handlers: dict[str, SkillHandler]) -> None:
        self.name = name
        self.handlers = handlers

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        if context.message is None:  # pragma: no cover - the SDK always sets it for SendMessage
            return
        task = context.current_task or new_task_from_user_message(context.message)
        if context.current_task is None:
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        request = next((d for d in get_data_parts(context.message.parts) if isinstance(d, dict) and "skill" in d), None)
        handler = self.handlers.get(str(request.get("skill"))) if request else None
        if request is None or handler is None:
            await self._finish(updater, {"error": "unknown skill", "code": "bad_request", "retryable": False}, TaskState.TASK_STATE_FAILED)
            return
        await updater.start_work()
        try:
            result = await handler(dict(request.get("input") or {}), SkillCall(task.context_id, updater))
        except StepError as exc:
            await self._finish(updater, {"error": str(exc), "code": exc.code, "retryable": exc.retryable}, TaskState.TASK_STATE_FAILED)
            return
        except (ValidationError, ValueError, KeyError) as exc:
            await self._finish(
                updater, {"error": f"invalid input: {exc}", "code": "bad_request", "retryable": False}, TaskState.TASK_STATE_FAILED
            )
            return
        except Exception:
            logger.exception("skill %s failed", request.get("skill"))
            await self._finish(updater, {"error": "internal error", "code": "unexpected", "retryable": False}, TaskState.TASK_STATE_FAILED)
            return
        state = {
            "completed": TaskState.TASK_STATE_COMPLETED,
            "rejected": TaskState.TASK_STATE_REJECTED,
        }.get(result.status, TaskState.TASK_STATE_FAILED)
        await self._finish(updater, result.data, state)

    async def _finish(self, updater: TaskUpdater, data: dict[str, Any], state: int) -> None:
        await updater.add_artifact([new_data_part(json.loads(json.dumps(data, default=str)))], name="result")
        if state == TaskState.TASK_STATE_COMPLETED:
            await updater.complete()
        elif state == TaskState.TASK_STATE_REJECTED:
            await updater.reject()
        else:
            await updater.failed()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        if context.current_task is not None:
            await TaskUpdater(event_queue, context.current_task.id, context.current_task.context_id).cancel()


def agent_card(name: str, description: str, url: str, skills: list[AgentSkill]) -> AgentCard:
    return AgentCard(
        name=name,
        description=description,
        version="0.1.0",
        supported_interfaces=[
            AgentInterface(url=f"{url.rstrip('/')}/a2a", protocol_binding=TransportProtocol.JSONRPC, protocol_version="1.0")
        ],
        capabilities=AgentCapabilities(streaming=False),
        default_input_modes=["application/json"],
        default_output_modes=["application/json"],
        skills=skills,
    )


def build_agent_app(card: AgentCard, executor: AgentExecutor, policy_name: str, settings: Settings, limiter: RateLimiter | None) -> Any:
    handler = DefaultRequestHandler(executor, InMemoryTaskStore(), card)

    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "agent": card.name})

    routes = [
        *create_jsonrpc_routes(handler, rpc_url="/a2a"),
        *create_agent_card_routes(card),
        Route("/healthz", health),
        Route("/readyz", health),
    ]
    policy = Policy.load(settings.policy_dir / f"{policy_name}.yaml")
    return GuardrailMiddleware(Starlette(routes=routes), policy, limiter=limiter)


def _issuer(settings: Settings, subject: str) -> TokenIssuer:
    return TokenIssuer(settings.jwt_secret, issuer=settings.issuer, subject=subject)


# -- Finance ---------------------------------------------------------------------------


def create_finance_agent(
    settings: Settings, *, http: httpx.AsyncClient, limiter: RateLimiter | None = None, public_url: str | None = None
) -> Any:
    crm = McpToolClient(settings.crm_url, audience="crm", scopes=["crm:read"], issuer=_issuer(settings, "finance-agent"), http=http)

    async def credit_approval(payload: dict[str, Any], call: SkillCall) -> SkillResult:
        amount = Decimal(str(payload["amount"]))
        decision = await crm.call(
            "check_credit", {"customer_id": str(payload["customer_id"]), "amount": str(amount)}, correlation_id=call.context_id
        )
        if decision.get("status") == "approved":
            return SkillResult({"decision": "approved", **decision})
        return SkillResult({"decision": "denied", "reason": decision.get("reason", "denied"), **decision}, status="rejected")

    card = agent_card(
        "finance-agent",
        "Approves customer credit exposure for orders.",
        public_url or settings.finance_url,
        [
            AgentSkill(
                id="credit-approval",
                name="Credit approval",
                description="Approve or deny additional credit exposure for a customer.",
                tags=["finance", "credit"],
            )
        ],
    )
    return build_agent_app(card, SkillExecutor("finance-agent", {"credit-approval": credit_approval}), "finance", settings, limiter)


# -- Fulfillment -------------------------------------------------------------------------


def create_fulfillment_agent(
    settings: Settings, *, http: httpx.AsyncClient, limiter: RateLimiter | None = None, public_url: str | None = None
) -> Any:
    inventory = McpToolClient(
        settings.inventory_url, audience="inventory", scopes=["inventory:write"], issuer=_issuer(settings, "fulfillment-agent"), http=http
    )

    async def reserve(payload: dict[str, Any], call: SkillCall) -> SkillResult:
        result = await inventory.call(
            "reserve_stock",
            {"order_id": payload["order_id"], "lines": payload["lines"], "idempotency_key": payload["idempotency_key"]},
            correlation_id=call.context_id,
        )
        if result.get("status") == "reserved":
            return SkillResult(result)
        return SkillResult({"reason": result.get("status", "not_reserved"), **result}, status="rejected")

    async def release(payload: dict[str, Any], call: SkillCall) -> SkillResult:
        return SkillResult(
            await inventory.call(
                "release_reservation",
                {"order_id": payload["order_id"], "idempotency_key": payload["idempotency_key"]},
                correlation_id=call.context_id,
            )
        )

    card = agent_card(
        "fulfillment-agent",
        "Reserves and releases inventory for orders.",
        public_url or settings.fulfillment_url,
        [
            AgentSkill(id="reserve", name="Reserve stock", description="Atomically reserve every line of an order.", tags=["inventory"]),
            AgentSkill(
                id="release",
                name="Release stock",
                description="Release an order's reservation (compensation).",
                tags=["inventory", "compensation"],
            ),
        ],
    )
    return build_agent_app(
        card, SkillExecutor("fulfillment-agent", {"reserve": reserve, "release": release}), "fulfillment", settings, limiter
    )


# -- Orchestrator ------------------------------------------------------------------------


def default_planner(settings: Settings) -> Planner:
    if settings.llm_base_url and settings.llm_api_key:
        return LlmPlanner(
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key,
            model=settings.llm_model,
            auto_approve_limit=settings.auto_approve_limit,
        )
    return RulePlanner(settings.auto_approve_limit)


def create_orchestrator(
    settings: Settings,
    *,
    http: httpx.AsyncClient,
    limiter: RateLimiter | None = None,
    planner: Planner | None = None,
    dead_letters: DeadLetterSink | None = None,
    peer_transport: httpx.AsyncBaseTransport | None = None,
    public_url: str | None = None,
) -> Any:
    issuer = _issuer(settings, "order-orchestrator")
    finance = A2APeer(settings.finance_url, audience="finance", scopes=["finance:approve"], issuer=issuer, transport=peer_transport)
    fulfillment = A2APeer(
        settings.fulfillment_url, audience="fulfillment", scopes=["fulfillment:execute"], issuer=issuer, transport=peer_transport
    )
    erp = McpToolClient(settings.erp_url, audience="erp", scopes=["erp:write"], issuer=issuer, http=http)
    planner = planner or default_planner(settings)

    def order_of(ctx: SagaContext) -> Order:
        order: Order = ctx.data["order"]
        return order

    async def credit_check(ctx: SagaContext) -> dict[str, Any]:
        o = order_of(ctx)
        return await finance.ask(
            "credit-approval", {"customer_id": o.customer_id, "amount": str(o.total), "currency": o.currency}, context_id=ctx.saga_id
        )

    async def reserve_inventory(ctx: SagaContext) -> dict[str, Any]:
        o = order_of(ctx)
        lines = [{"sku": line.sku, "quantity": line.quantity} for line in o.lines]
        return await fulfillment.ask(
            "reserve",
            {"order_id": o.order_id, "lines": lines, "idempotency_key": ctx.idempotency_key("reserve_inventory")},
            context_id=ctx.saga_id,
        )

    async def release_inventory(ctx: SagaContext) -> dict[str, Any]:
        o = order_of(ctx)
        return await fulfillment.ask(
            "release",
            {"order_id": o.order_id, "idempotency_key": ctx.idempotency_key("reserve_inventory", "compensation")},
            context_id=ctx.saga_id,
        )

    async def create_sales_order(ctx: SagaContext) -> dict[str, Any]:
        o = order_of(ctx)
        result = await erp.call(
            "create_sales_order",
            {
                "order_id": o.order_id,
                "customer_id": o.customer_id,
                "currency": o.currency,
                "total": str(o.total),
                "idempotency_key": ctx.idempotency_key("create_sales_order"),
            },
            correlation_id=ctx.saga_id,
        )
        if result.get("status") != "booked":
            raise StepError(f"ERP did not book the order: {result.get('status')}", retryable=False, code="erp_rejected")
        return result

    async def cancel_sales_order(ctx: SagaContext) -> dict[str, Any]:
        o = order_of(ctx)
        return await erp.call(
            "cancel_sales_order",
            {"order_id": o.order_id, "idempotency_key": ctx.idempotency_key("create_sales_order", "compensation")},
            correlation_id=ctx.saga_id,
        )

    async def create_invoice(ctx: SagaContext) -> dict[str, Any]:
        o = order_of(ctx)
        result = await erp.call(
            "create_invoice", {"order_id": o.order_id, "idempotency_key": ctx.idempotency_key("create_invoice")}, correlation_id=ctx.saga_id
        )
        if result.get("status") != "invoiced":
            raise StepError(f"ERP did not invoice the order: {result.get('status')}", retryable=False, code="erp_rejected")
        return result

    catalog = {
        "credit_check": Step("credit_check", credit_check),
        "reserve_inventory": Step("reserve_inventory", reserve_inventory, release_inventory),
        "create_sales_order": Step("create_sales_order", create_sales_order, cancel_sales_order),
        "create_invoice": Step("create_invoice", create_invoice),
    }

    async def process_order(payload: dict[str, Any], call: SkillCall) -> SkillResult:
        order = Order.model_validate(payload)
        plan = await planner.plan(order)

        async def progress(entry: JournalEntry) -> None:
            text = f"{entry.phase} {entry.step}: {entry.status} (attempt {entry.attempt})"
            await call.updater.update_status(TaskState.TASK_STATE_WORKING, message=call.updater.new_agent_message([new_text_part(text)]))

        saga = Saga([catalog[name] for name in plan.steps], dead_letters=dead_letters, listener=progress)
        outcome = await saga.run(SagaContext(saga_id=f"order-{order.order_id}", data={"order": order}))
        result: dict[str, Any] = {
            "order_id": order.order_id,
            "total": str(order.total),
            "currency": order.currency,
            "plan": plan.as_dict(),
            "saga": outcome.as_dict(),
        }
        if outcome.status is SagaStatus.COMPLETED:
            invoice = outcome.results.get("create_invoice", {})
            return SkillResult({**result, "outcome": "fulfilled", "invoice_id": invoice.get("invoice_id")})
        error = outcome.error
        code = error.code if error else "unknown"
        if outcome.status is SagaStatus.COMPENSATION_FAILED:
            return SkillResult(
                {
                    **result,
                    "outcome": "needs_intervention",
                    "error": "compensation failed; parked on the dead-letter channel",
                    "code": "compensation_failed",
                    "retryable": False,
                },
                status="failed",
            )
        if code in TECHNICAL_CODES:
            return SkillResult(
                {**result, "outcome": "failed", "error": str(error), "code": code, "retryable": bool(error and error.retryable)},
                status="failed",
            )
        return SkillResult({**result, "outcome": "rejected", "reason": code}, status="rejected")

    card = agent_card(
        "order-orchestrator",
        "Plans and executes order-to-cash integrations across finance, fulfillment, and ERP.",
        public_url or settings.orchestrator_url,
        [
            AgentSkill(
                id="process-order",
                name="Process order",
                description="Credit, reserve, book, and invoice an order with saga compensation.",
                tags=["orders", "saga"],
            )
        ],
    )
    return build_agent_app(card, SkillExecutor("order-orchestrator", {"process-order": process_order}), "orchestrator", settings, limiter)

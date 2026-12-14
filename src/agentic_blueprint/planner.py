"""Agentic planning: the model proposes, policy disposes.

The orchestrator asks a planner which integration steps an order needs. An LLM can make
that call (for example, skipping a credit check for a small order from a gold customer),
but every plan passes through :func:`enforce_policy`, which applies the rules no model may
override:

* ``reserve_inventory``, ``create_sales_order``, and ``create_invoice`` always run, in that order;
* ``credit_check`` is mandatory above ``auto_approve_limit`` and, when present, runs first;
* only steps from the catalog are allowed.

If the LLM is unavailable, slow, or returns anything invalid, the deterministic
:class:`RulePlanner` decides. The blueprint therefore runs and tests without any model.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

import httpx

from .models import Order

logger = logging.getLogger("agentic_blueprint.planner")

CATALOG = ("credit_check", "reserve_inventory", "create_sales_order", "create_invoice")
REQUIRED = ("reserve_inventory", "create_sales_order", "create_invoice")


@dataclass(frozen=True)
class Plan:
    steps: tuple[str, ...]
    reason: str
    source: str
    """``rules`` or ``llm``."""
    overrides: tuple[str, ...] = ()
    """Policy corrections applied to the proposed plan."""

    def as_dict(self) -> dict[str, object]:
        return {"steps": list(self.steps), "reason": self.reason, "source": self.source, "overrides": list(self.overrides)}


class Planner(Protocol):
    async def plan(self, order: Order) -> Plan: ...


def enforce_policy(proposed: list[str], order: Order, *, auto_approve_limit: Decimal, reason: str, source: str) -> Plan:
    overrides: list[str] = []
    unknown = [s for s in proposed if s not in CATALOG]
    if unknown:
        overrides.append(f"removed unknown steps {unknown}")
    wants_credit = "credit_check" in proposed
    if order.total > auto_approve_limit and not wants_credit:
        wants_credit = True
        overrides.append(f"credit_check is mandatory above {auto_approve_limit}")
    missing = [s for s in REQUIRED if s not in proposed]
    if missing:
        overrides.append(f"added required steps {missing}")
    steps = (("credit_check",) if wants_credit else ()) + REQUIRED
    if [s for s in proposed if s in CATALOG] != list(steps) and not missing and not unknown:
        overrides.append("reordered steps to the canonical sequence")
    return Plan(steps, reason, source, tuple(overrides))


class RulePlanner:
    def __init__(self, auto_approve_limit: Decimal) -> None:
        self.auto_approve_limit = auto_approve_limit

    async def plan(self, order: Order) -> Plan:
        if order.total > self.auto_approve_limit:
            return enforce_policy(
                list(("credit_check", *REQUIRED)),
                order,
                auto_approve_limit=self.auto_approve_limit,
                reason=f"total {order.total} exceeds auto-approve limit",
                source="rules",
            )
        return enforce_policy(
            list(REQUIRED),
            order,
            auto_approve_limit=self.auto_approve_limit,
            reason=f"total {order.total} within auto-approve limit",
            source="rules",
        )


_SYSTEM_PROMPT = (
    "You plan order-to-cash integrations. Allowed steps, in order: credit_check (optional), "
    "reserve_inventory, create_sales_order, create_invoice. Include credit_check when the order "
    'looks risky. Reply with JSON only: {"steps": [...], "reason": "..."}.'
)


class LlmPlanner:
    """Uses any OpenAI-compatible chat-completions endpoint, then enforces policy."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        auto_approve_limit: Decimal,
        fallback: Planner | None = None,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._headers = {"authorization": f"Bearer {api_key}", "api-key": api_key}
        self._model = model
        self.auto_approve_limit = auto_approve_limit
        self._fallback = fallback or RulePlanner(auto_approve_limit)
        self._http = httpx.AsyncClient(timeout=timeout, transport=transport)

    async def plan(self, order: Order) -> Plan:
        summary = {
            "order_id": order.order_id,
            "customer_id": order.customer_id,
            "currency": order.currency,
            "total": str(order.total),
            "lines": [{"sku": line.sku, "quantity": line.quantity} for line in order.lines],
            "auto_approve_limit": str(self.auto_approve_limit),
        }
        try:
            response = await self._http.post(
                self._url,
                headers=self._headers,
                json={
                    "model": self._model,
                    "temperature": 0,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": _SYSTEM_PROMPT},
                        {"role": "user", "content": json.dumps(summary)},
                    ],
                },
            )
            response.raise_for_status()
            content = response.json()["choices"][0]["message"]["content"]
            proposal = json.loads(content)
            steps = proposal["steps"]
            if not isinstance(steps, list) or not all(isinstance(s, str) for s in steps):
                raise ValueError("steps must be a list of strings")
            reason = str(proposal.get("reason", ""))[:500]
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
            logger.warning(json.dumps({"event": "planner.llm_fallback", "order_id": order.order_id, "error": type(exc).__name__}))
            fallback = await self._fallback.plan(order)
            return Plan(fallback.steps, f"LLM unavailable ({type(exc).__name__}); {fallback.reason}", "rules", fallback.overrides)
        return enforce_policy(steps, order, auto_approve_limit=self.auto_approve_limit, reason=reason, source="llm")

    async def aclose(self) -> None:
        await self._http.aclose()

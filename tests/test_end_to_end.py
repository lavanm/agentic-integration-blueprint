"""The full order-to-cash flow across real A2A agents and MCP systems."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from agentic_blueprint.clients import A2APeer, McpToolClient
from agentic_blueprint.saga import StepError

from .conftest import Stack


def order(customer: str, *lines: tuple[str, int, str]) -> dict[str, Any]:
    return {
        "order_id": f"SO-{uuid.uuid4().hex[:10]}",
        "customer_id": customer,
        "currency": "USD",
        "lines": [{"sku": sku, "quantity": qty, "unit_price": price} for sku, qty, price in lines],
    }


async def submit(stack: Stack, payload: dict[str, Any]) -> dict[str, Any]:
    peer = A2APeer(
        stack.settings.orchestrator_url, audience="orchestrator", scopes=["orders:submit"], issuer=stack.issuer("order-intake"), timeout=60
    )
    try:
        return await peer.ask("process-order", payload)
    finally:
        await peer.aclose()


def steps(result: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [(e["step"], e["phase"], e["status"]) for e in result["saga"]["journal"]]


@pytest.mark.anyio
async def test_large_order_is_credit_checked_reserved_booked_and_invoiced(stack: Stack) -> None:
    before = stack.stock("SKU-LAPTOP")
    payload = order("C-100", ("SKU-LAPTOP", 2, "1200.00"), ("SKU-DOCK", 2, "150.00"))
    result = await submit(stack, payload)
    assert result["outcome"] == "fulfilled"
    assert result["invoice_id"].startswith("INV-")
    assert result["plan"]["steps"] == ["credit_check", "reserve_inventory", "create_sales_order", "create_invoice"]
    assert result["plan"]["source"] == "rules"
    assert stack.stock("SKU-LAPTOP") == before - 2
    assert stack.erp_order(payload["order_id"])["status"] == "invoiced"  # type: ignore[index]
    assert result["saga"]["journal"][0]["attempt"] == 1
    assert isinstance(result["saga"]["journal"][0]["attempt"], int)


@pytest.mark.anyio
async def test_small_order_skips_credit_check(stack: Stack) -> None:
    result = await submit(stack, order("C-200", ("SKU-DOCK", 1, "150.00")))
    assert result["outcome"] == "fulfilled"
    assert "credit_check" not in result["plan"]["steps"]


@pytest.mark.anyio
async def test_resubmission_is_idempotent(stack: Stack) -> None:
    payload = order("C-100", ("SKU-DOCK", 3, "150.00"))
    first = await submit(stack, payload)
    stock_after_first = stack.stock("SKU-DOCK")
    second = await submit(stack, payload)
    assert second["invoice_id"] == first["invoice_id"]
    assert stack.stock("SKU-DOCK") == stock_after_first
    assert second["saga"]["results"]["create_invoice"]["replayed"] is True


@pytest.mark.anyio
async def test_credit_denied_is_rejected_before_any_side_effect(stack: Stack) -> None:
    before = stack.stock("SKU-LAPTOP")
    payload = order("C-300", ("SKU-LAPTOP", 2, "1200.00"))  # account on hold
    with pytest.raises(StepError) as info:
        await submit(stack, payload)
    assert info.value.code == "account_on_hold"
    assert info.value.retryable is False
    assert stack.stock("SKU-LAPTOP") == before
    assert stack.erp_order(payload["order_id"]) is None


@pytest.mark.anyio
async def test_out_of_stock_rejects_without_partial_reservation(stack: Stack) -> None:
    dock_before = stack.stock("SKU-DOCK")
    payload = order("C-100", ("SKU-DOCK", 1, "150.00"), ("SKU-MONITOR", 50, "300.00"))
    with pytest.raises(StepError) as info:
        await submit(stack, payload)
    assert info.value.code == "insufficient_stock"
    assert stack.stock("SKU-DOCK") == dock_before  # all-or-nothing reservation
    assert stack.erp_order(payload["order_id"]) is None


@pytest.mark.anyio
async def test_transient_erp_failure_is_retried(stack: Stack) -> None:
    stack.faults.fail_invoice_times = 1
    result = await submit(stack, order("C-100", ("SKU-DOCK", 1, "150.00")))
    assert result["outcome"] == "fulfilled"
    assert ("create_invoice", "action", "retrying") in steps(result)
    assert ("create_invoice", "action", "succeeded") in steps(result)


@pytest.mark.anyio
async def test_persistent_erp_failure_compensates_in_reverse_order(stack: Stack) -> None:
    stack.faults.fail_invoice_times = 100
    before = stack.stock("SKU-LAPTOP")
    payload = order("C-100", ("SKU-LAPTOP", 1, "1200.00"))
    with pytest.raises(StepError) as info:
        await submit(stack, payload)
    assert info.value.code == "upstream_error"
    assert stack.stock("SKU-LAPTOP") == before  # reservation released
    assert stack.erp_order(payload["order_id"])["status"] == "cancelled"  # type: ignore[index]


@pytest.mark.anyio
async def test_failed_compensation_is_parked_for_an_operator(stack: Stack) -> None:
    stack.faults.fail_invoice_times = 100
    stack.faults.fail_cancel_times = 100
    payload = order("C-100", ("SKU-DOCK", 1, "150.00"))
    parked_before = len(stack.dead_letters.parked)
    with pytest.raises(StepError) as info:
        await submit(stack, payload)
    assert info.value.code == "compensation_failed"
    assert len(stack.dead_letters.parked) == parked_before + 1
    parked = stack.dead_letters.parked[-1]
    assert parked.saga_id == f"order-{payload['order_id']}"
    # The inventory compensation still ran even though the ERP one failed.
    assert any(e.step == "reserve_inventory" and e.phase == "compensation" and e.status == "succeeded" for e in parked.journal)


@pytest.mark.anyio
async def test_invalid_order_is_refused(stack: Stack) -> None:
    with pytest.raises(StepError) as info:
        await submit(stack, {"order_id": "x", "customer_id": "C-100", "lines": []})
    assert info.value.code == "bad_request"


# -- guardrails between services ---------------------------------------------------------


@pytest.mark.anyio
async def test_agent_card_is_public_but_tasks_need_a_token(stack: Stack) -> None:
    async with httpx.AsyncClient() as c:
        card = await c.get(f"{stack.settings.orchestrator_url}/.well-known/agent-card.json")
        assert card.status_code == 200
        assert card.json()["name"] == "order-orchestrator"
        anonymous = await c.post(
            f"{stack.settings.orchestrator_url}/a2a", json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {}}
        )
        assert anonymous.status_code == 401


@pytest.mark.anyio
async def test_token_for_another_audience_is_refused(stack: Stack) -> None:
    # A token minted for the orchestrator cannot be replayed against the finance agent.
    peer = A2APeer(stack.settings.finance_url, audience="orchestrator", scopes=["orders:submit"], issuer=stack.issuer())
    try:
        with pytest.raises(StepError) as info:
            await peer.ask("credit-approval", {"customer_id": "C-100", "amount": "10"})
        assert info.value.code == "unauthorized"
    finally:
        await peer.aclose()


@pytest.mark.anyio
async def test_missing_scope_is_forbidden_for_system_writes(stack: Stack) -> None:
    # Right audience, but a read-only scope: the ERP's guardrail refuses writes.
    async with httpx.AsyncClient() as http:
        erp = McpToolClient(stack.settings.erp_url, audience="erp", scopes=["erp:read"], issuer=stack.issuer("rogue-agent"), http=http)
        with pytest.raises(StepError) as info:
            await erp.call("create_invoice", {"order_id": "SO-x", "idempotency_key": "k-12345678"})
    assert info.value.code == "forbidden"
    assert info.value.retryable is False


@pytest.mark.anyio
async def test_unreachable_system_is_retryable(stack: Stack) -> None:
    async with httpx.AsyncClient() as http:
        erp = McpToolClient("http://127.0.0.1:9/mcp", audience="erp", scopes=["erp:write"], issuer=stack.issuer(), http=http)
        with pytest.raises(StepError) as info:
            await erp.call("create_invoice", {"order_id": "SO-x", "idempotency_key": "k-12345678"})
    assert info.value.retryable is True
    assert info.value.code == "unavailable"


@pytest.mark.anyio
async def test_health_endpoints_are_public(stack: Stack) -> None:
    async with httpx.AsyncClient() as c:
        for url in (stack.settings.crm_url, stack.settings.inventory_url, stack.settings.erp_url):
            r = await c.get(url.removesuffix("/mcp") + "/healthz")
            assert r.status_code == 200 and r.json()["status"] == "ok"
        for url in (stack.settings.finance_url, stack.settings.fulfillment_url, stack.settings.orchestrator_url):
            assert (await c.get(f"{url}/readyz")).status_code == 200

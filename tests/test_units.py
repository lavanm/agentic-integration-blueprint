from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest

from agentic_blueprint.cli import main
from agentic_blueprint.config import Settings
from agentic_blueprint.identity import TokenIssuer
from agentic_blueprint.models import Order
from agentic_blueprint.planner import LlmPlanner, RulePlanner, enforce_policy
from agentic_blueprint.saga import RetryPolicy, Saga, SagaContext, SagaStatus, Step, StepError
from agentic_blueprint.store import IdempotencyConflictError, Store

from .conftest import SECRET, Stack

ORDER = Order.model_validate(
    {"order_id": "SO-1", "customer_id": "C-100", "lines": [{"sku": "SKU-A", "quantity": 3, "unit_price": "400.00"}]}
)
SMALL = Order.model_validate(
    {"order_id": "SO-2", "customer_id": "C-100", "lines": [{"sku": "SKU-A", "quantity": 1, "unit_price": "10.00"}]}
)


# -- saga ------------------------------------------------------------------------------


async def no_sleep(_: float) -> None:
    return None


def recorder(log: list[str], name: str, *, fail: StepError | None = None, fail_times: int = 0) -> Any:
    calls = {"n": 0}

    async def fn(ctx: SagaContext) -> dict[str, Any]:
        calls["n"] += 1
        log.append(name)
        if fail and calls["n"] <= fail_times:
            raise fail
        return {"name": name, "key": ctx.idempotency_key(name.split(":")[0])}

    return fn


@pytest.mark.anyio
async def test_saga_completes_and_passes_idempotency_keys() -> None:
    log: list[str] = []
    saga = Saga([Step("a", recorder(log, "a")), Step("b", recorder(log, "b"))], sleep=no_sleep)
    outcome = await saga.run(SagaContext("s-1", {}))
    assert outcome.status is SagaStatus.COMPLETED
    assert log == ["a", "b"]
    assert outcome.results["b"]["key"] == "s-1:b:action"
    assert outcome.as_dict()["error"] is None


@pytest.mark.anyio
async def test_saga_compensates_completed_steps_in_reverse() -> None:
    log: list[str] = []
    saga = Saga(
        [
            Step("a", recorder(log, "a"), recorder(log, "a:undo")),
            Step("b", recorder(log, "b")),  # no compensation needed (read-only)
            Step("c", recorder(log, "c"), recorder(log, "c:undo")),
            Step("d", recorder(log, "d", fail=StepError("boom", retryable=False, code="denied"), fail_times=1)),
        ],
        sleep=no_sleep,
    )
    outcome = await saga.run(SagaContext("s-2", {}))
    assert outcome.status is SagaStatus.COMPENSATED
    assert outcome.failed_step == "d"
    assert log == ["a", "b", "c", "d", "c:undo", "a:undo"]


@pytest.mark.anyio
async def test_saga_retries_only_retryable_errors_with_backoff() -> None:
    delays: list[float] = []

    async def sleep(seconds: float) -> None:
        delays.append(seconds)

    log: list[str] = []
    transient = StepError("busy", retryable=True, code="rate_limited")
    saga = Saga(
        [Step("a", recorder(log, "a", fail=transient, fail_times=2), retry=RetryPolicy(attempts=3, initial_delay=1, multiplier=3))],
        sleep=sleep,
    )
    outcome = await saga.run(SagaContext("s-3", {}))
    assert outcome.status is SagaStatus.COMPLETED
    assert delays == [1, 3]
    assert [e.status for e in outcome.journal] == ["retrying", "retrying", "succeeded"]


@pytest.mark.anyio
async def test_unexpected_exception_is_not_retried_and_is_compensated() -> None:
    log: list[str] = []

    async def bug(_: SagaContext) -> dict[str, Any]:
        raise KeyError("oops")

    saga = Saga([Step("a", recorder(log, "a"), recorder(log, "a:undo")), Step("b", bug)], sleep=no_sleep)
    outcome = await saga.run(SagaContext("s-4", {}))
    assert outcome.status is SagaStatus.COMPENSATED
    assert outcome.error is not None and outcome.error.code == "unexpected"
    assert log == ["a", "a:undo"]


@pytest.mark.anyio
async def test_failed_compensation_goes_to_dead_letters_and_continues() -> None:
    log: list[str] = []
    broken = StepError("down", retryable=True, code="unavailable")
    saga = Saga(
        [
            Step("a", recorder(log, "a"), recorder(log, "a:undo")),
            Step("b", recorder(log, "b"), recorder(log, "b:undo", fail=broken, fail_times=99), retry=RetryPolicy(attempts=2)),
            Step("c", recorder(log, "c", fail=StepError("no", retryable=False), fail_times=1)),
        ],
        sleep=no_sleep,
    )
    outcome = await saga.run(SagaContext("s-5", {}))
    assert outcome.status is SagaStatus.COMPENSATION_FAILED
    assert log[-1] == "a:undo"  # earlier steps are still compensated
    parked = saga.dead_letters.parked  # type: ignore[attr-defined]
    assert parked == [outcome]


def test_saga_rejects_duplicate_step_names() -> None:
    async def fn(_: SagaContext) -> dict[str, Any]:
        return {}

    with pytest.raises(ValueError, match="unique"):
        Saga([Step("a", fn), Step("a", fn)])


# -- planner -----------------------------------------------------------------------------


@pytest.mark.anyio
async def test_rule_planner() -> None:
    planner = RulePlanner(Decimal("1000"))
    assert (await planner.plan(ORDER)).steps[0] == "credit_check"
    assert "credit_check" not in (await planner.plan(SMALL)).steps


def test_policy_overrides_unsafe_proposals() -> None:
    plan = enforce_policy(["create_invoice", "delete_database"], ORDER, auto_approve_limit=Decimal("1000"), reason="r", source="llm")
    assert plan.steps == ("credit_check", "reserve_inventory", "create_sales_order", "create_invoice")
    joined = " ".join(plan.overrides)
    assert "delete_database" in joined
    assert "mandatory above 1000" in joined
    assert "added required steps" in joined
    reordered = enforce_policy(
        ["create_invoice", "reserve_inventory", "create_sales_order"], SMALL, auto_approve_limit=Decimal("1000"), reason="r", source="llm"
    )
    assert reordered.overrides == ("reordered steps to the canonical sequence",)


def llm(content: Any, status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer key"
        body = json.loads(request.content)
        assert body["response_format"] == {"type": "json_object"}
        payload = content if isinstance(content, str) else json.dumps(content)
        return httpx.Response(status, json={"choices": [{"message": {"content": payload}}]})

    return httpx.MockTransport(handler)


def llm_planner(transport: httpx.MockTransport) -> LlmPlanner:
    return LlmPlanner(base_url="https://llm.example/v1", api_key="key", model="m", auto_approve_limit=Decimal("1000"), transport=transport)


@pytest.mark.anyio
async def test_llm_plan_is_accepted_when_it_respects_policy() -> None:
    planner = llm_planner(llm({"steps": ["reserve_inventory", "create_sales_order", "create_invoice"], "reason": "small repeat order"}))
    plan = await planner.plan(SMALL)
    assert plan.source == "llm"
    assert plan.reason == "small repeat order"
    assert plan.overrides == ()
    await planner.aclose()


@pytest.mark.anyio
async def test_llm_cannot_skip_mandatory_credit_check() -> None:
    planner = llm_planner(llm({"steps": ["reserve_inventory", "create_sales_order", "create_invoice"], "reason": "trusted customer"}))
    plan = await planner.plan(ORDER)
    assert plan.source == "llm"
    assert plan.steps[0] == "credit_check"
    assert any("mandatory" in o for o in plan.overrides)


@pytest.mark.anyio
@pytest.mark.parametrize("transport", [llm("not json"), llm({"steps": "all"}), llm({"x": 1}), llm({}, status=500)])
async def test_llm_failures_fall_back_to_rules(transport: httpx.MockTransport) -> None:
    plan = await llm_planner(transport).plan(ORDER)
    assert plan.source == "rules"
    assert plan.reason.startswith("LLM unavailable")
    assert plan.steps[0] == "credit_check"


# -- store, identity, config, models -------------------------------------------------------


def test_store_idempotency_replays_and_detects_conflicts() -> None:
    store = Store(":memory:", "CREATE TABLE t (v INTEGER);")
    calls = []

    def op(conn: Any) -> dict[str, Any]:
        calls.append(1)
        conn.execute("INSERT INTO t VALUES (1)")
        return {"status": "done"}

    assert store.idempotent("key-1", "op", op) == {"status": "done"}
    assert store.idempotent("key-1", "op", op) == {"status": "done", "replayed": True}
    assert len(calls) == 1
    with pytest.raises(IdempotencyConflictError):
        store.idempotent("key-1", "other-op", op)
    store.close()


def test_store_rolls_back_on_error(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "s.db"), "CREATE TABLE t (v INTEGER);")

    def op(conn: Any) -> dict[str, Any]:
        conn.execute("INSERT INTO t VALUES (1)")
        raise RuntimeError("fail after write")

    with pytest.raises(RuntimeError):
        store.idempotent("key-2", "op", op)
    assert store.query("SELECT COUNT(*) AS n FROM t")[0]["n"] == 0
    assert store.query("SELECT COUNT(*) AS n FROM idempotency")[0]["n"] == 0
    store.close()


def test_tokens_are_audience_bound_scoped_and_cached() -> None:
    issuer = TokenIssuer(SECRET, issuer="agentic-blueprint", subject="svc")
    token = issuer.token("erp", ["erp:write", "erp:read"])
    claims = jwt.decode(token, SECRET, algorithms=["HS256"], audience="erp")
    assert claims["sub"] == "svc"
    assert claims["scope"] == "erp:read erp:write"
    assert claims["exp"] - claims["iat"] == 300
    assert issuer.token("erp", ["erp:read", "erp:write"]) == token
    assert issuer.token("crm", ["crm:read"]) != token
    with pytest.raises(ValueError, match="32"):
        TokenIssuer("short", issuer="i", subject="s")


def test_settings_require_a_strong_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BLUEPRINT_JWT_SECRET", "short")
    with pytest.raises(RuntimeError, match="32"):
        Settings.from_env()
    monkeypatch.setenv("BLUEPRINT_JWT_SECRET", SECRET)
    monkeypatch.setenv("BLUEPRINT_AUTO_APPROVE_LIMIT", "250")
    monkeypatch.setenv("BLUEPRINT_REDIS_URL", "redis://r:6379/0")
    settings = Settings.from_env()
    assert settings.auto_approve_limit == Decimal("250")
    assert settings.redis_url == "redis://r:6379/0"
    assert SECRET not in repr(settings)


def test_order_total_and_validation() -> None:
    assert ORDER.total == Decimal("1200.00")
    with pytest.raises(ValueError):
        Order.model_validate({"order_id": "SO-1", "customer_id": "C-1", "lines": [{"sku": "bad sku", "quantity": 1, "unit_price": "1"}]})


# -- CLI -------------------------------------------------------------------------------


def test_cli_submit(stack: Stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("BLUEPRINT_ORCHESTRATOR_URL", stack.settings.orchestrator_url)
    good = tmp_path / "order.json"
    good.write_text(
        json.dumps({"order_id": "SO-CLI-1", "customer_id": "C-100", "lines": [{"sku": "SKU-DOCK", "quantity": 1, "unit_price": "150.00"}]})
    )
    assert main(["submit", str(good)]) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "fulfilled"
    bad = tmp_path / "bad.json"
    bad.write_text(
        json.dumps({"order_id": "SO-CLI-2", "customer_id": "C-300", "lines": [{"sku": "SKU-DOCK", "quantity": 1, "unit_price": "5000.00"}]})
    )
    assert main(["submit", str(bad)]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "account_on_hold"


def test_build_app_for_every_component(monkeypatch: pytest.MonkeyPatch) -> None:
    from agentic_blueprint.cli import COMPONENTS, build_app

    settings = Settings(jwt_secret=SECRET, redis_url="redis://localhost:6379/0")
    for component in COMPONENTS:
        assert build_app(component, settings) is not None

---
name: agentic-integration-blueprint
description: Adapt the agentic integration blueprint (A2A agents orchestrating MCP systems of record with sagas, idempotency, and guardrails) to a real enterprise integration: add a system of record, add an agent skill, extend the saga, or harden it for production. Use when someone wants to build or extend an agent-driven integration on this repository.
---

# Working with the agentic integration blueprint

The repository is a runnable reference architecture. Keep its invariants intact while you
adapt it; the tests in `tests/` enforce most of them.

## Invariants (do not break these)

1. Agents call agents over A2A (`A2APeer`); agents call systems over MCP (`McpToolClient`).
2. Every write tool takes an `idempotency_key` and goes through `Store.idempotent` (or the
   real system's equivalent). Saga steps derive keys with `ctx.idempotency_key(step, phase)`.
3. Business outcomes are returned as data (`status: denied`, `insufficient_stock`) and surface
   as A2A `rejected`; technical failures raise `StepError(retryable=...)`.
4. Every step with side effects has a compensation, except the pivot (`create_invoice`).
5. The planner only proposes; `enforce_policy` decides. Never let model output add steps
   outside `CATALOG` or bypass a mandatory step.
6. Each service has a guardrail policy in `src/agentic_blueprint/policies/` with its own
   audience; write tools need a write scope. Callers request only the scopes they need.

## Add a system of record

1. In `systems.py`, add `create_<system>(settings, *, limiter=None) -> (app, store)` with an
   `MCPServer`, a schema, and tools. Writes take `idempotency_key` and use `store.idempotent`.
2. Add `policies/<system>.yaml`: `jwt` with `audiences: [<system>]`, a stricter write rule
   matched to the write tools, and a per-principal `rate_limit`. Run
   `gateway-guardrails validate src/agentic_blueprint/policies/<system>.yaml`.
3. Register it in `cli.py` (`COMPONENTS`, `build_app`), `docker-compose.yml`, and the
   Kubernetes generator section in `deploy/k8s/base/blueprint.yaml` (Deployment, Service,
   NetworkPolicy allowing only its callers).
4. Add it to `tests/conftest.py` and write end-to-end tests for success, rejection, and an
   unreachable system.

## Add a saga step

1. Add the step name to `CATALOG` (and `REQUIRED` if mandatory) in `planner.py`, keeping the
   canonical order in `enforce_policy`.
2. In `create_orchestrator`, add the action and its compensation to `catalog`; use
   `ctx.idempotency_key` for both phases.
3. Test: the happy path, a business rejection, a transient failure that is retried, and a
   persistent failure that compensates every earlier step in reverse.

## Harden for production

Follow `docs/security.md`: replace `TokenIssuer` with the identity provider (switch policies
to `openid_config_url`), persist saga journals, route dead letters to a queue, enable Redis,
add TLS/mTLS, and restrict the orchestrator's NetworkPolicy to the ingress controller.

## Verify

```bash
pip install -e ".[dev]"
ruff check src tests && mypy && pytest --cov
docker compose up -d --build --wait && docker compose exec orchestrator blueprint submit /app/examples/orders/large-order.json
```

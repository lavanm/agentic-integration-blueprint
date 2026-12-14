# Agentic Integration Blueprint

[![CI](https://github.com/lavanm/agentic-integration-blueprint/actions/workflows/ci.yml/badge.svg)](https://github.com/lavanm/agentic-integration-blueprint/actions/workflows/ci.yml)
[![CodeQL](https://github.com/lavanm/agentic-integration-blueprint/actions/workflows/codeql.yml/badge.svg)](https://github.com/lavanm/agentic-integration-blueprint/actions/workflows/codeql.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

**A runnable reference architecture for agentic AI–enabled enterprise integration:**
autonomous **A2A** agents coordinating **MCP** systems of record, with sagas, idempotency,
zero-trust workload identity, and policy-guided guardrails, deployable with Docker Compose
or Kubernetes.

It is a blueprint, not a framework: small enough to read in an afternoon, complete enough
to run, test, and adapt. Every architectural claim below is exercised by the test suite and
by CI against the real containers.

```mermaid
flowchart LR
    channel["Sales channel"] -->|A2A| orch["Order orchestrator agent<br/>plan → policy → saga"]
    orch -->|A2A| fin["Finance agent"]
    orch -->|A2A| ful["Fulfillment agent"]
    orch -->|MCP| erp[("ERP")]
    fin -->|MCP| crm[("CRM")]
    ful -->|MCP| inv[("Inventory")]
    llm["LLM (optional)"] -.->|proposes plan| orch
```

Every arrow carries a five-minute token bound to its receiver and scope, checked by
[`gateway-guardrails`](https://github.com/lavanm/agent-guardrails) on arrival.

## What it demonstrates

| Concern | How the blueprint handles it |
|---|---|
| **Agent ↔ agent** | A2A 1.0 (official SDK): agent cards, skills, task states `completed` / `rejected` / `failed`. |
| **Agent ↔ system** | MCP Streamable HTTP (official SDK) servers for CRM, Inventory, and ERP, with structured tool results. |
| **Agentic decisions, safely** | An LLM may plan the integration; deterministic policy enforces mandatory steps (credit check above a limit) and records every override. Runs without any model. |
| **Consistency across systems** | Orchestrated saga: retries with backoff for transient faults, reverse-order compensation, a pivot step, and a dead-letter channel when a compensation fails. |
| **Exactly-once effects** | Idempotency keys on every write; resubmitting an order returns the original invoice. |
| **Zero trust** | Audience-bound, least-scope service tokens per hop; per-tool scopes and rate limits; Kubernetes NetworkPolicies mirroring the call graph. |
| **Cloud-native operations** | One hardened image (non-root, read-only), health probes, Redis-backed shared limits, structured logs, Compose and Kustomize manifests. |

## Quick start

```bash
git clone https://github.com/lavanm/agentic-integration-blueprint && cd agentic-integration-blueprint
cp .env.example .env
echo "BLUEPRINT_JWT_SECRET=$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')" >> .env
docker compose up -d --build --wait
docker compose exec orchestrator blueprint submit /app/examples/orders/large-order.json
```

Abridged output (from a real run):

```json
{
  "order_id": "SO-1001",
  "outcome": "fulfilled",
  "invoice_id": "INV-6AD6BEFE58",
  "total": "2700.00",
  "plan": {
    "steps": ["credit_check", "reserve_inventory", "create_sales_order", "create_invoice"],
    "reason": "total 2700.00 exceeds auto-approve limit",
    "source": "rules",
    "overrides": []
  },
  "saga": {
    "status": "completed",
    "journal": [
      {"step": "credit_check", "phase": "action", "status": "succeeded", "attempt": 1},
      {"step": "reserve_inventory", "phase": "action", "status": "succeeded", "attempt": 1},
      {"step": "create_sales_order", "phase": "action", "status": "succeeded", "attempt": 1},
      {"step": "create_invoice", "phase": "action", "status": "succeeded", "attempt": 1}
    ]
  }
}
```

Try the other examples: `small-order.json` (credit check skipped), `credit-hold.json`
(rejected before any side effect), `out-of-stock.json` (rejected, nothing reserved).

To let an LLM plan, set `BLUEPRINT_LLM_BASE_URL`, `BLUEPRINT_LLM_API_KEY`, and
`BLUEPRINT_LLM_MODEL` for any OpenAI-compatible chat-completions endpoint. The policy
layer still applies, and the plan's `source` and `overrides` show what the model proposed
and what policy corrected.

**Kubernetes:** see [docs/operations.md](docs/operations.md), then `kubectl apply -k deploy/k8s/base`.

## Tested behavior

`pytest` starts all six services on real ports and checks, among others:

- a large order is credit-checked, reserved, booked, and invoiced; a small one skips the credit check;
- resubmitting the same order is idempotent (same invoice, stock not decremented twice);
- a customer on credit hold is rejected before any side effect;
- an out-of-stock line rejects the whole order with no partial reservation;
- a transient ERP fault is retried; a persistent one compensates in reverse order (order cancelled, stock released);
- when a compensation fails too, the remaining compensations still run and the order is parked for an operator;
- a token for one service is refused by another; a token without `erp:write` cannot invoice;
- an LLM plan that skips a mandatory credit check is corrected, and LLM failures fall back to rules.

CI repeats the core flow against the Docker Compose stack and validates the Kubernetes manifests.

## Repository map

```
src/agentic_blueprint/
  agents.py      A2A agents: finance, fulfillment, order orchestrator
  systems.py     MCP systems of record: CRM, inventory, ERP
  saga.py        saga engine: retries, compensation, dead letters
  planner.py     rule and LLM planners + policy enforcement
  clients.py     A2A and MCP clients with retryable/non-retryable error mapping
  identity.py    audience-bound workload tokens
  policies/      gateway-guardrails policy per service
deploy/k8s/      Kustomize base with NetworkPolicies
docs/            architecture, ADRs, security hardening, operations runbook
skills/          agent skill for adapting the blueprint
```

## Adapting it

Replace a system of record with your own by keeping its MCP tool contract (or writing an MCP
adapter in front of your ERP/CRM API), add skills to agents, and extend the saga catalog in
`agents.py`. Before production, follow [docs/security.md](docs/security.md): replace the
development token issuer with your identity provider, persist saga journals, and send dead
letters to a queue.

The skill in [`skills/agentic-integration-blueprint/SKILL.md`](skills/agentic-integration-blueprint/SKILL.md)
teaches coding agents to do these adaptations with you.

## Documentation

- [Architecture](docs/architecture.md): principles, context, containers, saga sequence, failure handling, deployment
- [Decisions (ADRs)](docs/adr/)
- [Security and production hardening](docs/security.md)
- [Operations runbook](docs/operations.md)

## License

[Apache-2.0](LICENSE)

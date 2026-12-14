# Architecture

This blueprint shows one way to build an **agentic, cloud-native integration ecosystem**:
autonomous agents that coordinate enterprise systems on their own, while the qualities
enterprises depend on (consistency, least privilege, auditability, recoverability) are
enforced by the architecture rather than left to the model.

The business scenario is order-to-cash: approve credit, reserve stock, book the sales
order, and invoice it, across a CRM, an inventory system, and an ERP.

## Principles

1. **Agents talk to agents over A2A; agents use systems over MCP.** A2A is for delegating
   work to another autonomous party; MCP is for calling a capability of a system.
2. **The model proposes, policy disposes.** An LLM may plan the integration, but hard
   business rules and the execution itself are deterministic code.
3. **Every side effect is idempotent and compensable.** Multi-system work runs as a saga
   with idempotency keys and compensating actions, never as a hope that nothing fails.
4. **Zero trust between services.** Each hop carries a short-lived token bound to the
   receiving service (`aud`) and to the minimum scope; guardrails enforce it per tool.
5. **Business outcomes are data, not exceptions.** "Credit denied" is a rejection the
   caller can act on; "ERP unavailable" is a technical failure that may be retried.

## System context

```mermaid
flowchart LR
    channel["Sales channels<br/>(portal, EDI, chat assistant)"] -->|A2A SendMessage<br/>orders:submit| orch
    subgraph eco["Agentic integration ecosystem"]
        orch["Order orchestrator agent"]
        fin["Finance agent"]
        ful["Fulfillment agent"]
    end
    subgraph sor["Systems of record (MCP servers)"]
        crm[("CRM")]
        inv[("Inventory")]
        erp[("ERP")]
    end
    orch -->|A2A · finance:approve| fin
    orch -->|A2A · fulfillment:execute| ful
    orch -->|MCP · erp:write| erp
    fin -->|MCP · crm:read| crm
    ful -->|MCP · inventory:write| inv
    llm["LLM endpoint<br/>(optional)"] -.->|plan proposal| orch
    idp["Identity provider<br/>(Entra ID / OIDC)"] -.->|workload tokens| eco
```

## Containers

```mermaid
flowchart TB
    subgraph each["Every service (one container image, six roles)"]
        direction LR
        gr["gateway-guardrails<br/>JWT aud/scope · per-tool limits · audit"] --> app["A2A agent<br/>or MCP server"]
    end

    subgraph orchestrator["Order orchestrator"]
        planner["Planner<br/>rules or LLM"] --> policy["Policy enforcement<br/>mandatory steps & order"]
        policy --> saga["Saga engine<br/>retry · compensate · dead-letter"]
        saga --> peers["A2A peers + MCP client"]
    end

    redis[("Redis<br/>shared rate-limit counters")]
    gr -.-> redis
```

| Container | Protocol | Skills / tools | Accepts tokens with | Calls |
|---|---|---|---|---|
| Order orchestrator | A2A 1.0 (JSON-RPC) | `process-order` | `aud=orchestrator`, `orders:submit` | Finance, Fulfillment (A2A), ERP (MCP) |
| Finance agent | A2A 1.0 | `credit-approval` | `aud=finance`, `finance:approve` | CRM (MCP) |
| Fulfillment agent | A2A 1.0 | `reserve`, `release` | `aud=fulfillment`, `fulfillment:execute` | Inventory (MCP) |
| CRM | MCP (Streamable HTTP) | `get_customer`, `check_credit` | `aud=crm`, `crm:read` | none |
| Inventory | MCP | `get_stock`, `reserve_stock`, `release_reservation` | `aud=inventory` (+ `inventory:write` for writes) | none |
| ERP | MCP | `create_sales_order`, `cancel_sales_order`, `create_invoice` | `aud=erp` (+ `erp:write` for writes) | none |

## The order saga

```mermaid
sequenceDiagram
    autonumber
    participant C as Channel
    participant O as Orchestrator
    participant F as Finance agent
    participant U as Fulfillment agent
    participant E as ERP (MCP)

    C->>O: SendMessage {skill: process-order, order}
    O->>O: plan (LLM or rules) → enforce policy
    opt total > auto-approve limit (mandatory)
        O->>F: credit-approval
        F-->>O: approved | rejected (stop, nothing to undo)
    end
    O->>U: reserve (idempotency key order:reserve)
    U-->>O: reserved | rejected insufficient_stock (all-or-nothing)
    O->>E: create_sales_order (key order:book)
    O->>E: create_invoice (pivot)
    alt invoice fails after retries
        O->>E: cancel_sales_order (compensation)
        O->>U: release (compensation)
        O-->>C: failed (journal shows every step)
    else compensation also fails
        O->>O: park saga on dead-letter channel
        O-->>C: failed: needs_intervention
    else success
        O-->>C: completed {invoice_id, plan, journal}
    end
```

Outcomes map to A2A task states: `completed`, `rejected` (business decision, never retried),
or `failed` (technical; the artifact says whether a retry may help). The full saga journal is
returned in every case, so operators and calling agents can see exactly what happened.

## Failure handling

| Failure | Classified as | What happens |
|---|---|---|
| Credit denied, account on hold, out of stock | business rejection | No retry. Completed steps are compensated. Task `rejected`. |
| Connection error, timeout, HTTP 5xx, MCP tool error | transient | Retried with exponential backoff (3 attempts), then compensated. |
| HTTP 429 from a guardrail | transient | Retried after backoff. |
| HTTP 401/403 from a guardrail | configuration / security | No retry. Compensated. Investigate identity setup. |
| Compensation fails | needs a human | Remaining compensations still run; saga parked on the dead-letter channel. |
| Duplicate delivery or client retry | expected | Idempotency keys replay the original result; no double booking. |

## Deployment

```mermaid
flowchart TB
    subgraph k8s["Kubernetes namespace: agentic-blueprint (Pod Security: restricted)"]
        ingress["Ingress / API gateway"] --> o["orchestrator ×2"]
        o --> f["finance ×2"]
        o --> u["fulfillment ×2"]
        o --> e["erp ×1 + PVC"]
        f --> c["crm ×1 + PVC"]
        u --> i["inventory ×1 + PVC"]
        r[("redis")]
    end
    np["NetworkPolicies:<br/>default deny; each service accepts<br/>traffic only from its callers"] -.-> k8s
```

- **Local**: `docker compose up` runs the whole ecosystem with read-only containers.
- **Kubernetes**: `kubectl apply -k deploy/k8s/base`. NetworkPolicies mirror the call graph
  above, so a compromised agent cannot reach a system it has no business calling, even
  before token checks.
- **Systems of record** use SQLite in the blueprint (one replica each). In production they
  are your real CRM/ERP behind an MCP adapter, or the store is swapped for a managed database.

## Decisions

- [ADR 0001: A2A between agents, MCP between agents and systems](adr/0001-a2a-for-agents-mcp-for-systems.md)
- [ADR 0002: The model proposes, policy disposes](adr/0002-model-proposes-policy-disposes.md)
- [ADR 0003: Orchestrated sagas with idempotency keys](adr/0003-orchestrated-sagas.md)
- [ADR 0004: Audience-bound workload tokens enforced by guardrails](adr/0004-zero-trust-workload-identity.md)

# Operations runbook

## Running

```bash
cp .env.example .env    # set BLUEPRINT_JWT_SECRET to a random 48+ character value
docker compose up -d --build --wait
docker compose exec orchestrator blueprint submit /app/examples/orders/large-order.json
```

Kubernetes:

```bash
kubectl create namespace agentic-blueprint
kubectl -n agentic-blueprint create secret generic blueprint-secrets \
  --from-literal=jwt-secret="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
kubectl apply -k deploy/k8s/base
```

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `BLUEPRINT_JWT_SECRET` | required (≥32 chars) | Signs and verifies service tokens (development identity). |
| `BLUEPRINT_REDIS_URL` | unset | Shares guardrail rate limits across replicas. |
| `BLUEPRINT_<SERVICE>_URL` | compose service names | Where each agent finds its peers and systems. |
| `BLUEPRINT_DB_PATH` | `:memory:` | SQLite file for a system of record. |
| `BLUEPRINT_AUTO_APPROVE_LIMIT` | `1000` | Orders above this always get a credit check. |
| `BLUEPRINT_LLM_BASE_URL`, `BLUEPRINT_LLM_API_KEY`, `BLUEPRINT_LLM_MODEL` | unset | Enable the LLM planner (any OpenAI-compatible chat-completions endpoint). |

## What to watch

Every service writes JSON log lines:

- `guardrail.decision`: every allowed or denied call, with rule, subject, tool or method.
  Alert on bursts of 401/403 (misconfiguration or misuse) and on any 503 (identity provider unreachable).
- `saga.step`: every action, retry, and compensation with its attempt number.
- `saga.dead_letter` (ERROR): an order needs a human. The line contains the full journal.
- `planner.llm_fallback` (WARNING): the LLM planner failed and rules decided.

## Handling a dead-lettered order

1. Find the `saga.dead_letter` line for the order and read its `journal`: it lists which
   actions succeeded and which compensations failed.
2. Fix the cause (usually the system that refused the compensation).
3. Re-run the failed compensation through the system's MCP tool with the **same idempotency
   key** shown in the journal (`order-<id>:<step>:compensation`). Replays are safe.

## Scaling

- Agents are stateless apart from in-flight tasks: scale horizontally; keep Redis enabled so
  rate limits stay global.
- Systems of record in the blueprint are single-writer SQLite: one replica each.

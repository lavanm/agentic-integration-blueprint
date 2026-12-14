# ADR 0004: Audience-bound workload tokens enforced by guardrails

- Status: accepted
- Date: 2026-12-13

## Context

In an agent ecosystem, a single compromised or misbehaving agent must not be able to reach
systems outside its role, and a token captured from one hop must not be replayable at another.

## Decision

- Every call carries a JWT with `aud` set to the receiving service and `scope` limited to the
  call (`crm:read`, `inventory:write`, `erp:write`, ...), valid for five minutes.
- Each service runs `gateway-guardrails` with its own policy that checks issuer, audience,
  and scope, with stricter scopes on write tools and per-caller rate limits.
- Kubernetes NetworkPolicies mirror the same call graph at the network layer.

## Consequences

The tests prove that a token for the orchestrator is refused by the finance agent, and that
a token without `erp:write` cannot invoice. The blueprint signs tokens with a shared HMAC
secret so it runs anywhere; production must use the identity provider instead (see
`docs/security.md`).

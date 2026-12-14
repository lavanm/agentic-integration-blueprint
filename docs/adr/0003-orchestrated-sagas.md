# ADR 0003: Orchestrated sagas with idempotency keys

- Status: accepted
- Date: 2026-12-13

## Context

Order-to-cash spans three systems that cannot share a transaction. Any step can fail, be
retried, or be delivered twice.

## Decision

The orchestrator runs an **orchestrated** saga (not choreography), because one owner of
the process makes failure handling, auditing, and human intervention tractable:

- every step has a stable idempotency key `order-<id>:<step>:<phase>`;
- transient failures are retried with exponential backoff; business rejections are not;
- on failure, completed steps are compensated in reverse order;
- invoicing is the pivot: once it succeeds the order is final;
- if a compensation fails, the remaining compensations still run and the saga is parked on
  a dead-letter channel with its full journal.

## Consequences

Resubmitting an order is safe and returns the original invoice. Operators get a precise
journal for every stuck order. The saga state lives in the orchestrator's memory in this
blueprint; production deployments should persist it (see `docs/operations.md`).

# Changelog

## [0.1.0] - 2026-12-13

### Added

- Order-to-cash reference implementation: finance, fulfillment, and orchestrator agents (A2A 1.0)
  over CRM, inventory, and ERP systems of record (MCP).
- Saga engine with retries, reverse-order compensation, and a dead-letter channel.
- Rule and LLM planners with policy enforcement.
- Audience-bound workload tokens and per-service `gateway-guardrails` policies.
- Container image, Docker Compose stack, Kubernetes Kustomize base with NetworkPolicies.
- CI: unit and end-to-end tests, Compose end-to-end run, manifest validation, CodeQL.
- Architecture documentation, ADRs, security hardening guide, operations runbook, agent skill.

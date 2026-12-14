# ADR 0001: A2A between agents, MCP between agents and systems

- Status: accepted
- Date: 2026-12-13

## Context

Both protocols can carry a request from one component to another. Using one for everything
blurs an important boundary: whether the callee is an autonomous party that owns a decision
(an agent) or a capability that executes what it is told (a system).

## Decision

- Agents delegate work to agents over **A2A**: tasks with states (`completed`, `rejected`,
  `failed`), discoverable agent cards, and skills.
- Agents use systems of record over **MCP**: tools with typed inputs and structured results.

## Consequences

The Finance agent can change *how* it decides on credit (rules today, a model tomorrow)
without the orchestrator changing. Systems stay simple, deterministic, and auditable.
Each boundary gets its own guardrail policy (`protocol: a2a` or `protocol: mcp`).

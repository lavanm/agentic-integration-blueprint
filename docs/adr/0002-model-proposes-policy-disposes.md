# ADR 0002: The model proposes, policy disposes

- Status: accepted
- Date: 2026-12-13

## Context

LLMs are useful for judgment calls (does this order need a credit review?), but they can be
wrong, manipulated through their inputs, or unavailable. An integration that moves money and
stock cannot depend on any of that.

## Decision

The planner may be an LLM. Its output is only a proposal: `enforce_policy` always adds the
mandatory steps, enforces their order, removes anything outside the step catalog, and makes
the credit check mandatory above the auto-approve limit. Every correction is recorded in the
plan's `overrides`. If the LLM fails or returns anything invalid, the rule planner decides.

## Consequences

- The blueprint runs, and its tests pass, with no model at all.
- Plans are explainable: `source`, `reason`, and `overrides` are returned with every order.
- The LLM sees only an order summary, never credentials, and cannot invent new actions.

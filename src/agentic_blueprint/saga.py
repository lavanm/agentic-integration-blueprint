"""Saga orchestration with compensation, retries, and a dead-letter channel.

A saga runs steps in order. If a step fails, the steps that already succeeded are
compensated in reverse order. Transient failures are retried with exponential backoff;
business failures (for example "credit denied") are not. If a compensation itself cannot
complete, the saga is parked on the dead-letter channel for an operator, and the journal
records exactly what was and was not undone.

Every step receives a stable idempotency key (``<saga_id>:<step>``), so retries and
re-deliveries never apply the same side effect twice.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

logger = logging.getLogger("agentic_blueprint.saga")


class StepError(Exception):
    def __init__(self, message: str, *, retryable: bool, code: str = "step_failed") -> None:
        super().__init__(message)
        self.retryable = retryable
        self.code = code


class SagaStatus(StrEnum):
    COMPLETED = "completed"
    COMPENSATED = "compensated"
    """A step failed and every completed step was undone."""
    COMPENSATION_FAILED = "compensation_failed"
    """A step failed and at least one compensation could not complete; see dead letters."""


@dataclass(frozen=True)
class RetryPolicy:
    attempts: int = 3
    initial_delay: float = 0.2
    multiplier: float = 2.0
    max_delay: float = 5.0

    def delay(self, attempt: int) -> float:
        return min(self.max_delay, self.initial_delay * self.multiplier ** (attempt - 1))


@dataclass
class SagaContext:
    saga_id: str
    data: dict[str, Any]
    results: dict[str, dict[str, Any]] = field(default_factory=dict)

    def idempotency_key(self, step: str, phase: str = "action") -> str:
        return f"{self.saga_id}:{step}:{phase}"


StepFn = Callable[[SagaContext], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class Step:
    name: str
    action: StepFn
    compensation: StepFn | None = None
    retry: RetryPolicy = field(default_factory=RetryPolicy)


@dataclass(frozen=True)
class JournalEntry:
    step: str
    phase: str
    status: str
    attempt: int
    detail: str | None
    at: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "phase": self.phase,
            "status": self.status,
            "attempt": self.attempt,
            "detail": self.detail,
            "at": self.at,
        }


@dataclass
class SagaOutcome:
    saga_id: str
    status: SagaStatus
    failed_step: str | None
    error: StepError | None
    results: dict[str, dict[str, Any]]
    journal: list[JournalEntry]

    def as_dict(self) -> dict[str, Any]:
        return {
            "saga_id": self.saga_id,
            "status": self.status.value,
            "failed_step": self.failed_step,
            "error": {"code": self.error.code, "message": str(self.error)} if self.error else None,
            "results": self.results,
            "journal": [e.as_dict() for e in self.journal],
        }


class DeadLetterSink(Protocol):
    async def publish(self, outcome: SagaOutcome) -> None: ...


class LoggingDeadLetterSink:
    """Default sink: an ERROR log line operators can alert on. Replace with a queue in production."""

    def __init__(self) -> None:
        self.parked: list[SagaOutcome] = []

    async def publish(self, outcome: SagaOutcome) -> None:
        self.parked.append(outcome)
        logger.error(json.dumps({"event": "saga.dead_letter", **outcome.as_dict()}, default=str))


StepListener = Callable[[JournalEntry], Awaitable[None]]


class Saga:
    def __init__(
        self,
        steps: list[Step],
        *,
        dead_letters: DeadLetterSink | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        listener: StepListener | None = None,
    ) -> None:
        names = [s.name for s in steps]
        if len(names) != len(set(names)):
            raise ValueError("step names must be unique")
        self.steps = steps
        self.dead_letters = dead_letters or LoggingDeadLetterSink()
        self._sleep = sleep
        self._listener = listener

    async def run(self, ctx: SagaContext) -> SagaOutcome:
        journal: list[JournalEntry] = []
        completed: list[Step] = []
        for step in self.steps:
            try:
                ctx.results[step.name] = await self._attempt(step, step.action, ctx, "action", journal)
                completed.append(step)
            except StepError as error:
                compensated = await self._compensate(completed, ctx, journal)
                status = SagaStatus.COMPENSATED if compensated else SagaStatus.COMPENSATION_FAILED
                outcome = SagaOutcome(ctx.saga_id, status, step.name, error, ctx.results, journal)
                if not compensated:
                    await self.dead_letters.publish(outcome)
                return outcome
        return SagaOutcome(ctx.saga_id, SagaStatus.COMPLETED, None, None, ctx.results, journal)

    async def _compensate(self, completed: list[Step], ctx: SagaContext, journal: list[JournalEntry]) -> bool:
        ok = True
        for step in reversed(completed):
            if step.compensation is None:
                continue
            try:
                await self._attempt(step, step.compensation, ctx, "compensation", journal)
            except StepError:
                ok = False  # keep compensating the remaining steps
        return ok

    async def _attempt(self, step: Step, fn: StepFn, ctx: SagaContext, phase: str, journal: list[JournalEntry]) -> dict[str, Any]:
        policy = step.retry
        for attempt in range(1, policy.attempts + 1):
            try:
                result = await fn(ctx)
            except StepError as error:
                final = not error.retryable or attempt == policy.attempts
                await self._record(
                    journal,
                    JournalEntry(step.name, phase, "failed" if final else "retrying", attempt, f"{error.code}: {error}", time.time()),
                )
                if final:
                    raise
                await self._sleep(policy.delay(attempt))
                continue
            except Exception as error:  # unexpected bug in a step: never retried, always compensated
                await self._record(journal, JournalEntry(step.name, phase, "failed", attempt, f"unexpected: {error!r}", time.time()))
                raise StepError(f"unexpected error in {step.name}", retryable=False, code="unexpected") from error
            await self._record(journal, JournalEntry(step.name, phase, "succeeded", attempt, None, time.time()))
            return result
        raise AssertionError("unreachable")  # pragma: no cover

    async def _record(self, journal: list[JournalEntry], entry: JournalEntry) -> None:
        journal.append(entry)
        logger.info(json.dumps({"event": "saga.step", **entry.as_dict()}))
        if self._listener is not None:
            await self._listener(entry)

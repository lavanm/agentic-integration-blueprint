"""Durable state for the systems of record, with idempotency built in.

SQLite keeps the blueprint dependency-free; every statement goes through
:meth:`Store.transaction`, so swapping in PostgreSQL only touches this module.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, TypeVar

T = TypeVar("T")

_IDEMPOTENCY_DDL = """
CREATE TABLE IF NOT EXISTS idempotency (
    key TEXT PRIMARY KEY,
    operation TEXT NOT NULL,
    response TEXT NOT NULL,
    created_at REAL NOT NULL
)
"""


class IdempotencyConflictError(ValueError):
    """The idempotency key was already used for a different operation."""


class Store:
    def __init__(self, path: str, schema: str) -> None:
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            if path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_IDEMPOTENCY_DDL + ";" + schema)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def idempotent(self, key: str, operation: str, fn: Callable[[sqlite3.Connection], dict[str, Any]]) -> dict[str, Any]:
        """Run ``fn`` once per ``key``; replays return the first response unchanged."""
        with self.transaction() as conn:
            row = conn.execute("SELECT operation, response FROM idempotency WHERE key = ?", (key,)).fetchone()
            if row is not None:
                if row["operation"] != operation:
                    raise IdempotencyConflictError(f"idempotency key {key!r} was used for {row['operation']}")
                return {**json.loads(row["response"]), "replayed": True}
            response = fn(conn)
            conn.execute(
                "INSERT INTO idempotency (key, operation, response, created_at) VALUES (?, ?, ?, ?)",
                (key, operation, json.dumps(response, default=str), time.time()),
            )
            return response

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, params).fetchall())

"""Bounded blocking work and incremental result collection.

Limits apply to the whole fetch/serialize/store operation. A cancelled MCP wait
cannot stop pymssql: its slot stays occupied until the worker actually finishes.
"""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import Callable
from typing import Any, TypeVar

from .serialization import normalize_value, serialize_json

T = TypeVar("T")


def positive_env(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


class WorkLimiter:
    """Process-wide limits, independent of the caller's asyncio event loop."""

    def __init__(self, active: int, pending: int):
        self.active = threading.BoundedSemaphore(active)
        self.admitted = threading.BoundedSemaphore(active + pending)

    async def run(self, function: Callable[..., T], *args: Any) -> T:
        if not self.admitted.acquire(blocking=False):
            raise RuntimeError("Server busy: blocking work queue is full; retry later")
        cancelled = threading.Event()

        def work() -> T:
            try:
                with self.active:
                    if cancelled.is_set():
                        raise RuntimeError("Request cancelled before execution")
                    return function(*args)
            finally:
                self.admitted.release()

        # Keep to_thread alive even if its caller is cancelled, so the slot is
        # released by actual worker completion, never by the cancelled waiter.
        task = asyncio.create_task(asyncio.to_thread(work))
        task.add_done_callback(
            lambda done: None if done.cancelled() else done.exception()
        )
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled.set()
            raise


# Read once at startup; do not change admission limits while work is running.
_limiter = WorkLimiter(
    positive_env("MSSQL_MAX_CONCURRENT_REQUESTS", 4),
    positive_env("MSSQL_MAX_PENDING_REQUESTS", 64),
)


async def run_blocking(function: Callable[..., T], *args: Any) -> T:
    return await _limiter.run(function, *args)


def fetch_bounded(cursor: Any, columns: list[str]) -> list[Any]:
    """Fetch incrementally and reject oversized results, never silently truncate.

    Byte accounting uses canonical JSON plus legacy cell sizes. This is a data
    budget, not an RSS cap: Python objects, encoders and the driver add overhead,
    and one large SQL value must still be allocated by the driver first.
    """
    max_rows = positive_env("MSSQL_MAX_RESULT_ROWS", 100_000)
    max_bytes = positive_env("MSSQL_MAX_RESULT_BYTES", 64 * 1024 * 1024)
    size = len(serialize_json(columns).encode("utf-8"))
    if size > max_bytes:
        raise ValueError(
            "Query result exceeds MSSQL_MAX_RESULT_BYTES; narrow the query"
        )
    rows: list[Any] = []
    while True:
        batch = cursor.fetchmany(min(128, max_rows - len(rows) + 1))
        if not batch:
            return rows
        for row in batch:
            if len(rows) >= max_rows:
                raise ValueError(
                    "Query result exceeds MSSQL_MAX_RESULT_ROWS; narrow the query"
                )
            normalized = [normalize_value(value) for value in row]
            json_bytes = len(serialize_json(normalized).encode("utf-8"))
            legacy_bytes = sum(len(str(value).encode("utf-8")) for value in row) + len(
                row
            )
            size += max(json_bytes, legacy_bytes) + 1
            if size > max_bytes:
                raise ValueError(
                    "Query result exceeds MSSQL_MAX_RESULT_BYTES; narrow the query"
                )
            rows.append(row)

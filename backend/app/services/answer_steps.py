"""The steps taken while an answer is prepared, kept for the chat and streamed while they happen."""

import asyncio
from collections.abc import Callable
from typing import Any


class StepLog:
    """Collects steps in order. A sink receives each step as soon as it is recorded."""

    def __init__(self, sink: Callable[[dict[str, Any]], None] | None = None) -> None:
        self.steps: list[dict[str, Any]] = []
        self._sink = sink
        self._loop = asyncio.get_running_loop()

    def add(
        self,
        title: str,
        detail: str = "",
        status: str = "done",
        code: str | None = None,
        language: str | None = None,
        duration_ms: int | None = None,
    ) -> None:
        self._record(
            {
                "title": title,
                "detail": detail,
                "status": status,
                "code": code,
                "language": language,
                "duration_ms": duration_ms,
            }
        )

    def from_thread(self, step: dict[str, Any]) -> None:
        """Record a step made by a worker thread, in order with the steps of the event loop."""
        self._loop.call_soon_threadsafe(self._record, step)

    def _record(self, step: dict[str, Any]) -> None:
        self.steps.append(step)
        if self._sink is not None:
            self._sink(step)

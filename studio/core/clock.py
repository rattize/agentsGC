"""Time sources.

Tests never depend on wall-clock time: Core and Runtime accept a :class:`Clock`.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime: ...

    def monotonic(self) -> float: ...


class SystemClock:
    """UTC wall clock plus the process monotonic clock."""

    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic(self) -> float:
        return time.monotonic()


class FakeClock:
    """Controllable clock for tests and fixtures."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 12, 14, tzinfo=UTC)
        self._monotonic = 0.0

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._monotonic

    def advance(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("clock cannot move backwards")
        self._monotonic += seconds
        self._now = self._now + timedelta(seconds=seconds)


def format_timestamp(value: datetime) -> str:
    """RFC 3339 UTC with a trailing ``Z`` as required by the API contract."""
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)

"""In-memory admission rate limiting.

Security limits are process-local: a single Core instance owns the store, and
restarts intentionally reset short-lived windows.
"""

from __future__ import annotations

from collections import defaultdict, deque
from threading import Lock

from studio.core.clock import Clock

WINDOW_SECONDS = 60.0


class RateLimiter:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._events: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._lock = Lock()

    def _prune(self, events: deque[float], now: float) -> None:
        cutoff = now - WINDOW_SECONDS
        while events and events[0] <= cutoff:
            events.popleft()

    def check(self, bucket: str, subject: str, limit: int) -> float | None:
        """Record one event and return a retry delay when the limit is hit.

        Returns ``None`` when the request is admitted.  The caller must not
        retry the call: a rejected request does not consume a slot.
        """
        with self._lock:
            now = self._clock.monotonic()
            events = self._events[(bucket, subject)]
            self._prune(events, now)
            if len(events) >= limit:
                retry_after = WINDOW_SECONDS - (now - events[0])
                return max(1.0, retry_after)
            events.append(now)
        return None

    def reset(self) -> None:
        with self._lock:
            self._events.clear()

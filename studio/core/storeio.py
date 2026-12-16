"""Shared tracker for store-mutating work that outlives its coroutine.

``asyncio.to_thread``/``run_in_executor`` cannot be cancelled: a cancelled task
leaves its OS thread running.  Deleting a staging tree while a ``collect`` or
``private_inputs`` copy for the same fence is still reading it would corrupt the
store, so the cleanup is deferred until the I/O really ends.  The success
publication and the asset import are tracked under the same fence/key, so a
staging tree or upload temp is only removed after the copy *and* the
publication/import ended.

The tracker is owned by the composition root (:attr:`Container.store_io`) and
shared by the dispatcher and REST operations that can outlive a request. That lets
``Dispatcher.close`` (and therefore the ASGI lifespan) keep the data-root lock
until the tracked worker threads finished, so the next owner never observes a
half-written staging tree, object, upload temp or uncommitted publication.

Public interface (also the QA seam):

* ``await run(key, func, *args, **kwargs)`` -- run one store-mutating call in a
  worker thread and track it; the worker future is shielded from the awaiting
  task's cancellation, so the tracker observes the real completion.
* ``cleanup(key, cleanup=None)`` -- remove ``key``'s staging tree (and run the
  optional extra cleanup callable) now, or defer both while I/O for ``key`` is
  still in flight.
* ``await cleanup_fence(key)`` -- wait for the fence's I/O, then run tracked
  cleanup off the event loop. A failed cleanup stays pending for a later tick.
* ``flush()`` -- run every deferred cleanup whose I/O has ended.
* ``await wait(timeout)`` -- wait for tracked I/O; ``None`` waits until every
  worker really finished, a bounded call returns ``False`` on timeout.
* ``inflight`` -- number of tracked calls still running.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - typing only
    from studio.storage.objects import ObjectStore

logger = logging.getLogger("studio.storeio")

#: Namespace for per-upload tracker keys.
IMPORT_IO = "assets:import"


class StoreIO:
    """Track in-flight store I/O per fence (and for reserved dispatcher keys)."""

    def __init__(self, objects: ObjectStore) -> None:
        self._objects = objects
        self._inflight: dict[str, int] = {}
        self._fence_idle: dict[str, asyncio.Event] = {}
        self._pending_cleanup: set[str] = set()
        self._deferred: set[str] = set()
        self._callbacks: dict[str, list[Callable[[], None]]] = {}
        self._idle = asyncio.Event()
        self._idle.set()

    @property
    def inflight(self) -> int:
        return sum(self._inflight.values())

    @property
    def pending_cleanup(self) -> frozenset[str]:
        return frozenset(self._pending_cleanup)

    def require_cleanup(self, fence: str) -> None:
        self._pending_cleanup.add(fence)

    async def run(
        self,
        fence: str,
        func: Callable[..., Any],
        /,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Run one store-mutating call in a worker thread and track it.

        The worker future is shielded from the awaiting task's cancellation, so
        the tracker observes the real completion instead of the (earlier)
        cancellation of the coroutine.
        """
        return await asyncio.shield(self.start(fence, func, *args, **kwargs))

    def start(
        self, fence: str, func: Callable[..., Any], /, *args: Any, **kwargs: Any
    ) -> asyncio.Future[Any]:
        """Register I/O immediately, including at a cancelled response's boundary."""
        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(None, functools.partial(func, *args, **kwargs))
        if fence not in self._inflight:
            self._fence_idle[fence] = asyncio.Event()
        self._inflight[fence] = self._inflight.get(fence, 0) + 1
        self._idle.clear()
        future.add_done_callback(functools.partial(self._finished, fence))
        return future

    def _finished(self, fence: str, future: asyncio.Future[Any]) -> None:
        # Retrieve the outcome: a cancelled caller no longer observes it and
        # the event loop must not log an unretrieved exception.
        try:
            future.exception()
        except BaseException:
            pass
        remaining = self._inflight.get(fence, 1) - 1
        if remaining > 0:
            self._inflight[fence] = remaining
        else:
            self._inflight.pop(fence, None)
            idle = self._fence_idle.pop(fence)
            if fence in self._deferred:
                self._clean(fence)
            idle.set()
        if not self._inflight:
            self._idle.set()

    def cleanup(
        self,
        fence: str,
        cleanup: Callable[[], None] | None = None,
    ) -> None:
        """Remove the staging tree, or defer while I/O for it is in flight.

        ``cleanup`` is an optional extra step (for example discarding the
        upload temp of an import) that runs at the same point: immediately when
        the key is idle, or after its last tracked call really ended.
        """
        if cleanup is not None:
            self._callbacks.setdefault(fence, []).append(cleanup)
        if self._inflight.get(fence):
            self._deferred.add(fence)
            return
        self._clean(fence)

    def _clean(self, fence: str) -> None:
        self._deferred.discard(fence)
        try:
            self._cleanup_staging(fence)
        except Exception:
            logger.error("staging cleanup failed code=INTERNAL")
        for callback in self._callbacks.pop(fence, ()):
            try:
                callback()
            except Exception:  # pragma: no cover - defensive, sanitised
                logger.error("deferred cleanup failed code=INTERNAL")

    async def cleanup_fence(self, fence: str) -> None:
        """Wait for this fence's writers, then track its cleanup off-loop."""
        while (idle := self._fence_idle.get(fence)) is not None:
            await idle.wait()
        try:
            await self.run(fence, self._objects.cleanup_staging, fence)
        except Exception:
            self.require_cleanup(fence)
            raise
        else:
            self._pending_cleanup.discard(fence)

    def _cleanup_staging(self, fence: str) -> None:
        try:
            self._objects.cleanup_staging(fence)
        except Exception:
            self.require_cleanup(fence)
            raise
        else:
            self._pending_cleanup.discard(fence)

    def flush(self) -> None:
        """Run every deferred cleanup whose I/O has ended."""
        for fence in sorted(self._deferred):
            if not self._inflight.get(fence):
                self._clean(fence)

    async def wait(self, timeout: float | None) -> bool:
        """Wait for tracked I/O, optionally bounded by ``timeout``.

        ``None`` waits until every tracked worker really finished: the data
        root must not be handed to the next owner while a store write is still
        running.  A bounded call returns ``False`` when the grace expired with
        I/O still running; the caller must not release the store lock then.
        """
        try:
            async with asyncio.timeout(timeout):
                while self._inflight:
                    await self._idle.wait()
        except TimeoutError:
            return False
        self.flush()
        return True

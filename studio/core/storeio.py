"""Shared tracker for store-mutating work that outlives its coroutine.

``asyncio.to_thread``/``run_in_executor`` cannot be cancelled: a cancelled task
leaves its OS thread running.  Deleting a staging tree while a ``collect`` or
``private_inputs`` copy for the same fence is still reading it would corrupt the
store, so the cleanup is deferred until the I/O really ends.  The success
publication and the asset import are tracked under the same fence/key, so a
staging tree or upload temp is only removed after the copy *and* the
publication/import ended.

Cleanup itself runs in a worker thread and is tracked like any other store I/O.
A failed cleanup keeps its operation-specific callbacks (for example the upload
temp discard) and remains in ``pending_cleanup`` so the dispatcher can retry it
on a later tick without touching another operation's files.

The tracker is owned by the composition root (:attr:`Container.store_io`) and
shared by the dispatcher and REST operations that can outlive a request. That lets
``Dispatcher.close`` (and therefore the ASGI lifespan) keep the data-root lock
until the tracked worker threads finished, so the next owner never observes a
half-written staging tree, object, upload temp or uncommitted publication.

Public interface (also the QA seam):

* ``await run(key, func, *args, **kwargs)`` -- run one store-mutating call in a
  worker thread and track it; the worker future is shielded from the awaiting
  task's cancellation, so the tracker observes the real completion.
* ``cleanup(key, cleanup=None)`` -- schedule removal of ``key``'s staging tree
  (and the optional extra cleanup callable) off the event loop now, or defer
  both while I/O for ``key`` is still in flight.
* ``await cleanup_key(key, cleanup=None)`` -- wait for the key's I/O and run
  one tracked cleanup pass off the event loop, retaining failures for retry.
* ``await cleanup_fence(key)`` -- the dispatcher variant that raises if the
  cleanup pass failed; the failed key stays pending for a later tick.
* ``flush()`` -- schedule every deferred cleanup whose I/O has ended.
* ``await wait(timeout)`` -- wait for tracked I/O and deferred cleanups;
  ``None`` waits until every worker really finished, a bounded call returns
  ``False`` on timeout.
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
        self._cleanup_running: dict[str, asyncio.Future[Any]] = {}
        self._cleanup_waiters: dict[str, int] = {}
        self._cleanup_generation: dict[str, int] = {}
        self._last_cleanup_result: dict[
            str, tuple[Exception | None, list[tuple[int, Exception]]]
        ] = {}
        self._idle = asyncio.Event()
        self._idle.set()

    @property
    def inflight(self) -> int:
        return sum(self._inflight.values())

    @property
    def pending_cleanup(self) -> frozenset[str]:
        return frozenset(self._pending_cleanup)

    def has_inflight(self, key: str) -> bool:
        return bool(self._inflight.get(key)) or key in self._cleanup_running

    def require_cleanup(self, fence: str) -> None:
        self._pending_cleanup.add(fence)

    def register_cleanup(
        self, key: str, cleanup: Callable[[], None] | None = None
    ) -> None:
        """Keep a recovered operation pending for the next tracked retry."""
        self._pending_cleanup.add(key)
        if cleanup is not None:
            self._callbacks.setdefault(key, []).append(cleanup)

    def _begin_inflight(self, key: str) -> None:
        if key not in self._inflight:
            self._fence_idle.setdefault(key, asyncio.Event())
            self._idle.clear()
            self._inflight[key] = 1
        else:
            self._inflight[key] += 1

    def _finish_inflight(self, key: str) -> None:
        remaining = self._inflight.get(key, 1) - 1
        if remaining > 0:
            self._inflight[key] = remaining
            return
        self._inflight.pop(key, None)
        if key in self._deferred:
            self._deferred.discard(key)
            self._start_cleanup(key)
            if key in self._inflight:
                return
        idle = self._fence_idle.pop(key, None)
        if idle is not None:
            idle.set()
        if not self._inflight:
            self._idle.set()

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
        self._begin_inflight(fence)
        try:
            future = loop.run_in_executor(None, functools.partial(func, *args, **kwargs))
        except BaseException:
            self._finish_inflight(fence)
            raise
        future.add_done_callback(functools.partial(self._finished, fence))
        return future

    def _finished(self, fence: str, future: asyncio.Future[Any]) -> None:
        # Retrieve the outcome: a cancelled caller no longer observes it and
        # the event loop must not log an unretrieved exception.
        try:
            future.exception()
        except BaseException:
            pass
        self._finish_inflight(fence)

    def cleanup(
        self,
        fence: str,
        cleanup: Callable[[], None] | None = None,
    ) -> None:
        """Remove the staging tree, or defer while I/O for it is in flight.

        ``cleanup`` is an optional extra step (for example discarding the
        upload temp of an import) that runs at the same point: immediately when
        the key is idle, or after its last tracked call really ended.  The
        actual filesystem work happens in a worker thread and is tracked so a
        shutdown never hands off the root while it is still running.
        """
        if cleanup is not None:
            self._callbacks.setdefault(fence, []).append(cleanup)
        if self.has_inflight(fence):
            self._deferred.add(fence)
            return
        self._start_cleanup(fence)

    def _cleanup_sync(
        self, key: str, callbacks: list[Callable[[], None]]
    ) -> tuple[Exception | None, list[tuple[int, Exception]]]:
        staging_error: Exception | None = None
        try:
            self._objects.cleanup_staging(key)
        except Exception as exc:  # sanitised by the caller
            staging_error = exc
        failed: list[tuple[int, Exception]] = []
        for index, callback in enumerate(callbacks):
            try:
                callback()
            except Exception as exc:
                failed.append((index, exc))
        return staging_error, failed

    def _start_cleanup(self, key: str) -> asyncio.Future[Any]:
        loop = asyncio.get_running_loop()
        running = self._cleanup_running.get(key)
        if running is not None:
            self._deferred.add(key)
            return running
        callbacks = list(self._callbacks.get(key, ()))
        result: asyncio.Future[Any] = loop.create_future()
        self._cleanup_running[key] = result
        self._begin_inflight(key)
        try:
            worker = loop.run_in_executor(
                None, self._cleanup_sync, key, callbacks
            )
        except BaseException:
            self._cleanup_running.pop(key, None)
            if not result.done():
                result.set_result((None, []))
            self._finish_inflight(key)
            raise

        def completed(future: asyncio.Future[Any]) -> None:
            try:
                staging_error, failed = future.result()
            except BaseException as exc:
                staging_error, failed = exc, []
            current = list(self._callbacks.get(key, ()))
            snapshot = current[: len(callbacks)]
            failed_indices = {index for index, _ in failed}
            kept = [
                callback
                for index, callback in enumerate(snapshot)
                if index in failed_indices
            ]
            kept.extend(current[len(callbacks):])
            if kept:
                self._callbacks[key] = kept
            else:
                self._callbacks.pop(key, None)
            if staging_error is None and not kept:
                self._pending_cleanup.discard(key)
            else:
                self._pending_cleanup.add(key)
            self._cleanup_running.pop(key, None)
            if self._cleanup_waiters.get(key):
                # Only retain a generation/result while a cleanup_fence caller
                # is actually waiting to consume it.  Completed one-off
                # operations (for example per-upload keys) retain no history.
                self._cleanup_generation[key] = self._cleanup_generation.get(key, 0) + 1
                self._last_cleanup_result[key] = (staging_error, failed)
            else:
                self._cleanup_generation.pop(key, None)
                self._last_cleanup_result.pop(key, None)
            if not result.done():
                result.set_result((staging_error, failed))
            self._finish_inflight(key)

        worker.add_done_callback(completed)
        return result

    async def cleanup_key(
        self, key: str, cleanup: Callable[[], None] | None = None
    ) -> None:
        """Wait for the key's writers, then run one tracked cleanup pass.

        Cleanup errors are retained in ``pending_cleanup`` (with their
        callbacks) for the dispatcher to retry; this method itself does not
        raise for a failed unlink.  Cancellation of the awaiting task does not
        cancel the worker cleanup: the result future resolves when the real
        worker finishes and remains tracked for shutdown.
        """
        if cleanup is not None:
            self._callbacks.setdefault(key, []).append(cleanup)
        while (idle := self._fence_idle.get(key)) is not None:
            await idle.wait()
        result = self._start_cleanup(key)
        await asyncio.shield(result)

    async def cleanup_fence(self, fence: str) -> None:
        """Wait for this fence's writers, then track its cleanup off-loop."""
        self._cleanup_waiters[fence] = self._cleanup_waiters.get(fence, 0) + 1
        before = self._cleanup_generation.get(fence, 0)
        try:
            while (idle := self._fence_idle.get(fence)) is not None:
                await idle.wait()
            if self._cleanup_generation.get(fence, 0) != before:
                # A deferred/existing cleanup pass finished while we waited;
                # use its result instead of running a duplicate pass.
                staging_error, failed = self._last_cleanup_result.get(
                    fence, (None, [])
                )
            else:
                result = self._start_cleanup(fence)
                staging_error, failed = await asyncio.shield(result)
            if staging_error is not None:
                self._pending_cleanup.add(fence)
                raise staging_error
            if failed:
                self._pending_cleanup.add(fence)
                raise failed[0][1]
        finally:
            remaining = self._cleanup_waiters.get(fence, 1) - 1
            if remaining > 0:
                self._cleanup_waiters[fence] = remaining
            else:
                self._cleanup_waiters.pop(fence, None)
                self._cleanup_generation.pop(fence, None)
                self._last_cleanup_result.pop(fence, None)

    def flush(self) -> None:
        """Schedule every deferred cleanup whose I/O has ended."""
        for fence in sorted(self._deferred):
            if not self.has_inflight(fence):
                self._deferred.discard(fence)
                try:
                    self._start_cleanup(fence)
                except RuntimeError:  # pragma: no cover - no running loop
                    self._deferred.add(fence)

    async def wait(self, timeout: float | None) -> bool:
        """Wait for tracked I/O and deferred cleanups, optionally bounded.

        ``None`` waits until every tracked worker really finished: the data
        root must not be handed to the next owner while a store write or
        cleanup is still running.  A bounded call returns ``False`` when the
        grace expired with work still running; the caller must not release the
        store lock then.
        """
        try:
            async with asyncio.timeout(timeout):
                while True:
                    if self._deferred and not self._inflight:
                        self.flush()
                    if not self._inflight:
                        break
                    await self._idle.wait()
        except TimeoutError:
            return False
        return True

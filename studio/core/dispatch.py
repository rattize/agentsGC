"""Single scheduling loop and per-job execution task.

The dispatcher owns lane admission, claims, progress fencing, cancellation and
artifact publication.  It never performs inference itself: the frozen
``Runtime`` boundary does, and every durable decision goes through
``JobRepository``/``AssetRepository`` in a short transaction.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
import sqlite3
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from studio.contracts.runtime import Progress, Result, RuntimeFault
from studio.core.assets import ArtifactInvalid, CommitConflict
from studio.core.db import CommitExpired, is_busy_error
from studio.core.jobs import Claim
from studio.storage.objects import ObjectStore, StorageError

if TYPE_CHECKING:  # pragma: no cover - typing only
    from studio.core.container import Container

logger = logging.getLogger("studio.dispatch")

#: Every declared lane.  Scheduling order is ``CPU_LANES`` first, then the GPU
#: lane in its own background tick.
LANES = ("gpu", "cpu", "remote")
#: Lanes scheduled synchronously in one tick.  The GPU lane runs in its own
#: background tick so a held stop or slow observation cannot block them (T05).
CPU_LANES = ("cpu", "remote")
KNOWN_FAULTS = frozenset(
    {
        "MODEL_UNAVAILABLE",
        "INVALID_INPUT",
        "CONFLICT",
        "TIMEOUT",
        "GPU_OOM",
        "WORKER_CRASH",
        "UPSTREAM_ERROR",
        "UPSTREAM_UNKNOWN",
        "ARTIFACT_INVALID",
        "CLEANUP_UNVERIFIED",
        "CANCELLED",
        "INTERNAL",
        "DISK_FULL",
    }
)
WAIT_REASONS = frozenset(
    {"gpu_offline", "gpu_external", "gpu_thermal", "gpu_quarantined", "gpu_memory"}
)
#: Reserved tracker keys for store work that is not tied to one staging fence.
#: They keep the wait-deadline write and a lane claim inside the same
#: shutdown-visible I/O tracker as collection, private inputs and publication.
TICK_IO = "dispatch:tick"
CLAIM_IO = "dispatch:claim"
RECOVERY_IO = "dispatch:gpu-recovery"


class _FenceIO:
    """Track in-flight store I/O per staging fence (and for the dispatcher).

    ``asyncio.to_thread`` cannot be cancelled: a cancelled task leaves its OS
    thread running.  Deleting a staging tree while a ``collect`` or
    ``private_inputs`` copy for the same fence is still reading it would corrupt
    the store, so the cleanup is deferred until the I/O really ends.  The
    success-publication transaction is tracked under the same fence key, so a
    staging tree is only removed after the copy *and* the publication ended.

    The tracker also lets ``Dispatcher.close`` keep the data-root lock until the
    tracked worker threads finished, so the next owner never observes a
    half-written staging tree, object or uncommitted publication.  The
    dispatcher's own database writes (wait-deadline expiry, lane claims) use
    reserved keys (:data:`TICK_IO`, :data:`CLAIM_IO`) for the same reason.
    """

    def __init__(self, objects: ObjectStore) -> None:
        self._objects = objects
        self._inflight: dict[str, int] = {}
        self._deferred: set[str] = set()
        self._idle = asyncio.Event()
        self._idle.set()

    @property
    def inflight(self) -> int:
        return sum(self._inflight.values())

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
        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(None, functools.partial(func, *args, **kwargs))
        self._inflight[fence] = self._inflight.get(fence, 0) + 1
        self._idle.clear()
        future.add_done_callback(functools.partial(self._finished, fence))
        return await asyncio.shield(future)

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
        if not self._inflight:
            if self._deferred:
                self.flush()
            self._idle.set()

    def cleanup(self, fence: str) -> None:
        """Remove the staging tree, or defer while I/O for it is in flight."""
        if self._inflight.get(fence):
            self._deferred.add(fence)
            return
        self._clean(fence)

    def _clean(self, fence: str) -> None:
        self._deferred.discard(fence)
        try:
            self._objects.cleanup_staging(fence)
        except Exception:  # pragma: no cover - defensive, sanitised
            logger.error("staging cleanup failed code=INTERNAL")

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
        if not self._inflight:
            self.flush()
            return True
        if timeout is None:
            await self._idle.wait()
        else:
            try:
                await asyncio.wait_for(self._idle.wait(), timeout=max(0.0, timeout))
            except TimeoutError:
                return False
        self.flush()
        return True


class Dispatcher:
    def __init__(
        self,
        container: "Container",
        *,
        tick_seconds: float = 1.0,
        cancel_grace_seconds: float = 10.0,
    ) -> None:
        self.container = container
        self.tick_seconds = tick_seconds
        self.cancel_grace_seconds = cancel_grace_seconds
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._loop: asyncio.Task[Any] | None = None
        self._wake = asyncio.Event()
        self._closed = False
        self._gpu_quarantined = False
        # Jobs whose cleanup could not be verified keep their slot assigned
        # until Runtime proves recovery.
        self._quarantined_jobs: set[str] = set()
        # Per-job cancellation handlers run in their own tasks so a held GPU
        # stop never blocks the CPU lane.
        self._cancel_tasks: dict[str, asyncio.Task[Any]] = {}
        # The GPU gate refresh and GPU lane scheduling run in the background for
        # the same reason.
        self._gpu_task: asyncio.Task[Any] | None = None
        self._io = _FenceIO(container.objects)

    # -- lifecycle ------------------------------------------------------
    def start(self) -> None:
        if self._loop is not None and not self._loop.done():
            return
        self._closed = False
        self._loop = asyncio.create_task(self._run(), name="dispatcher")

    async def close(self) -> None:
        self._closed = True
        self._wake.set()
        if self._loop is not None:
            self._loop.cancel()
            try:
                await self._loop
            except (asyncio.CancelledError, Exception):  # noqa: B014 - shutdown is best effort
                pass
            self._loop = None
        pending: list[asyncio.Task[Any]] = []
        gpu = self._gpu_task
        self._gpu_task = None
        if gpu is not None:
            gpu.cancel()
            pending.append(gpu)
        for task in list(self._cancel_tasks.values()):
            task.cancel()
            pending.append(task)
        for task in list(self._tasks.values()):
            task.cancel()
            pending.append(task)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._tasks.clear()
        self._cancel_tasks.clear()
        # Worker threads cannot be cancelled: keep the data-root lock until the
        # tracked store I/O really finished.  The cancel grace bounds the first
        # wait only; a writer that is still running after it must not lose the
        # store, so shutdown keeps waiting for the real I/O to end (a timed-out
        # wait must never lead to releasing ownership underneath it).
        if not await self._io.wait(self.cancel_grace_seconds):
            # Sanitised: no path, SQL, prompt or exception text.
            logger.warning("shutdown waiting for store I/O code=SHUTDOWN_IO_WAIT")
            await self._io.wait(None)

    @property
    def running(self) -> bool:
        return self._loop is not None and not self._loop.done()

    def wake(self) -> None:
        self._wake.set()

    async def _run(self) -> None:
        while not self._closed:
            try:
                await self.tick()
            except asyncio.CancelledError:  # pragma: no cover - shutdown
                raise
            except Exception:  # pragma: no cover - defensive
                # Sanitised: never log the exception text, prompts or paths.
                logger.error("dispatch tick failed code=INTERNAL")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.tick_seconds)
            except TimeoutError:
                pass
            self._wake.clear()

    # -- one scheduling pass -------------------------------------------
    async def tick(self) -> None:
        """One non-blocking scheduling pass.

        CPU/remote work is scheduled before any GPU-only wait, cancellation
        handlers run as their own tasks, and the GPU gate refresh plus GPU lane
        scheduling happen in a background tick.  A held GPU stop or a slow
        ``runtime.status()`` therefore never blocks CPU claim, execution,
        completion or cancellation (T05).
        """
        if self._closed:
            return
        expired = await self._expire_wait_deadlines()
        for job_id in expired:
            logger.info("job %s failed RESOURCE_WAIT_EXPIRED", job_id)
        self._start_cancellations()
        for lane in CPU_LANES:
            await self._schedule_lane(lane)
        self._start_gpu_tick()

    async def _expire_wait_deadlines(self) -> list[str]:
        """Run the wait-deadline write off the event loop (U06).

        The expiry opens a write transaction, so a contended SQLite writer
        would otherwise stall every API request that shares this loop.  It is
        tracked by ``_io`` so shutdown does not hand the data root to the next
        owner while it is still in flight.
        """
        try:
            return await self._io.run(
                TICK_IO,
                self.container.jobs.expire_wait_deadlines,
                self.container.clock.now(),
            )
        except sqlite3.OperationalError as exc:
            if not is_busy_error(exc):
                raise
            # A busy writer is transient: keep the tick alive and retry on the
            # next one.  Sanitised: no SQL, path or exception text.
            logger.info("wait-deadline expiry deferred code=DB_BUSY")
            return []

    async def drain(self) -> None:
        """Await every execution, cancellation and GPU-tick task so far.

        Test/helper entry point; the production loop keeps ticking instead.
        """
        while True:
            pending = [*self._tasks.values(), *self._cancel_tasks.values()]
            gpu = self._gpu_task
            if gpu is not None and not gpu.done():
                pending.append(gpu)
            if not pending:
                return
            await asyncio.gather(*pending, return_exceptions=True)
            # ``gather`` on an already-finished task does not yield, so the
            # done callbacks that retire entries would never run and the loop
            # would spin forever.
            await asyncio.sleep(0)

    wait_idle = drain

    def _start_gpu_tick(self) -> None:
        if self._closed:
            return
        current = self._gpu_task
        if current is not None and not current.done():
            return
        task = asyncio.create_task(self._gpu_tick(), name="dispatcher-gpu")
        self._gpu_task = task
        task.add_done_callback(self._forget_gpu)

    def _forget_gpu(self, task: asyncio.Task[Any]) -> None:
        if self._gpu_task is task:
            self._gpu_task = None

    async def _gpu_tick(self) -> None:
        try:
            await self._refresh_gpu_gate()
            await self._schedule_lane("gpu")
        except asyncio.CancelledError:  # pragma: no cover - shutdown
            raise
        except Exception:  # pragma: no cover - defensive, sanitised
            logger.error("gpu tick failed code=INTERNAL")

    def _start_cancellations(self) -> None:
        if self._closed:
            return
        for item in self.container.jobs.cancelling_jobs():
            job_id = str(item["id"])
            fence = str(item["fence"])
            if fence in self._cancel_tasks:
                continue
            task = asyncio.create_task(
                self._cancel_job(job_id, fence), name=f"cancel-{job_id}"
            )
            self._cancel_tasks[fence] = task
            task.add_done_callback(self._forget_cancel(fence))

    def _forget_cancel(self, fence: str):
        def callback(task: asyncio.Task[Any]) -> None:
            if self._cancel_tasks.get(fence) is task:
                self._cancel_tasks.pop(fence, None)

        return callback

    async def _refresh_gpu_gate(self) -> None:
        if self.container.runtime_degraded:
            self._gpu_quarantined = True
            return
        try:
            status = await self.container.runtime.status()
        except Exception:
            self._gpu_quarantined = True
            return
        state = str(status.get("state", ""))
        if state == "QUARANTINED":
            self._gpu_quarantined = True
        elif self._gpu_quarantined and state in ("IDLE", "RESIDENT_IDLE"):
            self._gpu_quarantined = False
            # Runtime has proved recovery, so quarantined slots can be freed.
            # These are durable writes: keep them off the event loop like every
            # other tick write (U06).
            for job_id in sorted(self._quarantined_jobs):
                await self._io.run(
                    RECOVERY_IO, self.container.jobs.release_slot, job_id
                )
            self._quarantined_jobs.clear()
            await self._io.run(RECOVERY_IO, self.container.jobs.audit, "gpu_recovered")

    async def _schedule_lane(self, lane: str) -> None:
        if lane == "gpu" and self._gpu_quarantined:
            return
        try:
            slots = self.container.jobs.free_slots(lane)
        except sqlite3.OperationalError as exc:
            if not is_busy_error(exc):
                raise
            logger.info("lane scheduling deferred lane=%s code=DB_BUSY", lane)
            return
        for slot_id in slots:
            if self._closed or (lane == "gpu" and self._gpu_quarantined):
                return
            try:
                claim = await self._io.run(
                    f"{CLAIM_IO}:{lane}",
                    self.container.jobs.claim,
                    lane,
                    slot_id,
                    update_policy=(lane != "gpu"),
                )
            except sqlite3.OperationalError as exc:
                if not is_busy_error(exc):
                    raise
                # Another lane (or the publication CAS) owns the writer lock.
                # Do not abort the tick: the slot is retried on the next one.
                logger.info("lane claim deferred lane=%s code=DB_BUSY", lane)
                return
            if claim is None:
                return
            await self._after_claim(claim)
            if self._expired(claim):
                await self._expire(claim, started=False)
                return
            try:
                plan = await self._io.run(
                    claim.fence, self.container.jobs.build_plan, claim
                )
            except asyncio.CancelledError:  # pragma: no cover - shutdown
                # Preparation may still be writing staging/private inputs in a
                # worker thread; the tracker defers the removal until it ends.
                self._io.cleanup(claim.fence)
                raise
            except RuntimeFault as fault:
                self._io.cleanup(claim.fence)
                code = fault.code if fault.code in KNOWN_FAULTS else "INTERNAL"
                self.container.jobs.fail(
                    claim.job_id,
                    claim.fence,
                    code,
                    fault.public_message or "The job could not be prepared",
                )
                continue
            except Exception:
                self._io.cleanup(claim.fence)
                self.container.jobs.fail(
                    claim.job_id, claim.fence, "INTERNAL", "The job could not be prepared"
                )
                continue
            await self._after_plan(claim, plan)
            if self._expired(claim):
                self._io.cleanup(claim.fence)
                await self._expire(claim, started=False)
                return
            if lane == "gpu":
                try:
                    reason = await asyncio.wait_for(
                        self.container.runtime.admit(plan),
                        timeout=self._remaining(claim),
                    )
                except TimeoutError:
                    self._io.cleanup(claim.fence)
                    await self._expire(claim, started=False)
                    return
                except RuntimeFault as fault:
                    self._io.cleanup(claim.fence)
                    if fault.code == "CLEANUP_UNVERIFIED":
                        self._enter_quarantine()
                        self.container.jobs.fail(
                            claim.job_id,
                            claim.fence,
                            "CLEANUP_UNVERIFIED",
                            fault.public_message,
                            release_slot=False,
                            allow_cancelling=True,
                        )
                        self._quarantined_jobs.add(claim.job_id)
                    else:
                        self.container.jobs.requeue(claim.job_id, claim.fence, "gpu_offline")
                    return
                except Exception:
                    self._io.cleanup(claim.fence)
                    self.container.jobs.requeue(claim.job_id, claim.fence, "gpu_offline")
                    return
                if reason is not None:
                    self._io.cleanup(claim.fence)
                    wait_reason = str(reason)
                    if wait_reason not in WAIT_REASONS:
                        wait_reason = "gpu_offline"
                    self.container.jobs.requeue(claim.job_id, claim.fence, wait_reason)
                    return
                await self._after_admit(claim, plan)
                if self._expired(claim):
                    self._io.cleanup(claim.fence)
                    await self._expire(claim, started=False)
                    return
                self.container.jobs.note_claim(claim.job_id, lane)
            task = asyncio.create_task(
                self._execute(claim, plan), name=f"job-{claim.job_id}"
            )
            self._tasks[claim.fence] = task
            task.add_done_callback(self._forget(claim.fence))
            if lane == "gpu":
                return

    # -- deadline helpers ----------------------------------------------
    def _remaining(self, claim: Claim) -> float:
        remaining = claim.remaining(self.container.clock.monotonic())
        return max(0.001, remaining)

    def _expired(self, claim: Claim) -> bool:
        return claim.expired(self.container.clock.monotonic())

    # -- test seams -----------------------------------------------------
    async def _after_claim(self, claim: Claim) -> None:
        """Barrier after the claim transaction, before preparation."""

    async def _after_plan(self, claim: Claim, plan) -> None:
        """Barrier after preparation, before admission."""

    async def _after_admit(self, claim: Claim, plan) -> None:
        """Barrier after admission, before execution starts."""

    async def _after_execute(self, claim: Claim, result: Result) -> None:
        """Barrier after inference, before post-processing."""

    async def _after_placement(self, claim: Claim, collected) -> None:
        """Barrier after artifact placement, before the success CAS."""

    def _forget(self, fence: str):
        def callback(_: asyncio.Task[Any]) -> None:
            self._tasks.pop(fence, None)

        return callback

    # -- execution ------------------------------------------------------
    async def _execute(self, claim: Claim, plan) -> None:
        started = self.container.clock.monotonic()
        try:
            await self._execute_inner(claim, plan)
        except asyncio.CancelledError:  # pragma: no cover - shutdown
            raise
        except Exception:  # pragma: no cover - defensive
            # Sanitised: no exception text, prompts, credentials or paths.
            logger.error(
                "job execution failed job_id=%s code=INTERNAL elapsed=%.3f",
                claim.job_id,
                max(0.0, self.container.clock.monotonic() - started),
            )
            self.container.jobs.fail(
                claim.job_id, claim.fence, "INTERNAL", "The job failed unexpectedly"
            )
        finally:
            self._io.cleanup(claim.fence)

    async def _execute_inner(self, claim: Claim, plan) -> None:
        jobs = self.container.jobs
        if self._expired(claim):
            await self._expire(claim, started=False)
            return
        try:
            try:
                async with asyncio.timeout(self._remaining(claim)):
                    result: Result = await self.container.runtime.execute(
                        plan, self._emitter(claim.job_id, claim.fence)
                    )
            finally:
                # T04: a successful cold load observes the service's real
                # capability (for example the duration maximum).  Publish it
                # even when the following generate fails, times out or is
                # cancelled: the observation is independent of the outcome.
                # This is a registry refresh only: no HTTP and no unit action.
                await self._publish_observed_capability()
        except TimeoutError:
            await self._expire(claim, started=True)
            return
        except RuntimeFault as fault:
            # A runtime that withdrew admission on the latest sample carries an
            # internal wait reason; requeue instead of failing the job.
            wait_reason = getattr(fault, "wait_reason", None)
            if wait_reason in WAIT_REASONS:
                if not jobs.requeue(claim.job_id, claim.fence, str(wait_reason)):
                    if await asyncio.to_thread(jobs.state_of, claim.job_id) == "CANCELLING":
                        await self._finish_cancel(claim, already_stopped=True)
                return
            await self._fault(claim, fault)
            return
        except Exception:
            await self._fault(claim, RuntimeFault("INTERNAL", "The job failed"))
            return

        await self._after_execute(claim, result)
        if self._expired(claim):
            await self._expire(claim, started=True)
            return
        if await asyncio.to_thread(jobs.state_of, claim.job_id) == "CANCELLING":
            await self._finish_cancel(claim, already_stopped=True)
            return
        try:
            await asyncio.wait_for(
                self.container.runtime.finish(claim.fence, keep_warm=True),
                timeout=self._remaining(claim),
            )
        except TimeoutError:
            await self._expire(claim, started=True)
            return
        except Exception:
            await self._fault(
                claim, RuntimeFault("CLEANUP_UNVERIFIED", "The worker could not be released")
            )
            return
        if not await asyncio.to_thread(
            jobs.mark_post_processing, claim.job_id, claim.fence
        ):
            if await asyncio.to_thread(jobs.state_of, claim.job_id) == "CANCELLING":
                await self._finish_cancel(claim, already_stopped=True)
            return
        if self._expired(claim):
            await self._expire(claim, started=True)
            return
        try:
            # Collection and validation touch the filesystem; keep them off the
            # event loop so other lanes and cancellation are not stalled.  The
            # tracker defers the staging cleanup until this copy really ends.
            collected = await self._io.run(
                claim.fence,
                self.container.objects.collect,
                result.artifacts,
                plan.staging,
                job_id=claim.job_id,
            )
        except StorageError as exc:
            await self._fault(claim, RuntimeFault(exc.code, exc.public_message))
            return
        await self._after_placement(claim, collected)
        if self._expired(claim):
            self.container.objects.discard(collected)
            await self._expire(claim, started=True)
            return
        try:
            await self._before_commit(claim.job_id, claim.fence)
            # The deadline guards the success CAS: nothing may publish after
            # cancellation or expiry wins.
            if self._expired(claim):
                self.container.objects.discard(collected)
                await self._expire(claim, started=True)
                return
            # The success CAS is tracked store I/O: a writer thread that is
            # still committing when shutdown starts must finish before the data
            # root is handed to the next owner (U01).
            await self._io.run(
                claim.fence,
                self.container.assets.publish_success,
                job_id=claim.job_id,
                fence=claim.fence,
                result=result,
                collected=collected,
                deadline_monotonic=claim.deadline_monotonic,
            )
        except CommitExpired:
            # The claim deadline elapsed while the writer lock was contended.
            # Nothing was committed; discard the placed files and settle on the
            # existing TIMEOUT path (a persisted cancel still wins there).
            self.container.objects.discard(collected)
            await self._expire(claim, started=True)
            return
        except ArtifactInvalid:
            self.container.objects.discard(collected)
            await self._fault(
                claim, RuntimeFault("ARTIFACT_INVALID", "The artifacts are not valid")
            )
            return
        except CommitConflict:
            self.container.objects.discard(collected)
            await self._finish_cancel(claim, already_stopped=True)
            return
        except Exception:
            self.container.objects.discard(collected)
            await self._fault(
                claim, RuntimeFault("INTERNAL", "The artifacts could not be published")
            )
            return

        # T06: the successful CAS publishes through ``AssetRepository`` rather
        # than the generic terminal transition, so the per-fence progress
        # marker is cleared here explicitly.  A completed fence must not retain
        # an entry in the in-process progress map.
        self._clear_progress_marks(claim.job_id)

        # Confirm the durable commit so the warm worker's idle deadline starts
        # after publication rather than before it (GPU_LIFECYCLE idle rule).
        try:
            await self.container.runtime.finish(claim.fence, keep_warm=True)
        except RuntimeFault as fault:
            if fault.code == "CLEANUP_UNVERIFIED":
                self._enter_quarantine()
        except Exception:
            pass

    def _clear_progress_marks(self, job_id: str) -> None:
        """Drop the per-fence progress markers of a terminal job (T06).

        W4 exposes ``JobRepository.clear_progress_marks``; the private
        equivalent is used until that method is present so the dispatcher does
        not retain a completed fence's marker in either integration state.
        """
        jobs = self.container.jobs
        clear = getattr(jobs, "clear_progress_marks", None)
        if callable(clear):
            clear(job_id)
            return
        legacy = getattr(jobs, "_clear_progress_marks", None)
        if callable(legacy):
            legacy(job_id)

    async def _publish_observed_capability(self) -> None:
        """Publish the capability observed by the load that just succeeded (S06).

        ``Container.refresh_catalog()`` (G1) refreshes the registry from the
        adapters' current ``describe()`` and ``last_health`` without HTTP or
        unit actions.  Until that method exists on the composition root the
        dispatcher applies the same registry-only refresh itself, so a
        successful cold load's observed ``duration`` maximum/default reaches
        REST/MCP immediately instead of after a diagnostic
        ``GET /v1/backends``.
        """

        try:
            refresh = getattr(self.container, "refresh_catalog", None)
            if callable(refresh):
                outcome = refresh()
                if inspect.isawaitable(outcome):
                    await outcome
                return
            self._refresh_registry_from_adapters()
        except Exception:
            # A catalogue refresh must never fail an already successful job.
            # Sanitised: no adapter text, paths or credentials.
            logger.error("capability refresh failed code=INTERNAL")

    def _refresh_registry_from_adapters(self) -> None:
        """Registry-only fallback used while ``Container.refresh_catalog`` is absent.

        It mirrors the composition root's health refresh: re-read every
        adapter's declaration and its last probe result, then apply both to the
        advertised availability and capability schema.  Adapters without a
        ``last_health`` snapshot (the mock backends) keep the health already
        recorded by Core.
        """

        container = self.container
        container.registry.refresh(container.adapters)
        health: dict[str, str] = {}
        previous = dict(container.backend_health)
        for backend_id, adapter in container.adapters.items():
            snapshot = getattr(adapter, "last_health", None)
            status = snapshot.get("status") if isinstance(snapshot, Mapping) else None
            if status in ("ok", "degraded", "offline"):
                health[backend_id] = str(status)
            else:
                health[backend_id] = previous.get(backend_id, "ok")
        cold = {
            backend_id: container.cold_start_ready(backend_id)
            for backend_id in container.adapters
        }
        container.registry.apply_backend_health(health, cold_start_ready=cold)
        container.backend_health = health

    async def _before_commit(self, job_id: str, fence: str) -> None:
        """Test seam between artifact placement and the success CAS."""

    def _emitter(self, job_id: str, fence: str):
        async def emit(progress: Progress) -> None:
            await asyncio.to_thread(
                self.container.jobs.record_progress, job_id, fence, progress
            )

        return emit

    # -- failure and cancellation --------------------------------------
    async def _expire(self, claim: Claim, *, started: bool) -> None:
        """Stop a job whose claim deadline elapsed, then settle one terminal state."""
        jobs = self.container.jobs
        timeout_won = jobs.begin_timeout(claim.job_id, claim.fence)
        try:
            await self.container.runtime.cancel(claim.fence)
        except Exception:
            pass
        try:
            await asyncio.wait_for(
                self.container.runtime.finish(claim.fence, keep_warm=False),
                timeout=self.cancel_grace_seconds,
            )
        except Exception:
            self._enter_quarantine()
            jobs.fail(
                claim.job_id,
                claim.fence,
                "CLEANUP_UNVERIFIED",
                "The worker could not be stopped",
                release_slot=False,
                allow_cancelling=True,
            )
            self._quarantined_jobs.add(claim.job_id)
            return
        if timeout_won:
            jobs.fail_timeout(claim.job_id, claim.fence)
        else:
            # A user cancel was already persisted; it wins over the deadline.
            jobs.finish_cancelled(claim.job_id, claim.fence)

    async def _fault(self, claim: Claim, fault: RuntimeFault) -> None:
        jobs = self.container.jobs
        code = fault.code if fault.code in KNOWN_FAULTS else "INTERNAL"
        if code == "CANCELLED":
            jobs.begin_cancelling(claim.job_id, claim.fence)
            await self._finish_cancel(claim, already_stopped=True)
            return
        if code == "CLEANUP_UNVERIFIED":
            self._enter_quarantine()
            try:
                await self.container.runtime.finish(claim.fence, keep_warm=False)
            except Exception:
                pass
            jobs.fail(
                claim.job_id,
                claim.fence,
                code,
                fault.public_message or "The job failed",
                release_slot=False,
                allow_cancelling=True,
            )
            self._quarantined_jobs.add(claim.job_id)
            return
        try:
            await asyncio.wait_for(
                self.container.runtime.finish(claim.fence, keep_warm=False),
                timeout=self.cancel_grace_seconds,
            )
        except Exception:
            self._enter_quarantine()
            jobs.fail(
                claim.job_id,
                claim.fence,
                "CLEANUP_UNVERIFIED",
                "The worker could not be released",
                release_slot=False,
                allow_cancelling=True,
            )
            self._quarantined_jobs.add(claim.job_id)
            return
        if await asyncio.to_thread(jobs.state_of, claim.job_id) == "CANCELLING":
            # A user cancel that was persisted before this fault wins; only
            # CLEANUP_UNVERIFIED may override it.
            jobs.finish_cancelled(claim.job_id, claim.fence)
            return
        logger.error(
            "job failed job_id=%s code=%s elapsed=%.3f",
            claim.job_id,
            code,
            max(0.0, self.container.clock.monotonic() - claim.claimed_monotonic),
        )
        jobs.fail(
            claim.job_id,
            claim.fence,
            code,
            fault.public_message or "The job failed",
        )

    async def _finish_cancel(self, claim: Claim, *, already_stopped: bool) -> None:
        if not already_stopped:
            try:
                await self.container.runtime.cancel(claim.fence)
            except Exception:
                pass
        try:
            await asyncio.wait_for(
                self.container.runtime.finish(claim.fence, keep_warm=False),
                timeout=self.cancel_grace_seconds,
            )
        except Exception:
            self._enter_quarantine()
            self.container.jobs.fail(
                claim.job_id,
                claim.fence,
                "CLEANUP_UNVERIFIED",
                "The worker could not be stopped",
                release_slot=False,
                allow_cancelling=True,
            )
            self._quarantined_jobs.add(claim.job_id)
            return
        self.container.jobs.finish_cancelled(claim.job_id, claim.fence)

    async def _cancel_job(self, job_id: str, fence: str) -> None:
        """Settle one persisted cancel intent in its own task (T05).

        A held GPU stop or a slow ``runtime.status()`` must not delay the CPU
        lane, so this never runs inside ``tick``.
        """
        try:
            try:
                await self.container.runtime.cancel(fence)
            except Exception:
                pass
            task = self._tasks.get(fence)
            if task is not None and not task.done():
                try:
                    await asyncio.wait_for(
                        asyncio.shield(task), timeout=self.cancel_grace_seconds
                    )
                except TimeoutError:
                    task.cancel()
                    self._enter_quarantine()
                    self.container.jobs.fail(
                        job_id,
                        fence,
                        "CLEANUP_UNVERIFIED",
                        "The worker did not stop",
                        release_slot=False,
                        allow_cancelling=True,
                    )
                    self._quarantined_jobs.add(job_id)
                    return
                except Exception:
                    pass
            try:
                await asyncio.wait_for(
                    self.container.runtime.finish(fence, keep_warm=False),
                    timeout=self.cancel_grace_seconds,
                )
            except Exception:
                self._enter_quarantine()
                self.container.jobs.fail(
                    job_id,
                    fence,
                    "CLEANUP_UNVERIFIED",
                    "The worker could not be stopped",
                    release_slot=False,
                    allow_cancelling=True,
                )
                self._quarantined_jobs.add(job_id)
                return
            self.container.jobs.finish_cancelled(job_id, fence)
        except asyncio.CancelledError:  # pragma: no cover - shutdown
            raise
        except Exception:  # pragma: no cover - defensive, sanitised
            logger.error("cancel handling failed job_id=%s code=INTERNAL", job_id)

    def _enter_quarantine(self) -> None:
        if not self._gpu_quarantined:
            self._gpu_quarantined = True
            self.container.jobs.audit("gpu_quarantine", detail={"reason": "cleanup_unverified"})

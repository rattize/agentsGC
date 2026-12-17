"""Single scheduling loop and per-job execution task.

The dispatcher owns lane admission, claims, progress fencing, cancellation and
artifact publication.  It never performs inference itself: the frozen
``Runtime`` boundary does, and every durable decision goes through
``JobRepository``/``AssetRepository`` in a short transaction.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import sqlite3
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from studio.contracts.runtime import Progress, Result, RuntimeFault
from studio.core.assets import ArtifactInvalid, CommitConflict
from studio.core.db import CommitExpired, is_busy_error
from studio.core.jobs import Claim
from studio.storage.objects import StorageError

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
RELEASE_IO = "dispatch:slot-release"
RECOVERY_IO = "dispatch:gpu-recovery"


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
        # until its own fence is verified.  Non-GPU pending releases are also
        # mapped so they can be released independently of GPU state/other
        # fences; GPU slots stay in the set until Runtime recovery.
        self._quarantined_jobs: set[str] = set()
        self._pending_releases: dict[str, tuple[str, str]] = {}
        # True when GPU-labelled quarantine jobs established the current gate;
        # lets GPU recovery ignore unrelated CPU/remote quarantine jobs.
        self._gpu_quarantine_scope = False
        self._unverified_transitions = 0
        # Per-job cancellation handlers run in their own tasks so a held GPU
        # stop never blocks the CPU lane.
        self._cancel_tasks: dict[str, asyncio.Task[Any]] = {}
        # Per-slot preparation runs in its own tracked task so one fence's
        # build_plan I/O never serialises another CPU slot.
        self._prepare_tasks: dict[str, asyncio.Task[Any]] = {}
        self._cleanup_tasks: dict[str, asyncio.Task[None]] = {}
        self._execution_ended: dict[str, asyncio.Event] = {}
        self._expiring: set[str] = set()
        # The GPU gate refresh and GPU lane scheduling run in the background for
        # the same reason.
        self._gpu_task: asyncio.Task[Any] | None = None
        #: Shared with the composition root so the REST import endpoint and the
        #: dispatcher hand the data root over only after their worker threads
        #: (publication, collection, preparation, import, terminal writes) ended.
        self._io = container.store_io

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
        for task in list(self._prepare_tasks.values()):
            task.cancel()
            pending.append(task)
        # Cleanup attempts already running retain the same StoreIO protection
        # as any other worker. No new retry is scheduled after close begins.
        pending.extend(self._cleanup_tasks.values())
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._tasks.clear()
        self._cancel_tasks.clear()
        self._prepare_tasks.clear()
        # Worker threads cannot be cancelled: keep the data-root lock until the
        # tracked store I/O really finished.  The cancel grace bounds the first
        # wait only; a writer that is still running after it must not lose the
        # store, so shutdown keeps waiting for the real I/O to end (a timed-out
        # wait must never lead to releasing ownership underneath it).
        if not await self._io.wait(self.cancel_grace_seconds):
            # Sanitised: no path, SQL, prompt or exception text.
            logger.warning("shutdown waiting for store I/O code=SHUTDOWN_IO_WAIT")
            await self._io.wait(None)
        await self.container.objects.drain_native()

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
        self._start_cleanup_retries()
        expired = await self._expire_wait_deadlines()
        for job_id in expired:
            logger.info("job %s failed RESOURCE_WAIT_EXPIRED", job_id)
        self._start_cancellations()
        await self._retry_slot_releases()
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
            pending = [
                *self._tasks.values(),
                *self._prepare_tasks.values(),
                *self._cancel_tasks.values(),
                *self._cleanup_tasks.values(),
            ]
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

    def _ensure_cancel_task(self, job_id: str, fence: str) -> None:
        if (
            self._closed
            or fence in self._cancel_tasks
            or fence in self._expiring
        ):
            return
        task = asyncio.create_task(
            self._cancel_job(job_id, fence), name=f"cancel-{job_id}"
        )
        self._cancel_tasks[fence] = task
        task.add_done_callback(self._forget_cancel(fence))

    def _start_cancellations(self) -> None:
        if self._closed:
            return
        for item in self.container.jobs.cancelling_jobs():
            self._ensure_cancel_task(str(item["id"]), str(item["fence"]))

    def _forget_cancel(self, fence: str):
        def callback(task: asyncio.Task[Any]) -> None:
            if self._cancel_tasks.get(fence) is task:
                self._cancel_tasks.pop(fence, None)

        return callback

    def _start_cleanup_retries(self) -> None:
        active = (
            self._tasks.keys()
            | self._prepare_tasks.keys()
            | self._cancel_tasks.keys()
            | self._cleanup_tasks.keys()
        )
        for fence in self._io.pending_cleanup - active - self._expiring:
            task = asyncio.create_task(self._cleanup_fence(fence), name=f"cleanup-{fence}")
            self._cleanup_tasks[fence] = task
            task.add_done_callback(lambda _, fence=fence: self._cleanup_tasks.pop(fence, None))

    async def _cleanup_fence(self, fence: str) -> None:
        try:
            await self._io.cleanup_fence(fence)
        except Exception:
            # StoreIO retains the failed fence for a later attempt.
            logger.warning("staging cleanup deferred code=CLEANUP_UNVERIFIED")
        else:
            # A verified cleanup ends this fence's launch authority.  The
            # guard inside clear_native_stop_intent still preserves a stop
            # intent if any launch/process state remains owned.
            self.container.objects.clear_native_stop_intent(fence)
        try:
            await self._retry_slot_releases()
        except Exception:
            logger.error("slot release retry failed code=INTERNAL")

    async def _refresh_gpu_gate(self) -> None:
        if self.container.runtime_degraded:
            self._gpu_quarantined = True
            return
        recovery_jobs = sorted(self._quarantined_jobs)
        lanes = {job_id: self._quarantine_lane(job_id) for job_id in recovery_jobs}
        scoped = self._gpu_quarantine_scope or any(
            lane == "gpu" for lane in lanes.values()
        )
        try:
            status = await self.container.runtime.status()
        except Exception:
            # A failed observation only proves the GPU is temporarily unknown.
            # The next healthy observation decides recovery from actual GPU
            # quarantine work; unrelated upload/CPU/remote cleanup must not
            # keep this gate closed.
            self._gpu_quarantined = True
            self._gpu_quarantine_scope = True
            return
        state = str(status.get("state", ""))
        if state == "QUARANTINED":
            self._gpu_quarantined = True
            self._gpu_quarantine_scope = True
        elif (
            self._gpu_quarantined and state in ("IDLE", "RESIDENT_IDLE")
            and not self._unverified_transitions
        ):
            # The observation covers the jobs already pending when it began.
            # Retire each job only after its own fence cleanup is confirmed
            # and the durable slot release commits. A busy write or a
            # concurrent failure leaves work for a fresh observation.
            try:
                for job_id in recovery_jobs:
                    target = self._pending_releases.get(job_id)
                    if target is not None:
                        fence, _lane = target
                        if not self._fence_cleanup_confirmed(fence):
                            continue
                    await self._io.run(
                        RECOVERY_IO, self.container.jobs.release_slot, job_id
                    )
                    self._quarantined_jobs.discard(job_id)
                    self._pending_releases.pop(job_id, None)
                if scoped:
                    # A GPU-labelled recovery is independent of unrelated
                    # pending uploads and non-GPU quarantine work.
                    pending = self._gpu_scope_pending()
                else:
                    pending = self._recovery_pending()
                if pending:
                    return
                await self._io.run(
                    RECOVERY_IO, self.container.jobs.audit, "gpu_recovered"
                )
            except sqlite3.OperationalError as exc:
                if not is_busy_error(exc):
                    raise
                # Sanitised: no SQL, path or exception text.  The slot and the
                # pending job stay pending for the next tick.
                logger.info("gpu recovery deferred code=DB_BUSY")
                return
            pending_after = (
                self._gpu_scope_pending() if scoped else self._recovery_pending()
            )
            self._gpu_quarantined = pending_after
            if not self._gpu_quarantined:
                self._gpu_quarantine_scope = False

    def _quarantine_lane(self, job_id: str) -> str:
        target = self._pending_releases.get(job_id)
        if target is not None:
            return target[1]
        # Legacy/manually registered quarantines in this code base are GPU
        # slots; actual CPU/remote jobs always carry a release mapping.
        return "gpu"

    def _gpu_scope_pending(self) -> bool:
        if self._unverified_transitions:
            return True
        return any(
            self._quarantine_lane(job_id) == "gpu"
            for job_id in self._quarantined_jobs
        )

    def _recovery_pending(self) -> bool:
        return bool(
            self._quarantined_jobs or self._unverified_transitions
            or self._io.pending_cleanup or self.container.objects.native_active
        )

    def _fence_cleanup_confirmed(self, fence: str) -> bool:
        if (
            fence in self._tasks
            or fence in self._prepare_tasks
            or fence in self._cancel_tasks
        ):
            return False
        if fence in self._io.pending_cleanup or self._io.has_inflight(fence):
            return False
        if self.container.objects.native_active_for(fence):
            return False
        return True

    async def _retry_slot_releases(self) -> None:
        """Release CPU/remote slots whose own fence cleanup is confirmed.

        Each pending job waits for its SQLite commit to succeed; a transient
        ``SQLITE_BUSY`` keeps the mapping and the slot assigned for the next
        tick.  GPU slots remain owned by ``_refresh_gpu_gate`` and never enter
        this lane-independent path.
        """
        if not self._pending_releases:
            return
        for job_id, (fence, lane) in list(self._pending_releases.items()):
            if lane == "gpu":
                continue
            if not self._fence_cleanup_confirmed(fence):
                continue
            try:
                await self._io.run(
                    RELEASE_IO, self.container.jobs.release_slot, job_id
                )
            except sqlite3.OperationalError as exc:
                if not is_busy_error(exc):
                    raise
                # Sanitised: no SQL, path or exception text.
                logger.info("slot release deferred lane=%s code=DB_BUSY", lane)
                return
            self._pending_releases.pop(job_id, None)
            self._quarantined_jobs.discard(job_id)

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
            task = asyncio.create_task(
                self._prepare_and_run(claim), name=f"prepare-{claim.job_id}"
            )
            self._prepare_tasks[claim.fence] = task
            task.add_done_callback(self._forget_prepare(claim.fence))
            if lane == "gpu":
                return

    def _forget_prepare(self, fence: str):
        def callback(task: asyncio.Task[Any]) -> None:
            if self._prepare_tasks.get(fence) is task:
                self._prepare_tasks.pop(fence, None)
            if not task.cancelled() and task.exception() is not None:
                logger.error("job preparation failed code=INTERNAL")

        return callback

    async def _prepare_and_run(self, claim: Claim) -> None:
        try:
            await self._prepare_claim(claim)
        except asyncio.CancelledError:
            # User cancellation has its own handler that waits for the real
            # I/O and cleans the fence.  Shutdown cancels the preparation task
            # directly, so it registers the deferred cleanup itself.
            if self._closed:
                self._io.cleanup(claim.fence)
            raise
        except Exception:
            logger.error(
                "job preparation failed job_id=%s code=INTERNAL", claim.job_id
            )
            try:
                await self._settle_preparation_failure(
                    claim, "INTERNAL", "The job could not be prepared"
                )
            except asyncio.CancelledError:
                self._io.cleanup(claim.fence)
                raise

    async def _watch(self, claim: Claim, awaitable):
        return await asyncio.wait_for(awaitable, timeout=self._remaining(claim))

    async def _claim_stop(self, claim: Claim) -> str | None:
        if self._expired(claim):
            return "expired"
        row = await asyncio.to_thread(self.container.jobs.row, claim.job_id)
        if row is None:
            return "stale"
        state = str(row["state"])
        fence = row["fence"]
        if fence != claim.fence or state != "PREPARING":
            return "cancelling" if state == "CANCELLING" else "stale"
        return None

    async def _handle_preparation_stop(self, claim: Claim, reason: str) -> None:
        if reason == "expired":
            await self._expire(claim, started=False)
            return
        if reason == "cancelling":
            self._ensure_cancel_task(claim.job_id, claim.fence)
            return
        self._io.cleanup(claim.fence)

    async def _cleanup_prepared_fence(self, fence: str) -> bool:
        try:
            await self._io.cleanup_fence(fence)
        except Exception:
            self._io.require_cleanup(fence)
            logger.warning("staging cleanup deferred code=CLEANUP_UNVERIFIED")
            return False
        return True

    async def _settle_preparation_failure(
        self, claim: Claim, code: str, message: str
    ) -> None:
        jobs = self.container.jobs
        row = await asyncio.to_thread(jobs.row, claim.job_id)
        if row is not None and str(row["state"]) == "CANCELLING":
            self._ensure_cancel_task(claim.job_id, claim.fence)
            return
        if (
            row is None
            or str(row["state"]) != "PREPARING"
            or row["fence"] != claim.fence
        ):
            self._io.cleanup(claim.fence)
            return
        cleaned = await self._cleanup_prepared_fence(claim.fence)
        if code == "CLEANUP_UNVERIFIED" or not cleaned:
            await self._fail_unverified(
                claim.job_id,
                claim.fence,
                message if code == "CLEANUP_UNVERIFIED" else "The worker could not be released",
                lane=claim.lane,
            )
            return
        if not await self._write_transition(
            claim.fence, jobs.fail, claim.job_id, claim.fence, code, message
        ):
            row = await asyncio.to_thread(jobs.row, claim.job_id)
            if row is not None and str(row["state"]) == "CANCELLING":
                self._ensure_cancel_task(claim.job_id, claim.fence)

    async def _prepare_claim(self, claim: Claim) -> bool:
        jobs = self.container.jobs
        try:
            await self._watch(claim, self._after_claim(claim))
        except TimeoutError:
            await self._expire(claim, started=False)
            return False
        stop = await self._claim_stop(claim)
        if stop is not None:
            await self._handle_preparation_stop(claim, stop)
            return False
        try:
            plan = await self._watch(
                claim, self._io.run(claim.fence, jobs.build_plan, claim)
            )
        except TimeoutError:
            await self._expire(claim, started=False)
            return False
        except asyncio.CancelledError:
            raise
        except RuntimeFault as fault:
            code = fault.code if fault.code in KNOWN_FAULTS else "INTERNAL"
            await self._settle_preparation_failure(
                claim,
                code,
                fault.public_message or "The job could not be prepared",
            )
            return False
        except Exception:
            await self._settle_preparation_failure(
                claim, "INTERNAL", "The job could not be prepared"
            )
            return False
        try:
            await self._watch(claim, self._after_plan(claim, plan))
        except TimeoutError:
            await self._expire(claim, started=False)
            return False
        stop = await self._claim_stop(claim)
        if stop is not None:
            await self._handle_preparation_stop(claim, stop)
            return False
        if claim.lane == "gpu":
            if self._gpu_quarantined:
                cleaned = await self._cleanup_prepared_fence(claim.fence)
                if not cleaned:
                    await self._fail_unverified(
                        claim.job_id,
                        claim.fence,
                        "The worker could not be released",
                        lane=claim.lane,
                    )
                else:
                    await self._write_transition(
                        claim.fence,
                        jobs.requeue,
                        claim.job_id,
                        claim.fence,
                        "gpu_quarantined",
                    )
                return False
            try:
                reason = await self._watch(
                    claim, self.container.runtime.admit(plan)
                )
            except TimeoutError:
                await self._expire(claim, started=False)
                return False
            except asyncio.CancelledError:
                raise
            except RuntimeFault as fault:
                cleaned = await self._cleanup_prepared_fence(claim.fence)
                if not cleaned:
                    await self._fail_unverified(
                        claim.job_id,
                        claim.fence,
                        "The worker could not be released",
                        lane=claim.lane,
                    )
                elif fault.code == "CLEANUP_UNVERIFIED":
                    await self._fail_unverified(
                        claim.job_id,
                        claim.fence,
                        fault.public_message,
                        lane=claim.lane,
                    )
                else:
                    await self._write_transition(
                        claim.fence,
                        jobs.requeue,
                        claim.job_id,
                        claim.fence,
                        "gpu_offline",
                    )
                return False
            except Exception:
                cleaned = await self._cleanup_prepared_fence(claim.fence)
                if not cleaned:
                    await self._fail_unverified(
                        claim.job_id,
                        claim.fence,
                        "The worker could not be released",
                        lane=claim.lane,
                    )
                else:
                    await self._write_transition(
                        claim.fence,
                        jobs.requeue,
                        claim.job_id,
                        claim.fence,
                        "gpu_offline",
                    )
                return False
            if reason is not None:
                cleaned = await self._cleanup_prepared_fence(claim.fence)
                wait_reason = str(reason)
                if wait_reason not in WAIT_REASONS:
                    wait_reason = "gpu_offline"
                if not cleaned:
                    await self._fail_unverified(
                        claim.job_id,
                        claim.fence,
                        "The worker could not be released",
                        lane=claim.lane,
                    )
                else:
                    await self._write_transition(
                        claim.fence,
                        jobs.requeue,
                        claim.job_id,
                        claim.fence,
                        wait_reason,
                    )
                return False
            try:
                await self._watch(claim, self._after_admit(claim, plan))
            except TimeoutError:
                await self._expire(claim, started=False)
                return False
            stop = await self._claim_stop(claim)
            if stop is not None:
                await self._handle_preparation_stop(claim, stop)
                return False
            await self._write_transition(
                claim.fence, jobs.note_claim, claim.job_id, claim.lane
            )
            stop = await self._claim_stop(claim)
            if stop is not None:
                await self._handle_preparation_stop(claim, stop)
                return False
        else:
            stop = await self._claim_stop(claim)
            if stop is not None:
                await self._handle_preparation_stop(claim, stop)
                return False
        if self._closed:
            self._io.cleanup(claim.fence)
            return False
        self._execution_ended[claim.fence] = asyncio.Event()
        task = asyncio.create_task(
            self._execute(claim, plan), name=f"job-{claim.job_id}"
        )
        self._tasks[claim.fence] = task
        task.add_done_callback(self._forget(claim.fence))
        return True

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
        def callback(task: asyncio.Task[Any]) -> None:
            self._tasks.pop(fence, None)
            self._mark_execution_ended(fence)
            if not task.cancelled() and task.exception() is not None:
                logger.error("job settlement failed code=INTERNAL")

        return callback

    # -- execution ------------------------------------------------------
    def _mark_execution_ended(self, fence: str) -> None:
        if (ended := self._execution_ended.pop(fence, None)) is not None:
            ended.set()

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
            await self._write_transition(
                claim.fence,
                self.container.jobs.fail,
                claim.job_id,
                claim.fence,
                "INTERNAL",
                "The job failed unexpectedly",
            )
        finally:
            self._mark_execution_ended(claim.fence)
            await self._cleanup_fence(claim.fence)
            self.container.objects.clear_native_stop_intent(claim.fence)

    async def _execute_inner(self, claim: Claim, plan) -> None:
        jobs = self.container.jobs
        if self._expired(claim):
            self._mark_execution_ended(claim.fence)
            await self._expire(claim, started=False)
            return
        # A cancel/expiry that raced with the preparation hand-off must not
        # reach runtime.execute for the old fence.  Its persisted intent (or
        # terminal state) makes the execution task a clean no-op; the cancel
        # handler or deadline path settles the slot and cleanup.
        row = await asyncio.to_thread(jobs.row, claim.job_id)
        if (
            row is None
            or row["fence"] != claim.fence
            or str(row["state"]) != "PREPARING"
        ):
            if row is not None and str(row["state"]) == "CANCELLING":
                self._ensure_cancel_task(claim.job_id, claim.fence)
            return
        try:
            try:
                async with asyncio.timeout(self._remaining(claim)):
                    result: Result = await self.container.runtime.execute(
                        plan, self._emitter(claim.job_id, claim.fence)
                    )
                    await self.container.objects.stop_native_async(claim.fence)
            finally:
                self._mark_execution_ended(claim.fence)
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
                if not await self._write_transition(
                    claim.fence, jobs.requeue, claim.job_id, claim.fence, str(wait_reason)
                ):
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
        if not await self._write_transition(
            claim.fence, jobs.mark_post_processing, claim.job_id, claim.fence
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
                await self._enter_quarantine(claim.lane)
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
    async def _write_transition(self, fence, operation, /, *args, **kwargs):
        """Keep the fence and its transition intent alive through SQLite contention."""
        while True:
            try:
                return await self._io.run(fence, operation, *args, **kwargs)
            except sqlite3.OperationalError as exc:
                if not is_busy_error(exc):
                    raise
                await asyncio.sleep(min(self.tick_seconds, 0.1))

    async def _expire(self, claim: Claim, *, started: bool) -> None:
        """Stop a job whose claim deadline elapsed, then settle one terminal state.

        The timeout intent and the terminal write open a SQLite write
        transaction.  A contended writer would otherwise stall every API
        request on this loop for the busy timeout, so both run through the
        shared store-I/O tracker; the deadline/cancel ordering is unchanged
        because the writes are still awaited in order.
        """
        self._expiring.add(claim.fence)
        try:
            await self._settle_timeout(claim)
        finally:
            self._expiring.discard(claim.fence)

    async def _finish_and_cleanup(self, fence: str) -> None:
        self._io.require_cleanup(fence)
        await asyncio.wait_for(
            self.container.runtime.finish(fence, keep_warm=False),
            timeout=self.cancel_grace_seconds,
        )
        await self._io.cleanup_fence(fence)

    async def _settle_timeout(self, claim: Claim) -> None:
        jobs = self.container.jobs
        timeout_won = await self._write_transition(
            claim.fence, jobs.begin_timeout, claim.job_id, claim.fence
        )
        try:
            await self.container.runtime.cancel(claim.fence)
        except Exception:
            pass
        try:
            await self._finish_and_cleanup(claim.fence)
        except Exception:
            await self._fail_unverified(claim.job_id, claim.fence, "The worker could not be stopped")
            return
        if timeout_won:
            await self._write_transition(claim.fence, jobs.fail_timeout, claim.job_id, claim.fence)
        else:
            # A user cancel was already persisted; it wins over the deadline.
            await self._write_transition(
                claim.fence, jobs.finish_cancelled, claim.job_id, claim.fence
            )

    async def _fault(self, claim: Claim, fault: RuntimeFault) -> None:
        jobs = self.container.jobs
        code = fault.code if fault.code in KNOWN_FAULTS else "INTERNAL"
        if code == "CANCELLED":
            await self._write_transition(
                claim.fence, jobs.begin_cancelling, claim.job_id, claim.fence
            )
            await self._finish_cancel(claim, already_stopped=True)
            return
        if code == "CLEANUP_UNVERIFIED":
            try:
                await self.container.runtime.finish(claim.fence, keep_warm=False)
            except Exception:
                pass
            await self._fail_unverified(
                claim.job_id, claim.fence, fault.public_message or "The job failed"
            )
            return
        try:
            await self._finish_and_cleanup(claim.fence)
        except Exception:
            await self._fail_unverified(claim.job_id, claim.fence, "The worker could not be released")
            return
        if await asyncio.to_thread(jobs.state_of, claim.job_id) == "CANCELLING":
            # A user cancel that was persisted before this fault wins; only
            # CLEANUP_UNVERIFIED may override it.
            await self._write_transition(
                claim.fence, jobs.finish_cancelled, claim.job_id, claim.fence
            )
            return
        logger.error(
            "job failed job_id=%s code=%s elapsed=%.3f",
            claim.job_id,
            code,
            max(0.0, self.container.clock.monotonic() - claim.claimed_monotonic),
        )
        await self._write_transition(
            claim.fence,
            jobs.fail,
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
            await self._finish_and_cleanup(claim.fence)
        except Exception:
            await self._fail_unverified(claim.job_id, claim.fence, "The worker could not be stopped")
            return
        await self._write_transition(
            claim.fence,
            self.container.jobs.finish_cancelled,
            claim.job_id,
            claim.fence,
        )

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
            prep = self._prepare_tasks.get(fence)
            if prep is not None and not prep.done():
                prep.cancel()
                await asyncio.gather(prep, return_exceptions=True)
            task = self._tasks.get(fence)
            if task is not None and not task.done():
                ended = self._execution_ended.get(fence)
                try:
                    if ended is not None:
                        await asyncio.wait_for(ended.wait(), timeout=self.cancel_grace_seconds)
                except TimeoutError:
                    task.cancel()
                    await self._fail_unverified(job_id, fence, "The worker did not stop")
                    return
                try:
                    # The execution side verifies Runtime.finish separately.
                    # Its terminal transaction may retry for as long as SQLite
                    # is busy without consuming the worker's stop grace.
                    await asyncio.shield(task)
                except Exception:
                    pass
                if await asyncio.to_thread(self.container.jobs.state_of, job_id) != "CANCELLING":
                    return
            try:
                await self._finish_and_cleanup(fence)
            except Exception:
                await self._fail_unverified(job_id, fence, "The worker could not be stopped")
                return
            await self._write_transition(
                fence, self.container.jobs.finish_cancelled, job_id, fence
            )
        except asyncio.CancelledError:  # pragma: no cover - shutdown
            raise
        except Exception:  # pragma: no cover - defensive, sanitised
            logger.error("cancel handling failed job_id=%s code=INTERNAL", job_id)

    async def _fail_unverified(
        self, job_id: str, fence: str, message: str, *, lane: str | None = None
    ) -> None:
        if fence in self._tasks or fence in self._prepare_tasks:
            # Its finally block, or a later retry, must finish before recovery
            # can free the quarantined job's slot.
            self._io.require_cleanup(fence)
        if lane is None:
            row = await asyncio.to_thread(self.container.jobs.row, job_id)
            lane = str(row["lane"]) if row is not None and row["lane"] else "gpu"
        self._unverified_transitions += 1
        try:
            await self._enter_quarantine(lane)
            if await self._write_transition(
                fence, self.container.jobs.fail, job_id, fence, "CLEANUP_UNVERIFIED",
                message, release_slot=False, allow_cancelling=True,
            ):
                self._quarantined_jobs.add(job_id)
                # Every unverified job keeps its fence/lane association so
                # GPU recovery and CPU/remote release can judge their own
                # target fence independently.
                self._pending_releases[job_id] = (fence, lane)
                if lane == "gpu":
                    self._gpu_quarantine_scope = True
        finally:
            self._unverified_transitions -= 1

    async def _enter_quarantine(self, lane: str | None = None) -> None:
        if lane == "gpu":
            self._gpu_quarantine_scope = True
        if not self._gpu_quarantined:
            self._gpu_quarantined = True
            await self._write_transition(
                RECOVERY_IO, self.container.jobs.audit,
                "gpu_quarantine", detail={"reason": "cleanup_unverified"},
            )

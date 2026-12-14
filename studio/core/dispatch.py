"""Single scheduling loop and per-job execution task.

The dispatcher owns lane admission, claims, progress fencing, cancellation and
artifact publication.  It never performs inference itself: the frozen
``Runtime`` boundary does, and every durable decision goes through
``JobRepository``/``AssetRepository`` in a short transaction.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from studio.contracts.runtime import Progress, Result, RuntimeFault
from studio.core.assets import CommitConflict
from studio.core.jobs import Claim
from studio.storage.objects import StorageError

if TYPE_CHECKING:  # pragma: no cover - typing only
    from studio.core.container import Container

logger = logging.getLogger("studio.dispatch")

LANES = ("gpu", "cpu", "remote")
KNOWN_FAULTS = frozenset(
    {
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
        for task in list(self._tasks.values()):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        self._tasks.clear()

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
                logger.exception("dispatch tick failed")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.tick_seconds)
            except TimeoutError:
                pass
            self._wake.clear()

    # -- one scheduling pass -------------------------------------------
    async def tick(self) -> None:
        if self._closed:
            return
        expired = self.container.jobs.expire_wait_deadlines(self.container.clock.now())
        for job_id in expired:
            logger.info("job %s failed RESOURCE_WAIT_EXPIRED", job_id)
        await self._handle_cancellations()
        await self._refresh_gpu_gate()
        for lane in LANES:
            await self._schedule_lane(lane)

    async def drain(self) -> None:
        """Await every execution task started so far (test/helper entry point)."""
        while self._tasks:
            tasks = list(self._tasks.values())
            await asyncio.gather(*tasks, return_exceptions=True)

    wait_idle = drain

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
            self.container.jobs.audit("gpu_recovered")

    async def _schedule_lane(self, lane: str) -> None:
        if lane == "gpu" and self._gpu_quarantined:
            return
        for slot_id in self.container.jobs.free_slots(lane):
            if self._closed or (lane == "gpu" and self._gpu_quarantined):
                return
            claim = self.container.jobs.claim(
                lane, slot_id, update_policy=(lane != "gpu")
            )
            if claim is None:
                return
            try:
                plan = self.container.jobs.build_plan(claim)
            except Exception:
                self.container.objects.cleanup_staging(claim.fence)
                self.container.jobs.fail(
                    claim.job_id, claim.fence, "INTERNAL", "The job could not be prepared"
                )
                continue
            if lane == "gpu":
                try:
                    reason = await self.container.runtime.admit(plan)
                except RuntimeFault as fault:
                    self.container.objects.cleanup_staging(claim.fence)
                    if fault.code == "CLEANUP_UNVERIFIED":
                        self._enter_quarantine()
                        self.container.jobs.fail(
                            claim.job_id, claim.fence, "CLEANUP_UNVERIFIED", fault.public_message
                        )
                    else:
                        self.container.jobs.requeue(claim.job_id, claim.fence, "gpu_offline")
                    return
                except Exception:
                    self.container.objects.cleanup_staging(claim.fence)
                    self.container.jobs.requeue(claim.job_id, claim.fence, "gpu_offline")
                    return
                if reason is not None:
                    self.container.objects.cleanup_staging(claim.fence)
                    wait_reason = str(reason)
                    if wait_reason not in WAIT_REASONS:
                        wait_reason = "gpu_offline"
                    self.container.jobs.requeue(claim.job_id, claim.fence, wait_reason)
                    return
                self.container.jobs.note_claim(claim.job_id, lane)
            task = asyncio.create_task(
                self._execute(claim, plan), name=f"job-{claim.job_id}"
            )
            self._tasks[claim.fence] = task
            task.add_done_callback(self._forget(claim.fence))
            if lane == "gpu":
                return

    def _forget(self, fence: str):
        def callback(_: asyncio.Task[Any]) -> None:
            self._tasks.pop(fence, None)

        return callback

    # -- execution ------------------------------------------------------
    async def _execute(self, claim: Claim, plan) -> None:
        try:
            await self._execute_inner(claim, plan)
        except asyncio.CancelledError:  # pragma: no cover - shutdown
            raise
        except Exception:  # pragma: no cover - defensive
            logger.exception("job %s execution failed", claim.job_id)
            self.container.jobs.fail(
                claim.job_id, claim.fence, "INTERNAL", "The job failed unexpectedly"
            )
        finally:
            self.container.objects.cleanup_staging(claim.fence)

    async def _execute_inner(self, claim: Claim, plan) -> None:
        jobs = self.container.jobs
        try:
            async with asyncio.timeout(plan.timeout_seconds):
                result: Result = await self.container.runtime.execute(
                    plan, self._emitter(claim.job_id, claim.fence)
                )
        except TimeoutError:
            await self._abort(claim, "TIMEOUT", "The job timed out")
            return
        except RuntimeFault as fault:
            await self._fault(claim, fault)
            return
        except Exception:
            await self._fault(claim, RuntimeFault("INTERNAL", "The job failed"))
            return

        if jobs.state_of(claim.job_id) == "CANCELLING":
            await self._finish_cancel(claim, already_stopped=True)
            return
        try:
            await self.container.runtime.finish(claim.fence, keep_warm=True)
        except Exception:
            await self._fault(
                claim, RuntimeFault("CLEANUP_UNVERIFIED", "The worker could not be released")
            )
            return
        if not jobs.mark_post_processing(claim.job_id, claim.fence):
            if jobs.state_of(claim.job_id) == "CANCELLING":
                await self._finish_cancel(claim, already_stopped=True)
            return
        try:
            collected = self.container.objects.collect(
                result.artifacts, plan.staging, job_id=claim.job_id
            )
        except StorageError as exc:
            await self._fault(claim, RuntimeFault(exc.code, exc.public_message))
            return
        try:
            await self._before_commit(claim.job_id, claim.fence)
            self.container.assets.publish_success(
                job_id=claim.job_id,
                fence=claim.fence,
                result=result,
                collected=collected,
            )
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

    async def _before_commit(self, job_id: str, fence: str) -> None:
        """Test seam between artifact placement and the success CAS."""

    def _emitter(self, job_id: str, fence: str):
        async def emit(progress: Progress) -> None:
            self.container.jobs.record_progress(job_id, fence, progress)

        return emit

    # -- failure and cancellation --------------------------------------
    async def _abort(self, claim: Claim, code: str, message: str) -> None:
        try:
            await self.container.runtime.cancel(claim.fence)
        except Exception:
            pass
        await self._fault(claim, RuntimeFault(code, message))

    async def _fault(self, claim: Claim, fault: RuntimeFault) -> None:
        code = fault.code if fault.code in KNOWN_FAULTS else "INTERNAL"
        if code == "CANCELLED":
            await self._finish_cancel(claim, already_stopped=True)
            return
        if code == "CLEANUP_UNVERIFIED":
            self._enter_quarantine()
        try:
            await self.container.runtime.finish(claim.fence, keep_warm=False)
        except Exception:
            pass
        self.container.jobs.fail(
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
            await self.container.runtime.finish(claim.fence, keep_warm=False)
        except Exception:
            self._enter_quarantine()
            self.container.jobs.fail(
                claim.job_id,
                claim.fence,
                "CLEANUP_UNVERIFIED",
                "The worker could not be stopped",
            )
            return
        self.container.jobs.finish_cancelled(claim.job_id, claim.fence)

    async def _handle_cancellations(self) -> None:
        for item in self.container.jobs.cancelling_jobs():
            job_id = str(item["id"])
            fence = str(item["fence"])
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
                        job_id, fence, "CLEANUP_UNVERIFIED", "The worker did not stop"
                    )
                    continue
                except Exception:
                    pass
            try:
                await self.container.runtime.finish(fence, keep_warm=False)
            except Exception:
                self._enter_quarantine()
                self.container.jobs.fail(
                    job_id, fence, "CLEANUP_UNVERIFIED", "The worker could not be stopped"
                )
                continue
            self.container.jobs.finish_cancelled(job_id, fence)

    def _enter_quarantine(self) -> None:
        if not self._gpu_quarantined:
            self._gpu_quarantined = True
            self.container.jobs.audit("gpu_quarantine", detail={"reason": "cleanup_unverified"})

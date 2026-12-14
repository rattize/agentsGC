"""GPU ownership, worker supervision and recovery.

Responsibilities:

* take the host lock so a second Core cannot touch the same GPU;
* observe the device (NVML) and decide whether a new GPU job may enter;
* supervise exactly one managed worker unit: cold load, warm reuse, stop and
  *verify* the stop (unit inactive, cgroup empty, compute context gone);
* serialise every fence transition and every stop on a single GPU lock;
* keep a warm worker for the same ``reuse_key`` until the idle deadline, and
  never start the next worker before the previous one is verified reclaimed;
* quarantine the GPU when a reclaim cannot be verified, until an operator
  repairs the unit and Studio is restarted.

Core owns durable job rows and the dispatcher; this module never imports Core
state and never signals an external PID.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Coroutine, Mapping, Sequence
from typing import Any, TypeVar

from studio.contracts.adapter import Adapter
from studio.contracts.runtime import (
    Emit,
    Plan,
    Progress,
    Result,
    Runtime,
    RuntimeFault,
    WaitReason,
)
from studio.core.clock import Clock, SystemClock, format_timestamp
from studio.runtime import state as gpu
from studio.runtime.config import ConfigError, RuntimeSettings, parse_settings
from studio.runtime.fences import FenceRegistry, FenceState
from studio.runtime.lock import HostLock
from studio.runtime.nvml import (
    FakeGpuObserver,
    GpuObserver,
    NvidiaSmiObserver,
    Sample,
    with_timestamp,
)
from studio.runtime.state import Transition, Worker, external_compute_count
from studio.runtime.units import (
    FakeUnitController,
    NullUnitController,
    SystemdUnitController,
    UnitController,
)

T = TypeVar("T")

VERIFY_POLL_SECONDS = 0.1
ABANDON_TIMEOUT_SECONDS = 1.0
MONITOR_STOP_TIMEOUT_SECONDS = 1.0

CLEANUP_UNVERIFIED_MESSAGE = "Worker cleanup could not be verified"
CANCELLED_MESSAGE = "Job was cancelled"
TIMEOUT_MESSAGE = "Job exceeded its deadline"
OOM_MESSAGE = "The GPU ran out of memory"
CRASH_MESSAGE = "The worker process failed"
QUARANTINE_MESSAGE = "GPU is quarantined pending operator recovery"
INVALID_CONFIG_MESSAGE = "Runtime configuration is invalid"

DEFAULT_TOTAL_MIB = 24576
DEFAULT_FREE_MIB = 24000
DEFAULT_TEMPERATURE_C = 50


class _Cancelled(Exception):
    """Internal signal: the fence was cancelled while a step was running."""


class _DeadlineExceeded(Exception):
    """Internal signal: the job deadline passed while a step was running."""


class RuntimeService:
    """The :class:`studio.contracts.runtime.Runtime` implementation."""

    def __init__(
        self,
        settings: Mapping[str, object],
        adapters: Mapping[str, Adapter],
        *,
        clock: Clock | None = None,
        observer: GpuObserver | None = None,
        units: (
            UnitController | Mapping[str, UnitController] | Sequence[UnitController] | None
        ) = None,
        host_lock: HostLock | None = None,
        fences: FenceRegistry | None = None,
        auto_monitor: bool = True,
    ) -> None:
        self._raw: Mapping[str, object] = dict(settings or {})
        self._adapters: dict[str, Adapter] = dict(adapters or {})
        self._clock: Clock = clock or SystemClock()
        self._observer = observer
        self._units_injected = units
        self._host_lock = host_lock
        self._fences = fences or FenceRegistry()
        self._auto_monitor = auto_monitor

        self._settings: RuntimeSettings | None = None
        self._units: dict[str, UnitController] = {}
        self._primary: UnitController | None = None

        self._gpu_lock = asyncio.Lock()
        self._job_lock = asyncio.Lock()
        self._wake_waiters: set[asyncio.Event] = set()
        self._monitor_task: asyncio.Task[None] | None = None

        self._worker: Worker | None = None
        self._generation = 0
        self._quarantined = False
        self._quarantine_reason: str | None = None
        self._offline = False
        self._offline_reason: str | None = None
        self._draining = False
        self._failures = 0
        self._hot = False
        self._cool_samples = 0
        self._last_sample: Sample | None = None
        self._last_state: str | None = None
        self._audit: deque[Transition] = deque(maxlen=128)
        self._started = False

    # ------------------------------------------------------------------
    # configuration
    # ------------------------------------------------------------------
    def _configure(self) -> RuntimeSettings:
        if self._settings is not None:
            return self._settings
        try:
            settings = parse_settings(self._raw)
        except ConfigError:
            raise RuntimeFault("INTERNAL", INVALID_CONFIG_MESSAGE) from None
        self._settings = settings
        if self._observer is None:
            if settings.mode == "fake":
                total_mib = settings.total_mib
                free_mib = settings.free_mib
                temperature_c = settings.temperature_c
                self._observer = FakeGpuObserver(
                    total_mib=DEFAULT_TOTAL_MIB if total_mib is None else total_mib,
                    free_mib=DEFAULT_FREE_MIB if free_mib is None else free_mib,
                    temperature_c=(
                        DEFAULT_TEMPERATURE_C if temperature_c is None else temperature_c
                    ),
                )
            else:
                self._observer = NvidiaSmiObserver(settings.device_uuid)
        try:
            self._resolve_units(settings)
        except Exception:
            raise RuntimeFault("INTERNAL", INVALID_CONFIG_MESSAGE) from None
        if self._host_lock is None:
            self._host_lock = HostLock(settings.lock_path)
        return settings

    def _resolve_units(self, settings: RuntimeSettings) -> None:
        injected = self._units_injected
        if injected is not None:
            if isinstance(injected, Mapping):
                self._units = {str(name): unit for name, unit in injected.items()}
            elif isinstance(injected, (list, tuple)):
                self._units = {
                    (unit.name or f"unit-{index}"): unit for index, unit in enumerate(injected)
                }
            else:
                self._units = {injected.name or "unit": injected}
        elif settings.units:
            self._units = {
                name: SystemdUnitController(name, scope=settings.unit_scope)
                for name in settings.units
            }
        else:
            self._units = {"fake": FakeUnitController()}
        primary = settings.primary_unit
        if primary is not None and primary in self._units:
            self._primary = self._units[primary]
        else:
            self._primary = next(iter(self._units.values()), None)
        if self._primary is None:
            self._primary = NullUnitController()

    def _required_settings(self) -> RuntimeSettings:
        if self._settings is None:
            return self._configure()
        return self._settings

    def _unit(self) -> UnitController:
        if self._primary is None:
            self._configure()
        return self._primary or NullUnitController()

    def _adapter(self, backend_id: str) -> Adapter:
        adapter = self._adapters.get(backend_id)
        if adapter is None:
            raise RuntimeFault("INTERNAL", "Backend is not registered")
        return adapter

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    async def start(self) -> None:
        # Parsed eagerly so an invalid configuration fails here, not later.
        self._configure()
        if self._started:
            return
        assert self._host_lock is not None
        self._host_lock.acquire()
        self._started = True
        async with self._gpu_lock:
            reclaimed = await self._reclaim_known_units()
            await self._observe()
            if not reclaimed:
                self._quarantined = True
                self._quarantine_reason = "managed worker could not be reclaimed"
            self._record()
        if self._auto_monitor and self._monitor_task is None:
            self._monitor_task = asyncio.create_task(self._monitor_loop())

    async def close(self) -> None:
        monitor, self._monitor_task = self._monitor_task, None
        if monitor is not None:
            monitor.cancel()
            try:
                await asyncio.wait({monitor}, timeout=MONITOR_STOP_TIMEOUT_SECONDS)
            except Exception:  # pragma: no cover - defensive
                pass
        try:
            async with self._gpu_lock:
                worker = self._worker
                if worker is not None:
                    await self._stop_worker(worker, reason="shutdown")
        except Exception:  # pragma: no cover - close never raises
            pass
        try:
            if self._host_lock is not None:
                self._host_lock.release()
        except Exception:  # pragma: no cover - defensive
            pass
        self._started = False

    # ------------------------------------------------------------------
    # observation
    # ------------------------------------------------------------------
    async def _observe(self) -> Sample | None:
        observer = self._observer
        if observer is None:  # pragma: no cover - configured before use
            return None
        sample: Sample | None
        try:
            sample = await asyncio.to_thread(observer.sample)
        except Exception:
            sample = None
        settings = self._required_settings()
        now = self._clock.now()
        if sample is None:
            self._failures += 1
            if self._failures >= settings.failure_threshold:
                self._offline = True
                self._offline_reason = "GPU observation unavailable"
            self._record()
            return None
        observed_at = sample.observed_at or now
        try:
            age = (now - observed_at).total_seconds()
        except TypeError:  # pragma: no cover - defensive against naive timestamps
            age = 0.0
        if age > settings.stale_sample_seconds:
            self._failures += 1
            self._offline = True
            self._offline_reason = "GPU observation is stale"
            self._record()
            return None
        self._failures = 0
        self._offline = False
        self._offline_reason = None
        sample = with_timestamp(sample, observed_at)
        self._last_sample = sample
        self._track_thermal(sample)
        self._record()
        return sample

    def _track_thermal(self, sample: Sample) -> None:
        settings = self._required_settings()
        temperature = sample.temperature_c
        if temperature is None:
            return
        if temperature > settings.thermal_limit_c:
            self._hot = True
            self._cool_samples = 0
            return
        if not self._hot:
            self._cool_samples = 0
            return
        if temperature <= settings.thermal_release_c:
            self._cool_samples += 1
            if self._cool_samples >= 2:
                self._hot = False
                self._cool_samples = 0
        else:
            self._cool_samples = 0

    def _thermal_blocked(self, sample: Sample | None) -> bool:
        if self._hot:
            return True
        if sample is None or sample.temperature_c is None:
            return False
        return sample.temperature_c > self._required_settings().thermal_limit_c

    def _managed_pids(self) -> frozenset[int]:
        if self._worker is None:
            return frozenset()
        pids = set(self._worker.pids)
        try:
            pids.update(int(pid) for pid in self._unit().cgroup_pids())
        except Exception:
            pass
        return frozenset(pids)

    def _external_count(self, sample: Sample | None) -> int | None:
        if sample is None:
            return None
        if not sample.compute_pids:
            # Fast path: no subprocess for the common "GPU is free" case.
            return 0
        return external_compute_count(sample, self._managed_pids())

    # ------------------------------------------------------------------
    # state document
    # ------------------------------------------------------------------
    def _state_now(self) -> str:
        if self._quarantined:
            return gpu.QUARANTINED
        if self._offline or self._last_sample is None:
            return gpu.OFFLINE
        if self._draining:
            return gpu.DRAINING
        worker = self._worker
        if worker is not None and worker.fence is not None:
            return gpu.RESERVED
        if (self._external_count(self._last_sample) or 0) > 0:
            return gpu.BLOCKED_EXTERNAL
        if self._thermal_blocked(self._last_sample):
            return gpu.BLOCKED_THERMAL
        if worker is not None:
            return gpu.RESIDENT_IDLE
        return gpu.IDLE

    def _reason_now(self, state: str) -> str | None:
        if state == gpu.QUARANTINED:
            return self._quarantine_reason or CLEANUP_UNVERIFIED_MESSAGE
        if state == gpu.OFFLINE:
            return self._offline_reason or "GPU observation unavailable"
        if state == gpu.RESERVED:
            return "job in progress"
        if state == gpu.DRAINING:
            return "releasing GPU worker"
        if state == gpu.RESIDENT_IDLE:
            return "worker kept warm"
        if state == gpu.BLOCKED_EXTERNAL:
            return "external GPU compute detected"
        if state == gpu.BLOCKED_THERMAL:
            return "GPU temperature above limit"
        return None

    def _record(self, reason: str | None = None) -> None:
        state = self._state_now()
        if state == self._last_state:
            return
        self._last_state = state
        self._audit.append(
            Transition(self._clock.monotonic(), state, reason or self._reason_now(state))
        )

    @property
    def audit(self) -> Sequence[Transition]:
        """Read-only audit tail (tests only; never logged with paths)."""

        return tuple(self._audit)

    async def status(self) -> Mapping[str, object]:
        settings = self._configure()
        async with self._gpu_lock:
            sample = await self._observe()
            state = self._state_now()
            reason = self._reason_now(state)
            worker = self._worker
            active_job_id = None
            if worker is not None and worker.fence is not None:
                active_job_id = worker.job_id
            document: dict[str, object] = {
                "state": state,
                "simulated": settings.simulated,
                "device_uuid": settings.device_uuid,
                "total_mib": sample.total_mib if sample is not None else None,
                "free_mib": sample.free_mib if sample is not None else None,
                "temperature_c": sample.temperature_c if sample is not None else None,
                "external_compute_count": (
                    self._external_count(sample) if sample is not None else None
                ),
                "observed_at": (
                    format_timestamp(sample.observed_at)
                    if sample is not None and sample.observed_at is not None
                    else None
                ),
                "active_job_id": active_job_id,
                "reason": reason,
            }
        return document

    # ------------------------------------------------------------------
    # admission
    # ------------------------------------------------------------------
    async def admit(self, plan: Plan) -> WaitReason | None:
        self._configure()
        if plan.lane != "gpu":
            return None
        async with self._gpu_lock:
            sample = await self._observe()
            if self._quarantined:
                return "gpu_quarantined"
            if sample is None or self._offline:
                return "gpu_offline"
            if (self._external_count(sample) or 0) > 0:
                return "gpu_external"
            if self._thermal_blocked(sample):
                return "gpu_thermal"
            if not self._fits(plan, sample):
                return "gpu_memory"
            return None

    def _fits(self, plan: Plan, sample: Sample) -> bool:
        peak = plan.peak_vram_mib
        if peak is None or peak < 0:
            # An unqualified GPU profile cannot be proven to fit.
            return False
        headroom = self._required_settings().warm_vram_headroom_mib
        worker = self._worker
        warm = (
            worker is not None
            and worker.fence is None
            and worker.healthy
            and worker.reuse_key == plan.reuse_key
        )
        if warm:
            resident = worker.resident_mib or 0
            needed = max(0, peak - resident) + headroom
        else:
            needed = peak + headroom
        return sample.free_mib >= needed

    # ------------------------------------------------------------------
    # execution
    # ------------------------------------------------------------------
    async def execute(self, plan: Plan, emit: Emit) -> Result:
        self._configure()
        adapter = self._adapter(plan.backend_id)
        fence = self._fences.get_or_create(
            plan.fence,
            job_id=plan.job_id,
            backend_id=plan.backend_id,
            reuse_key=plan.reuse_key,
        )
        # Keep the per-fence map bounded in a long-running Core.
        self._fences.prune()
        if plan.lane != "gpu":
            return await self._execute_cpu(plan, adapter, fence, emit)
        async with self._job_lock:
            return await self._execute_gpu(plan, adapter, fence, emit)

    async def _execute_cpu(
        self, plan: Plan, adapter: Adapter, fence: FenceState, emit: Emit
    ) -> Result:
        deadline = self._clock.monotonic() + float(plan.timeout_seconds)
        async with fence.lock:
            fence.deadline = deadline
            if self._fences.cancelled(plan.fence):
                fence.phase = gpu.CANCELLED
                raise RuntimeFault("CANCELLED", CANCELLED_MESSAGE)
            fence.phase = gpu.RUNNING
        try:
            result = await self._supervise(adapter.run(plan, emit), fence, deadline)
        except _Cancelled:
            async with fence.lock:
                fence.phase = gpu.CANCELLED
            raise RuntimeFault("CANCELLED", CANCELLED_MESSAGE) from None
        except _DeadlineExceeded:
            async with fence.lock:
                fence.phase = gpu.FAILED
            raise RuntimeFault("TIMEOUT", TIMEOUT_MESSAGE) from None
        except Exception as exc:
            async with fence.lock:
                fence.phase = gpu.FAILED
            raise self._map_failure(exc) from None
        async with fence.lock:
            fence.phase = gpu.FINISHING
        return result

    async def _execute_gpu(
        self, plan: Plan, adapter: Adapter, fence: FenceState, emit: Emit
    ) -> Result:
        # Core commits PREPARING (with the fence) immediately before this call,
        # so the monotonic deadline starts here and covers load, inference and
        # the adapter's own post-processing.
        deadline = self._clock.monotonic() + float(plan.timeout_seconds)
        async with fence.lock:
            fence.deadline = deadline
            if self._fences.cancelled(plan.fence):
                fence.phase = gpu.CANCELLED
                fence.keep_warm_forbidden = True
                raise RuntimeFault("CANCELLED", CANCELLED_MESSAGE)
            fence.phase = gpu.PENDING

        cold = False
        async with self._gpu_lock:
            if self._quarantined:
                raise RuntimeFault("CLEANUP_UNVERIFIED", QUARANTINE_MESSAGE)
            if self._offline:
                raise RuntimeFault("INTERNAL", "GPU is unavailable")
            worker = self._worker
            if (
                worker is not None
                and worker.fence is None
                and worker.healthy
                and worker.reuse_key == plan.reuse_key
            ):
                worker.fence = plan.fence
                worker.last_fence = plan.fence
                worker.job_id = plan.job_id
                worker.idle_deadline = None
            else:
                if worker is not None:
                    reclaimed = await self._stop_worker(worker, reason="worker replacement")
                    if not reclaimed:
                        async with fence.lock:
                            fence.phase = gpu.FAILED
                        fence.keep_warm_forbidden = True
                        raise RuntimeFault("CLEANUP_UNVERIFIED", CLEANUP_UNVERIFIED_MESSAGE)
                self._generation += 1
                worker = Worker(
                    reuse_key=plan.reuse_key,
                    generation=self._generation,
                    fence=plan.fence,
                    last_fence=plan.fence,
                    job_id=plan.job_id,
                )
                self._worker = worker
                cold = True
                try:
                    await asyncio.to_thread(self._unit().start)
                except Exception:
                    self._worker = None
                    async with fence.lock:
                        fence.phase = gpu.FAILED
                    fence.keep_warm_forbidden = True
                    raise RuntimeFault("WORKER_CRASH", CRASH_MESSAGE) from None
            worker.pre_load_free_mib = (
                self._last_sample.free_mib if self._last_sample is not None else None
            )
            async with fence.lock:
                fence.worker_generation = worker.generation
                fence.phase = gpu.LOADING if cold else gpu.RUNNING
            self._record()

        try:
            if cold:
                await self._emit(
                    emit, Progress(phase="LOADING", stage="loading model", percent=None)
                )
                await self._supervise(adapter.load(plan), fence, deadline)
                if self._fences.cancelled(plan.fence):
                    raise _Cancelled()
            await self._emit(emit, Progress(phase="RUNNING", stage="starting", percent=None))
            async with fence.lock:
                fence.phase = gpu.RUNNING
            result = await self._supervise(adapter.run(plan, emit), fence, deadline)
        except _Cancelled:
            await self._fail(fence, phase=gpu.CANCELLED)
            raise RuntimeFault("CANCELLED", CANCELLED_MESSAGE) from None
        except _DeadlineExceeded:
            await self._fail(fence, phase=gpu.FAILED)
            raise RuntimeFault("TIMEOUT", TIMEOUT_MESSAGE) from None
        except asyncio.CancelledError:
            await self._fail(fence, phase=gpu.FAILED)
            raise
        except Exception as exc:
            await self._fail(fence, phase=gpu.FAILED)
            raise self._map_failure(exc) from None

        async with fence.lock:
            fence.phase = gpu.FINISHING
        self._record()
        return result

    def _map_failure(self, exc: BaseException) -> RuntimeFault:
        if isinstance(exc, RuntimeFault):
            return exc
        if isinstance(exc, MemoryError):
            return RuntimeFault("GPU_OOM", OOM_MESSAGE)
        if isinstance(exc, TimeoutError):
            return RuntimeFault("TIMEOUT", TIMEOUT_MESSAGE)
        return RuntimeFault("WORKER_CRASH", CRASH_MESSAGE)

    async def _fail(self, fence: FenceState, *, phase: str) -> None:
        fence.keep_warm_forbidden = True
        async with self._gpu_lock:
            worker = self._worker
            if worker is not None and worker.fence == fence.name:
                worker.healthy = False
                reclaimed = await self._stop_worker(worker, reason="worker failure")
                if not reclaimed:
                    async with fence.lock:
                        fence.phase = phase
                    raise RuntimeFault("CLEANUP_UNVERIFIED", CLEANUP_UNVERIFIED_MESSAGE)
            async with fence.lock:
                fence.phase = phase
            self._record()

    # ------------------------------------------------------------------
    # supervision of one adapter step
    # ------------------------------------------------------------------
    async def _supervise(
        self, coro: Coroutine[Any, Any, T], fence: FenceState, deadline: float
    ) -> T:
        task = asyncio.create_task(coro)
        cancel_wait = asyncio.create_task(fence.cancel_event.wait())
        wake = asyncio.Event()
        self._wake_waiters.add(wake)
        wake_wait = asyncio.create_task(wake.wait())
        try:
            while True:
                if fence.cancel_requested or self._fences.cancelled(fence.name):
                    await self._abandon(task)
                    raise _Cancelled()
                remaining = deadline - self._clock.monotonic()
                if remaining <= 0:
                    await self._abandon(task)
                    raise _DeadlineExceeded()
                done, _ = await asyncio.wait(
                    {task, cancel_wait, wake_wait},
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if task in done:
                    return task.result()
                if cancel_wait in done:
                    await self._abandon(task)
                    raise _Cancelled()
                if wake_wait in done:
                    self._wake_waiters.discard(wake)
                    wake = asyncio.Event()
                    self._wake_waiters.add(wake)
                    wake_wait = asyncio.create_task(wake.wait())
                    continue
                await self._abandon(task)
                raise _DeadlineExceeded()
        finally:
            self._wake_waiters.discard(wake)
            for waiter in (cancel_wait, wake_wait):
                waiter.cancel()
            if not task.done():
                await self._abandon(task)

    async def _abandon(self, task: asyncio.Task[Any]) -> None:
        if task.done():
            try:
                task.exception()
            except BaseException:
                pass
            return
        task.cancel()
        try:
            await asyncio.wait({task}, timeout=ABANDON_TIMEOUT_SECONDS)
        except Exception:  # pragma: no cover - defensive
            pass

    def _wake_all(self) -> None:
        for event in list(self._wake_waiters):
            event.set()

    async def _emit(self, emit: Emit, progress: Progress) -> None:
        # Progress is advisory: a Core-side failure must not abort a job that is
        # already running on the GPU.
        try:
            await emit(progress)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # cancellation
    # ------------------------------------------------------------------
    async def cancel(self, fence: str) -> None:
        self._configure()
        state = self._fences.get(fence)
        if state is not None and state.terminal:
            # Stale or already finished fence: never touch another worker.
            return
        if not self._fences.request_cancel(fence):
            return
        if state is not None:
            state.keep_warm_forbidden = True
        self._wake_all()
        adapter = None
        if state is not None and state.backend_id is not None:
            adapter = self._adapters.get(state.backend_id)
        if adapter is not None:
            try:
                await asyncio.wait_for(
                    adapter.cancel(fence),
                    timeout=self._required_settings().cancel_grace_seconds,
                )
            except Exception:
                pass
        async with self._gpu_lock:
            worker = self._worker
            if worker is not None and worker.fence == fence:
                reclaimed = await self._stop_worker(worker, reason="cancel requested")
                if not reclaimed:
                    if state is not None:
                        async with state.lock:
                            state.phase = gpu.FAILED
                    raise RuntimeFault("CLEANUP_UNVERIFIED", CLEANUP_UNVERIFIED_MESSAGE)
        if state is not None:
            # Taken after the GPU lock: the lock order is always gpu -> fence.
            async with state.lock:
                if not state.terminal:
                    state.phase = gpu.CANCELLED
            self._record()

    # ------------------------------------------------------------------
    # release
    # ------------------------------------------------------------------
    async def finish(self, fence: str, keep_warm: bool) -> None:
        self._configure()
        state = self._fences.get(fence)
        if state is None:
            return
        async with self._gpu_lock:
            await self._observe()
            worker = self._worker
            owns = worker is not None and worker.healthy and worker.last_fence == fence
            if not owns:
                async with state.lock:
                    if not state.terminal:
                        state.phase = gpu.FINISHED
                self._record()
                return
            # A hot GPU or foreign compute seen during the job means the worker
            # is unloaded at the end of the job instead of being kept warm.
            block_warm = self._thermal_blocked(self._last_sample) or (
                (self._external_count(self._last_sample) or 0) > 0
            )
            if (
                keep_warm
                and not state.keep_warm_forbidden
                and not block_warm
                and worker is not None
            ):
                if worker.fence is None and worker.last_fence == fence:
                    # A second keep_warm must not extend the idle deadline.
                    async with state.lock:
                        state.phase = gpu.FINISHED
                    return
                worker.fence = None
                worker.last_fence = fence
                worker.job_id = None
                idle_seconds = self._required_settings().idle_seconds
                worker.idle_deadline = self._clock.monotonic() + idle_seconds
                worker.resident_mib = self._resident_estimate(worker)
                async with state.lock:
                    state.phase = gpu.FINISHED
                self._record()
                return
            reclaimed = await self._stop_worker(worker, reason="worker released")
            async with state.lock:
                if not state.terminal:
                    state.phase = gpu.FINISHED
            self._record()
            if not reclaimed:
                raise RuntimeFault("CLEANUP_UNVERIFIED", CLEANUP_UNVERIFIED_MESSAGE)

    def _resident_estimate(self, worker: Worker) -> int | None:
        if worker.pre_load_free_mib is None or self._last_sample is None:
            return None
        return max(0, worker.pre_load_free_mib - self._last_sample.free_mib)

    # ------------------------------------------------------------------
    # stop and verify
    # ------------------------------------------------------------------
    async def _stop_worker(self, worker: Worker, *, reason: str) -> bool:
        unit = self._unit()
        self._draining = True
        worker.fence = None
        worker.idle_deadline = None
        worker.job_id = None
        self._record(reason)
        try:
            worker.pids = frozenset(int(pid) for pid in unit.cgroup_pids())
        except Exception:
            worker.pids = frozenset()
        try:
            await asyncio.to_thread(unit.stop, self._required_settings().stop_grace_seconds)
        except Exception:
            pass
        verified = await self._verify(unit, worker)
        self._draining = False
        if not verified:
            worker.healthy = False
            self._quarantined = True
            self._quarantine_reason = "worker cleanup could not be verified"
            self._worker = worker
            self._record(reason)
            return False
        self._worker = None
        self._record(reason)
        return True

    async def _verify(self, unit: UnitController, worker: Worker) -> bool:
        """Unit inactive + cgroup empty + no attributed compute context.

        The unit state is polled every 100 ms for at most ``recovery_grace``
        seconds; NVML is re-sampled at most five times in that window so a real
        host is not hammered with ``nvidia-smi`` calls.
        """

        grace = self._required_settings().recovery_grace_seconds
        attempts = max(1, int(round(grace / VERIFY_POLL_SECONDS)))
        sample_every = max(1, attempts // 5)
        for index in range(attempts):
            active = True
            pids: tuple[int, ...] = ()
            try:
                active = bool(unit.is_active())
                pids = tuple(int(pid) for pid in unit.cgroup_pids())
            except Exception:
                active = True
            if not active and not pids:
                if index % sample_every == 0 or index == attempts - 1:
                    sample = await self._observe()
                    if sample is None or not (sample.compute_pids & worker.pids):
                        return True
            if index + 1 < attempts:
                await asyncio.sleep(VERIFY_POLL_SECONDS)
        return False

    async def _reclaim_known_units(self) -> bool:
        ok = True
        for unit in list(self._units.values()):
            worker = Worker(reuse_key="", generation=self._generation)
            try:
                worker.pids = frozenset(int(pid) for pid in unit.cgroup_pids())
            except Exception:
                worker.pids = frozenset()
            try:
                await asyncio.to_thread(unit.stop, self._required_settings().stop_grace_seconds)
            except Exception:
                pass
            if not await self._verify(unit, worker):
                ok = False
        return ok

    # ------------------------------------------------------------------
    # idle monitor
    # ------------------------------------------------------------------
    async def tick(self) -> None:
        """One monitor step.  Deterministic test seam; never raises."""

        self._configure()
        self._wake_all()
        try:
            async with self._gpu_lock:
                await self._observe()
                worker = self._worker
                if worker is None or worker.fence is not None:
                    self._record()
                    return
                if (self._external_count(self._last_sample) or 0) > 0:
                    await self._stop_worker(worker, reason="external GPU compute detected")
                    return
                if self._thermal_blocked(self._last_sample):
                    await self._stop_worker(worker, reason="GPU temperature above limit")
                    return
                deadline = worker.idle_deadline
                if deadline is None or self._clock.monotonic() < deadline:
                    self._record()
                    return
                generation = worker.generation
                self._draining = True
                self._record("idle deadline reached")
                if self._worker is not worker or worker.generation != generation:
                    self._draining = False
                    return
                await self._stop_worker(worker, reason="idle deadline reached")
        except RuntimeFault:
            # A failed reclaim already recorded QUARANTINED; the monitor loop
            # must survive so the status endpoint keeps reporting it.
            pass

    async def _monitor_loop(self) -> None:
        interval = 2.0
        if self._settings is not None:
            interval = self._settings.sample_interval_seconds
        while True:
            try:
                await asyncio.sleep(interval)
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover - the monitor never dies
                continue


def build_runtime(
    settings: Mapping[str, object], adapters: Mapping[str, Adapter]
) -> Runtime:
    """Composition-root entry point (frozen wave 0 signature)."""

    return RuntimeService(settings, adapters)

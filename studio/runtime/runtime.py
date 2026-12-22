"""GPU ownership, worker supervision and recovery.

Responsibilities:

* take the host lock so a second Core cannot touch the same GPU;
* observe the device (NVML) and decide whether a new GPU job may enter;
* supervise the managed worker unit *assigned to the plan's backend*: cold load,
  warm reuse, stop and *verify* the stop (explicitly inactive unit, empty
  recursive cgroup, no attributed compute context);
* serialise every fence transition and every stop on a single GPU lock;
* keep a warm worker for the same ``reuse_key`` until the idle deadline, and
  never start the next worker before the previous one is verified reclaimed;
* track ownership from before ``unit.start()`` until a verified stop, so a lost
  or cancelled start acknowledgement can never make Studio forget a worker;
* quarantine the GPU when a reclaim or an observation cannot be verified, until
  an operator repairs the unit and Studio is restarted.

Fail-closed evidence (CS-02): a missing sample, an unknown temperature, a failed
compute query, an unknown/deactivating unit state or a failed cgroup query are
*unknown*; they never admit GPU work and never prove a cleanup.

Core owns durable job rows and the dispatcher; this module never imports Core
state and never signals an external PID.
"""

from __future__ import annotations

import asyncio
import functools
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
from studio.runtime.config import (
    BackendBinding,
    ConfigError,
    RuntimeSettings,
    loopback_endpoint,
    parse_settings,
)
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
    UnitError,
)

T = TypeVar("T")

VERIFY_POLL_SECONDS = 0.1
ABANDON_TIMEOUT_SECONDS = 1.0
MONITOR_STOP_TIMEOUT_SECONDS = 1.0
#: How many times a cancellation may interrupt the partial-start recovery
#: before the Runtime gives up and quarantines instead of releasing ownership.
PARTIAL_START_CANCEL_RETRIES = 5

CLEANUP_UNVERIFIED_MESSAGE = "Worker cleanup could not be verified"
ADMISSION_WITHDRAWN_MESSAGE = "GPU admission conditions changed; the job was not started"
CANCELLED_MESSAGE = "Job was cancelled"
TIMEOUT_MESSAGE = "Job exceeded its deadline"
OOM_MESSAGE = "The GPU ran out of memory"
CRASH_MESSAGE = "The worker process failed"
QUARANTINE_MESSAGE = "GPU is quarantined pending operator recovery"
INVALID_CONFIG_MESSAGE = "Runtime configuration is invalid"
UNBOUND_BACKEND_MESSAGE = "Backend is not bound to a managed GPU unit"
CPU_UNVERIFIED_MESSAGE = "The CPU task did not stop within the bounded wait"

DEFAULT_TOTAL_MIB = 24576
DEFAULT_FREE_MIB = 24000
DEFAULT_TEMPERATURE_C = 50


class AdmissionWithdrawn(RuntimeFault):
    """Internal marker: the latest sample withdrew a start/reuse decision.

    It remains a valid public ``RuntimeFault`` (``INTERNAL``) for callers that
    only know the frozen contract.  Core can use ``wait_reason`` to requeue
    without matching a message string or changing the contract.
    """

    def __init__(self, reason: WaitReason) -> None:
        super().__init__("INTERNAL", ADMISSION_WITHDRAWN_MESSAGE)
        self.wait_reason = reason


class _Cancelled(Exception):
    """Internal signal: the fence was cancelled while a step was running.

    ``confirmed`` is False when the supervised coroutine ignored the
    cancellation and is still running after the bounded wait.
    """

    def __init__(self, *, confirmed: bool = True) -> None:
        super().__init__("cancelled")
        self.confirmed = confirmed


class _DeadlineExceeded(Exception):
    """Internal signal: the job deadline passed while a step was running."""

    def __init__(self, *, confirmed: bool = True) -> None:
        super().__init__("deadline")
        self.confirmed = confirmed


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
        self._bindings: dict[str, BackendBinding] = {}
        self._primary: UnitController | None = None
        self._unit_locks: dict[str, asyncio.Lock] = {}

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
            self._bindings = self._resolve_bindings(settings)
        except ConfigError:
            raise RuntimeFault("INTERNAL", INVALID_CONFIG_MESSAGE) from None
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
        if injected is not None and len(self._units) == 1:
            # A single injected controller answers every declared unit name, so a
            # test can drive one fake without repeating the configured name.
            only_unit = next(iter(self._units.values()))
            for name in settings.units:
                self._units.setdefault(name, only_unit)
        primary = settings.primary_unit
        if primary is not None and primary in self._units:
            self._primary = self._units[primary]
        else:
            self._primary = next(iter(self._units.values()), None)
        if self._primary is None:
            self._primary = NullUnitController()

    def _resolve_bindings(self, settings: RuntimeSettings) -> dict[str, BackendBinding]:
        """Every enabled backend resolves to exactly one unit and device.

        A binding that is missing, duplicated, refers to an unregistered service
        or to a non-loopback endpoint is refused here: ``start`` then fails and
        Core keeps CPU work available in degraded mode.  Nothing is ever stopped
        through a unit that was not bound to the plan's backend.
        """

        bindings = {item.backend_id: item for item in settings.bindings}
        # Only GPU-lane backends need a managed unit.  A CPU/remote adapter
        # (for example the mock backend alongside Stable Audio) shares the
        # process and must not be forced into a GPU binding.
        gpu_backends: set[str] = set()
        for name, adapter in self._adapters.items():
            documents = [
                document
                for document in adapter.describe()
                if isinstance(document, Mapping)
            ]
            if not documents:
                # An adapter that advertises nothing could still need a GPU
                # worker; stay conservative rather than silently unbound.
                gpu_backends.add(name)
            elif any(
                str((document.get("resources") or {}).get("lane", "cpu")) == "gpu"
                for document in documents
            ):
                gpu_backends.add(name)
        required = gpu_backends | set(bindings)
        unknown = set(bindings) - set(self._adapters)
        if unknown:
            raise ConfigError("backends")
        if bindings:
            missing = [name for name in required if name not in bindings]
            if missing:
                raise ConfigError("backends")
        elif gpu_backends:
            if len(gpu_backends) != 1 or len(self._units) != 1:
                raise ConfigError("backends")
            backend_id = next(iter(gpu_backends))
            name = next(iter(self._units))
            device = settings.device_uuid
            if settings.mode == "nvml" and not device:
                raise ConfigError("device_uuid")
            bindings = {
                backend_id: BackendBinding(
                    backend_id=backend_id,
                    unit=name,
                    device_uuid=device,
                    endpoint=None,
                    lane="gpu",
                )
            }
        elif len(self._adapters) == 1 and len(self._units) == 1:
            # A single CPU-only profile still gets one releasable unit so
            # startup reclaim and shutdown have a concrete target.
            backend_id = next(iter(self._adapters))
            name = next(iter(self._units))
            bindings = {
                backend_id: BackendBinding(
                    backend_id=backend_id,
                    unit=name,
                    device_uuid=settings.device_uuid,
                    endpoint=None,
                    lane="gpu",
                )
            }
        elif self._adapters:
            raise ConfigError("backends")
        for binding in bindings.values():
            if binding.unit is not None and binding.unit not in self._units:
                raise ConfigError("backends")
        return bindings

    def _required_settings(self) -> RuntimeSettings:
        if self._settings is None:
            return self._configure()
        return self._settings

    def _shared_external_policy(self) -> bool:
        """Whether external compute contexts are telemetry, not admission blockers."""

        return self._required_settings().external_compute_policy == "shared"

    def _unit(self) -> UnitController:
        """The primary unit (startup reclaim only; never a plan target)."""

        if self._primary is None:
            self._configure()
        return self._primary or NullUnitController()

    def _binding_for(self, backend_id: str) -> BackendBinding | None:
        if self._settings is None:
            self._configure()
        return self._bindings.get(backend_id)

    def _require_device_identity(self) -> None:
        """One Studio owns one GPU: lock, observer, binding and worker agree.

        ``RuntimeSettings.device_uuid`` is the identity the host lock, the NVML
        observer and every admission decision use.  A GPU binding that names a
        different device, or a bound GPU with no global identity, is refused
        before any unit is started, stopped or reclaimed (S03).  Multi-GPU
        ownership is deliberately not supported.
        """

        settings = self._required_settings()
        global_device = settings.device_uuid
        for binding in self._bindings.values():
            if binding.lane != "gpu" or binding.unit is None:
                continue
            if not global_device or binding.device_uuid != global_device:
                raise RuntimeFault("INTERNAL", INVALID_CONFIG_MESSAGE)

    def _require_endpoint_policy(self) -> None:
        """A managed GPU endpoint must be a fixed loopback URL (S02).

        The check is part of the ownership validation: a non-loopback endpoint
        refuses startup before the host lock and every unit action, and every
        GPU plan re-checks it so no adapter request can leave the host.
        """

        for binding in self._bindings.values():
            if binding.lane != "gpu" or binding.unit is None:
                continue
            if (
                binding.endpoint is not None
                and loopback_endpoint(binding.endpoint) is None
            ):
                raise RuntimeFault("INTERNAL", INVALID_CONFIG_MESSAGE)

    def _require_gpu_binding(self, backend_id: str) -> BackendBinding:
        binding = self._binding_for(backend_id)
        if binding is None or binding.lane != "gpu" or binding.unit is None:
            raise RuntimeFault("INTERNAL", UNBOUND_BACKEND_MESSAGE)
        # Every GPU plan is admitted, started and reclaimed under the single
        # validated device identity and endpoint policy.
        self._require_device_identity()
        self._require_endpoint_policy()
        return binding

    def _unit_for(self, backend_id: str) -> UnitController:
        binding = self._require_gpu_binding(backend_id)
        return self._unit_by_name(binding.unit or "")

    def _unit_by_name(self, name: str) -> UnitController:
        if not name:
            return NullUnitController()
        unit = self._units.get(name)
        if unit is None:
            # Never fall back to "some other unit": an unknown target is refused.
            raise UnitError("unit is not registered")
        return unit

    @property
    def unit_bindings(self) -> Mapping[str, tuple[str | None, str | None, str | None]]:
        """Diagnostics: ``backend_id -> (unit, device_uuid, endpoint)``."""

        return {
            backend_id: (item.unit, item.device_uuid, item.endpoint)
            for backend_id, item in self._bindings.items()
        }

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
        # Refuse a mismatched GPU identity or a non-loopback endpoint before the
        # host lock is taken and before any unit is started, stopped or
        # reclaimed (S02/S03).
        self._require_device_identity()
        self._require_endpoint_policy()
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
                    # Includes a partially started worker: ownership is kept from
                    # before unit.start() until a verified stop.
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
        sample = with_timestamp(sample, observed_at)
        self._last_sample = sample
        self._track_thermal(sample)
        # A successful query that omits the temperature or the compute list is
        # *unknown*, not "cool" and not "no compute": it may not admit GPU work.
        if not sample.compute_known:
            self._offline = True
            self._offline_reason = "GPU compute state is unavailable"
        elif not sample.temperature_known:
            self._offline = True
            self._offline_reason = "GPU temperature is unavailable"
        else:
            self._offline = False
            self._offline_reason = None
        self._record()
        return sample

    def _evidence_ok(self, sample: Sample | None) -> bool:
        """A fresh sample with both the compute list and the temperature known."""

        return sample is not None and sample.complete

    def _track_thermal(self, sample: Sample) -> None:
        settings = self._required_settings()
        temperature = sample.temperature_c
        if temperature is None:
            # An unknown temperature is never a cooling sample.
            self._cool_samples = 0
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

    def _note_attribution(self, worker: Worker, pids: Sequence[int]) -> None:
        """Record PIDs a successful cgroup read proved belong to the worker.

        An empty read is *not* proof of attribution: the worker may still own a
        compute context the cgroup did not expose.  Only a non-empty successful
        observation raises ``attribution_known``.  This keeps the historical
        union; ``pre_stop_complete`` is set only by a pre-stop observation.
        """

        known = frozenset(int(pid) for pid in pids)
        if not known:
            return
        worker.pids = worker.pids | known
        worker.attribution_known = True

    def _observe_attribution(
        self, worker: Worker, unit: UnitController, *, inactive_is_clean: bool = False
    ) -> None:
        """Take the pre-stop observation and record whether it was complete.

        ``worker.pre_stop_complete`` is reset by :meth:`_stop_worker` before
        this call, so it always describes the *current* stop.  Historical
        ``worker.pids`` are kept for the disjointness test, but they can never
        stand in for a failed or empty-while-active read (S04).
        """

        try:
            pids = tuple(int(pid) for pid in unit.cgroup_pids())
        except Exception:
            # A failed query is unknown, never "no PIDs".
            return
        if pids:
            self._note_attribution(worker, pids)
            worker.pre_stop_complete = True
            return
        if not inactive_is_clean:
            return
        try:
            if not bool(unit.is_active()):
                # The unit was provably inactive before the stop: nothing was
                # running under it, so any residual compute is external and can
                # be told apart.  An *active* empty cgroup stays unknown.
                worker.attribution_known = True
                worker.pre_stop_complete = True
        except Exception:
            # An unreadable state is unknown, not a clean attribution.
            return

    def _managed_pids(self) -> frozenset[int]:
        worker = self._worker
        if worker is None:
            return frozenset()
        try:
            pids = tuple(int(pid) for pid in self._unit_by_name(worker.unit_name).cgroup_pids())
        except Exception:
            return worker.pids
        self._note_attribution(worker, pids)
        return worker.pids

    def _external_count(self, sample: Sample | None) -> int | None:
        """``None`` means the compute state is unknown; never read it as zero."""

        if sample is None or sample.compute_pids is None:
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
        if not self._shared_external_policy() and (
            self._external_count(self._last_sample) or 0
        ) > 0:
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
        self._require_gpu_binding(plan.backend_id)
        async with self._gpu_lock:
            sample = await self._observe()
            reason = self._admission_block(sample)
            if reason is not None:
                return reason
            worker = self._worker
            if worker is not None and worker.fence is None:
                # CS-11: the idle deadline and the reuse key are part of the
                # admission decision, not only of the monitor tick.  A stale or
                # mismatched warm worker is reclaimed *before* the memory
                # decision so the old resident estimate is never reused.
                expired = self._idle_expired(worker)
                if expired or worker.reuse_key != plan.reuse_key:
                    label = "idle deadline reached" if expired else "worker replacement"
                    if not await self._stop_worker(worker, reason=label):
                        return "gpu_quarantined"
                    sample = await self._observe()
            return self._admission_decision(plan, sample)

    def _admission_decision(self, plan: Plan, sample: Sample | None) -> WaitReason | None:
        """The full admission gate, shared by ``admit`` and ``execute`` (R03).

        ``execute`` must reach the same conclusion as ``admit`` immediately
        before it starts or reuses a worker; anything else lets a condition that
        collapsed between the two calls slip through.
        """

        reason = self._admission_block(sample)
        if reason is not None:
            return reason
        if not self._fits(plan, sample):
            return "gpu_memory"
        return None

    def _withdraw_admission(self, reason: WaitReason) -> RuntimeFault:
        """Refuse a start/reuse whose admission condition collapsed.

        The frozen contract has no wait-reason fault code, so the Runtime returns
        a sanitised ``INTERNAL`` fault *before* touching the unit or adapter.
        Core reads ``wait_reason`` (a ``Runtime``-internal attribute) and
        requeues the job instead of failing it; the public error enum is
        unchanged.
        """

        self._record(f"admission withdrawn: {reason}")
        return AdmissionWithdrawn(reason)

    def _admission_block(self, sample: Sample | None) -> WaitReason | None:
        if self._quarantined:
            return "gpu_quarantined"
        if self._offline or sample is None:
            return "gpu_offline"
        if not self._evidence_ok(sample):
            return "gpu_offline"
        if not self._shared_external_policy() and (
            self._external_count(sample) or 0
        ) > 0:
            return "gpu_external"
        if self._thermal_blocked(sample):
            return "gpu_thermal"
        return None

    def _idle_expired(self, worker: Worker) -> bool:
        deadline = worker.idle_deadline
        return deadline is not None and self._clock.monotonic() >= deadline

    def _fits(self, plan: Plan, sample: Sample | None) -> bool:
        if sample is None:  # pragma: no cover - callers check the evidence first
            return False
        peak = plan.peak_vram_mib
        if peak is None or peak < 0:
            # An unqualified GPU profile cannot be proven to fit.
            return False
        settings = self._required_settings()
        headroom = settings.warm_vram_headroom_mib
        if settings.external_compute_policy == "shared":
            # Resident deltas mix own residency with foreign allocations and
            # releases; shared mode always budgets the full qualified peak.
            needed = peak + headroom
        else:
            worker = self._worker
            warm = (
                worker is not None
                and worker.fence is None
                and worker.healthy
                and worker.reuse_key == plan.reuse_key
                and not self._idle_expired(worker)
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
            lane=plan.lane,
        )
        # Keep the per-fence map bounded in a long-running Core.
        self._fences.prune()
        if plan.lane != "gpu":
            return await self._execute_cpu(plan, adapter, fence, emit)
        self._require_gpu_binding(plan.backend_id)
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
        except _Cancelled as exc:
            async with fence.lock:
                fence.phase = gpu.CANCELLED
            if not exc.confirmed:
                # The task ignored the cancellation: never report a clean stop.
                raise RuntimeFault("CLEANUP_UNVERIFIED", CPU_UNVERIFIED_MESSAGE) from None
            raise RuntimeFault("CANCELLED", CANCELLED_MESSAGE) from None
        except _DeadlineExceeded as exc:
            async with fence.lock:
                fence.phase = gpu.FAILED
            if not exc.confirmed:
                raise RuntimeFault("CLEANUP_UNVERIFIED", CPU_UNVERIFIED_MESSAGE) from None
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
        start_failure: BaseException | None = None
        worker: Worker
        async with self._gpu_lock:
            if self._quarantined:
                raise RuntimeFault("CLEANUP_UNVERIFIED", QUARANTINE_MESSAGE)
            sample = await self._observe()
            if self._offline or not self._evidence_ok(sample):
                # A transiently missing/incomplete sample before any unit or
                # adapter action is a wait, not a failure: Core requeues on
                # ``gpu_offline`` and retries after recovery (S07).
                raise self._withdraw_admission("gpu_offline")
            worker = self._worker
            if worker is not None and worker.fence is None and not worker.healthy:
                if not await self._stop_worker(worker, reason="unhealthy worker"):
                    raise RuntimeFault("CLEANUP_UNVERIFIED", CLEANUP_UNVERIFIED_MESSAGE)
                worker = None
                sample = await self._observe()
                if self._offline or not self._evidence_ok(sample):
                    raise self._withdraw_admission("gpu_offline")
            if worker is not None and worker.fence is None:
                expired = self._idle_expired(worker)
                if expired or worker.reuse_key != plan.reuse_key:
                    label = "idle deadline reached" if expired else "worker replacement"
                    if not await self._stop_worker(worker, reason=label):
                        raise RuntimeFault("CLEANUP_UNVERIFIED", CLEANUP_UNVERIFIED_MESSAGE)
                    worker = None
                    # Re-apply admission on the sample taken *after* the stale
                    # worker was reclaimed (R03).
                    sample = await self._observe()
                    if self._offline or not self._evidence_ok(sample):
                        raise self._withdraw_admission("gpu_offline")
            warm = (
                worker is not None
                and worker.fence is None
                and worker.healthy
                and worker.reuse_key == plan.reuse_key
                and not self._idle_expired(worker)
            )
            if warm:
                # R03: a warm reuse is admitted only by the latest observation.
                assert worker is not None
                reason = self._admission_decision(plan, sample)
                if reason is not None:
                    raise self._withdraw_admission(reason)
                worker.fence = plan.fence
                worker.last_fence = plan.fence
                worker.job_id = plan.job_id
                worker.idle_deadline = None
                worker.idle_confirmed = False
            else:
                if worker is not None and not await self._stop_worker(
                    worker, reason="worker replacement"
                ):
                    async with fence.lock:
                        fence.phase = gpu.FAILED
                    fence.keep_warm_forbidden = True
                    raise RuntimeFault("CLEANUP_UNVERIFIED", CLEANUP_UNVERIFIED_MESSAGE)
                worker = None
                # The cold start is decided on this exact fresh sample: never on
                # an older ``_last_sample`` (R03).  A missing sample here is
                # still before any side effect, so it is a requeue (S07).
                sample = await self._observe()
                if self._offline or not self._evidence_ok(sample):
                    raise self._withdraw_admission("gpu_offline")
                reason = self._admission_decision(plan, sample)
                if reason is not None:
                    raise self._withdraw_admission(reason)
                # The binding name is the key of ``self._units`` (a controller's
                # own ``name`` may differ for an injected fake).
                binding = self._require_gpu_binding(plan.backend_id)
                unit = self._unit_by_name(binding.unit or "")
                self._generation += 1
                worker = Worker(
                    reuse_key=plan.reuse_key,
                    generation=self._generation,
                    unit_name=binding.unit or "",
                    fence=plan.fence,
                    last_fence=plan.fence,
                    job_id=plan.job_id,
                )
                # Ownership starts here, before the start call: if the call
                # raises, hangs or is cancelled the reference is never dropped.
                self._worker = worker
                cold = True
                # The resident estimate is measured against the free memory
                # *before this generation loaded*; a warm reuse must not
                # overwrite it with an already-resident sample.
                worker.pre_load_free_mib = sample.free_mib
                try:
                    await self._unit_start(unit)
                except BaseException as exc:
                    start_failure = exc
            if start_failure is None:
                async with fence.lock:
                    fence.worker_generation = worker.generation
                    fence.phase = gpu.LOADING if cold else gpu.RUNNING
                self._record()

        if start_failure is not None:
            verified = await self._recover_partial_start(worker, fence)
            if isinstance(start_failure, asyncio.CancelledError):
                raise start_failure
            if not isinstance(start_failure, Exception):  # KeyboardInterrupt, SystemExit
                raise start_failure
            if verified:
                raise RuntimeFault("WORKER_CRASH", CRASH_MESSAGE) from None
            raise RuntimeFault("CLEANUP_UNVERIFIED", CLEANUP_UNVERIFIED_MESSAGE) from None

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

    async def _recover_partial_start(self, worker: Worker, fence: FenceState) -> bool:
        """Stop and verify a start whose acknowledgement was lost or cancelled.

        The stop must finish before the ownership decision is made, so a second
        cancellation cannot skip the reclaim.  If the reclaim cannot be verified
        the worker reference is kept and the GPU is quarantined.
        """

        worker.healthy = False
        worker.uncertain = True

        async def recover() -> bool:
            async with self._gpu_lock:
                return await self._stop_worker(worker, reason="partial start")

        task = asyncio.ensure_future(recover())
        for _ in range(PARTIAL_START_CANCEL_RETRIES):
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                if task.done():
                    return self._task_result(task)
                continue
        # Repeated cancellation: fail closed and keep the ownership record.
        self._quarantined = True
        self._quarantine_reason = "worker start could not be confirmed"
        self._worker = worker
        self._record("worker start could not be confirmed")
        return False

    @staticmethod
    def _task_result(task: asyncio.Task[bool]) -> bool:
        if task.cancelled():
            return False
        if task.exception() is not None:
            return False
        return bool(task.result())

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
                    confirmed = await self._abandon(task)
                    raise _Cancelled(confirmed=confirmed)
                remaining = deadline - self._clock.monotonic()
                if remaining <= 0:
                    confirmed = await self._abandon(task)
                    raise _DeadlineExceeded(confirmed=confirmed)
                done, _ = await asyncio.wait(
                    {task, cancel_wait, wake_wait},
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if task in done:
                    return task.result()
                if cancel_wait in done:
                    confirmed = await self._abandon(task)
                    raise _Cancelled(confirmed=confirmed)
                if wake_wait in done:
                    self._wake_waiters.discard(wake)
                    wake = asyncio.Event()
                    self._wake_waiters.add(wake)
                    wake_wait = asyncio.create_task(wake.wait())
                    continue
                confirmed = await self._abandon(task)
                raise _DeadlineExceeded(confirmed=confirmed)
        finally:
            self._wake_waiters.discard(wake)
            for waiter in (cancel_wait, wake_wait):
                waiter.cancel()
            if not task.done():
                await self._abandon(task)

    async def _abandon(self, task: asyncio.Task[Any]) -> bool:
        """Cancel one supervised step; ``False`` means it is still running."""

        if task.done():
            try:
                task.exception()
            except BaseException:
                pass
            return True
        task.cancel()
        try:
            await asyncio.wait({task}, timeout=ABANDON_TIMEOUT_SECONDS)
        except Exception:  # pragma: no cover - defensive
            pass
        return task.done()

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
    # unit calls (serialised per unit)
    # ------------------------------------------------------------------
    def _unit_lock(self, unit: UnitController) -> asyncio.Lock:
        key = unit.name or "unit"
        lock = self._unit_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._unit_locks[key] = lock
        return lock

    async def _unit_call(self, unit: UnitController, func: Any, *args: Any) -> Any:
        """Run one blocking unit call; a cancelled call keeps the unit locked.

        ``systemctl`` cannot be cancelled once the thread started, so the
        per-unit lock is released only when the call really returns.  A stop
        requested during a start therefore waits for the start to finish and
        then stops and verifies it (CS-03) instead of racing it.
        """

        lock = self._unit_lock(unit)
        await lock.acquire()
        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(None, functools.partial(func, *args))
        released = False
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            future.add_done_callback(lambda _future: lock.release())
            released = True
            raise
        finally:
            if not released:
                lock.release()

    async def _unit_start(self, unit: UnitController) -> None:
        await self._unit_call(unit, unit.start)

    async def _unit_stop(self, unit: UnitController) -> None:
        await self._unit_call(unit, unit.stop, self._required_settings().stop_grace_seconds)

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
        # Only a GPU fence can own the managed worker.  A CPU/remote fence never
        # waits for the GPU lock, so a stop or observation held elsewhere cannot
        # stall a CPU cancellation (T05).  A fence that is not registered at all
        # cannot own the worker either: ``execute`` registers the fence before
        # ``_execute_gpu`` assigns ``worker.fence``.
        if state is not None and state.requires_gpu_lock:
            async with self._gpu_lock:
                worker = self._worker
                if worker is not None and worker.fence == fence:
                    reclaimed = await self._stop_worker(worker, reason="cancel requested")
                    if not reclaimed:
                        async with state.lock:
                            state.phase = gpu.FAILED
                        raise RuntimeFault("CLEANUP_UNVERIFIED", CLEANUP_UNVERIFIED_MESSAGE)
        if state is not None:
            # Taken after the GPU lock: the lock order is always gpu -> fence.
            async with state.lock:
                if not state.terminal:
                    state.phase = gpu.CANCELLED
            if state.requires_gpu_lock:
                self._record()

    # ------------------------------------------------------------------
    # release
    # ------------------------------------------------------------------
    async def finish(self, fence: str, keep_warm: bool) -> None:
        self._configure()
        state = self._fences.get(fence)
        if state is None:
            return
        if not state.requires_gpu_lock:
            # A CPU/remote fence owns no worker and no GPU slot: its completion
            # only touches its own fence.  It must not queue behind a GPU stop or
            # a GPU observation holding ``_gpu_lock`` (T05).
            async with state.lock:
                if not state.terminal:
                    state.phase = gpu.FINISHED
            return
        async with self._gpu_lock:
            sample = await self._observe()
            worker = self._worker
            owns = worker is not None and worker.last_fence == fence and not worker.stopped
            if not owns:
                async with state.lock:
                    if not state.terminal:
                        state.phase = gpu.FINISHED
                self._record()
                return
            assert worker is not None
            # A hot GPU, unknown evidence (missing sample, unknown temperature
            # or compute list), or foreign compute under strict means the
            # worker is unloaded instead of being kept warm; shared treats
            # external contexts as telemetry only.
            keep = (
                keep_warm
                and worker.healthy
                and not worker.uncertain
                and not state.keep_warm_forbidden
                and self._evidence_ok(sample)
                and not self._thermal_blocked(sample)
                and (
                    self._shared_external_policy()
                    or (self._external_count(sample) or 0) == 0
                )
            )
            if keep:
                idle_seconds = self._required_settings().idle_seconds
                if worker.fence is None:
                    # A second ``finish(fence, keep_warm=True)`` is the caller's
                    # commit confirmation: it refreshes the idle deadline once,
                    # because the frozen contract has no ``confirm_commit``.
                    if not worker.idle_confirmed:
                        worker.idle_deadline = self._clock.monotonic() + idle_seconds
                        worker.idle_confirmed = True
                    async with state.lock:
                        state.phase = gpu.FINISHED
                    self._record()
                    return
                worker.fence = None
                worker.last_fence = fence
                worker.job_id = None
                worker.idle_deadline = self._clock.monotonic() + idle_seconds
                worker.idle_confirmed = False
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
        if worker.stopped:
            if self._worker is worker:
                self._worker = None
            return True
        try:
            unit = self._unit_by_name(worker.unit_name)
        except UnitError:
            self._quarantined = True
            self._quarantine_reason = "worker unit is not registered"
            self._worker = worker
            self._record(reason)
            return False
        self._draining = True
        worker.fence = None
        worker.idle_deadline = None
        worker.job_id = None
        self._record(reason)
        # Keep the union of PIDs seen earlier: a failed query must not erase the
        # attribution we already have, and only a non-empty successful read is
        # proof (R04).  The *freshness* flag starts false: a failed or
        # empty-while-active read now makes this stop incomplete even though
        # older PIDs are still known (S04).
        worker.pre_stop_complete = False
        self._observe_attribution(worker, unit, inactive_is_clean=True)
        try:
            await self._unit_stop(unit)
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
        worker.stopped = True
        self._worker = None
        self._record(reason)
        return True

    async def _verify(self, unit: UnitController, worker: Worker) -> bool:
        """Explicitly inactive unit + empty recursive cgroup + no residual context.

        The unit state is polled every 100 ms for at most ``recovery_grace``
        seconds; NVML is re-sampled at most five times in that window so a real
        host is not hammered with ``nvidia-smi`` calls.  Unknown evidence is
        never accepted as proof.

        A surviving compute context is only excused when *this* stop's pre-stop
        cgroup read proved which PIDs belonged to this worker and the residual
        PIDs are disjoint from the union of every known PID.  A stale success
        from an earlier read, an empty read while the unit was active, or a
        failed read therefore cannot turn a leaked context into a successful
        stop (R04/S04).
        """

        grace = self._required_settings().recovery_grace_seconds
        attempts = max(1, int(round(grace / VERIFY_POLL_SECONDS)))
        sample_every = max(1, attempts // 5)
        for index in range(attempts):
            stopped = False
            pids: tuple[int, ...] | None = None
            try:
                stopped = not bool(unit.is_active())
                pids = tuple(int(pid) for pid in unit.cgroup_pids())
            except Exception:
                stopped = False
                pids = None
            if stopped and pids == () and (index % sample_every == 0 or index == attempts - 1):
                sample = await self._observe()
                if sample is not None and sample.compute_pids is not None:
                    residual = sample.compute_pids
                    if not residual:
                        return True
                    if worker.pre_stop_complete and residual.isdisjoint(worker.pids):
                        return True
            if index + 1 < attempts:
                await asyncio.sleep(VERIFY_POLL_SECONDS)
        return False

    async def _reclaim_known_units(self) -> bool:
        ok = True
        for name, unit in list(self._units.items()):
            worker = Worker(reuse_key="", generation=self._generation, unit_name=name)
            self._observe_attribution(worker, unit, inactive_is_clean=True)
            try:
                await self._unit_stop(unit)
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
                sample = await self._observe()
                worker = self._worker
                if worker is None or worker.fence is not None:
                    self._record()
                    return
                if not self._shared_external_policy() and (
                    self._external_count(sample) or 0
                ) > 0:
                    await self._stop_worker(worker, reason="external GPU compute detected")
                    return
                if self._thermal_blocked(sample):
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

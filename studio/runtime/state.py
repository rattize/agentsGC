"""Runtime state vocabulary and the warm-worker record.

The state is *derived* from the quarantine flag, observation health, the worker
and the latest sample instead of being stored as a mutable enum.  That removes
a whole class of "state says IDLE but a worker is running" bugs.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from studio.runtime.nvml import Sample

IDLE = "IDLE"
OFFLINE = "OFFLINE"
RESERVED = "RESERVED"
RESIDENT_IDLE = "RESIDENT_IDLE"
DRAINING = "DRAINING"
BLOCKED_EXTERNAL = "BLOCKED_EXTERNAL"
BLOCKED_THERMAL = "BLOCKED_THERMAL"
QUARANTINED = "QUARANTINED"

GPU_STATES = (
    OFFLINE,
    IDLE,
    RESERVED,
    RESIDENT_IDLE,
    DRAINING,
    BLOCKED_EXTERNAL,
    BLOCKED_THERMAL,
    QUARANTINED,
)

# Fence phases.  Only the terminal ones release the fence.
PENDING = "PENDING"
LOADING = "LOADING"
RUNNING = "RUNNING"
FINISHING = "FINISHING"
FINISHED = "FINISHED"
CANCELLED = "CANCELLED"
FAILED = "FAILED"
TERMINAL_PHASES = frozenset({FINISHED, CANCELLED, FAILED})


@dataclass
class Worker:
    """A managed worker process currently owning (part of) the GPU."""

    reuse_key: str
    generation: int
    unit_name: str = ""
    fence: str | None = None
    last_fence: str | None = None
    job_id: str | None = None
    idle_deadline: float | None = None
    idle_confirmed: bool = False
    resident_mib: int | None = None
    pre_load_free_mib: int | None = None
    pids: frozenset[int] = field(default_factory=frozenset)
    #: Attribution is complete enough to judge residual compute.  True when a
    #: successful *non-empty* cgroup read proved which PIDs belong to this
    #: worker, or when the unit was already provably inactive before the stop
    #: (nothing ran, so residual compute is external).  A failed or
    #: empty-while-active read is not proof (CS-02/R04): surviving compute may
    #: only be excused when attribution is known and the residual PIDs are
    #: disjoint from ``pids``.
    attribution_known: bool = False
    #: Freshness of *this* stop's pre-stop observation.  Reset before every
    #: stop and set only by a trustworthy pre-stop read.  ``attribution_known``
    #: keeps the historical union of PIDs; a later failed read must not reuse it
    #: as a complete snapshot (S04).
    pre_stop_complete: bool = False
    healthy: bool = True
    #: The start was requested but never acknowledged: the unit may be running.
    uncertain: bool = False
    #: A stop has been *verified* for this record; never signal it again.
    stopped: bool = False


@dataclass(frozen=True)
class Transition:
    """One audit entry.  ``reason`` is a short public string, never a path."""

    at: float
    state: str
    reason: str | None


def external_compute_count(sample: Sample | None, managed_pids: frozenset[int]) -> int | None:
    """Compute PIDs on the device that do not belong to our managed unit.

    ``None`` means "unknown" (no sample, or the compute query failed) and must
    never be read as zero external processes.
    """

    if sample is None or sample.compute_pids is None:
        return None
    return len(sample.compute_pids - managed_pids)

"""Per-fence state machine.

Every transition of one fence is serialised by that fence's own
``asyncio.Lock``; a fence never observes or mutates another fence.  Cancellation
intent is recorded before ``execute`` starts so a cancel that loses the race to
the dispatcher still prevents the load.  Names are UUIDs, so an old fence name
can never collide with a newer one: a stale cancel is a no-op.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field

from studio.runtime.state import PENDING, TERMINAL_PHASES


@dataclass
class FenceState:
    name: str
    #: Lane of the ``Plan`` that owns this fence (``"cpu"``, ``"gpu"`` or
    #: ``"remote"``).  ``None`` is the conservative default for callers that
    #: predate the field: an unknown lane keeps the GPU lock, because releasing
    #: it early could let a second GPU worker start (T05).
    lane: str | None = None
    job_id: str | None = None
    backend_id: str | None = None
    reuse_key: str | None = None
    phase: str = PENDING
    cancel_requested: bool = False
    worker_generation: int = 0
    deadline: float | None = None
    keep_warm_forbidden: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def terminal(self) -> bool:
        return self.phase in TERMINAL_PHASES

    @property
    def requires_gpu_lock(self) -> bool:
        """Whether ``finish``/``cancel`` must serialise against GPU state.

        Only a GPU fence owns a managed worker and the GPU slot.  A CPU (or
        remote) fence touches nothing outside itself, so it must complete even
        while another task holds ``RuntimeService._gpu_lock`` for a stop or an
        observation.  An unknown lane stays on the GPU side of the lock.
        """

        return self.lane is None or self.lane == "gpu"


class FenceRegistry:
    """Owns fence state plus the bounded history of cancellation intents."""

    def __init__(self, *, history: int = 512) -> None:
        self._fences: dict[str, FenceState] = {}
        self._intents: OrderedDict[str, None] = OrderedDict()
        self._history = max(1, history)

    # -- lookup ---------------------------------------------------------
    def get(self, name: str) -> FenceState | None:
        return self._fences.get(name)

    def get_or_create(
        self,
        name: str,
        *,
        job_id: str | None = None,
        backend_id: str | None = None,
        reuse_key: str | None = None,
        lane: str | None = None,
    ) -> FenceState:
        state = self._fences.get(name)
        if state is None:
            state = FenceState(name=name)
            self._fences[name] = state
        if job_id is not None:
            state.job_id = job_id
        if backend_id is not None:
            state.backend_id = backend_id
        if reuse_key is not None:
            state.reuse_key = reuse_key
        if lane is not None:
            state.lane = lane
        if self.cancelled(name):
            state.cancel_requested = True
            state.cancel_event.set()
        return state

    # -- cancellation ---------------------------------------------------
    def cancelled(self, name: str) -> bool:
        return name in self._intents

    def request_cancel(self, name: str) -> bool:
        """Record the intent.  Returns ``False`` when it was already recorded."""

        if name in self._intents:
            return False
        self._intents[name] = None
        while len(self._intents) > self._history:
            self._intents.popitem(last=False)
        state = self._fences.get(name)
        if state is not None:
            state.cancel_requested = True
            state.cancel_event.set()
        return True

    # -- bookkeeping ----------------------------------------------------
    def finish(self, name: str, phase: str) -> None:
        state = self._fences.get(name)
        if state is not None:
            state.phase = phase

    def prune(self, *, keep: int = 64) -> None:
        """Drop terminal fences, keeping a short tail for idempotent callers."""

        finished = [name for name, state in self._fences.items() if state.terminal]
        for name in finished[:-keep] if keep else finished:
            self._fences.pop(name, None)

    def __len__(self) -> int:
        return len(self._fences)

"""Runtime factory and GPU ownership implementation.

``build_runtime`` is the frozen composition-root entry point declared in
``docs/TASKS.md``::

    studio.runtime.build_runtime(
        settings: Mapping[str, object], adapters: Mapping[str, Adapter]
    ) -> Runtime

The factory performs no I/O.  ``Runtime.start()`` acquires the host lock,
reclaims every known managed unit and starts the idle monitor; ``close()``
stops the worker, verifies the stop and releases the lock.
"""

from __future__ import annotations

from studio.runtime.runtime import RuntimeService, build_runtime

__all__ = ["RuntimeService", "build_runtime"]

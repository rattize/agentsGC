"""Backend adapter factory (wave 0 stub).

Owned by the Backends role.  ``build_adapters`` is the frozen composition-root
entry point declared in ``docs/TASKS.md``:

    studio.backends.build_adapters(
        settings: Mapping[str, Mapping[str, object]]
    ) -> Mapping[str, Adapter]

The wave 0 stub returns no adapters so the control plane can boot before the
deterministic mock backends land.
"""

from __future__ import annotations

from collections.abc import Mapping

from studio.contracts.adapter import Adapter

__all__ = ["build_adapters"]


def build_adapters(settings: Mapping[str, Mapping[str, object]]) -> Mapping[str, Adapter]:
    """Build adapters from the ``backends`` section of the configuration."""
    return {}

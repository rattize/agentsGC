"""Backend adapter factory.

``build_adapters`` is the frozen composition-root entry point declared in
``docs/TASKS.md``:

    studio.backends.build_adapters(
        settings: Mapping[str, Mapping[str, object]]
    ) -> Mapping[str, Adapter]

The mapping is the ``backends`` section of the operator configuration.  Keys
are backend slugs; values declare a ``type`` and the adapter-specific settings.
The factory is synchronous and performs no network I/O.  Unknown backend types
are ignored so a newer configuration cannot stop the control plane from booting.
"""

from __future__ import annotations

from collections.abc import Mapping

from studio.backends.mock import MockAdapter
from studio.backends.stable_audio import StableAudioAdapter
from studio.contracts.adapter import Adapter

__all__ = ["build_adapters"]

_STABLE_AUDIO_DRIVERS = frozenset({"stable-audio", "stable_audio"})


def build_adapters(settings: Mapping[str, Mapping[str, object]]) -> Mapping[str, Adapter]:
    """Build adapters from the ``backends`` section of the configuration."""
    adapters: dict[str, Adapter] = {}
    for backend_id, raw in settings.items():
        if not isinstance(backend_id, str) or not isinstance(raw, Mapping):
            continue
        backend_type = raw.get("type")
        if backend_type == "mock":
            # A disabled backend stays registered so its models remain visible
            # as "disabled" and submission returns 503 MODEL_UNAVAILABLE
            # instead of pretending the model never existed (A12).
            adapters[backend_id] = MockAdapter(backend_id, raw)
            continue
        if backend_type in ("http", "stable-audio"):
            driver = raw.get("driver", backend_id)
            if backend_type == "stable-audio" or driver in _STABLE_AUDIO_DRIVERS:
                adapters[backend_id] = StableAudioAdapter(backend_id, raw)
            continue
    return adapters

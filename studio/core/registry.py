"""Model registry.

Adapters declare the models they can serve through ``Adapter.describe``.  Core
reconciles those declarations with the operator configuration and exposes the
public ``Model`` documents.  ``describe`` and ``health`` never start inference.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from studio.contracts.adapter import Adapter
from studio.core import schema

REQUIRED_FIELDS = (
    "id",
    "version",
    "name",
    "backend_id",
    "modality",
    "installation",
    "availability",
    "mock",
    "input_schema",
    "resources",
    "output_formats",
    "license_url",
)


class RegistryError(RuntimeError):
    """An adapter declaration does not satisfy the public Model contract."""


@dataclass(frozen=True)
class ModelDefinition:
    """One model as the catalogue currently advertises it.

    ``document`` carries the *dynamic* declaration: availability, installation
    and the observed capability schema may be refreshed after a health probe.
    ``execution`` is the declaration captured at registration and is what the
    execution digest is derived from, so a health-driven ``maximum``/``default``
    change can never invalidate an already accepted queued job.
    """

    document: Mapping[str, Any]
    execution: Mapping[str, Any] | None = None
    declared_availability: str | None = None
    health: str = "ok"
    cold_start_ready: bool = False

    @property
    def id(self) -> str:
        return str(self.document["id"])

    @property
    def version(self) -> str:
        return str(self.document["version"])

    @property
    def key(self) -> tuple[str, str]:
        return (self.id, self.version)

    @property
    def backend_id(self) -> str:
        return str(self.document["backend_id"])

    @property
    def modality(self) -> str:
        return str(self.document["modality"])

    @property
    def mock(self) -> bool:
        return bool(self.document["mock"])

    @property
    def availability(self) -> str:
        return str(self.document["availability"])

    @property
    def installation(self) -> str:
        return str(self.document["installation"])

    @property
    def resources(self) -> Mapping[str, Any]:
        return self.document["resources"]  # type: ignore[return-value]

    @property
    def lane(self) -> str:
        return str(self.resources["lane"])

    @property
    def peak_vram_mib(self) -> int | None:
        value = self.resources.get("peak_vram_mib")
        return int(value) if value is not None else None

    @property
    def timeout_seconds(self) -> int:
        return int(self.resources["timeout_seconds"])

    @property
    def input_schema(self) -> Mapping[str, Any]:
        return self.document["input_schema"]  # type: ignore[return-value]

    @property
    def output_formats(self) -> tuple[str, ...]:
        return tuple(str(item) for item in self.document["output_formats"])

    def to_public(self) -> dict[str, Any]:
        return dict(self.document)

    def digest(self) -> str:
        """Stable execution identity.

        Health/installation diagnostics and the observed capability schema
        change at runtime and must not invalidate an already accepted queued
        job, so the digest is taken from the registration-time ``execution``
        document with those fields normalised out.  A genuine definition change
        (for example a different timeout in the adapter's declaration) changes
        the registration document and therefore the digest.
        """
        document = dict(self.execution if self.execution is not None else self.document)
        document["availability"] = "normalised"
        document["installation"] = "normalised"
        canonical = json.dumps(document, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def reusable(self) -> bool:
        """Only ``ready`` models may be submitted to."""
        return self.availability == "ready"


def effective_availability(
    declared: str, health: str, *, cold_start_ready: bool = False
) -> str:
    """Combine the declared availability with the latest backend observation.

    A managed GPU model whose dedicated unit is intentionally stopped is a
    valid cold state: the backend is unreachable (``offline``) but the adapter
    has proved it can be started on demand, so the model stays ``ready``.
    Reachable-but-unusable (``degraded``) and unproven offline backends are
    ``unhealthy``.
    """

    if declared != "ready":
        return declared
    if health == "ok":
        return "ready"
    if health == "offline" and cold_start_ready:
        return "ready"
    return "unhealthy"


def _normalise(document: Mapping[str, Any], *, source: str) -> ModelDefinition:
    missing = [field for field in REQUIRED_FIELDS if field not in document]
    if missing:
        raise RegistryError(f"{source} model is missing {missing}")
    try:
        schema.validate("Model", dict(document))
    except Exception as exc:  # jsonschema.ValidationError
        raise RegistryError(f"{source} model violates the Model contract: {exc}") from exc
    body = dict(document)
    return ModelDefinition(
        document=body,
        execution=dict(body),
        declared_availability=str(body["availability"]),
    )


class ModelRegistry:
    def __init__(self, models: Iterable[ModelDefinition]) -> None:
        self._models: dict[tuple[str, str], ModelDefinition] = {}
        for model in models:
            if model.key in self._models:
                raise RegistryError(f"duplicate model {model.id}@{model.version}")
            self._models[model.key] = model

    @classmethod
    def from_adapters(
        cls,
        adapters: Mapping[str, Adapter],
        declared: Iterable[Mapping[str, object]] = (),
    ) -> ModelRegistry:
        models: list[ModelDefinition] = []
        for backend_id, adapter in adapters.items():
            for raw in adapter.describe():
                document = dict(raw)
                document.setdefault("backend_id", backend_id)
                models.append(_normalise(document, source=f"backend {backend_id}"))
        for raw in declared:
            document = dict(raw)
            document.setdefault("installation", "unknown")
            document.setdefault("availability", "unqualified")
            document.setdefault("mock", False)
            document.setdefault("input_schema", {"type": "object"})
            document.setdefault("output_formats", [])
            document.setdefault("license_url", None)
            models.append(_normalise(document, source="configuration"))
        return cls(models)

    def get(self, model_id: str, version: str) -> ModelDefinition | None:
        return self._models.get((model_id, version))

    def refresh(self, adapters: Mapping[str, Adapter]) -> None:
        """Replace the dynamic declaration with the adapter's current one.

        Only the public/dynamic fields (availability, installation and the
        capability schema) are refreshed; the registration-time execution
        document and its digest stay frozen.  A model the adapter no longer
        declares is kept: removing a definition is a restart-time decision, not
        a health-refresh side effect.
        """

        for backend_id, adapter in adapters.items():
            try:
                documents = adapter.describe()
            except Exception:  # a broken declaration must not break health
                continue
            for raw in documents:
                if not isinstance(raw, Mapping):
                    continue
                document = dict(raw)
                document.setdefault("backend_id", backend_id)
                key = (str(document.get("id", "")), str(document.get("version", "")))
                current = self._models.get(key)
                if current is None:
                    continue
                try:
                    refreshed = _normalise(document, source=f"backend {backend_id}")
                except RegistryError:
                    continue
                self._models[key] = replace(
                    current,
                    document=refreshed.document,
                    declared_availability=refreshed.declared_availability,
                )

    def apply_backend_health(
        self,
        health: Mapping[str, str],
        *,
        cold_start_ready: Mapping[str, bool] | None = None,
    ) -> None:
        """Apply the latest backend observation to the advertised availability.

        Only runtime diagnostics change; the execution digest is unaffected.
        A ``ready`` model on an ``offline`` backend stays ready when the adapter
        proves the dedicated unit can be cold-started.  Disabled/unqualified
        declarations keep their explicit state.
        """

        cold = cold_start_ready or {}
        for key, model in list(self._models.items()):
            status = health.get(model.backend_id, "offline")
            ready = bool(cold.get(model.backend_id, False))
            declared = model.declared_availability or str(model.document["availability"])
            document = dict(model.document)
            document["availability"] = effective_availability(
                declared, status, cold_start_ready=ready
            )
            self._models[key] = replace(
                model,
                document=document,
                declared_availability=declared,
                health=status,
                cold_start_ready=ready,
            )

    def all(self) -> tuple[ModelDefinition, ...]:
        return tuple(
            sorted(self._models.values(), key=lambda model: (model.id, model.version))
        )

    def list(self, modality: str | None = None) -> tuple[ModelDefinition, ...]:
        models = self.all()
        if modality is None:
            return models
        return tuple(model for model in models if model.modality == modality)

    def __len__(self) -> int:
        return len(self._models)

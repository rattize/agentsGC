"""Model registry.

Adapters declare the models they can serve through ``Adapter.describe``.  Core
reconciles those declarations with the operator configuration and exposes the
public ``Model`` documents.  ``describe`` and ``health`` never start inference.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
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
    document: Mapping[str, Any]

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

        Health/installation diagnostics change at runtime and must not
        invalidate an already accepted queued job, so they are normalised out.
        """
        document = dict(self.document)
        document["availability"] = "normalised"
        document["installation"] = "normalised"
        canonical = json.dumps(document, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def reusable(self) -> bool:
        """Only ``ready`` models may be submitted to."""
        return self.availability == "ready"


def _normalise(document: Mapping[str, Any], *, source: str) -> ModelDefinition:
    missing = [field for field in REQUIRED_FIELDS if field not in document]
    if missing:
        raise RegistryError(f"{source} model is missing {missing}")
    try:
        schema.validate("Model", dict(document))
    except Exception as exc:  # jsonschema.ValidationError
        raise RegistryError(f"{source} model violates the Model contract: {exc}") from exc
    return ModelDefinition(document=dict(document))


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

    def apply_backend_health(self, health: Mapping[str, str]) -> None:
        """Downgrade ready models whose backend is not healthy.

        Only runtime diagnostics change; the execution digest is unaffected.
        Disabled/unqualified declarations keep their explicit state.
        """
        for key, model in list(self._models.items()):
            status = health.get(model.backend_id, "offline")
            document = dict(model.document)
            if status != "ok" and document.get("availability") == "ready":
                document["availability"] = "unhealthy"
            elif status == "ok" and document.get("availability") == "unhealthy":
                document["availability"] = "ready"
            self._models[key] = ModelDefinition(document=document)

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

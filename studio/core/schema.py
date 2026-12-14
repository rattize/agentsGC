"""Access to the shared JSON Schema contracts.

The contract files are the single source of truth for public payloads.  Core
validates its own responses and model parameter documents with the same
schemas the tests use, so contract drift fails at runtime instead of silently.
"""

from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

CONTRACTS_DIR = Path(__file__).resolve().parents[2] / "contracts"


@functools.lru_cache(maxsize=1)
def types_schema() -> dict[str, Any]:
    path = CONTRACTS_DIR / "schemas" / "types.json"
    return json.loads(path.read_text(encoding="utf-8"))


@functools.lru_cache(maxsize=64)
def validator(name: str) -> Draft202012Validator:
    schema = types_schema()
    if name not in schema["$defs"]:
        raise KeyError(f"unknown contract definition {name!r}")
    selected = dict(schema)
    selected["$ref"] = f"#/$defs/{name}"
    return Draft202012Validator(selected, format_checker=FormatChecker())


def validate(name: str, value: object) -> None:
    """Raise :class:`jsonschema.ValidationError` when ``value`` is invalid."""
    validator(name).validate(value)


def is_valid(name: str, value: object) -> bool:
    return validator(name).is_valid(value)


def summarise(error: Exception) -> dict[str, object]:
    """Reduce a validation error to a public, path-only detail document."""
    path = getattr(error, "absolute_path", ())
    return {
        "path": "/".join(str(part) for part in path),
        "reason": str(getattr(error, "message", "invalid")),
    }

"""Read-only access to the public JSON Schema contracts.

The Backends package owns the parameter schemas it advertises.  It reads the
shared contract file directly instead of importing Core, which keeps the
adapter layer free of control-plane dependencies.
"""

from __future__ import annotations

import functools
import json
from copy import deepcopy
from pathlib import Path
from typing import Any

# An editable checkout keeps the canonical files at the repository root; an
# installed wheel carries them under ``studio/_assets`` (see pyproject.toml).
_PACKAGE_ROOT = Path(__file__).resolve().parents[1]
_INSTALLED = _PACKAGE_ROOT / "_assets" / "contracts"
CONTRACTS_DIR = (
    _INSTALLED if (_INSTALLED / "schemas").is_dir() else _PACKAGE_ROOT.parent / "contracts"
)


@functools.lru_cache(maxsize=1)
def types_schema() -> dict[str, Any]:
    path = CONTRACTS_DIR / "schemas" / "types.json"
    return json.loads(path.read_text(encoding="utf-8"))


def parameter_schema(name: str) -> dict[str, Any]:
    """Return a private copy of one ``$defs`` document."""
    try:
        definition = types_schema()["$defs"][name]
    except KeyError as exc:  # pragma: no cover - guarded by the contract tests
        raise KeyError(f"unknown contract definition {name!r}") from exc
    return deepcopy(definition)


__all__ = ["CONTRACTS_DIR", "parameter_schema", "types_schema"]

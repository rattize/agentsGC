"""Resolve the runtime assets that ship with Core.

In an editable checkout the canonical contracts and migrations live at the
repository root.  An installed wheel carries the same files under
``studio/_assets`` (see ``pyproject.toml``); no file is ever hand-copied into
the package source tree.
"""

from __future__ import annotations

import functools
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
INSTALLED_ASSETS = PACKAGE_ROOT / "_assets"
REPOSITORY_ROOT = PACKAGE_ROOT.parent


@functools.lru_cache(maxsize=1)
def assets_root() -> Path:
    """Return the directory that contains ``contracts/`` and ``migrations/``."""
    if (INSTALLED_ASSETS / "contracts").is_dir() and (
        INSTALLED_ASSETS / "migrations"
    ).is_dir():
        return INSTALLED_ASSETS
    return REPOSITORY_ROOT


def contracts_root() -> Path:
    return assets_root() / "contracts"


def migrations_root() -> Path:
    return assets_root() / "migrations"


def contract_path(*parts: str) -> Path:
    return contracts_root().joinpath(*parts)


def migration_path(name: str) -> Path:
    return migrations_root() / name


__all__ = [
    "INSTALLED_ASSETS",
    "PACKAGE_ROOT",
    "REPOSITORY_ROOT",
    "assets_root",
    "contract_path",
    "contracts_root",
    "migration_path",
    "migrations_root",
]

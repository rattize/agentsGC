"""Staging-containment helpers shared by every adapter.

Adapters may only create ordinary files below ``plan.staging``.  The runtime
creates one staging directory per fence; the adapter treats that directory as
the root of its private workspace and returns relative paths to Core.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path, PurePosixPath

__all__ = ["artifact_sha256", "write_artifact"]


def artifact_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate_relative(relative_path: str) -> PurePosixPath:
    if not isinstance(relative_path, str) or not relative_path:
        raise ValueError("artifact path must be a non-empty string")
    if "\x00" in relative_path or "\\" in relative_path:
        raise ValueError("artifact path contains an unsupported character")
    pure = PurePosixPath(relative_path)
    if pure.is_absolute() or not pure.parts:
        raise ValueError("artifact path must be relative")
    if any(part in ("", ".", "..") for part in pure.parts):
        raise ValueError("artifact path must not escape staging")
    return pure


def write_artifact(staging: Path, relative_path: str, data: bytes) -> Path:
    """Write ``data`` below ``staging`` without following symlinks.

    The returned path is the absolute path used by the adapter for its own
    validation; Core only receives ``relative_path``.
    """
    pure = _validate_relative(relative_path)
    root = Path(staging)
    root.mkdir(parents=True, exist_ok=True)
    target = root.joinpath(*pure.parts)
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)

    resolved_root = root.resolve()
    resolved_parent = parent.resolve()
    if not resolved_parent.is_relative_to(resolved_root):
        raise ValueError("artifact path escapes staging")

    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(target, flags, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
    return target

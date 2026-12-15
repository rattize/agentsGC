"""Staging-containment helpers shared by every adapter.

Adapters may only create ordinary files below ``plan.staging``.  The runtime
creates one staging directory per fence; the adapter treats that directory as
the root of its private workspace and returns relative paths to Core.

``write_artifact`` is also the staging write boundary: the store registers a
budget gate for the fence (see :mod:`studio.storage.staging`), so the bytes are
reserved against ``limits.store_bytes`` before the first one is written.  A
worker that bypasses this helper writes into staging without a reservation;
Core still charges the bytes when it walks the tree, but only after they exist.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path, PurePosixPath

from studio.contracts.runtime import RuntimeFault
from studio.storage.objects import StorageError
from studio.storage.staging import staging_write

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

    The write is wrapped in :func:`studio.storage.staging.staging_write`, so a
    registered budget gate reserves the bytes before they exist and raises
    ``DISK_FULL`` when they do not fit.  The storage failure is translated to a
    ``RuntimeFault`` so the runtime maps it to the public job error.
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
    try:
        with staging_write(root, len(data)) as pending:
            destination = target if pending is None else pending.path
            write_flags = flags
            if pending is not None:
                # The gate's private temp is exclusive; the final target keeps
                # the adapter's overwrite semantics.
                write_flags |= getattr(os, "O_EXCL", 0)
            descriptor = os.open(destination, write_flags, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
            if pending is not None:
                # Settles the reservation and renames the private file into
                # place under the store ledger lock.
                pending.commit(target)
    except StorageError as exc:
        raise RuntimeFault(exc.code, exc.public_message) from None
    return target

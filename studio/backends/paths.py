"""Staging-containment helpers shared by every adapter.

Adapters may only create ordinary files below ``plan.staging``.  The runtime
creates one staging directory per fence; the adapter treats that directory as
the root of its private workspace and returns relative paths to Core.

``write_artifact`` is the in-process staging write boundary: the store
registers a budget gate for the fence (see :mod:`studio.storage.staging`), so
the bytes are reserved against ``limits.store_bytes`` before the first one is
written.

``spawn_worker`` is the supported boundary for a native child process.  It
looks up the same gate, reserves the worker's whole output quota before the
child starts, and makes ``plan.staging`` read-only for the child (inputs stay
readable).  The child receives one write descriptor in
``CREATION_WORKER_OUTPUT_FD`` and sends framed artifact messages (see
:mod:`studio.storage.staging`): a big-endian ``uint32`` header length, a UTF-8
JSON header ``{"path": "<relative path>", "size": N}`` and exactly ``N``
payload bytes.  Core checks the aggregate size against the fence quota before
reading each payload, writes accepted bytes into a private output area, and
moves them into ``plan.staging`` only after the leader and every member of its
process group/session are gone.  The returned process wrapper settles the
reservation on ``wait``/``communicate`` and raises
``RuntimeFault("DISK_FULL", ...)`` when a frame would cross the quota.  A child
that tries to create a file in ``plan.staging`` directly is denied before a
byte is written.  One native worker owns a fence at a time; while it runs, a
``write_artifact`` to the same fence is refused rather than settled into a
tree the ledger cannot see.  With no gate registered (a fake plan or a bare
temporary directory) both helpers degrade to a direct write and to
``asyncio.create_subprocess_exec`` unchanged.

A worker that starts a process without going through ``spawn_worker`` writes
into staging without a reservation; Core still charges the bytes when it walks
the tree, but only after they exist.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from studio.contracts.runtime import RuntimeFault
from studio.storage.objects import StorageError
from studio.storage.staging import (
    NATIVE_OUTPUT_FD_ENV,
    NATIVE_OUTPUT_PROTOCOL_ENV,
    NATIVE_OUTPUT_PROTOCOL_VERSION,
    staging_limit,
    staging_write,
)

__all__ = [
    "NATIVE_OUTPUT_FD_ENV",
    "NATIVE_OUTPUT_PROTOCOL_ENV",
    "NATIVE_OUTPUT_PROTOCOL_VERSION",
    "artifact_sha256",
    "spawn_worker",
    "write_artifact",
]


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


async def spawn_worker(
    staging: Path, argv: Sequence[str], **kwargs: Any
) -> Any:
    """Start a native worker behind the Core-owned framed output boundary.

    This is the supported native boundary.  When a staging gate is registered
    for ``staging`` (``ObjectStore.new_staging`` registers one per fence), the
    gate reserves the worker's whole output quota, makes ``staging`` read-only
    for the child, and starts ``argv`` in a new session/process group.  The
    child writes artifacts as frames to the descriptor named by
    ``CREATION_WORKER_OUTPUT_FD`` (protocol version in
    ``CREATION_WORKER_OUTPUT_PROTOCOL``); it must not create files below
    ``staging``.  The returned process wrapper's ``wait``/``communicate``
    reap the whole group, move accepted files into ``staging`` and settle the
    reservation.  A frame that would cross the quota raises
    ``RuntimeFault("DISK_FULL", ...)`` and publishes nothing.

    Without a gate (fake plans, unit tests) this is exactly
    ``asyncio.create_subprocess_exec(*argv, **kwargs)``.

    The gate owns ``start_new_session`` and the resource limits: passing
    ``preexec_fn`` is rejected.  Only one native worker may run per staging
    fence at a time.
    """
    gate = staging_limit(staging)
    spawn = getattr(gate, "spawn", None) if gate is not None else None
    if spawn is None:
        return await asyncio.create_subprocess_exec(*argv, **kwargs)
    try:
        return await spawn(argv, **kwargs)
    except StorageError as exc:
        raise RuntimeFault(exc.code, exc.public_message) from None

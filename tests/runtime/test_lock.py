"""A04/A07: the host lock refuses a second Core and is released on close."""

from __future__ import annotations

from pathlib import Path

import pytest

from studio.contracts.runtime import RuntimeFault
from studio.runtime.lock import HostLock
from tests.runtime.conftest import make_harness


def test_host_lock_is_exclusive_and_reusable(tmp_path: Path) -> None:
    path = tmp_path / "gpu.lock"
    first = HostLock(path)
    first.acquire()
    assert first.acquired

    second = HostLock(path)
    with pytest.raises(RuntimeFault) as excinfo:
        second.acquire()
    assert excinfo.value.code == "CONFLICT"
    assert excinfo.value.public_message == "GPU is owned by another process"

    first.release()
    second.acquire()
    second.release()


def test_lock_file_is_created_private(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "gpu.lock"
    lock = HostLock(path)
    lock.acquire()
    try:
        assert path.exists()
        assert path.stat().st_mode & 0o077 == 0
    finally:
        lock.release()


async def test_second_core_is_refused_until_the_first_closes(tmp_path: Path) -> None:
    first = make_harness(tmp_path)
    second = make_harness(tmp_path)
    await first.start()

    with pytest.raises(RuntimeFault) as excinfo:
        await second.runtime.start()
    assert excinfo.value.code == "CONFLICT"

    # The refused Core did not disturb the owner's worker.
    assert second.unit.start_calls == 0
    assert second.unit.stop_calls == []

    await first.runtime.close()
    await second.runtime.start()
    try:
        assert (await second.status())["state"] == "IDLE"
    finally:
        await second.runtime.close()


async def test_close_releases_the_lock(tmp_path: Path) -> None:
    harness = make_harness(tmp_path)
    await harness.start()
    await harness.runtime.close()

    lock = HostLock(tmp_path / "gpu.lock")
    lock.acquire()
    lock.release()


async def test_start_is_idempotent(tmp_path: Path) -> None:
    harness = make_harness(tmp_path)
    await harness.start()
    await harness.runtime.start()
    await harness.runtime.close()

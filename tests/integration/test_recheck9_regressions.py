"""Native placement regressions from audit/recheck-518ec59."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import resource
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from studio.backends.paths import spawn_worker
from studio.contracts.runtime import RuntimeFault
from studio.storage import objects as storage
from tests.integration.test_recheck5_regressions import FRAME_WRITER, _build_app


async def _spawn_frames(staging, frames):
    return await spawn_worker(
        staging, [sys.executable, "-I", "-c", FRAME_WRITER, json.dumps(frames), "0"]
    )


async def test_z01_late_destination_collision_keeps_the_other_inode(tmp_path, monkeypatch):
    app = _build_app(tmp_path)
    store = app.state.container.objects
    place = storage._rename_native_noreplace
    competing = None

    async with app.router.lifespan_context(app):
        staging = store.new_staging("z01-native")
        contender = staging / "parent/second"

        def insert_before_kernel_check(source, destination, name):
            nonlocal competing
            if name == "second":
                assert (staging / "parent/first").read_bytes() == b"x"
                with contender.open("xb") as output:
                    output.write(b"other writer")
                contender.chmod(0o640)
                competing = contender.stat()
            return place(source, destination, name)

        monkeypatch.setattr(storage, "_rename_native_noreplace", insert_before_kernel_check)
        worker = await _spawn_frames(staging, [["parent/first", "78"], ["parent/second", "79"]])
        with pytest.raises(RuntimeFault) as fault:
            await asyncio.wait_for(worker.wait(), 5)

        assert fault.value.code == "ARTIFACT_INVALID"
        assert competing is not None and os.path.samestat(contender.stat(), competing)
        assert contender.read_bytes() == b"other writer"
        assert contender.stat().st_mode & 0o777 == 0o640
        assert list(contender.parent.iterdir()) == [contender]
        assert not list(store.native_dir.iterdir())
        assert not store.native_active and store.reserved_bytes == 0
        store.cleanup_staging(staging.name)


@pytest.mark.parametrize("case", ["shared", "distinct", "exhausted"])
async def test_z02_native_batch_in_a_process_with_nofile_1024(tmp_path, case):
    worker = await asyncio.create_subprocess_exec(
        sys.executable, "-m", __name__, case, str(tmp_path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(worker.communicate(), 25)
        assert worker.returncode == 0, stderr.decode()
        assert stdout.decode().strip() == f"completed {case}"
    finally:
        if worker.returncode is None:
            worker.kill()
            await worker.wait()


async def _native_batch(root: Path, case: str) -> None:
    _, hard_limit = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (1024, hard_limit))
    app = _build_app(root)
    store = app.state.container.objects
    place = storage._rename_native_noreplace
    parents = set()
    exhausted = False
    displaced = root / "displaced"

    async with app.router.lifespan_context(app):
        staging = store.new_staging("z02-native")
        branch = "/".join(["nested"] * 139)
        frames = [
            [f"{index if case == 'distinct' else 'shared'}/{branch}/artifact-{index}", "78"]
            for index in range(8)
        ]

        def inspect_placement(source, destination, name):
            nonlocal exhausted
            parents.add((source, destination))
            if case == "exhausted" and name == "artifact-7":
                (staging / "shared").rename(displaced)
                held = []
                try:
                    while True:
                        held.append(os.open(os.devnull, os.O_RDONLY | os.O_CLOEXEC))
                except OSError as exc:
                    assert exc.errno == errno.EMFILE
                    exhausted = True
                    raise
                finally:
                    for fd in held:
                        os.close(fd)
            return place(source, destination, name)

        with patch.object(storage, "_rename_native_noreplace", inspect_placement):
            worker = await _spawn_frames(staging, frames)
            if case == "exhausted":
                with pytest.raises(RuntimeFault) as fault:
                    await asyncio.wait_for(worker.wait(), 15)
                assert fault.value.code == "INTERNAL"
                assert exhausted
                assert not list(displaced.rglob("artifact-*"))
                assert not staging.exists()
            else:
                assert await asyncio.wait_for(worker.wait(), 15) == 0
                assert len(parents) == (8 if case == "distinct" else 1)
                assert all((staging / name).read_bytes() == b"x" for name, _ in frames)
                store.cleanup_staging(staging.name)

        assert not list(store.native_dir.iterdir())
        assert not store.native_active and store.reserved_bytes == 0
    print(f"completed {case}")


if __name__ == "__main__":
    asyncio.run(_native_batch(Path(sys.argv[2]), sys.argv[1]))

"""Check native destination preservation with disposable local fixtures."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import resource
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from studio.backends.paths import spawn_worker
from studio.contracts.runtime import RuntimeFault
from tests.integration.test_recheck5_regressions import FRAME_WRITER, _build_app


async def check(root: Path) -> None:
    app = _build_app(root)
    store = app.state.container.objects
    replace = os.replace
    injected = False
    async with app.router.lifespan_context(app):
        staging = store.new_staging("audit-destination-replacement")
        destination = staging / "artifact"

        def complete_concurrent_placement(source, target, **kwargs):
            nonlocal injected
            if target == "artifact" and kwargs.get("dst_dir_fd") is not None and not injected:
                assert destination.is_file() and destination.stat().st_size == 0
                sibling = staging / "concurrent"
                sibling.write_bytes(b"ordinary concurrent output")
                replace(sibling, destination)
                injected = True
            return replace(source, target, **kwargs)

        with patch.object(os, "replace", complete_concurrent_placement):
            worker = await spawn_worker(
                staging,
                [
                    sys.executable, "-I", "-c", FRAME_WRITER,
                    json.dumps([["artifact", "78"]]), "0",
                ],
            )
            assert await asyncio.wait_for(worker.wait(), 5) == 0
        assert injected and destination.read_bytes() == b"x"
        assert store.reserved_bytes == 0
        print("destination replacement during commit: concurrent entry was overwritten; wait returned 0")
        store.cleanup_staging(staging.name)


async def nested_batch(root: Path, *, expect_success: bool = False) -> None:
    app = _build_app(root)
    store = app.state.container.objects
    opened, hard_limit = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard_limit != resource.RLIM_INFINITY and hard_limit < 1024:
        raise RuntimeError("the fixture needs a descriptor hard limit of at least 1024")
    open_entry = os.open
    errors = []

    def observe_open(*args, **kwargs):
        try:
            return open_entry(*args, **kwargs)
        except OSError as exc:
            errors.append(exc.errno)
            raise

    resource.setrlimit(resource.RLIMIT_NOFILE, (1024, hard_limit))
    try:
        async with app.router.lifespan_context(app):
            staging = store.new_staging("audit-nested-batch")
            parent = "/".join(["nested"] * 140)
            frames = [[f"{parent}/artifact-{number}", "78"] for number in range(8)]
            worker = await spawn_worker(
                staging,
                [sys.executable, "-I", "-c", FRAME_WRITER, json.dumps(frames), "0"],
            )
            with patch.object(os, "open", observe_open):
                try:
                    await asyncio.wait_for(worker.wait(), 10)
                except RuntimeFault as exc:
                    assert not expect_success
                    assert exc.code == "ARTIFACT_INVALID" and errno.EMFILE in errors
                    assert not staging.exists()
                    print("eight valid frames under a common nested parent: ARTIFACT_INVALID at NOFILE=1024")
                else:
                    assert expect_success
                    assert len(list(staging.rglob("artifact-*"))) == 8
                    print("the same eight-frame batch succeeded at NOFILE=1024")
            assert store.reserved_bytes == 0
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (opened, hard_limit))


if __name__ == "__main__":
    if "--expect-nested-success" in sys.argv[1:]:
        with TemporaryDirectory(prefix="creation-audit-518ec59-") as directory:
            asyncio.run(nested_batch(Path(directory), expect_success=True))
    else:
        for check_fixture in (check, nested_batch):
            with TemporaryDirectory(prefix="creation-audit-518ec59-") as directory:
                asyncio.run(check_fixture(Path(directory)))

"""T01: no store mutation after the data-root ownership is released.

The re-audit held a real ``assets.publish_success`` in a ``to_thread`` worker,
closed the original ASGI lifespan and let a second Container take the real
store lock.  The old thread then committed ``POST_PROCESSING`` -> ``SUCCEEDED``
and inserted two asset rows.

These regressions reproduce the same barriers with the fake Runtime/Adapter
(no model, CUDA or network):

* the publication barrier proves the old writer is aborted by the ownership
  check and that no job, asset or object changes after the hand-off;
* the collection barrier proves the store lock is held until tracked
  filesystem I/O finished and that the next owner sees no half-written
  staging or object;
* the claim/input-preparation barrier proves the same ordering for
  ``build_plan``/``private_inputs``.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import ExitStack, asynccontextmanager, contextmanager
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from studio.api import fixtures
from studio.app import create_app
from studio.core.container import Container
from studio.core.db import Database
from studio.core.dispatch import Dispatcher
from studio.core.storelock import StoreLocked
from tests.core.fakes import FakeAdapter, FakeClock, FakeRuntime

OPERATOR = {"Authorization": "Bearer fixture-operator-token-0000000000000001"}
MODEL = {"id": "mock-image", "version": "1"}


@contextmanager
def _app(tmp_path: Path) -> Iterator[tuple[object, Container, FakeRuntime]]:
    """A real ASGI app with fake adapters/runtime and no background loop."""
    runtime = FakeRuntime()
    adapter = FakeAdapter()
    clock = FakeClock()
    with ExitStack() as stack:
        stack.enter_context(
            patch("studio.core.container.build_adapters", lambda _settings: {"mock": adapter})
        )
        stack.enter_context(
            patch("studio.core.container.build_runtime", lambda _settings, _a: runtime)
        )
        stack.enter_context(patch("studio.core.container.SystemClock", lambda: clock))
        # The tests drive ``tick`` themselves, so the production loop is off.
        stack.enter_context(patch.object(Dispatcher, "start", lambda self: None))
        app = create_app(
            data_dir=tmp_path / "data",
            config_path=tmp_path / "studio.yaml",
            profile="mock",
        )
        yield app, app.state.container, runtime


@asynccontextmanager
async def _client(app) -> Iterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1", trust_env=False
    ) as client:
        yield client


async def _submit(api: httpx.AsyncClient, key: str, **overrides) -> str:
    body = {"project_id": "demo", "model": MODEL, "parameters": {"prompt": key}}
    body.update(overrides)
    response = await api.post(
        "/v1/jobs",
        headers={**OPERATOR, "Idempotency-Key": key},
        json=body,
    )
    assert response.status_code == 202, response.text
    return response.json()["id"]


def _snapshot(data_dir: Path) -> dict[str, object]:
    """Logical rows plus the file layout of the store."""
    with sqlite3.connect(data_dir / "studio.db") as connection:
        jobs = connection.execute(
            "SELECT id, state, revision, fence FROM jobs ORDER BY id"
        ).fetchall()
        assets = connection.execute("SELECT id FROM assets ORDER BY id").fetchall()
        slots = connection.execute(
            "SELECT slot_id, job_id, fence FROM slots ORDER BY slot_id"
        ).fetchall()
    objects_root = data_dir / "objects"
    objects = sorted(
        (str(path.relative_to(objects_root)), path.stat().st_size)
        for path in objects_root.rglob("*")
        if path.is_file()
    )
    staging_root = data_dir / "staging"
    staging = sorted(path.name for path in staging_root.iterdir()) if staging_root.exists() else []
    return {
        "jobs": jobs,
        "assets": assets,
        "slots": slots,
        "objects": objects,
        "staging": staging,
    }


def test_database_transaction_requires_ownership_but_reads_stay_usable(
    tmp_path: Path,
) -> None:
    # Imported here so the behavioural barriers below still run (and fail on
    # their real assertion) against the pre-fix implementation.
    from studio.core.storelock import StoreOwnership, StoreOwnershipLost

    ownership = StoreOwnership()
    database = Database(tmp_path / "studio.db", ownership=ownership)
    ownership.activate()
    database.initialize()
    ownership.deactivate()

    with pytest.raises(StoreOwnershipLost):
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO projects(id, name, active) VALUES ('x', 'X', 1)"
            )
    # Nothing became durable and read-only access still works.
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM projects").fetchone()[0] == 0


async def test_commit_after_final_check_blocks_the_next_owner(tmp_path: Path) -> None:
    """The audit barrier: the store is not handed off while COMMIT is held.

    The writer is stopped *inside* the final ``COMMIT`` after the last
    ownership check.  Closing the lifespan must keep the data-root lock until
    that commit finishes; a second Container gets ``StoreLocked`` meanwhile and
    acquires only afterwards, observing the completed state.
    """
    with _app(tmp_path) as (app, container, _runtime):
        committing = threading.Event()
        proceed = threading.Event()
        writer = threading.local()
        outcome: dict[str, object] = {}
        real_connect = container.db._connect
        real_publish = container.assets.publish_success

        class CommitGate:
            def __init__(self, connection: sqlite3.Connection) -> None:
                self._connection = connection

            def execute(self, sql, *args):
                if sql == "COMMIT" and getattr(writer, "publishing", False):
                    committing.set()
                    assert proceed.wait(10)
                return self._connection.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self._connection, name)

        def gated_connect():
            connection = real_connect()
            if getattr(writer, "publishing", False):
                return CommitGate(connection)
            return connection

        def publish_and_hold(**kwargs):
            writer.publishing = True
            try:
                outcome["assets"] = len(real_publish(**kwargs))
            finally:
                writer.publishing = False

        container.db._connect = gated_connect
        container.assets.publish_success = publish_and_hold

        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        exiting: asyncio.Task[None] | None = None
        try:
            async with _client(app) as api:
                job_id = await _submit(api, "ownership-commit-01")
                tick = asyncio.create_task(container.dispatcher.tick())
                assert await asyncio.to_thread(committing.wait, 10), (
                    "the final COMMIT was never reached"
                )
                await tick

            # The lifespan closes while the writer holds the commit guard
            # between its final ownership check and the SQL COMMIT.
            exiting = asyncio.create_task(lifespan.__aexit__(None, None, None))
            await asyncio.sleep(0.3)
            assert not exiting.done(), "shutdown released the store while COMMIT was held"
            assert container._store_lock is not None
            assert container.ownership.owned is True
            contender = Container(container.settings)
            with pytest.raises(StoreLocked):
                contender.acquire_store()

            before = _snapshot(container.settings.data_dir)
            assert before["jobs"][0][1] == "POST_PROCESSING"
            assert before["assets"] == []
            assert before["staging"], "staging was removed before the publication ended"

            proceed.set()
            await exiting
            exiting = None
        finally:
            proceed.set()
            if exiting is not None:
                await exiting
            if container._store_lock is not None:
                await lifespan.__aexit__(None, None, None)

        assert container._store_lock is None
        assert outcome["assets"] == 2, "the held writer did not finish its commit"
        completed = _snapshot(container.settings.data_dir)
        assert completed["jobs"][0][1] == "SUCCEEDED"
        assert len(completed["assets"]) == 2
        assert completed["staging"] == []

        # The next owner acquires only after the commit finished and sees the
        # completed state.  Nothing changes after the hand-off.
        second = Container(container.settings)
        second.start()
        try:
            document = second.jobs.public(job_id)
            assert document["state"] == "SUCCEEDED"
            # One source artifact plus its preview row, published before the
            # hand-off; ``artifact_ids`` lists non-preview assets only.
            assert len(document["artifact_ids"]) == 1
            assert _snapshot(container.settings.data_dir) == completed
        finally:
            second.close()


async def test_collection_past_the_shutdown_grace_holds_the_store_lock(
    tmp_path: Path,
) -> None:
    """A collection that outlives the cancel grace still owns the store.

    The audit held the collection past the 0.1 s shutdown grace, let a second
    Container take the flock and then watched the old cleanup delete the new
    owner's staging.  Shutdown must keep waiting for the tracked copy instead of
    releasing ownership on the grace timeout.
    """
    with _app(tmp_path) as (app, container, _runtime):
        entered = asyncio.Event()
        allow = asyncio.Event()
        loop = asyncio.get_running_loop()
        real_collect = container.objects.collect

        def held_collect(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            assert asyncio.run_coroutine_threadsafe(allow.wait(), loop).result(timeout=10)
            return real_collect(*args, **kwargs)

        container.objects.collect = held_collect
        container.dispatcher.cancel_grace_seconds = 0.1
        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        exiting: asyncio.Task[None] | None = None
        try:
            async with _client(app) as api:
                job_id = await _submit(api, "ownership-collect-01")
                tick = asyncio.create_task(container.dispatcher.tick())
                await asyncio.wait_for(entered.wait(), timeout=10)
                # The production loop is cancelled by ``close``; the test tick
                # mirrors that while the worker thread keeps copying.
                tick.cancel()
                await asyncio.gather(tick, return_exceptions=True)

            exiting = asyncio.create_task(lifespan.__aexit__(None, None, None))
            # Well past the 0.1 s grace: the store must still be held.
            await asyncio.sleep(0.3)
            assert not exiting.done(), "shutdown released the store before the I/O ended"
            assert container._store_lock is not None
            assert container.ownership.owned is True
            contender = Container(container.settings)
            with pytest.raises(StoreLocked):
                contender.acquire_store()
            # The staging tree is still there: cleanup was deferred, not run
            # underneath the running copy.
            fence = container.jobs.row(job_id)["fence"]
            assert fence is not None
            staging = container.settings.data_dir / "staging" / fence
            assert staging.exists()
            files_before = sum(item.is_file() for item in staging.iterdir())
            assert files_before > 0
            allow.set()
            await exiting
            exiting = None
        finally:
            loop.call_soon_threadsafe(allow.set)
            if exiting is not None:
                await exiting
            if container._store_lock is not None:
                await lifespan.__aexit__(None, None, None)

        assert container._store_lock is None
        data_dir = container.settings.data_dir
        after_close = _snapshot(data_dir)
        assert after_close["assets"] == []
        assert after_close["staging"] == []
        # The copy ended before the deferred cleanup removed the tree.
        assert not staging.exists()

        # The next owner acquires the root, recovers the interrupted fence and
        # reclaims the object the cancelled collection had already placed.
        second = Container(container.settings)
        second.start()
        try:
            document = second.jobs.public(job_id)
            assert document["state"] == "INTERRUPTED"
            assert document["error"]["code"] == "RESTARTED"
            recovered = _snapshot(data_dir)
            assert recovered["objects"] == []
            assert recovered["staging"] == []
            with second.db.connect() as connection:
                assert (
                    connection.execute(
                        "SELECT COUNT(*) FROM slots WHERE job_id IS NOT NULL"
                    ).fetchone()[0]
                    == 0
                )
        finally:
            second.close()


async def test_preparation_blocked_at_shutdown_leaves_no_durable_change(
    tmp_path: Path,
) -> None:
    """The claim/input-preparation barrier: staging and inputs stay inside ownership."""
    with _app(tmp_path) as (app, container, _runtime):
        entered = asyncio.Event()
        allow = asyncio.Event()
        loop = asyncio.get_running_loop()
        real_build = container.jobs.build_plan

        def held_build(claim):
            loop.call_soon_threadsafe(entered.set)
            assert asyncio.run_coroutine_threadsafe(allow.wait(), loop).result(timeout=10)
            return real_build(claim)

        container.jobs.build_plan = held_build
        container.dispatcher.cancel_grace_seconds = 5.0
        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        exiting: asyncio.Task[None] | None = None
        try:
            async with _client(app) as api:
                imported = await api.post(
                    "/v1/assets",
                    params={"project_id": "demo", "filename": "input.png"},
                    headers={**OPERATOR, "Idempotency-Key": "ownership-input-01"},
                    content=fixtures.png_checkerboard(),
                )
                assert imported.status_code == 201, imported.text
                asset_id = imported.json()["id"]
                job_id = await _submit(
                    api, "ownership-prepare-01", input_asset_ids=[asset_id]
                )
                tick = asyncio.create_task(container.dispatcher.tick())
                await asyncio.wait_for(entered.wait(), timeout=10)
                tick.cancel()
                await asyncio.gather(tick, return_exceptions=True)

            exiting = asyncio.create_task(lifespan.__aexit__(None, None, None))
            await asyncio.sleep(0.2)
            assert not exiting.done(), "shutdown released the store before preparation ended"
            assert container._store_lock is not None
            before = _snapshot(container.settings.data_dir)
            assert before["jobs"][0][1] == "PREPARING"
            allow.set()
            await exiting
            exiting = None
        finally:
            loop.call_soon_threadsafe(allow.set)
            if exiting is not None:
                await exiting
            if container._store_lock is not None:
                await lifespan.__aexit__(None, None, None)

        after = _snapshot(container.settings.data_dir)
        # The old writer leaves no durable change and no staging tree.
        assert after["jobs"] == before["jobs"]
        assert after["assets"] == before["assets"]
        assert after["slots"] == before["slots"]
        assert after["staging"] == []

        second = Container(container.settings)
        second.start()
        try:
            document = second.jobs.public(job_id)
            assert document["state"] == "INTERRUPTED"
            assert document["error"]["code"] == "RESTARTED"
            recovered = _snapshot(container.settings.data_dir)
            assert recovered["staging"] == []
            assert recovered["objects"] == before["objects"]
        finally:
            second.close()

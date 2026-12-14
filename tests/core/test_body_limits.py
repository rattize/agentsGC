"""CS-07: bounded ASGI body intake and isolated upload staging."""

from __future__ import annotations

import asyncio
import errno
import os

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect

from studio.api import fixtures
from studio.api.assets import _receive_upload
from studio.api.bodies import read_chunks, read_json
from studio.api.errors import ApiError
from studio.core.config import LimitsSettings
from studio.storage.objects import ObjectStore
from tests.core.fakes import core_app

OPERATOR = {"Authorization": "Bearer fixture-operator-token-0000000000000001"}


class FakeRequest:
    def __init__(self, chunks, *, headers=None, disconnect=False):
        self._chunks = list(chunks)
        self.headers = headers or {}
        self._disconnect = disconnect
        self.pulled: list[bytes] = []

    def stream(self):
        async def generator():
            for chunk in self._chunks:
                self.pulled.append(chunk)
                yield chunk
            if self._disconnect:
                raise ClientDisconnect()

        return generator()


@pytest.mark.asyncio
async def test_read_chunks_stops_before_the_next_frame() -> None:
    request = FakeRequest([b"a" * 6, b"b" * 6, b"c" * 6])
    received = bytearray()
    with pytest.raises(ApiError) as excinfo:
        async for chunk in read_chunks(request, 10):
            received.extend(chunk)
    assert excinfo.value.status == 413
    assert bytes(received) == b"a" * 6
    # The frame that crossed the cap was not yielded and the third frame was
    # never requested from the ASGI receive channel.
    assert request.pulled == [b"a" * 6, b"b" * 6]


@pytest.mark.asyncio
async def test_read_json_uses_the_bounded_reader() -> None:
    request = FakeRequest(
        [b'{"x": "' + b"a" * 8, b"b" * 20 + b'"}'],
        headers={"content-type": "application/json"},
    )
    with pytest.raises(ApiError) as excinfo:
        await read_json(request, "AssetPatch", limit=16)
    assert excinfo.value.status == 413
    assert request.pulled == [b'{"x": "' + b"a" * 8, b"b" * 20 + b'"}']


@pytest.mark.asyncio
async def test_upload_temp_is_private_and_under_the_data_root(tmp_path) -> None:
    store = ObjectStore(tmp_path, LimitsSettings())
    store.ensure_layout()
    path, descriptor = store.new_upload_temp()
    try:
        assert path.parent == store.incoming_dir
        assert (path.stat().st_mode & 0o777) == 0o600
    finally:
        os.close(descriptor)
        store.discard_upload(path)
    assert list(store.incoming_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_upload_declared_length_mismatch_is_rejected(tmp_path) -> None:
    with core_app(tmp_path) as (_client, container):
        request = FakeRequest(
            [fixtures.png_checkerboard()],
            headers={"content-length": str(len(fixtures.png_checkerboard()) + 1)},
        )
        with pytest.raises(ApiError) as excinfo:
            await _receive_upload(request, container)
        assert excinfo.value.status == 400
        assert list(container.objects.incoming_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_upload_disconnect_cleans_the_temp_file(tmp_path) -> None:
    with core_app(tmp_path) as (_client, container):
        request = FakeRequest([fixtures.png_checkerboard()], disconnect=True)
        with pytest.raises(ApiError) as excinfo:
            await _receive_upload(request, container)
        assert excinfo.value.status == 400
        assert list(container.objects.incoming_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_upload_disk_full_cleans_the_temp_file(tmp_path, monkeypatch) -> None:
    with core_app(tmp_path) as (_client, container):
        request = FakeRequest([fixtures.png_checkerboard()])

        def full(_descriptor):
            raise OSError(errno.ENOSPC, "full")

        monkeypatch.setattr("studio.api.assets.os.fsync", full)
        with pytest.raises(ApiError) as excinfo:
            await _receive_upload(request, container)
        assert excinfo.value.status == 503
        assert excinfo.value.code == "DISK_FULL"
        assert list(container.objects.incoming_dir.iterdir()) == []


def test_chunked_upload_over_cap_returns_413_and_leaves_nothing(tmp_path) -> None:
    config = {"limits": {"upload_bytes": 1024}}
    with core_app(tmp_path, config=config) as (client, container):
        def body():
            yield b"\x89PNG\r\n\x1a\n"
            yield b"x" * 700
            yield b"y" * 700

        response = client.post(
            "/v1/assets",
            params={"project_id": "demo", "filename": "large.png"},
            headers={
                **OPERATOR,
                "Idempotency-Key": "chunked-large-01",
                "Content-Type": "application/octet-stream",
            },
            content=body(),
        )
        assert response.status_code == 413
        assert response.json()["code"] == "TOO_LARGE"
        assert list(container.objects.incoming_dir.iterdir()) == []
        with container.db.connect() as connection:
            assert connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 0


def test_middleware_caps_a_direct_request_body_read() -> None:
    from studio.api.errors import install_error_handlers, install_middleware

    seen = {"body": False}
    app = FastAPI()
    install_error_handlers(app)

    @app.post("/echo")
    async def echo(request: Request):
        await request.body()
        seen["body"] = True
        return {"ok": True}

    install_middleware(app, json_limit=8, upload_limit=8)
    with TestClient(app) as client:
        response = client.post("/echo", content=iter([b"12345", b"67890"]))
    assert response.status_code == 413
    assert response.json()["code"] == "TOO_LARGE"
    assert seen["body"] is False


def test_import_rate_limit_is_checked_before_hashing(tmp_path, monkeypatch) -> None:
    import studio.core.assets as assets_module

    called = {"hash": 0}

    def hashing(*args, **kwargs):
        called["hash"] += 1
        raise AssertionError("hashing must not run after a rate-limit rejection")

    monkeypatch.setattr(assets_module, "_sha256_file", hashing)
    with core_app(tmp_path) as (client, container):
        monkeypatch.setattr(container.limiter, "check", lambda *args: 30.0)
        response = client.post(
            "/v1/assets",
            params={"project_id": "demo", "filename": "note.png"},
            headers={
                **OPERATOR,
                "Idempotency-Key": "limit-key-0001",
                "Content-Type": "application/octet-stream",
            },
            content=fixtures.png_checkerboard(),
        )
        assert response.status_code == 429
        assert response.json()["code"] == "RATE_LIMITED"
        assert called["hash"] == 0
        assert list(container.objects.incoming_dir.iterdir()) == []
        with container.db.connect() as connection:
            assert connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 0


def test_upload_endpoint_uses_the_concurrency_budget(tmp_path) -> None:
    class Tracker:
        def __init__(self):
            self.entered = 0
            self.exited = 0

        async def __aenter__(self):
            self.entered += 1
            return self

        async def __aexit__(self, *exc):
            self.exited += 1
            return False

    with core_app(tmp_path) as (client, container):
        tracker = Tracker()
        container.objects.upload_semaphore = lambda: tracker
        response = client.post(
            "/v1/assets",
            params={"project_id": "demo", "filename": "note.png"},
            headers={
                **OPERATOR,
                "Idempotency-Key": "budget-key-0001",
                "Content-Type": "application/octet-stream",
            },
            content=fixtures.png_checkerboard(),
        )
        assert response.status_code == 201
        assert (tracker.entered, tracker.exited) == (1, 1)


@pytest.mark.asyncio
async def test_upload_semaphore_enforces_the_configured_budget(tmp_path) -> None:
    store = ObjectStore(tmp_path, LimitsSettings(), upload_concurrency=1)
    store.ensure_layout()
    semaphore = store.upload_semaphore()
    assert semaphore._value == 1
    await semaphore.acquire()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(semaphore.acquire(), timeout=0.01)
    semaphore.release()
    await asyncio.wait_for(semaphore.acquire(), timeout=0.1)
    semaphore.release()

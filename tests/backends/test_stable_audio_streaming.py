"""A16-D04: bounded streaming artifact downloads for both protocols.

The tests drive the real adapter through ``httpx.MockTransport`` and custom
``AsyncByteStream`` responses only: no sockets, CUDA, weights or network.
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

import httpx
import pytest

from studio.contracts.runtime import RuntimeFault
from tests.backends.conftest import run_plan
from tests.backends.test_stable_audio_http import (
    Upstream,
    make_adapter,
    stable_plan,
)
from tests.backends.test_stable_audio_native import (
    JOB_ID,
    NativeUpstream,
    make_native_adapter,
)


class RecordingStream(httpx.AsyncByteStream):
    def __init__(
        self,
        chunks: list[bytes],
        *,
        error: Exception | None = None,
    ) -> None:
        self.chunks = chunks
        self.error = error
        self.received = 0
        self.closed = False
        self.started = asyncio.Event()

    async def __aiter__(self):
        for chunk in self.chunks:
            self.received += len(chunk)
            yield chunk
        if self.error is not None:
            raise self.error

    async def aclose(self) -> None:
        self.closed = True


class HangingStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.closed = False
        self.started = asyncio.Event()

    async def __aiter__(self):
        yield b"RIFF"
        self.started.set()
        await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


def _stream_response(
    stream: httpx.AsyncByteStream,
    *,
    headers: dict[str, str] | list[tuple[str, str]] | None = None,
) -> httpx.Response:
    base: list[tuple[str, str]] = [("content-type", "audio/wav")]
    if isinstance(headers, dict):
        base.extend(headers.items())
    elif headers is not None:
        base.extend(headers)
    return httpx.Response(200, headers=base, stream=stream)


async def _download(
    adapter,
    handler,
    *,
    format_name: str = "wav",
    expected_bytes: int | None = None,
) -> bytes:
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1",
        transport=httpx.MockTransport(handler),
    ) as client:
        return await adapter._download(
            client,
            {},
            "fixture",
            format_name,
            expected_bytes=expected_bytes,
        )


async def test_unknown_length_body_stops_at_the_configured_cap(tmp_path: Path) -> None:
    stream = RecordingStream([bytes(256) for _ in range(64)])
    upstream = NativeUpstream()
    adapter = make_native_adapter(tmp_path, upstream, max_artifact_bytes=1024)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await _download(adapter, lambda _: _stream_response(stream))
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"
    assert stream.closed is True
    assert 1024 < stream.received <= 2 * 1024
    assert stream.received < 16384


async def test_content_length_over_cap_is_rejected_before_reading(tmp_path: Path) -> None:
    stream = RecordingStream([bytes(1024) for _ in range(64)])
    adapter = make_native_adapter(
        tmp_path, NativeUpstream(), max_artifact_bytes=1024
    )
    try:
        with pytest.raises(RuntimeFault) as caught:
            await _download(
                adapter,
                lambda _: _stream_response(
                    stream, headers={"content-length": "16384"}
                ),
            )
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"
    assert stream.received == 0
    assert stream.closed is True


async def test_content_length_over_declared_bytes_is_rejected_before_reading(tmp_path: Path) -> None:
    stream = RecordingStream([bytes(512)])
    adapter = make_native_adapter(
        tmp_path, NativeUpstream(), max_artifact_bytes=100_000
    )
    try:
        with pytest.raises(RuntimeFault) as caught:
            await _download(
                adapter,
                lambda _: _stream_response(
                    stream, headers={"content-length": "1000"}
                ),
                expected_bytes=500,
            )
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"
    assert stream.received == 0
    assert stream.closed is True


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({"content-length": "abc"}, id="non-numeric"),
        pytest.param({"content-length": "-1"}, id="negative"),
        pytest.param({"content-length": "+10"}, id="plus-sign"),
        pytest.param({"content-length": "1.5"}, id="decimal"),
        pytest.param({"content-length": "0"}, id="zero"),
        pytest.param({"content-length": "10, 10"}, id="comma-list"),
        pytest.param(
            [("content-length", "10"), ("content-length", "10")],
            id="duplicate",
        ),
    ],
)
async def test_abnormal_content_length_is_rejected_before_reading(tmp_path: Path, headers) -> None:
    stream = RecordingStream([bytes(10)])
    adapter = make_native_adapter(
        tmp_path, NativeUpstream(), max_artifact_bytes=100_000
    )
    try:
        with pytest.raises(RuntimeFault) as caught:
            await _download(adapter, lambda _: _stream_response(stream, headers=headers))
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"
    assert stream.received == 0
    assert stream.closed is True


async def test_body_longer_than_content_length_stops_at_that_bound(tmp_path: Path) -> None:
    stream = RecordingStream([bytes(1024)])
    adapter = make_native_adapter(
        tmp_path, NativeUpstream(), max_artifact_bytes=100_000
    )
    try:
        with pytest.raises(RuntimeFault) as caught:
            await _download(
                adapter,
                lambda _: _stream_response(
                    stream, headers={"content-length": "512"}
                ),
            )
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"
    assert stream.closed is True
    assert stream.received == 1024


@pytest.mark.parametrize(
    ("headers", "expected_bytes"),
    [
        pytest.param({"content-length": "1000"}, 1000, id="content-length"),
        pytest.param({}, 1000, id="declared-metadata"),
        pytest.param({"content-length": "1000"}, None, id="header-only"),
    ],
)
async def test_truncated_body_is_rejected_and_response_closed(
    tmp_path: Path, headers, expected_bytes
) -> None:
    stream = RecordingStream([bytes(400)])
    adapter = make_native_adapter(
        tmp_path, NativeUpstream(), max_artifact_bytes=100_000
    )
    try:
        with pytest.raises(RuntimeFault) as caught:
            await _download(
                adapter,
                lambda _: _stream_response(stream, headers=headers),
                expected_bytes=expected_bytes,
            )
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"
    assert stream.closed is True
    assert stream.received == 400


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({"content-encoding": "gzip"}, id="content-encoding-gzip"),
        pytest.param({"content-encoding": "br"}, id="content-encoding-br"),
        pytest.param({"transfer-encoding": "gzip"}, id="transfer-encoding-gzip"),
        pytest.param(
            {"content-encoding": "identity, gzip"}, id="mixed-content-encoding"
        ),
    ],
)
async def test_compressed_responses_are_rejected_without_reading(tmp_path: Path, headers) -> None:
    stream = RecordingStream([bytes(1024) for _ in range(64)])
    adapter = make_native_adapter(
        tmp_path, NativeUpstream(), max_artifact_bytes=100_000
    )
    try:
        with pytest.raises(RuntimeFault) as caught:
            await _download(adapter, lambda _: _stream_response(stream, headers=headers))
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"
    assert stream.received == 0
    assert stream.closed is True


async def test_midstream_transport_error_is_upstream_error_and_closed(tmp_path: Path) -> None:
    stream = RecordingStream(
        [bytes(256)], error=httpx.ReadError("connection cut")
    )
    adapter = make_native_adapter(
        tmp_path, NativeUpstream(), max_artifact_bytes=100_000
    )
    try:
        with pytest.raises(RuntimeFault) as caught:
            await _download(adapter, lambda _: _stream_response(stream))
    finally:
        await adapter.aclose()
    assert caught.value.code == "UPSTREAM_ERROR"
    assert stream.closed is True
    assert stream.received == 256


async def test_cancellation_closes_the_streaming_response(tmp_path: Path) -> None:
    stream = HangingStream()
    adapter = make_native_adapter(
        tmp_path, NativeUpstream(), max_artifact_bytes=100_000
    )
    task = asyncio.create_task(
        _download(adapter, lambda _: _stream_response(stream))
    )
    try:
        await asyncio.wait_for(stream.started.wait(), timeout=1)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await adapter.aclose()
    assert stream.closed is True


async def test_native_run_rejects_oversized_stream_without_artifacts(tmp_path) -> None:
    upstream = NativeUpstream()
    recording: list[RecordingStream] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/artifacts/{JOB_ID}":
            stream = RecordingStream([bytes(1024) for _ in range(64)])
            recording.append(stream)
            return _stream_response(stream)
        return upstream(request)

    adapter = make_native_adapter(tmp_path, upstream, max_artifact_bytes=100_000)
    plan = stable_plan(
        tmp_path,
        parameters={"prompt": "oversized native", "duration": 1, "seed": 7, "ogg": False},
    )
    assert adapter.client is not None
    adapter.client._transport.handler = handler  # type: ignore[union-attr]
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"
    assert recording and recording[0].closed is True
    # The metadata declared len(wav) bytes; reading stopped at the next chunk.
    assert 4044 < recording[0].received <= 16 * 1024
    assert recording[0].received < 64 * 1024
    assert not (plan.staging / "audio.wav").exists()
    assert not (plan.staging / "audio.ogg").exists()


async def test_extended_run_rejects_oversized_stream_without_artifacts(tmp_path) -> None:
    upstream = Upstream()
    recording: list[RecordingStream] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/artifacts/job-1":
            stream = RecordingStream([bytes(1024) for _ in range(64)])
            recording.append(stream)
            return _stream_response(stream)
        return upstream(request)

    adapter = make_adapter(tmp_path, upstream, max_artifact_bytes=100_000)
    plan = stable_plan(
        tmp_path,
        parameters={"prompt": "oversized extended", "duration": 1, "seed": 7, "ogg": False},
    )
    assert adapter.client is not None
    adapter.client._transport.handler = handler  # type: ignore[union-attr]
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"
    assert recording and recording[0].closed is True
    assert 4044 < recording[0].received <= 16 * 1024
    assert recording[0].received < 64 * 1024
    assert not (plan.staging / "audio.wav").exists()
    assert not (plan.staging / "audio.ogg").exists()

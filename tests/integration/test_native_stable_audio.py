"""A16-D02: native Stable Audio REST integration and inspection provenance.

The real application, Runtime and StableAudioAdapter run with a fake dedicated
unit and the native HTTP fixture only.  No weights, CUDA, external network or
real systemd are used.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import httpx

from tests.integration.native_audio_support import (
    AUDIO_MODEL,
    AUDIO_REVISION,
    IMPLEMENTATION_REVISION,
    JOB_ID,
    native_audio_stack,
)
from tests.integration.support import (
    OPERATOR,
    assert_contract,
    staging_dirs,
    wait_terminal,
)


def _submit(api, key: str, *, duration: float, ogg: bool = False):
    return api.post(
        "/v1/jobs",
        headers={**OPERATOR, "Idempotency-Key": key},
        json={
            "project_id": "demo",
            "model": {"id": AUDIO_MODEL, "version": "1"},
            "parameters": {"prompt": "native integration chime", "duration": duration, "ogg": ogg},
        },
    )


def test_native_job_publishes_local_digest_provenance_to_rest_inspection(
    tmp_path,
) -> None:
    with native_audio_stack(tmp_path) as stack:
        api = stack.api
        upstream = stack.upstream

        before = api.get(f"/v1/models/{AUDIO_MODEL}/1", headers=OPERATOR)
        assert before.status_code == 200, before.text
        assert before.json()["availability"] == "ready"
        assert before.json()["input_schema"]["properties"]["duration"]["maximum"] == 30.0

        submitted = _submit(api, "native-rest-1", duration=1)
        assert submitted.status_code == 202, submitted.text
        final = wait_terminal(api, OPERATOR, submitted.json()["id"])

        assert final["state"] == "SUCCEEDED", final
        assert final["artifact_ids"]
        asset_id = final["artifact_ids"][0]

        # Native lazy load: readiness only, zero /models/load, one generation.
        assert upstream.load_requests == []
        assert "/models/load" not in upstream.paths
        assert len(upstream.generate_requests) == 1
        body = json.loads(upstream.generate_requests[0].content)
        assert body["duration"] == 1.0
        assert body["model"] == "medium"
        assert body["mode"] == "text-to-audio"

        # The observed catalogue bound reached REST after the load without a
        # diagnostic backends probe.
        after = api.get(f"/v1/models/{AUDIO_MODEL}/1", headers=OPERATOR)
        assert after.status_code == 200, after.text
        duration = after.json()["input_schema"]["properties"]["duration"]
        assert (duration["maximum"], duration["default"]) == (3.0, 3.0)
        assert stack.adapter.qualified is True

        # Exactly one asset for the WAV, with local SHA-256 provenance in the
        # public REST inspection metadata.
        asset = api.get(f"/v1/assets/{asset_id}", headers=OPERATOR)
        assert asset.status_code == 200, asset.text
        asset_document = asset.json()
        assert_contract("Asset", asset_document)
        assert asset_document["format"] == "wav"
        assert asset_document["sha256"] == hashlib.sha256(upstream.wav).hexdigest()
        assert asset_document["bytes"] == len(upstream.wav)
        assert asset_document["model_revision"] == AUDIO_REVISION
        assert asset_document["seed"] == 4242
        assert asset_document["parameters"]["seed"] == 4242
        assert asset_document["parameters"]["mode"] == "text-to-audio"

        inspection = api.get(
            f"/v1/assets/{asset_id}/inspection", headers=OPERATOR
        )
        assert inspection.status_code == 200, inspection.text
        document = inspection.json()
        assert_contract("Inspection", document)
        metadata = document["metadata"]
        assert metadata["sha256"] == hashlib.sha256(upstream.wav).hexdigest()
        assert metadata["digest_source"] == "local_sha256"
        assert metadata["upstream_sha256_verified"] is False
        assert metadata["bytes"] == len(upstream.wav)
        assert metadata["sample_rate"] == 8000
        assert metadata["channels"] == 1
        assert "upstream_sha256" not in metadata

        content = api.get(f"/v1/assets/{asset_id}/content", headers=OPERATOR)
        assert content.status_code == 200
        assert content.content == upstream.wav
        assert str(JOB_ID) not in str(document)

        # The upstream-supplied path/download_url were never followed and the
        # bearer token never appears in public documents.
        assert all(
            "/etc/passwd" not in str(request.url) for request in upstream.requests
        )
        assert all(
            "evil.invalid" not in str(request.url) for request in upstream.requests
        )
        assert "fixture-stable-audio-token" not in json.dumps(document).lower()


def test_native_rejects_over_limit_after_qualified_bound(tmp_path) -> None:
    with native_audio_stack(tmp_path) as stack:
        api = stack.api
        accepted = _submit(api, "native-rest-limit-1", duration=1)
        assert accepted.status_code == 202, accepted.text
        assert wait_terminal(api, OPERATOR, accepted.json()["id"])["state"] == "SUCCEEDED"

        rejected = _submit(api, "native-rest-limit-2", duration=4)
        assert rejected.status_code == 422, rejected.text
        assert rejected.json()["code"] == "INVALID_INPUT"
        assert len(stack.upstream.generate_requests) == 1
        assert stack.upstream.load_requests == []


def test_native_implements_revision_pin_is_visible_in_model_and_asset(tmp_path) -> None:
    with native_audio_stack(tmp_path) as stack:
        api = stack.api
        submitted = _submit(api, "native-rest-pin-1", duration=1)
        assert submitted.status_code == 202, submitted.text
        final = wait_terminal(api, OPERATOR, submitted.json()["id"])
        assert final["state"] == "SUCCEEDED", final
        inspection = api.get(
            f"/v1/assets/{final['artifact_ids'][0]}/inspection", headers=OPERATOR
        ).json()
        assert inspection["metadata"]["digest_source"] == "local_sha256"
        assert inspection["metadata"]["upstream_sha256_verified"] is False
        assert IMPLEMENTATION_REVISION == stack.adapter._implementation_revision

class RecordingStream(httpx.AsyncByteStream):
    """Record how many bytes the adapter actually pulls from the response."""

    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.received = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.received += len(chunk)
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


def _assert_no_artifacts_or_reservations(stack, tmp_path: Path) -> None:
    assets = stack.api.get("/v1/assets", params={"project_id": "demo"}, headers=OPERATOR)
    assert assets.status_code == 200, assets.text
    assert assets.json()["items"] == []
    assert stack.container.objects.reserved_bytes == 0
    assert stack.container.objects.usage() == 0
    assert staging_dirs(tmp_path / "data") == []


def test_rest_padded_prompt_is_normalized_for_request_and_provenance(
    tmp_path,
) -> None:
    with native_audio_stack(tmp_path) as stack:
        api = stack.api
        submitted = api.post(
            "/v1/jobs",
            headers={**OPERATOR, "Idempotency-Key": "native-rest-padded"},
            json={
                "project_id": "demo",
                "model": {"id": AUDIO_MODEL, "version": "1"},
                "parameters": {
                    "prompt": "\t  spaced native prompt  \n",
                    "duration": 1,
                    "ogg": False,
                },
            },
        )
        assert submitted.status_code == 202, submitted.text
        final = wait_terminal(api, OPERATOR, submitted.json()["id"])
        assert final["state"] == "SUCCEEDED", final
        assert final["artifact_ids"]
        asset_id = final["artifact_ids"][0]

        sent = json.loads(stack.upstream.generate_requests[0].content)
        assert sent["prompt"] == "spaced native prompt"
        assert stack.upstream.parameters["prompt"] == "spaced native prompt"

        asset = api.get(f"/v1/assets/{asset_id}", headers=OPERATOR).json()
        assert_contract("Asset", asset)
        assert asset["prompt"] == "spaced native prompt"
        assert asset["parameters"]["prompt"] == "spaced native prompt"
        # The upstream-resolved seed is in both provenance locations.
        assert asset["seed"] == 4242
        assert asset["parameters"]["seed"] == 4242
        inspection = api.get(
            f"/v1/assets/{asset_id}/inspection", headers=OPERATOR
        ).json()
        assert inspection["metadata"]["digest_source"] == "local_sha256"
        assert inspection["metadata"]["upstream_sha256_verified"] is False


def test_rest_whitespace_only_prompt_fails_before_generate(tmp_path) -> None:
    with native_audio_stack(tmp_path) as stack:
        submitted = stack.api.post(
            "/v1/jobs",
            headers={**OPERATOR, "Idempotency-Key": "native-rest-blank"},
            json={
                "project_id": "demo",
                "model": {"id": AUDIO_MODEL, "version": "1"},
                "parameters": {"prompt": " \t\n ", "duration": 1},
            },
        )
        assert submitted.status_code == 202, submitted.text
        final = wait_terminal(stack.api, OPERATOR, submitted.json()["id"])
        assert final["state"] == "FAILED", final
        assert final["error"]["code"] == "INVALID_INPUT"
        assert final["artifact_ids"] == []
        assert stack.upstream.generate_requests == []
        assert stack.upstream.load_requests == []
        _assert_no_artifacts_or_reservations(stack, tmp_path)


def test_rest_upstream_prompt_change_fails_with_zero_artifacts_and_reclaims(
    tmp_path,
) -> None:
    with native_audio_stack(tmp_path) as stack:
        stack.upstream.artifact_prompt_override = "changed text"
        submitted = stack.api.post(
            "/v1/jobs",
            headers={**OPERATOR, "Idempotency-Key": "native-rest-prompt-change"},
            json={
                "project_id": "demo",
                "model": {"id": AUDIO_MODEL, "version": "1"},
                "parameters": {
                    "prompt": "  expected prompt  ",
                    "duration": 1,
                },
            },
        )
        assert submitted.status_code == 202, submitted.text
        final = wait_terminal(stack.api, OPERATOR, submitted.json()["id"])
        assert final["state"] == "FAILED", final
        assert final["error"]["code"] == "ARTIFACT_INVALID"
        assert final["artifact_ids"] == []
        assert len(stack.upstream.generate_requests) == 1
        _assert_no_artifacts_or_reservations(stack, tmp_path)


def test_rest_streaming_oversize_stops_early_and_reclaims(tmp_path) -> None:
    with native_audio_stack(tmp_path, max_artifact_bytes=100_000) as stack:
        original = stack.adapter.client._transport.handler
        streams: list[RecordingStream] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == f"/artifacts/{JOB_ID}":
                stream = RecordingStream([bytes(1024) for _ in range(64)])
                streams.append(stream)
                return httpx.Response(
                    200,
                    headers={"content-type": "audio/wav"},
                    stream=stream,
                )
            return original(request)

        stack.adapter.client._transport.handler = handler
        submitted = _submit(stack.api, "native-rest-oversize", duration=1)
        assert submitted.status_code == 202, submitted.text
        final = wait_terminal(stack.api, OPERATOR, submitted.json()["id"])
        assert final["state"] == "FAILED", final
        assert final["error"]["code"] == "ARTIFACT_INVALID"
        assert final["artifact_ids"] == []
        assert streams and streams[0].closed is True
        # Metadata declares 4,044 bytes; reading stopped far below 64 KiB.
        assert 4_044 < streams[0].received <= 16 * 1024
        assert streams[0].received < 64 * 1024
        _assert_no_artifacts_or_reservations(stack, tmp_path)


def test_rest_streaming_truncated_response_fails_with_zero_artifacts(tmp_path) -> None:
    with native_audio_stack(tmp_path) as stack:
        original = stack.adapter.client._transport.handler
        streams: list[RecordingStream] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == f"/artifacts/{JOB_ID}":
                stream = RecordingStream([bytes(1000)])
                streams.append(stream)
                return httpx.Response(
                    200,
                    headers={"content-type": "audio/wav"},
                    stream=stream,
                )
            return original(request)

        stack.adapter.client._transport.handler = handler
        submitted = _submit(stack.api, "native-rest-truncated", duration=1)
        assert submitted.status_code == 202, submitted.text
        final = wait_terminal(stack.api, OPERATOR, submitted.json()["id"])
        assert final["state"] == "FAILED", final
        assert final["error"]["code"] == "ARTIFACT_INVALID"
        assert final["artifact_ids"] == []
        assert streams and streams[0].closed is True
        _assert_no_artifacts_or_reservations(stack, tmp_path)

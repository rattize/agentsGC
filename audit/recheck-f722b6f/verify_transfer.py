"""Offline probe for response buffering beyond the configured artifact cap."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from studio.contracts.runtime import RuntimeFault
from tests.backends.test_stable_audio_native import NativeUpstream, make_native_adapter


class Body(httpx.AsyncByteStream):
    received = 0

    async def __aiter__(self):
        for _ in range(16):
            self.received += 1024
            yield bytes(1024)


async def main():
    body = Body()

    def respond(request):
        return httpx.Response(200, headers={"Content-Type": "audio/wav"}, stream=body)

    with TemporaryDirectory() as folder:
        adapter = make_native_adapter(Path(folder), NativeUpstream(), max_artifact_bytes=1024)
        try:
            async with httpx.AsyncClient(base_url="http://127.0.0.1", transport=httpx.MockTransport(respond)) as client:
                try:
                    await adapter._download(client, {}, "fixture", "wav")
                except RuntimeFault as exc:
                    assert exc.code == "ARTIFACT_INVALID"
                else:
                    raise AssertionError("oversized body accepted")
            print("limit=1024 received=", body.received, "ARTIFACT_INVALID")
            assert body.received == 16384
        finally:
            await adapter.aclose()


if __name__ == "__main__":
    asyncio.run(main())

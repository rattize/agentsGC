"""Offline reproduction using the pinned service request model, no live calls."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from inference import GenerateRequest
from studio.contracts.runtime import RuntimeFault
from tests.backends.test_stable_audio_native import (
    NativeUpstream, make_native_adapter, run_plan, stable_plan,
)


class NormalizingService(NativeUpstream):
    def __call__(self, request):
        if request.url.path == "/audio/generate":
            normalized = GenerateRequest.model_validate_json(request.content)
            request = httpx.Request(request.method, request.url, headers=request.headers,
                                    content=normalized.model_dump_json().encode())
        return super().__call__(request)


async def main():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        for prompt in ("test", "  test  "):
            upstream = NormalizingService()
            adapter = make_native_adapter(root, upstream)
            plan = stable_plan(root, parameters={"prompt": prompt, "ogg": False})
            try:
                await adapter.load(plan)
                await run_plan(adapter, plan)
                outcome = "SUCCEEDED"
            except RuntimeFault as exc:
                outcome = exc.code
            finally:
                await adapter.aclose()
            print("padded", prompt != prompt.strip(), "outcome", outcome,
                  "POST count", len(upstream.generate_requests),
                  "normalized", upstream.last_job_parameters["prompt"] == prompt.strip())
            assert outcome == ("ARTIFACT_INVALID" if prompt != prompt.strip() else "SUCCEEDED")


if __name__ == "__main__":
    asyncio.run(main())

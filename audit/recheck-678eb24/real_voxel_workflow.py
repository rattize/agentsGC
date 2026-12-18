"""Isolated actual GPU inference through the Studio native worker boundary.

The mock catalog and fake GPU controller are deliberate test fixtures. The
adapter's run method alone is substituted; no production model registration.
"""
import argparse
import asyncio
import hashlib
import json
import os
import tempfile
from pathlib import Path

import httpx

from studio.backends.paths import spawn_worker
from studio.contracts.runtime import ArtifactCandidate, Progress, Result
from tests.integration.support import OPERATOR, base_config, assert_contract
from tests.integration.test_recheck5_regressions import _build_app, _client, _submit_async
from tests.e2e.test_mcp_stdio import api_server, mcp, _token_file, _assert_success


async def generate(work, lab, python):
    app = _build_app(work, config=base_config(models=[
        {"id": "mock-voxel", "lane": "gpu", "peak_vram_mib": 8192, "timeout_seconds": 180}
    ]))
    core = app.state.container
    probe = Path(__file__).with_name("trellis_stage1_probe.py").resolve()

    async def run(plan, emit):
        await emit(Progress("RUNNING", "generate", 10))
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG") if k in os.environ}
        env.update(PYTHONPATH=str(lab / "deps"), PYTHONDONTWRITEBYTECODE="1",
                   HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
        worker = await spawn_worker(plan.staging, [
            str(python), "-B", str(probe), "--lab", str(lab),
            "--prompt", str(plan.parameters["prompt"]), "--seed", "42"
        ], env=env)
        assert await worker.wait() == 0
        data = (plan.staging / "voxel.json").read_bytes()
        doc = json.loads(data)
        return Result([ArtifactCandidate("voxel.json", "source", "voxel-json",
            "application/vnd.creation-studio.voxel+json", None, (),
            {"dimensions": doc["dimensions"], "occupied_cells": len(doc["cells"]),
             "voxel_size": doc["voxel_size"], "representation": doc["representation"],
             "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)})],
            "f8e8cf00c40d53dea26b718e49169ce83cf24c67", 42, dict(plan.parameters))

    core.adapters["mock"].run = run
    async with app.router.lifespan_context(app), _client(app) as api:
        job_id = await _submit_async(api, "real-voxel-audit-0001",
            model={"id": "mock-voxel", "version": "1"},
            parameters={"prompt": "a simple wooden chair with four legs and a tall backrest", "seed": 42})
        states = []
        async with asyncio.timeout(180):
            while True:
                reply = await api.get(f"/v1/jobs/{job_id}", headers=OPERATOR)
                reply.raise_for_status()
                job = reply.json()
                if not states or states[-1] != job["state"]:
                    states.append(job["state"])
                if job["state"] in ("SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED"):
                    break
                await asyncio.sleep(.05)
        assert job["state"] == "SUCCEEDED", job.get("error")
        assert_contract("Job", job)
        asset_id = job["artifact_ids"][0]
        content = await api.get(f"/v1/assets/{asset_id}/content", headers=OPERATOR)
        content.raise_for_status()
        assert len(json.loads(content.content)["cells"]) > 0
        print("Native job states:", states, "bytes:", len(content.content), flush=True)
        return content.content


def import_and_mcp(work, data):
    token = _token_file(work, OPERATOR["Authorization"].split()[1])
    with api_server(work) as base:
        with httpx.Client(base_url=base, trust_env=False, headers=OPERATOR) as api:
            response = api.post("/v1/assets", params={"project_id": "demo", "filename": "trellis.voxel.json"},
                                headers={"Idempotency-Key": "real-voxel-import-0001"}, content=data)
            assert response.status_code == 201, response.text
            asset = response.json()
            assert_contract("Asset", asset)
            assert asset["origin"] == "imported" and not asset["mock"]
            assert asset["sha256"] == hashlib.sha256(data).hexdigest()
            assert api.get(f"/v1/assets/{asset['id']}/content").content == data
            with mcp(base, token) as client:
                assert client.initialize()["serverInfo"]
                result = _assert_success(client.call_tool("get_asset", {"asset_id": asset["id"]}), "get_asset")
                assert result["sha256"] == asset["sha256"]
                inspection = _assert_success(client.call_tool("inspect_asset", {"asset_id": asset["id"]}), "inspect_asset")
                assert_contract("Inspection", inspection)
                assert inspection["asset_id"] == asset["id"]
            print("REST import/content and live stdio MCP get/inspect: PASS; SHA-256", asset["sha256"])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--lab", type=Path, required=True)
    parser.add_argument("--python", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="studio-real-voxel-") as directory:
        root = Path(directory)
        (root / "generate").mkdir()
        (root / "import").mkdir()
        data = asyncio.run(generate(root / "generate", args.lab.resolve(), args.python.absolute()))
        (args.lab / "trellis-studio.voxel.json").write_bytes(data)
        import_and_mcp(root / "import", data)


if __name__ == "__main__":
    main()

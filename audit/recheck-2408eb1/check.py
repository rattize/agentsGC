"""Offline evidence cross-check and cold-start duration diagnostic."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import tomllib

from tests.integration.test_native_stable_audio import (
    OPERATOR, _submit, native_audio_stack, wait_terminal,
)

root = Path("audit/a16-d02")
evidence = json.loads((root / "hardware_acceptance_2026-12-27.json").read_text())
source = Path("../stablesound-service/services/stable-audio")
for name, expected in evidence["source_hashes"].items():
    assert hashlib.sha256((source / name).read_bytes()).hexdigest() == expected
assert hashlib.sha256(Path("ops/stable-audio/openapi.native.fixture.json").read_bytes().strip()).hexdigest() == evidence["openapi_compact_sha256"]
packages = tomllib.loads((source / "uv.lock").read_text())["package"]
prefixes = {"08ed2686", "30ac3869", "ccba62eb", "e9e49843", "7556d9ec", "e5c8a26c", "694cf387"}
assert prefixes <= {w["hash"][7:15] for p in packages for w in p.get("wheels", []) if "x86_64" in w["url"]}
shared = evidence["shared_acceptance"]
cold, warm = shared["cold_job"], shared["warm_mcp_job"]
for job in (cold, warm):
    assert job["state"] == "SUCCEEDED" and job["provenance"]["sha256"] == job["wav_sha256"]
    assert job["wav_bytes"] == 176444
assert cold["unit"]["main_pid"] == warm["unit"]["main_pid"]
assert warm["service_metrics"]["model_load_seconds"] == 0
assert shared["public_limits"]["rest_duration"] == shared["public_limits"]["mcp_duration"]
assert shared["public_limits"]["rest_duration"]["maximum"] == 12
assert evidence["final"]["external_compute_pids_preserved"]
assert evidence["cleanup"]["cgroup_empty"] and not evidence["cleanup"]["unit_active"]
print("Evidence consistency OK")
with TemporaryDirectory() as folder, native_audio_stack(Path(folder)) as stack:
    stack.upstream.max_duration = 12
    first = _submit(stack.api, "audit-cold-duration-001", duration=13)
    assert first.status_code == 202
    job = wait_terminal(stack.api, OPERATOR, first.json()["id"])
    sent = json.loads(stack.upstream.generate_requests[0].content)["duration"]
    second = _submit(stack.api, "audit-cold-duration-002", duration=13)
    print("cold:", first.status_code, job["state"], "requested:", job["parameters"]["duration"],
          "sent:", sent, "second:", second.status_code)
    assert job["state"] == "SUCCEEDED" and sent == 12 and second.status_code == 422
    assert len(stack.upstream.generate_requests) == 1

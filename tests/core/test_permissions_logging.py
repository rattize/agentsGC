"""CS-20: private file modes and sanitised Core logs."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

from studio.core.config import token_digest
from tests.core.fakes import FakeAdapter, FakeClock, FakeRuntime, build_container

REPO_ROOT = Path(__file__).resolve().parents[2]
MODEL = {"id": "mock-image", "version": "1"}

UMASK_SCRIPT = """
import json
import os
import sys

os.umask(0)

from pathlib import Path
from tests.core.fakes import build_container

container = build_container(Path(sys.argv[1]))
backup = container.db.backup("permission-check")
data = container.settings.data_dir
result = {
    "root": data.stat().st_mode & 0o777,
    "db": (data / "studio.db").stat().st_mode & 0o777,
    "wal": ((data / "studio.db-wal").stat().st_mode & 0o777)
    if (data / "studio.db-wal").exists()
    else None,
    "secret": (data / "secret.key").stat().st_mode & 0o777,
    "backups": (data / "backups").stat().st_mode & 0o777,
    "backup": backup.stat().st_mode & 0o777,
    "lock": (data / "studio.lock").stat().st_mode & 0o777,
}
container.close()
print(json.dumps(result))
"""


def test_permissive_umask_still_yields_private_modes(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-c", UMASK_SCRIPT, str(tmp_path / "root")],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    modes = json.loads(result.stdout.strip().splitlines()[-1])
    assert modes["root"] == 0o700
    assert modes["db"] == 0o600
    assert modes["wal"] in (None, 0o600)
    assert modes["secret"] == 0o600
    assert modes["backups"] == 0o700
    assert modes["backup"] == 0o600
    assert modes["lock"] == 0o600


def test_existing_permissive_secret_is_tightened(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir(mode=0o755)
    os.chmod(data, 0o755)
    secret = data / "secret.key"
    secret.write_text("ab" * 32, encoding="utf-8")
    os.chmod(secret, 0o644)

    container = build_container(tmp_path, clock=FakeClock())
    assert container.cursor_secret == bytes.fromhex("ab" * 32)
    assert data.stat().st_mode & 0o777 == 0o700
    assert secret.stat().st_mode & 0o777 == 0o600
    container.close()


async def test_forced_exception_logs_are_sanitised(tmp_path, caplog) -> None:
    class LeakyRuntime(FakeRuntime):
        async def execute(self, plan, emit):
            raise RuntimeError(
                "prompt=SENSITIVE_PROMPT path=/home/secret/host token=CUSTOM_TOKEN"
            )

    runtime = LeakyRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock()
    )
    principal = container.settings.principal("operator")
    job = container.jobs.submit(
        principal,
        {
            "project_id": "demo",
            "model": MODEL,
            "parameters": {"prompt": "SENSITIVE_PROMPT"},
        },
        "sanitised-log-01",
    )["id"]

    caplog.set_level(logging.ERROR, logger="studio.dispatch")
    await container.dispatcher.tick()
    await container.dispatcher.drain()

    document = container.jobs.public(job)
    assert document["state"] == "FAILED"
    assert document["error"] == {
        "code": "INTERNAL",
        "message": "The job failed",
    }
    assert job in caplog.text
    assert "INTERNAL" in caplog.text
    for secret in ("SENSITIVE_PROMPT", "/home/secret/host", "CUSTOM_TOKEN"):
        assert secret not in caplog.text
    await container.dispatcher.close()


def test_digest_helper_reads_the_token_from_stdin() -> None:
    token = "stdin-token-0123456789abcdef0123456789"
    result = subprocess.run(
        [sys.executable, "-m", "studio.core.config", "digest"],
        cwd=REPO_ROOT,
        input=token + "\n",
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == hashlib.sha256(token.encode()).hexdigest() == token_digest(token)

    # A plaintext token in argv is refused and never echoed.
    refused = subprocess.run(
        [sys.executable, "-m", "studio.core.config", "digest", token],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert refused.returncode == 2
    assert token not in refused.stdout + refused.stderr

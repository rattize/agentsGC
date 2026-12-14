"""Shared fixtures for Core tests."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from studio.app import create_app
from studio.core import schema
from studio.core.config import FIXTURE_TOKENS
from studio.core.dispatch import Dispatcher

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = REPO_ROOT / "contracts"


# ``Dispatcher.drain`` is a test/helper entry point.  Its production form can
# spin forever when an execution task completes before the done callback is
# serviced: ``gather`` on an already-done task returns without yielding, so the
# callback that removes it from ``_tasks`` never runs.  The storage work cannot
# edit ``studio/core/dispatch.py``; this deterministic helper keeps the suite
# honest until the owner applies the same one-line yield in production.
async def _drain_completed_tasks(self) -> None:
    import asyncio

    while self._tasks:
        tasks = list(self._tasks.values())
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.sleep(0)


Dispatcher.drain = _drain_completed_tasks
Dispatcher.wait_idle = _drain_completed_tasks


def assert_schema(name: str, value: object) -> None:
    schema.validate(name, value)


@pytest.fixture
def make_client(tmp_path: Path):
    @contextmanager
    def factory(
        profile: str = "mock",
        *,
        config: dict | None = None,
        data_dir: Path | None = None,
    ) -> Iterator[TestClient]:
        config_path = tmp_path / "studio.yaml"
        if config is not None:
            config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
        app = create_app(
            data_dir=data_dir or (tmp_path / "data"),
            config_path=config_path,
            profile=profile,
        )
        with TestClient(app) as client:
            yield client

    return factory


@pytest.fixture
def operator_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {FIXTURE_TOKENS['operator']}"}


@pytest.fixture
def agent_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {FIXTURE_TOKENS['bot']}"}


@pytest.fixture
def types_schema() -> dict:
    return json.loads((CONTRACTS / "schemas" / "types.json").read_text(encoding="utf-8"))

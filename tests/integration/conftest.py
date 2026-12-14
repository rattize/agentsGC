"""Fixtures for the integration suite.

Every test gets its own temporary data directory, configuration file and
application instance.  No fixture is shared between tests, so a leaked slot,
session or object cannot make a later test pass or fail.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.integration.support import (
    AGENT,
    OPERATOR,
    base_config,
    running_app,
    write_config,
)


@pytest.fixture
def agent_headers() -> dict[str, str]:
    return dict(AGENT)


@pytest.fixture
def operator_headers() -> dict[str, str]:
    return dict(OPERATOR)


@pytest.fixture
def make_config(tmp_path: Path):
    """Return a callable that writes a configuration file for this test."""

    counter = {"value": 0}

    def factory(**overrides: Any) -> tuple[Path, dict[str, Any]]:
        counter["value"] += 1
        config = base_config(**overrides)
        path = tmp_path / f"studio-{counter['value']}.yaml"
        write_config(path, config)
        return path, config

    return factory


@pytest.fixture
def make_client(tmp_path: Path):
    """Start the real application with a fresh data directory.

    ``config`` may be a complete document; otherwise a generous mock-profile
    document is generated.  Passing ``config_path`` and ``data_dir`` lets a
    restart test recreate the app over the same durable state.
    """

    @contextmanager
    def factory(
        *,
        config: Mapping[str, Any] | None = None,
        config_path: Path | None = None,
        data_dir: Path | None = None,
        profile: str = "mock",
    ) -> Iterator[tuple[TestClient, Any]]:
        with running_app(
            tmp_path,
            config=config,
            config_path=config_path,
            data_dir=data_dir,
            profile=profile,
        ) as pair:
            yield pair

    return factory


@pytest.fixture
def client_and_container(make_client):
    with make_client() as pair:
        yield pair

"""Configuration loading and credential handling."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from studio.core.config import (
    FIXTURE_TOKENS,
    ConfigError,
    load_settings,
    token_digest,
)


def test_token_digest_is_sha256_hex() -> None:
    digest = token_digest("x" * 32)
    assert len(digest) == 64
    assert int(digest, 16) >= 0


def test_default_mock_profile(tmp_path: Path) -> None:
    settings = load_settings(
        config_path=tmp_path / "missing.yaml", profile="mock", data_dir=tmp_path / "data"
    )
    assert settings.profile == "mock"
    assert [project.id for project in settings.projects] == ["demo"]
    assert {principal.id for principal in settings.auth.principals} == {"operator", "bot"}
    assert settings.backends["mock"]["type"] == "mock"
    assert settings.runtime["simulated"] is True
    assert settings.auth.authenticate(FIXTURE_TOKENS["operator"]).role == "operator"
    assert settings.auth.authenticate("wrong-token-but-long-enough-000000") is None


def test_unknown_profile_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_settings(
            config_path=tmp_path / "missing.yaml", profile="production", data_dir=tmp_path
        )


def test_managed_profile_requires_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_settings(
            config_path=tmp_path / "missing.yaml", profile="managed", data_dir=tmp_path
        )


def test_managed_profile_requires_principals(tmp_path: Path) -> None:
    path = tmp_path / "studio.yaml"
    path.write_text(
        yaml.safe_dump({"profile": "managed", "projects": [{"id": "demo", "name": "D"}]}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_settings(config_path=path, profile="managed", data_dir=tmp_path)


def test_scope_escalation_rejected(tmp_path: Path) -> None:
    path = tmp_path / "studio.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "projects": [{"id": "demo", "name": "D"}],
                "auth": {
                    "principals": [
                        {
                            "id": "bot",
                            "role": "agent",
                            "scopes": ["read", "asset:delete"],
                            "token_sha256": token_digest("b" * 40),
                            "projects": ["demo"],
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_settings(config_path=path, profile="mock", data_dir=tmp_path)


def test_unknown_project_membership_rejected(tmp_path: Path) -> None:
    path = tmp_path / "studio.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "projects": [{"id": "demo", "name": "D"}],
                "auth": {
                    "principals": [
                        {
                            "id": "bot",
                            "role": "agent",
                            "token_sha256": token_digest("b" * 40),
                            "projects": ["other"],
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_settings(config_path=path, profile="mock", data_dir=tmp_path)


def test_explicit_cursor_secret(tmp_path: Path) -> None:
    path = tmp_path / "studio.yaml"
    secret = "ab" * 32
    path.write_text(
        yaml.safe_dump(
            {
                "projects": [{"id": "demo", "name": "D"}],
                "cursor_secret": secret,
            }
        ),
        encoding="utf-8",
    )
    settings = load_settings(config_path=path, profile="mock", data_dir=tmp_path)
    assert settings.cursor_secret == bytes.fromhex(secret)

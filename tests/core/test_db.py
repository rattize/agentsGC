"""SQLite layout, migrations and transaction semantics."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from studio.core.db import Database


def test_migrations_apply_once(tmp_path: Path) -> None:
    database = Database(tmp_path / "studio.db")
    latest = max(version for version, _ in database.migrations())
    assert database.initialize() == latest
    assert database.initialize() == latest
    with database.connect() as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        slots = {
            row["slot_id"]: row["lane"]
            for row in connection.execute("SELECT slot_id, lane FROM slots")
        }
        assert slots == {
            "gpu:0": "gpu",
            "cpu:0": "cpu",
            "cpu:1": "cpu",
            "remote:0": "remote",
        }
        assert connection.execute("SELECT COUNT(*) FROM lane_policy").fetchone()[0] == 3
        assert database.objects_dir.is_dir()
        assert database.staging_dir.is_dir()


def test_foreign_keys_enforced(tmp_path: Path) -> None:
    database = Database(tmp_path / "studio.db")
    database.initialize()
    with pytest.raises(sqlite3.IntegrityError):
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_memberships(project_id, principal_id) VALUES (?, ?)",
                ("missing", "missing"),
            )


def test_transaction_rolls_back(tmp_path: Path) -> None:
    database = Database(tmp_path / "studio.db")
    database.initialize()
    with pytest.raises(RuntimeError):
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO projects(id, name, active) VALUES ('x', 'X', 1)"
            )
            raise RuntimeError("boom")
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM projects").fetchone()[0] == 0


def test_slot_job_fence_pairing(tmp_path: Path) -> None:
    database = Database(tmp_path / "studio.db")
    database.initialize()
    with pytest.raises(sqlite3.IntegrityError):
        with database.transaction() as connection:
            connection.execute(
                "UPDATE slots SET fence = 'abc' WHERE slot_id = 'gpu:0'"
            )

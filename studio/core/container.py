"""Composition root.

``Container`` owns the process-wide singletons: settings, database, clock,
adapters, runtime, registry, rate limiter and session store.  API modules never
construct these themselves, which keeps tests able to swap a fake clock or a
fixture runtime.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Mapping

from studio.backends import build_adapters
from studio.contracts.adapter import Adapter
from studio.core.clock import Clock, SystemClock
from studio.core.config import Settings
from studio.core.db import Database
from studio.core.ratelimit import RateLimiter
from studio.core.registry import ModelRegistry
from studio.core.sessions import SessionStore
from studio.runtime import build_runtime

SECRET_FILE = "secret.key"


class Container:
    def __init__(self, settings: Settings, *, clock: Clock | None = None) -> None:
        self.settings = settings
        self.clock: Clock = clock or SystemClock()
        self.db = Database(settings.data_dir / "studio.db")
        self.adapters: Mapping[str, Adapter] = build_adapters(settings.backends)
        self.runtime = build_runtime(settings.runtime, self.adapters)
        self.registry = ModelRegistry.from_adapters(self.adapters, settings.models)
        self.limiter = RateLimiter(self.clock)
        self.sessions = SessionStore(self.db, self.clock, settings)
        self._cursor_secret: bytes | None = settings.cursor_secret
        self._started = False

    # -- lifecycle ------------------------------------------------------
    def start(self) -> None:
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.db.initialize()
        self._cursor_secret = self._cursor_secret or self._load_or_create_secret()
        self.sync_catalog()
        self._started = True

    def close(self) -> None:
        self._started = False

    @property
    def started(self) -> bool:
        return self._started

    # -- secrets --------------------------------------------------------
    def _load_or_create_secret(self) -> bytes:
        path = self.settings.data_dir / SECRET_FILE
        if path.exists():
            return bytes.fromhex(path.read_text(encoding="utf-8").strip())
        secret = secrets.token_bytes(32)
        path.write_text(secret.hex(), encoding="utf-8")
        path.chmod(0o600)
        return secret

    @property
    def cursor_secret(self) -> bytes:
        if self._cursor_secret is None:
            self._cursor_secret = self._load_or_create_secret()
        return self._cursor_secret

    # -- catalog --------------------------------------------------------
    def sync_catalog(self) -> None:
        """Mirror projects and principals from configuration into SQLite."""
        with self.db.transaction() as connection:
            project_ids = [project.id for project in self.settings.projects]
            for project in self.settings.projects:
                connection.execute(
                    "INSERT INTO projects(id, name, active) VALUES (?, ?, 1)"
                    " ON CONFLICT(id) DO UPDATE SET name = excluded.name, active = 1",
                    (project.id, project.name),
                )
            placeholders = ",".join("?" for _ in project_ids)
            connection.execute(
                f"UPDATE projects SET active = 0 WHERE id NOT IN ({placeholders})",
                project_ids,
            )
            principal_ids = [principal.id for principal in self.settings.auth.principals]
            for principal in self.settings.auth.principals:
                connection.execute(
                    "INSERT INTO principals(id, role, scopes_json, active) VALUES (?, ?, ?, 1)"
                    " ON CONFLICT(id) DO UPDATE SET role = excluded.role,"
                    " scopes_json = excluded.scopes_json, active = 1",
                    (
                        principal.id,
                        principal.role,
                        json.dumps(sorted(principal.scopes)),
                    ),
                )
                connection.execute(
                    "DELETE FROM project_memberships WHERE principal_id = ?",
                    (principal.id,),
                )
                for project_id in sorted(principal.projects):
                    connection.execute(
                        "INSERT OR IGNORE INTO project_memberships(project_id, principal_id)"
                        " VALUES (?, ?)",
                        (project_id, principal.id),
                    )
            placeholders = ",".join("?" for _ in principal_ids)
            connection.execute(
                f"UPDATE principals SET active = 0 WHERE id NOT IN ({placeholders})",
                principal_ids,
            )
            connection.execute(
                "DELETE FROM project_memberships WHERE principal_id IN"
                " (SELECT id FROM principals WHERE active = 0)"
            )

    # -- helpers --------------------------------------------------------
    def model(self, model_id: str, version: str):
        return self.registry.get(model_id, version)

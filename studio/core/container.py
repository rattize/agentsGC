"""Composition root.

``Container`` owns the process-wide singletons: settings, database, clock,
object store, adapters, runtime, registry, job/asset repositories, rate limiter,
session store and dispatcher.  API modules never construct these themselves,
which keeps tests able to swap a fake clock or a fixture runtime.
"""

from __future__ import annotations

import json
import os
import secrets
from collections.abc import Mapping

from studio.backends import build_adapters
from studio.contracts.adapter import Adapter
from studio.core.assets import AssetRepository
from studio.core.clock import Clock, SystemClock
from studio.core.config import Settings
from studio.core.db import Database
from studio.core.dispatch import Dispatcher
from studio.core.jobs import JobRepository
from studio.core.ratelimit import RateLimiter
from studio.core.registry import ModelDefinition, ModelRegistry
from studio.core.sessions import SessionStore
from studio.core.storelock import StoreLock, ensure_private_directory
from studio.runtime import build_runtime
from studio.storage.objects import ObjectStore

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
        self.objects = ObjectStore(settings.data_dir, settings.limits)
        self.jobs = JobRepository(
            self.db,
            settings,
            self.registry,
            self.limiter,
            self.clock,
            cursor_secret=lambda: self.cursor_secret,
            objects=self.objects,
            submission_check=self.submission_blocker,
        )
        self.assets = AssetRepository(
            self.db,
            settings,
            self.objects,
            self.limiter,
            self.clock,
            cursor_secret=lambda: self.cursor_secret,
        )
        self.dispatcher = Dispatcher(self)
        self.runtime_degraded = False
        self.runtime_error: str | None = None
        #: Backends whose configured ownership binding did not match the
        #: adapter declaration.  They are never probed or started.
        self.invalid_backends: frozenset[str] = frozenset()
        #: Latest observed health per backend (``ok``/``degraded``/``offline``).
        self.backend_health: dict[str, str] = {}
        self._cursor_secret: bytes | None = settings.cursor_secret
        self._store_lock: StoreLock | None = None
        self._started = False

    # -- lifecycle ------------------------------------------------------
    def acquire_store(self) -> None:
        """Take the data-root lifetime lock before any store access.

        The data root itself is created private (``0700``) first; the lock file
        is created with ``0600``.  A concurrent Core on the same root raises
        :class:`~studio.core.storelock.StoreLocked` without touching the
        database, staging, objects or recovery state.
        """
        if self._store_lock is not None:
            return
        ensure_private_directory(self.settings.data_dir)
        lock = StoreLock(self.settings.data_dir)
        lock.acquire()
        self._store_lock = lock

    def release_store(self) -> None:
        if self._store_lock is not None:
            self._store_lock.release()
            self._store_lock = None

    def start(self) -> None:
        self.acquire_store()
        try:
            self.db.initialize()
            self.objects.ensure_layout()
            self._cursor_secret = self._cursor_secret or self._load_or_create_secret()
            self.sync_catalog()
            self.jobs.recover_after_restart()
        except BaseException:
            # Failed startup must not leave a stale owner behind.
            self.release_store()
            raise
        self._started = True

    async def refresh_availability(self) -> None:
        """Probe each backend once and apply the result to the catalogue.

        The adapter's ``describe`` output is refreshed at the same time so the
        public capability schema (for example an observed ``maximum``) matches
        the service that was just observed.  Invalid ownership bindings are not
        probed at all and stay unavailable.
        """
        health: dict[str, str] = {}
        cold: dict[str, bool] = {}
        for backend_id, adapter in self.adapters.items():
            if backend_id in self.invalid_backends:
                health[backend_id] = "offline"
                cold[backend_id] = False
                continue
            try:
                health[backend_id] = await adapter.health()
            except Exception:
                health[backend_id] = "offline"
            cold[backend_id] = self.cold_start_ready(backend_id)
        self.registry.refresh(self.adapters)
        self.registry.apply_backend_health(health, cold_start_ready=cold)
        self.backend_health = health

    def cold_start_ready(self, backend_id: str) -> bool:
        """Ask the adapter whether it can be started on demand.

        Only adapters that declare the explicit signal participate; the mock
        and other CPU adapters keep the previous availability semantics.
        """
        adapter = self.adapters.get(backend_id)
        probe = getattr(adapter, "cold_start_ready", None)
        if not callable(probe):
            return False
        try:
            return bool(probe())
        except Exception:
            return False

    def submission_blocker(self, model: ModelDefinition) -> str | None:
        """Return a public error code when a submit can never cold-start.

        A transiently stopped dedicated unit is not a blocker: the adapter's
        cold-start proof is local (enabled, unit, endpoint, credentials, pinned
        revision) and performs no network I/O.  Missing credentials, a disabled
        backend, an invalid ownership binding or no dedicated unit are.
        """
        backend_id = model.backend_id
        if backend_id in self.invalid_backends:
            return "MODEL_UNAVAILABLE"
        config = self.settings.backends.get(backend_id) or {}
        if config.get("enabled", True) is False:
            return "MODEL_UNAVAILABLE"
        adapter = self.adapters.get(backend_id)
        if adapter is None:
            return "MODEL_UNAVAILABLE"
        probe = getattr(adapter, "cold_start_ready", None)
        if callable(probe) and not self.cold_start_ready(backend_id):
            return "MODEL_UNAVAILABLE"
        return None

    def validate_backend_bindings(self) -> None:
        """Reject enabled backends without a unique dedicated unit/endpoint.

        Runtime validates its own map; this cross-checks the adapter's declared
        ownership so a backend cannot be routed to another profile's worker.
        The complete set of invalid backend ids is recorded before raising so
        the application can keep those backends unprobed and unavailable.
        """
        from studio.core.config import ConfigError

        runtime = self.settings.runtime
        units = runtime.get("units") if isinstance(runtime.get("units"), Mapping) else {}
        backends = (
            runtime.get("backends") if isinstance(runtime.get("backends"), Mapping) else {}
        )
        seen: dict[str, str] = {}
        invalid: set[str] = set()
        first_error: str | None = None

        def reject(backend_id: str, message: str) -> None:
            nonlocal first_error
            invalid.add(backend_id)
            if first_error is None:
                first_error = message

        for backend_id, adapter in self.adapters.items():
            binding = getattr(adapter, "runtime_binding", None)
            if not callable(binding):
                continue
            info = binding()
            enabled = bool(self.settings.backends.get(backend_id, {}).get("enabled", True))
            configured = dict(backends.get(backend_id) or {})
            unit = configured.get("unit") or units.get(backend_id)
            if not enabled:
                continue
            if not unit:
                reject(backend_id, f"backend {backend_id} has no dedicated unit")
                continue
            if unit in seen:
                reject(
                    backend_id,
                    f"backends {seen[unit]} and {backend_id} share unit {unit}",
                )
                reject(seen[unit], f"backends {seen[unit]} and {backend_id} share unit {unit}")
            else:
                seen[unit] = backend_id
            for field, adapter_field in (
                ("unit", "unit"),
                ("device_uuid", "device_uuid"),
                ("endpoint", "base_url"),
            ):
                expected = configured.get(field)
                actual = info.get(adapter_field)
                if field == "unit" and not expected:
                    expected = unit
                if not expected:
                    reject(backend_id, f"backend {backend_id} has no {field} binding")
                    continue
                if field == "unit":
                    # The dedicated unit is the ownership target; it must be
                    # declared by the adapter and match exactly.  A missing
                    # declaration is not a wildcard.
                    if actual is None or str(actual) != str(expected):
                        reject(
                            backend_id,
                            f"backend {backend_id} unit does not match its adapter",
                        )
                    continue
                if actual is not None and str(actual) != str(expected):
                    reject(
                        backend_id,
                        f"backend {backend_id} {field} does not match its adapter",
                    )
        self.invalid_backends = frozenset(invalid)
        if first_error is not None:
            raise ConfigError(first_error)

    def mark_runtime_degraded(self, code: str) -> None:
        self.runtime_degraded = True
        self.runtime_error = code

    async def aclose(self) -> None:
        await self.dispatcher.close()
        self.close()

    def close(self) -> None:
        self._started = False
        self.release_store()

    @property
    def started(self) -> bool:
        return self._started

    # -- secrets --------------------------------------------------------
    def _load_or_create_secret(self) -> bytes:
        path = self.settings.data_dir / SECRET_FILE
        try:
            descriptor = os.open(
                path,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_CLOEXEC", 0),
                0o600,
            )
        except FileExistsError:
            os.chmod(path, 0o600)
            return bytes.fromhex(path.read_text(encoding="utf-8").strip())
        secret = secrets.token_bytes(32)
        try:
            os.fchmod(descriptor, 0o600)
            os.write(descriptor, secret.hex().encode("ascii"))
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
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

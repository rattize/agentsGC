"""Durable job queue, claims, cancellation and recovery.

All state changes are conditional ``UPDATE`` statements executed inside a short
``BEGIN IMMEDIATE`` transaction.  Inference, file I/O and network calls never
run inside a transaction; the dispatcher owns those.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import threading
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from studio.api.errors import ApiError
from studio.contracts.runtime import Plan, Progress, RuntimeFault
from studio.core import resources
from studio.core.clock import Clock, format_timestamp, parse_timestamp
from studio.core.config import Principal, Settings
from studio.core.db import Database
from studio.core.ratelimit import RateLimiter
from studio.core.registry import ModelDefinition, ModelRegistry
from studio.storage.objects import ObjectStore

TRANSITIONS_PATH = resources.contract_path("interfaces", "job-transitions.json")

NON_TERMINAL = (
    "QUEUED",
    "PREPARING",
    "LOADING",
    "RUNNING",
    "POST_PROCESSING",
    "CANCELLING",
)
TERMINAL = ("SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED")
RUNNING_STATES = ("PREPARING", "LOADING", "RUNNING", "POST_PROCESSING")
PRIORITY_RANK = {"interactive": 0, "normal": 1}
PROGRESS_INTERVAL = 1.0
_UNSET = object()


def load_transitions() -> dict[str, list[str]]:
    return json.loads(TRANSITIONS_PATH.read_text(encoding="utf-8"))


TRANSITIONS: dict[str, list[str]] = load_transitions()


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def json_sha256(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def apply_defaults(value: Any, schema: Mapping[str, Any] | None) -> Any:
    """Return a copy of ``value`` with JSON Schema defaults filled in."""
    if not isinstance(schema, Mapping):
        return value
    if isinstance(value, dict):
        properties = schema.get("properties") or {}
        result = dict(value)
        for name, subschema in properties.items():
            if name not in result and isinstance(subschema, Mapping) and "default" in subschema:
                result[name] = json.loads(json.dumps(subschema["default"]))
            if name in result:
                result[name] = apply_defaults(result[name], subschema)
        return result
    if isinstance(value, list):
        items = schema.get("items")
        if isinstance(items, Mapping):
            return [apply_defaults(item, items) for item in value]
    return value


def check_defined_keys(value: Any, schema: Mapping[str, Any] | None, path: str = "") -> None:
    if not isinstance(schema, Mapping):
        return
    if isinstance(value, dict):
        properties = schema.get("properties")
        if isinstance(properties, Mapping) and properties:
            unknown = sorted(set(value) - set(properties))
            if unknown:
                raise ApiError(
                    422,
                    "INVALID_INPUT",
                    "The request is not valid",
                    details={
                        "errors": [
                            {
                                "path": f"{path}/{name}".lstrip("/"),
                                "reason": "undefined parameter",
                            }
                            for name in unknown[:8]
                        ]
                    },
                )
            for name, child in value.items():
                check_defined_keys(child, properties.get(name), f"{path}/{name}")
    elif isinstance(value, list):
        items = schema.get("items")
        if isinstance(items, Mapping):
            for index, child in enumerate(value):
                check_defined_keys(child, items, f"{path}/{index}")


def check_finite(value: Any, path: str = "") -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise ApiError(
            422,
            "INVALID_INPUT",
            "The request is not valid",
            details={"errors": [{"path": path.lstrip("/"), "reason": "non-finite number"}]},
        )
    if isinstance(value, dict):
        for name, child in value.items():
            check_finite(child, f"{path}/{name}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            check_finite(child, f"{path}/{index}")


def normalise_parameters(model: ModelDefinition, parameters: object) -> dict[str, Any]:
    if not isinstance(parameters, dict):
        raise ApiError(422, "INVALID_INPUT", "parameters must be an object")
    check_finite(parameters, "parameters")
    document = apply_defaults(parameters, model.input_schema)
    check_defined_keys(document, model.input_schema, "parameters")
    try:
        Draft202012Validator(dict(model.input_schema)).validate(document)
    except Exception as exc:  # jsonschema.ValidationError
        path = "parameters/" + "/".join(str(part) for part in getattr(exc, "absolute_path", ()))
        raise ApiError(
            422,
            "INVALID_INPUT",
            "The request is not valid",
            details={"errors": [{"path": path, "reason": str(getattr(exc, "message", "invalid"))}]},
        ) from None
    return dict(document)


@dataclass(frozen=True)
class Claim:
    job_id: str
    fence: str
    slot_id: str
    lane: str
    claimed_monotonic: float
    timeout_seconds: int
    deadline_monotonic: float

    def remaining(self, monotonic: float) -> float:
        return self.deadline_monotonic - monotonic

    def expired(self, monotonic: float) -> bool:
        return monotonic >= self.deadline_monotonic


class _NoSlot(Exception):
    """Internal: the conditional claim lost the race."""


class _RetryCancelOrder(Exception):
    """Internal: the job's fence changed before its ordering lock was taken."""


class JobRepository:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        registry: ModelRegistry,
        limiter: RateLimiter,
        clock: Clock,
        *,
        cursor_secret: Callable[[], bytes],
        objects: ObjectStore | None = None,
        submission_check: Callable[[ModelDefinition], str | None] | None = None,
    ) -> None:
        self._db = db
        self._settings = settings
        self._registry = registry
        self._limiter = limiter
        self._clock = clock
        self._cursor_secret = cursor_secret
        self._objects = objects
        self._submission_check = submission_check
        #: One 1 Hz marker per active ``(job_id, fence)``.  The stage is not part
        #: of the key: changing the stage is still ordinary progress, so it must
        #: not bypass the limit.  Genuine state transitions are never throttled.
        self._progress_marks: dict[tuple[str, str], float] = {}
        #: Marker expiry, the throttle decision, the progress write and terminal
        #: cleanup are one critical section.  Otherwise a concurrent job's
        #: expiry can select a marker for removal, the owning fence can write a
        #: fresh one, and the expiry then deletes the new marker (U05).  An
        #: ``RLock`` because a terminal transition clears markers from inside
        #: the same thread.
        self._progress_lock = threading.RLock()

    # -- submission -----------------------------------------------------
    def submit(
        self, principal: Principal, payload: Mapping[str, Any], idempotency_key: str
    ) -> dict[str, Any]:
        settings = self._settings
        project_id = str(payload.get("project_id", ""))
        if project_id not in principal.projects or settings.project(project_id) is None:
            raise ApiError(404, "NOT_FOUND", "The requested resource was not found")
        if not settings.may_generate(principal, project_id):
            raise ApiError(403, "FORBIDDEN", "The requested operation is not permitted")

        # Authorization and replay detection happen before model availability so
        # a known key still returns the original job after its model was
        # disabled or removed (docs/API_SPEC.md).
        with self._db.connect() as connection:
            replay = self._idempotency_row(connection, principal.id, idempotency_key)
            if replay is not None:
                return self._replay_stored(connection, replay, principal, payload)

        model_ref = payload.get("model") or {}
        model = self._registry.get(str(model_ref.get("id", "")), str(model_ref.get("version", "")))
        if model is None:
            raise ApiError(404, "NOT_FOUND", "The requested resource was not found")
        if not model.reusable():
            raise ApiError(503, "MODEL_UNAVAILABLE", "The requested model is unavailable")
        backend = settings.backends.get(model.backend_id)
        if backend is None or backend.get("enabled", True) is False:
            raise ApiError(503, "MODEL_UNAVAILABLE", "The requested model is unavailable")
        if self._submission_check is not None:
            blocker = self._submission_check(model)
            if blocker is not None:
                raise ApiError(503, blocker, "The requested model is unavailable")

        snapshot = self._execution_snapshot(model)
        snapshot_fingerprint = json_sha256(snapshot)

        request, request_sha = self._canonical_request(principal, payload, model)
        parameters = dict(request["parameters"])
        priority = str(request["priority"])
        input_ids = list(request["input_asset_ids"])


        now = self._clock.now()
        created = format_timestamp(now)
        deadline = None
        if model.lane == "gpu":
            deadline = format_timestamp(now + timedelta(seconds=settings.limits.gpu_wait_seconds))

        with self._db.transaction() as connection:
            replay = self._idempotency_row(connection, principal.id, idempotency_key)
            if replay is not None:
                return self._replay(connection, replay, request_sha)
            # Concurrent submissions can both miss the initial replay check.
            # Charge admission only after the writer-serialized replay check.
            retry_after = self._limiter.check(
                "generate", principal.id, settings.limits.generate_per_minute
            )
            if retry_after is not None:
                raise ApiError(
                    429,
                    "RATE_LIMITED",
                    "Too many requests",
                    headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
                )
            self._validate_inputs(connection, project_id, input_ids)
            self._check_queue_limits(connection, principal.id)
            accept_seq = int(
                connection.execute("SELECT COALESCE(MAX(accept_seq), 0) FROM jobs").fetchone()[0]
            ) + 1
            job_id = str(uuid.uuid4())
            connection.execute(
                "INSERT INTO jobs("
                " id, project_id, principal_id, accept_seq, model_id, model_version,"
                " model_digest, model_json, execution_snapshot_json, snapshot_fingerprint,"
                " backend_id, modality, mock, lane, state,"
                " priority, priority_rank, revision, wait_reason, progress_json,"
                " error_json, parameters_json, request_json, input_count, fence,"
                " timeout_seconds, wait_deadline_at, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'QUEUED', ?, ?, 0,"
                " NULL, ?, NULL, ?, ?, ?, NULL, ?, ?, ?, ?)",
                (
                    job_id,
                    project_id,
                    principal.id,
                    accept_seq,
                    model.id,
                    model.version,
                    model.digest(),
                    canonical_json(model.to_public()),
                    canonical_json(snapshot),
                    snapshot_fingerprint,
                    model.backend_id,
                    model.modality,
                    1 if model.mock else 0,
                    model.lane,
                    priority,
                    PRIORITY_RANK[priority],
                    canonical_json({"stage": "queued", "percent": None}),
                    canonical_json(parameters),
                    canonical_json(request),
                    len(input_ids),
                    model.timeout_seconds,
                    deadline,
                    created,
                    created,
                ),
            )
            for ordinal, asset_id in enumerate(input_ids):
                connection.execute(
                    "INSERT INTO job_inputs(job_id, asset_id, ordinal) VALUES (?, ?, ?)",
                    (job_id, asset_id, ordinal),
                )
            connection.execute(
                "INSERT INTO idempotency("
                " principal_id, operation, key, request_sha256, job_id, asset_id, created_at"
                ") VALUES (?, 'submit', ?, ?, ?, NULL, ?)",
                (principal.id, idempotency_key, request_sha, job_id, created),
            )
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return self._document(connection, row)

    def _canonical_request(
        self, principal: Principal, payload: Mapping[str, Any], model: ModelDefinition
    ) -> tuple[dict[str, Any], str]:
        parameters = normalise_parameters(model, payload.get("parameters", {}))
        requested_priority = str(payload.get("priority", "normal"))
        priority = requested_priority if requested_priority in PRIORITY_RANK else "normal"
        if priority == "interactive" and principal.role != "operator":
            priority = "normal"
        input_ids = [str(value) for value in payload.get("input_asset_ids") or ()]
        if len(input_ids) > 8:
            raise ApiError(422, "INVALID_INPUT", "Too many input assets")
        request = {
            "project_id": str(payload.get("project_id", "")),
            "model": {"id": model.id, "version": model.version},
            "parameters": parameters,
            "input_asset_ids": input_ids,
            "priority": priority,
        }
        return request, json_sha256(request)

    # -- immutable execution snapshot -----------------------------------
    def _runtime_identity(self) -> dict[str, Any]:
        runtime = self._settings.runtime
        return {
            "mode": runtime.get("mode"),
            "simulated": runtime.get("simulated"),
            "device_uuid": runtime.get("device_uuid"),
        }

    def _execution_snapshot(self, model: ModelDefinition) -> dict[str, Any]:
        """Everything that affects execution, stored as digests only.

        Backend settings may contain credentials, so only their digest is
        persisted.  An unrelated backend or model change leaves this document
        untouched.  The runtime binding (unit/device/endpoint) is included so a
        profile switch cannot silently reuse a queued job on another worker.
        """
        runtime = self._settings.runtime
        units = runtime.get("units") if isinstance(runtime.get("units"), Mapping) else {}
        backends = (
            runtime.get("backends") if isinstance(runtime.get("backends"), Mapping) else {}
        )
        binding = dict(backends.get(model.backend_id) or {})
        if model.backend_id in units:
            binding.setdefault("unit", units[model.backend_id])
        return {
            "model_digest": model.digest(),
            "backend_id": model.backend_id,
            "backend_digest": json_sha256(
                self._settings.backends.get(model.backend_id, {})
            ),
            "runtime_identity": self._runtime_identity(),
            "runtime_binding_digest": json_sha256(binding),
        }

    def _snapshot_error(self, row) -> str | None:
        """Return a public error code when the queued snapshot cannot run."""
        model = self._registry.get(str(row["model_id"]), str(row["model_version"]))
        if model is None or not model.reusable():
            return "MODEL_UNAVAILABLE"
        backend = self._settings.backends.get(str(row["backend_id"]))
        if backend is None or backend.get("enabled", True) is False:
            return "MODEL_UNAVAILABLE"
        # A legacy row accepted before the snapshot migration still carries the
        # model digest frozen at acceptance.  Compare it before trusting a NULL
        # fingerprint: a definition that changed since acceptance must fail
        # closed instead of adopting the new configuration.
        if str(row["model_digest"]) != model.digest():
            return "MODEL_UNAVAILABLE"
        stored = row["snapshot_fingerprint"]
        if stored is None:
            # Only a matching digest may adopt the current execution snapshot
            # at claim time (see _backfill_snapshot).  The plan still uses the
            # stored model_json, never the current definition.
            return None
        if stored != json_sha256(self._execution_snapshot(model)):
            return "MODEL_UNAVAILABLE"
        return None

    def _backfill_snapshot(self, row) -> bool:
        """Persist a fingerprint for a legacy (pre-migration) queued row.

        Returns ``False`` when the model definition no longer matches the
        digest stored with the row, so the caller can fail closed instead of
        running against an unprovable configuration.  The update itself is
        conditional on the same digest so a concurrent definition change
        cannot be adopted between the check and the write.
        """
        if row["snapshot_fingerprint"] is not None:
            return True
        model = self._registry.get(str(row["model_id"]), str(row["model_version"]))
        if model is None or str(row["model_digest"]) != model.digest():
            return False
        snapshot = self._execution_snapshot(model)
        with self._db.transaction() as connection:
            updated = connection.execute(
                "UPDATE jobs SET execution_snapshot_json = ?, snapshot_fingerprint = ?"
                " WHERE id = ? AND snapshot_fingerprint IS NULL AND model_digest = ?",
                (
                    canonical_json(snapshot),
                    json_sha256(snapshot),
                    row["id"],
                    model.digest(),
                ),
            )
        return updated.rowcount == 1

    def _idempotency_row(self, connection, principal_id: str, key: str):
        return connection.execute(
            "SELECT request_sha256, job_id, asset_id FROM idempotency"
            " WHERE principal_id = ? AND operation = 'submit' AND key = ?",
            (principal_id, key),
        ).fetchone()

    def _replay_stored(
        self,
        connection,
        row,
        principal: Principal,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Replay a known key using the job's stored model snapshot.

        The current registry may no longer contain the model, but the accepted
        job still carries its frozen definition, so the request can be
        re-normalised and compared exactly.
        """
        if row["job_id"] is None:
            raise ApiError(
                409, "IDEMPOTENCY_CONFLICT", "The idempotency key was reused for another request"
            )
        job = connection.execute(
            "SELECT * FROM jobs WHERE id = ?", (row["job_id"],)
        ).fetchone()
        if job is None:  # pragma: no cover - jobs are never deleted
            raise ApiError(404, "NOT_FOUND", "The requested resource was not found")
        stored = ModelDefinition(document=json.loads(job["model_json"]))
        _, request_sha = self._canonical_request(principal, payload, stored)
        return self._replay(connection, row, request_sha)

    def _replay(self, connection, row, request_sha: str) -> dict[str, Any]:
        if row["request_sha256"] != request_sha or row["job_id"] is None:
            raise ApiError(
                409, "IDEMPOTENCY_CONFLICT", "The idempotency key was reused for another request"
            )
        job = connection.execute("SELECT * FROM jobs WHERE id = ?", (row["job_id"],)).fetchone()
        if job is None:  # pragma: no cover - jobs are never deleted
            raise ApiError(404, "NOT_FOUND", "The requested resource was not found")
        return self._document(connection, job)

    def _validate_inputs(self, connection, project_id: str, input_ids: Sequence[str]) -> None:
        for asset_id in input_ids:
            row = connection.execute(
                "SELECT project_id, tombstone_at FROM assets WHERE id = ?", (asset_id,)
            ).fetchone()
            if (
                row is None
                or row["project_id"] != project_id
                or row["tombstone_at"] is not None
            ):
                raise ApiError(404, "NOT_FOUND", "The requested resource was not found")

    def _check_queue_limits(self, connection, principal_id: str) -> None:
        placeholders = ",".join("?" for _ in NON_TERMINAL)
        total = int(
            connection.execute(
                f"SELECT COUNT(*) FROM jobs WHERE state IN ({placeholders})", NON_TERMINAL
            ).fetchone()[0]
        )
        mine = int(
            connection.execute(
                f"SELECT COUNT(*) FROM jobs WHERE principal_id = ? AND state IN ({placeholders})",
                (principal_id, *NON_TERMINAL),
            ).fetchone()[0]
        )
        if (
            total >= self._settings.limits.queue_total
            or mine >= self._settings.limits.queue_per_principal
        ):
            raise ApiError(
                429,
                "QUEUE_FULL",
                "The job queue is full",
                headers={"Retry-After": "30"},
            )

    # -- documents ------------------------------------------------------
    def _document(self, connection, row) -> dict[str, Any]:
        input_ids = [
            item["asset_id"]
            for item in connection.execute(
                "SELECT asset_id FROM job_inputs WHERE job_id = ? ORDER BY ordinal",
                (row["id"],),
            )
        ]
        artifact_ids: list[str] = []
        if row["state"] == "SUCCEEDED":
            # Assets become visible in the same transaction as the SUCCEEDED
            # state.  Reading them for any other state would expose a
            # half-published job when the row and the asset query race.
            artifact_ids = [
                item["id"]
                for item in connection.execute(
                    "SELECT id FROM assets WHERE job_id = ? AND role <> 'preview'"
                    " ORDER BY ordinal",
                    (row["id"],),
                )
            ]
        return {
            "id": row["id"],
            "project_id": row["project_id"],
            "principal_id": row["principal_id"],
            "model": {"id": row["model_id"], "version": row["model_version"]},
            "modality": row["modality"],
            "revision": int(row["revision"]),
            "state": row["state"],
            "mock": bool(row["mock"]),
            "priority": row["priority"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "parameters": json.loads(row["parameters_json"]),
            "input_asset_ids": input_ids,
            "artifact_ids": artifact_ids,
            "wait_reason": row["wait_reason"],
            "progress": json.loads(row["progress_json"]),
            "error": json.loads(row["error_json"]) if row["error_json"] else None,
        }

    def public(self, job_id: str) -> dict[str, Any] | None:
        with self._db.connect() as connection:
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                return None
            return self._document(connection, row)

    def state_of(self, job_id: str) -> str | None:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT state FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            return None if row is None else str(row["state"])

    def row(self, job_id: str):
        with self._db.connect() as connection:
            return connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()

    def _visible(self, connection, principal: Principal, job_id: str):
        row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None or not self._settings.may_read(principal, row["project_id"]):
            raise ApiError(404, "NOT_FOUND", "The requested resource was not found")
        return row

    # -- reads ----------------------------------------------------------
    def get(self, principal: Principal, job_id: str) -> dict[str, Any]:
        with self._db.connect() as connection:
            row = self._visible(connection, principal, job_id)
            return self._document(connection, row)

    def list(
        self,
        principal: Principal,
        project_id: str,
        state: str | None,
        limit: int,
        cursor: str | None,
    ) -> dict[str, Any]:
        if project_id not in principal.projects or self._settings.project(project_id) is None:
            raise ApiError(404, "NOT_FOUND", "The requested resource was not found")
        scope = {"kind": "jobs", "project": project_id, "state": state}
        after: int | None = None
        if cursor is not None:
            from studio.core import cursor as cursors

            try:
                payload = cursors.decode(self._cursor_secret(), cursor, scope=scope)
            except cursors.InvalidCursor:
                raise ApiError(422, "INVALID_INPUT", "The cursor is not valid") from None
            raw = payload.get("after")
            if not isinstance(raw, int) or isinstance(raw, bool):
                raise ApiError(422, "INVALID_INPUT", "The cursor is not valid")
            after = raw
        query = "SELECT * FROM jobs WHERE project_id = ?"
        parameters: list[Any] = [project_id]
        if state is not None:
            query += " AND state = ?"
            parameters.append(state)
        if after is not None:
            query += " AND accept_seq < ?"
            parameters.append(after)
        query += " ORDER BY accept_seq DESC LIMIT ?"
        parameters.append(limit + 1)
        with self._db.connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
            page = rows[:limit]
            items = [self._document(connection, row) for row in page]
        next_cursor = None
        if len(rows) > limit and page:
            from studio.core import cursor as cursors

            next_cursor = cursors.encode(
                self._cursor_secret(), {**scope, "after": int(page[-1]["accept_seq"])}
            )
        return {"items": items, "next_cursor": next_cursor}

    # -- transitions ----------------------------------------------------
    def _assert_transition(self, expected_states: Iterable[str], new_state: str) -> None:
        for state in expected_states:
            if new_state not in TRANSITIONS.get(state, ()):
                raise ValueError(f"invalid job transition {state} -> {new_state}")

    def _transition(
        self,
        connection,
        job_id: str,
        expected_states: Sequence[str],
        new_state: str,
        *,
        fence: str | None = None,
        error: object = _UNSET,
        progress: object = _UNSET,
        wait_reason: object = _UNSET,
        clear_fence: bool = False,
    ) -> bool:
        self._assert_transition(expected_states, new_state)
        assignments = ["state = ?", "revision = revision + 1", "updated_at = ?"]
        values: list[Any] = [new_state, format_timestamp(self._clock.now())]
        if error is not _UNSET:
            assignments.append("error_json = ?")
            values.append(None if error is None else canonical_json(error))
        if progress is not _UNSET:
            assignments.append("progress_json = ?")
            values.append(canonical_json(progress))
        if wait_reason is not _UNSET:
            assignments.append("wait_reason = ?")
            values.append(wait_reason)
        if clear_fence:
            assignments.append("fence = NULL")
        placeholders = ",".join("?" for _ in expected_states)
        query = (
            f"UPDATE jobs SET {', '.join(assignments)}"
            f" WHERE id = ? AND state IN ({placeholders})"
        )
        values.extend([job_id, *expected_states])
        if fence is not None:
            query += " AND fence = ?"
            values.append(fence)
        result = connection.execute(query, values)
        if result.rowcount == 1 and (new_state in TERMINAL or clear_fence):
            # A terminal state or a cleared fence ends this fence's progress
            # history: no marker may survive it (T06).
            self.clear_progress_marks(job_id)
        return result.rowcount == 1

    def clear_progress_marks(self, job_id: str) -> int:
        """Drop every 1 Hz progress marker of ``job_id``; returns the count.

        Public because the successful-publication path lives in
        ``AssetRepository``: the Core calls this after the success CAS so a
        finished fence never leaves a marker behind.  Serialised with the
        progress write/expiry critical section (U05).
        """

        with self._progress_lock:
            removed = [key for key in self._progress_marks if key[0] == job_id]
            for key in removed:
                self._progress_marks.pop(key, None)
            return len(removed)

    def _expire_progress_marks(self, monotonic: float) -> None:
        """Drop markers that can no longer suppress anything.

        A marker older than ``PROGRESS_INTERVAL`` never limits a write again, so
        keeping it would only grow the map for a long-running Core.  Selection
        and removal happen under the progress lock: no other fence can write a
        fresh marker between them.
        """

        with self._progress_lock:
            stale = [
                key
                for key, at in self._progress_marks.items()
                if monotonic - at >= PROGRESS_INTERVAL
            ]
            for key in stale:
                self._progress_marks.pop(key, None)

    def _release_slot(self, connection, job_id: str) -> None:
        connection.execute(
            "UPDATE slots SET job_id = NULL, fence = NULL WHERE job_id = ?", (job_id,)
        )

    def release_slot(self, job_id: str) -> None:
        """Release a slot after cleanup was verified outside the terminal CAS."""
        with self._db.transaction() as connection:
            self._release_slot(connection, job_id)

    # -- cancellation ---------------------------------------------------
    def begin_cancelling(self, job_id: str, fence: str) -> bool:
        """Persist cancel intent for a running fence (idempotent).

        Returns ``True`` only when this call performed the transition, so the
        caller can distinguish "cancellation already persisted" (for example a
        user cancel that beat the deadline) from a timeout that won.
        """
        with self._db.transaction() as connection:
            row = connection.execute(
                "SELECT state FROM jobs WHERE id = ? AND fence = ?", (job_id, fence)
            ).fetchone()
            if row is None:
                return False
            state = str(row["state"])
            if state == "CANCELLING" or state not in RUNNING_STATES:
                return False
            return self._transition(
                connection, job_id, (state,), "CANCELLING", fence=fence
            )

    def begin_timeout(self, job_id: str, fence: str) -> bool:
        """Persist timeout cancel intent unless a user cancel already won."""
        return self.begin_cancelling(job_id, fence)

    def request_cancel(self, principal: Principal, job_id: str) -> dict[str, Any]:
        objects = self._objects
        while True:
            # Resolve the target fence on a read connection before waiting for
            # the SQLite writer.  A running job's own fence ordering lock is
            # then held across the busy wait, COMMIT and stop publication,
            # while a QUEUED/terminal cancel takes no fence lock at all and
            # therefore cannot stall unrelated native grants.
            with self._db.connect() as connection:
                row = self._visible(connection, principal, job_id)
                project_id = row["project_id"]
                allowed = row["principal_id"] == principal.id or (
                    principal.role == "operator" and project_id in principal.projects
                )
                if not allowed:
                    raise ApiError(403, "FORBIDDEN", "The requested operation is not permitted")
                pre_state = str(row["state"])
                pre_fence = str(row["fence"]) if row["fence"] else None
            needs_order = (
                objects is not None
                and pre_fence is not None
                and pre_state in (*RUNNING_STATES, "CANCELLING")
            )
            with contextlib.ExitStack() as stack:
                if needs_order:
                    assert objects is not None and pre_fence is not None
                    stack.enter_context(
                        objects.native_fence_cancel_order(pre_fence)
                    )
                try:
                    with self._db.transaction() as connection:
                        row = self._visible(connection, principal, job_id)
                        project_id = row["project_id"]
                        allowed = row["principal_id"] == principal.id or (
                            principal.role == "operator" and project_id in principal.projects
                        )
                        if not allowed:
                            raise ApiError(
                                403, "FORBIDDEN", "The requested operation is not permitted"
                            )
                        state = str(row["state"])
                        fence = str(row["fence"]) if row["fence"] else None
                        needs_current_order = (
                            objects is not None
                            and fence is not None
                            and state in (*RUNNING_STATES, "CANCELLING")
                        )
                        if needs_current_order and (
                            not needs_order or fence != pre_fence
                        ):
                            raise _RetryCancelOrder()
                        if state == "QUEUED":
                            self._transition(connection, job_id, ("QUEUED",), "CANCELLED")
                        elif state in RUNNING_STATES:
                            self._transition(connection, job_id, (state,), "CANCELLING")
                        current = connection.execute(
                            "SELECT * FROM jobs WHERE id = ?", (job_id,)
                        ).fetchone()
                        document = self._document(connection, current)
                    if needs_current_order and objects is not None and fence is not None:
                        # The durable cancellation wins the ordering boundary
                        # before this request returns, even if Dispatcher
                        # cancellation propagation is delayed.
                        objects.request_native_stop(fence)
                    return document
                except _RetryCancelOrder:
                    continue

    # -- dispatcher support ---------------------------------------------
    def free_slots(self, lane: str) -> list[str]:
        with self._db.connect() as connection:
            return [
                str(row["slot_id"])
                for row in connection.execute(
                    "SELECT slot_id FROM slots WHERE lane = ? AND job_id IS NULL"
                    " ORDER BY slot_id",
                    (lane,),
                )
            ]

    def claim(self, lane: str, slot_id: str, *, update_policy: bool = True) -> Claim | None:
        now = format_timestamp(self._clock.now())
        try:
            with self._db.transaction() as connection:
                candidates = connection.execute(
                    "SELECT id, priority, accept_seq, timeout_seconds FROM jobs"
                    " WHERE lane = ? AND state = 'QUEUED'"
                    " ORDER BY priority_rank, accept_seq",
                    (lane,),
                ).fetchall()
                if not candidates:
                    return None
                policy = connection.execute(
                    "SELECT interactive_streak FROM lane_policy WHERE lane = ?", (lane,)
                ).fetchone()
                streak = int(policy["interactive_streak"]) if policy else 0
                selected = candidates[0]
                if streak >= 3:
                    normal = next(
                        (item for item in candidates if item["priority"] == "normal"), None
                    )
                    if normal is not None:
                        selected = normal
                        streak = 0
                    else:
                        streak += 1
                elif selected["priority"] == "interactive":
                    streak += 1
                else:
                    streak = 0
                fence = str(uuid.uuid4())
                slot = connection.execute(
                    "UPDATE slots SET job_id = ?, fence = ? WHERE slot_id = ? AND job_id IS NULL",
                    (selected["id"], fence, slot_id),
                )
                if slot.rowcount != 1:
                    raise _NoSlot()
                updated = connection.execute(
                    "UPDATE jobs SET state = 'PREPARING', fence = ?, revision = revision + 1,"
                    " wait_reason = NULL, updated_at = ?"
                    " WHERE id = ? AND state = 'QUEUED'",
                    (fence, now, selected["id"]),
                )
                if updated.rowcount != 1:
                    raise _NoSlot()
                # A new fence starts with no progress history: a marker from a
                # previous attempt must never throttle this one (T06).
                self.clear_progress_marks(str(selected["id"]))
                if update_policy:
                    connection.execute(
                        "UPDATE lane_policy SET interactive_streak = ? WHERE lane = ?",
                        (streak, lane),
                    )
                claimed = self._clock.monotonic()
                timeout_seconds = int(selected["timeout_seconds"])
                return Claim(
                    job_id=str(selected["id"]),
                    fence=fence,
                    slot_id=slot_id,
                    lane=lane,
                    claimed_monotonic=claimed,
                    timeout_seconds=timeout_seconds,
                    deadline_monotonic=claimed + timeout_seconds,
                )
        except _NoSlot:
            return None

    def note_claim(self, job_id: str, lane: str) -> None:
        """Record an admitted claim in the fairness policy."""
        with self._db.transaction() as connection:
            row = connection.execute(
                "SELECT priority FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                return
            if row["priority"] == "interactive":
                connection.execute(
                    "UPDATE lane_policy SET interactive_streak = interactive_streak + 1"
                    " WHERE lane = ?",
                    (lane,),
                )
            else:
                connection.execute(
                    "UPDATE lane_policy SET interactive_streak = 0 WHERE lane = ?", (lane,)
                )

    def build_plan(self, claim: Claim) -> Plan:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM jobs WHERE id = ?", (claim.job_id,)
            ).fetchone()
            if row is None:  # pragma: no cover - claimed rows exist
                raise ApiError(404, "NOT_FOUND", "The requested resource was not found")
            code = self._snapshot_error(row)
            if code is not None:
                raise RuntimeFault(code, "The requested model is unavailable")
            if not self._backfill_snapshot(row):
                # The model definition changed between the snapshot check and
                # the legacy backfill; fail closed rather than adopt it.
                raise RuntimeFault("MODEL_UNAVAILABLE", "The requested model is unavailable")
            inputs: dict[str, Path] = {}
            originals: dict[str, Path] = {}
            for item in connection.execute(
                "SELECT ji.asset_id, a.storage_key FROM job_inputs ji"
                " JOIN assets a ON a.id = ji.asset_id"
                " WHERE ji.job_id = ? ORDER BY ji.ordinal",
                (claim.job_id,),
            ):
                if self._objects is not None:
                    originals[str(item["asset_id"])] = self._objects.object_path(
                        item["storage_key"]
                    )
            inputs = originals
        # Resources, schema and timeout come from the frozen model snapshot;
        # current backend settings only contribute the routing/reuse key after
        # the fingerprint check above.
        model_document = json.loads(row["model_json"])
        resources = model_document.get("resources") or {}
        peak = resources.get("peak_vram_mib")
        load_settings = json_sha256(self._settings.backends.get(row["backend_id"], {}))
        reuse_payload = {
            "backend_id": row["backend_id"],
            "profile": str(self._settings.runtime.get("mode", "")),
            "model_id": row["model_id"],
            "model_version": row["model_version"],
            "lane": row["lane"],
            "peak_vram_mib": peak,
            "load_settings": load_settings,
        }
        remaining = max(
            1, math.ceil(claim.deadline_monotonic - self._clock.monotonic())
        )
        staging = (
            self._objects.new_staging(claim.fence)
            if self._objects is not None
            else Path("/nonexistent")
        )
        if self._objects is not None and originals:
            # The managed worker gets private read-only copies; the stored
            # objects themselves are never exposed or writable.  This runs
            # after the staging directory exists so the copies live beside
            # (not instead of) the artifact staging tree.
            inputs = self._objects.private_inputs(claim.fence, originals)
        return Plan(
            job_id=claim.job_id,
            fence=claim.fence,
            backend_id=row["backend_id"],
            model_id=row["model_id"],
            model_version=row["model_version"],
            reuse_key=json_sha256(reuse_payload),
            lane=row["lane"],
            peak_vram_mib=int(peak) if peak is not None else None,
            timeout_seconds=remaining,
            parameters=json.loads(row["parameters_json"]),
            inputs=inputs,
            staging=staging,
        )

    def requeue(self, job_id: str, fence: str, wait_reason: str) -> bool:
        with self._db.transaction() as connection:
            changed = self._transition(
                connection,
                job_id,
                ("PREPARING",),
                "QUEUED",
                fence=fence,
                wait_reason=wait_reason,
                clear_fence=True,
            )
            if changed:
                self._release_slot(connection, job_id)
        if changed and self._objects is not None:
            self._objects.clear_native_stop_intent(fence)
        return changed

    def mark_post_processing(self, job_id: str, fence: str) -> bool:
        with self._db.transaction() as connection:
            row = connection.execute(
                "SELECT state FROM jobs WHERE id = ? AND fence = ?", (job_id, fence)
            ).fetchone()
            if row is None:
                return False
            state = str(row["state"])
            if state in ("PREPARING", "LOADING"):
                if not self._transition(connection, job_id, (state,), "RUNNING", fence=fence):
                    return False
                state = "RUNNING"
            if state != "RUNNING":
                return False
            changed = self._transition(
                connection, job_id, ("RUNNING",), "POST_PROCESSING", fence=fence
            )
            if changed:
                # Normal adapter progress is over once Core owns post-processing.
                # Dropping the marker here means the success path (whose CAS is
                # in ``AssetRepository``) cannot leave one behind; the Core also
                # calls ``clear_progress_marks`` after a successful publication.
                self.clear_progress_marks(job_id)
            return changed

    def fail(
        self,
        job_id: str,
        fence: str | None,
        code: str,
        message: str,
        *,
        release_slot: bool = True,
        allow_cancelling: bool = False,
    ) -> bool:
        expected = NON_TERMINAL if allow_cancelling else tuple(
            state for state in NON_TERMINAL if state != "CANCELLING"
        )
        with self._db.transaction() as connection:
            changed = self._transition(
                connection,
                job_id,
                expected,
                "FAILED",
                fence=fence,
                error={"code": code, "message": message},
                clear_fence=True,
            )
            if changed and release_slot:
                self._release_slot(connection, job_id)
        if (
            changed
            and release_slot
            and self._objects is not None
            and fence is not None
        ):
            self._objects.clear_native_stop_intent(fence)
        return changed

    def fail_timeout(self, job_id: str, fence: str | None) -> bool:
        """Terminal TIMEOUT after a persisted timeout intent and verified stop."""
        with self._db.transaction() as connection:
            changed = self._transition(
                connection,
                job_id,
                ("CANCELLING",),
                "FAILED",
                fence=fence,
                error={"code": "TIMEOUT", "message": "The job timed out"},
                progress={"stage": "timed_out", "percent": None},
                clear_fence=True,
            )
            if changed:
                self._release_slot(connection, job_id)
        if changed and self._objects is not None and fence is not None:
            self._objects.clear_native_stop_intent(fence)
        return changed

    def finish_cancelled(self, job_id: str, fence: str | None) -> bool:
        with self._db.transaction() as connection:
            changed = self._transition(
                connection,
                job_id,
                ("CANCELLING",),
                "CANCELLED",
                fence=fence,
                clear_fence=True,
                error=None,
                progress={"stage": "cancelled", "percent": None},
            )
            if changed:
                self._release_slot(connection, job_id)
        if changed and self._objects is not None and fence is not None:
            self._objects.clear_native_stop_intent(fence)
        return changed

    def cancelling_jobs(self) -> list[dict[str, Any]]:
        with self._db.connect() as connection:
            return [
                {"id": row["id"], "fence": row["fence"]}
                for row in connection.execute(
                    "SELECT id, fence FROM jobs WHERE state = 'CANCELLING'"
                )
                if row["fence"]
            ]

    def expire_wait_deadlines(self, now) -> list[str]:
        with self._db.transaction() as connection:
            rows = connection.execute(
                "SELECT id, wait_deadline_at FROM jobs"
                " WHERE state = 'QUEUED' AND wait_deadline_at IS NOT NULL"
            ).fetchall()
            expired = [
                row["id"]
                for row in rows
                if parse_timestamp(row["wait_deadline_at"]) <= now
            ]
            for job_id in expired:
                self._transition(
                    connection,
                    job_id,
                    ("QUEUED",),
                    "FAILED",
                    error={"code": "RESOURCE_WAIT_EXPIRED", "message": "The GPU wait expired"},
                )
            return expired

    def record_progress(self, job_id: str, fence: str, progress: Progress) -> bool:
        # One critical section for expiry, the throttle decision, the write and
        # the terminal cleanup.  A concurrent job's marker expiry therefore
        # cannot delete a marker this fence wrote after that expiry selected it.
        #
        # The marker lock is taken *inside* the write transaction so the order
        # is always SQLite writer lock -> marker lock.  Terminal transitions and
        # claims clear markers from inside their own transaction; taking the
        # marker lock first here would invert that order and deadlock against a
        # concurrent claim.
        with self._db.transaction() as connection:
            with self._progress_lock:
                # Sample the monotonic clock only now: SQLite's writer lock and
                # the marker lock are held, immediately before the 1 Hz
                # decision.  A sample taken before a contended BEGIN IMMEDIATE
                # is stale by the time the row is written, so two ordinary
                # updates could persist within milliseconds after the wait.
                monotonic = self._clock.monotonic()
                return self._record_progress_locked(connection, monotonic, job_id, fence, progress)

    def _record_progress_locked(
        self,
        connection,
        monotonic: float,
        job_id: str,
        fence: str,
        progress: Progress,
    ) -> bool:
        self._expire_progress_marks(monotonic)
        row = connection.execute(
            "SELECT state, fence, progress_json FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        if row is None or row["fence"] != fence:
            # A stale fence (a requeued or re-claimed job) is always refused.
            return False
        state = str(row["state"])
        if state in TERMINAL or state == "CANCELLING":
            # Progress after cancel intent or a terminal state is ignored and
            # must not leave a marker behind.
            self.clear_progress_marks(job_id)
            return False
        current = json.loads(row["progress_json"])
        changed_state = False
        if progress.phase == "LOADING":
            if state == "PREPARING":
                if not self._transition(
                    connection, job_id, ("PREPARING",), "LOADING", fence=fence
                ):
                    return False
                state = "LOADING"
                changed_state = True
            elif state != "LOADING":
                # A warm run (or a stale emit) never rewinds to LOADING.
                return False
        elif progress.phase == "RUNNING" and state in ("PREPARING", "LOADING"):
            if not self._transition(connection, job_id, (state,), "RUNNING", fence=fence):
                return False
            state = "RUNNING"
            changed_state = True
        stage = str(progress.stage)
        percent = progress.percent
        if percent is not None:
            if not isinstance(percent, (int, float)) or isinstance(percent, bool):
                return False
            percent = float(percent)
            if not math.isfinite(percent):
                return False
            percent = max(0.0, min(100.0, percent))
        current_percent = current.get("percent")
        if stage == current.get("stage"):
            if percent is None and current_percent is None:
                return False
            if (
                percent is not None
                and current_percent is not None
                and percent <= float(current_percent)
            ):
                return False
        if not changed_state:
            # One normal write per fence per second, regardless of the stage:
            # a new stage name must not reset the limit (T06).  A genuine
            # state transition above is immediate and never rate-limited.
            mark = self._progress_marks.get((job_id, fence))
            if mark is not None and monotonic - mark < PROGRESS_INTERVAL:
                return False
        connection.execute(
            "UPDATE jobs SET progress_json = ?, revision = revision + 1, updated_at = ?"
            " WHERE id = ? AND fence = ?",
            (
                canonical_json({"stage": stage, "percent": percent}),
                format_timestamp(self._clock.now()),
                job_id,
                fence,
            ),
        )
        self._progress_marks[(job_id, fence)] = monotonic
        return True

    # -- recovery -------------------------------------------------------
    def recover_after_restart(self) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "interrupted": 0,
            "queued": 0,
            "slots_released": 0,
            "staging_removed": 0,
            "orphans": {},
        }
        if self._objects is not None:
            # Recover the workspace before the transaction makes its occupied
            # slots available. A restarted cleanup may itself be interrupted.
            summary["staging_removed"] = self._objects.cleanup_all_staging()
        with self._db.transaction() as connection:
            placeholders = ",".join("?" for _ in RUNNING_STATES + ("CANCELLING",))
            rows = connection.execute(
                f"SELECT id FROM jobs WHERE state IN ({placeholders})",
                (*RUNNING_STATES, "CANCELLING"),
            ).fetchall()
            for row in rows:
                if self._transition(
                    connection,
                    row["id"],
                    RUNNING_STATES + ("CANCELLING",),
                    "INTERRUPTED",
                    error={"code": "RESTARTED", "message": "Interrupted"},
                    clear_fence=True,
                ):
                    summary["interrupted"] += 1
            summary["queued"] = int(
                connection.execute("SELECT COUNT(*) FROM jobs WHERE state = 'QUEUED'").fetchone()[0]
            )
            released = connection.execute(
                "UPDATE slots SET job_id = NULL, fence = NULL WHERE job_id IS NOT NULL"
            )
            summary["slots_released"] = released.rowcount
            connection.execute("UPDATE jobs SET fence = NULL WHERE fence IS NOT NULL")
            connection.execute(
                "INSERT INTO audit_log(at, principal_id, kind, detail_json) VALUES (?, NULL, ?, ?)",
                (
                    format_timestamp(self._clock.now()),
                    "startup_recovery",
                    canonical_json(
                        {
                            "interrupted": summary["interrupted"],
                            "queued": summary["queued"],
                            "slots_released": summary["slots_released"],
                        }
                    ),
                ),
            )
        if self._objects is not None:
            with self._db.connect() as connection:
                rows = connection.execute(
                    "SELECT storage_key, tombstone_at FROM assets"
                ).fetchall()
            # A crash between the durable tombstone and the physical unlink must
            # not turn the file into a "known" orphan that is never reclaimed.
            known = [
                str(row["storage_key"])
                for row in rows
                if row["tombstone_at"] is None
            ]
            for row in rows:
                if row["tombstone_at"] is not None:
                    self._objects.reclaim(str(row["storage_key"]))
            summary["orphans"] = self._objects.recover_orphans(known)
            if summary["orphans"].get("quarantined"):
                self.audit(
                    "orphan_quarantine",
                    detail={"quarantined": int(summary["orphans"]["quarantined"])},
                )
        return summary

    # -- audit ----------------------------------------------------------
    def audit(
        self, kind: str, *, principal_id: str | None = None, detail: Mapping[str, Any] | None = None
    ) -> None:
        with self._db.transaction() as connection:
            connection.execute(
                "INSERT INTO audit_log(at, principal_id, kind, detail_json) VALUES (?, ?, ?, ?)",
                (
                    format_timestamp(self._clock.now()),
                    principal_id,
                    kind,
                    canonical_json(dict(detail or {})),
                ),
            )

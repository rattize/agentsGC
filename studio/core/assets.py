"""Asset import, inspection, tagging, tombstoning and generated publication."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import unicodedata
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from studio.api.errors import ApiError
from studio.contracts.runtime import Result
from studio.core import media
from studio.core.clock import Clock, format_timestamp
from studio.core.config import Principal, Settings
from studio.core.db import CommitExpired, Database
from studio.core.jobs import canonical_json
from studio.core.ratelimit import RateLimiter
from studio.storage.objects import CollectedArtifact, ObjectStore, StorageError

FILENAME_PATTERN = re.compile(r"^[^/\\\x00-\x1f\x7f]{1,120}$")
TAG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
SAFE_NAME = re.compile(r"[\x00-\x1f\x7f/\\\"]")

#: Roles allowed on a published artifact (contracts/schemas/types.json Asset).
ARTIFACT_ROLES = frozenset({"source", "derived", "preview"})
#: Preview kinds allowed on a ``role="preview"`` artifact (``Preview.kind``).
PREVIEW_KINDS = frozenset(
    {"image", "waveform", "spectrogram", "contact_sheet", "turntable", "mesh", "voxel"}
)


@dataclass(frozen=True)
class ContentInfo:
    path: Path
    media_type: str
    filename: str
    size: int
    fd: int | None = None
    key: str | None = None


class CommitConflict(Exception):
    """The success CAS lost against a concurrent cancellation."""


class ArtifactInvalid(Exception):
    """The adapter result cannot satisfy the published Asset/Job contract."""


def validate_collected_artifacts(collected: Sequence[CollectedArtifact]) -> None:
    """Reject a result that cannot be published as a contract-valid Job.

    The whole result is checked before the publication transaction, so a
    preview-only or otherwise malformed output leaves zero asset rows and zero
    published bytes.  Unknown parent paths stay tolerated and audited exactly as
    before; only the shape of the reference and the presence of at least one
    non-preview artifact are enforced here.
    """
    if not collected:
        raise ArtifactInvalid("the runtime produced no artifacts")
    paths = {artifact.relative_path for artifact in collected}
    non_preview = 0
    for artifact in collected:
        role = artifact.role
        if role not in ARTIFACT_ROLES:
            raise ArtifactInvalid("an artifact role is not valid")
        if role == "preview":
            if artifact.preview_kind not in PREVIEW_KINDS:
                raise ArtifactInvalid("a preview kind is not valid")
            if not artifact.parents:
                raise ArtifactInvalid("a preview has no parent")
            if any(parent not in paths for parent in artifact.parents):
                raise ArtifactInvalid("a preview parent is not part of the result")
        else:
            if artifact.preview_kind is not None:
                raise ArtifactInvalid("a non-preview artifact declares a preview kind")
            non_preview += 1
        for parent in artifact.parents:
            if not parent or parent == artifact.relative_path:
                raise ArtifactInvalid("an artifact parent reference is not valid")
    if non_preview == 0:
        raise ArtifactInvalid("the runtime produced only preview artifacts")


def normalise_filename(filename: str) -> str:
    return unicodedata.normalize("NFC", str(filename)).strip()


def valid_filename(filename: str) -> bool:
    if filename in (".", "..") or not FILENAME_PATTERN.match(filename):
        return False
    return True


def _safe_header_name(filename: str) -> str:
    cleaned = SAFE_NAME.sub("_", filename).strip()
    cleaned = re.sub(r"[^\x20-\x7e]", "_", cleaned)
    return cleaned[:120] or "asset"


class AssetRepository:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        objects: ObjectStore,
        limiter: RateLimiter,
        clock: Clock,
        *,
        cursor_secret: Callable[[], bytes],
    ) -> None:
        self._db = db
        self._settings = settings
        self._objects = objects
        self._limiter = limiter
        self._clock = clock
        self._cursor_secret = cursor_secret

    # -- documents ------------------------------------------------------
    def _document(self, connection, row) -> dict[str, Any]:
        parents = [
            item["parent_asset_id"]
            for item in connection.execute(
                "SELECT parent_asset_id FROM asset_parents WHERE asset_id = ?"
                " ORDER BY parent_asset_id",
                (row["id"],),
            )
        ]
        tags = [
            item["tag"]
            for item in connection.execute(
                "SELECT tag FROM asset_tags WHERE asset_id = ? ORDER BY tag", (row["id"],)
            )
        ]
        model = None
        if row["model_id"] is not None and row["model_version"] is not None:
            model = {"id": row["model_id"], "version": row["model_version"]}
        return {
            "id": row["id"],
            "project_id": row["project_id"],
            "job_id": row["job_id"],
            "created_at": row["created_at"],
            "model": model,
            "model_revision": row["model_revision"],
            "origin": row["origin"],
            "mock": bool(row["mock"]),
            "role": row["role"],
            "modality": row["modality"],
            "prompt": row["prompt"],
            "seed": int(row["seed"]) if row["seed"] is not None else None,
            "parameters": json.loads(row["parameters_json"]),
            "format": row["format"],
            "media_type": row["media_type"],
            "bytes": int(row["bytes"]),
            "sha256": row["sha256"],
            "parent_asset_ids": parents,
            "tags": tags,
            "filename": row["filename"],
        }

    def _visible(self, connection, principal: Principal, asset_id: str):
        row = connection.execute("SELECT * FROM assets WHERE id = ?", (asset_id,)).fetchone()
        if (
            row is None
            or row["tombstone_at"] is not None
            or not self._settings.may_read(principal, row["project_id"])
        ):
            raise ApiError(404, "NOT_FOUND", "The requested resource was not found")
        return row

    # -- import ---------------------------------------------------------
    def import_asset(
        self,
        principal: Principal,
        project_id: str,
        filename: str,
        data: bytes,
        idempotency_key: str,
    ) -> dict[str, Any]:
        name = self._import_preconditions(principal, project_id, filename, len(data))
        replay = self._import_replay(principal, idempotency_key)
        if replay is None:
            self._check_import_limit(principal)
        try:
            format_name, media_type = media.detect_media(data)
        except media.UnsupportedMedia:
            raise ApiError(
                415, "UNSUPPORTED_MEDIA", "The uploaded format is not supported"
            ) from None
        try:
            metadata = media.inspect(format_name, data)
        except (media.InvalidMedia, media.UnsupportedMedia) as exc:
            raise ApiError(422, "INVALID_INPUT", str(exc)) from None
        digest = hashlib.sha256(data).hexdigest()
        if replay is not None:
            return self._finish_replay(principal, idempotency_key, project_id, name, digest)
        try:
            stored = self._objects.put_bytes(data)
        except StorageError as exc:
            raise self._storage_error(exc) from None
        return self._persist_import(
            principal,
            project_id,
            name,
            format_name,
            media_type,
            len(data),
            digest,
            metadata,
            idempotency_key,
            stored,
        )

    def import_asset_file(
        self,
        principal: Principal,
        project_id: str,
        filename: str,
        path: Path,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Validate a Core-owned upload file and register it as an asset."""
        try:
            size = int(os.stat(path).st_size)
        except OSError:
            raise ApiError(422, "INVALID_INPUT", "The uploaded file is empty") from None
        name = self._import_preconditions(principal, project_id, filename, size)
        replay = self._import_replay(principal, idempotency_key)
        if replay is None:
            self._check_import_limit(principal)
        try:
            format_name, media_type = media.detect_path(path)
        except media.UnsupportedMedia:
            raise ApiError(
                415, "UNSUPPORTED_MEDIA", "The uploaded format is not supported"
            ) from None
        try:
            metadata = media.inspect_path(format_name, path, size)
        except (media.InvalidMedia, media.UnsupportedMedia) as exc:
            raise ApiError(422, "INVALID_INPUT", str(exc)) from None
        digest = _sha256_file(path)
        if replay is not None:
            return self._finish_replay(principal, idempotency_key, project_id, name, digest)
        try:
            stored = self._objects.put_file(path)
        except StorageError as exc:
            raise self._storage_error(exc) from None
        return self._persist_import(
            principal,
            project_id,
            name,
            format_name,
            media_type,
            size,
            digest,
            metadata,
            idempotency_key,
            stored,
        )

    def _import_preconditions(
        self, principal: Principal, project_id: str, filename: str, size: int
    ) -> str:
        settings = self._settings
        if project_id not in principal.projects or settings.project(project_id) is None:
            raise ApiError(404, "NOT_FOUND", "The requested resource was not found")
        if "asset:write" not in principal.scopes:
            raise ApiError(403, "FORBIDDEN", "The requested operation is not permitted")
        name = normalise_filename(filename)
        if not valid_filename(name):
            raise ApiError(422, "INVALID_INPUT", "filename is not valid")
        if size <= 0:
            raise ApiError(422, "INVALID_INPUT", "The uploaded file is empty")
        if size > settings.limits.upload_bytes:
            raise ApiError(413, "TOO_LARGE", "The request body is too large")
        return name

    def _import_replay(self, principal: Principal, idempotency_key: str):
        with self._db.connect() as connection:
            return self._idempotency_row(connection, principal.id, idempotency_key)

    def _check_import_limit(self, principal: Principal) -> None:
        retry_after = self._limiter.check(
            "import", principal.id, self._settings.limits.import_per_minute
        )
        if retry_after is not None:
            raise ApiError(
                429,
                "RATE_LIMITED",
                "Too many requests",
                headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
            )

    def _finish_replay(
        self,
        principal: Principal,
        idempotency_key: str,
        project_id: str,
        name: str,
        digest: str,
    ) -> dict[str, Any]:
        request_sha = hashlib.sha256(
            f"{project_id}\x00{name}\x00{digest}".encode("utf-8")
        ).hexdigest()
        with self._db.connect() as connection:
            replay = self._idempotency_row(connection, principal.id, idempotency_key)
            if replay is None:
                # The row disappeared between the pre-check and validation; the
                # caller cannot safely store without a fresh admission decision.
                raise ApiError(409, "IDEMPOTENCY_CONFLICT", "The idempotency key changed")
            return self._replay(connection, replay, request_sha)

    def _persist_import(
        self,
        principal: Principal,
        project_id: str,
        name: str,
        format_name: str,
        media_type: str,
        size: int,
        digest: str,
        metadata: dict[str, Any],
        idempotency_key: str,
        stored,
    ) -> dict[str, Any]:
        request_sha = hashlib.sha256(
            f"{project_id}\x00{name}\x00{digest}".encode("utf-8")
        ).hexdigest()
        now = format_timestamp(self._clock.now())
        modality = media.modality_for(format_name) or "image"
        inspection = {
            "format": format_name,
            "media_type": media_type,
            "bytes": size,
            "sha256": digest,
            **metadata,
        }
        asset_id = str(uuid.uuid4())
        replayed = False
        try:
            with self._db.transaction() as connection:
                replay = self._idempotency_row(connection, principal.id, idempotency_key)
                if replay is not None:
                    result = self._replay(connection, replay, request_sha)
                    replayed = True
                else:
                    connection.execute(
                        "INSERT INTO assets("
                        " id, project_id, job_id, ordinal, model_id, model_version,"
                        " model_revision, origin, mock, role, modality, prompt, seed,"
                        " parameters_json, format, media_type, bytes, sha256, filename,"
                        " storage_key, tombstone_at, created_at"
                        ") VALUES (?, ?, NULL, NULL, NULL, NULL, NULL, 'imported', 0,"
                        " 'source', ?, NULL, NULL, '{}', ?, ?, ?, ?, ?, ?, NULL, ?)",
                        (
                            asset_id,
                            project_id,
                            modality,
                            format_name,
                            media_type,
                            size,
                            digest,
                            name,
                            stored.key,
                            now,
                        ),
                    )
                    connection.execute(
                        "INSERT INTO asset_inspections(asset_id, metadata_json, previews_json)"
                        " VALUES (?, ?, '[]')",
                        (asset_id, canonical_json(inspection)),
                    )
                    connection.execute(
                        "INSERT INTO idempotency("
                        " principal_id, operation, key, request_sha256,"
                        " job_id, asset_id, created_at"
                        ") VALUES (?, 'import', ?, ?, NULL, ?, ?)",
                        (principal.id, idempotency_key, request_sha, asset_id, now),
                    )
                    row = connection.execute(
                        "SELECT * FROM assets WHERE id = ?", (asset_id,)
                    ).fetchone()
                    result = self._document(connection, row)
        except BaseException:
            self._objects.discard([stored])
            raise
        if replayed:
            self._objects.discard([stored])
        return result

    def _idempotency_row(self, connection, principal_id: str, key: str):
        return connection.execute(
            "SELECT request_sha256, job_id, asset_id FROM idempotency"
            " WHERE principal_id = ? AND operation = 'import' AND key = ?",
            (principal_id, key),
        ).fetchone()

    def _replay(self, connection, row, request_sha: str) -> dict[str, Any]:
        if row["request_sha256"] != request_sha or row["asset_id"] is None:
            raise ApiError(
                409, "IDEMPOTENCY_CONFLICT", "The idempotency key was reused for another request"
            )
        asset = connection.execute(
            "SELECT * FROM assets WHERE id = ?", (row["asset_id"],)
        ).fetchone()
        if asset is None or asset["tombstone_at"] is not None:
            raise ApiError(404, "NOT_FOUND", "The requested resource was not found")
        return self._document(connection, asset)

    @staticmethod
    def _storage_error(exc: StorageError) -> ApiError:
        if exc.code == "DISK_FULL":
            return ApiError(503, "DISK_FULL", "The configured storage is full")
        return ApiError(500, "INTERNAL", "The asset could not be stored")

    # -- reads ----------------------------------------------------------
    def get(self, principal: Principal, asset_id: str) -> dict[str, Any]:
        with self._db.connect() as connection:
            row = self._visible(connection, principal, asset_id)
            return self._document(connection, row)

    def list(
        self,
        principal: Principal,
        project_id: str,
        modality: str | None,
        tag: str | None,
        limit: int,
        cursor: str | None,
    ) -> dict[str, Any]:
        if project_id not in principal.projects or self._settings.project(project_id) is None:
            raise ApiError(404, "NOT_FOUND", "The requested resource was not found")
        scope = {"kind": "assets", "project": project_id, "modality": modality, "tag": tag}
        after: tuple[str, str] | None = None
        if cursor is not None:
            from studio.core import cursor as cursors

            try:
                payload = cursors.decode(self._cursor_secret(), cursor, scope=scope)
            except cursors.InvalidCursor:
                raise ApiError(422, "INVALID_INPUT", "The cursor is not valid") from None
            raw = payload.get("after")
            if (
                not isinstance(raw, list)
                or len(raw) != 2
                or not all(isinstance(item, str) for item in raw)
            ):
                raise ApiError(422, "INVALID_INPUT", "The cursor is not valid")
            after = (raw[0], raw[1])
        query = (
            "SELECT * FROM assets WHERE project_id = ? AND tombstone_at IS NULL"
        )
        parameters: list[Any] = [project_id]
        if modality is not None:
            query += " AND modality = ?"
            parameters.append(modality)
        if tag is not None:
            query += " AND id IN (SELECT asset_id FROM asset_tags WHERE tag = ?)"
            parameters.append(tag)
        if after is not None:
            query += " AND (created_at < ? OR (created_at = ? AND id < ?))"
            parameters.extend([after[0], after[0], after[1]])
        query += " ORDER BY created_at DESC, id DESC LIMIT ?"
        parameters.append(limit + 1)
        with self._db.connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
            page = rows[:limit]
            items = [self._document(connection, row) for row in page]
        next_cursor = None
        if len(rows) > limit and page:
            from studio.core import cursor as cursors

            next_cursor = cursors.encode(
                self._cursor_secret(),
                {**scope, "after": [page[-1]["created_at"], page[-1]["id"]]},
            )
        return {"items": items, "next_cursor": next_cursor}

    def content(self, principal: Principal, asset_id: str) -> ContentInfo:
        """Validate and return a content description without keeping an FD."""
        info = self.open_content(principal, asset_id)
        self.release_content(info)
        return ContentInfo(
            path=info.path,
            media_type=info.media_type,
            filename=info.filename,
            size=info.size,
        )

    def open_content(self, principal: Principal, asset_id: str) -> ContentInfo:
        """Open, validate and pin the registered object for one response."""
        with self._db.connect() as connection:
            row = self._visible(connection, principal, asset_id)
            key = str(row["storage_key"])
            expected_bytes = int(row["bytes"])
            expected_sha = str(row["sha256"])
            format_name = str(row["format"])
            media_type = str(row["media_type"])
            filename = _safe_header_name(str(row["filename"]))
        try:
            descriptor = self._objects.open_object(
                key,
                expected_bytes=expected_bytes,
                expected_sha256=expected_sha,
                format_name=format_name,
            )
        except StorageError as exc:
            kind = "asset_corrupt"
            if exc.code == "ARTIFACT_MISSING":
                kind = "asset_missing"
            self._audit_asset(asset_id, kind)
            raise ApiError(500, "INTERNAL", "The asset content is unavailable") from None
        return ContentInfo(
            path=self._objects.object_path(key),
            media_type=media_type,
            filename=filename,
            size=expected_bytes,
            fd=descriptor,
            key=key,
        )

    def release_content(self, info: ContentInfo) -> None:
        if info.fd is not None and info.key is not None:
            self._objects.release_object(info.key, info.fd)

    def _audit_asset(self, asset_id: str, kind: str) -> None:
        with self._db.transaction() as connection:
            connection.execute(
                "INSERT INTO audit_log(at, principal_id, kind, detail_json)"
                " VALUES (?, NULL, ?, ?)",
                (
                    format_timestamp(self._clock.now()),
                    kind,
                    canonical_json({"asset_id": asset_id}),
                ),
            )

    def _audit_missing(self, asset_id: str) -> None:
        self._audit_asset(asset_id, "asset_missing")

    def inspection(self, principal: Principal, asset_id: str) -> dict[str, Any]:
        with self._db.connect() as connection:
            row = self._visible(connection, principal, asset_id)
            inspection = connection.execute(
                "SELECT metadata_json, previews_json FROM asset_inspections WHERE asset_id = ?",
                (asset_id,),
            ).fetchone()
            metadata = json.loads(inspection["metadata_json"]) if inspection else {}
            previews = list(json.loads(inspection["previews_json"])) if inspection else []
            seen: set[str] = set()
            filtered: list[dict[str, Any]] = []
            for item in previews:
                preview_id = str(item.get("asset_id"))
                if preview_id in seen:
                    continue
                preview_row = connection.execute(
                    "SELECT tombstone_at FROM assets WHERE id = ?", (preview_id,)
                ).fetchone()
                if preview_row is None or preview_row["tombstone_at"] is not None:
                    continue
                filtered.append(item)
                seen.add(preview_id)
            previews = filtered
            for child in connection.execute(
                "SELECT a.id, a.media_type FROM assets a"
                " JOIN asset_parents p ON p.asset_id = a.id"
                " WHERE p.parent_asset_id = ? AND a.role = 'preview'"
                " AND a.tombstone_at IS NULL ORDER BY a.created_at",
                (asset_id,),
            ):
                if child["id"] in seen:
                    continue
                previews.append(
                    {
                        "kind": (
                            "waveform"
                            if str(child["media_type"]).startswith("audio")
                            else "image"
                        ),
                        "asset_id": child["id"],
                    }
                )
                seen.add(child["id"])
            if row["modality"] == "image" and not previews:
                previews.append({"kind": "image", "asset_id": asset_id})
        for preview in previews:
            preview["content_url"] = f"/v1/assets/{preview['asset_id']}/content"
        return {"asset_id": asset_id, "metadata": metadata, "previews": previews}

    def artifacts_for_job(self, job_id: str) -> list[dict[str, Any]]:
        with self._db.connect() as connection:
            return [
                self._document(connection, row)
                for row in connection.execute(
                    "SELECT * FROM assets WHERE job_id = ? AND tombstone_at IS NULL"
                    " ORDER BY ordinal",
                    (job_id,),
                )
            ]

    # -- mutation -------------------------------------------------------
    def patch_tags(
        self, principal: Principal, asset_id: str, tags: Sequence[str]
    ) -> dict[str, Any]:
        if "asset:write" not in principal.scopes:
            raise ApiError(403, "FORBIDDEN", "The requested operation is not permitted")
        cleaned = list(tags)
        if len(cleaned) > 32 or len(set(cleaned)) != len(cleaned):
            raise ApiError(422, "INVALID_INPUT", "The tags are not valid")
        for tag in cleaned:
            if not isinstance(tag, str) or not TAG_PATTERN.match(tag):
                raise ApiError(422, "INVALID_INPUT", "The tags are not valid")
        with self._db.transaction() as connection:
            self._visible(connection, principal, asset_id)
            connection.execute("DELETE FROM asset_tags WHERE asset_id = ?", (asset_id,))
            for tag in sorted(cleaned):
                connection.execute(
                    "INSERT INTO asset_tags(asset_id, tag) VALUES (?, ?)", (asset_id, tag)
                )
            row = connection.execute("SELECT * FROM assets WHERE id = ?", (asset_id,)).fetchone()
            return self._document(connection, row)

    def delete(self, principal: Principal, asset_id: str) -> None:
        if principal.role != "operator" or "asset:delete" not in principal.scopes:
            raise ApiError(403, "FORBIDDEN", "The requested operation is not permitted")
        storage_key: str | None = None
        with self._db.transaction() as connection:
            row = connection.execute("SELECT * FROM assets WHERE id = ?", (asset_id,)).fetchone()
            if row is None or not self._settings.may_read(principal, row["project_id"]):
                raise ApiError(404, "NOT_FOUND", "The requested resource was not found")
            storage_key = str(row["storage_key"])
            if row["tombstone_at"] is None:
                active_states = (
                    "QUEUED",
                    "PREPARING",
                    "LOADING",
                    "RUNNING",
                    "POST_PROCESSING",
                    "CANCELLING",
                )
                placeholders = ",".join("?" for _ in active_states)
                active = connection.execute(
                    "SELECT 1 FROM job_inputs ji JOIN jobs j ON j.id = ji.job_id"
                    f" WHERE ji.asset_id = ? AND j.state IN ({placeholders}) LIMIT 1",
                    (asset_id, *active_states),
                ).fetchone()
                if active is not None:
                    raise ApiError(409, "CONFLICT", "The asset is in use by an active job")
                connection.execute(
                    "UPDATE assets SET tombstone_at = ? WHERE id = ?",
                    (format_timestamp(self._clock.now()), asset_id),
                )
            self._remove_preview_references(connection, asset_id)
        # The DB tombstone is durable before the file is reclaimed.  An open
        # reader keeps the old inode alive; otherwise the object is unlinked
        # now and retried from the pending marker after a restart.
        self._objects.reclaim(storage_key)

    @staticmethod
    def _remove_preview_references(connection, asset_id: str) -> None:
        needle = f'%"{asset_id}"%'
        for row in connection.execute(
            "SELECT asset_id, previews_json FROM asset_inspections"
            " WHERE previews_json LIKE ?",
            (needle,),
        ).fetchall():
            try:
                items = json.loads(row["previews_json"])
            except (TypeError, ValueError):
                continue
            if not isinstance(items, list):
                continue
            kept = [
                item
                for item in items
                if not (isinstance(item, dict) and str(item.get("asset_id")) == asset_id)
            ]
            if len(kept) != len(items):
                connection.execute(
                    "UPDATE asset_inspections SET previews_json = ? WHERE asset_id = ?",
                    (canonical_json(kept), row["asset_id"]),
                )

    # -- generated publication -----------------------------------------
    def publish_success(
        self,
        *,
        job_id: str,
        fence: str,
        result: Result,
        collected: Sequence[CollectedArtifact],
        deadline_monotonic: float | None = None,
    ) -> list[dict[str, Any]]:
        validate_collected_artifacts(collected)

        remaining: float | None = None
        if deadline_monotonic is not None:
            remaining = deadline_monotonic - self._clock.monotonic()

        def guard() -> None:
            # The claim deadline must survive the wait for SQLite's writer
            # lock: check once the lock is held and again just before COMMIT.
            if (
                deadline_monotonic is not None
                and self._clock.monotonic() >= deadline_monotonic
            ):
                raise CommitExpired()

        # Waiting longer than the claim allows would only reach a deadline that
        # has already passed; SQLite's busy timeout is bounded by it so the
        # expiry is reported as CommitExpired instead of a publication failure.
        with self._db.transaction(guard=guard, busy_timeout=remaining) as connection:
            now = format_timestamp(self._clock.now())
            updated = connection.execute(
                "UPDATE jobs SET state = 'SUCCEEDED', revision = revision + 1,"
                " updated_at = ?, progress_json = ?, error_json = NULL, fence = NULL,"
                " wait_reason = NULL"
                " WHERE id = ? AND fence = ? AND state = 'POST_PROCESSING'",
                (
                    now,
                    canonical_json({"stage": "completed", "percent": 100.0}),
                    job_id,
                    fence,
                ),
            )
            if updated.rowcount != 1:
                raise CommitConflict()
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            assets = self._publish_assets(connection, row, result, collected, now)
            connection.execute(
                "UPDATE slots SET job_id = NULL, fence = NULL WHERE job_id = ?", (job_id,)
            )
            return assets

    def _publish_assets(
        self,
        connection,
        job,
        result: Result,
        collected: Sequence[CollectedArtifact],
        now: str,
    ) -> list[dict[str, Any]]:
        parameters = json.loads(job["parameters_json"])
        effective = dict(result.effective_parameters or parameters)
        effective_prompt = effective.get("prompt")
        if isinstance(effective_prompt, str):
            prompt = effective_prompt
        else:
            prompt = parameters.get("prompt") if isinstance(parameters.get("prompt"), str) else None
        seed = result.seed
        if seed is None:
            raw_seed = parameters.get("seed")
            if isinstance(raw_seed, int) and not isinstance(raw_seed, bool):
                seed = int(raw_seed)
        input_parents: list[str] = []
        input_mock = False
        for item in connection.execute(
            "SELECT ji.asset_id, a.project_id, a.mock, a.tombstone_at FROM job_inputs ji"
            " LEFT JOIN assets a ON a.id = ji.asset_id"
            " WHERE ji.job_id = ? ORDER BY ji.ordinal",
            (job["id"],),
        ):
            if (
                item["project_id"] is None
                or item["project_id"] != job["project_id"]
                or item["tombstone_at"] is not None
            ):
                connection.execute(
                    "INSERT INTO audit_log(at, principal_id, kind, detail_json)"
                    " VALUES (?, NULL, 'provenance_ignored', ?)",
                    (
                        now,
                        canonical_json(
                            {
                                "job_id": job["id"],
                                "asset_id": item["asset_id"],
                                "reason": "unknown_or_cross_project_input",
                            }
                        ),
                    ),
                )
                continue
            input_parents.append(str(item["asset_id"]))
            if item["mock"]:
                input_mock = True
        effective_mock = bool(job["mock"]) or input_mock
        by_path = {artifact.relative_path: str(uuid.uuid4()) for artifact in collected}
        previews: dict[str, list[dict[str, Any]]] = {
            asset_id: [] for asset_id in by_path.values()
        }
        for ordinal, artifact in enumerate(collected):
            asset_id = by_path[artifact.relative_path]
            role = artifact.role
            if role == "preview":
                origin = "derived"
            elif role == "derived":
                origin = "derived"
            else:
                origin = "mock" if job["mock"] else "generated"
            modality = media.modality_for(artifact.format) or job["modality"]
            filename = _safe_header_name(Path(artifact.relative_path).name)
            is_preview = role == "preview"
            connection.execute(
                "INSERT INTO assets("
                " id, project_id, job_id, ordinal, model_id, model_version, model_revision,"
                " origin, mock, role, modality, prompt, seed, parameters_json, format,"
                " media_type, bytes, sha256, filename, storage_key, tombstone_at, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                (
                    asset_id,
                    job["project_id"],
                    job["id"],
                    ordinal,
                    job["model_id"],
                    job["model_version"],
                    result.actual_model_revision,
                    origin,
                    1 if effective_mock else 0,
                    role,
                    modality,
                    None if is_preview else prompt,
                    None if is_preview else seed,
                    canonical_json({} if is_preview else effective),
                    artifact.format,
                    artifact.media_type,
                    artifact.bytes,
                    artifact.sha256,
                    filename,
                    artifact.key,
                    now,
                ),
            )
            metadata = {
                "format": artifact.format,
                "media_type": artifact.media_type,
                "bytes": artifact.bytes,
                "sha256": artifact.sha256,
                **{str(key): value for key, value in artifact.metadata.items()},
            }
            connection.execute(
                "INSERT INTO asset_inspections(asset_id, metadata_json, previews_json)"
                " VALUES (?, ?, '[]')",
                (asset_id, canonical_json(metadata)),
            )
            for parent_path in artifact.parents:
                parent_id = by_path.get(parent_path)
                if parent_id is not None and parent_id != asset_id:
                    connection.execute(
                        "INSERT OR IGNORE INTO asset_parents(asset_id, parent_asset_id)"
                        " VALUES (?, ?)",
                        (asset_id, parent_id),
                    )
                elif parent_path not in by_path:
                    # The adapter-provided path is never retained: it can leak
                    # a host path or worker layout.  Record a safe reason plus
                    # the artifact's own ordinal/role instead.
                    connection.execute(
                        "INSERT INTO audit_log(at, principal_id, kind, detail_json)"
                        " VALUES (?, NULL, 'provenance_ignored', ?)",
                        (
                            now,
                            canonical_json(
                                {
                                    "job_id": job["id"],
                                    "asset_id": asset_id,
                                    "reason": "unknown_parent_path",
                                    "role": role,
                                    "ordinal": ordinal,
                                }
                            ),
                        ),
                    )
            for parent_id in input_parents:
                if parent_id != asset_id:
                    connection.execute(
                        "INSERT OR IGNORE INTO asset_parents(asset_id, parent_asset_id)"
                        " VALUES (?, ?)",
                        (asset_id, parent_id),
                    )
            if role == "preview":
                for parent_path in artifact.parents:
                    parent_id = by_path.get(parent_path)
                    if parent_id is not None and parent_id != asset_id:
                        previews.setdefault(parent_id, []).append(
                            {
                                "kind": artifact.preview_kind or "image",
                                "asset_id": asset_id,
                            }
                        )
        for artifact in collected:
            asset_id = by_path[artifact.relative_path]
            items = previews.get(asset_id, [])
            if (
                not items
                and artifact.role != "preview"
                and media.modality_for(artifact.format) == "image"
            ):
                items = [{"kind": "image", "asset_id": asset_id}]
            if items:
                connection.execute(
                    "UPDATE asset_inspections SET previews_json = ? WHERE asset_id = ?",
                    (canonical_json(items), asset_id),
                )
        return [
            self._document(
                connection,
                connection.execute(
                    "SELECT * FROM assets WHERE id = ?", (by_path[artifact.relative_path],)
                ).fetchone(),
            )
            for artifact in collected
        ]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()

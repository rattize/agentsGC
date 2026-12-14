"""Browser session store.

Only SHA-256 digests of random session tokens are persisted.  The configuration
file remains the source of truth for principal scopes and project membership,
so token rotation or principal deactivation invalidates sessions on restart.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta

from studio.core.clock import Clock, format_timestamp, parse_timestamp
from studio.core.config import Principal, Settings
from studio.core.db import Database

COOKIE_NAME = "studio_session"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class SessionStore:
    def __init__(self, db: Database, clock: Clock, settings: Settings) -> None:
        self._db = db
        self._clock = clock
        self._settings = settings

    def create(self, principal: Principal) -> str:
        token = secrets.token_urlsafe(32)
        issued = self._clock.now()
        expires = issued + timedelta(seconds=self._settings.auth.session_ttl_seconds)
        with self._db.transaction() as connection:
            connection.execute(
                "INSERT INTO sessions(token_hash, principal_id, issued_at, expires_at,"
                " credential_digest) VALUES (?, ?, ?, ?, ?)",
                (
                    hash_token(token),
                    principal.id,
                    format_timestamp(issued),
                    format_timestamp(expires),
                    principal.token_sha256,
                ),
            )
        return token

    def resolve(self, token: str) -> Principal | None:
        if not token:
            return None
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT principal_id, expires_at, credential_digest FROM sessions"
                " WHERE token_hash = ?",
                (hash_token(token),),
            ).fetchone()
            if row is None:
                return None
            if parse_timestamp(row["expires_at"]) <= self._clock.now():
                connection.execute(
                    "DELETE FROM sessions WHERE token_hash = ?", (hash_token(token),)
                )
                return None
            active = connection.execute(
                "SELECT active FROM principals WHERE id = ?", (row["principal_id"],)
            ).fetchone()
            if active is None or not active["active"]:
                connection.execute(
                    "DELETE FROM sessions WHERE token_hash = ?", (hash_token(token),)
                )
                return None
        principal = self._settings.principal(row["principal_id"])
        if principal is None:
            return None
        # A rotated token invalidates every session created with the old one.
        stored = row["credential_digest"]
        if stored is not None and stored != principal.token_sha256:
            self.revoke(token)
            return None
        return principal

    def revoke(self, token: str) -> None:
        with self._db.transaction() as connection:
            connection.execute(
                "DELETE FROM sessions WHERE token_hash = ?", (hash_token(token),)
            )

    def revoke_principal(self, principal_id: str) -> None:
        with self._db.transaction() as connection:
            connection.execute(
                "DELETE FROM sessions WHERE principal_id = ?", (principal_id,)
            )

    def purge_expired(self) -> int:
        with self._db.transaction() as connection:
            cursor = connection.execute(
                "DELETE FROM sessions WHERE expires_at <= ?",
                (format_timestamp(self._clock.now()),),
            )
            return cursor.rowcount

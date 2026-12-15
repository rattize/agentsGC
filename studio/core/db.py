"""SQLite access and versioned migrations.

One connection per unit of work keeps thread-safety simple while WAL lets the
API read concurrently.  Every write uses a short ``BEGIN IMMEDIATE``
transaction so that claim/CAS decisions are serialised.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from studio.core import resources
from studio.core.storelock import StoreOwnership

MIGRATIONS_DIR = resources.migrations_root()
DIRECTORY_MODE = 0o700
FILE_MODE = 0o600

DESTRUCTIVE_MARKERS = ("DROP TABLE", "DROP COLUMN", "ALTER TABLE")

#: SQLite's configured busy timeout.  A guarded write may lower it to the
#: remaining claim time, but never above this ceiling.
MAX_BUSY_TIMEOUT_SECONDS = 5.0
MAX_BUSY_TIMEOUT_MS = int(MAX_BUSY_TIMEOUT_SECONDS * 1000)

#: Process-wide guard that serialises the final ownership check plus ``COMMIT``
#: with the data-root hand-off.  ``Container.release_store`` takes the same
#: guard before it deactivates ownership and releases the ``flock``, so a
#: writer that already passed its last check always finishes its commit first:
#: the next owner can never acquire the store and then observe (or race) a
#: transaction that was still becoming durable.
_COMMIT_GUARD = threading.RLock()


def is_busy_error(exc: sqlite3.OperationalError) -> bool:
    """True when SQLite gave up on a contended writer lock, not on bad SQL."""
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int):
        primary = code & 0xFF
        if primary in (getattr(sqlite3, "SQLITE_BUSY", 5), getattr(sqlite3, "SQLITE_LOCKED", 6)):
            return True
    text = str(exc).lower()
    return "locked" in text or "busy" in text


class DatabaseError(RuntimeError):
    """Raised for database state that the operator must resolve."""


class CommitExpired(RuntimeError):
    """A guarded write transaction lost its deadline before it could commit.

    Raised from inside :meth:`Database.transaction` after the writer lock is
    acquired and again immediately before ``COMMIT``, and also when the wait
    for SQLite's writer lock (bounded by the remaining claim time) gives up, so
    a deadline that elapsed while waiting for SQLite's writer cannot still
    publish a result.  The transaction has already been rolled back when the
    caller sees it.
    """


class Database:
    """Thin, explicit wrapper around a single SQLite file.

    ``ownership`` (the data-root :class:`~studio.core.storelock.StoreOwnership`)
    guards every write transaction.  A writer that resumes after the lock was
    handed off raises
    :class:`~studio.core.storelock.StoreOwnershipLost` instead of committing
    into the next owner's store.  Read-only ``connect()`` is unaffected.  The
    final ownership check and ``COMMIT`` run inside :meth:`commit_guard`, which
    the hand-off also takes before it releases the root.
    """

    def __init__(
        self,
        path: Path,
        *,
        migrations_dir: Path | None = None,
        ownership: StoreOwnership | None = None,
    ) -> None:
        self.path = Path(path)
        self.migrations_dir = Path(migrations_dir or MIGRATIONS_DIR)
        self.ownership = ownership

    def _require_ownership(self) -> None:
        if self.ownership is not None:
            self.ownership.require()

    @contextmanager
    def commit_guard(self) -> Iterator[None]:
        """Serialise a durable commit with the data-root hand-off.

        The guard is held across the final ownership check and ``COMMIT`` and
        is process-wide, so every :class:`Database` in the process shares it.
        :meth:`~studio.core.container.Container.release_store` acquires the
        same guard before deactivating ownership and releasing the ``flock``.
        A writer that already passed its last ownership check therefore always
        finishes committing before the next Core can acquire the root, and a
        writer that has not yet passed it fails the check inside the guard.
        """
        with _COMMIT_GUARD:
            yield

    # -- layout ---------------------------------------------------------
    @property
    def root(self) -> Path:
        return self.path.parent

    @property
    def objects_dir(self) -> Path:
        return self.root / "objects"

    @property
    def staging_dir(self) -> Path:
        return self.root / "staging"

    @property
    def backups_dir(self) -> Path:
        return self.root / "backups"

    def ensure_layout(self) -> None:
        for directory in (self.root, self.objects_dir, self.staging_dir, self.backups_dir):
            directory.mkdir(parents=True, exist_ok=True)
            os.chmod(directory, DIRECTORY_MODE)

    # -- connections ----------------------------------------------------
    def _secure_files(self) -> None:
        """Force ``0600`` on the database and its WAL/SHM siblings."""
        for path in (self.path, Path(f"{self.path}-wal"), Path(f"{self.path}-shm")):
            try:
                os.chmod(path, FILE_MODE)
            except FileNotFoundError:
                continue

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.path.parent, DIRECTORY_MODE)
        if not self.path.exists():
            # Create the database file private before SQLite opens it so a
            # permissive umask cannot expose it even for an instant.
            descriptor = os.open(
                self.path,
                os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_CLOEXEC", 0),
                FILE_MODE,
            )
            os.close(descriptor)
        connection = sqlite3.connect(
            self.path, timeout=5.0, isolation_level=None, check_same_thread=False
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute("PRAGMA journal_mode = WAL")
        self._secure_files()
        return connection

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def transaction(
        self,
        *,
        guard: Callable[[], None] | None = None,
        busy_timeout: float | None = None,
    ) -> Iterator[sqlite3.Connection]:
        """Serialised write transaction.

        ``guard`` runs immediately after the writer lock is acquired and once
        more immediately before ``COMMIT``.  It may raise to abort the
        transaction (for example :class:`CommitExpired`), in which case every
        row written so far is rolled back and nothing becomes durable.

        ``busy_timeout`` (seconds) bounds how long SQLite waits for a
        contended writer lock, never above :data:`MAX_BUSY_TIMEOUT_SECONDS`.
        When that wait itself expires and ``guard`` is set, the guard decides
        whether the deadline (``CommitExpired``) rather than a transient lock
        ended the attempt; SQLite's busy timeout must not turn a deadline into
        an ordinary publication failure.

        Ownership is required before the connection is opened and again
        immediately before ``COMMIT``, inside :meth:`commit_guard`, so a
        ``to_thread`` writer that outlived the shutdown cannot publish after
        the next Core took the data root and the hand-off cannot release the
        root underneath a writer that already passed its check.
        """
        self._require_ownership()
        connection = self._connect()
        try:
            if busy_timeout is not None:
                milliseconds = max(
                    1, min(MAX_BUSY_TIMEOUT_MS, int(max(0.0, float(busy_timeout)) * 1000))
                )
                connection.execute(f"PRAGMA busy_timeout = {milliseconds}")
            try:
                connection.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if guard is not None and is_busy_error(exc):
                    # The writer lock wait expired.  The guard owns the
                    # deadline decision; it raises CommitExpired when the claim
                    # is over.  When the busy timeout itself was bounded by the
                    # remaining claim time (not by the 5 s ceiling), the wait
                    # has consumed that budget even if the monotonic check is a
                    # few microseconds early, so the attempt is a deadline
                    # expiry rather than an ordinary publication failure.
                    self._require_ownership()
                    try:
                        guard()
                    except CommitExpired:
                        raise
                    if (
                        busy_timeout is not None
                        and float(busy_timeout) <= MAX_BUSY_TIMEOUT_SECONDS
                    ):
                        raise CommitExpired() from None
                raise
            if guard is not None:
                guard()
            yield connection
            if guard is not None:
                guard()
            # The final ownership check and the commit are one critical
            # section: the hand-off takes the same guard, so nothing can become
            # durable after the next owner acquired the root.
            with self.commit_guard():
                self._require_ownership()
                connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    # -- migrations -----------------------------------------------------
    def migrations(self) -> list[tuple[int, Path]]:
        if not self.migrations_dir.exists():
            return []
        found: list[tuple[int, Path]] = []
        for path in sorted(self.migrations_dir.glob("*.sql")):
            prefix = path.name.split("_", 1)[0]
            try:
                version = int(prefix)
            except ValueError as exc:
                raise DatabaseError(f"migration {path.name} has no numeric prefix") from exc
            found.append((version, path))
        return found

    def schema_version(self) -> int:
        with self.connect() as connection:
            return int(connection.execute("PRAGMA user_version").fetchone()[0])

    def backup(self, label: str) -> Path:
        """Copy the live database with the SQLite backup API."""
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.backups_dir, DIRECTORY_MODE)
        target = self.backups_dir / f"{self.path.stem}-{label}.db"
        try:
            os.unlink(target)
        except FileNotFoundError:
            pass
        descriptor = os.open(
            target,
            os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_CLOEXEC", 0),
            FILE_MODE,
        )
        os.close(descriptor)
        with self.connect() as source, sqlite3.connect(target) as destination:
            source.backup(destination)
        os.chmod(target, FILE_MODE)
        return target

    def initialize(self) -> int:
        """Apply every pending migration in order and return the new version."""
        self._require_ownership()
        self.ensure_layout()
        version = self.schema_version()
        for migration_version, path in self.migrations():
            if migration_version <= version:
                continue
            script = path.read_text(encoding="utf-8")
            if version > 0 and any(marker in script.upper() for marker in DESTRUCTIVE_MARKERS):
                self.backup(f"pre-{migration_version}")
            with self.connect() as connection:
                try:
                    connection.executescript(
                        "BEGIN IMMEDIATE;\n"
                        f"{script}\n"
                        f"PRAGMA user_version = {migration_version};\n"
                        "COMMIT;"
                    )
                except BaseException:
                    if connection.in_transaction:
                        connection.execute("ROLLBACK")
                    raise
            version = migration_version
        return version

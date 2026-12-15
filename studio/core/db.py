"""SQLite access and versioned migrations.

One connection per unit of work keeps thread-safety simple while WAL lets the
API read concurrently.  Every write uses a short ``BEGIN IMMEDIATE``
transaction so that claim/CAS decisions are serialised.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from studio.core import resources

MIGRATIONS_DIR = resources.migrations_root()
DIRECTORY_MODE = 0o700
FILE_MODE = 0o600

DESTRUCTIVE_MARKERS = ("DROP TABLE", "DROP COLUMN", "ALTER TABLE")


class DatabaseError(RuntimeError):
    """Raised for database state that the operator must resolve."""


class CommitExpired(RuntimeError):
    """A guarded write transaction lost its deadline before it could commit.

    Raised from inside :meth:`Database.transaction` after the writer lock is
    acquired and again immediately before ``COMMIT``, so a deadline that
    elapsed while waiting for SQLite's writer cannot still publish a result.
    The transaction has already been rolled back when the caller sees it.
    """


class Database:
    """Thin, explicit wrapper around a single SQLite file."""

    def __init__(self, path: Path, *, migrations_dir: Path | None = None) -> None:
        self.path = Path(path)
        self.migrations_dir = Path(migrations_dir or MIGRATIONS_DIR)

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
        self, *, guard: Callable[[], None] | None = None
    ) -> Iterator[sqlite3.Connection]:
        """Serialised write transaction.

        ``guard`` runs immediately after the writer lock is acquired and once
        more immediately before ``COMMIT``.  It may raise to abort the
        transaction (for example :class:`CommitExpired`), in which case every
        row written so far is rolled back and nothing becomes durable.
        """
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            if guard is not None:
                guard()
            yield connection
            if guard is not None:
                guard()
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        else:
            connection.execute("COMMIT")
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

"""Connection handling and the forward-only migrations runner.

Migrations are plain numbered ``.sql`` files in ``migrations/``, applied in lexicographic order,
each in its own transaction, and tracked in ``schema_migrations``.

Only :func:`migrate` ever changes a database's shape: it alone sets WAL journal mode and creates
``schema_migrations``. Read paths open with :func:`connect_readonly` (URI ``mode=ro``) after
:func:`open_existing` has checked the file is a fully migrated PersonalFinance database, so
pointing a read command at the wrong file never converts or decorates it.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

# Repo-relative default; callers (CLI, tests) may pass any directory.
DEFAULT_MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"

# Tables `status` reports row counts for (001_init, 002_owner, 003_owner_period).
CORE_TABLES = (
    "owner", "institution", "account", "account_owner_period", "category", "import_batch",
    "txn", "external_ref",
)

# STRICT tables (001_init) need SQLite 3.37.0 or newer.
MIN_SQLITE = (3, 37, 0)

# A migration containing this exact line runs with foreign keys off, checked before commit.
FOREIGN_KEYS_OFF_DIRECTIVE = "-- pf:foreign-keys-off"


class DbError(RuntimeError):
    """An expected database problem, reported to the user as one line."""


class NotMigratedError(DbError):
    def __init__(self, message: str = "database not migrated - run `pf migrate` first"):
        super().__init__(message)


def utc_now() -> str:
    """ISO-8601 UTC timestamp, the format every ``*_at`` column stores."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def database_exists(db_path: str | Path) -> bool:
    """True if ``db_path`` is a real, non-empty file.

    ``sqlite3.connect`` creates a zero-byte file eagerly, so presence alone is not enough.
    """
    path = Path(db_path)
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Read-write connection with foreign keys on. Creates the file if missing.

    Sets no persistent pragma: WAL is set by :func:`migrate` only.
    """
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def connect_readonly(db_path: str | Path) -> sqlite3.Connection:
    """Read-only connection (URI ``mode=ro``): cannot write, never creates the file."""
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise DbError(f"cannot open {db_path}: {exc}") from exc
    conn.row_factory = sqlite3.Row
    return conn


def _user_tables(conn: sqlite3.Connection, db_label: str = "database") -> set[str]:
    """Names of the non-internal tables; also the probe that the file is SQLite at all."""
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    except sqlite3.DatabaseError as exc:
        raise DbError(f"{db_label} is not a usable SQLite database: {exc}") from exc
    return {row[0] for row in rows}


def applied_versions(conn: sqlite3.Connection) -> list[str]:
    """Applied migration filenames, in order; empty when ``schema_migrations`` is absent."""
    if "schema_migrations" not in _user_tables(conn):
        return []
    rows = conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
    return [row[0] for row in rows]


def _migration_files(migrations_dir: str | Path) -> list[Path]:
    migrations_dir = Path(migrations_dir)
    if not migrations_dir.is_dir():
        raise DbError(f"migrations directory not found: {migrations_dir}")
    return sorted(migrations_dir.glob("*.sql"))


def pending_migrations(
    conn: sqlite3.Connection, migrations_dir: str | Path = DEFAULT_MIGRATIONS_DIR
) -> list[Path]:
    """Numbered .sql files not yet recorded in schema_migrations, in order."""
    done = set(applied_versions(conn))
    return [p for p in _migration_files(migrations_dir) if p.name not in done]


def migrate(
    conn: sqlite3.Connection, migrations_dir: str | Path = DEFAULT_MIGRATIONS_DIR
) -> list[str]:
    """Apply pending migrations; returns the applied filenames.

    Refuses a file that is not SQLite, and one that has tables but no ``schema_migrations``
    (a foreign or half-migrated database) - nothing is changed in either case. Each migration
    runs atomically: the script plus its ``schema_migrations`` row commit together, or nothing
    does. ``executescript`` issues an implicit COMMIT first, so the transaction is opened
    inside the script itself, with an explicit ROLLBACK on error.

    Every migration runs with foreign keys on, except one containing the exact line
    :data:`FOREIGN_KEYS_OFF_DIRECTIVE`, which opts into SQLite's table-rebuild procedure and
    must pass ``PRAGMA foreign_key_check`` before it commits
    (:func:`_migrate_foreign_keys_off`).
    """
    if sqlite3.sqlite_version_info < MIN_SQLITE:
        raise DbError(
            f"SQLite {sqlite3.sqlite_version} is too old - PersonalFinance needs "
            f"{'.'.join(map(str, MIN_SQLITE))} or newer (STRICT tables)"
        )
    tables = _user_tables(conn)
    if tables and "schema_migrations" not in tables:
        raise DbError(
            "refusing to migrate: the database has tables but no schema_migrations record "
            "(not a PersonalFinance database, or a damaged one)"
        )
    files = _migration_files(migrations_dir)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
          version     TEXT PRIMARY KEY,   -- filename, e.g. '001_init.sql'
          applied_at  TEXT NOT NULL
        ) STRICT
        """
    )
    done = set(applied_versions(conn))
    applied: list[str] = []
    for path in (p for p in files if p.name not in done):
        body = path.read_text(encoding="utf-8")
        if any(line.rstrip() == FOREIGN_KEYS_OFF_DIRECTIVE for line in body.splitlines()):
            _migrate_foreign_keys_off(conn, path.name, body)
            applied.append(path.name)
            continue
        version = path.name.replace("'", "''")
        script = (
            "BEGIN;\n"
            + body
            + "\nINSERT INTO schema_migrations (version, applied_at) VALUES "
            + f"('{version}', '{utc_now()}');\n"
            + "COMMIT;\n"
        )
        try:
            conn.executescript(script)
        except sqlite3.Error as exc:
            _rollback(conn)
            raise DbError(f"migration {path.name} failed: {exc}") from exc
        applied.append(path.name)
    return applied


def _rollback(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass  # no transaction was left open


def _migrate_foreign_keys_off(conn: sqlite3.Connection, name: str, body: str) -> None:
    """Apply one migration carrying :data:`FOREIGN_KEYS_OFF_DIRECTIVE` with foreign keys off,
    for SQLite's documented table-rebuild procedure (create new, copy, drop old, rename).

    The pragma is a no-op inside a transaction, so it is read back first and the migration
    refused, with nothing run, if it is still on. The script runs in one transaction;
    ``PRAGMA foreign_key_check`` must then find no violation anywhere in the database, or
    everything is rolled back. The ``schema_migrations`` row commits with the script. Foreign
    keys are switched back on on every path.
    """
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        if conn.execute("PRAGMA foreign_keys").fetchone()[0]:
            raise DbError(f"migration {name} failed: could not switch foreign keys off "
                          "(a transaction is open)")
        try:
            conn.executescript("BEGIN;\n" + body)
            violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                tables = ", ".join(sorted({str(row[0]) for row in violations}))
                _rollback(conn)
                raise DbError(f"migration {name} failed: foreign key check found "
                              f"{len(violations)} violation(s) in {tables}")
            conn.execute("INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                         (name, utc_now()))
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            _rollback(conn)
            raise DbError(f"migration {name} failed: {exc}") from exc
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def require_migrated(
    conn: sqlite3.Connection, migrations_dir: str | Path = DEFAULT_MIGRATIONS_DIR
) -> None:
    """Raise :class:`NotMigratedError` unless every migration file is recorded as applied."""
    tables = _user_tables(conn)
    if "schema_migrations" not in tables:
        if tables:
            raise NotMigratedError(
                "the database has tables but no schema_migrations record (not a "
                "PersonalFinance database, or a damaged one)"
            )
        raise NotMigratedError()
    pending = pending_migrations(conn, migrations_dir)
    if pending:
        names = ", ".join(p.name for p in pending)
        raise NotMigratedError(f"database schema is behind (pending: {names}) - run `pf migrate`")


def is_migrated(
    conn: sqlite3.Connection, migrations_dir: str | Path = DEFAULT_MIGRATIONS_DIR
) -> bool:
    try:
        require_migrated(conn, migrations_dir)
    except NotMigratedError:
        return False
    return True


def open_existing(db_path: str | Path, *, readonly: bool = True) -> sqlite3.Connection:
    """Open a fully migrated database without changing it; never creates one.

    The checks run on a read-only connection; a read-write connection is opened only after
    they pass and only when ``readonly`` is false.
    """
    if not database_exists(db_path):
        raise DbError(f"no database at {db_path} - run `pf migrate` to create one")
    conn = connect_readonly(db_path)
    try:
        _user_tables(conn, str(db_path))
        require_migrated(conn)
    except BaseException:
        conn.close()
        raise
    if readonly:
        return conn
    conn.close()
    return connect(db_path)


def status(conn: sqlite3.Connection) -> dict:
    """Schema version (newest applied migration) plus row counts of the core tables."""
    require_migrated(conn)
    versions = applied_versions(conn)
    counts = {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in CORE_TABLES
    }
    return {
        "schema_version": versions[-1] if versions else None,
        "migrations_applied": len(versions),
        "counts": counts,
    }

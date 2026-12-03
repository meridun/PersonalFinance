"""`pf` / `personalfinance` command-line entry point.

Commands: migrate, status, account add|list, backup, restore. DB path resolution: --db flag >
PF_DB env var > config.toml [paths].data_dir + /personalfinance.db. Backup directory: --backup-dir
flag > PF_BACKUP_DIR env var > config.toml [paths].backup_dir. Config path: --config flag >
PF_CONFIG env var > ./config.toml (see :mod:`personalfinance.config`).

Expected failures (bad config, missing or foreign database, schema rejections) print one
``error: ...`` line to stderr and exit 1. Only `migrate` may create a database or change its
schema, and it snapshots an existing database before applying pending migrations; `restore`
replaces a database file wholesale (moving the old one aside) and never migrates; `backup`
only reads the database (see :mod:`personalfinance.backup`).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from . import __version__, accounts, backup, config, db


class CliError(RuntimeError):
    """A failure to report as ``error: <message>`` with exit code 1."""


def _db_path(args: argparse.Namespace) -> Path:
    try:
        return config.resolve_db_path(args.db, args.config)
    except config.NoDatabasePath as exc:
        raise CliError(
            f"{exc} - pass --db, set PF_DB, or set [paths].data_dir in config.toml "
            "(--config / PF_CONFIG; see config.example.toml)"
        ) from exc


_BACKUP_DIR_HINT = (
    "pass --backup-dir, set PF_BACKUP_DIR, or set [paths].backup_dir in config.toml "
    "(--config / PF_CONFIG; see config.example.toml)"
)


def _backup_dir(args: argparse.Namespace) -> Path:
    try:
        return config.resolve_backup_dir(args.backup_dir, args.config)
    except config.NoBackupDir as exc:
        raise CliError(f"{exc} - {_BACKUP_DIR_HINT}") from exc


def _needs_pre_migrate_backup(db_path: Path, migrations_dir: str | Path) -> bool:
    """True for an existing PersonalFinance database with pending migrations.

    A new or empty file has nothing to protect, and a foreign one is refused by
    :func:`db.migrate` itself, so neither needs a snapshot.
    """
    if not db.database_exists(db_path):
        return False
    conn = db.connect_readonly(db_path)
    try:
        if "schema_migrations" not in db._user_tables(conn):
            return False
        return bool(db.pending_migrations(conn, migrations_dir))
    finally:
        conn.close()


def _cmd_migrate(args: argparse.Namespace) -> int:
    db_path = _db_path(args)
    migrations_dir = args.migrations_dir or db.DEFAULT_MIGRATIONS_DIR
    if not args.no_backup and _needs_pre_migrate_backup(db_path, migrations_dir):
        try:
            backup_dir = config.resolve_backup_dir(args.backup_dir, args.config)
        except config.NoBackupDir as exc:
            raise CliError(
                f"{exc}; the database has pending migrations and is snapshotted first - "
                f"{_BACKUP_DIR_HINT}, or pass --no-backup to migrate without a snapshot"
            ) from exc
        keep_last = config.resolve_keep_last(args.config)
        snapshot = backup.create_backup(db_path, backup_dir)
        print(f"snapshot {snapshot}")
        try:
            pruned = backup.prune(backup_dir, keep_last, protect=snapshot)
        except OSError as exc:
            print(f"warning: pruning old snapshots failed: {exc}", file=sys.stderr)
        else:
            print(f"pruned {len(pruned)} old snapshot(s)")
    conn = db.connect(db_path)
    try:
        applied = db.migrate(conn, migrations_dir)
    finally:
        conn.close()
    if applied:
        for name in applied:
            print(f"applied {name}")
    else:
        print("up to date")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args))
    try:
        result = db.status(conn)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"schema: {result['schema_version']} ({result['migrations_applied']} applied)")
    for table, count in result["counts"].items():
        print(f"  {table:<13} {count}")
    return 0


def _cmd_account_add(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        account = accounts.add_account(
            conn,
            name=args.name,
            type=args.type,
            institution=args.institution,
            currency=args.currency,
            opened_on=args.opened,
            closed_on=args.closed,
        )
    finally:
        conn.close()
    print(f"added account #{account['account_id']}: {account['name']} ({account['type']})")
    return 0


def _cmd_account_list(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args))
    try:
        rows = accounts.list_accounts(conn)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no accounts yet - `pf account add --name <name> --type <type>`")
        return 0
    for a in rows:
        inst = f"  @ {a['institution']}" if a["institution"] else ""
        closed = f"  closed {a['closed_on']}" if a["closed_on"] else ""
        print(f"#{a['account_id']}  {a['name']}  {a['type']}  {a['currency']}{inst}{closed}")
    return 0


def _cmd_backup(args: argparse.Namespace) -> int:
    db_path = _db_path(args)
    backup_dir = _backup_dir(args)
    keep_last = None if args.no_prune else config.resolve_keep_last(args.config)
    snapshot = backup.create_backup(db_path, backup_dir)
    pruned: list[Path] = []
    if keep_last is not None:
        try:
            pruned = backup.prune(backup_dir, keep_last, protect=snapshot)
        except OSError as exc:
            raise CliError(
                f"snapshot {snapshot} was written, but pruning old snapshots failed: {exc}"
            ) from exc
    if args.json:
        print(json.dumps({"snapshot": str(snapshot), "pruned": [str(p) for p in pruned]},
                         indent=2))
        return 0
    print(f"snapshot {snapshot}")
    if args.no_prune:
        print("pruning skipped (--no-prune)")
    else:
        print(f"pruned {len(pruned)} old snapshot(s)")
    return 0


def _snapshot_path(args: argparse.Namespace) -> Path:
    """The snapshot argument; a bare file name not found in cwd is looked up in the backup dir."""
    path = Path(args.snapshot)
    if path.name != args.snapshot or path.exists():
        return path
    try:
        return config.resolve_backup_dir(args.backup_dir, args.config) / path
    except config.NoBackupDir as exc:
        raise CliError(
            f"snapshot not found: {path} (not in the current directory, and {exc} - "
            f"{_BACKUP_DIR_HINT})"
        ) from exc


def _cmd_restore(args: argparse.Namespace) -> int:
    db_path = _db_path(args)
    result = backup.restore(_snapshot_path(args), db_path, force=args.force)
    print(f"restored {result['snapshot']} to {result['db']}")
    for aside in result["moved_aside"]:
        print(f"previous file moved aside: {aside}")
    print(f"schema: {result['schema_version']}")
    if result["pending_migrations"]:
        names = ", ".join(result["pending_migrations"])
        print(f"database schema is behind (pending: {names}) - run `pf migrate`")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pf", description="PersonalFinance engine - SQLite is truth."
    )
    parser.add_argument("--version", action="version", version=f"pf {__version__}")
    parser.add_argument("--db", help="path to personalfinance.db (overrides PF_DB/config)")
    parser.add_argument("--config", help="path to config.toml (default ./config.toml)")
    parser.add_argument(
        "--backup-dir", help="snapshot directory (overrides PF_BACKUP_DIR/config)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser(
        "migrate",
        help="create the database if needed and apply migrations "
        "(snapshots an existing database first)",
    )
    p.add_argument("--migrations-dir", help="override migrations directory (mainly for tests)")
    p.add_argument("--no-backup", action="store_true",
                   help="apply pending migrations without taking a snapshot first")
    p.set_defaults(func=_cmd_migrate)

    p = sub.add_parser("status", help="schema version and row counts")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_status)

    p_account = sub.add_parser("account", help="manage accounts")
    account_sub = p_account.add_subparsers(dest="account_command", required=True)

    p = account_sub.add_parser("add", help="add an account")
    p.add_argument("--name", required=True, help="unique label, e.g. 'Everyday checking'")
    p.add_argument("--type", required=True, choices=accounts.ACCOUNT_TYPES)
    p.add_argument("--institution", help="bank/broker name (created on first use)")
    p.add_argument("--currency", default="USD", help="ISO 4217 code (default USD)")
    p.add_argument("--opened", help="ISO date the account was opened, e.g. 2020-01-31")
    p.add_argument("--closed", help="ISO date the account was closed")
    p.set_defaults(func=_cmd_account_add)

    p = account_sub.add_parser("list", help="list accounts")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_account_list)

    p = sub.add_parser("backup", help="write a verified snapshot, then prune old snapshots")
    p.add_argument("--no-prune", action="store_true", help="keep every existing snapshot")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_backup)

    p = sub.add_parser("restore", help="replace the database with a verified snapshot")
    p.add_argument("snapshot", help="snapshot path, or a bare file name in the backup directory")
    p.add_argument("--force", action="store_true",
                   help="move an existing database aside (*.replaced-<timestamp>) and restore")
    p.set_defaults(func=_cmd_restore)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (CliError, config.ConfigError, db.DbError, ValueError, sqlite3.Error,
            OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

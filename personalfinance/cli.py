"""`pf` / `personalfinance` command-line entry point.

Commands: migrate, status, account add|list. DB path resolution: --db flag > PF_DB env var >
config.toml [paths].data_dir + /personalfinance.db. Config path: --config flag > PF_CONFIG env
var > ./config.toml (see :mod:`personalfinance.config`).

Expected failures (bad config, missing or foreign database, schema rejections) print one
``error: ...`` line to stderr and exit 1; only `migrate` may create or change a database.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from . import __version__, accounts, config, db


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


def _cmd_migrate(args: argparse.Namespace) -> int:
    conn = db.connect(_db_path(args))
    try:
        applied = db.migrate(conn, args.migrations_dir or db.DEFAULT_MIGRATIONS_DIR)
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pf", description="PersonalFinance engine - SQLite is truth."
    )
    parser.add_argument("--version", action="version", version=f"pf {__version__}")
    parser.add_argument("--db", help="path to personalfinance.db (overrides PF_DB/config)")
    parser.add_argument("--config", help="path to config.toml (default ./config.toml)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("migrate", help="create the database if needed and apply migrations")
    p.add_argument("--migrations-dir", help="override migrations directory (mainly for tests)")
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

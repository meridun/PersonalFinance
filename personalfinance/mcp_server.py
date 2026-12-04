"""Thin MCP wrapper over the engine: a safe subset of the CLI verbs (see ``AGENTS.md``).

Read tools: ``status``, ``owner_list``, ``account_list``, ``account_owner_history``,
``txn_list``, ``import_batch_list``, ``paths`` (no database needed). One write tool:
``import_file``. Migrate, backup, restore, account add / set-owner / unset-owner-change, txn
set-owner, owner add / rename and ``--rebind-account`` stay CLI-only.

* **No business logic here.** Each tool resolves the database exactly as the CLI does with no
  flags (``PF_DB`` / ``PF_CONFIG`` / ``config.toml``) and calls the same engine function.
* **Read tools are read-only, for real.** They open the database through
  :func:`db.open_existing` (URI ``mode=ro``) after the same gate the CLI applies, so a read
  never creates, converts or writes to a database.
* **The write tool is confined.** ``import_file`` only reads a regular file that resolves
  (symlinks and ``..`` resolved) to a path inside the configured inbox directory, opens the
  database read-write only after the same "exists and fully migrated" gate, never rebinds an
  account, and snapshots after an import that inserted rows, as ``pf import`` does (warnings
  are returned in the payload).
* **The ``mcp`` SDK is optional** (``pip install personalfinance[mcp]``). The tool functions
  take a caller-managed connection and import nothing from ``mcp``, so most tests run without
  it; only :func:`build_server` / :func:`main` import it, lazily.

Run it: ``personalfinance-mcp`` (or ``python -m personalfinance.mcp_server``), stdio transport.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from . import __version__, config, db, importer
from . import accounts as _accounts
from . import ledger as _ledger

READ_ONLY_TOOLS = (
    "status", "owner_list", "account_list", "account_owner_history", "txn_list",
    "import_batch_list", "paths",
)
WRITE_TOOLS = ("import_file",)
TOOL_NAMES = READ_ONLY_TOOLS + WRITE_TOOLS


class ToolError(RuntimeError):
    """An expected, friendly tool failure (no database, not migrated, bad config, ...)."""


def _db_path() -> Path:
    try:
        return config.resolve_db_path()
    except config.NoDatabasePath as exc:
        raise ToolError(
            f"{exc} - set PF_DB to the database file, or PF_CONFIG to a config.toml with "
            "[paths].data_dir (see config.example.toml)"
        ) from exc
    except config.ConfigError as exc:
        raise ToolError(str(exc)) from exc


def _connect(*, readonly: bool = True) -> sqlite3.Connection:
    """Same gate as the CLI: never create a database, never touch an un-migrated one."""
    db_path = _db_path()
    try:
        return db.open_existing(db_path, readonly=readonly)
    except (config.ConfigError, db.DbError, sqlite3.Error) as exc:
        raise ToolError(str(exc)) from exc


def status(conn: sqlite3.Connection) -> dict[str, Any]:
    """[read] Schema version and row counts. Mirrors ``pf status --json``."""
    try:
        return db.status(conn)
    except db.DbError as exc:
        raise ToolError(str(exc)) from exc


def owner_list(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """[read] All owners. Mirrors ``pf owner list --json``."""
    try:
        return _accounts.list_owners(conn)
    except db.DbError as exc:
        raise ToolError(str(exc)) from exc


def account_list(conn: sqlite3.Connection, owner: str | None = None) -> list[dict[str, Any]]:
    """[read] All accounts, or one owner's. Mirrors ``pf account list --json``."""
    try:
        return _accounts.list_accounts(conn, owner=owner)
    except (ValueError, db.DbError) as exc:
        raise ToolError(str(exc)) from exc


def account_owner_history(conn: sqlite3.Connection, account: str) -> list[dict[str, Any]]:
    """[read] One account's owners over time. Mirrors ``pf account owner-history --json``."""
    try:
        return _accounts.owner_history(conn, account=account)
    except (ValueError, db.DbError) as exc:
        raise ToolError(str(exc)) from exc


def txn_list(
    conn: sqlite3.Connection,
    account: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 100,
    offset: int = 0,
    owner: str | None = None,
) -> list[dict[str, Any]]:
    """[read] Transactions, newest first. Mirrors ``pf txn list --json``."""
    try:
        return _ledger.list_transactions(
            conn, account=account, owner=owner, since=since, until=until, limit=limit,
            offset=offset,
        )
    except (ValueError, db.DbError) as exc:
        raise ToolError(str(exc)) from exc


def import_batch_list(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """[read] Import batches, newest first. Mirrors ``pf batch list --json``."""
    try:
        return _ledger.list_import_batches(conn)
    except db.DbError as exc:
        raise ToolError(str(exc)) from exc


def paths() -> dict[str, Any]:
    """[read] Where the database, inbox, backups and playbooks are. Mirrors ``pf paths --json``.

    Needs no database (works before ``pf migrate``) and never lists the key file.
    """
    try:
        return config.resolve_paths()
    except config.ConfigError as exc:
        raise ToolError(str(exc)) from exc


_INBOX_HINT ="set PF_INBOX_DIR, or [paths].inbox_dir in the config.toml (see config.example.toml)"


def inbox_file(file: str, inbox_dir: str | Path) -> Path:
    """The real path of ``file`` if it is a regular file inside ``inbox_dir``; else ToolError.

    A relative ``file`` is taken relative to the inbox. Both paths are fully resolved
    (symlinks, junctions and ``..``) before the containment check, so neither a ``..`` path, an
    absolute path elsewhere, nor a link inside the inbox pointing out of it is accepted. A
    missing file, a file outside and a non-file get the same message, so the tool cannot be
    used to probe which paths exist outside the inbox.
    """
    if not isinstance(file, str) or not file.strip():
        raise ToolError("file must be a non-empty file name in the inbox directory")
    try:
        inbox = Path(inbox_dir).resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ToolError(f"inbox directory {inbox_dir} is not usable: {exc}") from exc
    if not inbox.is_dir():
        raise ToolError(f"inbox directory {inbox_dir} is not a directory")
    refusal = ToolError(
        f"refusing {file!r}: not an existing regular file inside the inbox directory"
    )
    candidate = Path(file)
    if not candidate.is_absolute():
        candidate = inbox / candidate
    try:
        real = candidate.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):  # ValueError: e.g. an embedded NUL
        raise refusal from None
    if real == inbox or not real.is_relative_to(inbox) or not real.is_file():
        raise refusal
    return real


def import_file(file: str, account: str, dry_run: bool = False) -> dict[str, Any]:
    """[write] Import one statement file from the inbox. Mirrors ``pf import --json``.

    Never rebinds an account (that is the CLI-only ``--rebind-account``). After an import that
    inserted rows it snapshots like the CLI; problems with that are listed in ``warnings``.
    """
    try:
        inbox_dir = config.resolve_inbox_dir()
    except config.NoInboxDir as exc:
        raise ToolError(f"{exc} - {_INBOX_HINT}") from exc
    except config.ConfigError as exc:
        raise ToolError(str(exc)) from exc
    path = inbox_file(file, inbox_dir)
    db_path = _db_path()
    conn = _connect(readonly=False)
    try:
        result = importer.import_ofx(conn, path, account=account,
                                     key_path=importer.key_path_for(db_path),
                                     dry_run=bool(dry_run))
    except (ValueError, OSError, db.DbError, sqlite3.Error) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        conn.close()
    result["snapshot"], result["warnings"] = None, []
    if result["status"] == "imported" and result["counts"]["new"] > 0:
        result["snapshot"], result["warnings"] = importer.snapshot_after_import(db_path)
    return result


def build_server():
    """The FastMCP server with every tool registered under its public name."""
    try:
        from mcp.server.fastmcp import FastMCP
    except ModuleNotFoundError as exc:
        raise SystemExit(
            "error: the MCP server needs the optional `mcp` SDK - install with "
            "`pip install personalfinance[mcp]` (or `pip install mcp`)."
        ) from exc

    server = FastMCP("personalfinance")
    # FastMCP takes no version argument; without this the SDK's own version is advertised.
    server._mcp_server.version = __version__

    def _run(fn):
        conn = _connect()
        try:
            return fn(conn)
        finally:
            conn.close()

    ro = {"readOnlyHint": True}

    @server.tool(name="status", annotations=ro)
    def status_tool() -> dict:
        return _run(status)

    @server.tool(name="owner_list", annotations=ro)
    def owner_list_tool() -> list[dict]:
        """Owners (whose money an account holds), with account counts; one is the default."""
        return _run(owner_list)

    @server.tool(name="account_list", annotations=ro)
    def account_list_tool(owner: str | None = None) -> list[dict]:
        """Accounts with their owner; pass owner (a name) to list only that owner's."""
        return _run(lambda conn: account_list(conn, owner))

    @server.tool(name="account_owner_history", annotations=ro)
    def account_owner_history_tool(account: str) -> list[dict]:
        """One account's owners over time, oldest first: effective_from (null for the
        initial period, i.e. from the beginning) and owner. A transaction posted on a change
        date belongs to the new owner."""
        return _run(lambda conn: account_owner_history(conn, account))

    @server.tool(name="txn_list", annotations=ro)
    def txn_list_tool(
        account: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 100,
        offset: int = 0,
        owner: str | None = None,
    ) -> list[dict]:
        """Ledger transactions, newest first; amounts are integer minor units (cents).
        Each row names its account and its owner (the account's owner on the posting date,
        unless owner_overridden is true); filter by either."""
        return _run(lambda conn: txn_list(conn, account, since, until, limit, offset, owner))

    @server.tool(name="import_batch_list", annotations=ro)
    def import_batch_list_tool() -> list[dict]:
        """Imported statement files, newest first, with their transaction counts."""
        return _run(import_batch_list)

    @server.tool(name="paths", annotations=ro)
    def paths_tool() -> dict:
        """Resolved locations of the database, inbox, backup and playbooks directories, each
        with whether it exists (path null when not configured). Opens no database."""
        return paths()

    @server.tool(name="import_file", annotations={"readOnlyHint": False,
                                                  "destructiveHint": False,
                                                  "idempotentHint": True})
    def import_file_tool(file: str, account: str, dry_run: bool = False) -> dict:
        """Import one OFX/QFX statement file from the inbox directory into a named account.

        Run with dry_run=true first and show the owner the counts. Conflicts are reported,
        never resolved; report them to the owner verbatim.
        """
        return import_file(file, account, dry_run)

    return server


def main() -> None:  # pragma: no cover - stdio entry point
    build_server().run()


if __name__ == "__main__":  # pragma: no cover
    main()

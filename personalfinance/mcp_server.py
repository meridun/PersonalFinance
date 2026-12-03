"""Thin MCP wrapper over the engine. Read-only for now: ``status`` and ``account_list``.

* **No business logic here.** Each tool resolves the database exactly as the CLI does with no
  flags (``PF_DB`` / ``PF_CONFIG`` / ``config.toml``) and calls the same engine function.
* **Read-only, for real.** Tools open the database through :func:`db.open_existing` (URI
  ``mode=ro``) after the same gate the CLI applies, so a tool call never creates, converts or
  writes to a database.
* **The ``mcp`` SDK is optional** (``pip install personalfinance[mcp]``). The tool functions
  take a caller-managed connection and import nothing from ``mcp``, so most tests run without
  it; only :func:`build_server` / :func:`main` import it, lazily.

Run it: ``personalfinance-mcp`` (or ``python -m personalfinance.mcp_server``), stdio transport.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from . import __version__, config, db
from . import accounts as _accounts

READ_ONLY_TOOLS = ("status", "account_list")
TOOL_NAMES = READ_ONLY_TOOLS


class ToolError(RuntimeError):
    """An expected, friendly tool failure (no database, not migrated, bad config, ...)."""


def _connect() -> sqlite3.Connection:
    """Same gate as the CLI: never create a database, never touch an un-migrated one."""
    try:
        return db.open_existing(config.resolve_db_path())
    except config.NoDatabasePath as exc:
        raise ToolError(
            f"{exc} - set PF_DB to the database file, or PF_CONFIG to a config.toml with "
            "[paths].data_dir (see config.example.toml)"
        ) from exc
    except (config.ConfigError, db.DbError, sqlite3.Error) as exc:
        raise ToolError(str(exc)) from exc


def status(conn: sqlite3.Connection) -> dict[str, Any]:
    """[read] Schema version and row counts. Mirrors ``pf status --json``."""
    try:
        return db.status(conn)
    except db.DbError as exc:
        raise ToolError(str(exc)) from exc


def account_list(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """[read] All accounts. Mirrors ``pf account list --json``."""
    try:
        return _accounts.list_accounts(conn)
    except db.DbError as exc:
        raise ToolError(str(exc)) from exc


def build_server():
    """The FastMCP server with every tool registered under its public name, read-only."""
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

    @server.tool(name="account_list", annotations=ro)
    def account_list_tool() -> list[dict]:
        return _run(account_list)

    return server


def main() -> None:  # pragma: no cover - stdio entry point
    build_server().run()


if __name__ == "__main__":  # pragma: no cover
    main()

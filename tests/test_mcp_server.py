"""MCP wrapper tool functions (connection-injected; the `mcp` SDK is not needed)."""

import pytest

from personalfinance import accounts, db, mcp_server


def test_tools_mirror_engine(conn):
    accounts.add_account(conn, name="A", type="savings")
    assert mcp_server.status(conn) == db.status(conn)
    assert mcp_server.account_list(conn) == accounts.list_accounts(conn)


def test_tool_names():
    assert set(mcp_server.TOOL_NAMES) == {"status", "account_list"}


def test_connect_refuses_missing_db(tmp_path, monkeypatch):
    missing = tmp_path / "nope.db"
    monkeypatch.setenv("PF_DB", str(missing))
    with pytest.raises(mcp_server.ToolError, match="no database"):
        mcp_server._connect()
    assert not missing.exists()


def test_connect_unconfigured_is_tool_error():
    with pytest.raises(mcp_server.ToolError, match="PF_DB"):
        mcp_server._connect()

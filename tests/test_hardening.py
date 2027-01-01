"""Regression tests for the verifier's findings on the initial scaffold.

Grouped by finding: (1) real dates only, (2) STRICT typing of money, (3) read paths never
write, (4) half-migrated databases, (5) blank names, (6) friendly errors instead of
tracebacks, (7) currency format, config edge cases, MCP wording, fixture ignore rules.
"""

import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from personalfinance import cli, config, db, mcp_server

NOW = "2026-01-01T00:00:00+00:00"
REPO = Path(__file__).resolve().parent.parent


def run(capsys, *argv):
    rc = cli.main([str(a) for a in argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


@pytest.fixture()
def migrated(capsys, db_path):
    assert run(capsys, "--db", db_path, "migrate")[0] == 0
    return db_path


def _account(conn, name="A", **cols):
    fields = {"name": name, "type": "checking", "owner_id": 1, "created_at": NOW, **cols}
    keys = ", ".join(fields)
    marks = ", ".join("?" for _ in fields)
    return conn.execute(f"INSERT INTO account ({keys}) VALUES ({marks})", tuple(fields.values()))


def _txn(conn, account_id, amount, posted_on="2026-01-15", key="k"):
    return conn.execute(
        "INSERT INTO txn (account_id, posted_on, amount_minor, dedup_key, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (account_id, posted_on, amount, key, NOW),
    )


def _plain_sqlite(path):
    """A real SQLite file in rollback-journal mode that is not a PersonalFinance DB."""
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE other (x)")
    raw.commit()
    raw.close()
    return path


def _inspect(path):
    raw = sqlite3.connect(path)
    try:
        mode = raw.execute("PRAGMA journal_mode").fetchone()[0]
        tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        raw.close()
    return mode, tables


# --- (1) impossible dates -------------------------------------------------------------

@pytest.mark.parametrize("bad", ["2024-13-45", "2024-02-30", "2023-02-29"])
def test_schema_rejects_impossible_dates(conn, bad):
    _account(conn)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        _txn(conn, 1, 100, posted_on=bad)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        _account(conn, "B", opened_on=bad)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        _account(conn, "C", closed_on=bad)


def test_leap_day_accepted(conn):
    _account(conn, opened_on="2024-02-29")
    _txn(conn, 1, 100, posted_on="2024-02-29")


def test_cli_rejects_impossible_date_friendly(capsys, migrated):
    rc, _, err = run(capsys, "--db", migrated, "account", "add", "--name", "A",
                     "--type", "cash", "--opened", "2024-13-45")
    assert rc == 1 and err.startswith("error:") and "2024-13-45" in err


# --- (2) money typing -------------------------------------------------------------------

def test_all_tables_are_strict(conn):
    strict = {r["name"]: r["strict"] for r in conn.execute("PRAGMA table_list")
              if r["schema"] == "main" and not r["name"].startswith("sqlite_")}
    for table in db.CORE_TABLES:
        assert strict[table] == 1, table


@pytest.mark.parametrize("bad", [12.5, "12.5", "abc", b"\x01"])
def test_amount_rejects_lossy_float_text_blob(conn, bad):
    _account(conn)
    with pytest.raises(sqlite3.IntegrityError):
        _txn(conn, 1, bad)


@pytest.mark.parametrize("lossless", [12.0, "12"])
def test_amount_lossless_values_stored_as_exact_integer(conn, lossless):
    # STRICT INTEGER converts a lossless 12.0 / '12' to the integer 12; nothing but an
    # exact integer is ever stored.
    _account(conn)
    _txn(conn, 1, lossless)
    assert tuple(conn.execute("SELECT amount_minor, typeof(amount_minor) FROM txn").fetchone()) \
        == (12, "integer")


# --- (3) read paths never write ---------------------------------------------------------

@pytest.mark.parametrize("argv", [["status"], ["account", "list"]])
def test_read_commands_leave_foreign_file_untouched(capsys, tmp_path, argv):
    path = _plain_sqlite(tmp_path / "plain.db")
    before = _inspect(path)
    rc, _, err = run(capsys, "--db", path, *argv)
    assert rc == 1 and err.startswith("error:")
    assert _inspect(path) == before == ("delete", {"other"})


def test_mcp_tools_leave_foreign_file_untouched(tmp_path, monkeypatch):
    path = _plain_sqlite(tmp_path / "plain.db")
    monkeypatch.setenv("PF_DB", str(path))
    with pytest.raises(mcp_server.ToolError):
        mcp_server._connect()
    assert _inspect(path) == ("delete", {"other"})


def test_read_connection_is_read_only(migrated):
    conn = db.connect_readonly(migrated)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("CREATE TABLE x (y)")
    finally:
        conn.close()


# --- (4) half-migrated database --------------------------------------------------------

@pytest.fixture()
def half_migrated(tmp_path):
    path = tmp_path / "half.db"
    raw = sqlite3.connect(path)
    raw.executescript((db.DEFAULT_MIGRATIONS_DIR / "001_init.sql").read_text(encoding="utf-8"))
    raw.close()
    return path


def test_status_fails_on_half_migrated(capsys, half_migrated):
    rc, _, err = run(capsys, "--db", half_migrated, "status")
    assert rc == 1 and "schema_migrations" in err


def test_migrate_fails_cleanly_on_half_migrated(capsys, half_migrated):
    rc, _, err = run(capsys, "--db", half_migrated, "migrate")
    assert rc == 1 and err.startswith("error:") and "Traceback" not in err


def test_pending_migration_means_not_migrated(migrated, tmp_path):
    migs = tmp_path / "migs"
    migs.mkdir()
    shutil.copy(db.DEFAULT_MIGRATIONS_DIR / "001_init.sql", migs)
    (migs / "002_more.sql").write_text("CREATE TABLE more (x INTEGER) STRICT;", encoding="utf-8")
    conn = db.connect_readonly(migrated)
    try:
        assert db.is_migrated(conn)
        assert not db.is_migrated(conn, migs)
    finally:
        conn.close()


# --- (5) blank names -------------------------------------------------------------------

@pytest.mark.parametrize("table,sql", [
    ("account", "INSERT INTO account (name, type, owner_id, created_at) "
                "VALUES ('  ', 'cash', 1, 'x')"),
    ("institution", "INSERT INTO institution (name, created_at) VALUES ('', 'x')"),
    ("category", "INSERT INTO category (name, kind) VALUES (' ', 'expense')"),
])
def test_schema_rejects_blank_names(conn, table, sql):
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        conn.execute(sql)


def test_cli_trims_and_rejects_blank_names(capsys, migrated):
    rc, _, err = run(capsys, "--db", migrated, "account", "add", "--name", "   ", "--type", "cash")
    assert rc == 1 and err.startswith("error:")
    rc, _, err = run(capsys, "--db", migrated, "account", "add", "--name", "A", "--type", "cash",
                     "--institution", "  ")
    assert rc == 1 and err.startswith("error:")
    rc, _, _ = run(capsys, "--db", migrated, "account", "add", "--name", "  Checking  ",
                   "--type", "checking", "--institution", " Example Bank ")
    assert rc == 0
    conn = db.connect_readonly(migrated)
    try:
        row = conn.execute("SELECT a.name, i.name FROM account a JOIN institution i "
                           "USING (institution_id)").fetchone()
    finally:
        conn.close()
    assert tuple(row) == ("Checking", "Example Bank")


# --- (6) friendly errors, never tracebacks ---------------------------------------------

def _not_sqlite(tmp_path):
    path = tmp_path / "notes.db"
    path.write_text("this is not a database, just text that is long enough" * 4)
    return path


@pytest.mark.parametrize("argv", [["status"], ["account", "list"], ["migrate"]])
def test_non_sqlite_file(capsys, tmp_path, argv):
    path = _not_sqlite(tmp_path)
    before = path.read_bytes()
    rc, _, err = run(capsys, "--db", path, *argv)
    assert rc == 1 and err.startswith("error:")
    assert path.read_bytes() == before


@pytest.mark.parametrize("text", ["[paths\ndata_dir = 'x'", "paths = 'x'\n",
                                  "[paths]\ndata_dir = 5\n"])
def test_bad_config_is_friendly(capsys, tmp_path, text):
    cfg = tmp_path / "c.toml"
    cfg.write_text(text, encoding="utf-8")
    rc, _, err = run(capsys, "--config", cfg, "status")
    assert rc == 1 and err.startswith("error:")


def test_failed_migration_is_friendly(capsys, tmp_path, db_path):
    migs = tmp_path / "migs"
    migs.mkdir()
    (migs / "001_bad.sql").write_text("NOT SQL;", encoding="utf-8")
    rc, _, err = run(capsys, "--db", db_path, "migrate", "--migrations-dir", migs)
    assert rc == 1 and err.startswith("error:") and "001_bad.sql" in err


@pytest.mark.parametrize("currency", ["us", "U1D", "USDX", ""])
def test_bad_currency_is_friendly(capsys, migrated, currency):
    rc, _, err = run(capsys, "--db", migrated, "account", "add", "--name", "A",
                     "--type", "cash", "--currency", currency)
    assert rc == 1 and err.startswith("error:")


# --- (7) nits ---------------------------------------------------------------------------

def test_schema_currency_must_be_three_uppercase_letters(conn):
    for bad in ("usd", "U1D", "US "):
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            _account(conn, bad, currency=bad)


def test_cli_uppercases_currency(capsys, migrated):
    rc, _, _ = run(capsys, "--db", migrated, "account", "add", "--name", "A", "--type", "cash",
                   "--currency", "eur")
    assert rc == 0
    rc, out, _ = run(capsys, "--db", migrated, "account", "list")
    assert "EUR" in out


def test_explicit_config_path_must_exist(tmp_path, monkeypatch):
    with pytest.raises(config.ConfigError, match="not found"):
        config.resolve_db_path(None, str(tmp_path / "missing.toml"))
    monkeypatch.setenv("PF_CONFIG", str(tmp_path / "missing.toml"))
    with pytest.raises(config.ConfigError, match="not found"):
        config.resolve_db_path()


def test_relative_data_dir_resolves_against_config_dir(tmp_path):
    cfgdir = tmp_path / "cfg"
    cfgdir.mkdir()
    (cfgdir / "c.toml").write_text("[paths]\ndata_dir = 'data'\n", encoding="utf-8")
    got = config.resolve_db_path(None, str(cfgdir / "c.toml"))
    assert got == cfgdir / "data" / "personalfinance.db"


def test_mcp_error_text_has_no_cli_flags():
    with pytest.raises(mcp_server.ToolError) as info:
        mcp_server._connect()
    msg = str(info.value)
    assert "--db" not in msg and "PF_DB" in msg and "PF_CONFIG" in msg


def test_cli_error_text_mentions_db_flag(capsys):
    rc, _, err = run(capsys, "status")
    assert rc == 1 and "--db" in err


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
@pytest.mark.parametrize("path,ignored", [
    ("tests/fixtures/sample.csv", False),
    ("tests/fixtures/sub/sample.ofx", False),
    ("tests/fixtures/scratch.db", True),
    ("tests/fixtures/sub/scratch.sqlite3", True),
    ("tests/fixtures/scratch.db-wal", True),
    ("tests/fixtures/config.toml", True),
    ("personalfinance.key", True),
    ("tests/fixtures/personalfinance.key", True),
    ("tests/fixtures/__pycache__/x.pyc", True),
])
def test_fixture_allow_list(path, ignored):
    # `git check-ignore` exits 0 when the path is ignored, 1 when it is not.
    res = subprocess.run(["git", "check-ignore", "-q", "--no-index", path], cwd=REPO)
    assert (res.returncode == 0) == ignored


def test_tool_registry_canonical_pin():
    # Canonical MCP tool pin: the one literal list of tool names in the tests. Adding,
    # removing or reclassifying a tool must fail here until this pin is updated on purpose.
    # Needs no `mcp` SDK; every other test reads the mcp_server constants.
    assert set(mcp_server.READ_ONLY_TOOLS) == {
        "status", "owner_list", "account_list", "account_owner_history", "category_list",
        "txn_list", "txn_count", "import_batch_list", "import_batch_lookup", "transfer_candidates",
        "transfer_list", "report_spending", "report_cashflow", "report_owner_ledger", "paths",
        "tag_list", "report_net_worth", "balance_lookup", "txn_lookup", "charge_list",
        "charge_candidates", "check_extraction"}
    assert mcp_server.WRITE_TOOLS == ("import_file", "import_extraction", "categorize",
                                      "txn_set_category", "import_batch_record_filed",
                                      "txn_set_tags", "balance_record_filed",
                                      "txn_set_note", "txn_split", "txn_record_filed",
                                      "txn_record_order", "charge_record", "charge_update",
                                      "charge_split", "charge_record_filed",
                                      "charge_record_order", "charge_match")
    assert mcp_server.TOOL_NAMES == mcp_server.READ_ONLY_TOOLS + mcp_server.WRITE_TOOLS
    assert len(set(mcp_server.TOOL_NAMES)) == len(mcp_server.TOOL_NAMES)


def test_build_server_registers_exactly_the_declared_tools():
    pytest.importorskip("mcp.server.fastmcp")
    import asyncio

    server = mcp_server.build_server()
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    assert sorted(tools) == sorted(mcp_server.TOOL_NAMES)
    assert all(tools[name].annotations.readOnlyHint is True
               for name in mcp_server.READ_ONLY_TOOLS)
    assert "paths" in mcp_server.READ_ONLY_TOOLS
    assert tools["paths"].annotations.readOnlyHint is True
    assert tools["paths"].inputSchema.get("properties", {}) == {}
    assert all(tools[name].annotations.readOnlyHint is False
               for name in mcp_server.WRITE_TOOLS)
    # --rebind-account is a human-only CLI decision: never exposed to an agent; a CSV profile
    # is chosen by name only, never by file path.
    assert set(tools["import_file"].inputSchema["properties"]) == {
        "file", "account", "dry_run", "profile"}
    # An agent extraction names its document (inbox-confined, only hashed) and carries the
    # rows and totals as arguments: no path, rebind, rules or key parameter.
    assert set(tools["import_extraction"].inputSchema["properties"]) == {
        "document", "account", "rows", "dry_run", "currency", "period_start", "period_end",
        "opening_balance", "closing_balance", "period_total", "market_value"}
    # Checking an extraction takes the account, rows and totals only: no document, path or
    # dry-run parameter, since it reads no file and never writes.
    assert set(tools["check_extraction"].inputSchema["properties"]) == {
        "account", "rows", "currency", "period_start", "period_end", "opening_balance",
        "closing_balance", "period_total", "market_value"}
    # A FilingCabinet reference is recorded and looked up by batch id and sha256 only (the
    # lookup may add an account name to choose among batches sharing a document): no file or
    # path parameter, so the tools never read, move or delete an inbox file.
    assert set(tools["import_batch_record_filed"].inputSchema["properties"]) == {
        "batch_id", "sha256"}
    assert set(tools["import_batch_lookup"].inputSchema["properties"]) == {
        "batch_id", "sha256", "account"}
    # A balance's FilingCabinet reference is attached and looked up by names, a date, a
    # source, a sha256 and a note only; detaching one stays CLI-only.
    assert set(tools["balance_record_filed"].inputSchema["properties"]) == {
        "account", "as_of", "source", "sha256", "note"}
    assert set(tools["balance_lookup"].inputSchema["properties"]) == {"sha256"}
    # A transaction's receipt takes its id, a sha256 and a note only; detaching stays CLI-only.
    assert set(tools["txn_record_filed"].inputSchema["properties"]) == {
        "txn_id", "sha256", "note"}
    assert set(tools["txn_lookup"].inputSchema["properties"]) == {"sha256", "source", "order"}
    # A retailer order takes the transaction id, a source name and the order id only: no note,
    # no order contents; detaching stays CLI-only.
    assert set(tools["txn_record_order"].inputSchema["properties"]) == {
        "txn_id", "source", "order"}
    # Owners are read-only over MCP: listing, owner history, filtering and read-only owner
    # reporting, never adding, renaming, reassigning, owner changes or overrides (those stay
    # CLI-only, like account add).
    assert tools["owner_list"].inputSchema.get("properties", {}) == {}
    assert set(tools["account_list"].inputSchema["properties"]) == {"owner"}
    assert set(tools["txn_list"].inputSchema["properties"]) == {
        "account", "owner", "since", "until", "limit", "offset", "uncategorized", "category",
        "include_children", "tag", "has_note", "has_parts", "has_receipt", "has_order"}
    assert set(tools["txn_count"].inputSchema["properties"]) == {
        "account", "owner", "since", "until", "uncategorized", "category", "include_children",
        "tag", "has_note", "has_parts", "has_receipt", "has_order"}
    assert set(tools["account_owner_history"].inputSchema["properties"]) == {"account"}
    assert not any("owner" in name and name not in (
        "owner_list", "account_owner_history", "report_owner_ledger") for name in tools)
    # Reports are read-only and their parameters are pinned, so an owner-named report tool
    # cannot grow a write path unnoticed.
    report_params = {"owner", "month", "from_date", "to_date"}
    assert set(tools["report_owner_ledger"].inputSchema["properties"]) == report_params
    assert set(tools["report_cashflow"].inputSchema["properties"]) == report_params | {
        "by", "tag"}
    assert set(tools["report_spending"].inputSchema["properties"]) == report_params | {
        "by", "tag"}
    assert set(tools["report_net_worth"].inputSchema["properties"]) == {
        "as_of", "every", "from_date", "owner", "household", "stale_days"}
    assert {"report_spending", "report_cashflow", "report_owner_ledger",
            "report_net_worth"} <= set(mcp_server.READ_ONLY_TOOLS)
    # Categories: listing, filtering, applying the owner's rules and per-transaction
    # assignment; adding and renaming categories stays CLI-only, and no tool takes a rules path.
    assert tools["category_list"].inputSchema.get("properties", {}) == {}
    assert set(tools["categorize"].inputSchema["properties"]) == {
        "dry_run", "account", "since", "until"}
    assert set(tools["txn_set_category"].inputSchema["properties"]) == {"txn_ids", "category"}
    assert tools["txn_set_category"].inputSchema["required"] == ["txn_ids"]
    assert not any("categor" in name and name not in (
        "category_list", "categorize", "txn_set_category") for name in tools)
    # Tags: listing, filtering and per-transaction set/clear; adding and renaming tags stays
    # CLI-only, so no tag-creating tool can appear unnoticed.
    assert tools["tag_list"].inputSchema.get("properties", {}) == {}
    assert set(tools["txn_set_tags"].inputSchema["properties"]) == {"txn_ids", "add", "remove"}
    assert tools["txn_set_tags"].inputSchema["required"] == ["txn_ids"]
    assert not any("tag" in name and name not in ("tag_list", "txn_set_tags")
                   for name in tools)
    assert not any("rule" in prop for tool in tools.values()
                   for prop in tool.inputSchema.get("properties", {}))

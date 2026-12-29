"""MCP wrapper tool functions (connection-injected; the `mcp` SDK is not needed)."""

import inspect
import os
import shutil
import sqlite3
from pathlib import Path

import pytest
from conftest import FAKE_ACCTID, FAKE_BANKID

from personalfinance import accounts, backup, db, ledger, mcp_server

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def test_tools_mirror_engine(conn):
    accounts.add_account(conn, name="A", type="savings")
    assert mcp_server.status(conn) == db.status(conn)
    assert mcp_server.account_list(conn) == accounts.list_accounts(conn)


def test_connect_refuses_missing_db(tmp_path, monkeypatch):
    missing = tmp_path / "nope.db"
    monkeypatch.setenv("PF_DB", str(missing))
    with pytest.raises(mcp_server.ToolError, match="no database"):
        mcp_server._connect()
    assert not missing.exists()


def test_connect_unconfigured_is_tool_error():
    with pytest.raises(mcp_server.ToolError, match="PF_DB"):
        mcp_server._connect()


# --- read tools -----------------------------------------------------------------------------

@pytest.fixture()
def live(tmp_path, monkeypatch):
    """A migrated database with a Checking account, wired up through PF_DB / PF_INBOX_DIR."""
    db_path = tmp_path / "data" / "pf.db"
    conn = db.connect(db_path)
    db.migrate(conn)
    accounts.add_account(conn, name="Checking", type="checking")
    conn.close()
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    shutil.copyfile(FIXTURES / "bank_v1_cp1252.ofx", inbox / "jan.ofx")
    monkeypatch.setenv("PF_DB", str(db_path))
    monkeypatch.setenv("PF_INBOX_DIR", str(inbox))
    return db_path, inbox


def _txn_count(db_path):
    conn = db.connect_readonly(db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM txn").fetchone()[0]
    finally:
        conn.close()


def test_read_tools_mirror_engine_on_a_read_only_connection(live):
    db_path, inbox = live
    mcp_server.import_file("jan.ofx", "Checking")
    conn = mcp_server._connect()
    try:
        assert mcp_server.txn_list(conn) == ledger.list_transactions(conn)
        assert mcp_server.txn_list(conn, "Checking", "2026-01-10", None, 1, 0) == \
            ledger.list_transactions(conn, account="Checking", since="2026-01-10", limit=1)
        assert mcp_server.import_batch_list(conn) == ledger.list_import_batches(conn)
        # The connection the read tools get cannot write.
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM txn")
    finally:
        conn.close()
    assert _txn_count(db_path) == 3


def test_txn_list_bad_arguments_are_tool_errors(conn):
    with pytest.raises(mcp_server.ToolError, match="limit"):
        mcp_server.txn_list(conn, limit=0)
    with pytest.raises(mcp_server.ToolError, match="since"):
        mcp_server.txn_list(conn, since="yesterday")


def test_txn_count_mirrors_engine(live):
    mcp_server.import_file("jan.ofx", "Checking")
    conn = mcp_server._connect()
    try:
        assert mcp_server.txn_count(conn) == {"total": ledger.count_transactions(conn)} \
            == {"total": 3}
        assert mcp_server.txn_count(conn, "Checking", "2026-01-10") == {
            "total": ledger.count_transactions(conn, account="Checking", since="2026-01-10")}
        assert mcp_server.txn_count(conn, uncategorized=True) == {"total": 3}
        with pytest.raises(mcp_server.ToolError, match="since"):
            mcp_server.txn_count(conn, since="yesterday")
        with pytest.raises(mcp_server.ToolError, match="uncategorized"):
            mcp_server.txn_count(conn, uncategorized="yes")
        with pytest.raises(mcp_server.ToolError, match="no account"):
            mcp_server.txn_count(conn, account="Nope")
    finally:
        conn.close()


def test_txn_list_description_points_at_txn_count():
    pytest.importorskip("mcp.server.fastmcp")
    import asyncio
    tools = {t.name: t for t in asyncio.run(mcp_server.build_server().list_tools())}
    assert "txn_count" in tools["txn_list"].description
    assert "100" in tools["txn_list"].description


# --- import_file: inbox confinement ---------------------------------------------------------

def test_inbox_file_accepts_files_inside(tmp_path):
    inbox = tmp_path / "inbox"
    (inbox / "sub").mkdir(parents=True)
    (inbox / "a.ofx").write_text("x")
    (inbox / "sub" / "b.ofx").write_text("x")
    assert mcp_server.inbox_file("a.ofx", inbox) == (inbox / "a.ofx").resolve()
    assert mcp_server.inbox_file("sub/b.ofx", inbox) == (inbox / "sub" / "b.ofx").resolve()
    assert mcp_server.inbox_file(str(inbox / "a.ofx"), inbox) == (inbox / "a.ofx").resolve()
    assert mcp_server.inbox_file("sub/../a.ofx", inbox) == (inbox / "a.ofx").resolve()


@pytest.mark.parametrize("file", [
    "../outside.ofx",
    "..\\outside.ofx",
    "sub/../../outside.ofx",
    "OUTSIDE_ABS",       # replaced by an absolute path outside the inbox
    ".",
    "sub",
    "",
    "missing.ofx",
    "a\x00.ofx",
    "C:outside.ofx",     # Windows drive-relative path
    "/outside.ofx",       # root of the current drive
])
def test_inbox_file_refuses_everything_else(tmp_path, file):
    inbox = tmp_path / "inbox"
    (inbox / "sub").mkdir(parents=True)
    (tmp_path / "outside.ofx").write_text("x")
    if file == "OUTSIDE_ABS":
        file = str(tmp_path / "outside.ofx")
    # One message for missing, outside and non-file paths: no existence oracle.
    with pytest.raises(mcp_server.ToolError,
                       match="non-empty" if file == "" else "inside the inbox directory"):
        mcp_server.inbox_file(file, inbox)


def test_inbox_file_refuses_a_link_out_of_the_inbox(tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    target = tmp_path / "secret.ofx"
    target.write_text("x")
    link = inbox / "link.ofx"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlinks here (Windows without developer mode)")
    with pytest.raises(mcp_server.ToolError, match="inside the inbox directory"):
        mcp_server.inbox_file("link.ofx", inbox)


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are Windows-only")
def test_inbox_file_refuses_a_junction_out_of_the_inbox(tmp_path):
    import _winapi

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.ofx").write_text("x")
    _winapi.CreateJunction(str(outside), str(inbox / "jn"))  # needs no special privilege
    with pytest.raises(mcp_server.ToolError, match="inside the inbox directory"):
        mcp_server.inbox_file("jn/secret.ofx", inbox)


def test_inbox_file_refuses_a_missing_inbox(tmp_path):
    with pytest.raises(mcp_server.ToolError, match="inbox directory"):
        mcp_server.inbox_file("a.ofx", tmp_path / "nope")


# --- import_file: behaviour -----------------------------------------------------------------

def test_import_file_needs_a_configured_inbox(live, monkeypatch):
    monkeypatch.delenv("PF_INBOX_DIR")
    with pytest.raises(mcp_server.ToolError) as info:
        mcp_server.import_file("jan.ofx", "Checking")
    msg = str(info.value)
    assert "inbox_dir" in msg and "PF_INBOX_DIR" in msg and "--" not in msg


def test_import_file_refuses_outside_paths_and_writes_nothing(live, tmp_path):
    db_path, inbox = live
    outside = tmp_path / "elsewhere.ofx"
    shutil.copyfile(FIXTURES / "bank_v1_cp1252.ofx", outside)
    for file in (str(outside), "../elsewhere.ofx", str(inbox / ".." / "elsewhere.ofx")):
        with pytest.raises(mcp_server.ToolError, match="inside the inbox directory"):
            mcp_server.import_file(file, "Checking")
    assert _txn_count(db_path) == 0


def test_import_file_dry_run_then_import(live):
    db_path, _ = live
    key = db_path.parent / "personalfinance.key"
    dry = mcp_server.import_file("jan.ofx", "Checking", dry_run=True)
    assert dry["status"] == "dry_run" and dry["counts"]["new"] == 3
    assert dry["snapshot"] is None and dry["warnings"] == []
    assert _txn_count(db_path) == 0 and not key.exists()
    result = mcp_server.import_file("jan.ofx", "Checking")
    assert key.is_file() and key.read_text("ascii").strip() not in repr(result)
    assert result["status"] == "imported" and result["counts"]["new"] == 3
    assert result["snapshot"] is None
    assert result["warnings"] and "no snapshot taken" in result["warnings"][0]
    assert _txn_count(db_path) == 3
    again = mcp_server.import_file("jan.ofx", "Checking")
    assert again["status"] == "already_imported" and again["warnings"] == []
    text = repr([dry, result, again])
    assert FAKE_ACCTID not in text and FAKE_BANKID not in text


def test_import_file_snapshots_when_backup_dir_configured(live, tmp_path, monkeypatch):
    bdir = tmp_path / "backups"
    monkeypatch.setenv("PF_BACKUP_DIR", str(bdir))
    result = mcp_server.import_file("jan.ofx", "Checking")
    assert result["warnings"] == []
    assert result["snapshot"] == str(backup.list_snapshots(bdir)[0])


def test_import_file_engine_refusals_are_tool_errors(live):
    db_path, inbox = live
    (inbox / "notes.ofx").write_text("not a statement", encoding="utf-8")
    with pytest.raises(mcp_server.ToolError, match="not an OFX file"):
        mcp_server.import_file("notes.ofx", "Checking")
    with pytest.raises(mcp_server.ToolError, match="no account named"):
        mcp_server.import_file("jan.ofx", "Nope")
    assert _txn_count(db_path) == 0


def test_import_file_never_rebinds(live):
    _, inbox = live
    assert "rebind_account" not in inspect.signature(mcp_server.import_file).parameters
    mcp_server.import_file("jan.ofx", "Checking")
    text = (FIXTURES / "bank_v1_cp1252.ofx").read_bytes().replace(
        b"<ACCTID>" + FAKE_ACCTID.encode(), b"<ACCTID>00005555666677").replace(
        b"SYN-B-", b"SYN-R-")
    (inbox / "reissued.ofx").write_bytes(text)
    with pytest.raises(mcp_server.ToolError, match="bound to a different") as info:
        mcp_server.import_file("reissued.ofx", "Checking")
    assert "00005555666677" not in str(info.value)


def test_import_file_respects_the_migration_gate(tmp_path, monkeypatch):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    shutil.copyfile(FIXTURES / "bank_v1_cp1252.ofx", inbox / "jan.ofx")
    missing = tmp_path / "nope.db"
    monkeypatch.setenv("PF_DB", str(missing))
    monkeypatch.setenv("PF_INBOX_DIR", str(inbox))
    with pytest.raises(mcp_server.ToolError, match="no database"):
        mcp_server.import_file("jan.ofx", "Checking")
    assert not missing.exists()


def test_import_file_with_lost_key_is_always_refused(live):
    db_path, inbox = live
    mcp_server.import_file("jan.ofx", "Checking")
    (db_path.parent / "personalfinance.key").unlink()
    shutil.copyfile(FIXTURES / "card_v1.qfx", inbox / "card.qfx")
    conn = db.connect(db_path)
    accounts.add_account(conn, name="Card", type="credit_card")
    conn.close()
    for dry_run in (True, False):  # even into an unbound account; there is no rebind here
        with pytest.raises(mcp_server.ToolError, match="missing although accounts"):
            mcp_server.import_file("card.qfx", "Card", dry_run=dry_run)
    assert not (db_path.parent / "personalfinance.key").exists()
    assert _txn_count(db_path) == 3


# --- paths ----------------------------------------------------------------------------------

def test_paths_needs_no_database(tmp_path, monkeypatch):
    missing = tmp_path / "nope.db"
    monkeypatch.setenv("PF_DB", str(missing))
    monkeypatch.setenv("PF_PLAYBOOKS_DIR", str(tmp_path))
    got = mcp_server.paths()
    assert got["db"] == {"path": str(missing), "exists": False}
    assert got["playbooks_dir"] == {"path": str(tmp_path), "exists": True}
    assert got["inbox_dir"] == got["documents_dir"] == got["backup_dir"] == {
        "path": None, "exists": False}
    assert got["rules_file"] == {"path": None, "exists": False}
    assert not missing.exists()


def test_paths_never_lists_the_key_or_database_contents(live):
    db_path, inbox = live
    mcp_server.import_file("jan.ofx", "Checking")
    key = (db_path.parent / "personalfinance.key").read_text("ascii").strip()
    got = mcp_server.paths()
    assert set(got) == {"db", "inbox_dir", "documents_dir", "backup_dir", "playbooks_dir",
                        "rules_file"}
    assert got["inbox_dir"] == {"path": str(inbox), "exists": True}
    text = repr(got)
    assert key not in text and ".key" not in text and "Checking" not in text
    assert FAKE_ACCTID not in text


def test_paths_reports_documents_dir_from_env(tmp_path, monkeypatch):
    docs = tmp_path / "documents"
    monkeypatch.setenv("PF_DOCUMENTS_DIR", str(docs))
    assert mcp_server.paths()["documents_dir"] == {"path": str(docs), "exists": False}
    docs.mkdir()
    assert mcp_server.paths()["documents_dir"] == {"path": str(docs), "exists": True}


def test_paths_bad_config_is_tool_error(tmp_path, monkeypatch):
    cfg = tmp_path / "c.toml"
    cfg.write_text("[paths\n", encoding="utf-8")
    monkeypatch.setenv("PF_CONFIG", str(cfg))
    with pytest.raises(mcp_server.ToolError, match="malformed"):
        mcp_server.paths()


# --- import_file: CSV through a named profile -----------------------------------------------

def test_import_file_reads_csv_through_a_configured_profile(live, tmp_path, monkeypatch):
    db_path, inbox = live
    shutil.copyfile(FIXTURES / "csv_bank_v1.csv", inbox / "jan.csv")
    profiles = tmp_path / "private" / "profiles.toml"
    profiles.parent.mkdir()
    profiles.write_text('[profile.bank]\ndate = "Date"\ndate_format = "%Y-%m-%d"\n'
                        'description = "Description"\namount = "Amount"\n'
                        'positive_means = "in"\n', encoding="utf-8")
    monkeypatch.setenv("PF_PROFILES_FILE", str(profiles))
    with pytest.raises(mcp_server.ToolError, match="needs a mapping profile"):
        mcp_server.import_file("jan.csv", "Checking")
    with pytest.raises(mcp_server.ToolError, match="no profile 'other'"):
        mcp_server.import_file("jan.csv", "Checking", profile="other")
    result = mcp_server.import_file("jan.csv", "Checking", profile="bank")
    assert result["status"] == "imported" and result["format"] == "csv"
    assert result["counts"]["new"] == 3 and result["binding"] == "unbound"
    assert any("--account was the only guard" in w for w in result["warnings"])
    assert _txn_count(db_path) == 3


def test_import_file_csv_profile_needs_a_configured_profiles_file(live):
    db_path, inbox = live
    shutil.copyfile(FIXTURES / "csv_bank_v1.csv", inbox / "jan.csv")
    with pytest.raises(mcp_server.ToolError, match="PF_PROFILES_FILE"):
        mcp_server.import_file("jan.csv", "Checking", profile="bank")
    params = inspect.signature(mcp_server.import_file).parameters
    assert "rebind_account" not in params and "profiles_file" not in params
    assert _txn_count(db_path) == 0


# --- investment statements (#42) ------------------------------------------------------------

def test_import_file_imports_an_investment_statement(live):
    from conftest import FAKE_BROKERID, FAKE_INV_ACCTID

    db_path, inbox = live
    conn = db.connect(db_path)
    try:
        accounts.add_account(conn, name="Brokerage", type="investment")
    finally:
        conn.close()
    shutil.copyfile(FIXTURES / "invest_v2.qfx", inbox / "inv.qfx")
    dry = mcp_server.import_file("inv.qfx", "Brokerage", dry_run=True)
    assert dry["status"] == "dry_run" and dry["counts"]["new"] == 6
    assert _txn_count(db_path) == 0
    result = mcp_server.import_file("inv.qfx", "Brokerage")
    assert result["status"] == "imported" and result["counts"]["new"] == 6
    assert result["ledger_balance"] == {"amount_minor": 61968, "as_of": "2026-01-31"}
    assert _txn_count(db_path) == 6
    text = repr([dry, result])
    assert FAKE_INV_ACCTID not in text and FAKE_BROKERID not in text


def test_import_file_reports_balance_parts_and_refuses_ambiguous_cash(live):
    from conftest import FAKE_CUSIP, FAKE_CUSIP2, build_inv_ofx

    db_path, inbox = live
    conn = db.connect(db_path)
    try:
        accounts.add_account(conn, name="Brokerage", type="investment")
    finally:
        conn.close()
    shutil.copyfile(FIXTURES / "invest_v2_cashfund.qfx", inbox / "cash.qfx")
    dry = mcp_server.import_file("cash.qfx", "Brokerage", dry_run=True)
    assert dry["balance_parts"]["cash_rule"] == "omitted"
    assert dry["balance_parts"]["total_minor"] == 61968
    assert dry["balance_parts"]["cash_fund_positions"] == [3]
    (inbox / "amb.ofx").write_bytes(build_inv_ofx(
        [], availcash="25.00", positions=("1000.00", "25.00"),
        seclist=((FAKE_CUSIP, "Index", None), (FAKE_CUSIP2, "Cash", None)),
        dtasof="20260228").encode("cp1252"))
    dry = mcp_server.import_file("amb.ofx", "Brokerage", dry_run=True)
    assert dry["balance_parts"]["cash_rule"] == "added"
    assert any("--avail-cash omit" in w for w in dry["warnings"])
    with pytest.raises(mcp_server.ToolError, match="--avail-cash"):
        mcp_server.import_file("amb.ofx", "Brokerage")
    assert _txn_count(db_path) == 0
    assert "avail_cash" not in inspect.signature(mcp_server.import_file).parameters


def test_import_file_reports_income_pairs_and_doubled_income(live):
    from conftest import build_inv_ofx, inv_entry

    db_path, inbox = live
    conn = db.connect(db_path)
    try:
        accounts.add_account(conn, name="Brokerage", type="investment")
    finally:
        conn.close()

    def load(name, *entries, **kwargs):
        (inbox / name).write_bytes(build_inv_ofx(list(entries), positions=None,
                                                 availcash=None).encode())
        return mcp_server.import_file(name, "Brokerage", **kwargs)

    paid = inv_entry("INCOME", "I1", "12.34")
    reinvested = inv_entry("REINVEST", "R1", "-12.34")
    dry = load("pair.ofx", paid, reinvested, dry_run=True)
    assert [p["state"] for p in dry["income_pairs"]] == ["single"]
    assert _txn_count(db_path) == 0
    assert load("pair.ofx", paid, reinvested)["income_pairs"] == dry["income_pairs"]
    assert _txn_count(db_path) == 2
    load("alone.ofx", inv_entry("REINVEST", "R2", "-5.00"))
    late = load("late.ofx", inv_entry("INCOME", "I2", "5.00"))
    assert any("income twice" in w for w in late["warnings"])

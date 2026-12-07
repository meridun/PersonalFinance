"""Account groups and valuation-only accounts (010_account_group): the migration and its
guards, the accounts module, the import refusals (engine, CLI and MCP) and `pf account`.

Every account, file and amount here is fabricated (tests/fixtures/ and conftest.build_ofx).
"""

import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from conftest import build_ofx, txn

from personalfinance import accounts, balances, cli, csvfile, db, importer, mcp_server

FIXTURES = Path(__file__).resolve().parent / "fixtures"
EXTRACTION = FIXTURES / "extraction"
NOW = "2026-01-01T00:00:00+00:00"
MIGRATION = "010_account_group.sql"
TABLES = ("account", "import_batch", "txn", "external_ref", "balance_snapshot",
          "txn_investment", "account_owner_period")


def run(capsys, *argv):
    rc = cli.main([str(a) for a in argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


def state(conn):
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")]
            for t in TABLES}


def raw_txn(conn, account_id, key="k1", replace=False):
    verb = "INSERT OR REPLACE" if replace else "INSERT"
    conn.execute(f"{verb} INTO txn (txn_id, account_id, posted_on, amount_minor, dedup_key, "
                 "created_at) VALUES (?, ?, '2026-01-05', -100, ?, ?)",
                 (None, account_id, key, NOW))


@pytest.fixture()
def house(conn):
    """Checking (id 1, with one txn) and House (id 2, valuation-only, type other)."""
    accounts.add_account(conn, name="Checking", type="checking")
    accounts.add_account(conn, name="House", type="other", valuation_only=True)
    raw_txn(conn, 1)
    conn.commit()
    return conn


# --- migration ------------------------------------------------------------------------------

def test_migration_010_on_a_populated_009_database(tmp_path, db_path):
    migs = tmp_path / "migs009"
    migs.mkdir()
    for path in sorted(db.DEFAULT_MIGRATIONS_DIR.glob("00[1-9]_*.sql")):
        shutil.copy(path, migs)
    conn = db.connect(db_path)
    try:
        assert len(db.migrate(conn, migs)) == 9
        conn.execute("INSERT INTO account (owner_id, name, type, created_at) "
                     "VALUES (1, 'Checking', 'checking', ?)", (NOW,))
        raw_txn(conn, 1)
        conn.execute("INSERT INTO balance_snapshot (account_id, as_of, balance_minor, source, "
                     "created_at) VALUES (1, '2026-01-31', 500, 'manual', ?)", (NOW,))
        conn.commit()
        accounts_before = [tuple(r) for r in conn.execute("SELECT * FROM account")]
        others_before = {t: v for t, v in state(conn).items() if t != "account"}
        objects = {(r["type"], r["name"]): r["sql"] for r in conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}

        shutil.copy(db.DEFAULT_MIGRATIONS_DIR / MIGRATION, migs)
        assert db.migrate(conn, migs) == [MIGRATION]

        assert [tuple(r) for r in conn.execute("SELECT * FROM account")] == [
            row + (None, 0) for row in accounts_before]
        assert {t: v for t, v in state(conn).items() if t != "account"} == others_before
        after = {(r["type"], r["name"]): r["sql"] for r in conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
        changed = {k for k in objects if after[k] != objects[k]}
        assert changed == {("table", "account")}
        account_sql = after[("table", "account")]
        assert "account_group TEXT" in account_sql and "valuation_only INTEGER" in account_sql
        assert set(after) - set(objects) == {
            ("trigger", "txn_valuation_only_insert"),
            ("trigger", "txn_valuation_only_account_update"),
            ("trigger", "account_valuation_only_set"),
            ("trigger", "account_valuation_only_insert"),
            ("trigger", "balance_snapshot_valuation_only_source")}
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


# --- raw-SQL guards -------------------------------------------------------------------------

def test_a_txn_cannot_go_into_a_valuation_only_account(house):
    before = state(house)
    for replace in (False, True):
        with pytest.raises(sqlite3.IntegrityError, match="holds no transactions"):
            raw_txn(house, 2, key="k2", replace=replace)
    with pytest.raises(sqlite3.IntegrityError, match="holds no transactions"):
        house.execute("UPDATE txn SET account_id = 2 WHERE txn_id = 1")
    house.rollback()
    assert state(house) == before


def test_the_flag_cannot_be_set_on_an_account_with_txns_or_statement_balances(house):
    with pytest.raises(sqlite3.IntegrityError, match="valuation-only"):
        house.execute("UPDATE account SET valuation_only = 1 WHERE account_id = 1")
    accounts.add_account(house, name="Savings", type="savings")
    batch = house.execute("INSERT INTO import_batch (source_sha256, format, imported_at) "
                          "VALUES (?, 'ofx', ?)", ("a" * 64, NOW)).lastrowid
    house.execute("INSERT INTO balance_snapshot (account_id, as_of, balance_minor, source, "
                  "import_batch_id, created_at) VALUES (3, '2026-01-31', 1, 'statement', ?, ?)",
                  (batch, NOW))
    with pytest.raises(sqlite3.IntegrityError, match="valuation-only"):
        house.execute("UPDATE account SET valuation_only = 1 WHERE account_id = 3")
    # An account with only manual balances may still become valuation-only.
    accounts.add_account(house, name="Car", type="other")
    house.execute("INSERT INTO balance_snapshot (account_id, as_of, balance_minor, source, "
                  "created_at) VALUES (4, '2026-01-31', 1, 'manual', ?)", (NOW,))
    house.execute("UPDATE account SET valuation_only = 1 WHERE account_id = 4")
    assert house.execute("SELECT valuation_only FROM account WHERE account_id = 4"
                         ).fetchone()[0] == 1


def test_a_replace_cannot_make_an_account_with_txns_valuation_only(house):
    row = dict(house.execute("SELECT * FROM account WHERE account_id = 1").fetchone())
    row["valuation_only"] = 1
    cols = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    with pytest.raises(sqlite3.IntegrityError, match="valuation-only"):
        house.execute(f"INSERT OR REPLACE INTO account ({cols}) VALUES ({marks})",
                      tuple(row.values()))
    assert house.execute("SELECT valuation_only FROM account WHERE account_id = 1"
                         ).fetchone()[0] == 0


def test_a_valuation_only_account_takes_only_manual_and_backfill_balances(house):
    batch = house.execute("INSERT INTO import_batch (source_sha256, format, imported_at) "
                          "VALUES (?, 'ofx', ?)", ("b" * 64, NOW)).lastrowid
    with pytest.raises(sqlite3.IntegrityError, match="only manual or backfill"):
        house.execute("INSERT INTO balance_snapshot (account_id, as_of, balance_minor, source, "
                      "import_batch_id, created_at) VALUES (2, '2026-01-31', 1, 'statement', "
                      "?, ?)", (batch, NOW))
    for n, source in enumerate(("manual", "backfill")):
        house.execute("INSERT INTO balance_snapshot (account_id, as_of, balance_minor, source, "
                      "created_at) VALUES (2, ?, 1, ?, ?)", (f"2026-01-0{n + 1}", source, NOW))
    assert house.execute("SELECT COUNT(*) FROM balance_snapshot").fetchone()[0] == 2


@pytest.mark.parametrize("column, value", [("account_group", " "), ("account_group", ""),
                                           ("valuation_only", 2), ("valuation_only", -1)])
def test_checks_refuse_a_blank_group_and_a_non_boolean_flag(house, column, value):
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        house.execute(f"UPDATE account SET {column} = ? WHERE account_id = 1", (value,))


# --- groups ---------------------------------------------------------------------------------

def test_each_type_has_a_default_group_and_valuation_only_defaults_to_property(conn):
    expected = {"checking": "liquid", "savings": "liquid", "cash": "liquid",
                "investment": "investment", "retirement": "retirement", "credit_card": "debt",
                "loan": "debt", "other": "other"}
    assert set(expected) == set(accounts.ACCOUNT_TYPES)
    for type_, group in expected.items():
        acct = accounts.add_account(conn, name=f"A {type_}", type=type_)
        assert (acct["account_group"], acct["valuation_only"], acct["group"]) == (
            None, False, group)
    acct = accounts.add_account(conn, name="House", type="other", valuation_only=True)
    assert (acct["account_group"], acct["valuation_only"], acct["group"]) == (
        None, True, "property")
    acct = accounts.add_account(conn, name="Rental", type="other", valuation_only=True,
                                group="  real estate ")
    assert (acct["account_group"], acct["group"]) == ("real estate", "real estate")
    assert accounts.effective_group("loan", None, False) == "debt"
    assert accounts.effective_group("loan", "mortgage", False) == "mortgage"
    assert accounts.effective_group("other", None, True) == "property"


def test_set_account_group_sets_changes_and_clears(conn):
    accounts.add_account(conn, name="Checking", type="checking", group="emergency")
    acct = accounts.set_account_group(conn, account="Checking", group="spending")
    assert (acct["account_group"], acct["group"]) == ("spending", "spending")
    acct = accounts.set_account_group(conn, account="Checking", group=None)
    assert (acct["account_group"], acct["group"]) == (None, "liquid")
    assert accounts.list_accounts(conn)[0]["group"] == "liquid"


@pytest.mark.parametrize("group", ["", "   ", "bad\x07group", "bi‮di"])
def test_blank_and_unsafe_groups_are_refused(conn, group):
    accounts.add_account(conn, name="Checking", type="checking")
    with pytest.raises(ValueError, match="account group"):
        accounts.add_account(conn, name="Other", type="cash", group=group)
    with pytest.raises(ValueError, match="account group"):
        accounts.set_account_group(conn, account="Checking", group=group)
    assert [a["name"] for a in accounts.list_accounts(conn)] == ["Checking"]
    assert accounts.list_accounts(conn)[0]["account_group"] is None


def test_set_account_group_refuses_an_unknown_account(conn):
    with pytest.raises(ValueError, match="no account named 'Nope'"):
        accounts.set_account_group(conn, account="Nope", group="x")


def test_valuation_only_must_be_a_real_bool(conn):
    with pytest.raises(ValueError, match="valuation_only"):
        accounts.add_account(conn, name="House", type="other", valuation_only=1)


def test_cli_group_and_valuation_only(capsys, db_path):
    assert run(capsys, "--db", db_path, "migrate", "--no-backup")[0] == 0
    rc, out, _ = run(capsys, "--db", db_path, "account", "add", "--name", "Checking",
                     "--type", "checking", "--group", "emergency")
    assert rc == 0 and out == "added account #1: Checking (checking), owner Primary\n"
    rc, out, _ = run(capsys, "--db", db_path, "account", "add", "--name", "House",
                     "--type", "other", "--valuation-only")
    assert rc == 0 and out == "added account #2: House (other), owner Primary\n"
    rc, out, _ = run(capsys, "--db", db_path, "account", "list")
    assert out.splitlines() == [
        "#1  Checking  checking  USD  owner Primary  group emergency",
        "#2  House  other  USD  owner Primary  group property  valuation-only"]
    rc, out, _ = run(capsys, "--db", db_path, "account", "list", "--json")
    rows = json.loads(out)
    assert list(rows[0]) == ["account_id", "name", "owner", "type", "currency", "institution",
                             "opened_on", "closed_on", "account_group", "valuation_only",
                             "group"]
    assert [(r["account_group"], r["valuation_only"], r["group"]) for r in rows] == [
        ("emergency", False, "emergency"), (None, True, "property")]

    rc, out, _ = run(capsys, "--db", db_path, "account", "set-group", "--account", "Checking",
                     "--group", "spending")
    assert rc == 0 and out == "account #1: Checking group spending\n"
    rc, out, _ = run(capsys, "--db", db_path, "account", "set-group", "--account", "Checking",
                     "--clear")
    assert rc == 0 and out == "account #1: Checking group liquid (default)\n"
    rc, out, _ = run(capsys, "--db", db_path, "account", "set-group", "--account", "House",
                     "--group", "home", "--json")
    assert rc == 0 and json.loads(out)["group"] == "home"
    rc, _, err = run(capsys, "--db", db_path, "account", "set-group", "--account", "House",
                     "--group", "  ")
    assert rc == 1 and "account group must not be blank" in err
    with pytest.raises(SystemExit):
        cli.main(["--db", str(db_path), "account", "set-group", "--account", "House"])
    with pytest.raises(SystemExit):
        cli.main(["--db", str(db_path), "account", "set-group", "--account", "House",
                  "--group", "x", "--clear"])


# --- valuation-only accounts: balances and import refusals -----------------------------------

def test_a_valuation_only_account_accepts_hand_entered_balances(house, capsys, db_path):
    result = balances.add_snapshot(house, account="House", as_of="2026-01-31", amount="250000")
    assert result["status"] == "recorded" and result["source"] == "manual"
    rc, out, _ = run(capsys, "--db", db_path, "balance", "add", "--account", "House",
                     "--date", "2026-02-28", "--amount", "251000.00")
    assert rc == 0
    assert [r["source"] for r in balances.list_snapshots(house, account="House")] == [
        "manual", "manual"]


def _key(conn):
    return importer.key_path_for(conn.execute("PRAGMA database_list").fetchone()["file"])


def _profile():
    return csvfile.Profile(name="p", date="Date", date_format="%Y-%m-%d",
                           description="Description", amount="Amount", positive_means="in")


def test_every_import_into_a_valuation_only_account_is_refused_before_reading(house,
                                                                              write_ofx,
                                                                              write_csv):
    ofx = write_ofx("jan.ofx", build_ofx([txn("A1")]))
    csv = write_csv("jan.csv", "Date,Description,Amount\n2026-01-05,Thing,-1.00\n")
    missing = Path("does-not-exist.ofx")  # refused as valuation-only, not "file not found"
    sub = json.loads((EXTRACTION / "loan_submission.json").read_text("utf-8"))
    key = _key(house)
    before = state(house)
    calls = [
        lambda d: importer.import_ofx(house, ofx, account="House", key_path=key, dry_run=d),
        lambda d: importer.import_ofx(house, missing, account="House", key_path=key,
                                      dry_run=d),
        lambda d: importer.import_statement(house, csv, account="House", key_path=key,
                                            profile=_profile(), dry_run=d),
        lambda d: importer.import_statement(house, ofx, account="House", key_path=key,
                                            dry_run=d),
        lambda d: importer.import_extraction(house, EXTRACTION / "loan_stmt.pdf",
                                             account="House", submission=sub, dry_run=d),
        lambda d: importer.import_extraction(house, missing, account="House",
                                             submission=sub, dry_run=d),
    ]
    for call in calls:
        for dry_run in (False, True):
            with pytest.raises(ValueError, match="valuation-only.*nothing imported"):
                call(dry_run)
    assert state(house) == before
    assert not house.in_transaction


def test_cli_import_into_a_valuation_only_account_is_refused(house, capsys, db_path,
                                                            write_ofx):
    ofx = write_ofx("jan.ofx", build_ofx([txn("A1")]))
    before = state(house)
    for extra in ((), ("--dry-run",)):
        rc, _, err = run(capsys, "--db", db_path, "import", ofx, "--account", "House", *extra)
        assert rc == 1 and "valuation-only" in err
    rc, _, err = run(capsys, "--db", db_path, "import-extraction",
                     EXTRACTION / "loan_stmt.pdf", "--account", "House", "--submission",
                     EXTRACTION / "loan_submission.json")
    assert rc == 1 and "valuation-only" in err
    assert state(house) == before


def test_mcp_imports_into_a_valuation_only_account_are_tool_errors(tmp_path, monkeypatch):
    db_path = tmp_path / "data" / "pf.db"
    conn = db.connect(db_path)
    db.migrate(conn)
    accounts.add_account(conn, name="House", type="other", valuation_only=True)
    before = state(conn)
    conn.close()
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    shutil.copyfile(FIXTURES / "bank_v1_cp1252.ofx", inbox / "jan.ofx")
    shutil.copyfile(EXTRACTION / "loan_stmt.pdf", inbox / "loan.pdf")
    monkeypatch.setenv("PF_DB", str(db_path))
    monkeypatch.setenv("PF_INBOX_DIR", str(inbox))
    sub = json.loads((EXTRACTION / "loan_submission.json").read_text("utf-8"))
    rows = sub.pop("rows")
    for dry_run in (False, True):
        with pytest.raises(mcp_server.ToolError, match="valuation-only"):
            mcp_server.import_file("jan.ofx", "House", dry_run)
        with pytest.raises(mcp_server.ToolError, match="valuation-only"):
            mcp_server.import_extraction("loan.pdf", "House", rows, dry_run, **sub)
    conn = db.connect_readonly(db_path)
    try:
        assert state(conn) == before
    finally:
        conn.close()

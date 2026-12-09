"""Balance snapshots (008_balance): the migration and its guards, the balances module,
statement snapshots recorded by imports, hand entry and removal, and `pf balance`.

Every account, file and amount here is fabricated (tests/fixtures/ and conftest.build_ofx).
"""

import json
import shutil
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import pytest
from conftest import all_migrations, build_ofx, txn

from personalfinance import accounts, balances, cli, db, importer

FIXTURES = Path(__file__).resolve().parent / "fixtures"
NOW = "2026-01-01T00:00:00+00:00"
TOMORROW = (date.today() + timedelta(days=1)).isoformat()

CSV_PROFILES = """
[profile.bank]
date = "Date"
date_format = "%Y-%m-%d"
description = "Description"
payee = "Payee"
amount = "Amount"
positive_means = "in"
"""


@pytest.fixture()
def fx(tmp_path):
    def copy(name, as_name=None):
        dst = tmp_path / (as_name or name)
        shutil.copyfile(FIXTURES / name, dst)
        return dst
    return copy


@pytest.fixture()
def books(conn):
    accounts.add_account(conn, name="Checking", type="checking")
    accounts.add_account(conn, name="Card", type="credit_card")
    accounts.add_account(conn, name="Loan", type="loan")
    accounts.add_account(conn, name="Yen", type="cash", currency="JPY")
    return conn


def imp(conn, path, **kwargs):
    key = importer.key_path_for(conn.execute("PRAGMA database_list").fetchone()["file"])
    return importer.import_ofx(conn, path, key_path=key, **kwargs)


def snaps(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT account_id, as_of, balance_minor, source, import_batch_id "
        "FROM balance_snapshot ORDER BY balance_snapshot_id")]


def txns(conn):
    return [tuple(r) for r in conn.execute("SELECT * FROM txn ORDER BY txn_id")]


# The txn columns set from the wall clock (posted_on is the statement date, deterministic).
TXN_WALL_CLOCK = frozenset({"created_at"})


def txns_by_name(conn):
    """Every txn row as {column: value}, minus the wall-clock columns, so two imports made
    at different moments compare equal and a column added later is compared automatically."""
    return [{k: r[k] for k in r.keys() if k not in TXN_WALL_CLOCK}
            for r in conn.execute("SELECT * FROM txn ORDER BY txn_id")]


def count(conn, table="balance_snapshot"):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def raw(conn, as_of="2026-01-31", balance=100, source="manual", batch=None, sid=None,
        account_id=1):
    conn.execute("INSERT INTO balance_snapshot (balance_snapshot_id, account_id, as_of, "
                 "balance_minor, source, import_batch_id, created_at) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (sid, account_id, as_of, balance, source, batch, NOW))


def batch(conn, sha="a" * 64):
    return conn.execute("INSERT INTO import_batch (source_sha256, format, imported_at) "
                        "VALUES (?, 'ofx', ?)", (sha, NOW)).lastrowid


# --- migration ------------------------------------------------------------------------------

def test_table_is_strict_and_not_a_core_table(conn):
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'balance_snapshot'"
                       ).fetchone()[0]
    assert "STRICT" in sql
    assert "balance_snapshot" not in db.CORE_TABLES
    assert db.applied_versions(conn)[-1] == all_migrations()[-1]


def test_migration_008_on_a_populated_007_database(tmp_path, db_path):
    migs = tmp_path / "migs007"
    migs.mkdir()
    for path in sorted(db.DEFAULT_MIGRATIONS_DIR.glob("00[1-7]_*.sql")):
        shutil.copy(path, migs)
    conn = db.connect(db_path)
    try:
        assert len(db.migrate(conn, migs)) == 7
        conn.execute("INSERT INTO account (owner_id, name, type, created_at) "
                     "VALUES (1, 'Checking', 'checking', ?)", (NOW,))
        conn.execute("INSERT INTO txn (account_id, posted_on, amount_minor, dedup_key, "
                     "created_at) VALUES (1, '2026-01-05', -100, 'k1', ?)", (NOW,))
        conn.commit()
        before = txns(conn)
        objects = {(r["type"], r["name"]): r["sql"] for r in conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}

        shutil.copy(db.DEFAULT_MIGRATIONS_DIR / "008_balance.sql", migs)
        assert db.migrate(conn, migs) == ["008_balance.sql"]

        assert txns(conn) == before
        after = {(r["type"], r["name"]): r["sql"] for r in conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
        assert {k: after[k] for k in objects} == objects
        assert "STRICT" in after[("table", "balance_snapshot")]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


# --- raw-SQL guards -------------------------------------------------------------------------

def test_a_stored_row_is_never_replaced(books):
    raw(books, sid=1)
    for stmt, params in (
        ("INSERT INTO balance_snapshot (account_id, as_of, balance_minor, source, "
         "created_at) VALUES (1, '2026-01-31', 999, 'manual', ?)", (NOW,)),
        ("INSERT OR REPLACE INTO balance_snapshot (account_id, as_of, balance_minor, source, "
         "created_at) VALUES (1, '2026-01-31', 999, 'manual', ?)", (NOW,)),
        ("INSERT INTO balance_snapshot (balance_snapshot_id, account_id, as_of, balance_minor, "
         "source, created_at) VALUES (1, 1, '2026-02-01', 999, 'manual', ?)", (NOW,)),
    ):
        with pytest.raises(sqlite3.IntegrityError, match="never replaced"):
            books.execute(stmt, params)
    assert snaps(books) == [(1, "2026-01-31", 100, "manual", None)]


def test_every_update_is_refused(books):
    raw(books)
    for sets in ("balance_minor = 5", "as_of = '2026-02-01'", "source = 'backfill'"):
        with pytest.raises(sqlite3.IntegrityError, match="never changes"):
            books.execute(f"UPDATE balance_snapshot SET {sets}")
    assert snaps(books) == [(1, "2026-01-31", 100, "manual", None)]


def test_statement_rows_cannot_be_deleted_manual_rows_can(books):
    raw(books, source="statement", batch=batch(books))
    raw(books, source="manual")
    with pytest.raises(sqlite3.IntegrityError, match="cannot be removed"):
        books.execute("DELETE FROM balance_snapshot WHERE source = 'statement'")
    books.execute("DELETE FROM balance_snapshot WHERE source = 'manual'")
    assert [s[3] for s in snaps(books)] == ["statement"]


@pytest.mark.parametrize("kwargs", [
    {"as_of": "2026-02-30"}, {"as_of": "20260131"}, {"as_of": "2026-01-31 00:00"},
    {"balance": 1.5}, {"balance": "1.5"}, {"source": "  "}, {"source": ""},
    {"batch": "BATCH"},
])
def test_schema_checks(books, kwargs):
    if kwargs.get("batch") == "BATCH":
        kwargs["batch"] = batch(books)  # a batch on a manual row
    with pytest.raises(sqlite3.IntegrityError):
        raw(books, **kwargs)
    assert count(books) == 0


# --- record_snapshot ------------------------------------------------------------------------

def test_record_snapshot_recorded_unchanged_conflict(books):
    bid = batch(books)
    rec = dict(account_id=1, as_of="2026-01-31", source="statement", import_batch_id=bid)
    first = balances.record_snapshot(books, balance_minor=245725, **rec)
    assert first["status"] == "recorded" and first["existing_minor"] is None
    assert first["balance_snapshot_id"] == 1
    again = balances.record_snapshot(books, balance_minor=245725, **rec)
    assert again["status"] == "unchanged" and again["balance_snapshot_id"] == 1
    other = balances.record_snapshot(books, balance_minor=1, **rec)
    assert other["status"] == "conflict" and other["existing_minor"] == 245725
    assert other["balance_snapshot_id"] == 1
    assert snaps(books) == [(1, "2026-01-31", 245725, "statement", bid)]


def test_record_snapshot_never_commits(books):
    books.execute("BEGIN IMMEDIATE")
    balances.record_snapshot(books, account_id=1, as_of="2026-01-31", balance_minor=5,
                             source="manual")
    assert books.in_transaction
    books.rollback()
    assert count(books) == 0


@pytest.mark.parametrize("kwargs, match", [
    ({"source": "guess"}, "source"),
    ({"balance_minor": True}, "integer"),
    ({"balance_minor": 1.0}, "integer"),
    ({"as_of": "2026-02-30"}, "real date"),
    ({"source": "statement"}, "import batch"),
    ({"import_batch_id": 1}, "import batch"),
])
def test_record_snapshot_refusals(books, kwargs, match):
    batch(books)
    args = dict(account_id=1, as_of="2026-01-31", balance_minor=5, source="manual")
    args.update(kwargs)
    with pytest.raises(ValueError, match=match):
        balances.record_snapshot(books, **args)
    assert count(books) == 0


# --- statement snapshots on import ----------------------------------------------------------

def test_ofx_import_records_a_statement_snapshot(books, fx):
    result = imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    assert snaps(books) == [(1, "2026-01-31", 245725, "statement", result["import_batch_id"])]
    snap = result["balance_snapshot"]
    assert snap["status"] == "recorded" and snap["balance_minor"] == 245725
    assert snap["as_of"] == "2026-01-31" and snap["source"] == "statement"


def test_qfx_card_import_records_a_negative_balance(books, fx):
    imp(books, fx("card_v1.qfx"), account="Card")
    assert [s[:4] for s in snaps(books)] == [(2, "2026-03-31", -46856, "statement")]


def test_reimport_and_dry_run_add_none(books, fx):
    path = fx("bank_v1_cp1252.ofx")
    dry = imp(books, path, account="Checking", dry_run=True)
    assert dry["status"] == "dry_run" and dry["balance_snapshot"]["status"] == "recorded"
    assert count(books) == 0
    imp(books, path, account="Checking")
    again = imp(books, path, account="Checking")
    assert again["status"] == "already_imported" and again["balance_snapshot"] is None
    assert count(books) == 1


def test_same_balance_from_another_file_is_a_silent_no_op(books, fx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    result = imp(books, fx("bank_v2_utf8.ofx"), account="Checking")
    assert result["status"] == "imported"
    assert result["balance_snapshot"]["status"] == "unchanged"
    assert result["warnings"] == [] and count(books) == 1


def test_a_statement_without_a_balance_records_none(books, write_ofx):
    path = write_ofx("nobal.ofx", build_ofx([txn("NB-1")], balance=None))
    result = imp(books, path, account="Checking")
    assert result["status"] == "imported" and result["balance_snapshot"] is None
    assert count(books) == 0


def test_a_balance_without_a_date_records_none(books, write_ofx):
    text = build_ofx([txn("ND-1")]).replace("<DTASOF>20260131\n", "")
    result = imp(books, write_ofx("nodate.ofx", text), account="Checking")
    assert result["ledger_balance"] == {"amount_minor": 10000, "as_of": None}
    assert result["balance_snapshot"] is None and count(books) == 0


def test_a_failed_import_leaves_no_snapshot(books, fx, monkeypatch):
    real = balances.record_snapshot

    def record_then_fail(*args, **kwargs):
        real(*args, **kwargs)
        raise RuntimeError("forced failure after the snapshot")

    monkeypatch.setattr(balances, "record_snapshot", record_then_fail)
    with pytest.raises(RuntimeError, match="forced failure"):
        imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    assert count(books) == 0 and count(books, "import_batch") == 0 and txns(books) == []


def test_a_different_statement_balance_keeps_the_stored_one_and_warns(books, fx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    path = fx("bank_v2_newplatform.ofx")
    dry = imp(books, path, account="Checking", rebind_account=True, dry_run=True)
    result = imp(books, path, account="Checking", rebind_account=True)
    for r in (dry, result):
        assert r["balance_snapshot"]["status"] == "conflict"
        assert r["balance_snapshot"]["existing_minor"] == 245725
        assert r["warnings"][-1] == (
            "statement balance 2432.25 USD for 2026-01-31 differs from the stored statement "
            "balance 2457.25 USD - the stored value is kept")
        assert "snapshot" not in r["warnings"][-1]
    assert [s[:4] for s in snaps(books)] == [(1, "2026-01-31", 245725, "statement")]


def test_snapshots_never_create_or_change_transactions(books, fx, tmp_path):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    with_snapshot = txns_by_name(books)
    other = db.connect(tmp_path / "other.db")
    try:
        db.migrate(other)
        accounts.add_account(other, name="Checking", type="checking")
        path = fx("bank_v1_cp1252.ofx", "copy.ofx")
        original = importer._ledger_balance
        importer._ledger_balance = lambda statement: None
        try:
            imp(other, path, account="Checking")
        finally:
            importer._ledger_balance = original
        assert count(other) == 0
        assert txns_by_name(other) == with_snapshot
    finally:
        other.close()
    before = txns(books)
    balances.add_snapshot(books, account="Checking", as_of="2026-02-28", amount="10.00")
    balances.remove_snapshot(books, account="Checking", as_of="2026-02-28")
    assert txns(books) == before


def _extraction(conn, tmp_path, **changes):
    sub = json.loads((FIXTURES / "extraction" / "loan_submission.json").read_text("utf-8"))
    sub.update(changes)
    doc = tmp_path / "loan_stmt.pdf"
    shutil.copyfile(FIXTURES / "extraction" / "loan_stmt.pdf", doc)
    return importer.import_extraction(conn, doc, account="Loan", submission=sub)


def test_extraction_with_a_closing_balance_records_one(books, tmp_path):
    result = _extraction(books, tmp_path)
    assert [s[:4] for s in snaps(books)] == [(3, "2026-01-31", -90000, "statement")]
    assert result["balance_snapshot"]["status"] == "recorded"


def test_extraction_without_a_period_end_records_none(books, tmp_path):
    result = _extraction(books, tmp_path, period_end=None)
    assert result["status"] == "imported" and result["balance_snapshot"] is None
    assert count(books) == 0


# --- hand entry -----------------------------------------------------------------------------

def test_add_snapshot(books):
    added = balances.add_snapshot(books, account="Checking", as_of="2026-01-31",
                                  amount="-12.34")
    assert added["status"] == "recorded" and added["account"] == "Checking"
    assert added["currency"] == "USD" and added["balance_minor"] == -1234
    assert snaps(books) == [(1, "2026-01-31", -1234, "manual", None)]
    same = balances.add_snapshot(books, account="Checking", as_of="2026-01-31",
                                 amount="-12.34")
    assert same["status"] == "unchanged" and count(books) == 1
    balances.add_snapshot(books, account="Yen", as_of=date.today().isoformat(), amount="500")
    assert snaps(books)[-1][2] == 500


@pytest.mark.parametrize("kwargs, match", [
    ({"account": "Nope"}, "no account named"),
    ({"as_of": "2026-02-30"}, "real date"),
    ({"as_of": "20260131"}, "real date"),
    ({"as_of": TOMORROW}, "future"),
    ({"amount": "12.345"}, "decimal places"),
    ({"amount": "abc"}, "not a plain decimal"),
    ({"amount": "1e3"}, "not a plain decimal"),
    ({"amount": "1.5", "account": "Yen"}, "decimal places"),
])
def test_add_snapshot_refusals(books, kwargs, match):
    args = dict(account="Checking", as_of="2026-01-31", amount="1.00")
    args.update(kwargs)
    with pytest.raises(ValueError, match=match):
        balances.add_snapshot(books, **args)
    assert count(books) == 0


def test_add_snapshot_conflict_is_not_overwritten(books):
    balances.add_snapshot(books, account="Checking", as_of="2026-01-31", amount="1.00")
    with pytest.raises(ValueError, match="not overwritten"):
        balances.add_snapshot(books, account="Checking", as_of="2026-01-31", amount="2.00")
    assert snaps(books) == [(1, "2026-01-31", 100, "manual", None)]


# --- removal --------------------------------------------------------------------------------

def test_remove_manual_and_backfill(books):
    balances.add_snapshot(books, account="Checking", as_of="2026-01-31", amount="1.00")
    raw(books, source="backfill", as_of="2025-12-31", balance=50)
    books.commit()
    removed = balances.remove_snapshot(books, account="Checking", as_of="2026-01-31")
    assert removed["source"] == "manual" and removed["balance_minor"] == 100
    assert removed["account"] == "Checking"
    balances.remove_snapshot(books, account="Checking", as_of="2025-12-31", source="backfill")
    assert count(books) == 0
    balances.add_snapshot(books, account="Checking", as_of="2026-01-31", amount="2.00")
    assert snaps(books)[0][2] == 200  # re-entered after removal


def test_remove_refusals(books, fx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    with pytest.raises(ValueError, match="statement balances cannot be removed"):
        balances.remove_snapshot(books, account="Checking", as_of="2026-01-31",
                                 source="statement")
    with pytest.raises(ValueError, match="no manual balance for"):
        balances.remove_snapshot(books, account="Checking", as_of="2026-01-31")
    with pytest.raises(ValueError, match="source"):
        balances.remove_snapshot(books, account="Checking", as_of="2026-01-31",
                                 source="guess")
    with pytest.raises(ValueError, match="no account named"):
        balances.remove_snapshot(books, account="Nope", as_of="2026-01-31")
    assert count(books) == 1


# --- list -----------------------------------------------------------------------------------

def test_list_snapshots_order_fields_and_filter(books, fx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    balances.add_snapshot(books, account="Checking", as_of="2026-01-31", amount="1.00")
    balances.add_snapshot(books, account="Checking", as_of="2026-01-15", amount="2.00")
    balances.add_snapshot(books, account="Card", as_of="2026-03-01", amount="-3.00")
    rows = balances.list_snapshots(books)
    assert [(r["account"], r["as_of"], r["source"]) for r in rows] == [
        ("Card", "2026-03-01", "manual"),
        ("Checking", "2026-01-15", "manual"),
        ("Checking", "2026-01-31", "statement"),
        ("Checking", "2026-01-31", "manual"),
    ]
    assert set(rows[0]) == {"balance_snapshot_id", "account_id", "account", "as_of",
                            "balance_minor", "currency", "source", "import_batch_id",
                            "created_at", "documents"}
    assert rows[2]["import_batch_id"] == 1 and rows[2]["currency"] == "USD"
    only = balances.list_snapshots(books, account="Card")
    assert [r["account"] for r in only] == ["Card"]
    with pytest.raises(ValueError, match="no account named"):
        balances.list_snapshots(books, account="Nope")


# --- CLI ------------------------------------------------------------------------------------

def run(capsys, *argv):
    rc = cli.main([str(a) for a in argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


@pytest.fixture()
def pf(capsys, tmp_path):
    db_path = tmp_path / "data" / "pf.db"

    def call(*argv):
        return run(capsys, "--db", db_path, *argv)

    assert call("migrate")[0] == 0
    assert call("account", "add", "--name", "Checking", "--type", "checking")[0] == 0
    return call


def test_cli_balance_add_list_remove(pf):
    rc, out, err = pf("balance", "add", "--account", "Checking", "--date", "2026-01-31",
                      "--amount", "-12.34")
    assert rc == 0 and err == ""
    assert "-12.34 USD" in out and "2026-01-31" in out and "Checking" in out
    rc, out, _ = pf("balance", "add", "--account", "Checking", "--date", "2026-01-31",
                    "--amount", "-12.34")
    assert rc == 0 and "already recorded" in out
    rc, out, _ = pf("balance", "list")
    assert rc == 0 and "2026-01-31" in out and "-12.34 USD" in out and "manual" in out
    rc, out, _ = pf("balance", "list", "--account", "Checking", "--json")
    rows = json.loads(out)
    assert rc == 0 and [(r["balance_minor"], r["source"]) for r in rows] == [(-1234, "manual")]
    rc, out, _ = pf("balance", "remove", "--account", "Checking", "--date", "2026-01-31",
                    "--json")
    assert rc == 0 and json.loads(out)["balance_minor"] == -1234
    rc, out, _ = pf("balance", "list")
    assert rc == 0 and "no balance snapshots" in out


def test_cli_balance_add_json(pf):
    rc, out, _ = pf("balance", "add", "--account", "Checking", "--date", "2026-01-31",
                    "--amount", "5", "--json")
    result = json.loads(out)
    assert rc == 0 and result["status"] == "recorded" and result["balance_minor"] == 500


@pytest.mark.parametrize("argv, match", [
    (("add", "--account", "Nope", "--date", "2026-01-31", "--amount", "1"), "no account"),
    (("add", "--account", "Checking", "--date", "2026-02-30", "--amount", "1"), "real date"),
    (("add", "--account", "Checking", "--date", "2026-01-31", "--amount", "1e3"), "plain"),
    (("remove", "--account", "Checking", "--date", "2026-01-31"), "no manual balance"),
    (("remove", "--account", "Checking", "--date", "2026-01-31", "--source", "backfill"),
     "no backfill balance"),
])
def test_cli_balance_errors(pf, argv, match):
    rc, out, err = pf("balance", *argv)
    assert rc == 1 and out == "" and err.startswith("error: ") and match in err


def test_cli_remove_refuses_statement_source_at_the_parser(pf, capsys):
    with pytest.raises(SystemExit):
        pf("balance", "remove", "--account", "Checking", "--date", "2026-01-31",
           "--source", "statement")


def test_cli_import_prints_the_balance_line(pf, tmp_path):
    for name in ("bank_v1_cp1252.ofx", "bank_v2_utf8.ofx", "bank_v2_newplatform.ofx"):
        shutil.copyfile(FIXTURES / name, tmp_path / name)
    rc, out, _ = pf("import", tmp_path / "bank_v1_cp1252.ofx", "--account", "Checking",
                    "--dry-run")
    assert rc == 0 and "  balance would be recorded\n" in out
    rc, out, _ = pf("import", tmp_path / "bank_v1_cp1252.ofx", "--account", "Checking")
    assert rc == 0 and "  balance recorded\n" in out
    rc, out, _ = pf("import", tmp_path / "bank_v2_utf8.ofx", "--account", "Checking")
    assert rc == 0 and "  balance already recorded\n" in out
    rc, out, err = pf("import", tmp_path / "bank_v2_newplatform.ofx", "--account",
                      "Checking", "--rebind-account")
    assert rc == 0
    assert "  balance not recorded: 2026-01-31 already has 2457.25 USD - kept\n" in out
    assert "differs from the stored statement balance" in err


def test_cli_csv_import_prints_no_balance_line(pf, tmp_path):
    path = tmp_path / "jan.csv"
    shutil.copyfile(FIXTURES / "csv_bank_v1.csv", path)
    profiles = tmp_path / "private" / "profiles.toml"
    profiles.parent.mkdir()
    profiles.write_text(CSV_PROFILES, encoding="utf-8")
    rc, out, _ = pf("import", path, "--account", "Checking", "--profile", "bank",
                    "--profiles-file", profiles)
    assert rc == 0 and "balance" not in out

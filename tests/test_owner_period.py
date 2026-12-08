"""Owner periods (003_owner_period): the migration, database-level invariants, the derived
transaction owner, the CLI verbs, the MCP surface and imports across an owner change.

Every name here is invented ("Primary" is the default the 002 migration creates).
"""

import json
import shutil
import sqlite3
from datetime import date, timedelta

import pytest
from conftest import build_ofx, txn

from personalfinance import accounts, cli, db, importer, ledger, mcp_server

NOW = "2026-01-01T00:00:00+00:00"
BEGINNING = "0001-01-01"
HOSTILE = "Al\u202eex\u200b"  # a bidi override and a zero-width space


def run(capsys, *argv):
    rc = cli.main([str(a) for a in argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


def _txn(conn, account_id, posted_on, key, amount=-100):
    conn.execute(
        "INSERT INTO txn (account_id, posted_on, amount_minor, dedup_key, created_at) "
        "VALUES (?, ?, ?, ?, ?)", (account_id, posted_on, amount, key, NOW))


def _periods(conn, account_id=None):
    sql = "SELECT account_id, owner_id, effective_from FROM account_owner_period"
    if account_id is not None:
        sql += f" WHERE account_id = {int(account_id)}"
    return [tuple(r) for r in conn.execute(sql + " ORDER BY account_id, effective_from")]


def _assert_invariants(conn):
    """Every account has an initial period, and its owner_id is its latest period's owner."""
    for a in conn.execute("SELECT account_id, owner_id FROM account"):
        periods = _periods(conn, a["account_id"])
        assert periods and periods[0][2] == BEGINNING, a["account_id"]
        assert a["owner_id"] == periods[-1][1], a["account_id"]


def _owners_by_txn(conn):
    return {r["txn_id"]: r["owner"] for r in ledger.list_transactions(conn, limit=1000)}


# --- migration from a populated 002 database ------------------------------------------------

def _objects(conn):
    return {(r["type"], r["name"]): r["sql"] for r in conn.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}


@pytest.fixture()
def v002(tmp_path, db_path):
    """A database migrated to 002_owner only, with two owners, accounts, txns and the rest."""
    migs = tmp_path / "migs002"
    migs.mkdir()
    for name in ("001_init.sql", "002_owner.sql"):
        shutil.copy(db.DEFAULT_MIGRATIONS_DIR / name, migs)
    conn = db.connect(db_path)
    assert db.migrate(conn, migs) == ["001_init.sql", "002_owner.sql"]
    conn.execute("INSERT INTO owner (name, created_at) VALUES ('Alex', ?)", (NOW,))
    conn.execute("INSERT INTO institution (name, created_at) VALUES ('Example Bank', ?)", (NOW,))
    conn.execute("INSERT INTO account (institution_id, owner_id, name, type, created_at) "
                 "VALUES (1, 1, 'Checking', 'checking', ?)", (NOW,))
    conn.execute("INSERT INTO account (owner_id, name, type, currency, created_at) "
                 "VALUES (2, 'Alex savings', 'savings', 'EUR', ?)", (NOW,))
    conn.execute("INSERT INTO category (name, kind) VALUES ('Groceries', 'expense')")
    conn.execute("INSERT INTO import_batch (source_sha256, format, imported_at) "
                 "VALUES ('abc', 'ofx', ?)", (NOW,))
    _txn(conn, 1, "2025-01-15", "k1")
    _txn(conn, 2, "2025-02-15", "k2", 999)
    conn.execute("UPDATE txn SET category_id = 1, import_batch_id = 1 WHERE txn_id = 1")
    conn.execute("INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, "
                 "ref_value, created_at) VALUES ('txn', 1, 'example', 'id', 'x', ?)", (NOW,))
    conn.commit()
    yield conn
    conn.close()


def test_migration_gives_every_account_one_initial_period(v002, tmp_path):
    conn = v002
    tables = ("owner", "institution", "account", "category", "import_batch", "txn",
              "external_ref")
    rows_before = {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")]
                   for t in tables}
    objects_before = _objects(conn)

    migs = tmp_path / "migs003"  # stop at 003; 004 is covered by test_category.py
    migs.mkdir()
    for name in ("001_init.sql", "002_owner.sql", "003_owner_period.sql"):
        shutil.copy(db.DEFAULT_MIGRATIONS_DIR / name, migs)
    assert db.migrate(conn, migs) == ["003_owner_period.sql"]

    assert _periods(conn) == [(1, 1, BEGINNING), (2, 2, BEGINNING)]
    for t in tables:
        after = [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")]
        if t == "txn":  # gains only the trailing, unset override column
            assert all(r[-1] is None for r in after)
            after = [r[:-1] for r in after]
        assert after == rows_before[t], t
    # Every 001/002 object is unchanged, except txn, which is altered in place (never rebuilt).
    objects_after = _objects(conn)
    added = ", owner_override_id INTEGER REFERENCES owner(owner_id)"
    for key, sql in objects_before.items():
        if key == ("table", "txn"):
            assert added in objects_after[key]
            assert objects_after[key].replace(added, "") == sql
        else:
            assert objects_after[key] == sql, key
    assert {("table", "account_owner_period"), ("view", "txn_owner"),
            ("index", "idx_txn_owner_override")} <= set(objects_after)
    strict = {r["name"]: r["strict"] for r in conn.execute("PRAGMA table_list")
              if r["schema"] == "main" and not r["name"].startswith("sqlite_")}
    assert all(strict[t] == 1 for t in db.CORE_TABLES)
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    _assert_invariants(conn)
    # The 002 triggers still hold.
    with pytest.raises(sqlite3.IntegrityError, match="account.owner_id"):
        conn.execute("INSERT INTO account (name, type, created_at) VALUES ('X', 'cash', ?)",
                     (NOW,))
    with pytest.raises(sqlite3.IntegrityError, match="account.owner_id"):
        conn.execute("UPDATE account SET owner_id = NULL")
    # The engine (which needs every migration) reads the rows with their derived owners.
    assert db.migrate(conn) == ["004_category_source.sql", "005_transfer_link.sql",
                                "006_account_rebind.sql", "007_tag.sql",
                                "008_balance.sql", "009_investment.sql",
                                "010_account_group.sql", "011_balance_document.sql",
                                "012_import_batch_account.sql", "013_transfer_dismissal.sql",
                                "014_txn_note.sql"]
    assert _owners_by_txn(conn) == {1: "Primary", 2: "Alex"}
    assert [h["owner"] for h in accounts.owner_history(conn, account="Alex savings")] == ["Alex"]


# --- database-level invariants under raw SQL ------------------------------------------------

@pytest.fixture(params=["OFF", "ON"], ids=["recursive_off", "recursive_on"])
def raw(request, conn):
    """Owners Primary (1) and Alex (2); account 1 changed to Alex on 2025-06-01; account 2 is
    Primary's from the beginning. recursive_triggers is on or off."""
    conn.execute(f"PRAGMA recursive_triggers = {request.param}")
    conn.execute("INSERT INTO owner (name, created_at) VALUES ('Alex', ?)", (NOW,))
    for name in ("A", "B"):
        conn.execute("INSERT INTO account (name, type, owner_id, created_at) "
                     "VALUES (?, 'cash', 1, ?)", (name, NOW))
    conn.execute("INSERT INTO account_owner_period (account_id, owner_id, effective_from, "
                 "created_at) VALUES (1, 2, '2025-06-01', ?)", (NOW,))
    conn.commit()
    return conn


def test_raw_insert_creates_the_initial_period_and_period_writes_sync_the_account(raw):
    assert _periods(raw) == [(1, 1, BEGINNING), (1, 2, "2025-06-01"), (2, 1, BEGINNING)]
    assert [tuple(r) for r in raw.execute(
        "SELECT account_id, owner_id FROM account ORDER BY 1")] == [(1, 2), (2, 1)]
    raw.execute("UPDATE account_owner_period SET owner_id = 1 WHERE effective_from = "
                "'2025-06-01'")
    assert raw.execute("SELECT owner_id FROM account WHERE account_id = 1").fetchone()[0] == 1
    raw.execute("UPDATE account_owner_period SET owner_id = 2 WHERE account_id = 2")
    assert raw.execute("SELECT owner_id FROM account WHERE account_id = 2").fetchone()[0] == 2
    raw.execute("DELETE FROM account_owner_period WHERE effective_from = '2025-06-01'")
    assert raw.execute("SELECT owner_id FROM account WHERE account_id = 1").fetchone()[0] == 1
    # A brand-new account through REPLACE INTO still gets its initial period.
    raw.execute("REPLACE INTO account (name, type, owner_id, created_at) "
                "VALUES ('C', 'cash', 2, ?)", (NOW,))
    assert _periods(raw, 3) == [(3, 2, BEGINNING)]
    _assert_invariants(raw)


@pytest.mark.parametrize("sql,match", [
    # account.owner_id cannot disagree with the latest period
    ("UPDATE account SET owner_id = 1 WHERE account_id = 1", "latest owner period"),
    ("UPDATE OR REPLACE account SET owner_id = 2 WHERE account_id = 2", "latest owner period"),
    ("INSERT INTO account (name, type, owner_id, created_at) VALUES ('A', 'cash', 1, 'x') "
     "ON CONFLICT (name) DO UPDATE SET owner_id = excluded.owner_id", "latest owner period"),
    ("INSERT OR REPLACE INTO account (account_id, name, type, owner_id, created_at) "
     "VALUES (1, 'A', 'cash', 1, 'x')", "latest owner period"),
    ("REPLACE INTO account (account_id, name, type, owner_id, created_at) "
     "VALUES (2, 'B', 'cash', 2, 'x')", "latest owner period"),
    # replacing or removing another account would orphan its periods
    ("REPLACE INTO account (name, type, owner_id, created_at) VALUES ('B', 'cash', 1, 'x')",
     "FOREIGN KEY"),
    ("UPDATE OR REPLACE account SET name = 'B' WHERE account_id = 1", "FOREIGN KEY"),
    ("UPDATE OR REPLACE account SET account_id = 2 WHERE account_id = 1",
     "account_id cannot change"),
    ("UPDATE account SET account_id = 99 WHERE account_id = 2", "account_id cannot change"),
    ("DELETE FROM account WHERE account_id = 2", "FOREIGN KEY"),
    # periods are never replaced, so no hidden delete can bypass the delete trigger
    ("INSERT OR REPLACE INTO account_owner_period (account_id, owner_id, effective_from, "
     "created_at) VALUES (1, 1, '0001-01-01', 'x')", "UNIQUE"),
    ("REPLACE INTO account_owner_period (account_owner_period_id, account_id, owner_id, "
     "effective_from, created_at) VALUES (1, 2, 1, '2025-01-01', 'x')", "UNIQUE"),
    ("INSERT OR IGNORE INTO account_owner_period (account_id, owner_id, effective_from, "
     "created_at) VALUES (1, 1, '2025-06-01', 'x')", "UNIQUE"),
    ("INSERT INTO account_owner_period (account_id, owner_id, effective_from, created_at) "
     "VALUES (1, 1, '2025-06-01', 'x') ON CONFLICT DO UPDATE SET owner_id = 1", "UNIQUE"),
    # a period's key cannot move
    ("UPDATE OR REPLACE account_owner_period SET effective_from = '0001-01-01' "
     "WHERE effective_from = '2025-06-01'", "cannot change"),
    ("UPDATE account_owner_period SET account_id = 2 WHERE effective_from = '2025-06-01'",
     "cannot change"),
    ("UPDATE account_owner_period SET account_owner_period_id = 99 WHERE account_id = 2",
     "cannot change"),
    # the initial period stays
    ("DELETE FROM account_owner_period WHERE account_id = 2", "initial owner period"),
    ("DELETE FROM account_owner_period", "initial owner period"),
    # dates are real and not before the beginning
    ("INSERT INTO account_owner_period (account_id, owner_id, effective_from, created_at) "
     "VALUES (2, 2, '2025-02-30', 'x')", "CHECK"),
    ("INSERT INTO account_owner_period (account_id, owner_id, effective_from, created_at) "
     "VALUES (2, 2, '0000-12-31', 'x')", "CHECK"),
    ("INSERT INTO account_owner_period (account_id, owner_id, effective_from, created_at) "
     "VALUES (2, 9, '2025-01-01', 'x')", "FOREIGN KEY"),
])
def test_raw_sql_cannot_break_the_invariants(raw, sql, match):
    before = (_periods(raw), [tuple(r) for r in raw.execute("SELECT * FROM account")])
    with pytest.raises(sqlite3.IntegrityError, match=match):
        raw.execute(sql)
    raw.rollback()
    assert (_periods(raw), [tuple(r) for r in raw.execute("SELECT * FROM account")]) == before
    _assert_invariants(raw)


def test_raw_replace_that_keeps_the_owner_is_allowed(raw):
    raw.execute("INSERT OR REPLACE INTO account (account_id, name, type, owner_id, created_at) "
                "VALUES (1, 'A renamed', 'cash', 2, 'x')")
    assert _periods(raw, 1) == [(1, 1, BEGINNING), (1, 2, "2025-06-01")]
    _assert_invariants(raw)


def test_override_must_name_a_real_owner(raw):
    _txn(raw, 1, "2025-01-01", "k")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        raw.execute("UPDATE txn SET owner_override_id = 9")


def test_account_without_transactions_can_be_deleted_with_deferred_foreign_keys(raw):
    raw.execute("PRAGMA defer_foreign_keys = ON")
    raw.execute("DELETE FROM account WHERE account_id = 2")
    raw.execute("DELETE FROM account_owner_period WHERE account_id = 2")
    raw.commit()
    assert _periods(raw) == [(1, 1, BEGINNING), (1, 2, "2025-06-01")]
    assert raw.execute("PRAGMA foreign_key_check").fetchall() == []


def test_deleting_an_account_but_leaving_a_period_fails_at_commit(raw):
    raw.execute("PRAGMA defer_foreign_keys = ON")
    raw.execute("DELETE FROM account WHERE account_id = 1")
    raw.execute("DELETE FROM account_owner_period WHERE account_id = 1 "
                "AND effective_from = '0001-01-01'")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        raw.commit()
    raw.rollback()
    _assert_invariants(raw)


@pytest.fixture(params=["OFF", "ON"], ids=["recursive_off", "recursive_on"])
def deferred(request, conn):
    """Owners 11 A, 12 B, 13 C; account 1 owned by A then B from 2020-01-01; account 2 by C."""
    conn.execute(f"PRAGMA recursive_triggers = {request.param}")
    for oid, name in ((11, "A"), (12, "B"), (13, "C")):
        conn.execute("INSERT INTO owner (owner_id, name, created_at) VALUES (?, ?, ?)",
                     (oid, name, NOW))
    conn.execute("INSERT INTO account (account_id, name, type, owner_id, created_at) "
                  "VALUES (1, 'acc1', 'checking', 11, 'x')")
    conn.execute("INSERT INTO account (account_id, name, type, owner_id, created_at) "
                  "VALUES (2, 'acc2', 'checking', 13, 'x')")
    conn.execute("INSERT INTO account_owner_period (account_id, owner_id, effective_from, "
                 "created_at) VALUES (1, 12, '2020-01-01', 'x')")
    conn.commit()
    return conn


@pytest.mark.parametrize("statements,match", [
    (["DELETE FROM account WHERE account_id = 1",
      "DELETE FROM account_owner_period WHERE account_id = 1 "
      "AND effective_from = '0001-01-01'",
      "INSERT INTO account (account_id, name, type, owner_id, created_at) "
      "VALUES (1, 'acc1', 'checking', 12, 'x')"], "none is the initial period"),
    (["INSERT INTO account_owner_period (account_id, owner_id, effective_from, created_at) "
      "VALUES (50, 11, '2020-01-01', 'x')",
      "INSERT INTO account (account_id, name, type, owner_id, created_at) "
      "VALUES (50, 'acc50', 'checking', 11, 'x')"], "no account for this owner period"),
    (["UPDATE account SET account_id = 99 WHERE account_id = 2",
      "DELETE FROM account_owner_period WHERE account_id = 2"], "account_id cannot change"),
    (["UPDATE OR REPLACE account SET account_id = 1 WHERE account_id = 2",
      "DELETE FROM account_owner_period WHERE account_id = 2"], "account_id cannot change"),
    # the key's aliases must not slip past the trigger
    (["UPDATE account SET rowid = 99 WHERE account_id = 2",
      "DELETE FROM account_owner_period WHERE account_id = 2"], "account_id cannot change"),
    (["UPDATE account SET _rowid_ = 99 WHERE account_id = 2",
      "DELETE FROM account_owner_period WHERE account_id = 2"], "account_id cannot change"),
    (["UPDATE OR REPLACE account SET oid = 1 WHERE account_id = 2",
      "DELETE FROM account_owner_period WHERE account_id = 2"], "account_id cannot change"),
    (["INSERT INTO account (account_id, name, type, owner_id, created_at) "
      "VALUES (2, 'acc2', 'checking', 13, 'x') ON CONFLICT (account_id) DO UPDATE SET rowid = 88",
      "DELETE FROM account_owner_period WHERE account_id = 2"], "account_id cannot change"),
], ids=["reinsert_without_initial", "period_before_account", "renumber", "renumber_replace",
        "renumber_rowid", "renumber__rowid_", "renumber_replace_oid", "renumber_upsert_rowid"])
def test_deferred_foreign_keys_cannot_break_the_invariants(deferred, statements, match):
    before = (_periods(deferred), [tuple(r) for r in deferred.execute("SELECT * FROM account")])
    deferred.execute("PRAGMA defer_foreign_keys = ON")
    with pytest.raises(sqlite3.IntegrityError, match=match):
        for sql in statements:
            deferred.execute(sql)
        deferred.commit()
    deferred.rollback()
    assert (_periods(deferred),
            [tuple(r) for r in deferred.execute("SELECT * FROM account")]) == before
    _assert_invariants(deferred)
    assert deferred.execute("PRAGMA foreign_key_check").fetchall() == []


def test_reinserting_a_deleted_account_adopts_its_consistent_history(deferred):
    deferred.execute("PRAGMA defer_foreign_keys = ON")
    deferred.execute("DELETE FROM account WHERE account_id = 1")
    with pytest.raises(sqlite3.IntegrityError, match="latest owner period"):
        deferred.execute("INSERT INTO account (account_id, name, type, owner_id, created_at) "
                         "VALUES (1, 'acc1', 'checking', 11, 'x')")
    deferred.execute("INSERT INTO account (account_id, name, type, owner_id, created_at) "
                     "VALUES (1, 'acc1', 'checking', 12, 'x')")
    deferred.commit()
    assert _periods(deferred, 1) == [(1, 11, BEGINNING), (1, 12, "2020-01-01")]
    _assert_invariants(deferred)


# --- the derived transaction owner ----------------------------------------------------------

@pytest.fixture()
def changed(conn):
    """Checking: Primary from the beginning, Alex from 2025-03-01, Sam from 2025-06-01."""
    accounts.add_owner(conn, name="Alex")
    accounts.add_owner(conn, name="Sam")
    accounts.add_account(conn, name="Checking", type="checking")
    for n, posted_on in enumerate(("2025-02-28", "2025-03-01", "2025-03-02", "2025-05-31",
                                   "2025-06-01", "2025-07-01"), start=1):
        _txn(conn, 1, posted_on, f"k{n}")
    conn.commit()
    accounts.set_account_owner(conn, account="Checking", owner="Alex",
                               effective_from="2025-03-01")
    accounts.set_account_owner(conn, account="Checking", owner="Sam",
                               effective_from="2025-06-01")
    return conn


def test_owner_before_on_and_after_boundaries(changed):
    assert _owners_by_txn(changed) == {1: "Primary", 2: "Alex", 3: "Alex", 4: "Alex",
                                       5: "Sam", 6: "Sam"}
    assert accounts.list_accounts(changed)[0]["owner"] == "Sam"  # the current owner
    assert accounts.owner_history(changed, account="Checking") == [
        {"effective_from": None, "owner": "Primary"},
        {"effective_from": "2025-03-01", "owner": "Alex"},
        {"effective_from": "2025-06-01", "owner": "Sam"},
    ]
    # Removing the middle change hands its transactions back to the earlier owner.
    accounts.unset_owner_change(changed, account="Checking", effective_from="2025-03-01")
    assert _owners_by_txn(changed) == {1: "Primary", 2: "Primary", 3: "Primary",
                                       4: "Primary", 5: "Sam", 6: "Sam"}


def test_override_wins_and_clearing_restores_the_derived_owner(changed):
    row = ledger.set_txn_owner(changed, txn_id=2, owner="Primary")  # a boundary-day exception
    assert (row["txn_id"], row["owner"], row["owner_overridden"]) == (2, "Primary", True)
    rows = {r["txn_id"]: r for r in ledger.list_transactions(changed)}
    assert rows[2]["owner"] == "Primary" and rows[2]["owner_overridden"] is True
    assert rows[3]["owner"] == "Alex" and rows[3]["owner_overridden"] is False
    assert [r["txn_id"] for r in ledger.list_transactions(changed, owner="Primary")] == [2, 1]
    assert [r["txn_id"] for r in ledger.list_transactions(changed, owner="Alex")] == [4, 3]
    # An override equal to the period owner still pins it if the history changes later.
    ledger.set_txn_owner(changed, txn_id=6, owner="Sam")
    accounts.unset_owner_change(changed, account="Checking", effective_from="2025-06-01")
    assert _owners_by_txn(changed)[6] == "Sam" and _owners_by_txn(changed)[5] == "Alex"
    row = ledger.set_txn_owner(changed, txn_id=2, owner=None)
    assert (row["owner"], row["owner_overridden"]) == ("Alex", False)
    with pytest.raises(ValueError, match="no owner override to clear"):
        ledger.set_txn_owner(changed, txn_id=2, owner=None)


def test_unset_owner_change_merges_equal_neighbours(changed):
    # Primary, Alex from 2025-03-01, Primary from 2025-06-01 (A, B, A).
    accounts.unset_owner_change(changed, account="Checking", effective_from="2025-06-01")
    accounts.set_account_owner(changed, account="Checking", owner="Primary",
                               effective_from="2025-06-01")
    result = accounts.unset_owner_change(changed, account="Checking",
                                         effective_from="2025-03-01")
    assert accounts.owner_history(changed, account="Checking") == [
        {"effective_from": None, "owner": "Primary"}]
    assert result["removed"] == "2025-03-01"
    assert result["merged_boundary"] == "2025-06-01"
    assert result["owner"] == "Primary"
    assert set(_owners_by_txn(changed).values()) == {"Primary"}
    _assert_invariants(changed)


@pytest.mark.parametrize("removed,history", [
    # A, B, C: removing the middle leaves A, C (different neighbours).
    ("2025-03-01", [(None, "Primary"), ("2025-06-01", "Sam")]),
    # A, B, C: removing the last leaves A, B.
    ("2025-06-01", [(None, "Primary"), ("2025-03-01", "Alex")]),
], ids=["middle_differs", "last"])
def test_unset_owner_change_without_merge(changed, removed, history):
    result = accounts.unset_owner_change(changed, account="Checking", effective_from=removed)
    assert [(h["effective_from"], h["owner"]) for h in
            accounts.owner_history(changed, account="Checking")] == history
    assert result["removed"] == removed
    assert result["merged_boundary"] is None
    _assert_invariants(changed)


def test_set_owner_replaces_the_period_starting_on_that_date(changed):
    accounts.set_account_owner(changed, account="Checking", owner="Primary",
                               effective_from="2025-06-01")
    assert [(h["effective_from"], h["owner"]) for h in
            accounts.owner_history(changed, account="Checking")] == [
        (None, "Primary"), ("2025-03-01", "Alex"), ("2025-06-01", "Primary")]
    assert accounts.list_accounts(changed)[0]["owner"] == "Primary"


# --- CLI ------------------------------------------------------------------------------------

@pytest.fixture()
def cli_db(capsys, db_path):
    """Owners Primary and Alex; Checking (Primary) with txns around 2025-06-01."""
    assert run(capsys, "--db", db_path, "migrate")[0] == 0
    run(capsys, "--db", db_path, "owner", "add", "--name", "Alex")
    run(capsys, "--db", db_path, "account", "add", "--name", "Checking", "--type", "checking")
    conn = db.connect(db_path)
    for n, posted_on in enumerate(("2025-05-30", "2025-05-31", "2025-06-01", "2025-06-02",
                                   "2025-06-03"), start=1):
        _txn(conn, 1, posted_on, f"k{n}")
    conn.commit()
    conn.close()
    return db_path


def test_cli_set_owner_from_history_and_unset(capsys, cli_db):
    p = cli_db
    rc, out, _ = run(capsys, "--db", p, "account", "set-owner", "--account", "Checking",
                     "--owner", "Alex", "--from", "2025-06-01")
    assert rc == 0 and out == ("account #1: Checking belongs to Alex from 2025-06-01 "
                               "(current owner Alex)\n")
    rc, out, _ = run(capsys, "--db", p, "account", "set-owner", "--account", "Checking",
                     "--owner", "Primary", "--from", "2025-06-03")
    assert rc == 0 and out.endswith("(current owner Primary)\n")
    rc, out, _ = run(capsys, "--db", p, "account", "owner-history", "--account", "Checking")
    assert rc == 0 and out.splitlines() == [
        "beginning   Primary", "2025-06-01  Alex", "2025-06-03  Primary"]
    rc, out, _ = run(capsys, "--db", p, "account", "owner-history", "--account", "Checking",
                     "--json")
    assert json.loads(out) == [{"effective_from": None, "owner": "Primary"},
                               {"effective_from": "2025-06-01", "owner": "Alex"},
                               {"effective_from": "2025-06-03", "owner": "Primary"}]
    # account list --owner filters by the current owner; txn list --owner by the derived one.
    rc, out, _ = run(capsys, "--db", p, "account", "list", "--owner", "Alex", "--json")
    assert json.loads(out) == []
    rc, out, _ = run(capsys, "--db", p, "txn", "list", "--owner", "Alex", "--json")
    rows = json.loads(out)
    assert [(r["posted_on"], r["owner"], r["owner_overridden"]) for r in rows] == [
        ("2025-06-02", "Alex", False), ("2025-06-01", "Alex", False)]

    rc, out, _ = run(capsys, "--db", p, "account", "unset-owner-change", "--account",
                     "Checking", "--from", "2025-06-03")
    assert rc == 0 and out == ("account #1: Checking - owner change on 2025-06-03 removed "
                               "(current owner Alex)\n")
    rc, out, _ = run(capsys, "--db", p, "account", "list", "--owner", "Alex", "--json")
    assert [r["name"] for r in json.loads(out)] == ["Checking"]


def test_cli_unset_owner_change_reports_merge(capsys, cli_db):
    p = cli_db

    def build():
        for owner, on in (("Alex", "2025-06-01"), ("Primary", "2025-06-03")):
            assert run(capsys, "--db", p, "account", "set-owner", "--account", "Checking",
                       "--owner", owner, "--from", on)[0] == 0

    build()
    rc, out, _ = run(capsys, "--db", p, "account", "unset-owner-change", "--account",
                     "Checking", "--from", "2025-06-01")
    assert rc == 0 and out == ("account #1: Checking - owner change on 2025-06-01 removed; "
                               "the change on 2025-06-03 was removed too, since the owner "
                               "before and after was the same (current owner Primary)\n")
    rc, out, _ = run(capsys, "--db", p, "account", "owner-history", "--account", "Checking")
    assert rc == 0 and out == "beginning   Primary\n"

    build()
    rc, out, _ = run(capsys, "--db", p, "account", "unset-owner-change", "--account",
                     "Checking", "--from", "2025-06-01", "--json")
    assert rc == 0
    result = json.loads(out)
    assert (result["removed"], result["merged_boundary"], result["owner"]) == (
        "2025-06-01", "2025-06-03", "Primary")
    rc, out, _ = run(capsys, "--db", p, "account", "owner-history", "--account", "Checking")
    assert rc == 0 and out == "beginning   Primary\n"


def test_cli_set_owner_without_from(capsys, cli_db):
    p = cli_db
    rc, out, _ = run(capsys, "--db", p, "account", "set-owner", "--account", "Checking",
                     "--owner", "Alex")
    assert rc == 0 and out == "account #1: Checking now belongs to Alex\n"
    rc, out, _ = run(capsys, "--db", p, "account", "owner-history", "--account", "Checking")
    assert out == "beginning   Alex\n"  # the whole history moved
    run(capsys, "--db", p, "account", "set-owner", "--account", "Checking", "--owner",
        "Primary", "--from", "2025-06-01")
    rc, out, err = run(capsys, "--db", p, "account", "set-owner", "--account", "Checking",
                       "--owner", "Alex")
    assert rc == 1 and out == "" and "--from" in err and "owner-history" in err
    rc, out, _ = run(capsys, "--db", p, "account", "owner-history", "--account", "Checking",
                     "--json")
    assert [h["owner"] for h in json.loads(out)] == ["Alex", "Primary"]  # unchanged


@pytest.mark.parametrize("argv,match", [
    (["account", "set-owner", "--account", "Checking", "--owner", "Primary"],
     "already belongs to that owner from the beginning"),
    (["account", "set-owner", "--account", "Checking", "--owner", "Primary", "--from",
      "2025-06-01"], "already belongs to that owner on 2025-06-01"),
    (["account", "set-owner", "--account", "Checking", "--owner", "Alex", "--from",
      (date.today() + timedelta(days=1)).isoformat()], "in the future"),
    (["account", "set-owner", "--account", "Checking", "--owner", "Alex", "--from",
      "2025-02-30"], "real date"),
    (["account", "set-owner", "--account", "Checking", "--owner", "Alex", "--from",
      "June 1"], "real date"),
    (["account", "set-owner", "--account", "Nope", "--owner", "Alex", "--from",
      "2025-06-01"], "no account named 'Nope'"),
    (["account", "set-owner", "--account", "Checking", "--owner", "Nobody", "--from",
      "2025-06-01"], "no owner named 'Nobody'"),
    (["account", "owner-history", "--account", "Nope"], "no account named 'Nope'"),
    (["account", "unset-owner-change", "--account", "Checking", "--from", "0001-01-01"],
     "initial owner period cannot be removed"),
    (["account", "unset-owner-change", "--account", "Checking", "--from", "2025-06-01"],
     "no owner change on 2025-06-01"),
    (["account", "unset-owner-change", "--account", "Checking", "--from", "2025-13-01"],
     "real date"),
    (["txn", "set-owner", "--txn", "99", "--owner", "Alex"], "no transaction #99"),
    (["txn", "set-owner", "--txn", "1", "--owner", "Nobody"], "no owner named 'Nobody'"),
    (["txn", "set-owner", "--txn", "1", "--clear"], "no owner override to clear"),
    (["txn", "set-owner", "--txn", "0", "--clear"], "txn id must be between 1 and"),
    (["txn", "set-owner", "--txn", "99999999999999999999", "--owner", "Alex"],
     "txn id must be between 1 and 9223372036854775807"),
    (["txn", "list", "--offset", "99999999999999999999"], "offset must be between 0 and"),
    (["account", "set-owner", "--account", "Checking", "--owner", "Alex", "--from",
      "0001-01-01"], "not after the beginning - use --from-beginning"),
    (["account", "set-owner", "--account", "Checking", "--owner", "Primary",
      "--from-beginning"], "already belongs to that owner from the beginning"),
])
def test_cli_refusals(capsys, cli_db, argv, match):
    conn = db.connect(cli_db)
    before = (_periods(conn), [tuple(r) for r in conn.execute("SELECT * FROM txn")])
    conn.close()
    rc, out, err = run(capsys, "--db", cli_db, *argv)
    assert rc == 1 and out == "" and err.startswith("error:") and match in err
    conn = db.connect(cli_db)
    assert (_periods(conn), [tuple(r) for r in conn.execute("SELECT * FROM txn")]) == before
    conn.close()


def test_cli_unknown_owner_lists_no_owners(capsys, cli_db):
    for argv in (["account", "set-owner", "--account", "Checking", "--owner", "Nobody",
                  "--from", "2025-06-01"],
                 ["txn", "set-owner", "--txn", "1", "--owner", "Nobody"]):
        rc, _, err = run(capsys, "--db", cli_db, *argv)
        assert rc == 1 and "pf owner add" in err
        assert "Alex" not in err and "Primary" not in err


def test_cli_txn_set_owner_needs_exactly_one_of_owner_or_clear(capsys, cli_db):
    for argv in (["txn", "set-owner", "--txn", "1"],
                 ["txn", "set-owner", "--txn", "1", "--owner", "Alex", "--clear"]):
        with pytest.raises(SystemExit):
            cli.main(["--db", str(cli_db), *argv])


def test_cli_txn_set_owner_and_list_with_paging(capsys, cli_db):
    p = cli_db
    run(capsys, "--db", p, "account", "set-owner", "--account", "Checking", "--owner", "Alex",
        "--from", "2025-06-01")
    rc, out, _ = run(capsys, "--db", p, "txn", "set-owner", "--txn", "2", "--owner", "Alex")
    assert rc == 0 and out == "txn #2: owner Alex (override)\n"
    rc, out, _ = run(capsys, "--db", p, "txn", "set-owner", "--txn", "3", "--owner", "Primary")
    assert rc == 0 and out == "txn #3: owner Primary (override)\n"

    def ids(*extra):
        rc, out, _ = run(capsys, "--db", p, "txn", "list", "--owner", "Alex", "--json", *extra)
        assert rc == 0
        return [(r["txn_id"], r["owner_overridden"]) for r in json.loads(out)]

    assert ids() == [(5, False), (4, False), (2, True)]
    assert ids("--limit", "2") == [(5, False), (4, False)]
    assert ids("--limit", "2", "--offset", "2") == [(2, True)]
    assert ids("--offset", "3") == []
    assert ids("--since", "2025-06-01", "--until", "2025-06-02") == [(4, False)]
    rc, out, _ = run(capsys, "--db", p, "txn", "list", "--owner", "Primary", "--json")
    assert [r["txn_id"] for r in json.loads(out)] == [3, 1]

    rc, out, _ = run(capsys, "--db", p, "txn", "set-owner", "--txn", "3", "--clear")
    assert rc == 0 and out == ("txn #3: owner override cleared; owner Alex (from the "
                               "account's owner history)\n")
    assert ids() == [(5, False), (4, False), (3, False), (2, True)]


def test_hostile_names_are_sanitised_in_the_new_outputs(capsys, cli_db):
    p = cli_db
    for argv in (["txn", "set-owner", "--txn", "1", "--owner", HOSTILE],
                 ["account", "set-owner", "--account", "Checking", "--owner", HOSTILE,
                  "--from", "2025-06-01"],
                 ["account", "owner-history", "--account", HOSTILE]):
        rc, out, err = run(capsys, "--db", p, *argv)
        assert rc == 1 and err.startswith("error:") and "bidi" in err
        assert "\u202e" not in out + err and "\u200b" not in out + err
    run(capsys, "--db", p, "owner", "add", "--name", "Sam")
    conn = db.connect(p)  # written past the engine, e.g. by another tool
    conn.execute("UPDATE owner SET name = ? WHERE name = 'Alex'", (HOSTILE,))
    conn.execute("INSERT INTO account_owner_period (account_id, owner_id, effective_from, "
                 "created_at) VALUES (1, 2, '2025-06-01', ?)", (NOW,))
    conn.execute("UPDATE txn SET owner_override_id = 1 WHERE txn_id = 3")
    conn.commit()
    conn.close()
    for argv, expected in (
        (["account", "owner-history", "--account", "Checking"],
         "beginning   Primary\n2025-06-01  Al ex \n"),
        (["account", "set-owner", "--account", "Checking", "--owner", "Sam", "--from",
          "2025-05-31"],
         "account #1: Checking belongs to Sam from 2025-05-31 (current owner Al ex )\n"),
        (["account", "unset-owner-change", "--account", "Checking", "--from", "2025-05-31"],
         "account #1: Checking - owner change on 2025-05-31 removed (current owner Al ex )\n"),
        (["txn", "set-owner", "--txn", "3", "--clear"],
         "txn #3: owner override cleared; owner Al ex  (from the account's owner history)\n"),
    ):
        rc, out, err = run(capsys, "--db", p, *argv)
        assert rc == 0 and out == expected and err == "", argv
    rc, out, _ = run(capsys, "--db", p, "account", "owner-history", "--account", "Checking",
                     "--json")
    assert "\u202e" not in out and json.loads(out)[1]["owner"] == HOSTILE
    rc, out, _ = run(capsys, "--db", p, "txn", "list", "--json")
    assert "\u202e" not in out and json.loads(out)[0]["owner"] == HOSTILE


# --- MCP ------------------------------------------------------------------------------------

def test_mcp_owner_history_and_derived_txn_owner(changed):
    assert mcp_server.account_owner_history(changed, "Checking") == \
        accounts.owner_history(changed, account="Checking")
    assert [h["effective_from"] for h in mcp_server.account_owner_history(changed, "Checking")] \
        == [None, "2025-03-01", "2025-06-01"]
    with pytest.raises(mcp_server.ToolError, match="no account named 'Nope'"):
        mcp_server.account_owner_history(changed, "Nope")
    ledger.set_txn_owner(changed, txn_id=1, owner="Sam")
    rows = mcp_server.txn_list(changed, owner="Sam")
    assert rows == ledger.list_transactions(changed, owner="Sam")
    assert [(r["txn_id"], r["owner_overridden"]) for r in rows] == [(6, False), (5, False),
                                                                  (1, True)]


def test_mcp_has_no_owner_period_or_override_write_tool():
    assert "account_owner_history" in mcp_server.READ_ONLY_TOOLS
    assert mcp_server.WRITE_TOOLS == ("import_file", "import_extraction", "categorize",
                                      "txn_set_category", "import_batch_record_filed",
                                      "txn_set_tags", "balance_record_filed", "txn_set_note")
    for verb in ("account_set_owner", "set_account_owner", "unset_owner_change",
                 "account_unset_owner_change", "txn_set_owner", "set_txn_owner"):
        assert verb not in mcp_server.TOOL_NAMES and not hasattr(mcp_server, verb)


# --- imports across an owner change ---------------------------------------------------------

def test_import_across_an_owner_change_splits_owners_at_the_boundary(conn, write_ofx):
    accounts.add_owner(conn, name="Alex")
    accounts.add_account(conn, name="Checking", type="checking")
    accounts.set_account_owner(conn, account="Checking", owner="Alex",
                               effective_from="2025-01-15")
    path = write_ofx("jan.ofx", build_ofx(
        [txn("F1", dt="20250110"), txn("F2", dt="20250114"), txn("F3", dt="20250115"),
         txn("F4", dt="20250120")], start="20250101", end="20250131"))
    key = importer.key_path_for(conn.execute("PRAGMA database_list").fetchone()["file"])
    result = importer.import_ofx(conn, path, account="Checking", key_path=key)
    assert result["status"] == "imported" and result["counts"]["new"] == 4
    assert conn.execute("SELECT COUNT(*) FROM txn WHERE owner_override_id IS NOT NULL"
                        ).fetchone()[0] == 0
    rows = sorted(ledger.list_transactions(conn), key=lambda r: r["posted_on"])
    assert [(r["posted_on"], r["owner"], r["owner_overridden"]) for r in rows] == [
        ("2025-01-10", "Primary", False), ("2025-01-14", "Primary", False),
        ("2025-01-15", "Alex", False), ("2025-01-20", "Alex", False)]
    # Re-importing the same file is still detected, and the owner history is untouched.
    again = importer.import_ofx(conn, path, account="Checking", key_path=key)
    assert again["status"] == "already_imported"
    assert [h["owner"] for h in accounts.owner_history(conn, account="Checking")] == [
        "Primary", "Alex"]


# --- regressions ----------------------------------------------------------------------------

def test_txn_before_the_sentinel_belongs_to_the_initial_owner(changed):
    _txn(changed, 1, "0000-06-01", "ancient")
    changed.commit()
    rows = ledger.list_transactions(changed, owner="Primary")
    assert [(r["posted_on"], r["owner"]) for r in rows][-1] == ("0000-06-01", "Primary")


def test_set_owner_from_beginning_changes_only_the_initial_period(capsys, cli_db):
    p = cli_db
    run(capsys, "--db", p, "owner", "add", "--name", "Sam")
    run(capsys, "--db", p, "account", "set-owner", "--account", "Checking", "--owner", "Alex",
        "--from", "2025-06-01")
    rc, out, err = run(capsys, "--db", p, "account", "set-owner", "--account", "Checking",
                       "--owner", "Sam")
    assert rc == 1 and "--from-beginning" in err
    rc, out, _ = run(capsys, "--db", p, "account", "set-owner", "--account", "Checking",
                     "--owner", "Sam", "--from-beginning")
    assert rc == 0 and out == ("account #1: Checking belongs to Sam from the beginning "
                               "(current owner Alex)\n")
    rc, out, _ = run(capsys, "--db", p, "account", "owner-history", "--account", "Checking")
    assert out.splitlines() == ["beginning   Sam", "2025-06-01  Alex"]
    with pytest.raises(SystemExit):
        cli.main(["--db", str(p), "account", "set-owner", "--account", "Checking", "--owner",
                  "Sam", "--from", "2025-06-01", "--from-beginning"])
    with pytest.raises(ValueError, match="either --from or --from-beginning"):
        conn = db.connect(p)
        try:
            accounts.set_account_owner(conn, account="Checking", owner="Primary",
                                       effective_from="2025-07-01", from_beginning=True)
        finally:
            conn.close()


def test_redundant_boundaries_are_refused(changed):
    # Periods: beginning Primary, 2025-03-01 Alex, 2025-06-01 Sam.
    before = accounts.owner_history(changed, account="Checking")
    with pytest.raises(ValueError, match="before 2025-03-01 - to undo .* unset-owner-change"):
        accounts.set_account_owner(changed, account="Checking", owner="Primary",
                                   effective_from="2025-03-01")
    with pytest.raises(ValueError, match="before 2025-06-01 - to undo .* unset-owner-change"):
        accounts.set_account_owner(changed, account="Checking", owner="Alex",
                                   effective_from="2025-06-01")
    with pytest.raises(ValueError, match="changes to that owner on 2025-06-01 .* "
                                         "unset-owner-change --from 2025-06-01"):
        accounts.set_account_owner(changed, account="Checking", owner="Sam",
                                   effective_from="2025-04-01")
    with pytest.raises(ValueError, match="changes to that owner on 2025-03-01"):
        accounts.set_account_owner(changed, account="Checking", owner="Alex",
                                   from_beginning=True)
    with pytest.raises(ValueError, match="already belongs to that owner on 2025-04-01"):
        accounts.set_account_owner(changed, account="Checking", owner="Alex",
                                   effective_from="2025-04-01")
    assert accounts.owner_history(changed, account="Checking") == before


def test_setting_the_same_override_again_is_refused(changed):
    ledger.set_txn_owner(changed, txn_id=1, owner="Sam")
    with pytest.raises(ValueError, match="already overridden to that owner"):
        ledger.set_txn_owner(changed, txn_id=1, owner="Sam")
    with pytest.raises(ValueError, match="txn id must be between 1 and"):
        ledger.set_txn_owner(changed, txn_id=2**63, owner="Sam")


def test_huge_offset_is_a_tool_error_not_a_crash(changed):
    with pytest.raises(mcp_server.ToolError, match="offset must be between 0 and"):
        mcp_server.txn_list(changed, offset=2**63)
    assert mcp_server.txn_list(changed, offset=2**63 - 1) == []


def test_account_list_sanitises_hostile_account_and_institution_names(capsys, cli_db):
    run(capsys, "--db", cli_db, "account", "add", "--name", "Savings", "--type", "savings",
        "--institution", "Example Bank")
    conn = db.connect(cli_db)  # written past the engine, e.g. by another tool
    conn.execute("UPDATE account SET name = ? WHERE name = 'Checking'", ("Check\x1b[2Jing",))
    conn.execute("UPDATE institution SET name = ?", ("Example\x1b]0;x\x07 Bank",))
    conn.commit()
    conn.close()
    rc, out, _ = run(capsys, "--db", cli_db, "account", "list")
    assert rc == 0 and "\x1b" not in out and "\x07" not in out
    assert out.splitlines() == ["#1  Check [2Jing  checking  USD  owner Primary  group liquid",
                                "#2  Savings  savings  USD  @ Example ]0;x  Bank  owner Primary"
                                "  group liquid"]

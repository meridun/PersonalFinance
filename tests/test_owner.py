"""Owners (002_owner): the migration, schema enforcement, engine, CLI and MCP surface.

Every name here is invented ("Primary" is the default the migration creates).
"""

import json
import shutil
import sqlite3

import pytest

from personalfinance import accounts, cli, db, ledger, mcp_server

NOW = "2026-01-01T00:00:00+00:00"
HOSTILE = "Al\u202eex\u200b"  # a bidi override and a zero-width space


def run(capsys, *argv):
    rc = cli.main([str(a) for a in argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


def _txn(conn, account_id, amount, key, posted_on="2026-01-15"):
    conn.execute(
        "INSERT INTO txn (account_id, posted_on, amount_minor, dedup_key, created_at) "
        "VALUES (?, ?, ?, ?, ?)", (account_id, posted_on, amount, key, NOW))


# --- migration from a 001-only database -----------------------------------------------------

def _objects(conn, kind):
    return {r["name"]: r["sql"] for r in conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = ? AND name NOT LIKE 'sqlite_%'",
        (kind,))}


@pytest.fixture()
def v001(tmp_path, db_path):
    """A database migrated to 001_init only, holding accounts, transactions and the rest."""
    migs = tmp_path / "migs001"
    migs.mkdir()
    shutil.copy(db.DEFAULT_MIGRATIONS_DIR / "001_init.sql", migs)
    conn = db.connect(db_path)
    assert db.migrate(conn, migs) == ["001_init.sql"]
    conn.execute("INSERT INTO institution (name, created_at) VALUES ('Example Bank', ?)", (NOW,))
    conn.execute("INSERT INTO account (institution_id, name, type, opened_on, created_at) "
                 "VALUES (1, 'Checking', 'checking', '2020-01-31', ?)", (NOW,))
    conn.execute("INSERT INTO account (name, type, currency, created_at) "
                 "VALUES ('Card', 'credit_card', 'EUR', ?)", (NOW,))
    conn.execute("INSERT INTO category (name, kind) VALUES ('Groceries', 'expense')")
    conn.execute("INSERT INTO import_batch (source_sha256, format, imported_at) "
                 "VALUES ('abc', 'ofx', ?)", (NOW,))
    _txn(conn, 1, -1250, "k1")
    _txn(conn, 2, 999, "k2")
    conn.execute("UPDATE txn SET category_id = 1, import_batch_id = 1 WHERE txn_id = 1")
    conn.execute("INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, "
                 "ref_value, created_at) VALUES ('txn', 1, 'example', 'id', 'x', ?)", (NOW,))
    conn.commit()
    yield conn
    conn.close()


def test_migration_assigns_default_owner_and_keeps_everything(v001, tmp_path):
    conn = v001
    tables = ("institution", "account", "category", "import_batch", "txn", "external_ref")
    rows_before = {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")]
                   for t in tables}
    tables_before, indexes_before = _objects(conn, "table"), _objects(conn, "index")

    migs = tmp_path / "migs002"  # stop at 002; 003 is covered by test_owner_period.py
    migs.mkdir()
    for name in ("001_init.sql", "002_owner.sql"):
        shutil.copy(db.DEFAULT_MIGRATIONS_DIR / name, migs)
    assert db.migrate(conn, migs) == ["002_owner.sql"]

    owners = [tuple(r) for r in conn.execute("SELECT owner_id, name, is_default FROM owner")]
    assert owners == [(1, "Primary", 1)]
    assert [r[0] for r in conn.execute("SELECT owner_id FROM account")] == [1, 1]
    # Every row survives unchanged; account only gains the trailing owner_id column.
    for t in tables:
        after = [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")]
        if t == "account":
            after = [r[:-1] for r in after]
        assert after == rows_before[t], t
    # Every 001 table and index is still there, with the same definition (account is altered
    # in place, never recreated), plus the new objects.
    tables_after, indexes_after = _objects(conn, "table"), _objects(conn, "index")
    for name, sql in tables_before.items():
        if name != "account":
            assert tables_after[name] == sql, name
    added = ", owner_id INTEGER REFERENCES owner(owner_id)"
    assert added in tables_after["account"]
    assert tables_after["account"].replace(added, "") == tables_before["account"]
    assert indexes_before.items() <= indexes_after.items()
    assert {"idx_owner_one_default", "idx_account_owner"} <= set(indexes_after)
    strict = {r["name"]: r["strict"] for r in conn.execute("PRAGMA table_list")
              if r["schema"] == "main" and not r["name"].startswith("sqlite_")}
    assert all(strict[t] == 1 for t in ("owner",) + tables)
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    # The 001 constraints are still enforced on the altered table.
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        conn.execute("INSERT INTO account (name, type, owner_id, created_at) "
                     "VALUES ('X', 'piggy_bank', 1, ?)", (NOW,))
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        conn.execute("INSERT INTO account (name, type, owner_id, created_at) "
                     "VALUES ('Card', 'cash', 1, ?)", (NOW,))
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        _txn(conn, 99, 1, "k3")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        conn.execute("UPDATE account SET owner_id = 99 WHERE account_id = 1")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        conn.execute("DELETE FROM owner")
    # The engine reads the migrated rows with their owner (once the later migrations ran).
    db.migrate(conn)
    assert [a["owner"] for a in accounts.list_accounts(conn)] == ["Primary", "Primary"]
    assert {t["owner"] for t in ledger.list_transactions(conn)} == {"Primary"}


# --- schema enforcement ---------------------------------------------------------------------

def _raw_account(conn, owner_id, name="A"):
    conn.execute("INSERT INTO account (name, type, owner_id, created_at) VALUES (?, 'cash', ?, ?)",
                 (name, owner_id, NOW))


def test_account_without_owner_rejected(conn):
    with pytest.raises(sqlite3.IntegrityError, match="account.owner_id"):
        conn.execute("INSERT INTO account (name, type, created_at) VALUES ('A', 'cash', ?)",
                     (NOW,))
    with pytest.raises(sqlite3.IntegrityError, match="account.owner_id"):
        _raw_account(conn, None)
    _raw_account(conn, 1)
    with pytest.raises(sqlite3.IntegrityError, match="account.owner_id"):
        conn.execute("UPDATE account SET owner_id = NULL")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        _raw_account(conn, 42, name="B")


def test_only_one_default_owner(conn):
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        conn.execute("INSERT INTO owner (name, is_default, created_at) VALUES ('Alex', 1, ?)",
                     (NOW,))
    conn.execute("INSERT INTO owner (name, created_at) VALUES ('Alex', ?)", (NOW,))
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        conn.execute("UPDATE owner SET is_default = 1 WHERE name = 'Alex'")
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        conn.execute("UPDATE owner SET is_default = 2 WHERE name = 'Alex'")


@pytest.mark.parametrize("name,match", [("", "CHECK"), ("   ", "CHECK"), ("Primary", "UNIQUE")])
def test_blank_or_duplicate_owner_names_rejected(conn, name, match):
    with pytest.raises(sqlite3.IntegrityError, match=match):
        conn.execute("INSERT INTO owner (name, created_at) VALUES (?, ?)", (name, NOW))


# --- CLI ------------------------------------------------------------------------------------

@pytest.fixture()
def migrated(capsys, db_path):
    assert run(capsys, "--db", db_path, "migrate")[0] == 0
    return db_path


def test_owner_add_list_rename(capsys, migrated):
    rc, out, _ = run(capsys, "--db", migrated, "owner", "list")
    assert rc == 0 and out == "#1  Primary  0 account(s)  (default)\n"
    rc, out, _ = run(capsys, "--db", migrated, "owner", "add", "--name", "  Alex ")
    assert rc == 0 and out == "added owner #2: Alex\n"
    rc, _, err = run(capsys, "--db", migrated, "owner", "add", "--name", "Alex")
    assert rc == 1 and "already exists" in err
    rc, _, err = run(capsys, "--db", migrated, "owner", "add", "--name", "  ")
    assert rc == 1 and err.startswith("error:")

    rc, out, _ = run(capsys, "--db", migrated, "owner", "rename", "--name", "Primary",
                     "--to", "Sam")
    assert rc == 0 and out == "renamed owner #1 to Sam\n"
    rc, _, err = run(capsys, "--db", migrated, "owner", "rename", "--name", "Sam", "--to", "Alex")
    assert rc == 1 and "already exists" in err
    rc, _, err = run(capsys, "--db", migrated, "owner", "rename", "--name", "Nobody",
                     "--to", "X")
    assert rc == 1 and "no owner named 'Nobody'" in err

    rc, out, _ = run(capsys, "--db", migrated, "owner", "list", "--json")
    assert rc == 0 and json.loads(out) == [
        {"owner_id": 2, "name": "Alex", "is_default": False, "account_count": 0},
        {"owner_id": 1, "name": "Sam", "is_default": True, "account_count": 0},
    ]


def test_owner_has_no_delete_verb(capsys, migrated):
    with pytest.raises(SystemExit):
        cli.main(["--db", str(migrated), "owner", "delete", "--name", "Primary"])


def test_account_add_with_without_and_unknown_owner(capsys, migrated):
    run(capsys, "--db", migrated, "owner", "add", "--name", "Alex")
    rc, out, _ = run(capsys, "--db", migrated, "account", "add", "--name", "Checking",
                     "--type", "checking", "--institution", "Example Bank")
    assert rc == 0 and out == "added account #1: Checking (checking), owner Primary\n"
    rc, out, _ = run(capsys, "--db", migrated, "account", "add", "--name", "Alex savings",
                     "--type", "savings", "--owner", "Alex")
    assert rc == 0 and "owner Alex" in out

    rc, _, err = run(capsys, "--db", migrated, "account", "add", "--name", "Typo",
                     "--type", "cash", "--owner", "Alx")
    assert rc == 1 and err.startswith("error: no owner named 'Alx'")
    assert "pf owner add" in err
    assert "Alex" not in err and "Primary" not in err  # lists nothing
    rc, out, _ = run(capsys, "--db", migrated, "owner", "list", "--json")
    assert [o["name"] for o in json.loads(out)] == ["Alex", "Primary"]  # nothing auto-created
    rc, out, _ = run(capsys, "--db", migrated, "account", "list", "--json")
    rows = json.loads(out)
    assert [(r["name"], r["owner"]) for r in rows] == [
        ("Alex savings", "Alex"), ("Checking", "Primary")]
    assert list(rows[0]) == ["account_id", "name", "owner", "type", "currency", "institution",
                             "opened_on", "closed_on", "account_group", "valuation_only",
                             "group"]


def test_account_set_owner(capsys, migrated):
    run(capsys, "--db", migrated, "owner", "add", "--name", "Alex")
    run(capsys, "--db", migrated, "account", "add", "--name", "Checking", "--type", "checking")
    rc, out, _ = run(capsys, "--db", migrated, "account", "set-owner", "--account", "Checking",
                     "--owner", "Alex")
    assert rc == 0 and out == "account #1: Checking now belongs to Alex\n"
    rc, out, _ = run(capsys, "--db", migrated, "account", "list")
    assert out == "#1  Checking  checking  USD  owner Alex  group liquid\n"
    rc, _, err = run(capsys, "--db", migrated, "account", "set-owner", "--account", "Checking",
                     "--owner", "Nobody")
    assert rc == 1 and "no owner named 'Nobody'" in err
    rc, _, err = run(capsys, "--db", migrated, "account", "set-owner", "--account", "Nope",
                     "--owner", "Alex")
    assert rc == 1 and "no account named 'Nope'" in err
    rc, out, _ = run(capsys, "--db", migrated, "account", "list", "--json")
    assert json.loads(out)[0]["owner"] == "Alex"


@pytest.fixture()
def two_owners(capsys, migrated):
    """Primary holds Checking and Card, Alex holds Alex savings; each account has two txns."""
    run(capsys, "--db", migrated, "owner", "add", "--name", "Alex")
    for name, owner in (("Checking", "Primary"), ("Card", "Primary"), ("Alex savings", "Alex")):
        assert run(capsys, "--db", migrated, "account", "add", "--name", name, "--type", "cash",
                   "--owner", owner)[0] == 0
    conn = db.connect(migrated)
    for account_id in (1, 2, 3):
        _txn(conn, account_id, -100 * account_id, f"a{account_id}", "2026-01-10")
        _txn(conn, account_id, 100 * account_id, f"b{account_id}", "2026-01-20")
    conn.commit()
    conn.close()
    return migrated


def test_list_filters_by_owner(capsys, two_owners):
    path = two_owners
    rc, out, _ = run(capsys, "--db", path, "account", "list", "--owner", "Alex", "--json")
    assert rc == 0 and [r["name"] for r in json.loads(out)] == ["Alex savings"]
    rc, out, _ = run(capsys, "--db", path, "account", "list", "--owner", "Primary")
    assert out.splitlines() == ["#2  Card  cash  USD  owner Primary  group liquid",
                                "#1  Checking  cash  USD  owner Primary  group liquid"]

    rc, out, _ = run(capsys, "--db", path, "txn", "list", "--owner", "Primary", "--json")
    rows = json.loads(out)
    assert rc == 0 and len(rows) == 4
    assert {(r["account"], r["owner"]) for r in rows} == {("Checking", "Primary"),
                                                          ("Card", "Primary")}
    rc, out, _ = run(capsys, "--db", path, "txn", "list", "--owner", "Primary",
                     "--account", "Card", "--json")
    assert [r["account"] for r in json.loads(out)] == ["Card", "Card"]
    rc, out, _ = run(capsys, "--db", path, "txn", "list", "--owner", "Alex",
                     "--account", "Card", "--json")
    assert rc == 0 and json.loads(out) == []  # both exist, no overlap: empty, not an error


def test_owner_with_no_accounts_lists_nothing(capsys, migrated):
    run(capsys, "--db", migrated, "owner", "add", "--name", "Alex")
    rc, out, _ = run(capsys, "--db", migrated, "account", "list", "--owner", "Alex")
    assert rc == 0 and out == "no accounts for this owner\n"


@pytest.mark.parametrize("argv", [
    ["account", "list", "--owner", "Nobody"],
    ["account", "list", "--owner", "Nobody", "--json"],
    ["txn", "list", "--owner", "Nobody"],
    ["txn", "list", "--owner", "Nobody", "--account", "Checking", "--json"],
])
def test_unknown_owner_filter_is_an_error(capsys, two_owners, argv):
    rc, out, err = run(capsys, "--db", two_owners, *argv)
    assert rc == 1 and out == "" and err.startswith("error: no owner named 'Nobody'")
    assert "Alex" not in err and "Primary" not in err


def test_hostile_owner_names_rejected_and_never_echoed(capsys, migrated):
    for argv in (["owner", "add", "--name", HOSTILE],
                 ["owner", "rename", "--name", "Primary", "--to", HOSTILE],
                 ["account", "list", "--owner", HOSTILE],
                 ["account", "add", "--name", "A", "--type", "cash", "--owner", HOSTILE]):
        rc, out, err = run(capsys, "--db", migrated, *argv)
        assert rc == 1 and err.startswith("error:") and "bidi" in err
        assert "\u202e" not in out + err and "\u200b" not in out + err


def test_hostile_owner_name_in_the_database_is_sanitised_on_output(capsys, migrated):
    conn = db.connect(migrated)  # written past the engine, e.g. by another tool
    conn.execute("UPDATE owner SET name = ?", (HOSTILE,))
    conn.commit()
    conn.close()
    run(capsys, "--db", migrated, "account", "add", "--name", "Checking", "--type", "cash")
    for argv in (["owner", "list"], ["account", "list"]):
        rc, out, _ = run(capsys, "--db", migrated, *argv)
        assert rc == 0 and "Al ex " in out and "\u202e" not in out and "\u200b" not in out
    rc, out, _ = run(capsys, "--db", migrated, "owner", "list", "--json")
    assert "\u202e" not in out and "\\u202e" in out  # JSON escapes it
    assert json.loads(out)[0]["name"] == HOSTILE


# --- MCP ------------------------------------------------------------------------------------

def test_mcp_owner_payloads_and_filters(conn):
    accounts.add_owner(conn, name="Alex")
    accounts.add_account(conn, name="Checking", type="checking")
    accounts.add_account(conn, name="Alex savings", type="savings", owner="Alex")
    _txn(conn, 1, -500, "a")
    _txn(conn, 2, 700, "b")
    conn.commit()

    assert mcp_server.owner_list(conn) == accounts.list_owners(conn) == [
        {"owner_id": 2, "name": "Alex", "is_default": False, "account_count": 1},
        {"owner_id": 1, "name": "Primary", "is_default": True, "account_count": 1},
    ]
    assert [(a["name"], a["owner"]) for a in mcp_server.account_list(conn)] == [
        ("Alex savings", "Alex"), ("Checking", "Primary")]
    assert mcp_server.account_list(conn, "Alex") == accounts.list_accounts(conn, owner="Alex")
    assert [a["name"] for a in mcp_server.account_list(conn, "Alex")] == ["Alex savings"]
    rows = mcp_server.txn_list(conn, owner="Primary")
    assert rows == ledger.list_transactions(conn, owner="Primary")
    assert [(r["account"], r["owner"]) for r in rows] == [("Checking", "Primary")]
    with pytest.raises(mcp_server.ToolError, match="no owner named 'Nobody'"):
        mcp_server.account_list(conn, "Nobody")
    with pytest.raises(mcp_server.ToolError, match="no owner named 'Nobody'"):
        mcp_server.txn_list(conn, owner="Nobody")


def test_mcp_has_no_owner_write_tool():
    assert "owner_list" in mcp_server.READ_ONLY_TOOLS
    assert mcp_server.WRITE_TOOLS == ("import_file", "import_extraction", "categorize",
                                      "txn_set_category", "import_batch_record_filed",
                                      "txn_set_tags", "balance_record_filed",
                                      "txn_set_note")
    for verb in ("owner_add", "owner_rename", "account_add", "account_set_owner", "set_owner"):
        assert verb not in mcp_server.TOOL_NAMES and not hasattr(mcp_server, verb)

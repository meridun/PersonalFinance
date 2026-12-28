"""Schema constraints from 001_init: the hard conventions are enforced by SQLite itself."""

import sqlite3

import pytest

NOW = "2026-01-01T00:00:00+00:00"


def _account(conn, name="A", type="checking"):
    cur = conn.execute(
        "INSERT INTO account (name, type, owner_id, created_at) VALUES "
        "(?, ?, (SELECT owner_id FROM owner WHERE is_default = 1), ?)", (name, type, NOW)
    )
    return cur.lastrowid


def _txn(conn, account_id, amount, dedup_key="k1", posted_on="2026-01-15"):
    return conn.execute(
        "INSERT INTO txn (account_id, posted_on, amount_minor, dedup_key, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (account_id, posted_on, amount, dedup_key, NOW),
    )


def test_bad_account_type_rejected(conn):
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        _account(conn, type="piggy_bank")


def test_account_currency_defaults_to_usd(conn):
    aid = _account(conn)
    row = conn.execute("SELECT currency FROM account WHERE account_id=?", (aid,)).fetchone()
    assert row[0] == "USD"


def test_duplicate_dedup_key_rejected_per_account(conn):
    a = _account(conn, "A")
    b = _account(conn, "B")
    _txn(conn, a, -1250, "same")
    _txn(conn, b, -1250, "same")  # same key on another account is fine
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        _txn(conn, a, -1250, "same")


def test_amount_stored_as_integer_minor_units(conn):
    a = _account(conn)
    _txn(conn, a, -1999)
    row = conn.execute("SELECT amount_minor, typeof(amount_minor) FROM txn").fetchone()
    assert row[0] == -1999 and row[1] == "integer"


def test_real_amount_rejected(conn):
    a = _account(conn)
    with pytest.raises(sqlite3.IntegrityError, match="cannot store REAL"):
        _txn(conn, a, 12.34)


def test_non_iso_date_rejected(conn):
    a = _account(conn)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        _txn(conn, a, 100, posted_on="01/15/2026")


def test_foreign_keys_enforced(conn):
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        _txn(conn, 999, 100)


def test_category_kind_and_sibling_uniqueness(conn):
    conn.execute("INSERT INTO category (name, kind) VALUES ('Food', 'expense')")
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        conn.execute("INSERT INTO category (name, kind) VALUES ('X', 'gift')")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        conn.execute("INSERT INTO category (name, kind) VALUES ('Food', 'expense')")


def test_external_ref_unique(conn):
    _txn(conn, _account(conn), -1250)  # txn 1: a filingcabinet reference needs it (017)
    sql = (
        "INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, ref_value, "
        "created_at) VALUES ('txn', 1, 'filingcabinet', 'sha256', 'abc', ?)"
    )
    conn.execute(sql, (NOW,))
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        conn.execute(sql, (NOW,))

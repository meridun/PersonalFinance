"""Migrations runner + connection pragmas."""

import sqlite3

import pytest

from personalfinance import accounts, db

ALL_MIGRATIONS = ["001_init.sql", "002_owner.sql", "003_owner_period.sql",
                  "004_category_source.sql", "005_transfer_link.sql",
                  "006_account_rebind.sql", "007_tag.sql",
                  "008_balance.sql", "009_investment.sql"]


def test_connect_enables_foreign_keys_and_migrate_sets_wal(db_path):
    conn = db.connect(db_path)
    try:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal"  # connect sets no WAL
        db.migrate(conn)
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        conn.close()


def test_migrate_creates_core_tables(db_path):
    conn = db.connect(db_path)
    try:
        assert db.migrate(conn) == ALL_MIGRATIONS
        tables = {
            r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert set(db.CORE_TABLES) | {"schema_migrations"} <= tables
    finally:
        conn.close()


def test_migrate_records_versions_and_is_idempotent(conn):
    assert db.applied_versions(conn) == ALL_MIGRATIONS
    row = conn.execute("SELECT applied_at FROM schema_migrations").fetchone()
    assert row["applied_at"]
    assert db.migrate(conn) == []
    assert db.applied_versions(conn) == ALL_MIGRATIONS


def test_migrations_apply_in_lexicographic_order(tmp_path, db_path):
    mig = tmp_path / "migs"
    mig.mkdir()
    (mig / "002_b.sql").write_text("INSERT INTO t (v) VALUES ('b');", encoding="utf-8")
    (mig / "001_a.sql").write_text("CREATE TABLE t (v TEXT);", encoding="utf-8")
    conn = db.connect(db_path)
    try:
        assert db.migrate(conn, mig) == ["001_a.sql", "002_b.sql"]
        assert conn.execute("SELECT v FROM t").fetchone()[0] == "b"
    finally:
        conn.close()


def test_failed_migration_rolls_back_whole_file(tmp_path, db_path):
    mig = tmp_path / "migs"
    mig.mkdir()
    (mig / "001_ok.sql").write_text("CREATE TABLE ok (v TEXT);", encoding="utf-8")
    (mig / "002_bad.sql").write_text(
        "CREATE TABLE half (v TEXT);\nTHIS IS NOT SQL;", encoding="utf-8"
    )
    conn = db.connect(db_path)
    try:
        with pytest.raises(RuntimeError, match="002_bad.sql"):
            db.migrate(conn, mig)
        assert db.applied_versions(conn) == ["001_ok.sql"]
        names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master")}
        assert "ok" in names and "half" not in names
    finally:
        conn.close()


def test_status_reports_version_and_counts(conn):
    result = db.status(conn)
    assert result["schema_version"] == "009_investment.sql"
    assert result["migrations_applied"] == 9
    # 002_owner creates the default owner; every other core table starts empty.
    assert result["counts"] == {t: 1 if t == "owner" else 0 for t in db.CORE_TABLES}


def test_status_refuses_unmigrated(db_path):
    conn = db.connect(db_path)
    try:
        with pytest.raises(db.NotMigratedError):
            db.status(conn)
    finally:
        conn.close()


def test_database_exists_ignores_zero_byte_file(tmp_path):
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    assert not db.database_exists(empty)
    assert not db.database_exists(tmp_path / "missing.db")
    raw = sqlite3.connect(tmp_path / "real.db")
    raw.execute("CREATE TABLE x (y)")
    raw.commit()
    raw.close()
    assert db.database_exists(tmp_path / "real.db")


def test_account_rebind_table_checks_its_note(conn):
    # Kept out of db.CORE_TABLES, like 005's transfer_link; the table is STRICT.
    assert "account_rebind" not in db.CORE_TABLES
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' "
                       "AND name = 'account_rebind'").fetchone()[0]
    assert sql.rstrip().endswith("STRICT")
    accounts.add_account(conn, name="A", type="checking")
    ref = conn.execute(
        "INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, ref_value, "
        "created_at) VALUES ('account', 1, 'ofx', 'acct_fingerprint', 'f', 'now')").lastrowid
    insert = ("INSERT INTO account_rebind (account_id, external_ref_id, label, effective_from, "
              "created_at) VALUES (1, ?, ?, ?, 'now')")
    for label, effective_from in ((None, None), ("  ", None), (None, "2026-1-8"),
                                  (None, "2026-02-30"), (None, "2026-01-08T00:00")):
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute(insert, (ref, label, effective_from))
    conn.execute(insert, (ref, "moved", "2026-01-08"))
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        conn.execute(insert, (ref, "again", None))

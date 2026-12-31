"""Migrations runner + connection pragmas."""

import sqlite3

import pytest
from conftest import all_migrations

from personalfinance import accounts, db

# Canonical migration pin: the one literal list of shipped migrations (with the count in
# test_status_reports_version_and_counts). Every other test reads conftest.all_migrations().
ALL_MIGRATIONS = ["001_init.sql", "002_owner.sql", "003_owner_period.sql",
                  "004_category_source.sql", "005_transfer_link.sql",
                  "006_account_rebind.sql", "007_tag.sql",
                  "008_balance.sql", "009_investment.sql", "010_account_group.sql",
                  "011_balance_document.sql",
                  "012_import_batch_account.sql", "013_transfer_dismissal.sql",
                  "014_txn_note.sql", "015_batch_revert.sql",
                  "016_txn_part.sql", "017_txn_document.sql",
                  "018_unsettled_charge.sql"]


def test_migrations_dir_matches_canonical_pin():
    assert all_migrations() == ALL_MIGRATIONS, (
        "migrations/ changed: update ALL_MIGRATIONS and the migrations_applied count in "
        "tests/test_db.py (the canonical migration pin)")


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
    assert result["schema_version"] == ALL_MIGRATIONS[-1]
    assert result["migrations_applied"] == 18  # canonical migration-count pin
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


def test_txn_investment_table_is_strict_and_immutable(conn):
    # 009_investment (#42): kept out of db.CORE_TABLES; STRICT; rows never change.
    assert "txn_investment" not in db.CORE_TABLES
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' "
                       "AND name = 'txn_investment'").fetchone()[0]
    assert sql.rstrip().endswith("STRICT")
    accounts.add_account(conn, name="A", type="investment")
    conn.execute("INSERT INTO txn (account_id, posted_on, amount_minor, dedup_key, created_at) "
                 "VALUES (1, '2026-01-05', -100, 'k1', 'now')")
    insert = ("INSERT INTO txn_investment (txn_id, action, internal, units_text, "
              "unit_price_text, created_at) VALUES (?, ?, ?, ?, ?, 'now')")
    for row in ((1, " ", 1, None, None), (1, "buy", 2, None, None),
                (1, "buy", "x", None, None)):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, row)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        conn.execute(insert, (99, "buy", 1, None, None))
    conn.execute(insert, (1, "buy", 1, "1.5", "2.00"))
    with pytest.raises(sqlite3.IntegrityError, match="never changes"):
        conn.execute("UPDATE txn_investment SET internal = 0")
    assert tuple(conn.execute("SELECT action, internal, units_text, unit_price_text "
                              "FROM txn_investment").fetchone()) == ("buy", 1, "1.5", "2.00")


def test_migration_009_on_a_populated_008_database(tmp_path, db_path):
    import shutil

    migs = tmp_path / "migs008"
    migs.mkdir()
    for path in sorted(db.DEFAULT_MIGRATIONS_DIR.glob("00[1-8]_*.sql")):
        shutil.copy(path, migs)
    conn = db.connect(db_path)
    try:
        assert len(db.migrate(conn, migs)) == 8
        conn.execute("INSERT INTO account (owner_id, name, type, created_at) "
                     "VALUES (1, 'Checking', 'checking', 'now')")
        conn.execute("INSERT INTO txn (account_id, posted_on, amount_minor, dedup_key, "
                     "created_at) VALUES (1, '2026-01-05', -100, 'k1', 'now')")
        conn.commit()
        txns_before = [tuple(r) for r in conn.execute("SELECT * FROM txn")]
        objects = {(r["type"], r["name"]): r["sql"] for r in conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}

        shutil.copy(db.DEFAULT_MIGRATIONS_DIR / "009_investment.sql", migs)
        assert db.migrate(conn, migs) == ["009_investment.sql"]

        assert [tuple(r) for r in conn.execute("SELECT * FROM txn")] == txns_before
        after = {(r["type"], r["name"]): r["sql"] for r in conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
        assert {k: after[k] for k in objects} == objects
        assert set(after) - set(objects) == {("table", "txn_investment"),
                                              ("trigger", "txn_investment_immutable")}
        assert conn.execute("SELECT COUNT(*) FROM txn_investment").fetchone()[0] == 0
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


# --- the foreign-keys-off opt-in (#58) ------------------------------------------------------

_PARENT_CHILD = ("CREATE TABLE parent (id INTEGER PRIMARY KEY, v TEXT);\n"
                 "CREATE TABLE child (id INTEGER PRIMARY KEY,\n"
                 "                    parent_id INTEGER REFERENCES parent(id));\n"
                 "INSERT INTO parent (id, v) VALUES (1, 'a');\n"
                 "INSERT INTO child (id, parent_id) VALUES (1, 1);\n")


def _rebuild(keep_parent_row: bool = True) -> str:
    """A directive migration rebuilding ``parent`` (the documented SQLite procedure)."""
    copy = "INSERT INTO parent_new SELECT id, v, NULL FROM parent;\n" if keep_parent_row else ""
    return (f"{db.FOREIGN_KEYS_OFF_DIRECTIVE}\n"
            "CREATE TABLE parent_new (id INTEGER PRIMARY KEY, v TEXT, w TEXT);\n"
            + copy
            + "DROP TABLE parent;\n"
            "ALTER TABLE parent_new RENAME TO parent;\n")


def _migs(tmp_path, files):
    mig = tmp_path / "migs"
    mig.mkdir(exist_ok=True)
    for name, text in files.items():
        (mig / name).write_text(text, encoding="utf-8")
    return mig


def test_directive_rebuild_applies_and_is_recorded(tmp_path, db_path):
    mig = _migs(tmp_path, {"001_a.sql": _PARENT_CHILD, "002_rebuild.sql": _rebuild()})
    conn = db.connect(db_path)
    try:
        assert db.migrate(conn, mig) == ["001_a.sql", "002_rebuild.sql"]
        assert db.applied_versions(conn) == ["001_a.sql", "002_rebuild.sql"]
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(parent)")]
        assert cols == ["id", "v", "w"]
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            conn.execute("INSERT INTO child (id, parent_id) VALUES (2, 99)")
    finally:
        conn.close()


def test_directive_migration_with_a_violation_fails_and_changes_nothing(tmp_path, db_path):
    mig = _migs(tmp_path, {"001_a.sql": _PARENT_CHILD})
    conn = db.connect(db_path)
    try:
        db.migrate(conn, mig)
        before = {(r["type"], r["name"]): r["sql"] for r in conn.execute(
            "SELECT type, name, sql FROM sqlite_master")}
        _migs(tmp_path, {"002_rebuild.sql": _rebuild(keep_parent_row=False)})
        with pytest.raises(db.DbError, match=r"migration 002_rebuild.sql failed: foreign key "
                                             r"check found 1 violation\(s\) in child"):
            db.migrate(conn, mig)
        assert db.applied_versions(conn) == ["001_a.sql"]
        after = {(r["type"], r["name"]): r["sql"] for r in conn.execute(
            "SELECT type, name, sql FROM sqlite_master")}
        assert after == before
        assert [tuple(r) for r in conn.execute("SELECT id, v FROM parent")] == [(1, "a")]
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert not conn.in_transaction
    finally:
        conn.close()


def test_directive_migration_with_a_failing_script_restores_foreign_keys(tmp_path, db_path):
    mig = _migs(tmp_path, {"001_a.sql": _PARENT_CHILD,
                           "002_bad.sql": f"{db.FOREIGN_KEYS_OFF_DIRECTIVE}\n"
                                          "CREATE TABLE half (v TEXT);\nTHIS IS NOT SQL;\n"})
    conn = db.connect(db_path)
    try:
        with pytest.raises(db.DbError, match="002_bad.sql"):
            db.migrate(conn, mig)
        assert db.applied_versions(conn) == ["001_a.sql"]
        assert "half" not in {r["name"] for r in conn.execute("SELECT name FROM sqlite_master")}
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()


def test_migration_without_the_directive_keeps_foreign_keys_on(tmp_path, db_path):
    # The same rebuild minus the directive fails as before: DROP TABLE of a referenced table
    # is refused with foreign keys on.
    plain = _rebuild().replace(db.FOREIGN_KEYS_OFF_DIRECTIVE + "\n", "")
    mig = _migs(tmp_path, {"001_a.sql": _PARENT_CHILD, "002_plain.sql": plain})
    conn = db.connect(db_path)
    try:
        with pytest.raises(db.DbError, match="002_plain.sql failed: FOREIGN KEY"):
            db.migrate(conn, mig)
        assert db.applied_versions(conn) == ["001_a.sql"]
    finally:
        conn.close()


def test_directive_migration_in_an_open_transaction_fails_and_changes_nothing(tmp_path,
                                                                            db_path):
    mig = _migs(tmp_path, {"001_a.sql": _PARENT_CHILD})
    conn = db.connect(db_path)
    try:
        db.migrate(conn, mig)
        _migs(tmp_path, {"002_rebuild.sql": _rebuild()})
        conn.execute("BEGIN")
        with pytest.raises(db.DbError, match="migration 002_rebuild.sql failed: could not "
                                             r"switch foreign keys off \(a transaction is open\)"):
            db.migrate(conn, mig)
        conn.execute("ROLLBACK")
        assert db.applied_versions(conn) == ["001_a.sql"]
        assert [r["name"] for r in conn.execute("PRAGMA table_info(parent)")] == ["id", "v"]
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()

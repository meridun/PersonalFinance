"""Migration 012_import_batch_account (#58): import_batch rebuilt with an account and the two
partial identities (file formats: hash; extraction: hash + account), on a populated 011
database.

Every account, amount and sha256 here is fabricated.
"""

import shutil
import sqlite3

import pytest

from personalfinance import db

NOW = "2026-01-01T00:00:00+00:00"
MIGRATION = "012_import_batch_account.sql"
SHA_OFX, SHA_EXT, SHA_EMPTY = "a" * 64, "b" * 64, "c" * 64


def _table(conn, table):
    return [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY 1")]


@pytest.fixture()
def populated(tmp_path, db_path):
    """(conn, migrations dir) for a database at 011 holding an OFX batch with rows, an
    extraction batch with rows and a statement snapshot, a batch with no rows, and a
    FilingCabinet reference."""
    migs = tmp_path / "migs011"
    migs.mkdir()
    for path in sorted(db.DEFAULT_MIGRATIONS_DIR.glob("0*.sql")):
        if path.name < MIGRATION:
            shutil.copy(path, migs)
    conn = db.connect(db_path)
    assert len(db.migrate(conn, migs)) == 11
    for name, kind in (("Checking", "checking"), ("Loan", "loan")):
        conn.execute("INSERT INTO account (owner_id, name, type, created_at) "
                     "VALUES (1, ?, ?, ?)", (name, kind, NOW))
    batch = ("INSERT INTO import_batch (source_sha256, format, original_filename, imported_at) "
             "VALUES (?, ?, ?, ?)")
    conn.execute(batch, (SHA_OFX, "ofx", "stmt.ofx", NOW))           # 1 -> Checking
    conn.execute(batch, (SHA_EXT, "extraction", "loan.pdf", NOW))    # 2 -> Loan
    conn.execute(batch, (SHA_EMPTY, "csv", "dupes.csv", NOW))        # 3 -> no rows
    txn = ("INSERT INTO txn (account_id, posted_on, amount_minor, import_batch_id, dedup_key, "
           "created_at) VALUES (?, ?, ?, ?, ?, ?)")
    conn.execute(txn, (1, "2026-01-05", -100, 1, "ofx:F1", NOW))
    conn.execute(txn, (1, "2026-01-06", -200, 1, "ofx:F2", NOW))
    conn.execute(txn, (2, "2026-01-15", 15000, 2, "ext:x#0", NOW))
    conn.execute("INSERT INTO balance_snapshot (account_id, as_of, balance_minor, source, "
                 "import_batch_id, created_at) VALUES (2, '2026-01-31', -90000, 'statement', "
                 "2, ?)", (NOW,))
    conn.execute("INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, "
                 "ref_value, created_at) VALUES ('import_batch', 2, 'filingcabinet', "
                 "'sha256', ?, ?)", (SHA_EXT, NOW))
    conn.commit()
    yield conn, migs
    conn.close()


def _apply(conn, migs):
    shutil.copy(db.DEFAULT_MIGRATIONS_DIR / MIGRATION, migs)
    assert db.migrate(conn, migs) == [MIGRATION]


def test_migration_012_keeps_every_batch_and_link(populated):
    conn, migs = populated
    keep = ("txn", "balance_snapshot", "external_ref", "account")
    before = {t: _table(conn, t) for t in keep}
    batches_before = [tuple(r) for r in conn.execute(
        "SELECT import_batch_id, source_sha256, format, original_filename, imported_at "
        "FROM import_batch ORDER BY import_batch_id")]
    counts_before = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                     for t in db.CORE_TABLES}

    _apply(conn, migs)

    assert {t: _table(conn, t) for t in keep} == before
    assert [tuple(r) for r in conn.execute(
        "SELECT import_batch_id, source_sha256, format, original_filename, imported_at "
        "FROM import_batch ORDER BY import_batch_id")] == batches_before
    assert [tuple(r) for r in conn.execute(
        "SELECT import_batch_id, account_id FROM import_batch ORDER BY 1")] == [
        (1, 1), (2, 2), (3, None)]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    # db.status would refuse here once a later migration exists (this dir stops at 012).
    assert {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in db.CORE_TABLES} == counts_before
    assert db.applied_versions(conn)[-1] == MIGRATION
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' "
                       "AND name = 'import_batch'").fetchone()[0]
    assert sql.rstrip().endswith("STRICT")
    # The child tables still reference the rebuilt table, enforced.
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        conn.execute("INSERT INTO txn (account_id, posted_on, amount_minor, import_batch_id, "
                     "dedup_key, created_at) VALUES (1, '2026-02-01', -1, 99, 'k', ?)", (NOW,))
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        conn.execute("DELETE FROM import_batch WHERE import_batch_id = 1")


def test_migration_012_identity_rules(populated):
    conn, migs = populated
    _apply(conn, migs)
    insert = ("INSERT INTO import_batch (source_sha256, format, imported_at, account_id) "
              "VALUES (?, ?, ?, ?)")
    # A file format keeps one batch per hash, whatever the account.
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        conn.execute(insert, (SHA_OFX, "ofx", NOW, 2))
    # An extraction is one batch per (hash, account) ...
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        conn.execute(insert, (SHA_EXT, "extraction", NOW, 2))
    # ... and always names its account.
    with pytest.raises(sqlite3.IntegrityError, match="extraction"):
        conn.execute(insert, ("d" * 64, "extraction", NOW, None))
    # The same document for another account is a new batch.
    conn.execute(insert, (SHA_EXT, "extraction", NOW, 1))
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        conn.execute(insert, ("e" * 64, "extraction", NOW, 99))

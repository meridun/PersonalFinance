"""Reverting one import batch (#97): migration 015, ledger.plan_batch_revert /
revert_import_batch and `pf batch revert`.

Every batch here comes from fabricated statements (``conftest.build_ofx`` /
``build_inv_ofx`` and tests/fixtures/extraction/); no real account or document is used.
"""

import json
import sqlite3
from pathlib import Path

import pytest
from conftest import all_migrations, build_inv_ofx, build_ofx, inv_entry, txn

from personalfinance import (
    accounts,
    backup,
    balances,
    categories,
    cli,
    db,
    importer,
    ledger,
    tags,
    transfers,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "extraction"
SAVINGS_ACCTID = "00005555666677"
TABLES = ("import_batch", "txn", "txn_tag", "txn_investment", "transfer_link",
          "transfer_dismissal", "balance_snapshot", "external_ref", "balance_document_note",
          "txn_document_note", "account", "tag", "category", "owner")
REMOVED_TABLES = ("txn", "txn_tag", "txn_part", "txn_part_tag", "txn_investment",
                  "transfer_link", "transfer_dismissal", "balance_snapshot", "txn_document_note",
                  "external_ref", "import_batch")
BLOCKERS = ("manual_category", "note", "owner_override", "manual_tag", "transfer_link",
            "transfer_dismissal", "parts")
UNKNOWN = "unknown, or already reverted"


def run(capsys, *argv):
    rc = cli.main([str(a) for a in argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


def state(conn):
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2")]
            for t in TABLES}


def _imp(conn, path, account):
    key = importer.key_path_for(conn.execute("PRAGMA database_list").fetchone()["file"])
    return importer.import_ofx(conn, path, account=account, key_path=key)


def _txn_ids(conn, batch_id):
    return [r[0] for r in conn.execute(
        "SELECT txn_id FROM txn WHERE import_batch_id = ? ORDER BY txn_id", (batch_id,))]


@pytest.fixture()
def two(conn, write_ofx):
    """Batch A (3 rows, Checking) and batch B (2 rows, Savings), each with a statement
    balance. A's first row is -1.00 and B's first row +1.00, so they can pair as a transfer."""
    accounts.add_account(conn, name="Checking", type="checking")
    accounts.add_account(conn, name="Savings", type="savings")
    a_path = write_ofx("a.ofx", build_ofx([txn("A1", "-1.00", "20260105"),
                                           txn("A2", "-2.00", "20260106"),
                                           txn("A3", "-3.00", "20260107")]))
    b_path = write_ofx("b.ofx", build_ofx([txn("B1", "1.00", "20260105", trntype="CREDIT"),
                                           txn("B2", "-5.00", "20260108")],
                                          acctid=SAVINGS_ACCTID, balance="50.00"))
    a = _imp(conn, a_path, "Checking")
    b = _imp(conn, b_path, "Savings")
    assert a["status"] == b["status"] == "imported"
    return {"conn": conn, "a": a["import_batch_id"], "b": b["import_batch_id"],
            "a_txns": _txn_ids(conn, a["import_batch_id"]),
            "b_txns": _txn_ids(conn, b["import_batch_id"]), "a_path": a_path,
            "a_sha": a["source_sha256"]}


def _batch_rows(conn, batch_id):
    """Every row that belongs to ``batch_id`` or one of its transactions."""
    ids = _txn_ids(conn, batch_id)
    marks = ",".join("?" * len(ids)) or "NULL"
    snaps = [r[0] for r in conn.execute(
        "SELECT balance_snapshot_id FROM balance_snapshot WHERE import_batch_id = ?",
        (batch_id,))]
    return {
        "txn": [tuple(r) for r in conn.execute(
            f"SELECT * FROM txn WHERE txn_id IN ({marks}) ORDER BY txn_id", ids)],
        "txn_tag": [tuple(r) for r in conn.execute(
            f"SELECT * FROM txn_tag WHERE txn_id IN ({marks}) ORDER BY 1, 2", ids)],
        "balance_snapshot": [tuple(r) for r in conn.execute(
            "SELECT * FROM balance_snapshot WHERE import_batch_id = ?", (batch_id,))],
        "external_ref": [tuple(r) for r in conn.execute(
            "SELECT * FROM external_ref WHERE (entity_type = 'import_batch' AND entity_id = ?) "
            f"OR (entity_type = 'txn' AND entity_id IN ({marks})) ORDER BY 1",
            [batch_id, *ids])],
        "import_batch": [tuple(r) for r in conn.execute(
            "SELECT * FROM import_batch WHERE import_batch_id = ?", (batch_id,))],
        "snapshots": snaps,
    }


def _rule_tag(conn, txn_id, name="Auto"):
    tag_id = tags.add_tag(conn, name=name)["tag_id"]
    with conn:
        conn.execute("INSERT INTO txn_tag (txn_id, tag_id, source, rule, created_at) "
                     "VALUES (?, ?, 'rule', 'r1', '2026-01-01T00:00:00+00:00')",
                     (txn_id, tag_id))
    return tag_id


def _txn_ref(conn, txn_id):
    with conn:
        conn.execute("INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, "
                     "ref_value, created_at) VALUES ('txn', ?, 'pemr', 'procedure_id', 'P1', "
                     "'2026-01-01T00:00:00+00:00')", (txn_id,))


def _apply_blocker(conn, kind, a1, b1):
    if kind == "manual_category":
        categories.add_category(conn, name="Food", kind="expense")
        ledger.set_txn_category(conn, txn_ids=[a1], category="Food")
    elif kind == "note":
        ledger.set_txn_note(conn, txn_id=a1, note="kept by the owner")
    elif kind == "owner_override":
        accounts.add_owner(conn, name="Partner")
        ledger.set_txn_owner(conn, txn_id=a1, owner="Partner")
    elif kind == "manual_tag":
        tags.add_tag(conn, name="Trip")
        ledger.set_txn_tags(conn, txn_ids=[a1], add=["Trip"])
    elif kind == "transfer_link":
        transfers.link_pair(conn, txn_ids=[a1, b1])
    elif kind == "transfer_dismissal":
        transfers.dismiss_pair(conn, txn_ids=[a1, b1])
    elif kind == "parts":
        categories.add_category(conn, name="Household", kind="expense")
        ledger.split_txn(conn, txn_id=a1, submission={"parts": [
            {"amount": "-0.60", "category": "Household"},
            {"amount": "-0.40", "category": "Household"}]})
    else:  # pragma: no cover
        raise AssertionError(kind)


# --- migration 015 --------------------------------------------------------------------------

def test_migration_015_is_applied(conn):
    assert "015_batch_revert.sql" in all_migrations()
    assert "015_batch_revert.sql" in db.applied_versions(conn)


def test_statement_balance_still_refused_while_its_batch_exists(two):
    conn = two["conn"]
    sid = conn.execute("SELECT balance_snapshot_id FROM balance_snapshot WHERE "
                       "import_batch_id = ?", (two["a"],)).fetchone()[0]
    with pytest.raises(sqlite3.DatabaseError, match="cannot be removed"):
        with conn:
            conn.execute("DELETE FROM balance_snapshot WHERE balance_snapshot_id = ?", (sid,))
    with pytest.raises(ValueError, match="statement balances cannot be removed"):
        balances.remove_snapshot(conn, account="Checking", as_of="2026-01-31",
                                 source="statement")
    assert conn.execute("SELECT COUNT(*) FROM balance_snapshot WHERE balance_snapshot_id = ?",
                        (sid,)).fetchone()[0] == 1


def test_statement_balance_deletable_once_its_batch_is_gone_in_a_deferred_transaction(two):
    conn = two["conn"]
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("PRAGMA defer_foreign_keys=ON")
        conn.execute("DELETE FROM import_batch WHERE import_batch_id = ?", (two["a"],))
        cur = conn.execute("DELETE FROM balance_snapshot WHERE import_batch_id = ?",
                           (two["a"],))
        assert cur.rowcount == 1
    finally:
        conn.execute("ROLLBACK")


def test_statement_balance_with_no_batch_stays_refused(conn):
    accounts.add_account(conn, name="Checking", type="checking")
    with conn:
        conn.execute("INSERT INTO balance_snapshot (account_id, as_of, balance_minor, source, "
                     "created_at) VALUES (1, '2026-01-31', 100, 'statement', "
                     "'2026-01-31T00:00:00+00:00')")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("PRAGMA defer_foreign_keys=ON")
        with pytest.raises(sqlite3.DatabaseError, match="cannot be removed"):
            conn.execute("DELETE FROM balance_snapshot")
    finally:
        conn.execute("ROLLBACK")


# --- scoped removal (AC1, AC7) --------------------------------------------------------------

def test_revert_removes_only_that_batch_and_leaves_other_batches_edits(two):
    conn = two["conn"]
    a1, a2 = two["a_txns"][:2]
    b1, b2 = two["b_txns"]
    _rule_tag(conn, a1)
    _txn_ref(conn, a2)
    ledger.record_filed(conn, batch_id=two["a"], sha256=two["a_sha"])
    # Owner edits on batch B: untouched by reverting A.
    categories.add_category(conn, name="Food", kind="expense")
    ledger.set_txn_category(conn, txn_ids=[b1], category="Food")
    ledger.set_txn_note(conn, txn_id=b2, note="keep me")
    tags.add_tag(conn, name="Trip")
    ledger.set_txn_tags(conn, txn_ids=[b1, b2], add=["Trip"])
    accounts.add_owner(conn, name="Partner")
    ledger.set_txn_owner(conn, txn_id=b2, owner="Partner")
    _txn_ref(conn, b1)
    a_before = _batch_rows(conn, two["a"])
    b_before = _batch_rows(conn, two["b"])
    assert a_before["txn"] and a_before["txn_tag"] and a_before["balance_snapshot"]
    assert len(a_before["external_ref"]) == 2

    result = ledger.revert_import_batch(conn, batch_id=two["a"])

    assert result["status"] == "reverted"
    assert result["removed"]["txn"] == two["a_txns"]
    assert result["removed"]["import_batch"] == [two["a"]]
    after = _batch_rows(conn, two["a"])
    assert {k: v for k, v in after.items() if k != "snapshots"} == {
        "txn": [], "txn_tag": [], "balance_snapshot": [], "external_ref": [],
        "import_batch": []}
    assert _batch_rows(conn, two["b"]) == b_before
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_revert_removes_investment_rows_and_market_value_balance(conn, write_ofx):
    accounts.add_account(conn, name="Brokerage", type="investment")
    path = write_ofx("inv.ofx", build_inv_ofx([
        inv_entry("INVBANKTRAN", "C1", "200.00"),
        inv_entry("BUYMF", "B1", "-200.00", units="10", price="20")]))
    result = _imp(conn, path, "Brokerage")
    bid = result["import_batch_id"]
    ids = _txn_ids(conn, bid)
    assert conn.execute("SELECT COUNT(*) FROM txn_investment").fetchone()[0] == len(ids) == 2
    plan = ledger.plan_batch_revert(conn, batch_id=bid)
    assert plan["removed"]["txn_investment"] == ids
    assert len(plan["removed"]["balance_snapshot"]) == 1
    ledger.revert_import_batch(conn, batch_id=bid)
    for table in ("txn", "txn_investment", "balance_snapshot", "import_batch"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table


def test_forced_revert_leaves_no_orphans(two):
    conn = two["conn"]
    a1, a2, a3 = two["a_txns"]
    b1 = two["b_txns"][0]
    for kind in ("manual_category", "note", "owner_override", "manual_tag", "transfer_link"):
        _apply_blocker(conn, kind, a1, b1)
    _rule_tag(conn, a3, name="Auto")
    _txn_ref(conn, a2)
    ledger.record_filed(conn, batch_id=two["a"], sha256=two["a_sha"])
    removed_txns = set(two["a_txns"])
    removed_snaps = set(_batch_rows(conn, two["a"])["snapshots"])

    ledger.revert_import_batch(conn, batch_id=two["a"], force=True)

    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    leftovers = []
    for (entity_type, entity_id) in conn.execute("SELECT entity_type, entity_id "
                                                 "FROM external_ref"):
        if ((entity_type == "txn" and entity_id in removed_txns)
                or (entity_type == "import_batch" and entity_id == two["a"])
                or (entity_type == "balance_snapshot" and entity_id in removed_snaps)):
            leftovers.append((entity_type, entity_id))
    assert leftovers == []
    for table, cols in (("txn_tag", ("txn_id",)), ("txn_investment", ("txn_id",)),
                        ("transfer_link", ("out_txn_id", "in_txn_id")),
                        ("transfer_dismissal", ("low_txn_id", "high_txn_id"))):
        for col in cols:
            hits = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {col} IN "
                                f"({','.join('?' * len(removed_txns))})",
                                list(removed_txns)).fetchone()[0]
            assert hits == 0, (table, col)
    assert conn.execute("SELECT COUNT(*) FROM balance_snapshot WHERE import_batch_id = ?",
                        (two["a"],)).fetchone()[0] == 0
    # The other leg survives, unlinked.
    assert conn.execute("SELECT COUNT(*) FROM txn WHERE txn_id = ?", (b1,)).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM transfer_link").fetchone()[0] == 0


# --- refusals and --force (AC4) -------------------------------------------------------------

@pytest.mark.parametrize("kind", BLOCKERS)
def test_owner_edit_or_transfer_refuses_without_force(two, kind):
    conn = two["conn"]
    a1, b1 = two["a_txns"][0], two["b_txns"][0]
    _apply_blocker(conn, kind, a1, b1)
    plan = ledger.plan_batch_revert(conn, batch_id=two["a"])
    assert plan["blockers"][kind] == [a1]
    assert all(plan["blockers"][k] == [] for k in BLOCKERS if k != kind)
    before = state(conn)
    with pytest.raises(ValueError) as info:
        ledger.revert_import_batch(conn, batch_id=two["a"])
    message = str(info.value)
    assert kind.replace("_", " ") in message and f"#{a1}" in message
    assert "--force" in message and "nothing changed" in message
    assert state(conn) == before
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


@pytest.mark.parametrize("kind", BLOCKERS)
def test_force_cascades_and_keeps_the_other_batch(two, kind):
    conn = two["conn"]
    a1, b1 = two["a_txns"][0], two["b_txns"][0]
    _apply_blocker(conn, kind, a1, b1)
    b_txns_before = _batch_rows(conn, two["b"])["txn"]
    result = ledger.revert_import_batch(conn, batch_id=two["a"], force=True)
    assert result["status"] == "reverted"
    assert _txn_ids(conn, two["a"]) == []
    assert _batch_rows(conn, two["b"])["txn"] == b_txns_before
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_cli_refusal_without_force_writes_no_snapshot(capsys, two, db_path, tmp_path):
    conn = two["conn"]
    _apply_blocker(conn, "note", two["a_txns"][0], two["b_txns"][0])
    before = state(conn)
    backups = tmp_path / "backups"
    rc, out, err = run(capsys, "--db", db_path, "--backup-dir", backups, "batch", "revert",
                       two["a"])
    assert rc == 1 and "note" in err and "--force" in err
    assert state(conn) == before
    assert not backups.exists() or backup.list_snapshots(backups) == []


# --- dry run (AC2) --------------------------------------------------------------------------

def test_cli_dry_run_reports_and_writes_nothing(capsys, two, db_path, tmp_path):
    conn = two["conn"]
    a1 = two["a_txns"][0]
    _rule_tag(conn, two["a_txns"][1])
    _apply_blocker(conn, "manual_tag", a1, two["b_txns"][0])
    before = state(conn)
    backups = tmp_path / "backups"
    rc, out, _ = run(capsys, "--db", db_path, "--backup-dir", backups, "batch", "revert",
                     two["a"], "--dry-run")
    assert rc == 0
    assert out.startswith(f"dry run: batch #{two['a']} (ofx a.ofx")
    assert "nothing written" in out
    ids = ", ".join(f"#{i}" for i in two["a_txns"])
    assert f"  txn 3: {ids}" in out
    assert "  txn_tag 2:" in out and "  balance_snapshot 1:" in out
    assert f"  import_batch 1: #{two['a']}" in out
    assert "refused without --force:" in out and f"manual tag: #{a1}" in out
    assert state(conn) == before
    assert not backups.exists()

    rc, out, _ = run(capsys, "--db", db_path, "batch", "revert", two["a"], "--dry-run",
                     "--json")
    assert rc == 0
    plan = json.loads(out)
    assert set(plan["removed"]) == set(REMOVED_TABLES)
    assert set(plan["blockers"]) == set(BLOCKERS)
    assert plan["blockers"]["manual_tag"] == [a1]
    assert plan["snapshot"] is None
    assert state(conn) == before

    # The dry run lists exactly what a forced revert then removes.
    result = ledger.revert_import_batch(conn, batch_id=two["a"], force=True)
    assert result["removed"] == plan["removed"]
    gone = before["txn"]
    remaining = {r[0] for r in conn.execute("SELECT txn_id FROM txn")}
    assert {r[0] for r in gone} - remaining == set(plan["removed"]["txn"])


# --- re-import (AC3) ------------------------------------------------------------------------

def test_ofx_reimport_after_revert(two):
    conn = two["conn"]
    ledger.revert_import_batch(conn, batch_id=two["a"])
    again = _imp(conn, two["a_path"], "Checking")
    assert again["status"] == "imported"
    assert again["counts"]["new"] == 3
    assert len(_txn_ids(conn, again["import_batch_id"])) == 3


def test_extraction_reimport_after_revert(conn):
    accounts.add_account(conn, name="Loan", type="loan")
    sub = json.loads((FIXTURES / "loan_submission.json").read_text(encoding="utf-8"))
    doc = FIXTURES / "loan_stmt.pdf"
    first = importer.import_extraction(conn, doc, account="Loan", submission=sub)
    assert first["status"] == "imported"
    ledger.revert_import_batch(conn, batch_id=first["import_batch_id"])
    assert conn.execute("SELECT COUNT(*) FROM import_batch").fetchone()[0] == 0
    again = importer.import_extraction(conn, doc, account="Loan", submission=sub)
    assert again["status"] == "imported"
    assert again["counts"]["new"] == first["counts"]["new"]


# --- snapshot and atomicity (AC5) -----------------------------------------------------------

def test_cli_real_revert_takes_a_snapshot_holding_the_batch(capsys, two, db_path, tmp_path):
    backups = tmp_path / "backups"
    rc, out, err = run(capsys, "--db", db_path, "--backup-dir", backups, "batch", "revert",
                       two["a"])
    assert rc == 0, err
    snaps = backup.list_snapshots(backups)
    assert len(snaps) == 1
    assert out.splitlines()[0] == f"snapshot {snaps[0]}"
    assert out.splitlines()[1].startswith(f"reverted batch #{two['a']} (ofx a.ofx")
    snap = sqlite3.connect(snaps[0])
    try:
        assert snap.execute("SELECT COUNT(*) FROM import_batch WHERE import_batch_id = ?",
                            (two["a"],)).fetchone()[0] == 1
    finally:
        snap.close()
    assert _txn_ids(two["conn"], two["a"]) == []


def test_cli_json_real_revert(capsys, two, db_path, tmp_path):
    rc, out, err = run(capsys, "--db", db_path, "--backup-dir", tmp_path / "backups", "batch",
                       "revert", two["a"], "--json")
    assert rc == 0, err
    result = json.loads(out)
    assert result["status"] == "reverted" and result["snapshot"]
    assert result["removed"]["txn"] == two["a_txns"]


def test_cli_without_backup_dir_refuses_and_changes_nothing(capsys, two, db_path):
    before = state(two["conn"])
    rc, _, err = run(capsys, "--db", db_path, "batch", "revert", two["a"])
    assert rc == 1 and "backup" in err
    assert state(two["conn"]) == before


def test_cli_snapshot_failure_reverts_nothing(capsys, two, db_path, tmp_path, monkeypatch):
    def boom(path):
        raise db.DbError("synthetic verify failure")
    monkeypatch.setattr(backup, "verify_snapshot", boom)
    before = state(two["conn"])
    rc, _, err = run(capsys, "--db", db_path, "--backup-dir", tmp_path / "backups", "batch",
                     "revert", two["a"])
    assert rc == 1 and "synthetic verify failure" in err
    assert state(two["conn"]) == before


def test_failure_part_way_leaves_database_unchanged(two):
    conn = two["conn"]
    _rule_tag(conn, two["a_txns"][0])
    ledger.record_filed(conn, batch_id=two["a"], sha256=two["a_sha"])
    before = state(conn)
    conn.execute("CREATE TEMP TRIGGER boom BEFORE DELETE ON main.txn "
                 "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
    with pytest.raises(sqlite3.DatabaseError, match="synthetic failure"):
        ledger.revert_import_batch(conn, batch_id=two["a"])
    conn.execute("DROP TRIGGER temp.boom")
    assert not conn.in_transaction
    assert state(conn) == before
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


# --- unknown and repeated id (AC6) ----------------------------------------------------------

def test_unknown_batch_id_is_refused(capsys, two, db_path):
    before = state(two["conn"])
    with pytest.raises(ValueError, match=UNKNOWN):
        ledger.plan_batch_revert(two["conn"], batch_id=999)
    with pytest.raises(ValueError, match=UNKNOWN):
        ledger.revert_import_batch(two["conn"], batch_id=999)
    rc, _, err = run(capsys, "--db", db_path, "batch", "revert", 999, "--dry-run")
    assert rc == 1 and UNKNOWN in err and "nothing changed" in err
    assert state(two["conn"]) == before


def test_second_revert_of_the_same_batch_is_refused(capsys, two, db_path, tmp_path):
    backups = tmp_path / "backups"
    rc, _, _ = run(capsys, "--db", db_path, "--backup-dir", backups, "batch", "revert",
                   two["a"])
    assert rc == 0
    before = state(two["conn"])
    rc, _, err = run(capsys, "--db", db_path, "--backup-dir", backups, "batch", "revert",
                     two["a"])
    assert rc == 1 and UNKNOWN in err
    assert state(two["conn"]) == before
    assert len(backup.list_snapshots(backups)) == 1


def test_batch_id_must_be_an_integer(two):
    with pytest.raises(ValueError, match="batch id must be an integer"):
        ledger.plan_batch_revert(two["conn"], batch_id="1")

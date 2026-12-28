"""Receipt documents on a transaction (017_txn_document, #105): the migration and its triggers,
record / detach / lookup, the row shape and the has-a-receipt filter, byte-identical output on a
ledger with no references, batch revert, the CLI, the MCP surface and the docs.

Every hash, note, name and amount here is invented; digit runs are obviously fake.
"""

import asyncio
import json
import re
import shutil
import sqlite3
import threading
from pathlib import Path

import pytest
from conftest import all_migrations, build_ofx, txn
from test_category import NOW, _setup, _txn, run

from personalfinance import accounts, db, ledger, mcp_server, tags

ROOT = Path(__file__).resolve().parent.parent
MIGRATION = "017_txn_document.sql"
SHA_A = "a1" * 32
SHA_B = "b2" * 32
SHA_C = "c3" * 32
TRIGGERS = {"external_ref_txn_document_target", "txn_document_note_target",
            "txn_document_note_immutable", "txn_references_removed"}
MARKET = {"parts": [
    {"amount": "-42.00", "category": "Food:Groceries", "label": "weekly groceries"},
    {"amount": "-8.00", "category": "Food:Coffee", "tags": ["gift"]},
]}
BAD_NOTES = {
    "blank": "   ",
    "long": "x" * 201,
    "control": "till\x07slip",
    "format": "till\u202eslip",
    "digits": "card 123456789",
}


@pytest.fixture()
def books(conn):
    _setup(conn)
    tags.add_tag(conn, name="gift")
    return conn


@pytest.fixture()
def pf(capsys, tmp_path):
    db_path = tmp_path / "data" / "pf.db"

    def call(*argv):
        return run(capsys, "--db", db_path, *argv)

    assert call("migrate")[0] == 0
    conn = db.connect(db_path)
    _setup(conn)
    conn.close()
    call.db_path = db_path
    return call


@pytest.fixture()
def live(tmp_path, monkeypatch):
    db_path = tmp_path / "data" / "pf.db"
    conn = db.connect(db_path)
    db.migrate(conn)
    _setup(conn)
    tags.add_tag(conn, name="gift")
    conn.close()
    monkeypatch.setenv("PF_DB", str(db_path))
    return db_path


def _stored(conn):
    """Every reference and note, as stored."""
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")]
            for t in ("external_ref", "txn_document_note")}


def _ref(conn, txn_id, value=SHA_A, system="filingcabinet", kind="sha256"):
    """A raw txn reference, bypassing the engine; returns its id."""
    with conn:
        return conn.execute(
            "INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, ref_value, "
            "created_at) VALUES ('txn', ?, ?, ?, ?, ?)",
            (txn_id, system, kind, value, NOW)).lastrowid


def _raw_note(conn, ref_id, note="till slip"):
    with conn:
        conn.execute("INSERT INTO txn_document_note (external_ref_id, note, created_at) "
                     "VALUES (?, ?, ?)", (ref_id, note, NOW))


def _documents(conn, txn_id):
    return ledger.get_transaction(conn, txn_id=txn_id).get("documents")


def _everything_else(conn, txn_id):
    """The transaction with its tags, parts and derived owner, without its documents."""
    row = ledger.get_transaction(conn, txn_id=txn_id)
    row.pop("documents", None)
    return row, tuple(conn.execute("SELECT * FROM txn WHERE txn_id = ?", (txn_id,)).fetchone())


# --- migration ------------------------------------------------------------------------------

def test_migration_017_adds_one_strict_table_and_four_triggers(tmp_path, db_path):
    assert MIGRATION in all_migrations()
    migs = tmp_path / "migs016"
    migs.mkdir()
    for path in sorted(db.DEFAULT_MIGRATIONS_DIR.glob("*.sql")):
        if path.name < "017":
            shutil.copy(path, migs)
    conn = db.connect(db_path)
    try:
        db.migrate(conn, migs)
        conn.execute("INSERT INTO account (owner_id, name, type, created_at) "
                     "VALUES (1, 'Checking', 'checking', ?)", (NOW,))
        _txn(conn, 1, "2026-01-05", "k1", -100, payee="Synthetic payee")
        _ref(conn, 1)

        def schema():
            return {(r["type"], r["name"]): r["sql"] for r in conn.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL")}

        def rows():
            return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t}")]
                    for t in ("txn", "account", "external_ref")}

        before, data = schema(), rows()
        shutil.copy(db.DEFAULT_MIGRATIONS_DIR / MIGRATION, migs)
        assert db.migrate(conn, migs) == [MIGRATION]
        after = schema()
        assert set(after) - set(before) == (
            {("table", "txn_document_note")} | {("trigger", t) for t in TRIGGERS})
        assert {k: after[k] for k in before} == before
        assert after[("table", "txn_document_note")].rstrip().endswith("STRICT")
        assert rows() == data
    finally:
        conn.close()


def test_trigger_refuses_a_filingcabinet_reference_on_a_missing_transaction(books):
    with pytest.raises(sqlite3.IntegrityError, match="needs an existing transaction"):
        _ref(books, 99)
    _ref(books, 99, value="P1", system="pemr", kind="procedure_id")  # other systems: unchanged


def test_trigger_refuses_a_note_on_anything_but_a_transaction_document(books):
    other = _ref(books, 2, value="P1", system="pemr", kind="procedure_id")
    with books:
        batch_ref = books.execute(
            "INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, ref_value, "
            "created_at) VALUES ('import_batch', 1, 'filingcabinet', 'sha256', ?, ?)",
            (SHA_B, NOW)).lastrowid
    for ref_id in (other, batch_ref, 999):
        with pytest.raises(sqlite3.IntegrityError, match="needs a transaction document"):
            _raw_note(books, ref_id)


def test_note_table_checks_and_immutability(books):
    ref_id = _ref(books, 2)
    for bad in ("  ", "x" * 201):
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            _raw_note(books, ref_id, bad)
    _raw_note(books, ref_id)
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        _raw_note(books, ref_id, "a second note")
    with pytest.raises(sqlite3.IntegrityError, match="never changes"):
        with books:
            books.execute("UPDATE txn_document_note SET note = 'other'")


def test_deleting_a_transaction_removes_its_notes_and_references_of_any_system(books):
    ledger.record_txn_document(books, txn_id=2, sha256=SHA_A, note="till slip")
    _raw_note(books, _ref(books, 2, value=SHA_B), "second slip")
    _ref(books, 2, value="P1", system="pemr", kind="procedure_id")
    _raw_note(books, _ref(books, 3, value=SHA_A), "kept")
    with books:
        books.execute("DELETE FROM txn WHERE txn_id = 2")
    assert [r[0] for r in books.execute("SELECT entity_id FROM external_ref")] == [3]
    assert [r[0] for r in books.execute("SELECT note FROM txn_document_note")] == ["kept"]


# --- record ---------------------------------------------------------------------------------

def test_record_is_idempotent_and_lowercases_the_hash(books):
    first = ledger.record_txn_document(books, txn_id=2, sha256=SHA_A.upper())
    assert first["status"] == "recorded" and first["sha256"] == SHA_A and first["txn_id"] == 2
    assert first["documents"] == [{"sha256": SHA_A, "note": None}]
    ref = books.execute("SELECT entity_type, entity_id, system, ref_kind, ref_value "
                        "FROM external_ref").fetchall()
    assert [tuple(r) for r in ref] == [("txn", 2, "filingcabinet", "sha256", SHA_A)]
    before = _stored(books)
    assert ledger.record_txn_document(books, txn_id=2, sha256=SHA_A)["status"] == "unchanged"
    assert _stored(books) == before


def test_record_note_is_added_once_and_never_overwritten(books):
    ledger.record_txn_document(books, txn_id=2, sha256=SHA_A)
    added = ledger.record_txn_document(books, txn_id=2, sha256=SHA_A, note="  till slip ")
    assert added["status"] == "note_added"
    assert added["documents"] == [{"sha256": SHA_A, "note": "till slip"}]
    before = _stored(books)
    for note in ("till slip", None):
        again = ledger.record_txn_document(books, txn_id=2, sha256=SHA_A, note=note)
        assert again["status"] == "unchanged"
    with pytest.raises(ValueError, match="different note.*pf txn detach-filed.*nothing recorded"
                       ) as err:
        ledger.record_txn_document(books, txn_id=2, sha256=SHA_A, note="other words")
    assert "other words" not in str(err.value) and "till slip" not in str(err.value)
    assert _stored(books) == before


@pytest.mark.parametrize("sha", ["", "abc", "g" * 64, SHA_A + "a", None, 12])
def test_record_refuses_a_malformed_sha256(books, sha):
    with pytest.raises(ValueError, match="malformed sha256.*nothing recorded$"):
        ledger.record_txn_document(books, txn_id=2, sha256=sha)
    assert _stored(books) == {"external_ref": [], "txn_document_note": []}


@pytest.mark.parametrize("txn_id", [99, 0, -1, True, "2", 2**63])
def test_record_refuses_an_unknown_or_bad_transaction(books, txn_id):
    with pytest.raises(ValueError, match="nothing recorded$"):
        ledger.record_txn_document(books, txn_id=txn_id, sha256=SHA_A, note="till slip")
    assert _stored(books) == {"external_ref": [], "txn_document_note": []}


@pytest.mark.parametrize("note", [*BAD_NOTES.values(), 5], ids=[*BAD_NOTES, "not-text"])
def test_record_refuses_a_bad_note_without_echoing_it(books, note):
    with pytest.raises(ValueError, match="document note.*nothing recorded$") as err:
        ledger.record_txn_document(books, txn_id=2, sha256=SHA_A, note=note)
    assert "123456789" not in str(err.value) and "xxx" not in str(err.value)
    assert _stored(books) == {"external_ref": [], "txn_document_note": []}


def test_concurrent_records_of_one_document_give_recorded_and_unchanged(books, db_path):
    barrier, results = threading.Barrier(2), []

    def record():
        conn = db.connect(db_path)
        try:
            barrier.wait(timeout=10)
            results.append(ledger.record_txn_document(conn, txn_id=2, sha256=SHA_A)["status"])
        except Exception as exc:  # reported by the assertion below
            results.append(repr(exc))
        finally:
            conn.close()

    threads = [threading.Thread(target=record) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(results) == ["recorded", "unchanged"]


def test_many_to_many(books):
    ledger.record_txn_document(books, txn_id=2, sha256=SHA_B, note="first")
    ledger.record_txn_document(books, txn_id=2, sha256=SHA_A)
    ledger.record_txn_document(books, txn_id=4, sha256=SHA_B)
    assert _documents(books, 2) == [{"sha256": SHA_B, "note": "first"},
                                    {"sha256": SHA_A, "note": None}]  # record order
    assert _documents(books, 4) == [{"sha256": SHA_B, "note": None}]


# --- lookup, list, count --------------------------------------------------------------------

def test_lookup_is_newest_first_and_empty_for_an_unknown_hash(books):
    for txn_id in (4, 1, 3):
        ledger.record_txn_document(books, txn_id=txn_id, sha256=SHA_A)
    ledger.record_txn_document(books, txn_id=6, sha256=SHA_B)
    rows = ledger.lookup_transactions(books, sha256=SHA_A.upper())
    assert [r["txn_id"] for r in rows] == [4, 3, 1]
    listed = {r["txn_id"]: r for r in ledger.list_transactions(books)}
    assert rows == [listed[4], listed[3], listed[1]]
    assert ledger.lookup_transactions(books, sha256=SHA_C) == []
    with pytest.raises(ValueError, match="malformed sha256"):
        ledger.lookup_transactions(books, sha256="abc")


def test_lookup_ignores_other_references(books):
    with books:
        books.execute("INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, "
                      "ref_value, created_at) VALUES ('import_batch', 2, 'filingcabinet', "
                      "'sha256', ?, ?)", (SHA_A, NOW))
    _ref(books, 3, value=SHA_A, system="pemr")
    assert ledger.lookup_transactions(books, sha256=SHA_A) == []
    assert ledger.list_transactions(books, has_receipt=True) == []
    assert _documents(books, 3) is None


def test_documents_key_only_on_rows_with_documents(books):
    ledger.record_txn_document(books, txn_id=2, sha256=SHA_A, note="till slip")
    rows = {r["txn_id"]: r for r in ledger.list_transactions(books)}
    assert rows[2]["documents"] == [{"sha256": SHA_A, "note": "till slip"}]
    assert all("documents" not in r for t, r in rows.items() if t != 2)
    assert "documents" not in ledger.get_transaction(books, txn_id=1)


def test_has_receipt_filters_list_and_count_with_other_filters(books):
    for txn_id in (1, 2, 4):
        ledger.record_txn_document(books, txn_id=txn_id, sha256=SHA_A)
    assert [r["txn_id"] for r in ledger.list_transactions(books, has_receipt=True)] == [4, 2, 1]
    assert ledger.count_transactions(books, has_receipt=True) == 3
    both = {"has_receipt": True, "account": "Checking", "since": "2026-01-06"}
    assert [r["txn_id"] for r in ledger.list_transactions(books, **both)] == [2]
    assert ledger.count_transactions(books, **both) == 1


def test_documents_are_attached_past_the_500_id_chunk(books):
    ids = [_txn(books, 1, "2026-02-01", f"bulk{n}", -100) for n in range(501)]
    for txn_id in (ids[0], ids[-1]):
        ledger.record_txn_document(books, txn_id=txn_id, sha256=SHA_A)
    rows = ledger.list_transactions(books, limit=1000)
    assert {r["txn_id"] for r in rows if "documents" in r} == {ids[0], ids[-1]}


# --- detach ---------------------------------------------------------------------------------

def test_detach_removes_only_that_reference_and_its_note(books):
    ledger.set_txn_note(books, txn_id=2, note="weekly shop")
    ledger.record_txn_document(books, txn_id=2, sha256=SHA_A, note="wrong words")
    ledger.record_txn_document(books, txn_id=2, sha256=SHA_B, note="kept")
    ledger.record_txn_document(books, txn_id=4, sha256=SHA_A, note="also kept")
    result = ledger.detach_txn_document(books, txn_id=2, sha256=SHA_A.upper())
    assert result["sha256"] == SHA_A and result["document_note"] == "wrong words"
    assert result["note"] == "weekly shop"  # the transaction's own note
    assert result["documents"] == [{"sha256": SHA_B, "note": "kept"}]
    assert _documents(books, 4) == [{"sha256": SHA_A, "note": "also kept"}]
    again = ledger.record_txn_document(books, txn_id=2, sha256=SHA_A, note="right words")
    assert again["status"] == "recorded"
    ledger.detach_txn_document(books, txn_id=2, sha256=SHA_A)
    last = ledger.detach_txn_document(books, txn_id=2, sha256=SHA_B)
    assert "documents" not in last


@pytest.mark.parametrize(("txn_id", "sha", "match"), [
    (2, SHA_B, "is not recorded against transaction #2"),
    (3, SHA_A, "is not recorded against transaction #3"),
    (99, SHA_A, "no transaction #99"),
    (0, SHA_A, "txn id must be"),
    (2, "abc", "malformed sha256"),
])
def test_detach_of_an_absent_reference_is_refused(books, txn_id, sha, match):
    ledger.record_txn_document(books, txn_id=2, sha256=SHA_A, note="till slip")
    before = _stored(books)
    with pytest.raises(ValueError, match=f"{match}.*nothing detached$"):
        ledger.detach_txn_document(books, txn_id=txn_id, sha256=sha)
    assert _stored(books) == before


def test_record_and_detach_never_change_the_transaction(books):
    ledger.set_txn_category(books, txn_ids=[2], category="Food")
    ledger.set_txn_tags(books, txn_ids=[2], add=["gift"])
    ledger.set_txn_owner(books, txn_id=2, owner="Alex")
    ledger.set_txn_note(books, txn_id=2, note="weekly shop")
    ledger.split_txn(books, txn_id=2, submission=MARKET)
    before = _everything_else(books, 2)
    assert before[0]["parts"] and before[0]["tags"] and before[0]["owner"] == "Alex"
    steps = (lambda: ledger.record_txn_document(books, txn_id=2, sha256=SHA_A),
             lambda: ledger.record_txn_document(books, txn_id=2, sha256=SHA_A, note="slip"),
             lambda: ledger.record_txn_document(books, txn_id=2, sha256=SHA_B),
             lambda: ledger.detach_txn_document(books, txn_id=2, sha256=SHA_A))
    counts = []
    for step in steps:
        step()
        assert _everything_else(books, 2) == before
        counts.append(len(_documents(books, 2) or []))
    assert counts == [1, 1, 2, 1]


# --- CLI ------------------------------------------------------------------------------------

PLAIN_TEXT = """\
#2  2026-01-06        -50.00 USD  Checking  Example Market - POS
#1  2026-01-05         -4.50 USD  Checking  CORNER COFFEE #12
"""
PLAIN_ROW = {
    "txn_id": 1, "account": "Checking", "owner": "Primary", "owner_overridden": False,
    "posted_on": "2026-01-05", "amount_minor": -450, "currency": "USD",
    "payee": "CORNER COFFEE #12", "description": None, "category": None,
    "category_source": None, "category_rule": None, "import_batch_id": None, "note": None,
    "tags": [],
}


def test_no_references_gives_the_same_list_output_as_before(pf):
    assert pf("txn", "list", "--until", "2026-01-06") == (0, PLAIN_TEXT, "")
    rc, out, _ = pf("txn", "list", "--until", "2026-01-05", "--json")
    assert rc == 0 and out == json.dumps([PLAIN_ROW], indent=2) + "\n"
    before = [pf("txn", "list", *extra)[1] for extra in ((), ("--json",))]
    assert pf("txn", "record-filed", "--txn", 2, "--sha256", SHA_A)[0] == 0
    during = [pf("txn", "list", *extra)[1] for extra in ((), ("--json",))]
    assert during[0] != before[0] and during[1] != before[1]
    assert pf("txn", "detach-filed", "--txn", 2, "--sha256", SHA_A)[0] == 0
    assert [pf("txn", "list", *extra)[1] for extra in ((), ("--json",))] == before


def test_cli_record_list_show_lookup_and_detach(pf):
    def record(*extra):
        return pf("txn", "record-filed", "--txn", 2, "--sha256", SHA_A.upper(), *extra)

    assert record() == (0, f"recorded txn #2 filed {SHA_A}\n", "")
    assert record() == (0, f"already recorded: txn #2 filed {SHA_A}\n", "")
    assert record("--note", "till slip") == (0, f"note added: txn #2 filed {SHA_A}\n", "")
    rc, out, _ = record("--json")
    assert rc == 0 and json.loads(out)["status"] == "unchanged"

    filed = f"    filed {SHA_A}  till slip\n"
    market = "#2  2026-01-06        -50.00 USD  Checking  Example Market - POS\n"
    assert pf("txn", "list", "--until", "2026-01-06")[1] == PLAIN_TEXT.replace(
        market, market + filed)
    assert pf("txn", "list", "--has-receipt")[1] == market + filed
    assert pf("txn", "count", "--has-receipt")[1] == "1\n"
    assert pf("txn", "show", "--txn", 2)[1] == market + "  no parts\n" + filed
    assert pf("txn", "show", "--txn", 1)[1].endswith("CORNER COFFEE #12\n  no parts\n")
    assert pf("txn", "lookup", "--sha256", SHA_A) == (0, market + filed, "")
    rc, out, _ = pf("txn", "lookup", "--sha256", SHA_A, "--json")
    assert [r["txn_id"] for r in json.loads(out)] == [2]
    assert pf("txn", "lookup", "--sha256", SHA_B) == (0, "no transactions\n", "")
    assert pf("txn", "lookup", "--sha256", SHA_B, "--json") == (0, "[]\n", "")

    assert pf("txn", "detach-filed", "--txn", 2, "--sha256", SHA_A) == (
        0, f"detached {SHA_A} from txn #2\n", "")
    rc, out, err = pf("txn", "detach-filed", "--txn", 2, "--sha256", SHA_A)
    assert rc == 1 and not out and err.startswith("error: ") and "nothing detached" in err
    assert record()[0] == 0
    rc, out, _ = pf("txn", "detach-filed", "--txn", 2, "--sha256", SHA_A, "--json")
    assert rc == 0 and json.loads(out)["sha256"] == SHA_A


@pytest.mark.parametrize("argv", [
    ("record-filed", "--txn", 2, "--sha256", "abc"),
    ("record-filed", "--txn", 99, "--sha256", SHA_A),
    ("record-filed", "--txn", 2, "--sha256", SHA_A, "--note", "card 123456789"),
    ("lookup", "--sha256", "abc"),
])
def test_cli_refusals_exit_1_with_one_error_line(pf, argv):
    rc, out, err = pf("txn", *argv)
    assert rc == 1 and not out
    assert err.startswith("error: ") and err.count("\n") == 1 and "123456789" not in err
    conn = db.connect(pf.db_path)
    try:
        assert _stored(conn) == {"external_ref": [], "txn_document_note": []}
    finally:
        conn.close()


# --- batch revert ---------------------------------------------------------------------------

def test_batch_revert_removes_references_and_counts_notes(capsys, tmp_path, write_ofx):
    db_path = tmp_path / "data" / "pf.db"
    assert run(capsys, "--db", db_path, "migrate")[0] == 0
    conn = db.connect(db_path)
    accounts.add_account(conn, name="Checking", type="checking")
    conn.close()
    for name, fitid, day in (("jan.ofx", "R1", "20260105"), ("feb.ofx", "R2", "20260205")):
        stmt = write_ofx(name, build_ofx([txn(fitid, amt="-4.50", dt=day)], balance=None))
        assert run(capsys, "--db", db_path, "import", stmt, "--account", "Checking")[0] == 0
    conn = db.connect(db_path)
    try:
        one, two = (r[0] for r in conn.execute("SELECT txn_id FROM txn ORDER BY txn_id"))
        ledger.record_txn_document(conn, txn_id=two, sha256=SHA_A, note="other batch")
        ledger.record_txn_document(conn, txn_id=one, sha256=SHA_A, note="till slip")
        ledger.record_txn_document(conn, txn_id=one, sha256=SHA_B)
        note_id = conn.execute("SELECT txn_document_note_id FROM txn_document_note "
                               "WHERE note = 'till slip'").fetchone()[0]
        plan = ledger.plan_batch_revert(conn, batch_id=1)
        assert plan["removed"].get("txn_document_note") == [note_id]
        assert len(plan["removed"]["external_ref"]) == 2
        assert tuple(plan["removed"]) == ledger.REVERT_TABLES
        assert ledger.revert_refusal(plan) is None
    finally:
        conn.close()
    rc, out, _ = run(capsys, "--db", db_path, "batch", "revert", 1, "--dry-run")
    assert rc == 0 and f"  txn_document_note 1: #{note_id}\n" in out
    rc, out, _ = run(capsys, "--db", db_path, "--backup-dir", tmp_path / "backups", "batch",
                     "revert", 1, "--json")
    assert rc == 0 and json.loads(out)["removed"] == plan["removed"]
    conn = db.connect(db_path)
    try:
        assert [r["txn_id"] for r in ledger.lookup_transactions(conn, sha256=SHA_A)] == [two]
        assert _documents(conn, two) == [{"sha256": SHA_A, "note": "other batch"}]
        assert conn.execute("SELECT COUNT(*) FROM external_ref WHERE entity_type = 'txn'"
                            ).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM txn_document_note").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()


# --- MCP ------------------------------------------------------------------------------------

def _read(fn, *args, **kwargs):
    conn = mcp_server._connect()
    try:
        return fn(conn, *args, **kwargs)
    finally:
        conn.close()


def test_mcp_record_lookup_and_has_receipt_round_trip(live):
    done = mcp_server.txn_record_filed(2, SHA_A, note="till slip")
    assert done["status"] == "recorded"
    assert done["documents"] == [{"sha256": SHA_A, "note": "till slip"}]
    assert mcp_server.txn_record_filed(2, SHA_A)["status"] == "unchanged"
    assert [r["txn_id"] for r in _read(mcp_server.txn_lookup, SHA_A)] == [2]
    assert _read(mcp_server.txn_lookup, SHA_B) == []
    assert [r["txn_id"] for r in _read(mcp_server.txn_list, has_receipt=True)] == [2]
    assert _read(mcp_server.txn_count, has_receipt=True) == {"total": 1}


@pytest.mark.parametrize("args", [
    (2, "abc", None), (99, SHA_A, None), ("2", SHA_A, None), (2, SHA_A, "card 123456789"),
    (2, SHA_A, 5),
])
def test_mcp_bad_record_is_a_tool_error(live, args):
    with pytest.raises(mcp_server.ToolError, match="nothing recorded") as err:
        mcp_server.txn_record_filed(*args)
    assert "123456789" not in str(err.value)
    assert _read(_stored) == {"external_ref": [], "txn_document_note": []}


def test_mcp_bad_lookup_and_flag_are_tool_errors(live):
    with pytest.raises(mcp_server.ToolError, match="malformed sha256"):
        _read(mcp_server.txn_lookup, "abc")
    for tool in (mcp_server.txn_list, mcp_server.txn_count):
        with pytest.raises(mcp_server.ToolError, match="has_receipt must be true or false"):
            _read(tool, has_receipt="yes")


def test_mcp_set_verbs_return_documents_only_when_there_are_some(live):
    mcp_server.txn_record_filed(2, SHA_A)
    calls = (lambda i: mcp_server.txn_set_category([i], "Food")[0],
             lambda i: mcp_server.txn_set_tags([i], add=["gift"])[0],
             lambda i: mcp_server.txn_set_note(i, "weekly shop"))
    for call in calls:
        assert call(2)["documents"] == [{"sha256": SHA_A, "note": None}]
        assert "documents" not in call(3)


def test_mcp_registered_tools_shape():
    pytest.importorskip("mcp.server.fastmcp")
    tools = {t.name: t for t in asyncio.run(mcp_server.build_server().list_tools())}
    assert tools["txn_lookup"].annotations.readOnlyHint is True
    record = tools["txn_record_filed"]
    assert record.annotations.readOnlyHint is False
    assert record.annotations.destructiveHint is False
    assert record.annotations.idempotentHint is True
    assert "owner approved" in " ".join(record.description.split())
    assert not any("detach" in name for name in tools)
    for name in ("txn_list", "txn_set_category", "txn_set_tags", "txn_set_note"):
        assert "documents" in tools[name].description, name


# --- docs -----------------------------------------------------------------------------------

def test_docs_describe_documenting_a_transaction():
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    match = re.search(r"^## Documenting a transaction\n(.*?)^## ", agents, re.M | re.S)
    assert match, "AGENTS.md has no '## Documenting a transaction' section"
    body = " ".join(match.group(1).split())
    for name in ("txn_record_filed", "txn_lookup", "pf txn detach-filed", "FilingCabinet"):
        assert name in body, name
    assert body.index("confirm with the owner") < body.index("txn_record_filed(")
    arch = (ROOT / "docs" / "Architecture.md").read_text(encoding="utf-8")
    assert MIGRATION in arch and "txn_document_note" in arch
    seams = (ROOT / "docs" / "Architecture_Integrations.md").read_text(encoding="utf-8")
    assert "txn_record_filed" in seams and "are not built" not in seams

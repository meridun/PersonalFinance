"""Transaction notes (014_txn_note): the migration, set / replace / clear, the refusals, survival
across a re-import and `pf categorize`, the `has_note` filter, the CLI and the MCP surface.

Every name, payee and note here is invented; digit runs are obviously fake.
"""

import asyncio
import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from conftest import build_ofx, txn
from test_category import COFFEE, NOW, _setup, _toml, _txn, run

from personalfinance import db, ledger, mcp_server, rules, tags

SOFA = "three-seat sofa for the den"
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def books(conn):
    _setup(conn)
    return conn


def _all(conn):
    return [tuple(r) for r in conn.execute("SELECT * FROM txn ORDER BY txn_id")]


def _fixed(conn, txn_id):
    """Everything about a transaction except its note."""
    row = ledger.transaction_rows(conn, [txn_id])[txn_id]
    return {k: v for k, v in row.items() if k != "note"}


# --- migration ------------------------------------------------------------------------------

def test_migration_014_is_newest_and_adds_a_nullable_note(conn):
    assert db.applied_versions(conn)[-1] == "014_txn_note.sql"
    cols = {r["name"]: r for r in conn.execute("PRAGMA table_info(txn)")}
    assert "note" in cols and cols["note"]["notnull"] == 0 and cols["note"]["type"] == "TEXT"


def test_migration_014_check_refuses_blank_and_overlong(books):
    for bad in ("", "x" * 201):
        with pytest.raises(sqlite3.IntegrityError):
            books.execute("UPDATE txn SET note = ? WHERE txn_id = 1", (bad,))
    books.execute("UPDATE txn SET note = ? WHERE txn_id = 1", ("x" * 200,))


def test_migration_014_on_a_populated_013_database(tmp_path, db_path):
    migs = tmp_path / "migs013"
    migs.mkdir()
    for path in sorted(db.DEFAULT_MIGRATIONS_DIR.glob("*.sql")):
        if path.name < "014":
            shutil.copy(path, migs)
    conn = db.connect(db_path)
    try:
        assert len(db.migrate(conn, migs)) == 13
        conn.execute("INSERT INTO account (owner_id, name, type, created_at) "
                     "VALUES (1, 'Checking', 'checking', ?)", (NOW,))
        _txn(conn, 1, "2026-01-05", "k1", -100, payee="Synthetic payee")
        _txn(conn, 1, "2026-01-06", "k2", 250)
        before = _all(conn)
        shutil.copy(db.DEFAULT_MIGRATIONS_DIR / "014_txn_note.sql", migs)
        assert db.migrate(conn, migs) == ["014_txn_note.sql"]
        after = _all(conn)
        assert [r[:-1] for r in after] == before and all(r[-1] is None for r in after)
    finally:
        conn.close()


# --- ledger ---------------------------------------------------------------------------------

def test_set_replace_and_clear_change_only_the_note(books):
    ledger.set_txn_category(books, txn_ids=[1], category="Food:Coffee")
    tags.add_tag(books, name="trip")
    ledger.set_txn_tags(books, txn_ids=[1], add=["trip"])
    ledger.set_txn_owner(books, txn_id=1, owner="Alex")
    fixed = _fixed(books, 1)
    row = ledger.set_txn_note(books, txn_id=1, note=f"  {SOFA} ")
    assert row["note"] == SOFA and {k: v for k, v in row.items() if k != "note"} == fixed
    assert ledger.set_txn_note(books, txn_id=1, note="garden chairs")["note"] == "garden chairs"
    assert _fixed(books, 1) == fixed
    assert ledger.set_txn_note(books, txn_id=1, note=None)["note"] is None
    assert _fixed(books, 1) == fixed
    assert fixed["category_source"] == "manual" and fixed["owner_overridden"] is True


@pytest.mark.parametrize("note, match", [
    ("x" * 201, "200"),
    ("sofa\x1bden", "control"),
    ("sofa‮den", "control"),
    ("order 123456789", "9 or more digits"),
    ("order １２３４５６７８９", "9 or more digits"),
    ("   ", "blank"),
    (42, "string"),
])
def test_bad_notes_are_refused_and_nothing_is_stored(books, note, match):
    before = _all(books)
    with pytest.raises(ValueError, match=match) as err:
        ledger.set_txn_note(books, txn_id=1, note=note)
    assert _all(books) == before
    assert "123456789" not in str(err.value) and "１２３" not in str(err.value)


def test_limits_accept_200_chars_and_8_digits(books):
    assert ledger.set_txn_note(books, txn_id=1, note="x" * 200)["note"] == "x" * 200
    assert ledger.set_txn_note(books, txn_id=2, note="order 12345678")["note"] == "order 12345678"
    full = "１" * 8
    assert ledger.set_txn_note(books, txn_id=3, note=full)["note"] == full


def test_no_op_and_unknown_refusals(books):
    with pytest.raises(ValueError, match="no transaction #99"):
        ledger.set_txn_note(books, txn_id=99, note=SOFA)
    with pytest.raises(ValueError, match="has no note to clear"):
        ledger.set_txn_note(books, txn_id=1, note=None)
    ledger.set_txn_note(books, txn_id=1, note=SOFA)
    before = _all(books)
    with pytest.raises(ValueError, match="already has that note"):
        ledger.set_txn_note(books, txn_id=1, note=SOFA)
    assert _all(books) == before


def test_has_note_filter_list_and_count_agree(books):
    ledger.set_txn_note(books, txn_id=1, note=SOFA)
    ledger.set_txn_note(books, txn_id=4, note="equipment rental on a trip")
    rows = ledger.list_transactions(books, has_note=True)
    assert {r["txn_id"] for r in rows} == {1, 4}
    assert ledger.count_transactions(books, has_note=True) == 2
    assert [r["txn_id"] for r in ledger.list_transactions(books, has_note=True,
                                                          account="Checking")] == [1]
    assert ledger.count_transactions(books, has_note=True, account="Card") == 1
    assert all("note" in r for r in ledger.list_transactions(books))


# --- survival -------------------------------------------------------------------------------

def test_note_survives_reimport_and_categorize(capsys, tmp_path, write_ofx):
    db_path = tmp_path / "data" / "pf.db"
    assert run(capsys, "--db", db_path, "migrate")[0] == 0
    conn = db.connect(db_path)
    _setup(conn)
    conn.close()
    stmt = write_ofx("jan.ofx", build_ofx([txn("C1", amt="-4.50", name="CORNER COFFEE #12")]))
    assert run(capsys, "--db", db_path, "import", stmt, "--account", "Checking")[0] == 0
    conn = db.connect(db_path)
    try:
        tid = conn.execute("SELECT txn_id FROM txn WHERE import_batch_id = 1").fetchone()[0]
        ledger.set_txn_note(conn, txn_id=tid, note=SOFA)
    finally:
        conn.close()
    rc, out, _ = run(capsys, "--db", db_path, "import", stmt, "--account", "Checking", "--json")
    assert rc == 0 and json.loads(out)["counts"]["new"] == 0
    rules_file = tmp_path / "private" / "rules.toml"
    rules_file.parent.mkdir()
    rules_file.write_text(_toml(COFFEE), encoding="utf-8")
    conn = db.connect(db_path)
    try:
        assert ledger.transaction_rows(conn, [tid])[tid]["note"] == SOFA
        rules.categorize(conn, rules_file=rules_file)
        row = ledger.transaction_rows(conn, [tid])[tid]
        assert row["category"] == "Food:Coffee" and row["note"] == SOFA
    finally:
        conn.close()


# --- CLI ------------------------------------------------------------------------------------

@pytest.fixture()
def pf(capsys, tmp_path):
    db_path = tmp_path / "data" / "pf.db"

    def call(*argv):
        return run(capsys, "--db", db_path, *argv)

    assert call("migrate")[0] == 0
    conn = db.connect(db_path)
    _setup(conn)
    conn.close()
    return call


def test_cli_set_note_list_and_clear(pf):
    rc, out, _ = pf("txn", "set-note", "--txn", 1, "--note", SOFA)
    assert rc == 0 and out.strip() == f"txn #1: note set: {SOFA}"
    rc, out, _ = pf("txn", "list")
    line = next(x for x in out.splitlines() if x.startswith("#1 "))
    assert line.endswith(f"  note: {SOFA}")
    assert all("note:" not in x for x in out.splitlines() if not x.startswith("#1 "))
    rows = json.loads(pf("txn", "list", "--json")[1])
    assert {r["txn_id"]: r["note"] for r in rows}[1] == SOFA
    assert {r["note"] for r in rows if r["txn_id"] != 1} == {None}
    rows = json.loads(pf("txn", "list", "--has-note", "--json")[1])
    assert [r["txn_id"] for r in rows] == [1]
    assert pf("txn", "count", "--has-note")[1].strip() == "1"
    rc, out, _ = pf("txn", "set-note", "--txn", 1, "--note", "garden chairs", "--json")
    assert rc == 0 and json.loads(out)["note"] == "garden chairs"
    rc, out, _ = pf("txn", "set-note", "--txn", 1, "--clear")
    assert rc == 0 and out.strip() == "txn #1: note cleared"
    assert pf("txn", "count", "--has-note")[1].strip() == "0"


def test_cli_set_note_argument_errors(pf):
    with pytest.raises(SystemExit):
        pf("txn", "set-note", "--txn", 1, "--note", SOFA, "--clear")
    with pytest.raises(SystemExit):
        pf("txn", "set-note", "--txn", 1)


def test_cli_refused_note_does_not_echo(pf):
    rc, out, err = pf("txn", "set-note", "--txn", 1, "--note", "card 123456789")
    assert rc == 1 and "error:" in err and "123456789" not in out + err


# --- MCP ------------------------------------------------------------------------------------

@pytest.fixture()
def live(tmp_path, monkeypatch):
    db_path = tmp_path / "data" / "pf.db"
    conn = db.connect(db_path)
    db.migrate(conn)
    _setup(conn)
    conn.close()
    monkeypatch.setenv("PF_DB", str(db_path))
    return db_path


def test_mcp_set_note_list_count_and_clear(live):
    assert "txn_set_note" in mcp_server.WRITE_TOOLS
    assert mcp_server.txn_set_note(2, SOFA)["note"] == SOFA
    conn = mcp_server._connect()
    try:
        rows = mcp_server.txn_list(conn)
        assert all("note" in r for r in rows)
        assert [r["txn_id"] for r in mcp_server.txn_list(conn, has_note=True)] == [2]
        assert mcp_server.txn_count(conn, has_note=True) == {"total": 1}
        with pytest.raises(mcp_server.ToolError):
            mcp_server.txn_list(conn, has_note="yes")
    finally:
        conn.close()
    assert mcp_server.txn_set_note(2, None)["note"] is None


@pytest.mark.parametrize("note", ["card 123456789", "x" * 201, "a\x1bb", 7])
def test_mcp_bad_note_is_a_tool_error(live, note):
    with pytest.raises(mcp_server.ToolError) as err:
        mcp_server.txn_set_note(1, note)
    assert "123456789" not in str(err.value)
    conn = db.connect_readonly(live)
    try:
        assert conn.execute("SELECT COUNT(*) FROM txn WHERE note IS NOT NULL").fetchone()[0] == 0
    finally:
        conn.close()


def test_mcp_registered_tool_shape():
    pytest.importorskip("mcp.server.fastmcp")
    tools = {t.name: t for t in asyncio.run(mcp_server.build_server().list_tools())}
    tool = tools["txn_set_note"]
    assert tool.annotations.readOnlyHint is False and tool.annotations.destructiveHint is True
    assert set(tool.inputSchema["properties"]) == {"txn_id", "note"}
    assert "has_note" in tools["txn_list"].inputSchema["properties"]
    assert "has_note" in tools["txn_count"].inputSchema["properties"]


# --- docs -----------------------------------------------------------------------------------

def test_agents_md_lists_the_tool_and_owner_approval():
    text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "txn_set_note" in text
    assert "sets a note only for text the owner approved" in text

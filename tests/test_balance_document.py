"""FilingCabinet documents behind hand-entered and backfilled balances (011_balance_document):
the migration and its guards, attach / detach / lookup in the balances module, the backfill
sidecar columns, the net-worth report, `pf balance` and the two MCP tools.

Every account, amount and sha256 here is fabricated.
"""

import json
import shutil
import sqlite3

import pytest

from personalfinance import accounts, balances, cli, db, ledger, mcp_server, reports

NOW = "2026-01-01T00:00:00+00:00"
SHA_A, SHA_B, SHA_C = "a" * 64, "b" * 64, "c" * 64
MIGRATION = "011_balance_document.sql"


@pytest.fixture()
def books(conn):
    accounts.add_account(conn, name="House", type="other")
    accounts.add_account(conn, name="Loan", type="loan")
    return conn


def manual(conn, account="House", as_of="2026-01-31", amount="250000.00", **kwargs):
    return balances.add_snapshot(conn, account=account, as_of=as_of, amount=amount, **kwargs)


def refs(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT entity_type, entity_id, system, ref_kind, ref_value FROM external_ref "
        "WHERE entity_type = 'balance_snapshot' ORDER BY external_ref_id")]


def notes(conn):
    return [r[0] for r in conn.execute(
        "SELECT note FROM balance_document_note ORDER BY balance_document_note_id")]


def count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def raw_statement(conn, account_id=1, as_of="2026-01-31", balance=100):
    bid = conn.execute("INSERT INTO import_batch (source_sha256, format, imported_at) "
                       "VALUES (?, 'ofx', ?)", ("e" * 64, NOW)).lastrowid
    sid = conn.execute("INSERT INTO balance_snapshot (account_id, as_of, balance_minor, "
                       "source, import_batch_id, created_at) VALUES (?, ?, ?, 'statement', "
                       "?, ?)", (account_id, as_of, balance, bid, NOW)).lastrowid
    conn.commit()
    return bid, sid


def raw_ref(conn, entity_type, entity_id, sha=SHA_A):
    return conn.execute(
        "INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, ref_value, "
        "created_at) VALUES (?, ?, 'filingcabinet', 'sha256', ?, ?)",
        (entity_type, entity_id, sha, NOW)).lastrowid


# --- migration ------------------------------------------------------------------------------

def test_migration_011_on_a_populated_010_database(tmp_path, db_path):
    migs = tmp_path / "migs010"
    migs.mkdir()
    for path in sorted(db.DEFAULT_MIGRATIONS_DIR.glob("0*.sql")):
        if path.name != MIGRATION:
            shutil.copy(path, migs)
    conn = db.connect(db_path)
    try:
        assert len(db.migrate(conn, migs)) == 10
        conn.execute("INSERT INTO account (owner_id, name, type, created_at) "
                     "VALUES (1, 'House', 'other', ?)", (NOW,))
        conn.execute("INSERT INTO balance_snapshot (account_id, as_of, balance_minor, source, "
                     "created_at) VALUES (1, '2026-01-31', 100, 'manual', ?)", (NOW,))
        bid = conn.execute("INSERT INTO import_batch (source_sha256, format, imported_at) "
                           "VALUES (?, 'ofx', ?)", ("e" * 64, NOW)).lastrowid
        raw_ref(conn, "import_batch", bid, "e" * 64)
        conn.commit()
        counts_before = {t: count(conn, t) for t in db.CORE_TABLES}
        rows = {t: conn.execute(f"SELECT * FROM {t}").fetchall()
                for t in ("balance_snapshot", "external_ref", "account")}
        objects = {(r["type"], r["name"]): r["sql"] for r in conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}

        shutil.copy(db.DEFAULT_MIGRATIONS_DIR / MIGRATION, migs)
        assert db.migrate(conn, migs) == [MIGRATION]

        for table, before in rows.items():
            assert [tuple(r) for r in conn.execute(f"SELECT * FROM {table}")] == \
                [tuple(r) for r in before]
        after = {(r["type"], r["name"]): r["sql"] for r in conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
        assert {k: after[k] for k in objects} == objects
        assert set(after) - set(objects) == {
            ("table", "balance_document_note"),
            ("trigger", "external_ref_balance_snapshot_source"),
            ("trigger", "balance_document_note_target"),
            ("trigger", "balance_document_note_immutable"),
            ("trigger", "balance_snapshot_documents_removed"),
        }
        assert "STRICT" in after[("table", "balance_document_note")]
        assert "balance_document_note" not in db.CORE_TABLES
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        status_after = db.status(conn)
        assert status_after["counts"] == counts_before
        assert status_after["schema_version"] == MIGRATION
    finally:
        conn.close()


# --- raw-SQL guards -------------------------------------------------------------------------

def test_reference_needs_a_manual_or_backfill_snapshot(books):
    _, sid = raw_statement(books)
    for target in (sid, 999):
        with pytest.raises(sqlite3.IntegrityError, match="manual or backfill"):
            raw_ref(books, "balance_snapshot", target)
    books.rollback()
    backfill_sid = books.execute(
        "INSERT INTO balance_snapshot (account_id, as_of, balance_minor, source, created_at) "
        "VALUES (2, '2026-01-31', -5, 'backfill', ?)", (NOW,)).lastrowid
    sid = manual(books)["balance_snapshot_id"]
    raw_ref(books, "balance_snapshot", sid)
    raw_ref(books, "balance_snapshot", backfill_sid)
    books.commit()
    assert len(refs(books)) == 2


def test_note_guards(books):
    manual(books)
    bid, _ = raw_statement(books, account_id=2)
    batch_ref = raw_ref(books, "import_batch", bid, "e" * 64)
    with pytest.raises(sqlite3.IntegrityError, match="needs a balance document reference"):
        books.execute("INSERT INTO balance_document_note (external_ref_id, note, created_at) "
                      "VALUES (?, 'x', ?)", (batch_ref, NOW))
    with pytest.raises(sqlite3.IntegrityError, match="needs a balance document reference"):
        books.execute("INSERT INTO balance_document_note (external_ref_id, note, created_at) "
                      "VALUES (999, 'x', ?)", (NOW,))
    books.rollback()
    balances.attach_document(books, account="House", as_of="2026-01-31", sha256=SHA_A,
                             note="Tax notice")
    with pytest.raises(sqlite3.IntegrityError, match="never changes"):
        books.execute("UPDATE balance_document_note SET note = 'other'")
    with pytest.raises(sqlite3.IntegrityError):
        books.execute("INSERT INTO balance_document_note (external_ref_id, note, created_at) "
                      "SELECT external_ref_id, '   ', ? FROM external_ref "
                      "WHERE entity_type = 'balance_snapshot'", (NOW,))
    books.rollback()
    assert notes(books) == ["Tax notice"]


def test_deleting_a_snapshot_by_sql_removes_its_documents(books):
    manual(books, sha256=SHA_A, note="Appraisal")
    manual(books, as_of="2026-02-28", sha256=SHA_A)
    balances.attach_document(books, account="House", as_of="2026-01-31", sha256=SHA_B)
    first = balances.list_snapshots(books)[0]["balance_snapshot_id"]
    with books:
        books.execute("DELETE FROM balance_snapshot WHERE balance_snapshot_id = ?", (first,))
    assert [r[1:] for r in refs(books)] == [
        (balances.list_snapshots(books)[0]["balance_snapshot_id"], "filingcabinet", "sha256",
         SHA_A)]
    assert notes(books) == []
    assert books.execute("PRAGMA foreign_key_check").fetchall() == []


# --- add_snapshot ---------------------------------------------------------------------------

def test_add_with_a_document(books):
    result = manual(books, sha256=SHA_A.upper(), note="  County tax notice  ")
    assert result["status"] == "recorded"
    assert result["document_status"] == "recorded"
    assert result["documents"] == [{"sha256": SHA_A, "note": "County tax notice"}]
    assert refs(books) == [("balance_snapshot", result["balance_snapshot_id"], "filingcabinet",
                            "sha256", SHA_A)]
    plain = manual(books, as_of="2026-02-28")
    assert plain["document_status"] is None and plain["documents"] == []


def test_add_refuses_bad_documents_with_nothing_written(books):
    with pytest.raises(ValueError, match="malformed sha256"):
        manual(books, sha256="not-a-hash")
    with pytest.raises(ValueError, match="note"):
        manual(books, note="no hash")
    with pytest.raises(ValueError, match="note"):
        manual(books, sha256=SHA_A, note="bad\x1b[31m")
    with pytest.raises(ValueError, match="note"):
        manual(books, sha256=SHA_A, note="x" * (balances.NOTE_MAX_CHARS + 1))
    assert count(books, "balance_snapshot") == 0 and refs(books) == []


def test_add_conflict_attaches_nothing(books):
    manual(books)
    with pytest.raises(ValueError, match="not overwritten"):
        manual(books, amount="1.00", sha256=SHA_A)
    assert refs(books) == []


def test_add_unchanged_attaches_to_the_stored_balance(books):
    manual(books)
    result = manual(books, sha256=SHA_A)
    assert result["status"] == "unchanged" and result["document_status"] == "recorded"
    assert result["documents"] == [{"sha256": SHA_A, "note": None}]


# --- attach / detach ------------------------------------------------------------------------

def attach(conn, sha=SHA_A, **kwargs):
    kwargs.setdefault("account", "House")
    kwargs.setdefault("as_of", "2026-01-31")
    return balances.attach_document(conn, sha256=sha, **kwargs)


def test_attach_statuses_and_several_documents(books):
    manual(books)
    first = attach(books)
    assert first["status"] == "recorded" and first["sha256"] == SHA_A
    assert first["balance_minor"] == 25000000 and first["source"] == "manual"
    assert attach(books)["status"] == "unchanged"
    assert attach(books, note="Lender statement")["status"] == "note_added"
    assert attach(books, note="Lender statement")["status"] == "unchanged"
    assert attach(books)["status"] == "unchanged"
    with pytest.raises(ValueError, match="different note"):
        attach(books, note="Something else")
    result = attach(books, sha=SHA_B.upper(), note="Appraisal")
    assert result["documents"] == [{"sha256": SHA_A, "note": "Lender statement"},
                                   {"sha256": SHA_B, "note": "Appraisal"}]
    assert balances.list_snapshots(books)[0]["balance_minor"] == 25000000
    assert notes(books) == ["Lender statement", "Appraisal"]


def test_attach_to_a_backfill_balance(books, tmp_path):
    f = tmp_path / "bal.csv"
    f.write_text("account,date,balance\nLoan,2025-12-31,-1000.00\n", encoding="utf-8")
    balances.backfill(books, f, apply=True)
    result = attach(books, account="Loan", as_of="2025-12-31", source="backfill")
    assert result["status"] == "recorded" and result["source"] == "backfill"


def test_attach_refusals_write_nothing(books):
    raw_statement(books)
    with pytest.raises(ValueError, match="pf batch record-filed"):
        attach(books, source="statement")
    with pytest.raises(ValueError, match="unknown balance source"):
        attach(books, source="guess")
    with pytest.raises(ValueError, match="no manual balance"):
        attach(books)
    with pytest.raises(ValueError, match="malformed sha256"):
        attach(books, sha="xyz")
    assert refs(books) == [] and notes(books) == []


def test_detach_removes_exactly_one_reference(books):
    manual(books, sha256=SHA_A, note="Wrong note")
    attach(books, sha=SHA_B, note="Keep")
    manual(books, account="Loan", amount="-10.00", sha256=SHA_A, note="Other balance")
    result = balances.detach_document(books, account="House", as_of="2026-01-31",
                                      sha256=SHA_A.upper())
    assert result["sha256"] == SHA_A and result["note"] == "Wrong note"
    assert result["documents"] == [{"sha256": SHA_B, "note": "Keep"}]
    assert result["balance_minor"] == 25000000
    rows = {r["account"]: r for r in balances.list_snapshots(books)}
    assert rows["House"]["documents"] == [{"sha256": SHA_B, "note": "Keep"}]
    assert rows["Loan"]["documents"] == [{"sha256": SHA_A, "note": "Other balance"}]
    assert sorted(notes(books)) == ["Keep", "Other balance"]
    assert len(refs(books)) == 2
    assert books.execute("PRAGMA foreign_key_check").fetchall() == []
    # A detached reference can come back with a different note.
    again = attach(books, note="Right note")
    assert again["status"] == "recorded"
    assert {"sha256": SHA_A, "note": "Right note"} in again["documents"]


def test_detach_refusals_write_nothing(books):
    raw_statement(books)
    manual(books, account="Loan", amount="-10.00", sha256=SHA_A)
    before = (refs(books), notes(books))
    with pytest.raises(ValueError, match="statement"):
        balances.detach_document(books, account="House", as_of="2026-01-31", sha256=SHA_A,
                                 source="statement")
    with pytest.raises(ValueError, match="unknown balance source"):
        balances.detach_document(books, account="Loan", as_of="2026-01-31", sha256=SHA_A,
                                 source="guess")
    with pytest.raises(ValueError, match="no manual balance"):
        balances.detach_document(books, account="House", as_of="2026-01-31", sha256=SHA_A)
    with pytest.raises(ValueError, match="not attached"):
        balances.detach_document(books, account="Loan", as_of="2026-01-31", sha256=SHA_B)
    with pytest.raises(ValueError, match="malformed sha256"):
        balances.detach_document(books, account="Loan", as_of="2026-01-31", sha256="x")
    assert (refs(books), notes(books)) == before


# --- lookup, list, remove -------------------------------------------------------------------

def test_lookup_finds_every_snapshot_with_the_document(books):
    manual(books, sha256=SHA_A, note="Tax notice")
    manual(books, account="Loan", amount="-10.00", sha256=SHA_A)
    manual(books, as_of="2026-02-28", sha256=SHA_B)
    rows = balances.lookup_documents(books, sha256=SHA_A.upper())
    assert [(r["account"], r["as_of"], r["source"], r["balance_minor"]) for r in rows] == [
        ("House", "2026-01-31", "manual", 25000000), ("Loan", "2026-01-31", "manual", -1000)]
    assert rows[0]["documents"] == [{"sha256": SHA_A, "note": "Tax notice"}]
    with pytest.raises(ValueError, match=f"no balance is linked to FilingCabinet document "
                                         f"{SHA_C}"):
        balances.lookup_documents(books, sha256=SHA_C)
    with pytest.raises(ValueError, match="malformed sha256"):
        balances.lookup_documents(books, sha256="x")


def test_lookup_hints_at_an_import_batch(books):
    bid, _ = raw_statement(books)
    raw_ref(books, "import_batch", bid, SHA_C)
    books.commit()
    with pytest.raises(ValueError, match=f"import batch #{bid} has this FilingCabinet "
                                         "reference - see `pf batch lookup`"):
        balances.lookup_documents(books, sha256=SHA_C)


def test_list_shows_documents(books):
    raw_statement(books, account_id=2)
    manual(books, sha256=SHA_A, note="Appraisal")
    manual(books, as_of="2026-02-28")
    rows = balances.list_snapshots(books)
    assert [r["documents"] for r in rows] == [
        [{"sha256": SHA_A, "note": "Appraisal"}], [], []]


def test_remove_returns_and_deletes_documents(books):
    manual(books, sha256=SHA_A, note="Appraisal")
    attach(books, sha=SHA_B)
    removed = balances.remove_snapshot(books, account="House", as_of="2026-01-31")
    assert removed["documents"] == [{"sha256": SHA_A, "note": "Appraisal"},
                                    {"sha256": SHA_B, "note": None}]
    assert refs(books) == [] and notes(books) == []
    assert count(books, "external_ref") == 0
    # A reused snapshot id inherits nothing.
    assert manual(books)["documents"] == []


# --- backfill -------------------------------------------------------------------------------

def write(tmp_path, text, name="bal.csv"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_backfill_three_column_header_unchanged(books, tmp_path):
    f = write(tmp_path, "account,date,balance\nLoan,2025-12-31,-1000.00\n")
    result = balances.backfill(books, f, apply=True)
    assert result["documents_recorded"] == 0
    assert result["recorded"][0]["sha256"] is None and result["recorded"][0]["note"] is None
    assert refs(books) == []


def test_backfill_loads_sidecar_columns(books, tmp_path):
    f = write(tmp_path, "Account,Date,Balance,SHA256,Note\n"
                        f"Loan,2025-11-30,-1100.00,{SHA_A.upper()},Lender statement\n"
                        "Loan,2025-12-31,-1000.00,,\n"
                        f"House,2025-12-31,240000.00,{SHA_B},\n"
                        f"House,2025-12-31,240000.00,{SHA_C},Tax notice\n")
    dry = balances.backfill(books, f)
    assert dry["documents_recorded"] == 3 and not dry["applied"]
    assert count(books, "balance_snapshot") == 0 and refs(books) == []
    first = dry["recorded"][0]
    assert (first["sha256"], first["note"]) == (SHA_A, "Lender statement")
    result = balances.backfill(books, f, apply=True)
    assert result["documents_recorded"] == 3 and result["duplicate_rows"] == 1
    docs = {(r["account"], r["as_of"]): r["documents"]
            for r in balances.list_snapshots(books)}
    assert docs == {("House", "2025-12-31"): [{"sha256": SHA_B, "note": None},
                                              {"sha256": SHA_C, "note": "Tax notice"}],
                    ("Loan", "2025-11-30"): [{"sha256": SHA_A, "note": "Lender statement"}],
                    ("Loan", "2025-12-31"): []}
    # Loading the same file again changes nothing.
    again = balances.backfill(books, f, apply=True)
    assert again["documents_recorded"] == 0 and len(again["unchanged"]) == 3


def test_backfill_four_column_header(books, tmp_path):
    f = write(tmp_path, f"account,date,balance,sha256\nLoan,2025-12-31,-1000.00,{SHA_A}\n")
    result = balances.backfill(books, f, apply=True)
    assert result["documents_recorded"] == 1
    assert balances.lookup_documents(books, sha256=SHA_A)[0]["account"] == "Loan"


def test_backfill_sidecar_for_existing_balances(books, tmp_path):
    balances.backfill(books, write(tmp_path, "account,date,balance\nLoan,2025-12-31,-1000.00\n"),
                      apply=True)
    f = write(tmp_path, f"account,date,balance,sha256,note\nLoan,2025-12-31,-1000.00,{SHA_A},"
                        "Lender statement\n", name="side.csv")
    result = balances.backfill(books, f, apply=True)
    assert len(result["unchanged"]) == 1 and result["documents_recorded"] == 1
    assert notes(books) == ["Lender statement"]


def test_backfill_conflict_attaches_nothing(books, tmp_path):
    balances.backfill(books, write(tmp_path, "account,date,balance\nLoan,2025-12-31,-1000.00\n"),
                      apply=True)
    f = write(tmp_path, f"account,date,balance,sha256\nLoan,2025-12-31,-1.00,{SHA_A}\n",
              name="side.csv")
    result = balances.backfill(books, f, apply=True)
    assert len(result["conflicts"]) == 1 and result["documents_recorded"] == 0
    assert refs(books) == []


@pytest.mark.parametrize("body, message", [
    (f"Loan,2025-12-31,-1000.00,{SHA_A},ok\nLoan,2025-11-30,-1.00,nothex,\n",
     "line 3: malformed sha256"),
    ("Loan,2025-12-31,-1000.00,,orphan note\n", "line 2: .*note"),
    (f"Loan,2025-12-31,-1000.00,{SHA_A},one\nLoan,2025-12-31,-1000.00,{SHA_A},two\n",
     "line 3: .*different note than line 2"),
    (f"Loan,2025-12-31,-1000.00,{SHA_A}\n", "line 2: expected 5 fields, got 4"),
])
def test_backfill_bad_document_rows_write_nothing(books, tmp_path, body, message):
    f = write(tmp_path, "account,date,balance,sha256,note\n" + body)
    with pytest.raises(ValueError, match=message):
        balances.backfill(books, f, apply=True)
    assert count(books, "balance_snapshot") == 0 and refs(books) == []


def test_backfill_note_conflict_with_stored_note_writes_nothing(books, tmp_path):
    f = write(tmp_path, f"account,date,balance,sha256,note\nLoan,2025-12-31,-1000.00,{SHA_A},"
                        "first\n")
    balances.backfill(books, f, apply=True)
    g = write(tmp_path, "account,date,balance,sha256,note\n"
                        "Loan,2025-11-30,-900.00,,\n"
                        f"Loan,2025-12-31,-1000.00,{SHA_A},second\n", name="g.csv")
    with pytest.raises(ValueError, match="line 3: .*different note"):
        balances.backfill(books, g, apply=True)
    assert count(books, "balance_snapshot") == 1 and notes(books) == ["first"]


@pytest.mark.parametrize("header", ["account,date,balance,note",
                                    "account,date,balance,note,sha256",
                                    "account,date,balance,sha256,note,extra"])
def test_backfill_refuses_other_headers(books, tmp_path, header):
    f = write(tmp_path, header + "\n")
    with pytest.raises(ValueError, match="header must be"):
        balances.backfill(books, f)


# --- net worth ------------------------------------------------------------------------------

def test_net_worth_rows_carry_documents(books):
    accounts.add_account(books, name="Checking", type="checking")
    raw_statement(books, account_id=3)
    manual(books, sha256=SHA_A, note="Appraisal")
    result = reports.net_worth(books, as_of="2026-02-01")
    docs = {r["account"]: r["documents"] for r in result["accounts"]}
    assert docs == {"House": [{"sha256": SHA_A, "note": "Appraisal"}], "Loan": [],
                    "Checking": []}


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
    assert call("account", "add", "--name", "House", "--type", "other")[0] == 0
    call.db_path = db_path
    return call


def open_db(pf):
    conn = db.connect(pf.db_path)
    return conn


def test_cli_add_with_filed_and_note(pf):
    rc, out, _ = pf("balance", "add", "--account", "House", "--date", "2026-01-31",
                    "--amount", "250000", "--filed", SHA_A.upper(), "--note", "Appraisal")
    assert rc == 0 and out.rstrip().endswith(f"filed {SHA_A}")
    rc, out, _ = pf("balance", "add", "--account", "House", "--date", "2026-02-28",
                    "--amount", "250000", "--filed", "nope", "--json")
    assert rc == 1
    rc, out, _ = pf("balance", "list")
    lines = out.splitlines()
    assert lines[0].startswith("2026-01-31  House") and "undocumented" not in lines[0]
    assert lines[1] == f"    filed {SHA_A}  Appraisal"
    assert len(lines) == 2


def test_cli_record_filed_detach_lookup(pf):
    pf("balance", "add", "--account", "House", "--date", "2026-01-31", "--amount", "100")
    rc, out, _ = pf("balance", "list")
    assert out.splitlines()[0].endswith("manual  undocumented")
    rc, out, _ = pf("balance", "record-filed", "--account", "House", "--date", "2026-01-31",
                    "--sha256", SHA_A)
    assert rc == 0 and out.startswith("recorded") and SHA_A in out
    rc, out, _ = pf("balance", "record-filed", "--account", "House", "--date", "2026-01-31",
                    "--sha256", SHA_A, "--note", "Tax notice")
    assert rc == 0 and out.startswith("note added:")
    rc, out, _ = pf("balance", "record-filed", "--account", "House", "--date", "2026-01-31",
                    "--sha256", SHA_A, "--json")
    assert rc == 0 and json.loads(out)["status"] == "unchanged"
    rc, out, _ = pf("balance", "lookup", "--sha256", SHA_A, "--json")
    conn = open_db(pf)
    try:
        assert json.loads(out) == balances.lookup_documents(conn, sha256=SHA_A)
    finally:
        conn.close()
    rc, out, _ = pf("balance", "lookup", "--sha256", SHA_A)
    assert rc == 0 and out.splitlines()[1] == f"    filed {SHA_A}  Tax notice"
    rc, out, err = pf("balance", "lookup", "--sha256", SHA_B)
    assert rc == 1 and "no balance is linked" in err
    rc, out, _ = pf("balance", "detach", "--account", "House", "--date", "2026-01-31",
                    "--sha256", SHA_A, "--json")
    assert rc == 0 and json.loads(out)["documents"] == [] and json.loads(out)["sha256"] == SHA_A
    rc, out, err = pf("balance", "detach", "--account", "House", "--date", "2026-01-31",
                      "--sha256", SHA_A)
    assert rc == 1 and "not attached" in err


def test_cli_hostile_note_is_refused_without_echo(pf):
    pf("balance", "add", "--account", "House", "--date", "2026-01-31", "--amount", "100")
    rc, out, err = pf("balance", "record-filed", "--account", "House", "--date", "2026-01-31",
                      "--sha256", SHA_A, "--note", "evil\x1b[2Jtext")
    assert rc == 1 and "\x1b" not in out + err


def test_cli_backfill_reports_documents(pf, tmp_path):
    f = write(tmp_path, f"account,date,balance,sha256,note\nHouse,2025-12-31,1.00,{SHA_A},n\n")
    rc, out, _ = pf("balance", "backfill", f)
    assert rc == 0 and "would record documents 1" in out.splitlines()
    rc, out, _ = pf("balance", "backfill", f, "--apply")
    assert rc == 0 and "documents 1" in out.splitlines()


def test_cli_net_worth_shows_documents(pf):
    pf("account", "add", "--name", "Loan", "--type", "loan")
    pf("balance", "add", "--account", "House", "--date", "2026-01-31", "--amount", "100",
       "--filed", SHA_A, "--note", "Appraisal")
    pf("balance", "add", "--account", "Loan", "--date", "2026-01-31", "--amount", "-5")
    rc, out, _ = pf("report", "net-worth", "--as-of", "2026-06-30")
    lines = out.splitlines()
    house = next(i for i, line in enumerate(lines) if "  House  " in line)
    assert "undocumented" not in lines[house] and lines[house].endswith("  stale")
    assert lines[house + 1] == f"      filed {SHA_A}  Appraisal"
    loan = next(line for line in lines if "  Loan  " in line)
    assert loan.endswith("  undocumented  stale")


# --- MCP ------------------------------------------------------------------------------------

def test_mcp_tools_round_trip(books, db_path, monkeypatch):
    manual(books)
    monkeypatch.setenv("PF_DB", str(db_path))
    result = mcp_server.balance_record_filed("House", "2026-01-31", SHA_A, note="Appraisal")
    assert result["status"] == "recorded"
    assert mcp_server.balance_record_filed("House", "2026-01-31", SHA_A)["status"] == \
        "unchanged"
    assert mcp_server.balance_lookup(books, SHA_A) == balances.lookup_documents(
        books, sha256=SHA_A)
    with pytest.raises(mcp_server.ToolError, match="malformed sha256"):
        mcp_server.balance_record_filed("House", "2026-01-31", "nope")
    with pytest.raises(mcp_server.ToolError, match="no balance is linked"):
        mcp_server.balance_lookup(books, SHA_B)
    assert len(refs(books)) == 1


def test_mcp_tool_registration():
    assert "balance_lookup" in mcp_server.READ_ONLY_TOOLS
    assert "balance_record_filed" in mcp_server.WRITE_TOOLS
    for verb in ("balance_detach", "detach_document", "balance_add", "balance_remove",
                 "balance_backfill"):
        assert verb not in mcp_server.TOOL_NAMES and not hasattr(mcp_server, verb)


def test_mcp_tool_schemas_and_annotations():
    pytest.importorskip("mcp.server.fastmcp")
    import asyncio

    tools = {t.name: t for t in asyncio.run(mcp_server.build_server().list_tools())}
    lookup, record = tools["balance_lookup"], tools["balance_record_filed"]
    assert set(lookup.inputSchema["properties"]) == {"sha256"}
    assert set(record.inputSchema["properties"]) == {"account", "as_of", "source", "sha256",
                                                     "note"}
    assert lookup.annotations.readOnlyHint is True
    assert record.annotations.readOnlyHint is False
    assert record.annotations.destructiveHint is False
    assert record.annotations.idempotentHint is True
    assert not any("detach" in name for name in tools)


def test_ledger_constants_are_reused():
    assert ledger.FILINGCABINET_SYSTEM == "filingcabinet"
    assert ledger.FILINGCABINET_REF_KIND == "sha256"

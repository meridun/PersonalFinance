"""Agent-extracted statements end to end: importer.import_extraction, `pf import-extraction`
and the MCP tool `import_extraction`, on real SQLite databases.

The statement documents and rows are fabricated (tests/fixtures/extraction/); the documents
are only hashed, never parsed.
"""

import hashlib
import json
import shutil
from pathlib import Path

import pytest

from personalfinance import accounts, backup, cli, db, extraction, importer, mcp_server

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "extraction"
STMT = FIXTURES / "loan_stmt.pdf"
OVERLAP = FIXTURES / "loan_stmt_overlap.pdf"
FAKE_ACCOUNT_NUMBER = "00009876543210"  # in the fabricated PDFs' bytes
TABLES = ("import_batch", "txn", "external_ref")


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


SUB = load("loan_submission.json")
SUB_OVERLAP = load("loan_submission_overlap.json")


def state(conn):
    return {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall() for t in TABLES}


def dump(conn):
    """Every stored text value, for the no-account-number check."""
    out = []
    for table in ("import_batch", "txn", "external_ref", "account"):
        for row in conn.execute(f"SELECT * FROM {table}"):
            out.extend(str(v) for v in tuple(row))
    return " ".join(out)


@pytest.fixture()
def loan(conn):
    accounts.add_account(conn, name="Loan", type="loan")
    accounts.add_account(conn, name="Euro", type="loan", currency="EUR")
    return conn


def imp(conn, document=STMT, submission=None, **kwargs):
    return importer.import_extraction(conn, document, account=kwargs.pop("account", "Loan"),
                                      submission=SUB if submission is None else submission,
                                      **kwargs)


# --- engine ---------------------------------------------------------------------------------

def test_dry_run_writes_nothing_and_reports_counts(loan):
    before = state(loan)
    result = imp(loan, dry_run=True)
    assert result["status"] == "dry_run"
    assert result["counts"] == {"new": 2, "duplicate": 0, "conflict": 0}
    assert result["reconciliation"]["status"] == "reconciled"
    assert state(loan) == before


def test_real_run_records_one_extraction_batch(loan):
    result = imp(loan)
    assert result["status"] == "imported"
    assert result["format"] == "extraction"
    assert result["binding"] == "unbound"
    assert result["currency"] == "USD"
    assert result["date_range"] == {"start": "2026-01-01", "end": "2026-01-31"}
    assert result["ledger_balance"] == {"amount_minor": -90000, "as_of": "2026-01-31"}
    assert (result["first_posted_on"], result["last_posted_on"]) == ("2026-01-15", "2026-01-31")
    assert result["reconciliation"] == {"status": "reconciled", "row_sum_minor": 10000,
                                        "opening_minor": -100000, "closing_minor": -90000,
                                        "total_minor": None, "stored_sum_minor": 10000,
                                        "not_stored": 0}
    assert result["warnings"] == []
    batch = loan.execute("SELECT * FROM import_batch").fetchone()
    assert batch["format"] == "extraction"
    assert batch["source_sha256"] == hashlib.sha256(STMT.read_bytes()).hexdigest()
    rows = loan.execute("SELECT posted_on, amount_minor, payee, description, dedup_key "
                        "FROM txn ORDER BY txn_id").fetchall()
    assert [tuple(r)[:4] for r in rows] == [
        ("2026-01-15", 15000, "Example Lending Co.", "Payment - thank you"),
        ("2026-01-31", -5000, None, "Interest charge")]
    assert all(r["dedup_key"].startswith("ext:") for r in rows)
    assert loan.execute("SELECT COUNT(*) FROM external_ref").fetchone()[0] == 0


def test_resubmitting_the_same_document_is_already_imported(loan):
    imp(loan)
    before = state(loan)
    again = imp(loan, submission=SUB_OVERLAP)
    assert again["status"] == "already_imported"
    assert again["batch_accounts"] == ["Loan"]
    assert state(loan) == before


def test_overlapping_statements_import_without_duplicates(loan):
    imp(loan)
    result = imp(loan, document=OVERLAP, submission=SUB_OVERLAP)
    assert result["counts"] == {"new": 1, "duplicate": 2, "conflict": 0}
    assert loan.execute("SELECT COUNT(*) FROM txn").fetchone()[0] == 3
    # #93: the overlap's repeated rows are listed and warned about (true and accepted).
    assert [d["ordinal"] for d in result["duplicates"]] == [1, 2]
    assert len(not_stored_warnings(result)) == 1


def test_mismatched_totals_write_nothing(loan):
    bad = dict(SUB, closing_balance="-899.00")
    before = state(loan)
    with pytest.raises(extraction.ExtractionError, match="does not reconcile"):
        imp(loan, submission=bad)
    with pytest.raises(extraction.ExtractionError):
        imp(loan, submission=bad, dry_run=True)
    assert state(loan) == before


def test_invalid_row_refuses_whole_submission(loan):
    bad = dict(SUB, rows=[SUB["rows"][0], {"posted_on": "2026-01-20", "amount": "oops",
                                            "description": "Late fee"}])
    before = state(loan)
    with pytest.raises(extraction.ExtractionError, match="row 2, amount") as info:
        imp(loan, submission=bad)
    assert "oops" not in str(info.value) and "Late fee" not in str(info.value)
    assert state(loan) == before


def test_currency_is_the_accounts(loan):
    with pytest.raises(extraction.ExtractionError, match="currency"):
        imp(loan, account="Euro")


def test_no_totals_imports_with_a_warning(loan):
    bare = {"rows": SUB["rows"]}
    result = imp(loan, submission=bare)
    assert result["status"] == "imported"
    assert result["reconciliation"]["status"] == "not_reconciled"
    assert extraction.NOT_RECONCILED_WARNING in result["warnings"]
    assert result["date_range"] is None and result["ledger_balance"] is None


def test_two_identical_rows_both_import(loan):
    row = {"posted_on": "2026-01-10", "amount": "-5.00", "description": "Service fee"}
    result = imp(loan, submission={"rows": [row, dict(row)], "period_total": "-10.00"})
    assert result["counts"]["new"] == 2


def test_dedup_limits_are_pinned(loan):
    """Accepted limits, as for the CSV hash key: a changed description, or a shifted
    occurrence count across overlapping statements, gives a new row (a duplicate)."""
    imp(loan)
    renamed = {"rows": [dict(SUB["rows"][0], description="PAYMENT RECEIVED")]}
    result = imp(loan, document=OVERLAP, submission=renamed)
    assert result["counts"] == {"new": 1, "duplicate": 0, "conflict": 0}

    other = tmp_doc(loan, b"%PDF-1.4\n% fabricated third statement\n")
    same_twice = {"rows": [SUB["rows"][1], SUB["rows"][1]]}
    result = imp(loan, document=other, submission=same_twice)
    assert result["counts"] == {"new": 1, "duplicate": 1, "conflict": 0}


def tmp_doc(conn, data):
    path = Path(conn.execute("PRAGMA database_list").fetchone()["file"]).parent / "x.pdf"
    path.write_bytes(data)
    return path


def test_no_account_number_is_stored(loan):
    imp(loan)
    imp(loan, document=OVERLAP, submission=SUB_OVERLAP)
    assert FAKE_ACCOUNT_NUMBER not in dump(loan)
    with pytest.raises(extraction.ExtractionError) as info:
        imp(loan, document=tmp_doc(loan, b"other"), submission={"rows": [
            {"posted_on": "2026-01-02", "amount": "1.00",
             "description": f"From {FAKE_ACCOUNT_NUMBER}"}]})
    assert FAKE_ACCOUNT_NUMBER not in str(info.value)


SAVINGS_SUB = {"currency": "USD", "period_start": "2026-01-01", "period_end": "2026-01-31",
               "opening_balance": "500.00", "closing_balance": "510.00",
               "rows": [{"posted_on": "2026-01-31", "amount": "10.00",
                         "description": "Interest paid"}]}


def test_one_document_imports_for_two_accounts(loan):
    """#58: a document holding two accounts' statements imports once per account, each after
    a dry run that writes nothing; the batches share the document's sha256."""
    accounts.add_account(loan, name="Savings", type="savings")
    sha = hashlib.sha256(STMT.read_bytes()).hexdigest()
    for account, sub in (("Loan", SUB), ("Savings", SAVINGS_SUB)):
        before = state(loan)
        dry = imp(loan, account=account, submission=sub, dry_run=True)
        assert dry["status"] == "dry_run"
        assert state(loan) == before
        result = imp(loan, account=account, submission=sub)
        assert result["status"] == "imported", result
        assert result["source_sha256"] == sha
    batches = loan.execute(
        "SELECT b.source_sha256, b.format, a.name FROM import_batch b "
        "JOIN account a ON a.account_id = b.account_id ORDER BY b.import_batch_id").fetchall()
    assert [tuple(r) for r in batches] == [(sha, "extraction", "Loan"),
                                           (sha, "extraction", "Savings")]
    assert [tuple(r) for r in loan.execute(
        "SELECT a.name, COUNT(*) FROM txn t JOIN account a ON a.account_id = t.account_id "
        "GROUP BY a.name ORDER BY a.name")] == [("Loan", 2), ("Savings", 1)]


def test_resubmitting_per_account_is_already_imported(loan):
    accounts.add_account(loan, name="Savings", type="savings")
    first = imp(loan)
    second = imp(loan, account="Savings", submission=SAVINGS_SUB)
    before = state(loan)
    for account, sub, batch in (("Loan", SUB, first), ("Savings", SAVINGS_SUB, second)):
        for dry_run in (True, False):
            again = imp(loan, account=account, submission=sub, dry_run=dry_run)
            assert again["status"] == "already_imported"
            assert again["import_batch_id"] == batch["import_batch_id"]
            assert again["batch_accounts"] == [account]
            assert again["account_matches"] is True
    assert state(loan) == before


def test_legacy_extraction_batch_without_account_still_blocks(loan):
    """A batch from before 012 whose account is unknown matches every account (today's
    rule), so it is never imported twice by mistake."""
    accounts.add_account(loan, name="Savings", type="savings")
    sha = hashlib.sha256(STMT.read_bytes()).hexdigest()
    # Raw legacy row: the 012 trigger refuses a new extraction batch with no account, so the
    # legacy shape is made by clearing the account after the insert.
    bid = loan.execute("INSERT INTO import_batch (source_sha256, format, imported_at, "
                       "account_id) VALUES (?, 'extraction', 'now', 1)", (sha,)).lastrowid
    loan.execute("UPDATE import_batch SET account_id = NULL WHERE import_batch_id = ?", (bid,))
    loan.commit()
    before = state(loan)
    again = imp(loan, account="Savings", submission=SAVINGS_SUB)
    assert again["status"] == "already_imported"
    assert again["import_batch_id"] == bid
    assert state(loan) == before


def test_unbound_notice_is_extraction_specific():
    assert importer.unbound_notice("extraction") == importer.EXTRACTION_UNBOUND_NOTICE
    assert importer.unbound_notice("csv") == importer.UNBOUND_NOTICE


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
    assert call("account", "add", "--name", "Loan", "--type", "loan")[0] == 0
    call.db_path = db_path
    return call


def write(tmp_path, data, name="sub.json"):
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_cli_dry_run_then_import(pf, tmp_path):
    sub = write(tmp_path, SUB)
    rc, out, err = pf("import-extraction", STMT, "--account", "Loan", "--submission", sub,
                      "--dry-run")
    assert rc == 0, err
    assert "dry run: loan_stmt.pdf into 'Loan' - nothing written" in out
    assert "new 2, duplicate 0, conflict 0" in out
    assert "reconciled: rows sum 100.00 = closing -900.00 - opening -1000.00" in out
    assert importer.EXTRACTION_UNBOUND_NOTICE in out
    rc, out, err = pf("batch", "list")
    assert "no import batches" in out
    rc, out, err = pf("import-extraction", STMT, "--account", "Loan", "--submission", sub)
    assert rc == 0, err
    assert "imported loan_stmt.pdf into 'Loan' as batch #1" in out
    rc, out, err = pf("batch", "list")
    assert "extraction" in out
    rc, out, err = pf("import-extraction", STMT, "--account", "Loan", "--submission", sub)
    assert rc == 0 and "already imported" in out


def test_cli_second_account_from_the_same_document(pf, tmp_path):
    assert pf("account", "add", "--name", "Savings", "--type", "savings")[0] == 0
    loan_sub, savings_sub = write(tmp_path, SUB), write(tmp_path, SAVINGS_SUB, "savings.json")
    rc, out, err = pf("import-extraction", STMT, "--account", "Loan", "--submission", loan_sub)
    assert rc == 0 and "as batch #1" in out, err
    rc, out, err = pf("import-extraction", STMT, "--account", "Savings", "--submission",
                      savings_sub, "--dry-run")
    assert rc == 0 and "dry run: loan_stmt.pdf into 'Savings' - nothing written" in out, err
    rc, out, err = pf("import-extraction", STMT, "--account", "Savings", "--submission",
                      savings_sub)
    assert rc == 0 and "imported loan_stmt.pdf into 'Savings' as batch #2" in out, err
    rc, out, err = pf("import-extraction", STMT, "--account", "Savings", "--submission",
                      savings_sub)
    assert rc == 0 and "already imported" in out


def test_cli_snapshots_after_a_real_import(pf, tmp_path):
    backups = tmp_path / "backups"
    sub = write(tmp_path, SUB)
    rc, out, err = pf("--backup-dir", backups, "import-extraction", STMT, "--account", "Loan",
                      "--submission", sub)
    assert rc == 0, err
    assert "snapshot " in out
    assert len(backup.list_snapshots(backups)) == 1


def test_cli_finds_the_document_in_the_inbox(pf, tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    shutil.copyfile(STMT, inbox / "loan_stmt.pdf")
    sub = write(tmp_path, SUB)
    rc, out, err = pf("--inbox-dir", inbox, "import-extraction", "loan_stmt.pdf", "--account",
                      "Loan", "--submission", sub, "--json")
    assert rc == 0, err
    assert json.loads(out)["status"] == "imported"


def test_cli_no_totals_warns_on_stderr_and_in_json(pf, tmp_path):
    sub = write(tmp_path, {"rows": SUB["rows"]})
    rc, out, err = pf("import-extraction", STMT, "--account", "Loan", "--submission", sub,
                      "--dry-run")
    assert rc == 0
    assert extraction.NOT_RECONCILED_WARNING in err
    assert "NOT reconciled - no statement totals given" in out
    rc, out, err = pf("import-extraction", STMT, "--account", "Loan", "--submission", sub,
                      "--json")
    assert extraction.NOT_RECONCILED_WARNING in json.loads(out)["warnings"]


def test_cli_refusals_write_nothing_and_do_not_echo(pf, tmp_path):
    bad = write(tmp_path, dict(SUB, closing_balance="-899.00"))
    rc, out, err = pf("import-extraction", STMT, "--account", "Loan", "--submission", bad)
    assert rc == 1 and "does not reconcile" in err
    leaky = write(tmp_path, {"rows": [{"posted_on": "2026-01-02", "amount": "1.00",
                                       "description": f"Ref {FAKE_ACCOUNT_NUMBER}"}]})
    rc, out, err = pf("import-extraction", STMT, "--account", "Loan", "--submission", leaky)
    assert rc == 1 and "row 1, description" in err
    assert FAKE_ACCOUNT_NUMBER not in out + err
    rc, out, err = pf("import-extraction", STMT, "--account", "Loan", "--submission",
                      tmp_path / "missing.json")
    assert rc == 1 and "not found" in err
    rc, out, err = pf("batch", "list")
    assert "no import batches" in out


def test_cli_output_never_shows_the_account_number(pf, tmp_path):
    sub = write(tmp_path, SUB)
    rc, out, err = pf("import-extraction", STMT, "--account", "Loan", "--submission", sub,
                      "--json")
    rc2, out2, err2 = pf("txn", "list", "--json")
    assert FAKE_ACCOUNT_NUMBER not in out + err + out2 + err2


# --- MCP ------------------------------------------------------------------------------------

@pytest.fixture()
def live(tmp_path, monkeypatch):
    db_path = tmp_path / "data" / "pf.db"
    conn = db.connect(db_path)
    db.migrate(conn)
    accounts.add_account(conn, name="Loan", type="loan")
    conn.close()
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    shutil.copyfile(STMT, inbox / "loan_stmt.pdf")
    shutil.copyfile(OVERLAP, inbox / "loan_stmt_overlap.pdf")
    monkeypatch.setenv("PF_DB", str(db_path))
    monkeypatch.setenv("PF_INBOX_DIR", str(inbox))
    return db_path, inbox


def mcp_imp(document="loan_stmt.pdf", submission=None, **kwargs):
    data = dict(SUB if submission is None else submission)
    rows = data.pop("rows")
    return mcp_server.import_extraction(document, "Loan", rows, **data, **kwargs)


def test_mcp_dry_run_then_import(live):
    db_path, _ = live
    dry = mcp_imp(dry_run=True)
    assert dry["status"] == "dry_run" and dry["counts"]["new"] == 2
    result = mcp_imp()
    assert result["status"] == "imported" and result["format"] == "extraction"
    assert importer.EXTRACTION_UNBOUND_NOTICE in result["warnings"]
    assert mcp_imp()["status"] == "already_imported"


def test_mcp_snapshots_when_backup_dir_configured(live, tmp_path, monkeypatch):
    monkeypatch.setenv("PF_BACKUP_DIR", str(tmp_path / "backups"))
    result = mcp_imp()
    assert result["snapshot"] and Path(result["snapshot"]).exists()


def test_mcp_matches_the_cli(live, tmp_path, capsys):
    db_path, inbox = live
    result = mcp_imp(document="loan_stmt_overlap.pdf", submission=SUB_OVERLAP)
    conn = db.connect_readonly(db_path)
    mcp_keys = [r[0] for r in conn.execute("SELECT dedup_key FROM txn ORDER BY txn_id")]
    conn.close()
    other = tmp_path / "cli.db"
    assert run(capsys, "--db", other, "migrate")[0] == 0
    assert run(capsys, "--db", other, "account", "add", "--name", "Loan", "--type",
               "loan")[0] == 0
    rc, out, err = run(capsys, "--db", other, "import-extraction", OVERLAP, "--account", "Loan",
                       "--submission", write(tmp_path, SUB_OVERLAP), "--json")
    assert rc == 0, err
    cli_result = json.loads(out)
    assert cli_result["counts"] == result["counts"]
    assert cli_result["reconciliation"] == result["reconciliation"]
    conn = db.connect_readonly(other)
    assert [r[0] for r in conn.execute("SELECT dedup_key FROM txn ORDER BY txn_id")] == mcp_keys
    conn.close()


def test_mcp_refuses_documents_outside_the_inbox(live, tmp_path):
    db_path, _ = live
    for document in (str(STMT), "../loan_stmt.pdf", "missing.pdf"):
        with pytest.raises(mcp_server.ToolError, match="inbox"):
            mcp_imp(document=document)
    conn = db.connect_readonly(db_path)
    assert conn.execute("SELECT COUNT(*) FROM import_batch").fetchone()[0] == 0
    conn.close()


def test_mcp_refusals_are_tool_errors_without_echo(live):
    with pytest.raises(mcp_server.ToolError, match="dry_run"):
        mcp_imp(dry_run="yes")
    with pytest.raises(mcp_server.ToolError, match="does not reconcile"):
        mcp_imp(submission=dict(SUB, closing_balance="-899.00"))
    with pytest.raises(mcp_server.ToolError) as info:
        mcp_imp(submission={"rows": [{"posted_on": "2026-01-02", "amount": "1.00",
                                      "description": f"Ref {FAKE_ACCOUNT_NUMBER}"}]})
    assert FAKE_ACCOUNT_NUMBER not in str(info.value)
    result = mcp_imp(submission={"rows": SUB["rows"]})
    assert extraction.NOT_RECONCILED_WARNING in result["warnings"]
    assert FAKE_ACCOUNT_NUMBER not in json.dumps(result)


def test_mcp_dry_run_must_be_a_real_boolean_through_call_tool(live):
    pytest.importorskip("mcp.server.fastmcp")
    import asyncio

    server = mcp_server.build_server()
    args = {"document": "loan_stmt.pdf", "account": "Loan", "rows": SUB["rows"],
            "dry_run": "yes"}
    with pytest.raises(Exception, match="dry_run"):
        asyncio.run(server.call_tool("import_extraction", args))


# --- investment statements (#91) ------------------------------------------------------------

INV_STMT = FIXTURES / "invest_stmt.pdf"
INV_SUB = load("invest_submission.json")


@pytest.fixture()
def invest(loan):
    accounts.add_account(loan, name="Brokerage", type="investment")
    accounts.add_account(loan, name="IRA", type="retirement")
    return loan


def inv_imp(conn, **kwargs):
    kwargs.setdefault("account", "Brokerage")
    kwargs.setdefault("submission", INV_SUB)
    return imp(conn, document=kwargs.pop("document", INV_STMT), **kwargs)


def investment_rows(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT t.amount_minor, v.action, v.internal, v.units_text, v.unit_price_text "
        "FROM txn t JOIN txn_investment v ON v.txn_id = t.txn_id ORDER BY t.txn_id")]


def statement_snapshots(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT a.name, s.as_of, s.balance_minor FROM balance_snapshot s "
        "JOIN account a ON a.account_id = s.account_id WHERE s.source = 'statement' "
        "ORDER BY s.balance_snapshot_id")]


@pytest.mark.parametrize("account", ["Brokerage", "IRA"])
def test_investment_rows_store_their_action_and_internal_flag(invest, account):
    result = inv_imp(invest, account=account)
    assert result["status"] == "imported", result
    assert result["counts"] == {"new": 4, "duplicate": 0, "conflict": 0}
    assert result["internal_rows"] == 2
    assert investment_rows(invest) == [
        (5000, "cash", 0, None, None),
        (-5000, "buy", 1, "2.5", "20.00"),
        (3000, "income", 0, None, None),
        (-3000, "reinvest", 1, "1.4", "21.4286")]


def test_internal_rows_are_left_out_of_spending_and_cash_flow(invest):
    from personalfinance import reports

    inv_imp(invest)
    assert reports.spending(invest)["currencies"] == []
    flow = reports.cashflow(invest)["currencies"]
    assert flow[0]["totals"] == {"income_minor": 8000, "expenses_minor": 0,
                                 "net_minor": 8000, "transfers_in_minor": 0,
                                 "transfers_out_minor": 0, "transfer_line_count": 0}


def test_market_value_records_the_statement_snapshot(invest):
    result = inv_imp(invest)
    assert result["balance_source"] == "market_value"
    assert result["ledger_balance"] == {"amount_minor": 1045000, "as_of": "2026-01-31"}
    assert result["balance_snapshot"]["status"] == "recorded"
    assert result["reconciliation"]["status"] == "reconciled"
    assert result["reconciliation"]["row_sum_minor"] == 0
    assert statement_snapshots(invest) == [("Brokerage", "2026-01-31", 1045000)]


def test_a_different_stored_statement_value_is_kept_with_a_warning(invest):
    inv_imp(invest, document=tmp_doc(invest, b"%PDF-1.4\n% fabricated earlier copy\n"),
            submission=dict(INV_SUB, market_value="10000.00"))
    result = inv_imp(invest)
    assert result["status"] == "imported"
    assert result["balance_snapshot"]["status"] == "conflict"
    assert any("differs from the stored statement balance" in w for w in result["warnings"])
    assert statement_snapshots(invest) == [("Brokerage", "2026-01-31", 1000000)]


def test_investment_dry_run_reports_and_writes_nothing(invest):
    before = state(invest)
    snaps = statement_snapshots(invest)
    result = inv_imp(invest, dry_run=True)
    assert result["status"] == "dry_run"
    assert result["internal_rows"] == 2
    assert result["balance_source"] == "market_value"
    assert result["balance_snapshot"]["status"] == "recorded"
    assert result["balance_snapshot"]["balance_minor"] == 1045000
    assert state(invest) == before
    assert statement_snapshots(invest) == snaps
    assert invest.execute("SELECT COUNT(*) FROM txn_investment").fetchone()[0] == 0


def test_investment_resubmission_is_already_imported(invest):
    inv_imp(invest)
    before = state(invest)
    again = inv_imp(invest)
    assert again["status"] == "already_imported"
    assert again["internal_rows"] is None and again["balance_source"] is None
    assert state(invest) == before


def test_investment_object_on_a_loan_account_writes_nothing(invest):
    before = state(invest)
    with pytest.raises(extraction.ExtractionError,
                       match="investment: only for an investment or retirement account"):
        inv_imp(invest, account="Loan",
                submission={k: v for k, v in INV_SUB.items() if k != "market_value"})
    with pytest.raises(extraction.ExtractionError, match="market_value: only for"):
        inv_imp(invest, account="Loan",
                submission=dict(INV_SUB, rows=SUB["rows"], period_total="100.00"))
    assert state(invest) == before


@pytest.mark.parametrize("bad", [
    {"action": "buy", "internal": False}, {"action": "transfer"}, {"action": "buy", "x": "1"}])
def test_bad_investment_object_writes_nothing(invest, bad):
    rows = [dict(INV_SUB["rows"][0]), dict(INV_SUB["rows"][1], investment=bad)]
    before = state(invest)
    with pytest.raises(extraction.ExtractionError, match="row 2, investment"):
        inv_imp(invest, submission={"rows": rows})
    assert state(invest) == before


def test_wrong_sign_buy_writes_nothing(invest):
    rows = [dict(r) for r in INV_SUB["rows"]]
    rows[1]["amount"] = "50.00"
    before = state(invest)
    with pytest.raises(extraction.ExtractionError, match="row 2, amount") as info:
        inv_imp(invest, submission={"rows": rows})
    assert "50.00" not in str(info.value)
    assert state(invest) == before


def test_plain_submission_on_an_investment_account_is_unchanged(invest):
    result = inv_imp(invest, submission=SUB, document=STMT)
    assert result["status"] == "imported"
    assert result["internal_rows"] == 0
    assert result["balance_source"] == "closing_balance"
    assert invest.execute("SELECT COUNT(*) FROM txn_investment").fetchone()[0] == 0


def test_loan_result_reports_closing_balance_source(loan):
    result = imp(loan)
    assert result["internal_rows"] == 0 and result["balance_source"] == "closing_balance"
    assert imp(loan, document=tmp_doc(loan, b"bare"),
               submission={"rows": SUB["rows"]})["balance_source"] is None


@pytest.fixture()
def pf_inv(pf):
    assert pf("account", "add", "--name", "Brokerage", "--type", "investment")[0] == 0
    return pf


def test_cli_shows_market_value_and_internal_rows(pf_inv, tmp_path):
    sub = write(tmp_path, INV_SUB)
    rc, out, err = pf_inv("import-extraction", INV_STMT, "--account", "Brokerage",
                          "--submission", sub, "--dry-run")
    assert rc == 0, err
    assert "market value 10450.00 USD as of 2026-01-31" in out
    assert "ledger balance" not in out
    assert "internal 2 (buys, sells and reinvestments: left out of spending and cash flow)" \
        in out
    assert "balance would be recorded" in out
    rc, out, err = pf_inv("import-extraction", INV_STMT, "--account", "Brokerage",
                          "--submission", sub, "--json")
    assert rc == 0, err
    result = json.loads(out)
    assert result["internal_rows"] == 2 and result["balance_source"] == "market_value"
    rc, out, err = pf_inv("import-extraction", INV_STMT, "--account", "Brokerage",
                          "--submission", sub)
    assert rc == 0 and "already imported" in out


def test_cli_plain_output_has_no_internal_line(pf, tmp_path):
    rc, out, err = pf("import-extraction", STMT, "--account", "Loan", "--submission",
                      write(tmp_path, SUB), "--dry-run")
    assert rc == 0, err
    assert "internal" not in out and "market value" not in out
    assert "ledger balance -900.00 USD as of 2026-01-31" in out


def test_mcp_market_value_matches_the_cli(live, tmp_path, capsys):
    db_path, inbox = live
    conn = db.connect(db_path)
    accounts.add_account(conn, name="Brokerage", type="investment")
    conn.close()
    shutil.copyfile(INV_STMT, inbox / "invest_stmt.pdf")
    data = dict(INV_SUB)
    rows = data.pop("rows")
    dry = mcp_server.import_extraction("invest_stmt.pdf", "Brokerage", rows, dry_run=True,
                                       **data)
    assert dry["status"] == "dry_run" and dry["internal_rows"] == 2
    result = mcp_server.import_extraction("invest_stmt.pdf", "Brokerage", rows, **data)
    assert result["status"] == "imported"
    other = tmp_path / "cli.db"
    assert run(capsys, "--db", other, "migrate")[0] == 0
    assert run(capsys, "--db", other, "account", "add", "--name", "Brokerage", "--type",
               "investment")[0] == 0
    rc, out, err = run(capsys, "--db", other, "import-extraction", INV_STMT, "--account",
                       "Brokerage", "--submission", write(tmp_path, INV_SUB), "--json")
    assert rc == 0, err
    cli_result = json.loads(out)
    for key in ("counts", "reconciliation", "internal_rows", "balance_source",
                "ledger_balance"):
        assert cli_result[key] == result[key], key
    assert cli_result["balance_snapshot"]["balance_minor"] == \
        result["balance_snapshot"]["balance_minor"]


def test_mcp_tool_schema_has_market_value():
    pytest.importorskip("mcp.server.fastmcp")
    import asyncio

    server = mcp_server.build_server()
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    assert "market_value" in tools["import_extraction"].inputSchema["properties"]
    description = tools["import_extraction"].description
    for phrase in ("investment", "market_value", "reinvest", "period_total", "OFX"):
        assert phrase in description, phrase


# --- a row repeated on a later statement (#93) ----------------------------------------------

def not_stored_warnings(result):
    return [w for w in result["warnings"] if "not stored" in w and "--add-missing" in w]


def unverified_warnings(result):
    return [w for w in result["warnings"] if "cannot tell whether" in w]


STORE = "EXAMPLE STORE"
# The issue's example: the 2030-02-14 charge is disputed (credit 02-20) and billed again on the
# next statement with its original date and text; the next statement's period reaches back.
CARD_1 = {"period_start": "2030-02-01", "period_end": "2030-02-28",
          "opening_balance": "-100.00", "closing_balance": "-100.00",
          "rows": [{"posted_on": "2030-02-14", "amount": "-40.00", "description": STORE},
                   {"posted_on": "2030-02-20", "amount": "40.00", "description": STORE}]}
CARD_2 = {"period_start": "2030-02-14", "period_end": "2030-03-31",
          "opening_balance": "-100.00", "closing_balance": "-140.00",
          "rows": [{"posted_on": "2030-02-14", "amount": "-40.00", "description": STORE}]}


def named_doc(conn, name, data):
    path = Path(conn.execute("PRAGMA database_list").fetchone()["file"]).parent / name
    path.write_bytes(data)
    return path


@pytest.fixture()
def card(conn):
    accounts.add_account(conn, name="Card A", type="credit_card")
    first = named_doc(conn, "card-a-2030-03.pdf", b"%PDF-1.4\n% fabricated card 2030-03\n")
    second = named_doc(conn, "card-a-2030-04.pdf", b"%PDF-1.4\n% fabricated card 2030-04\n")
    return conn, first, second


def card_imp(conn, document, submission, **kwargs):
    return importer.import_extraction(conn, document, account="Card A", submission=submission,
                                      **kwargs)


def batch_sums(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT import_batch_id, SUM(amount_minor) FROM txn GROUP BY import_batch_id "
        "ORDER BY import_batch_id")]


def snapshot_count(conn):
    return conn.execute("SELECT COUNT(*) FROM balance_snapshot").fetchone()[0]


def test_rebilled_row_is_listed_and_warned(card):
    conn, first, second = card
    card_imp(conn, first, CARD_1)
    txn_id = conn.execute("SELECT txn_id FROM txn WHERE amount_minor = -4000").fetchone()[0]
    listed = [{"ordinal": 1, "posted_on": "2030-02-14", "amount_minor": -4000,
               "description": STORE, "txn_id": txn_id}]
    for dry_run in (True, False):
        result = card_imp(conn, second, CARD_2, dry_run=dry_run)
        assert result["status"] == ("dry_run" if dry_run else "imported")
        assert result["counts"] == {"new": 0, "duplicate": 1, "conflict": 0}
        assert result["duplicates"] == listed
        rec = result["reconciliation"]
        assert rec["status"] == "reconciled"
        assert (rec["row_sum_minor"], rec["stored_sum_minor"], rec["not_stored"]) == \
            (-4000, 0, 1)
        warning, = not_stored_warnings(result)
        assert "1 row(s)" in warning and "-40.00 USD" in warning
        assert not unverified_warnings(result)
    assert conn.execute("SELECT COUNT(*) FROM txn").fetchone()[0] == 2


def test_add_missing_recovers_the_rebilled_row(card):
    conn, first, second = card
    one = card_imp(conn, first, CARD_1)
    two = card_imp(conn, second, CARD_2)
    snaps = snapshot_count(conn)
    before = state(conn)
    dry = card_imp(conn, second, CARD_2, add_missing=True, dry_run=True)
    assert dry["status"] == "dry_run"
    assert dry["counts"] == {"new": 1, "duplicate": 0, "conflict": 0}
    assert dry["added"] == [{"ordinal": 1, "posted_on": "2030-02-14", "amount_minor": -4000,
                             "description": STORE, "txn_id": None}]
    assert state(conn) == before

    result = card_imp(conn, second, CARD_2, add_missing=True)
    assert result["status"] == "missing_added"
    assert result["import_batch_id"] == two["import_batch_id"]
    assert result["counts"] == {"new": 1, "duplicate": 0, "conflict": 0}
    added, = result["added"]
    assert added["txn_id"] is not None and added["amount_minor"] == -4000
    assert (result["ledger_balance"], result["balance_source"],
            result["balance_snapshot"]) == (None, None, None)
    assert result["reconciliation"]["stored_sum_minor"] == -4000
    assert result["reconciliation"]["not_stored"] == 0
    assert result["batch_accounts"] == ["Card A"] and result["account_matches"] is True
    assert result["internal_rows"] == 0
    assert conn.execute("SELECT COUNT(*) FROM txn").fetchone()[0] == 3
    # Each batch's stored rows sum to its statement's closing minus opening balance.
    assert batch_sums(conn) == [(one["import_batch_id"], 0), (two["import_batch_id"], -4000)]
    assert snapshot_count(conn) == snaps

    again = card_imp(conn, second, CARD_2, add_missing=True)
    assert again["status"] == "missing_added"
    assert again["counts"] == {"new": 0, "duplicate": 1, "conflict": 0}
    assert again["added"] == []
    assert [d["txn_id"] for d in again["duplicates"]] == [added["txn_id"]]
    assert conn.execute("SELECT COUNT(*) FROM txn").fetchone()[0] == 3


def test_add_missing_key_is_next_free_occurrence(card):
    conn, first, second = card
    card_imp(conn, first, CARD_1)
    card_imp(conn, second, CARD_2)
    added, = card_imp(conn, second, CARD_2, add_missing=True)["added"]
    keys = {r["txn_id"]: r["dedup_key"] for r in conn.execute(
        "SELECT txn_id, dedup_key FROM txn WHERE amount_minor = -4000")}
    original = next(k for t, k in keys.items() if t != added["txn_id"])
    assert original.endswith("#0") and keys[added["txn_id"]].endswith("#1")
    assert extraction.key_hash(keys[added["txn_id"]]) == extraction.key_hash(original)
    assert extraction.key_hash(original) == original[:-2]


def test_add_missing_refusals(card):
    conn, first, second = card
    with pytest.raises(ValueError, match="already imported for this account"):
        card_imp(conn, second, CARD_2, add_missing=True)
    assert conn.execute("SELECT COUNT(*) FROM import_batch").fetchone()[0] == 0
    card_imp(conn, first, CARD_1)
    card_imp(conn, second, CARD_2)
    before = state(conn)
    snaps = snapshot_count(conn)
    refused = [
        ({"rows": CARD_2["rows"]}, "reconcile"),  # no stated totals
        (dict(CARD_2, closing_balance="-150.00"), "does not reconcile"),
    ]
    for sub, match in refused:
        for dry_run in (True, False):
            with pytest.raises(ValueError, match=match):
                card_imp(conn, second, sub, add_missing=True, dry_run=dry_run)
    # Not a superset: batch 1 stores the +40.00 credit, which this submission lacks.
    partial = dict(CARD_1, closing_balance="-140.00", rows=CARD_1["rows"][:1])
    with pytest.raises(ValueError, match="superset"):
        card_imp(conn, first, partial, add_missing=True)
    assert state(conn) == before and snapshot_count(conn) == snaps


def test_add_missing_refuses_a_batch_that_is_not_this_accounts_extraction(card):
    """A prior batch with the document's hash that is a file-format batch, or a legacy
    extraction with no account, is refused: only this account's extraction batch is added to."""
    conn, first, _ = card
    sha = hashlib.sha256(first.read_bytes()).hexdigest()
    bid = conn.execute("INSERT INTO import_batch (source_sha256, format, imported_at, "
                       "account_id) VALUES (?, 'ofx', 'now', 1)", (sha,)).lastrowid
    conn.commit()
    before = state(conn)
    with pytest.raises(ValueError, match="not an extraction batch of this account"):
        card_imp(conn, first, CARD_1, add_missing=True)
    assert state(conn) == before
    conn.execute("UPDATE import_batch SET format = 'extraction' WHERE import_batch_id = ?",
                 (bid,))
    conn.execute("UPDATE import_batch SET account_id = NULL WHERE import_batch_id = ?", (bid,))
    conn.commit()
    before = state(conn)
    with pytest.raises(ValueError, match="not an extraction batch of this account"):
        card_imp(conn, first, CARD_1, add_missing=True)
    assert state(conn) == before


def test_no_totals_duplicates_warn(loan):
    imp(loan)
    clean = imp(loan, document=tmp_doc(loan, b"bare"),
                submission={"rows": [{"posted_on": "2026-01-20", "amount": "-1.00",
                                      "description": "Fee"}]})
    assert clean["counts"]["duplicate"] == 0 and not unverified_warnings(clean)
    result = imp(loan, document=OVERLAP, submission={"rows": SUB["rows"][:1]})
    assert result["status"] == "imported"
    assert result["counts"] == {"new": 0, "duplicate": 1, "conflict": 0}
    assert [d["ordinal"] for d in result["duplicates"]] == [1]
    assert len(unverified_warnings(result)) == 1
    assert not not_stored_warnings(result)
    assert extraction.NOT_RECONCILED_WARNING in result["warnings"]


def test_add_missing_investment_row_gets_its_action(invest):
    inv_imp(invest)
    reinvest = INV_SUB["rows"][3]
    second = {"period_start": "2026-01-01", "period_end": "2026-02-28",
              "period_total": "-10.00", "market_value": "10500.00",
              "rows": [dict(reinvest),
                       {"posted_on": "2026-02-05", "amount": "20.00",
                        "description": "Transfer from bank", "investment": {"action": "cash"}}]}
    doc = named_doc(invest, "invest-2026-02.pdf", b"%PDF-1.4\n% fabricated invest 2026-02\n")
    result = inv_imp(invest, document=doc, submission=second)
    assert result["counts"] == {"new": 1, "duplicate": 1, "conflict": 0}
    assert [d["ordinal"] for d in result["duplicates"]] == [1]
    assert len(not_stored_warnings(result)) == 1
    snaps = statement_snapshots(invest)
    added = inv_imp(invest, document=doc, submission=second, add_missing=True)
    assert added["status"] == "missing_added" and added["counts"]["new"] == 1
    assert added["internal_rows"] == 1
    rows = investment_rows(invest)
    assert rows[-1] == (-3000, "reinvest", 1, "1.4", "21.4286")
    assert [r[1] for r in rows].count("reinvest") == 2
    assert statement_snapshots(invest) == snaps


def test_zero_sum_dropped_rows_still_warn(invest):
    inv_imp(invest)
    pair = {"period_total": "0.00", "rows": [dict(r) for r in INV_SUB["rows"][2:]]}
    result = inv_imp(invest, document=tmp_doc(invest, b"%PDF-1.4\n% pair\n"), submission=pair)
    rec = result["reconciliation"]
    assert rec["status"] == "reconciled"
    assert rec["stored_sum_minor"] == rec["row_sum_minor"] == 0
    assert rec["not_stored"] == 2
    assert len(not_stored_warnings(result)) == 1


def test_market_value_without_totals_warns_unverified(invest):
    inv_imp(invest)
    sub = {"period_end": "2026-01-31", "market_value": "10450.00",
           "rows": [dict(INV_SUB["rows"][0])]}
    doc = tmp_doc(invest, b"%PDF-1.4\n% market value only\n")
    result = inv_imp(invest, document=doc, submission=sub)
    assert result["reconciliation"]["status"] == "not_reconciled"
    assert [d["ordinal"] for d in result["duplicates"]] == [1]
    assert len(unverified_warnings(result)) == 1
    before = state(invest)
    with pytest.raises(ValueError, match="reconcile"):
        inv_imp(invest, document=doc, submission=sub, add_missing=True)
    assert state(invest) == before


def test_cli_add_missing_end_to_end(pf, tmp_path):
    assert pf("account", "add", "--name", "Card A", "--type", "credit_card")[0] == 0
    first, second = tmp_path / "card-a-2030-03.pdf", tmp_path / "card-a-2030-04.pdf"
    first.write_bytes(b"%PDF-1.4\n% fabricated card 2030-03\n")
    second.write_bytes(b"%PDF-1.4\n% fabricated card 2030-04\n")
    sub1, sub2 = write(tmp_path, CARD_1, "c1.json"), write(tmp_path, CARD_2, "c2.json")
    assert pf("import-extraction", first, "--account", "Card A", "--submission", sub1)[0] == 0
    rc, out, err = pf("import-extraction", second, "--account", "Card A", "--submission", sub2)
    assert rc == 0, err
    assert "duplicate: row 1 = txn #1: 2030-02-14 -40.00 EXAMPLE STORE" in out
    assert "stored rows sum 0.00 - 1 row(s) not stored" in out
    assert "--add-missing" in err
    backups = tmp_path / "backups"
    rc, out, err = pf("--backup-dir", backups, "import-extraction", second, "--account",
                      "Card A", "--submission", sub2, "--add-missing", "--json")
    assert rc == 0, err
    result = json.loads(out)
    assert result["status"] == "missing_added" and len(result["added"]) == 1
    assert result["snapshot"] and len(backup.list_snapshots(backups)) == 1
    rc, out, err = pf("import-extraction", second, "--account", "Card A", "--submission", sub2,
                      "--add-missing")
    assert rc == 0, err
    assert "added 0 missing row(s) of card-a-2030-04.pdf to 'Card A' in batch #2" in out
    assert "ledger balance" not in out
    rc, out, err = pf("import-extraction", second, "--account", "Card A", "--submission", sub2)
    assert rc == 0 and "already imported" in out

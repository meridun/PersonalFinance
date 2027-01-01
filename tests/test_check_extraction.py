"""Checking an extraction submission against an account's transactions, read-only:
importer.check_extraction, `pf check-extraction` and the MCP tool `check_extraction`, on real
SQLite databases. Every name, amount and description here is invented.
"""

import json
from collections import Counter

import pytest
from conftest import build_inv_ofx, build_ofx, inv_entry, txn

from personalfinance import (
    accounts,
    categories,
    charges,
    cli,
    csvfile,
    db,
    extraction,
    importer,
    ledger,
    mcp_server,
)

PROFILE = csvfile.Profile(name="p", date="Date", date_format="%Y-%m-%d",
                          description="Description", amount="Amount", positive_means="in")


def row(posted_on, amount, description="Statement wording"):
    return {"posted_on": posted_on, "amount": amount, "description": description}


def sub(*rows, **totals):
    return {"rows": list(rows), **totals}


def dump(conn):
    """Every row of every table."""
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in tables}


@pytest.fixture()
def books(conn):
    accounts.add_account(conn, name="Checking", type="checking")
    accounts.add_account(conn, name="Savings", type="savings")
    accounts.add_account(conn, name="Brokerage", type="investment")
    accounts.add_account(conn, name="House", type="other", valuation_only=True)
    return conn


@pytest.fixture()
def store(books, tmp_path):
    """Store (date, amount) rows in an account as one extraction batch."""
    def add(*pairs, account="Checking"):
        document = tmp_path / f"doc{len(list(tmp_path.glob('doc*')))}.pdf"
        document.write_text(f"invented statement {document.name}", encoding="utf-8")
        rows = [row(day, amount, f"Stored wording {document.stem} {n}")
                for n, (day, amount) in enumerate(pairs)]
        result = importer.import_extraction(books, document, account=account,
                                            submission=sub(*rows))
        assert result["counts"]["new"] == len(pairs)
    return add


def check(conn, *rows, account="Checking", **totals):
    return importer.check_extraction(conn, account=account, submission=sub(*rows, **totals))


def near(result):
    return [m["near_date"] for m in result["missing"]]


def no_match(result):
    return [w for w in result["warnings"] if w != extraction.NOT_RECONCILED_WARNING]


# --- matching -------------------------------------------------------------------------------

def test_a_missing_row_is_listed_with_its_position_and_the_counts(books, store):
    store(("2026-03-02", "-20.00"), ("2026-03-20", "75.00"))
    result = check(books, row("2026-03-02", "-20.00"),
                   row("2026-03-14", "-500.00", "ACH withdrawal"),
                   row("2026-03-20", "75.00"), period_start="2026-03-01",
                   period_end="2026-03-31", period_total="-445.00")
    assert result == {
        "account": "Checking", "currency": "USD",
        "date_range": {"start": "2026-03-01", "end": "2026-03-31"},
        "counts": {"submitted": 3, "matched": 2, "missing": 1, "near": 0},
        "missing": [{"ordinal": 2, "posted_on": "2026-03-14", "amount_minor": -50000,
                     "description": "ACH withdrawal", "near_date": None}],
        "reconciliation": {"status": "reconciled", "row_sum_minor": -44500,
                           "opening_minor": None, "closing_minor": None,
                           "total_minor": -44500},
        "warnings": [],
    }


def test_rows_from_every_source_match_whatever_their_description(books, store, write_ofx,
                                                                 write_csv):
    key = importer.key_path_for(books.execute("PRAGMA database_list").fetchone()["file"])
    importer.import_statement(books, write_ofx("a.ofx", build_ofx([
        txn("A1", amt="-11.00", dt="20260105")])), account="Checking", key_path=key)
    importer.import_statement(books, write_csv(
        "a.csv", "Date,Description,Amount\n2026-01-06,Csv wording,-12.00\n"),
        account="Checking", key_path=key, profile=PROFILE)
    store(("2026-01-07", "-13.00"))
    assert {r[0] for r in books.execute("SELECT format FROM import_batch")} == {
        "ofx", "csv", "extraction"}
    result = check(books, row("2026-01-05", "-11.00"), row("2026-01-06", "-12.00"),
                   row("2026-01-07", "-13.00"))
    assert result["counts"] == {"submitted": 3, "matched": 3, "missing": 0, "near": 0}
    assert result["missing"] == []


def test_matching_is_one_to_one(books, store):
    store(("2026-03-02", "-20.00"))
    pair = (row("2026-03-02", "-20.00", "first"), row("2026-03-02", "-20.00", "second"))
    result = check(books, *pair)
    assert result["counts"] == {"submitted": 2, "matched": 1, "missing": 1, "near": 0}
    assert [(m["ordinal"], m["description"]) for m in result["missing"]] == [(2, "second")]
    store(("2026-03-02", "-20.00"))
    assert check(books, *pair)["counts"]["matched"] == 2


def test_another_accounts_transaction_never_matches_or_is_named(books, store):
    store(("2026-03-02", "-20.00"), ("2026-03-04", "-20.00"), account="Savings")
    result = check(books, row("2026-03-02", "-20.00"))
    assert result["counts"] == {"submitted": 1, "matched": 0, "missing": 1, "near": 0}
    assert near(result) == [None]


def test_itemized_and_internal_investment_rows_match_by_their_own_amount(books, store,
                                                                         write_ofx):
    store(("2026-03-02", "-20.00"))
    categories.add_category(books, name="Household", kind="expense")
    txn_id = books.execute("SELECT txn_id FROM txn").fetchone()[0]
    ledger.split_txn(books, txn_id=txn_id, submission={"parts": [
        {"amount": "-15.00", "category": "Household"},
        {"amount": "-5.00", "category": "Household"}]})
    result = check(books, row("2026-03-02", "-20.00"), row("2026-03-02", "-15.00"))
    assert [m["ordinal"] for m in result["missing"]] == [2]

    key = importer.key_path_for(books.execute("PRAGMA database_list").fetchone()["file"])
    importer.import_statement(books, write_ofx("inv.qfx", build_inv_ofx([
        inv_entry("BUYMF", "B1", "-100.00", "20260110", units="10", price="10.00")])),
        account="Brokerage", key_path=key)
    assert books.execute("SELECT internal FROM txn_investment").fetchone()[0] == 1
    bought = dict(row("2026-01-10", "-100.00"), investment={"action": "buy"})
    assert check(books, bought, account="Brokerage", market_value="1000.00",
                 period_end="2026-01-31")["counts"]["matched"] == 1


def test_a_recorded_charge_is_not_a_transaction(books):
    charges.record_charge(books, charged_on="2026-03-02", amount="-20.00",
                          description="Invented shop", account="Checking")
    result = check(books, row("2026-03-02", "-20.00"))
    assert result["counts"]["missing"] == 1 and near(result) == [None]


# --- near dates -----------------------------------------------------------------------------

@pytest.mark.parametrize("stored, named", [
    ("2026-03-05", "2026-03-05"), ("2026-03-15", "2026-03-15"),  # 5 days either way
    ("2026-03-04", None), ("2026-03-16", None),  # 6 days either way
])
def test_a_near_date_is_named_within_five_days_and_changes_no_match(books, store, stored,
                                                                    named):
    # The matched rows on both sides widen the dates read, so the window alone decides.
    store((stored, "-20.00"), ("2026-02-01", "1.00"), ("2026-04-30", "1.00"))
    result = check(books, row("2026-02-01", "1.00"), row("2026-03-10", "-20.00"),
                   row("2026-04-30", "1.00"))
    assert near(result) == [named]
    assert result["counts"] == {"submitted": 3, "matched": 2, "missing": 1,
                                "near": 1 if named else 0}


@pytest.mark.parametrize("stored", ["2026-03-05", "2026-03-15"])
def test_a_near_date_outside_the_submitted_dates_is_read(books, store, stored):
    store((stored, "-20.00"))
    assert near(check(books, row("2026-03-10", "-20.00"))) == [stored]


def test_a_near_date_needs_the_same_amount_and_sign(books, store):
    store(("2026-03-11", "20.00"), ("2026-03-11", "-20.01"))
    assert near(check(books, row("2026-03-10", "-20.00"))) == [None]


def test_one_stored_row_is_named_once(books, store):
    store(("2026-03-11", "-20.00"))
    result = check(books, row("2026-03-10", "-20.00"), row("2026-03-10", "-20.00"))
    assert near(result) == ["2026-03-11", None]
    assert result["counts"] == {"submitted": 2, "matched": 0, "missing": 2, "near": 1}


def test_a_stored_row_matched_by_a_later_submitted_row_is_never_named(books, store):
    store(("2026-03-11", "-20.00"))
    result = check(books, row("2026-03-10", "-20.00"), row("2026-03-11", "-20.00"))
    assert [(m["ordinal"], m["near_date"]) for m in result["missing"]] == [(1, None)]


def test_near_dates_are_paired_in_date_order_so_both_rows_get_one(books, store):
    # Submitted latest first: taking the nearest (or the first free) for row 1 would use up the
    # only date within reach of row 2.
    store(("2026-03-09", "-20.00"), ("2026-03-15", "-20.00"))
    result = check(books, row("2026-03-10", "-20.00"), row("2026-03-06", "-20.00"))
    assert [m["ordinal"] for m in result["missing"]] == [1, 2]
    assert near(result) == ["2026-03-15", "2026-03-09"]


def test_near_dates_skip_dates_already_out_of_reach():
    missing = [{"ordinal": 1, "posted_on": "2026-03-20", "amount_minor": -5},
               {"ordinal": 2, "posted_on": "2026-03-20", "amount_minor": 7}]
    unused = Counter({("2026-03-01", -5): 2, ("2026-03-21", -5): 1, ("2026-03-19", 7): 0})
    assert importer._near_dates(missing, unused) == {1: "2026-03-21"}


def test_the_first_and_last_dates_python_supports_are_checked(books, store):
    store(("0001-01-03", "-1.00"), ("9999-12-29", "-2.00"))
    result = check(books, row("0001-01-01", "-1.00"), row("9999-12-31", "-2.00"))
    assert near(result) == ["0001-01-03", "9999-12-29"]


# --- warnings and refusals ------------------------------------------------------------------

def test_no_match_warns_about_account_sign_dates_and_import(books, store):
    store(("2026-03-02", "-20.00"), ("2026-03-03", "50.00"))
    flipped = (row("2026-03-02", "20.00"), row("2026-03-03", "-50.00"))
    result = check(books, *flipped, period_total="-30.00")  # reversed signs still reconcile
    assert len(result["warnings"]) == 1
    assert result["reconciliation"]["status"] == "reconciled"
    assert result["counts"]["missing"] == 2
    warning = result["warnings"][0]
    for words in ("2 submitted row(s)", "'Checking'", "account is the right one",
                  "money out is negative", "posting dates", "period was imported"):
        assert words in warning
    # One match is enough to drop it; an account with no transactions gets it.
    assert check(books, flipped[0], row("2026-03-02", "-20.00"),
                 period_total="0.00")["warnings"] == []
    assert len(no_match(check(books, flipped[0], account="Savings"))) == 1


def test_no_stated_totals_is_checked_with_the_not_reconciled_warning(books, store):
    store(("2026-03-02", "-20.00"))
    result = check(books, row("2026-03-02", "-20.00"))
    assert result["reconciliation"]["status"] == "not_reconciled"
    assert result["date_range"] is None
    assert result["warnings"] == [extraction.NOT_RECONCILED_WARNING]


@pytest.mark.parametrize("account, submission, match", [
    ("Checking", sub(row("2026-03-02", "oops")), "row 1, amount"),
    ("Checking", sub(), "non-empty list"),
    ("Checking", sub(row("2026-03-02", "-20.00"), period_total="-21.00"), "does not reconcile"),
    ("Checking", sub(row("2026-03-02", "-20.00"), market_value="1.00"), "market_value"),
    ("Nowhere", sub(row("2026-03-02", "-20.00")), "no account named"),
    ("House", sub(row("2026-03-02", "-20.00")), "valuation-only"),
])
def test_refusals_write_nothing(books, store, tmp_path, account, submission, match):
    store(("2026-03-02", "-20.00"))
    before, files = dump(books), sorted(tmp_path.iterdir())
    with pytest.raises(ValueError, match=match):
        importer.check_extraction(books, account=account, submission=submission)
    assert dump(books) == before and sorted(tmp_path.iterdir()) == files
    assert not books.in_transaction


def test_an_unmigrated_database_is_refused(tmp_path):
    bare = db.connect(tmp_path / "bare.db")
    with pytest.raises(db.NotMigratedError):
        check(bare, row("2026-03-02", "-20.00"))
    bare.close()


def test_a_check_writes_nothing_and_works_read_only(books, store, db_path, tmp_path):
    store(("2026-03-02", "-20.00"))
    before = dump(books)
    readonly = db.connect_readonly(db_path)
    try:
        result = check(readonly, row("2026-03-02", "-20.00"), row("2026-03-05", "-9.00"),
                       opening_balance="100.00", closing_balance="71.00",
                       period_end="2026-03-31")
    finally:
        readonly.close()
    assert result["counts"]["matched"] == 1
    assert dump(books) == before
    assert not importer.key_path_for(db_path).exists()


# --- CLI and MCP ----------------------------------------------------------------------------

ROWS = (row("2026-03-02", "-20.00"), row("2026-03-10", "-7.50", "Fee\x1b[31m"),
        row("2026-03-14", "-500.00", "ACH withdrawal"))


@pytest.fixture()
def pf(books, store, db_path, tmp_path, capsys):
    store(("2026-03-02", "-20.00"), ("2026-03-12", "-7.50"))

    def call(submission, *extra, account="Checking"):
        path = tmp_path / "submission.json"
        path.write_text(json.dumps(submission), encoding="utf-8")
        rc = cli.main(["--db", str(db_path), "check-extraction", "--account", account,
                       "--submission", str(path), *extra])
        out, err = capsys.readouterr()
        return rc, out, err
    return call


def test_cli_text_lists_missing_rows_and_near_dates(pf):
    rc, out, err = pf(sub(*ROWS, period_start="2026-03-01", period_end="2026-03-31",
                          period_total="-527.50"))
    assert (rc, err) == (0, "")
    lines = out.splitlines()
    assert lines[0] == ("checked 3 row(s) against 'Checking': matched 1, missing 2 (1 with a "
                        "near date) - nothing written")
    assert lines[1].startswith("  missing: row 2: 2026-03-10 -7.50 Fee")
    assert lines[1].endswith(" (same amount on 2026-03-12)") and "\x1b" not in out
    assert lines[2] == "  missing: row 3: 2026-03-14 -500.00 ACH withdrawal"
    assert lines[3] == "  statement 2026-03-01 to 2026-03-31"
    assert lines[4] == "  reconciled: rows sum -527.50 = period total -527.50"
    assert len(lines) == 5


@pytest.mark.parametrize("extra", [(), ("--json",)])
def test_cli_warnings_go_to_stderr_and_exit_0(pf, extra):
    rc, out, err = pf(sub(row("2026-06-01", "-1.00")), *extra)
    assert rc == 0
    assert [line.split(":")[0] for line in err.splitlines()] == ["warning", "warning"]
    assert "NOT reconciled" in err and "money out is negative" in err
    assert "warning:" not in out
    if extra:
        assert len(json.loads(out)["warnings"]) == 2
    else:
        assert "NOT reconciled - no statement totals given" in out


@pytest.mark.parametrize("submission, account", [
    (sub(*ROWS, period_total="1.00"), "Checking"), (sub(*ROWS), "House"),
])
def test_cli_refusal_is_one_error_line_and_exit_1(pf, submission, account):
    rc, out, err = pf(submission, account=account)
    assert (rc, out) == (1, "")
    assert err.startswith("error: ") and len(err.splitlines()) == 1


def test_mcp_result_equals_the_cli_json(pf, db_path):
    totals = {"currency": "USD", "period_start": "2026-03-01", "period_end": "2026-03-31",
              "opening_balance": "600.00", "closing_balance": "72.50",
              "period_total": "-527.50"}
    rc, out, _ = pf(sub(*ROWS, **totals), "--json")
    assert rc == 0
    conn = db.connect_readonly(db_path)
    try:
        result = mcp_server.check_extraction(conn, "Checking", list(ROWS), **totals)
    finally:
        conn.close()
    assert result == json.loads(out)
    assert result["counts"] == {"submitted": 3, "matched": 1, "missing": 2, "near": 1}


def test_mcp_refusals_are_tool_errors_without_echo(books):
    for account, rows, totals in (
        ("Checking", [row("2026-03-02", "-20.00", "Secret 00009876543210")], {}),
        ("Checking", [row("2026-03-02", "-20.00", "Secret")], {"period_total": "1.00"}),
        ("House", [row("2026-03-02", "-20.00", "Secret")], {}),
    ):
        with pytest.raises(mcp_server.ToolError) as info:
            mcp_server.check_extraction(books, account, rows, **totals)
        assert "Secret" not in str(info.value) and "00009876543210" not in str(info.value)


def test_mcp_tool_runs_read_only_through_the_server(books, store, db_path, monkeypatch):
    pytest.importorskip("mcp.server.fastmcp")
    import asyncio

    store(("2026-03-02", "-20.00"))
    monkeypatch.setenv("PF_DB", str(db_path))
    before = dump(books)
    server = mcp_server.build_server()
    content = asyncio.run(server.call_tool("check_extraction", {
        "account": "Checking", "rows": [row("2026-03-02", "-20.00")],
        "period_total": "-20.00"}))
    assert '"matched": 1' in str(content).replace("\\n", "")
    assert dump(books) == before

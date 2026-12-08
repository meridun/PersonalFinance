"""The net-worth report (reports.net_worth), `pf report net-worth` and the MCP tool
`report_net_worth`, on real SQLite databases.

Every account, owner and amount here is fabricated.
"""

import json
import sqlite3
from datetime import date

import pytest

from personalfinance import accounts, cli, mcp_server, reports

NOW = "2026-01-01T00:00:00+00:00"


def run(capsys, *argv):
    rc = cli.main([str(a) for a in argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


def snap(conn, account_id, as_of, minor, source="manual"):
    batch = None
    if source == "statement":
        batch = conn.execute("INSERT INTO import_batch (source_sha256, format, imported_at) "
                             "VALUES (?, 'ofx', ?)",
                             (f"{account_id}{as_of}".ljust(64, "0"), NOW)).lastrowid
    conn.execute("INSERT INTO balance_snapshot (account_id, as_of, balance_minor, source, "
                 "import_batch_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                 (account_id, as_of, minor, source, batch, NOW))


@pytest.fixture()
def books(conn):
    """Seven accounts, two owners, two currencies; Checking moves to Alex on 2026-02-01."""
    accounts.add_owner(conn, name="Alex")
    accounts.add_account(conn, name="Checking", type="checking")                # 1
    accounts.add_account(conn, name="Card", type="credit_card")                 # 2
    accounts.add_account(conn, name="House", type="other", valuation_only=True)  # 3
    accounts.add_account(conn, name="Yen", type="cash", currency="JPY")         # 4
    accounts.add_account(conn, name="Old", type="savings", closed_on="2026-02-15")  # 5
    accounts.add_account(conn, name="Alex savings", type="savings", owner="Alex")  # 6
    accounts.add_account(conn, name="Empty", type="checking")                   # 7
    accounts.set_account_owner(conn, account="Checking", owner="Alex",
                               effective_from="2026-02-01")
    snap(conn, 1, "2026-01-31", 100000, "statement")
    snap(conn, 1, "2026-01-31", 99999, "manual")
    snap(conn, 1, "2026-02-28", 120000, "manual")
    snap(conn, 1, "2026-02-28", 1, "backfill")
    snap(conn, 2, "2026-01-31", -5000, "manual")
    snap(conn, 2, "2026-02-28", -6000, "backfill")
    snap(conn, 3, "2026-01-15", 30000000)
    snap(conn, 4, "2026-02-10", 50000)
    snap(conn, 5, "2026-01-31", 7000)
    snap(conn, 6, "2026-01-31", 2000)
    conn.commit()
    return conn


def by_name(result):
    return {a["account"]: a for a in result["accounts"]}


def cur(result, code, point=None):
    entries = result["currencies"] if point is None else point["currencies"]
    return next(c for c in entries if c["currency"] == code)


def test_each_account_shows_its_latest_balance_on_or_before_as_of(books):
    result = reports.net_worth(books, as_of="2026-02-28")
    rows = by_name(result)
    assert [a["account"] for a in result["accounts"]] == [
        "Yen", "Card", "Alex savings", "Checking", "Empty", "House"]
    assert {k: rows["House"][k] for k in ("balance_minor", "snapshot_as_of", "source",
                                          "age_days", "group", "valuation_only", "type")} == {
        "balance_minor": 30000000, "snapshot_as_of": "2026-01-15", "source": "manual",
        "age_days": 44, "group": "property", "valuation_only": True, "type": "other"}
    assert (rows["Checking"]["balance_minor"], rows["Checking"]["owner"]) == (120000, "Alex")
    # An account with no balance on or before the date is listed and contributes nothing.
    assert {k: rows["Empty"][k] for k in ("balance_minor", "snapshot_as_of", "source",
                                          "age_days")} == dict.fromkeys(
        ("balance_minor", "snapshot_as_of", "source", "age_days"))
    usd = cur(result, "USD")
    assert usd["groups"] == [
        {"group": "debt", "subtotal_minor": -6000, "account_count": 1},
        {"group": "liquid", "subtotal_minor": 122000, "account_count": 2},
        {"group": "property", "subtotal_minor": 30000000, "account_count": 1}]
    assert usd["total_minor"] == 30116000
    assert (usd["outside_household"], usd["outside_household_minor"]) == ([], 0)
    assert result["as_of"] == "2026-02-28" and result["household"] is None
    assert all(isinstance(a["balance_minor"], int) for a in result["accounts"]
               if a["balance_minor"] is not None)


def test_as_of_defaults_to_today(books):
    result = reports.net_worth(books)
    assert result["as_of"] == date.today().isoformat()
    assert by_name(result)["Checking"]["snapshot_as_of"] == "2026-02-28"


@pytest.mark.parametrize("sources, winner", [
    (("statement", "manual", "backfill"), "statement"),
    (("statement", "manual"), "statement"),
    (("statement", "backfill"), "statement"),
    (("manual", "backfill"), "manual"),
])
def test_same_date_precedence(conn, sources, winner):
    accounts.add_account(conn, name="A", type="checking")
    for n, source in enumerate(sources):
        snap(conn, 1, "2026-01-31", 10 * (n + 1), source)
    row = by_name(reports.net_worth(conn, as_of="2026-01-31"))["A"]
    assert row["source"] == winner
    assert row["balance_minor"] == 10 * (sources.index(winner) + 1)


def test_debts_are_negative_and_summed_signed(books):
    result = reports.net_worth(books, as_of="2026-01-31")
    rows = by_name(result)
    assert rows["Card"]["balance_minor"] == -5000 and rows["Card"]["group"] == "debt"
    assert rows["Checking"]["source"] == "statement"
    assert cur(result, "USD")["total_minor"] == 100000 - 5000 + 30000000 + 7000 + 2000


def test_currencies_are_never_summed_together(books):
    result = reports.net_worth(books, as_of="2026-02-28")
    assert [c["currency"] for c in result["currencies"]] == ["JPY", "USD"]
    jpy = cur(result, "JPY")
    assert jpy["total_minor"] == 50000
    assert jpy["groups"] == [{"group": "liquid", "subtotal_minor": 50000, "account_count": 1}]
    # Before the yen account has a balance, there is no JPY entry at all.
    assert [c["currency"] for c in reports.net_worth(books, as_of="2026-01-31")[
        "currencies"]] == ["USD"]


def test_a_closed_account_counts_before_and_not_from_its_close_date(books):
    assert "Old" in by_name(reports.net_worth(books, as_of="2026-02-14"))
    assert by_name(reports.net_worth(books, as_of="2026-02-14"))["Old"]["balance_minor"] == 7000
    for as_of in ("2026-02-15", "2026-02-28"):
        assert "Old" not in by_name(reports.net_worth(books, as_of=as_of))


def test_owner_filter_uses_the_owner_on_each_date(books):
    jan = reports.net_worth(books, as_of="2026-01-31", owner="Alex")
    assert [a["account"] for a in jan["accounts"]] == ["Alex savings"]
    feb = reports.net_worth(books, as_of="2026-02-28", owner="Alex")
    assert [a["account"] for a in feb["accounts"]] == ["Alex savings", "Checking"]
    assert cur(feb, "USD")["total_minor"] == 122000 and feb["owner"] == "Alex"
    primary = reports.net_worth(books, as_of="2026-01-31", owner="Primary")
    assert "Checking" in by_name(primary)
    assert "Checking" not in by_name(reports.net_worth(books, as_of="2026-02-28",
                                                       owner="Primary"))


def test_household_total_includes_only_the_named_owners(books):
    result = reports.net_worth(books, as_of="2026-02-28", household=["Primary"])
    rows = by_name(result)
    assert rows["Checking"]["household"] is False and rows["House"]["household"] is True
    usd = cur(result, "USD")
    assert usd["total_minor"] == -6000 + 30000000
    assert usd["groups"] == [
        {"group": "debt", "subtotal_minor": -6000, "account_count": 1},
        {"group": "property", "subtotal_minor": 30000000, "account_count": 1}]
    assert usd["outside_household"] == [{"owner": "Alex", "subtotal_minor": 122000}]
    assert usd["outside_household_minor"] == 122000
    assert result["household"] == ["Primary"]
    both = reports.net_worth(books, as_of="2026-02-28", household=["Primary", "Alex"])
    assert cur(both, "USD")["total_minor"] == 30116000 and both["household"] == [
        "Alex", "Primary"]
    assert all(a["household"] for a in reports.net_worth(books, as_of="2026-02-28")[
        "accounts"])


def test_series_by_month_and_quarter_ends_at_as_of(books):
    month = reports.net_worth(books, as_of="2026-02-28", every="month")
    assert [p["as_of"] for p in month["series"]] == ["2026-01-31", "2026-02-28"]
    assert cur(month, "USD", month["series"][0])["total_minor"] == 30104000
    assert month["series"][-1]["currencies"] == month["currencies"]
    assert "accounts" not in month["series"][0]
    quarter = reports.net_worth(books, as_of="2026-02-28", every="quarter")
    assert [p["as_of"] for p in quarter["series"]] == ["2026-02-28"]
    quarter = reports.net_worth(books, as_of="2026-02-28", every="quarter",
                                from_date="2025-11-01")
    assert [p["as_of"] for p in quarter["series"]] == ["2025-12-31", "2026-02-28"]
    assert quarter["series"][0]["currencies"] == []
    month = reports.net_worth(books, as_of="2026-02-20", every="month",
                              from_date="2025-12-15")
    assert [p["as_of"] for p in month["series"]] == ["2025-12-31", "2026-01-31", "2026-02-20"]


def test_series_without_every_is_the_in_scope_snapshot_dates(books):
    result = reports.net_worth(books, as_of="2026-02-28")
    assert [p["as_of"] for p in result["series"]] == [
        "2026-01-15", "2026-01-31", "2026-02-10", "2026-02-28"]
    result = reports.net_worth(books, as_of="2026-02-28", from_date="2026-02-01")
    assert [p["as_of"] for p in result["series"]] == ["2026-02-10", "2026-02-28"]
    result = reports.net_worth(books, as_of="2026-02-28", owner="Alex")
    assert [p["as_of"] for p in result["series"]] == ["2026-01-31", "2026-02-28"]


def test_an_empty_book_has_an_empty_report(conn):
    result = reports.net_worth(conn, as_of="2026-01-31", every="month")
    assert (result["accounts"], result["currencies"], result["series"]) == ([], [], [])


@pytest.mark.parametrize("kwargs, match", [
    ({"every": "week"}, "every"),
    ({"as_of": "2026-02-30"}, "date"),
    ({"from_date": "2026-03-01"}, "after"),
    ({"owner": "Nobody"}, "no owner named 'Nobody'"),
    ({"household": ["Nobody"]}, "no owner named 'Nobody'"),
    ({"household": []}, "household"),
])
def test_bad_arguments_are_refused(books, kwargs, match):
    with pytest.raises(ValueError, match=match):
        reports.net_worth(books, **{"as_of": "2026-02-28", **kwargs})


def test_the_report_writes_nothing(books):
    before = books.total_changes
    reports.net_worth(books, as_of="2026-02-28", every="month", household=["Primary"])
    assert books.total_changes == before


# --- CLI ------------------------------------------------------------------------------------

def test_cli_json_equals_the_engine(books, capsys, db_path):
    rc, out, _ = run(capsys, "--db", db_path, "report", "net-worth", "--as-of", "2026-02-28",
                     "--every", "month", "--household", "Primary", "Alex", "--json")
    assert rc == 0
    assert json.loads(out) == reports.net_worth(books, as_of="2026-02-28", every="month",
                                                household=["Primary", "Alex"])


def test_cli_text(books, capsys, db_path):
    rc, out, _ = run(capsys, "--db", db_path, "report", "net-worth", "--as-of", "2026-02-28",
                     "--household", "Primary")
    lines = out.splitlines()
    assert rc == 0 and lines[0] == "net worth as of 2026-02-28, household Primary"
    assert "USD  total 299940.00" in lines
    assert "  property  300000.00  (1 account(s))" in lines
    assert any("House" in line and "snapshot 2026-01-15 (manual, 44 days)" in line
               for line in lines)
    assert any("Checking" in line and "(outside household)" in line for line in lines)
    assert any("Empty" in line and "no balance on or before 2026-02-28" in line
               for line in lines)
    assert "  outside household: Alex  1220.00" in lines
    assert any(line.startswith("note: ") for line in lines)
    rc, out, _ = run(capsys, "--db", db_path, "report", "net-worth", "--as-of", "2026-02-28",
                     "--owner", "Alex", "--every", "quarter")
    assert out.splitlines()[0] == "net worth as of 2026-02-28, owner Alex"
    assert "  2026-02-28  USD  1220.00" in out.splitlines()


def test_cli_sanitizes_hostile_names(conn, capsys, db_path):
    conn.execute("INSERT INTO account (owner_id, name, type, account_group, created_at) "
                 "VALUES (1, 'Evil\x1b[2J', 'checking', 'gr\x1b]0;x\x07oup', ?)", (NOW,))
    snap(conn, 1, "2026-01-31", 100)
    conn.commit()
    rc, out, _ = run(capsys, "--db", db_path, "report", "net-worth", "--as-of", "2026-01-31")
    assert rc == 0 and "\x1b" not in out and "\x07" not in out and "Evil" in out


def test_cli_refuses_bad_options(books, capsys, db_path):
    with pytest.raises(SystemExit) as info:
        cli.main(["--db", str(db_path), "report", "net-worth", "--every", "week"])
    assert info.value.code == 2
    assert "invalid choice: 'week'" in capsys.readouterr().err
    rc, _, err = run(capsys, "--db", db_path, "report", "net-worth", "--as-of", "2026-02-28",
                     "--from", "2026-03-01")
    assert rc == 1 and err.startswith("error: ")


# --- MCP ------------------------------------------------------------------------------------

def test_mcp_tool_equals_the_engine_on_a_read_only_connection(books, db_path, monkeypatch):
    monkeypatch.setenv("PF_DB", str(db_path))
    conn = mcp_server._connect()
    try:
        assert mcp_server.report_net_worth(conn, "2026-02-28", "month", None, None,
                                           ["Primary"]) == reports.net_worth(
            books, as_of="2026-02-28", every="month", household=["Primary"])
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM balance_snapshot")
        with pytest.raises(mcp_server.ToolError, match="every"):
            mcp_server.report_net_worth(conn, every="week")
    finally:
        conn.close()


def test_mcp_tool_is_registered_read_only():
    pytest.importorskip("mcp.server.fastmcp")
    import asyncio

    tools = {t.name: t for t in asyncio.run(mcp_server.build_server().list_tools())}
    assert tools["report_net_worth"].annotations.readOnlyHint is True
    assert "report_net_worth" in mcp_server.READ_ONLY_TOOLS



# --- staleness ------------------------------------------------------------------------------

def test_stale_default_is_45_days(conn):
    accounts.add_account(conn, name="Young", type="checking")
    accounts.add_account(conn, name="Old", type="checking")
    accounts.add_account(conn, name="None", type="checking")
    snap(conn, 1, "2026-01-16", 100)   # 44 days before 2026-03-01
    snap(conn, 2, "2026-01-14", 100)   # 46 days before
    conn.commit()
    result = reports.net_worth(conn, as_of="2026-03-01")
    rows = by_name(result)
    assert reports.STALE_DAYS == 45 and result["stale_days"] == 45
    assert (rows["Young"]["age_days"], rows["Young"]["stale"]) == (44, False)
    assert (rows["Old"]["age_days"], rows["Old"]["stale"]) == (46, True)
    assert rows["None"]["stale"] is False
    exact = by_name(reports.net_worth(conn, as_of="2026-03-02", stale_days=46))
    assert exact["Young"]["stale"] is False and exact["Old"]["stale"] is True


def test_stale_days_zero_flags_any_balance_older_than_the_report_date(conn):
    accounts.add_account(conn, name="Today", type="checking")
    accounts.add_account(conn, name="Yesterday", type="checking")
    snap(conn, 1, "2026-03-01", 100)
    snap(conn, 2, "2026-02-28", 100)
    conn.commit()
    rows = by_name(reports.net_worth(conn, as_of="2026-03-01", stale_days=0))
    assert rows["Today"]["stale"] is False and rows["Yesterday"]["stale"] is True


@pytest.mark.parametrize("value", [-1, True, "5", 1.5])
def test_bad_stale_days_is_refused(books, value):
    with pytest.raises(ValueError, match="stale days"):
        reports.net_worth(books, as_of="2026-02-28", stale_days=value)


def test_cli_stale_days(books, capsys, db_path):
    rc, out, _ = run(capsys, "--db", db_path, "report", "net-worth", "--as-of", "2026-02-28",
                     "--json")
    assert rc == 0 and by_name(json.loads(out))["House"]["stale"] is False
    rc, out, _ = run(capsys, "--db", db_path, "report", "net-worth", "--as-of", "2026-02-28",
                     "--stale-days", "10", "--json")
    assert rc == 0 and by_name(json.loads(out))["House"]["stale"] is True
    rc, out, _ = run(capsys, "--db", db_path, "report", "net-worth", "--as-of", "2026-02-28",
                     "--stale-days", "10")
    assert rc == 0
    assert any("House" in line and line.endswith("  stale") for line in out.splitlines())
    assert not any("Checking" in line and line.endswith("stale") for line in out.splitlines())
    rc, _, err = run(capsys, "--db", db_path, "report", "net-worth", "--stale-days", "-1")
    assert rc == 1 and err.startswith("error: ") and "stale days" in err


def test_mcp_stale_days(books, db_path, monkeypatch):
    monkeypatch.setenv("PF_DB", str(db_path))
    conn = mcp_server._connect()
    try:
        got = mcp_server.report_net_worth(conn, "2026-02-28", stale_days=10)
        assert got == reports.net_worth(books, as_of="2026-02-28", stale_days=10)
        assert by_name(got)["House"]["stale"] is True and got["stale_days"] == 10
        with pytest.raises(mcp_server.ToolError, match="stale days"):
            mcp_server.report_net_worth(conn, "2026-02-28", stale_days=-1)
    finally:
        conn.close()


# --- reconciliation -------------------------------------------------------------------------

def txn_row(conn, account_id, posted_on, minor, currency="USD"):
    return conn.execute(
        "INSERT INTO txn (account_id, posted_on, amount_minor, currency, payee, dedup_key, "
        "created_at) VALUES (?, ?, ?, ?, 'Synthetic payee', ?, ?)",
        (account_id, posted_on, minor, currency, f"k{account_id}{posted_on}{minor}",
         NOW)).lastrowid


@pytest.fixture()
def ledger_books(conn):
    """Checking (1) matches; Savings (2) misses a transaction; Broker (3) is an investment."""
    accounts.add_owner(conn, name="Alex")
    accounts.add_account(conn, name="Checking", type="checking")             # 1
    accounts.add_account(conn, name="Savings", type="savings")               # 2
    accounts.add_account(conn, name="Broker", type="investment")             # 3
    accounts.add_account(conn, name="Pension", type="retirement")            # 4
    accounts.add_account(conn, name="House", type="other", valuation_only=True)  # 5
    accounts.add_account(conn, name="Quiet", type="savings")                 # 6
    accounts.add_account(conn, name="Alex cash", type="cash", owner="Alex")  # 7
    accounts.add_account(conn, name="Shut", type="checking", closed_on="2026-03-15")  # 8
    snap(conn, 1, "2026-01-31", 10000)
    snap(conn, 1, "2026-02-28", 12000)
    txn_row(conn, 1, "2026-01-31", -999)        # on d1: outside the window
    txn_row(conn, 1, "2026-02-10", 3000)
    txn_row(conn, 1, "2026-02-28", -1000)       # on d2: inside the window
    snap(conn, 2, "2026-01-31", 5000)
    snap(conn, 2, "2026-02-28", 4000)
    txn_row(conn, 2, "2026-02-05", -700)        # 300 unexplained
    for aid in (3, 4):
        snap(conn, aid, "2026-01-31", 100000)
        snap(conn, aid, "2026-02-28", 110000)
        txn_row(conn, aid, "2026-02-15", 500)
    snap(conn, 5, "2026-01-31", 300000)
    snap(conn, 5, "2026-02-28", 310000)
    snap(conn, 6, "2026-01-31", 100)
    snap(conn, 6, "2026-02-28", 200)            # no transactions: not listed
    snap(conn, 7, "2026-01-31", 100)
    snap(conn, 7, "2026-02-28", 100)
    txn_row(conn, 7, "2026-02-01", 50)
    snap(conn, 8, "2026-01-31", 100)
    snap(conn, 8, "2026-02-28", 100)
    txn_row(conn, 8, "2026-02-01", 50)
    conn.commit()
    return conn


def recon(result):
    return {(r["account"], r["from_as_of"], r["to_as_of"]): r for r in result["reconciliation"]}


def test_reconciliation_lists_only_unexplained_pairs(ledger_books):
    result = reports.net_worth(ledger_books, as_of="2026-03-01")
    assert sorted(recon(result)) == [("Alex cash", "2026-01-31", "2026-02-28"),
                                     ("Savings", "2026-01-31", "2026-02-28"),
                                     ("Shut", "2026-01-31", "2026-02-28")]
    assert recon(result)[("Savings", "2026-01-31", "2026-02-28")] == {
        "account_id": 2, "account": "Savings", "currency": "USD",
        "from_as_of": "2026-01-31", "from_minor": 5000, "from_source": "manual",
        "to_as_of": "2026-02-28", "to_minor": 4000, "to_source": "manual",
        "balance_change_minor": -1000, "txn_count": 1, "txn_total_minor": -700,
        "difference_minor": -300}
    assert [r["account"] for r in result["reconciliation"]] == ["Alex cash", "Savings", "Shut"]


def test_reconciliation_window_is_after_d1_up_to_and_including_d2(ledger_books):
    # Checking: 10000 + 3000 - 1000 = 12000 matches only when the d1 txn is excluded and the
    # d2 txn is included.
    assert "Checking" not in {r["account"] for r in reports.net_worth(
        ledger_books, as_of="2026-03-01")["reconciliation"]}
    txn_row(ledger_books, 1, "2026-02-28", 1)
    ledger_books.commit()
    entry = recon(reports.net_worth(ledger_books, as_of="2026-03-01"))[
        ("Checking", "2026-01-31", "2026-02-28")]
    assert (entry["txn_count"], entry["txn_total_minor"], entry["difference_minor"]) == (
        3, 2001, -1)


def test_reconciliation_counts_linked_transfer_legs(ledger_books):
    out = txn_row(ledger_books, 1, "2026-02-12", -2500)
    into = txn_row(ledger_books, 2, "2026-02-12", 2500)
    ledger_books.execute("INSERT INTO transfer_link (out_txn_id, in_txn_id, created_at) "
                         "VALUES (?, ?, ?)", (out, into, NOW))
    ledger_books.commit()
    rows = recon(reports.net_worth(ledger_books, as_of="2026-03-01"))
    checking = rows[("Checking", "2026-01-31", "2026-02-28")]
    assert (checking["txn_count"], checking["txn_total_minor"]) == (3, -500)
    savings = rows[("Savings", "2026-01-31", "2026-02-28")]
    assert (savings["txn_total_minor"], savings["difference_minor"]) == (1800, -2800)


def test_reconciliation_skips_market_valued_accounts(ledger_books):
    names = {r["account"] for r in reports.net_worth(
        ledger_books, as_of="2026-03-01")["reconciliation"]}
    assert not names & {"Broker", "Pension", "House", "Quiet"}


def test_reconciliation_from_date_and_as_of_bound_the_pairs(ledger_books):
    snap(ledger_books, 2, "2026-03-31", 4000)
    txn_row(ledger_books, 2, "2026-03-10", 25)
    ledger_books.commit()
    pairs = set(recon(reports.net_worth(ledger_books, as_of="2026-03-31")))
    assert {("Savings", "2026-01-31", "2026-02-28"),
            ("Savings", "2026-02-28", "2026-03-31")} <= pairs
    # A pair whose second date is after as_of is not used.
    pairs = set(recon(reports.net_worth(ledger_books, as_of="2026-03-30")))
    assert ("Savings", "2026-02-28", "2026-03-31") not in pairs
    # from_date drops pairs whose first date is before it.
    pairs = set(recon(reports.net_worth(ledger_books, as_of="2026-03-31",
                                        from_date="2026-02-01")))
    assert ("Savings", "2026-01-31", "2026-02-28") not in pairs
    assert ("Savings", "2026-02-28", "2026-03-31") in pairs


def test_reconciliation_uses_the_same_date_precedence_winner(ledger_books):
    # A statement balance on d2 wins over the manual one and explains the transactions.
    snap(ledger_books, 2, "2026-02-28", 4300, "statement")
    ledger_books.commit()
    result = reports.net_worth(ledger_books, as_of="2026-03-01")
    assert "Savings" not in {r["account"] for r in result["reconciliation"]}
    snap(ledger_books, 1, "2026-02-28", 1, "backfill")   # loses to the manual balance
    ledger_books.commit()
    assert "Checking" not in {r["account"] for r in reports.net_worth(
        ledger_books, as_of="2026-03-01")["reconciliation"]}


def test_reconciliation_follows_the_owner_and_closed_scope(ledger_books):
    alex = reports.net_worth(ledger_books, as_of="2026-03-01", owner="Alex")
    assert [r["account"] for r in alex["reconciliation"]] == ["Alex cash"]
    later = reports.net_worth(ledger_books, as_of="2026-03-15")
    assert "Shut" not in {r["account"] for r in later["reconciliation"]}


def test_cli_text_shows_the_reconciliation(ledger_books, capsys, db_path):
    rc, out, _ = run(capsys, "--db", db_path, "report", "net-worth", "--as-of", "2026-03-01")
    lines = out.splitlines()
    assert rc == 0
    assert "reconciliation (balances that transactions do not explain):" in lines
    assert ("  Savings  2026-01-31 -> 2026-02-28  balance change -10.00  transactions "
            "-7.00 (1)  difference -3.00 USD") in lines
    rc, out, _ = run(capsys, "--db", db_path, "report", "net-worth", "--as-of", "2026-03-01",
                     "--json")
    assert json.loads(out) == reports.net_worth(ledger_books, as_of="2026-03-01")


def test_reconciliation_writes_nothing(ledger_books):
    before = ledger_books.total_changes
    reports.net_worth(ledger_books, as_of="2026-03-01")
    assert ledger_books.total_changes == before


# --- reconciliation: boundary explanations --------------------------------------------------

RECON_KEYS = {"account_id", "account", "currency", "from_as_of", "from_minor", "from_source",
              "to_as_of", "to_minor", "to_source", "balance_change_minor", "txn_count",
              "txn_total_minor", "difference_minor"}


def batch(conn, account_id, tag):
    return conn.execute("INSERT INTO import_batch (source_sha256, format, imported_at, "
                        "account_id) VALUES (?, 'extraction', ?, ?)",
                        (f"b{account_id}{tag}".ljust(64, "0"), NOW, account_id)).lastrowid


def batch_txn(conn, account_id, posted_on, minor, batch_id):
    return conn.execute(
        "INSERT INTO txn (account_id, posted_on, amount_minor, currency, payee, dedup_key, "
        "import_batch_id, created_at) VALUES (?, ?, ?, 'USD', 'Synthetic payee', ?, ?, ?)",
        (account_id, posted_on, minor, f"b{batch_id}{account_id}{posted_on}{minor}", batch_id,
         NOW)).lastrowid


def statement(conn, account_id, as_of, minor, batch_id):
    conn.execute("INSERT INTO balance_snapshot (account_id, as_of, balance_minor, source, "
                 "import_batch_id, created_at) VALUES (?, ?, ?, 'statement', ?, ?)",
                 (account_id, as_of, minor, batch_id, NOW))


def part(boundary, counted, *rows):
    return {"boundary_as_of": boundary, "counted": counted,
            "rows": [{"txn_id": t, "posted_on": p, "amount_minor": m} for t, p, m in rows]}


def four_statements(conn):
    """Card (1): four statements, each later one with a purchase dated two days before the
    previous closing date, on a day that also carries a row of the previous statement. Each
    batch sums exactly to its statement's balance change."""
    accounts.add_account(conn, name="Card", type="checking")
    b = [batch(conn, 1, f"s{n}") for n in range(1, 5)]
    batch_txn(conn, 1, "2026-01-29", -1000, b[0])
    stray2 = batch_txn(conn, 1, "2026-01-29", -37, b[1])   # S2's, dated before S1 closed
    batch_txn(conn, 1, "2026-02-15", -2000, b[1])
    batch_txn(conn, 1, "2026-02-26", -500, b[1])
    stray3 = batch_txn(conn, 1, "2026-02-26", -41, b[2])   # S3's, dated before S2 closed
    batch_txn(conn, 1, "2026-03-15", -3000, b[2])
    batch_txn(conn, 1, "2026-03-29", -700, b[2])
    stray4 = batch_txn(conn, 1, "2026-03-29", -43, b[3])   # S4's, dated before S3 closed
    batch_txn(conn, 1, "2026-04-15", -4000, b[3])
    statement(conn, 1, "2026-01-31", 10000, b[0])
    statement(conn, 1, "2026-02-28", 10000 - 37 - 2000 - 500, b[1])
    statement(conn, 1, "2026-03-31", 7463 - 41 - 3000 - 700, b[2])
    statement(conn, 1, "2026-04-30", 3722 - 43 - 4000, b[3])
    conn.commit()
    return {"s2": (stray2, "2026-01-29", -37), "s3": (stray3, "2026-02-26", -41),
            "s4": (stray4, "2026-03-29", -43)}


def test_boundary_rows_at_both_ends_of_a_pair_are_explained(conn):
    stray = four_statements(conn)
    rows = recon(reports.net_worth(conn, as_of="2026-04-30"))
    assert sorted(rows) == [("Card", "2026-01-31", "2026-02-28"),
                            ("Card", "2026-02-28", "2026-03-31"),
                            ("Card", "2026-03-31", "2026-04-30")]
    first = rows[("Card", "2026-01-31", "2026-02-28")]
    assert first["difference_minor"] == 4
    assert first.get("explained_by") == [part("2026-01-31", False, stray["s2"]),
                                         part("2026-02-28", True, stray["s3"])]
    assert rows[("Card", "2026-02-28", "2026-03-31")].get("explained_by") == [
        part("2026-02-28", False, stray["s3"]), part("2026-03-31", True, stray["s4"])]
    assert rows[("Card", "2026-03-31", "2026-04-30")].get("explained_by") == [
        part("2026-03-31", False, stray["s4"])]


def test_a_stray_row_at_one_boundary_explains_the_pair(ledger_books):
    accounts.add_account(ledger_books, name="Stray", type="checking")       # 9
    b1, b2 = batch(ledger_books, 9, "s1"), batch(ledger_books, 9, "s2")
    batch_txn(ledger_books, 9, "2026-01-20", -100, b1)
    stray = batch_txn(ledger_books, 9, "2026-01-30", -59, b2)   # 1 day before S1 closed
    batch_txn(ledger_books, 9, "2026-02-10", -1000, b2)
    statement(ledger_books, 9, "2026-01-31", 5000, b1)
    statement(ledger_books, 9, "2026-02-28", 5000 - 59 - 1000, b2)
    ledger_books.commit()
    rows = recon(reports.net_worth(ledger_books, as_of="2026-03-01"))
    assert rows[("Stray", "2026-01-31", "2026-02-28")].get("explained_by") == [
        part("2026-01-31", False, (stray, "2026-01-30", -59))]
    assert "Checking" not in {account for account, _, _ in rows}


def test_a_balance_that_lags_its_newest_posting_day_is_explained(conn):
    accounts.add_account(conn, name="Download", type="checking")
    snap(conn, 1, "2026-02-01", 1000)
    txn_row(conn, 1, "2026-02-10", -200)
    late = [txn_row(conn, 1, "2026-02-20", -30), txn_row(conn, 1, "2026-02-20", -45)]
    snap(conn, 1, "2026-02-21", 800)    # stamped a day later, without 2026-02-20's rows
    conn.commit()
    entry = recon(reports.net_worth(conn, as_of="2026-02-21"))[
        ("Download", "2026-02-01", "2026-02-21")]
    assert entry["difference_minor"] == 75
    assert entry.get("explained_by") == [part("2026-02-21", True,
                                              (late[0], "2026-02-20", -30),
                                              (late[1], "2026-02-20", -45))]


def test_a_genuinely_missing_row_has_no_explanation(ledger_books):
    accounts.add_account(ledger_books, name="Missing", type="checking")     # 9
    snap(ledger_books, 9, "2026-01-31", 1000)
    snap(ledger_books, 9, "2026-02-28", -530)    # a -1000 row is missing
    for posted_on, minor in (("2026-01-30", -11), ("2026-02-01", -13), ("2026-02-15", -500),
                             ("2026-02-27", -17), ("2026-03-01", -19)):
        txn_row(ledger_books, 9, posted_on, minor)
    ledger_books.commit()
    rows = recon(reports.net_worth(ledger_books, as_of="2026-03-01"))
    missing = rows[("Missing", "2026-01-31", "2026-02-28")]
    assert missing["difference_minor"] == -1000 and "explained_by" not in missing
    assert "explained_by" not in rows[("Savings", "2026-01-31", "2026-02-28")]


def test_an_ambiguous_two_boundary_match_has_no_explanation(conn):
    ids = {}
    for aid, name, with_late in ((1, "Ambiguous", True), (2, "Unique", False)):
        accounts.add_account(conn, name=name, type="checking")
        snap(conn, aid, "2026-01-31", 1000)
        snap(conn, aid, "2026-02-28", 887)
        for posted_on, minor in (("2026-01-30", -5), ("2026-02-02", -8), ("2026-02-15", -100),
                                 ("2026-02-27", -10)) + ((("2026-03-01", -3),) if with_late
                                                         else ()):
            ids[(aid, posted_on)] = txn_row(conn, aid, posted_on, minor)
    conn.commit()
    rows = recon(reports.net_worth(conn, as_of="2026-03-01"))
    # -5 (before d1) + -10 (before d2) and -8 (after d1) + -3 (after d2) both make D = 5.
    ambiguous = rows[("Ambiguous", "2026-01-31", "2026-02-28")]
    assert ambiguous["difference_minor"] == 5 and "explained_by" not in ambiguous
    assert rows[("Unique", "2026-01-31", "2026-02-28")].get("explained_by") == [
        part("2026-01-31", False, (ids[(2, "2026-01-30")], "2026-01-30", -5)),
        part("2026-02-28", True, (ids[(2, "2026-02-27")], "2026-02-27", -10))]


def test_rows_more_than_three_days_from_a_boundary_never_explain(conn):
    for aid, name, posted_on in ((1, "Four days", "2026-02-24"), (2, "Three days", "2026-02-25")):
        accounts.add_account(conn, name=name, type="checking")
        snap(conn, aid, "2026-01-31", 1000)
        snap(conn, aid, "2026-02-28", 900)
        txn_row(conn, aid, "2026-02-10", -100)
        txn_row(conn, aid, posted_on, -40)
    conn.commit()
    rows = recon(reports.net_worth(conn, as_of="2026-03-01"))
    assert reports._BOUNDARY_DAYS == 3
    assert "explained_by" not in rows[("Four days", "2026-01-31", "2026-02-28")]
    three = rows[("Three days", "2026-01-31", "2026-02-28")].get("explained_by") or []
    assert [(p["boundary_as_of"], p["counted"], [r["posted_on"] for r in p["rows"]])
            for p in three] == [("2026-02-28", True, ["2026-02-25"])]


def test_overlapping_boundary_windows_never_count_a_row_twice(conn):
    accounts.add_account(conn, name="Short", type="checking")
    snap(conn, 1, "2026-02-01", 1000)
    snap(conn, 1, "2026-02-05", 1025)
    txn_row(conn, 1, "2026-02-03", -25)    # near both dates; D = 50 = twice its contribution
    conn.commit()
    entry = recon(reports.net_worth(conn, as_of="2026-02-05"))[
        ("Short", "2026-02-01", "2026-02-05")]
    assert entry["difference_minor"] == 50 and "explained_by" not in entry


def test_a_side_never_crosses_the_other_balance_date(conn):
    accounts.add_account(conn, name="Daily", type="checking")
    snap(conn, 1, "2026-02-01", 100)
    snap(conn, 1, "2026-02-02", 84)
    txn_row(conn, 1, "2026-02-02", -7)
    late = txn_row(conn, 1, "2026-02-03", -9)    # after d2: in the balance, not counted
    conn.commit()
    entry = recon(reports.net_worth(conn, as_of="2026-02-03"))[
        ("Daily", "2026-02-01", "2026-02-02")]
    assert entry["difference_minor"] == -9
    assert entry.get("explained_by") == [part("2026-02-02", False, (late, "2026-02-03", -9))]


def test_unexplained_pairs_keep_their_exact_keys(ledger_books):
    rows = recon(reports.net_worth(ledger_books, as_of="2026-03-01"))
    assert set(rows[("Savings", "2026-01-31", "2026-02-28")]) == RECON_KEYS
    alex = rows[("Alex cash", "2026-01-31", "2026-02-28")]
    assert set(alex) == RECON_KEYS | {"explained_by"}
    txn_id = ledger_books.execute("SELECT txn_id FROM txn WHERE account_id = 7").fetchone()[0]
    assert alex["explained_by"] == [part("2026-01-31", True, (txn_id, "2026-02-01", 50))]


def test_explanation_is_deterministic(conn):
    accounts.add_account(conn, name="Both", type="checking")
    snap(conn, 1, "2026-01-31", 1000)
    snap(conn, 1, "2026-02-28", 880)
    first = txn_row(conn, 1, "2026-02-01", -20)
    txn_row(conn, 1, "2026-02-10", -100)
    txn_row(conn, 1, "2026-02-27", -20)
    conn.commit()
    result = reports.net_worth(conn, as_of="2026-03-01")
    entry = recon(result)[("Both", "2026-01-31", "2026-02-28")]
    assert entry.get("explained_by") == [part("2026-01-31", True, (first, "2026-02-01", -20))]
    assert reports.net_worth(conn, as_of="2026-03-01") == result


def test_cli_text_shows_the_boundary_explanation(conn, capsys, db_path):
    stray = four_statements(conn)
    rc, out, _ = run(capsys, "--db", db_path, "report", "net-worth", "--as-of", "2026-04-30")
    lines = out.splitlines()
    assert rc == 0
    pair = ("  Card  2026-01-31 -> 2026-02-28  balance change -25.37  transactions -25.41 (3)  "
            "difference 0.04 USD")
    i = lines.index(pair)
    assert lines[i + 1:i + 3] == [
        f"    may be timing near 2026-01-31, in the balances, not counted here: "
        f"2026-01-29 -0.37 (txn {stray['s2'][0]})",
        f"    may be timing near 2026-02-28, counted here, not in the balances: "
        f"2026-02-26 -0.41 (txn {stray['s3'][0]})"]
    rc, out, _ = run(capsys, "--db", db_path, "report", "net-worth", "--as-of", "2026-04-30",
                     "--json")
    assert json.loads(out) == reports.net_worth(conn, as_of="2026-04-30")
    assert "explained_by" in json.loads(out)["reconciliation"][0]


def test_mcp_tool_reports_the_boundary_explanation(conn, db_path, monkeypatch):
    four_statements(conn)
    monkeypatch.setenv("PF_DB", str(db_path))
    ro = mcp_server._connect()
    try:
        got = mcp_server.report_net_worth(ro, "2026-04-30")
        assert got == reports.net_worth(conn, as_of="2026-04-30")
        assert all("explained_by" in r for r in got["reconciliation"])
    finally:
        ro.close()

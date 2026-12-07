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


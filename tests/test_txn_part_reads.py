"""Reports and filters read a transaction's parts (#104): spending by part category and kind,
cash flow by part sign, effective tags (the part's own plus the transaction's), the parts note,
transaction-level filters and exclusions, `txn list` / `txn count` part filters,
`matched_parts`, `--has-parts` / MCP `has_parts`, and byte-identical output with no parts.

Every name, payee, label and amount here is invented; digit runs are obviously fake.
"""

import asyncio
import json

import pytest
from test_category import NOW, _setup, _txn, run

from personalfinance import accounts, categories, db, ledger, mcp_server, reports, tags, transfers

# The market run (#2, -50.00): groceries and coffee beans, the coffee part tagged.
MARKET = {"parts": [
    {"amount": "-42.00", "category": "Food:Groceries", "label": "weekly groceries"},
    {"amount": "-8.00", "category": "Food:Coffee", "label": "coffee beans", "tags": ["gift"]},
]}
# The net salary (#3, +1500.00): gross pay in, tax and a deduction out.
SALARY = {"parts": [
    {"amount": "1800.00", "category": "Income:Salary", "label": "gross pay"},
    {"amount": "-250.00", "category": "Food", "label": "income tax withheld"},
    {"amount": "-50.00", "category": "Food:Groceries", "label": "canteen deduction"},
]}
# The uncategorized outflows of `_setup` that no test here itemizes: #1, #4, #6.
UNCAT_REST = 450 + 300 + 999


@pytest.fixture()
def books(conn):
    _setup(conn)
    categories.add_category(conn, name="Moves", kind="transfer")
    for name in ("gift", "trip", "HSA"):
        tags.add_tag(conn, name=name)
    return conn


def _split(conn, txn_id, *parts):
    """Itemize ``txn_id`` into ``(amount, category[, tags])`` parts."""
    return ledger.split_txn(conn, txn_id=txn_id, submission={"parts": [
        {"amount": p[0], "category": p[1], **({"tags": p[2]} if len(p) > 2 else {})}
        for p in parts]})


def _usd(result):
    return next(g for g in result["currencies"] if g["currency"] == "USD")


def _spend(conn, **kw):
    """``({label: (spend_minor, txn_count)}, total_minor)`` of USD spending."""
    usd = _usd(reports.spending(conn, **kw))
    key = "tag" if kw.get("by") == "tag" else "category"
    return {r[key]: (r["spend_minor"], r["txn_count"]) for r in usd["rows"]}, usd["total_minor"]


# --- spending -------------------------------------------------------------------------------

def test_spending_moves_amount_between_categories_total_unchanged(books):
    ledger.set_txn_category(books, txn_ids=[2], category="Food")
    rows, total = _spend(books)
    assert rows == {"Food": (5000, 1), "(uncategorized)": (UNCAT_REST, 3)}
    ledger.split_txn(books, txn_id=2, submission=MARKET)
    after, after_total = _spend(books)
    assert after == {"Food:Groceries": (4200, 1), "Food:Coffee": (800, 1),
                     "(uncategorized)": (UNCAT_REST, 3)}
    assert after_total == total == 5000 + UNCAT_REST


def test_spending_excludes_income_and_transfer_kind_parts(books):
    _, total = _spend(books)
    assert total == 5000 + UNCAT_REST
    _split(books, 2, ("-30.00", "Food:Groceries"), ("-5.00", "Income:Salary"),
           ("-15.00", "Moves"))
    rows, after = _spend(books)
    assert rows == {"Food:Groceries": (3000, 1), "(uncategorized)": (UNCAT_REST, 3)}
    assert after == total - 500 - 1500


def test_spending_refund_part_reduces_its_category(books):
    _split(books, 2, ("-60.00", "Food:Groceries"), ("10.00", "Food:Coffee"))
    rows, total = _spend(books)
    assert rows["Food:Groceries"] == (6000, 1) and rows["Food:Coffee"] == (-1000, 1)
    assert total == 5000 + UNCAT_REST


def test_spending_txn_count_counts_transactions_once(books):
    _split(books, 2, ("-20.00", "Food:Groceries"), ("-30.00", "Food:Groceries"))
    rows, _ = _spend(books)
    assert rows["Food:Groceries"] == (5000, 1)


# --- cash flow ------------------------------------------------------------------------------

def test_cashflow_net_unchanged_by_itemizing_and_classified_by_part_sign(books):
    accounts.add_account(books, name="Euro", type="savings", currency="EUR")
    eur = _txn(books, 3, "2026-02-02", "e1", -2000)
    books.execute("UPDATE txn SET currency = 'EUR' WHERE txn_id = ?", (eur,))
    books.commit()

    def months():
        return {(g["currency"], m["month"]): m
                for g in reports.cashflow(books)["currencies"] for m in g["months"]}

    before = months()
    ledger.split_txn(books, txn_id=3, submission=SALARY)
    _split(books, eur, ("-25.00", "Food"), ("5.00", "Food:Coffee"))
    after = months()
    assert {k: m["net_minor"] for k, m in after.items()} == {
        k: m["net_minor"] for k, m in before.items()}
    jan, jan0 = after[("USD", "2026-01")], before[("USD", "2026-01")]
    assert jan["income_minor"] == jan0["income_minor"] - 150000 + 180000
    assert jan["expenses_minor"] == jan0["expenses_minor"] - 25000 - 5000
    feb = after[("EUR", "2026-02")]
    assert (feb["income_minor"], feb["expenses_minor"]) == (500, -2500)


def test_cashflow_counts_transfer_kind_parts_only_in_the_transfer_figures(books):
    def january():
        (month,) = _usd(reports.cashflow(books, month="2026-01"))["months"]
        return tuple(month.get(key) for key in (
            "income_minor", "expenses_minor", "net_minor", "transfers_in_minor",
            "transfers_out_minor", "transfer_line_count"))

    income, expenses, net, *_ = january()
    ledger.set_txn_category(books, txn_ids=[2], category="Food")
    _split(books, 2, ("-42.00", "Food:Groceries"), ("-10.00", "Moves"), ("2.00", "Moves"))
    assert january() == (income, expenses + 800, net + 800, 200, -1000, 2)


# --- tags -----------------------------------------------------------------------------------

def test_by_tag_counts_part_amount_under_effective_tags(books):
    ledger.set_txn_tags(books, txn_ids=[2], add=["trip"])
    _split(books, 2, ("-42.00", "Food:Groceries"), ("-8.00", "Food:Coffee", ["gift", "trip"]))
    rows, total = _spend(books, by="tag")
    assert rows == {"trip": (5000, 1), "gift": (800, 1), "(untagged)": (UNCAT_REST, 3)}
    assert total == _spend(books)[1] == 5000 + UNCAT_REST

    flow = _usd(reports.cashflow(books, by="tag"))
    by_tag = {r["tag"]: (r["income_minor"], r["expenses_minor"], r["txn_count"])
              for r in flow["tags"]}
    assert by_tag["trip"] == (0, -5000, 1) and by_tag["gift"] == (0, -800, 1)
    assert flow["totals"] == _usd(reports.cashflow(books))["totals"]

    # Without the transaction tag, the groceries part (no tag of its own) is (untagged) and
    # the part-level trip tag stays on the coffee part alone.
    ledger.set_txn_tags(books, txn_ids=[2], remove=["trip"])
    rows, _ = _spend(books, by="tag")
    assert rows == {"gift": (800, 1), "trip": (800, 1), "(untagged)": (4200 + UNCAT_REST, 4)}


def test_report_tag_filter_reads_part_tags(books):
    ledger.split_txn(books, txn_id=2, submission=MARKET)
    rows, total = _spend(books, tag="gift")
    assert rows == {"Food:Coffee": (800, 1)} and total == 800
    flow = _usd(reports.cashflow(books, tag="gift"))
    assert flow["totals"] == {"income_minor": 0, "expenses_minor": -800, "net_minor": -800,
                              "transfers_in_minor": 0, "transfers_out_minor": 0,
                              "transfer_line_count": 0}
    ledger.set_txn_tags(books, txn_ids=[2], add=["trip"])
    rows, total = _spend(books, tag="trip")
    assert rows == {"Food:Groceries": (4200, 1), "Food:Coffee": (800, 1)} and total == 5000


# --- transaction-level filters and exclusions -----------------------------------------------

def test_owner_date_and_exclusions_apply_through_transaction(books):
    ledger.split_txn(books, txn_id=2, submission=MARKET)
    ledger.set_txn_owner(books, txn_id=2, owner="Alex")
    alex, alex_total = _spend(books, owner="Alex")
    assert alex == {"Food:Groceries": (4200, 1), "Food:Coffee": (800, 1)} and alex_total == 5000
    primary, _ = _spend(books, owner="Primary")
    assert "Food:Groceries" not in primary and "Food:Coffee" not in primary
    assert reports.spending(books, month="2026-02")["currencies"] == []
    assert _spend(books, from_date="2026-01-06", to_date="2026-01-06")[1] == 5000
    assert _spend(books, from_date="2026-01-07")[0] == {"(uncategorized)": (300 + 999, 2)}

    # Parts never sit on a linked transfer leg or an internal investment row (#103).
    out = _txn(books, 1, "2026-01-20", "t1", -1000)
    in_ = _txn(books, 2, "2026-01-20", "t2", 1000)
    transfers.link_pair(books, txn_ids=[out, in_])
    with pytest.raises(ValueError, match="confirmed transfer leg"):
        _split(books, out, ("-10.00", "Food"))
    internal = _txn(books, 1, "2026-01-21", "i1", -700)
    with books:
        books.execute("INSERT INTO txn_investment (txn_id, action, internal, created_at) "
                      "VALUES (?, 'buy', 1, ?)", (internal, NOW))
    with pytest.raises(ValueError, match="investment-statement"):
        _split(books, internal, ("-7.00", "Food"))
    assert _spend(books)[1] == 5000 + UNCAT_REST
    assert _usd(reports.cashflow(books))["totals"]["expenses_minor"] == -(5000 + UNCAT_REST)


def test_parts_note_only_when_a_part_is_read(books):
    note = reports._NOTE_PARTS
    assert note not in reports.spending(books)["notes"]
    ledger.split_txn(books, txn_id=2, submission=MARKET)
    for fn, kw in ((reports.spending, {}), (reports.spending, {"by": "tag"}),
                   (reports.cashflow, {}), (reports.cashflow, {"by": "tag"})):
        assert note in fn(books, month="2026-01", **kw)["notes"]
        assert note not in fn(books, month="2026-02", **kw)["notes"]
        assert note not in fn(books, tag="HSA", **kw)["notes"]
    notes = reports.spending(books, by="tag")["notes"]
    assert notes.index(note) == len(notes) - 2  # before the tag-grouping note


# --- txn list / txn count -------------------------------------------------------------------

@pytest.fixture()
def itemized(books):
    """#2 itemized (MARKET, owner Alex), #3 itemized (SALARY, with a note), #1 in Food:Coffee,
    #4 tagged gift at the transaction level; #5 and #6 untouched."""
    ledger.split_txn(books, txn_id=2, submission=MARKET)
    ledger.split_txn(books, txn_id=3, submission=SALARY)
    ledger.set_txn_owner(books, txn_id=2, owner="Alex")
    ledger.set_txn_note(books, txn_id=3, note="payday")
    ledger.set_txn_category(books, txn_ids=[1], category="Food:Coffee")
    ledger.set_txn_tags(books, txn_ids=[4], add=["gift"])
    return books


@pytest.mark.parametrize("filters, expected", [
    ({}, {1, 2, 3, 4, 5, 6}),
    ({"category": "Food:Coffee"}, {1, 2}),
    ({"category": "Food"}, {3}),
    ({"category": "Food", "include_children": True}, {1, 2, 3}),
    ({"category": "Income:Salary"}, {3}),
    ({"category": "Income", "include_children": True}, {3}),
    ({"uncategorized": True}, {4, 5, 6}),
    ({"tag": "gift"}, {2, 4}),
    ({"has_parts": True}, {2, 3}),
    ({"has_parts": True, "uncategorized": True}, set()),
    ({"has_note": True}, {3}),
    ({"has_parts": True, "has_note": True}, {3}),
    ({"has_parts": True, "owner": "Alex"}, {2}),
    ({"category": "Food", "include_children": True, "owner": "Primary"}, {1, 3}),
    ({"has_parts": True, "account": "Checking"}, {2, 3}),
    ({"has_parts": True, "account": "Card"}, set()),
    ({"tag": "gift", "account": "Card"}, {4}),
    ({"has_parts": True, "since": "2026-01-07"}, {3}),
    ({"category": "Food:Groceries", "until": "2026-01-06"}, {2}),
    ({"category": "Food:Groceries", "include_children": True, "tag": "gift"}, {2}),
    ({"tag": "gift", "has_parts": True, "owner": "Primary"}, set()),
])
def test_list_and_count_agree_over_part_filters(itemized, filters, expected):
    rows = ledger.list_transactions(itemized, limit=1000, **filters)
    assert {r["txn_id"] for r in rows} == expected
    assert ledger.count_transactions(itemized, **filters) == len(rows)


def test_matched_parts_on_list_rows(itemized):
    ledger.set_txn_category(itemized, txn_ids=[3], category="Food:Coffee")
    rows = {r["txn_id"]: r for r in ledger.list_transactions(itemized, category="Food:Coffee")}
    assert set(rows) == {1, 2, 3}
    assert rows[2]["matched_parts"] == [2]
    assert rows[3]["matched_parts"] == []  # matched through its own category only
    assert "matched_parts" not in rows[1]  # no parts
    rows = {r["txn_id"]: r for r in ledger.list_transactions(itemized, category="Food",
                                                            include_children=True)}
    assert rows[2]["matched_parts"] == [1, 2] and rows[3]["matched_parts"] == [2, 3]
    rows = {r["txn_id"]: r for r in ledger.list_transactions(itemized, tag="gift")}
    assert rows[2]["matched_parts"] == [2] and "matched_parts" not in rows[4]
    for kw in ({}, {"has_parts": True}, {"owner": "Alex"}):
        assert all("matched_parts" not in r for r in ledger.list_transactions(itemized, **kw))


# --- CLI and MCP ----------------------------------------------------------------------------

@pytest.fixture()
def pf(capsys, tmp_path):
    db_path = tmp_path / "data" / "pf.db"

    def call(*argv):
        return run(capsys, "--db", db_path, *argv)

    assert call("migrate")[0] == 0
    conn = db.connect(db_path)
    try:
        _setup(conn)
        tags.add_tag(conn, name="gift")
        ledger.split_txn(conn, txn_id=2, submission=MARKET)
    finally:
        conn.close()
    call.db_path = db_path
    return call


def test_has_parts_cli_and_mcp(pf, monkeypatch):
    rc, out, _ = pf("txn", "count", "--has-parts")
    assert rc == 0 and out.strip() == "1"
    rc, out, _ = pf("txn", "count", "--has-parts", "--json")
    assert rc == 0 and json.loads(out) == {"total": 1}
    rc, out, _ = pf("txn", "list", "--has-parts", "--json")
    assert rc == 0 and [r["txn_id"] for r in json.loads(out)] == [2]
    rc, out, _ = pf("txn", "list", "--has-parts")
    assert rc == 0 and len(out.splitlines()) == 1 and out.startswith("#2 ")

    monkeypatch.setenv("PF_DB", str(pf.db_path))
    conn = mcp_server._connect()
    try:
        assert [r["txn_id"] for r in mcp_server.txn_list(conn, has_parts=True)] == [2]
        assert mcp_server.txn_count(conn, has_parts=True) == {"total": 1}
        assert mcp_server.txn_count(conn, has_parts=False) == {"total": 6}
        for fn in (mcp_server.txn_list, mcp_server.txn_count):
            with pytest.raises(mcp_server.ToolError, match="has_parts must be true or false"):
                fn(conn, has_parts="yes")
    finally:
        conn.close()


def test_mcp_schema_names_has_parts():
    pytest.importorskip("mcp.server.fastmcp")
    tools = {t.name: t for t in asyncio.run(mcp_server.build_server().list_tools())}
    for name in ("txn_list", "txn_count"):
        prop = tools[name].inputSchema["properties"]["has_parts"]
        assert prop.get("type") == "boolean" and prop.get("default") is False


def test_cli_text_line_shows_matched_parts(pf):
    def line(*argv):
        return next(x for x in pf("txn", "list", *argv)[1].splitlines() if x.startswith("#2 "))

    assert line().endswith("  (2 parts)")
    assert line("--category", "Food:Coffee").endswith("  (2 parts; matched 2)")
    assert line("--tag", "gift").endswith("  (2 parts; matched 2)")
    assert line("--category", "Food", "--include-children").endswith(
        "  (2 parts; matched 1, 2)")
    conn = db.connect(pf.db_path)
    try:
        ledger.set_txn_category(conn, txn_ids=[2], category="Food")
    finally:
        conn.close()
    assert line("--category", "Food").endswith("  (2 parts; matched none)")


# --- byte identity with no parts ------------------------------------------------------------

REPORTS = (("report", "spending"), ("report", "spending", "--by", "tag"),
           ("report", "spending", "--tag", "gift"),
           ("report", "spending", "--by", "tag", "--tag", "gift"),
           ("report", "cashflow"), ("report", "cashflow", "--by", "tag"),
           ("report", "cashflow", "--tag", "gift"),
           ("report", "cashflow", "--by", "tag", "--tag", "gift"))
LISTS = ((), ("--uncategorized",), ("--category", "Food"),
         ("--category", "Food", "--include-children"), ("--tag", "gift"), ("--has-note",),
         ("--has-parts",), ("--owner", "Alex"), ("--account", "Card"),
         ("--since", "2026-01-07"), ("--until", "2026-01-06"))


def _capture_all(pf):
    out = {}
    argvs = list(REPORTS) + [("txn", verb, *f) for f in LISTS for verb in ("list", "count")]
    for argv in argvs:
        for extra in ((), ("--json",)):
            rc, text, err = pf(*argv, *extra)
            assert rc == 0, (argv, err)
            out[argv + extra] = text
    return out


def test_no_parts_outputs_byte_identical(pf):
    assert pf("txn", "unsplit", "--txn", 2)[0] == 0
    conn = db.connect(pf.db_path)
    try:
        ledger.set_txn_category(conn, txn_ids=[2], category="Food:Groceries")
        ledger.set_txn_tags(conn, txn_ids=[4], add=["gift"])
        ledger.set_txn_note(conn, txn_id=5, note="returned")
        ledger.set_txn_owner(conn, txn_id=6, owner="Alex")
    finally:
        conn.close()
    before = _capture_all(pf)
    assert reports._NOTE_PARTS not in "".join(before.values())
    assert "matched" not in "".join(before.values())
    path = pf.db_path.parent / "parts.json"
    path.write_text(json.dumps(MARKET), encoding="utf-8")
    assert pf("txn", "split", "--txn", 2, "--submission", path)[0] == 0
    assert _capture_all(pf) != before
    assert pf("txn", "unsplit", "--txn", 2)[0] == 0
    assert _capture_all(pf) == before

    # MCP mirrors the CLI JSON with no parts in scope.
    conn = db.connect_readonly(pf.db_path)
    try:
        assert mcp_server.txn_list(conn) == json.loads(before[("txn", "list", "--json")])
        assert mcp_server.txn_count(conn, uncategorized=True) == json.loads(
            before[("txn", "count", "--uncategorized", "--json")])
    finally:
        conn.close()

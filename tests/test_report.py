"""Reports (#12): spending by category, cash flow and the per-owner ledger - the inclusion
rules, reconciliation to the underlying transactions, derived-owner filtering, period rules,
currency grouping, the `pf report` verbs and the read-only MCP tools.

Every owner, account, category, payee and amount here is invented.
"""

import json
import sqlite3

import pytest

from personalfinance import accounts, categories, cli, ledger, mcp_server, reports, transfers

NOW = "2026-01-01T00:00:00+00:00"
# The transfer figures of a cash-flow row with no transfer-kind lines.
NO_TRANSFERS = {"transfers_in_minor": 0, "transfers_out_minor": 0, "transfer_line_count": 0}
FLOW_KEYS = ("income_minor", "expenses_minor", "net_minor", "transfers_in_minor",
             "transfers_out_minor", "transfer_line_count")


def run(capsys, *argv):
    rc = cli.main([str(a) for a in argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


def _txn(conn, account, posted_on, amount, category=None, currency="USD"):
    aid = conn.execute("SELECT account_id FROM account WHERE name = ?", (account,)).fetchone()[0]
    cid = categories.category_id(conn, category) if category is not None else None
    cur = conn.execute(
        "INSERT INTO txn (account_id, posted_on, amount_minor, currency, payee, dedup_key, "
        "created_at, category_id, category_source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (aid, posted_on, amount, currency, "Synthetic payee", f"k{posted_on}{amount}{account}",
         NOW, cid, "manual" if cid is not None else None))
    conn.commit()
    return cur.lastrowid


@pytest.fixture()
def books(conn):
    """Owners Primary (default) and Alex; Joint changes from Primary to Alex on 2026-02-01."""
    accounts.add_owner(conn, name="Alex")
    accounts.add_account(conn, name="Checking", type="checking")
    accounts.add_account(conn, name="Savings", type="savings")
    accounts.add_account(conn, name="Alex savings", type="savings", owner="Alex")
    accounts.add_account(conn, name="Joint", type="checking")
    accounts.add_account(conn, name="Euro", type="savings", currency="EUR")
    accounts.set_account_owner(conn, account="Joint", owner="Alex", effective_from="2026-02-01")
    categories.add_category(conn, name="Food", kind="expense")
    categories.add_category(conn, name="Groceries", parent="Food")
    categories.add_category(conn, name="Rent", kind="expense")
    categories.add_category(conn, name="Salary", kind="income")
    categories.add_category(conn, name="Moves", kind="transfer")
    t = {}
    t["groceries"] = _txn(conn, "Checking", "2026-01-05", -5000, "Food:Groceries")
    t["food"] = _txn(conn, "Checking", "2026-01-06", -1200, "Food")
    t["refund"] = _txn(conn, "Checking", "2026-01-07", 700, "Food:Groceries")
    t["salary"] = _txn(conn, "Checking", "2026-01-10", 300000, "Salary")
    t["salary_reversal"] = _txn(conn, "Checking", "2026-01-11", -2000, "Salary")
    t["move_out"] = _txn(conn, "Checking", "2026-01-12", -10000, "Moves")   # unlinked
    t["uncat_out"] = _txn(conn, "Checking", "2026-01-13", -999)
    t["uncat_in"] = _txn(conn, "Checking", "2026-01-14", 450)
    t["same_out"] = _txn(conn, "Checking", "2026-01-15", -20000, "Rent")    # linked, same owner
    t["same_in"] = _txn(conn, "Savings", "2026-01-15", 20000)
    t["pa_out"] = _txn(conn, "Checking", "2026-01-20", -5000)               # Primary -> Alex
    t["pa_in"] = _txn(conn, "Alex savings", "2026-01-21", 5000)
    t["ap_out"] = _txn(conn, "Alex savings", "2026-02-10", -2000)           # Alex -> Primary
    t["ap_in"] = _txn(conn, "Checking", "2026-02-10", 2000)
    t["joint_jan"] = _txn(conn, "Joint", "2026-01-25", -800, "Rent")        # Primary
    t["joint_feb"] = _txn(conn, "Joint", "2026-02-05", -900, "Rent")        # Alex (period)
    t["joint_override"] = _txn(conn, "Joint", "2026-02-06", -100, "Rent")   # Primary (override)
    t["rent_feb"] = _txn(conn, "Checking", "2026-02-03", -3000, "Rent")
    t["eur_food"] = _txn(conn, "Euro", "2026-01-08", -4000, "Food", currency="EUR")
    t["eur_in"] = _txn(conn, "Euro", "2026-02-08", 1000, currency="EUR")
    ledger.set_txn_owner(conn, txn_id=t["joint_override"], owner="Primary")
    for out, in_ in (("same_out", "same_in"), ("pa_out", "pa_in"), ("ap_out", "ap_in")):
        transfers.link_pair(conn, txn_ids=[t[out], t[in_]])
    return conn, t


def _group(result, currency):
    return next(g for g in result["currencies"] if g["currency"] == currency)


def _rows(group):
    return [(r["category"], r["spend_minor"], r["txn_count"]) for r in group["rows"]]


def _included_spend(conn, currency, owner=None):
    """Independent reconciliation: the negated sum of the transactions spending includes."""
    total = 0
    for r in conn.execute(
            "SELECT t.txn_id, t.amount_minor, t.currency, c.kind, tw.owner_id FROM txn t "
            "JOIN txn_owner tw ON tw.txn_id = t.txn_id "
            "LEFT JOIN category c ON c.category_id = t.category_id"):
        linked = conn.execute("SELECT 1 FROM transfer_link WHERE out_txn_id = ? OR "
                              "in_txn_id = ?", (r["txn_id"], r["txn_id"])).fetchone()
        if linked or r["currency"] != currency:
            continue
        if owner is not None and r["owner_id"] != accounts.owner_id(conn, owner):
            continue
        if r["kind"] == "expense" or (r["kind"] is None and r["amount_minor"] < 0):
            total -= r["amount_minor"]
    return total


# --- spending -------------------------------------------------------------------------------

def test_spending_reconciles(books):
    conn, _ = books
    result = reports.spending(conn)
    assert result["report"] == "spending" and result["by"] == "category"
    usd = _group(result, "USD")
    assert _rows(usd) == [("Rent", 4800, 4), ("Food:Groceries", 4300, 2), ("Food", 1200, 1),
                          ("(uncategorized)", 999, 1)]
    assert sum(r["spend_minor"] for r in usd["rows"]) == usd["total_minor"] == 11299
    assert usd["total_minor"] == _included_spend(conn, "USD")
    eur = _group(result, "EUR")
    assert _rows(eur) == [("Food", 4000, 1)]
    assert eur["total_minor"] == _included_spend(conn, "EUR") == 4000
    # the refund nets into its category; income- and transfer-kind are absent
    paths = {r["category"] for g in result["currencies"] for r in g["rows"]}
    assert not {"Salary", "Moves"} & paths
    assert usd["rows"][0]["share_pct"] == round(100 * 4800 / 11299, 1)
    notes = " ".join(result["notes"])
    for needle in ("linked transfers", "income", "transfer-kind", "uncategorized inflows",
                   "one-sided"):
        assert needle in notes


def test_spending_uncategorized_row_and_no_categories(conn):
    accounts.add_account(conn, name="Plain", type="checking")
    _txn(conn, "Plain", "2026-03-01", -100)
    _txn(conn, "Plain", "2026-03-02", -200)
    _txn(conn, "Plain", "2026-03-03", 50)
    usd = _group(reports.spending(conn), "USD")
    assert _rows(usd) == [("(uncategorized)", 300, 2)]
    assert usd["total_minor"] == 300


def test_spending_refund_larger_than_outflow_is_still_shown(conn):
    accounts.add_account(conn, name="Plain", type="checking")
    categories.add_category(conn, name="Gifts", kind="expense")
    _txn(conn, "Plain", "2026-03-01", -100, "Gifts")
    _txn(conn, "Plain", "2026-03-02", 300, "Gifts")
    usd = _group(reports.spending(conn), "USD")
    assert _rows(usd) == [("Gifts", -200, 2)]
    assert usd["rows"][0]["share_pct"] is None


def test_spending_by_other_is_refused(books):
    conn, _ = books
    with pytest.raises(ValueError, match="category"):
        reports.spending(conn, by="payee")


def test_empty_ledger_reports_nothing(conn):
    for fn in (reports.spending, reports.cashflow, reports.owner_ledger):
        result = fn(conn)
        assert result["currencies"] == [] and result["notes"]


# --- cash flow ------------------------------------------------------------------------------

def test_cashflow_reconciles_and_excludes_linked(books):
    conn, _ = books
    result = reports.cashflow(conn)
    assert result["report"] == "cashflow"
    usd = _group(result, "USD")
    assert usd["months"] == [
        {"month": "2026-01", "income_minor": 301150, "expenses_minor": -9999,
         "net_minor": 291151, "transfers_in_minor": 0, "transfers_out_minor": -10000,
         "transfer_line_count": 1},
        {"month": "2026-02", "income_minor": 0, "expenses_minor": -4000, "net_minor": -4000,
         **NO_TRANSFERS},
    ]
    assert usd["totals"] == {"income_minor": 301150, "expenses_minor": -13999,
                             "net_minor": 287151, "transfers_in_minor": 0,
                             "transfers_out_minor": -10000, "transfer_line_count": 1}
    # independent: every unlinked USD row, signed
    unlinked = conn.execute(
        "SELECT SUM(amount_minor) FROM txn t WHERE currency = 'USD' AND NOT EXISTS (SELECT 1 "
        "FROM transfer_link l WHERE l.out_txn_id = t.txn_id OR l.in_txn_id = t.txn_id)"
    ).fetchone()[0]
    totals = usd["totals"]
    assert (totals["net_minor"] + totals["transfers_in_minor"]
            + totals["transfers_out_minor"]) == unlinked
    eur = _group(result, "EUR")
    assert eur["months"] == [
        {"month": "2026-01", "income_minor": 0, "expenses_minor": -4000, "net_minor": -4000,
         **NO_TRANSFERS},
        {"month": "2026-02", "income_minor": 1000, "expenses_minor": 0, "net_minor": 1000,
         **NO_TRANSFERS},
    ]
    notes = " ".join(result["notes"])
    assert "linked transfers" in notes and "one-sided" in notes


def test_cashflow_reports_unlinked_transfer_kind_rows_separately(books):
    conn, t = books
    one_day = reports.cashflow(conn, from_date="2026-01-12", to_date="2026-01-12")
    assert _group(one_day, "USD")["months"] == [
        {"month": "2026-01", "income_minor": 0, "expenses_minor": 0, "net_minor": 0,
         "transfers_in_minor": 0, "transfers_out_minor": -10000, "transfer_line_count": 1}]
    both_legs = reports.cashflow(conn, from_date="2026-01-15", to_date="2026-01-15")
    assert both_legs["currencies"] == []


def _flow(row):
    """A cash-flow row's six figures, in FLOW_KEYS order."""
    return tuple(row.get(key) for key in FLOW_KEYS)


@pytest.fixture()
def transfer_books(conn):
    """The example of #130: a salary, groceries, and four unlinked transfer-kind rows (a
    contribution with no other side, a reimbursable payment, an exchange in one account)."""
    accounts.add_account(conn, name="Checking", type="checking")
    accounts.add_account(conn, name="Retirement", type="retirement")
    categories.add_category(conn, name="Income", kind="income")
    categories.add_category(conn, name="Salary", parent="Income")
    categories.add_category(conn, name="Food", kind="expense")
    categories.add_category(conn, name="Groceries", parent="Food")
    categories.add_category(conn, name="Transfer", kind="transfer")
    categories.add_category(conn, name="Retirement", parent="Transfer")
    categories.add_category(conn, name="Reimbursable", parent="Transfer")
    _txn(conn, "Checking", "2026-03-02", 300000, "Income:Salary")
    _txn(conn, "Checking", "2026-03-03", -40000, "Food:Groceries")
    _txn(conn, "Retirement", "2026-03-04", 25000, "Transfer:Retirement")
    _txn(conn, "Checking", "2026-03-05", -8000, "Transfer:Reimbursable")
    _txn(conn, "Retirement", "2026-03-06", -50000, "Transfer:Retirement")
    _txn(conn, "Retirement", "2026-03-06", 50000, "Transfer:Retirement")
    return conn


def test_cashflow_example_leaves_transfer_kind_lines_out_of_income_and_expenses(transfer_books):
    usd = _group(reports.cashflow(transfer_books), "USD")
    expected = (300000, -40000, 260000, 75000, -58000, 4)
    assert [(m["month"], _flow(m)) for m in usd["months"]] == [("2026-03", expected)]
    assert _flow(usd["totals"]) == expected
    assert _group(reports.spending(transfer_books), "USD")["total_minor"] == 40000


def test_cashflow_classifies_other_lines_by_sign(transfer_books):
    conn = transfer_books
    _txn(conn, "Checking", "2026-04-01", -700, "Income:Salary")
    _txn(conn, "Checking", "2026-04-02", 300, "Food")
    _txn(conn, "Checking", "2026-04-03", 50)
    _txn(conn, "Checking", "2026-04-04", -9)
    _txn(conn, "Checking", "2026-04-05", -11, "Transfer")
    april = _group(reports.cashflow(conn, month="2026-04"), "USD")
    assert _flow(april["totals"]) == (350, -709, -359, 0, -11, 1)


def test_cashflow_expenses_agree_with_spending_on_expense_outflows(transfer_books):
    conn = transfer_books
    _txn(conn, "Checking", "2026-05-01", -1234, "Food")
    _txn(conn, "Checking", "2026-05-02", -4321, "Food:Groceries")
    flow = _group(reports.cashflow(conn, month="2026-05"), "USD")
    spent = _group(reports.spending(conn, month="2026-05"), "USD")
    assert -flow["totals"]["expenses_minor"] == spent["total_minor"] == 5555


def test_cashflow_linked_and_internal_rows_are_in_no_figure(transfer_books):
    conn = transfer_books
    out = _txn(conn, "Checking", "2026-06-01", -600, "Transfer")
    in_ = _txn(conn, "Retirement", "2026-06-01", 600, "Transfer")
    transfers.link_pair(conn, txn_ids=[out, in_])
    internal = _txn(conn, "Retirement", "2026-06-02", -900, "Transfer")
    with conn:
        conn.execute("INSERT INTO txn_investment (txn_id, action, internal, created_at) "
                     "VALUES (?, 'buy', 1, ?)", (internal, NOW))
    assert reports.cashflow(conn, month="2026-06")["currencies"] == []
    _txn(conn, "Checking", "2026-06-03", -5, "Transfer")
    june = _group(reports.cashflow(conn, month="2026-06"), "USD")
    assert _flow(june["totals"]) == (0, 0, 0, 0, -5, 1)


def test_cashflow_transfer_figures_follow_the_owner_filter(transfer_books):
    conn = transfer_books
    accounts.add_owner(conn, name="Alex")
    ledger.set_txn_owner(conn, txn_id=_txn(conn, "Checking", "2026-03-09", -70, "Transfer"),
                         owner="Alex")
    alex = _group(reports.cashflow(conn, owner="Alex"), "USD")
    assert _flow(alex["totals"]) == (0, 0, 0, 0, -70, 1)


def test_cashflow_and_spending_notes_state_the_transfer_kind_rule(transfer_books):
    flow = reports.cashflow(transfer_books)
    notes = " ".join(flow["notes"])
    assert "net_minor + transfers_in_minor + transfers_out_minor" in notes
    assert "transfer_line_count" in notes
    spending_notes = " ".join(reports.spending(transfer_books)["notes"])
    assert "transfers in and out" in spending_notes
    for text in (notes, spending_notes):
        assert "stay in cash flow" not in text and "every category kind counts" not in text
    # the figure the report gave as net before #130: every unlinked row, signed
    totals = _group(flow, "USD")["totals"]
    assert (totals["net_minor"] + totals["transfers_in_minor"]
            + totals["transfers_out_minor"]) == transfer_books.execute(
        "SELECT SUM(amount_minor) FROM txn").fetchone()[0]


# --- filters --------------------------------------------------------------------------------

def test_owner_filter_uses_derived_owner(books):
    conn, _ = books
    alex = reports.spending(conn, owner="Alex")
    assert alex["owner"] == "Alex"
    assert [g["currency"] for g in alex["currencies"]] == ["USD"]
    assert _rows(_group(alex, "USD")) == [("Rent", 900, 1)]   # the period change moved it
    primary = _group(reports.spending(conn, owner="Primary"), "USD")
    # 800 (Joint, before the change) + 100 (override) + 3000
    assert ("Rent", 3900, 3) in _rows(primary)
    assert primary["total_minor"] == _included_spend(conn, "USD", owner="Primary")
    flow = _group(reports.cashflow(conn, owner="Alex"), "USD")
    assert flow["totals"] == {"income_minor": 0, "expenses_minor": -900, "net_minor": -900,
                              **NO_TRANSFERS}
    for fn in (reports.spending, reports.cashflow, reports.owner_ledger):
        with pytest.raises(ValueError, match="no owner named"):
            fn(conn, owner="Nobody")


def test_period_rules(books):
    conn, _ = books
    feb = reports.spending(conn, month="2026-02")
    assert feb["period"] == {"month": "2026-02", "from": "2026-02-01", "to": "2026-02-28"}
    assert _rows(_group(feb, "USD")) == [("Rent", 4000, 3)]
    one_day = reports.spending(conn, from_date="2026-01-05", to_date="2026-01-05")
    assert _rows(_group(one_day, "USD")) == [("Food:Groceries", 5000, 1)]
    open_end = reports.cashflow(conn, from_date="2026-02-01")
    assert [m["month"] for m in _group(open_end, "USD")["months"]] == ["2026-02"]
    everything = reports.spending(conn)
    assert everything["period"] == {"month": None, "from": None, "to": None}
    for fn in (reports.spending, reports.cashflow, reports.owner_ledger):
        with pytest.raises(ValueError, match="not both"):
            fn(conn, month="2026-01", from_date="2026-01-01")
        with pytest.raises(ValueError, match="before"):
            fn(conn, from_date="2026-02-01", to_date="2026-01-31")
        for bad in ("2026-13", "2026-1", "January", "2026-01-01"):
            with pytest.raises(ValueError, match="month"):
                fn(conn, month=bad)
        with pytest.raises(ValueError, match="date"):
            fn(conn, from_date="2026-02-30")


# --- owner ledger ---------------------------------------------------------------------------

def test_owner_ledger(books):
    conn, t = books
    result = reports.owner_ledger(conn)
    assert result["report"] == "owner_ledger"
    assert [g["currency"] for g in result["currencies"]] == ["USD"]
    pairs = _group(result, "USD")["pairs"]
    assert len(pairs) == 1
    pair = pairs[0]
    assert (pair["first"], pair["second"]) == ("Alex", "Primary")
    rows = [(r["kind"], r["posted_on"], r["from_owner"], r["to_owner"], r["amount_minor"],
             r["balance_minor"], r["out_txn_id"], r["in_txn_id"]) for r in pair["rows"]]
    # Joint's balance before its 2026-02-01 change is -800: carried from Alex to Primary
    assert rows == [
        ("transfer", "2026-01-20", "Primary", "Alex", 5000, -5000, t["pa_out"], t["pa_in"]),
        ("carried", "2026-02-01", "Alex", "Primary", 800, -4200, None, None),
        ("transfer", "2026-02-10", "Alex", "Primary", 2000, -2200, t["ap_out"], t["ap_in"]),
    ]
    signed = sum(r["amount_minor"] * (1 if r["from_owner"] == pair["first"] else -1)
                 for r in pair["rows"])
    assert pair["balance_minor"] == pair["rows"][-1]["balance_minor"] == signed
    linked = {r["out_txn_id"] for r in pair["rows"]}
    assert t["same_out"] not in linked
    assert reports.owner_ledger(conn, owner="Alex")["currencies"] == result["currencies"]
    feb = _group(reports.owner_ledger(conn, month="2026-02"), "USD")["pairs"][0]
    assert [r["amount_minor"] for r in feb["rows"]] == [800, 2000]
    assert feb["balance_minor"] == 2800
    notes = " ".join(result["notes"])
    assert "starts at 0" in notes and "different" in notes


def test_owner_ledger_owner_filter_excludes_other_pairs(books):
    conn, _ = books
    accounts.add_owner(conn, name="Sam")
    assert reports.owner_ledger(conn, owner="Sam")["currencies"] == []


def test_multi_currency_never_summed(books):
    conn, _ = books
    for fn in (reports.spending, reports.cashflow):
        result = fn(conn)
        assert [g["currency"] for g in result["currencies"]] == ["EUR", "USD"]
    spend = reports.spending(conn)
    assert _group(spend, "EUR")["total_minor"] == 4000
    assert _group(spend, "USD")["total_minor"] == 11299


def test_carried_balance_note(books):
    conn, _ = books
    for fn in (reports.spending, reports.cashflow, reports.owner_ledger):
        notes = " ".join(fn(conn)["notes"])
        assert "carried balance" in notes
        assert "not included" not in notes and "#25" not in notes
    for fn in (reports.spending, reports.cashflow):
        assert "owner ledger" in " ".join(fn(conn)["notes"])
    notes = " ".join(reports.owner_ledger(conn)["notes"])
    assert "opening balance" in notes and "override" in notes and "carried" in notes


# --- owner ledger: carried balance at owner changes (#25) ----------------------------------

def _owners(conn, *names):
    for name in names:
        accounts.add_owner(conn, name=name)


def _carried(result):
    """``(currency, kind, posted_on, from, to, amount, balance, account)`` of every row."""
    return [(g["currency"], r["kind"], r["posted_on"], r["from_owner"], r["to_owner"],
             r["amount_minor"], r["balance_minor"], r["account"])
            for g in result["currencies"] for p in g["pairs"] for r in p["rows"]]


def _position(conn, result, owner, account, as_of):
    """Independent: an owner's own derived-owner transactions of ``account`` up to ``as_of``
    plus the carried rows into it, minus those out of it."""
    own = conn.execute(
        "SELECT COALESCE(SUM(t.amount_minor), 0) FROM txn t "
        "JOIN txn_owner tw ON tw.txn_id = t.txn_id JOIN account a ON a.account_id = t.account_id "
        "JOIN owner o ON o.owner_id = tw.owner_id "
        "WHERE a.name = ? AND o.name = ? AND t.posted_on <= ?",
        (account, owner, as_of)).fetchone()[0]
    for g in result["currencies"]:
        for p in g["pairs"]:
            for r in p["rows"]:
                if r["kind"] != "carried" or r["account"] != account or r["posted_on"] > as_of:
                    continue
                own += r["amount_minor"] if r["to_owner"] == owner else 0
                own -= r["amount_minor"] if r["from_owner"] == owner else 0
    return own


def _account_total(conn, account, as_of):
    return conn.execute(
        "SELECT COALESCE(SUM(t.amount_minor), 0) FROM txn t JOIN account a "
        "ON a.account_id = t.account_id WHERE a.name = ? AND t.posted_on <= ?",
        (account, as_of)).fetchone()[0]


def test_owner_ledger_carried_one_boundary(conn):
    _owners(conn, "Ann", "Ben")
    accounts.add_account(conn, name="Shared", type="checking", owner="Ann")
    _txn(conn, "Shared", "2026-03-01", 10000)
    _txn(conn, "Shared", "2026-03-10", -2500)
    _txn(conn, "Shared", "2026-04-01", -1000)   # on the boundary: Ben's
    _txn(conn, "Shared", "2026-04-15", 500)
    accounts.set_account_owner(conn, account="Shared", owner="Ben", effective_from="2026-04-01")
    result = reports.owner_ledger(conn)
    assert _carried(result) == [
        ("USD", "carried", "2026-04-01", "Ann", "Ben", 7500, 7500, "Shared")]
    row = result["currencies"][0]["pairs"][0]["rows"][0]
    assert row["transfer_link_id"] is None and row["out_txn_id"] is None \
        and row["in_txn_id"] is None
    assert row["amount_minor"] == _account_total(conn, "Shared", "2026-03-31")
    for as_of in ("2026-03-31", "2026-04-01", "2026-04-30"):
        positions = [_position(conn, result, o, "Shared", as_of) for o in ("Ann", "Ben")]
        assert sum(positions) == _account_total(conn, "Shared", as_of)
    assert _position(conn, result, "Ann", "Shared", "2026-03-31") == 7500
    assert _position(conn, result, "Ben", "Shared", "2026-03-31") == 0
    assert _position(conn, result, "Ann", "Shared", "2026-04-30") == 0
    assert _position(conn, result, "Ben", "Shared", "2026-04-30") == 7000


def test_owner_ledger_carried_zero_and_negative(conn):
    _owners(conn, "Ann", "Ben")
    accounts.add_account(conn, name="Even", type="checking", owner="Ann")
    _txn(conn, "Even", "2026-03-01", 500)
    _txn(conn, "Even", "2026-03-02", -500)
    accounts.set_account_owner(conn, account="Even", owner="Ben", effective_from="2026-04-01")
    assert reports.owner_ledger(conn)["currencies"] == []
    accounts.add_account(conn, name="Card", type="credit_card", owner="Ann")
    _txn(conn, "Card", "2026-03-05", -3000)
    accounts.set_account_owner(conn, account="Card", owner="Ben", effective_from="2026-04-01")
    assert _carried(reports.owner_ledger(conn)) == [
        ("USD", "carried", "2026-04-01", "Ben", "Ann", 3000, -3000, "Card")]


@pytest.fixture()
def chain(conn):
    """Ann -> Ben (2026-02-01) -> Cal (2026-03-01) on a USD account; Ann -> Ben on EUR."""
    _owners(conn, "Ann", "Ben", "Cal")
    accounts.add_account(conn, name="Dollars", type="checking", owner="Ann")
    accounts.add_account(conn, name="Euros", type="savings", owner="Ann", currency="EUR")
    _txn(conn, "Dollars", "2026-01-10", 1000)
    _txn(conn, "Dollars", "2026-02-10", 200)
    _txn(conn, "Euros", "2026-01-05", 4000, currency="EUR")
    accounts.set_account_owner(conn, account="Dollars", owner="Ben", effective_from="2026-02-01")
    accounts.set_account_owner(conn, account="Dollars", owner="Cal", effective_from="2026-03-01")
    accounts.set_account_owner(conn, account="Euros", owner="Ben", effective_from="2026-02-01")
    return conn


def test_owner_ledger_carried_multiple_boundaries_and_currencies(chain):
    result = reports.owner_ledger(chain)
    assert _carried(result) == [
        ("EUR", "carried", "2026-02-01", "Ann", "Ben", 4000, 4000, "Euros"),
        ("USD", "carried", "2026-02-01", "Ann", "Ben", 1000, 1000, "Dollars"),
        ("USD", "carried", "2026-03-01", "Ben", "Cal", 1200, 1200, "Dollars"),
    ]
    assert [(p["first"], p["second"]) for p in _group(result, "USD")["pairs"]] == [
        ("Ann", "Ben"), ("Ben", "Cal")]
    for as_of in ("2026-01-31", "2026-02-15", "2026-03-31"):
        assert sum(_position(chain, result, o, "Dollars", as_of)
                   for o in ("Ann", "Ben", "Cal")) == _account_total(chain, "Dollars", as_of)


def test_owner_ledger_carried_filters(chain):
    def rows(**kw):
        return [(c, d, f, t, a, b) for c, _, d, f, t, a, b, _ in
                _carried(reports.owner_ledger(chain, **kw))]
    assert rows(owner="Cal") == [("USD", "2026-03-01", "Ben", "Cal", 1200, 1200)]
    assert rows(owner="Ann") == [("EUR", "2026-02-01", "Ann", "Ben", 4000, 4000),
                                 ("USD", "2026-02-01", "Ann", "Ben", 1000, 1000)]
    assert rows(month="2026-03") == [("USD", "2026-03-01", "Ben", "Cal", 1200, 1200)]
    assert rows(month="2026-02") == [("EUR", "2026-02-01", "Ann", "Ben", 4000, 4000),
                                     ("USD", "2026-02-01", "Ann", "Ben", 1000, 1000)]
    assert rows(from_date="2026-02-02") == [("USD", "2026-03-01", "Ben", "Cal", 1200, 1200)]
    assert rows(to_date="2026-02-28") == rows(month="2026-02")
    assert rows(from_date="2026-02-01", to_date="2026-03-01") == rows()
    assert rows(month="2026-01") == []
    assert rows(owner="Ben", month="2026-03") == [
        ("USD", "2026-03-01", "Ben", "Cal", 1200, 1200)]


def test_owner_ledger_carried_override_unchanged(conn):
    _owners(conn, "Ann", "Ben")
    accounts.add_account(conn, name="Shared", type="checking", owner="Ann")
    _txn(conn, "Shared", "2026-03-15", 2000)
    before = _txn(conn, "Shared", "2026-03-31", 1000)
    on = _txn(conn, "Shared", "2026-04-01", 300)
    accounts.set_account_owner(conn, account="Shared", owner="Ben", effective_from="2026-04-01")
    plain = _carried(reports.owner_ledger(conn))
    assert plain == [("USD", "carried", "2026-04-01", "Ann", "Ben", 3000, 3000, "Shared")]
    ledger.set_txn_owner(conn, txn_id=before, owner="Ben")
    ledger.set_txn_owner(conn, txn_id=on, owner="Ann")
    assert _carried(reports.owner_ledger(conn)) == plain


def test_reports_write_nothing(books, db_path, monkeypatch):
    conn, _ = books
    counts = lambda c: [c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]  # noqa: E731
                        for t in ("txn", "transfer_link", "owner", "category")]
    before = (conn.total_changes, counts(conn))
    reports.spending(conn)
    reports.cashflow(conn, month="2026-01")
    reports.owner_ledger(conn, owner="Alex")
    assert (conn.total_changes, counts(conn)) == before
    monkeypatch.setenv("PF_DB", str(db_path))
    ro = mcp_server._connect()
    try:
        mcp_server.report_spending(ro)
        mcp_server.report_cashflow(ro)
        mcp_server.report_owner_ledger(ro)
        assert ro.total_changes == 0
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("DELETE FROM txn")
    finally:
        ro.close()
    assert counts(conn) == before[1]


# --- CLI ------------------------------------------------------------------------------------

def test_cli_report_json_matches_engine(books, db_path, capsys):
    conn, _ = books
    cases = [
        (("spending", "--by", "category", "--month", "2026-01"),
         reports.spending(conn, month="2026-01")),
        (("spending", "--owner", "Alex"), reports.spending(conn, owner="Alex")),
        (("cashflow", "--from", "2026-01-01", "--to", "2026-01-31"),
         reports.cashflow(conn, from_date="2026-01-01", to_date="2026-01-31")),
        (("owner-ledger", "--owner", "Primary"), reports.owner_ledger(conn, owner="Primary")),
    ]
    for argv, expected in cases:
        rc, out, err = run(capsys, "--db", db_path, "report", *argv, "--json")
        assert rc == 0, err
        assert json.loads(out) == expected


def test_cli_report_text(books, db_path, capsys):
    rc, out, _ = run(capsys, "--db", db_path, "report", "spending")
    assert rc == 0
    assert "USD" in out and "Rent" in out and "(uncategorized)" in out and "112.99" in out
    assert "note:" in out
    rc, out, _ = run(capsys, "--db", db_path, "report", "cashflow")
    assert rc == 0 and "2026-01" in out and "3011.50" in out and "note:" in out
    rc, out, _ = run(capsys, "--db", db_path, "report", "owner-ledger")
    assert rc == 0 and "Alex" in out and "Primary" in out and "-22.00" in out
    carried = [line for line in out.splitlines() if "2026-02-01" in line]
    assert len(carried) == 1 and "(carried balance, account Joint)" in carried[0]
    assert "txn #" not in carried[0]
    assert all("(txn #" in line for line in out.splitlines()
               if line.startswith("  ") and "2026-02-01" not in line)
    rc, out, _ = run(capsys, "--db", db_path, "report", "spending", "--month", "1999-01")
    assert rc == 0 and "no transactions in the period" in out and "note:" in out
    rc, out, _ = run(capsys, "--db", db_path, "report", "owner-ledger", "--month", "1999-01")
    assert rc == 0 and "no cross-owner transfers in the period" in out
    rc, _, err = run(capsys, "--db", db_path, "report", "spending", "--month", "2026-01",
                     "--from", "2026-01-01")
    assert rc == 1 and err.startswith("error:") and "not both" in err
    rc, _, err = run(capsys, "--db", db_path, "report", "cashflow", "--owner", "Nobody")
    assert rc == 1 and "no owner named" in err
    with pytest.raises(SystemExit) as exc:
        cli.main(["--db", str(db_path), "report", "spending", "--by", "payee"])
    assert exc.value.code == 2


def test_cli_and_mcp_cashflow_show_the_transfer_figures(transfer_books, db_path, capsys,
                                                       monkeypatch):
    engine = reports.cashflow(transfer_books)
    rc, out, _ = run(capsys, "--db", db_path, "report", "cashflow", "--json")
    assert rc == 0 and json.loads(out) == engine
    monkeypatch.setenv("PF_DB", str(db_path))
    ro = mcp_server._connect()
    try:
        assert mcp_server.report_cashflow(ro) == engine
    finally:
        ro.close()
    rc, out, _ = run(capsys, "--db", db_path, "report", "cashflow")
    header, month, total = out.splitlines()[1:4]
    assert rc == 0
    assert header.split() == ["USD", "month", "income", "expenses", "net", "transfers", "in",
                              "transfers", "out", "transfer", "lines"]
    figures = ["3000.00", "-400.00", "2600.00", "750.00", "-580.00", "4"]
    assert month.split() == ["2026-03", *figures] and total.split() == ["total", *figures]
    rc, out, _ = run(capsys, "--db", db_path, "report", "cashflow", "--by", "tag")
    header, untagged, total = out.splitlines()[1:4]
    assert rc == 0
    assert header.split() == ["USD", "income", "expenses", "net", "transfers", "in",
                              "transfers", "out", "transfer", "lines", "tag"]
    assert untagged.split() == [*figures, "(untagged)", "(6", "txn(s))"]
    assert total.split() == [*figures, "total"]


def test_cli_report_text_sanitizes_names(books, db_path, capsys):
    conn, _ = books
    conn.execute("UPDATE category SET name = 'Re‮nt' WHERE name = 'Rent'")
    conn.commit()
    rc, out, _ = run(capsys, "--db", db_path, "report", "spending", "--month", "2026-02")
    assert rc == 0 and "‮" not in out and "Re nt" in out


# --- MCP ------------------------------------------------------------------------------------

def test_mcp_report_tools_mirror_engine(books, db_path, monkeypatch):
    monkeypatch.setenv("PF_DB", str(db_path))
    conn = mcp_server._connect()
    try:
        assert mcp_server.report_spending(conn) == reports.spending(conn)
        assert mcp_server.report_spending(conn, "category", "2026-01", None, None, "Alex") == \
            reports.spending(conn, month="2026-01", owner="Alex")
        assert mcp_server.report_cashflow(conn, from_date="2026-01-01") == \
            reports.cashflow(conn, from_date="2026-01-01")
        assert mcp_server.report_owner_ledger(conn, owner="Alex") == \
            reports.owner_ledger(conn, owner="Alex")
        kinds = [r["kind"] for g in mcp_server.report_owner_ledger(conn)["currencies"]
                 for p in g["pairs"] for r in p["rows"]]
        assert kinds == ["transfer", "carried", "transfer"]
        with pytest.raises(mcp_server.ToolError, match="not both"):
            mcp_server.report_spending(conn, month="2026-01", to_date="2026-01-31")
        with pytest.raises(mcp_server.ToolError, match="no owner named"):
            mcp_server.report_owner_ledger(conn, owner="Nobody")
        with pytest.raises(mcp_server.ToolError, match="category"):
            mcp_server.report_spending(conn, by="payee")
    finally:
        conn.close()


def test_mcp_report_tools_are_read_only():
    names = {"report_spending", "report_cashflow", "report_owner_ledger"}
    assert names <= set(mcp_server.READ_ONLY_TOOLS)
    assert not names & set(mcp_server.WRITE_TOOLS)


def test_mcp_server_registers_report_tools_read_only():
    pytest.importorskip("mcp")
    import asyncio

    tools = {t.name: t for t in asyncio.run(mcp_server.build_server().list_tools())}
    for name in ("report_spending", "report_cashflow", "report_owner_ledger"):
        assert tools[name].annotations.readOnlyHint is True
    assert set(tools["report_spending"].inputSchema["properties"]) == {
        "by", "month", "from_date", "to_date", "owner", "tag"}


# --- investment internal movements (#42) ----------------------------------------------------

@pytest.fixture()
def invested(conn, tmp_path):
    """The fabricated investment fixture plus one sale, imported into Brokerage; buy, sell and
    fee categorized as expenses, the reinvestment left uncategorized; four rows tagged."""
    import shutil
    from pathlib import Path

    from conftest import build_inv_ofx, inv_entry

    from personalfinance import importer, tags

    accounts.add_account(conn, name="Brokerage", type="investment")
    categories.add_category(conn, name="Shopping", kind="expense")
    categories.add_category(conn, name="Fees", kind="expense")
    tags.add_tag(conn, name="inv")
    key = importer.key_path_for(tmp_path / "pf.db")
    src = Path(__file__).resolve().parent / "fixtures" / "invest_v2.qfx"
    shutil.copyfile(src, tmp_path / "invest_v2.qfx")
    importer.import_ofx(conn, tmp_path / "invest_v2.qfx", account="Brokerage", key_path=key)
    (tmp_path / "sell.ofx").write_text(build_inv_ofx(
        [inv_entry("SELLMF", "SYN-S-1", "300.00", dt="20260125", units="15", price="20")]),
        encoding="cp1252")
    importer.import_ofx(conn, tmp_path / "sell.ofx", account="Brokerage", key_path=key)
    ids = {r["dedup_key"]: r["txn_id"] for r in conn.execute("SELECT txn_id, dedup_key FROM txn")}
    ledger.set_txn_category(conn, txn_ids=[ids["ofx:SYN-I-0002"], ids["ofx:SYN-S-1"]],
                            category="Shopping")
    ledger.set_txn_category(conn, txn_ids=[ids["ofx:SYN-I-0005"]], category="Fees")
    ledger.set_txn_tags(conn, txn_ids=[ids[k] for k in (
        "ofx:SYN-I-0002", "ofx:SYN-S-1", "ofx:SYN-I-0005", "ofx:SYN-I-0003")], add=["inv"])
    return conn


def test_spending_excludes_internal_investment_movements(invested):
    result = reports.spending(invested)
    assert result["currencies"] == [{"currency": "USD", "total_minor": 500, "rows": [
        {"category": "Fees", "spend_minor": 500, "txn_count": 1, "share_pct": 100.0}]}]
    by_tag = reports.spending(invested, by="tag")
    assert by_tag["currencies"] == [{"currency": "USD", "total_minor": 500, "rows": [
        {"tag": "inv", "spend_minor": 500, "txn_count": 1, "share_pct": 100.0}]}]
    assert reports.spending(invested, tag="inv")["currencies"][0]["total_minor"] == 500
    for found in (result, by_tag):
        assert any("internal movements" in n for n in found["notes"])


def test_cashflow_excludes_internal_investment_movements(invested):
    result = reports.cashflow(invested)
    totals = {"income_minor": 52468, "expenses_minor": -500, "net_minor": 51968,
              **NO_TRANSFERS}
    assert result["currencies"] == [{"currency": "USD", "months": [
        {"month": "2026-01", **totals}], "totals": totals}]
    by_tag = reports.cashflow(invested, by="tag")
    assert by_tag["currencies"] == [{"currency": "USD", "tags": [
        {"tag": "inv", "income_minor": 1234, "expenses_minor": -500, "net_minor": 734,
         **NO_TRANSFERS, "txn_count": 2},
        {"tag": "(untagged)", "income_minor": 51234, "expenses_minor": 0,
         "net_minor": 51234, **NO_TRANSFERS, "txn_count": 2}], "totals": totals}]
    assert reports.cashflow(invested, tag="inv")["currencies"][0]["totals"] == {
        "income_minor": 1234, "expenses_minor": -500, "net_minor": 734, **NO_TRANSFERS}
    for found in (result, by_tag):
        assert any("internal movements" in n for n in found["notes"])


def test_bank_only_reports_unchanged_by_the_internal_exclusion(conn):
    # No txn_investment rows: the exclusion changes nothing (the values the reports gave
    # before #42).
    accounts.add_account(conn, name="Checking", type="checking")
    categories.add_category(conn, name="Food", kind="expense")
    _txn(conn, "Checking", "2026-01-05", -5000, "Food")
    _txn(conn, "Checking", "2026-01-06", 7000)
    _txn(conn, "Checking", "2026-01-07", -300)
    assert conn.execute("SELECT COUNT(*) FROM txn_investment").fetchone()[0] == 0
    assert reports.spending(conn)["currencies"] == [{"currency": "USD", "total_minor": 5300,
                                                     "rows": [
        {"category": "Food", "spend_minor": 5000, "txn_count": 1, "share_pct": 94.3},
        {"category": "(uncategorized)", "spend_minor": 300, "txn_count": 1,
         "share_pct": 5.7}]}]
    totals = {"income_minor": 7000, "expenses_minor": -5300, "net_minor": 1700,
              **NO_TRANSFERS}
    assert reports.cashflow(conn)["currencies"] == [{"currency": "USD", "months": [
        {"month": "2026-01", **totals}], "totals": totals}]

"""Read-only reports over the ledger: spending by category, cash flow, the per-owner ledger and
net worth.

Shared by the CLI (``pf report``) and the MCP wrapper. Every report only reads: no writes, no
transactions. Money is summed in SQL integer arithmetic (minor units) and always grouped by
currency, never summed across currencies or converted.

**Common filters.** A period is ``month`` (``YYYY-MM``) or ``from_date`` / ``to_date``
(inclusive ISO dates on ``posted_on``; either bound alone is open-ended; neither means all
time), never both. ``owner`` names an existing owner and filters by each transaction's derived
owner (the ``txn_owner`` view: its override, else the account's owner on ``posted_on``).
``tag`` names an existing tag (any case) and keeps only the transactions carrying it.

**Linked transfers** (both legs of a ``transfer_link``) are excluded from spending and cash
flow. An unlinked one-sided transfer is read by its category like any other row: in a
transfer-kind category it is in no income, expense or spending figure, and cash flow shows it
separately; uncategorized, it counts by sign until it is given a transfer-kind category.

**Internal investment movements** (``txn_investment.internal = 1``: buys, sells and
reinvestments an investment statement imported, which only move money between cash and holdings
inside the account) are excluded from spending and cash flow, whatever their category. The
investment account's contributions, withdrawals, income and fees stay ordinary rows.

**Spending** (``by="category"`` or ``"tag"``) includes, in the period, the unlinked transactions in
expense-kind categories (every sign, so a refund reduces its category's spend) plus the
uncategorized outflows, shown as an explicit ``(uncategorized)`` row. Excluded: income-kind
categories (even an outflow, such as a reversed paycheck), transfer-kind categories (an
unlinked one-sided transfer categorized as a transfer is not spending; cash flow shows it
separately, as a transfer in or out) and uncategorized inflows (they count as cash-flow
income). Each row is its exact category path, with no roll-up to parents; ``spend_minor`` is
the negated sum, so it may be zero or negative when refunds exceed outflows.

**Itemized transactions** (``txn_part``) are read by their parts. Spending and cash flow work
on lines: a transaction without parts is one line (its own category, amount and tags); a
transaction with parts is one line per part (the part's category and amount, and the part's
tags plus the transaction's). Spending applies its category-kind rules to each line, cash flow
splits off the transfer-kind lines and classifies the others by sign, and the ``tag`` filter
keeps the lines carrying the tag. Period, owner and the linked-transfer and internal-movement
exclusions still apply to the transaction, so every part goes with it. A row's ``txn_count``
counts transactions, each once. The notes say so only when a part was read.

**Grouping by tag** (spending and cash flow, ``by="tag"``) applies the same inclusion rules and
gives one row per tag, plus ``(untagged)`` last. It is non-additive: a line (a part, or an
unitemized transaction) with several tags is in each of their rows, so the rows may sum to more
than the total, which is always the de-duplicated total of the ungrouped report with the same
filters.

**Cash flow** gives, per currency and month, income (the positive amounts), expenses (the
negative amounts, kept signed) and net over the lines that are uncategorized or in an income-
or expense-kind category. Lines in transfer-kind categories are in none of the three: they are
summed apart as transfers in and transfers out (kept signed) and counted in
``transfer_line_count``, so that one categorized as a transfer by mistake still shows.
``net_minor + transfers_in_minor + transfers_out_minor`` is the sum of every line, which this
report gave as net before it separated them.

**Owner ledger** lists the linked transfers whose two legs have different derived owners,
dated by the out leg, one row per link: ``from_owner`` (the out leg's owner) paid
``amount_minor`` to ``to_owner``. Rows are grouped by currency and owner pair (the two names
sorted: ``first``, ``second``); the running ``balance_minor`` starts at 0 at the start of the
selected period, a payment by ``first`` adds and a payment by ``second`` subtracts, so a
positive balance means ``first`` is owed. With ``owner``, only pairs involving that owner.

**Carried balance.** At each owner change of an account (a non-initial owner period) the
ledger also has a ``carried`` row dated on the boundary: the account balance from the
transactions posted before that date (all of them, whatever their override), per currency,
moved from the previous owner to the new one (a negative balance runs the other way; zero
gives no row). It is derived here, never stored. No opening balance is stored, so it omits one
the history does not show. Spending and cash flow are flows and have no carried rows.

**Net worth** takes its balances from snapshots (``balance_snapshot``), never transactions:
per account, its latest balance on or before each date (same date: statement, then manual,
then backfill), subtotalled by account group (:func:`accounts.effective_group`) and totalled
per currency in Python ints. The owner filter and the household split use each account's
owner on that date; an account closed on or before a date is out of scope on it
(:func:`net_worth`). At the report date each balance older than ``stale_days`` is flagged
``stale``, and a reconciliation lists the pairs of consecutive balances that the account's
transactions in between do not explain, noting rows near a pair's dates that may account for
the difference as a timing effect.
"""

from __future__ import annotations

import calendar
import re
import sqlite3
from bisect import bisect_left, bisect_right
from datetime import date, timedelta

from . import accounts, balances, db, ledger, tags

UNCATEGORIZED = "(uncategorized)"
UNTAGGED = "(untagged)"
STALE_DAYS = 45  # net worth: a balance older than this many days is stale

_MONTH = re.compile(r"\d{4}-\d{2}")

_NOT_LINKED = ("NOT EXISTS (SELECT 1 FROM transfer_link l "
               "WHERE l.out_txn_id = t.txn_id OR l.in_txn_id = t.txn_id)")

_NOT_INTERNAL = ("NOT EXISTS (SELECT 1 FROM txn_investment v "
                 "WHERE v.txn_id = t.txn_id AND v.internal = 1)")

_NOTE_INTERNAL = ("buys, sells and reinvestments inside an investment account are internal "
                  "movements between cash and holdings and are excluded")
_NOTE_LINKED = ("linked transfers (both legs) are excluded; an unlinked one-sided transfer "
                "is read by its category like any other transaction")
_NOTE_TAG_GROUPING = ("grouping by tag is non-additive: a transaction with several tags is in "
                      "each of their rows, so the rows may sum to more than the total, which "
                      "counts every transaction once; (untagged) holds the rest")
_NOTE_CARRIED_FLOWS = ("the carried balance at an owner change is a balance, not a flow, so it "
                       "is not a row here; the owner ledger reports it")
_NOTE_FLOW_KINDS = ("income, expenses and net count the income-kind, expense-kind and "
                    "uncategorized lines, by sign; transfer-kind lines are only in "
                    "transfers_in_minor and transfers_out_minor, outside the net")
_NOTE_FLOW_TRANSFERS = ("net_minor + transfers_in_minor + transfers_out_minor is what this report "
                        "gave as net before it separated transfer-kind lines; those lines are in "
                        "no income or expense figure of any report, and transfer_line_count says "
                        "how many there are")
_NOTE_PARTS = ("an itemized transaction is read by its parts: each part counts with its own "
               "amount under its own category and its own tags plus the transaction's tags")


def _filters(conn: sqlite3.Connection, *, month: str | None, from_date: str | None,
             to_date: str | None, owner: str | None) -> tuple[dict, int | None]:
    """The period ``{"month", "from", "to"}`` and the owner id (None: every owner)."""
    if month is not None and (from_date is not None or to_date is not None):
        raise ValueError("pass either --month or --from/--to, not both")
    if month is not None:
        if not isinstance(month, str) or not _MONTH.fullmatch(month) or \
                not 1 <= int(month[5:]) <= 12 or int(month[:4]) < 1:
            raise ValueError(f"month must be a real month as YYYY-MM, got {month!r}")
        year, mon = int(month[:4]), int(month[5:])
        from_date = f"{month}-01"
        to_date = f"{month}-{calendar.monthrange(year, mon)[1]:02d}"
    else:
        from_date = accounts.clean_date(from_date, "--from date")
        to_date = accounts.clean_date(to_date, "--to date")
        if from_date and to_date and to_date < from_date:
            raise ValueError(f"--to ({to_date}) is before --from ({from_date})")
    oid = accounts.owner_id(conn, owner) if owner is not None else None
    return {"month": month, "from": from_date, "to": to_date}, oid


def _where(period: dict, oid: int | None, column: str = "t.posted_on",
           owner_column: str = "tw.owner_id") -> tuple[list[str], list]:
    where, params = [], []
    if period["from"]:
        where.append(f"{column} >= ?")
        params.append(period["from"])
    if period["to"]:
        where.append(f"{column} <= ?")
        params.append(period["to"])
    if oid is not None:
        where.append(f"{owner_column} = ?")
        params.append(oid)
    return where, params


def _tag(conn: sqlite3.Connection, tag: str | None, where: list[str],
         params: list) -> str | None:
    """Add the line-level ``tag`` filter to ``where`` / ``params`` (a line carries the tag
    when its transaction or, for a part, the part does; ``p`` must be joined by
    :data:`_PART_JOIN`); returns the tag's stored name."""
    if tag is None:
        return None
    tid = tags.tag_id(conn, tag)
    where.append("(EXISTS (SELECT 1 FROM txn_tag xf WHERE xf.txn_id = t.txn_id "
                 "AND xf.tag_id = ?) OR EXISTS (SELECT 1 FROM txn_part_tag pf "
                 "WHERE pf.txn_part_id = p.txn_part_id AND pf.tag_id = ?))")
    params += [tid, tid]
    return conn.execute("SELECT name FROM tag WHERE tag_id = ?", (tid,)).fetchone()["name"]


# A line is an unitemized transaction, or one part of an itemized one (txn_part.category_id is
# NOT NULL and amount_minor non-zero, so a NULL p column means the transaction has no parts).
_PART_JOIN = "LEFT JOIN txn_part p ON p.txn_id = t.txn_id "
_LINE_CATEGORY = "COALESCE(p.category_id, t.category_id)"
_LINE_AMOUNT = "COALESCE(p.amount_minor, t.amount_minor)"
# A line's effective tags: the transaction's plus, for a part, the part's (UNION: once each).
_LINE_TAG_JOIN = ("LEFT JOIN tag g ON g.tag_id IN (SELECT tag_id FROM txn_tag "
                  "WHERE txn_id = t.txn_id UNION SELECT tag_id FROM txn_part_tag "
                  "WHERE txn_part_id = p.txn_part_id) ")

# The figures of every cash-flow row (month, tag, totals), in order.
_FLOW_KEYS = ("income_minor", "expenses_minor", "net_minor", "transfers_in_minor",
              "transfers_out_minor", "transfer_line_count")


def _flow_figures(row: sqlite3.Row) -> dict[str, int]:
    """The :data:`_FLOW_KEYS` of one cash-flow query row, with the net computed."""
    net = row["income_minor"] + row["expenses_minor"]
    return {key: net if key == "net_minor" else row[key] for key in _FLOW_KEYS}


def _tag_sort(name: str | None) -> tuple:
    return (name is None, (name or "").casefold(), name or "")


def _owner_name(conn: sqlite3.Connection, oid: int | None) -> str | None:
    if oid is None:
        return None
    return conn.execute("SELECT name FROM owner WHERE owner_id = ?", (oid,)).fetchone()["name"]


def spending(conn: sqlite3.Connection, *, by: str = "category", month: str | None = None,
             from_date: str | None = None, to_date: str | None = None,
             owner: str | None = None, tag: str | None = None) -> dict:
    """Spending per category path (or tag) and currency (see the module docstring).

    Returns ``{"report": "spending", "by", "period", "owner", "tag", "currencies":
    [{"currency", "total_minor", "rows": [{"category", "spend_minor", "txn_count",
    "share_pct"}]}], "notes"}``. Rows are by spend (descending), then path, with
    ``(uncategorized)`` last; ``share_pct`` is a display ratio (None when the total is not
    positive). With ``by="tag"`` each row has ``tag`` instead of ``category`` (``(untagged)``
    last), and ``total_minor`` stays the ungrouped total.
    """
    db.require_migrated(conn)
    if by not in ("category", "tag"):
        raise ValueError(f"spending can be grouped by category or tag, got {by!r}")
    period, oid = _filters(conn, month=month, from_date=from_date, to_date=to_date,
                           owner=owner)
    where, params = _where(period, oid)
    tag_name = _tag(conn, tag, where, params)
    where += [_NOT_LINKED, _NOT_INTERNAL,
              f"(c.kind = 'expense' OR ({_LINE_CATEGORY} IS NULL AND {_LINE_AMOUNT} < 0))"]
    base = ("FROM txn t JOIN txn_owner tw ON tw.txn_id = t.txn_id " + _PART_JOIN +
            f"LEFT JOIN category_path c ON c.category_id = {_LINE_CATEGORY} ")
    sql = (f"SELECT t.currency, c.path AS label, -SUM({_LINE_AMOUNT}) AS spend_minor, "
           "COUNT(DISTINCT t.txn_id) AS txn_count, COUNT(p.txn_part_id) AS part_lines " +
           base + "WHERE " + " AND ".join(where) + " GROUP BY t.currency, c.path")
    if by == "tag":
        sql = (f"SELECT t.currency, g.name AS label, -SUM({_LINE_AMOUNT}) AS spend_minor, "
               "COUNT(DISTINCT t.txn_id) AS txn_count " + base + _LINE_TAG_JOIN +
               "WHERE " + " AND ".join(where) + " GROUP BY t.currency, g.tag_id")
    key, empty = ("tag", UNTAGGED) if by == "tag" else ("category", UNCATEGORIZED)
    groups: dict[str, list[dict]] = {}
    part_lines = 0
    for row in conn.execute(sql, params):
        if by == "category":
            part_lines += row["part_lines"]
        groups.setdefault(row["currency"], []).append({
            key: row["label"] if row["label"] is not None else empty,
            "spend_minor": row["spend_minor"],
            "txn_count": row["txn_count"],
        })
    totals = {}
    if by == "tag":  # the de-duplicated total: every line once
        for row in conn.execute(
            f"SELECT t.currency, -SUM({_LINE_AMOUNT}) AS total, "
            "COUNT(p.txn_part_id) AS part_lines " + base +
            "WHERE " + " AND ".join(where) + " GROUP BY t.currency", params):
            totals[row["currency"]] = row["total"]
            part_lines += row["part_lines"]
    currencies = []
    for currency in sorted(groups):
        rows = groups[currency]
        rows.sort(key=lambda r: (r[key] == empty, -r["spend_minor"], r[key]))
        total = totals[currency] if by == "tag" else sum(r["spend_minor"] for r in rows)
        for r in rows:
            r["share_pct"] = round(100 * r["spend_minor"] / total, 1) if total > 0 else None
        currencies.append({"currency": currency, "total_minor": total, "rows": rows})
    notes = [
        _NOTE_LINKED,
        _NOTE_INTERNAL,
        "income-kind categories are excluded, even an outflow in one",
        "transfer-kind categories are excluded (cash flow shows them separately, as transfers "
        "in and out)",
        "uncategorized inflows are excluded (they count as cash-flow income); "
        "uncategorized outflows are shown as (uncategorized)",
        "refunds (positive amounts) in an expense category reduce that category's spend",
        _NOTE_CARRIED_FLOWS,
    ]
    if part_lines:
        notes.append(_NOTE_PARTS)
    if by == "tag":
        notes.append(_NOTE_TAG_GROUPING)
    return {
        "report": "spending", "by": by, "period": period,
        "owner": _owner_name(conn, oid), "tag": tag_name, "currencies": currencies,
        "notes": notes,
    }


def cashflow(conn: sqlite3.Connection, *, month: str | None = None,
             from_date: str | None = None, to_date: str | None = None,
             owner: str | None = None, by: str = "month", tag: str | None = None) -> dict:
    """Income, expenses and net per currency and month, or per tag (see the module docstring).

    Returns ``{"report": "cashflow", "by", "period", "owner", "tag", "currencies":
    [{"currency", "months": [{"month", *figures}], "totals": {*figures}}], "notes"}``, where
    the figures are ``income_minor``, ``expenses_minor``, ``net_minor``,
    ``transfers_in_minor``, ``transfers_out_minor`` and ``transfer_line_count``.
    ``expenses_minor`` and ``transfers_out_minor`` are signed (<= 0); ``net_minor`` is income
    plus expenses, without the transfer-kind lines, which only the last three figures count.
    Only months with transactions are listed (one with only transfer-kind lines too),
    ascending. With ``by="tag"`` each currency has ``tags`` (``[{"tag", *figures,
    "txn_count"}]`` by name, ``(untagged)`` last) instead of ``months``, and ``totals`` stays
    the ungrouped total.
    """
    db.require_migrated(conn)
    if by not in ("month", "tag"):
        raise ValueError(f"cash flow can be grouped by month or tag, got {by!r}")
    period, oid = _filters(conn, month=month, from_date=from_date, to_date=to_date,
                           owner=owner)
    where, params = _where(period, oid)
    tag_name = _tag(conn, tag, where, params)
    where += [_NOT_LINKED, _NOT_INTERNAL]
    # IS / IS NOT: an uncategorized line has a NULL kind and is not a transfer.
    sums = ", ".join(
        f"SUM(CASE WHEN c.kind {test} 'transfer' AND {_LINE_AMOUNT} {sign} 0 "
        f"THEN {_LINE_AMOUNT} ELSE 0 END) AS {key}"
        for key, test, sign in (("income_minor", "IS NOT", ">"), ("expenses_minor", "IS NOT", "<"),
                                ("transfers_in_minor", "IS", ">"),
                                ("transfers_out_minor", "IS", "<")))
    sums += ", SUM(CASE WHEN c.kind IS 'transfer' THEN 1 ELSE 0 END) AS transfer_line_count "
    base = ("FROM txn t JOIN txn_owner tw ON tw.txn_id = t.txn_id " + _PART_JOIN +
            f"LEFT JOIN category c ON c.category_id = {_LINE_CATEGORY} ")
    sql = ("SELECT t.currency, substr(t.posted_on, 1, 7) AS month, "
           "COUNT(p.txn_part_id) AS part_lines, " + sums + base +
           "WHERE " + " AND ".join(where) + " GROUP BY t.currency, month "
           "ORDER BY t.currency, month")
    groups: dict[str, list[dict]] = {}
    part_lines = 0
    for row in conn.execute(sql, params):
        part_lines += row["part_lines"]
        groups.setdefault(row["currency"], []).append({
            "month": row["month"], **_flow_figures(row),
        })
    by_tag: dict[str, list[dict]] = {}
    if by == "tag":
        for row in conn.execute(
            "SELECT t.currency, g.name, COUNT(DISTINCT t.txn_id) AS txn_count, " + sums +
            base + _LINE_TAG_JOIN + "WHERE " + " AND ".join(where) +
            " GROUP BY t.currency, g.tag_id", params,
        ):
            by_tag.setdefault(row["currency"], []).append({
                "tag": row["name"], **_flow_figures(row), "txn_count": row["txn_count"],
            })
    currencies = []
    for currency in sorted(groups):
        months = groups[currency]
        totals = {key: sum(m[key] for m in months) for key in _FLOW_KEYS}
        if by == "tag":
            rows = sorted(by_tag.get(currency, []), key=lambda r: _tag_sort(r["tag"]))
            for r in rows:
                r["tag"] = r["tag"] if r["tag"] is not None else UNTAGGED
            currencies.append({"currency": currency, "tags": rows, "totals": totals})
        else:
            currencies.append({"currency": currency, "months": months, "totals": totals})
    notes = [_NOTE_LINKED, _NOTE_INTERNAL, _NOTE_FLOW_KINDS, _NOTE_FLOW_TRANSFERS,
             _NOTE_CARRIED_FLOWS]
    if part_lines:
        notes.append(_NOTE_PARTS)
    if by == "tag":
        notes.append(_NOTE_TAG_GROUPING)
    return {
        "report": "cashflow", "by": by, "period": period, "owner": _owner_name(conn, oid),
        "tag": tag_name, "currencies": currencies, "notes": notes,
    }


_NET_WORTH_NOTES = [
    "balances keep their ledger sign: a debt (a card balance owed, a loan) is negative and "
    "is summed as a signed value",
    "totals are per currency; currencies are never added together or converted",
    "on one date the statement balance wins over a hand-entered (manual) one, which wins over "
    "a backfilled one",
    "each balance is the account's latest on or before the date and carries its own date and "
    "age, so a stale balance shows how old it is",
    "an account closed on or before a date is left out on that date",
    "accounts of owners outside the household are shown separately and are not in the total",
    "on the report date a balance older than stale_days days is flagged stale",
    "the reconciliation compares each pair of consecutive balances with every transaction "
    "posted after the first date up to and including the second (linked transfers included), "
    "lists only pairs that have transactions and do not match, and skips investment, "
    "retirement and valuation-only accounts, whose value moves without transactions; a "
    "listed pair whose difference equals the rows dated within 3 days of one of its dates "
    "(all rows on the nearest dates, or one import batch's rows on them), or one such group "
    "at each of its two dates when exactly one combination fits, carries explained_by naming "
    "those rows: the difference may be a timing effect at a period boundary rather than a "
    "missing row; check them",
]

# Types whose balance moves with the market, so transactions never explain it.
_NOT_RECONCILED_TYPES = ("investment", "retirement")

# Reconciliation: rows dated within this many days of a balance date may explain a difference
# as a timing effect at the period boundary ("a day or two", plus one day of margin).
_BOUNDARY_DAYS = 3

# A reconciled ledger row: (posted_on, txn_id, amount_minor, import_batch_id).
_LedgerRow = tuple[str, int, int, int | None]
# A boundary candidate group: (txn ids, contribution sum, counted, rows, j nearest dates).
_Group = tuple[frozenset[int], int, bool, list[_LedgerRow], int]


def _shift(day: str, days: int) -> str:
    return (date.fromisoformat(day) + timedelta(days=days)).isoformat()


def _boundary_groups(rows: list[_LedgerRow], dates: list[str], boundary: str, d1: str,
                     d2: str) -> list[_Group]:
    """The candidate groups near one balance date of the pair (d1, d2): on each side of it
    (before: up to ``_BOUNDARY_DAYS`` days before it, the date included; after: up to that
    many days after it), for the j nearest posting dates, every row on them (the day group),
    then each import batch's rows on them when that is a proper subset. A side never crosses
    the other balance date, so it lies wholly inside the window (d1, d2] or wholly outside it.
    Ordered by j, then before side, then after side, then day group, then batch id; a group
    whose rows repeat an earlier group's is dropped. A row inside the window contributes
    ``-amount_minor`` (counted, not in the balance change), one outside ``+amount_minor``."""
    if boundary == d1:
        before = (bisect_left(dates, _shift(d1, -_BOUNDARY_DAYS)), bisect_right(dates, d1))
        after = (bisect_right(dates, d1),
                 bisect_right(dates, min(_shift(d1, _BOUNDARY_DAYS), d2)))
    else:
        before = (max(bisect_left(dates, _shift(d2, -_BOUNDARY_DAYS)), bisect_right(dates, d1)),
                  bisect_right(dates, d2))
        after = (bisect_right(dates, d2), bisect_right(dates, _shift(d2, _BOUNDARY_DAYS)))
    sides = []
    for (lo, hi), descending in ((before, True), (after, False)):
        side = rows[lo:hi]
        side_dates = sorted({r[0] for r in side}, reverse=descending)
        counted = bool(side_dates) and d1 < side_dates[0] <= d2
        sides.append((side, side_dates, counted))
    groups: list[_Group] = []
    seen: set[frozenset[int]] = set()
    for j in range(1, max(len(side_dates) for _, side_dates, _ in sides) + 1):
        for side, side_dates, counted in sides:
            if j > len(side_dates):
                continue
            on = side_dates[:j]
            day = [r for r in side if r[0] in on]
            members = [day]
            for batch in sorted({r[3] for r in day if r[3] is not None}):
                subset = [r for r in day if r[3] == batch]
                if len(subset) < len(day):
                    members.append(subset)
            for group in members:
                ids = frozenset(r[1] for r in group)
                if ids in seen:
                    continue
                seen.add(ids)
                total = sum(r[2] for r in group)
                groups.append((ids, -total if counted else total, counted, group, j))
    return groups


def _explanation_part(boundary: str, group: _Group) -> dict:
    return {"boundary_as_of": boundary, "counted": group[2],
            "rows": [{"txn_id": r[1], "posted_on": r[0], "amount_minor": r[2]}
                     for r in sorted(group[3], key=lambda r: (r[0], r[1]))]}


def _boundary_explanation(rows: list[_LedgerRow], dates: list[str], d1: str, d2: str,
                          difference: int) -> list[dict] | None:
    """Boundary rows that account exactly for a listed pair's ``difference``, or None. First
    one group near either date (the first match by j, then d1 before d2, then each date's
    group order); else one group near d1 plus a disjoint one near d2, accepted only when
    exactly one distinct row set matches (an ambiguous match is treated as coincidence)."""
    near = [_boundary_groups(rows, dates, d1, d1, d2), _boundary_groups(rows, dates, d2, d1, d2)]
    top = max((g[4] for groups in near for g in groups), default=0)
    for j in range(1, top + 1):
        for boundary, groups in zip((d1, d2), near, strict=True):
            for g in groups:
                if g[4] == j and g[1] == difference:
                    return [_explanation_part(boundary, g)]
    matches: dict[frozenset[int], tuple[_Group, _Group]] = {}
    for g1 in near[0]:
        for g2 in near[1]:
            if g1[1] + g2[1] == difference and not g1[0] & g2[0]:
                matches.setdefault(g1[0] | g2[0], (g1, g2))
                if len(matches) > 1:
                    return None
    if len(matches) != 1:
        return None
    ((g1, g2),) = matches.values()
    return [_explanation_part(d1, g1), _explanation_part(d2, g2)]


def _reconcile(conn: sqlite3.Connection, rows: list[dict],
               best: dict[int, dict[str, tuple[int, int, str]]],
               snapshot_dates: dict[int, list[str]], as_of: str,
               from_date: str | None) -> list[dict]:
    """Pairs of consecutive chosen snapshots (d1 < d2 <= ``as_of``; d1 >= ``from_date`` when
    given) of the accounts in ``rows`` whose transactions with d1 < posted_on <= d2 do not sum
    to the balance change. Investment, retirement and valuation-only accounts are skipped, and
    so is a pair with no transactions. Sums are Python ints in the account's currency. A
    listed pair whose difference boundary rows account for carries ``explained_by``
    (:func:`_boundary_explanation`)."""
    wanted = {r["account_id"]: r for r in rows
              if r["type"] not in _NOT_RECONCILED_TYPES and not r["valuation_only"]}
    if not wanted:
        return []
    ledger_dates: dict[int, list[str]] = {}
    ledger_rows: dict[int, list[_LedgerRow]] = {}
    prefix: dict[int, list[int]] = {}
    for r in conn.execute("SELECT t.txn_id, t.account_id, t.posted_on, t.amount_minor, "
                          "t.import_batch_id FROM txn t "
                          "JOIN account a ON a.account_id = t.account_id "
                          "AND t.currency = a.currency "
                          "ORDER BY t.account_id, t.posted_on, t.txn_id"):
        if r["account_id"] not in wanted:
            continue
        ledger_dates.setdefault(r["account_id"], []).append(r["posted_on"])
        ledger_rows.setdefault(r["account_id"], []).append(
            (r["posted_on"], r["txn_id"], r["amount_minor"], r["import_batch_id"]))
        sums = prefix.setdefault(r["account_id"], [0])
        sums.append(sums[-1] + r["amount_minor"])
    found = []
    for aid, row in wanted.items():
        chosen = [d for d in snapshot_dates.get(aid, []) if d <= as_of]
        dates, sums = ledger_dates.get(aid, []), prefix.get(aid, [0])
        account_rows = ledger_rows.get(aid, [])
        for d1, d2 in zip(chosen, chosen[1:], strict=False):
            if from_date is not None and d1 < from_date:
                continue
            i1, i2 = bisect_right(dates, d1), bisect_right(dates, d2)
            count, total = i2 - i1, sums[i2] - sums[i1]
            _, b1, s1 = best[aid][d1]
            _, b2, s2 = best[aid][d2]
            if count == 0 or total == b2 - b1:
                continue
            entry = {
                "account_id": aid, "account": row["account"], "currency": row["currency"],
                "from_as_of": d1, "from_minor": b1, "from_source": s1,
                "to_as_of": d2, "to_minor": b2, "to_source": s2,
                "balance_change_minor": b2 - b1, "txn_count": count,
                "txn_total_minor": total, "difference_minor": b2 - b1 - total,
            }
            explained = _boundary_explanation(account_rows, dates, d1, d2,
                                              entry["difference_minor"])
            if explained is not None:
                entry["explained_by"] = explained
            found.append(entry)
    found.sort(key=lambda r: (r["currency"], r["account"], r["from_as_of"]))
    return found


def _period_ends(start: str, end: str, every: str) -> list[str]:
    """Each month end (or quarter end: 03-31, 06-30, 09-30, 12-31) d with start <= d < end."""
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    year, month = first.year, first.month
    ends = []
    while True:
        d = date(year, month, calendar.monthrange(year, month)[1])
        if d >= last:
            return ends
        if d >= first and (every == "month" or month % 3 == 0):
            ends.append(d.isoformat())
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


def net_worth(conn: sqlite3.Connection, *, as_of: str | None = None, every: str | None = None,
              from_date: str | None = None, owner: str | None = None,
              household: list[str] | None = None, stale_days: int = STALE_DAYS) -> dict:
    """What the accounts were worth on ``as_of`` (default today), with a series of earlier
    points. Read-only; balances come only from ``balance_snapshot`` (never from transactions)
    and are summed as Python ints per currency.

    Per account in scope on a date P (not closed on or before P; with ``owner``, the owner on
    P is that owner): its latest snapshot on or before P (same date: statement, manual,
    backfill), with that snapshot's date, source and age in days. ``household`` (owner names;
    None means every owner) splits the accounts by their owner on P: the household's are in
    the group subtotals and the total, the others' only in ``outside_household``.

    At ``as_of`` each account row also has ``stale``: True when its balance is more than
    ``stale_days`` (default :data:`STALE_DAYS`, an integer >= 0) days old; False when it has
    no balance. ``reconciliation`` lists, for the accounts in scope at ``as_of`` other than
    investment, retirement and valuation-only ones, each pair of consecutive chosen snapshots
    (d1 < d2 <= ``as_of``, d1 >= ``from_date`` when given) whose transactions with
    d1 < ``posted_on`` <= d2 (every one, linked transfers included) do not sum to the balance
    change; a pair with no transactions is not listed.

    Returns ``{"report": "net_worth", "as_of", "every", "from", "owner", "household" (sorted
    names or None), "accounts": [{"account_id", "account", "type", "currency", "group",
    "valuation_only", "owner", "household", "balance_minor", "snapshot_as_of", "source",
    "age_days", "stale", "documents"}] (at ``as_of``, by currency, group and name; the four
    before ``stale`` None when there is no balance; ``documents`` the chosen balance's
    FilingCabinet references ``[{"sha256", "note"}]``, ``[]`` with no balance or a statement
    one, whose document is its import batch's), "currencies": [{"currency", "groups":
    [{"group", "subtotal_minor", "account_count"}], "total_minor", "outside_household":
    [{"owner", "subtotal_minor"}], "outside_household_minor"}] (each currency with at least
    one balance), "series": [{"as_of", "currencies"}], "notes", "stale_days",
    "reconciliation": [{"account_id", "account", "currency", "from_as_of", "from_minor",
    "from_source", "to_as_of", "to_minor", "to_source", "balance_change_minor", "txn_count",
    "txn_total_minor", "difference_minor", "explained_by" (only when boundary rows account
    for the difference: ``[{"boundary_as_of", "counted", "rows": [{"txn_id", "posted_on",
    "amount_minor"}]}]``, one or two parts)}] (by currency, account name and
    ``from_as_of``)}``. With ``every`` (``month`` | ``quarter``) the series is each month or
    quarter end from ``from_date`` (else the first in-scope snapshot date)
    up to, but not including, ``as_of``, then ``as_of``; without it, each date from
    ``from_date`` to ``as_of`` on which an in-scope account has a snapshot.
    """
    db.require_migrated(conn)
    stale_days = ledger._bounded_int(stale_days, "stale days", 0)
    as_of = accounts.clean_date(as_of, "--as-of date") or date.today().isoformat()
    if every is not None and every not in ("month", "quarter"):
        raise ValueError(f"every must be month or quarter, got {every!r}")
    from_date = accounts.clean_date(from_date, "--from date")
    if from_date is not None and from_date > as_of:
        raise ValueError(f"--from date {from_date} is after --as-of {as_of}")
    oid = accounts.owner_id(conn, owner) if owner is not None else None
    household_ids = None
    if household is not None:
        if not isinstance(household, list | tuple) or not household or \
                not all(isinstance(name, str) for name in household):
            raise ValueError("household must be a non-empty list of owner names")
        household_ids = {accounts.owner_id(conn, name) for name in household}

    owner_names = {r["owner_id"]: r["name"] for r in conn.execute(
        "SELECT owner_id, name FROM owner")}
    accts = [dict(r) for r in conn.execute(
        "SELECT account_id, name, type, currency, closed_on, account_group, valuation_only "
        "FROM account ORDER BY account_id")]
    periods: dict[int, tuple[list[str], list[int]]] = {}
    for r in conn.execute("SELECT account_id, effective_from, owner_id "
                          "FROM account_owner_period ORDER BY account_id, effective_from"):
        starts, owners = periods.setdefault(r["account_id"], ([], []))
        starts.append(r["effective_from"])
        owners.append(r["owner_id"])
    rank = {source: n for n, source in enumerate(balances.PRECEDENCE)}
    best: dict[int, dict[str, tuple[int, int, str]]] = {}
    snapshot_ids: dict[tuple[int, str, str], int] = {}
    for r in conn.execute("SELECT balance_snapshot_id, account_id, as_of, balance_minor, "
                          "source FROM balance_snapshot"):
        snapshot_ids[(r["account_id"], r["as_of"], r["source"])] = r["balance_snapshot_id"]
        candidate = (rank.get(r["source"], len(rank)), r["balance_minor"], r["source"])
        kept = best.setdefault(r["account_id"], {})
        if r["as_of"] not in kept or candidate[0] < kept[r["as_of"]][0]:
            kept[r["as_of"]] = candidate
    snapshot_dates = {aid: sorted(by_date) for aid, by_date in best.items()}
    documents = balances._documents(conn)

    def owner_on(aid: int, on: str) -> int | None:
        starts, owners = periods.get(aid, ([], []))
        i = bisect_right(starts, on)
        return owners[i - 1] if i else None

    def in_scope(acct: dict, on: str) -> bool:
        if acct["closed_on"] is not None and acct["closed_on"] <= on:
            return False
        return oid is None or owner_on(acct["account_id"], on) == oid

    def point(on: str) -> tuple[list[dict], list[dict]]:
        rows, sums = [], {}
        for acct in accts:
            if not in_scope(acct, on):
                continue
            aid, who = acct["account_id"], owner_on(acct["account_id"], on)
            dates = snapshot_dates.get(aid, [])
            i = bisect_right(dates, on)
            snapshot = dates[i - 1] if i else None
            valuation_only = bool(acct["valuation_only"])
            row = {"account_id": aid, "account": acct["name"], "type": acct["type"],
                   "currency": acct["currency"],
                   "group": accounts.effective_group(acct["type"], acct["account_group"],
                                                     valuation_only),
                   "valuation_only": valuation_only, "owner": owner_names.get(who),
                   "household": household_ids is None or who in household_ids,
                   "balance_minor": None, "snapshot_as_of": None, "source": None,
                   "age_days": None, "stale": False, "documents": []}
            rows.append(row)
            if snapshot is None:
                continue
            _, balance, source = best[aid][snapshot]
            row.update(balance_minor=balance, snapshot_as_of=snapshot, source=source,
                       age_days=(date.fromisoformat(on) - date.fromisoformat(snapshot)).days,
                       documents=documents.get(snapshot_ids[(aid, snapshot, source)], []))
            row["stale"] = row["age_days"] > stale_days
            entry = sums.setdefault(acct["currency"], ({}, {}))
            if row["household"]:
                subtotal, count = entry[0].get(row["group"], (0, 0))
                entry[0][row["group"]] = (subtotal + balance, count + 1)
            else:
                entry[1][row["owner"]] = entry[1].get(row["owner"], 0) + balance
        currencies = []
        for currency in sorted(sums):
            groups, outside = sums[currency]
            currencies.append({
                "currency": currency,
                "groups": [{"group": g, "subtotal_minor": s, "account_count": n}
                           for g, (s, n) in sorted(groups.items())],
                "total_minor": sum(s for s, _ in groups.values()),
                "outside_household": [{"owner": o, "subtotal_minor": s}
                                      for o, s in sorted(outside.items())],
                "outside_household_minor": sum(outside.values()),
            })
        rows.sort(key=lambda r: (r["currency"], r["group"], r["account"]))
        return rows, currencies

    in_scope_dates = sorted({d for acct in accts for d in snapshot_dates.get(
        acct["account_id"], []) if d <= as_of and in_scope(acct, d)})
    if every is not None:
        start = from_date or (in_scope_dates[0] if in_scope_dates else None)
        points = [] if start is None else [*_period_ends(start, as_of, every), as_of]
    else:
        points = [d for d in in_scope_dates if from_date is None or d >= from_date]
    rows, currencies = point(as_of)
    return {
        "report": "net_worth", "as_of": as_of, "every": every, "from": from_date,
        "owner": _owner_name(conn, oid),
        "household": None if household_ids is None else sorted(
            owner_names[i] for i in household_ids),
        "accounts": rows, "currencies": currencies,
        "series": [{"as_of": p, "currencies": currencies if p == as_of else point(p)[1]}
                   for p in points],
        "notes": list(_NET_WORTH_NOTES), "stale_days": stale_days,
        "reconciliation": _reconcile(conn, rows, best, snapshot_dates, as_of, from_date),
    }


def _carried_rows(conn: sqlite3.Connection, period: dict,
                  oid: int | None) -> list[tuple[str, dict]]:
    """``(currency, row)`` for each owner boundary in the period with a non-zero balance.

    The balance is the sum of the account's transactions posted before the boundary (the
    ``txn_owner`` rule: a transaction on the boundary date is the new owner's), every one of
    them whatever its override, per transaction currency. A positive balance moves from the
    previous period's owner to the new one; a negative one the other way, as a positive amount.
    """
    where, params = _where(period, None, column="p.effective_from")
    sql = ("WITH b AS (SELECT p.account_owner_period_id AS pid, p.account_id, "
           "p.effective_from, p.owner_id AS new_id, "
           "(SELECT q.owner_id FROM account_owner_period q WHERE q.account_id = p.account_id "
           "AND q.effective_from < p.effective_from ORDER BY q.effective_from DESC LIMIT 1) "
           "AS old_id FROM account_owner_period p"
           + (" WHERE " + " AND ".join(where) if where else "") + ") "
           "SELECT b.effective_from, a.name AS account, t.currency, "
           "SUM(t.amount_minor) AS balance_minor, oo.name AS old_owner, "
           "no.name AS new_owner FROM b "
           "JOIN account a ON a.account_id = b.account_id "
           "JOIN owner oo ON oo.owner_id = b.old_id JOIN owner no ON no.owner_id = b.new_id "
           "JOIN txn t ON t.account_id = b.account_id AND t.posted_on < b.effective_from "
           "WHERE b.old_id IS NOT b.new_id")
    if oid is not None:
        sql += " AND (b.old_id = ? OR b.new_id = ?)"
        params += [oid, oid]
    sql += (" GROUP BY b.pid, t.currency HAVING SUM(t.amount_minor) <> 0 "
            "ORDER BY b.effective_from, a.name, t.currency")
    found = []
    for row in conn.execute(sql, params):
        balance = row["balance_minor"]
        old, new = row["old_owner"], row["new_owner"]
        found.append((row["currency"], {
            "kind": "carried", "posted_on": row["effective_from"],
            "from_owner": old if balance > 0 else new, "to_owner": new if balance > 0 else old,
            "amount_minor": abs(balance), "transfer_link_id": None, "out_txn_id": None,
            "in_txn_id": None, "account": row["account"],
        }))
    return found


def owner_ledger(conn: sqlite3.Connection, *, owner: str | None = None,
                 month: str | None = None, from_date: str | None = None,
                 to_date: str | None = None) -> dict:
    """Money moved between owners: linked transfers and carried balances (see the module
    docstring).

    Returns ``{"report": "owner_ledger", "period", "owner", "currencies": [{"currency",
    "pairs": [{"first", "second", "balance_minor", "rows": [{"kind", "posted_on",
    "from_owner", "to_owner", "amount_minor", "transfer_link_id", "out_txn_id", "in_txn_id",
    "account", "balance_minor"}]}]}], "notes"}``. ``kind`` is ``"transfer"`` (a linked
    transfer: ``account`` is None) or ``"carried"`` (``account`` names the account; the link
    and txn ids are None).
    """
    db.require_migrated(conn)
    period, oid = _filters(conn, month=month, from_date=from_date, to_date=to_date,
                           owner=owner)
    where, params = _where(period, None, column="o.posted_on")
    where.append("wo.owner_id IS NOT wi.owner_id")
    if oid is not None:
        where.append("(wo.owner_id = ? OR wi.owner_id = ?)")
        params += [oid, oid]
    sql = ("SELECT l.transfer_link_id, o.posted_on, o.currency, i.amount_minor, "
           "l.out_txn_id, l.in_txn_id, fo.name AS from_owner, ti.name AS to_owner "
           "FROM transfer_link l "
           "JOIN txn o ON o.txn_id = l.out_txn_id JOIN txn i ON i.txn_id = l.in_txn_id "
           "JOIN txn_owner wo ON wo.txn_id = l.out_txn_id "
           "JOIN txn_owner wi ON wi.txn_id = l.in_txn_id "
           "JOIN owner fo ON fo.owner_id = wo.owner_id "
           "JOIN owner ti ON ti.owner_id = wi.owner_id "
           "WHERE " + " AND ".join(where) +
           " ORDER BY o.currency, o.posted_on, l.transfer_link_id")
    found = [(row["currency"], {
        "kind": "transfer", "posted_on": row["posted_on"],
        "from_owner": row["from_owner"], "to_owner": row["to_owner"],
        "amount_minor": row["amount_minor"], "transfer_link_id": row["transfer_link_id"],
        "out_txn_id": row["out_txn_id"], "in_txn_id": row["in_txn_id"], "account": None,
    }) for row in conn.execute(sql, params)]
    found += _carried_rows(conn, period, oid)
    groups: dict[str, dict[tuple[str, str], list[dict]]] = {}
    for currency, r in found:
        pair = tuple(sorted((r["from_owner"], r["to_owner"])))
        groups.setdefault(currency, {}).setdefault(pair, []).append(r)
    currencies = []
    for currency in sorted(groups):
        pairs = []
        for (first, second), rows in sorted(groups[currency].items()):
            # by date; on one date the carried balance (start of day) before transfers
            rows.sort(key=lambda r: (r["posted_on"], r["kind"] != "carried",
                                     r["transfer_link_id"] or 0, r["account"] or ""))
            balance = 0
            for r in rows:
                balance += r["amount_minor"] if r["from_owner"] == first else -r["amount_minor"]
                r["balance_minor"] = balance
            pairs.append({"first": first, "second": second, "balance_minor": balance,
                          "rows": rows})
        currencies.append({"currency": currency, "pairs": pairs})
    return {
        "report": "owner_ledger", "period": period, "owner": _owner_name(conn, oid),
        "currencies": currencies,
        "notes": [
            "rows are linked transfers whose legs have different derived owners (kind "
            "transfer) and carried balances at owner changes (kind carried)",
            "a carried row is the account balance from the transactions on record before the "
            "owner-change date, every transaction counted whatever its owner or override, "
            "moved from the old owner to the new one on that date; a negative balance runs "
            "from the new owner to the old, and a zero balance gives no row",
            "a per-transaction owner override moves only that transaction and never changes "
            "the carried amount",
            "no opening balance is stored: when an account's history starts after it was "
            "opened, the carried amount omits that unknown opening balance",
            "a positive balance means the first-named owner of the pair is owed",
            "the running balance starts at 0 at the start of the selected period",
        ],
    }

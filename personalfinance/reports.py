"""Read-only reports over the ledger: spending by category, cash flow and the per-owner ledger.

Shared by the CLI (``pf report``) and the MCP wrapper. Every report only reads: no writes, no
transactions. Money is summed in SQL integer arithmetic (minor units) and always grouped by
currency, never summed across currencies or converted.

**Common filters.** A period is ``month`` (``YYYY-MM``) or ``from_date`` / ``to_date``
(inclusive ISO dates on ``posted_on``; either bound alone is open-ended; neither means all
time), never both. ``owner`` names an existing owner and filters by each transaction's derived
owner (the ``txn_owner`` view: its override, else the account's owner on ``posted_on``).
``tag`` names an existing tag (any case) and keeps only the transactions carrying it.

**Linked transfers** (both legs of a ``transfer_link``) are excluded from spending and cash
flow. An unlinked one-sided transfer stays an ordinary row.

**Internal investment movements** (``txn_investment.internal = 1``: buys, sells and
reinvestments an investment statement imported, which only move money between cash and holdings
inside the account) are excluded from spending and cash flow, whatever their category. The
investment account's contributions, withdrawals, income and fees stay ordinary rows.

**Spending** (``by="category"`` or ``"tag"``) includes, in the period, the unlinked transactions in
expense-kind categories (every sign, so a refund reduces its category's spend) plus the
uncategorized outflows, shown as an explicit ``(uncategorized)`` row. Excluded: income-kind
categories (even an outflow, such as a reversed paycheck), transfer-kind categories (an
unlinked one-sided transfer categorized as a transfer is not spending; it stays in cash flow)
and uncategorized inflows (they count as cash-flow income). Each row is its exact category
path, with no roll-up to parents; ``spend_minor`` is the negated sum, so it may be zero or
negative when refunds exceed outflows.

**Grouping by tag** (spending and cash flow, ``by="tag"``) applies the same inclusion rules and
gives one row per tag, plus ``(untagged)`` last. It is non-additive: a transaction with several
tags is in each of their rows, so the rows may sum to more than the total, which is always the
de-duplicated total of the ungrouped report with the same filters.

**Cash flow** covers every unlinked transaction in the period, of every category kind: per
currency and month, income (the positive amounts), expenses (the negative amounts, kept signed)
and net.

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
"""

from __future__ import annotations

import calendar
import re
import sqlite3

from . import accounts, db, tags

UNCATEGORIZED = "(uncategorized)"
UNTAGGED = "(untagged)"

_MONTH = re.compile(r"\d{4}-\d{2}")

_NOT_LINKED = ("NOT EXISTS (SELECT 1 FROM transfer_link l "
               "WHERE l.out_txn_id = t.txn_id OR l.in_txn_id = t.txn_id)")

_NOT_INTERNAL = ("NOT EXISTS (SELECT 1 FROM txn_investment v "
                 "WHERE v.txn_id = t.txn_id AND v.internal = 1)")

_NOTE_INTERNAL = ("buys, sells and reinvestments inside an investment account are internal "
                  "movements between cash and holdings and are excluded")
_NOTE_LINKED = ("linked transfers (both legs) are excluded; an unlinked one-sided transfer "
                "remains an ordinary transaction")
_NOTE_TAG_GROUPING = ("grouping by tag is non-additive: a transaction with several tags is in "
                      "each of their rows, so the rows may sum to more than the total, which "
                      "counts every transaction once; (untagged) holds the rest")
_NOTE_CARRIED_FLOWS = ("the carried balance at an owner change is a balance, not a flow, so it "
                       "is not a row here; the owner ledger reports it")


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
    """Add the ``tag`` filter to ``where`` / ``params``; returns the tag's stored name."""
    if tag is None:
        return None
    tid = tags.tag_id(conn, tag)
    where.append("EXISTS (SELECT 1 FROM txn_tag xf WHERE xf.txn_id = t.txn_id "
                 "AND xf.tag_id = ?)")
    params.append(tid)
    return conn.execute("SELECT name FROM tag WHERE tag_id = ?", (tid,)).fetchone()["name"]


_TAG_JOIN = ("LEFT JOIN txn_tag x ON x.txn_id = t.txn_id "
             "LEFT JOIN tag g ON g.tag_id = x.tag_id ")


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
              "(c.kind = 'expense' OR (t.category_id IS NULL AND t.amount_minor < 0))"]
    base = ("FROM txn t JOIN txn_owner tw ON tw.txn_id = t.txn_id "
            "LEFT JOIN category_path c ON c.category_id = t.category_id ")
    sql = ("SELECT t.currency, c.path AS label, -SUM(t.amount_minor) AS spend_minor, "
           "COUNT(*) AS txn_count " + base +
           "WHERE " + " AND ".join(where) + " GROUP BY t.currency, c.path")
    if by == "tag":
        sql = ("SELECT t.currency, g.name AS label, -SUM(t.amount_minor) AS spend_minor, "
               "COUNT(*) AS txn_count " + base + _TAG_JOIN +
               "WHERE " + " AND ".join(where) + " GROUP BY t.currency, g.tag_id")
    key, empty = ("tag", UNTAGGED) if by == "tag" else ("category", UNCATEGORIZED)
    groups: dict[str, list[dict]] = {}
    for row in conn.execute(sql, params):
        groups.setdefault(row["currency"], []).append({
            key: row["label"] if row["label"] is not None else empty,
            "spend_minor": row["spend_minor"],
            "txn_count": row["txn_count"],
        })
    totals = {}
    if by == "tag":  # the de-duplicated total: every transaction once
        totals = {row["currency"]: row["total"] for row in conn.execute(
            "SELECT t.currency, -SUM(t.amount_minor) AS total " + base +
            "WHERE " + " AND ".join(where) + " GROUP BY t.currency", params)}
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
        "transfer-kind categories are excluded (they stay in cash flow)",
        "uncategorized inflows are excluded (they count as cash-flow income); "
        "uncategorized outflows are shown as (uncategorized)",
        "refunds (positive amounts) in an expense category reduce that category's spend",
        _NOTE_CARRIED_FLOWS,
    ]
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
    [{"currency", "months": [{"month", "income_minor", "expenses_minor", "net_minor"}],
    "totals": {"income_minor", "expenses_minor", "net_minor"}}], "notes"}``.
    ``expenses_minor`` is signed (<= 0); only months with transactions are listed, ascending.
    With ``by="tag"`` each currency has ``tags`` (``[{"tag", "income_minor",
    "expenses_minor", "net_minor", "txn_count"}]`` by name, ``(untagged)`` last) instead of
    ``months``, and ``totals`` stays the ungrouped total.
    """
    db.require_migrated(conn)
    if by not in ("month", "tag"):
        raise ValueError(f"cash flow can be grouped by month or tag, got {by!r}")
    period, oid = _filters(conn, month=month, from_date=from_date, to_date=to_date,
                           owner=owner)
    where, params = _where(period, oid)
    tag_name = _tag(conn, tag, where, params)
    where += [_NOT_LINKED, _NOT_INTERNAL]
    sums = ("SUM(CASE WHEN t.amount_minor > 0 THEN t.amount_minor ELSE 0 END) AS income_minor, "
            "SUM(CASE WHEN t.amount_minor < 0 THEN t.amount_minor ELSE 0 END) AS expenses_minor ")
    sql = ("SELECT t.currency, substr(t.posted_on, 1, 7) AS month, " + sums +
           "FROM txn t JOIN txn_owner tw ON tw.txn_id = t.txn_id "
           "WHERE " + " AND ".join(where) + " GROUP BY t.currency, month "
           "ORDER BY t.currency, month")
    groups: dict[str, list[dict]] = {}
    for row in conn.execute(sql, params):
        groups.setdefault(row["currency"], []).append({
            "month": row["month"], "income_minor": row["income_minor"],
            "expenses_minor": row["expenses_minor"],
            "net_minor": row["income_minor"] + row["expenses_minor"],
        })
    by_tag: dict[str, list[dict]] = {}
    if by == "tag":
        for row in conn.execute(
            "SELECT t.currency, g.name, COUNT(*) AS txn_count, " + sums +
            "FROM txn t JOIN txn_owner tw ON tw.txn_id = t.txn_id " + _TAG_JOIN +
            "WHERE " + " AND ".join(where) + " GROUP BY t.currency, g.tag_id", params,
        ):
            by_tag.setdefault(row["currency"], []).append({
                "tag": row["name"], "income_minor": row["income_minor"],
                "expenses_minor": row["expenses_minor"],
                "net_minor": row["income_minor"] + row["expenses_minor"],
                "txn_count": row["txn_count"],
            })
    currencies = []
    for currency in sorted(groups):
        months = groups[currency]
        totals = {key: sum(m[key] for m in months)
                  for key in ("income_minor", "expenses_minor", "net_minor")}
        if by == "tag":
            rows = sorted(by_tag.get(currency, []), key=lambda r: _tag_sort(r["tag"]))
            for r in rows:
                r["tag"] = r["tag"] if r["tag"] is not None else UNTAGGED
            currencies.append({"currency": currency, "tags": rows, "totals": totals})
        else:
            currencies.append({"currency": currency, "months": months, "totals": totals})
    notes = [_NOTE_LINKED, _NOTE_INTERNAL,
             "every category kind counts, and uncategorized rows too", _NOTE_CARRIED_FLOWS]
    if by == "tag":
        notes.append(_NOTE_TAG_GROUPING)
    return {
        "report": "cashflow", "by": by, "period": period, "owner": _owner_name(conn, oid),
        "tag": tag_name, "currencies": currencies, "notes": notes,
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

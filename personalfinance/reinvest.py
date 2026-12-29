"""One distribution reported twice: an ``INCOME`` entry and the ``REINVEST`` that spent it.

An investment statement may report a reinvested distribution as a ``REINVEST`` alone, or as an
``INCOME`` entry plus a ``REINVEST``. The importer turns every ``REINVEST`` into two rows, a
synthesized income row (key ``ofx:<FITID>#income``) and the internal reinvestment
(``ofx:<FITID>``), so with a separate ``INCOME`` entry the income would be counted twice. This
module finds such pairs (:func:`pair_income`), decides which row of a pair an import leaves out
(:func:`settle_rows`) and finds pairs whose income is stored twice (:func:`doubled_among`).

A pair is an ``INCOME`` entry (never a ``RETOFCAP``) and a ``REINVEST`` of the same security with
the same absolute amount, at most :data:`PAIR_DAYS` days apart. The sign of a ``REINVEST`` is
ignored, since files disagree on it. Stored rows carry no security identifier, so among them the
payee (the security's name) within one account stands in for it.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict, deque
from collections.abc import Collection, Hashable, Sequence
from datetime import date
from typing import NamedTuple

PAIR_DAYS = 5
INCOME_SUFFIX = "#income"  # importer._investment_rows: the synthesized row's key suffix


class Entry(NamedTuple):
    """One side of a possible pair. ``key`` identifies the security (None: never pairs) and
    ``day`` is ``date.toordinal()``."""

    id: int
    key: Hashable | None
    amount_minor: int
    day: int


def _day(posted_on: str) -> int:
    return date.fromisoformat(posted_on).toordinal()


def pair_income(reinvests: Sequence[Entry], incomes: Sequence[Entry]) -> dict[int, int]:
    """``{reinvest id: income id}``: same key, same amount above zero, at most
    :data:`PAIR_DAYS` days apart, each entry used once. Smallest gap first, then the order of
    ``reinvests``, then the income dated before the reinvestment, then the order of
    ``incomes``. Linear: an untrusted file may repeat equal entries tens of thousands of times.
    """
    waiting: dict[tuple, deque[int]] = defaultdict(deque)
    for income in incomes:
        if income.key is not None and income.amount_minor > 0:
            waiting[income.key, income.amount_minor, income.day].append(income.id)
    pairs: dict[int, int] = {}
    open_reinvests = [r for r in reinvests if r.key is not None and r.amount_minor > 0]
    for gap in range(PAIR_DAYS + 1):
        unpaired = []
        for r in open_reinvests:
            for day in (r.day - gap, r.day + gap):
                found = waiting.get((r.key, r.amount_minor, day))
                if found:
                    pairs[r.id] = found.popleft()
                    break
            else:
                unpaired.append(r)
        open_reinvests = unpaired
    return pairs


def _stored(conn: sqlite3.Connection,
            account_id: int) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
    """The account's stored OFX reinvestments, each with ``synthesized_txn_id`` (its income row,
    or None), and its stored ``INCOME`` entry rows. A synthesized row is one keyed as a stored
    reinvestment's key plus ``#income``, with the same date and the opposite amount."""
    reinvests = conn.execute(
        "SELECT t.txn_id, t.posted_on, t.amount_minor, t.payee, t.dedup_key, "
        "s.txn_id AS synthesized_txn_id "
        "FROM txn t JOIN txn_investment v ON v.txn_id = t.txn_id "
        "LEFT JOIN txn s ON s.account_id = t.account_id AND s.dedup_key = t.dedup_key || ? "
        "AND s.posted_on = t.posted_on AND s.amount_minor = -t.amount_minor "
        "WHERE t.account_id = ? AND v.action = 'reinvest' AND t.dedup_key GLOB 'ofx:*' "
        "ORDER BY t.txn_id", (INCOME_SUFFIX, account_id)).fetchall()
    synthesized = {r["synthesized_txn_id"] for r in reinvests}
    incomes = conn.execute(
        "SELECT t.txn_id, t.posted_on, t.amount_minor, t.payee, t.dedup_key "
        "FROM txn t JOIN txn_investment v ON v.txn_id = t.txn_id "
        "WHERE t.account_id = ? AND v.action = 'income' AND t.dedup_key GLOB 'ofx:*' "
        "AND t.amount_minor > 0 "
        "AND (t.description = 'INCOME' OR t.description GLOB 'INCOME[ :]*') "
        "ORDER BY t.txn_id", (account_id,)).fetchall()
    return reinvests, [r for r in incomes if r["txn_id"] not in synthesized]


def _stored_entry(row: sqlite3.Row) -> Entry:
    return Entry(row["txn_id"], row["payee"], abs(row["amount_minor"]), _day(row["posted_on"]))


def _stored_singles(reinvests: list[sqlite3.Row],
                    incomes: list[sqlite3.Row]) -> dict[int, int]:
    """Stored reinvestments without a synthesized row, paired with the ``INCOME`` row that
    counts their income: those rows are used up and make no other reinvestment a double."""
    return pair_income([_stored_entry(r) for r in reinvests if r["synthesized_txn_id"] is None],
                       [_stored_entry(r) for r in incomes])


def doubled_among(conn: sqlite3.Connection, account_id: int,
                  keys: Collection[str]) -> list[tuple[sqlite3.Row, sqlite3.Row]]:
    """The account's (reinvestment, ``INCOME`` row) pairs whose income is stored twice and of
    which at least one row has its ``dedup_key`` in ``keys``."""
    reinvests, incomes = _stored(conn, account_id)
    used = set(_stored_singles(reinvests, incomes).values())
    pairs = pair_income(
        [_stored_entry(r) for r in reinvests if r["synthesized_txn_id"] is not None],
        [_stored_entry(r) for r in incomes if r["txn_id"] not in used])
    income_by_id = {r["txn_id"]: r for r in incomes}
    doubled = [(r, income_by_id[pairs[r["txn_id"]]]) for r in reinvests if r["txn_id"] in pairs]
    return [(r, i) for r, i in doubled
            if not {r["dedup_key"], r["dedup_key"] + INCOME_SUFFIX, i["dedup_key"]}
            .isdisjoint(keys)]


def settle_rows(conn: sqlite3.Connection, account_id: int,
                rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """Leave out the row that would count a distribution's income twice.

    ``rows`` are an investment file's rows (``importer._rows``). Call it inside the write
    transaction: the choice depends on what the account already stores. Returns the rows to
    write and the reported entries ``{state, reinvest_ordinal, reinvest_posted_on,
    income_ordinal, income_posted_on, amount_minor}``, in file order. ``state``:

    * ``single`` - the ``INCOME`` entry counts the income; the synthesized row is left out.
    * ``reinvest_stored_alone`` - the reinvestment is already stored without a synthesized row
      and this file has no ``INCOME`` entry for it (``income_*`` None): none is added.
    * ``kept_synthesized`` - an earlier import stored the synthesized row, so the ``INCOME``
      entry is left out.
    * ``both_stored`` - both are already stored; nothing is left out or added.
    * ``income_conflict`` - the ``INCOME`` entry conflicts with its stored row and will not be
      stored, so the synthesized row is.

    A ``REINVEST`` with no ``INCOME`` entry otherwise keeps its two rows and is not reported.
    """
    reinvests = {r["ordinal"]: r for r in rows if r["investment"]["action"] == "reinvest"}
    if not reinvests:
        return rows, []
    synthesized = {r["ordinal"]: r for r in rows
                   if r["ofx_type"] == "REINVEST" and r["investment"]["action"] == "income"}
    incomes = {r["ordinal"]: r for r in rows if r["ofx_type"] == "INCOME"}

    def stored(key: str) -> tuple[str, int] | None:
        row = conn.execute("SELECT posted_on, amount_minor FROM txn "
                           "WHERE account_id = ? AND dedup_key = ?", (account_id, key)).fetchone()
        return None if row is None else (row["posted_on"], row["amount_minor"])

    pairs, paid_elsewhere = _pair_file(conn, account_id, reinvests, incomes)
    left_out: set[int] = set()  # id(row): a hostile FITID may repeat a synthesized key
    report = []
    for ordinal, reinvest in reinvests.items():
        income = incomes[pairs[ordinal]] if ordinal in pairs else None
        if stored(synthesized[ordinal]["dedup_key"]) is not None:
            if income is None:
                continue
            if stored(income["dedup_key"]) is not None:
                state = "both_stored"
            else:
                state = "kept_synthesized"
                left_out.add(id(income))
        elif ordinal in paid_elsewhere or stored(reinvest["dedup_key"]) is not None:
            state = "single" if income is not None else "reinvest_stored_alone"
            left_out.add(id(synthesized[ordinal]))
        elif income is None:
            continue
        elif stored(income["dedup_key"]) in (None, (income["posted_on"],
                                                    income["amount_minor"])):
            state = "single"
            left_out.add(id(synthesized[ordinal]))
        else:
            state = "income_conflict"
        report.append({
            "state": state,
            "reinvest_ordinal": ordinal,
            "reinvest_posted_on": reinvest["posted_on"],
            "income_ordinal": income["ordinal"] if income is not None else None,
            "income_posted_on": income["posted_on"] if income is not None else None,
            "amount_minor": abs(reinvest["amount_minor"]),
        })
    return [r for r in rows if id(r) not in left_out], report


def _pair_file(conn: sqlite3.Connection, account_id: int, reinvests: dict[int, dict],
               incomes: dict[int, dict]) -> tuple[dict[int, int], set[int]]:
    """Pair a file's entries (by ordinal), respecting what is stored. A stored reinvestment
    that already has its ``INCOME`` row keeps it: both in the file are a pair, and one of them
    alone in the file is used up. Returns the pairs and the ordinals of the reinvestments used
    up that way."""
    stored_reinvests, stored_incomes = _stored(conn, account_id)
    key_of = {r["txn_id"]: r["dedup_key"] for r in (*stored_reinvests, *stored_incomes)}
    reinvest_at = {r["dedup_key"]: n for n, r in reinvests.items()}
    income_at = {r["dedup_key"]: n for n, r in incomes.items()}
    pairs: dict[int, int] = {}
    paid_elsewhere: set[int] = set()
    used: set[int] = set()
    for reinvest_id, income_id in _stored_singles(stored_reinvests, stored_incomes).items():
        r, i = reinvest_at.get(key_of[reinvest_id]), income_at.get(key_of[income_id])
        if i is not None:
            used.add(i)
        if r is not None and i is not None:
            pairs[r] = i
        elif r is not None:
            paid_elsewhere.add(r)

    def entry(ordinal: int, row: dict) -> Entry:
        return Entry(ordinal, row["security_key"], row["amount_minor"], _day(row["posted_on"]))

    rest = pair_income(
        [entry(n, r)._replace(amount_minor=abs(r["amount_minor"])) for n, r in reinvests.items()
         if n not in pairs and n not in paid_elsewhere],
        [entry(n, r) for n, r in incomes.items() if n not in used])
    return {**pairs, **rest}, paid_elsewhere

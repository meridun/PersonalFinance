"""One distribution reported twice: an ``INCOME`` entry and the ``REINVEST`` that spent it.

An investment statement may report a reinvested distribution as a ``REINVEST`` alone, or as an
``INCOME`` entry plus a ``REINVEST``. The importer turns every ``REINVEST`` into two rows, a
synthesized income row (key ``ofx:<FITID>#income``) and the internal reinvestment
(``ofx:<FITID>``), so with a separate ``INCOME`` entry the income would be counted twice. This
module finds such pairs (:func:`pair_income`), decides which row of a pair an import leaves out
(:func:`settle_rows`) and finds pairs whose income is stored twice (:func:`doubled_among`,
:func:`list_doubled`). :func:`drop_doubled` removes the extra row of such a pair and
:func:`restore_income` puts one back; both are the owner's, in the CLI only.

A pair is an ``INCOME`` entry (never a ``RETOFCAP``) and a ``REINVEST`` of the same security with
the same absolute amount, at most :data:`PAIR_DAYS` days apart. The sign of a ``REINVEST`` is
ignored, since files disagree on it. Stored rows carry no security identifier, so among them the
payee (the security's name) within one account stands in for it.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict, deque
from collections.abc import Collection, Hashable, Iterable, Sequence
from datetime import date
from typing import NamedTuple

from . import accounts, db, ledger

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


def _doubled(reinvests: list[sqlite3.Row],
             incomes: list[sqlite3.Row]) -> list[tuple[sqlite3.Row, sqlite3.Row]]:
    """The (reinvestment, ``INCOME`` row) pairs among :func:`_stored` rows whose income is
    stored twice."""
    used = set(_stored_singles(reinvests, incomes).values())
    pairs = pair_income(
        [_stored_entry(r) for r in reinvests if r["synthesized_txn_id"] is not None],
        [_stored_entry(r) for r in incomes if r["txn_id"] not in used])
    income_by_id = {r["txn_id"]: r for r in incomes}
    return [(r, income_by_id[pairs[r["txn_id"]]]) for r in reinvests if r["txn_id"] in pairs]


def doubled_among(conn: sqlite3.Connection, account_id: int,
                  keys: Collection[str]) -> list[tuple[sqlite3.Row, sqlite3.Row]]:
    """The account's (reinvestment, ``INCOME`` row) pairs whose income is stored twice and of
    which at least one row has its ``dedup_key`` in ``keys``."""
    return [(r, i) for r, i in _doubled(*_stored(conn, account_id))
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


def _listed(conn: sqlite3.Connection, reinvest: sqlite3.Row,
            income: sqlite3.Row | None) -> dict:
    """One :func:`list_doubled` entry; without ``income`` (a reinvestment counted once) the
    income rows and the batch are None."""
    row = conn.execute(
        "SELECT a.name AS account, t.currency, b.import_batch_id, b.original_filename "
        "FROM txn t JOIN account a ON a.account_id = t.account_id "
        "LEFT JOIN txn s ON s.txn_id = ? "
        "LEFT JOIN import_batch b ON b.import_batch_id = s.import_batch_id "
        "WHERE t.txn_id = ?", (reinvest["synthesized_txn_id"], reinvest["txn_id"])).fetchone()
    return {
        "account": row["account"],
        "currency": row["currency"],
        "amount_minor": abs(reinvest["amount_minor"]),
        "payee": reinvest["payee"],
        "reinvest_txn_id": reinvest["txn_id"],
        "reinvest_posted_on": reinvest["posted_on"],
        "synthesized_txn_id": reinvest["synthesized_txn_id"],
        "income_txn_id": income["txn_id"] if income is not None else None,
        "income_posted_on": income["posted_on"] if income is not None else None,
        "import_batch_id": row["import_batch_id"],
        "original_filename": row["original_filename"],
    }


def list_doubled(conn: sqlite3.Connection, *, account: str | None = None) -> list[dict]:
    """Reinvestments whose income is stored twice, newest first: ``{account, currency,
    amount_minor, payee, reinvest_txn_id, reinvest_posted_on, synthesized_txn_id,
    income_txn_id, income_posted_on, import_batch_id, original_filename}``, the batch being the
    one that holds the synthesized row. Read-only. An unknown ``account`` raises ``ValueError``.
    """
    db.require_migrated(conn)
    account_ids = ([accounts._account_id(conn, account)] if account is not None else
                   [r[0] for r in conn.execute(
                       "SELECT DISTINCT t.account_id FROM txn t JOIN txn_investment v "
                       "ON v.txn_id = t.txn_id WHERE v.action = 'reinvest'")])
    found = [_listed(conn, r, i) for account_id in account_ids
             for r, i in _doubled(*_stored(conn, account_id))]
    return sorted(found, key=lambda p: (p["reinvest_posted_on"], p["reinvest_txn_id"]),
                  reverse=True)


def plan_drop(conn: sqlite3.Connection, *, txn_ids: list[int]) -> dict:
    """What :func:`drop_doubled` would remove for the reinvestments ``txn_ids``, without writing.

    Returns ``status`` (``planned`` | ``nothing_to_drop``), ``pairs`` (:func:`list_doubled`
    entries in the order given, plus ``outcome``: ``remove``, or ``already_single`` for a
    reinvestment stored without a synthesized row, whose income fields are None), ``removed``
    (:func:`ledger.txn_removal`, all pairs together), ``blockers`` / ``kept_blockers`` (owner
    edits and transfer pairing on the rows to remove / on the ``INCOME`` rows that stay, keyed
    as :data:`ledger.REVERT_BLOCKERS`), ``kept_not_counted`` (``INCOME`` rows that stay but do
    not count as income: a non-income category, on the row or a part, or a transfer link; also
    those of equal reinvestments nearby that are already single) and
    ``kept_uncategorized`` (``INCOME`` rows that stay without a category although the row to
    remove has one). ``charges`` (:func:`ledger.charge_matches`) is present only when a row to
    remove is matched to an unsettled charge, which the removal returns to recorded.

    Raises ``ValueError`` when an id is not a stored OFX reinvestment, or is one whose
    synthesized row is its only stored income.
    """
    db.require_migrated(conn)
    ids = ledger._txn_ids(txn_ids)
    account_of = {}
    for txn_id in ids:
        row = conn.execute("SELECT account_id FROM txn WHERE txn_id = ?", (txn_id,)).fetchone()
        account_of[txn_id] = row["account_id"] if row is not None else None
    reinvests: dict[int, sqlite3.Row] = {}
    income_for: dict[int, sqlite3.Row] = {}
    spent: dict[int, list[sqlite3.Row]] = {}  # per account: INCOME rows of single reinvestments
    for account_id in {a for a in account_of.values() if a is not None}:
        stored = _stored(conn, account_id)
        reinvests.update((r["txn_id"], r) for r in stored[0])
        income_for.update((r["txn_id"], i) for r, i in _doubled(*stored))
        used = set(_stored_singles(*stored).values())
        spent[account_id] = [i for i in stored[1] if i["txn_id"] in used]

    unknown = [i for i in ids if i not in reinvests]
    if unknown:
        raise ValueError(f"{_refs(unknown)} is not a reinvestment from an OFX/QFX statement - "
                         "pass the reinvestment ids `pf txn list-doubled-income` shows; "
                         "nothing changed")
    only = [i for i in ids if i not in income_for
            and reinvests[i]["synthesized_txn_id"] is not None]
    if only:
        raise ValueError(f"reinvestment {_refs(only)} has no stored INCOME entry of its own, so "
                         "its income is counted once - see `pf txn list-doubled-income`; "
                         "nothing changed")

    pairs = [{**_listed(conn, reinvests[i], income_for.get(i)),
              "outcome": "remove" if i in income_for else "already_single"} for i in ids]
    drops = [(p["synthesized_txn_id"], p["income_txn_id"]) for p in pairs
             if p["outcome"] == "remove"]
    gone, kept = [g for g, _ in drops], [k for _, k in drops]
    # Among equal distributions the pairing may have swapped INCOME rows since an earlier drop,
    # so the ones a single reinvestment near this one uses must count as income too.
    relied_on = set(kept)
    for i in ids:
        if i in income_for:
            entry = _stored_entry(reinvests[i])
            relied_on.update(
                s.id for s in map(_stored_entry, spent[account_of[i]])
                if (s.key, s.amount_minor) == (entry.key, entry.amount_minor)
                and abs(s.day - entry.day) <= 3 * PAIR_DAYS)
    charges = ledger.charge_matches(conn, gone)
    return {
        **({"charges": charges} if charges else {}),
        "status": "planned" if drops else "nothing_to_drop",
        "pairs": pairs,
        "removed": _merged(ledger.TXN_TABLES, [ledger.txn_removal(conn, i) for i in gone]),
        "blockers": _merged(ledger.REVERT_BLOCKERS,
                            [ledger.txn_blockers(conn, i) for i in gone]),
        "kept_blockers": _merged(ledger.REVERT_BLOCKERS,
                                 [ledger.txn_blockers(conn, i) for i in kept]),
        "kept_not_counted": sorted(i for i in relied_on
                                   if not _counts_as_income(conn, i)),
        "kept_uncategorized": sorted(k for g, k in drops if _has_category(conn, g)
                                     and not _has_category(conn, k)),
    }


def _refs(txn_ids: list[int]) -> str:
    return ", ".join(f"#{i}" for i in txn_ids)


def _merged(keys: Iterable[str], results: list[dict[str, list]]) -> dict[str, list]:
    return {key: sorted(x for r in results for x in r[key]) for key in keys}


def _has_category(conn: sqlite3.Connection, txn_id: int) -> bool:
    return conn.execute("SELECT category_id IS NOT NULL FROM txn WHERE txn_id = ?",
                        (txn_id,)).fetchone()[0] == 1


def _counts_as_income(conn: sqlite3.Connection, txn_id: int) -> bool:
    """Whether the reports count this inflow as income: in no transfer link, and neither it nor
    a part of it has a category of another kind (an uncategorized inflow counts)."""
    return conn.execute(
        "SELECT NOT EXISTS (SELECT 1 FROM transfer_link WHERE out_txn_id = :t OR in_txn_id = :t) "
        "AND NOT EXISTS (SELECT 1 FROM category WHERE kind <> 'income' AND category_id IN "
        "(SELECT category_id FROM txn WHERE txn_id = :t UNION "
        "SELECT category_id FROM txn_part WHERE txn_id = :t))", {"t": txn_id}).fetchone()[0] == 1


def drop_refusal(plan: dict, *, force: bool = False) -> str | None:
    """Why :func:`drop_doubled` refuses this plan, or None. An ``INCOME`` row that does not
    count as income refuses even with ``force``: the income would then be counted zero times."""
    if plan["kept_not_counted"]:
        return (f"the INCOME row that would stay, {_refs(plan['kept_not_counted'])}, does not "
                "count as income (a category that is not an income one, or a transfer link), so "
                "the income would not be counted at all - correct that row first; --force does "
                "not override this; nothing changed")
    if force:
        return None
    reasons = [f"{which}: " + "; ".join(f"{ledger.REVERT_BLOCKERS[key]} {_refs(ids)}"
                                        for key, ids in blockers.items() if ids)
               for which, blockers in (("row to remove", plan["blockers"]),
                                       ("row that stays", plan["kept_blockers"]))
               if any(blockers.values())]
    if plan.get("charges"):
        reasons.append("row to remove: " + "; ".join(ledger.charge_reasons(plan["charges"])))
    if not reasons:
        return None
    return (f"the owner edited or paired these income rows - {', '.join(reasons)} - check that "
            "the right row stays, then pass --force; nothing changed")


def drop_doubled(conn: sqlite3.Connection, *, txn_ids: list[int], force: bool = False) -> dict:
    """Remove the synthesized income row of every doubled reinvestment in ``txn_ids``, all or
    nothing; returns :func:`plan_drop`'s plan with ``status`` ``dropped``, or the plan itself
    when there is nothing to drop.

    The plan and its refusals (:func:`drop_refusal`, raised as ``ValueError``) are recomputed
    inside ``BEGIN IMMEDIATE``; any failure rolls everything back. The reinvestment, the
    ``INCOME`` row, the batch and the balances stay. The caller takes the snapshot.
    """
    db.require_migrated(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        plan = plan_drop(conn, txn_ids=txn_ids)
        refusal = drop_refusal(plan, force=force)
        if refusal is not None:
            raise ValueError(refusal)
        for pair in plan["pairs"]:
            if pair["outcome"] == "remove":
                ledger.delete_txn(conn, pair["synthesized_txn_id"])
                plan["status"] = "dropped"
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return plan


def restore_income(conn: sqlite3.Connection, *, txn_id: int, dry_run: bool = False) -> dict:
    """Store the synthesized income row of reinvestment ``txn_id``, as an import without an
    ``INCOME`` entry would have: the remedy for a wrong pair at import or a wrong drop.

    Returns ``{status, reinvest_txn_id, synthesized_txn_id, account, currency, amount_minor,
    posted_on, payee, description, import_batch_id}`` for the income row; ``status`` is
    ``restored``, ``dry_run`` (nothing written, ``synthesized_txn_id`` None) or
    ``nothing_to_restore`` (the row is there). The row joins the reinvestment's batch and has no
    category. Anything but a stored OFX reinvestment raises ``ValueError``. ``dry_run`` works on
    a read-only connection.
    """
    db.require_migrated(conn)
    (txn_id,) = ledger._txn_ids([txn_id])
    if dry_run:
        return _restore_plan(conn, txn_id)
    conn.execute("BEGIN IMMEDIATE")
    try:
        plan = _restore_plan(conn, txn_id)
        if plan["status"] == "dry_run":
            now = db.utc_now()
            income_id = conn.execute(
                "INSERT INTO txn (account_id, posted_on, amount_minor, currency, description, "
                "payee, import_batch_id, dedup_key, created_at) "
                "SELECT account_id, posted_on, ?, currency, ?, payee, import_batch_id, "
                "dedup_key || ?, ? FROM txn WHERE txn_id = ?",
                (plan["amount_minor"], plan["description"], INCOME_SUFFIX, now,
                 txn_id)).lastrowid
            conn.execute("INSERT INTO txn_investment (txn_id, action, internal, created_at) "
                         "VALUES (?, 'income', 0, ?)", (income_id, now))
            plan.update(status="restored", synthesized_txn_id=income_id)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return plan


def _restore_plan(conn: sqlite3.Connection, txn_id: int) -> dict:
    row = conn.execute(
        "SELECT t.*, a.name AS account FROM txn t JOIN account a ON a.account_id = t.account_id "
        "JOIN txn_investment v ON v.txn_id = t.txn_id "
        "WHERE t.txn_id = ? AND v.action = 'reinvest' AND t.dedup_key GLOB 'ofx:*'",
        (txn_id,)).fetchone()
    if row is None:
        raise ValueError(f"transaction #{txn_id} is not a reinvestment from an OFX/QFX statement "
                         "- see `pf txn list`; nothing changed")
    # importer._investment_rows: "REINVEST <type>: <memo>", "INCOME <type> (reinvested): <memo>"
    head, colon, memo = (row["description"] or "").removeprefix("REINVEST").partition(": ")
    plan = {
        "status": "dry_run", "reinvest_txn_id": txn_id, "synthesized_txn_id": None,
        "account": row["account"], "currency": row["currency"],
        "amount_minor": -row["amount_minor"], "posted_on": row["posted_on"],
        "payee": row["payee"], "description": f"INCOME{head} (reinvested){colon}{memo}",
        "import_batch_id": row["import_batch_id"],
    }
    there = conn.execute(
        "SELECT txn_id, posted_on, amount_minor FROM txn WHERE account_id = ? AND dedup_key = ?",
        (row["account_id"], row["dedup_key"] + INCOME_SUFFIX)).fetchone()
    if there is None:
        return plan
    if (there["posted_on"], there["amount_minor"]) != (row["posted_on"], -row["amount_minor"]):
        raise ValueError(f"transaction #{there['txn_id']} already holds the key of the income row "
                         f"of reinvestment #{txn_id}, with another date or amount; "
                         "nothing changed")
    return {**plan, "status": "nothing_to_restore", "synthesized_txn_id": there["txn_id"]}

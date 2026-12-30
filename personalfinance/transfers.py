"""Transfers between the owner's own tracked accounts (005_transfer_link).

A movement between two tracked accounts is two transactions, one per account. This module
suggests candidate pairs and records the pairs the owner confirms, so reports can tell a transfer
from spending and income. Shared by the CLI and the MCP wrapper; linking and unlinking are
CLI-only owner verbs, and none of them ever changes a transaction row.

**Candidate rule.** An out leg ``o`` and an in leg ``i`` are candidates when neither is linked,
``o.amount_minor < 0`` and ``i.amount_minor = -o.amount_minor`` (zero never pairs), the
currencies are equal, the accounts differ and the posting dates are at most ``window_days``
apart. Candidate pairs form a bipartite graph: a connected component with exactly one pair (each
leg has exactly one counterpart) is **unambiguous**; every other component is **ambiguous** and
is reported whole, with all its legs and every possible pair, for a human to decide. Nothing is
ever guessed: bulk confirm links only unambiguous pairs, and an ambiguous leg is linked only by
an explicit pair of ids. A one-sided transfer (the other account is not tracked) has no
candidate and simply stays an ordinary, visible transaction.

**Explicit links ignore the window**, which only filters suggestions; ``days_apart`` is shown.
Each pair carries ``cross_owner``: whether the legs' derived owners (``txn_owner``) differ.

**Dismissals (013_transfer_dismissal).** A pair the owner dismissed as not a transfer is left
out of the candidate graph before components are formed, so it is gone from unambiguous pairs
and ambiguous groups alike, and a group it shrinks to one pair is unambiguous. An explicit link
of a dismissed pair still succeeds unless a leg is internal (below); the dismissal stays, inert
while the pair is linked.
Dismiss and undismiss are CLI-only owner verbs, like link and unlink, and never change a
transaction row.

**Parts (016_txn_part).** A transaction with parts is never linked: an explicit link of a pair
with parts on either leg is refused (unsplit it first), and the bulk confirm skips such a pair
and counts it as ``parts_skipped``. Candidates still list it, and a dismissal is unaffected. The
other direction (a confirmed leg is never split) is :func:`ledger.split_txn`'s.

**Internal investment rows (009_investment).** A row with ``txn_investment.internal = 1`` (a buy,
a sale, a reinvestment) only moves money between cash and holdings inside one account, so it is
never a transfer leg: candidates leave it out before components are formed, and an explicit link
with one on either leg is refused. Links and dismissals already on such rows are kept, and
unlink, dismiss and undismiss accept them.
"""

from __future__ import annotations

import sqlite3
from datetime import date

from . import db, ledger, money

DEFAULT_WINDOW_DAYS = 3
MAX_WINDOW_DAYS = 31

_CANDIDATES_SQL = (
    "SELECT o.txn_id AS out_id, i.txn_id AS in_id FROM txn o "
    "JOIN txn i ON i.amount_minor = -o.amount_minor "
    "WHERE o.amount_minor < 0 AND i.currency = o.currency AND i.account_id <> o.account_id "
    "AND abs(julianday(i.posted_on) - julianday(o.posted_on)) <= ? "
    "AND o.txn_id NOT IN (SELECT out_txn_id FROM transfer_link UNION ALL "
    "SELECT in_txn_id FROM transfer_link) "
    "AND i.txn_id NOT IN (SELECT out_txn_id FROM transfer_link UNION ALL "
    "SELECT in_txn_id FROM transfer_link) "
    "AND NOT EXISTS (SELECT 1 FROM transfer_dismissal d "
    "WHERE d.low_txn_id = min(o.txn_id, i.txn_id) AND d.high_txn_id = max(o.txn_id, i.txn_id)) "
    "AND NOT EXISTS (SELECT 1 FROM txn_investment v "
    "WHERE v.txn_id = o.txn_id AND v.internal = 1) "
    "AND NOT EXISTS (SELECT 1 FROM txn_investment v "
    "WHERE v.txn_id = i.txn_id AND v.internal = 1)"
)


def _window(window_days: int) -> int:
    return ledger._bounded_int(window_days, "window days", 0, MAX_WINDOW_DAYS)


def _days_apart(a: dict, b: dict) -> int:
    return abs((date.fromisoformat(b["posted_on"]) - date.fromisoformat(a["posted_on"])).days)


def _owner_ids(conn: sqlite3.Connection, txn_ids: list[int]) -> dict[int, int | None]:
    ids = list(dict.fromkeys(txn_ids))
    owners: dict[int, int | None] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        marks = ", ".join("?" * len(chunk))
        for row in conn.execute(
                f"SELECT txn_id, owner_id FROM txn_owner WHERE txn_id IN ({marks})", chunk):
            owners[row["txn_id"]] = row["owner_id"]
    return owners


def _investment_rows(conn: sqlite3.Connection, txn_ids: list[int]) -> dict[int, sqlite3.Row]:
    """``action`` and ``internal`` by txn id, for the ids that have a ``txn_investment`` row."""
    ids = list(dict.fromkeys(txn_ids))
    found: dict[int, sqlite3.Row] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        marks = ", ".join("?" * len(chunk))
        for row in conn.execute("SELECT txn_id, action, internal FROM txn_investment "
                                f"WHERE txn_id IN ({marks})", chunk):
            found[row["txn_id"]] = row
    return found


def _sort_key(row: dict) -> tuple[str, int]:
    return row["posted_on"], row["txn_id"]


def _candidates(conn: sqlite3.Connection, window_days: int) -> dict:
    edges = [(r["out_id"], r["in_id"])
             for r in conn.execute(_CANDIDATES_SQL, (window_days,)).fetchall()]
    legs = [txn_id for edge in edges for txn_id in edge]
    rows = ledger.transaction_rows(conn, legs)
    owners = _owner_ids(conn, legs)

    parent = {txn_id: txn_id for txn_id in legs}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for out_id, in_id in edges:
        parent[find(out_id)] = find(in_id)
    components: dict[int, list[tuple[int, int]]] = {}
    for edge in edges:
        components.setdefault(find(edge[0]), []).append(edge)

    unambiguous, ambiguous = [], []
    for component in components.values():
        if len(component) == 1:
            out_id, in_id = component[0]
            unambiguous.append({
                "out": rows[out_id], "in": rows[in_id],
                "days_apart": _days_apart(rows[out_id], rows[in_id]),
                "cross_owner": owners[out_id] != owners[in_id],
            })
            continue
        group_legs = sorted({rows[t]["txn_id"]: rows[t] for e in component for t in e}.values(),
                            key=_sort_key)
        pairs = sorted(component, key=lambda e: (*_sort_key(rows[e[0]]), *_sort_key(rows[e[1]])))
        ambiguous.append({
            "legs": group_legs,
            "pairs": [{"out_txn_id": o, "in_txn_id": i,
                       "days_apart": _days_apart(rows[o], rows[i])} for o, i in pairs],
        })
    unambiguous.sort(key=lambda p: _sort_key(p["out"]))
    ambiguous.sort(key=lambda g: _sort_key(g["legs"][0]))
    return {"window_days": window_days, "unambiguous": unambiguous, "ambiguous": ambiguous}


def find_candidates(conn: sqlite3.Connection, *,
                    window_days: int = DEFAULT_WINDOW_DAYS) -> dict:
    """Candidate transfer pairs among unlinked transactions (see the module docstring).

    Returns ``{"window_days", "unambiguous": [pair], "ambiguous": [group]}`` where a pair is
    ``{"out": row, "in": row, "days_apart", "cross_owner"}`` and a group is ``{"legs": [row],
    "pairs": [{"out_txn_id", "in_txn_id", "days_apart"}]}``; rows are in the
    :func:`ledger.list_transactions` shape. ``window_days`` is 0..31. Reads only.
    """
    db.require_migrated(conn)
    return _candidates(conn, _window(window_days))


def _link_dicts(conn: sqlite3.Connection, links: list[sqlite3.Row]) -> list[dict]:
    legs = [t for link in links for t in (link["out_txn_id"], link["in_txn_id"])]
    rows = ledger.transaction_rows(conn, legs)
    owners = _owner_ids(conn, legs)
    return [{
        "transfer_link_id": link["transfer_link_id"],
        "created_at": link["created_at"],
        "out": rows[link["out_txn_id"]],
        "in": rows[link["in_txn_id"]],
        "days_apart": _days_apart(rows[link["out_txn_id"]], rows[link["in_txn_id"]]),
        "cross_owner": owners[link["out_txn_id"]] != owners[link["in_txn_id"]],
    } for link in links]


_LINK_SELECT = "SELECT transfer_link_id, out_txn_id, in_txn_id, created_at FROM transfer_link"


def _link_of(conn: sqlite3.Connection, txn_id: int) -> sqlite3.Row | None:
    return conn.execute(_LINK_SELECT + " WHERE out_txn_id = ? OR in_txn_id = ?",
                        (txn_id, txn_id)).fetchone()


def _insert(conn: sqlite3.Connection, out_id: int, in_id: int) -> int:
    cur = conn.execute("INSERT INTO transfer_link (out_txn_id, in_txn_id, created_at) "
                       "VALUES (?, ?, ?)", (out_id, in_id, db.utc_now()))
    return cur.lastrowid


def _pair_ids(txn_ids: list[int]) -> list[int]:
    """Exactly two different, bounded txn ids (existence is checked by the caller)."""
    if isinstance(txn_ids, (str, bytes)) or not isinstance(txn_ids, (list, tuple)):
        raise ValueError("txn ids must be a list of two integers")
    if len(txn_ids) != 2:
        raise ValueError(f"pass exactly two txn ids (the two legs of the transfer), got "
                         f"{len(txn_ids)}")
    ids = [ledger._bounded_int(i, "txn id", 1, ledger.MAX_SQLITE_INT) for i in txn_ids]
    if ids[0] == ids[1]:
        raise ValueError("the two txn ids must be two different transactions")
    return ids


def _check_pair(conn: sqlite3.Connection, ids: list[int]) -> tuple[int, int]:
    """Validate an explicit pair; returns it oriented as ``(out_id, in_id)``."""
    legs = []
    for txn_id in ids:
        row = conn.execute("SELECT t.txn_id, t.account_id, a.name AS account, t.amount_minor, "
                           "t.currency FROM txn t JOIN account a ON a.account_id = t.account_id "
                           "WHERE t.txn_id = ?", (txn_id,)).fetchone()
        if row is None:
            raise ValueError(f"no transaction #{txn_id} - see `pf txn list`")
        legs.append(row)
    for txn_id in ids:
        link = _link_of(conn, txn_id)
        if link is not None:
            partner = link["in_txn_id"] if link["out_txn_id"] == txn_id else link["out_txn_id"]
            raise ValueError(f"transaction #{txn_id} is already linked to #{partner} - "
                             f"`pf transfer unlink --txn {txn_id}` first")
    a, b = legs
    if a["account_id"] == b["account_id"]:
        raise ValueError(f"both transactions are in the same account ({a['account']}) - a "
                         "transfer links two different accounts")
    if a["currency"] != b["currency"]:
        raise ValueError(f"currencies differ ({a['currency']} vs {b['currency']}) - "
                         "cross-currency transfers are not linked")
    if a["amount_minor"] == 0 or a["amount_minor"] != -b["amount_minor"]:
        shown = ", ".join(
            "#{} {}".format(leg["txn_id"], money.format_minor(leg["amount_minor"],
                                                              leg["currency"]))
            for leg in legs)
        raise ValueError(f"amounts are not opposite: {shown} - the two legs of a transfer "
                         "must cancel out")
    out, in_ = (a, b) if a["amount_minor"] < 0 else (b, a)
    return out["txn_id"], in_["txn_id"]


def link_pair(conn: sqlite3.Connection, *, txn_ids: list[int]) -> dict:
    """Link exactly two transactions (ids in any order) as the two legs of one transfer.

    Refused: a missing or already-linked transaction, both legs in the same account, differing
    currencies, amounts that are not opposite (or zero), an internal investment row (a buy, a
    sale, a reinvestment) on either leg, and a leg with parts (the last two checked inside the
    same write transaction as the link). The window does not apply. Returns
    the link: ``{"transfer_link_id", "created_at", "out": row, "in": row, "days_apart",
    "cross_owner"}``.
    """
    db.require_migrated(conn)
    ids = _pair_ids(txn_ids)
    conn.execute("BEGIN IMMEDIATE")
    try:
        out_id, in_id = _check_pair(conn, ids)
        investment = _investment_rows(conn, [out_id, in_id])
        internal = sorted(t for t, row in investment.items() if row["internal"] == 1)
        if internal:
            raise ValueError(f"transaction #{internal[0]} ({investment[internal[0]]['action']}) "
                             "only moves money between cash and holdings inside its account, so "
                             "it is never a transfer leg; nothing linked")
        split = sorted(ledger.txn_ids_with_parts(conn, [out_id, in_id]))
        if split:
            raise ValueError(f"transaction #{split[0]} has parts - `pf txn unsplit --txn "
                             f"{split[0]}` first; nothing linked")
        link_id = _insert(conn, out_id, in_id)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return _link_dicts(conn, conn.execute(_LINK_SELECT + " WHERE transfer_link_id = ?",
                                          (link_id,)).fetchall())[0]


def link_unambiguous(conn: sqlite3.Connection, *,
                     window_days: int = DEFAULT_WINDOW_DAYS) -> dict:
    """Link every unambiguous candidate pair with no parts on either leg; ambiguous groups
    are never touched.

    The candidates are recomputed inside the same write transaction, so a concurrent writer
    cannot make a pair ambiguous (or split a leg) between the check and the link. Returns
    ``{"linked": [link], "ambiguous_skipped": <number of ambiguous groups>, "parts_skipped":
    <unambiguous pairs left unlinked because a leg has parts>}``.
    """
    db.require_migrated(conn)
    window_days = _window(window_days)
    conn.execute("BEGIN IMMEDIATE")
    try:
        found = _candidates(conn, window_days)
        split = ledger.txn_ids_with_parts(conn, [
            p[leg]["txn_id"] for p in found["unambiguous"] for leg in ("out", "in")])
        clean = [p for p in found["unambiguous"]
                 if p["out"]["txn_id"] not in split and p["in"]["txn_id"] not in split]
        link_ids = [_insert(conn, p["out"]["txn_id"], p["in"]["txn_id"]) for p in clean]
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    links = {link["transfer_link_id"]: link for link in _link_dicts(conn, [
        conn.execute(_LINK_SELECT + " WHERE transfer_link_id = ?", (i,)).fetchone()
        for i in link_ids])}
    return {"linked": [links[i] for i in link_ids],
            "ambiguous_skipped": len(found["ambiguous"]),
            "parts_skipped": len(found["unambiguous"]) - len(clean)}


def unlink(conn: sqlite3.Connection, *, txn_id: int) -> dict:
    """Remove the link either leg ``txn_id`` belongs to; returns the removed link.

    Only the link row is deleted, so every transaction is exactly as it was before linking. A
    link with an internal investment row on either leg cannot be made again: :func:`link_pair`
    refuses it.
    """
    db.require_migrated(conn)
    txn_id = ledger._bounded_int(txn_id, "txn id", 1, ledger.MAX_SQLITE_INT)
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("SELECT 1 FROM txn WHERE txn_id = ?", (txn_id,)).fetchone() is None:
            raise ValueError(f"no transaction #{txn_id} - see `pf txn list`")
        link = _link_of(conn, txn_id)
        if link is None:
            raise ValueError(f"transaction #{txn_id} is not linked - see `pf transfer list`")
        removed = _link_dicts(conn, [link])[0]
        conn.execute("DELETE FROM transfer_link WHERE transfer_link_id = ?",
                     (link["transfer_link_id"],))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return removed


_DISMISSAL_SELECT = ("SELECT transfer_dismissal_id, low_txn_id, high_txn_id, created_at "
                     "FROM transfer_dismissal")


def _dismissal_dicts(conn: sqlite3.Connection, dismissals: list[sqlite3.Row]) -> list[dict]:
    legs = [t for d in dismissals for t in (d["low_txn_id"], d["high_txn_id"])]
    rows = ledger.transaction_rows(conn, legs)
    owners = _owner_ids(conn, legs)
    result = []
    for d in dismissals:
        low, high = d["low_txn_id"], d["high_txn_id"]
        # The out leg is the one with the negative amount; the lower id if neither is.
        out_id, in_id = (high, low) if rows[high]["amount_minor"] < 0 <= rows[low][
            "amount_minor"] else (low, high)
        result.append({
            "transfer_dismissal_id": d["transfer_dismissal_id"],
            "created_at": d["created_at"],
            "out": rows[out_id],
            "in": rows[in_id],
            "days_apart": _days_apart(rows[out_id], rows[in_id]),
            "cross_owner": owners[out_id] != owners[in_id],
        })
    return result


def _dismissal_of(conn: sqlite3.Connection, ids: list[int]) -> sqlite3.Row | None:
    return conn.execute(_DISMISSAL_SELECT + " WHERE low_txn_id = ? AND high_txn_id = ?",
                        (min(ids), max(ids))).fetchone()


def dismiss_pair(conn: sqlite3.Connection, *, txn_ids: list[int]) -> dict:
    """Record two transactions (ids in any order) as a pair that is not a transfer.

    A dismissed pair is left out of the candidates, as an unambiguous pair and inside an
    ambiguous group. It shares :func:`link_pair`'s pair checks only, not its refusals of parts
    and internal investment rows (the window does not apply); idempotent.
    Only the dismissal row is written. Returns ``{"transfer_dismissal_id", "created_at", "out":
    row, "in": row, "days_apart", "cross_owner", "already_dismissed"}``.
    """
    db.require_migrated(conn)
    ids = _pair_ids(txn_ids)
    conn.execute("BEGIN IMMEDIATE")
    try:
        _check_pair(conn, ids)
        cur = conn.execute(
            "INSERT INTO transfer_dismissal (low_txn_id, high_txn_id, created_at) "
            "VALUES (?, ?, ?) ON CONFLICT (low_txn_id, high_txn_id) DO NOTHING",
            (min(ids), max(ids), db.utc_now()))
        already = cur.rowcount == 0
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return {**_dismissal_dicts(conn, [_dismissal_of(conn, ids)])[0],
            "already_dismissed": already}


def undismiss_pair(conn: sqlite3.Connection, *, txn_ids: list[int]) -> dict:
    """Delete the dismissal of two transactions (ids in any order); returns the removed
    dismissal. The pair is a candidate again only if it still meets the candidate rule (see the
    module docstring)."""
    db.require_migrated(conn)
    ids = _pair_ids(txn_ids)
    conn.execute("BEGIN IMMEDIATE")
    try:
        dismissal = _dismissal_of(conn, ids)
        if dismissal is None:
            raise ValueError(f"transactions #{min(ids)} and #{max(ids)} are not a dismissed "
                             "pair - see `pf transfer list --dismissed`")
        removed = _dismissal_dicts(conn, [dismissal])[0]
        conn.execute("DELETE FROM transfer_dismissal WHERE transfer_dismissal_id = ?",
                     (dismissal["transfer_dismissal_id"],))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return removed


def list_dismissals(conn: sqlite3.Connection) -> list[dict]:
    """Every dismissed pair, newest dismissal first."""
    db.require_migrated(conn)
    return _dismissal_dicts(conn, conn.execute(
        _DISMISSAL_SELECT + " ORDER BY created_at DESC, transfer_dismissal_id DESC").fetchall())


def list_links(conn: sqlite3.Connection, *, non_cash: bool = False) -> list[dict]:
    """Every confirmed link, newest out leg first (``posted_on``, then link id, descending).

    ``non_cash`` keeps only links with a leg whose investment action is not ``cash`` (a buy, a
    sale, a reinvestment, income or a fee), for the owner to review; each link then also has
    ``out_action`` and ``in_action``, the stored action or None without a ``txn_investment`` row.
    """
    db.require_migrated(conn)
    where = ("WHERE EXISTS (SELECT 1 FROM txn_investment v WHERE v.txn_id IN "
             "(l.out_txn_id, l.in_txn_id) AND v.action <> 'cash') " if non_cash else "")
    links = conn.execute(
        "SELECT l.transfer_link_id, l.out_txn_id, l.in_txn_id, l.created_at "
        "FROM transfer_link l JOIN txn o ON o.txn_id = l.out_txn_id "
        f"{where}ORDER BY o.posted_on DESC, l.transfer_link_id DESC").fetchall()
    result = _link_dicts(conn, links)
    if non_cash:
        investment = _investment_rows(
            conn, [link[leg]["txn_id"] for link in result for leg in ("out", "in")])
        for link in result:
            for leg in ("out", "in"):
                row = investment.get(link[leg]["txn_id"])
                link[f"{leg}_action"] = None if row is None else row["action"]
    return result

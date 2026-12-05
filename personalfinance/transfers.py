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
    "SELECT in_txn_id FROM transfer_link)"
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
    currencies, and amounts that are not opposite (or zero). The window does not apply. Returns
    the link: ``{"transfer_link_id", "created_at", "out": row, "in": row, "days_apart",
    "cross_owner"}``.
    """
    db.require_migrated(conn)
    if isinstance(txn_ids, (str, bytes)) or not isinstance(txn_ids, (list, tuple)):
        raise ValueError("txn ids must be a list of two integers")
    if len(txn_ids) != 2:
        raise ValueError(f"pass exactly two txn ids (the two legs of the transfer), got "
                         f"{len(txn_ids)}")
    ids = [ledger._bounded_int(i, "txn id", 1, ledger.MAX_SQLITE_INT) for i in txn_ids]
    if ids[0] == ids[1]:
        raise ValueError("the two txn ids must be two different transactions")
    conn.execute("BEGIN IMMEDIATE")
    try:
        out_id, in_id = _check_pair(conn, ids)
        link_id = _insert(conn, out_id, in_id)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return _link_dicts(conn, conn.execute(_LINK_SELECT + " WHERE transfer_link_id = ?",
                                          (link_id,)).fetchall())[0]


def link_unambiguous(conn: sqlite3.Connection, *,
                     window_days: int = DEFAULT_WINDOW_DAYS) -> dict:
    """Link every unambiguous candidate pair; ambiguous groups are never touched.

    The candidates are recomputed inside the same write transaction, so a concurrent writer
    cannot make a pair ambiguous between the check and the link. Returns ``{"linked": [link],
    "ambiguous_skipped": <number of ambiguous groups>}``.
    """
    db.require_migrated(conn)
    window_days = _window(window_days)
    conn.execute("BEGIN IMMEDIATE")
    try:
        found = _candidates(conn, window_days)
        link_ids = [_insert(conn, p["out"]["txn_id"], p["in"]["txn_id"])
                    for p in found["unambiguous"]]
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    links = {link["transfer_link_id"]: link for link in _link_dicts(conn, [
        conn.execute(_LINK_SELECT + " WHERE transfer_link_id = ?", (i,)).fetchone()
        for i in link_ids])}
    return {"linked": [links[i] for i in link_ids],
            "ambiguous_skipped": len(found["ambiguous"])}


def unlink(conn: sqlite3.Connection, *, txn_id: int) -> dict:
    """Remove the link either leg ``txn_id`` belongs to; returns the removed link.

    Only the link row is deleted, so every transaction is exactly as it was before linking.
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


def list_links(conn: sqlite3.Connection) -> list[dict]:
    """Every confirmed link, newest out leg first (``posted_on``, then link id, descending)."""
    db.require_migrated(conn)
    links = conn.execute(
        "SELECT l.transfer_link_id, l.out_txn_id, l.in_txn_id, l.created_at "
        "FROM transfer_link l JOIN txn o ON o.txn_id = l.out_txn_id "
        "ORDER BY o.posted_on DESC, l.transfer_link_id DESC").fetchall()
    return _link_dicts(conn, links)

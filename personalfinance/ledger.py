"""Ledger queries (transactions and import batches; shared by the CLI and MCP), the CLI-only
per-transaction owner override, manual transaction categories, transaction tags,
owner-written transaction notes, transaction parts, transaction documents (FilingCabinet
references), transaction orders (retailer order references), the CLI-only import batch revert
and the removal of a single transaction."""

from __future__ import annotations

import re
import sqlite3

from . import accounts, categories, db, money, tags
from .extraction import ACCOUNT_DIGITS

MAX_LIMIT = 1000
MAX_SET_CATEGORY = 500  # transaction ids per set-category call
MAX_SQLITE_INT = 2**63 - 1  # the largest value SQLite can bind as an INTEGER
# A transaction note's length bound (as for a balance document note; not imported from
# balances, which imports this module).
TXN_NOTE_MAX_CHARS = 200
# A run of ACCOUNT_DIGITS or more decimal digits (any script, so full-width digits count too)
# looks like an account or card number and is never stored in a note.
_NOTE_DIGIT_RUN = re.compile(rf"\d{{{ACCOUNT_DIGITS},}}")
# Transaction orders (docs/Architecture.md, "Transaction orders"): an `external_ref` row with
# this system, the owner's source name in `ref_kind` and the retailer's order id in `ref_value`.
ORDER_SYSTEM = "order"
ORDER_SOURCE_MAX_CHARS = 32
ORDER_ID_MAX_CHARS = 64
ORDER_ID_DIGITS = 13  # an unbroken run this long is card-number length; many order ids have 9-12
_ORDER_ID_DIGIT_RUN = re.compile(rf"\d{{{ORDER_ID_DIGITS},}}")
_ORDER_SOURCE = re.compile(r"[a-z0-9][a-z0-9._-]*")
# Transaction parts (016_txn_part; docs/Architecture.md, "Transaction parts").
MAX_TXN_PARTS = 500
PART_LABEL_MAX_CHARS = TXN_NOTE_MAX_CHARS
SPLIT_KEYS = frozenset({"parts"})
PART_KEYS = frozenset({"amount", "category", "label", "tags"})


def _bounded_int(value: int, what: str, low: int, high: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{what} must be an integer, got {value!r}")
    if value < low or (high is not None and value > high):
        bounds = f"between {low} and {high}" if high is not None else f"at least {low}"
        raise ValueError(f"{what} must be {bounds}, got {value}")
    return value


def list_transactions(
    conn: sqlite3.Connection,
    *,
    account: str | None = None,
    owner: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 100,
    offset: int = 0,
    uncategorized: bool = False,
    category: str | None = None,
    include_children: bool = False,
    tag: str | None = None,
    has_note: bool = False,
    has_parts: bool = False,
    has_receipt: bool = False,
    has_order: bool = False,
) -> list[dict]:
    """Transactions, newest first (``posted_on`` then ``txn_id``, both descending).

    ``account`` is an account name and ``owner`` an owner name (each must exist; both may be
    given); ``since`` / ``until`` are inclusive ISO dates; ``limit`` is 1..1000 and ``offset``
    at least 0. ``owner`` filters by each transaction's derived owner (the ``txn_owner`` view:
    its override, else the account's owner on ``posted_on``). Each row has ``txn_id``,
    ``account``, ``owner`` (the derived owner), ``owner_overridden`` (bool), ``posted_on``,
    ``amount_minor``, ``currency``, ``payee``, ``description``, ``category`` (the full path,
    e.g. ``Food:Groceries``, or None), ``category_source`` (``manual`` | ``rule`` | None),
    ``category_rule`` (the label of the rule that assigned it, or None) and ``import_batch_id``.
    ``uncategorized`` keeps only rows without a category; ``category`` (an existing path) keeps
    only rows in exactly that category, or with ``include_children`` also in its descendants.
    ``tag`` (an existing tag name, any case) keeps only rows carrying that tag; it combines with
    every other filter. ``has_note`` keeps only rows with a note; ``has_parts`` only rows with
    parts; ``has_receipt`` only rows with a FilingCabinet document; ``has_order`` only rows with
    a retailer order. Each row also has ``note`` (the owner-written note, or None) and
    ``tags``: ``[{"name", "source", "rule"}]`` by name.
    A row whose transaction has parts also has ``parts`` (see :func:`get_transaction`); a row
    without parts has no ``parts`` key at all. In the same way only a row whose transaction has
    FilingCabinet documents has ``documents``: ``[{"sha256", "note"}]`` in record order, and
    only one with retailer orders has ``orders``: ``[{"source", "order"}]`` in record order.

    The ``category`` (with ``include_children``) and ``tag`` filters also match through parts:
    a transaction matches when its own category or tags match or any part's do (a part's tags
    for this are its own plus the transaction's). ``uncategorized`` treats a transaction with
    parts as categorized. Under a ``category`` or ``tag`` filter, a row with parts also has
    ``matched_parts``: the positions of the parts that match every such filter, ``[]`` when
    the transaction matched only through its own category or tags.
    """
    db.require_migrated(conn)
    limit = _bounded_int(limit, "limit", 1, MAX_LIMIT)
    offset = _bounded_int(offset, "offset", 0, MAX_SQLITE_INT)
    where, params, match = _txn_where(
        conn, account=account, owner=owner, since=since, until=until,
        uncategorized=uncategorized, category=category, include_children=include_children,
        tag=tag, has_note=has_note, has_parts=has_parts, has_receipt=has_receipt,
        has_order=has_order)
    sql = _TXN_SELECT + where + _TXN_ORDER + " LIMIT ? OFFSET ?"
    rows = [_txn_row(row) for row in conn.execute(sql, (*params, limit, offset)).fetchall()]
    rows = _attach_orders(conn, _attach_documents(
        conn, _attach_parts(conn, _attach_tags(conn, rows))))
    if match["category_ids"] is not None or match["tag_id"] is not None:
        _matched_parts(conn, rows, **match)
    return rows


def count_transactions(
    conn: sqlite3.Connection,
    *,
    account: str | None = None,
    owner: str | None = None,
    since: str | None = None,
    until: str | None = None,
    uncategorized: bool = False,
    category: str | None = None,
    include_children: bool = False,
    tag: str | None = None,
    has_note: bool = False,
    has_parts: bool = False,
    has_receipt: bool = False,
    has_order: bool = False,
) -> int:
    """The number of transactions matching the :func:`list_transactions` filters: always the
    number of rows it returns with the same filters and no limit. Invalid filters are refused
    with the same messages."""
    db.require_migrated(conn)
    where, params, _ = _txn_where(
        conn, account=account, owner=owner, since=since, until=until,
        uncategorized=uncategorized, category=category, include_children=include_children,
        tag=tag, has_note=has_note, has_parts=has_parts, has_receipt=has_receipt,
        has_order=has_order)
    return conn.execute("SELECT COUNT(*) " + _TXN_FROM + where, params).fetchone()[0]


def _txn_where(
    conn: sqlite3.Connection,
    *,
    account: str | None,
    owner: str | None,
    since: str | None,
    until: str | None,
    uncategorized: bool,
    category: str | None,
    include_children: bool,
    tag: str | None,
    has_note: bool,
    has_parts: bool,
    has_receipt: bool,
    has_order: bool,
) -> tuple[str, list, dict]:
    """Validate the transaction filters and build ``(" WHERE ..." or "", params, match)``
    over :data:`_TXN_FROM`; shared by the list and the count so they never disagree. The
    category, uncategorized and tag filters read parts too: a transaction matches through its
    own category or tags or through any part's. ``match`` is ``{"category_ids", "tag_id"}``
    (each None when not filtered) for :func:`_matched_parts`."""
    since = accounts.clean_date(since, "since")
    until = accounts.clean_date(until, "until")
    if since and until and until < since:
        raise ValueError(f"until ({until}) is before since ({since})")
    if uncategorized and category is not None:
        raise ValueError("pass either uncategorized or a category, not both")
    if include_children and category is None:
        raise ValueError("include children needs a category")
    where, params = [], []
    if account is not None:
        name = accounts.clean_name(account, "account name")
        row = conn.execute("SELECT account_id FROM account WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise ValueError(f"no account named {name!r} - see `pf account list`")
        where.append("t.account_id = ?")
        params.append(row["account_id"])
    if owner is not None:
        where.append("tw.owner_id = ?")
        params.append(accounts.owner_id(conn, owner))
    if since:
        where.append("t.posted_on >= ?")
        params.append(since)
    if until:
        where.append("t.posted_on <= ?")
        params.append(until)
    match: dict = {"category_ids": None, "tag_id": None}
    if uncategorized:
        where.append("t.category_id IS NULL AND NOT " + _HAS_PARTS)
    if category is not None:
        cid = categories.category_id(conn, category)
        if include_children:
            where.append(f"(t.category_id IN {_SUBTREE} OR EXISTS (SELECT 1 FROM txn_part p "
                         f"WHERE p.txn_id = t.txn_id AND p.category_id IN {_SUBTREE}))")
            match["category_ids"] = [r[0] for r in conn.execute(_SUBTREE[1:-1], (cid,))]
        else:
            where.append("(t.category_id = ? OR EXISTS (SELECT 1 FROM txn_part p "
                         "WHERE p.txn_id = t.txn_id AND p.category_id = ?))")
            match["category_ids"] = [cid]
        params += [cid, cid]
    if tag is not None:
        tid = tags.tag_id(conn, tag)
        where.append(_HAS_TAG)
        params += [tid, tid]
        match["tag_id"] = tid
    if has_note:
        where.append("t.note IS NOT NULL")
    if has_parts:
        where.append(_HAS_PARTS)
    if has_receipt:
        where.append(_HAS_RECEIPT)
        params += [FILINGCABINET_SYSTEM, FILINGCABINET_REF_KIND]
    if has_order:
        where.append(_HAS_ORDER)
        params.append(ORDER_SYSTEM)
    return (" WHERE " + " AND ".join(where) if where else ""), params, match


# The transaction or one of its parts carries the tag (two bound parameters: the tag id twice).
_HAS_TAG = ("(EXISTS (SELECT 1 FROM txn_tag x WHERE x.txn_id = t.txn_id AND x.tag_id = ?) "
            "OR EXISTS (SELECT 1 FROM txn_part_tag pt JOIN txn_part p "
            "ON p.txn_part_id = pt.txn_part_id WHERE p.txn_id = t.txn_id AND pt.tag_id = ?))")

# The transaction has parts.
_HAS_PARTS = "EXISTS (SELECT 1 FROM txn_part p WHERE p.txn_id = t.txn_id)"

# The transaction has a FilingCabinet document (two bound parameters: system and ref kind).
_HAS_RECEIPT = ("EXISTS (SELECT 1 FROM external_ref r WHERE r.entity_type = 'txn' "
                "AND r.entity_id = t.txn_id AND r.system = ? AND r.ref_kind = ?)")

# The transaction has a retailer order, of any source (one bound parameter: the system).
_HAS_ORDER = ("EXISTS (SELECT 1 FROM external_ref r WHERE r.entity_type = 'txn' "
              "AND r.entity_id = t.txn_id AND r.system = ?)")

# The ids of a category and its descendants (one bound parameter: the category id).
_SUBTREE = (
    "(WITH RECURSIVE sub(id) AS (SELECT ? UNION "
    "SELECT c.category_id FROM category c JOIN sub ON c.parent_id = sub.id) SELECT id FROM sub)"
)

# The joins every transaction read uses; the list and the count share them.
_TXN_FROM = (
    "FROM txn t "
    "JOIN account a ON a.account_id = t.account_id "
    "JOIN txn_owner tw ON tw.txn_id = t.txn_id "
    "LEFT JOIN owner o ON o.owner_id = tw.owner_id "
    "LEFT JOIN category_path c ON c.category_id = t.category_id"
)

_TXN_SELECT = (
    "SELECT t.txn_id, a.name AS account, o.name AS owner, tw.owner_overridden, t.posted_on, "
    "t.amount_minor, t.currency, t.payee, t.description, c.path AS category, "
    "t.category_source, t.category_rule, t.import_batch_id, t.note "
) + _TXN_FROM

_TXN_ORDER = " ORDER BY t.posted_on DESC, t.txn_id DESC"


def _txn_row(row: sqlite3.Row) -> dict:
    txn = dict(row)
    txn["owner_overridden"] = bool(txn["owner_overridden"])
    return txn


def _attach_tags(conn: sqlite3.Connection, rows: list[dict]) -> list[dict]:
    """Set each row's ``tags`` (``[{"name", "source", "rule"}]``, by name) in place; returns
    ``rows``. One query per 500 ids, not a join in the main select."""
    found: dict[int, list[dict]] = {}
    ids = list(dict.fromkeys(r["txn_id"] for r in rows))
    for start in range(0, len(ids), 500):  # stay under SQLite's bound-parameter limit
        chunk = ids[start:start + 500]
        marks = ", ".join("?" * len(chunk))
        for row in conn.execute(
            "SELECT x.txn_id, g.name, x.source, x.rule FROM txn_tag x "
            f"JOIN tag g ON g.tag_id = x.tag_id WHERE x.txn_id IN ({marks}) "
            "ORDER BY g.name_key, g.tag_id", chunk,
        ):
            found.setdefault(row["txn_id"], []).append(
                {"name": row["name"], "source": row["source"], "rule": row["rule"]})
    for r in rows:
        r["tags"] = found.get(r["txn_id"], [])
    return rows


def _attach_parts(conn: sqlite3.Connection, rows: list[dict], *,
                  always: bool = False) -> list[dict]:
    """Set ``parts`` in place on each row whose transaction has parts (on every row with
    ``always``, ``[]`` when none); returns ``rows``. Each part is ``{"position",
    "amount_minor", "category", "label", "tags"}`` (tag names by name), parts by position.
    One query per 500 ids."""
    found: dict[int, list[dict]] = {}
    ids = list(dict.fromkeys(r["txn_id"] for r in rows))
    for start in range(0, len(ids), 500):  # stay under SQLite's bound-parameter limit
        chunk = ids[start:start + 500]
        marks = ", ".join("?" * len(chunk))
        by_part: dict[int, dict] = {}
        for row in conn.execute(
            "SELECT p.txn_part_id, p.txn_id, p.position, p.amount_minor, c.path AS category, "
            "p.label FROM txn_part p JOIN category_path c ON c.category_id = p.category_id "
            f"WHERE p.txn_id IN ({marks}) ORDER BY p.txn_id, p.position", chunk,
        ):
            part = {"position": row["position"], "amount_minor": row["amount_minor"],
                    "category": row["category"], "label": row["label"], "tags": []}
            by_part[row["txn_part_id"]] = part
            found.setdefault(row["txn_id"], []).append(part)
        for row in conn.execute(
            "SELECT x.txn_part_id, g.name FROM txn_part_tag x "
            "JOIN txn_part p ON p.txn_part_id = x.txn_part_id "
            f"JOIN tag g ON g.tag_id = x.tag_id WHERE p.txn_id IN ({marks}) "
            "ORDER BY g.name_key, g.tag_id", chunk,
        ):
            by_part[row["txn_part_id"]]["tags"].append(row["name"])
    for r in rows:
        if r["txn_id"] in found or always:
            r["parts"] = found.get(r["txn_id"], [])
    return rows


def _attach_documents(conn: sqlite3.Connection, rows: list[dict]) -> list[dict]:
    """Set ``documents`` (``[{"sha256", "note"}]``, in record order) in place on each row whose
    transaction holds FilingCabinet documents, and on no other; returns ``rows``. One query per
    500 ids."""
    found: dict[int, list[dict]] = {}
    ids = list(dict.fromkeys(r["txn_id"] for r in rows))
    for start in range(0, len(ids), 500):  # stay under SQLite's bound-parameter limit
        chunk = ids[start:start + 500]
        marks = ", ".join("?" * len(chunk))
        for row in conn.execute(
            "SELECT r.entity_id, r.ref_value, n.note FROM external_ref r "
            "LEFT JOIN txn_document_note n ON n.external_ref_id = r.external_ref_id "
            "WHERE r.entity_type = 'txn' AND r.system = ? AND r.ref_kind = ? "
            f"AND r.entity_id IN ({marks}) ORDER BY r.external_ref_id",
            (FILINGCABINET_SYSTEM, FILINGCABINET_REF_KIND, *chunk),
        ):
            found.setdefault(row["entity_id"], []).append(
                {"sha256": row["ref_value"], "note": row["note"]})
    for r in rows:
        if r["txn_id"] in found:
            r["documents"] = found[r["txn_id"]]
    return rows


def _attach_orders(conn: sqlite3.Connection, rows: list[dict]) -> list[dict]:
    """Set ``orders`` (``[{"source", "order"}]``, in record order) in place on each row whose
    transaction holds retailer orders, and on no other; returns ``rows``. One query per 500
    ids."""
    found: dict[int, list[dict]] = {}
    ids = list(dict.fromkeys(r["txn_id"] for r in rows))
    for start in range(0, len(ids), 500):  # stay under SQLite's bound-parameter limit
        chunk = ids[start:start + 500]
        marks = ", ".join("?" * len(chunk))
        for row in conn.execute(
            "SELECT entity_id, ref_kind, ref_value FROM external_ref "
            "WHERE entity_type = 'txn' AND system = ? "
            f"AND entity_id IN ({marks}) ORDER BY external_ref_id", (ORDER_SYSTEM, *chunk),
        ):
            found.setdefault(row["entity_id"], []).append(
                {"source": row["ref_kind"], "order": row["ref_value"]})
    for r in rows:
        if r["txn_id"] in found:
            r["orders"] = found[r["txn_id"]]
    return rows


def _matched_parts(conn: sqlite3.Connection, rows: list[dict], *,
                   category_ids: list[int] | None, tag_id: int | None) -> None:
    """Set ``matched_parts`` in place on each row that has ``parts``: the positions (sorted)
    of the parts satisfying every given filter (category: the part's category is one of
    ``category_ids``; tag: the part or its transaction carries ``tag_id``). ``[]`` means the
    transaction matched through its own category or tags only. One query per 500 ids."""
    ids = [r["txn_id"] for r in rows if "parts" in r]
    found: dict[int, list[int]] = {}
    for start in range(0, len(ids), 500):  # stay under SQLite's bound-parameter limit
        chunk = ids[start:start + 500]
        sql = ("SELECT p.txn_id, p.position FROM txn_part p "
               f"WHERE p.txn_id IN ({', '.join('?' * len(chunk))})")
        params: list = list(chunk)
        if category_ids is not None:
            sql += f" AND p.category_id IN ({', '.join('?' * len(category_ids))})"
            params += category_ids
        if tag_id is not None:
            sql += (" AND (EXISTS (SELECT 1 FROM txn_part_tag pt WHERE "
                    "pt.txn_part_id = p.txn_part_id AND pt.tag_id = ?) OR EXISTS (SELECT 1 "
                    "FROM txn_tag x WHERE x.txn_id = p.txn_id AND x.tag_id = ?))")
            params += [tag_id, tag_id]
        for row in conn.execute(sql + " ORDER BY p.txn_id, p.position", params):
            found.setdefault(row["txn_id"], []).append(row["position"])
    for r in rows:
        if "parts" in r:
            r["matched_parts"] = found.get(r["txn_id"], [])


def _row(conn: sqlite3.Connection, txn_id: int) -> dict:
    return _attach_orders(conn, _attach_documents(conn, _attach_parts(conn, _attach_tags(
        conn, [_txn_row(conn.execute(
            _TXN_SELECT + " WHERE t.txn_id = ?", (txn_id,)).fetchone())]))))[0]


def transaction_rows(conn: sqlite3.Connection, txn_ids: list[int]) -> dict[int, dict]:
    """The rows of the existing transactions among ``txn_ids``, keyed by id, in the
    :func:`list_transactions` shape (including the derived ``owner``). Missing ids are absent."""
    ids = list(dict.fromkeys(txn_ids))
    rows: dict[int, dict] = {}
    for start in range(0, len(ids), 500):  # stay under SQLite's bound-parameter limit
        chunk = ids[start:start + 500]
        marks = ", ".join("?" * len(chunk))
        for row in conn.execute(_TXN_SELECT + f" WHERE t.txn_id IN ({marks})", chunk):
            rows[row["txn_id"]] = _txn_row(row)
    _attach_tags(conn, list(rows.values()))
    return rows


def set_txn_owner(conn: sqlite3.Connection, *, txn_id: int, owner: str | None) -> dict:
    """Set (``owner`` names an existing owner) or clear (``owner`` None) the owner override of
    transaction ``txn_id``; returns the transaction row as :func:`list_transactions` does.

    Clearing a transaction that has no override, and setting the override it already has, are
    refused as no-ops.
    """
    db.require_migrated(conn)
    txn_id = _bounded_int(txn_id, "txn id", 1, MAX_SQLITE_INT)
    row = conn.execute("SELECT owner_override_id FROM txn WHERE txn_id = ?",
                       (txn_id,)).fetchone()
    if row is None:
        raise ValueError(f"no transaction #{txn_id} - see `pf txn list`")
    oid = accounts.owner_id(conn, owner) if owner is not None else None
    if oid is None and row["owner_override_id"] is None:
        raise ValueError(f"transaction #{txn_id} has no owner override to clear")
    if oid is not None and row["owner_override_id"] == oid:
        raise ValueError(f"transaction #{txn_id} is already overridden to that owner")
    with conn:
        conn.execute("UPDATE txn SET owner_override_id = ? WHERE txn_id = ?", (oid, txn_id))
    return _row(conn, txn_id)


def _clean_owner_text(value: object, what: str) -> str:
    """Owner-written text under the note rules, trimmed: a string, not blank, free of control
    and format characters, at most :data:`TXN_NOTE_MAX_CHARS` characters and holding no run of
    9 or more digits; ``ValueError`` otherwise. Messages name ``what`` and never echo the
    text."""
    if not isinstance(value, str):
        raise ValueError(f"{what} must be a string")
    cleaned = accounts.clean_name(value, what)
    if len(cleaned) > TXN_NOTE_MAX_CHARS:
        raise ValueError(f"{what} is longer than {TXN_NOTE_MAX_CHARS} characters")
    if _NOTE_DIGIT_RUN.search(cleaned):
        raise ValueError(f"{what} holds a run of {ACCOUNT_DIGITS} or more digits, which looks "
                         "like an account or card number")
    return cleaned


def _clean_note(note: object) -> str:
    """A transaction note, trimmed; ``ValueError`` otherwise. Messages never echo the text."""
    if not isinstance(note, str):
        raise ValueError("txn note must be a string")
    if not note.strip():
        raise ValueError("txn note must not be blank (use clear to remove a note)")
    return _clean_owner_text(note, "txn note")


def set_txn_note(conn: sqlite3.Connection, *, txn_id: int, note: str | None) -> dict:
    """Set or replace (``note`` a string) or clear (None) the owner-written note of
    transaction ``txn_id``; returns the transaction row as :func:`list_transactions` does.

    Only the note changes: category, tags, owner and amount never do. A note is trimmed, at
    most :data:`TXN_NOTE_MAX_CHARS` characters, free of control and format characters, and
    holds no run of 9 or more digits. Clearing a transaction that has no note, and setting the
    note it already has, are refused as no-ops.
    """
    db.require_migrated(conn)
    txn_id = _bounded_int(txn_id, "txn id", 1, MAX_SQLITE_INT)
    cleaned = _clean_note(note) if note is not None else None
    row = conn.execute("SELECT note FROM txn WHERE txn_id = ?", (txn_id,)).fetchone()
    if row is None:
        raise ValueError(f"no transaction #{txn_id} - see `pf txn list`")
    if cleaned is None and row["note"] is None:
        raise ValueError(f"transaction #{txn_id} has no note to clear")
    if cleaned is not None and row["note"] == cleaned:
        raise ValueError(f"transaction #{txn_id} already has that note")
    with conn:
        conn.execute("UPDATE txn SET note = ? WHERE txn_id = ?", (cleaned, txn_id))
    return _row(conn, txn_id)


def set_txn_category(conn: sqlite3.Connection, *, txn_ids: list[int],
                     category: str | None) -> list[dict]:
    """Set (``category`` an existing path) or clear (None) the category of every transaction
    in ``txn_ids`` (1..500 distinct ids), all or nothing; returns their rows in that order.

    Setting is manual (``category_source = 'manual'``), which rules never overwrite. Clearing
    makes a transaction uncategorized again, so rules may assign it later. Refused as no-ops:
    clearing an uncategorized transaction, and setting the manual category it already has.
    """
    db.require_migrated(conn)
    ids = _txn_ids(txn_ids)
    cid = categories.category_id(conn, category) if category is not None else None
    for txn_id in ids:
        row = conn.execute("SELECT category_id, category_source FROM txn WHERE txn_id = ?",
                           (txn_id,)).fetchone()
        if row is None:
            raise ValueError(f"no transaction #{txn_id} - see `pf txn list`")
        if cid is None and row["category_id"] is None:
            raise ValueError(f"transaction #{txn_id} has no category to clear")
        if cid is not None and (row["category_id"], row["category_source"]) == (cid, "manual"):
            raise ValueError(f"transaction #{txn_id} already has that category (set manually)")
    source = "manual" if cid is not None else None
    with conn:
        conn.executemany(
            "UPDATE txn SET category_id = ?, category_source = ?, category_rule = NULL "
            "WHERE txn_id = ?", [(cid, source, txn_id) for txn_id in ids])
    return [_row(conn, txn_id) for txn_id in ids]


def _txn_ids(txn_ids: list[int]) -> list[int]:
    """1..MAX_SET_CATEGORY distinct transaction ids (existence is checked by the caller)."""
    if isinstance(txn_ids, (str, bytes)) or not isinstance(txn_ids, (list, tuple)):
        raise ValueError("txn ids must be a list of integers")
    if not txn_ids:
        raise ValueError("pass at least one txn id")
    if len(txn_ids) > MAX_SET_CATEGORY:
        raise ValueError(f"at most {MAX_SET_CATEGORY} txn ids at once, got {len(txn_ids)}")
    ids = [_bounded_int(i, "txn id", 1, MAX_SQLITE_INT) for i in txn_ids]
    if len(set(ids)) != len(ids):
        raise ValueError("each txn id may be given only once")
    return ids


def set_txn_tags(conn: sqlite3.Connection, *, txn_ids: list[int], add: list[str] | None = None,
                 remove: list[str] | None = None) -> list[dict]:
    """Add and/or remove existing tags on every transaction in ``txn_ids`` (1..500 distinct
    ids), all or nothing; returns their rows in that order.

    An added tag is a manual link (``source = 'manual'``), which rules never add over, remove
    or relabel; adding a tag a rule had set makes that link manual. Removing deletes the link
    whatever its source, so a rule that still matches adds it back on the next categorize. The
    category is never touched. Refused: a tag in both ``add`` and ``remove``, and a call that
    would change nothing at all.
    """
    db.require_migrated(conn)
    if add is None and remove is None:
        raise ValueError("pass tags to add or remove")
    ids = _txn_ids(txn_ids)
    add_ids = tags.tag_ids(conn, add, "tags to add") if add is not None else []
    remove_ids = tags.tag_ids(conn, remove, "tags to remove") if remove is not None else []
    if set(add_ids) & set(remove_ids):
        raise ValueError("a tag cannot be both added and removed")
    changes = 0
    for txn_id in ids:
        if conn.execute("SELECT 1 FROM txn WHERE txn_id = ?", (txn_id,)).fetchone() is None:
            raise ValueError(f"no transaction #{txn_id} - see `pf txn list`")
        have = {r["tag_id"]: r["source"] for r in conn.execute(
            "SELECT tag_id, source FROM txn_tag WHERE txn_id = ?", (txn_id,))}
        changes += sum(1 for t in add_ids if have.get(t) != "manual")
        changes += sum(1 for t in remove_ids if t in have)
    if not changes:
        raise ValueError("nothing to change: the transactions already have the tags to add "
                         "(set manually) and none of the tags to remove")
    now = db.utc_now()
    with conn:
        conn.executemany(
            "INSERT INTO txn_tag (txn_id, tag_id, source, rule, created_at) "
            "VALUES (?, ?, 'manual', NULL, ?) "
            "ON CONFLICT(txn_id, tag_id) DO UPDATE SET source = 'manual', rule = NULL",
            [(txn_id, t, now) for txn_id in ids for t in add_ids])
        conn.executemany("DELETE FROM txn_tag WHERE txn_id = ? AND tag_id = ?",
                         [(txn_id, t) for txn_id in ids for t in remove_ids])
    return [_row(conn, txn_id) for txn_id in ids]


# --- transaction parts (016_txn_part) ------------------------------------------------------

def get_transaction(conn: sqlite3.Connection, *, txn_id: int) -> dict:
    """One transaction in the :func:`list_transactions` row shape, with ``parts`` always set
    (``[]`` when it has none) and ``documents`` and ``orders`` only when it has some. An
    unknown id raises ``ValueError``."""
    db.require_migrated(conn)
    txn_id = _bounded_int(txn_id, "txn id", 1, MAX_SQLITE_INT)
    row = conn.execute(_TXN_SELECT + " WHERE t.txn_id = ?", (txn_id,)).fetchone()
    if row is None:
        raise ValueError(f"no transaction #{txn_id} - see `pf txn list`")
    return _attach_orders(conn, _attach_documents(
        conn, _attach_parts(conn, _attach_tags(conn, [_txn_row(row)]), always=True)))[0]


def txn_ids_with_parts(conn: sqlite3.Connection, txn_ids: list[int]) -> set[int]:
    """The ids among ``txn_ids`` whose transaction has parts. One query per 500 ids."""
    ids = list(dict.fromkeys(txn_ids))
    found: set[int] = set()
    for start in range(0, len(ids), 500):  # stay under SQLite's bound-parameter limit
        chunk = ids[start:start + 500]
        marks = ", ".join("?" * len(chunk))
        found.update(r[0] for r in conn.execute(
            f"SELECT DISTINCT txn_id FROM txn_part WHERE txn_id IN ({marks})", chunk))
    return found


def _split_target(conn: sqlite3.Connection, txn_id: int) -> sqlite3.Row:
    """The transaction to split (``txn_id``, ``amount_minor``, ``currency``); refuses an
    unknown id, a confirmed transfer leg and an investment-statement row."""
    row = conn.execute("SELECT txn_id, amount_minor, currency FROM txn WHERE txn_id = ?",
                       (txn_id,)).fetchone()
    if row is None:
        raise ValueError(f"no transaction #{txn_id} - see `pf txn list`")
    if conn.execute("SELECT 1 FROM transfer_link WHERE out_txn_id = ? OR in_txn_id = ?",
                    (txn_id, txn_id)).fetchone() is not None:
        raise ValueError(f"transaction #{txn_id} is a confirmed transfer leg - unlink it first "
                         f"(`pf transfer unlink --txn {txn_id}`); nothing stored")
    if conn.execute("SELECT 1 FROM txn_investment WHERE txn_id = ?",
                    (txn_id,)).fetchone() is not None:
        raise ValueError(f"transaction #{txn_id} is an investment-statement transaction; parts "
                         "are not supported; nothing stored")
    return row


def _unknown_keys(data: dict, allowed: frozenset, where: str) -> None:
    unknown = [k for k in data if k not in allowed]
    if unknown:  # the keys themselves are never echoed
        raise ValueError(f"{where} has unknown key(s) ({len(unknown)}) - allowed: "
                         f"{', '.join(sorted(allowed))}")


def _validate_parts(conn: sqlite3.Connection, submission: object, currency: str, *,
                    unsplit: str = "pf txn unsplit") -> list[dict]:
    """The parts of a split submission, validated (see :func:`split_txn`); one dict per part
    in submission order: ``position``, ``amount_minor``, ``category`` (canonical path),
    ``category_id``, ``label``, ``tags`` (canonical names, by name) and ``tag_ids``.
    ``unsplit`` is the verb the empty-list refusal names."""
    if not isinstance(submission, dict):
        raise ValueError("a split submission must be a JSON object with a parts list")
    _unknown_keys(submission, SPLIT_KEYS, "the split submission")
    parts = submission.get("parts")
    if isinstance(parts, (str, bytes)) or not isinstance(parts, (list, tuple)):
        raise ValueError("a split submission needs parts: a list of part objects")
    if not parts:
        raise ValueError(f"parts must hold at least one part (use `{unsplit}` to remove "
                         "parts)")
    if len(parts) > MAX_TXN_PARTS:
        raise ValueError(f"at most {MAX_TXN_PARTS} parts per transaction, got {len(parts)}")
    paths = {r["category_id"]: r["path"]
             for r in conn.execute("SELECT category_id, path FROM category_path")}
    out = []
    for position, part in enumerate(parts, start=1):
        where = f"part {position}"
        if not isinstance(part, dict):
            raise ValueError(f"{where} must be an object")
        _unknown_keys(part, PART_KEYS, where)
        amount = part.get("amount")
        if amount is None:
            raise ValueError(f"{where} needs an amount")
        if not isinstance(amount, str):
            raise ValueError(f"{where} amount must be decimal text (a JSON string such as "
                             "\"-12.34\"), not a number")
        try:
            amount_minor = money.parse_amount(amount, currency)
        except ValueError as exc:
            raise ValueError(f"{where} amount: {exc}") from None
        if amount_minor == 0:
            raise ValueError(f"{where} amount must be non-zero")
        category = part.get("category")
        if category is None:
            raise ValueError(f"{where} needs a category")
        if not isinstance(category, str):
            raise ValueError(f"{where} category must be a category path (a string)")
        cid = categories.category_id(conn, category)
        label = part.get("label")
        if label is not None:
            label = _clean_owner_text(label, f"{where} label")
        names = part.get("tags")
        tag_ids = (tags.tag_ids(conn, names, f"{where} tags")
                   if names is not None and names != [] else [])
        tag_names = sorted(
            ((r["name_key"], r["tag_id"], r["name"]) for r in conn.execute(
                f"SELECT tag_id, name, name_key FROM tag WHERE tag_id IN "
                f"({', '.join('?' * len(tag_ids))})", tag_ids)) if tag_ids else [])
        out.append({"position": position, "amount_minor": amount_minor,
                    "category": paths[cid], "category_id": cid, "label": label,
                    "tags": [n for _, _, n in tag_names], "tag_ids": tag_ids})
    return out


def _part_keys(parts: list[dict]) -> list[tuple]:
    return [(p["position"], p["amount_minor"], p["category_id"], p["label"],
             frozenset(p["tag_ids"])) for p in parts]


def _stored_part_keys(conn: sqlite3.Connection, txn_id: int) -> list[tuple]:
    tag_sets: dict[int, set[int]] = {}
    for r in conn.execute("SELECT x.txn_part_id, x.tag_id FROM txn_part_tag x JOIN txn_part p "
                          "ON p.txn_part_id = x.txn_part_id WHERE p.txn_id = ?", (txn_id,)):
        tag_sets.setdefault(r["txn_part_id"], set()).add(r["tag_id"])
    return [(r["position"], r["amount_minor"], r["category_id"], r["label"],
             frozenset(tag_sets.get(r["txn_part_id"], ())))
            for r in conn.execute("SELECT txn_part_id, position, amount_minor, category_id, "
                                  "label FROM txn_part WHERE txn_id = ? ORDER BY position",
                                  (txn_id,))]


def _split_plan(conn: sqlite3.Connection, txn_id: int, submission: object) -> dict:
    target = _split_target(conn, txn_id)
    currency = target["currency"]
    parts = _validate_parts(conn, submission, currency)
    total = sum(p["amount_minor"] for p in parts)
    if total != target["amount_minor"]:
        fmt = money.format_minor
        raise ValueError(
            f"the parts of transaction #{txn_id} do not sum to its amount: parts "
            f"{fmt(total, currency)} {currency}, transaction "
            f"{fmt(target['amount_minor'], currency)} {currency}, difference "
            f"{fmt(target['amount_minor'] - total, currency)} {currency} - nothing stored")
    replaced = conn.execute("SELECT COUNT(*) FROM txn_part WHERE txn_id = ?",
                            (txn_id,)).fetchone()[0]
    return {"txn_id": txn_id, "currency": currency, "amount_minor": target["amount_minor"],
            "parts_sum_minor": total, "replaced": replaced, "_parts": parts,
            "parts": [{k: p[k] for k in ("position", "amount_minor", "category", "label",
                                         "tags")} for p in parts]}


def _insert_parts(conn: sqlite3.Connection, txn_id: int, parts: list[dict]) -> None:
    now = db.utc_now()
    for p in parts:
        cur = conn.execute(
            "INSERT INTO txn_part (txn_id, position, amount_minor, category_id, label, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (txn_id, p["position"], p["amount_minor"], p["category_id"], p["label"], now))
        conn.executemany("INSERT INTO txn_part_tag (txn_part_id, tag_id, created_at) "
                         "VALUES (?, ?, ?)", [(cur.lastrowid, t, now) for t in p["tag_ids"]])


def _delete_parts(conn: sqlite3.Connection, txn_id: int) -> None:
    conn.execute("DELETE FROM txn_part_tag WHERE txn_part_id IN "
                 "(SELECT txn_part_id FROM txn_part WHERE txn_id = ?)", (txn_id,))
    conn.execute("DELETE FROM txn_part WHERE txn_id = ?", (txn_id,))


def split_txn(conn: sqlite3.Connection, *, txn_id: int, submission: object,
              dry_run: bool = False) -> dict:
    """Set or replace every part of transaction ``txn_id``, all or nothing; the transaction
    row itself (amount, date, description, owner, category, tags, note) never changes.

    ``submission`` is ``{"parts": [part, ...]}`` with 1..:data:`MAX_TXN_PARTS` parts, each
    ``{"amount": "<decimal text>", "category": "<existing path>", "label"?: text or null,
    "tags"?: [existing tag names]}`` and no other key. Amounts parse in the transaction's
    currency, are non-zero, may have either sign and must sum exactly to its
    ``amount_minor``; a label follows the note rules. Refused: an unknown transaction, a
    confirmed transfer leg, an investment-statement row, and an identical replacement.

    Returns ``txn_id``, ``currency``, ``amount_minor``, ``parts_sum_minor``, ``replaced`` (the
    number of parts it had), ``parts`` (``position``, ``amount_minor``, ``category``,
    ``label``, ``tags``) and ``status`` (``dry_run`` | ``split``). A dry run writes nothing
    and works on a read-only connection; a real split checks and writes inside one
    ``BEGIN IMMEDIATE`` and rolls everything back on any failure.
    """
    db.require_migrated(conn)
    txn_id = _bounded_int(txn_id, "txn id", 1, MAX_SQLITE_INT)
    if dry_run:
        plan = _split_plan(conn, txn_id, submission)
        plan.pop("_parts")
        return {**plan, "status": "dry_run"}
    conn.execute("BEGIN IMMEDIATE")
    try:
        plan = _split_plan(conn, txn_id, submission)
        parts = plan.pop("_parts")
        if _stored_part_keys(conn, txn_id) == _part_keys(parts):
            raise ValueError(f"transaction #{txn_id} already has these parts")
        _delete_parts(conn, txn_id)
        _insert_parts(conn, txn_id, parts)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {**plan, "status": "split"}


def unsplit_txn(conn: sqlite3.Connection, *, txn_id: int) -> dict:
    """Remove every part (and part tag) of transaction ``txn_id``; its own category applies
    again. Refused when it has no parts. Returns ``{"txn_id", "removed", "status": "unsplit",
    "category"}`` (the transaction's own category path, or None)."""
    db.require_migrated(conn)
    txn_id = _bounded_int(txn_id, "txn id", 1, MAX_SQLITE_INT)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(_TXN_SELECT + " WHERE t.txn_id = ?", (txn_id,)).fetchone()
        if row is None:
            raise ValueError(f"no transaction #{txn_id} - see `pf txn list`")
        removed = conn.execute("SELECT COUNT(*) FROM txn_part WHERE txn_id = ?",
                               (txn_id,)).fetchone()[0]
        if not removed:
            raise ValueError(f"transaction #{txn_id} has no parts to remove")
        _delete_parts(conn, txn_id)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {"txn_id": txn_id, "removed": removed, "status": "unsplit",
            "category": row["category"]}


# --- transaction documents (017_txn_document) ----------------------------------------------

def _document_ref(conn: sqlite3.Connection, txn_id: int, sha: str) -> sqlite3.Row | None:
    """The transaction's reference to one document: ``external_ref_id`` and its ``note`` (None
    without one), or None when it holds no such reference."""
    return conn.execute(
        "SELECT r.external_ref_id, n.note FROM external_ref r "
        "LEFT JOIN txn_document_note n ON n.external_ref_id = r.external_ref_id "
        "WHERE r.entity_type = 'txn' AND r.entity_id = ? AND r.system = ? AND r.ref_kind = ? "
        "AND r.ref_value = ?",
        (txn_id, FILINGCABINET_SYSTEM, FILINGCABINET_REF_KIND, sha)).fetchone()


def _store_document(conn: sqlite3.Connection, txn_id: int, sha: str, note: str | None) -> str:
    """Record one checked document inside the caller's transaction. Returns ``recorded``,
    ``unchanged`` or ``note_added``; ``ValueError`` when a different note is stored."""
    ref = _document_ref(conn, txn_id, sha)
    if ref is None:
        ref_id = conn.execute(
            "INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, ref_value, "
            "created_at) VALUES ('txn', ?, ?, ?, ?, ?)",
            (txn_id, FILINGCABINET_SYSTEM, FILINGCABINET_REF_KIND, sha,
             db.utc_now())).lastrowid
        status = "recorded"
    elif note is None or ref["note"] == note:
        return "unchanged"
    elif ref["note"] is None:
        ref_id, status = ref["external_ref_id"], "note_added"
    else:
        raise ValueError(f"document {sha} is already recorded against transaction #{txn_id} "
                         "with a different note - not overwritten; detach it first with "
                         "`pf txn detach-filed`")
    if note is not None:
        conn.execute("INSERT INTO txn_document_note (external_ref_id, note, created_at) "
                     "VALUES (?, ?, ?)", (ref_id, note, db.utc_now()))
    return status


def _require_txn(conn: sqlite3.Connection, txn_id: int) -> None:
    if conn.execute("SELECT 1 FROM txn WHERE txn_id = ?", (txn_id,)).fetchone() is None:
        raise ValueError(f"no transaction #{txn_id} - see `pf txn list`")


def record_txn_document(conn: sqlite3.Connection, *, txn_id: int, sha256: str,
                        note: str | None = None) -> dict:
    """Record that the FilingCabinet document ``sha256`` (a receipt, for example) belongs to
    transaction ``txn_id``, with an optional ``note`` under the transaction-note rules. The
    transaction itself never changes, the hash is not checked against FilingCabinet or any
    file, and nothing here can tell whether the document belongs to the transaction.

    Idempotent: ``status`` is ``recorded``, ``unchanged`` (already recorded, with no note
    given or the same one) or ``note_added`` (already recorded without a note). A different
    note than the stored one is refused, never overwritten. A malformed hash, an unknown
    transaction and a bad note are refused with nothing recorded. Checks and writes inside one
    ``BEGIN IMMEDIATE``. Returns the :func:`list_transactions`-shaped row (with ``documents``)
    plus ``status`` and the lowercase ``sha256``.
    """
    db.require_migrated(conn)
    nothing = " - nothing recorded"
    try:
        txn_id = _bounded_int(txn_id, "txn id", 1, MAX_SQLITE_INT)
        if note is not None:
            note = _clean_owner_text(note, "document note")
    except ValueError as exc:
        raise ValueError(f"{exc}{nothing}") from None
    sha = _normalize_sha256(sha256, nothing)
    conn.execute("BEGIN IMMEDIATE")
    try:
        try:
            _require_txn(conn, txn_id)
            status = _store_document(conn, txn_id, sha, note)
        except ValueError as exc:
            raise ValueError(f"{exc}{nothing}") from None
        row = _row(conn, txn_id)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {**row, "status": status, "sha256": sha}


def detach_txn_document(conn: sqlite3.Connection, *, txn_id: int, sha256: str) -> dict:
    """Remove the FilingCabinet document ``sha256`` (and its note) from transaction
    ``txn_id``, inside one ``BEGIN IMMEDIATE``. CLI only (``pf txn detach-filed``). The
    transaction, its other documents and the same document on other transactions are
    untouched. An unknown transaction and a document it does not hold are refused with nothing
    detached. Returns the :func:`list_transactions`-shaped row (its remaining ``documents``)
    plus the removed ``sha256`` and ``document_note`` (``note`` is the transaction's own)."""
    db.require_migrated(conn)
    nothing = " - nothing detached"
    try:
        txn_id = _bounded_int(txn_id, "txn id", 1, MAX_SQLITE_INT)
    except ValueError as exc:
        raise ValueError(f"{exc}{nothing}") from None
    sha = _normalize_sha256(sha256, nothing)
    conn.execute("BEGIN IMMEDIATE")
    try:
        try:
            _require_txn(conn, txn_id)
        except ValueError as exc:
            raise ValueError(f"{exc}{nothing}") from None
        ref = _document_ref(conn, txn_id, sha)
        if ref is None:
            raise ValueError(f"document {sha} is not recorded against transaction "
                             f"#{txn_id}{nothing}")
        # The note first: it references the external_ref row (foreign_keys=ON).
        conn.execute("DELETE FROM txn_document_note WHERE external_ref_id = ?",
                     (ref["external_ref_id"],))
        conn.execute("DELETE FROM external_ref WHERE external_ref_id = ?",
                     (ref["external_ref_id"],))
        row = _row(conn, txn_id)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {**row, "sha256": sha, "document_note": ref["note"]}


def lookup_transactions(conn: sqlite3.Connection, *, sha256: str | None = None,
                        source: str | None = None, order: str | None = None) -> list[dict]:
    """Read-only: every transaction holding one reference, in the :func:`list_transactions` row
    shape and order, with no limit. Exactly one form: ``sha256`` (a FilingCabinet document), or
    ``source`` and ``order`` together (a retailer order); anything else raises ``ValueError``,
    as does a malformed value. ``[]`` when no transaction holds the reference."""
    db.require_migrated(conn)
    by_order = source is not None and order is not None
    if (sha256 is None) != by_order or (source is None) != (order is None):
        raise ValueError("look up by sha256, or by source and order together")
    if by_order:
        ref = (ORDER_SYSTEM, _clean_order_source(source), _clean_order_id(order))
    else:
        ref = (FILINGCABINET_SYSTEM, FILINGCABINET_REF_KIND, _normalize_sha256(sha256))
    rows = [_txn_row(row) for row in conn.execute(
        _TXN_SELECT + " WHERE t.txn_id IN (SELECT entity_id FROM external_ref "
        "WHERE entity_type = 'txn' AND system = ? AND ref_kind = ? AND ref_value = ?)"
        + _TXN_ORDER, ref)]
    return _attach_orders(conn, _attach_documents(
        conn, _attach_parts(conn, _attach_tags(conn, rows))))


# --- transaction orders (`external_ref` only, no table of their own) -------------------------

def _clean_order_source(value: object) -> str:
    """The owner's name for a retailer, trimmed and lower-cased; ``ValueError`` otherwise.
    Messages never echo it. ASCII is checked first, so no other letter lower-cases into one."""
    if not isinstance(value, str):
        raise ValueError("order source must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("order source must not be blank")
    if len(cleaned) > ORDER_SOURCE_MAX_CHARS:
        raise ValueError(f"order source is longer than {ORDER_SOURCE_MAX_CHARS} characters")
    if not cleaned.isascii() or not _ORDER_SOURCE.fullmatch(cleaned.lower()):
        raise ValueError("order source must be letters a-z, digits, '.', '_' or '-', starting "
                         "with a letter or digit")
    if _NOTE_DIGIT_RUN.search(cleaned):
        raise ValueError(f"order source holds a run of {ACCOUNT_DIGITS} or more digits, which "
                         "looks like an account or card number")
    return cleaned.lower()


def _clean_order_id(value: object) -> str:
    """A retailer's order id, trimmed, case kept; ``ValueError`` otherwise. Messages never echo
    it. Shorter digit runs than :data:`ORDER_ID_DIGITS` are normal in an order id."""
    if not isinstance(value, str):
        raise ValueError("order id must be a string")
    cleaned = accounts.clean_name(value, "order id")
    if len(cleaned) > ORDER_ID_MAX_CHARS:
        raise ValueError(f"order id is longer than {ORDER_ID_MAX_CHARS} characters")
    if _ORDER_ID_DIGIT_RUN.search(cleaned):
        raise ValueError(f"order id holds a run of {ORDER_ID_DIGITS} or more digits, which "
                         "looks like a card number")
    return cleaned


def _order_ref(conn: sqlite3.Connection, txn_id: int, source: str, order: str) -> int | None:
    """The ``external_ref_id`` of the transaction's reference to one order, or None."""
    row = conn.execute(
        "SELECT external_ref_id FROM external_ref WHERE entity_type = 'txn' AND entity_id = ? "
        "AND system = ? AND ref_kind = ? AND ref_value = ?",
        (txn_id, ORDER_SYSTEM, source, order)).fetchone()
    return None if row is None else row["external_ref_id"]


def record_txn_order(conn: sqlite3.Connection, *, txn_id: int, source: str,
                     order: str) -> dict:
    """Record that transaction ``txn_id`` paid for the retailer order ``order`` of ``source``
    (the owner's own short name for the retailer). A reference only: no order contents are
    stored, the transaction itself never changes, and nothing here can tell whether the order
    belongs to it.

    Idempotent: ``status`` is ``recorded`` or ``unchanged`` (already recorded). A bad source or
    order id and an unknown transaction are refused with nothing recorded, never echoing the
    source or the id. Checks and writes inside one ``BEGIN IMMEDIATE``: no trigger checks that
    the transaction exists. Returns the :func:`list_transactions`-shaped row (with ``orders``)
    plus ``status`` and the stored ``source`` and ``order``.
    """
    db.require_migrated(conn)
    nothing = " - nothing recorded"
    try:
        txn_id = _bounded_int(txn_id, "txn id", 1, MAX_SQLITE_INT)
        source, order = _clean_order_source(source), _clean_order_id(order)
    except ValueError as exc:
        raise ValueError(f"{exc}{nothing}") from None
    conn.execute("BEGIN IMMEDIATE")
    try:
        try:
            _require_txn(conn, txn_id)
        except ValueError as exc:
            raise ValueError(f"{exc}{nothing}") from None
        status = "unchanged"
        if _order_ref(conn, txn_id, source, order) is None:
            conn.execute(
                "INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, ref_value, "
                "created_at) VALUES ('txn', ?, ?, ?, ?, ?)",
                (txn_id, ORDER_SYSTEM, source, order, db.utc_now()))
            status = "recorded"
        row = _row(conn, txn_id)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {**row, "status": status, "source": source, "order": order}


def detach_txn_order(conn: sqlite3.Connection, *, txn_id: int, source: str,
                     order: str) -> dict:
    """Remove the retailer order ``order`` of ``source`` from transaction ``txn_id``, inside one
    ``BEGIN IMMEDIATE``. CLI only (``pf txn detach-order``). The transaction, its other orders
    and the same order on other transactions are untouched. An unknown transaction and an order
    it does not hold are refused with nothing detached. Returns the
    :func:`list_transactions`-shaped row (its remaining ``orders``) plus the removed ``source``
    and ``order``."""
    db.require_migrated(conn)
    nothing = " - nothing detached"
    try:
        txn_id = _bounded_int(txn_id, "txn id", 1, MAX_SQLITE_INT)
        source, order = _clean_order_source(source), _clean_order_id(order)
    except ValueError as exc:
        raise ValueError(f"{exc}{nothing}") from None
    conn.execute("BEGIN IMMEDIATE")
    try:
        try:
            _require_txn(conn, txn_id)
        except ValueError as exc:
            raise ValueError(f"{exc}{nothing}") from None
        ref_id = _order_ref(conn, txn_id, source, order)
        if ref_id is None:
            raise ValueError(f"that order is not recorded against transaction #{txn_id}{nothing}")
        conn.execute("DELETE FROM external_ref WHERE external_ref_id = ?", (ref_id,))
        row = _row(conn, txn_id)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {**row, "source": source, "order": order}


def list_import_batches(conn: sqlite3.Connection, *, unfiled: bool = False) -> list[dict]:
    """Import batches, newest first, with ``txn_count``, the ``accounts`` their rows are in,
    ``account``, the account the batch was imported into (None when unknown: a batch from
    before migration 012 with no rows), and ``filingcabinet_sha256``, its recorded FilingCabinet
    reference (None until recorded). ``unfiled`` keeps only the batches with no reference.

    A batch whose every row was a duplicate has ``txn_count`` 0 and no accounts: it records
    only that the file was seen.
    """
    db.require_migrated(conn)
    batches = [
        dict(row) for row in conn.execute(
            "SELECT b.import_batch_id, b.format, b.original_filename, b.imported_at, "
            "b.source_sha256, a.name AS account, COUNT(t.txn_id) AS txn_count, "
            # A subquery, not a join: a second reference row would inflate txn_count.
            "(SELECT r.ref_value FROM external_ref r WHERE r.entity_type = 'import_batch' "
            "AND r.entity_id = b.import_batch_id AND r.system = ? AND r.ref_kind = ? "
            "ORDER BY r.external_ref_id LIMIT 1) AS filingcabinet_sha256 "
            "FROM import_batch b LEFT JOIN account a ON a.account_id = b.account_id "
            "LEFT JOIN txn t ON t.import_batch_id = b.import_batch_id "
            "GROUP BY b.import_batch_id ORDER BY b.import_batch_id DESC",
            (FILINGCABINET_SYSTEM, FILINGCABINET_REF_KIND),
        ).fetchall()
    ]
    if unfiled:
        batches = [b for b in batches if b["filingcabinet_sha256"] is None]
    names: dict[int, list[str]] = {}
    for row in conn.execute(
        "SELECT DISTINCT t.import_batch_id, a.name FROM txn t "
        "JOIN account a ON a.account_id = t.account_id "
        "WHERE t.import_batch_id IS NOT NULL ORDER BY a.name"
    ):
        names.setdefault(row["import_batch_id"], []).append(row["name"])
    for batch in batches:
        batch["accounts"] = names.get(batch["import_batch_id"], [])
    return batches


# A filed statement file's reference (docs/Architecture_Integrations.md, FilingCabinet): an
# external_ref row on its import_batch whose value is the document's sha256 - the same bytes
# the batch was imported from. This app records the link only; it never stores, reads, moves
# or deletes the document itself.
FILINGCABINET_SYSTEM = "filingcabinet"
FILINGCABINET_REF_KIND = "sha256"
_HEX = frozenset("0123456789abcdef")


def _normalize_sha256(value: object, suffix: str = "") -> str:
    """``value`` as a lowercase sha256 hex digest; ValueError unless exactly 64 hex chars."""
    if isinstance(value, str) and len(value) == 64 and set(value.lower()) <= _HEX:
        return value.lower()
    shown = repr(value) if len(repr(value)) <= 80 else repr(value)[:77] + "..."
    raise ValueError(f"malformed sha256 {shown}: expected 64 hexadecimal characters{suffix}")


def _batch_id(value: object, suffix: str = "") -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"batch id must be an integer{suffix}")
    return value


def _batch_ref_row(conn: sqlite3.Connection, batch_id: int) -> dict | None:
    row = conn.execute(
        "SELECT b.import_batch_id, b.format, b.original_filename, b.imported_at, "
        "b.source_sha256, a.name AS account, r.ref_value AS filingcabinet_sha256 "
        "FROM import_batch b LEFT JOIN account a ON a.account_id = b.account_id "
        "LEFT JOIN external_ref r ON r.entity_type = 'import_batch' "
        "AND r.entity_id = b.import_batch_id AND r.system = ? AND r.ref_kind = ? "
        "WHERE b.import_batch_id = ? ORDER BY r.external_ref_id LIMIT 1",
        (FILINGCABINET_SYSTEM, FILINGCABINET_REF_KIND, batch_id),
    ).fetchone()
    return dict(row) if row is not None else None


def _insert_batch_ref(conn: sqlite3.Connection, batch_id: int, sha: str) -> bool:
    """Add batch ``batch_id``'s FilingCabinet reference ``sha`` (lowercase, already checked to be
    the batch's own ``source_sha256``); true when a row was added. Does not commit."""
    cur = conn.execute(
        "INSERT OR IGNORE INTO external_ref "
        "(entity_type, entity_id, system, ref_kind, ref_value, created_at) "
        "VALUES ('import_batch', ?, ?, ?, ?, ?)",
        (batch_id, FILINGCABINET_SYSTEM, FILINGCABINET_REF_KIND, sha, db.utc_now()),
    )
    return cur.rowcount == 1


def record_filed(conn: sqlite3.Connection, *, batch_id: int, sha256: str) -> dict:
    """Record that import batch ``batch_id``'s source file is filed in FilingCabinet.

    ``sha256`` is the document hash FilingCabinet reports; it must equal the batch's own
    ``source_sha256`` (same bytes). Idempotent: ``recorded`` is true only when this call
    added the reference. Call it only after FilingCabinet confirmed the document.
    """
    db.require_migrated(conn)
    nothing = " - nothing recorded"
    batch_id = _batch_id(batch_id, nothing)
    sha = _normalize_sha256(sha256, nothing)
    row = _batch_ref_row(conn, batch_id)
    if row is None:
        raise ValueError(f"no import batch #{batch_id}{nothing}")
    if row["source_sha256"] != sha:
        raise ValueError(f"sha256 {sha} is not batch #{batch_id}'s file (its source file "
                         f"hashes to {row['source_sha256']}){nothing}")
    with conn:
        recorded = _insert_batch_ref(conn, batch_id, sha)
    return {**_batch_ref_row(conn, batch_id), "recorded": recorded}


def detach_filed(conn: sqlite3.Connection, *, batch_id: int, sha256: str) -> dict:
    """Remove import batch ``batch_id``'s FilingCabinet reference ``sha256``, inside one
    ``BEGIN IMMEDIATE``. CLI only (``pf batch detach``). The batch, its rows and the same
    document on other batches, balances and transactions are untouched. An unknown batch and a
    document it does not hold are refused with nothing detached. Returns the
    :func:`lookup_import_batch` row (``filingcabinet_sha256`` now null) plus the removed
    ``sha256``."""
    db.require_migrated(conn)
    nothing = " - nothing detached"
    try:
        batch_id = _bounded_int(batch_id, "batch id", 1, MAX_SQLITE_INT)
    except ValueError as exc:
        raise ValueError(f"{exc}{nothing}") from None
    sha = _normalize_sha256(sha256, nothing)
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _batch_ref_row(conn, batch_id) is None:
            raise ValueError(f"no import batch #{batch_id}{nothing}")
        ref = conn.execute(
            "SELECT external_ref_id FROM external_ref WHERE entity_type = 'import_batch' "
            "AND entity_id = ? AND system = ? AND ref_kind = ? AND ref_value = ?",
            (batch_id, FILINGCABINET_SYSTEM, FILINGCABINET_REF_KIND, sha)).fetchone()
        if ref is None:
            raise ValueError(f"document {sha} is not recorded against batch #{batch_id}{nothing}")
        conn.execute("DELETE FROM external_ref WHERE external_ref_id = ?",
                     (ref["external_ref_id"],))
        row = _batch_ref_row(conn, batch_id)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {**row, "sha256": sha}


def lookup_import_batch(conn: sqlite3.Connection, *, batch_id: int | None = None,
                        sha256: str | None = None, account: str | None = None) -> dict:
    """An import batch and its FilingCabinet reference, by batch id or by document sha256
    (exactly one). By sha256 only a recorded reference matches, never the bare file hash.

    One document may hold statements for several accounts, each imported as its own batch
    (#58), so a sha256 can be linked to several batches. ``account`` (an existing account's
    name; sha256 lookups only) keeps the batch imported into that account. When more than one
    batch remains, the lookup is refused naming each batch and its account - it never picks
    one."""
    db.require_migrated(conn)
    if (batch_id is None) == (sha256 is None):
        raise ValueError("look up by exactly one of batch id or sha256")
    if batch_id is not None:
        if account is not None:
            raise ValueError("account applies only to a sha256 lookup")
        batch_id = _batch_id(batch_id)
        row = _batch_ref_row(conn, batch_id)
        if row is None:
            raise ValueError(f"no import batch #{batch_id} - see `pf batch list`")
        return row
    sha = _normalize_sha256(sha256)
    name = None
    if account is not None:
        name = accounts.clean_name(account, "account name")
        accounts._account_id(conn, name)  # an unknown account is refused
    linked = [row for row in (_batch_ref_row(conn, r["entity_id"]) for r in conn.execute(
        "SELECT DISTINCT entity_id FROM external_ref WHERE system = ? AND ref_kind = ? "
        "AND ref_value = ? AND entity_type = 'import_batch' ORDER BY entity_id",
        (FILINGCABINET_SYSTEM, FILINGCABINET_REF_KIND, sha))) if row is not None]
    matches = [row for row in linked if name is None or row["account"] == name]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise ValueError(f"FilingCabinet document {sha} is linked to batches "
                         f"{_batch_list(matches)} - pass account to choose one")
    whose = f" of account {name!r}" if name is not None else ""
    message = f"no import batch{whose} is linked to FilingCabinet document {sha}"
    linked_ids = {row["import_batch_id"] for row in linked}
    same = [r["import_batch_id"] for r in conn.execute(
        "SELECT b.import_batch_id FROM import_batch b LEFT JOIN account a "
        "ON a.account_id = b.account_id WHERE b.source_sha256 = ? AND (? IS NULL OR a.name = ?) "
        "ORDER BY b.import_batch_id", (sha, name, name))
        if r["import_batch_id"] not in linked_ids]
    if len(same) == 1:
        message += f"; batch #{same[0]} has this file's hash but no FilingCabinet reference yet"
    elif same:
        message += (f"; batches {', '.join(f'#{i}' for i in same)} have this file's hash but "
                    "no FilingCabinet reference yet")
    if linked:
        message += f"; linked: {_batch_list(linked)}"
    raise ValueError(message)


def _batch_list(rows: list[dict]) -> str:
    """``#a ('Name'), #b (account unknown)`` for a refusal message."""
    return ", ".join(
        f"#{r['import_batch_id']} "
        + (f"({r['account']!r})" if r["account"] is not None else "(account unknown)")
        for r in rows)



# Reverting one import batch (`pf batch revert`; docs/Architecture.md, "Reverting a batch").
# The blockers are owner edits and transfer pairing on the batch's transactions: a revert
# refuses them unless forced. Rule categories and rule tags are derived data and go silently.
REVERT_TABLES = ("txn", "txn_tag", "txn_part", "txn_part_tag", "txn_investment",
                 "transfer_link", "transfer_dismissal", "balance_snapshot",
                 "txn_document_note", "external_ref", "import_batch")
REVERT_BLOCKERS = {
    "manual_category": "manual category",
    "note": "note",
    "owner_override": "owner override",
    "manual_tag": "manual tag",
    "transfer_link": "transfer link",
    "transfer_dismissal": "transfer dismissal",
    "parts": "parts",
}
_BATCH_TXNS = "SELECT txn_id FROM txn WHERE import_batch_id = :b"


def _blocker_sql(scope: str) -> dict[str, str]:
    """One query per :data:`REVERT_BLOCKERS` key: the txn ids it applies to among the
    transactions the subselect ``scope`` yields (bound to ``:b``)."""
    txns = f"SELECT txn_id FROM txn WHERE txn_id IN ({scope}) AND "
    return {
        "manual_category": txns + "category_source = 'manual'",
        "note": txns + "note IS NOT NULL",
        "owner_override": txns + "owner_override_id IS NOT NULL",
        "manual_tag": f"SELECT DISTINCT txn_id FROM txn_tag WHERE source = 'manual' "
                      f"AND txn_id IN ({scope})",
        "transfer_link": txns + "txn_id IN (SELECT out_txn_id FROM transfer_link UNION "
                                "SELECT in_txn_id FROM transfer_link)",
        "transfer_dismissal": txns + "txn_id IN (SELECT low_txn_id FROM transfer_dismissal "
                                     "UNION SELECT high_txn_id FROM transfer_dismissal)",
        "parts": f"SELECT DISTINCT txn_id FROM txn_part WHERE txn_id IN ({scope})",
    }


_BLOCKER_SQL = _blocker_sql(_BATCH_TXNS)
_TXN_BLOCKER_SQL = _blocker_sql("SELECT :b")
_BATCH_PARTS = f"SELECT txn_part_id FROM txn_part WHERE txn_id IN ({_BATCH_TXNS})"
_SNAPSHOTS = "SELECT balance_snapshot_id FROM balance_snapshot WHERE import_batch_id = :b"
_EXTERNAL_REFS = (
    f"SELECT external_ref_id FROM external_ref WHERE "
    f"(entity_type = 'txn' AND entity_id IN ({_BATCH_TXNS})) "
    f"OR (entity_type = 'import_batch' AND entity_id = :b) "
    f"OR (entity_type = 'balance_snapshot' AND entity_id IN ({_SNAPSHOTS}))"
)


def _ids(conn: sqlite3.Connection, sql: str, scope_id: int) -> list[int]:
    return sorted(row[0] for row in conn.execute(sql, {"b": scope_id}))


def charge_matches(conn: sqlite3.Connection, txn_ids: list[int]) -> list[dict]:
    """The unsettled charges (018) matched to ``txn_ids``, by charge id: ``charge_id``,
    ``txn_id``, ``charged_on``, ``amount_minor``, ``currency`` and ``description``. Deleting such
    a transaction returns its charge to recorded. One query per 500 ids."""
    ids = list(dict.fromkeys(txn_ids))
    found: list[dict] = []
    for start in range(0, len(ids), 500):  # stay under SQLite's bound-parameter limit
        chunk = ids[start:start + 500]
        marks = ", ".join("?" * len(chunk))
        found += [dict(r) for r in conn.execute(
            "SELECT m.charge_id, m.txn_id, c.charged_on, c.amount_minor, c.currency, "
            "c.description FROM charge_match m JOIN charge c ON c.charge_id = m.charge_id "
            f"WHERE m.txn_id IN ({marks})", chunk)]
    return sorted(found, key=lambda c: c["charge_id"])


def charge_reasons(charges: list[dict]) -> list[str]:
    """The refusal reason of each :func:`charge_matches` entry."""
    return [f"matched charge #{c['charge_id']} on transaction #{c['txn_id']}" for c in charges]


def _revert_plan(conn: sqlite3.Connection, batch_id: int) -> dict:
    row = conn.execute(
        "SELECT b.import_batch_id, b.format, b.original_filename, b.imported_at, "
        "a.name AS account FROM import_batch b LEFT JOIN account a "
        "ON a.account_id = b.account_id WHERE b.import_batch_id = ?", (batch_id,)).fetchone()
    if row is None:
        raise ValueError(f"no import batch #{batch_id} - see `pf batch list` (unknown, or "
                         "already reverted); nothing changed")
    removed = {
        "txn": _ids(conn, _BATCH_TXNS, batch_id),
        "txn_tag": sorted([r[0], r[1]] for r in conn.execute(
            f"SELECT txn_id, tag_id FROM txn_tag WHERE txn_id IN ({_BATCH_TXNS})",
            {"b": batch_id})),
        "txn_part": _ids(conn, _BATCH_PARTS, batch_id),
        "txn_part_tag": sorted([r[0], r[1]] for r in conn.execute(
            f"SELECT txn_part_id, tag_id FROM txn_part_tag WHERE txn_part_id IN "
            f"({_BATCH_PARTS})", {"b": batch_id})),
        "txn_investment": _ids(
            conn, f"SELECT txn_id FROM txn_investment WHERE txn_id IN ({_BATCH_TXNS})",
            batch_id),
        "transfer_link": _ids(
            conn, f"SELECT transfer_link_id FROM transfer_link WHERE out_txn_id IN "
                  f"({_BATCH_TXNS}) OR in_txn_id IN ({_BATCH_TXNS})", batch_id),
        "transfer_dismissal": _ids(
            conn, f"SELECT transfer_dismissal_id FROM transfer_dismissal WHERE low_txn_id IN "
                  f"({_BATCH_TXNS}) OR high_txn_id IN ({_BATCH_TXNS})", batch_id),
        "balance_snapshot": _ids(conn, _SNAPSHOTS, batch_id),
        "txn_document_note": _ids(
            conn, f"SELECT txn_document_note_id FROM txn_document_note WHERE external_ref_id IN "
                  f"({_EXTERNAL_REFS})", batch_id),
        "external_ref": _ids(conn, _EXTERNAL_REFS, batch_id),
        "import_batch": [batch_id],
    }
    blockers = {key: _ids(conn, sql, batch_id) for key, sql in _BLOCKER_SQL.items()}
    plan = {**dict(row), "removed": removed, "blockers": blockers}
    charges = charge_matches(conn, removed["txn"])
    if charges:  # absent otherwise, so output without charges is unchanged
        plan["charges"] = charges
    return plan


def revert_refusal(plan: dict) -> str | None:
    """The refusal message for a plan with blockers (revert without ``force``), else None."""
    parts = [f"{REVERT_BLOCKERS[key]} {', '.join(f'#{i}' for i in ids)}"
             for key, ids in plan["blockers"].items() if ids]
    parts += charge_reasons(plan.get("charges", []))
    if not parts:
        return None
    return (f"batch #{plan['import_batch_id']} has transactions the owner edited or paired: "
            f"{'; '.join(parts)} - pass --force to remove them with the batch; "
            "nothing changed")


def plan_batch_revert(conn: sqlite3.Connection, *, batch_id: int) -> dict:
    """What reverting import batch ``batch_id`` would remove, without writing anything.

    Returns ``import_batch_id``, ``format``, ``original_filename``, ``imported_at``,
    ``account`` (name or None), ``removed`` (every table in :data:`REVERT_TABLES` mapped to the
    sorted ids it would lose; ``txn_tag`` as ``[txn_id, tag_id]`` pairs and ``txn_part_tag`` as
    ``[txn_part_id, tag_id]`` pairs) and ``blockers``
    (every key of :data:`REVERT_BLOCKERS` mapped to the sorted batch txn ids it applies to).
    ``charges`` (:func:`charge_matches`) is present only when a batch transaction is matched to
    an unsettled charge: the revert returns each to recorded.
    An unknown batch id, which includes one already reverted, raises ``ValueError``.
    """
    db.require_migrated(conn)
    return _revert_plan(conn, _batch_id(batch_id, " - nothing changed"))


def revert_import_batch(conn: sqlite3.Connection, *, batch_id: int,
                        force: bool = False) -> dict:
    """Remove import batch ``batch_id``, its transactions and every row hanging off them, in
    one transaction; returns :func:`plan_batch_revert`'s plan with ``status`` ``reverted``.

    Without ``force``, any blocker (an owner edit, parts included, or a transfer link or
    dismissal on one of the batch's transactions) or matched charge refuses with nothing
    written. A forced revert deletes only the match, so the charge is recorded again with its
    own copy of the details. The plan is
    recomputed inside ``BEGIN IMMEDIATE``, so a concurrent edit cannot slip past the refusal.
    The batch row is deleted, so its source file can be imported again and a second revert is
    unknown. A FilingCabinet document or a retailer order on a batch transaction is not a blocker:
    the reference (and a document's note) goes with the transaction. Foreign keys are deferred
    to the COMMIT (migration 015 lets a statement balance go once its batch row is gone); any
    failure, including a failed COMMIT, rolls everything back.
    """
    db.require_migrated(conn)
    batch_id = _batch_id(batch_id, " - nothing changed")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("PRAGMA defer_foreign_keys=ON")
        if conn.execute("PRAGMA defer_foreign_keys").fetchone()[0] != 1:
            raise db.DbError("could not defer foreign key checks; nothing changed")
        plan = _revert_plan(conn, batch_id)
        refusal = revert_refusal(plan)
        if refusal is not None and not force:
            raise ValueError(refusal)
        params = {"b": batch_id}
        conn.execute(f"DELETE FROM charge_match WHERE txn_id IN ({_BATCH_TXNS})", params)
        conn.execute(f"DELETE FROM transfer_link WHERE out_txn_id IN ({_BATCH_TXNS}) "
                     f"OR in_txn_id IN ({_BATCH_TXNS})", params)
        conn.execute(f"DELETE FROM transfer_dismissal WHERE low_txn_id IN ({_BATCH_TXNS}) "
                     f"OR high_txn_id IN ({_BATCH_TXNS})", params)
        conn.execute(f"DELETE FROM txn_tag WHERE txn_id IN ({_BATCH_TXNS})", params)
        conn.execute(f"DELETE FROM txn_part_tag WHERE txn_part_id IN ({_BATCH_PARTS})", params)
        conn.execute(f"DELETE FROM txn_part WHERE txn_id IN ({_BATCH_TXNS})", params)
        conn.execute(f"DELETE FROM txn_investment WHERE txn_id IN ({_BATCH_TXNS})", params)
        # A note hangs off a balance document reference (011); none should exist for a
        # statement balance, but a note never outlives its reference.
        conn.execute(f"DELETE FROM balance_document_note WHERE external_ref_id IN "
                     f"({_EXTERNAL_REFS})", params)
        # A transaction document's note (017) goes before its reference, explicitly: the
        # plan's counts must equal what is removed, so nothing is left to 017's delete trigger.
        conn.execute(f"DELETE FROM txn_document_note WHERE external_ref_id IN "
                     f"({_EXTERNAL_REFS})", params)
        conn.execute(f"DELETE FROM external_ref WHERE external_ref_id IN ({_EXTERNAL_REFS})",
                     params)
        conn.execute("DELETE FROM import_batch WHERE import_batch_id = :b", params)
        conn.execute("DELETE FROM balance_snapshot WHERE import_batch_id = :b", params)
        conn.execute("DELETE FROM txn WHERE import_batch_id = :b", params)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {**plan, "status": "reverted"}


# Removing one transaction (`pf txn drop-doubled-income`; see :mod:`personalfinance.reinvest`).
# Children first; the condition selects the rows of transaction ``:b``.
_TXN_PARTS = "SELECT txn_part_id FROM txn_part WHERE txn_id = :b"
_TXN_REFS = "SELECT external_ref_id FROM external_ref WHERE entity_type = 'txn' AND entity_id = :b"
_TXN_REMOVAL = (
    ("transfer_link", "transfer_link_id", "out_txn_id = :b OR in_txn_id = :b"),
    ("transfer_dismissal", "transfer_dismissal_id", "low_txn_id = :b OR high_txn_id = :b"),
    ("txn_tag", "txn_id, tag_id", "txn_id = :b"),
    ("txn_part_tag", "txn_part_id, tag_id", f"txn_part_id IN ({_TXN_PARTS})"),
    ("txn_part", "txn_part_id", "txn_id = :b"),
    ("txn_investment", "txn_id", "txn_id = :b"),
    ("txn_document_note", "txn_document_note_id", f"external_ref_id IN ({_TXN_REFS})"),
    ("external_ref", "external_ref_id", "entity_type = 'txn' AND entity_id = :b"),
    ("txn", "txn_id", "txn_id = :b"),
)
TXN_TABLES = tuple(t for t in REVERT_TABLES if t in {table for table, _, _ in _TXN_REMOVAL})


def txn_blockers(conn: sqlite3.Connection, txn_id: int) -> dict[str, list[int]]:
    """The owner edits and transfer pairing on one transaction, as in
    :func:`plan_batch_revert`'s ``blockers``: each key maps to ``[txn_id]`` or ``[]``."""
    return {key: _ids(conn, sql, txn_id) for key, sql in _TXN_BLOCKER_SQL.items()}


def txn_removal(conn: sqlite3.Connection, txn_id: int) -> dict[str, list]:
    """What :func:`delete_txn` would remove: table to sorted ids, in the shapes of
    :func:`plan_batch_revert`'s ``removed``."""
    removed = {}
    for table, columns, where in _TXN_REMOVAL:
        rows = sorted(list(r) for r in conn.execute(
            f"SELECT {columns} FROM {table} WHERE {where}", {"b": txn_id}))
        removed[table] = rows if "," in columns else [r[0] for r in rows]
    return {table: removed[table] for table in TXN_TABLES}


def delete_txn(conn: sqlite3.Connection, txn_id: int) -> None:
    """Delete one transaction and every row hanging off it, inside the caller's transaction.
    Its import batch and the account's balances stay, and a charge matched to it is recorded
    again. The caller checks :func:`txn_blockers` and :func:`charge_matches`."""
    conn.execute("DELETE FROM charge_match WHERE txn_id = ?", (txn_id,))
    for table, _, where in _TXN_REMOVAL:
        conn.execute(f"DELETE FROM {table} WHERE {where}", {"b": txn_id})

"""Ledger queries (transactions and import batches; shared by the CLI and MCP), the CLI-only
per-transaction owner override and manual transaction categories."""

from __future__ import annotations

import sqlite3

from . import accounts, categories, db

MAX_LIMIT = 1000
MAX_SET_CATEGORY = 500  # transaction ids per set-category call
MAX_SQLITE_INT = 2**63 - 1  # the largest value SQLite can bind as an INTEGER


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
    """
    db.require_migrated(conn)
    since = accounts.clean_date(since, "since")
    until = accounts.clean_date(until, "until")
    if since and until and until < since:
        raise ValueError(f"until ({until}) is before since ({since})")
    limit = _bounded_int(limit, "limit", 1, MAX_LIMIT)
    offset = _bounded_int(offset, "offset", 0, MAX_SQLITE_INT)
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
    if uncategorized:
        where.append("t.category_id IS NULL")
    if category is not None:
        where.append(_IN_SUBTREE if include_children else "t.category_id = ?")
        params.append(categories.category_id(conn, category))
    sql = (
        _TXN_SELECT
        + (" WHERE " + " AND ".join(where) if where else "")
        + " ORDER BY t.posted_on DESC, t.txn_id DESC LIMIT ? OFFSET ?"
    )
    return [_txn_row(row) for row in conn.execute(sql, (*params, limit, offset)).fetchall()]


# The category and its descendants.
_IN_SUBTREE = (
    "t.category_id IN (WITH RECURSIVE sub(id) AS (SELECT ? UNION "
    "SELECT c.category_id FROM category c JOIN sub ON c.parent_id = sub.id) SELECT id FROM sub)"
)

_TXN_SELECT = (
    "SELECT t.txn_id, a.name AS account, o.name AS owner, tw.owner_overridden, t.posted_on, "
    "t.amount_minor, t.currency, t.payee, t.description, c.path AS category, "
    "t.category_source, t.category_rule, t.import_batch_id FROM txn t "
    "JOIN account a ON a.account_id = t.account_id "
    "JOIN txn_owner tw ON tw.txn_id = t.txn_id "
    "LEFT JOIN owner o ON o.owner_id = tw.owner_id "
    "LEFT JOIN category_path c ON c.category_id = t.category_id"
)


def _txn_row(row: sqlite3.Row) -> dict:
    txn = dict(row)
    txn["owner_overridden"] = bool(txn["owner_overridden"])
    return txn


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
    return _txn_row(conn.execute(_TXN_SELECT + " WHERE t.txn_id = ?", (txn_id,)).fetchone())


def set_txn_category(conn: sqlite3.Connection, *, txn_ids: list[int],
                     category: str | None) -> list[dict]:
    """Set (``category`` an existing path) or clear (None) the category of every transaction
    in ``txn_ids`` (1..500 distinct ids), all or nothing; returns their rows in that order.

    Setting is manual (``category_source = 'manual'``), which rules never overwrite. Clearing
    makes a transaction uncategorized again, so rules may assign it later. Refused as no-ops:
    clearing an uncategorized transaction, and setting the manual category it already has.
    """
    db.require_migrated(conn)
    if isinstance(txn_ids, (str, bytes)) or not isinstance(txn_ids, (list, tuple)):
        raise ValueError("txn ids must be a list of integers")
    if not txn_ids:
        raise ValueError("pass at least one txn id")
    if len(txn_ids) > MAX_SET_CATEGORY:
        raise ValueError(f"at most {MAX_SET_CATEGORY} txn ids at once, got {len(txn_ids)}")
    ids = [_bounded_int(i, "txn id", 1, MAX_SQLITE_INT) for i in txn_ids]
    if len(set(ids)) != len(ids):
        raise ValueError("each txn id may be given only once")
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
    return [_txn_row(conn.execute(_TXN_SELECT + " WHERE t.txn_id = ?", (txn_id,)).fetchone())
            for txn_id in ids]


def list_import_batches(conn: sqlite3.Connection) -> list[dict]:
    """Import batches, newest first, with ``txn_count`` and the ``accounts`` their rows are in.

    A batch whose every row was a duplicate has ``txn_count`` 0 and no accounts: it records
    only that the file was seen.
    """
    db.require_migrated(conn)
    batches = [
        dict(row) for row in conn.execute(
            "SELECT b.import_batch_id, b.format, b.original_filename, b.imported_at, "
            "b.source_sha256, COUNT(t.txn_id) AS txn_count FROM import_batch b "
            "LEFT JOIN txn t ON t.import_batch_id = b.import_batch_id "
            "GROUP BY b.import_batch_id ORDER BY b.import_batch_id DESC"
        ).fetchall()
    ]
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
        "b.source_sha256, r.ref_value AS filingcabinet_sha256 FROM import_batch b "
        "LEFT JOIN external_ref r ON r.entity_type = 'import_batch' "
        "AND r.entity_id = b.import_batch_id AND r.system = ? AND r.ref_kind = ? "
        "WHERE b.import_batch_id = ? ORDER BY r.external_ref_id LIMIT 1",
        (FILINGCABINET_SYSTEM, FILINGCABINET_REF_KIND, batch_id),
    ).fetchone()
    return dict(row) if row is not None else None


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
        cur = conn.execute(
            "INSERT OR IGNORE INTO external_ref "
            "(entity_type, entity_id, system, ref_kind, ref_value, created_at) "
            "VALUES ('import_batch', ?, ?, ?, ?, ?)",
            (batch_id, FILINGCABINET_SYSTEM, FILINGCABINET_REF_KIND, sha, db.utc_now()),
        )
    return {**_batch_ref_row(conn, batch_id), "recorded": cur.rowcount == 1}


def lookup_import_batch(conn: sqlite3.Connection, *, batch_id: int | None = None,
                        sha256: str | None = None) -> dict:
    """An import batch and its FilingCabinet reference, by batch id or by document sha256
    (exactly one). By sha256 only a recorded reference matches, never the bare file hash."""
    db.require_migrated(conn)
    if (batch_id is None) == (sha256 is None):
        raise ValueError("look up by exactly one of batch id or sha256")
    if batch_id is not None:
        batch_id = _batch_id(batch_id)
        row = _batch_ref_row(conn, batch_id)
        if row is None:
            raise ValueError(f"no import batch #{batch_id} - see `pf batch list`")
        return row
    sha = _normalize_sha256(sha256)
    ref = conn.execute(
        "SELECT entity_id FROM external_ref WHERE system = ? AND ref_kind = ? "
        "AND ref_value = ? AND entity_type = 'import_batch' ORDER BY external_ref_id LIMIT 1",
        (FILINGCABINET_SYSTEM, FILINGCABINET_REF_KIND, sha),
    ).fetchone()
    row = _batch_ref_row(conn, ref["entity_id"]) if ref is not None else None
    if row is None:
        message = f"no import batch is linked to FilingCabinet document {sha}"
        same = conn.execute("SELECT import_batch_id FROM import_batch WHERE source_sha256 = ?",
                            (sha,)).fetchone()
        if same is not None:
            message += (f"; batch #{same['import_batch_id']} has this file's hash but no "
                        "FilingCabinet reference yet")
        raise ValueError(message)
    return row

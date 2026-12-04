"""Read-only ledger queries: transactions and import batches. Shared by the CLI and MCP."""

from __future__ import annotations

import sqlite3

from . import accounts, db

MAX_LIMIT = 1000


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
) -> list[dict]:
    """Transactions, newest first (``posted_on`` then ``txn_id``, both descending).

    ``account`` is an account name and ``owner`` an owner name (each must exist; both may be
    given); ``since`` / ``until`` are inclusive ISO dates; ``limit`` is 1..1000 and ``offset``
    at least 0. Each row has ``txn_id``, ``account``, ``owner`` (the account's owner),
    ``posted_on``, ``amount_minor``, ``currency``, ``payee``, ``description``, ``category``
    (name or None) and ``import_batch_id``.
    """
    db.require_migrated(conn)
    since = accounts.clean_date(since, "since")
    until = accounts.clean_date(until, "until")
    if since and until and until < since:
        raise ValueError(f"until ({until}) is before since ({since})")
    limit = _bounded_int(limit, "limit", 1, MAX_LIMIT)
    offset = _bounded_int(offset, "offset", 0)
    where, params = [], []
    if account is not None:
        name = accounts.clean_name(account, "account name")
        row = conn.execute("SELECT account_id FROM account WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise ValueError(f"no account named {name!r} - see `pf account list`")
        where.append("t.account_id = ?")
        params.append(row["account_id"])
    if owner is not None:
        where.append("a.owner_id = ?")
        params.append(accounts.owner_id(conn, owner))
    if since:
        where.append("t.posted_on >= ?")
        params.append(since)
    if until:
        where.append("t.posted_on <= ?")
        params.append(until)
    sql = (
        "SELECT t.txn_id, a.name AS account, o.name AS owner, t.posted_on, t.amount_minor, "
        "t.currency, t.payee, t.description, c.name AS category, t.import_batch_id FROM txn t "
        "JOIN account a ON a.account_id = t.account_id "
        "JOIN owner o ON o.owner_id = a.owner_id "
        "LEFT JOIN category c ON c.category_id = t.category_id"
        + (" WHERE " + " AND ".join(where) if where else "")
        + " ORDER BY t.posted_on DESC, t.txn_id DESC LIMIT ? OFFSET ?"
    )
    return [dict(row) for row in conn.execute(sql, (*params, limit, offset)).fetchall()]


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

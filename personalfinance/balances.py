"""Balance snapshots: what an account was worth on a date (``balance_snapshot``, 008).

Shared by the importer and the CLI. A snapshot is a stored record, never derived from
transactions, and it never creates or changes a transaction. Each row is one (account, date,
source) - at most one per key - holding ``balance_minor`` (INTEGER minor units, ledger sign: a
card balance owed is negative):

* ``statement`` - the ledger balance an imported statement stated, recorded by the import
  inside its own transaction (:func:`record_snapshot`). Never removed or changed.
* ``manual`` - entered by the owner (:func:`add_snapshot`, ``pf balance add``).
* ``backfill`` - from a historical balance file (written by a later feature; accepted here).

Rows are never updated in place: a different value for a stored key is a conflict and the
stored value is kept. A mistyped ``manual`` or ``backfill`` value is corrected by removing it
(:func:`remove_snapshot`, ``pf balance remove``, CLI only) and adding it again.
"""

from __future__ import annotations

import sqlite3
from datetime import date

from . import db, money
from .accounts import _account_id, clean_date

SOURCES = ("statement", "manual", "backfill")
# Which source wins when one account has several on the same date (first wins).
PRECEDENCE = SOURCES
REMOVABLE = ("manual", "backfill")


def _check_source(source: str, allowed: tuple[str, ...] = SOURCES) -> str:
    if source not in allowed:
        raise ValueError(f"unknown balance source {source!r} - one of: {', '.join(allowed)}")
    return source


def record_snapshot(
    conn: sqlite3.Connection,
    *,
    account_id: int,
    as_of: str,
    balance_minor: int,
    source: str,
    import_batch_id: int | None = None,
) -> dict:
    """Record one snapshot unless its (account, date, source) key is already stored.

    Never opens, commits or rolls back a transaction: the caller owns it (the importer's
    batch transaction, or :func:`add_snapshot`'s). Returns ``status`` - ``recorded``,
    ``unchanged`` (same value already stored) or ``conflict`` (a different value is stored and
    kept) - with ``account_id``, ``as_of``, ``balance_minor`` (the value offered),
    ``source``, ``balance_snapshot_id`` (the new or stored row) and ``existing_minor`` (the
    stored value, on a conflict only). ``ValueError`` on an unknown source, a non-integer
    balance, a malformed date, or an import batch given for anything but a ``statement`` row
    (where it is required).
    """
    db.require_migrated(conn)
    _check_source(source)
    if isinstance(balance_minor, bool) or not isinstance(balance_minor, int):
        raise ValueError(f"balance_minor must be an integer number of minor units, got "
                         f"{type(balance_minor).__name__}")
    clean_date(as_of, "balance date")
    if (import_batch_id is not None) != (source == "statement"):
        raise ValueError("an import batch is required for a statement balance and refused "
                         "for any other source")
    result = {"status": None, "account_id": account_id, "as_of": as_of,
              "balance_minor": balance_minor, "source": source, "balance_snapshot_id": None,
              "existing_minor": None}
    stored = conn.execute(
        "SELECT balance_snapshot_id, balance_minor FROM balance_snapshot "
        "WHERE account_id = ? AND as_of = ? AND source = ?",
        (account_id, as_of, source)).fetchone()
    if stored is not None:
        same = stored["balance_minor"] == balance_minor
        result.update(status="unchanged" if same else "conflict",
                      balance_snapshot_id=stored["balance_snapshot_id"])
        if not same:
            result["existing_minor"] = stored["balance_minor"]
        return result
    cur = conn.execute(
        "INSERT INTO balance_snapshot (account_id, as_of, balance_minor, source, "
        "import_batch_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (account_id, as_of, balance_minor, source, import_batch_id, db.utc_now()))
    result.update(status="recorded", balance_snapshot_id=cur.lastrowid)
    return result


def add_snapshot(conn: sqlite3.Connection, *, account: str, as_of: str, amount: str) -> dict:
    """Hand entry: a ``manual`` snapshot of the existing ``account`` on ``as_of``.

    ``as_of`` must be a real date, not in the future; ``amount`` is decimal text in the
    account's currency (:func:`money.parse_amount`, never rounded). A different value for an
    existing manual snapshot on that date is refused and not overwritten (remove it first);
    the same value returns ``unchanged``. Returns :func:`record_snapshot`'s dict plus
    ``account`` (name) and ``currency``.
    """
    db.require_migrated(conn)
    aid = _account_id(conn, account)
    as_of = clean_date(as_of, "balance date")
    if as_of > date.today().isoformat():
        raise ValueError(f"balance date {as_of} is in the future")
    acct = conn.execute("SELECT name, currency FROM account WHERE account_id = ?",
                        (aid,)).fetchone()
    balance_minor = money.parse_amount(amount, acct["currency"])
    with conn:
        result = record_snapshot(conn, account_id=aid, as_of=as_of,
                                 balance_minor=balance_minor, source="manual")
    if result["status"] == "conflict":
        stored = money.format_minor(result["existing_minor"], acct["currency"])
        raise ValueError(
            f"{acct['name']!r} already has a manual balance of {stored} {acct['currency']} on "
            f"{as_of} - not overwritten; remove it first with `pf balance remove`")
    result.update(account=acct["name"], currency=acct["currency"])
    return result


_SELECT = (
    "SELECT s.balance_snapshot_id, s.account_id, a.name AS account, s.as_of, s.balance_minor, "
    "a.currency, s.source, s.import_batch_id, s.created_at FROM balance_snapshot s "
    "JOIN account a ON a.account_id = s.account_id"
)
_ORDER = (" ORDER BY a.name, s.as_of, CASE s.source "
          + " ".join(f"WHEN '{s}' THEN {i}" for i, s in enumerate(PRECEDENCE))
          + f" ELSE {len(PRECEDENCE)} END, s.source, s.balance_snapshot_id")


def remove_snapshot(conn: sqlite3.Connection, *, account: str, as_of: str,
                    source: str = "manual") -> dict:
    """Delete the ``manual`` (default) or ``backfill`` snapshot of ``account`` on ``as_of``;
    returns the removed row as :func:`list_snapshots` shapes it. Statement balances are never
    removed."""
    db.require_migrated(conn)
    _check_source(source)
    if source not in REMOVABLE:
        raise ValueError("statement balances cannot be removed - only manual or backfill ones")
    aid = _account_id(conn, account)
    as_of = clean_date(as_of, "balance date")
    with conn:
        row = conn.execute(_SELECT + " WHERE s.account_id = ? AND s.as_of = ? AND s.source = ?",
                           (aid, as_of, source)).fetchone()
        if row is None:
            name = conn.execute("SELECT name FROM account WHERE account_id = ?",
                                (aid,)).fetchone()["name"]
            raise ValueError(f"no {source} balance for {name!r} on {as_of} - see "
                             "`pf balance list`")
        conn.execute("DELETE FROM balance_snapshot WHERE balance_snapshot_id = ?",
                     (row["balance_snapshot_id"],))
    return dict(row)


def list_snapshots(conn: sqlite3.Connection, *, account: str | None = None) -> list[dict]:
    """Stored snapshots, read-only, by account name, then date, then source precedence:
    ``balance_snapshot_id``, ``account_id``, ``account``, ``as_of``, ``balance_minor``,
    ``currency`` (the account's), ``source``, ``import_batch_id`` and ``created_at``.
    ``account`` (an existing account's name) keeps only that account's."""
    db.require_migrated(conn)
    if account is None:
        rows = conn.execute(_SELECT + _ORDER)
    else:
        rows = conn.execute(_SELECT + " WHERE s.account_id = ?" + _ORDER,
                            (_account_id(conn, account),))
    return [dict(row) for row in rows.fetchall()]

"""Balance snapshots: what an account was worth on a date (``balance_snapshot``, 008).

Shared by the importer and the CLI. A snapshot is a stored record, never derived from
transactions, and it never creates or changes a transaction. Each row is one (account, date,
source) - at most one per key - holding ``balance_minor`` (INTEGER minor units, ledger sign: a
card balance owed is negative):

* ``statement`` - the ledger balance an imported statement stated, recorded by the import
  inside its own transaction (:func:`record_snapshot`). Never removed or changed.
* ``manual`` - entered by the owner (:func:`add_snapshot`, ``pf balance add``).
* ``backfill`` - from a historical balance file (:func:`backfill`, ``pf balance backfill``,
  CLI only).

Rows are never updated in place: a different value for a stored key is a conflict and the
stored value is kept. A mistyped ``manual`` or ``backfill`` value is corrected by removing it
(:func:`remove_snapshot`, ``pf balance remove``, CLI only) and adding it again.
"""

from __future__ import annotations

import csv
import io
import sqlite3
import stat
from datetime import date
from pathlib import Path

from . import csvfile, db, money
from .accounts import _account_id, clean_date
from .text import sanitize_text

SOURCES = ("statement", "manual", "backfill")
# Which source wins when one account has several on the same date (first wins).
PRECEDENCE = SOURCES
REMOVABLE = ("manual", "backfill")

# The historical balance file (:func:`backfill`): untrusted input, so it is capped.
BACKFILL_MAX_BYTES = 5 * 1024 * 1024
BACKFILL_MAX_ROWS = 10_000
BACKFILL_HEADER = ("account", "date", "balance")
BACKFILL_MAX_FIELD_CHARS = csvfile.MAX_FIELD_CHARS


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



def _read_backfill_file(path: str | Path) -> list[tuple[int, str, str, str]]:
    """The data rows of the balance file at ``path`` as ``(line, account, date, balance)``
    text, with no database access. UTF-8 (a BOM allowed), at most :data:`BACKFILL_MAX_BYTES`
    and :data:`BACKFILL_MAX_ROWS` data rows; the header is exactly ``account,date,balance``
    (any case, trimmed); a blank line is skipped; every other row has exactly three fields of
    at most :data:`BACKFILL_MAX_FIELD_CHARS` characters. Errors never echo the file's content.
    """
    path = Path(path)
    where = f"backfill file {sanitize_text(str(path))}"
    try:
        info = path.stat()
    except FileNotFoundError:
        raise ValueError(f"{where} not found") from None
    except (OSError, ValueError) as exc:
        reason = getattr(exc, "strerror", None) or type(exc).__name__
        raise ValueError(f"cannot read {where}: {reason}") from None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{where} is not a regular file")
    too_big = ValueError(f"{where} is larger than {BACKFILL_MAX_BYTES} bytes")
    if info.st_size > BACKFILL_MAX_BYTES:
        raise too_big
    try:
        with path.open("rb") as fh:
            raw = fh.read(BACKFILL_MAX_BYTES + 1)
    except OSError as exc:
        raise ValueError(f"cannot read {where}: {exc.strerror or type(exc).__name__}") \
            from None
    if len(raw) > BACKFILL_MAX_BYTES:
        raise too_big
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError(f"{where} is not UTF-8 text") from None
    reader = csv.reader(io.StringIO(text, newline=""))
    header_seen = False
    rows: list[tuple[int, str, str, str]] = []
    try:
        for record in reader:
            line = reader.line_num
            if not record:  # a blank line
                continue
            if not header_seen:
                if [field.strip().lower() for field in record] != list(BACKFILL_HEADER):
                    raise ValueError(f"{where} line {line}: the header must be "
                                     f"{','.join(BACKFILL_HEADER)}")
                header_seen = True
                continue
            if len(record) != len(BACKFILL_HEADER):
                raise ValueError(f"{where} line {line}: expected {len(BACKFILL_HEADER)} "
                                 f"fields, got {len(record)}")
            if any(len(field) > BACKFILL_MAX_FIELD_CHARS for field in record):
                raise ValueError(f"{where} line {line}: a field is longer than "
                                 f"{BACKFILL_MAX_FIELD_CHARS} characters")
            if len(rows) >= BACKFILL_MAX_ROWS:
                raise ValueError(f"{where} has more than {BACKFILL_MAX_ROWS} balance rows")
            rows.append((line, record[0], record[1], record[2]))
    except csv.Error as exc:
        raise ValueError(f"{where} line {reader.line_num}: not valid CSV "
                         f"({sanitize_text(str(exc))})") from None
    if not header_seen:
        raise ValueError(f"{where} has no header (expected {','.join(BACKFILL_HEADER)})")
    if not rows:
        raise ValueError(f"{where} has no balance rows")
    return rows


def backfill(conn: sqlite3.Connection, path: str | Path, *, apply: bool = False) -> dict:
    """Load historical balances from the CSV file at ``path`` as ``backfill`` snapshots.

    CLI only (``pf balance backfill``), owner-run, a dry run unless ``apply``. The file is
    read and checked (:func:`_read_backfill_file`) before any database work; then, in one
    ``BEGIN IMMEDIATE``, every row is validated before the first write: an existing account,
    a real date not in the future, a balance :func:`money.parse_amount` accepts in the
    account's currency, and no (account, date) repeated with a different balance (an
    identical repeat is collapsed into the first and counted in ``duplicate_rows``). Any bad
    row is a ``ValueError`` naming its line, and nothing is written. The rows are then
    recorded in file order (:func:`record_snapshot`); a different value for a stored
    (account, date, ``backfill``) key is a conflict, reported and skipped (the stored value
    is kept). A dry run rolls back.

    Returns ``{"file", "applied", "rows" (data rows read), "duplicate_rows", "recorded"
    (would be recorded, on a dry run), "unchanged", "conflicts"}``; each item is ``{"line",
    "account_id", "account", "currency", "as_of", "balance_minor"}``, and a conflict adds
    ``"existing_minor"``.
    """
    db.require_migrated(conn)
    data = _read_backfill_file(path)
    result = {"file": sanitize_text(str(path)), "applied": bool(apply), "rows": len(data),
              "duplicate_rows": 0, "recorded": [], "unchanged": [], "conflicts": []}
    conn.execute("BEGIN IMMEDIATE")
    try:
        today = date.today().isoformat()
        known: dict[str, tuple[int, str, str]] = {}
        unique: dict[tuple[int, str], dict] = {}
        for line, account_text, date_text, amount_text in data:
            try:
                if account_text not in known:
                    aid = _account_id(conn, account_text)
                    acct = conn.execute("SELECT name, currency FROM account "
                                        "WHERE account_id = ?", (aid,)).fetchone()
                    known[account_text] = (aid, acct["name"], acct["currency"])
                aid, name, currency = known[account_text]
                as_of = clean_date(date_text.strip(), "balance date")
                if as_of > today:
                    raise ValueError(f"balance date {as_of} is in the future")
                balance_minor = money.parse_amount(amount_text, currency)
            except ValueError as exc:
                raise ValueError(f"backfill file line {line}: "
                                 f"{sanitize_text(str(exc))}") from None
            item = {"line": line, "account_id": aid, "account": name, "currency": currency,
                    "as_of": as_of, "balance_minor": balance_minor}
            first = unique.get((aid, as_of))
            if first is None:
                unique[(aid, as_of)] = item
            elif first["balance_minor"] == balance_minor:
                result["duplicate_rows"] += 1
            else:
                raise ValueError(f"backfill file line {line}: {sanitize_text(name)!r} on "
                                 f"{as_of} has a different balance than line {first['line']}")
        for item in unique.values():
            status = record_snapshot(conn, account_id=item["account_id"], as_of=item["as_of"],
                                     balance_minor=item["balance_minor"], source="backfill")
            if status["status"] == "conflict":
                result["conflicts"].append({**item, "existing_minor": status["existing_minor"]})
            else:
                result[status["status"]].append(item)
        if apply:
            conn.commit()
        else:
            conn.rollback()
    except BaseException:
        conn.rollback()
        raise
    return result

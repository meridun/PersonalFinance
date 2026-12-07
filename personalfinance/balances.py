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

A ``manual`` or ``backfill`` snapshot can name the FilingCabinet documents it was read from
(011): one ``external_ref`` row per document (``entity_type`` ``balance_snapshot``, system
``filingcabinet``, kind ``sha256``) with an optional note (``balance_document_note``). Only
the sha256 is stored - never a file or a path - and it is not verified against FilingCabinet
here. :func:`attach_document` adds one, :func:`detach_document` (CLI only) removes one,
:func:`lookup_documents` finds the snapshots holding one; removing a snapshot removes its
documents (a trigger). A ``statement`` snapshot's document is its import batch's.
"""

from __future__ import annotations

import csv
import io
import sqlite3
import stat
from datetime import date
from pathlib import Path

from . import csvfile, db, ledger, money
from .accounts import _account_id, clean_date, clean_name
from .text import sanitize_text

SOURCES = ("statement", "manual", "backfill")
# Which source wins when one account has several on the same date (first wins).
PRECEDENCE = SOURCES
REMOVABLE = ("manual", "backfill")
# Sources whose snapshots can carry FilingCabinet document references (011).
DOCUMENTED = REMOVABLE
NOTE_MAX_CHARS = 200

# The historical balance file (:func:`backfill`): untrusted input, so it is capped.
BACKFILL_MAX_BYTES = 5 * 1024 * 1024
BACKFILL_MAX_ROWS = 10_000
BACKFILL_HEADER = ("account", "date", "balance")
# Optional trailing columns, in this order: a FilingCabinet sha256, then its note.
BACKFILL_OPTIONAL = ("sha256", "note")
BACKFILL_MAX_FIELD_CHARS = csvfile.MAX_FIELD_CHARS


def _check_source(source: str, allowed: tuple[str, ...] = SOURCES) -> str:
    if source not in allowed:
        raise ValueError(f"unknown balance source {source!r} - one of: {', '.join(allowed)}")
    return source


def _clean_document(sha256: str | None, note: str | None,
                    suffix: str = "") -> tuple[str | None, str | None]:
    """``(sha256, note)`` checked: the sha256 lowercase-normalized, the note trimmed, safe and
    at most :data:`NOTE_MAX_CHARS` characters. ``ValueError`` on a note without a sha256."""
    if note is not None:
        if not isinstance(note, str):
            raise ValueError(f"a document note must be text{suffix}")
        note = clean_name(note, "document note")
        if len(note) > NOTE_MAX_CHARS:
            raise ValueError(f"document note is longer than {NOTE_MAX_CHARS} "
                             f"characters{suffix}")
    if sha256 is None:
        if note is not None:
            raise ValueError(f"a document note needs a sha256{suffix}")
        return None, None
    return ledger._normalize_sha256(sha256, suffix), note


def _attach(conn: sqlite3.Connection, snapshot_id: int, sha256: str, note: str | None) -> str:
    """Attach one checked document to snapshot ``snapshot_id`` inside the caller's
    transaction. Returns ``recorded``, ``unchanged`` or ``note_added``; ``ValueError`` when
    the reference already holds a different note (never overwritten)."""
    ref = conn.execute(
        "SELECT external_ref_id FROM external_ref WHERE entity_type = 'balance_snapshot' "
        "AND entity_id = ? AND system = ? AND ref_kind = ? AND ref_value = ?",
        (snapshot_id, ledger.FILINGCABINET_SYSTEM, ledger.FILINGCABINET_REF_KIND, sha256),
    ).fetchone()
    if ref is None:
        ref_id = conn.execute(
            "INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, ref_value, "
            "created_at) VALUES ('balance_snapshot', ?, ?, ?, ?, ?)",
            (snapshot_id, ledger.FILINGCABINET_SYSTEM, ledger.FILINGCABINET_REF_KIND, sha256,
             db.utc_now())).lastrowid
        if note is not None:
            _insert_note(conn, ref_id, note)
        return "recorded"
    ref_id = ref["external_ref_id"]
    stored = conn.execute("SELECT note FROM balance_document_note WHERE external_ref_id = ?",
                          (ref_id,)).fetchone()
    if note is None or (stored is not None and stored["note"] == note):
        return "unchanged"
    if stored is None:
        _insert_note(conn, ref_id, note)
        return "note_added"
    raise ValueError(f"document {sha256} is already attached to this balance with a different "
                     "note - not overwritten; detach it first with `pf balance detach`")


def _insert_note(conn: sqlite3.Connection, ref_id: int, note: str) -> None:
    conn.execute("INSERT INTO balance_document_note (external_ref_id, note, created_at) "
                 "VALUES (?, ?, ?)", (ref_id, note, db.utc_now()))


def _documents(conn: sqlite3.Connection,
               snapshot_ids: list[int] | None = None) -> dict[int, list[dict]]:
    """``{balance_snapshot_id: [{"sha256", "note"}]}`` for the snapshots holding FilingCabinet
    references (all, or those in ``snapshot_ids``), each list in attach order."""
    sql = ("SELECT r.entity_id, r.ref_value, n.note FROM external_ref r "
           "LEFT JOIN balance_document_note n ON n.external_ref_id = r.external_ref_id "
           "WHERE r.entity_type = 'balance_snapshot' AND r.system = ? AND r.ref_kind = ?")
    params: list = [ledger.FILINGCABINET_SYSTEM, ledger.FILINGCABINET_REF_KIND]
    wanted = None
    if snapshot_ids is not None:
        if not snapshot_ids:
            return {}
        if len(snapshot_ids) <= 500:  # well under SQLite's bound-parameter limit
            sql += f" AND r.entity_id IN ({', '.join('?' * len(snapshot_ids))})"
            params += list(snapshot_ids)
        else:
            wanted = set(snapshot_ids)
    found: dict[int, list[dict]] = {}
    for r in conn.execute(sql + " ORDER BY r.external_ref_id", params):
        if wanted is not None and r["entity_id"] not in wanted:
            continue
        found.setdefault(r["entity_id"], []).append({"sha256": r["ref_value"],
                                                     "note": r["note"]})
    return found


def _with_documents(conn: sqlite3.Connection, rows: list[dict]) -> list[dict]:
    docs = _documents(conn, [r["balance_snapshot_id"] for r in rows])
    for r in rows:
        r["documents"] = docs.get(r["balance_snapshot_id"], [])
    return rows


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


def add_snapshot(conn: sqlite3.Connection, *, account: str, as_of: str, amount: str,
                 sha256: str | None = None, note: str | None = None) -> dict:
    """Hand entry: a ``manual`` snapshot of the existing ``account`` on ``as_of``.

    ``as_of`` must be a real date, not in the future; ``amount`` is decimal text in the
    account's currency (:func:`money.parse_amount`, never rounded). A different value for an
    existing manual snapshot on that date is refused and not overwritten (remove it first);
    the same value returns ``unchanged``. ``sha256`` (and an optional ``note``) attaches a
    FilingCabinet document to the new or stored snapshot in the same transaction
    (:func:`attach_document`'s rules; checked before any write, nothing attached on a
    conflict). Returns :func:`record_snapshot`'s dict plus ``account`` (name),
    ``currency``, ``documents`` (the snapshot's, after the call) and ``document_status``
    (``recorded`` / ``unchanged`` / ``note_added``, or None without a sha256).
    """
    db.require_migrated(conn)
    aid = _account_id(conn, account)
    as_of = clean_date(as_of, "balance date")
    if as_of > date.today().isoformat():
        raise ValueError(f"balance date {as_of} is in the future")
    sha, note = _clean_document(sha256, note, " - nothing recorded")
    acct = conn.execute("SELECT name, currency FROM account WHERE account_id = ?",
                        (aid,)).fetchone()
    balance_minor = money.parse_amount(amount, acct["currency"])
    with conn:
        result = record_snapshot(conn, account_id=aid, as_of=as_of,
                                 balance_minor=balance_minor, source="manual")
        if result["status"] == "conflict":
            stored = money.format_minor(result["existing_minor"], acct["currency"])
            raise ValueError(
                f"{acct['name']!r} already has a manual balance of {stored} "
                f"{acct['currency']} on {as_of} - not overwritten; remove it first with "
                "`pf balance remove`")
        sid = result["balance_snapshot_id"]
        document_status = _attach(conn, sid, sha, note) if sha is not None else None
    result.update(account=acct["name"], currency=acct["currency"],
                  documents=_documents(conn, [sid]).get(sid, []),
                  document_status=document_status)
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
        row = _snapshot_row(conn, aid, as_of, source)
        # The 011 trigger deletes the snapshot's document references and notes with it.
        conn.execute("DELETE FROM balance_snapshot WHERE balance_snapshot_id = ?",
                     (row["balance_snapshot_id"],))
    return row


def _snapshot_row(conn: sqlite3.Connection, aid: int, as_of: str, source: str) -> dict:
    """The :func:`list_snapshots`-shaped row of (account, date, source); ``ValueError`` when
    there is none."""
    row = conn.execute(_SELECT + " WHERE s.account_id = ? AND s.as_of = ? AND s.source = ?",
                       (aid, as_of, source)).fetchone()
    if row is None:
        name = conn.execute("SELECT name FROM account WHERE account_id = ?",
                            (aid,)).fetchone()["name"]
        raise ValueError(f"no {source} balance for {name!r} on {as_of} - see "
                         "`pf balance list`")
    return _with_documents(conn, [dict(row)])[0]


def list_snapshots(conn: sqlite3.Connection, *, account: str | None = None) -> list[dict]:
    """Stored snapshots, read-only, by account name, then date, then source precedence:
    ``balance_snapshot_id``, ``account_id``, ``account``, ``as_of``, ``balance_minor``,
    ``currency`` (the account's), ``source``, ``import_batch_id``, ``created_at`` and
    ``documents`` (the FilingCabinet references, ``[{"sha256", "note"}]`` in attach order;
    always ``[]`` for a statement balance, whose document is its import batch's).
    ``account`` (an existing account's name) keeps only that account's."""
    db.require_migrated(conn)
    if account is None:
        rows = conn.execute(_SELECT + _ORDER)
    else:
        rows = conn.execute(_SELECT + " WHERE s.account_id = ?" + _ORDER,
                            (_account_id(conn, account),))
    return _with_documents(conn, [dict(row) for row in rows.fetchall()])


def _documented_source(source: str) -> str:
    _check_source(source)
    if source not in DOCUMENTED:
        raise ValueError("a statement balance's document is its import batch's - see "
                         "`pf batch record-filed` and `pf batch lookup`")
    return source


def attach_document(conn: sqlite3.Connection, *, account: str, as_of: str, sha256: str,
                    source: str = "manual", note: str | None = None) -> dict:
    """Attach the FilingCabinet document ``sha256`` (and an optional ``note``) to the stored
    ``manual`` (default) or ``backfill`` balance of ``account`` on ``as_of``; the balance
    itself never changes.

    Idempotent: attaching a stored reference again is ``unchanged``, adding a note to one
    that has none is ``note_added``, and a different note than the stored one is refused (it
    is never overwritten - detach first). A statement balance, an unknown source and a missing
    balance are refused; every refusal writes nothing. Records a reference only: never reads,
    moves or deletes a file, and the sha256 is not verified against FilingCabinet. Returns the
    :func:`list_snapshots`-shaped row plus ``status`` and ``sha256``.
    """
    db.require_migrated(conn)
    source = _documented_source(source)
    sha, note = _clean_document(sha256, note, " - nothing recorded")
    aid = _account_id(conn, account)
    as_of = clean_date(as_of, "balance date")
    with conn:
        row = _snapshot_row(conn, aid, as_of, source)
        status = _attach(conn, row["balance_snapshot_id"], sha, note)
    row = _snapshot_row(conn, aid, as_of, source)
    return {**row, "status": status, "sha256": sha}


def detach_document(conn: sqlite3.Connection, *, account: str, as_of: str, sha256: str,
                    source: str = "manual") -> dict:
    """Remove the FilingCabinet document ``sha256`` (and its note) from the ``manual``
    (default) or ``backfill`` balance of ``account`` on ``as_of``, in one transaction. CLI
    only (``pf balance detach``). The balance, its other documents and the same document on
    other balances are untouched. A statement balance, an unknown source, a missing balance
    and a document not attached to it are refused with nothing written. Returns the
    :func:`list_snapshots`-shaped row (its remaining ``documents``) plus the removed
    ``sha256`` and ``note``."""
    db.require_migrated(conn)
    source = _documented_source(source)
    sha = ledger._normalize_sha256(sha256, " - nothing detached")
    aid = _account_id(conn, account)
    as_of = clean_date(as_of, "balance date")
    with conn:
        row = _snapshot_row(conn, aid, as_of, source)
        ref = conn.execute(
            "SELECT r.external_ref_id, n.note FROM external_ref r "
            "LEFT JOIN balance_document_note n ON n.external_ref_id = r.external_ref_id "
            "WHERE r.entity_type = 'balance_snapshot' AND r.entity_id = ? AND r.system = ? "
            "AND r.ref_kind = ? AND r.ref_value = ?",
            (row["balance_snapshot_id"], ledger.FILINGCABINET_SYSTEM,
             ledger.FILINGCABINET_REF_KIND, sha)).fetchone()
        if ref is None:
            raise ValueError(f"document {sha} is not attached to the {source} balance for "
                             f"{row['account']!r} on {as_of} - nothing detached")
        # The note first: it references the external_ref row (foreign_keys=ON).
        conn.execute("DELETE FROM balance_document_note WHERE external_ref_id = ?",
                     (ref["external_ref_id"],))
        conn.execute("DELETE FROM external_ref WHERE external_ref_id = ?",
                     (ref["external_ref_id"],))
    return {**_snapshot_row(conn, aid, as_of, source), "sha256": sha, "note": ref["note"]}


def lookup_documents(conn: sqlite3.Connection, *, sha256: str) -> list[dict]:
    """Read-only: every balance holding the FilingCabinet document ``sha256``, as
    :func:`list_snapshots` shapes them (same order). ``ValueError`` when none does, naming an
    import batch that holds the reference instead (see ``pf batch lookup``)."""
    db.require_migrated(conn)
    sha = ledger._normalize_sha256(sha256)
    rows = conn.execute(
        _SELECT + " JOIN external_ref r ON r.entity_type = 'balance_snapshot' "
        "AND r.entity_id = s.balance_snapshot_id WHERE r.system = ? AND r.ref_kind = ? "
        "AND r.ref_value = ?" + _ORDER,
        (ledger.FILINGCABINET_SYSTEM, ledger.FILINGCABINET_REF_KIND, sha)).fetchall()
    if not rows:
        message = f"no balance is linked to FilingCabinet document {sha}"
        batch = conn.execute(
            "SELECT entity_id FROM external_ref WHERE entity_type = 'import_batch' "
            "AND system = ? AND ref_kind = ? AND ref_value = ? ORDER BY external_ref_id "
            "LIMIT 1",
            (ledger.FILINGCABINET_SYSTEM, ledger.FILINGCABINET_REF_KIND, sha)).fetchone()
        if batch is not None:
            message += (f"; import batch #{batch['entity_id']} has this FilingCabinet "
                        "reference - see `pf batch lookup`")
        raise ValueError(message)
    return _with_documents(conn, [dict(row) for row in rows])


BackfillRow = tuple[int, str, str, str, str | None, str | None]


def _header_text() -> str:
    return (",".join(BACKFILL_HEADER) + "".join(f"[,{c}" for c in BACKFILL_OPTIONAL)
            + "]" * len(BACKFILL_OPTIONAL))


def _read_backfill_file(path: str | Path) -> list[BackfillRow]:
    """The data rows of the balance file at ``path`` as ``(line, account, date, balance,
    sha256, note)`` text, with no database access. UTF-8 (a BOM allowed), at most
    :data:`BACKFILL_MAX_BYTES` and :data:`BACKFILL_MAX_ROWS` data rows; the header is
    ``account,date,balance``, optionally followed by ``sha256`` and then ``note`` (any case,
    trimmed); a blank line is skipped; every other row has exactly the header's number of
    fields, each at most :data:`BACKFILL_MAX_FIELD_CHARS` characters. An absent column or an
    empty ``sha256`` / ``note`` cell is None. Errors never echo the file's content.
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
    width = 0  # the header's field count, once seen
    allowed = [BACKFILL_HEADER + BACKFILL_OPTIONAL[:n]
               for n in range(len(BACKFILL_OPTIONAL) + 1)]
    rows: list[BackfillRow] = []
    try:
        for record in reader:
            line = reader.line_num
            if not record:  # a blank line
                continue
            if not width:
                if tuple(field.strip().lower() for field in record) not in allowed:
                    raise ValueError(f"{where} line {line}: the header must be "
                                     f"{_header_text()}")
                width = len(record)
                continue
            if len(record) != width:
                raise ValueError(f"{where} line {line}: expected {width} fields, got "
                                 f"{len(record)}")
            if any(len(field) > BACKFILL_MAX_FIELD_CHARS for field in record):
                raise ValueError(f"{where} line {line}: a field is longer than "
                                 f"{BACKFILL_MAX_FIELD_CHARS} characters")
            if len(rows) >= BACKFILL_MAX_ROWS:
                raise ValueError(f"{where} has more than {BACKFILL_MAX_ROWS} balance rows")
            extra = [field.strip() or None for field in record[len(BACKFILL_HEADER):]]
            extra += [None] * (len(BACKFILL_OPTIONAL) - len(extra))
            rows.append((line, record[0], record[1], record[2], extra[0], extra[1]))
    except csv.Error as exc:
        raise ValueError(f"{where} line {reader.line_num}: not valid CSV "
                         f"({sanitize_text(str(exc))})") from None
    if not width:
        raise ValueError(f"{where} has no header (expected {_header_text()})")
    if not rows:
        raise ValueError(f"{where} has no balance rows")
    return rows


def backfill(conn: sqlite3.Connection, path: str | Path, *, apply: bool = False) -> dict:
    """Load historical balances from the CSV file at ``path`` as ``backfill`` snapshots.

    CLI only (``pf balance backfill``), owner-run, a dry run unless ``apply``. The file is
    read and checked (:func:`_read_backfill_file`) before any database work; then, in one
    ``BEGIN IMMEDIATE``, every row is validated before the first write: an existing account,
    a real date not in the future, a balance :func:`money.parse_amount` accepts in the
    account's currency, an optional FilingCabinet ``sha256`` and ``note``
    (:func:`attach_document`'s rules), and no (account, date) repeated with a different
    balance (an identical repeat is collapsed into the first and counted in
    ``duplicate_rows``, its document kept), nor one document given two different notes. Any
    bad row is a ``ValueError`` naming its line, and nothing is written. The rows are then
    recorded in file order (:func:`record_snapshot`); a different value for a stored
    (account, date, ``backfill``) key is a conflict, reported and skipped (the stored value
    is kept, nothing attached). Each recorded or unchanged balance then gets its documents
    attached in the same transaction, so a sidecar file can document balances already
    loaded; a different note than a stored one is a ``ValueError`` naming its line, and
    nothing is written. A dry run rolls back.

    Returns ``{"file", "applied", "rows" (data rows read), "duplicate_rows", "recorded"
    (would be recorded, on a dry run), "unchanged", "conflicts", "documents_recorded"
    (references added or notes added - would be, on a dry run)}``; each item is ``{"line",
    "account_id", "account", "currency", "as_of", "balance_minor", "sha256", "note"
    (that line's document, or None), "documents" ([{"line", "sha256", "note"}], every
    collapsed line's)}``, and a conflict adds ``"existing_minor"``.
    """
    db.require_migrated(conn)
    data = _read_backfill_file(path)
    result = {"file": sanitize_text(str(path)), "applied": bool(apply), "rows": len(data),
              "duplicate_rows": 0, "recorded": [], "unchanged": [], "conflicts": [],
              "documents_recorded": 0}
    conn.execute("BEGIN IMMEDIATE")
    try:
        today = date.today().isoformat()
        known: dict[str, tuple[int, str, str]] = {}
        unique: dict[tuple[int, str], dict] = {}
        for line, account_text, date_text, amount_text, sha_text, note_text in data:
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
                sha, note = _clean_document(sha_text, note_text)
            except ValueError as exc:
                raise ValueError(f"backfill file line {line}: "
                                 f"{sanitize_text(str(exc))}") from None
            item = {"line": line, "account_id": aid, "account": name, "currency": currency,
                    "as_of": as_of, "balance_minor": balance_minor, "sha256": sha,
                    "note": note, "documents": []}
            first = unique.get((aid, as_of))
            if first is None:
                unique[(aid, as_of)] = first = item
            elif first["balance_minor"] == balance_minor:
                result["duplicate_rows"] += 1
            else:
                raise ValueError(f"backfill file line {line}: {sanitize_text(name)!r} on "
                                 f"{as_of} has a different balance than line {first['line']}")
            if sha is not None:
                _merge_document(first["documents"], line, sha, note)
        for item in unique.values():
            status = record_snapshot(conn, account_id=item["account_id"], as_of=item["as_of"],
                                     balance_minor=item["balance_minor"], source="backfill")
            if status["status"] == "conflict":
                result["conflicts"].append({**item, "existing_minor": status["existing_minor"]})
                continue
            result[status["status"]].append(item)
            for doc in item["documents"]:
                try:
                    attached = _attach(conn, status["balance_snapshot_id"], doc["sha256"],
                                       doc["note"])
                except ValueError as exc:
                    raise ValueError(f"backfill file line {doc['line']}: {exc}") from None
                if attached in ("recorded", "note_added"):
                    result["documents_recorded"] += 1
        if apply:
            conn.commit()
        else:
            conn.rollback()
    except BaseException:
        conn.rollback()
        raise
    return result


def _merge_document(documents: list[dict], line: int, sha: str, note: str | None) -> None:
    """Add one line's document to a balance's list: a repeat of a sha256 keeps one entry
    (its note filled in by a later line); two different notes are a ``ValueError``."""
    for doc in documents:
        if doc["sha256"] != sha:
            continue
        if note is not None and doc["note"] is not None and note != doc["note"]:
            raise ValueError(f"backfill file line {line}: document {sha} has a different "
                             f"note than line {doc['line']}")
        if doc["note"] is None:
            doc["note"] = note
        return
    documents.append({"line": line, "sha256": sha, "note": note})

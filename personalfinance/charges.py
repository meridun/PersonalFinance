"""Unsettled charges (018_unsettled_charge): a purchase the owner records before its transaction
is imported, and matches to that transaction later. Shared by the CLI and the MCP wrapper.

A charge is never a transaction: no report, balance, dedup or reconciliation query reads it. Its
state is derived (:func:`_state`): ``posted`` once it is matched, else ``recorded``. A match copies
the charge's details to the transaction and leaves the charge's own copy frozen, so undoing the
match (:func:`unmatch_charge`, or a forced removal of the transaction) returns it to recorded
complete. Only the owner's confirmation matches anything: :func:`find_candidates` suggests, and no
import path may call this module (docs/Architecture.md, "Unsettled charges").

Every write checks and writes inside one ``BEGIN IMMEDIATE``. Refusals never echo a note, a
description, an order source or an order id.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date

from . import accounts, categories, db, ledger, money, tags

STATES = ("unsettled", "recorded", "posted", "all")
CLEARABLE = ("account", "category", "note")
# Suggestion limits only; the owner can match a row outside them explicitly.
DAYS_BEFORE = 3
DAYS_AFTER = 14
AMOUNT_DIVISOR = 4  # within 1/4 (25%) of the charge's amount
MAX_CANDIDATES = 20
KEEP = ("transaction", "charge")

_FROM = (
    "FROM charge c "
    "JOIN charge_owner co ON co.charge_id = c.charge_id "
    "LEFT JOIN charge_match m ON m.charge_id = c.charge_id "
    "LEFT JOIN txn t ON t.txn_id = m.txn_id "
    "LEFT JOIN txn_owner tw ON tw.txn_id = m.txn_id "
    # Posted: the transaction's account and owner. Recorded: the charge's own, or none.
    "LEFT JOIN account a ON a.account_id = COALESCE(t.account_id, c.account_id) "
    "LEFT JOIN owner o ON o.owner_id = COALESCE(tw.owner_id, co.owner_id) "
    "LEFT JOIN category_path p ON p.category_id = c.category_id"
)
_SELECT = (
    "SELECT c.charge_id, c.charged_on, c.amount_minor, c.currency, c.description, "
    "a.name AS account, o.name AS owner, p.path AS category, c.note, m.txn_id, t.posted_on, "
    "t.amount_minor AS posted_minor "
) + _FROM
_ORDER = " ORDER BY c.charged_on DESC, c.charge_id DESC"


def _today() -> date:
    return date.today()


def _state(txn_id: int | None) -> str:
    """The state of a charge from its match: the one place it is derived in Python
    (:data:`_STATE_WHERE` is the same rule for a filter)."""
    return "recorded" if txn_id is None else "posted"


_UNSETTLED = "m.txn_id IS NULL"
_STATE_WHERE = {"unsettled": _UNSETTLED, "recorded": _UNSETTLED,
                "posted": "m.txn_id IS NOT NULL", "all": "1"}


@contextmanager
def _writing(conn: sqlite3.Connection, suffix: str = "") -> Iterator[None]:
    """One ``BEGIN IMMEDIATE`` transaction: commits on success, rolls back on any failure.
    ``suffix`` is added to a refusal (``ValueError``) raised inside."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        with _refusals(suffix):
            yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


@contextmanager
def _refusals(suffix: str) -> Iterator[None]:
    try:
        yield
    except ValueError as exc:
        if not suffix or str(exc).endswith(suffix):
            raise
        raise ValueError(f"{exc}{suffix}") from None


# --- rows -----------------------------------------------------------------------------------

def _rows(conn: sqlite3.Connection, where: str, params: list, *, tail: str = "",
          today: date | None = None) -> list[dict]:
    """Charges, newest first, in the :func:`list_charges` row shape."""
    today = today or _today()
    out = []
    for r in conn.execute(f"{_SELECT} WHERE {where}{_ORDER}{tail}", params).fetchall():
        state = _state(r["txn_id"])
        row = {"charge_id": r["charge_id"], "state": state,
               **{k: r[k] for k in ("charged_on", "amount_minor", "currency", "description",
                                    "account", "owner", "category", "note")},
               "tags": [], "age_days": None}
        if state == "posted":
            row["posted"] = {"txn_id": r["txn_id"], "posted_on": r["posted_on"],
                             "amount_minor": r["posted_minor"]}
        else:
            row["age_days"] = (today - date.fromisoformat(r["charged_on"])).days
        out.append(row)
    return _attach_details(conn, out)


def _attach_details(conn: sqlite3.Connection, rows: list[dict]) -> list[dict]:
    """Set ``tags`` on every row, and ``parts``, ``documents`` and ``orders`` (in the
    transaction shapes) only on the rows that have some. One query of each kind per 500 ids."""
    by_id = {r["charge_id"]: r for r in rows}
    ids = list(by_id)
    for start in range(0, len(ids), 500):  # stay under SQLite's bound-parameter limit
        chunk = ids[start:start + 500]
        marks = ", ".join("?" * len(chunk))
        for r in conn.execute(
            "SELECT x.charge_id, g.name FROM charge_tag x JOIN tag g ON g.tag_id = x.tag_id "
            f"WHERE x.charge_id IN ({marks}) ORDER BY g.name_key, g.tag_id", chunk):
            by_id[r["charge_id"]]["tags"].append(r["name"])
        parts: dict[int, dict] = {}
        for r in conn.execute(
            "SELECT p.charge_part_id, p.charge_id, p.position, p.amount_minor, "
            "c.path AS category, p.label FROM charge_part p "
            "JOIN category_path c ON c.category_id = p.category_id "
            f"WHERE p.charge_id IN ({marks}) ORDER BY p.charge_id, p.position", chunk):
            part = {"position": r["position"], "amount_minor": r["amount_minor"],
                    "category": r["category"], "label": r["label"], "tags": []}
            parts[r["charge_part_id"]] = part
            by_id[r["charge_id"]].setdefault("parts", []).append(part)
        for r in conn.execute(
            "SELECT x.charge_part_id, g.name FROM charge_part_tag x "
            "JOIN charge_part p ON p.charge_part_id = x.charge_part_id "
            f"JOIN tag g ON g.tag_id = x.tag_id WHERE p.charge_id IN ({marks}) "
            "ORDER BY g.name_key, g.tag_id", chunk):
            parts[r["charge_part_id"]]["tags"].append(r["name"])
        for r in conn.execute(
            "SELECT r.entity_id, r.system, r.ref_kind, r.ref_value, n.note FROM external_ref r "
            "LEFT JOIN charge_document_note n ON n.external_ref_id = r.external_ref_id "
            f"WHERE r.entity_type = 'charge' AND r.entity_id IN ({marks}) "
            "ORDER BY r.external_ref_id", chunk):
            row = by_id[r["entity_id"]]
            if (r["system"], r["ref_kind"]) == (ledger.FILINGCABINET_SYSTEM,
                                                ledger.FILINGCABINET_REF_KIND):
                row.setdefault("documents", []).append(
                    {"sha256": r["ref_value"], "note": r["note"]})
            elif r["system"] == ledger.ORDER_SYSTEM:
                row.setdefault("orders", []).append(
                    {"source": r["ref_kind"], "order": r["ref_value"]})
    return rows


def _row(conn: sqlite3.Connection, charge_id: int) -> dict:
    return _rows(conn, "c.charge_id = ?", [charge_id])[0]


def _charge_id(value: object) -> int:
    return ledger._bounded_int(value, "charge id", 1, ledger.MAX_SQLITE_INT)


def _stored(conn: sqlite3.Connection, charge_id: int) -> sqlite3.Row:
    """The stored charge plus ``txn_id`` (its match, or None); refuses an unknown id."""
    row = conn.execute("SELECT c.*, m.txn_id FROM charge c LEFT JOIN charge_match m "
                       "ON m.charge_id = c.charge_id WHERE c.charge_id = ?",
                       (charge_id,)).fetchone()
    if row is None:
        raise ValueError(f"no charge #{charge_id} - see `pf charge list`")
    return row


def _recorded(conn: sqlite3.Connection, charge_id: int) -> sqlite3.Row:
    """:func:`_stored`, refusing a posted charge: it is frozen until its match is undone."""
    row = _stored(conn, charge_id)
    if _state(row["txn_id"]) == "posted":
        raise ValueError(f"charge #{charge_id} is posted: it is matched to transaction "
                         f"#{row['txn_id']} - undo the match first (`pf charge unmatch "
                         f"--charge {charge_id}`)")
    return row


# --- record and update ----------------------------------------------------------------------

def _clean_day(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("charge date must be a date as YYYY-MM-DD")
    day = accounts.clean_date(value, "charge date")
    if day > _today().isoformat():
        raise ValueError(f"charge date {day} is in the future")
    return day


def _amount(value: object, currency: str) -> int:
    minor = money.parse_amount(value, currency)
    if minor == 0:
        raise ValueError("charge amount must be non-zero")
    return minor


def _account(conn: sqlite3.Connection, name: str) -> sqlite3.Row:
    return conn.execute("SELECT account_id, name, currency FROM account WHERE account_id = ?",
                        (accounts._account_id(conn, name),)).fetchone()


def _check_currency(currency: str, account: sqlite3.Row) -> None:
    if currency != account["currency"]:
        raise ValueError(f"account {account['name']!r} holds {account['currency']}, not "
                         f"{currency}")


def _tag_ids(conn: sqlite3.Connection, names: list[str] | None, what: str) -> list[int]:
    return tags.tag_ids(conn, names, what) if names is not None and names != [] else []


def _add_tags(conn: sqlite3.Connection, charge_id: int, tag_ids: list[int]) -> None:
    now = db.utc_now()
    conn.executemany("INSERT OR IGNORE INTO charge_tag (charge_id, tag_id, created_at) "
                     "VALUES (?, ?, ?)", [(charge_id, t, now) for t in tag_ids])


def record_charge(conn: sqlite3.Connection, *, charged_on: str, amount: str, description: str,
                  currency: str | None = None, account: str | None = None,
                  category: str | None = None, tags: list[str] | None = None,
                  note: str | None = None) -> dict:
    """Record one purchase (or refund) that has not been imported yet; adds no transaction.

    ``amount`` is decimal text in the ledger sign (negative = out), non-zero; ``charged_on`` is
    not in the future; ``description`` and ``note`` follow the transaction-note rules;
    ``category`` and ``tags`` must exist. ``account`` is optional: with it the currency defaults
    to the account's and may not differ, without it ``currency`` is required and the charge has
    no owner. Returns the :func:`list_charges` row plus ``possible_duplicates``: the ids of
    other unsettled charges with the same date, amount and currency (reported, not refused).
    """
    db.require_migrated(conn)
    nothing = " - nothing recorded"
    with _refusals(nothing):
        day = _clean_day(charged_on)
        description = ledger._clean_owner_text(description, "charge description")
        note = ledger._clean_owner_text(note, "charge note") if note is not None else None
        currency = accounts.clean_currency(currency) if currency is not None else None
    with _writing(conn, nothing):
        held = _account(conn, account) if account is not None else None
        if held is not None:
            currency = currency or held["currency"]
            _check_currency(currency, held)
        elif currency is None:
            raise ValueError("a charge with no account needs a currency")
        minor = _amount(amount, currency)
        cid = categories.category_id(conn, category) if category is not None else None
        tag_ids = _tag_ids(conn, tags, "tags")
        charge_id = conn.execute(
            "INSERT INTO charge (account_id, charged_on, amount_minor, currency, description, "
            "category_id, note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (held["account_id"] if held is not None else None, day, minor, currency,
             description, cid, note, db.utc_now())).lastrowid
        _add_tags(conn, charge_id, tag_ids)
        same = [r[0] for r in conn.execute(
            "SELECT c.charge_id FROM charge c LEFT JOIN charge_match m "
            f"ON m.charge_id = c.charge_id WHERE {_UNSETTLED} AND c.charged_on = ? "
            "AND c.amount_minor = ? AND c.currency = ? AND c.charge_id <> ? "
            "ORDER BY c.charge_id", (day, minor, currency, charge_id))]
        row = _row(conn, charge_id)
    return {**row, "possible_duplicates": same}


def update_charge(conn: sqlite3.Connection, *, charge_id: int, charged_on: str | None = None,
                  amount: str | None = None, currency: str | None = None,
                  description: str | None = None, account: str | None = None,
                  category: str | None = None, note: str | None = None,
                  add_tags: list[str] | None = None, remove_tags: list[str] | None = None,
                  clear: list[str] | None = None) -> dict:
    """Correct a recorded charge; None leaves a field as it is and ``clear`` empties any of
    :data:`CLEARABLE`. Values follow the :func:`record_charge` rules; returns the row.

    Refused, with nothing changed: a call that changes nothing, a field both set and cleared, a
    tag both added and removed, an account whose currency is not the charge's, a currency change
    without an amount, an amount or currency change while the charge has parts (they must keep
    summing to it: use :func:`split_charge`), and a posted charge.
    """
    db.require_migrated(conn)
    nothing = " - nothing changed"
    with _refusals(nothing):
        charge_id = _charge_id(charge_id)
        given = {"account": account, "category": category, "note": note}
        if clear is None:
            clear = []
        if (not isinstance(clear, (list, tuple)) or len(set(map(str, clear))) != len(clear)
                or any(f not in CLEARABLE for f in clear)):
            raise ValueError(f"clear must list any of {', '.join(CLEARABLE)}, each once")
        both = [f for f in clear if given[f] is not None]
        if both:
            raise ValueError(f"{', '.join(both)} cannot be both set and cleared")
        values = (charged_on, amount, currency, description, *given.values())
        if all(v is None for v in values) and not (clear or add_tags or remove_tags):
            raise ValueError("pass at least one field to change")
        day = _clean_day(charged_on) if charged_on is not None else None
        if description is not None:
            description = ledger._clean_owner_text(description, "charge description")
        if note is not None:
            note = ledger._clean_owner_text(note, "charge note")
        currency = accounts.clean_currency(currency) if currency is not None else None
    with _writing(conn, nothing):
        old = _recorded(conn, charge_id)
        new = {k: old[k] for k in ("account_id", "charged_on", "amount_minor", "currency",
                                   "description", "category_id", "note")}
        for field, column in (("account", "account_id"), ("category", "category_id"),
                              ("note", "note")):
            if field in clear:
                new[column] = None
        if day is not None:
            new["charged_on"] = day
        if description is not None:
            new["description"] = description
        if note is not None:
            new["note"] = note
        if category is not None:
            new["category_id"] = categories.category_id(conn, category)
        if account is not None:
            new["account_id"] = _account(conn, account)["account_id"]
        if currency is not None:
            new["currency"] = currency
        if currency not in (None, old["currency"]) and amount is None:
            raise ValueError("changing the currency needs the amount too")
        if new["account_id"] is not None:
            _check_currency(new["currency"], conn.execute(
                "SELECT name, currency FROM account WHERE account_id = ?",
                (new["account_id"],)).fetchone())
        if amount is not None:
            new["amount_minor"] = _amount(amount, new["currency"])
        if ((new["amount_minor"], new["currency"]) != (old["amount_minor"], old["currency"])
                and _part_keys(conn, charge_id)):
            raise ValueError(f"charge #{charge_id} has parts, which must sum to its amount - "
                             "resubmit them with the new amount (`pf charge split --charge "
                             f"{charge_id} --submission PATH --amount AMOUNT`)")
        adding = _tag_ids(conn, add_tags, "tags to add")
        removing = _tag_ids(conn, remove_tags, "tags to remove")
        if set(adding) & set(removing):
            raise ValueError("a tag cannot be both added and removed")
        have = {r[0] for r in conn.execute("SELECT tag_id FROM charge_tag WHERE charge_id = ?",
                                           (charge_id,))}
        if (all(new[k] == old[k] for k in new) and set(adding) <= have
                and not set(removing) & have):
            raise ValueError(f"nothing to change: charge #{charge_id} already has these values")
        conn.execute(f"UPDATE charge SET {', '.join(f'{k} = ?' for k in new)} "
                     "WHERE charge_id = ?", (*new.values(), charge_id))
        _add_tags(conn, charge_id, adding)
        conn.executemany("DELETE FROM charge_tag WHERE charge_id = ? AND tag_id = ?",
                         [(charge_id, t) for t in removing])
        row = _row(conn, charge_id)
    return row


# --- parts ----------------------------------------------------------------------------------

def _stored_parts(conn: sqlite3.Connection, charge_id: int) -> list[dict]:
    """The charge's parts in the shape :func:`ledger._insert_parts` stores."""
    tag_ids: dict[int, list[int]] = {}
    for r in conn.execute("SELECT x.charge_part_id, x.tag_id FROM charge_part_tag x "
                          "JOIN charge_part p ON p.charge_part_id = x.charge_part_id "
                          "WHERE p.charge_id = ? ORDER BY x.tag_id", (charge_id,)):
        tag_ids.setdefault(r["charge_part_id"], []).append(r["tag_id"])
    return [{"position": r["position"], "amount_minor": r["amount_minor"],
             "category_id": r["category_id"], "label": r["label"],
             "tag_ids": tag_ids.get(r["charge_part_id"], [])}
            for r in conn.execute("SELECT * FROM charge_part WHERE charge_id = ? "
                                  "ORDER BY position", (charge_id,))]


def _part_keys(conn: sqlite3.Connection, charge_id: int) -> list[tuple]:
    return ledger._part_keys(_stored_parts(conn, charge_id))


def _delete_parts(conn: sqlite3.Connection, charge_id: int) -> None:
    conn.execute("DELETE FROM charge_part_tag WHERE charge_part_id IN "
                 "(SELECT charge_part_id FROM charge_part WHERE charge_id = ?)", (charge_id,))
    conn.execute("DELETE FROM charge_part WHERE charge_id = ?", (charge_id,))


def _split_plan(conn: sqlite3.Connection, charge_id: int, submission: object,
                amount: str | None) -> dict:
    charge = _recorded(conn, charge_id)
    currency, fmt = charge["currency"], money.format_minor
    target = _amount(amount, currency) if amount is not None else charge["amount_minor"]
    parts = ledger._validate_parts(conn, submission, currency, unsplit="pf charge unsplit")
    total = sum(p["amount_minor"] for p in parts)
    if total != target:
        raise ValueError(
            f"the parts of charge #{charge_id} do not sum to its amount: parts "
            f"{fmt(total, currency)} {currency}, charge {fmt(target, currency)} {currency}, "
            f"difference {fmt(target - total, currency)} {currency}")
    return {"charge_id": charge_id, "currency": currency, "amount_minor": target,
            "previous_amount_minor": charge["amount_minor"], "parts_sum_minor": total,
            "replaced": len(_stored_parts(conn, charge_id)), "_parts": parts,
            "parts": [{k: p[k] for k in ("position", "amount_minor", "category", "label",
                                         "tags")} for p in parts]}


def split_charge(conn: sqlite3.Connection, *, charge_id: int, submission: object,
                 amount: str | None = None, dry_run: bool = False) -> dict:
    """Set or replace every part of a recorded charge, all or nothing, validated as
    :func:`ledger.split_txn` validates a transaction's. The parts must sum to the charge's
    amount, or to ``amount`` when given, which then becomes the charge's amount in the same
    write: that is how the owner settles a different posted amount. An identical replacement is
    refused. Returns ``charge_id``, ``currency``, ``amount_minor``, ``previous_amount_minor``,
    ``parts_sum_minor``, ``replaced``, ``parts`` and ``status`` (``dry_run`` | ``split``)."""
    db.require_migrated(conn)
    nothing = " - nothing stored"
    with _refusals(nothing):
        charge_id = _charge_id(charge_id)
        if dry_run:
            plan = _split_plan(conn, charge_id, submission, amount)
            plan.pop("_parts")
            return {**plan, "status": "dry_run"}
    with _writing(conn, nothing):
        plan = _split_plan(conn, charge_id, submission, amount)
        parts = plan.pop("_parts")
        if (plan["amount_minor"] == plan["previous_amount_minor"]
                and _part_keys(conn, charge_id) == ledger._part_keys(parts)):
            raise ValueError(f"charge #{charge_id} already has these parts")
        _delete_parts(conn, charge_id)
        conn.execute("UPDATE charge SET amount_minor = ? WHERE charge_id = ?",
                     (plan["amount_minor"], charge_id))
        now = db.utc_now()
        for p in parts:
            part_id = conn.execute(
                "INSERT INTO charge_part (charge_id, position, amount_minor, category_id, "
                "label, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (charge_id, p["position"], p["amount_minor"], p["category_id"], p["label"],
                 now)).lastrowid
            conn.executemany(
                "INSERT INTO charge_part_tag (charge_part_id, tag_id, created_at) "
                "VALUES (?, ?, ?)", [(part_id, t, now) for t in p["tag_ids"]])
    return {**plan, "status": "split"}


def unsplit_charge(conn: sqlite3.Connection, *, charge_id: int) -> dict:
    """Remove every part of a recorded charge; refused when it has none. CLI only. Returns
    ``{"charge_id", "removed", "status": "unsplit", "category"}`` (the charge's own category)."""
    db.require_migrated(conn)
    charge_id = _charge_id(charge_id)
    with _writing(conn):
        _recorded(conn, charge_id)
        removed = len(_stored_parts(conn, charge_id))
        if not removed:
            raise ValueError(f"charge #{charge_id} has no parts to remove")
        _delete_parts(conn, charge_id)
        category = _row(conn, charge_id)["category"]
    return {"charge_id": charge_id, "removed": removed, "status": "unsplit",
            "category": category}


# --- documents and orders -------------------------------------------------------------------

def _ref(conn: sqlite3.Connection, charge_id: int, system: str, kind: str,
         value: str) -> sqlite3.Row | None:
    """The charge's reference (``external_ref_id`` and its document ``note``), or None."""
    return conn.execute(
        "SELECT r.external_ref_id, n.note FROM external_ref r "
        "LEFT JOIN charge_document_note n ON n.external_ref_id = r.external_ref_id "
        "WHERE r.entity_type = 'charge' AND r.entity_id = ? AND r.system = ? "
        "AND r.ref_kind = ? AND r.ref_value = ?", (charge_id, system, kind, value)).fetchone()


def _add_ref(conn: sqlite3.Connection, charge_id: int, system: str, kind: str,
             value: str) -> int:
    return conn.execute(
        "INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, ref_value, "
        "created_at) VALUES ('charge', ?, ?, ?, ?, ?)",
        (charge_id, system, kind, value, db.utc_now())).lastrowid


_DOCUMENT = (ledger.FILINGCABINET_SYSTEM, ledger.FILINGCABINET_REF_KIND)


def record_charge_document(conn: sqlite3.Connection, *, charge_id: int, sha256: str,
                           note: str | None = None) -> dict:
    """Record that a FilingCabinet document, such as a receipt, belongs to a recorded charge:
    the contract and statuses of :func:`ledger.record_txn_document`. Returns the charge row plus
    ``status`` (``recorded`` | ``unchanged`` | ``note_added``) and the lowercase ``sha256``."""
    db.require_migrated(conn)
    nothing = " - nothing recorded"
    with _refusals(nothing):
        charge_id = _charge_id(charge_id)
        note = ledger._clean_owner_text(note, "document note") if note is not None else None
        sha = ledger._normalize_sha256(sha256)
    with _writing(conn, nothing):
        _recorded(conn, charge_id)
        ref = _ref(conn, charge_id, *_DOCUMENT, sha)
        status = "unchanged"
        if ref is None:
            ref_id, status = _add_ref(conn, charge_id, *_DOCUMENT, sha), "recorded"
        elif note is not None and ref["note"] is None:
            ref_id, status = ref["external_ref_id"], "note_added"
        elif note not in (None, ref["note"]):
            raise ValueError(f"document {sha} is already recorded against charge #{charge_id} "
                             "with a different note - not overwritten; detach it first with "
                             "`pf charge detach-filed`")
        if status != "unchanged" and note is not None:
            conn.execute("INSERT INTO charge_document_note (external_ref_id, note, created_at) "
                         "VALUES (?, ?, ?)", (ref_id, note, db.utc_now()))
        row = _row(conn, charge_id)
    return {**row, "status": status, "sha256": sha}


def detach_charge_document(conn: sqlite3.Connection, *, charge_id: int, sha256: str) -> dict:
    """Remove one document (and its note) from a recorded charge. CLI only. Returns the charge
    row plus the removed ``sha256`` and ``document_note``."""
    db.require_migrated(conn)
    nothing = " - nothing detached"
    with _refusals(nothing):
        charge_id = _charge_id(charge_id)
        sha = ledger._normalize_sha256(sha256)
    with _writing(conn, nothing):
        _recorded(conn, charge_id)
        ref = _ref(conn, charge_id, *_DOCUMENT, sha)
        if ref is None:
            raise ValueError(f"document {sha} is not recorded against charge #{charge_id}")
        # The note first: it references the external_ref row (foreign_keys=ON).
        conn.execute("DELETE FROM charge_document_note WHERE external_ref_id = ?",
                     (ref["external_ref_id"],))
        conn.execute("DELETE FROM external_ref WHERE external_ref_id = ?",
                     (ref["external_ref_id"],))
        row = _row(conn, charge_id)
    return {**row, "sha256": sha, "document_note": ref["note"]}


def record_charge_order(conn: sqlite3.Connection, *, charge_id: int, source: str,
                        order: str) -> dict:
    """Record that a recorded charge paid for a retailer order: the contract and statuses of
    :func:`ledger.record_txn_order`. Returns the charge row plus ``status`` (``recorded`` |
    ``unchanged``) and the stored ``source`` and ``order``."""
    db.require_migrated(conn)
    nothing = " - nothing recorded"
    with _refusals(nothing):
        charge_id = _charge_id(charge_id)
        source, order = ledger._clean_order_source(source), ledger._clean_order_id(order)
    with _writing(conn, nothing):
        _recorded(conn, charge_id)
        status = "unchanged"
        if _ref(conn, charge_id, ledger.ORDER_SYSTEM, source, order) is None:
            _add_ref(conn, charge_id, ledger.ORDER_SYSTEM, source, order)
            status = "recorded"
        row = _row(conn, charge_id)
    return {**row, "status": status, "source": source, "order": order}


def detach_charge_order(conn: sqlite3.Connection, *, charge_id: int, source: str,
                        order: str) -> dict:
    """Remove one retailer order from a recorded charge. CLI only. Returns the charge row plus
    the removed ``source`` and ``order``."""
    db.require_migrated(conn)
    nothing = " - nothing detached"
    with _refusals(nothing):
        charge_id = _charge_id(charge_id)
        source, order = ledger._clean_order_source(source), ledger._clean_order_id(order)
    with _writing(conn, nothing):
        _recorded(conn, charge_id)
        ref = _ref(conn, charge_id, ledger.ORDER_SYSTEM, source, order)
        if ref is None:
            raise ValueError(f"that order is not recorded against charge #{charge_id}")
        conn.execute("DELETE FROM external_ref WHERE external_ref_id = ?",
                     (ref["external_ref_id"],))
        row = _row(conn, charge_id)
    return {**row, "source": source, "order": order}


# --- list -----------------------------------------------------------------------------------

def list_charges(conn: sqlite3.Connection, *, state: str = "unsettled",
                 account: str | None = None, owner: str | None = None, limit: int = 100,
                 offset: int = 0, today: str | None = None) -> dict:
    """Charges, newest first, with separate totals of what is unsettled.

    ``state`` is ``unsettled``, ``recorded``, ``posted`` or ``all``. Returns ``charges`` (at
    most ``limit``), ``total`` (how many match, ignoring paging), ``unsettled_totals`` (per
    currency ``count`` and ``total_minor``, and the share with no account as
    ``no_account_count`` / ``no_account_total_minor``, over every unsettled charge the account
    and owner filters keep, whatever ``state`` and the paging are) and ``no_account_left_out``
    (the unsettled charges with no account that an account or owner filter leaves out).

    A row has ``charge_id``, ``state``, ``charged_on``, ``amount_minor``, ``currency``,
    ``description``, ``account``, ``owner``, ``category``, ``note``, ``tags`` (names),
    ``age_days`` (days since ``charged_on``; None once posted) and, only when there are some,
    ``parts``, ``documents`` and ``orders`` in the transaction shapes. A posted row also has
    ``posted`` (``txn_id``, ``posted_on``, ``amount_minor``), and its account and owner are the
    transaction's. A recorded charge with no account has no owner, never the default one.
    """
    db.require_migrated(conn)
    if state not in STATES:
        raise ValueError(f"state must be one of {', '.join(STATES)}, got {state!r}")
    limit = ledger._bounded_int(limit, "limit", 1, ledger.MAX_LIMIT)
    offset = ledger._bounded_int(offset, "offset", 0, ledger.MAX_SQLITE_INT)
    today = accounts.clean_date(today, "today")
    where, params = "", []
    if account is not None:
        where += " AND a.account_id = ?"
        params.append(accounts._account_id(conn, account))
    if owner is not None:
        where += " AND o.owner_id = ?"
        params.append(accounts.owner_id(conn, owner))
    kept = _STATE_WHERE[state] + where
    totals: dict[str, dict] = {}
    for r in conn.execute(f"SELECT c.currency, c.amount_minor, c.account_id {_FROM} "
                          f"WHERE {_UNSETTLED}{where} ORDER BY c.currency", params):
        t = totals.setdefault(r["currency"], {
            "currency": r["currency"], "count": 0, "total_minor": 0, "no_account_count": 0,
            "no_account_total_minor": 0})
        t["count"] += 1
        t["total_minor"] += r["amount_minor"]
        if r["account_id"] is None:
            t["no_account_count"] += 1
            t["no_account_total_minor"] += r["amount_minor"]
    left_out = 0
    if where:
        left_out = conn.execute(f"SELECT COUNT(*) {_FROM} WHERE {_UNSETTLED} "
                                "AND c.account_id IS NULL").fetchone()[0]
    return {
        "charges": _rows(conn, kept, [*params, limit, offset], tail=" LIMIT ? OFFSET ?",
                         today=date.fromisoformat(today) if today else None),
        "total": conn.execute(f"SELECT COUNT(*) {_FROM} WHERE {kept}", params).fetchone()[0],
        "unsettled_totals": list(totals.values()),
        "no_account_left_out": left_out,
    }


# --- candidates -----------------------------------------------------------------------------

_FITS = (  # {sign}: '' for candidates, '-' for rows that fit with the charge's sign reversed
    "SELECT c.charge_id, t.txn_id, t.amount_minor - ({sign}c.amount_minor) AS difference, "
    "CAST(julianday(t.posted_on) - julianday(c.charged_on) AS INTEGER) AS days "
    "FROM charge c JOIN txn t ON t.currency = c.currency "
    "AND (t.amount_minor < 0) = ({sign}c.amount_minor < 0) AND t.amount_minor <> 0 "
    "AND (c.account_id IS NULL OR t.account_id = c.account_id) "
    f"AND t.posted_on BETWEEN date(c.charged_on, '-{DAYS_BEFORE} days') "
    f"AND date(c.charged_on, '+{DAYS_AFTER} days') "
    "AND abs(t.amount_minor - ({sign}c.amount_minor)) "
    f"* {AMOUNT_DIVISOR} <= abs(c.amount_minor) "
    "WHERE NOT EXISTS (SELECT 1 FROM charge_match m "
    "WHERE m.charge_id = c.charge_id OR m.txn_id = t.txn_id) "
    "AND NOT EXISTS (SELECT 1 FROM transfer_link l "
    "WHERE l.out_txn_id = t.txn_id OR l.in_txn_id = t.txn_id) "
    "AND NOT EXISTS (SELECT 1 FROM txn_investment v "
    "WHERE v.txn_id = t.txn_id AND v.internal = 1)"
)


def _txn_rows(conn: sqlite3.Connection, txn_ids: list[int]) -> dict[int, dict]:
    """Transactions by id, each as :func:`ledger.list_transactions` shows it."""
    rows = ledger.transaction_rows(conn, txn_ids)
    listed = list(rows.values())
    ledger._attach_orders(conn, ledger._attach_documents(conn, ledger._attach_parts(
        conn, listed)))
    return rows


def find_candidates(conn: sqlite3.Connection, *, charge_id: int | None = None) -> dict:
    """The imported transactions that may be a recorded charge, for one or for all of them.
    Read-only: it never matches anything, even when only one fits.

    A candidate has the charge's currency and sign, and its account when it has one; it posted
    from :data:`DAYS_BEFORE` days before to :data:`DAYS_AFTER` days after the charge date,
    within a quarter of its amount. Matched rows, confirmed transfer legs and internal
    investment rows are left out; when a row was imported does not matter. Returns
    ``{"charges": [...]}``: each charge row plus ``candidates`` (nearest amount, then nearest
    date; at most :data:`MAX_CANDIDATES`) and ``candidates_truncated`` (how many more there
    are). A candidate is the transaction row plus ``amount_difference_minor`` (posted minus
    recorded), ``days_after`` (signed) and ``also_candidate_for`` (the other recorded charges it
    fits). A charge with no candidates also has ``opposite_sign_count`` when rows would fit if its
    sign were reversed: how many. They are never candidates.
    """
    db.require_migrated(conn)
    where, params = _UNSETTLED, []
    if charge_id is not None:
        charge_id = _charge_id(charge_id)
        _recorded(conn, charge_id)
        where, params = "c.charge_id = ?", [charge_id]
    charges = _rows(conn, where, params)
    fits: dict[int, list[sqlite3.Row]] = {}
    fitted: dict[int, list[int]] = {}
    for r in conn.execute(_FITS.format(sign="") + " ORDER BY c.charge_id"):
        fits.setdefault(r["charge_id"], []).append(r)
        fitted.setdefault(r["txn_id"], []).append(r["charge_id"])
    for charge in charges:
        found = sorted(fits.get(charge["charge_id"], []),
                       key=lambda r: (abs(r["difference"]), abs(r["days"]), r["txn_id"]))
        shown = found[:MAX_CANDIDATES]
        rows = _txn_rows(conn, [r["txn_id"] for r in shown])
        charge["candidates"] = [
            {**rows[r["txn_id"]], "amount_difference_minor": r["difference"],
             "days_after": r["days"],
             "also_candidate_for": [i for i in fitted[r["txn_id"]] if i != charge["charge_id"]]}
            for r in shown]
        charge["candidates_truncated"] = len(found) - len(shown)
        if not found:
            reversed_fits = conn.execute(
                f"SELECT COUNT(*) FROM ({_FITS.format(sign='-')} AND c.charge_id = ?)",
                (charge["charge_id"],)).fetchone()[0]
            if reversed_fits:
                charge["opposite_sign_count"] = reversed_fits
    return {"charges": charges}


# --- match ----------------------------------------------------------------------------------

def _check_pair(conn: sqlite3.Connection, charge_id: int, txn_id: int) -> tuple:
    """The stored charge and transaction of a possible match; refuses a pair that can never
    match (018's insert guard enforces the same)."""
    charge = _recorded(conn, charge_id)
    txn = conn.execute("SELECT * FROM txn WHERE txn_id = ?", (txn_id,)).fetchone()
    if txn is None:
        raise ValueError(f"no transaction #{txn_id} - see `pf txn list`")
    taken = conn.execute("SELECT charge_id FROM charge_match WHERE txn_id = ?",
                         (txn_id,)).fetchone()
    if taken is not None:
        raise ValueError(f"transaction #{txn_id} is already matched to charge "
                         f"#{taken['charge_id']}")
    pair = f"charge #{charge_id} and transaction #{txn_id}"
    if charge["currency"] != txn["currency"]:
        raise ValueError(f"{pair} are in different currencies ({charge['currency']}, "
                         f"{txn['currency']})")
    if charge["amount_minor"] * txn["amount_minor"] <= 0:
        raise ValueError(f"{pair} do not have the same sign")
    if charge["account_id"] not in (None, txn["account_id"]):
        raise ValueError(f"{pair} are in different accounts - correct the charge's account "
                         "first if it is wrong (`pf charge update --account`)")
    if conn.execute("SELECT 1 FROM txn_investment WHERE txn_id = ? AND internal = 1",
                    (txn_id,)).fetchone() is not None:
        raise ValueError(f"transaction #{txn_id} is an internal investment row (a buy, a sale "
                         "or a reinvestment), never a purchase")
    return charge, txn


def _match_plan(conn: sqlite3.Connection, charge_id: int, txn_id: int,
                keep: dict[str, str | None]) -> tuple[dict, dict]:
    """What a match would do: the result (without ``status``), and the writes to make."""
    stored, txn = _check_pair(conn, charge_id, txn_id)
    charge, row = _row(conn, charge_id), _txn_rows(conn, [txn_id])[txn_id]
    carried: dict = {}
    conflicts: list[dict] = []
    reasons: list[str] = []
    writes: dict = {"parts": None, "documents": []}
    replaced_category = None

    def decide(detail: str, option: str, ours: object, theirs: object, **extra) -> bool:
        """Report a conflict; True when the owner chose the charge's value."""
        conflicts.append({"detail": detail, **extra, "transaction": theirs, "charge": ours,
                          "keep": keep[option]})
        return keep[option] == "charge"

    if stored["category_id"] is not None and (
            stored["category_id"], "manual") != (txn["category_id"], txn["category_source"]):
        if txn["category_source"] == "manual":
            carry = decide("category", "keep_category", charge["category"], row["category"])
        else:  # none, or a rule's, which is not the owner's own
            carry = True
            if txn["category_id"] not in (None, stored["category_id"]):
                replaced_category = {"category": row["category"], "rule": row["category_rule"]}
        if carry:
            carried["category"] = charge["category"]

    if charge["note"] is not None and charge["note"] != row["note"]:
        if row["note"] is None or decide("note", "keep_note", charge["note"], row["note"]):
            carried["note"] = charge["note"]

    parts = _stored_parts(conn, charge_id)
    if parts and ledger._part_keys(parts) != ledger._stored_part_keys(conn, txn_id):
        if "parts" not in row or decide("parts", "keep_parts", charge["parts"], row["parts"]):
            carried["parts"], writes["parts"] = charge["parts"], parts
        if "parts" in carried or keep["keep_parts"] is None:
            total, cur = sum(p["amount_minor"] for p in parts), txn["currency"]
            if total != txn["amount_minor"]:
                reasons.append(
                    f"the charge's parts sum to {money.format_minor(total, cur)} {cur}, but "
                    f"transaction #{txn_id} posted {money.format_minor(txn['amount_minor'], cur)}"
                    f" {cur} - settle the difference on the charge first (`pf charge split "
                    f"--charge {charge_id} --submission PATH --amount "
                    f"{money.format_minor(txn['amount_minor'], cur)}`)")
            try:
                ledger._split_target(conn, txn_id)
            except ValueError as exc:
                reasons.append(str(exc).removesuffix("; nothing stored"))

    manual = {g["name"] for g in row["tags"] if g["source"] == "manual"}
    new_tags = [name for name in charge["tags"] if name not in manual]
    if new_tags:
        carried["tags"] = new_tags

    have = {d["sha256"]: d["note"] for d in row.get("documents", [])}
    for doc in charge.get("documents", []):
        sha, note = doc["sha256"], doc["note"]
        if sha in have and (note is None or have[sha] == note):
            continue
        replace = have.get(sha) is not None
        if not replace or decide("document_note", "keep_document_notes", note, have[sha],
                                 sha256=sha):
            carried.setdefault("documents", []).append(doc)
            writes["documents"].append((sha, note, replace))

    new_orders = [o for o in charge.get("orders", []) if o not in row.get("orders", [])]
    if new_orders:
        carried["orders"] = new_orders

    options = {"category": "keep_category", "note": "keep_note", "parts": "keep_parts",
               "document_note": "keep_document_notes"}
    asked = {options[c["detail"]] for c in conflicts}
    open_ = [o for o in options.values() if o in asked and keep[o] is None]
    if open_:
        flags = ", ".join("--" + o.replace("_", "-") for o in open_)
        reasons.insert(0, f"transaction #{txn_id} already has its own version of a detail of "
                          f"charge #{charge_id} - say which to keep, transaction or charge, "
                          f"for each of: {flags}")
    idle = [o for o in options.values() if o not in asked and keep[o] is not None]
    if idle:
        flags = ", ".join("--" + o.replace("_", "-") for o in idle)
        reasons.append(f"there is no conflict to choose for: {flags}")
    plan = {
        "charge": charge, "transaction": row,
        "amount_difference_minor": txn["amount_minor"] - stored["amount_minor"],
        "days_after": (date.fromisoformat(txn["posted_on"])
                       - date.fromisoformat(stored["charged_on"])).days,
        "carried": carried, "replaced_category": replaced_category,
        "category_unused": "category" in carried and "parts" in row, "conflicts": conflicts,
        "kept_on_transaction": [c["detail"] for c in conflicts if c["keep"] == "transaction"],
        "refusal": "; ".join(reasons) or None,
    }
    return plan, {**writes, "category_id": stored["category_id"]}


def _apply_match(conn: sqlite3.Connection, charge_id: int, txn_id: int, carried: dict,
                 writes: dict) -> None:
    """Copy the carried details to the transaction and store the match, inside the caller's
    transaction. The transaction's date, amount, currency, description, payee, dedup key and
    owner are never written."""
    now = db.utc_now()
    if "category" in carried:
        conn.execute("UPDATE txn SET category_id = ?, category_source = 'manual', "
                     "category_rule = NULL WHERE txn_id = ?", (writes["category_id"], txn_id))
    if "note" in carried:
        conn.execute("UPDATE txn SET note = ? WHERE txn_id = ?", (carried["note"], txn_id))
    if "parts" in carried:
        ledger._delete_parts(conn, txn_id)
        ledger._insert_parts(conn, txn_id, writes["parts"])
    conn.executemany(
        "INSERT INTO txn_tag (txn_id, tag_id, source, rule, created_at) "
        "VALUES (?, ?, 'manual', NULL, ?) "
        "ON CONFLICT(txn_id, tag_id) DO UPDATE SET source = 'manual', rule = NULL",
        [(txn_id, tags.tag_id(conn, name), now) for name in carried.get("tags", [])])
    for sha, note, replace in writes["documents"]:
        if replace:  # a stored note is never updated (017): delete it, then add the other one
            conn.execute("DELETE FROM txn_document_note WHERE external_ref_id = ?",
                         (ledger._document_ref(conn, txn_id, sha)["external_ref_id"],))
        ledger._store_document(conn, txn_id, sha, note)
    conn.executemany(
        "INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, ref_value, "
        "created_at) VALUES ('txn', ?, ?, ?, ?, ?)",
        [(txn_id, ledger.ORDER_SYSTEM, o["source"], o["order"], now)
         for o in carried.get("orders", [])])
    conn.execute("INSERT INTO charge_match (charge_id, txn_id, created_at) VALUES (?, ?, ?)",
                 (charge_id, txn_id, now))


def match_charge(conn: sqlite3.Connection, *, charge_id: int, txn_id: int,
                 keep_category: str | None = None, keep_note: str | None = None,
                 keep_parts: str | None = None, keep_document_notes: str | None = None,
                 dry_run: bool = False) -> dict:
    """Match a recorded charge to the transaction the owner confirmed: its details are copied to
    the transaction and the charge becomes ``posted``. Nothing here can tell whether the pair is
    right.

    The transaction's date, amount, currency, description, payee, dedup key and owner never
    change. A category a rule set is replaced by the charge's own (``replaced_category`` names
    it); a category set by hand, a note, parts or a document note that differs is a conflict,
    and each needs its ``keep_*`` choice (``transaction`` or ``charge``;
    ``keep_document_notes`` covers every such document). Tags, documents and orders are added.
    Parts are carried only when they sum to the posted amount.

    Returns ``status`` (``dry_run`` | ``matched``), ``charge``, ``transaction``,
    ``amount_difference_minor`` (posted minus recorded), ``days_after``, ``carried`` (detail to
    value), ``replaced_category`` (``category`` and ``rule``, or None), ``category_unused`` (True
    when a category is carried to a transaction that was already split: reports use its parts, so
    it changes no figure), ``conflicts`` (``detail``, both values and the choice ``keep``),
    ``kept_on_transaction`` and, on a dry run only, ``refusal`` (why a real run would refuse, or
    None). A pair that can never match (unknown, already matched, or another currency, sign or
    account, or an internal investment row) raises ``ValueError`` on a dry run too. The plan is
    recomputed inside the write.
    """
    db.require_migrated(conn)
    nothing = " - nothing changed"
    keep = {"keep_category": keep_category, "keep_note": keep_note, "keep_parts": keep_parts,
            "keep_document_notes": keep_document_notes}
    with _refusals(nothing):
        charge_id = _charge_id(charge_id)
        txn_id = ledger._bounded_int(txn_id, "txn id", 1, ledger.MAX_SQLITE_INT)
        for option, choice in keep.items():
            if choice is not None and choice not in KEEP:
                raise ValueError(f"--{option.replace('_', '-')} must be transaction or charge")
        if dry_run:
            return {"status": "dry_run", **_match_plan(conn, charge_id, txn_id, keep)[0]}
    with _writing(conn, nothing):
        plan, writes = _match_plan(conn, charge_id, txn_id, keep)
        refusal = plan.pop("refusal")
        if refusal is not None:
            raise ValueError(refusal)
        _apply_match(conn, charge_id, txn_id, plan["carried"], writes)
        plan.update(charge=_row(conn, charge_id), transaction=_txn_rows(conn, [txn_id])[txn_id])
    return {"status": "matched", **plan}


# --- unmatch and remove ---------------------------------------------------------------------

def _still_there(conn: sqlite3.Connection, charge_id: int, txn_id: int) -> dict:
    """The charge's details the transaction holds now, whoever put them there."""
    charge, row = _row(conn, charge_id), _txn_rows(conn, [txn_id])[txn_id]
    names = {g["name"] for g in row["tags"]}
    shas = {d["sha256"] for d in row.get("documents", [])}
    parts = _part_keys(conn, charge_id)
    found = {
        "category": charge["category"] if charge["category"] == row["category"] else None,
        "note": charge["note"] if charge["note"] == row["note"] else None,
        "parts": (charge.get("parts") if parts
                  and parts == ledger._stored_part_keys(conn, txn_id) else None),
        "tags": [n for n in charge["tags"] if n in names],
        "documents": [d for d in charge.get("documents", []) if d["sha256"] in shas],
        "orders": [o for o in charge.get("orders", []) if o in row.get("orders", [])],
    }
    return {k: v for k, v in found.items() if v}


def unmatch_charge(conn: sqlite3.Connection, *, charge_id: int, dry_run: bool = False) -> dict:
    """Undo a wrong match: the charge is recorded again, with its details. CLI only.

    Only the match is deleted; the transaction keeps what was carried to it, and a rule's
    category the match replaced is not put back. Returns ``status`` (``dry_run`` |
    ``unmatched``), ``charge``, ``txn_id`` and ``still_on_transaction``: the charge's details the
    transaction holds. It cannot tell which of them were there before the match.
    """
    db.require_migrated(conn)
    nothing = " - nothing changed"

    def plan() -> dict:
        txn_id = _stored(conn, charge_id)["txn_id"]
        if txn_id is None:
            raise ValueError(f"charge #{charge_id} is not matched to a transaction")
        return {"charge": _row(conn, charge_id), "txn_id": txn_id,
                "still_on_transaction": _still_there(conn, charge_id, txn_id)}

    with _refusals(nothing):
        charge_id = _charge_id(charge_id)
        if dry_run:
            return {"status": "dry_run", **plan()}
    with _writing(conn, nothing):
        result = plan()
        conn.execute("DELETE FROM charge_match WHERE charge_id = ?", (charge_id,))
        result["charge"] = _row(conn, charge_id)
    return {"status": "unmatched", **result}


def remove_charge(conn: sqlite3.Connection, *, charge_id: int) -> dict:
    """Delete a recorded charge with its tags, parts and references. CLI only; takes no
    snapshot. Returns the whole removed row, so it can be entered again. A posted charge is
    refused."""
    db.require_migrated(conn)
    nothing = " - nothing removed"
    with _refusals(nothing):
        charge_id = _charge_id(charge_id)
    with _writing(conn, nothing):
        _recorded(conn, charge_id)
        row = _row(conn, charge_id)
        _delete_parts(conn, charge_id)
        conn.execute("DELETE FROM charge_tag WHERE charge_id = ?", (charge_id,))
        # 018's delete trigger removes the charge's references and their notes with it.
        conn.execute("DELETE FROM charge WHERE charge_id = ?", (charge_id,))
    return row

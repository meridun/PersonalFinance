"""Accounts and their institutions. Shared by the CLI and the MCP wrapper."""

from __future__ import annotations

import re
import sqlite3
from datetime import date

from . import db
from .text import sanitize_text

ACCOUNT_TYPES = (
    "checking", "savings", "credit_card", "investment", "retirement", "loan", "cash", "other",
)

_CURRENCY_RE = re.compile(r"[A-Z]{3}")


def clean_name(value: str, what: str) -> str:
    """``value`` trimmed; ``ValueError`` when nothing is left or it holds unsafe characters.

    Unsafe means control, format (bidi, zero-width), surrogate, private-use or unassigned
    characters (:func:`text.sanitize_text`), which could disguise a name in a terminal.
    """
    cleaned = (value or "").strip()
    if not cleaned:
        raise ValueError(f"{what} must not be blank")
    if sanitize_text(cleaned) != cleaned:
        raise ValueError(f"{what} must not contain control, format (e.g. bidi or zero-width) "
                         "or unassigned characters")
    return cleaned


def clean_currency(value: str) -> str:
    """Upper-cased ISO 4217-shaped code; ``ValueError`` unless exactly three letters."""
    code = (value or "").strip().upper()
    if not _CURRENCY_RE.fullmatch(code):
        raise ValueError(f"currency must be three letters (ISO 4217, e.g. USD), got {value!r}")
    return code


def clean_date(value: str | None, what: str) -> str | None:
    """A real calendar date as ``YYYY-MM-DD``, or None; ``ValueError`` otherwise."""
    if value is None:
        return None
    try:
        ok = date.fromisoformat(value).isoformat() == value
    except ValueError:
        ok = False
    if not ok:
        raise ValueError(f"{what} must be a real date as YYYY-MM-DD, got {value!r}")
    return value


def _institution_id(conn: sqlite3.Connection, name: str) -> int:
    """Id of the institution called ``name``, creating it on first use."""
    row = conn.execute(
        "SELECT institution_id FROM institution WHERE name = ?", (name,)
    ).fetchone()
    if row is not None:
        return row["institution_id"]
    cur = conn.execute(
        "INSERT INTO institution (name, created_at) VALUES (?, ?)", (name, db.utc_now())
    )
    return cur.lastrowid


def add_account(
    conn: sqlite3.Connection,
    *,
    name: str,
    type: str,
    institution: str | None = None,
    currency: str = "USD",
    opened_on: str | None = None,
    closed_on: str | None = None,
) -> dict:
    """Insert one account; raises ``ValueError`` on a rule the schema would reject."""
    db.require_migrated(conn)
    name = clean_name(name, "account name")
    if institution is not None:
        institution = clean_name(institution, "institution name")
    if type not in ACCOUNT_TYPES:
        raise ValueError(f"unknown account type {type!r} - one of: {', '.join(ACCOUNT_TYPES)}")
    currency = clean_currency(currency)
    opened_on = clean_date(opened_on, "opened date")
    closed_on = clean_date(closed_on, "closed date")
    if opened_on and closed_on and closed_on < opened_on:
        raise ValueError("closed date is before opened date")
    try:
        with conn:
            institution_id = _institution_id(conn, institution) if institution else None
            cur = conn.execute(
                "INSERT INTO account (institution_id, name, type, currency, opened_on, "
                "closed_on, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (institution_id, name, type, currency, opened_on, closed_on, db.utc_now()),
            )
    except sqlite3.IntegrityError as exc:
        if "UNIQUE" in str(exc):
            raise ValueError(f"an account named {name!r} already exists") from exc
        raise ValueError(f"account rejected by the schema: {exc}") from exc
    return get_account(conn, cur.lastrowid)


def get_account(conn: sqlite3.Connection, account_id: int) -> dict:
    row = conn.execute(_SELECT + " WHERE a.account_id = ?", (account_id,)).fetchone()
    return dict(row)


def list_accounts(conn: sqlite3.Connection) -> list[dict]:
    db.require_migrated(conn)
    return [dict(row) for row in conn.execute(_SELECT + " ORDER BY a.name").fetchall()]


_SELECT = (
    "SELECT a.account_id, a.name, a.type, a.currency, i.name AS institution, "
    "a.opened_on, a.closed_on FROM account a "
    "LEFT JOIN institution i ON i.institution_id = a.institution_id"
)

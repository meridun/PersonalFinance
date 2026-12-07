"""Accounts, their owners (and owner history) and their institutions. Shared by the CLI and
the MCP wrapper."""

from __future__ import annotations

import re
import sqlite3
from datetime import date

from . import db
from .text import sanitize_text

ACCOUNT_TYPES = (
    "checking", "savings", "credit_card", "investment", "retirement", "loan", "cash", "other",
)

# Each type's group in the net-worth report when the account has none of its own.
DEFAULT_GROUPS: dict[str, str] = {
    "checking": "liquid", "savings": "liquid", "cash": "liquid",
    "investment": "investment", "retirement": "retirement",
    "credit_card": "debt", "loan": "debt", "other": "other",
}
# The default group of a valuation-only account (a house, a car), whatever its type.
VALUATION_GROUP = "property"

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


_OWNER_HINT = "see `pf owner list`; owners are created only with `pf owner add`"


def owner_id(conn: sqlite3.Connection, name: str) -> int:
    """Id of the existing owner called ``name``; ``ValueError`` if there is none.

    Never creates an owner, so a typo cannot silently start a new one.
    """
    name = clean_name(name, "owner name")
    row = conn.execute("SELECT owner_id FROM owner WHERE name = ?", (name,)).fetchone()
    if row is None:
        raise ValueError(f"no owner named {name!r} - {_OWNER_HINT}")
    return row["owner_id"]


def _default_owner_id(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT owner_id FROM owner WHERE is_default = 1").fetchone()
    if row is None:
        raise ValueError(f"there is no default owner - pass an owner explicitly ({_OWNER_HINT})")
    return row["owner_id"]


def _account_id(conn: sqlite3.Connection, name: str) -> int:
    """Id of the existing account called ``name``; ``ValueError`` if there is none."""
    name = clean_name(name, "account name")
    row = conn.execute("SELECT account_id FROM account WHERE name = ?", (name,)).fetchone()
    if row is None:
        raise ValueError(f"no account named {name!r} - see `pf account list`")
    return row["account_id"]


def add_owner(conn: sqlite3.Connection, *, name: str) -> dict:
    """Insert one (non-default) owner; ``ValueError`` on a blank, unsafe or taken name."""
    db.require_migrated(conn)
    name = clean_name(name, "owner name")
    try:
        with conn:
            cur = conn.execute(
                "INSERT INTO owner (name, created_at) VALUES (?, ?)", (name, db.utc_now())
            )
    except sqlite3.IntegrityError as exc:
        if "UNIQUE" in str(exc):
            raise ValueError(f"an owner named {name!r} already exists") from exc
        raise ValueError(f"owner rejected by the schema: {exc}") from exc
    return _get_owner(conn, cur.lastrowid)


def rename_owner(conn: sqlite3.Connection, *, name: str, to: str) -> dict:
    """Rename the existing owner ``name`` to ``to``; ``ValueError`` if ``to`` is taken."""
    db.require_migrated(conn)
    oid = owner_id(conn, name)
    to = clean_name(to, "new owner name")
    try:
        with conn:
            conn.execute("UPDATE owner SET name = ? WHERE owner_id = ?", (to, oid))
    except sqlite3.IntegrityError as exc:
        if "UNIQUE" in str(exc):
            raise ValueError(f"an owner named {to!r} already exists") from exc
        raise ValueError(f"owner rejected by the schema: {exc}") from exc
    return _get_owner(conn, oid)


def list_owners(conn: sqlite3.Connection) -> list[dict]:
    """Owners by name: ``owner_id``, ``name``, ``is_default`` (bool) and ``account_count``."""
    db.require_migrated(conn)
    return [_owner_row(row) for row in conn.execute(_OWNER_SELECT + " ORDER BY o.name")]


def _get_owner(conn: sqlite3.Connection, oid: int) -> dict:
    return _owner_row(conn.execute(_OWNER_SELECT + " WHERE o.owner_id = ?", (oid,)).fetchone())


def _owner_row(row: sqlite3.Row) -> dict:
    owner = dict(row)
    owner["is_default"] = bool(owner["is_default"])
    return owner


_OWNER_SELECT = (
    "SELECT o.owner_id, o.name, o.is_default, "
    "(SELECT COUNT(*) FROM account a WHERE a.owner_id = o.owner_id) AS account_count "
    "FROM owner o"
)


# effective_from of every account's initial owner period: "from the beginning" (003).
BEGINNING = "0001-01-01"


def _period_owner(conn: sqlite3.Connection, aid: int, where: str, on: str, order: str):
    """Owner id of the account's first period (by ``order``) matching ``where``, or None."""
    row = conn.execute(
        f"SELECT owner_id FROM account_owner_period WHERE account_id = ? AND {where} "
        f"ORDER BY effective_from {order} LIMIT 1", (aid, on)).fetchone()
    return None if row is None else row["owner_id"]


def set_account_owner(
    conn: sqlite3.Connection, *, account: str, owner: str, effective_from: str | None = None,
    from_beginning: bool = False,
) -> dict:
    """Record that the existing ``account`` belongs to the existing ``owner``.

    With ``effective_from`` (a date after the beginning, not in the future) the owner applies
    from that date on: a new owner period, or a new owner for the period that starts on exactly
    that date. With ``from_beginning`` the initial period gets the owner. With neither the
    owner applies to the whole history, which is allowed only while the account has just its
    initial period. Refused as no-ops: the owner already in effect on that date, and an owner
    equal to the previous or next period's (a redundant boundary). Returns the account (its
    ``owner`` is the current owner) plus ``set_owner`` and ``effective_from`` (None for the
    initial period).
    """
    db.require_migrated(conn)
    aid = _account_id(conn, account)
    oid = owner_id(conn, owner)
    effective_from = clean_date(effective_from, "--from date")
    if effective_from is not None and from_beginning:
        raise ValueError("pass either --from or --from-beginning, not both")
    if effective_from is not None:
        if effective_from <= BEGINNING:
            raise ValueError(f"--from date {effective_from} is not after the beginning - use "
                             "--from-beginning to change the initial owner")
        if effective_from > date.today().isoformat():
            raise ValueError(f"--from date {effective_from} is in the future")
        on = effective_from
    else:
        on = BEGINNING
        periods = conn.execute("SELECT COUNT(*) FROM account_owner_period WHERE account_id = ?",
                               (aid,)).fetchone()[0]
        if periods > 1 and not from_beginning:
            raise ValueError(
                f"account {clean_name(account, 'account name')!r} has changed owner before - "
                "pass --from YYYY-MM-DD, or --from-beginning to change only the initial owner, "
                "or see `pf account owner-history`")
    when = "from the beginning" if on == BEGINNING else f"on {on}"
    if _period_owner(conn, aid, "effective_from <= ?", on, "DESC") == oid:
        raise ValueError(f"the account already belongs to that owner {when}")
    if _period_owner(conn, aid, "effective_from < ?", on, "DESC") == oid:
        raise ValueError(f"the account already belongs to that owner before {on} - to undo "
                         f"the owner change on {on}, use `pf account unset-owner-change`")
    following = conn.execute(
        "SELECT owner_id, effective_from FROM account_owner_period WHERE account_id = ? "
        "AND effective_from > ? ORDER BY effective_from LIMIT 1", (aid, on)).fetchone()
    if following is not None and following["owner_id"] == oid:
        raise ValueError(f"the account already changes to that owner on "
                         f"{following['effective_from']} - remove that change first with "
                         f"`pf account unset-owner-change --from {following['effective_from']}`")
    with conn:
        cur = conn.execute(
            "UPDATE account_owner_period SET owner_id = ? "
            "WHERE account_id = ? AND effective_from = ?", (oid, aid, on))
        if cur.rowcount == 0:
            conn.execute(
                "INSERT INTO account_owner_period (account_id, owner_id, effective_from, "
                "created_at) VALUES (?, ?, ?, ?)", (aid, oid, on, db.utc_now()))
    result = get_account(conn, aid)
    result["set_owner"] = _get_owner(conn, oid)["name"]
    result["effective_from"] = None if on == BEGINNING else on
    return result


def owner_history(conn: sqlite3.Connection, *, account: str) -> list[dict]:
    """The account's owner periods in date order: ``effective_from`` (None for the initial
    period, "from the beginning") and ``owner``."""
    db.require_migrated(conn)
    aid = _account_id(conn, account)
    rows = conn.execute(
        "SELECT p.effective_from, o.name AS owner FROM account_owner_period p "
        "JOIN owner o ON o.owner_id = p.owner_id WHERE p.account_id = ? "
        "ORDER BY p.effective_from", (aid,))
    return [{"effective_from": None if r["effective_from"] == BEGINNING else r["effective_from"],
             "owner": r["owner"]} for r in rows]


def unset_owner_change(conn: sqlite3.Connection, *, account: str, effective_from: str) -> dict:
    """Remove the owner change recorded on ``effective_from``; returns the account.

    The initial period cannot be removed (change its owner with ``set_account_owner``). When
    the periods before and after the removed one name the same owner, the later boundary is
    removed too in the same transaction, so no two adjacent periods name the same owner (the
    rule ``set_account_owner`` enforces). The result adds ``removed`` (the requested date) and
    ``merged_boundary`` (the date of the later boundary removed with it, or None).
    """
    db.require_migrated(conn)
    aid = _account_id(conn, account)
    effective_from = clean_date(effective_from, "--from date")
    if effective_from == BEGINNING:
        raise ValueError("the initial owner period cannot be removed - use "
                         "`pf account set-owner` to change it")
    merged_boundary = None
    with conn:
        cur = conn.execute(
            "DELETE FROM account_owner_period WHERE account_id = ? AND effective_from = ?",
            (aid, effective_from))
        if cur.rowcount == 0:
            raise ValueError(f"no owner change on {effective_from} for this account - see "
                             "`pf account owner-history`")
        # Read the neighbours after the DELETE, inside the write transaction.
        previous = _period_owner(conn, aid, "effective_from < ?", effective_from, "DESC")
        following = conn.execute(
            "SELECT owner_id, effective_from FROM account_owner_period WHERE account_id = ? "
            "AND effective_from > ? ORDER BY effective_from LIMIT 1",
            (aid, effective_from)).fetchone()
        if following is not None and following["owner_id"] == previous:
            merged_boundary = following["effective_from"]
            conn.execute(
                "DELETE FROM account_owner_period WHERE account_id = ? AND effective_from = ?",
                (aid, merged_boundary))
    result = get_account(conn, aid)
    result["removed"] = effective_from
    result["merged_boundary"] = merged_boundary
    return result


def add_account(
    conn: sqlite3.Connection,
    *,
    name: str,
    type: str,
    owner: str | None = None,
    institution: str | None = None,
    currency: str = "USD",
    opened_on: str | None = None,
    closed_on: str | None = None,
    group: str | None = None,
    valuation_only: bool = False,
) -> dict:
    """Insert one account; raises ``ValueError`` on a rule the schema would reject.

    ``owner`` names an existing owner; None means the default owner. ``group`` is the
    account's net-worth group (None: its default, :func:`effective_group`);
    ``valuation_only`` (a bool) makes an account that holds no transactions, only manual and
    backfill balances (010_account_group).
    """
    db.require_migrated(conn)
    name = clean_name(name, "account name")
    if group is not None:
        group = clean_group(group)
    if not isinstance(valuation_only, bool):
        raise ValueError("valuation_only must be true or false")
    oid = owner_id(conn, owner) if owner is not None else _default_owner_id(conn)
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
                "INSERT INTO account (institution_id, owner_id, name, type, currency, "
                "opened_on, closed_on, account_group, valuation_only, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (institution_id, oid, name, type, currency, opened_on, closed_on, group,
                 1 if valuation_only else 0, db.utc_now()),
            )
    except sqlite3.IntegrityError as exc:
        if "UNIQUE" in str(exc):
            raise ValueError(f"an account named {name!r} already exists") from exc
        raise ValueError(f"account rejected by the schema: {exc}") from exc
    return get_account(conn, cur.lastrowid)


def effective_group(type: str, account_group: str | None, valuation_only: bool) -> str:
    """The account's group in the net-worth report: its stored group when set, else
    ``property`` for a valuation-only account, else its type's default (:data:`DEFAULT_GROUPS`)."""
    if account_group is not None:
        return account_group
    if valuation_only:
        return VALUATION_GROUP
    return DEFAULT_GROUPS.get(type, "other")


def clean_group(value: str) -> str:
    """A group name trimmed; ``ValueError`` when blank or unsafe (as :func:`clean_name`)."""
    return clean_name(value, "account group")


def set_account_group(conn: sqlite3.Connection, *, account: str, group: str | None) -> dict:
    """Set the existing ``account``'s group, or clear it with ``group=None`` (its default
    group applies again). Returns the account."""
    db.require_migrated(conn)
    aid = _account_id(conn, account)
    if group is not None:
        group = clean_group(group)
    with conn:
        conn.execute("UPDATE account SET account_group = ? WHERE account_id = ?", (group, aid))
    return get_account(conn, aid)


def rename_account(conn: sqlite3.Connection, *, account: str, name: str) -> dict:
    """Rename the existing ``account`` to ``name``; returns the account.

    Every reference to an account is by id, so its history (transactions, balances, bindings,
    transfer links, owner periods) follows it, and the old name is free for reuse.
    ``ValueError`` when ``name`` is blank, unsafe, taken or already the account's name.
    """
    db.require_migrated(conn)
    aid = _account_id(conn, account)
    name = clean_name(name, "new account name")
    current = conn.execute("SELECT name FROM account WHERE account_id = ?", (aid,)).fetchone()
    if current["name"] == name:
        raise ValueError(f"the account is already named {name!r}")
    try:
        with conn:
            conn.execute("UPDATE account SET name = ? WHERE account_id = ?", (name, aid))
    except sqlite3.IntegrityError as exc:
        if "UNIQUE" in str(exc):
            raise ValueError(f"an account named {name!r} already exists") from exc
        raise ValueError(f"account rejected by the schema: {exc}") from exc
    return get_account(conn, aid)


def set_account_dates(conn: sqlite3.Connection, *, account: str, opened_on: str | None = None,
                      closed_on: str | None = None, reopen: bool = False) -> dict:
    """Set the existing ``account``'s opened and/or closed date, or clear the closed date with
    ``reopen``; returns the account.

    Refused with nothing written (``ValueError``): no change given, ``closed_on`` with
    ``reopen``, a bad date, a closed date before the opened date, a closed date before the
    account's latest transaction or latest balance, an opened date after its earliest
    transaction. Only the dates being set are judged against transactions and balances; those
    checks read after the write, inside the same write transaction, so a concurrent import
    cannot slip between check and write. The schema's CHECK backs the opened/closed order.
    """
    db.require_migrated(conn)
    aid = _account_id(conn, account)
    if not isinstance(reopen, bool):
        raise ValueError("reopen must be true or false")
    if opened_on is None and closed_on is None and not reopen:
        raise ValueError("pass --opened, --closed or --reopen")
    if closed_on is not None and reopen:
        raise ValueError("pass either --closed or --reopen, not both")
    opened_on = clean_date(opened_on, "opened date")
    closed_on = clean_date(closed_on, "closed date")
    stored = conn.execute("SELECT opened_on, closed_on FROM account WHERE account_id = ?",
                          (aid,)).fetchone()
    new_opened = opened_on if opened_on is not None else stored["opened_on"]
    new_closed = None if reopen else (closed_on if closed_on is not None
                                      else stored["closed_on"])
    if new_opened is not None and new_closed is not None and new_closed < new_opened:
        raise ValueError(f"closed date {new_closed} is before the opened date {new_opened}")
    try:
        with conn:
            if reopen:
                conn.execute("UPDATE account SET opened_on = COALESCE(?, opened_on), "
                             "closed_on = NULL WHERE account_id = ?", (opened_on, aid))
            else:
                conn.execute("UPDATE account SET opened_on = COALESCE(?, opened_on), "
                             "closed_on = COALESCE(?, closed_on) WHERE account_id = ?",
                             (opened_on, closed_on, aid))
            _check_account_dates(conn, aid, opened_on, closed_on)
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"account rejected by the schema: {exc}") from exc
    return get_account(conn, aid)


def _check_account_dates(conn: sqlite3.Connection, aid: int, opened_on: str | None,
                         closed_on: str | None) -> None:
    """``ValueError`` when the dates being set conflict with the account's transactions or
    (for a closed date) its balances. Called inside the write transaction, after the write."""
    row = conn.execute("SELECT MIN(posted_on) AS first, MAX(posted_on) AS last FROM txn "
                       "WHERE account_id = ?", (aid,)).fetchone()
    if closed_on is not None and row["last"] is not None and closed_on < row["last"]:
        raise ValueError(f"closed date {closed_on} is before the account's latest "
                         f"transaction on {row['last']}")
    if opened_on is not None and row["first"] is not None and opened_on > row["first"]:
        raise ValueError(f"opened date {opened_on} is after the account's earliest "
                         f"transaction on {row['first']}")
    if closed_on is not None:
        latest = conn.execute("SELECT MAX(as_of) FROM balance_snapshot WHERE account_id = ?",
                              (aid,)).fetchone()[0]
        if latest is not None and closed_on < latest:
            raise ValueError(f"closed date {closed_on} is before the account's latest "
                             f"balance on {latest}")


def get_account(conn: sqlite3.Connection, account_id: int) -> dict:
    row = conn.execute(_SELECT + " WHERE a.account_id = ?", (account_id,)).fetchone()
    return _account_row(row)


def _account_row(row: sqlite3.Row) -> dict:
    """An account as a dict: the stored ``account_group`` (None: the default),
    ``valuation_only`` as a bool, and ``group`` (the effective group)."""
    account = dict(row)
    account["valuation_only"] = bool(account["valuation_only"])
    account["group"] = effective_group(account["type"], account["account_group"],
                                       account["valuation_only"])
    return account


def list_accounts(conn: sqlite3.Connection, *, owner: str | None = None) -> list[dict]:
    """Accounts by name; ``owner`` (an existing owner's name) keeps only the accounts that
    owner holds now (the current owner, ``account.owner_id``)."""
    db.require_migrated(conn)
    if owner is None:
        rows = conn.execute(_SELECT + " ORDER BY a.name")
    else:
        rows = conn.execute(_SELECT + " WHERE a.owner_id = ? ORDER BY a.name",
                            (owner_id(conn, owner),))
    return [_account_row(row) for row in rows.fetchall()]


_SELECT = (
    "SELECT a.account_id, a.name, o.name AS owner, a.type, a.currency, "
    "i.name AS institution, a.opened_on, a.closed_on, a.account_group, a.valuation_only "
    "FROM account a "
    "JOIN owner o ON o.owner_id = a.owner_id "
    "LEFT JOIN institution i ON i.institution_id = a.institution_id"
)

"""Categorization rules: the owner's private TOML file, validated whole, applied first-match-wins.

The file lives outside this repository (``--rules-file`` / ``PF_RULES_FILE`` /
``[paths].rules_file``) and holds an ordered array of tables::

    [[rule]]
    label = "coffee"           # required, unique in the file; stored as the provenance
    match = "corner coffee"    # required; case-insensitive substring of payee or description,
                               # exactly as written (leading/trailing spaces count)
    category = "Food:Coffee"   # required; an existing category path
    account = "Checking"       # optional: only this account
    owner = "Alex"             # optional: only transactions whose derived owner is this
    direction = "out"          # optional: "in" (amount > 0) or "out" (amount < 0)
    min_amount = "20.00"       # optional: only when abs(amount) >= this (inclusive)
    max_amount = 100           # optional: only when abs(amount) < this (exclusive)

Amount bounds are major units, a TOML string or integer (never a float), parsed exactly by
:func:`money.parse_scaled` at :data:`AMOUNT_SCALE` and compared as integers.

The whole file is validated before anything is applied; an error names the rule by position
and label and never echoes unsanitised text. The FIRST matching rule wins. Rule-assigned
categories (``category_source = 'rule'``) are derived: re-applying the rules updates them when
another rule now wins and clears them when none matches. Manual categories are never touched.
"""

from __future__ import annotations

import os
import sqlite3
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path

from . import accounts, categories, db, money
from .text import sanitize_text

TEXT_KEYS = ("label", "match", "category", "account", "owner", "direction")
AMOUNT_KEYS = ("min_amount", "max_amount")
RULE_KEYS = TEXT_KEYS + AMOUNT_KEYS
REQUIRED_KEYS = ("label", "match", "category")
DIRECTIONS = ("in", "out")
MAX_RULES_BYTES = 1024 * 1024
# Amount bounds are held in units of 10**-AMOUNT_SCALE of a major unit: the most decimal
# places any supported currency has, so a bound compares exactly with any account's amounts.
AMOUNT_SCALE = max(money.DEFAULT_EXPONENT, *money.CURRENCY_EXPONENTS.values())


class RulesError(ValueError):
    """The rules file is missing, unreadable or invalid; nothing was applied."""


@dataclass(frozen=True)
class Rule:
    position: int
    label: str
    needle: str  # the casefolded match text
    category_id: int
    account_id: int | None = None
    owner_id: int | None = None
    direction: str | None = None
    min_amount: int | None = None  # in 10**-AMOUNT_SCALE major units, inclusive
    max_amount: int | None = None  # in 10**-AMOUNT_SCALE major units, exclusive


def _keys(names) -> str:
    return ", ".join(repr(sanitize_text(str(n))) for n in sorted(names, key=str))


def load_rules(conn: sqlite3.Connection, path: str | Path) -> list[Rule]:
    """Every rule in the file at ``path``, validated against the database; else RulesError."""
    path = Path(path)
    where = f"rules file {sanitize_text(str(path))}"
    try:
        # stat never opens the path, so it cannot block on a device (CON, a FIFO, ...).
        info = os.stat(path)
    except FileNotFoundError:
        raise RulesError(f"{where} not found") from None
    except (OSError, ValueError) as exc:  # ValueError: e.g. an embedded NUL
        reason = getattr(exc, "strerror", None) or sanitize_text(str(exc))
        raise RulesError(f"cannot read {where}: {reason}") from None
    if not stat.S_ISREG(info.st_mode):
        raise RulesError(f"{where} is not a regular file")
    try:
        with path.open("rb") as fh:
            data = fh.read(MAX_RULES_BYTES + 1)
    except OSError as exc:
        raise RulesError(f"cannot read {where}: {exc.strerror or exc}") from None
    if len(data) > MAX_RULES_BYTES:
        raise RulesError(f"{where} is larger than {MAX_RULES_BYTES // (1024 * 1024)} MB")
    try:
        text = data.decode("utf-8-sig")  # a leading UTF-8 BOM is accepted
    except UnicodeDecodeError:
        raise RulesError(f"{where} is not UTF-8 text") from None
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise RulesError(f"{where} is not valid TOML: {sanitize_text(str(exc))}") from None
    except RecursionError:
        raise RulesError(f"{where} is not valid TOML: nested too deeply") from None
    except Exception as exc:  # any other failure of the parser on hostile input
        raise RulesError(f"{where} could not be parsed as TOML "
                         f"({type(exc).__name__})") from None
    unknown = set(doc) - {"rule"}
    if unknown:
        raise RulesError(f"{where}: unknown top-level key(s) {_keys(unknown)} - the file holds "
                         "only [[rule]] tables")
    entries = doc.get("rule", [])
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise RulesError(f"{where}: 'rule' must be an array of tables ([[rule]])")
    rules: list[Rule] = []
    seen: dict[str, int] = {}
    for position, entry in enumerate(entries, start=1):
        rules.append(_rule(conn, where, position, entry, seen))
    return rules


def _rule(conn: sqlite3.Connection, where: str, position: int, entry: dict,
          seen: dict[str, int]) -> Rule:
    label = entry.get("label")
    shown = f"rule {position}"
    if isinstance(label, str) and label.strip():
        shown += f" ({sanitize_text(label.strip())!r})"

    def fail(problem: str) -> RulesError:
        return RulesError(f"{where}: {shown}: {problem}")

    unknown = set(entry) - set(RULE_KEYS)
    if unknown:
        raise fail(f"unknown key(s) {_keys(unknown)} - allowed: {', '.join(RULE_KEYS)}")
    for key in REQUIRED_KEYS:
        if key not in entry:
            raise fail(f"missing required key {key!r}")
    for key in TEXT_KEYS:
        if key not in entry:
            continue
        if not isinstance(entry[key], str):
            raise fail(f"{key!r} must be a string")
        if not entry[key].strip():
            raise fail(f"{key!r} must not be empty")
    try:
        label = accounts.clean_name(entry["label"], "the label")
    except ValueError as exc:
        raise fail(str(exc)) from None
    match = entry["match"]  # used exactly as written: surrounding spaces are significant
    if sanitize_text(match) != match:
        raise fail("the match text must not contain control, format (e.g. bidi or zero-width) "
                   "or unassigned characters")
    if label in seen:
        raise fail(f"duplicate label (rule {seen[label]} has it too)")
    seen[label] = position
    direction = entry.get("direction")
    if direction is not None and direction not in DIRECTIONS:
        raise fail("'direction' must be \"in\" or \"out\"")
    bounds = {}
    for key in AMOUNT_KEYS:
        if key in entry:
            try:
                bounds[key] = _amount(entry[key])
            except ValueError as exc:
                raise fail(f"{key!r} {exc}") from None
    if bounds.get("max_amount") == 0:
        raise fail("'max_amount' must be greater than 0 (nothing is below 0)")
    if len(bounds) == 2 and bounds["min_amount"] >= bounds["max_amount"]:
        raise fail("'min_amount' must be less than 'max_amount'")
    try:
        category_id = categories.category_id(conn, entry["category"])
        account_id = (accounts._account_id(conn, entry["account"])
                      if "account" in entry else None)
        owner_id = accounts.owner_id(conn, entry["owner"]) if "owner" in entry else None
    except ValueError as exc:
        raise fail(str(exc)) from None
    return Rule(position, label, match.casefold(), category_id, account_id, owner_id,
                direction, bounds.get("min_amount"), bounds.get("max_amount"))


def _amount(value) -> int:
    """A bound (TOML string or integer, major units) in 10**-AMOUNT_SCALE units; else
    ValueError with a message that never echoes the value."""
    if isinstance(value, float):
        raise ValueError("must be a string such as \"20.00\" or an integer, not a TOML float "
                         "(floats are inexact)")
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(f"must be a string such as \"20.00\" or an integer, not "
                         f"{type(value).__name__}")
    text = str(value)
    if text.strip().startswith("-"):
        raise ValueError("must not be negative")
    try:
        return money.parse_scaled(text, AMOUNT_SCALE, "a rule amount")
    except money.MoneyError as exc:
        raise ValueError(f"is invalid: {sanitize_text(str(exc))}") from None


def first_match(rules: list[Rule], row) -> Rule | None:
    """The first rule matching ``row`` (txn_id, account_id, owner_id, amount_minor, currency,
    payee, description), or None."""
    texts = [(row["payee"] or "").casefold(), (row["description"] or "").casefold()]
    amount = row["amount_minor"]
    size = None  # abs(amount) in 10**-AMOUNT_SCALE major units, computed when first needed
    for rule in rules:
        if rule.min_amount is not None or rule.max_amount is not None:
            if size is None:
                size = abs(amount) * 10 ** (AMOUNT_SCALE - money.exponent(row["currency"]))
            if rule.min_amount is not None and size < rule.min_amount:
                continue
            if rule.max_amount is not None and size >= rule.max_amount:
                continue
        if rule.account_id is not None and row["account_id"] != rule.account_id:
            continue
        if rule.owner_id is not None and row["owner_id"] != rule.owner_id:
            continue
        if rule.direction == "in" and not amount > 0:
            continue
        if rule.direction == "out" and not amount < 0:
            continue
        if any(rule.needle in text for text in texts):
            return rule
    return None


_SCOPE_SELECT = (
    "SELECT t.txn_id, t.account_id, tw.owner_id, t.amount_minor, t.currency, t.payee, "
    "t.description, "
    "t.category_id, t.category_source, t.category_rule FROM txn t "
    "JOIN txn_owner tw ON tw.txn_id = t.txn_id"
)


def apply_rules(conn: sqlite3.Connection, rules: list[Rule], where: list[str],
                params: list) -> dict:
    """Re-derive the rule-assigned category of every transaction matching ``where`` (fixed SQL
    fragments, ANDed) inside the caller's transaction; returns ``counts`` and per-rule
    ``rules`` ({label, matched}, in file order).

    ``counts``: ``assigned`` (was uncategorized), ``changed`` (another rule or category now),
    ``cleared`` (no rule matches any more), ``unchanged`` (including rows that stay
    uncategorized), ``manual_skipped`` and ``uncategorized_remaining`` (in scope, after this).
    """
    counts = dict.fromkeys(("assigned", "changed", "cleared", "unchanged", "manual_skipped",
                            "uncategorized_remaining"), 0)
    matched = dict.fromkeys((r.label for r in rules), 0)
    sql = _SCOPE_SELECT + (" WHERE " + " AND ".join(where) if where else "")
    updates = []
    for row in conn.execute(sql, params).fetchall():
        if row["category_source"] == "manual":
            counts["manual_skipped"] += 1
            continue
        rule = first_match(rules, row)
        new = (rule.category_id, rule.label) if rule else None
        old = ((row["category_id"], row["category_rule"])
               if row["category_source"] == "rule" else None)
        if rule:
            matched[rule.label] += 1
        else:
            counts["uncategorized_remaining"] += 1
        if new == old:
            counts["unchanged"] += 1
            continue
        counts["assigned" if old is None else "cleared" if new is None else "changed"] += 1
        updates.append((new[0], "rule", new[1], row["txn_id"]) if new
                       else (None, None, None, row["txn_id"]))
    conn.executemany("UPDATE txn SET category_id = ?, category_source = ?, category_rule = ? "
                     "WHERE txn_id = ?", updates)
    return {"counts": counts,
            "rules": [{"label": r.label, "matched": matched[r.label]} for r in rules]}


def categorize(conn: sqlite3.Connection, *, rules_file: str | Path, dry_run: bool = False,
               account: str | None = None, since: str | None = None,
               until: str | None = None) -> dict:
    """Apply the rules file to every transaction in scope, in one transaction.

    ``account`` is an account name, ``since`` / ``until`` inclusive ISO dates. Returns
    ``status`` (``categorized`` | ``dry_run``), ``rules_file``, ``counts`` and ``rules`` (see
    :func:`apply_rules`). An invalid rules file raises :class:`RulesError` and writes nothing;
    ``dry_run`` computes everything and rolls back.
    """
    db.require_migrated(conn)
    if conn.in_transaction:
        raise db.DbError("categorize needs a connection with no open transaction")
    since = accounts.clean_date(since, "since")
    until = accounts.clean_date(until, "until")
    if since and until and until < since:
        raise ValueError(f"until ({until}) is before since ({since})")
    where, params = [], []
    if account is not None:
        where.append("t.account_id = ?")
        params.append(accounts._account_id(conn, account))
    if since:
        where.append("t.posted_on >= ?")
        params.append(since)
    if until:
        where.append("t.posted_on <= ?")
        params.append(until)
    conn.execute("BEGIN IMMEDIATE")
    try:
        result = apply_rules(conn, load_rules(conn, rules_file), where, params)
        if dry_run:
            conn.rollback()
        else:
            conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return {"status": "dry_run" if dry_run else "categorized",
            "rules_file": str(Path(rules_file)), **result}

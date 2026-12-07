"""Categorization rules: the owner's private TOML file, validated whole. A rule sets a category
(first match wins), tags (every match adds), or both.

The file lives outside this repository (``--rules-file`` / ``PF_RULES_FILE`` /
``[paths].rules_file``) and holds an ordered array of tables::

    [[rule]]
    label = "coffee"           # required, unique in the file; stored as the provenance
    match = "corner coffee"    # optional; case-insensitive substring of payee or description,
                               # exactly as written (leading/trailing spaces count)
    category = "Food:Coffee"   # an existing category path (a rule needs category, tags or both)
    tags = ["reimbursable"]    # optional: existing tag names, added to every matching transaction
    account = "Checking"       # optional: only this account, or ["Checking", "Card"] for any
                               # of them
    owner = "Alex"             # optional: only transactions whose derived owner is this
    direction = "out"          # optional: "in" (amount > 0) or "out" (amount < 0)
    min_amount = "20.00"       # optional: only when abs(amount) >= this (inclusive)
    max_amount = 100           # optional: only when abs(amount) < this (exclusive)

A rule without ``match`` needs at least one of ``account``, ``owner``, ``direction``,
``min_amount`` or ``max_amount``, and then matches whatever the payee and description
(including none).

Amount bounds are major units, a TOML string or integer (never a float), parsed exactly by
:func:`money.parse_scaled` at :data:`AMOUNT_SCALE` and compared as integers.

The whole file is validated before anything is applied; an error names the rule by position
and label and never echoes unsanitised text.

**Categories.** The FIRST matching rule that has a ``category`` wins; a tag-only rule never
blocks a category rule below it. Rule-assigned categories (``category_source = 'rule'``) are
derived: re-applying the rules updates them when another rule now wins and clears them when
none matches. Manual categories are never touched.

**Tags** are additive: EVERY matching rule that has ``tags`` adds them, each tag labelled by the
first rule that supplies it. Rule-sourced tag links (``txn_tag.source = 'rule'``) are derived
the same way: a link no matching rule still produces is removed, a missing one added, a label
updated. Manual tag links are never added over, removed or relabelled. Tags are derived on
manually categorized transactions too: a manual category protects the category, not the tags.
"""

from __future__ import annotations

import os
import sqlite3
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path

from . import accounts, categories, db, money, tags
from .text import sanitize_text

TEXT_KEYS = ("label", "match", "category", "account", "owner", "direction")
AMOUNT_KEYS = ("min_amount", "max_amount")
LIST_KEYS = ("tags",)
RULE_KEYS = TEXT_KEYS + AMOUNT_KEYS + LIST_KEYS
REQUIRED_KEYS = ("label",)
# The non-text conditions: a rule without 'match' needs at least one of these.
CONDITION_KEYS = ("account", "owner", "direction", "min_amount", "max_amount")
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
    needle: str | None  # the casefolded match text, or None for a rule with no text condition
    category_id: int | None
    account_ids: tuple[int, ...] = ()  # any of these accounts; () = no account condition
    owner_id: int | None = None
    direction: str | None = None
    min_amount: int | None = None  # in 10**-AMOUNT_SCALE major units, inclusive
    max_amount: int | None = None  # in 10**-AMOUNT_SCALE major units, exclusive
    tags: tuple[int, ...] = ()  # tag ids, in file order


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
    if "match" not in entry and not any(key in entry for key in CONDITION_KEYS):
        raise fail("missing required key 'match' (a rule without 'match' needs at least one of "
                   "'account', 'owner', 'direction', 'min_amount' or 'max_amount')")
    if "category" not in entry and "tags" not in entry:
        raise fail("missing required key 'category' (a rule needs 'category', 'tags' or both)")
    if "tags" in entry:
        value = entry["tags"]
        if not isinstance(value, list) or not value or not all(
                isinstance(v, str) and v.strip() for v in value):
            raise fail("'tags' must be an array of tag names, such as [\"reimbursable\"]")
    if "account" in entry:
        try:
            account_names = _account_names(entry["account"])
        except ValueError as exc:
            raise fail(str(exc)) from None
    for key in TEXT_KEYS:
        if key not in entry or key == "account":
            continue
        if not isinstance(entry[key], str):
            raise fail(f"{key!r} must be a string")
        if not entry[key].strip():
            raise fail(f"{key!r} must not be empty")
    try:
        label = accounts.clean_name(entry["label"], "the label")
    except ValueError as exc:
        raise fail(str(exc)) from None
    match = entry.get("match")  # used exactly as written: surrounding spaces are significant
    if match is not None and sanitize_text(match) != match:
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
        category_id = (categories.category_id(conn, entry["category"])
                       if "category" in entry else None)
        tag_ids = tuple(tags.tag_ids(conn, entry["tags"], "'tags'")) if "tags" in entry else ()
        account_ids = (tuple(dict.fromkeys(accounts._account_id(conn, name)
                                           for name in account_names))
                       if "account" in entry else ())
        owner_id = accounts.owner_id(conn, entry["owner"]) if "owner" in entry else None
    except ValueError as exc:
        raise fail(str(exc)) from None
    needle = match.casefold() if match is not None else None
    return Rule(position, label, needle, category_id, account_ids, owner_id,
                direction, bounds.get("min_amount"), bounds.get("max_amount"), tag_ids)


def _account_names(value) -> tuple[str, ...]:
    """The account names of a rule's ``account`` (one name or a non-empty array of names); else
    ValueError with a message that never echoes the value."""
    if isinstance(value, str):
        if not value.strip():
            raise ValueError("'account' must not be empty")
        return (value,)
    if isinstance(value, list) and value and all(
            isinstance(v, str) and v.strip() for v in value):
        return tuple(value)
    raise ValueError("'account' must be an account name or an array of account names, such as "
                     "[\"Checking\", \"Card\"]")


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


def matches(rule: Rule, row) -> bool:
    """Whether ``rule`` matches ``row`` (txn_id, account_id, owner_id, amount_minor, currency,
    payee, description). A rule with no ``needle`` matches whatever the payee and description,
    including none."""
    amount = row["amount_minor"]
    if rule.min_amount is not None or rule.max_amount is not None:
        size = abs(amount) * 10 ** (AMOUNT_SCALE - money.exponent(row["currency"]))
        if rule.min_amount is not None and size < rule.min_amount:
            return False
        if rule.max_amount is not None and size >= rule.max_amount:
            return False
    if rule.account_ids and row["account_id"] not in rule.account_ids:
        return False
    if rule.owner_id is not None and row["owner_id"] != rule.owner_id:
        return False
    if rule.direction == "in" and not amount > 0:
        return False
    if rule.direction == "out" and not amount < 0:
        return False
    if rule.needle is None:
        return True
    texts = ((row["payee"] or "").casefold(), (row["description"] or "").casefold())
    return any(rule.needle in text for text in texts)


def first_match(rules: list[Rule], row) -> Rule | None:
    """The first rule with a category that matches ``row`` (see :func:`matches`), or None."""
    for rule in rules:
        if rule.category_id is not None and matches(rule, row):
            return rule
    return None


_SCOPE_SELECT = (
    "SELECT t.txn_id, t.account_id, tw.owner_id, t.amount_minor, t.currency, t.payee, "
    "t.description, t.posted_on, "
    "t.category_id, t.category_source, t.category_rule FROM txn t "
    "JOIN txn_owner tw ON tw.txn_id = t.txn_id"
)


def apply_rules(conn: sqlite3.Connection, rules: list[Rule], where: list[str],
                params: list, *, collect: bool = False) -> dict:
    """Re-derive the rule-assigned category and rule tags of every transaction matching
    ``where`` (fixed SQL fragments, ANDed) inside the caller's transaction; returns ``counts``,
    ``tag_counts`` and per-rule ``rules`` ({label, matched}, in file order).

    ``counts``: ``assigned`` (was uncategorized), ``changed`` (another rule or category now),
    ``cleared`` (no rule matches any more), ``unchanged`` (including rows that stay
    uncategorized), ``manual_skipped`` and ``uncategorized_remaining`` (in scope, after this).
    ``tag_counts`` (tag links): ``added``, ``removed`` (no matching rule supplies it any more),
    ``relabelled`` (another rule supplies it now), ``unchanged`` and ``manual_kept`` (a rule
    would add it, but a manual link exists). ``matched`` counts the rows where the rule won
    the category of a non-manual row, or matched and has tags.

    With ``collect``, also returns ``rows``: one entry per row whose category is assigned,
    changed or cleared (never a manual row's) or whose rule tags are added, removed or
    relabelled - ``txn_id``, ``account``, ``posted_on``, ``payee``, ``description``,
    ``category_change`` (``assigned`` | ``changed`` | ``cleared`` | None), ``old_category`` /
    ``old_rule`` and ``new_category`` / ``new_rule`` (all None when the category is
    unchanged) and ``tag_changes`` ({tag, change, old_rule, new_rule}, by tag name). Rows with
    a cleared or changed category come first, then removed or relabelled tags, then the rest,
    each by date and id, so a capped list keeps what a narrowed rule took away.
    """
    counts = dict.fromkeys(("assigned", "changed", "cleared", "unchanged", "manual_skipped",
                            "uncategorized_remaining"), 0)
    matched = dict.fromkeys((r.label for r in rules), 0)
    sql = _SCOPE_SELECT + (" WHERE " + " AND ".join(where) if where else "")
    tag_counts = dict.fromkeys(("added", "removed", "relabelled", "unchanged", "manual_kept"), 0)
    tag_rules = [r for r in rules if r.tags]
    # The in-scope links to diff against; with no tagging rule only rule links can change.
    link_where = where if tag_rules else ["x.source = 'rule'", *where]
    link_sql = ("SELECT x.txn_id, x.tag_id, x.source, x.rule FROM txn_tag x "
                "JOIN txn t ON t.txn_id = x.txn_id JOIN txn_owner tw ON tw.txn_id = t.txn_id"
                + (" WHERE " + " AND ".join(link_where) if link_where else ""))
    links: dict[int, dict[int, tuple[str, str | None]]] = {}
    for link in conn.execute(link_sql, params):
        links.setdefault(link["txn_id"], {})[link["tag_id"]] = (link["source"], link["rule"])
    updates, inserts, deletes, relabels = [], [], [], []
    listed = []
    if collect:
        paths = dict(conn.execute("SELECT category_id, path FROM category_path").fetchall())
        account_names = dict(conn.execute("SELECT account_id, name FROM account").fetchall())
        tag_names = dict(conn.execute("SELECT tag_id, name FROM tag").fetchall())
    for row in conn.execute(sql, params).fetchall():
        txn_id = row["txn_id"]
        winner = None
        change = None
        tag_changes = []
        if row["category_source"] == "manual":
            counts["manual_skipped"] += 1
        else:
            winner = first_match(rules, row)
            new = (winner.category_id, winner.label) if winner else None
            old = ((row["category_id"], row["category_rule"])
                   if row["category_source"] == "rule" else None)
            if not winner:
                counts["uncategorized_remaining"] += 1
            if new == old:
                counts["unchanged"] += 1
            else:
                change = ("assigned" if old is None else "cleared" if new is None
                          else "changed")
                counts[change] += 1
                updates.append((new[0], "rule", new[1], txn_id) if new
                               else (None, None, None, txn_id))
        desired: dict[int, str] = {}
        for rule in tag_rules:
            if matches(rule, row):
                if rule is not winner:
                    matched[rule.label] += 1
                for tag in rule.tags:
                    desired.setdefault(tag, rule.label)
        if winner:
            matched[winner.label] += 1
        have = links.get(txn_id, {})
        for tag, label in desired.items():
            source, current = have.get(tag, (None, None))
            if source == "manual":
                tag_counts["manual_kept"] += 1
            elif source is None:
                tag_counts["added"] += 1
                inserts.append((txn_id, tag, label))
                tag_changes.append((tag, "added", None, label))
            elif current != label:
                tag_counts["relabelled"] += 1
                relabels.append((label, txn_id, tag))
                tag_changes.append((tag, "relabelled", current, label))
            else:
                tag_counts["unchanged"] += 1
        for tag, (source, current) in have.items():
            if source == "rule" and tag not in desired:
                tag_counts["removed"] += 1
                deletes.append((txn_id, tag))
                tag_changes.append((tag, "removed", current, None))
        if collect and (change or tag_changes):
            listed.append(_row_change(row, change, winner, paths, account_names, tag_names,
                                      tag_changes))
    conn.executemany("UPDATE txn SET category_id = ?, category_source = ?, category_rule = ? "
                     "WHERE txn_id = ?", updates)
    conn.executemany("DELETE FROM txn_tag WHERE txn_id = ? AND tag_id = ? AND source = 'rule'",
                     deletes)
    conn.executemany("UPDATE txn_tag SET rule = ? WHERE txn_id = ? AND tag_id = ? "
                     "AND source = 'rule'", relabels)
    now = db.utc_now()
    conn.executemany("INSERT INTO txn_tag (txn_id, tag_id, source, rule, created_at) "
                     "VALUES (?, ?, 'rule', ?, ?)", [(*i, now) for i in inserts])
    result = {"counts": counts, "tag_counts": tag_counts,
              "rules": [{"label": r.label, "matched": matched[r.label]} for r in rules]}
    if collect:
        listed.sort(key=lambda e: e[0])
        result["rows"] = [entry for _, entry in listed]
    return result


def _row_change(row, change: str | None, winner: Rule | None, paths: dict,
                account_names: dict, tag_names: dict, tag_changes: list) -> tuple:
    """A (sort key, entry) pair for one listed row of :func:`apply_rules` ``rows``."""
    old_category = old_rule = new_category = new_rule = None
    if change:
        if change != "assigned":
            old_category, old_rule = paths.get(row["category_id"]), row["category_rule"]
        if winner:
            new_category, new_rule = paths.get(winner.category_id), winner.label
    changes = sorted(({"tag": tag_names.get(tag), "change": kind, "old_rule": old,
                       "new_rule": new} for tag, kind, old, new in tag_changes),
                     key=lambda c: (c["tag"] or "").casefold())
    rank = (0 if change in ("cleared", "changed")
            else 1 if any(c["change"] != "added" for c in changes) else 2)
    entry = {"txn_id": row["txn_id"], "account": account_names.get(row["account_id"]),
             "posted_on": row["posted_on"], "payee": row["payee"],
             "description": row["description"], "category_change": change,
             "old_category": old_category, "old_rule": old_rule,
             "new_category": new_category, "new_rule": new_rule, "tag_changes": changes}
    return (rank, row["posted_on"], row["txn_id"]), entry


def categorize(conn: sqlite3.Connection, *, rules_file: str | Path, dry_run: bool = False,
               account: str | None = None, since: str | None = None,
               until: str | None = None) -> dict:
    """Apply the rules file to every transaction in scope, in one transaction.

    ``account`` is an account name, ``since`` / ``until`` inclusive ISO dates. Returns
    ``status`` (``categorized`` | ``dry_run``), ``rules_file``, ``counts``, ``tag_counts`` and
    ``rules``, plus ``rows`` on a dry run only (see :func:`apply_rules`). An invalid rules file
    raises :class:`RulesError` and writes nothing; ``dry_run`` computes everything and rolls
    back.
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
        result = apply_rules(conn, load_rules(conn, rules_file), where, params,
                             collect=dry_run)
        if dry_run:
            conn.rollback()
        else:
            conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return {"status": "dry_run" if dry_run else "categorized",
            "rules_file": str(Path(rules_file)), **result}

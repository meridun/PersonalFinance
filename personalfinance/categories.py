"""Categories: hierarchical, addressed by a ``:``-separated path such as ``Food:Groceries``.

Shared by the CLI and the MCP wrapper. Adding and renaming are CLI-only owner verbs; there is no
delete. A child category has its parent's kind. Paths come from the ``category_path`` view
(004_category_source), the one implementation of the path rule.
"""

from __future__ import annotations

import sqlite3

from . import accounts, db

KINDS = ("income", "expense", "transfer")
SEPARATOR = ":"

_HINT = "see `pf category list`; categories are created only with `pf category add`"


def clean_category_name(value: str, what: str = "category name") -> str:
    """A cleaned name (:func:`accounts.clean_name`) that does not contain the separator."""
    name = accounts.clean_name(value, what)
    if SEPARATOR in name:
        raise ValueError(f"{what} must not contain {SEPARATOR!r} (it separates the levels of "
                         "a category path)")
    return name


def split_path(path: str) -> list[str]:
    """The cleaned names along ``path`` (``"Food:Groceries"`` -> ``["Food", "Groceries"]``)."""
    if not isinstance(path, str):
        raise ValueError("a category path must be a string such as 'Food:Groceries'")
    return [accounts.clean_name(part, "each level of a category path")
            for part in path.split(SEPARATOR)]


def category_id(conn: sqlite3.Connection, path: str) -> int:
    """Id of the existing category at ``path``; ``ValueError`` if there is none.

    Never creates a category, so a typo cannot silently start a new one.
    """
    parts = split_path(path)
    parent = None
    for part in parts:
        row = conn.execute("SELECT category_id FROM category WHERE parent_id IS ? AND name = ?",
                           (parent, part)).fetchone()
        if row is None:
            raise ValueError(f"no category {SEPARATOR.join(parts)!r} - {_HINT}")
        parent = row["category_id"]
    return parent


_SELECT = (
    "SELECT cp.category_id, cp.path, cp.name, cp.kind, pp.path AS parent, "
    "(SELECT COUNT(*) FROM txn t WHERE t.category_id = cp.category_id) AS txn_count "
    "FROM category_path cp LEFT JOIN category_path pp ON pp.category_id = cp.parent_id"
)


def list_categories(conn: sqlite3.Connection) -> list[dict]:
    """Categories in tree order (parents before children, siblings by name): ``category_id``,
    ``path``, ``name``, ``kind``, ``parent`` (path, None at the top) and ``txn_count`` (the
    transactions assigned to exactly this category, not its children)."""
    db.require_migrated(conn)
    return [dict(row) for row in conn.execute(_SELECT + " ORDER BY cp.sort_key")]


def _get(conn: sqlite3.Connection, cid: int) -> dict:
    return dict(conn.execute(_SELECT + " WHERE cp.category_id = ?", (cid,)).fetchone())


def add_category(conn: sqlite3.Connection, *, name: str, kind: str | None = None,
                 parent: str | None = None) -> dict:
    """Insert one category under the existing ``parent`` path (None: at the top).

    A top-level category needs ``kind``; a child takes its parent's kind, and a different
    ``kind`` is refused. Returns the category as :func:`list_categories` does.
    """
    db.require_migrated(conn)
    name = clean_category_name(name)
    if kind is not None and kind not in KINDS:
        raise ValueError(f"unknown category kind {kind!r} - one of: {', '.join(KINDS)}")
    pid = None
    if parent is not None:
        pid = category_id(conn, parent)
        parent_kind = conn.execute("SELECT kind FROM category WHERE category_id = ?",
                                   (pid,)).fetchone()["kind"]
        if kind is not None and kind != parent_kind:
            raise ValueError(f"a category has its parent's kind ({parent_kind}), not {kind} - "
                             "omit --kind to inherit it")
        kind = parent_kind
    elif kind is None:
        raise ValueError(f"a top-level category needs --kind ({', '.join(KINDS)})")
    path = SEPARATOR.join([*split_path(parent), name] if parent is not None else [name])
    try:
        with conn:
            cur = conn.execute("INSERT INTO category (parent_id, name, kind) VALUES (?, ?, ?)",
                               (pid, name, kind))
    except sqlite3.IntegrityError as exc:
        if "UNIQUE" in str(exc):
            raise ValueError(f"a category {path!r} already exists") from exc
        raise ValueError(f"category rejected by the schema: {exc}") from exc
    return _get(conn, cur.lastrowid)


def rename_category(conn: sqlite3.Connection, *, category: str, to: str) -> dict:
    """Rename the category at path ``category`` to ``to``, keeping its parent."""
    db.require_migrated(conn)
    cid = category_id(conn, category)
    to = clean_category_name(to, "new category name")
    parts = split_path(category)
    if parts[-1] == to:
        raise ValueError(f"category {SEPARATOR.join(parts)!r} is already called {to!r}")
    path = SEPARATOR.join([*parts[:-1], to])
    try:
        with conn:
            conn.execute("UPDATE category SET name = ? WHERE category_id = ?", (to, cid))
    except sqlite3.IntegrityError as exc:
        if "UNIQUE" in str(exc):
            raise ValueError(f"a category {path!r} already exists") from exc
        raise ValueError(f"category rejected by the schema: {exc}") from exc
    return _get(conn, cid)

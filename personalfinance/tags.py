"""Tags: flat labels on transactions, a second dimension orthogonal to the category tree.

Shared by the CLI and the MCP wrapper. A transaction keeps its one category and may carry any
number of tags (``txn_tag``, 007_tag). Adding and renaming are CLI-only owner verbs; there is no
delete. Names are unique case-insensitively (``name_key`` is the casefold), and lookups go by
that key, so ``hsa`` finds ``HSA``. A ``:`` is an ordinary character: ``for:alex`` is one flat
name, never parsed.
"""

from __future__ import annotations

import sqlite3

from . import accounts, db

MAX_TAGS_PER_CALL = 50

_HINT = "see `pf tag list`; tags are created only with `pf tag add`"


def clean_tag_name(value: str, what: str = "tag name") -> str:
    """A cleaned name (:func:`accounts.clean_name`)."""
    if not isinstance(value, str):
        raise ValueError(f"{what} must be a string")
    return accounts.clean_name(value, what)


def tag_key(name: str) -> str:
    """The uniqueness and lookup key of a cleaned name."""
    return name.casefold()


def tag_id(conn: sqlite3.Connection, name: str) -> int:
    """Id of the existing tag called ``name`` (any case); ``ValueError`` if there is none.

    Never creates a tag, so a typo cannot silently start a new one.
    """
    name = clean_tag_name(name)
    row = conn.execute("SELECT tag_id FROM tag WHERE name_key = ?", (tag_key(name),)).fetchone()
    if row is None:
        raise ValueError(f"no tag {name!r} - {_HINT}")
    return row["tag_id"]


def tag_ids(conn: sqlite3.Connection, names: list[str], what: str = "tags") -> list[int]:
    """The ids of the existing tags ``names`` (1..MAX_TAGS_PER_CALL, no case-insensitive
    duplicates), in order; ``ValueError`` otherwise."""
    if isinstance(names, (str, bytes)) or not isinstance(names, (list, tuple)):
        raise ValueError(f"{what} must be a list of tag names")
    if not names:
        raise ValueError(f"{what} must name at least one tag")
    if len(names) > MAX_TAGS_PER_CALL:
        raise ValueError(f"at most {MAX_TAGS_PER_CALL} {what} at once, got {len(names)}")
    cleaned = [clean_tag_name(n) for n in names]
    seen: set[str] = set()
    for name in cleaned:
        if tag_key(name) in seen:
            raise ValueError(f"duplicate tag {name!r} in {what}")
        seen.add(tag_key(name))
    return [tag_id(conn, name) for name in cleaned]


_SELECT = ("SELECT g.tag_id, g.name, "
           "(SELECT COUNT(*) FROM txn_tag x WHERE x.tag_id = g.tag_id) AS txn_count FROM tag g")


def list_tags(conn: sqlite3.Connection) -> list[dict]:
    """Tags by name (case-insensitive): ``tag_id``, ``name`` and ``txn_count`` (the
    transactions carrying it, whatever the link's source)."""
    db.require_migrated(conn)
    return [dict(row) for row in conn.execute(_SELECT + " ORDER BY g.name_key, g.tag_id")]


def _get(conn: sqlite3.Connection, tid: int) -> dict:
    return dict(conn.execute(_SELECT + " WHERE g.tag_id = ?", (tid,)).fetchone())


def _existing(conn: sqlite3.Connection, key: str) -> str:
    row = conn.execute("SELECT name FROM tag WHERE name_key = ?", (key,)).fetchone()
    return row["name"] if row is not None else key


def add_tag(conn: sqlite3.Connection, *, name: str) -> dict:
    """Insert one tag; returns it as :func:`list_tags` does."""
    db.require_migrated(conn)
    name = clean_tag_name(name)
    key = tag_key(name)
    try:
        with conn:
            cur = conn.execute("INSERT INTO tag (name, name_key, created_at) VALUES (?, ?, ?)",
                               (name, key, db.utc_now()))
    except sqlite3.IntegrityError as exc:
        if "UNIQUE" in str(exc):
            raise ValueError(f"a tag {_existing(conn, key)!r} already exists") from exc
        raise ValueError(f"tag rejected by the schema: {exc}") from exc
    return _get(conn, cur.lastrowid)


def rename_tag(conn: sqlite3.Connection, *, tag: str, to: str) -> dict:
    """Rename the tag ``tag`` to ``to``. Its links are kept (the id does not change); a
    change of case only is allowed."""
    db.require_migrated(conn)
    tid = tag_id(conn, tag)
    to = clean_tag_name(to, "new tag name")
    current = conn.execute("SELECT name FROM tag WHERE tag_id = ?", (tid,)).fetchone()["name"]
    if current == to:
        raise ValueError(f"tag {current!r} is already called {to!r}")
    key = tag_key(to)
    try:
        with conn:
            conn.execute("UPDATE tag SET name = ?, name_key = ? WHERE tag_id = ?",
                         (to, key, tid))
    except sqlite3.IntegrityError as exc:
        if "UNIQUE" in str(exc):
            raise ValueError(f"a tag {_existing(conn, key)!r} already exists") from exc
        raise ValueError(f"tag rejected by the schema: {exc}") from exc
    return _get(conn, tid)

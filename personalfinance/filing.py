"""Reconcile recorded FilingCabinet references with its export manifest.

The manifest is a JSON file the owner's FilingCabinet writes, listing every document it indexes by
sha256 with the paths it knows. It is the only input: this module never imports FilingCabinet,
runs its CLI, opens its database or opens a path the manifest names.

:func:`load_manifest` reads and validates the file with no database access. :func:`reconcile`
compares it with the ledger in one transaction: import batches whose document has a live path and
no reference yet can be recorded, and every recorded batch, balance, transaction and unsettled
charge reference that is absent or has no live path is reported. A *live* path is one the index did
not hold as missing when the manifest was made, not a check of the file, so it never licenses
removing an inbox file (``AGENTS.md``, "Filing imported statement files").
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import stat
from pathlib import Path
from typing import NamedTuple

from . import db, ledger
from .text import sanitize_text

MANIFEST_VERSION = 1  # the newest manifest format this module understands
MANIFEST_MAX_BYTES = 32 * 1024 * 1024  # read and parsed in memory
LIVE_PATHS_SHOWN = 3  # per confirmable batch
_NOTHING = " - nothing recorded"


class Document(NamedTuple):
    """One manifest document. ``live_paths`` are the ``rel_path`` texts of its live occurrences,
    unsanitised, in manifest order; a live occurrence without a text path adds none."""

    live: bool
    superseded_by: str | None
    live_paths: tuple[str, ...]


class Manifest(NamedTuple):
    """A validated manifest; ``documents`` is keyed by lowercase sha256."""

    version: int
    generated_at: str | None
    documents: dict[str, Document]


def _read_object(path: Path, where: str) -> dict:
    """The JSON object in the file at ``path`` (UTF-8, a BOM allowed, at most
    :data:`MANIFEST_MAX_BYTES`)."""
    try:
        info = path.stat()
    except FileNotFoundError:
        raise ValueError(f"{where} not found{_NOTHING}") from None
    except (OSError, ValueError) as exc:
        reason = getattr(exc, "strerror", None) or type(exc).__name__
        raise ValueError(f"cannot read {where}: {reason}{_NOTHING}") from None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{where} is not a regular file{_NOTHING}")
    too_big = ValueError(f"{where} is larger than {MANIFEST_MAX_BYTES // (1024 * 1024)} MB; "
                         f"export it without --include-text{_NOTHING}")
    if info.st_size > MANIFEST_MAX_BYTES:
        raise too_big
    try:
        with path.open("rb") as fh:
            raw = fh.read(MANIFEST_MAX_BYTES + 1)
    except OSError as exc:
        raise ValueError(f"cannot read {where}: {exc.strerror or type(exc).__name__}"
                         f"{_NOTHING}") from None
    if len(raw) > MANIFEST_MAX_BYTES:
        raise too_big
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except UnicodeDecodeError:
        raise ValueError(f"{where} is not UTF-8 text{_NOTHING}") from None
    except json.JSONDecodeError as exc:
        raise ValueError(f"{where} is not valid JSON (line {exc.lineno}, column {exc.colno})"
                         f"{_NOTHING}") from None
    except RecursionError:
        raise ValueError(f"{where} is not valid JSON: nested too deeply{_NOTHING}") from None
    except ValueError:  # e.g. an integer literal over Python's digit limit
        raise ValueError(f"{where} could not be read as JSON{_NOTHING}") from None
    if not isinstance(data, dict):
        raise ValueError(f"{where} must hold one JSON object{_NOTHING}")
    return data


def _sha256(value: object, problem: str) -> str:
    """``value`` as a lowercase sha256; the ledger's own message would echo the value."""
    try:
        return ledger._normalize_sha256(value)
    except ValueError:
        raise ValueError(f"{problem}{_NOTHING}") from None


def _document(entry: dict, where: str) -> Document:
    occurrences = entry.get("occurrences")
    if not isinstance(occurrences, list) or not all(isinstance(o, dict) for o in occurrences):
        raise ValueError(f"{where}: occurrences is not a list of objects{_NOTHING}")
    live = False
    paths = []
    for occurrence in occurrences:
        # Missing or of another type is malformed, never read as live.
        if "missing_since" not in occurrence or not isinstance(
                occurrence["missing_since"], str | None):
            raise ValueError(f"{where}: an occurrence's missing_since is absent, or neither null "
                             f"nor text{_NOTHING}")
        if occurrence["missing_since"] is None:
            live = True
            if isinstance(occurrence.get("rel_path"), str):
                paths.append(occurrence["rel_path"])
    superseded_by = entry.get("superseded_by")
    if superseded_by is not None:
        superseded_by = _sha256(superseded_by, f"{where}: superseded_by is not a sha256")
    return Document(live, superseded_by, tuple(paths))


def load_manifest(path: str | Path) -> Manifest:
    """The full export manifest in the file at ``path``. Unknown fields are ignored.

    Refused with a one-line ValueError that names the file and never echoes its content: an
    unreadable, oversized or non-JSON file; a ``manifest_version`` that is missing, not an integer
    or not one this module understands; a ``since`` that is missing or not null (a filtered export
    cannot show that a document is absent); and a malformed ``documents`` list, named by position.
    """
    path = Path(path)
    where = f"manifest file {sanitize_text(str(path))}"
    data = _read_object(path, where)
    if "manifest_version" not in data:
        raise ValueError(f"{where}: manifest_version is missing{_NOTHING}")
    version = data["manifest_version"]
    if isinstance(version, bool) or not isinstance(version, int):
        raise ValueError(f"{where}: manifest_version is not an integer{_NOTHING}")
    if version < 1:
        raise ValueError(f"{where}: manifest_version is below 1{_NOTHING}")
    if version > MANIFEST_VERSION:
        raise ValueError(f"{where}: manifest_version is higher than {MANIFEST_VERSION}; this "
                         f"version of PersonalFinance is too old to read it{_NOTHING}")
    if "since" not in data:
        raise ValueError(f"{where}: since is missing, so it may not be a full export{_NOTHING}")
    if data["since"] is not None:
        raise ValueError(f"{where} is a filtered export; export again without --since{_NOTHING}")
    entries = data.get("documents")
    if not isinstance(entries, list):
        raise ValueError(f"{where}: documents is not a list{_NOTHING}")
    documents: dict[str, Document] = {}
    for n, entry in enumerate(entries):
        at = f"{where}: documents[{n}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{at} is not an object{_NOTHING}")
        sha = _sha256(entry.get("sha256"), f"{at} has no valid sha256")
        if sha in documents:
            raise ValueError(f"{at} repeats an earlier document's sha256{_NOTHING}")
        documents[sha] = _document(entry, at)
    generated_at = data.get("generated_at")
    return Manifest(version, sanitize_text(generated_at) if isinstance(generated_at, str)
                    else None, documents)


def _plan_id(confirmable: list[dict]) -> str:
    """Names exactly the batches an apply would record, in batch-id order."""
    lines = "".join(f"{b['import_batch_id']}:{b['source_sha256']}\n" for b in confirmable)
    return hashlib.sha256(lines.encode("ascii")).hexdigest()[:16]


def _batches(conn: sqlite3.Connection, documents: dict[str, Document]) -> dict:
    """Every import batch in exactly one case, by batch id."""
    result: dict = {"total": 0, "already_recorded": [], "newly_confirmable": [],
                    "no_live_path": [], "not_in_manifest": []}
    for row in conn.execute(
        "SELECT b.import_batch_id, a.name AS account, b.format, b.original_filename, "
        "b.imported_at, b.source_sha256, EXISTS (SELECT 1 FROM external_ref r "
        "WHERE r.entity_type = 'import_batch' AND r.entity_id = b.import_batch_id "
        "AND r.system = ? AND r.ref_kind = ? AND r.ref_value = b.source_sha256) AS recorded "
        "FROM import_batch b LEFT JOIN account a ON a.account_id = b.account_id "
        "ORDER BY b.import_batch_id",
        (ledger.FILINGCABINET_SYSTEM, ledger.FILINGCABINET_REF_KIND),
    ):
        item = dict(row)
        recorded = bool(item.pop("recorded"))
        document = documents.get(item["source_sha256"])
        item["superseded_by"] = document.superseded_by if document else None
        if document is None:
            case = "not_in_manifest"
        elif not document.live:
            case = "no_live_path"
        elif recorded:
            case = "already_recorded"
        else:
            case = "newly_confirmable"
            item["live_paths"] = [sanitize_text(p)
                                  for p in document.live_paths[:LIVE_PATHS_SHOWN]]
            item["live_path_count"] = len(document.live_paths)
        item["recorded"] = recorded
        result["total"] += 1
        result[case].append(item)
    return result


# Presence only: neither has a source hash of its own, so nothing is ever recorded for them.
_BALANCE_REFS = (
    "SELECT s.balance_snapshot_id, a.name AS account, s.as_of, s.source, r.ref_value AS sha256 "
    "FROM external_ref r JOIN balance_snapshot s ON s.balance_snapshot_id = r.entity_id "
    "JOIN account a ON a.account_id = s.account_id "
    "WHERE r.entity_type = 'balance_snapshot' AND r.system = ? AND r.ref_kind = ? "
    "ORDER BY s.balance_snapshot_id, r.external_ref_id")
_TXN_REFS = (
    "SELECT t.txn_id, a.name AS account, t.posted_on, r.ref_value AS sha256 "
    "FROM external_ref r JOIN txn t ON t.txn_id = r.entity_id "
    "JOIN account a ON a.account_id = t.account_id "
    "WHERE r.entity_type = 'txn' AND r.system = ? AND r.ref_kind = ? "
    "ORDER BY t.txn_id, r.external_ref_id")
# A matched charge keeps its own copy of the references it carried to ``txn_id``.
_CHARGE_REFS = (
    "SELECT c.charge_id, a.name AS account, c.charged_on, m.txn_id, r.ref_value AS sha256 "
    "FROM external_ref r JOIN charge c ON c.charge_id = r.entity_id "
    "LEFT JOIN charge_match m ON m.charge_id = c.charge_id "
    "LEFT JOIN txn t ON t.txn_id = m.txn_id "
    "LEFT JOIN account a ON a.account_id = COALESCE(t.account_id, c.account_id) "
    "WHERE r.entity_type = 'charge' AND r.system = ? AND r.ref_kind = ? "
    "ORDER BY c.charge_id, r.external_ref_id")


def _references(conn: sqlite3.Connection, sql: str, documents: dict[str, Document]) -> dict:
    result: dict = {"checked": 0, "no_live_path": [], "not_in_manifest": []}
    for row in conn.execute(sql, (ledger.FILINGCABINET_SYSTEM, ledger.FILINGCABINET_REF_KIND)):
        result["checked"] += 1
        document = documents.get(row["sha256"])
        if document is None:
            result["not_in_manifest"].append({**dict(row), "superseded_by": None})
        elif not document.live:
            result["no_live_path"].append({**dict(row), "superseded_by": document.superseded_by})
    return result


def reconcile(conn: sqlite3.Connection, path: str | Path, *, apply: bool = False,
              plan: str | None = None) -> dict:
    """Compare the ledger's FilingCabinet references with the manifest at ``path``. CLI only
    (``pf batch reconcile-filed``), a dry run unless ``apply``.

    Every import batch gets one case. ``newly_confirmable`` (a live path, no reference) is what
    ``apply`` records, all or nothing and exactly as :func:`ledger.record_filed` would; the others
    are ``already_recorded``, ``no_live_path`` and ``not_in_manifest``, the last two whether or not
    a reference is ``recorded``. Balance, transaction and unsettled charge references are only
    checked for presence; ``charges`` is in the result only when a charge has one. No reference is
    ever removed.

    ``plan`` in the result identifies the ``newly_confirmable`` batches. ``apply`` needs the dry
    run's: the batches are classified again under the write lock, and a different id is a
    ValueError with nothing recorded. A dry run reads in one transaction and works on a read-only
    connection. ``missing_recorded`` counts every recorded reference that is absent or has no live
    path; that is a finding, not an error.
    """
    if apply and plan is None:
        raise ValueError(f"apply needs the plan id a dry run gives{_NOTHING}")
    db.require_migrated(conn)
    manifest = load_manifest(path)
    documents = manifest.documents
    conn.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
    try:
        batches = _batches(conn, documents)
        snapshots = _references(conn, _BALANCE_REFS, documents)
        txns = _references(conn, _TXN_REFS, documents)
        charges = _references(conn, _CHARGE_REFS, documents)
        confirmable = batches["newly_confirmable"]
        current = _plan_id(confirmable)
        if apply:
            if plan != current:
                raise ValueError("the plan id does not match: the batches to record changed since "
                                 f"the dry run, so run the dry run again{_NOTHING}")
            for item in confirmable:
                ledger._insert_batch_ref(conn, item["import_batch_id"], item["source_sha256"])
                item["recorded"] = True
            conn.execute("COMMIT")
        else:
            conn.execute("ROLLBACK")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    missing = sum(b["recorded"] for case in ("no_live_path", "not_in_manifest")
                  for b in batches[case])
    missing += sum(len(group[case]) for group in (snapshots, txns, charges)
                   for case in ("no_live_path", "not_in_manifest"))
    return {"manifest": sanitize_text(str(path)), "manifest_version": manifest.version,
            "generated_at": manifest.generated_at, "documents": len(documents),
            "applied": bool(apply), "plan": current, "missing_recorded": missing,
            "batches": batches, "balances": snapshots, "transactions": txns,
            **({"charges": charges} if charges["checked"] else {})}

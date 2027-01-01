"""Thin MCP wrapper over the engine: a safe subset of the CLI verbs (see ``AGENTS.md``).

The tools are ``READ_ONLY_TOOLS`` and ``WRITE_TOOLS`` below (``paths`` needs no database). Each
verb's gate tier, and the verbs and flags that have no tool, are in ``AGENTS.md``, "Gate tiers".
Nothing here edits the rules file.

* **No business logic here.** Each tool resolves the database exactly as the CLI does with no
  flags (``PF_DB`` / ``PF_CONFIG`` / ``config.toml``) and calls the same engine function.
* **Read tools are read-only, for real.** They open the database through
  :func:`db.open_existing` (URI ``mode=ro``) after the same gate the CLI applies, so a read
  never creates, converts or writes to a database.
* **The write tools are confined.** ``import_file`` only reads a regular file that resolves
  (symlinks and ``..`` resolved) to a path inside the configured inbox directory, opens the
  database read-write only after the same "exists and fully migrated" gate, never rebinds an
  account, and snapshots after an import that inserted rows, as ``pf import`` does (warnings
  are returned in the payload). A ``.csv`` file needs a ``profile`` name, looked up in the
  configured profiles file only (never a path from the caller). ``import_extraction`` reads
  only the statement document, confined to the inbox in the same way, and only hashes it; the
  extracted rows and totals arrive as arguments, never as a path. ``categorize`` only reads the
  configured rules file; ``txn_set_category`` takes at most 500 ids and is all or nothing.
* **The ``mcp`` SDK is optional** (``pip install personalfinance[mcp]``). The tool functions
  take a caller-managed connection and import nothing from ``mcp``, so most tests run without
  it; only :func:`build_server` / :func:`main` import it, lazily.

Run it: ``personalfinance-mcp`` (or ``python -m personalfinance.mcp_server``), stdio transport.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

try:  # pydantic arrives with the optional `mcp` extra; strict types stop FastMCP's coercion
    from pydantic import StrictBool, StrictInt, StrictStr
except ModuleNotFoundError:  # pragma: no cover - only the tool functions are usable then
    StrictBool, StrictInt, StrictStr = bool, int, str

from . import __version__, config, csvfile, db, importer
from . import accounts as _accounts
from . import balances as _balances
from . import categories as _categories
from . import charges as _charges
from . import ledger as _ledger
from . import reports as _reports
from . import rules as _rules
from . import tags as _tags
from . import transfers as _transfers

READ_ONLY_TOOLS = (
    "status", "owner_list", "account_list", "account_owner_history", "category_list",
    "txn_list", "txn_count", "import_batch_list", "import_batch_lookup", "transfer_candidates",
    "transfer_list", "report_spending", "report_cashflow", "report_owner_ledger", "paths",
    "tag_list", "report_net_worth", "balance_lookup", "txn_lookup",
    "charge_list", "charge_candidates", "check_extraction",
)
WRITE_TOOLS = ("import_file", "import_extraction", "categorize", "txn_set_category",
               "import_batch_record_filed", "txn_set_tags", "balance_record_filed",
               "txn_set_note", "txn_split", "txn_record_filed", "txn_record_order",
               "charge_record", "charge_update", "charge_split", "charge_record_filed",
               "charge_record_order", "charge_match")
TOOL_NAMES = READ_ONLY_TOOLS + WRITE_TOOLS


class ToolError(RuntimeError):
    """An expected, friendly tool failure (no database, not migrated, bad config, ...)."""


def _flag(value: Any, name: str) -> bool:
    """A real boolean, never a truthy string or number."""
    if not isinstance(value, bool):
        raise ToolError(f"{name} must be true or false")
    return value


def _db_path() -> Path:
    try:
        return config.resolve_db_path()
    except config.NoDatabasePath as exc:
        raise ToolError(
            f"{exc} - set PF_DB to the database file, or PF_CONFIG to a config.toml with "
            "[paths].data_dir (see config.example.toml)"
        ) from exc
    except config.ConfigError as exc:
        raise ToolError(str(exc)) from exc


def _connect(*, readonly: bool = True) -> sqlite3.Connection:
    """Same gate as the CLI: never create a database, never touch an un-migrated one."""
    db_path = _db_path()
    try:
        return db.open_existing(db_path, readonly=readonly)
    except (config.ConfigError, db.DbError, sqlite3.Error) as exc:
        raise ToolError(str(exc)) from exc


def status(conn: sqlite3.Connection) -> dict[str, Any]:
    """[read] Schema version and row counts. Mirrors ``pf status --json``."""
    try:
        return db.status(conn)
    except db.DbError as exc:
        raise ToolError(str(exc)) from exc


def owner_list(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """[read] All owners. Mirrors ``pf owner list --json``."""
    try:
        return _accounts.list_owners(conn)
    except db.DbError as exc:
        raise ToolError(str(exc)) from exc


def account_list(conn: sqlite3.Connection, owner: str | None = None) -> list[dict[str, Any]]:
    """[read] All accounts, or one owner's. Mirrors ``pf account list --json``."""
    try:
        return _accounts.list_accounts(conn, owner=owner)
    except (ValueError, db.DbError) as exc:
        raise ToolError(str(exc)) from exc


def account_owner_history(conn: sqlite3.Connection, account: str) -> list[dict[str, Any]]:
    """[read] One account's owners over time. Mirrors ``pf account owner-history --json``."""
    try:
        return _accounts.owner_history(conn, account=account)
    except (ValueError, db.DbError) as exc:
        raise ToolError(str(exc)) from exc


def category_list(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """[read] Categories in tree order. Mirrors ``pf category list --json``."""
    try:
        return _categories.list_categories(conn)
    except db.DbError as exc:
        raise ToolError(str(exc)) from exc


def tag_list(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """[read] Tags by name. Mirrors ``pf tag list --json``."""
    try:
        return _tags.list_tags(conn)
    except db.DbError as exc:
        raise ToolError(str(exc)) from exc


def txn_list(
    conn: sqlite3.Connection,
    account: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 100,
    offset: int = 0,
    owner: str | None = None,
    uncategorized: bool = False,
    category: str | None = None,
    include_children: bool = False,
    tag: str | None = None,
    has_note: bool = False,
    has_parts: bool = False,
    has_receipt: bool = False,
    has_order: bool = False,
) -> list[dict[str, Any]]:
    """[read] Transactions, newest first. Mirrors ``pf txn list --json``."""
    try:
        return _ledger.list_transactions(
            conn, account=account, owner=owner, since=since, until=until, limit=limit,
            offset=offset, uncategorized=_flag(uncategorized, "uncategorized"),
            category=category, include_children=_flag(include_children, "include_children"),
            tag=tag, has_note=_flag(has_note, "has_note"),
            has_parts=_flag(has_parts, "has_parts"),
            has_receipt=_flag(has_receipt, "has_receipt"),
            has_order=_flag(has_order, "has_order"),
        )
    except (ValueError, db.DbError) as exc:
        raise ToolError(str(exc)) from exc


def txn_count(
    conn: sqlite3.Connection,
    account: str | None = None,
    since: str | None = None,
    until: str | None = None,
    owner: str | None = None,
    uncategorized: bool = False,
    category: str | None = None,
    include_children: bool = False,
    tag: str | None = None,
    has_note: bool = False,
    has_parts: bool = False,
    has_receipt: bool = False,
    has_order: bool = False,
) -> dict[str, int]:
    """[read] Number of matching transactions. Mirrors ``pf txn count --json``."""
    try:
        return {"total": _ledger.count_transactions(
            conn, account=account, owner=owner, since=since, until=until,
            uncategorized=_flag(uncategorized, "uncategorized"), category=category,
            include_children=_flag(include_children, "include_children"), tag=tag,
            has_note=_flag(has_note, "has_note"), has_parts=_flag(has_parts, "has_parts"),
            has_receipt=_flag(has_receipt, "has_receipt"),
            has_order=_flag(has_order, "has_order"),
        )}
    except (ValueError, db.DbError) as exc:
        raise ToolError(str(exc)) from exc


def import_batch_list(conn: sqlite3.Connection, unfiled: bool = False) -> list[dict[str, Any]]:
    """[read] Import batches, newest first, each with its FilingCabinet reference; ``unfiled``
    keeps only those with none. Mirrors ``pf batch list --json``."""
    try:
        return _ledger.list_import_batches(conn, unfiled=_flag(unfiled, "unfiled"))
    except db.DbError as exc:
        raise ToolError(str(exc)) from exc


def import_batch_lookup(conn: sqlite3.Connection, batch_id: int | None = None,
                        sha256: str | None = None, account: str | None = None
                        ) -> dict[str, Any]:
    """[read] An import batch and its FilingCabinet reference, by batch id or by document
    sha256; ``account`` chooses among several batches linked to one document. Mirrors
    ``pf batch lookup --json``."""
    try:
        return _ledger.lookup_import_batch(conn, batch_id=batch_id, sha256=sha256,
                                           account=account)
    except (ValueError, db.DbError) as exc:
        raise ToolError(str(exc)) from exc


def transfer_candidates(conn: sqlite3.Connection,
                        window_days: int = _transfers.DEFAULT_WINDOW_DAYS) -> dict[str, Any]:
    """[read] Candidate transfer pairs, unambiguous and ambiguous. Mirrors
    ``pf transfer candidates --json``."""
    try:
        return _transfers.find_candidates(conn, window_days=window_days)
    except (ValueError, db.DbError) as exc:
        raise ToolError(str(exc)) from exc


def transfer_list(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """[read] Confirmed transfer links, newest first. Mirrors ``pf transfer list --json``."""
    try:
        return _transfers.list_links(conn)
    except db.DbError as exc:
        raise ToolError(str(exc)) from exc


def report_spending(conn: sqlite3.Connection, by: str = "category", month: str | None = None,
                    from_date: str | None = None, to_date: str | None = None,
                    owner: str | None = None, tag: str | None = None) -> dict[str, Any]:
    """[read] Spending per category and currency. Mirrors ``pf report spending --json``."""
    try:
        return _reports.spending(conn, by=by, month=month, from_date=from_date,
                                 to_date=to_date, owner=owner, tag=tag)
    except (ValueError, db.DbError) as exc:
        raise ToolError(str(exc)) from exc


def report_cashflow(conn: sqlite3.Connection, month: str | None = None,
                    from_date: str | None = None, to_date: str | None = None,
                    owner: str | None = None, by: str = "month",
                    tag: str | None = None) -> dict[str, Any]:
    """[read] Income, expenses and net per month (or per tag), with transfer-kind lines
    summed and counted separately. Mirrors ``pf report cashflow --json``."""
    try:
        return _reports.cashflow(conn, month=month, from_date=from_date, to_date=to_date,
                                 owner=owner, by=by, tag=tag)
    except (ValueError, db.DbError) as exc:
        raise ToolError(str(exc)) from exc


def report_owner_ledger(conn: sqlite3.Connection, owner: str | None = None,
                        month: str | None = None, from_date: str | None = None,
                        to_date: str | None = None) -> dict[str, Any]:
    """[read] Money moved between owners. Mirrors ``pf report owner-ledger --json``."""
    try:
        return _reports.owner_ledger(conn, owner=owner, month=month, from_date=from_date,
                                     to_date=to_date)
    except (ValueError, db.DbError) as exc:
        raise ToolError(str(exc)) from exc


def report_net_worth(conn: sqlite3.Connection, as_of: str | None = None,
                     every: str | None = None, from_date: str | None = None,
                     owner: str | None = None,
                     household: list[str] | None = None,
                     stale_days: int = _reports.STALE_DAYS) -> dict[str, Any]:
    """[read] Net worth from balance snapshots, per group and currency, with a series,
    staleness flags and a reconciliation. Mirrors ``pf report net-worth --json``."""
    try:
        return _reports.net_worth(conn, as_of=as_of, every=every, from_date=from_date,
                                  owner=owner, household=household, stale_days=stale_days)
    except (ValueError, db.DbError) as exc:
        raise ToolError(str(exc)) from exc


def balance_lookup(conn: sqlite3.Connection, sha256: str) -> list[dict[str, Any]]:
    """[read] The balances a FilingCabinet document backs, by its sha256. Mirrors
    ``pf balance lookup --json``."""
    try:
        return _balances.lookup_documents(conn, sha256=sha256)
    except (ValueError, db.DbError) as exc:
        raise ToolError(str(exc)) from exc


def txn_lookup(conn: sqlite3.Connection, sha256: str | None = None, source: str | None = None,
               order: str | None = None) -> list[dict[str, Any]]:
    """[read] The transactions a FilingCabinet document (by its sha256) or a retailer order (by
    source and order id together) is recorded against; an empty list when there are none.
    Mirrors ``pf txn lookup --json``."""
    try:
        return _ledger.lookup_transactions(conn, sha256=sha256, source=source, order=order)
    except (ValueError, db.DbError) as exc:
        raise ToolError(str(exc)) from exc


def paths() -> dict[str, Any]:
    """[read] Where the database, inbox, documents, backups, playbooks and rules file are.
    Mirrors ``pf paths --json``.

    Needs no database (works before ``pf migrate``) and never lists the key file.
    """
    try:
        return config.resolve_paths()
    except config.ConfigError as exc:
        raise ToolError(str(exc)) from exc


_INBOX_HINT ="set PF_INBOX_DIR, or [paths].inbox_dir in the config.toml (see config.example.toml)"


def inbox_file(file: str, inbox_dir: str | Path) -> Path:
    """The real path of ``file`` if it is a regular file inside ``inbox_dir``; else ToolError.

    A relative ``file`` is taken relative to the inbox. Both paths are fully resolved
    (symlinks, junctions and ``..``) before the containment check, so neither a ``..`` path, an
    absolute path elsewhere, nor a link inside the inbox pointing out of it is accepted. A
    missing file, a file outside and a non-file get the same message, so the tool cannot be
    used to probe which paths exist outside the inbox.
    """
    if not isinstance(file, str) or not file.strip():
        raise ToolError("file must be a non-empty file name in the inbox directory")
    try:
        inbox = Path(inbox_dir).resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ToolError(f"inbox directory {inbox_dir} is not usable: {exc}") from exc
    if not inbox.is_dir():
        raise ToolError(f"inbox directory {inbox_dir} is not a directory")
    refusal = ToolError(
        f"refusing {file!r}: not an existing regular file inside the inbox directory"
    )
    candidate = Path(file)
    if not candidate.is_absolute():
        candidate = inbox / candidate
    try:
        real = candidate.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):  # ValueError: e.g. an embedded NUL
        raise refusal from None
    if real == inbox or not real.is_relative_to(inbox) or not real.is_file():
        raise refusal
    return real


def import_file(file: str, account: str, dry_run: bool = False,
                profile: str | None = None) -> dict[str, Any]:
    """[write] Import one statement file from the inbox. Mirrors ``pf import --json``.

    ``profile`` names the CSV mapping profile (required for a ``.csv`` file, refused for any
    other), read from the configured profiles file. Never rebinds an account (that is the
    CLI-only ``--rebind-account``). After an import that inserted rows it snapshots like the
    CLI; problems with that, and an unbound CSV import, are listed in ``warnings``. For an
    investment statement ``balance_parts`` (cash, positions, total and the cash rule) must be
    shown to the owner with the dry run. A file whose ``AVAILCASH`` may be counted twice is
    refused on a real import: the owner resolves it with the CLI-only ``pf import
    --avail-cash add|omit`` (no override here). ``income_pairs`` (reinvestments whose income is
    also an ``INCOME`` entry, counted once) must be shown to the owner with the dry run too. A
    warning that income is stored twice is the owner's to fix, in the CLI.
    """
    try:
        inbox_dir = config.resolve_inbox_dir()
    except config.NoInboxDir as exc:
        raise ToolError(f"{exc} - {_INBOX_HINT}") from exc
    except config.ConfigError as exc:
        raise ToolError(str(exc)) from exc
    path = inbox_file(file, inbox_dir)
    rules_file = _rules_file(required=False)
    csv_profile = _csv_profile(profile)
    db_path = _db_path()
    conn = _connect(readonly=False)
    try:
        result = importer.import_statement(conn, path, account=account,
                                           key_path=importer.key_path_for(db_path),
                                           profile=csv_profile, dry_run=bool(dry_run),
                                           rules_file=rules_file)
    except (ValueError, OSError, db.DbError, sqlite3.Error) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        conn.close()
    result["snapshot"] = None
    if result["status"] == "imported" and result["counts"]["new"] > 0:
        result["snapshot"], warnings = importer.snapshot_after_import(db_path)
        result["warnings"].extend(warnings)
    if result["binding"] == "unbound":
        result["warnings"].append(importer.unbound_notice(result["format"]))
    return result


def _submission(rows: list, **fields: str | None) -> dict[str, Any]:
    """The extraction submission made of a tool's arguments; null ones are left out."""
    return {k: v for k, v in {"rows": rows, **fields}.items() if v is not None}


def import_extraction(document: str, account: str, rows: list, dry_run: bool = False,
                      currency: str | None = None, period_start: str | None = None,
                      period_end: str | None = None, opening_balance: str | None = None,
                      closing_balance: str | None = None,
                      period_total: str | None = None,
                      market_value: str | None = None) -> dict[str, Any]:
    """[write] Import the rows an agent extracted from one statement document in the inbox.
    Mirrors ``pf import-extraction --json``.

    ``document`` is only hashed (the batch identity); the rows and the optional statement
    totals are the submission (:mod:`personalfinance.extraction`), passed as arguments. After
    an import that inserted rows it snapshots like the CLI; the unbound notice, a
    not-reconciled warning, a not-stored warning and snapshot problems are listed in
    ``warnings``. Every row counted ``duplicate`` is listed in ``duplicates``. Adding rows an
    earlier import did not store is the owner's decision, the CLI-only
    ``pf import-extraction ... --add-missing``, so this tool has no such parameter.
    """
    dry_run = _flag(dry_run, "dry_run")
    try:
        inbox_dir = config.resolve_inbox_dir()
    except config.NoInboxDir as exc:
        raise ToolError(f"{exc} - {_INBOX_HINT}") from exc
    except config.ConfigError as exc:
        raise ToolError(str(exc)) from exc
    path = inbox_file(document, inbox_dir)
    submission = _submission(rows, currency=currency, period_start=period_start,
                             period_end=period_end, opening_balance=opening_balance,
                             closing_balance=closing_balance, period_total=period_total,
                             market_value=market_value)
    rules_file = _rules_file(required=False)
    db_path = _db_path()
    conn = _connect(readonly=False)
    try:
        result = importer.import_extraction(conn, path, account=account, submission=submission,
                                            dry_run=dry_run, rules_file=rules_file)
    except (ValueError, OSError, db.DbError, sqlite3.Error) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        conn.close()
    result["snapshot"] = None
    if result["status"] == "imported" and result["counts"]["new"] > 0:
        result["snapshot"], warnings = importer.snapshot_after_import(db_path)
        result["warnings"].extend(warnings)
    if result["binding"] == "unbound":
        result["warnings"].append(importer.unbound_notice(result["format"]))
    return result


def check_extraction(conn: sqlite3.Connection, account: str, rows: list,
                     currency: str | None = None, period_start: str | None = None,
                     period_end: str | None = None, opening_balance: str | None = None,
                     closing_balance: str | None = None, period_total: str | None = None,
                     market_value: str | None = None) -> dict[str, Any]:
    """[read] Which rows read from a statement the account lacks, by exact date and amount.
    Mirrors ``pf check-extraction --json``.

    The rows and optional totals are the submission ``import_extraction`` takes; no document is
    needed and nothing is imported. ``near_date`` on a missing row is only a hint."""
    submission = _submission(rows, currency=currency, period_start=period_start,
                             period_end=period_end, opening_balance=opening_balance,
                             closing_balance=closing_balance, period_total=period_total,
                             market_value=market_value)
    try:
        return importer.check_extraction(conn, account=account, submission=submission)
    except (ValueError, db.DbError, sqlite3.Error) as exc:
        raise ToolError(str(exc)) from exc


_PROFILES_HINT = ("set PF_PROFILES_FILE, or [paths].profiles_file in the config.toml (see "
                  "config.example.toml and profiles.example.toml)")


def _csv_profile(name: str | None) -> csvfile.Profile | None:
    if name is None:
        return None
    try:
        return csvfile.load_profile(config.resolve_profiles_file(), name)
    except config.NoProfilesFile as exc:
        raise ToolError(f"{exc} - {_PROFILES_HINT}") from exc
    except (config.ConfigError, csvfile.ProfileError) as exc:
        raise ToolError(str(exc)) from exc


_RULES_HINT = ("set PF_RULES_FILE, or [paths].rules_file in the config.toml (see "
               "config.example.toml and rules.example.toml)")

MCP_ROW_CAP = 200  # rows a dry-run categorize returns; rows_truncated counts the rest


def _rules_file(*, required: bool) -> Path | None:
    try:
        return config.resolve_rules_file()
    except config.NoRulesFile as exc:
        if required:
            raise ToolError(f"{exc} - {_RULES_HINT}") from exc
        return None
    except config.ConfigError as exc:
        raise ToolError(str(exc)) from exc


def categorize(dry_run: bool = False, account: str | None = None, since: str | None = None,
               until: str | None = None) -> dict[str, Any]:
    """[write] Apply the owner's rules file. Mirrors ``pf categorize --json``.

    Reads the rules file, never edits it; manual categories are never changed. A dry run's
    ``rows`` is cut to ``MCP_ROW_CAP``; ``rows_truncated`` counts the rows left out.
    """
    dry_run = _flag(dry_run, "dry_run")
    rules_file = _rules_file(required=True)
    conn = _connect(readonly=False)
    try:
        result = _rules.categorize(conn, rules_file=rules_file, dry_run=dry_run,
                                   account=account, since=since, until=until)
    except (ValueError, db.DbError, sqlite3.Error) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        conn.close()
    if "rows" in result:  # a dry run: bound what the agent reads
        result["rows_truncated"] = max(0, len(result["rows"]) - MCP_ROW_CAP)
        result["rows"] = result["rows"][:MCP_ROW_CAP]
    return result


def txn_set_category(txn_ids: list[int], category: str | None = None) -> list[dict[str, Any]]:
    """[write] Set (manual) or clear (None) the category of up to 500 transactions, all or
    nothing. Mirrors ``pf txn set-category``."""
    if category is not None and not isinstance(category, str):
        raise ToolError("category must be a category path (a string) or null")
    conn = _connect(readonly=False)
    try:
        return _ledger.set_txn_category(conn, txn_ids=txn_ids, category=category)
    except (ValueError, db.DbError, sqlite3.Error) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        conn.close()


def txn_set_note(txn_id: int, note: str | None = None) -> dict[str, Any]:
    """[write] Set, replace or clear (None) one transaction's owner-written note; nothing else
    about it changes. Mirrors ``pf txn set-note --json``."""
    if note is not None and not isinstance(note, str):
        raise ToolError("note must be a string or null")
    conn = _connect(readonly=False)
    try:
        return _ledger.set_txn_note(conn, txn_id=txn_id, note=note)
    except (ValueError, db.DbError, sqlite3.Error) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        conn.close()


def txn_split(txn_id: int, parts: list, dry_run: bool = False) -> dict[str, Any]:
    """[write] Set or replace every part of one transaction (owner-approved itemizing), all
    or nothing; the transaction itself never changes. Mirrors ``pf txn split --json``; removing
    parts (``pf txn unsplit``) stays CLI-only."""
    dry_run = _flag(dry_run, "dry_run")
    conn = _connect(readonly=dry_run)
    try:
        return _ledger.split_txn(conn, txn_id=txn_id, submission={"parts": parts},
                                 dry_run=dry_run)
    except (ValueError, db.DbError, sqlite3.Error) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        conn.close()


def txn_set_tags(txn_ids: list[int], add: list[str] | None = None,
                 remove: list[str] | None = None) -> list[dict[str, Any]]:
    """[write] Add (manual) and/or remove existing tags on up to 500 transactions, all or
    nothing; never creates a tag. Mirrors ``pf txn set-tags --json``."""
    conn = _connect(readonly=False)
    try:
        return _ledger.set_txn_tags(conn, txn_ids=txn_ids, add=add, remove=remove)
    except (ValueError, db.DbError, sqlite3.Error) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        conn.close()


def import_batch_record_filed(batch_id: int, sha256: str) -> dict[str, Any]:
    """[write] Record that a batch's source file is filed in FilingCabinet; the sha256 must
    be the batch's own file hash. Idempotent. Mirrors ``pf batch record-filed --json``.

    One reference row, re-recordable, so no snapshot is taken. Touches no file.
    """
    conn = _connect(readonly=False)
    try:
        return _ledger.record_filed(conn, batch_id=batch_id, sha256=sha256)
    except (ValueError, db.DbError, sqlite3.Error) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        conn.close()


def balance_record_filed(account: str, as_of: str, sha256: str, source: str = "manual",
                         note: str | None = None) -> dict[str, Any]:
    """[write] Attach a FilingCabinet document (by sha256, with an optional note) to a stored
    manual or backfill balance; the amount never changes. Idempotent; a different note than
    the stored one is refused. Mirrors ``pf balance record-filed --json``.

    One reference row, so no snapshot is taken. Touches no file.
    """
    conn = _connect(readonly=False)
    try:
        return _balances.attach_document(conn, account=account, as_of=as_of, sha256=sha256,
                                         source=source, note=note)
    except (ValueError, db.DbError, sqlite3.Error) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        conn.close()


def txn_record_filed(txn_id: int, sha256: str, note: str | None = None) -> dict[str, Any]:
    """[write] Record a FilingCabinet document (by sha256, with an optional note), such as a
    receipt, against one transaction; the transaction never changes. Idempotent; a different
    note than the stored one is refused. Mirrors ``pf txn record-filed --json``.

    One reference row, so no snapshot is taken. Touches no file.
    """
    conn = _connect(readonly=False)
    try:
        return _ledger.record_txn_document(conn, txn_id=txn_id, sha256=sha256, note=note)
    except (ValueError, db.DbError, sqlite3.Error) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        conn.close()


def txn_record_order(txn_id: int, source: str, order: str) -> dict[str, Any]:
    """[write] Record a retailer order (the owner's source name and the retailer's order id)
    against one transaction; the transaction never changes. Idempotent. Mirrors
    ``pf txn record-order --json``.

    One reference row, so no snapshot is taken. Stores no order contents.
    """
    conn = _connect(readonly=False)
    try:
        return _ledger.record_txn_order(conn, txn_id=txn_id, source=source, order=order)
    except (ValueError, db.DbError, sqlite3.Error) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        conn.close()


def charge_list(conn: sqlite3.Connection, state: str = "unsettled", account: str | None = None,
                owner: str | None = None, limit: int = 100, offset: int = 0) -> dict[str, Any]:
    """[read] Unsettled charges with their state and age, and what is unsettled per currency.
    Mirrors ``pf charge list --json``."""
    try:
        return _charges.list_charges(conn, state=state, account=account, owner=owner,
                                     limit=limit, offset=offset)
    except (ValueError, db.DbError) as exc:
        raise ToolError(str(exc)) from exc


def charge_candidates(conn: sqlite3.Connection, charge_id: int | None = None) -> dict[str, Any]:
    """[read] Imported transactions that may be a recorded charge; matches nothing. Mirrors
    ``pf charge candidates --json``."""
    try:
        return _charges.find_candidates(conn, charge_id=charge_id)
    except (ValueError, db.DbError) as exc:
        raise ToolError(str(exc)) from exc


def _charge_write(fn, *, readonly: bool = False, **kwargs) -> dict[str, Any]:
    """Call one charge function on its own connection (read-only for a dry run)."""
    conn = _connect(readonly=readonly)
    try:
        return fn(conn, **kwargs)
    except (ValueError, db.DbError, sqlite3.Error) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        conn.close()


def charge_record(charged_on: str, amount: str, description: str, currency: str | None = None,
                  account: str | None = None, category: str | None = None,
                  tags: list[str] | None = None, note: str | None = None) -> dict[str, Any]:
    """[write] Record one purchase that is not imported yet; adds no transaction. Mirrors
    ``pf charge record --json``."""
    return _charge_write(_charges.record_charge, charged_on=charged_on, amount=amount,
                         description=description, currency=currency, account=account,
                         category=category, tags=tags, note=note)


def charge_update(charge_id: int, charged_on: str | None = None, amount: str | None = None,
                  currency: str | None = None, description: str | None = None,
                  account: str | None = None, category: str | None = None,
                  note: str | None = None, add_tags: list[str] | None = None,
                  remove_tags: list[str] | None = None,
                  clear: list[str] | None = None) -> dict[str, Any]:
    """[write] Correct a recorded charge, or set its account. Mirrors
    ``pf charge update --json``."""
    return _charge_write(_charges.update_charge, charge_id=charge_id, charged_on=charged_on,
                         amount=amount, currency=currency, description=description,
                         account=account, category=category, note=note, add_tags=add_tags,
                         remove_tags=remove_tags, clear=clear)


def charge_split(charge_id: int, parts: list, amount: str | None = None,
                 dry_run: bool = False) -> dict[str, Any]:
    """[write] Set or replace every part of a recorded charge, all or nothing. Mirrors
    ``pf charge split --json``; removing parts (``pf charge unsplit``) stays CLI-only."""
    dry_run = _flag(dry_run, "dry_run")
    return _charge_write(_charges.split_charge, readonly=dry_run, charge_id=charge_id,
                         submission={"parts": parts}, amount=amount, dry_run=dry_run)


def charge_record_filed(charge_id: int, sha256: str, note: str | None = None) -> dict[str, Any]:
    """[write] Record a FilingCabinet document (by sha256), such as a receipt, against a
    recorded charge. Idempotent. Mirrors ``pf charge record-filed --json``."""
    return _charge_write(_charges.record_charge_document, charge_id=charge_id, sha256=sha256,
                         note=note)


def charge_record_order(charge_id: int, source: str, order: str) -> dict[str, Any]:
    """[write] Record a retailer order against a recorded charge. Idempotent. Mirrors
    ``pf charge record-order --json``."""
    return _charge_write(_charges.record_charge_order, charge_id=charge_id, source=source,
                         order=order)


def charge_match(charge_id: int, txn_id: int, keep_category: str | None = None,
                 keep_note: str | None = None, keep_parts: str | None = None,
                 keep_document_notes: str | None = None,
                 dry_run: bool = False) -> dict[str, Any]:
    """[write] Match a recorded charge to the transaction the owner confirmed and carry its
    details over. Mirrors ``pf charge match --json``; undoing it (``pf charge unmatch``) stays
    CLI-only."""
    dry_run = _flag(dry_run, "dry_run")
    return _charge_write(_charges.match_charge, readonly=dry_run, charge_id=charge_id,
                         txn_id=txn_id, keep_category=keep_category, keep_note=keep_note,
                         keep_parts=keep_parts, keep_document_notes=keep_document_notes,
                         dry_run=dry_run)


def build_server():
    """The FastMCP server with every tool registered under its public name."""
    try:
        from mcp.server.fastmcp import FastMCP
    except ModuleNotFoundError as exc:
        raise SystemExit(
            "error: the MCP server needs the optional `mcp` SDK - install with "
            "`pip install personalfinance[mcp]` (or `pip install mcp`)."
        ) from exc

    server = FastMCP("personalfinance")
    # FastMCP takes no version argument; without this the SDK's own version is advertised.
    server._mcp_server.version = __version__

    def _run(fn):
        conn = _connect()
        try:
            return fn(conn)
        finally:
            conn.close()

    ro = {"readOnlyHint": True}

    @server.tool(name="status", annotations=ro)
    def status_tool() -> dict:
        return _run(status)

    @server.tool(name="owner_list", annotations=ro)
    def owner_list_tool() -> list[dict]:
        """Owners (whose money an account holds), with account counts; one is the default."""
        return _run(owner_list)

    @server.tool(name="account_list", annotations=ro)
    def account_list_tool(owner: str | None = None) -> list[dict]:
        """Accounts with their owner; pass owner (a name) to list only that owner's."""
        return _run(lambda conn: account_list(conn, owner))

    @server.tool(name="account_owner_history", annotations=ro)
    def account_owner_history_tool(account: str) -> list[dict]:
        """One account's owners over time, oldest first: effective_from (null for the
        initial period, i.e. from the beginning) and owner. A transaction posted on a change
        date belongs to the new owner."""
        return _run(lambda conn: account_owner_history(conn, account))

    @server.tool(name="category_list", annotations=ro)
    def category_list_tool() -> list[dict]:
        """Categories in tree order: path (levels separated by ':'), kind, parent path and
        the number of transactions assigned directly. Only the owner adds categories."""
        return _run(category_list)

    @server.tool(name="txn_list", annotations=ro)
    def txn_list_tool(
        account: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 100,
        offset: int = 0,
        owner: str | None = None,
        uncategorized: StrictBool = False,
        category: str | None = None,
        include_children: StrictBool = False,
        tag: str | None = None,
        has_note: StrictBool = False,
        has_parts: StrictBool = False,
        has_receipt: StrictBool = False,
        has_order: StrictBool = False,
    ) -> list[dict]:
        """Ledger transactions, newest first; amounts are integer minor units (cents).
        Each row names its account and its owner (the account's owner on the posting date,
        unless owner_overridden is true), its category path with category_source
        (manual, rule or null) and category_rule, its tags (name, source, rule) and its
        owner-written note (or null), parts only when itemized, and documents (the sha256
        and note of each FilingCabinet document, such as a receipt) and orders (the source
        and order id of each retailer order) only when it has some.
        Filter by account, owner, dates, uncategorized, a category path (include_children for
        its subcategories), a tag name, has_note, has_parts, has_receipt (only rows with
        documents) or has_order (only rows with orders). The category and tag filters also
        match a transaction's parts (a row with parts then has matched_parts, the positions
        of the matching parts; [] when only the transaction itself matched), and
        uncategorized treats an itemized transaction as categorized. Returns at most limit
        rows (default 100, max 1000; page with offset): use txn_count for the exact total."""
        return _run(lambda conn: txn_list(conn, account, since, until, limit, offset, owner,
                                          uncategorized, category, include_children, tag,
                                          has_note, has_parts, has_receipt, has_order))

    @server.tool(name="txn_count", annotations=ro)
    def txn_count_tool(
        account: str | None = None,
        since: str | None = None,
        until: str | None = None,
        owner: str | None = None,
        uncategorized: StrictBool = False,
        category: str | None = None,
        include_children: StrictBool = False,
        tag: str | None = None,
        has_note: StrictBool = False,
        has_parts: StrictBool = False,
        has_receipt: StrictBool = False,
        has_order: StrictBool = False,
    ) -> dict:
        """The exact number of ledger transactions matching any combination of the txn_list
        filters (has_parts, has_receipt and has_order included), independent of paging (limit
        and offset): {"total": N}."""
        return _run(lambda conn: txn_count(conn, account, since, until, owner, uncategorized,
                                           category, include_children, tag, has_note,
                                           has_parts, has_receipt, has_order))

    @server.tool(name="tag_list", annotations=ro)
    def tag_list_tool() -> list[dict]:
        """Tags by name with the number of transactions carrying each. Tags are flat
        labels across the category tree; only the owner adds or renames them."""
        return _run(tag_list)

    @server.tool(name="import_batch_list", annotations=ro)
    def import_batch_list_tool(unfiled: StrictBool = False) -> list[dict]:
        """Imported statement files, newest first, with their transaction counts, source_sha256
        and filingcabinet_sha256, the recorded FilingCabinet reference (null until recorded).
        unfiled=true returns only the files with no recorded reference."""
        return _run(lambda conn: import_batch_list(conn, unfiled))

    @server.tool(name="import_batch_lookup", annotations=ro)
    def import_batch_lookup_tool(batch_id: StrictInt | None = None,
                                 sha256: StrictStr | None = None,
                                 account: StrictStr | None = None) -> dict:
        """One imported statement file and its FilingCabinet reference: pass exactly one of
        batch_id or sha256 (a FilingCabinet document's hash). filingcabinet_sha256 is null
        until the file is recorded as filed; a sha256 matches only a recorded reference. One
        document may hold several accounts' statements, each its own batch sharing the hash:
        when several batches are linked to the sha256, pass account (the account's name) to
        choose one - the lookup never picks one by itself."""
        return _run(lambda conn: import_batch_lookup(conn, batch_id, sha256, account))

    @server.tool(name="transfer_candidates", annotations=ro)
    def transfer_candidates_tool(window_days: StrictInt = 3) -> dict:
        """Suggested transfers between the owner's own accounts: an out leg and an in leg
        with opposite amounts (integer minor units), the same currency, different accounts
        and posting dates at most window_days (0..31) apart. Buys, sales and reinvestments
        inside an investment account are left out. Unambiguous pairs and ambiguous
        groups (every option listed) are reported, never linked: only the owner confirms a
        transfer, with the CLI."""
        return _run(lambda conn: transfer_candidates(conn, window_days))

    @server.tool(name="transfer_list", annotations=ro)
    def transfer_list_tool() -> list[dict]:
        """Transfers the owner confirmed, newest first: each link's out and in legs,
        days_apart and cross_owner (the legs belong to different owners)."""
        return _run(transfer_list)

    period_doc = ("Period: month (YYYY-MM) or from_date/to_date (inclusive YYYY-MM-DD, either "
                  "may be omitted), never both; owner filters by each transaction's derived "
                  "owner. Amounts are integer minor units (cents), grouped by currency and "
                  "never summed across currencies; notes state what is excluded. An "
                  "itemized transaction is read by its parts (each part's category, amount "
                  "and tags plus the transaction's).")
    tag_doc = "tag keeps only the transactions with that tag (an existing name, any case). "

    @server.tool(name="report_spending", annotations=ro, description=(
        "Spending per category path and currency: expense-kind categories net of refunds, "
        "plus uncategorized outflows as (uncategorized). Linked transfers, income- and "
        "transfer-kind categories and uncategorized inflows are excluded. by is 'category' "
        "or 'tag'; grouping by tag is non-additive (a transaction with several tags is in "
        "each of their rows; total_minor counts it once). " + tag_doc + period_doc))
    def report_spending_tool(by: StrictStr = "category", month: str | None = None,
                             from_date: str | None = None, to_date: str | None = None,
                             owner: str | None = None, tag: str | None = None) -> dict:
        return _run(lambda conn: report_spending(conn, by, month, from_date, to_date, owner,
                                                 tag))

    @server.tool(name="report_cashflow", annotations=ro, description=(
        "Income, expenses (signed) and net per currency and month, over the income-kind, "
        "expense-kind and uncategorized lines. Transfer-kind lines are outside the net, in "
        "transfers_in_minor, transfers_out_minor (signed) and transfer_line_count. Linked "
        "transfers (both legs) and internal investment movements are excluded. by is 'month' "
        "or 'tag'; grouping by tag is "
        "non-additive (totals count each transaction once). " + tag_doc + period_doc))
    def report_cashflow_tool(month: str | None = None, from_date: str | None = None,
                             to_date: str | None = None, owner: str | None = None,
                             by: StrictStr = "month", tag: str | None = None) -> dict:
        return _run(lambda conn: report_cashflow(conn, month, from_date, to_date, owner, by,
                                                 tag))

    @server.tool(name="report_owner_ledger", annotations=ro, description=(
        "Money moved between owners: linked transfers whose legs have different derived "
        "owners (kind 'transfer', one row per transfer) and the account balance carried "
        "from the old owner to the new at each owner change (kind 'carried', dated on the "
        "change, naming the account), with a running balance per owner pair and currency "
        "that starts at 0 for the period (positive: the first-named owner is owed); owner "
        "keeps the pairs involving that owner. " + period_doc))
    def report_owner_ledger_tool(owner: str | None = None, month: str | None = None,
                                 from_date: str | None = None,
                                 to_date: str | None = None) -> dict:
        return _run(lambda conn: report_owner_ledger(conn, owner, month, from_date, to_date))

    @server.tool(name="report_net_worth", annotations=ro, description=(
        "Net worth from recorded balances (never from transactions): per account, its latest "
        "balance on or before as_of (YYYY-MM-DD, default today) with that balance's own "
        "date, source and age in days; subtotals per account group and a total per currency "
        "(integer minor units, never summed across currencies). Debts keep their ledger sign "
        "(negative) and are summed signed. On one date a statement balance wins over a "
        "manual one, which wins over a backfilled one. Accounts closed on or before a date "
        "are left out. every ('month' or 'quarter') adds a series at each month or quarter "
        "end up to as_of, starting at from_date (YYYY-MM-DD) or the first balance; without "
        "it the series is each date that has a balance. owner keeps one owner's accounts "
        "(the owner on each date); household (owner names) makes up the total, and the "
        "other owners' accounts are shown separately, outside it. Each account at as_of is "
        "flagged stale when its balance is more than stale_days days old (default 45, at "
        "least 0). reconciliation lists, per account, each pair of consecutive balances up "
        "to as_of whose transactions in between (after the first date, up to and including "
        "the second, linked transfers included) do not sum to the balance change; pairs with "
        "no transactions, and investment, retirement and valuation-only accounts, are "
        "skipped. A listed pair whose difference equals the rows dated within 3 days of one "
        "of its dates (all rows on the nearest dates, or one import batch's), or one such "
        "group at each date when exactly one combination fits, carries explained_by, a list "
        "of parts (boundary_as_of, counted, rows with txn_id, posted_on, amount_minor): the "
        "difference may be a period-boundary timing effect; it is not proof that no row is "
        "missing."))
    def report_net_worth_tool(as_of: str | None = None, every: StrictStr | None = None,
                              from_date: str | None = None, owner: str | None = None,
                              household: list[StrictStr] | None = None,
                              stale_days: StrictInt = _reports.STALE_DAYS) -> dict:
        return _run(lambda conn: report_net_worth(conn, as_of, every, from_date, owner,
                                                  household, stale_days))

    @server.tool(name="balance_lookup", annotations=ro)
    def balance_lookup_tool(sha256: StrictStr) -> list[dict]:
        """The stored balances a FilingCabinet document backs, by the document's sha256:
        account, date (as_of), source (manual or backfill), balance_minor and each balance's
        documents (sha256 and note). An error when no balance holds the reference; a
        statement file's reference is on its import batch (import_batch_lookup)."""
        return _run(lambda conn: balance_lookup(conn, sha256))

    @server.tool(name="txn_lookup", annotations=ro)
    def txn_lookup_tool(sha256: StrictStr | None = None, source: StrictStr | None = None,
                        order: StrictStr | None = None) -> list[dict]:
        """The transactions a reference is recorded against. Pass exactly one form: sha256
        (a FilingCabinet document, such as a receipt), or source and order together (a
        retailer order: the owner's source name in any case, and the order id as text, case
        exact). Newest first, in the txn_list row shape: each row's documents lists every
        document it holds (sha256 and note) and its orders every order (source and order).
        An empty list when no transaction holds the reference. A statement file's reference is
        on its import batch (import_batch_lookup), a balance's on the balance
        (balance_lookup)."""
        return _run(lambda conn: txn_lookup(conn, sha256, source, order))

    @server.tool(name="paths", annotations=ro)
    def paths_tool() -> dict:
        """Resolved locations of the database, inbox, documents, backup and playbooks
        directories and the rules file, each with whether it exists (path null when not
        configured). Opens no database."""
        return paths()

    @server.tool(name="import_file", annotations={"readOnlyHint": False,
                                                  "destructiveHint": False,
                                                  "idempotentHint": True})
    def import_file_tool(file: str, account: str, dry_run: bool = False,
                         profile: str | None = None) -> dict:
        """Import one OFX/QFX or CSV statement file from the inbox directory into a named
        account. A .csv file needs profile (the owner's CSV mapping profile name).

        Run with dry_run=true first and show the owner the counts. Conflicts are reported,
        never resolved; report them to the owner verbatim, and report any warnings (such as
        an unbound CSV import). For an investment statement also show balance_parts (cash,
        positions, total, cash rule) so the owner can compare with the broker's site. When a
        warning says the cash may be counted twice, a real import is refused here: the owner
        runs `pf import <file> --account <name> --avail-cash add|omit` in the CLI. Show
        income_pairs too (a reinvestment and the INCOME entry that pays for it, by position,
        date and amount), so the owner can spot a wrong pair. Pass on a warning that a
        reinvestment's income is counted twice: the owner fixes it in the CLI.
        """
        return import_file(file, account, dry_run, profile)

    @server.tool(name="import_extraction", annotations={"readOnlyHint": False,
                                                        "destructiveHint": False,
                                                        "idempotentHint": True})
    def import_extraction_tool(document: StrictStr, account: StrictStr, rows: list[dict],
                               dry_run: StrictBool = False, currency: StrictStr | None = None,
                               period_start: StrictStr | None = None,
                               period_end: StrictStr | None = None,
                               opening_balance: StrictStr | None = None,
                               closing_balance: StrictStr | None = None,
                               period_total: StrictStr | None = None,
                               market_value: StrictStr | None = None) -> dict:
        """Import the transactions you read from one statement document (a PDF in the inbox
        directory) for an account with no OFX/QFX or CSV download, or with history older than
        its download reaches. The document is only hashed, never read by the engine. Each row:
        posted_on (YYYY-MM-DD), amount (decimal text, account-relative: positive into the
        account, negative out), description, and optional payee and currency. Give the
        statement's totals whenever it shows them: opening_balance and closing_balance (both,
        ledger sign: a debt owed is negative) and/or period_total; rows that do not sum to
        them are refused. Mask any account or card number to its last 4 digits.
        For an investment or retirement account statement, give every row (or none) an
        investment object: action buy|sell|reinvest|income|expense|cash and optional units
        and unit_price as text. A buy must be negative and a sell positive. Include the
        internal rows (buy, sell, reinvest: left out of spending and cash flow); a dividend
        reinvested is two rows (income +, reinvest -). Give period_total as the net cash
        movement, and the statement's value as market_value with period_end, never as
        opening_balance/closing_balance. A later OFX import overlapping the same dates is not
        matched against these rows: tell the owner. Run with dry_run=true first, show the owner
        the counts, the reconciliation, internal_rows, the balance snapshot and any warnings,
        and commit only after the owner agrees."""
        return import_extraction(document, account, rows, dry_run, currency, period_start,
                                 period_end, opening_balance, closing_balance, period_total,
                                 market_value)

    @server.tool(name="check_extraction", annotations=ro)
    def check_extraction_tool(account: StrictStr, rows: list[dict],
                              currency: StrictStr | None = None,
                              period_start: StrictStr | None = None,
                              period_end: StrictStr | None = None,
                              opening_balance: StrictStr | None = None,
                              closing_balance: StrictStr | None = None,
                              period_total: StrictStr | None = None,
                              market_value: StrictStr | None = None) -> dict:
        """Check the rows you read from a statement against an account's transactions, to find
        rows its download left out. Never imports anything. Rows and totals are as for
        import_extraction: amount is decimal text, positive into the account and negative out;
        posted_on is the posting date when the statement prints two dates (the trade date for
        a buy or a sale). A row matches one transaction of the same date and amount, whatever
        its description; missing lists the others. near_date on a missing row is the date of
        an unmatched transaction of the same amount at most 5 days away: only a hint that it
        may be the same one, and the row still counts as missing. Show the owner the missing
        rows and every warning; add no row on the strength of the result."""
        return _run(lambda conn: check_extraction(
            conn, account, rows, currency, period_start, period_end, opening_balance,
            closing_balance, period_total, market_value))

    @server.tool(name="categorize", annotations={"readOnlyHint": False,
                                                 "destructiveHint": False,
                                                 "idempotentHint": True})
    def categorize_tool(dry_run: StrictBool = False, account: str | None = None,
                        since: str | None = None, until: str | None = None) -> dict:
        """Apply the owner's private rules file (first matching rule wins) to uncategorized
        and rule-assigned transactions; manual categories are never changed. Run with
        dry_run=true first and show the owner the counts and the listed rows (rows that would
        be assigned, changed or cleared, or have rule tags changed; at most 200,
        rows_truncated counts the rest)."""
        return categorize(dry_run, account, since, until)

    @server.tool(name="txn_set_category", annotations={"readOnlyHint": False,
                                                       "destructiveHint": True,
                                                       "idempotentHint": False})
    def txn_set_category_tool(txn_ids: list[StrictInt],
                              category: StrictStr | None = None) -> list[dict]:
        """Set the category (an existing path) of up to 500 transactions as a manual choice,
        or clear it with category=null; all or nothing. A returned row carries documents
        and orders when the transaction has some. Only for assignments the owner approved."""
        return txn_set_category(txn_ids, category)

    @server.tool(name="import_batch_record_filed", annotations={"readOnlyHint": False,
                                                                "destructiveHint": False,
                                                                "idempotentHint": True})
    def import_batch_record_filed_tool(batch_id: StrictInt, sha256: StrictStr) -> dict:
        """Record that an import batch's statement file is filed in FilingCabinet. Call it
        only after FilingCabinet confirms it holds a document with this exact sha256; the
        sha256 must equal the batch's source_sha256. Records a reference only: it never
        reads, moves or deletes a file. Remove the file from the inbox only after this
        succeeds and import_batch_lookup shows the reference."""
        return import_batch_record_filed(batch_id, sha256)

    @server.tool(name="txn_set_tags", annotations={"readOnlyHint": False,
                                                   "destructiveHint": True,
                                                   "idempotentHint": False})
    def txn_set_tags_tool(txn_ids: list[StrictInt], add: list[StrictStr] | None = None,
                          remove: list[StrictStr] | None = None) -> list[dict]:
        """Add existing tags to (as a manual choice) and/or remove tags from up to 500
        transactions; all or nothing, and the category is never changed. Never creates a
        tag: only the owner adds tags, with the CLI. A removed tag that a rule still
        matches comes back on the next categorize. A returned row carries documents and
        orders when the transaction has some. Only for changes the owner approved."""
        return txn_set_tags(txn_ids, add, remove)

    @server.tool(name="balance_record_filed", annotations={"readOnlyHint": False,
                                                           "destructiveHint": False,
                                                           "idempotentHint": True})
    def balance_record_filed_tool(account: StrictStr, as_of: StrictStr, sha256: StrictStr,
                                  source: StrictStr = "manual",
                                  note: StrictStr | None = None) -> dict:
        """Record that a hand-entered (source manual) or backfilled (source backfill)
        balance of an account on as_of (YYYY-MM-DD) was read from a FilingCabinet document.
        Call it only after FilingCabinet confirms it holds a document with this exact
        sha256. note is an optional short label (at most 200 characters). The balance never
        changes; attaching the same sha256 again is a no-op, and a different note than the
        stored one is refused (only the owner can detach, with the CLI). Records a reference
        only: it never reads, moves or deletes a file."""
        return balance_record_filed(account, as_of, sha256, source, note)

    @server.tool(name="txn_set_note", annotations={"readOnlyHint": False,
                                                   "destructiveHint": True,
                                                   "idempotentHint": False})
    def txn_set_note_tool(txn_id: StrictInt, note: StrictStr | None = None) -> dict:
        """Set or replace the owner-written note of one transaction, or clear it with
        note=null. A note is at most 200 characters, with no control or format characters
        and no run of 9 or more digits (an account or card number is never stored). It
        never changes the category, tags, owner or amount. The returned row carries
        documents and orders when the transaction has some. Only for text the owner approved."""
        return txn_set_note(txn_id, note)

    @server.tool(name="txn_split", annotations={"readOnlyHint": False,
                                                "destructiveHint": True,
                                                "idempotentHint": False})
    def txn_split_tool(txn_id: StrictInt, parts: list[dict],
                       dry_run: StrictBool = False) -> dict:
        """Itemize one transaction into parts (for example the lines of a receipt), setting
        or replacing all of its parts at once; the transaction's own amount, category, tags
        and note never change. Each part: amount (decimal text in the transaction's currency,
        non-zero, either sign), category (an existing path), optional label (at most 200
        characters, no control characters, no run of 9 or more digits) and optional tags
        (existing tag names; never created here). The amounts must sum exactly to the
        transaction's amount; 1..500 parts. A confirmed transfer leg and an investment-statement
        row cannot be itemized. Run with dry_run=true first, show the owner the parts and their
        sum, and write only parts the owner approved. Removing parts is the owner's, with the
        CLI (`pf txn unsplit`)."""
        return txn_split(txn_id, parts, dry_run)

    @server.tool(name="txn_record_filed", annotations={"readOnlyHint": False,
                                                       "destructiveHint": False,
                                                       "idempotentHint": True})
    def txn_record_filed_tool(txn_id: StrictInt, sha256: StrictStr,
                              note: StrictStr | None = None) -> dict:
        """Record that a FilingCabinet document, such as a receipt, belongs to one
        transaction. Call it only after FilingCabinet confirms it holds a document with this
        exact sha256, and only for a transaction, document and note the owner approved:
        nothing here can check that the document belongs to the transaction. note is an
        optional short label (at most 200 characters, no control or format characters, no run
        of 9 or more digits). The transaction never changes; recording the same sha256 again
        is a no-op, and a different note than the stored one is refused. Removing a reference
        is the owner's, with the CLI (`pf txn detach-filed`). Records a reference only: it
        never reads, moves or deletes a file."""
        return txn_record_filed(txn_id, sha256, note)

    @server.tool(name="txn_record_order", annotations={"readOnlyHint": False,
                                                       "destructiveHint": False,
                                                       "idempotentHint": True})
    def txn_record_order_tool(txn_id: StrictInt, source: StrictStr, order: StrictStr) -> dict:
        """Record that a retailer order was paid by one transaction. Call it only for a
        transaction and order the owner approved: nothing here can check that the order
        belongs to the transaction. source is the owner's own short name for the retailer
        (reuse the name already in use; case is ignored; at most 32 letters, digits, '.', '_'
        or '-', no run of 9 or more digits). order is the retailer's order id as text, never a
        number, case kept (at most 64 characters, no control or format characters, no run of
        13 or more digits). No order contents are stored. The transaction never changes, and
        recording the same order again is a no-op. Removing a reference is the owner's, with
        the CLI (`pf txn detach-order`)."""
        return txn_record_order(txn_id, source, order)

    @server.tool(name="charge_list", annotations=ro)
    def charge_list_tool(state: StrictStr = "unsettled", account: str | None = None,
                         owner: str | None = None, limit: StrictInt = 100,
                         offset: StrictInt = 0) -> dict:
        """Charges the owner recorded before their transaction was imported, newest first, with
        their state (recorded, or posted once matched), age_days and details. state is
        unsettled (default), recorded, posted or all. unsettled_totals gives a count and total
        per currency, with the share that has no account. They are not transactions: no report,
        balance or txn_list total includes them. An account or owner filter leaves out charges
        with no account (no_account_left_out counts them); such a charge has no owner."""
        return _run(lambda conn: charge_list(conn, state, account, owner, limit, offset))

    @server.tool(name="charge_candidates", annotations=ro)
    def charge_candidates_tool(charge_id: StrictInt | None = None) -> dict:
        """Imported transactions that may be a recorded charge (one, or all of them): same
        currency, sign and known account, posted 3 days before to 14 days after, within 25% of
        the amount. Each shows amount_difference_minor (posted minus recorded), days_after and
        also_candidate_for. A charge with none has opposite_sign_count when rows would fit with
        its sign reversed: ask the owner whether the sign is wrong. Suggestions only: show them
        to the owner, who confirms each pair."""
        return _run(lambda conn: charge_candidates(conn, charge_id))

    adds = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False}
    adds_once = {**adds, "idempotentHint": True}
    replaces = {**adds, "destructiveHint": True}

    @server.tool(name="charge_record", annotations=adds)
    def charge_record_tool(charged_on: StrictStr, amount: StrictStr, description: StrictStr,
                           currency: StrictStr | None = None, account: StrictStr | None = None,
                           category: StrictStr | None = None, tags: list[StrictStr] | None = None,
                           note: StrictStr | None = None) -> dict:
        """Record one purchase or refund that is not imported yet, with only values the owner
        approved. It adds no transaction. charged_on is YYYY-MM-DD, not in the future; amount is
        decimal text, negative = money out. Leave account out when it is not known (currency is
        then required). category and tags must exist. description and note: at most 200
        characters, no control or format characters, no run of 9 or more digits.
        possible_duplicates lists unsettled charges with the same date, amount and currency."""
        return charge_record(charged_on, amount, description, currency, account, category, tags,
                             note)

    @server.tool(name="charge_update", annotations=replaces)
    def charge_update_tool(charge_id: StrictInt, charged_on: StrictStr | None = None,
                           amount: StrictStr | None = None, currency: StrictStr | None = None,
                           description: StrictStr | None = None,
                           account: StrictStr | None = None, category: StrictStr | None = None,
                           note: StrictStr | None = None,
                           add_tags: list[StrictStr] | None = None,
                           remove_tags: list[StrictStr] | None = None,
                           clear: list[StrictStr] | None = None) -> dict:
        """Correct a recorded charge, for example to name its account once known. A field left
        out stays; clear empties any of account, category and note. With parts, change the
        amount through charge_split. A posted charge is frozen. Only for changes the owner
        approved."""
        return charge_update(charge_id, charged_on, amount, currency, description, account,
                             category, note, add_tags, remove_tags, clear)

    @server.tool(name="charge_split", annotations=replaces)
    def charge_split_tool(charge_id: StrictInt, parts: list[dict],
                          amount: StrictStr | None = None, dry_run: StrictBool = False) -> dict:
        """Itemize a recorded charge, setting or replacing all of its parts at once; a part is
        as in txn_split. The amounts must sum to the charge's amount, or to amount when given,
        which then becomes the charge's amount: use that to settle a different posted amount the
        way the owner says. Run with dry_run=true first and write only parts the owner approved.
        Removing parts is the owner's, with the CLI (`pf charge unsplit`)."""
        return charge_split(charge_id, parts, amount, dry_run)

    @server.tool(name="charge_record_filed", annotations=adds_once)
    def charge_record_filed_tool(charge_id: StrictInt, sha256: StrictStr,
                                 note: StrictStr | None = None) -> dict:
        """Record that a FilingCabinet document, such as a receipt, belongs to a recorded
        charge, under the rules of txn_record_filed: only after FilingCabinet confirms it holds
        this exact sha256, and only for a charge, document and note the owner approved. A match
        carries it to the transaction. It never reads, moves or deletes a file."""
        return charge_record_filed(charge_id, sha256, note)

    @server.tool(name="charge_record_order", annotations=adds_once)
    def charge_record_order_tool(charge_id: StrictInt, source: StrictStr,
                                 order: StrictStr) -> dict:
        """Record that a recorded charge paid for a retailer order, under the rules of
        txn_record_order (source is the owner's own short name for the retailer, order its id as
        text), only for a charge and order the owner approved. A match carries it over."""
        return charge_record_order(charge_id, source, order)

    @server.tool(name="charge_match", annotations=replaces)
    def charge_match_tool(charge_id: StrictInt, txn_id: StrictInt,
                          keep_category: StrictStr | None = None,
                          keep_note: StrictStr | None = None,
                          keep_parts: StrictStr | None = None,
                          keep_document_notes: StrictStr | None = None,
                          dry_run: StrictBool = False) -> dict:
        """Match a recorded charge to its imported transaction and carry its details over. Only for
        a pair the owner confirmed, even when there is only one candidate: nothing here can detect
        a wrong pair. Run with dry_run=true first and show the owner the difference, what is
        carried, replaced_category (a rule's category the charge's replaces), category_unused
        (true: the transaction is already split, so reports use its parts and the category changes
        no figure), every conflict and the refusal. Each conflict needs the owner's choice,
        transaction or charge, in keep_category, keep_note, keep_parts or keep_document_notes. The
        transaction's date, amount, description and owner never change. Undoing a match is the
        owner's, with the CLI (`pf charge unmatch`)."""
        return charge_match(charge_id, txn_id, keep_category, keep_note, keep_parts,
                            keep_document_notes, dry_run)

    return server


def main() -> None:  # pragma: no cover - stdio entry point
    build_server().run()


if __name__ == "__main__":  # pragma: no cover
    main()



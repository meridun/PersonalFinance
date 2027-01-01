"""`pf` / `personalfinance` command-line entry point.

Commands: migrate, status, owner add|list|rename, account add|list|set-owner|set-group|
rename|set-dates|owner-history|unset-owner-change|binding-history, category add|list|rename, tag
add|list|rename, categorize, backup, restore, import, import-extraction, check-extraction,
paths, txn
list|show|set-owner|set-category|set-tags|set-note|split|unsplit|record-filed|detach-filed|
record-order|detach-order|lookup|list-doubled-income|drop-doubled-income|restore-reinvest-income,
transfer candidates|confirm|unlink|dismiss|undismiss|list, batch
list|lookup|record-filed|reconcile-filed|detach|revert, balance add|remove|list|backfill|
record-filed|detach|lookup, charge record|update|split|unsplit|record-filed|detach-filed|
record-order|detach-order|list|candidates|match|unmatch|remove, report
spending|cashflow|owner-ledger|net-worth.
DB path resolution: --db flag > PF_DB env var > config.toml [paths].data_dir +
/personalfinance.db. Backup directory: --backup-dir flag > PF_BACKUP_DIR env var > config.toml
[paths].backup_dir. Inbox (downloaded statements): --inbox-dir flag > PF_INBOX_DIR env var >
config.toml [paths].inbox_dir. Documents (statement PDFs and other account documents, never
imported): --documents-dir flag > PF_DOCUMENTS_DIR env var > config.toml
[paths].documents_dir. Playbooks (private retrieval notes): --playbooks-dir flag >
PF_PLAYBOOKS_DIR env var > config.toml [paths].playbooks_dir. Rules file (private
categorization rules): --rules-file flag > PF_RULES_FILE env var > config.toml
[paths].rules_file. Config path: --config flag >
PF_CONFIG env var > ./config.toml (see :mod:`personalfinance.config`). `paths` reports these
locations without opening the database.

Expected failures (bad config, missing or foreign database, schema rejections) print one
``error: ...`` line to stderr and exit 1. Only `migrate` may create a database or change its
schema, and it snapshots an existing database before applying pending migrations; `restore`
replaces a database file wholesale (moving the old one aside) and never migrates; `backup`
only reads the database (see :mod:`personalfinance.backup`). `import` adds ledger rows from one
statement file in a single transaction (see :mod:`personalfinance.importer`) and, when it
inserted any, snapshots the database; a missing backup directory or a failed snapshot is a
``warning:`` line, not an error, because the import is already committed. With a rules file
configured, `import` categorizes the new rows; a missing or invalid rules file is a
``warning:`` and the rows stay uncategorized. `categorize` re-applies the rules file.
`import-extraction` does the same with the rows an agent extracted from a statement document
(see :mod:`personalfinance.extraction`). `check-extraction` only reads: it lists the rows of such
a submission that the account lacks, and exits 0 whether or not any are missing.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from . import (
    __version__,
    accounts,
    backup,
    balances,
    categories,
    charges,
    config,
    csvfile,
    db,
    extraction,
    filing,
    importer,
    ledger,
    money,
    reinvest,
    reports,
    rules,
    tags,
    transfers,
)
from .text import sanitize_text


class CliError(RuntimeError):
    """A failure to report as ``error: <message>`` with exit code 1."""


def _warn(message: str) -> None:
    """One ``warning:`` line on stderr, with unsafe characters neutralised."""
    print(f"warning: {sanitize_text(message)}", file=sys.stderr)


def _db_path(args: argparse.Namespace) -> Path:
    try:
        return config.resolve_db_path(args.db, args.config)
    except config.NoDatabasePath as exc:
        raise CliError(
            f"{exc} - pass --db, set PF_DB, or set [paths].data_dir in config.toml "
            "(--config / PF_CONFIG; see config.example.toml)"
        ) from exc


_BACKUP_DIR_HINT = (
    "pass --backup-dir, set PF_BACKUP_DIR, or set [paths].backup_dir in config.toml "
    "(--config / PF_CONFIG; see config.example.toml)"
)


def _backup_dir(args: argparse.Namespace) -> Path:
    try:
        return config.resolve_backup_dir(args.backup_dir, args.config)
    except config.NoBackupDir as exc:
        raise CliError(f"{exc} - {_BACKUP_DIR_HINT}") from exc


def _needs_pre_migrate_backup(db_path: Path, migrations_dir: str | Path) -> bool:
    """True for an existing PersonalFinance database with pending migrations.

    A new or empty file has nothing to protect, and a foreign one is refused by
    :func:`db.migrate` itself, so neither needs a snapshot.
    """
    if not db.database_exists(db_path):
        return False
    conn = db.connect_readonly(db_path)
    try:
        if "schema_migrations" not in db._user_tables(conn):
            return False
        return bool(db.pending_migrations(conn, migrations_dir))
    finally:
        conn.close()


def _cmd_migrate(args: argparse.Namespace) -> int:
    db_path = _db_path(args)
    migrations_dir = args.migrations_dir or db.DEFAULT_MIGRATIONS_DIR
    if not args.no_backup and _needs_pre_migrate_backup(db_path, migrations_dir):
        try:
            backup_dir = config.resolve_backup_dir(args.backup_dir, args.config)
        except config.NoBackupDir as exc:
            raise CliError(
                f"{exc}; the database has pending migrations and is snapshotted first - "
                f"{_BACKUP_DIR_HINT}, or pass --no-backup to migrate without a snapshot"
            ) from exc
        keep_last = config.resolve_keep_last(args.config)
        snapshot = backup.create_backup(db_path, backup_dir)
        print(f"snapshot {snapshot}")
        try:
            pruned = backup.prune(backup_dir, keep_last, protect=snapshot)
        except OSError as exc:
            _warn(f"pruning old snapshots failed: {exc}")
        else:
            print(f"pruned {len(pruned)} old snapshot(s)")
    conn = db.connect(db_path)
    try:
        applied = db.migrate(conn, migrations_dir)
    finally:
        conn.close()
    if applied:
        for name in applied:
            print(f"applied {name}")
    else:
        print("up to date")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args))
    try:
        result = db.status(conn)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"schema: {result['schema_version']} ({result['migrations_applied']} applied)")
    for table, count in result["counts"].items():
        print(f"  {table:<20} {count}")
    return 0


def _cmd_account_add(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        account = accounts.add_account(
            conn,
            name=args.name,
            type=args.type,
            owner=args.owner,
            institution=args.institution,
            currency=args.currency,
            opened_on=args.opened,
            closed_on=args.closed,
            group=args.group,
            valuation_only=args.valuation_only,
        )
    finally:
        conn.close()
    print(f"added account #{account['account_id']}: {account['name']} ({account['type']}), "
          f"owner {sanitize_text(account['owner'])}")
    return 0


def _cmd_account_list(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args))
    try:
        rows = accounts.list_accounts(conn, owner=args.owner)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        if args.owner is not None:
            print("no accounts for this owner")
        else:
            print("no accounts yet - `pf account add --name <name> --type <type>`")
        return 0
    for a in rows:
        inst = f"  @ {sanitize_text(a['institution'])}" if a["institution"] else ""
        owner = f"  owner {sanitize_text(a['owner'])}"
        group = f"  group {sanitize_text(a['group'])}"
        valuation = "  valuation-only" if a["valuation_only"] else ""
        closed = f"  closed {a['closed_on']}" if a["closed_on"] else ""
        print(f"#{a['account_id']}  {sanitize_text(a['name'])}  {a['type']}  {a['currency']}"
              f"{inst}{owner}{group}{valuation}{closed}")
    return 0


def _cmd_account_set_owner(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        account = accounts.set_account_owner(conn, account=args.account, owner=args.owner,
                                             effective_from=args.from_date,
                                             from_beginning=args.from_beginning)
    finally:
        conn.close()
    if args.from_beginning:
        print(f"account #{account['account_id']}: {sanitize_text(account['name'])} belongs to "
              f"{sanitize_text(account['set_owner'])} from the beginning (current owner "
              f"{sanitize_text(account['owner'])})")
    elif account["effective_from"] is None:
        print(f"account #{account['account_id']}: {sanitize_text(account['name'])} now "
              f"belongs to {sanitize_text(account['owner'])}")
    else:
        print(f"account #{account['account_id']}: {sanitize_text(account['name'])} belongs to "
              f"{sanitize_text(account['set_owner'])} from {account['effective_from']} "
              f"(current owner {sanitize_text(account['owner'])})")
    return 0


def _cmd_account_set_group(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        account = accounts.set_account_group(conn, account=args.account,
                                             group=None if args.clear else args.group)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(account, indent=2))
        return 0
    default = " (default)" if account["account_group"] is None else ""
    print(f"account #{account['account_id']}: {sanitize_text(account['name'])} group "
          f"{sanitize_text(account['group'])}{default}")
    return 0


def _cmd_account_rename(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        old = accounts.get_account(conn, accounts._account_id(conn, args.account))["name"]
        account = accounts.rename_account(conn, account=args.account, name=args.name)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(account, indent=2))
        return 0
    print(f"account #{account['account_id']}: renamed {sanitize_text(old)} to "
          f"{sanitize_text(account['name'])}")
    return 0


def _cmd_account_set_dates(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        account = accounts.set_account_dates(conn, account=args.account, opened_on=args.opened,
                                             closed_on=args.closed, reopen=args.reopen)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(account, indent=2))
        return 0
    closed = f"closed {account['closed_on']}" if account["closed_on"] else "open"
    print(f"account #{account['account_id']}: {sanitize_text(account['name'])} opened "
          f"{account['opened_on'] or 'unknown'}, {closed}")
    return 0


def _cmd_account_owner_history(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args))
    try:
        rows = accounts.owner_history(conn, account=args.account)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    for p in rows:
        print(f"{p['effective_from'] or 'beginning':<10}  {sanitize_text(p['owner'])}")
    return 0


def _cmd_account_binding_history(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args))
    try:
        rows = importer.binding_history(conn, account=args.account)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    for b in rows:
        parts = [b["bound_at"], b["system"], f"{b['kind']:<6}"]
        if b["effective_from"]:
            parts.append(f"from {b['effective_from']}")
        if b["label"]:
            parts.append(sanitize_text(b["label"]))
        print("  ".join(parts).rstrip())
    return 0


def _cmd_account_unset_owner_change(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        account = accounts.unset_owner_change(conn, account=args.account,
                                              effective_from=args.from_date)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(account, indent=2))
        return 0
    merged = account["merged_boundary"]
    also = ("" if merged is None else f"; the change on {merged} was removed too, since the "
            "owner before and after was the same")
    print(f"account #{account['account_id']}: {sanitize_text(account['name'])} - owner change on "
          f"{args.from_date} removed{also} (current owner {sanitize_text(account['owner'])})")
    return 0


def _cmd_owner_add(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        owner = accounts.add_owner(conn, name=args.name)
    finally:
        conn.close()
    print(f"added owner #{owner['owner_id']}: {sanitize_text(owner['name'])}")
    return 0


def _cmd_owner_list(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args))
    try:
        rows = accounts.list_owners(conn)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    for o in rows:
        default = "  (default)" if o["is_default"] else ""
        print(f"#{o['owner_id']}  {sanitize_text(o['name'])}  {o['account_count']} "
              f"account(s){default}")
    return 0


def _cmd_owner_rename(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        owner = accounts.rename_owner(conn, name=args.name, to=args.to)
    finally:
        conn.close()
    print(f"renamed owner #{owner['owner_id']} to {sanitize_text(owner['name'])}")
    return 0


def _cmd_backup(args: argparse.Namespace) -> int:
    db_path = _db_path(args)
    backup_dir = _backup_dir(args)
    keep_last = None if args.no_prune else config.resolve_keep_last(args.config)
    snapshot = backup.create_backup(db_path, backup_dir)
    pruned: list[Path] = []
    if keep_last is not None:
        try:
            pruned = backup.prune(backup_dir, keep_last, protect=snapshot)
        except OSError as exc:
            raise CliError(
                f"snapshot {snapshot} was written, but pruning old snapshots failed: {exc}"
            ) from exc
    if args.json:
        print(json.dumps({"snapshot": str(snapshot), "pruned": [str(p) for p in pruned]},
                         indent=2))
        return 0
    print(f"snapshot {snapshot}")
    if args.no_prune:
        print("pruning skipped (--no-prune)")
    else:
        print(f"pruned {len(pruned)} old snapshot(s)")
    return 0


def _snapshot_path(args: argparse.Namespace) -> Path:
    """The snapshot argument; a bare file name not found in cwd is looked up in the backup dir."""
    path = Path(args.snapshot)
    if path.name != args.snapshot or path.exists():
        return path
    try:
        return config.resolve_backup_dir(args.backup_dir, args.config) / path
    except config.NoBackupDir as exc:
        raise CliError(
            f"snapshot not found: {path} (not in the current directory, and {exc} - "
            f"{_BACKUP_DIR_HINT})"
        ) from exc


_INBOX_DIR_HINT = (
    "pass --inbox-dir, set PF_INBOX_DIR, or set [paths].inbox_dir in config.toml "
    "(--config / PF_CONFIG; see config.example.toml)"
)


def _import_path(name: str, args: argparse.Namespace) -> Path:
    """The file argument ``name``; a bare file name not found in cwd is looked up in the inbox
    dir."""
    path = Path(name)
    if path.name != name or path.exists():
        return path
    try:
        return config.resolve_inbox_dir(args.inbox_dir, args.config) / path
    except config.NoInboxDir as exc:
        raise CliError(
            f"file not found: {path} (not in the current directory, and {exc} - "
            f"{_INBOX_DIR_HINT})"
        ) from exc


_RULES_FILE_HINT = (
    "pass --rules-file, set PF_RULES_FILE, or set [paths].rules_file in config.toml "
    "(--config / PF_CONFIG; see config.example.toml and rules.example.toml)"
)

DRY_RUN_ROW_CAP = 50  # row lines a text `categorize --dry-run` prints; --json lists all


def _rules_file(args: argparse.Namespace, *, required: bool) -> Path | None:
    """The configured rules file; None when there is none, unless ``required``."""
    try:
        return config.resolve_rules_file(args.rules_file, args.config)
    except config.NoRulesFile as exc:
        if required:
            raise CliError(f"{exc} - {_RULES_FILE_HINT}") from exc
        return None


_PROFILES_FILE_HINT = (
    "pass --profiles-file, set PF_PROFILES_FILE, or set [paths].profiles_file in config.toml "
    "(--config / PF_CONFIG; see config.example.toml and profiles.example.toml)"
)


def _csv_profile(args: argparse.Namespace) -> csvfile.Profile | None:
    """The CSV mapping profile named by ``--profile``; None without one."""
    if args.profile is None:
        return None
    try:
        path = config.resolve_profiles_file(args.profiles_file, args.config)
    except config.NoProfilesFile as exc:
        raise CliError(f"{exc} - {_PROFILES_FILE_HINT}") from exc
    try:
        return csvfile.load_profile(path, args.profile)
    except csvfile.ProfileError as exc:
        raise CliError(str(exc)) from exc


def _cmd_import(args: argparse.Namespace) -> int:
    db_path = _db_path(args)
    file_path = _import_path(args.file, args)
    rules_file = _rules_file(args, required=False)
    profile = _csv_profile(args)
    conn = db.open_existing(db_path, readonly=False)
    try:
        result = importer.import_statement(
            conn, file_path, account=args.account, key_path=importer.key_path_for(db_path),
            profile=profile, dry_run=args.dry_run, rebind_account=args.rebind_account,
            rules_file=rules_file, rebind_label=args.rebind_label, rebind_from=args.rebind_from,
            avail_cash=args.avail_cash,
        )
    finally:
        conn.close()
    return _finish_import(args, db_path, result)


def _cmd_import_extraction(args: argparse.Namespace) -> int:
    db_path = _db_path(args)
    document = _import_path(args.document, args)
    submission = extraction.load_submission_file(args.submission)
    rules_file = _rules_file(args, required=False)
    conn = db.open_existing(db_path, readonly=False)
    try:
        result = importer.import_extraction(conn, document, account=args.account,
                                            submission=submission, dry_run=args.dry_run,
                                            rules_file=rules_file, add_missing=args.add_missing)
    finally:
        conn.close()
    return _finish_import(args, db_path, result)


def _cmd_check_extraction(args: argparse.Namespace) -> int:
    db_path = _db_path(args)
    submission = extraction.load_submission_file(args.submission)
    conn = db.open_existing(db_path, readonly=True)
    try:
        result = importer.check_extraction(conn, account=args.account, submission=submission)
    finally:
        conn.close()
    for warning in result["warnings"]:
        _warn(warning)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    counts, currency = result["counts"], result["currency"]
    print(f"checked {counts['submitted']} row(s) against {result['account']!r}: matched "
          f"{counts['matched']}, missing {counts['missing']} ({counts['near']} with a near "
          "date) - nothing written")
    for m in result["missing"]:
        hint = f" (same amount on {m['near_date']})" if m["near_date"] else ""
        print(f"  missing: row {m['ordinal']}: {m['posted_on']} "
              f"{money.format_minor(m['amount_minor'], currency)} "
              f"{sanitize_text(m['description'])}{hint}")
    if result["date_range"]:
        span = result["date_range"]
        print(f"  statement {span['start'] or '?'} to {span['end'] or '?'}")
    print(f"  {_reconciliation_text(result['reconciliation'], currency)}")
    return 0


def _finish_import(args: argparse.Namespace, db_path: Path, result: dict) -> int:
    """Snapshot after a committed import with new rows, warnings to stderr, then the output."""
    result["snapshot"] = None
    if result["status"] in ("imported", "missing_added") and result["counts"]["new"] > 0:
        result["snapshot"], warnings = importer.snapshot_after_import(
            db_path, backup_arg=args.backup_dir, config_arg=args.config
        )
        result["warnings"].extend(warnings)
    for warning in result["warnings"]:
        _warn(warning)
    if result["account_matches"] is False:
        where = ", ".join(repr(name) for name in result["batch_accounts"])
        _warn(f"you asked for account {result['account']!r}, but this file was already "
              f"imported and its rows are in {where}")
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    _print_import(result)
    return 0


def _print_import(result: dict) -> None:
    status = result["status"]
    where = f"{result['original_filename']} into {result['account']!r}"
    if status == "already_imported":
        names = ", ".join(repr(name) for name in result["batch_accounts"])
        into = (f" into {names}" if names else
                " (all its rows were duplicates then, so no account is recorded)")
        print(f"already imported: {result['original_filename']} is batch "
              f"#{result['import_batch_id']} ({result['imported_at']}){into} - nothing written")
        if result["account_matches"] is False:
            print(f"  note: not into {result['account']!r}, the account you asked for")
        return
    if status == "dry_run":
        print(f"dry run: {where} - nothing written")
    elif status == "missing_added":
        print(f"added {result['counts']['new']} missing row(s) of {result['original_filename']} "
              f"to {result['account']!r} in batch #{result['import_batch_id']}")
    else:
        print(f"imported {where} as batch #{result['import_batch_id']}")
    counts = result["counts"]
    print(f"  new {counts['new']}, duplicate {counts['duplicate']}, "
          f"conflict {counts['conflict']}")
    if result.get("skipped_rows"):
        print(f"  skipped {result['skipped_rows']} (skip_rows_where)")
    if result.get("internal_rows"):
        print(f"  internal {result['internal_rows']} (buys, sells and reinvestments: left out "
              "of spending and cash flow)")
    print(f"  categorized {result['categorized']}")
    note = result.get("rebind_note")
    if note:
        label = sanitize_text(note["label"]) if note["label"] else "(no label)"
        since = f" from {note['effective_from']}" if note["effective_from"] else ""
        print(f"  rebind note: {label}{since}")
    currency = result["currency"]
    for c in result["conflicts"]:
        old, new = c["existing"], c["incoming"]
        print(f"  conflict: transaction {c['ordinal']} in the file vs txn #{c['txn_id']}: "
              f"ledger {old['posted_on']} {money.format_minor(old['amount_minor'], currency)}, "
              f"file {new['posted_on']} {money.format_minor(new['amount_minor'], currency)} "
              "- not changed")
    for pair in result.get("income_pairs", []):
        print(f"  income pair: {_income_pair_text(pair, currency)}")
    for a in result.get("added", []):
        txn = f" as txn #{a['txn_id']}" if a["txn_id"] is not None else ""
        print(f"  added: row {a['ordinal']}{txn}: {a['posted_on']} "
              f"{money.format_minor(a['amount_minor'], currency)} "
              f"{sanitize_text(a['description'] or '')}")
    if result["format"] == "extraction":  # OFX/CSV overlaps repeat many rows: count only
        for d in result.get("duplicates", []):
            print(f"  duplicate: row {d['ordinal']} = txn #{d['txn_id']}: {d['posted_on']} "
                  f"{money.format_minor(d['amount_minor'], currency)} "
                  f"{sanitize_text(d['description'] or '')}")
    if result["date_range"]:
        span = result["date_range"]
        print(f"  statement {span['start'] or '?'} to {span['end'] or '?'}")
    if result["ledger_balance"]:
        bal = result["ledger_balance"]
        as_of = f" as of {bal['as_of']}" if bal["as_of"] else ""
        label = ("market value" if result.get("balance_source") == "market_value"
                 else "ledger balance")
        print(f"  {label} {money.format_minor(bal['amount_minor'], currency)} "
              f"{currency}{as_of}")
    if result.get("balance_parts"):
        print(f"  balance parts: {_balance_parts_text(result['balance_parts'], currency)}")
    snap = result.get("balance_snapshot")
    if snap:
        if snap["status"] == "recorded":
            print("  balance would be recorded" if status == "dry_run" else "  balance recorded")
        elif snap["status"] == "unchanged":
            print("  balance already recorded")
        else:
            print(f"  balance not recorded: {snap['as_of']} already has "
                  f"{money.format_minor(snap['existing_minor'], currency)} {currency} - kept")
    if result.get("reconciliation"):
        print(f"  {_reconciliation_text(result['reconciliation'], currency)}")
    if result["binding"] == "unbound":
        print(f"  {importer.unbound_notice(result['format'])}")
    if result.get("snapshot"):
        print(f"snapshot {result['snapshot']}")


def _reconciliation_text(rec: dict, currency: str) -> str:
    """One line for :func:`extraction.reconcile`'s result: the row sum and the stated totals."""
    if rec["status"] != "reconciled":
        return "NOT reconciled - no statement totals given"
    parts = []
    if rec["closing_minor"] is not None:
        parts.append(f"closing {money.format_minor(rec['closing_minor'], currency)} - "
                     f"opening {money.format_minor(rec['opening_minor'], currency)}")
    if rec["total_minor"] is not None:
        parts.append(f"period total {money.format_minor(rec['total_minor'], currency)}")
    stored = ""
    if rec.get("not_stored"):
        stored = (f"; stored rows sum {money.format_minor(rec['stored_sum_minor'], currency)}"
                  f" - {rec['not_stored']} row(s) not stored")
    return (f"reconciled: rows sum {money.format_minor(rec['row_sum_minor'], currency)} = "
            + " = ".join(parts) + stored)


_INCOME_PAIR_STATES = {
    "single": "income counted once, from the INCOME entry",
    "reinvest_stored_alone": "already stored without an income row, none added",
    "kept_synthesized": "income already stored from the REINVEST entry, INCOME entry left out",
    "both_stored": "both income rows are stored, so the income is counted twice",
    "income_conflict": "INCOME entry conflicts with its stored row, REINVEST income row used",
}


def _income_pair_text(pair: dict, currency: str) -> str:
    """One ``income_pairs`` entry: the entries' positions and dates, the amount, the outcome."""
    income = ("" if pair["income_ordinal"] is None else
              f" and INCOME (transaction {pair['income_ordinal']}, {pair['income_posted_on']})")
    return (f"REINVEST (transaction {pair['reinvest_ordinal']}, {pair['reinvest_posted_on']})"
            f"{income}, {money.format_minor(pair['amount_minor'], currency)}: "
            f"{_INCOME_PAIR_STATES[pair['state']]}")


def _balance_parts_text(parts: dict, currency: str) -> str:
    """``positions X + cash Y added|omitted [(cash fund: position n)] = Z CUR (rule source)``."""
    if parts["cash_minor"] is None:
        cash = "no AVAILCASH"
    else:
        cash = f"cash {money.format_minor(parts['cash_minor'], currency)} {parts['cash_rule']}"
        funds = parts["cash_fund_positions"]
        if parts["cash_rule"] == "omitted" and funds:
            label = "position" if len(funds) == 1 else "positions"
            cash += f" (cash fund: {label} {', '.join(map(str, funds))})"
    if parts["cash_rule_source"] == "auto":
        source = "auto"
    elif parts["cash_rule"] == "none":
        source = "--avail-cash given, no AVAILCASH in the file"
    else:
        source = f"--avail-cash {'omit' if parts['cash_rule'] == 'omitted' else 'add'}"
    return (f"positions {money.format_minor(parts['positions_minor'], currency)} + {cash} = "
            f"{money.format_minor(parts['total_minor'], currency)} {currency} ({source})")


def _cmd_txn_list(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args))
    total = None
    try:
        rows = ledger.list_transactions(conn, limit=args.limit, offset=args.offset,
                                        **_txn_filters(args))
        # Text only: count when rows may have been left out (a full page, or an empty page
        # past the start), so the footer can give the total.
        if not args.json and (len(rows) == args.limit or (not rows and args.offset > 0)):
            total = ledger.count_transactions(conn, **_txn_filters(args))
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        if total:
            print(f"no transactions at offset {args.offset} ({total} match; "
                  "use --limit/--offset)")
        else:
            print("no transactions")
        return 0
    for t in rows:
        print(_txn_line(t))
        _print_documents(t.get("documents", []), "    ")
        _print_orders(t.get("orders", []), "    ")
    if total is not None and args.offset + len(rows) < total:
        print(f"showing {args.offset + 1}-{args.offset + len(rows)} of {total} "
              "(truncated; use --limit/--offset)")
    return 0


def _add_txn_filter_args(p: argparse.ArgumentParser) -> None:
    """The transaction filters shared by `txn list` and `txn count`."""
    p.add_argument("--account", help="only this account (name)")
    p.add_argument("--owner", help="only transactions of this owner (name): the account's "
                   "owner on the posting date, or the transaction's override; combined with "
                   "--account, both must match")
    p.add_argument("--since", help="ISO date, inclusive")
    p.add_argument("--until", help="ISO date, inclusive")
    which = p.add_mutually_exclusive_group()
    which.add_argument("--uncategorized", action="store_true",
                       help="only transactions without a category (one with parts is "
                       "categorized)")
    which.add_argument("--category", help="only transactions in this category (path), on "
                       "the transaction or any of its parts")
    p.add_argument("--include-children", action="store_true",
                   help="with --category, also its subcategories")
    p.add_argument("--tag", help="only transactions with this tag (name, any case), on the "
                   "transaction or any of its parts")
    p.add_argument("--has-note", action="store_true", help="only transactions with a note")
    p.add_argument("--has-parts", action="store_true", help="only transactions with parts")
    p.add_argument("--has-receipt", action="store_true",
                   help="only transactions with a FilingCabinet document (a receipt)")
    p.add_argument("--has-order", action="store_true",
                   help="only transactions with a retailer order")


def _txn_filters(args: argparse.Namespace) -> dict:
    return {"account": args.account, "owner": args.owner, "since": args.since,
            "until": args.until, "uncategorized": args.uncategorized,
            "category": args.category, "include_children": args.include_children,
            "tag": args.tag, "has_note": args.has_note, "has_parts": args.has_parts,
            "has_receipt": args.has_receipt, "has_order": args.has_order}


def _cmd_txn_count(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args))
    try:
        total = ledger.count_transactions(conn, **_txn_filters(args))
    finally:
        conn.close()
    print(json.dumps({"total": total}) if args.json else total)
    return 0


def _tags_text(t: dict) -> str:
    names = ", ".join(sanitize_text(g["name"]) for g in t.get("tags", []))
    return f"  {{{names}}}" if names else ""


def _note_text(t: dict) -> str:
    return f"  note: {sanitize_text(t['note'])}" if t.get("note") else ""


def _parts_text(t: dict) -> str:
    if not t.get("parts"):
        return ""
    if "matched_parts" not in t:
        return f"  ({len(t['parts'])} parts)"
    matched = ", ".join(str(n) for n in t["matched_parts"]) or "none"
    return f"  ({len(t['parts'])} parts; matched {matched})"


def _txn_line(t: dict) -> str:
    """One `pf txn list` line."""
    amount = money.format_minor(t["amount_minor"], t["currency"])
    text = " - ".join(x for x in (t["payee"], t["description"]) if x)
    category = f"  [{sanitize_text(t['category'])}]" if t["category"] else ""
    return (f"#{t['txn_id']}  {t['posted_on']}  {amount:>12} {t['currency']}  "
            f"{t['account']}  {text}{category}{_tags_text(t)}{_parts_text(t)}{_note_text(t)}")


def _part_line(p: dict, currency: str) -> str:
    """``  part <pos>  <amount> <CUR>  [<category>]  {tags}  <label>``."""
    names = ", ".join(p["tags"])
    return sanitize_text(
        f"  part {p['position']}  {money.format_minor(p['amount_minor'], currency)} {currency}"
        f"  [{p['category']}]" + (f"  {{{names}}}" if names else "")
        + (f"  {p['label']}" if p["label"] else ""))


def _cmd_txn_show(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args))
    try:
        t = ledger.get_transaction(conn, txn_id=args.txn)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(t, indent=2))
        return 0
    print(_txn_line(t))
    for p in t["parts"]:
        print(_part_line(p, t["currency"]))
    if not t["parts"]:
        print("  no parts")
    _print_documents(t.get("documents", []), "    ")
    _print_orders(t.get("orders", []), "    ")
    return 0


def _cmd_txn_split(args: argparse.Namespace) -> int:
    submission = extraction.load_submission_file(args.submission)
    conn = db.open_existing(_db_path(args), readonly=args.dry_run)
    try:
        result = ledger.split_txn(conn, txn_id=args.txn, submission=submission,
                                  dry_run=args.dry_run)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    cur = result["currency"]
    k = len(result["parts"])
    if result["status"] == "dry_run":
        print(f"dry run: txn #{result['txn_id']} "
              f"{money.format_minor(result['amount_minor'], cur)} {cur}: {k} part(s) sum "
              f"{money.format_minor(result['parts_sum_minor'], cur)} {cur} - nothing written")
    else:
        replaced = f", replaced {result['replaced']}" if result["replaced"] else ""
        print(f"txn #{result['txn_id']}: {k} part(s) set{replaced}")
    for p in result["parts"]:
        print(_part_line(p, cur))
    return 0


def _cmd_txn_unsplit(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        result = ledger.unsplit_txn(conn, txn_id=args.txn)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    own = (f"its own category [{sanitize_text(result['category'])}] applies"
           if result["category"] else "it is uncategorized")
    print(f"txn #{result['txn_id']}: {result['removed']} part(s) removed; {own}")
    return 0


def _cmd_txn_record_filed(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        result = ledger.record_txn_document(conn, txn_id=args.txn, sha256=args.sha256,
                                            note=args.note)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    verb = {"recorded": "recorded", "unchanged": "already recorded:",
            "note_added": "note added:"}[result["status"]]
    print(f"{verb} txn #{result['txn_id']} filed {result['sha256']}")
    return 0


def _cmd_txn_detach_filed(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        result = ledger.detach_txn_document(conn, txn_id=args.txn, sha256=args.sha256)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"detached {result['sha256']} from txn #{result['txn_id']}")
    return 0


def _cmd_txn_record_order(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        result = ledger.record_txn_order(conn, txn_id=args.txn, source=args.source,
                                         order=args.order)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    verb = "recorded" if result["status"] == "recorded" else "already recorded:"
    print(f"{verb} txn #{result['txn_id']} {_order_text(result)}")
    return 0


def _cmd_txn_detach_order(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        result = ledger.detach_txn_order(conn, txn_id=args.txn, source=args.source,
                                         order=args.order)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"detached {_order_text(result)} from txn #{result['txn_id']}")
    return 0


def _cmd_txn_lookup(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args))
    try:
        rows = ledger.lookup_transactions(conn, sha256=args.sha256, source=args.source,
                                          order=args.order)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no transactions")
        return 0
    for t in rows:
        print(_txn_line(t))
        _print_documents(t.get("documents", []), "    ")
        _print_orders(t.get("orders", []), "    ")
    return 0


def _cmd_txn_set_note(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        t = ledger.set_txn_note(conn, txn_id=args.txn, note=None if args.clear else args.note)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(t, indent=2))
    elif args.clear:
        print(f"txn #{t['txn_id']}: note cleared")
    else:
        print(f"txn #{t['txn_id']}: note set: {sanitize_text(t['note'])}")
    return 0


def _cmd_txn_set_owner(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        t = ledger.set_txn_owner(conn, txn_id=args.txn,
                                 owner=None if args.clear else args.owner)
    finally:
        conn.close()
    if args.clear:
        print(f"txn #{t['txn_id']}: owner override cleared; owner "
              f"{sanitize_text(t['owner'] or '')} (from the account's owner history)")
    else:
        print(f"txn #{t['txn_id']}: owner {sanitize_text(t['owner'])} (override)")
    return 0


def _cmd_txn_set_category(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        rows = ledger.set_txn_category(conn, txn_ids=args.txn,
                                       category=None if args.clear else args.category)
    finally:
        conn.close()
    for t in rows:
        if args.clear:
            print(f"txn #{t['txn_id']}: category cleared (rules may assign one again)")
        else:
            print(f"txn #{t['txn_id']}: category {sanitize_text(t['category'])} (manual)")
    return 0


def _cmd_txn_set_tags(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        if args.remove:  # rule links among the removed ones: rules may add them back
            before = ledger.transaction_rows(conn, args.txn)
            removed = {tags.tag_key(tags.clean_tag_name(n)) for n in args.remove}
            rule_removed = any(g["source"] == "rule" and tags.tag_key(g["name"]) in removed
                               for t in before.values() for g in t["tags"])
        else:
            rule_removed = False
        rows = ledger.set_txn_tags(conn, txn_ids=args.txn, add=args.add, remove=args.remove)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    for t in rows:
        names = _tags_text(t).strip()
        print(f"txn #{t['txn_id']}: {'tags ' + names if names else 'no tags'}")
    if rule_removed:
        print("note: a removed tag was set by a rule; `pf categorize` (or an import) adds it "
              "back while a rule still matches - rules may add it again")
    return 0


def _doubled_text(p: dict) -> str:
    """One doubled reinvestment: its own line and the two income rows' line."""
    cur = p["currency"]
    return (f"#{p['reinvest_txn_id']}  {p['reinvest_posted_on']}  "
            f"{money.format_minor(p['amount_minor'], cur)} {cur}  {sanitize_text(p['account'])}  "
            f"{sanitize_text(p['payee'] or '')}\n"
            f"    income twice: #{p['synthesized_txn_id']} (from the REINVEST entry, batch "
            f"#{p['import_batch_id']} {sanitize_text(p['original_filename'] or '')}) and "
            f"#{p['income_txn_id']} (INCOME entry, {p['income_posted_on']})")


def _cmd_txn_list_doubled_income(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args))
    try:
        rows = reinvest.list_doubled(conn, account=args.account)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no reinvestment has its income stored twice")
    for p in rows:
        print(_doubled_text(p))
    return 0


def _print_drop(result: dict) -> None:
    """``pf txn drop-doubled-income`` text output, for a dry run and a real run."""
    done = result["status"] == "dropped"
    for p in result["pairs"]:
        if p["outcome"] == "already_single":
            print(f"reinvestment #{p['reinvest_txn_id']}: no income row to remove "
                  "(already counted once)")
        else:
            print(f"reinvestment #{p['reinvest_txn_id']}: {'removed' if done else 'would remove'} "
                  f"income row #{p['synthesized_txn_id']}, "
                  f"{money.format_minor(p['amount_minor'], p['currency'])} {p['currency']}; "
                  f"income row #{p['income_txn_id']} stays")
    _print_removed(result["removed"])
    _print_returned_charges(result, done)
    for txn_id in result["kept_uncategorized"]:
        print(f"  note: the income row that stays, #{txn_id}, is uncategorized, but the row "
              f"{'removed' if done else 'to remove'} has a category - set one with "
              f"`pf txn set-category --txn {txn_id}`")


def _cmd_txn_drop_doubled_income(args: argparse.Namespace) -> int:
    db_path = _db_path(args)
    conn = db.open_existing(db_path)
    try:
        plan = reinvest.plan_drop(conn, txn_ids=args.txn)
    finally:
        conn.close()
    refusal = reinvest.drop_refusal(plan, force=args.force)
    if args.dry_run:
        if args.json:
            print(json.dumps({**plan, "snapshot": None}, indent=2))
            return 0
        print("dry run: nothing written")
        _print_drop(plan)
        if refusal is not None:
            print(f"  a real run is refused: {refusal}")
        return 0
    if refusal is not None:
        raise CliError(refusal)
    snapshot, pruned = None, []
    result = plan
    if plan["status"] == "planned":
        snapshot, pruned = _snapshot_before_delete(args, db_path, "removing a row")
        conn = db.open_existing(db_path, readonly=False)
        try:
            result = reinvest.drop_doubled(conn, txn_ids=args.txn, force=args.force)
        finally:
            conn.close()
    if args.json:
        print(json.dumps({**result, "snapshot": str(snapshot) if snapshot else None}, indent=2))
        return 0
    if snapshot is not None:
        print(f"snapshot {snapshot}")
    _print_drop(result)
    if result["status"] == "nothing_to_drop":
        print("nothing to remove")
    if pruned:
        print(f"pruned {len(pruned)} old snapshot(s)")
    return 0


def _cmd_txn_restore_reinvest_income(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=args.dry_run)
    try:
        r = reinvest.restore_income(conn, txn_id=args.txn, dry_run=args.dry_run)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(r, indent=2))
        return 0
    if r["status"] == "nothing_to_restore":
        print(f"reinvestment #{r['reinvest_txn_id']} already has its income row "
              f"#{r['synthesized_txn_id']}; nothing to restore")
        return 0
    row = (f"{r['posted_on']}  {money.format_minor(r['amount_minor'], r['currency'])} "
           f"{r['currency']}  {sanitize_text(r['account'])}  {sanitize_text(r['description'])}")
    if r["status"] == "dry_run":
        print(f"dry run: would add the income row of reinvestment #{r['reinvest_txn_id']} - "
              "nothing written")
    else:
        print(f"added income row #{r['synthesized_txn_id']} of reinvestment "
              f"#{r['reinvest_txn_id']}")
    print(f"  {row}")
    print("  it has no category until `pf categorize` or `pf txn set-category`")
    return 0


def _print_tag(g: dict) -> None:
    print(f"#{g['tag_id']}  {sanitize_text(g['name'])}  {g['txn_count']} txn(s)")


def _cmd_tag_add(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        g = tags.add_tag(conn, name=args.name)
    finally:
        conn.close()
    print(f"added tag #{g['tag_id']}: {sanitize_text(g['name'])}")
    return 0


def _cmd_tag_list(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args))
    try:
        rows = tags.list_tags(conn)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no tags yet - `pf tag add --name <name>`")
        return 0
    for g in rows:
        _print_tag(g)
    return 0


def _cmd_tag_rename(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        g = tags.rename_tag(conn, tag=args.tag, to=args.to)
    finally:
        conn.close()
    print(f"renamed tag #{g['tag_id']} to {sanitize_text(g['name'])}")
    return 0


def _print_category(c: dict) -> None:
    print(f"#{c['category_id']}  {sanitize_text(c['path'])}  {c['kind']}  "
          f"{c['txn_count']} txn(s)")


def _cmd_category_add(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        c = categories.add_category(conn, name=args.name, kind=args.kind, parent=args.parent)
    finally:
        conn.close()
    print(f"added category #{c['category_id']}: {sanitize_text(c['path'])} ({c['kind']})")
    return 0


def _cmd_category_list(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args))
    try:
        rows = categories.list_categories(conn)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no categories yet - `pf category add --name <name> --kind <kind>`")
        return 0
    for c in rows:
        _print_category(c)
    return 0


def _cmd_category_rename(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        c = categories.rename_category(conn, category=args.category, to=args.to)
    finally:
        conn.close()
    print(f"renamed category #{c['category_id']} to {sanitize_text(c['path'])}")
    return 0


def _cmd_categorize(args: argparse.Namespace) -> int:
    rules_file = _rules_file(args, required=True)
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        result = rules.categorize(conn, rules_file=rules_file, dry_run=args.dry_run,
                                  account=args.account, since=args.since, until=args.until)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    where = sanitize_text(result["rules_file"])
    if result["status"] == "dry_run":
        print(f"dry run: rules from {where} - nothing written")
    else:
        print(f"categorized with rules from {where}")
    n = result["counts"]
    print(f"  assigned {n['assigned']}, changed {n['changed']}, cleared {n['cleared']}, "
          f"unchanged {n['unchanged']}, manual (skipped) {n['manual_skipped']}")
    print(f"  uncategorized remaining {n['uncategorized_remaining']}")
    g = result["tag_counts"]
    if any(g.values()):
        print(f"  tags: added {g['added']}, removed {g['removed']}, relabelled "
              f"{g['relabelled']}, unchanged {g['unchanged']}, manual (kept) "
              f"{g['manual_kept']}")
    rows = result.get("rows") or []
    if rows:
        print(f"  rows that would change: {len(rows)}")
        for row in rows[:DRY_RUN_ROW_CAP]:
            print(_row_change_text(row))
        if len(rows) > DRY_RUN_ROW_CAP:
            print(f"  ... and {len(rows) - DRY_RUN_ROW_CAP} more")
    return 0


def _row_change_text(r: dict) -> str:
    """One dry-run categorize row: id, date, account, payee - description, then the category
    change and each tag change (old -> new), joined with '; '."""
    def side(path, rule):
        return f"{path} [{rule}]" if path is not None else "none"
    parts = []
    if r["category_change"]:
        parts.append(f"category {side(r['old_category'], r['old_rule'])} -> "
                     f"{side(r['new_category'], r['new_rule'])}")
    parts += [f"tag {c['tag']} {c['old_rule'] or 'none'} -> {c['new_rule'] or 'none'}"
              for c in r["tag_changes"]]
    text = " - ".join(x for x in (r["payee"], r["description"]) if x)
    return sanitize_text(f"    #{r['txn_id']}  {r['posted_on']}  {r['account']}  {text}  "
                         + "; ".join(parts))


def _leg_text(t: dict) -> str:
    amount = money.format_minor(t["amount_minor"], t["currency"])
    text = " - ".join(x for x in (t["payee"], t["description"]) if x)
    return sanitize_text(f"#{t['txn_id']}  {t['posted_on']}  {amount:>12} {t['currency']}  "
                         f"{t['account']}  {text}".rstrip())


def _print_pair(p: dict, verb: str = "") -> None:
    owners = "  (cross-owner)" if p["cross_owner"] else ""
    record_id = p.get("transfer_link_id", p.get("transfer_dismissal_id"))
    head = f"{verb}#{record_id}  " if record_id is not None else ""
    print(f"{head}{p['days_apart']} day(s) apart{owners}")
    for leg, label in (("out", "out"), ("in", "in ")):
        action = p.get(f"{leg}_action")
        suffix = f"  [{sanitize_text(action)}]" if action else ""
        print(f"  {label} {_leg_text(p[leg])}{suffix}")


def _cmd_transfer_candidates(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args))
    try:
        result = transfers.find_candidates(conn, window_days=args.window_days)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    if not result["unambiguous"] and not result["ambiguous"]:
        print(f"no transfer candidates within {result['window_days']} day(s)")
        return 0
    for p in result["unambiguous"]:
        _print_pair(p)
    for g in result["ambiguous"]:
        print(f"ambiguous: {len(g['pairs'])} possible pair(s) - confirm one with "
              "`pf transfer confirm --txn OUT --txn IN`, dismiss one that is not a transfer "
              "with `pf transfer dismiss --txn A --txn B`, or leave them")
        for leg in g["legs"]:
            print(f"  leg {_leg_text(leg)}")
        for pair in g["pairs"]:
            print(f"  option: out #{pair['out_txn_id']} -> in #{pair['in_txn_id']} "
                  f"({pair['days_apart']} day(s) apart)")
    return 0


def _cmd_transfer_confirm(args: argparse.Namespace) -> int:
    if args.txn is not None and args.window_days is not None:
        raise CliError("--window-days applies only to --all-unambiguous")
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        if args.txn is not None:
            result = transfers.link_pair(conn, txn_ids=args.txn)
        else:
            window = (transfers.DEFAULT_WINDOW_DAYS if args.window_days is None
                      else args.window_days)
            result = transfers.link_unambiguous(conn, window_days=window)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    if args.txn is not None:
        _print_pair(result, "linked ")
        return 0
    for link in result["linked"]:
        _print_pair(link, "linked ")
    print(f"linked {len(result['linked'])}, ambiguous groups left for you "
          f"{result['ambiguous_skipped']} (see `pf transfer candidates`)")
    if result["parts_skipped"]:
        print(f"skipped {result['parts_skipped']} pair(s) with parts on a leg "
              "(`pf txn unsplit --txn N` first, then confirm)")
    return 0


def _cmd_transfer_unlink(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        link = transfers.unlink(conn, txn_id=args.txn)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(link, indent=2))
        return 0
    _print_pair(link, "unlinked ")
    return 0


def _cmd_transfer_dismiss(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        dismissal = transfers.dismiss_pair(conn, txn_ids=args.txn)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(dismissal, indent=2))
        return 0
    _print_pair(dismissal,
                "already dismissed " if dismissal["already_dismissed"] else "dismissed ")
    return 0


def _cmd_transfer_undismiss(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        dismissal = transfers.undismiss_pair(conn, txn_ids=args.txn)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(dismissal, indent=2))
        return 0
    _print_pair(dismissal, "undismissed ")
    return 0


def _cmd_transfer_list(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args))
    try:
        links = (transfers.list_dismissals(conn) if args.dismissed
                 else transfers.list_links(conn, non_cash=args.non_cash))
    finally:
        conn.close()
    if args.json:
        print(json.dumps(links, indent=2))
        return 0
    if not links and args.dismissed:
        print("no dismissed pairs - see `pf transfer candidates`")
        return 0
    if not links and args.non_cash:
        print("no transfer links with a non-cash investment leg")
        return 0
    if not links:
        print("no transfer links - see `pf transfer candidates`")
        return 0
    for link in links:
        _print_pair(link)
    return 0


def _report_args(args: argparse.Namespace) -> dict:
    return {"month": args.month, "from_date": args.from_date, "to_date": args.to_date,
            "owner": args.owner}


def _print_notes(result: dict) -> None:
    for note in result["notes"]:
        print(f"note: {note}")


def _report_head(result: dict) -> str:
    p = result["period"]
    when = (p["month"] if p["month"] else
            f"{p['from'] or 'beginning'} to {p['to'] or 'latest'}")
    who = f", owner {sanitize_text(result['owner'])}" if result["owner"] else ""
    tag = f", tag {sanitize_text(result['tag'])}" if result.get("tag") else ""
    return f"{when}{who}{tag}"


def _run_report(args: argparse.Namespace, fn, **kwargs) -> dict:
    conn = db.open_existing(_db_path(args))
    try:
        return fn(conn, **kwargs, **_report_args(args))
    finally:
        conn.close()


def _cmd_report_spending(args: argparse.Namespace) -> int:
    result = _run_report(args, reports.spending, by=args.by, tag=args.tag)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"spending by {result['by']}: {_report_head(result)}")
    if not result["currencies"]:
        print("no transactions in the period")
    for g in result["currencies"]:
        cur = g["currency"]
        print(f"{cur}  total {money.format_minor(g['total_minor'], cur)}")
        for r in g["rows"]:
            share = f"{r['share_pct']:5.1f}%" if r["share_pct"] is not None else "     -"
            print(f"  {money.format_minor(r['spend_minor'], cur):>12}  {share}  "
                  f"{sanitize_text(r[result['by']])}  ({r['txn_count']} txn(s))")
    _print_notes(result)
    return 0


def _flow_columns(row: dict, cur: str) -> str:
    amounts = "  ".join(f"{money.format_minor(row[key], cur):>13}" for key in (
        "income_minor", "expenses_minor", "net_minor", "transfers_in_minor",
        "transfers_out_minor"))
    return f"{amounts}  {row['transfer_line_count']:>14}"


def _cmd_report_cashflow(args: argparse.Namespace) -> int:
    result = _run_report(args, reports.cashflow, by=args.by, tag=args.tag)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"cash flow: {_report_head(result)}")
    if not result["currencies"]:
        print("no transactions in the period")
    columns = (f"{'income':>13}  {'expenses':>13}  {'net':>13}  {'transfers in':>13}  "
               f"{'transfers out':>13}  {'transfer lines':>14}")
    for g in result["currencies"]:
        cur = g["currency"]
        if result["by"] == "tag":
            print(f"{cur}  {columns}  tag")
            for r in [*g["tags"], {"tag": "total", **g["totals"]}]:
                count = f"  ({r['txn_count']} txn(s))" if "txn_count" in r else ""
                print(f"     {_flow_columns(r, cur)}  {sanitize_text(r['tag'])}{count}")
            continue
        print(f"{cur}  {'month':<7}  {columns}")
        for m in [*g["months"], {"month": "total", **g["totals"]}]:
            print(f"     {m['month']:<7}  {_flow_columns(m, cur)}")
    _print_notes(result)
    return 0


def _cmd_report_owner_ledger(args: argparse.Namespace) -> int:
    result = _run_report(args, reports.owner_ledger)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"owner ledger: {_report_head(result)}")
    if not result["currencies"]:
        print("no cross-owner transfers in the period")
    for g in result["currencies"]:
        cur = g["currency"]
        for pair in g["pairs"]:
            first, second = sanitize_text(pair["first"]), sanitize_text(pair["second"])
            print(f"{cur}  {first} / {second}  balance "
                  f"{money.format_minor(pair['balance_minor'], cur)} (positive: {first} is "
                  "owed)")
            for r in pair["rows"]:
                what = (f"(carried balance, account {sanitize_text(r['account'])})"
                        if r["kind"] == "carried" else
                        f"(txn #{r['out_txn_id']} -> #{r['in_txn_id']})")
                print(f"  {r['posted_on']}  {sanitize_text(r['from_owner'])} -> "
                      f"{sanitize_text(r['to_owner'])}  "
                      f"{money.format_minor(r['amount_minor'], cur):>12}  balance "
                      f"{money.format_minor(r['balance_minor'], cur):>12}  {what}")
    _print_notes(result)
    return 0


def _cmd_report_net_worth(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args))
    try:
        result = reports.net_worth(conn, as_of=args.as_of, every=args.every,
                                   from_date=args.from_date, owner=args.owner,
                                   household=args.household, stale_days=args.stale_days)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    as_of = result["as_of"]
    who = f", owner {sanitize_text(result['owner'])}" if result["owner"] else ""
    household = (", household " + ", ".join(sanitize_text(n) for n in result["household"])
                 if result["household"] else "")
    print(f"net worth as of {as_of}{who}{household}")
    if not result["accounts"]:
        print("no accounts in scope")
    totals = {c["currency"]: c for c in result["currencies"]}
    for currency in sorted({a["currency"] for a in result["accounts"]}):
        entry = totals.get(currency)
        rows = [a for a in result["accounts"] if a["currency"] == currency]
        total = money.format_minor(entry["total_minor"], currency) if entry else "-"
        print(f"{currency}  total {total}")
        subtotals = {g["group"]: g for g in entry["groups"]} if entry else {}
        for group in sorted({a["group"] for a in rows}):
            g = subtotals.get(group)
            line = (f"{money.format_minor(g['subtotal_minor'], currency)}  "
                    f"({g['account_count']} account(s))" if g else "-")
            print(f"  {sanitize_text(group)}  {line}")
            for a in (a for a in rows if a["group"] == group):
                outside = "" if a["household"] else "  (outside household)"
                if a["balance_minor"] is None:
                    amount, when = "", f"no balance on or before {as_of}"
                else:
                    amount = money.format_minor(a["balance_minor"], currency)
                    when = (f"snapshot {a['snapshot_as_of']} ({a['source']}, "
                            f"{a['age_days']} days)")
                stale = "  stale" if a["stale"] else ""
                print(f"    {amount:>14}  {sanitize_text(a['account'])}  {when}"
                      f"{_undocumented(a['source'], a['documents'])}{outside}{stale}")
                _print_documents(a["documents"], "      ")
        for o in entry["outside_household"] if entry else []:
            print(f"  outside household: {sanitize_text(o['owner'])}  "
                  f"{money.format_minor(o['subtotal_minor'], currency)}")
    if result["reconciliation"]:
        print("reconciliation (balances that transactions do not explain):")
    for r in result["reconciliation"]:
        c = r["currency"]
        print(f"  {sanitize_text(r['account'])}  {r['from_as_of']} -> {r['to_as_of']}  "
              f"balance change {money.format_minor(r['balance_change_minor'], c)}  "
              f"transactions {money.format_minor(r['txn_total_minor'], c)} ({r['txn_count']})"
              f"  difference {money.format_minor(r['difference_minor'], c)} {c}")
        for part in r.get("explained_by") or []:
            phrase = ("counted here, not in the balances" if part["counted"]
                      else "in the balances, not counted here")
            listed = ", ".join(f"{t['posted_on']} {money.format_minor(t['amount_minor'], c)} "
                               f"(txn {t['txn_id']})" for t in part["rows"])
            print(f"    may be timing near {part['boundary_as_of']}, {phrase}: {listed}")
    if result["series"]:
        print("series:")
    for p in result["series"]:
        for c in p["currencies"]:
            print(f"  {p['as_of']}  {c['currency']}  "
                  f"{money.format_minor(c['total_minor'], c['currency'])}")
    _print_notes(result)
    return 0


def _cmd_batch_list(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args))
    try:
        rows = ledger.list_import_batches(conn, unfiled=args.unfiled)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no unfiled import batches" if args.unfiled else "no import batches")
        return 0
    for b in rows:
        where = f"  -> {', '.join(b['accounts'])}" if b["accounts"] else ""
        print(f"#{b['import_batch_id']}  {b['imported_at']}  {b['format']}  "
              f"{b['original_filename']}  {b['txn_count']} txn(s){where}  "
              f"filingcabinet: {'recorded' if b['filingcabinet_sha256'] else 'not recorded'}")
    return 0


def _cmd_batch_record_filed(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        result = ledger.record_filed(conn, batch_id=args.batch, sha256=args.sha256)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    verb = ("recorded FilingCabinet reference for" if result["recorded"]
            else "already recorded:")
    print(f"{verb} batch #{result['import_batch_id']} "
          f"({sanitize_text(result['original_filename'] or '')}): "
          f"{result['filingcabinet_sha256']}")
    return 0


def _merged_into(item: dict) -> str:
    return f"  merged into {item['superseded_by']}" if item["superseded_by"] else ""


def _print_reconcile(result: dict) -> None:
    """``pf batch reconcile-filed`` text output."""
    applied = result["applied"]
    print("reconcile applied" if applied else "dry run - nothing recorded (run again with "
          f"--apply --plan {result['plan']})")
    generated = result["generated_at"] or "an unknown time"
    print(f"manifest {result['manifest']}  generated {generated}  "
          f"{result['documents']} document(s)")
    print(f"a live path is what FilingCabinet's index held at {generated}, not a check of the "
          "file")

    def batch_line(b: dict) -> str:
        account = (sanitize_text(b["account"]) if b["account"] is not None
                   else "account unknown")
        return (f"  #{b['import_batch_id']}  {sanitize_text(b['original_filename'] or '')}  "
                f"{account}")

    batches = result["batches"]
    print(f"import batches {batches['total']}")
    confirmable = batches["newly_confirmable"]
    print(f"{'recorded' if applied else 'would record'} {len(confirmable)}")
    for b in confirmable:
        print(batch_line(b))
        for path in b["live_paths"]:
            print(f"    {path}")
        more = b["live_path_count"] - len(b["live_paths"])
        if more:
            print(f"    +{more} more")
        if not b["live_path_count"]:
            print("    (the manifest gives no path text)")
    done = ", ".join(f"#{b['import_batch_id']}" for b in batches["already_recorded"])
    print(f"already recorded {len(batches['already_recorded'])}{': ' if done else ''}{done}")
    for case, title in (("no_live_path", "no live path"), ("not_in_manifest", "not in manifest")):
        print(f"{title} {len(batches[case])}")
        for b in batches[case]:
            state = "reference recorded" if b["recorded"] else "no reference"
            print(f"{batch_line(b)}  {state}{_merged_into(b)}")
    for key, title, label in (
            ("balances", "balance references",
             lambda r: f"balance {r['balance_snapshot_id']}  {r['as_of']}  {r['source']}"),
            ("transactions", "transaction references",
             lambda r: f"txn {r['txn_id']}  {r['posted_on']}"),
            ("charges", "charge references",
             lambda r: f"charge {r['charge_id']}  {r['charged_on']}"
                       + (f"  matched to txn {r['txn_id']}" if r["txn_id"] else ""))):
        group = result.get(key)
        if group is None:  # no charge has a receipt
            continue
        print(f"{title} checked {group['checked']}, no live path {len(group['no_live_path'])}, "
              f"not in manifest {len(group['not_in_manifest'])}")
        for case, reason in (("no_live_path", "no live path"),
                             ("not_in_manifest", "not in manifest")):
            for r in group[case]:
                account = sanitize_text(r["account"]) if r["account"] else "no account"
                print(f"  {label(r)}  {account}  {r['sha256']}  "
                      f"{reason}{_merged_into(r)}")


def _cmd_batch_reconcile_filed(args: argparse.Namespace) -> int:
    if args.apply and args.plan is None:
        args.usage_error("--apply needs --plan with the id the dry run printed")
    if args.plan is not None and not args.apply:
        args.usage_error("--plan needs --apply")
    conn = db.open_existing(_db_path(args), readonly=not args.apply)
    try:
        result = filing.reconcile(conn, args.manifest, apply=args.apply, plan=args.plan)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    _print_reconcile(result)
    return 0


def _cmd_batch_detach(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        result = ledger.detach_filed(conn, batch_id=args.batch, sha256=args.sha256)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"detached {result['sha256']} from batch #{result['import_batch_id']}")
    return 0


def _cmd_batch_lookup(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args))
    try:
        b = ledger.lookup_import_batch(conn, batch_id=args.batch, sha256=args.sha256,
                                       account=args.account)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(b, indent=2))
        return 0
    account = sanitize_text(b["account"]) if b["account"] is not None else "account unknown"
    print(f"#{b['import_batch_id']}  {b['imported_at']}  {b['format']}  "
          f"{sanitize_text(b['original_filename'] or '')}  {account}  "
          f"filingcabinet: {b['filingcabinet_sha256'] or 'not recorded'}")
    return 0


def _print_revert(result: dict, verb: str) -> None:
    """``pf batch revert`` text output: a header line, then one line per non-empty table."""
    account = (sanitize_text(result["account"]) if result["account"] is not None
               else "account unknown")
    print(f"{verb} batch #{result['import_batch_id']} ({sanitize_text(result['format'])} "
          f"{sanitize_text(result['original_filename'] or '')}, imported "
          f"{result['imported_at']}, {account})"
          + (" - nothing written" if verb == "dry run:" else ""))
    _print_removed(result["removed"])
    _print_returned_charges(result, verb != "dry run:")


def _print_removed(removed: dict[str, list]) -> None:
    """One line per non-empty table: its name, the row count and the ids."""
    for table, ids in removed.items():
        if not ids:
            continue
        shown = (", ".join(f"#{t}/#{g}" for t, g in ids)
                 if table in ("txn_tag", "txn_part_tag")
                 else ", ".join(f"#{i}" for i in ids))
        print(f"  {table} {len(ids)}: {shown}")


def _print_returned_charges(result: dict, done: bool) -> None:
    """One line per unsettled charge whose matched transaction goes."""
    for c in result.get("charges", []):
        print(f"  charge #{c['charge_id']} (matched to txn #{c['txn_id']}) "
              f"{'returned' if done else 'would return'} to recorded")


def _snapshot_before_delete(args: argparse.Namespace, db_path: Path,
                            what: str) -> tuple[Path, list[Path]]:
    """Snapshot (then prune) before ``what`` deletes ledger rows; there is no opt-out. A missing
    backup directory or a failed snapshot refuses. Returns the snapshot and the pruned files."""
    try:
        backup_dir = config.resolve_backup_dir(args.backup_dir, args.config)
    except config.NoBackupDir as exc:
        raise CliError(f"{exc}; {what} snapshots the database first - {_BACKUP_DIR_HINT}; "
                       "nothing changed") from exc
    keep_last = config.resolve_keep_last(args.config)
    snapshot = backup.create_backup(db_path, backup_dir)
    try:
        return snapshot, backup.prune(backup_dir, keep_last, protect=snapshot)
    except OSError as exc:
        _warn(f"pruning old snapshots failed: {exc}")
        return snapshot, []


def _cmd_batch_revert(args: argparse.Namespace) -> int:
    db_path = _db_path(args)
    conn = db.open_existing(db_path)
    try:
        plan = ledger.plan_batch_revert(conn, batch_id=args.batch_id)
    finally:
        conn.close()
    refusal = ledger.revert_refusal(plan)
    if args.dry_run:
        result = {**plan, "snapshot": None}
        if args.json:
            print(json.dumps(result, indent=2))
            return 0
        _print_revert(result, "dry run:")
        if refusal is not None:
            print("  refused without --force:")
            for key, ids in plan["blockers"].items():
                if ids:
                    print(f"    {ledger.REVERT_BLOCKERS[key]}: "
                          f"{', '.join(f'#{i}' for i in ids)}")
            for reason in ledger.charge_reasons(plan.get("charges", [])):
                print(f"    {reason}")
        return 0
    if refusal is not None and not args.force:
        raise CliError(refusal)
    snapshot, pruned = _snapshot_before_delete(args, db_path, "a revert")
    conn = db.open_existing(db_path, readonly=False)
    try:
        result = ledger.revert_import_batch(conn, batch_id=args.batch_id, force=args.force)
    finally:
        conn.close()
    result["snapshot"] = str(snapshot)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"snapshot {snapshot}")
    _print_revert(result, "reverted")
    if pruned:
        print(f"pruned {len(pruned)} old snapshot(s)")
    return 0


def _undocumented(source: str | None, documents: list[dict]) -> str:
    """``  undocumented`` for a manual or backfill balance with no FilingCabinet document."""
    return "  undocumented" if source in balances.DOCUMENTED and not documents else ""


def _print_documents(documents: list[dict], indent: str) -> None:
    for d in documents:
        note = f"  {sanitize_text(d['note'])}" if d["note"] else ""
        print(f"{indent}filed {d['sha256']}{note}")


def _order_text(o: dict) -> str:
    """``order <source> <id>``."""
    return sanitize_text(f"order {o['source']} {o['order']}")


def _print_orders(orders: list[dict], indent: str) -> None:
    for o in orders:
        print(f"{indent}{_order_text(o)}")


def _print_balance(s: dict) -> None:
    batch = f"  batch #{s['import_batch_id']}" if s["import_batch_id"] is not None else ""
    print(f"{s['as_of']}  {sanitize_text(s['account'])}  "
          f"{money.format_minor(s['balance_minor'], s['currency'])} {s['currency']}  "
          f"{s['source']}{batch}{_undocumented(s['source'], s['documents'])}")
    _print_documents(s["documents"], "    ")


def _cmd_balance_add(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        result = balances.add_snapshot(conn, account=args.account, as_of=args.date,
                                       amount=args.amount, sha256=args.filed, note=args.note)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    verb = "added" if result["status"] == "recorded" else "already recorded:"
    filed = f"  filed {args.filed.lower()}" if args.filed is not None else ""
    print(f"{verb} balance {money.format_minor(result['balance_minor'], result['currency'])} "
          f"{result['currency']} for {sanitize_text(result['account'])!r} on {result['as_of']}"
          f"{filed}")
    return 0


def _cmd_balance_record_filed(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        result = balances.attach_document(conn, account=args.account, as_of=args.date,
                                          sha256=args.sha256, source=args.source,
                                          note=args.note)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    verb = {"recorded": "recorded", "unchanged": "already recorded:",
            "note_added": "note added:"}[result["status"]]
    print(f"{verb} {sanitize_text(result['account'])!r} {result['as_of']} {result['source']} "
          f"filed {result['sha256']}")
    return 0


def _cmd_balance_detach(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        result = balances.detach_document(conn, account=args.account, as_of=args.date,
                                          sha256=args.sha256, source=args.source)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"detached {result['sha256']} from the {result['source']} balance for "
          f"{sanitize_text(result['account'])!r} on {result['as_of']}")
    return 0


def _cmd_balance_lookup(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args))
    try:
        rows = balances.lookup_documents(conn, sha256=args.sha256)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    for s in rows:
        _print_balance(s)
    return 0


def _cmd_balance_remove(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        removed = balances.remove_snapshot(conn, account=args.account, as_of=args.date,
                                           source=args.source)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(removed, indent=2))
        return 0
    print(f"removed {removed['source']} balance "
          f"{money.format_minor(removed['balance_minor'], removed['currency'])} "
          f"{removed['currency']} for {sanitize_text(removed['account'])!r} on "
          f"{removed['as_of']}")
    return 0


def _cmd_balance_backfill(args: argparse.Namespace) -> int:
    # Read-write even for a dry run: the dry run takes the write lock and rolls back.
    conn = db.open_existing(_db_path(args), readonly=False)
    try:
        result = balances.backfill(conn, args.file, apply=args.apply)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    applied = result["applied"]
    print("backfill applied" if applied else "dry run - nothing recorded (run again with --apply)")
    print(f"{'recorded' if applied else 'would record'} {len(result['recorded'])}")
    print(f"unchanged {len(result['unchanged'])}")
    print(f"conflicts {len(result['conflicts'])}")
    print(f"duplicate rows {result['duplicate_rows']}")
    print(f"{'documents' if applied else 'would record documents'} "
          f"{result['documents_recorded']}")
    for c in result["conflicts"]:
        cur = c["currency"]
        print(f"conflict: line {c['line']}  {sanitize_text(c['account'])}  {c['as_of']}  "
              f"file {money.format_minor(c['balance_minor'], cur)}  "
              f"stored {money.format_minor(c['existing_minor'], cur)} {cur} - stored value kept")
    return 0


def _cmd_balance_list(args: argparse.Namespace) -> int:
    conn = db.open_existing(_db_path(args))
    try:
        rows = balances.list_snapshots(conn, account=args.account)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no balance snapshots - imports record statement balances; "
              "`pf balance add` records one by hand")
        return 0
    for s in rows:
        _print_balance(s)
    return 0


def _minor(amount_minor: int, currency: str) -> str:
    return f"{money.format_minor(amount_minor, currency)} {currency}"


def _charge_line(c: dict) -> str:
    """One `pf charge list` line, without the parts and references."""
    if c["state"] == "posted":
        state = f"posted as txn #{c['posted']['txn_id']} on {c['posted']['posted_on']}"
    else:
        state = f"{c['state']}, {c['age_days']} days"
    names = ", ".join(c["tags"])
    return sanitize_text(
        f"#{c['charge_id']}  {c['charged_on']}  {_minor(c['amount_minor'], c['currency'])}  "
        f"{c['account'] or 'no account'}  {c['description']}  ({state})"
        + (f"  [{c['category']}]" if c["category"] else "")
        + (f"  {{{names}}}" if names else "")
        + (f"  note: {c['note']}" if c["note"] else ""))


def _print_charge(c: dict, prefix: str = "") -> None:
    print(prefix + _charge_line(c))
    for p in c.get("parts", []):
        print("  " + _part_line(p, c["currency"]))
    _print_documents(c.get("documents", []), "    ")
    _print_orders(c.get("orders", []), "    ")


def _run_charge(args: argparse.Namespace, fn, *, readonly: bool = False, **kwargs) -> dict:
    """Call one :mod:`charges` function on the database and return its result."""
    conn = db.open_existing(_db_path(args), readonly=readonly)
    try:
        return fn(conn, **kwargs)
    finally:
        conn.close()


def _cmd_charge_record(args: argparse.Namespace) -> int:
    c = _run_charge(args, charges.record_charge, charged_on=args.date, amount=args.amount,
                    description=args.description, currency=args.currency, account=args.account,
                    category=args.category, tags=args.tag, note=args.note)
    if args.json:
        print(json.dumps(c, indent=2))
        return 0
    _print_charge(c, "recorded charge ")
    if c["possible_duplicates"]:
        print("note: the same date, amount and currency as unsettled charge "
              + ", ".join(f"#{i}" for i in c["possible_duplicates"]))
    return 0


def _cmd_charge_update(args: argparse.Namespace) -> int:
    c = _run_charge(args, charges.update_charge, charge_id=args.charge, charged_on=args.date,
                    amount=args.amount, currency=args.currency, description=args.description,
                    account=args.account, category=args.category, note=args.note,
                    add_tags=args.add_tag, remove_tags=args.remove_tag, clear=args.clear)
    if args.json:
        print(json.dumps(c, indent=2))
        return 0
    _print_charge(c, "updated charge ")
    return 0


def _cmd_charge_split(args: argparse.Namespace) -> int:
    submission = extraction.load_submission_file(args.submission)
    result = _run_charge(args, charges.split_charge, readonly=args.dry_run,
                         charge_id=args.charge, submission=submission, amount=args.amount,
                         dry_run=args.dry_run)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    cur, k = result["currency"], len(result["parts"])
    if result["status"] == "dry_run":
        print(f"dry run: charge #{result['charge_id']} {_minor(result['amount_minor'], cur)}: "
              f"{k} part(s) sum {_minor(result['parts_sum_minor'], cur)} - nothing written")
    else:
        replaced = f", replaced {result['replaced']}" if result["replaced"] else ""
        print(f"charge #{result['charge_id']}: {k} part(s) set{replaced}")
    if result["amount_minor"] != result["previous_amount_minor"]:
        print(f"  charge amount {_minor(result['previous_amount_minor'], cur)} -> "
              f"{_minor(result['amount_minor'], cur)}")
    for p in result["parts"]:
        print(_part_line(p, cur))
    return 0


def _cmd_charge_unsplit(args: argparse.Namespace) -> int:
    result = _run_charge(args, charges.unsplit_charge, charge_id=args.charge)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"charge #{result['charge_id']}: {result['removed']} part(s) removed")
    return 0


def _cmd_charge_record_filed(args: argparse.Namespace) -> int:
    result = _run_charge(args, charges.record_charge_document, charge_id=args.charge,
                         sha256=args.sha256, note=args.note)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    verb = {"recorded": "recorded", "unchanged": "already recorded:",
            "note_added": "note added:"}[result["status"]]
    print(f"{verb} charge #{result['charge_id']} filed {result['sha256']}")
    return 0


def _cmd_charge_detach_filed(args: argparse.Namespace) -> int:
    result = _run_charge(args, charges.detach_charge_document, charge_id=args.charge,
                         sha256=args.sha256)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"detached {result['sha256']} from charge #{result['charge_id']}")
    return 0


def _cmd_charge_record_order(args: argparse.Namespace) -> int:
    result = _run_charge(args, charges.record_charge_order, charge_id=args.charge,
                         source=args.source, order=args.order)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    verb = "recorded" if result["status"] == "recorded" else "already recorded:"
    print(f"{verb} charge #{result['charge_id']} {_order_text(result)}")
    return 0


def _cmd_charge_detach_order(args: argparse.Namespace) -> int:
    result = _run_charge(args, charges.detach_charge_order, charge_id=args.charge,
                         source=args.source, order=args.order)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"detached {_order_text(result)} from charge #{result['charge_id']}")
    return 0


def _cmd_charge_list(args: argparse.Namespace) -> int:
    result = _run_charge(args, charges.list_charges, readonly=True, state=args.state,
                         account=args.account, owner=args.owner, limit=args.limit,
                         offset=args.offset)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    shown, total = len(result["charges"]), result["total"]
    for c in result["charges"]:
        _print_charge(c)
    if not total:
        print("no charges")
    elif shown < total:
        first = f"{args.offset + 1}-{args.offset + shown}" if shown else "none"
        print(f"showing {first} of {total} (truncated; use --limit/--offset)")
    for t in result["unsettled_totals"]:
        cur = t["currency"]
        none = (f" ({t['no_account_count']} with no account, "
                f"{_minor(t['no_account_total_minor'], cur)})" if t["no_account_count"] else "")
        print(f"unsettled: {t['count']} charge(s), {_minor(t['total_minor'], cur)}{none}")
    if result["no_account_left_out"]:
        print(f"{result['no_account_left_out']} unsettled charge(s) with no account left out")
    return 0


def _cmd_charge_candidates(args: argparse.Namespace) -> int:
    result = _run_charge(args, charges.find_candidates, readonly=True, charge_id=args.charge)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    if not result["charges"]:
        print("no recorded charges")
    for c in result["charges"]:
        print(_charge_line(c))
        for t in c["candidates"]:
            also = "".join(f"; also fits charge #{i}" for i in t["also_candidate_for"])
            print(f"    {sanitize_text(_txn_line(t))}  (difference "
                  f"{_minor(t['amount_difference_minor'], t['currency'])}, "
                  f"{t['days_after']:+d} days{also})")
        if not c["candidates"]:
            print("    no candidates")
        if c.get("opposite_sign_count"):
            print(f"    {c['opposite_sign_count']} transaction(s) would fit with the opposite "
                  "sign: the charge's sign may be wrong (money out is negative; correct it with "
                  "`pf charge update --amount`, or `pf charge split --amount` if it has parts)")
        if c["candidates_truncated"]:
            print(f"    {c['candidates_truncated']} more candidate(s) not shown")
    return 0


def _detail_text(value: object, currency: str) -> str:
    """One detail of a match on one line: text, tag names, parts, documents or orders."""
    if isinstance(value, str):
        return sanitize_text(value)
    out = []
    for v in value or []:
        if isinstance(v, str):
            out.append(sanitize_text(v))
        elif "position" in v:
            out.append(_part_line(v, currency).strip())
        elif "sha256" in v:
            out.append(sanitize_text(f"filed {v['sha256']}"
                                     + (f"  {v['note']}" if v["note"] else "")))
        else:
            out.append(_order_text(v))
    return "; ".join(out)


_KEEP_FLAGS = {"category": "--keep-category", "note": "--keep-note", "parts": "--keep-parts",
               "document_note": "--keep-document-notes"}


def _cmd_charge_match(args: argparse.Namespace) -> int:
    result = _run_charge(args, charges.match_charge, readonly=args.dry_run,
                         charge_id=args.charge, txn_id=args.txn,
                         keep_category=args.keep_category, keep_note=args.keep_note,
                         keep_parts=args.keep_parts,
                         keep_document_notes=args.keep_document_notes, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    c, t = result["charge"], result["transaction"]
    cur = t["currency"]
    pair = f"charge #{c['charge_id']} to txn #{t['txn_id']}"
    print(f"dry run: match {pair} - nothing written" if args.dry_run else f"matched {pair}")
    print("  " + _charge_line(c))
    print("  " + sanitize_text(_txn_line(t)))
    print(f"  difference {_minor(result['amount_difference_minor'], cur)}, "
          f"{result['days_after']:+d} days")
    for detail, value in result["carried"].items():
        print(f"  {'carries' if args.dry_run else 'carried'} {detail}: "
              f"{_detail_text(value, cur)}")
    if result["replaced_category"]:
        old = result["replaced_category"]
        print(sanitize_text(f"  replaces the category [{old['category']}] set by rule "
                            f"{old['rule']}"))
    if result["category_unused"]:
        print(f"  txn #{t['txn_id']} is already split, so reports use its parts: the category "
              "changes no figure")
    for x in result["conflicts"]:
        kept = f"keeps the {x['keep']}'s" if x["keep"] else "not chosen"
        print(f"  conflict {x['detail']} ({_KEEP_FLAGS[x['detail']]}): {kept}")
        print(f"    transaction: {_detail_text(x['transaction'], cur)}")
        print(f"    charge: {_detail_text(x['charge'], cur)}")
    if result.get("refusal"):
        print(f"  a real run is refused: {result['refusal']}")
    return 0


def _cmd_charge_unmatch(args: argparse.Namespace) -> int:
    result = _run_charge(args, charges.unmatch_charge, readonly=args.dry_run,
                         charge_id=args.charge, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    c, txn_id = result["charge"], result["txn_id"]
    if args.dry_run:
        print(f"dry run: charge #{c['charge_id']} would return to recorded, unmatched from "
              f"txn #{txn_id} - nothing written")
    else:
        print(f"charge #{c['charge_id']} unmatched from txn #{txn_id}; it is recorded again")
    for detail, value in result["still_on_transaction"].items():
        print(f"  still on txn #{txn_id}: {detail}: {_detail_text(value, c['currency'])}")
    if result["still_on_transaction"]:
        print("  some of these may have been there before the match; remove the wrong ones with "
              "the `pf txn` verbs")
    return 0


def _cmd_charge_remove(args: argparse.Namespace) -> int:
    c = _run_charge(args, charges.remove_charge, charge_id=args.charge)
    if args.json:
        print(json.dumps(c, indent=2))
        return 0
    _print_charge(c, "removed charge ")
    return 0


def _cmd_paths(args: argparse.Namespace) -> int:
    report = config.resolve_paths(args.db, args.backup_dir, args.inbox_dir,
                                  args.playbooks_dir, args.config, args.rules_file,
                                  documents_arg=args.documents_dir)
    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    for name, entry in report.items():
        if entry["path"] is None:
            print(f"{name:<14} not configured")
        else:
            state = "exists" if entry["exists"] else "missing"
            print(f"{name:<14} {sanitize_text(entry['path'])} ({state})")
    return 0


def _cmd_restore(args: argparse.Namespace) -> int:
    db_path = _db_path(args)
    result = backup.restore(_snapshot_path(args), db_path, force=args.force)
    print(f"restored {result['snapshot']} to {result['db']}")
    for aside in result["moved_aside"]:
        print(f"previous file moved aside: {aside}")
    print(f"schema: {result['schema_version']}")
    if result["pending_migrations"]:
        names = ", ".join(result["pending_migrations"])
        print(f"database schema is behind (pending: {names}) - run `pf migrate`")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pf", description="PersonalFinance engine - SQLite is truth."
    )
    parser.add_argument("--version", action="version", version=f"pf {__version__}")
    parser.add_argument("--db", help="path to personalfinance.db (overrides PF_DB/config)")
    parser.add_argument("--config", help="path to config.toml (default ./config.toml)")
    parser.add_argument(
        "--backup-dir", help="snapshot directory (overrides PF_BACKUP_DIR/config)"
    )
    parser.add_argument(
        "--inbox-dir", help="downloaded-statement folder (overrides PF_INBOX_DIR/config)"
    )
    parser.add_argument(
        "--documents-dir",
        help="statement PDF and account-document folder (overrides PF_DOCUMENTS_DIR/config)",
    )
    parser.add_argument(
        "--playbooks-dir",
        help="private retrieval-playbook folder (overrides PF_PLAYBOOKS_DIR/config)",
    )
    parser.add_argument(
        "--rules-file",
        help="private categorization rules file (overrides PF_RULES_FILE/config)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser(
        "migrate",
        help="create the database if needed and apply migrations "
        "(snapshots an existing database first)",
    )
    p.add_argument("--migrations-dir", help="override migrations directory (mainly for tests)")
    p.add_argument("--no-backup", action="store_true",
                   help="apply pending migrations without taking a snapshot first")
    p.set_defaults(func=_cmd_migrate)

    p = sub.add_parser("status", help="schema version and row counts")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_status)

    p_owner = sub.add_parser("owner", help="manage owners (whose money an account holds)")
    owner_sub = p_owner.add_subparsers(dest="owner_command", required=True)

    p = owner_sub.add_parser("add", help="add an owner")
    p.add_argument("--name", required=True, help="unique owner name, e.g. 'Alex'")
    p.set_defaults(func=_cmd_owner_add)

    p = owner_sub.add_parser("list", help="list owners")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_owner_list)

    p = owner_sub.add_parser("rename", help="rename an owner (e.g. the default 'Primary')")
    p.add_argument("--name", required=True, help="the owner's current name")
    p.add_argument("--to", required=True, help="the new name")
    p.set_defaults(func=_cmd_owner_rename)

    p_account = sub.add_parser("account", help="manage accounts")
    account_sub = p_account.add_subparsers(dest="account_command", required=True)

    p = account_sub.add_parser("add", help="add an account")
    p.add_argument("--name", required=True, help="unique label, e.g. 'Everyday checking'")
    p.add_argument("--type", required=True, choices=accounts.ACCOUNT_TYPES)
    p.add_argument("--owner", help="name of an existing owner (default: the default owner)")
    p.add_argument("--institution", help="bank/broker name (created on first use)")
    p.add_argument("--currency", default="USD", help="ISO 4217 code (default USD)")
    p.add_argument("--opened", help="ISO date the account was opened, e.g. 2020-01-31")
    p.add_argument("--closed", help="ISO date the account was closed")
    p.add_argument("--group", help="the account's group in the net-worth report (default: "
                   "by type - liquid, investment, retirement, debt, other; property for a "
                   "valuation-only account)")
    p.add_argument("--valuation-only", action="store_true",
                   help="an account that is only valued (e.g. a house): it takes hand-entered "
                   "balances and refuses transactions and imports")
    p.set_defaults(func=_cmd_account_add)

    p = account_sub.add_parser("list", help="list accounts")
    p.add_argument("--owner", help="only the accounts this owner holds now, i.e. their current "
                                   "owner (name)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_account_list)

    p = account_sub.add_parser(
        "set-owner", help="set an account's owner, for its whole history or from a date")
    p.add_argument("--account", required=True, help="name of the account")
    p.add_argument("--owner", required=True, help="name of an existing owner")
    when = p.add_mutually_exclusive_group()
    when.add_argument("--from", dest="from_date", metavar="YYYY-MM-DD",
                      help="ISO date the owner takes over (transactions on it belong to the "
                      "new owner); without --from or --from-beginning the owner applies to the "
                      "whole history, which is allowed only before the account's first owner "
                      "change")
    when.add_argument("--from-beginning", action="store_true",
                      help="change only the initial owner (before the first owner change)")
    p.set_defaults(func=_cmd_account_set_owner)

    p = account_sub.add_parser("owner-history", help="an account's owners over time")
    p.add_argument("--account", required=True, help="name of the account")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_account_owner_history)

    p = account_sub.add_parser("set-group",
                               help="set or clear an account's group in the net-worth report")
    p.add_argument("--account", required=True, help="name of the account")
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--group", help="the group name, e.g. 'emergency fund'")
    which.add_argument("--clear", action="store_true",
                       help="use the account type's default group again")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_account_set_group)

    p = account_sub.add_parser("rename", help="rename an account (its history follows it)")
    p.add_argument("--account", required=True, help="current name of the account")
    p.add_argument("--name", required=True, help="the new name (must not be in use)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_account_rename)

    p = account_sub.add_parser("set-dates",
                               help="set an account's opened and/or closed date, or reopen it")
    p.add_argument("--account", required=True, help="name of the account")
    p.add_argument("--opened", metavar="YYYY-MM-DD",
                   help="ISO date the account was opened (not after its earliest transaction)")
    closing = p.add_mutually_exclusive_group()
    closing.add_argument("--closed", metavar="YYYY-MM-DD",
                         help="ISO date the account was closed (not before its latest "
                         "transaction or balance); it leaves net worth from that date")
    closing.add_argument("--reopen", action="store_true", help="clear the closed date")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_account_set_dates)

    p = account_sub.add_parser("binding-history",
                               help="the statement accounts an account was bound to, with "
                               "rebind notes (never the account numbers)")
    p.add_argument("--account", required=True, help="name of the account")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_account_binding_history)

    p = account_sub.add_parser("unset-owner-change",
                               help="remove an owner change recorded by mistake")
    p.add_argument("--account", required=True, help="name of the account")
    p.add_argument("--from", dest="from_date", metavar="YYYY-MM-DD", required=True,
                   help="ISO date of the owner change to remove")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_account_unset_owner_change)

    p_category = sub.add_parser("category", help="manage categories")
    category_sub = p_category.add_subparsers(dest="category_command", required=True)

    p = category_sub.add_parser("add", help="add a category")
    p.add_argument("--name", required=True, help="name within its parent, e.g. 'Groceries' "
                   "(no ':')")
    p.add_argument("--kind", choices=categories.KINDS,
                   help="required at the top level; a child inherits its parent's kind")
    p.add_argument("--parent", help="path of an existing parent category, e.g. 'Food'")
    p.set_defaults(func=_cmd_category_add)

    p = category_sub.add_parser("list", help="list categories in tree order")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_category_list)

    p = category_sub.add_parser("rename", help="rename a category (same parent)")
    p.add_argument("--category", required=True, help="path of the category, e.g. 'Food:Coffee'")
    p.add_argument("--to", required=True, help="the new name (no ':')")
    p.set_defaults(func=_cmd_category_rename)

    p_tag = sub.add_parser("tag", help="manage tags (labels across the category tree)")
    tag_sub = p_tag.add_subparsers(dest="tag_command", required=True)

    p = tag_sub.add_parser("add", help="add a tag")
    p.add_argument("--name", required=True, help="a flat name, e.g. 'reimbursable' (unique "
                   "regardless of case)")
    p.set_defaults(func=_cmd_tag_add)

    p = tag_sub.add_parser("list", help="list tags by name")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_tag_list)

    p = tag_sub.add_parser("rename", help="rename a tag (its transactions keep it)")
    p.add_argument("--tag", required=True, help="the tag's current name (any case)")
    p.add_argument("--to", required=True, help="the new name")
    p.set_defaults(func=_cmd_tag_rename)

    p = sub.add_parser("categorize",
                       help="apply the rules file to uncategorized and rule-assigned "
                       "transactions (manual categories are never changed)")
    p.add_argument("--dry-run", action="store_true",
                   help="report the counts, but write nothing")
    p.add_argument("--account", help="only this account (name)")
    p.add_argument("--since", help="ISO date, inclusive")
    p.add_argument("--until", help="ISO date, inclusive")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_categorize)

    p = sub.add_parser("backup", help="write a verified snapshot, then prune old snapshots")
    p.add_argument("--no-prune", action="store_true", help="keep every existing snapshot")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_backup)

    p = sub.add_parser("restore", help="replace the database with a verified snapshot")
    p.add_argument("snapshot", help="snapshot path, or a bare file name in the backup directory")
    p.add_argument("--force", action="store_true",
                   help="move an existing database aside (*.replaced-<timestamp>) and restore")
    p.set_defaults(func=_cmd_restore)

    p = sub.add_parser("import", help="import one OFX/QFX or CSV statement file into an "
                       "account")
    p.add_argument("file", help="statement path; a bare file name not in the current "
                   "directory is looked up in the inbox directory")
    p.add_argument("--account", required=True, help="name of the account to import into")
    p.add_argument("--dry-run", action="store_true",
                   help="check everything and report the counts, but write nothing")
    p.add_argument("--rebind-account", action="store_true",
                   help="accept a statement whose account number differs from the one this "
                   "account is bound to (e.g. a reissued card)")
    p.add_argument("--rebind-label", metavar="TEXT",
                   help="with --rebind-account: note why, e.g. an institution change")
    p.add_argument("--rebind-from", metavar="YYYY-MM-DD",
                   help="with --rebind-account: note from when, e.g. the conversion date")
    p.add_argument("--avail-cash", choices=("add", "omit"), default=None,
                   help="investment statements only: add INVBAL AVAILCASH to the balance, or "
                   "omit it because the broker lists the cash as a position (default: detect)")
    p.add_argument("--profile", metavar="NAME",
                   help="CSV mapping profile (required for a .csv file, refused for others)")
    p.add_argument("--profiles-file", metavar="PATH",
                   help="the private CSV profiles file (else PF_PROFILES_FILE or "
                   "[paths].profiles_file)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_import)

    p = sub.add_parser("import-extraction", help="import the rows an agent extracted from a "
                       "statement document (an account with no OFX/QFX or CSV download)")
    p.add_argument("document", help="the statement document (only hashed, never parsed); a bare "
                   "file name not in the current directory is looked up in the inbox directory")
    p.add_argument("--account", required=True, help="name of the account to import into")
    p.add_argument("--submission", required=True, metavar="PATH",
                   help="the extracted rows and statement totals as one JSON object (see "
                   "AGENTS.md, Extraction procedure)")
    p.add_argument("--dry-run", action="store_true",
                   help="check everything and report the counts, but write nothing")
    p.add_argument("--add-missing", action="store_true",
                   help="owner only: add to this document's already imported batch the rows of "
                   "this submission it lacks (e.g. a charge billed again on a later statement); "
                   "refused unless the submission reconciles and holds every stored row")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_import_extraction)

    p = sub.add_parser("check-extraction", help="list the rows read from a statement that an "
                       "account lacks, by exact date and amount (read-only, imports nothing)")
    p.add_argument("--account", required=True, help="name of the account to check")
    p.add_argument("--submission", required=True, metavar="PATH",
                   help="the extracted rows and statement totals as one JSON object, as for "
                   "import-extraction")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_check_extraction)

    p = sub.add_parser("paths", help="where the database, inbox, documents, backups and "
                       "playbooks are "
                       "(opens no database)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_paths)

    p_txn = sub.add_parser("txn", help="ledger transactions")
    txn_sub = p_txn.add_subparsers(dest="txn_command", required=True)
    p = txn_sub.add_parser("list", help="list transactions, newest first")
    _add_txn_filter_args(p)
    p.add_argument("--limit", type=int, default=100, help="1..1000 (default 100)")
    p.add_argument("--offset", type=int, default=0, help="rows to skip (default 0)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_txn_list)
    p = txn_sub.add_parser("count", help="count transactions matching the `txn list` filters "
                           "(ignores paging)")
    _add_txn_filter_args(p)
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_txn_count)
    p = txn_sub.add_parser("set-owner",
                           help="set or clear one transaction's owner override")
    p.add_argument("--txn", required=True, type=int, help="transaction id (see `pf txn list`)")
    who = p.add_mutually_exclusive_group(required=True)
    who.add_argument("--owner", help="name of an existing owner")
    who.add_argument("--clear", action="store_true",
                     help="remove the override: the owner follows the account's owner history")
    p.set_defaults(func=_cmd_txn_set_owner)
    p = txn_sub.add_parser("set-category",
                           help="set (manual) or clear the category of transactions, all or "
                           "nothing")
    p.add_argument("--txn", required=True, type=int, action="append",
                   help="transaction id (see `pf txn list`); repeat for several")
    what = p.add_mutually_exclusive_group(required=True)
    what.add_argument("--category", help="path of an existing category, e.g. 'Food:Coffee'")
    what.add_argument("--clear", action="store_true",
                      help="make them uncategorized again (rules may then assign one)")
    p.set_defaults(func=_cmd_txn_set_category)
    p = txn_sub.add_parser("set-tags",
                           help="add (manual) and/or remove existing tags on transactions, all "
                           "or nothing; the category is never changed")
    p.add_argument("--txn", required=True, type=int, action="append",
                   help="transaction id (see `pf txn list`); repeat for several")
    p.add_argument("--add", action="append", metavar="NAME",
                   help="an existing tag to add; repeat for several")
    p.add_argument("--remove", action="append", metavar="NAME",
                   help="a tag to remove; repeat for several (a rule that still matches adds "
                   "it back on the next categorize)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_txn_set_tags)
    p = txn_sub.add_parser("set-note",
                           help="set, replace or clear one transaction's owner-written note; "
                           "nothing else about it changes")
    p.add_argument("--txn", required=True, type=int, help="transaction id (see `pf txn list`)")
    what = p.add_mutually_exclusive_group(required=True)
    what.add_argument("--note", help="the note: at most 200 characters, no control characters, "
                      "no run of 9 or more digits (an account or card number)")
    what.add_argument("--clear", action="store_true", help="remove the note")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_txn_set_note)
    p = txn_sub.add_parser("show", help="one transaction, its parts, its documents and "
                           "its orders")
    p.add_argument("--txn", required=True, type=int, help="transaction id (see `pf txn list`)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_txn_show)
    p = txn_sub.add_parser("split",
                           help="set or replace every part of one transaction (owner-approved "
                           "itemizing), all or nothing; the transaction itself never changes")
    p.add_argument("--txn", required=True, type=int, help="transaction id (see `pf txn list`)")
    p.add_argument("--submission", required=True, metavar="PATH",
                   help='JSON file: {"parts": [{"amount": "-12.34", "category": "Food", '
                   '"label": "...", "tags": ["..."]}]}; amounts sum exactly to the '
                   "transaction's amount")
    p.add_argument("--dry-run", action="store_true",
                   help="show the parts and their sum; write nothing")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_txn_split)
    p = txn_sub.add_parser("unsplit",
                           help="remove every part of one transaction; its own category "
                           "applies again")
    p.add_argument("--txn", required=True, type=int, help="transaction id (see `pf txn list`)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_txn_unsplit)
    p = txn_sub.add_parser(
        "record-filed", help="record a FilingCabinet document (by sha256), such as a receipt, "
        "against one transaction; the transaction never changes")
    p.add_argument("--txn", required=True, type=int, help="transaction id (see `pf txn list`)")
    p.add_argument("--sha256", required=True,
                   help="the document's sha256 as FilingCabinet reports it")
    p.add_argument("--note", metavar="TEXT",
                   help="a note on the document: at most 200 characters, no control characters, "
                   "no run of 9 or more digits (an account or card number)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_txn_record_filed)
    p = txn_sub.add_parser(
        "detach-filed", help="remove one FilingCabinet document (and its note) from a "
        "transaction; the transaction and its other documents are kept")
    p.add_argument("--txn", required=True, type=int, help="transaction id (see `pf txn list`)")
    p.add_argument("--sha256", required=True, help="the recorded document's sha256")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_txn_detach_filed)
    p = txn_sub.add_parser(
        "record-order", help="record a retailer order (a source name and the retailer's order id) "
        "against one transaction; the transaction never changes")
    p.add_argument("--txn", required=True, type=int, help="transaction id (see `pf txn list`)")
    p.add_argument("--source", required=True, metavar="NAME",
                   help="your own short name for the retailer: at most 32 letters, digits, '.', "
                   "'_' or '-', any case, starting with a letter or digit, no run of 9 or more "
                   "digits")
    p.add_argument("--order", required=True, metavar="ID",
                   help="the retailer's order id, case kept: at most 64 characters, no control "
                   "characters, no run of 13 or more digits (a card number); quote an id with "
                   "spaces")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_txn_record_order)
    p = txn_sub.add_parser(
        "detach-order", help="remove one retailer order from a transaction; the transaction and "
        "its other orders are kept")
    p.add_argument("--txn", required=True, type=int, help="transaction id (see `pf txn list`)")
    p.add_argument("--source", required=True, metavar="NAME", help="the recorded source name")
    p.add_argument("--order", required=True, metavar="ID", help="the recorded order id")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_txn_detach_order)
    p = txn_sub.add_parser("lookup", help="the transactions a FilingCabinet document (--sha256) "
                           "or a retailer order (--source with --order) is recorded against")
    p.add_argument("--sha256", help="a FilingCabinet document's sha256")
    p.add_argument("--source", metavar="NAME", help="an order's source name (needs --order)")
    p.add_argument("--order", metavar="ID", help="an order id (needs --source)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_txn_lookup)
    p = txn_sub.add_parser(
        "list-doubled-income", help="reinvestments whose income is stored twice, from an INCOME "
        "entry and from the REINVEST entry, newest first")
    p.add_argument("--account", metavar="NAME", help="only this account")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_txn_list_doubled_income)
    p = txn_sub.add_parser(
        "drop-doubled-income", help="remove the income row made from a REINVEST entry when the "
        "INCOME entry is stored too (snapshot first), all or nothing")
    p.add_argument("--txn", required=True, type=int, action="append",
                   help="the reinvestment's transaction id (see `pf txn list-doubled-income`); "
                   "repeat for several")
    p.add_argument("--dry-run", action="store_true",
                   help="list what would be removed and any refusals; write nothing")
    p.add_argument("--force", action="store_true",
                   help="also when either income row carries owner edits (manual category, note, "
                        "owner override, manual tag, parts) or a transfer dismissal, or the "
                        "removed row is in a transfer link or matched to a charge")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_txn_drop_doubled_income)
    p = txn_sub.add_parser(
        "restore-reinvest-income", help="put back the income row of one reinvestment, after a "
        "wrong pair at import or a wrong drop-doubled-income")
    p.add_argument("--txn", required=True, type=int, help="the reinvestment's transaction id")
    p.add_argument("--dry-run", action="store_true",
                   help="show the row that would be added; write nothing")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_txn_restore_reinvest_income)

    p_transfer = sub.add_parser("transfer",
                                help="link the two legs of a transfer between your accounts")
    transfer_sub = p_transfer.add_subparsers(dest="transfer_command", required=True)
    window_help = (f"days the two posting dates may differ, 0..{transfers.MAX_WINDOW_DAYS} "
                   f"(default {transfers.DEFAULT_WINDOW_DAYS})")
    p = transfer_sub.add_parser("candidates",
                                help="suggest pairs: opposite amounts, same currency, two "
                                "accounts, close dates; ambiguous ones are listed, not guessed")
    p.add_argument("--window-days", type=int, default=transfers.DEFAULT_WINDOW_DAYS,
                   help=window_help)
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_transfer_candidates)
    p = transfer_sub.add_parser("confirm", help="link one pair, or every unambiguous candidate")
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--txn", type=int, action="append",
                       help="transaction id of one leg (see `pf transfer candidates`); give "
                       "exactly two")
    which.add_argument("--all-unambiguous", action="store_true",
                       help="link every unambiguous candidate; ambiguous ones are skipped")
    p.add_argument("--window-days", type=int, help=f"with --all-unambiguous: {window_help}")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_transfer_confirm)
    p = transfer_sub.add_parser("unlink", help="remove the link a transaction belongs to; a link "
                                "with a buy, sale or reinvestment leg cannot be made again")
    p.add_argument("--txn", required=True, type=int, help="transaction id of either leg")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_transfer_unlink)
    for verb, func, help_text in (
            ("dismiss", _cmd_transfer_dismiss,
             "record a pair as not a transfer, so it is no longer suggested"),
            ("undismiss", _cmd_transfer_undismiss,
             "delete a dismissal, so the pair can be suggested again")):
        p = transfer_sub.add_parser(verb, help=help_text)
        p.add_argument("--txn", required=True, type=int, action="append",
                       help="transaction id of one leg; give exactly two")
        p.add_argument("--json", action="store_true", help="machine-readable output")
        p.set_defaults(func=func)
    p = transfer_sub.add_parser("list", help="list linked transfers, newest first")
    which = p.add_mutually_exclusive_group()
    which.add_argument("--dismissed", action="store_true",
                       help="list pairs dismissed as not a transfer instead of links")
    which.add_argument("--non-cash", action="store_true",
                       help="only links with a leg whose investment action is not cash (a buy, "
                       "sale, reinvestment, income or fee), showing each leg's action")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_transfer_list)

    p_batch = sub.add_parser("batch", help="import batches")
    batch_sub = p_batch.add_subparsers(dest="batch_command", required=True)
    p = batch_sub.add_parser("list", help="list import batches, newest first")
    p.add_argument("--unfiled", action="store_true",
                   help="only batches with no FilingCabinet reference")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_batch_list)
    p = batch_sub.add_parser(
        "record-filed",
        help="record that a batch's source file is filed in FilingCabinet (by sha256)")
    p.add_argument("--batch", required=True, type=int, help="import batch id")
    p.add_argument("--sha256", required=True,
                   help="the document's sha256 as FilingCabinet reports it")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_batch_record_filed)
    p = batch_sub.add_parser(
        "reconcile-filed",
        help="check recorded FilingCabinet references against its export manifest, and record "
        "the batches it confirms; a dry run unless --apply")
    p.add_argument("--manifest", required=True, metavar="FILE",
                   help="a full FilingCabinet export manifest (JSON, made without --since)")
    p.add_argument("--apply", action="store_true",
                   help="record the confirmable batches (default: a dry run that records "
                        "nothing); needs --plan")
    p.add_argument("--plan", metavar="ID",
                   help="with --apply: the plan id the dry run printed; refused when the "
                        "batches to record have changed since")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_batch_reconcile_filed, usage_error=p.error)
    p = batch_sub.add_parser(
        "detach", help="remove a batch's FilingCabinet reference; the batch and its rows are kept")
    p.add_argument("--batch", required=True, type=int, help="import batch id")
    p.add_argument("--sha256", required=True, help="the recorded document's sha256")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_batch_detach)
    p = batch_sub.add_parser(
        "lookup", help="a batch and its FilingCabinet reference, by batch id or by sha256")
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--batch", type=int, help="import batch id")
    which.add_argument("--sha256", help="a FilingCabinet document's sha256")
    p.add_argument("--account", metavar="NAME",
                   help="with --sha256: the account whose batch to show, when one document "
                        "was imported for several accounts")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_batch_lookup)
    p = batch_sub.add_parser(
        "revert", help="remove one import batch and the rows it created (snapshot first)")
    p.add_argument("batch_id", type=int, help="import batch id (see `pf batch list`)")
    p.add_argument("--dry-run", action="store_true",
                   help="list what would be removed and any refusals; write nothing")
    p.add_argument("--force", action="store_true",
                   help="also remove transactions with owner edits (manual category, note, "
                        "owner override, manual tag) and their transfer links and dismissals; a "
                        "matched charge returns to recorded")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_batch_revert)

    p_balance = sub.add_parser("balance", help="balance snapshots: what an account was worth "
                               "on a date (statement imports record them too)")
    balance_sub = p_balance.add_subparsers(dest="balance_command", required=True)
    p = balance_sub.add_parser("add", help="record an account's balance on a date by hand")
    p.add_argument("--account", required=True, help="account name")
    p.add_argument("--date", required=True, help="YYYY-MM-DD, not in the future")
    p.add_argument("--amount", required=True,
                   help="balance in the account's currency, ledger sign (a card balance owed "
                   "is negative), e.g. -12.34")
    p.add_argument("--filed", metavar="SHA256",
                   help="the FilingCabinet document the balance was read from (its sha256, "
                   "as FilingCabinet reports it)")
    p.add_argument("--note", metavar="TEXT", help="a note on that document (needs --filed)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_balance_add)
    p = balance_sub.add_parser("remove", help="remove a hand-entered (or backfilled) balance "
                               "so it can be entered again; statement balances are kept")
    p.add_argument("--account", required=True, help="account name")
    p.add_argument("--date", required=True, help="YYYY-MM-DD")
    p.add_argument("--source", choices=list(balances.REMOVABLE), default="manual",
                   help="which balance to remove (default manual)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_balance_remove)
    p = balance_sub.add_parser("list", help="list balance snapshots by account and date")
    p.add_argument("--account", help="only this account (name)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_balance_list)
    p = balance_sub.add_parser("backfill", help="load historical balances from a CSV file "
                               "(account,date,balance[,sha256[,note]]) as backfill snapshots, "
                               "with optional FilingCabinet documents; a dry run unless "
                               "--apply, and a bad row loads nothing")
    p.add_argument("file", help="CSV file with the header account,date,balance, optionally "
                   "followed by sha256 and then note")
    p.add_argument("--apply", action="store_true",
                   help="record the balances (default: a dry run that records nothing)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_balance_backfill)
    p = balance_sub.add_parser(
        "record-filed", help="attach a FilingCabinet document (by sha256) to a hand-entered or "
        "backfilled balance; the amount never changes")
    p.add_argument("--account", required=True, help="account name")
    p.add_argument("--date", required=True, help="YYYY-MM-DD")
    p.add_argument("--source", choices=list(balances.DOCUMENTED), default="manual",
                   help="which balance (default manual)")
    p.add_argument("--sha256", required=True,
                   help="the document's sha256 as FilingCabinet reports it")
    p.add_argument("--note", metavar="TEXT", help="a note on the document")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_balance_record_filed)
    p = balance_sub.add_parser(
        "detach", help="remove one FilingCabinet document (and its note) from a hand-entered "
        "or backfilled balance; the balance and its other documents are kept")
    p.add_argument("--account", required=True, help="account name")
    p.add_argument("--date", required=True, help="YYYY-MM-DD")
    p.add_argument("--source", choices=list(balances.DOCUMENTED), default="manual",
                   help="which balance (default manual)")
    p.add_argument("--sha256", required=True, help="the attached document's sha256")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_balance_detach)
    p = balance_sub.add_parser("lookup", help="the balances a FilingCabinet document backs, "
                               "by its sha256")
    p.add_argument("--sha256", required=True, help="a FilingCabinet document's sha256")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_balance_lookup)

    p_charge = sub.add_parser("charge", help="unsettled charges: purchases recorded before their "
                              "transaction is imported, and matched to it later")
    charge_sub = p_charge.add_subparsers(dest="charge_command", required=True)
    note_help = ("at most 200 characters, no control characters, no run of 9 or more digits (an "
                 "account or card number)")

    def charge_verb(verb: str, func, help_text: str, *,
                    needs_id: bool = True) -> argparse.ArgumentParser:
        p = charge_sub.add_parser(verb, help=help_text)
        if needs_id:
            p.add_argument("--charge", required=True, type=int, metavar="N",
                           help="charge id (see `pf charge list`)")
        p.add_argument("--json", action="store_true", help="machine-readable output")
        p.set_defaults(func=func)
        return p

    p = charge_verb("record", _cmd_charge_record, "record one charge not imported yet; adds no "
                    "transaction", needs_id=False)
    p.add_argument("--date", required=True, metavar="YYYY-MM-DD", help="when it was charged")
    p.add_argument("--amount", required=True, help="decimal amount, negative = money out")
    p.add_argument("--description", required=True, metavar="TEXT", help=note_help)
    p.add_argument("--account", help="the account it was paid from (name), when known")
    p.add_argument("--currency", help="default the account's; required without --account")
    p.add_argument("--category", help="an existing category path")
    p.add_argument("--tag", action="append", help="an existing tag; repeat for several")
    p.add_argument("--note", metavar="TEXT", help=note_help)
    p = charge_verb("update", _cmd_charge_update, "correct a recorded charge, or set its account")
    p.add_argument("--date", metavar="YYYY-MM-DD", help="when it was charged")
    p.add_argument("--amount", help="decimal amount (with parts: use `pf charge split`)")
    p.add_argument("--currency", help="needs --amount too")
    p.add_argument("--description", metavar="TEXT", help=note_help)
    p.add_argument("--account", help="the account it was paid from (name)")
    p.add_argument("--category", help="an existing category path")
    p.add_argument("--note", metavar="TEXT", help=note_help)
    p.add_argument("--clear", action="append", choices=charges.CLEARABLE, metavar="FIELD",
                   help="empty a field: account, category or note; repeat for several")
    p.add_argument("--add-tag", action="append", metavar="TAG", help="repeat for several")
    p.add_argument("--remove-tag", action="append", metavar="TAG", help="repeat for several")
    p = charge_verb("split", _cmd_charge_split, "set or replace every part of a recorded charge, "
                    "all or nothing")
    p.add_argument("--submission", required=True, metavar="PATH",
                   help="JSON file with the parts, as for `pf txn split`; amounts sum exactly to "
                   "the charge's amount")
    p.add_argument("--amount", help="also make this the charge's amount, to settle a different "
                   "posted amount")
    p.add_argument("--dry-run", action="store_true",
                   help="show the parts and their sum; write nothing")
    charge_verb("unsplit", _cmd_charge_unsplit, "remove every part of a recorded charge")
    p = charge_verb("record-filed", _cmd_charge_record_filed, "record a FilingCabinet document "
                    "(by sha256), such as a receipt, against a recorded charge")
    p.add_argument("--sha256", required=True,
                   help="the document's sha256 as FilingCabinet reports it")
    p.add_argument("--note", metavar="TEXT", help=note_help)
    p = charge_verb("detach-filed", _cmd_charge_detach_filed, "remove one FilingCabinet document "
                    "(and its note) from a recorded charge")
    p.add_argument("--sha256", required=True, help="the recorded document's sha256")
    p = charge_verb("record-order", _cmd_charge_record_order, "record a retailer order against a "
                    "recorded charge")
    p.add_argument("--source", required=True, metavar="NAME",
                   help="your own short name for the retailer, as for `pf txn record-order`")
    p.add_argument("--order", required=True, metavar="ID", help="the retailer's order id")
    p = charge_verb("detach-order", _cmd_charge_detach_order, "remove one retailer order from a "
                    "recorded charge")
    p.add_argument("--source", required=True, metavar="NAME", help="the recorded source name")
    p.add_argument("--order", required=True, metavar="ID", help="the recorded order id")
    p = charge_verb("list", _cmd_charge_list, "charges with their state and age, newest first, "
                    "and what is unsettled per currency", needs_id=False)
    p.add_argument("--state", choices=charges.STATES, default="unsettled",
                   help="default unsettled (everything not posted)")
    p.add_argument("--account", help="only this account (name); leaves out charges with none")
    p.add_argument("--owner", help="only this owner (name); leaves out charges with no account")
    p.add_argument("--limit", type=int, default=100, help="1..1000, default 100")
    p.add_argument("--offset", type=int, default=0, help="skip this many")
    p = charge_verb("candidates", _cmd_charge_candidates, "imported transactions that may be a "
                    "recorded charge; matches nothing", needs_id=False)
    p.add_argument("--charge", type=int, metavar="N", help="only this charge (default: all)")
    p = charge_verb("match", _cmd_charge_match, "match a charge to the transaction you confirmed "
                    "and carry its details over")
    p.add_argument("--txn", required=True, type=int, metavar="M", help="transaction id")
    for flag, what in (("--keep-category", "category set by hand"), ("--keep-note", "note"),
                       ("--keep-parts", "parts"),
                       ("--keep-document-notes", "note on a shared document")):
        p.add_argument(flag, choices=charges.KEEP,
                       help=f"which {what} to keep when both have a different one")
    p.add_argument("--dry-run", action="store_true",
                   help="show the difference, what is carried and every conflict; write nothing")
    p = charge_verb("unmatch", _cmd_charge_unmatch, "undo a wrong match: the charge is recorded "
                    "again; the transaction keeps what was carried to it")
    p.add_argument("--dry-run", action="store_true",
                   help="show what would stay on the transaction; write nothing")
    charge_verb("remove", _cmd_charge_remove, "delete a recorded charge and print everything it "
                "held (no snapshot)")

    p_report = sub.add_parser("report", help="read-only reports (amounts per currency)")
    report_sub = p_report.add_subparsers(dest="report_command", required=True)

    def period_options(p: argparse.ArgumentParser) -> None:
        p.add_argument("--month", help="one month, YYYY-MM (not with --from/--to)")
        p.add_argument("--from", dest="from_date", help="first posting date, YYYY-MM-DD")
        p.add_argument("--to", dest="to_date", help="last posting date, YYYY-MM-DD")
        p.add_argument("--owner", help="only this owner's transactions (derived owner)")
        p.add_argument("--json", action="store_true", help="machine-readable output")

    p = report_sub.add_parser("spending", help="spending per category; linked transfers, "
                              "income- and transfer-kind categories excluded")
    p.add_argument("--by", choices=["category", "tag"], default="category",
                   help="grouping (default category; by tag is non-additive)")
    p.add_argument("--tag", help="only transactions with this tag (name, any case)")
    period_options(p)
    p.set_defaults(func=_cmd_report_spending)
    p = report_sub.add_parser("cashflow", help="income, expenses and net per month; linked "
                              "transfers excluded, transfer-kind categories shown separately")
    p.add_argument("--by", choices=["month", "tag"], default="month",
                   help="grouping (default month; by tag is non-additive)")
    p.add_argument("--tag", help="only transactions with this tag (name, any case)")
    period_options(p)
    p.set_defaults(func=_cmd_report_cashflow)
    p = report_sub.add_parser("owner-ledger", help="money moved between owners through "
                              "linked transfers, with a running balance per pair")
    period_options(p)
    p.set_defaults(func=_cmd_report_owner_ledger)
    p = report_sub.add_parser("net-worth", help="each account's latest balance on or before a "
                              "date, subtotals per group and a total per currency, with a "
                              "series")
    p.add_argument("--as-of", dest="as_of", metavar="YYYY-MM-DD",
                   help="the report date (default today)")
    p.add_argument("--every", choices=["month", "quarter"],
                   help="a series at each month or quarter end up to --as-of (default: at "
                   "each date that has balances)")
    p.add_argument("--from", dest="from_date", metavar="YYYY-MM-DD",
                   help="where the series starts")
    p.add_argument("--owner", help="only this owner's accounts (the owner on each date)")
    p.add_argument("--household", nargs="+", metavar="NAME",
                   help="the owners that make up the total; the others are shown separately")
    p.add_argument("--stale-days", dest="stale_days", type=int, default=reports.STALE_DAYS,
                   metavar="DAYS",
                   help=f"flag a balance older than DAYS days (default {reports.STALE_DAYS})")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_report_net_worth)

    return parser


def _never_fail_on_output() -> None:
    """Make stdout/stderr unable to raise on characters their encoding lacks.

    Keeps each stream's encoding (cp1252 when piped on Windows) and writes backslash escapes
    instead, so text from imported files can never turn a committed write into a reported
    failure. Streams without ``reconfigure`` (replaced or captured streams) are left alone.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="backslashreplace")
        except (AttributeError, OSError, ValueError):
            pass


class _OutputGuard:
    """Stand-in for stdout or stderr that never raises on writing or flushing.

    After the first failure (a closed pipe, a full disk, ...) it discards all further output
    and points the stream's file descriptor at the null device, so neither a later print nor
    the interpreter's exit-time flush can fail (the documented BrokenPipe pattern). A stream
    that is None (its descriptor was closed before the interpreter started) counts as failed
    from the start: everything is discarded and no descriptor is touched. A committed write
    (import, account add, migrate, backup, restore) is therefore never reported as a failure
    because its report could not be printed; read commands just stop quietly.
    """

    def __init__(self, stream):
        self._stream = stream
        self.failed = stream is None

    def write(self, text: str) -> int:
        if not self.failed:
            try:
                return self._stream.write(text)
            except (OSError, ValueError):
                self._fail()
        return len(text)

    def flush(self) -> None:
        if not self.failed:
            try:
                self._stream.flush()
            except (OSError, ValueError):
                self._fail()

    def _fail(self) -> None:
        self.failed = True
        try:
            null = os.open(os.devnull, os.O_WRONLY)
            try:
                os.dup2(null, self._stream.fileno())
            finally:
                os.close(null)
        except (OSError, ValueError, AttributeError):
            pass  # no real descriptor (e.g. a captured stream): discarding is enough

    def __getattr__(self, name):
        if self._stream is None:
            raise AttributeError(name)
        return getattr(self._stream, name)


def main(argv: list[str] | None = None) -> int:
    _never_fail_on_output()
    original, original_err = sys.stdout, sys.stderr
    guard = sys.stdout = _OutputGuard(original)
    err_guard = sys.stderr = _OutputGuard(original_err)
    try:
        args = build_parser().parse_args(argv)
        try:
            rc = args.func(args)
        except (CliError, config.ConfigError, db.DbError, ValueError, sqlite3.Error,
                OSError) as exc:
            print(f"error: {sanitize_text(str(exc))}", file=sys.stderr)
            rc = 1
        guard.flush()
        err_guard.flush()
        return rc  # the command's outcome only: an unwritable stream never changes it
    finally:
        # After a failure a guard stays in place, so exit-time flushes are safe.
        if not guard.failed:
            sys.stdout = original
        if not err_guard.failed:
            sys.stderr = original_err


if __name__ == "__main__":
    raise SystemExit(main())

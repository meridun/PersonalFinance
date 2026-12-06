"""Statement import: one OFX/QFX file into one named account, atomically and idempotently.

Shared by the CLI (``pf import``) and the MCP wrapper (``import_file``). The pipeline:

1. **File identity.** The sha256 of the file's bytes; a hash already in
   ``import_batch.source_sha256`` returns ``already_imported`` and writes nothing.
2. **Parse** with :mod:`personalfinance.ofx` (untrusted input; bounded and strict). The file
   must hold exactly one statement.
3. **Guards, all before any write:** the statement currency equals the account's; a
   credit-card statement goes only into a ``credit_card`` account and a bank statement never
   into one; no FITID repeats inside the file; every amount converts exactly
   (:func:`money.parse_amount`).
4. **Account binding.** ``HMAC-SHA256(key, BANKID + "|" + ACCTID)`` is stored as an
   ``external_ref`` (``account`` / ``ofx`` / ``acct_fingerprint``) on the first import into an
   account. Later files must carry the same fingerprint, and a fingerprint bound to one account
   is refused for every other. ``rebind_account`` (a human decision, CLI only) adds the new
   fingerprint to an account bound to a different one; it never moves a fingerprint between
   accounts, and never removes the old one, so the account's fingerprints are its binding
   history and files from either statement account keep matching. A rebind that adds a
   fingerprint may carry the owner's note (``rebind_label``, ``rebind_from``: why and from
   when, e.g. an institution change), stored in ``account_rebind``
   (:func:`binding_history`). Raw account numbers are never stored.
5. **The key** is 32 random bytes in :data:`KEY_FILENAME` beside the database file (hex text),
   never in the database, so snapshots never contain it and a stolen database or snapshot
   cannot be brute-forced back to account numbers. A real import creates it exclusively when it
   is absent and no account is bound yet; a dry run never creates it (it uses a throwaway key).
   If the key is missing while any account is bound, every import is refused (into bound and
   unbound accounts alike, since the cross-account guard cannot work) until the key is
   restored or the owner passes ``rebind_account``, which then creates a new key. A replaced
   key makes every existing binding fail to match, so each bound account is refused until
   rebound.
6. **Per transaction**, keyed by ``(account_id, "ofx:" + FITID)``: absent -> insert (``new``);
   present with the same date and amount -> ``duplicate``; present but different ->
   ``conflict``, never overwritten and reported for a human to decide. When the account has
   more than one fingerprint (or this import adds one), each new row is also compared with
   the account's rows from other batches by date and amount: a match is listed in
   ``possible_duplicates`` with a warning, since the old and new platform's exports of the
   same period may carry different FITIDs. The row is still inserted.
7. **One transaction.** Binding, ``import_batch`` row and ``txn`` rows commit together or not
   at all (``BEGIN IMMEDIATE`` serialises concurrent importers). ``dry_run`` runs everything
   and rolls back.
8. **Categories.** With a rules file (:mod:`personalfinance.rules`), the new rows are
   categorized inside that same transaction. A rules file that is missing or invalid does not
   stop the import: the rows stay uncategorized and ``warnings`` says why.

Sign: OFX ``TRNAMT`` is already account-relative - negative is money out of the account (a
purchase, withdrawal or fee; on a card, a charge) and positive is money in (a deposit; on a
card, a payment or refund) - for bank and credit-card statements alike. That is exactly the
schema's convention, so amounts are stored as written, never negated.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import stat
import time
from collections import Counter
from datetime import date
from pathlib import Path

from . import accounts, backup, config, db, money, ofx, rules

FINGERPRINT_SYSTEM = "ofx"
FINGERPRINT_KIND = "acct_fingerprint"

KEY_FILENAME = "personalfinance.key"
KEY_BYTES = 32
_KEY_RE = re.compile(r"[0-9a-fA-F]{64}")


class KeyFileError(db.DbError):
    """The fingerprint key file exists but is unusable; reported as one line."""


def key_path_for(db_path: str | Path) -> Path:
    """The fingerprint key file: :data:`KEY_FILENAME` in the database file's directory."""
    return Path(db_path).parent / KEY_FILENAME


def account_fingerprint(key: bytes, bank_id: str | None, acct_id: str) -> str:
    """Hex HMAC-SHA256 of ``BANKID|ACCTID`` (``BANKID`` empty when absent) under ``key``."""
    if not isinstance(key, bytes) or len(key) != KEY_BYTES:
        raise KeyFileError(f"fingerprint key must be {KEY_BYTES} bytes")
    message = f"{bank_id or ''}|{acct_id}".encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def load_key(key_path: str | Path) -> bytes | None:
    """The key from ``key_path`` (hex text), or None when the file does not exist.

    Anything else that is not exactly 64 hex digits (plus surrounding whitespace) is a
    :class:`KeyFileError`; an existing file is never silently replaced.
    """
    path = Path(key_path)
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise KeyFileError(f"key file {path} is not a regular file")
    with path.open("rb") as fh:
        raw = fh.read(256)
    try:
        text = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        text = ""
    if not _KEY_RE.fullmatch(text):
        raise KeyFileError(
            f"key file {path} is malformed (expected {KEY_BYTES * 2} hex digits) - restore it "
            "from your copy; deleting it means rebinding every account (--rebind-account)"
        )
    return bytes.fromhex(text)


def create_key(key_path: str | Path) -> bytes:
    """Create the key file exclusively (owner-only permissions where supported) and return it.

    Never overwrites: if another process created the file first, its key is read and returned.
    """
    path = Path(key_path)
    key = secrets.token_bytes(KEY_BYTES)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        return _read_winner(path)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write((key.hex() + "\n").encode("ascii"))
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        try:
            path.unlink()  # we created it; never leave a partial key behind
        except OSError:
            pass
        raise
    return key


def _read_winner(path: Path) -> bytes:
    """Key written by a concurrent creator; allows a moment for its single write to land."""
    for _ in range(20):
        try:
            if path.stat().st_size > 0:
                break
        except FileNotFoundError:
            break
        time.sleep(0.05)
    key = load_key(path)
    if key is None:
        raise KeyFileError(f"key file {path} disappeared while being created")
    return key


def _account(conn: sqlite3.Connection, name: str) -> sqlite3.Row:
    name = accounts.clean_name(name, "account name")
    row = conn.execute(
        "SELECT account_id, name, type, currency FROM account WHERE name = ?", (name,)
    ).fetchone()
    if row is None:
        raise ValueError(
            f"no account named {name!r} - see `pf account list`, or add it with "
            "`pf account add --name <name> --type <type> [--currency <code>]`"
        )
    return row


def _read_file(path: Path) -> bytes:
    """The file's bytes, refusing non-regular files and anything over the parser's cap."""
    try:
        info = path.stat()
    except FileNotFoundError:
        raise ValueError(f"file not found: {path}") from None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"not a regular file: {path}")
    limit = ofx.MAX_FILE_BYTES
    if info.st_size > limit:
        raise ofx.OfxError(f"file is larger than {limit // (1024 * 1024)} MB")
    with path.open("rb") as fh:
        data = fh.read(limit + 1)
    if len(data) > limit:
        raise ofx.OfxError(f"file is larger than {limit // (1024 * 1024)} MB")
    return data


def _only_statement(document: ofx.OfxDocument) -> ofx.Statement:
    if len(document.statements) == 1:
        return document.statements[0]
    listing = "; ".join(
        f"{n}: {s.kind} {s.account_tail}" for n, s in enumerate(document.statements, start=1)
    )
    raise ofx.OfxError(
        f"the file holds {len(document.statements)} statements ({listing}) - import needs "
        "exactly one statement per file"
    )


def _check_account_matches(statement: ofx.Statement, acct: sqlite3.Row) -> None:
    if statement.currency != acct["currency"]:
        raise ValueError(
            f"statement currency {statement.currency} does not match account "
            f"{acct['name']!r} ({acct['currency']}) - nothing imported"
        )
    if statement.kind == "credit_card" and acct["type"] != "credit_card":
        raise ValueError(
            f"this is a credit card statement ({statement.account_tail}) but account "
            f"{acct['name']!r} is a {acct['type']} account - nothing imported"
        )
    if statement.kind == "bank" and acct["type"] == "credit_card":
        raise ValueError(
            f"this is a bank statement ({statement.account_tail}) but account "
            f"{acct['name']!r} is a credit_card account - nothing imported"
        )


def _check_unique_fitids(statement: ofx.Statement) -> None:
    counts = Counter(t.fitid for t in statement.transactions)
    repeated = {fitid for fitid, count in counts.items() if count > 1}
    if not repeated:
        return
    ordinals = [str(t.ordinal) for t in statement.transactions if t.fitid in repeated]
    raise ofx.OfxError(
        f"{len(repeated)} FITID(s) occur more than once in this file (transactions "
        f"{', '.join(ordinals)}) - the institution's transaction ids are not unique, so the "
        "file cannot be imported safely; nothing imported"
    )


def _rows(statement: ofx.Statement) -> list[dict]:
    """Validated rows for every transaction; any bad amount refuses the whole file."""
    rows = []
    for t in statement.transactions:
        try:
            amount_minor = money.parse_amount(t.amount_text, statement.currency)
        except money.MoneyError as exc:
            raise ofx.OfxError(f"statement 1, transaction {t.ordinal}: TRNAMT: {exc}") from None
        rows.append({
            "ordinal": t.ordinal,
            "posted_on": t.posted_on,
            "amount_minor": amount_minor,
            "payee": t.name,
            "description": t.memo,
            "dedup_key": "ofx:" + t.fitid,
        })
    return rows


def _ledger_balance(statement: ofx.Statement) -> dict | None:
    if statement.ledger_balance_text is None:
        return None
    try:
        amount = money.parse_amount(statement.ledger_balance_text, statement.currency)
    except money.MoneyError as exc:
        raise ofx.OfxError(f"statement 1: LEDGERBAL BALAMT: {exc}") from None
    return {"amount_minor": amount, "as_of": statement.ledger_as_of}


def _bind_account(
    conn: sqlite3.Connection,
    acct: sqlite3.Row,
    statement: ofx.Statement,
    *,
    rebind: bool,
    key: bytes | None,
    key_path: Path,
    dry_run: bool,
    label: str | None = None,
    effective_from: str | None = None,
) -> str:
    """Check (and on first use create) the account binding; returns 'new'|'match'|'added'.

    With no key file: if any account is already bound, the key was lost, so every binding is
    unrecognisable (including the cross-account guard) - refuse unless ``rebind``. Otherwise
    (or with ``rebind``) a real import creates the key and a dry run uses a throwaway one.
    A note (``label`` / ``effective_from``) is recorded only on 'added'; on 'new' or 'match'
    it is refused (the caller's transaction rolls back).
    """
    note = label is not None or effective_from is not None
    if key is None:
        any_binding = conn.execute(
            "SELECT 1 FROM external_ref WHERE entity_type = 'account' AND system = ? "
            "AND ref_kind = ? LIMIT 1",
            (FINGERPRINT_SYSTEM, FINGERPRINT_KIND),
        ).fetchone() is not None
        if any_binding and not rebind:
            raise ValueError(
                f"the key file {KEY_FILENAME} beside the database is missing although accounts "
                "are already bound to statement accounts, so no binding can be checked - "
                f"nothing imported. Restore {KEY_FILENAME} from the owner's copy, or the owner "
                "can confirm this account with `pf import <file> --account <name> "
                "--rebind-account` (CLI only; each bound account then needs it once)"
            )
        key = secrets.token_bytes(KEY_BYTES) if dry_run else create_key(key_path)
    fingerprint = account_fingerprint(key, statement.bank_id, statement.acct_id)
    owner = conn.execute(
        "SELECT a.name FROM external_ref r JOIN account a ON a.account_id = r.entity_id "
        "WHERE r.entity_type = 'account' AND r.system = ? AND r.ref_kind = ? "
        "AND r.ref_value = ? AND r.entity_id != ? ORDER BY a.name LIMIT 1",
        (FINGERPRINT_SYSTEM, FINGERPRINT_KIND, fingerprint, acct["account_id"]),
    ).fetchone()
    if owner is not None:
        raise ValueError(
            f"this statement ({statement.account_tail}) belongs to account {owner['name']!r}, "
            f"not {acct['name']!r} - nothing imported"
        )
    bound = {
        row["ref_value"] for row in conn.execute(
            "SELECT ref_value FROM external_ref WHERE entity_type = 'account' AND entity_id = ? "
            "AND system = ? AND ref_kind = ?",
            (acct["account_id"], FINGERPRINT_SYSTEM, FINGERPRINT_KIND),
        )
    }
    if fingerprint in bound:
        if note:
            raise ValueError(
                f"this file's statement account ({statement.account_tail}) is already bound to "
                f"this account {acct['name']!r}, so there is no rebind to note - nothing "
                "imported; drop --rebind-label/--rebind-from")
        return "match"
    if note and not bound:
        raise ValueError(
            f"account {acct['name']!r} is not bound yet: this is the first binding, nothing to "
            "annotate - nothing imported; drop --rebind-label/--rebind-from")
    if bound and not rebind:
        raise ValueError(
            f"account {acct['name']!r} is bound to a different statement account than this "
            f"file's ({statement.account_tail}) - nothing imported. Either the file is for "
            f"another account, or the key file {KEY_FILENAME} beside the database was lost or "
            "replaced. If the account is right (also after a reissued card or a lost key), the "
            "owner can confirm with `pf import <file> --account <name> --rebind-account`"
        )
    now = db.utc_now()
    ref_id = conn.execute(
        "INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, ref_value, "
        "created_at) VALUES ('account', ?, ?, ?, ?, ?)",
        (acct["account_id"], FINGERPRINT_SYSTEM, FINGERPRINT_KIND, fingerprint, now),
    ).lastrowid
    if note:
        conn.execute(
            "INSERT INTO account_rebind (account_id, external_ref_id, label, effective_from, "
            "created_at) VALUES (?, ?, ?, ?, ?)",
            (acct["account_id"], ref_id, label, effective_from, now),
        )
    return "added" if bound else "new"


def _fingerprint_count(conn: sqlite3.Connection, account_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM external_ref WHERE entity_type = 'account' AND entity_id = ? "
        "AND system = ? AND ref_kind = ?",
        (account_id, FINGERPRINT_SYSTEM, FINGERPRINT_KIND),
    ).fetchone()[0]


def _possible_duplicates(
    conn: sqlite3.Connection, account_id: int, batch_id: int, rows_new: list[dict]
) -> list[dict]:
    """New rows matching the account's rows from other batches by date and amount."""
    found = []
    for row in rows_new:
        txn_ids = [r["txn_id"] for r in conn.execute(
            "SELECT txn_id FROM txn WHERE account_id = ? AND posted_on = ? "
            "AND amount_minor = ? AND import_batch_id IS NOT ? ORDER BY txn_id",
            (account_id, row["posted_on"], row["amount_minor"], batch_id),
        )]
        if txn_ids:
            found.append({"ordinal": row["ordinal"], "posted_on": row["posted_on"],
                          "amount_minor": row["amount_minor"], "txn_ids": txn_ids})
    return found


def _overlap_warning(found: list[dict], account: str, dry_run: bool) -> str:
    first = min(d["posted_on"] for d in found)
    last = max(d["posted_on"] for d in found)
    done = "they would be imported" if dry_run else "they were imported"
    return (
        f"{len(found)} new transaction(s) match existing rows of {account!r} by date and "
        f"amount but not by transaction id ({first} to {last}) - the old and new platform's "
        f"exports may overlap; {done}, review them with `pf txn list --account {account} "
        f"--since {first} --until {last}`"
    )


def import_ofx(
    conn: sqlite3.Connection,
    file_path: str | Path,
    *,
    account: str,
    key_path: str | Path,
    dry_run: bool = False,
    rebind_account: bool = False,
    rules_file: str | Path | None = None,
    rebind_label: str | None = None,
    rebind_from: str | None = None,
) -> dict:
    """Import one OFX/QFX statement file into the account named ``account``.

    ``key_path`` is the fingerprint key file (:func:`key_path_for` the database path); it is
    created by a real import that needs it, never by a dry run. See the module docstring for
    the rules. Expected refusals raise ``ValueError`` (including
    :class:`ofx.OfxError`) with nothing written. Returns ``status`` (``imported`` |
    ``dry_run`` | ``already_imported``), ``import_batch_id`` (None on a dry run),
    ``account``, ``format``, ``original_filename``, ``source_sha256``, ``currency``,
    ``binding`` (``new`` | ``match`` | ``added``), ``counts`` {new, duplicate, conflict},
    ``conflicts`` [{ordinal, txn_id, existing {posted_on, amount_minor}, incoming {...}}],
    ``date_range`` {start, end} or None, ``ledger_balance`` {amount_minor, as_of} or None,
    ``first_posted_on`` and ``last_posted_on``, ``batch_accounts`` (sorted names of the
    accounts holding rows of this batch; for ``already_imported`` this is where the earlier
    import went, possibly empty) and ``account_matches`` (False when an ``already_imported``
    batch's rows are in other accounts than ``account``, None when that is unknown because the
    batch added no rows). For ``dry_run``, ``batch_accounts`` is where the new rows would go.
    ``categorized`` is how many new rows the rules file (``rules_file``, None for none)
    categorized, and ``warnings`` lists problems that did not stop the import (a missing or
    invalid rules file, possible duplicates). ``possible_duplicates`` lists the new rows that
    match the account's rows from other batches by date and amount (only checked on an account
    with more than one fingerprint): [{ordinal, posted_on, amount_minor, txn_ids}].
    ``rebind_label`` / ``rebind_from`` (with ``rebind_account`` only) note a rebind that adds
    a fingerprint; ``rebind_note`` {label, effective_from} is the note recorded, else None.
    No account numbers, only masked tails.
    """
    db.require_migrated(conn)
    if conn.in_transaction:
        raise db.DbError("import needs a connection with no open transaction")
    if (rebind_label is not None or rebind_from is not None) and not rebind_account:
        raise ValueError("--rebind-label/--rebind-from need --rebind-account - nothing imported")
    if rebind_label is not None:
        rebind_label = accounts.clean_name(rebind_label, "rebind label")
    rebind_from = accounts.clean_date(rebind_from, "--rebind-from date")
    if rebind_from is not None and rebind_from > date.today().isoformat():
        raise ValueError(f"--rebind-from date {rebind_from} is in the future")
    path = Path(file_path)
    filename = ofx.sanitize_text(path.name)
    acct = _account(conn, account)
    data = _read_file(path)
    sha256 = hashlib.sha256(data).hexdigest()
    result: dict = {
        "status": None,
        "import_batch_id": None,
        "account": acct["name"],
        "format": "qfx" if path.suffix.lower() == ".qfx" else "ofx",
        "original_filename": filename,
        "source_sha256": sha256,
        "currency": None,
        "account_tail": None,
        "binding": None,
        "counts": {"new": 0, "duplicate": 0, "conflict": 0},
        "conflicts": [],
        "date_range": None,
        "ledger_balance": None,
        "first_posted_on": None,
        "last_posted_on": None,
        "batch_accounts": [],
        "account_matches": True,
        "categorized": 0,
        "possible_duplicates": [],
        "rebind_note": None,
        "warnings": [],
    }

    def already(row: sqlite3.Row) -> dict:
        names = [r["name"] for r in conn.execute(
            "SELECT DISTINCT a.name FROM txn t JOIN account a ON a.account_id = t.account_id "
            "WHERE t.import_batch_id = ? ORDER BY a.name",
            (row["import_batch_id"],),
        )]
        result.update(status="already_imported", import_batch_id=row["import_batch_id"],
                      imported_at=row["imported_at"], batch_accounts=names,
                      account_matches=(acct["name"] in names) if names else None)
        return result

    prior_sql = "SELECT import_batch_id, imported_at FROM import_batch WHERE source_sha256 = ?"
    prior = conn.execute(prior_sql, (sha256,)).fetchone()
    if prior is not None:
        return already(prior)

    key_path = Path(key_path)
    key = load_key(key_path)  # validated up front, even on a dry run
    statement = _only_statement(ofx.parse(data))
    _check_account_matches(statement, acct)
    _check_unique_fitids(statement)
    rows = _rows(statement)
    dates = sorted(r["posted_on"] for r in rows)
    result.update(
        currency=statement.currency,
        account_tail=statement.account_tail,
        ledger_balance=_ledger_balance(statement),
        date_range=({"start": statement.start, "end": statement.end}
                    if statement.start or statement.end else None),
        first_posted_on=dates[0] if dates else None,
        last_posted_on=dates[-1] if dates else None,
    )

    conn.execute("BEGIN IMMEDIATE")
    try:
        prior = conn.execute(prior_sql, (sha256,)).fetchone()
        if prior is not None:  # another importer won the race
            conn.rollback()
            return already(prior)
        result["binding"] = _bind_account(
            conn, acct, statement, rebind=rebind_account, key=key, key_path=key_path,
            dry_run=dry_run, label=rebind_label, effective_from=rebind_from,
        )
        if result["binding"] == "added" and (rebind_label is not None
                                             or rebind_from is not None):
            result["rebind_note"] = {"label": rebind_label, "effective_from": rebind_from}
        now = db.utc_now()
        batch_id = conn.execute(
            "INSERT INTO import_batch (source_sha256, format, original_filename, imported_at) "
            "VALUES (?, ?, ?, ?)",
            (sha256, result["format"], filename, now),
        ).lastrowid
        counts = result["counts"]
        rows_new = []
        for row in rows:
            existing = conn.execute(
                "SELECT txn_id, posted_on, amount_minor FROM txn "
                "WHERE account_id = ? AND dedup_key = ?",
                (acct["account_id"], row["dedup_key"]),
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO txn (account_id, posted_on, amount_minor, currency, "
                    "description, payee, import_batch_id, dedup_key, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (acct["account_id"], row["posted_on"], row["amount_minor"],
                     statement.currency, row["description"], row["payee"], batch_id,
                     row["dedup_key"], now),
                )
                counts["new"] += 1
                rows_new.append(row)
            elif (existing["posted_on"], existing["amount_minor"]) == (
                    row["posted_on"], row["amount_minor"]):
                counts["duplicate"] += 1
            else:
                counts["conflict"] += 1
                result["conflicts"].append({
                    "ordinal": row["ordinal"],
                    "txn_id": existing["txn_id"],
                    "existing": {"posted_on": existing["posted_on"],
                                 "amount_minor": existing["amount_minor"]},
                    "incoming": {"posted_on": row["posted_on"],
                                 "amount_minor": row["amount_minor"]},
                })
        result["batch_accounts"] = [acct["name"]] if counts["new"] else []
        if rows_new and (result["binding"] == "added"
                         or _fingerprint_count(conn, acct["account_id"]) > 1):
            found = _possible_duplicates(conn, acct["account_id"], batch_id, rows_new)
            if found:
                result["possible_duplicates"] = found
                result["warnings"].append(_overlap_warning(found, acct["name"], dry_run))
        if rules_file is not None:
            try:
                loaded = rules.load_rules(conn, rules_file)
            except rules.RulesError as exc:
                result["warnings"].append(f"{exc} - the rows of this import are left "
                                          "uncategorized")
            else:
                applied = rules.apply_rules(conn, loaded, ["t.import_batch_id = ?"],
                                            [batch_id])
                result["categorized"] = applied["counts"]["assigned"]
        if dry_run:
            conn.rollback()
            result["status"] = "dry_run"
        else:
            conn.commit()
            result.update(status="imported", import_batch_id=batch_id)
    except BaseException:
        conn.rollback()
        raise
    return result


def binding_history(conn: sqlite3.Connection, *, account: str) -> list[dict]:
    """The account's statement-account bindings in order: ``bound_at``, ``kind`` ('first'
    or 'rebind') and the rebind note's ``label`` and ``effective_from`` (None when absent).
    Never returns the fingerprint itself."""
    db.require_migrated(conn)
    aid = accounts._account_id(conn, account)
    rows = conn.execute(
        "SELECT e.created_at, r.label, r.effective_from FROM external_ref e "
        "LEFT JOIN account_rebind r ON r.external_ref_id = e.external_ref_id "
        "WHERE e.entity_type = 'account' AND e.entity_id = ? AND e.system = ? "
        "AND e.ref_kind = ? ORDER BY e.external_ref_id",
        (aid, FINGERPRINT_SYSTEM, FINGERPRINT_KIND))
    return [{"bound_at": r["created_at"], "kind": "first" if n == 0 else "rebind",
             "label": r["label"], "effective_from": r["effective_from"]}
            for n, r in enumerate(rows)]


def snapshot_after_import(
    db_path: str | Path, *, backup_arg: str | None = None, config_arg: str | None = None
) -> tuple[str | None, list[str]]:
    """Snapshot and prune after a committed import; never raises for expected failures.

    Returns ``(snapshot path or None, warnings)``. The import is already committed, so a
    missing backup directory or a failed snapshot/prune is reported, not raised.
    """
    committed = "the import itself is committed"
    try:
        backup_dir = config.resolve_backup_dir(backup_arg, config_arg)
    except config.ConfigError as exc:  # includes NoBackupDir
        return None, [f"no snapshot taken: {exc}; {committed}"]
    try:
        snapshot = backup.create_backup(db_path, backup_dir)
    except (db.DbError, OSError, sqlite3.Error) as exc:
        return None, [f"snapshot after import failed: {exc}; {committed}"]
    warnings = []
    try:
        backup.prune(backup_dir, config.resolve_keep_last(config_arg), protect=snapshot)
    except (config.ConfigError, OSError, ValueError) as exc:
        warnings.append(f"snapshot {snapshot} was written, but pruning old snapshots "
                        f"failed: {exc}")
    return str(snapshot), warnings

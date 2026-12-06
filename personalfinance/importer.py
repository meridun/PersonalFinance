"""Statement import: one OFX/QFX or CSV file into one named account, atomically and idempotently.

Shared by the CLI (``pf import``) and the MCP wrapper (``import_file``) through
:func:`import_statement`, which picks the format from the extension and the profile: a ``.csv``
file is read by :func:`import_csv` through a named mapping profile (:mod:`personalfinance.csvfile`)
and every other file by :func:`import_ofx`. The OFX pipeline:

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
   accounts. Raw account numbers are never stored.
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
   ``conflict``, never overwritten and reported for a human to decide.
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

CSV differs only where the format does: the profile decides columns and sign, the currency is
the account's (a profile may declare one, which must match), rows are keyed ``csv:id:<id>`` or
``csv:<hash of date, amount and normalised description>#<occurrence>``
(:func:`csvfile.dedup_key`), and an account identifier, when the profile names one, is bound
exactly as above but under ``system = 'csv'``; with none the import is ``unbound``.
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
from pathlib import Path

from . import accounts, backup, config, csvfile, db, money, ofx, rules

OFX_SYSTEM = "ofx"
CSV_SYSTEM = "csv"
FINGERPRINT_SYSTEM = OFX_SYSTEM  # kept for callers of the OFX-only name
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
    *,
    system: str,
    bank_id: str | None,
    acct_id: str,
    tail: str,
    rebind: bool,
    key: bytes | None,
    key_path: Path,
    dry_run: bool,
) -> str:
    """Check (and on first use create) the account binding; returns 'new'|'match'|'added'.

    With no key file: if any account is already bound, the key was lost, so every binding is
    unrecognisable (including the cross-account guard) - refuse unless ``rebind``. Otherwise
    (or with ``rebind``) a real import creates the key and a dry run uses a throwaway one.
    Bindings are kept per ``system`` (``ofx`` | ``csv``); the lost-key guard counts both.
    """
    if key is None:
        any_binding = conn.execute(
            "SELECT 1 FROM external_ref WHERE entity_type = 'account' AND system IN (?, ?) "
            "AND ref_kind = ? LIMIT 1",
            (OFX_SYSTEM, CSV_SYSTEM, FINGERPRINT_KIND),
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
    fingerprint = account_fingerprint(key, bank_id, acct_id)
    owner = conn.execute(
        "SELECT a.name FROM external_ref r JOIN account a ON a.account_id = r.entity_id "
        "WHERE r.entity_type = 'account' AND r.system = ? AND r.ref_kind = ? "
        "AND r.ref_value = ? AND r.entity_id != ? ORDER BY a.name LIMIT 1",
        (system, FINGERPRINT_KIND, fingerprint, acct["account_id"]),
    ).fetchone()
    if owner is not None:
        raise ValueError(
            f"this statement ({tail}) belongs to account {owner['name']!r}, "
            f"not {acct['name']!r} - nothing imported"
        )
    bound = {
        row["ref_value"] for row in conn.execute(
            "SELECT ref_value FROM external_ref WHERE entity_type = 'account' AND entity_id = ? "
            "AND system = ? AND ref_kind = ?",
            (acct["account_id"], system, FINGERPRINT_KIND),
        )
    }
    if fingerprint in bound:
        return "match"
    if bound and not rebind:
        raise ValueError(
            f"account {acct['name']!r} is bound to a different statement account than this "
            f"file's ({tail}) - nothing imported. Either the file is for "
            f"another account, or the key file {KEY_FILENAME} beside the database was lost or "
            "replaced. If the account is right (also after a reissued card or a lost key), the "
            "owner can confirm with `pf import <file> --account <name> --rebind-account`"
        )
    conn.execute(
        "INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, ref_value, "
        "created_at) VALUES ('account', ?, ?, ?, ?, ?)",
        (acct["account_id"], system, FINGERPRINT_KIND, fingerprint, db.utc_now()),
    )
    return "added" if bound else "new"


def import_ofx(
    conn: sqlite3.Connection,
    file_path: str | Path,
    *,
    account: str,
    key_path: str | Path,
    dry_run: bool = False,
    rebind_account: bool = False,
    rules_file: str | Path | None = None,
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
    invalid rules file). No account numbers, only masked tails.
    """
    path, acct, data, sha256, filename = _identify(conn, file_path, account)
    result = _new_result(acct, "qfx" if path.suffix.lower() == ".qfx" else "ofx", filename,
                         sha256)
    prior = conn.execute(_PRIOR_SQL, (sha256,)).fetchone()
    if prior is not None:
        return _already(conn, acct, result, prior)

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

    def bind(c: sqlite3.Connection) -> str:
        return _bind_account(
            c, acct, system=OFX_SYSTEM, bank_id=statement.bank_id, acct_id=statement.acct_id,
            tail=statement.account_tail, rebind=rebind_account, key=key, key_path=key_path,
            dry_run=dry_run,
        )

    return _write_batch(conn, acct, rows, sha256=sha256, filename=filename,
                        currency=statement.currency, bind=bind, dry_run=dry_run,
                        rules_file=rules_file, result=result)


_PRIOR_SQL = "SELECT import_batch_id, imported_at FROM import_batch WHERE source_sha256 = ?"


def _identify(conn: sqlite3.Connection, file_path: str | Path,
              account: str) -> tuple[Path, sqlite3.Row, bytes, str, str]:
    """Checks shared by every format, then the file's identity: path, account, bytes, sha256
    and the sanitised base name."""
    db.require_migrated(conn)
    if conn.in_transaction:
        raise db.DbError("import needs a connection with no open transaction")
    path = Path(file_path)
    filename = ofx.sanitize_text(path.name)
    acct = _account(conn, account)
    data = _read_file(path)
    return path, acct, data, hashlib.sha256(data).hexdigest(), filename


def _new_result(acct: sqlite3.Row, fmt: str, filename: str, sha256: str) -> dict:
    return {
        "status": None,
        "import_batch_id": None,
        "account": acct["name"],
        "format": fmt,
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
        "warnings": [],
    }


def _already(conn: sqlite3.Connection, acct: sqlite3.Row, result: dict,
             row: sqlite3.Row) -> dict:
    names = [r["name"] for r in conn.execute(
        "SELECT DISTINCT a.name FROM txn t JOIN account a ON a.account_id = t.account_id "
        "WHERE t.import_batch_id = ? ORDER BY a.name",
        (row["import_batch_id"],),
    )]
    result.update(status="already_imported", import_batch_id=row["import_batch_id"],
                  imported_at=row["imported_at"], batch_accounts=names,
                  account_matches=(acct["name"] in names) if names else None)
    return result


def _write_batch(conn: sqlite3.Connection, acct: sqlite3.Row, rows: list[dict], *,
                 sha256: str, filename: str, currency: str, bind, dry_run: bool,
                 rules_file: str | Path | None, result: dict) -> dict:
    """The one write transaction: binding (``bind(conn)`` returns its status), the batch, every
    row (new / duplicate / conflict by ``dedup_key``) and the rules, committed together or
    rolled back (always on a dry run)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        prior = conn.execute(_PRIOR_SQL, (sha256,)).fetchone()
        if prior is not None:  # another importer won the race
            conn.rollback()
            return _already(conn, acct, result, prior)
        result["binding"] = bind(conn)
        now = db.utc_now()
        batch_id = conn.execute(
            "INSERT INTO import_batch (source_sha256, format, original_filename, imported_at) "
            "VALUES (?, ?, ?, ?)",
            (sha256, result["format"], filename, now),
        ).lastrowid
        counts = result["counts"]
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
                     currency, row["description"], row["payee"], batch_id,
                     row["dedup_key"], now),
                )
                counts["new"] += 1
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


def _csv_rows(statement: csvfile.CsvStatement, currency: str) -> list[dict]:
    """Validated rows with their dedup keys; any bad amount refuses the whole file."""
    rows = []
    seen: Counter = Counter()
    for r in statement.rows:
        try:
            amount_minor = money.parse_amount(r.amount_text, currency)
        except money.MoneyError as exc:
            raise csvfile.CsvError(f"data row {r.ordinal} (line {r.line}), amount: {exc} - "
                                   "nothing imported") from None
        if r.negate:
            amount_minor = -amount_minor
        triple = (r.posted_on, amount_minor, csvfile.normalise_description(r.description))
        occurrence = seen[triple]
        seen[triple] += 1
        rows.append({
            "ordinal": r.ordinal,
            "posted_on": r.posted_on,
            "amount_minor": amount_minor,
            "payee": r.payee,
            "description": r.description,
            "dedup_key": csvfile.dedup_key(r, amount_minor, occurrence),
        })
    return rows


UNBOUND_NOTICE = ("account binding: none - this profile names no account identifier, so "
                  "--account was the only guard")


def import_csv(
    conn: sqlite3.Connection,
    file_path: str | Path,
    *,
    account: str,
    profile: csvfile.Profile,
    key_path: str | Path,
    dry_run: bool = False,
    rebind_account: bool = False,
    rules_file: str | Path | None = None,
) -> dict:
    """Import one CSV file, read through ``profile``, into the account named ``account``.

    Same result keys and refusals as :func:`import_ofx`; ``format`` is ``csv``,
    ``date_range`` and ``ledger_balance`` are None, ``currency`` is the account's, and
    ``binding`` is ``new`` | ``match`` | ``added`` or ``unbound`` when the profile names no
    account identifier (no fingerprint, so a missing key file does not matter; a malformed one
    is still refused). A file that does not match its profile raises :class:`csvfile.CsvError`
    with nothing written.
    """
    path, acct, data, sha256, filename = _identify(conn, file_path, account)
    result = _new_result(acct, "csv", filename, sha256)
    prior = conn.execute(_PRIOR_SQL, (sha256,)).fetchone()
    if prior is not None:
        return _already(conn, acct, result, prior)

    key_path = Path(key_path)
    key = load_key(key_path)  # validated up front, even on a dry run or an unbound import
    currency = acct["currency"]
    if profile.currency is not None and profile.currency != currency:
        raise ValueError(
            f"profile {ofx.sanitize_text(profile.name)!r} declares currency {profile.currency} "
            f"but account {acct['name']!r} is {currency} - nothing imported"
        )
    statement = csvfile.parse(data, profile)
    rows = _csv_rows(statement, currency)
    dates = sorted(r["posted_on"] for r in rows)
    result.update(currency=currency, account_tail=statement.account_tail,
                  first_posted_on=dates[0], last_posted_on=dates[-1])

    def bind(c: sqlite3.Connection) -> str:
        if statement.acct_id is None:
            return "unbound"
        return _bind_account(
            c, acct, system=CSV_SYSTEM, bank_id=None, acct_id=statement.acct_id,
            tail=statement.account_tail, rebind=rebind_account, key=key, key_path=key_path,
            dry_run=dry_run,
        )

    return _write_batch(conn, acct, rows, sha256=sha256, filename=filename, currency=currency,
                        bind=bind, dry_run=dry_run, rules_file=rules_file, result=result)


def import_statement(
    conn: sqlite3.Connection,
    file_path: str | Path,
    *,
    account: str,
    key_path: str | Path,
    profile: csvfile.Profile | None = None,
    dry_run: bool = False,
    rebind_account: bool = False,
    rules_file: str | Path | None = None,
) -> dict:
    """Import one statement file: ``.csv`` (any case) through ``profile`` with
    :func:`import_csv`, anything else with :func:`import_ofx`. A ``.csv`` without a profile,
    or a profile for any other file, is refused before anything is read."""
    is_csv = Path(file_path).suffix.lower() == ".csv"
    if is_csv and profile is None:
        raise ValueError("a .csv file needs a mapping profile (--profile <name>) - nothing "
                         "imported")
    if not is_csv and profile is not None:
        raise ValueError("--profile applies only to .csv files - nothing imported")
    common = dict(account=account, key_path=key_path, dry_run=dry_run,
                  rebind_account=rebind_account, rules_file=rules_file)
    if is_csv:
        return import_csv(conn, file_path, profile=profile, **common)
    return import_ofx(conn, file_path, **common)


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

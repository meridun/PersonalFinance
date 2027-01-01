"""Statement import: one OFX/QFX or CSV file into one named account, atomically and idempotently.

Shared by the CLI (``pf import``) and the MCP wrapper (``import_file``) through
:func:`import_statement`, which picks the format from the extension and the profile: a ``.csv``
file is read by :func:`import_csv` through a named mapping profile (:mod:`personalfinance.csvfile`)
and every other file by :func:`import_ofx`. The OFX pipeline:

1. **File identity.** The sha256 of the file's bytes; a hash already in
   ``import_batch.source_sha256`` returns ``already_imported`` and writes nothing, whatever
   the account (:func:`_prior_batch`). Every batch records the account it was imported into.
2. **Parse** with :mod:`personalfinance.ofx` (untrusted input; bounded and strict). The file
   must hold exactly one statement: bank, credit card or investment.
3. **Guards, all before any write:** the statement currency equals the account's; a
   credit-card statement goes only into a ``credit_card`` account and a bank statement never
   into one; an investment statement goes only into an ``investment`` or ``retirement``
   account and a bank or credit-card statement never into one; no FITID repeats inside the
   file; every amount converts exactly (:func:`money.parse_amount`).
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
   more than one fingerprint (either system, or this import adds one), each new row is also
   compared with the account's rows from other batches by date and amount: a match is listed
   in ``possible_duplicates`` with a warning, since the old and new platform's exports of the
   same period may carry different transaction ids. The row is still inserted.
7. **One transaction.** Binding, ``import_batch`` row and ``txn`` rows commit together or not
   at all (``BEGIN IMMEDIATE`` serialises concurrent importers). ``dry_run`` runs everything
   and rolls back.
8. **Categories.** With a rules file (:mod:`personalfinance.rules`), the new rows are
   categorized inside that same transaction. A rules file that is missing or invalid does not
   stop the import: the rows stay uncategorized and ``warnings`` says why.
9. **Statement balance.** A ledger balance with an amount and a date (for an investment
   statement, its market value: :func:`_market_value`) is recorded as a
   ``statement`` balance snapshot (:mod:`personalfinance.balances`) in that same transaction.
   A different balance already stored for the account and date is kept (first wins) and
   ``warnings`` says so; the same balance is a silent no-op. An investment statement's
   ``AVAILCASH`` is left out when a money-market position at unit price 1 holds the same
   amount (the broker lists its cash twice); a position equal to it that is not such a fund
   makes a real import refuse until the owner picks ``avail_cash`` (``balance_parts``).

**Investment statements** import at cash level: each entry is a row with its ``TOTAL`` (an
``INVBANKTRAN`` its ``TRNAMT``), plus one ``txn_investment`` row (action, the internal flag
reports use to leave buys, sells and reinvestments out, and units and unit price as text). A
reinvestment becomes two rows, income and the internal reinvestment (:func:`_investment_rows`),
unless its income is also an ``INCOME`` entry of the file: then the income is stored once and
``income_pairs`` reports the pair (:func:`reinvest.settle_rows`). Income already stored twice for
an entry of the file is only warned about.

Sign: OFX ``TRNAMT`` is already account-relative - negative is money out of the account (a
purchase, withdrawal or fee; on a card, a charge) and positive is money in (a deposit; on a
card, a payment or refund) - for bank and credit-card statements alike. That is exactly the
schema's convention, so amounts are stored as written, never negated.

CSV differs only where the format does: the profile decides columns and sign, the currency is
the account's (a profile may declare one, which must match), rows are keyed ``csv:id:<id>`` or
``csv:<hash of date, amount and normalised description>#<occurrence>``
(:func:`csvfile.dedup_key`), and an account identifier, when the profile names one, is bound
exactly as above but under ``system = 'csv'``; with none the import is ``unbound`` (and a
rebind note is refused, as there is no binding to annotate). The possible-duplicate check is
shared by both formats.

**Agent extraction** (:func:`import_extraction`) covers accounts with no download: an agent reads
a statement document and submits its rows (:mod:`personalfinance.extraction`). The document is
only hashed; the batch identity is (document sha256, account), so one document holding
statements for several accounts imports once per account, and the batches share its hash. The
rows are validated, must reconcile with any stated totals, are keyed ``ext:<hash of date,
amount and normalised description>#<occurrence>``, and go through the same write transaction
as ``format = 'extraction'`` with no account binding. Dedup spans the account's batches, so a
row a later statement repeats (an overlapping period, or a charge billed again with its original
date and text) is a ``duplicate`` and not stored; ``reconciliation`` then says how many rows
were not stored and what the stored rows sum to, and a warning names the owner's recovery,
``add_missing`` (CLI only: ``pf import-extraction ... --add-missing``), which adds to the
document's existing batch exactly the rows of a reconciled submission the batch lacks.

**Checking an extraction** (:func:`check_extraction`) only reads: it takes the same submission,
needs no document, and lists the rows with no transaction of the same date and amount in the
account, whatever imported it. It finds rows a download left out.

Every import result lists each row counted ``duplicate`` in ``duplicates`` (ordinal, date, amount,
description and the matched ``txn_id``), whatever the format.
"""

from __future__ import annotations

import decimal
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import stat
import time
from collections import Counter
from collections.abc import Mapping
from datetime import date, timedelta
from pathlib import Path

from . import (
    accounts,
    backup,
    balances,
    config,
    csvfile,
    db,
    extraction,
    money,
    ofx,
    reinvest,
    rules,
)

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
        "SELECT account_id, name, type, currency, valuation_only FROM account WHERE name = ?",
        (name,)
    ).fetchone()
    if row is None:
        raise ValueError(
            f"no account named {name!r} - see `pf account list`, or add it with "
            "`pf account add --name <name> --type <type> [--currency <code>]`"
        )
    return row


def _transaction_account(conn: sqlite3.Connection, name: str) -> sqlite3.Row:
    """:func:`_account`, refusing a valuation-only account, which holds no transactions."""
    acct = _account(conn, name)
    if acct["valuation_only"]:
        raise ValueError(
            f"account {acct['name']!r} is valuation-only: it holds no transactions, only "
            "hand-entered balances (pf balance add) - nothing imported")
    return acct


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


NEAR_DATE_DAYS = 5  # how far check_extraction looks for a missing row under another date

INVESTMENT_ACCOUNT_TYPES = ("investment", "retirement")
# txn_investment.action values (checked here, not by a CHECK list: migrations/009_investment.sql)
INVESTMENT_ACTIONS = ("buy", "sell", "reinvest", "income", "expense", "cash")


def _check_account_matches(statement: ofx.Statement, acct: sqlite3.Row) -> None:
    if statement.currency != acct["currency"]:
        raise ValueError(
            f"statement currency {statement.currency} does not match account "
            f"{acct['name']!r} ({acct['currency']}) - nothing imported"
        )
    if statement.kind == "investment" and acct["type"] not in INVESTMENT_ACCOUNT_TYPES:
        raise ValueError(
            f"this is an investment statement ({statement.account_tail}) but account "
            f"{acct['name']!r} is a {acct['type']} account - nothing imported"
        )
    if statement.kind != "investment" and acct["type"] in INVESTMENT_ACCOUNT_TYPES:
        what = "credit card" if statement.kind == "credit_card" else "bank"
        raise ValueError(
            f"this is a {what} statement ({statement.account_tail}) but account "
            f"{acct['name']!r} is a {acct['type']} account - nothing imported"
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
    """Validated rows for every transaction; any bad amount refuses the whole file.

    An investment statement's rows also carry ``investment`` {action, internal, units_text,
    unit_price_text}, and a reinvestment becomes two rows (see :func:`_investment_rows`). They
    also carry ``ofx_type`` and ``security_key`` for :func:`reinvest.settle_rows`; neither is
    stored or returned."""
    rows = []
    investment = statement.kind == "investment"
    for t in statement.transactions:
        field = "TOTAL" if investment and t.action != "cash" else "TRNAMT"
        try:
            amount_minor = money.parse_amount(t.amount_text, statement.currency)
        except money.MoneyError as exc:
            raise ofx.OfxError(
                f"statement 1, transaction {t.ordinal}: {field}: {exc}") from None
        row = {
            "ordinal": t.ordinal,
            "posted_on": t.posted_on,
            "amount_minor": amount_minor,
            "payee": t.name,
            "description": t.memo,
            "dedup_key": "ofx:" + t.fitid,
        }
        if investment:
            row.update(ofx_type=t.ofx_type, security_key=t.security_key)
        rows.extend(_investment_rows(t, row) if investment else [row])
    return rows


def _investment_rows(t: ofx.Transaction, row: dict) -> list[dict]:
    """The row(s) for one investment entry. The description is the entry type, its
    ``INCOMETYPE`` and ``": " + MEMO`` (an ``INVBANKTRAN`` keeps its ``STMTTRN`` memo). A
    ``REINVEST`` is income paid and spent inside the account: an income row of ``+|TOTAL|``
    (key ``ofx:<FITID>#income``, counted) and then the internal reinvestment of ``-|TOTAL|``
    (key ``ofx:<FITID>``), whatever sign the file wrote."""
    def described(kind: str, suffix: str = "") -> str:
        text = kind + (f" {t.income_type}" if t.income_type else "") + suffix
        return text + (f": {t.memo}" if t.memo else "")

    def investment(action: str, internal: bool, units: str | None,
                   price: str | None) -> dict:
        return {"action": action, "internal": internal, "units_text": units,
                "unit_price_text": price}

    if t.action == "cash":
        return [{**row, "investment": investment("cash", False, None, None)}]
    if t.action != "reinvest":
        return [{**row, "description": described(t.ofx_type),
                 "investment": investment(t.action, t.internal, t.units_text,
                                          t.unit_price_text)}]
    amount = abs(row["amount_minor"])
    income = {**row, "amount_minor": amount, "description": described("INCOME", " (reinvested)"),
              "dedup_key": row["dedup_key"] + "#income",
              "investment": investment("income", False, None, None)}
    reinvest = {**row, "amount_minor": -amount, "description": described(t.ofx_type),
                "investment": investment("reinvest", True, t.units_text, t.unit_price_text)}
    return [income, reinvest]


def _ledger_balance(statement: ofx.Statement) -> dict | None:
    if statement.ledger_balance_text is None:
        return None
    try:
        amount = money.parse_amount(statement.ledger_balance_text, statement.currency)
    except money.MoneyError as exc:
        raise ofx.OfxError(f"statement 1: LEDGERBAL BALAMT: {exc}") from None
    return {"amount_minor": amount, "as_of": statement.ledger_as_of}


AVAIL_CASH_CHOICES = ("add", "omit")
_AVAIL_CASH_ONLY_INVESTMENT = ("--avail-cash applies only to investment statements - nothing "
                               "imported")


def _unit_price_is_one(text: str | None) -> bool:
    """``UNITPRICE`` text equals 1 exactly (decimal arithmetic, never float)."""
    if text is None:
        return False
    try:
        return decimal.Decimal(text.replace(",", ".")) == 1
    except decimal.InvalidOperation:
        return False


def _cash_fund_positions(statement: ofx.Statement, cash_minor: int,
                         position_minors: list[int]) -> list[int]:
    """Ordinals of the positions that are the account's cash fund: a money-market security
    (:attr:`ofx.Position.money_market`) at unit price 1 whose market value equals a non-zero
    ``AVAILCASH``. Empty when ``cash_minor`` is 0."""
    if cash_minor == 0:
        return []
    return [p.ordinal for p, minor in zip(statement.positions, position_minors, strict=True)
            if minor == cash_minor and p.money_market and _unit_price_is_one(p.unit_price_text)]


def _ordinals(found: list[int]) -> str:
    return ("position " if len(found) == 1 else "positions ") + ", ".join(map(str, found))


def _market_value(statement: ofx.Statement, avail_cash: str | None = None
                  ) -> tuple[dict | None, dict | None, list[str], list[int]]:
    """An investment statement's total market value as of ``DTASOF``: every ``INVPOSLIST``
    position's ``MKTVAL`` plus ``INVBAL`` ``AVAILCASH`` (0 when absent), unless that cash is
    also listed as a position. Returns ``(ledger_balance, balance_parts, warnings,
    ambiguous)``: ``ledger_balance`` is ``{"amount_minor", "as_of"}`` or None with a warning
    when there is no usable value (a derived value, so an amount that does not convert exactly
    records nothing - a partial sum would be wrong - rather than refusing the file).

    The cash rule: ``AVAILCASH`` is left out (``omitted``) when at least one position is the
    account's cash fund (:func:`_cash_fund_positions`), else ``added`` (``none`` when the file
    has no ``AVAILCASH``); ``avail_cash`` (``add`` | ``omit``) forces either treatment.
    ``ambiguous`` lists, when no override is given and the rule added the cash, the positions
    whose market value equals a non-zero ``AVAILCASH`` but that are not a cash fund: the file
    does not say whether that cash is counted twice, so a real import is refused
    (:func:`import_ofx`) and the dry run warns. ``balance_parts`` is ``{cash_minor,
    positions_minor, total_minor, cash_rule, cash_rule_source (auto | override),
    cash_fund_positions}``."""
    def nothing(why: str) -> tuple[None, None, list[str], list[int]]:
        return None, None, [f"no balance snapshot recorded for this investment statement: "
                            f"{why}"], []

    if statement.as_of is None:
        return nothing("it states no DTASOF date")
    if statement.cash_balance_text is None and not statement.positions:
        return nothing("it lists no positions or cash balance")
    parts = [("INVBAL AVAILCASH", statement.cash_balance_text)] if \
        statement.cash_balance_text is not None else []
    parts += [(f"position {n} MKTVAL", text)
              for n, text in enumerate(statement.position_values, start=1)]
    minors = []
    for what, text in parts:
        if not text:
            return nothing(f"{what} is missing")
        try:
            minors.append(money.parse_amount(text, statement.currency))
        except money.MoneyError as exc:
            return nothing(f"{what} does not convert exactly ({exc})")
    cash_minor = minors.pop(0) if statement.cash_balance_text is not None else None
    positions_minor = sum(minors)
    funds = _cash_fund_positions(statement, cash_minor or 0, minors)
    if cash_minor is None:
        rule = "none"
    elif avail_cash is not None:
        rule = "omitted" if avail_cash == "omit" else "added"
    else:
        rule = "omitted" if funds else "added"
    total = positions_minor + (cash_minor if rule == "added" else 0)
    if abs(total) >= money.MAX_ABS_MINOR:
        return nothing("the total market value is out of range")
    warnings: list[str] = []
    ambiguous: list[int] = []
    if avail_cash is None and cash_minor:
        cash = f"{money.format_minor(cash_minor, statement.currency)} {statement.currency}"
        if funds:
            warnings.append(
                f"INVBAL AVAILCASH {cash} is left out of the balance because {_ordinals(funds)} "
                "is a money-market fund at unit price 1 with the same market value (the "
                "broker lists its cash as a position); if the cash is separate, the owner can "
                "import with `pf import <file> --account <name> --avail-cash add`")
        else:
            ambiguous = [p.ordinal for p, minor in zip(statement.positions, minors, strict=True)
                         if minor == cash_minor]
            if ambiguous:
                warnings.append(
                    f"INVBAL AVAILCASH {cash} equals the market value of "
                    f"{_ordinals(ambiguous)}, which is not a money-market fund at unit price "
                    "1, so the file does not say whether the broker already counts this cash "
                    "as that position; AVAILCASH was added, and a real import is refused until "
                    "the owner chooses: `pf import <file> --account <name> --avail-cash add` "
                    "(the cash is separate) or `--avail-cash omit` (the cash is that position)")
    balance_parts = {"cash_minor": cash_minor, "positions_minor": positions_minor,
                     "total_minor": total, "cash_rule": rule,
                     "cash_rule_source": "auto" if avail_cash is None else "override",
                     "cash_fund_positions": funds}
    return ({"amount_minor": total, "as_of": statement.as_of}, balance_parts, warnings,
            ambiguous)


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
    note: dict | None = None,
) -> str:
    """Check (and on first use create) the account binding; returns 'new'|'match'|'added'.

    With no key file: if any account is already bound, the key was lost, so every binding is
    unrecognisable (including the cross-account guard) - refuse unless ``rebind``. Otherwise
    (or with ``rebind``) a real import creates the key and a dry run uses a throwaway one.
    Bindings are kept per ``system`` (``ofx`` | ``csv``); the lost-key guard counts both.
    A rebind ``note`` ({label, effective_from}, from :func:`_rebind_note`) is recorded only on
    'added'; on 'new' or 'match' it is refused (the caller's transaction rolls back).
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
        if note is not None:
            raise ValueError(
                f"this file's statement account ({tail}) is already bound to this account "
                f"{acct['name']!r}, so there is no rebind to note - nothing imported; drop "
                "--rebind-label/--rebind-from")
        return "match"
    if note is not None and not bound:
        raise ValueError(
            f"account {acct['name']!r} is not bound yet: this is the first binding, nothing to "
            "annotate - nothing imported; drop --rebind-label/--rebind-from")
    if bound and not rebind:
        raise ValueError(
            f"account {acct['name']!r} is bound to a different statement account than this "
            f"file's ({tail}) - nothing imported. Either the file is for "
            f"another account, or the key file {KEY_FILENAME} beside the database was lost or "
            "replaced. If the account is right (also after a reissued card or a lost key), the "
            "owner can confirm with `pf import <file> --account <name> --rebind-account`"
        )
    now = db.utc_now()
    ref_id = conn.execute(
        "INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, ref_value, "
        "created_at) VALUES ('account', ?, ?, ?, ?, ?)",
        (acct["account_id"], system, FINGERPRINT_KIND, fingerprint, now),
    ).lastrowid
    if note is not None:
        conn.execute(
            "INSERT INTO account_rebind (account_id, external_ref_id, label, effective_from, "
            "created_at) VALUES (?, ?, ?, ?, ?)",
            (acct["account_id"], ref_id, note["label"], note["effective_from"], now),
        )
    return "added" if bound else "new"


def _rebind_note(rebind_account: bool, label: str | None,
                 effective_from: str | None) -> dict | None:
    """The validated rebind note {label, effective_from}, or None when neither is given.
    Refused (``ValueError``, before anything is read) without ``rebind_account``, for a blank
    or control-character label, or for a malformed or future date."""
    if label is None and effective_from is None:
        return None
    if not rebind_account:
        raise ValueError("--rebind-label/--rebind-from need --rebind-account - nothing imported")
    if label is not None:
        label = accounts.clean_name(label, "rebind label")
    effective_from = accounts.clean_date(effective_from, "--rebind-from date")
    if effective_from is not None and effective_from > date.today().isoformat():
        raise ValueError(f"--rebind-from date {effective_from} is in the future - nothing "
                         "imported")
    return {"label": label, "effective_from": effective_from}


def _fingerprint_count(conn: sqlite3.Connection, account_id: int) -> int:
    """The account's fingerprints across both systems."""
    return conn.execute(
        "SELECT COUNT(*) FROM external_ref WHERE entity_type = 'account' AND entity_id = ? "
        "AND system IN (?, ?) AND ref_kind = ?",
        (account_id, OFX_SYSTEM, CSV_SYSTEM, FINGERPRINT_KIND),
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


def _doubled_warning(found: list[tuple[sqlite3.Row, sqlite3.Row]], account: str) -> str:
    dates = [row["posted_on"] for pair in found for row in pair]
    return (
        f"{len(found)} reinvestment(s) of {account!r} count their income twice ({min(dates)} to "
        f"{max(dates)}): the INCOME entry and the REINVEST entry are both stored as income. "
        "The owner can list them with `pf txn list-doubled-income` and remove the extra row "
        "with `pf txn drop-doubled-income`"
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
    avail_cash: str | None = None,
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
    ``date_range`` {start, end} or None, ``ledger_balance`` {amount_minor, as_of} or None
    (for an investment statement, its total market value; when it has none usable,
    ``warnings`` says why),
    ``first_posted_on`` and ``last_posted_on``, ``batch_accounts`` (sorted names of the
    accounts holding rows of this batch; for ``already_imported`` this is where the earlier
    import went, possibly empty) and ``account_matches`` (False when an ``already_imported``
    batch's rows are in other accounts than ``account``, None when that is unknown because the
    batch added no rows). For ``dry_run``, ``batch_accounts`` is where the new rows would go.
    ``categorized`` is how many new rows the rules file (``rules_file``, None for none)
    categorized, and ``warnings`` lists problems that did not stop the import (a missing or
    invalid rules file, possible duplicates). ``possible_duplicates`` lists the new rows that
    match the account's rows from other batches by date and amount (checked only on a rebind
    or an account with more than one fingerprint): [{ordinal, posted_on, amount_minor,
    txn_ids}]. ``income_pairs`` lists an investment statement's reinvestments whose income is
    counted by an ``INCOME`` entry or an earlier import (:func:`reinvest.settle_rows`; rows left
    out are in none of ``counts``); empty for every other format and for ``already_imported``.
    ``rebind_label`` / ``rebind_from`` (with ``rebind_account`` only) note a rebind
    that adds a fingerprint; ``rebind_note`` {label, effective_from} is the note recorded, else
    None. ``balance_snapshot`` is :func:`balances.record_snapshot`'s result for the ledger
    balance (``status`` recorded | unchanged | conflict; on a dry run, what would happen), or
    None when the statement states no balance with a date or for ``already_imported``.
    ``balance_parts`` is, for an investment statement with a usable value, how its total was
    made: {cash_minor (None without ``AVAILCASH``), positions_minor, total_minor, cash_rule
    (``added`` | ``omitted`` | ``none``), cash_rule_source (``auto`` | ``override``),
    cash_fund_positions} (:func:`_market_value`); None otherwise. ``avail_cash`` (``add`` |
    ``omit``, an owner decision, CLI only) forces the cash rule; it is refused for any other
    value and for a statement that is not an investment statement. When a position's market
    value equals a non-zero ``AVAILCASH`` but it is not a money-market fund at unit price 1,
    a real import without ``avail_cash`` is refused with nothing written (a dry run warns).
    No account numbers, only masked tails.
    """
    _check_avail_cash(avail_cash)
    note = _rebind_note(rebind_account, rebind_label, rebind_from)
    path, acct, data, sha256, filename = _identify(conn, file_path, account)
    result = _new_result(acct, "qfx" if path.suffix.lower() == ".qfx" else "ofx", filename,
                         sha256)
    prior = _prior_batch(conn, sha256, result["format"], acct["account_id"])
    if prior is not None:
        return _already(conn, acct, result, prior)

    key_path = Path(key_path)
    key = load_key(key_path)  # validated up front, even on a dry run
    statement = _only_statement(ofx.parse(data))
    if avail_cash is not None and statement.kind != "investment":
        raise ValueError(_AVAIL_CASH_ONLY_INVESTMENT)
    _check_account_matches(statement, acct)
    _check_unique_fitids(statement)
    rows = _rows(statement)
    dates = sorted(r["posted_on"] for r in rows)
    if statement.kind == "investment":
        ledger_balance, balance_parts, warnings, ambiguous = _market_value(statement,
                                                                           avail_cash)
        if ambiguous and not dry_run:
            cash = money.format_minor(balance_parts["cash_minor"], statement.currency)
            raise ValueError(
                f"INVBAL AVAILCASH {cash} {statement.currency} equals the market value of "
                f"{_ordinals(ambiguous)}, which is not a money-market fund at unit price 1, so "
                "the file does not say whether the broker already counts this cash as that "
                "position - nothing imported. The owner must choose and rerun: `pf import "
                "<file> --account <name> --avail-cash add` (the cash is separate) or "
                "`--avail-cash omit` (the cash is that position); compare the dry run's "
                "balance parts with the broker's site")
        result["balance_parts"] = balance_parts
        result["warnings"].extend(warnings)
    else:
        ledger_balance = _ledger_balance(statement)
    result.update(
        currency=statement.currency,
        account_tail=statement.account_tail,
        ledger_balance=ledger_balance,
        date_range=({"start": statement.start, "end": statement.end}
                    if statement.start or statement.end else None),
        first_posted_on=dates[0] if dates else None,
        last_posted_on=dates[-1] if dates else None,
    )

    def bind(c: sqlite3.Connection) -> str:
        return _bind_account(
            c, acct, system=OFX_SYSTEM, bank_id=statement.bank_id, acct_id=statement.acct_id,
            tail=statement.account_tail, rebind=rebind_account, key=key, key_path=key_path,
            dry_run=dry_run, note=note,
        )

    return _write_batch(conn, acct, rows, sha256=sha256, filename=filename,
                        currency=statement.currency, bind=bind, dry_run=dry_run,
                        rules_file=rules_file, result=result, note=note,
                        settle=statement.kind == "investment")


def _prior_batch(conn: sqlite3.Connection, sha256: str, fmt: str,
                 account_id: int) -> sqlite3.Row | None:
    """The batch that makes this import ``already_imported``, or None.

    A file format (OFX, QFX, CSV) is identified by its hash alone: any batch with it matches.
    An extraction is identified by (hash, account): a batch with the hash matches when it is a
    file-format batch, an extraction for ``account_id``, or a legacy extraction whose account
    is unknown (NULL, from before migration 012 - matched, as before, so it is never imported
    twice). The lowest batch id wins."""
    if fmt != "extraction":
        return conn.execute(
            "SELECT import_batch_id, imported_at, format, account_id FROM import_batch "
            "WHERE source_sha256 = ? ORDER BY import_batch_id LIMIT 1", (sha256,)).fetchone()
    return conn.execute(
        "SELECT import_batch_id, imported_at, format, account_id FROM import_batch "
        "WHERE source_sha256 = ? "
        "AND (format <> 'extraction' OR account_id IS NULL OR account_id = ?) "
        "ORDER BY import_batch_id LIMIT 1", (sha256, account_id)).fetchone()


def _check_avail_cash(avail_cash: str | None) -> None:
    """``avail_cash`` is None or one of :data:`AVAIL_CASH_CHOICES` (refused before any read)."""
    if avail_cash is not None and avail_cash not in AVAIL_CASH_CHOICES:
        raise ValueError(f"--avail-cash must be one of {', '.join(AVAIL_CASH_CHOICES)}, not "
                         f"{ofx.sanitize_text(str(avail_cash))[:20]!r} - nothing imported")


def _identify(conn: sqlite3.Connection, file_path: str | Path,
              account: str) -> tuple[Path, sqlite3.Row, bytes, str, str]:
    """Checks shared by every format (a valuation-only account is refused before the file is
    read), then the file's identity: path, account, bytes, sha256 and the sanitised base
    name."""
    db.require_migrated(conn)
    if conn.in_transaction:
        raise db.DbError("import needs a connection with no open transaction")
    path = Path(file_path)
    filename = ofx.sanitize_text(path.name)
    acct = _transaction_account(conn, account)  # before the file is read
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
        "duplicates": [],
        "added": [],
        "date_range": None,
        "ledger_balance": None,
        "balance_parts": None,
        "balance_snapshot": None,
        "first_posted_on": None,
        "last_posted_on": None,
        "batch_accounts": [],
        "account_matches": True,
        "categorized": 0,
        "possible_duplicates": [],
        "income_pairs": [],
        "rebind_note": None,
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
                 rules_file: str | Path | None, result: dict,
                 note: dict | None = None, settle: bool = False) -> dict:
    """The one write transaction: binding (``bind(conn)`` returns its status), the batch, every
    row (new / duplicate / conflict by ``dedup_key``), the possible-duplicate check and the
    rules, committed together or rolled back (always on a dry run). ``settle`` (investment
    statements) first leaves out rows that would count reinvested income twice."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        prior = _prior_batch(conn, sha256, result["format"], acct["account_id"])
        if prior is not None:  # another importer won the race
            conn.rollback()
            return _already(conn, acct, result, prior)
        result["binding"] = bind(conn)
        if result["binding"] == "added" and note is not None:
            result["rebind_note"] = dict(note)
        now = db.utc_now()
        batch_id = conn.execute(
            "INSERT INTO import_batch (source_sha256, format, original_filename, imported_at, "
            "account_id) VALUES (?, ?, ?, ?, ?)",
            (sha256, result["format"], filename, now, acct["account_id"]),
        ).lastrowid
        counts = result["counts"]
        rows_new = []
        file_keys = {row["dedup_key"] for row in rows}  # left-out rows included
        if settle:
            rows, result["income_pairs"] = reinvest.settle_rows(conn, acct["account_id"], rows)
        for row in rows:
            existing = conn.execute(
                "SELECT txn_id, posted_on, amount_minor FROM txn "
                "WHERE account_id = ? AND dedup_key = ?",
                (acct["account_id"], row["dedup_key"]),
            ).fetchone()
            if existing is None:
                txn_id = conn.execute(
                    "INSERT INTO txn (account_id, posted_on, amount_minor, currency, "
                    "description, payee, import_batch_id, dedup_key, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (acct["account_id"], row["posted_on"], row["amount_minor"],
                     currency, row["description"], row["payee"], batch_id,
                     row["dedup_key"], now),
                ).lastrowid
                if row.get("investment") is not None:
                    _insert_investment(conn, txn_id, row["investment"], now)
                counts["new"] += 1
                rows_new.append(row)
            elif (existing["posted_on"], existing["amount_minor"]) == (
                    row["posted_on"], row["amount_minor"]):
                counts["duplicate"] += 1
                result["duplicates"].append(_listed(row, existing["txn_id"]))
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
        if settle:
            doubled = reinvest.doubled_among(conn, acct["account_id"], file_keys)
            if doubled:
                result["warnings"].append(_doubled_warning(doubled, acct["name"]))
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
        _record_statement_balance(conn, acct, batch_id, currency, result)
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


def _listed(row: dict, txn_id: int | None) -> dict:
    """A ``duplicates`` / ``added`` entry: the incoming row and the txn it is stored as."""
    return {"ordinal": row["ordinal"], "posted_on": row["posted_on"],
            "amount_minor": row["amount_minor"], "description": row["description"],
            "txn_id": txn_id}


def _insert_investment(conn: sqlite3.Connection, txn_id: int, inv: dict, now: str) -> None:
    """The ``txn_investment`` row of a newly inserted investment-statement txn."""
    if inv["action"] not in INVESTMENT_ACTIONS:
        raise ValueError(f"unknown investment action {inv['action']!r} - nothing imported")
    conn.execute(
        "INSERT INTO txn_investment (txn_id, action, internal, units_text, unit_price_text, "
        "created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (txn_id, inv["action"], 1 if inv["internal"] else 0, inv["units_text"],
         inv["unit_price_text"], now),
    )


def _record_statement_balance(conn: sqlite3.Connection, acct: sqlite3.Row, batch_id: int,
                              currency: str, result: dict) -> None:
    """Record the statement's ledger balance as a ``statement`` snapshot, inside the batch's
    transaction; a stated balance with no date records nothing. A different balance already
    stored for that account and date is kept, with a warning (first wins)."""
    bal = result["ledger_balance"]
    if not bal or bal.get("amount_minor") is None or not bal.get("as_of"):
        return
    snap = balances.record_snapshot(
        conn, account_id=acct["account_id"], as_of=bal["as_of"],
        balance_minor=bal["amount_minor"], source="statement", import_batch_id=batch_id)
    result["balance_snapshot"] = snap
    if snap["status"] == "conflict":
        new = money.format_minor(snap["balance_minor"], currency)
        old = money.format_minor(snap["existing_minor"], currency)
        result["warnings"].append(
            f"statement balance {new} {currency} for {snap['as_of']} differs from the stored "
            f"statement balance {old} {currency} - the stored value is kept")


def _csv_rows(statement: csvfile.CsvStatement, currency: str,
              amount_decimals: int | None = None) -> list[dict]:
    """Validated rows with their dedup keys; any bad amount refuses the whole file.
    ``amount_decimals`` is the profile's declared place count (None: the strict default)."""
    rows = []
    seen: Counter = Counter()
    for r in statement.rows:
        try:
            amount_minor = money.parse_amount(r.amount_text, currency,
                                              decimals=amount_decimals)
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
    rebind_label: str | None = None,
    rebind_from: str | None = None,
) -> dict:
    """Import one CSV file, read through ``profile``, into the account named ``account``.

    Same result keys and refusals as :func:`import_ofx`; ``format`` is ``csv``,
    ``date_range``, ``ledger_balance`` and ``balance_snapshot`` are None, ``currency`` is the
    account's, and ``binding`` is ``new`` | ``match`` | ``added`` or ``unbound`` when the
    profile names no account identifier (no fingerprint, so a missing key file does not
    matter; a malformed one is still refused). A file that does not match its profile raises
    :class:`csvfile.CsvError` with nothing written. A rebind note (``rebind_label`` /
    ``rebind_from``) on an ``unbound`` import is refused with nothing written.
    ``skipped_rows`` is the number of rows the profile's ``skip_rows_where`` left out (in no
    count), or None for an ``already_imported`` result, whose file is never parsed.
    """
    note = _rebind_note(rebind_account, rebind_label, rebind_from)
    path, acct, data, sha256, filename = _identify(conn, file_path, account)
    result = _new_result(acct, "csv", filename, sha256)
    result["skipped_rows"] = None
    prior = _prior_batch(conn, sha256, result["format"], acct["account_id"])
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
    result["skipped_rows"] = statement.skipped
    rows = _csv_rows(statement, currency, profile.amount_decimals)
    dates = sorted(r["posted_on"] for r in rows)
    result.update(currency=currency, account_tail=statement.account_tail,
                  first_posted_on=dates[0], last_posted_on=dates[-1])
    if note is not None and statement.acct_id is None:
        raise ValueError("this profile names no account identifier, so there is no binding to "
                         "annotate - nothing imported; drop --rebind-label/--rebind-from")

    def bind(c: sqlite3.Connection) -> str:
        if statement.acct_id is None:
            return "unbound"
        return _bind_account(
            c, acct, system=CSV_SYSTEM, bank_id=None, acct_id=statement.acct_id,
            tail=statement.account_tail, rebind=rebind_account, key=key, key_path=key_path,
            dry_run=dry_run, note=note,
        )

    return _write_batch(conn, acct, rows, sha256=sha256, filename=filename, currency=currency,
                        bind=bind, dry_run=dry_run, rules_file=rules_file, result=result,
                        note=note)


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
    rebind_label: str | None = None,
    rebind_from: str | None = None,
    avail_cash: str | None = None,
) -> dict:
    """Import one statement file: ``.csv`` (any case) through ``profile`` with
    :func:`import_csv`, anything else with :func:`import_ofx`. A ``.csv`` without a profile,
    or a profile for any other file, is refused before anything is read, as is ``avail_cash``
    for a ``.csv``. ``rebind_label`` / ``rebind_from`` are passed through, and ``avail_cash``
    to :func:`import_ofx` (see there)."""
    is_csv = Path(file_path).suffix.lower() == ".csv"
    if is_csv and avail_cash is not None:
        raise ValueError(_AVAIL_CASH_ONLY_INVESTMENT)
    if is_csv and profile is None:
        raise ValueError("a .csv file needs a mapping profile (--profile <name>) - nothing "
                         "imported")
    if not is_csv and profile is not None:
        raise ValueError("--profile applies only to .csv files - nothing imported")
    common = dict(account=account, key_path=key_path, dry_run=dry_run,
                  rebind_account=rebind_account, rules_file=rules_file,
                  rebind_label=rebind_label, rebind_from=rebind_from)
    if is_csv:
        return import_csv(conn, file_path, profile=profile, **common)
    return import_ofx(conn, file_path, avail_cash=avail_cash, **common)


EXTRACTION_UNBOUND_NOTICE = ("account binding: none - an agent extraction carries no account "
                             "identifier, so --account was the only guard")


def unbound_notice(fmt: str) -> str:
    """The notice for an ``unbound`` import of format ``fmt``."""
    return EXTRACTION_UNBOUND_NOTICE if fmt == "extraction" else UNBOUND_NOTICE


def import_extraction(
    conn: sqlite3.Connection,
    document_path: str | Path,
    *,
    account: str,
    submission: Mapping,
    dry_run: bool = False,
    rules_file: str | Path | None = None,
    add_missing: bool = False,
) -> dict:
    """Import the rows an agent extracted from one statement document into ``account``.

    The document is only hashed, never parsed; the batch identity is (its sha256,
    ``account``), so a document holding several accounts' statements imports once per account
    (each a batch sharing the hash) and resubmitting it for the same account is
    ``already_imported``. The rows come from ``submission``, validated and reconciled by
    :mod:`personalfinance.extraction`.
    Same result keys, guards and refusals as :func:`import_ofx`, except: ``format`` is
    ``extraction``, ``binding`` is always ``unbound`` (no key file is read or created),
    ``currency`` is the account's, ``date_range`` is the stated period, ``ledger_balance`` is
    the ``market_value`` (an investment or retirement account) or else the closing balance, as
    of the period end (recorded as a ``statement`` balance snapshot when a date is given, see
    ``balance_snapshot``), ``balance_source`` says which (``market_value`` |
    ``closing_balance`` | None), ``internal_rows`` counts the rows whose ``investment`` action
    is internal (buy, sell, reinvest), and ``reconciliation`` is
    :func:`extraction.reconcile`'s result; the last three are None for ``already_imported``.
    ``not_reconciled`` adds :data:`extraction.NOT_RECONCILED_WARNING` to ``warnings``. An
    invalid or mismatching submission raises :class:`extraction.ExtractionError` with nothing
    written.

    On ``imported`` and ``dry_run``, ``reconciliation`` also carries ``stored_sum_minor`` (the
    sum of the rows counted ``new``) and ``not_stored`` (``duplicate`` + ``conflict``). A
    reconciled submission with rows not stored gets a warning naming them (they are in
    ``duplicates`` / ``conflicts``) and the owner's ``--add-missing``; a ``not_reconciled`` one
    with duplicates gets a warning that they may be real repeated rows.

    ``add_missing`` (the owner's decision, CLI only) is :func:`_add_missing`: for a document
    already imported into this account, it adds to that batch the submission's rows the batch
    lacks, returning ``missing_added`` (or ``dry_run``) with the rows in ``added``;
    ``ledger_balance``, ``balance_source`` and ``balance_snapshot`` are None, since no
    statement balance is recorded.
    """
    _, acct, _, sha256, filename = _identify(conn, document_path, account)
    result = _new_result(acct, "extraction", filename, sha256)
    result["reconciliation"] = None
    result["internal_rows"] = None
    result["balance_source"] = None
    prior = _prior_batch(conn, sha256, result["format"], acct["account_id"])
    if add_missing and prior is None:
        raise ValueError("--add-missing needs a document already imported for this account; "
                         "import it without the flag first - nothing imported")
    if prior is not None and not add_missing:
        return _already(conn, acct, result, prior)

    currency = acct["currency"]
    sub = extraction.validate(submission, currency,
                              investment_account=acct["type"] in INVESTMENT_ACCOUNT_TYPES)
    reconciliation = extraction.reconcile(sub, currency)
    dates = sorted(r["posted_on"] for r in sub.rows)
    if sub.market_minor is not None:
        ledger_balance = {"amount_minor": sub.market_minor, "as_of": sub.period_end}
        balance_source = "market_value"
    elif sub.closing_minor is not None:
        ledger_balance = {"amount_minor": sub.closing_minor, "as_of": sub.period_end}
        balance_source = "closing_balance"
    else:
        ledger_balance = balance_source = None
    result.update(
        currency=currency,
        date_range=({"start": sub.period_start, "end": sub.period_end}
                    if sub.period_start or sub.period_end else None),
        ledger_balance=ledger_balance,
        balance_source=balance_source,
        internal_rows=sum(1 for r in sub.rows
                          if r.get("investment") and r["investment"]["internal"]),
        first_posted_on=dates[0],
        last_posted_on=dates[-1],
        reconciliation=reconciliation,
    )
    if add_missing:
        return _add_missing(conn, acct, prior, sub, reconciliation, dry_run=dry_run,
                            rules_file=rules_file, result=result)
    if reconciliation["status"] == "not_reconciled":
        result["warnings"].append(extraction.NOT_RECONCILED_WARNING)
    result = _write_batch(conn, acct, list(sub.rows), sha256=sha256, filename=filename,
                          currency=currency, bind=lambda c: "unbound", dry_run=dry_run,
                          rules_file=rules_file, result=result)
    if result["status"] not in ("imported", "dry_run"):
        return result
    counts = result["counts"]
    not_stored = counts["duplicate"] + counts["conflict"]
    # Exactly the rows inserted: every submitted row less the duplicates and conflicts.
    stored_sum = (reconciliation["row_sum_minor"]
                  - sum(d["amount_minor"] for d in result["duplicates"])
                  - sum(c["incoming"]["amount_minor"] for c in result["conflicts"]))
    reconciliation.update(stored_sum_minor=stored_sum, not_stored=not_stored)
    if reconciliation["status"] == "reconciled" and not_stored:
        result["warnings"].append(_not_stored_warning(not_stored, stored_sum,
                                                      reconciliation["row_sum_minor"], currency))
    elif reconciliation["status"] == "not_reconciled" and counts["duplicate"]:
        result["warnings"].append(_unverified_duplicates_warning(counts["duplicate"]))
    return result


def _not_stored_warning(not_stored: int, stored_sum: int, row_sum: int, currency: str) -> str:
    """A reconciled statement some of whose rows were not stored (duplicates or conflicts)."""
    def fmt(minor: int) -> str:
        return f"{money.format_minor(minor, currency)} {currency}"

    return (f"{not_stored} row(s) of this reconciled statement are not stored: they match rows "
            f"already imported (listed in duplicates and conflicts), so the stored rows sum to "
            f"{fmt(stored_sum)}, not the statement's {fmt(row_sum)}. An overlapping statement "
            "repeats earlier rows legitimately and nothing is missing; a real repeated row "
            "(such as a charge billed again) is added by the owner with pf import-extraction "
            "<document> --account <name> --submission <file> --add-missing")


def _unverified_duplicates_warning(duplicates: int) -> str:
    """A submission with no statement totals some of whose rows matched earlier rows."""
    return (f"{duplicates} row(s) match rows already imported from another statement and are "
            "not stored; with no statement totals the engine cannot tell whether they are real "
            "repeated rows (such as a charge billed again) - review duplicates against the "
            "document")


def _add_missing(conn: sqlite3.Connection, acct: sqlite3.Row, prior: sqlite3.Row,
                 sub: extraction.Submission, reconciliation: dict, *, dry_run: bool,
                 rules_file: str | Path | None, result: dict) -> dict:
    """Add to ``prior`` (this document's extraction batch for ``acct``) exactly the rows of
    ``sub`` the batch lacks, matched by :func:`extraction.key_hash` as a multiset.

    Refused, with nothing written (``ValueError``): ``prior`` is not this account's extraction
    batch, ``sub`` states no totals (``reconciliation`` not ``reconciled``), or it is not a
    superset of the batch's stored rows. An added row gets the account's next free occurrence
    for its hash, joins the batch (and gets its ``txn_investment`` row); no statement balance is
    recorded. Idempotent: with nothing missing it adds nothing."""
    nothing = " - nothing imported"
    batch_id = prior["import_batch_id"]
    not_ours = ValueError(
        f"--add-missing: batch #{batch_id}, which holds this document, is not an extraction "
        f"batch of this account (a file-format or legacy batch){nothing}")
    if prior["format"] != "extraction" or prior["account_id"] != acct["account_id"]:
        raise not_ours
    if reconciliation["status"] != "reconciled":
        raise ValueError("--add-missing needs a submission that reconciles against stated "
                         "totals (opening and closing balance, or period_total; market_value "
                         f"does not count){nothing}")
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Re-read inside the transaction: a concurrent run then finds nothing missing.
        batch = conn.execute("SELECT format, account_id FROM import_batch "
                             "WHERE import_batch_id = ?", (batch_id,)).fetchone()
        if batch is None or batch["format"] != "extraction" \
                or batch["account_id"] != acct["account_id"]:
            raise not_ours
        stored: dict[str, list[int]] = {}
        stored_sum = 0
        for t in conn.execute("SELECT txn_id, dedup_key, amount_minor FROM txn "
                              "WHERE import_batch_id = ? ORDER BY txn_id", (batch_id,)):
            stored.setdefault(extraction.key_hash(t["dedup_key"] or ""), []).append(t["txn_id"])
            stored_sum += t["amount_minor"]
        submitted = Counter(extraction.key_hash(r["dedup_key"]) for r in sub.rows)
        lacking = sum(max(0, len(ids) - submitted[h]) for h, ids in stored.items())
        if lacking:
            raise ValueError(
                f"--add-missing: this submission is not a superset of batch #{batch_id}'s "
                f"stored rows ({lacking} stored row(s) have no counterpart in it){nothing}")
        now = db.utc_now()
        counts = result["counts"]
        seen: Counter = Counter()
        first_added = None
        for row in sub.rows:
            h = extraction.key_hash(row["dedup_key"])
            index = seen[h]
            seen[h] += 1
            ids = stored.get(h, [])
            if index < len(ids):
                counts["duplicate"] += 1
                result["duplicates"].append(_listed(row, ids[index]))
                continue
            used = [k.rpartition("#")[2] for (k,) in conn.execute(
                "SELECT dedup_key FROM txn WHERE account_id = ? AND dedup_key LIKE ?",
                (acct["account_id"], f"{h}#%"))]  # h is 'ext:' + hex: no LIKE wildcards
            occurrence = max((int(n) for n in used if n.isdigit()), default=-1) + 1
            txn_id = conn.execute(
                "INSERT INTO txn (account_id, posted_on, amount_minor, currency, description, "
                "payee, import_batch_id, dedup_key, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (acct["account_id"], row["posted_on"], row["amount_minor"], acct["currency"],
                 row["description"], row["payee"], batch_id, f"{h}#{occurrence}", now),
            ).lastrowid
            if row.get("investment") is not None:
                _insert_investment(conn, txn_id, row["investment"], now)
            first_added = txn_id if first_added is None else first_added
            counts["new"] += 1
            stored_sum += row["amount_minor"]
            result["added"].append(_listed(row, txn_id))
        if rules_file is not None and first_added is not None:
            try:
                loaded = rules.load_rules(conn, rules_file)
            except rules.RulesError as exc:
                result["warnings"].append(f"{exc} - the added rows are left uncategorized")
            else:
                applied = rules.apply_rules(conn, loaded,
                                            ["t.import_batch_id = ?", "t.txn_id >= ?"],
                                            [batch_id, first_added])
                result["categorized"] = applied["counts"]["assigned"]
        in_batch = sum(len(ids) for ids in stored.values()) + counts["new"]
        reconciliation.update(stored_sum_minor=stored_sum, not_stored=len(sub.rows) - in_batch)
        result.update(binding="unbound", import_batch_id=batch_id, ledger_balance=None,
                      balance_source=None, balance_snapshot=None,
                      batch_accounts=[acct["name"]] if in_batch else [], account_matches=True)
        if dry_run:
            conn.rollback()
            result["status"] = "dry_run"
            for entry in result["added"]:
                entry["txn_id"] = None
        else:
            conn.commit()
            result["status"] = "missing_added"
    except BaseException:
        conn.rollback()
        raise
    return result


def check_extraction(conn: sqlite3.Connection, *, account: str, submission: Mapping) -> dict:
    """Which rows of an extraction ``submission`` the account named ``account`` lacks. Only reads.

    The submission is validated and reconciled exactly as :func:`import_extraction` does, with
    the same refusals; an unknown or valuation-only account is refused too. A submitted row is
    matched by a transaction of this account, from any source, with the same date and amount; a
    transaction matches one row, earlier rows first. Then each missing row may name a
    ``near_date`` (:func:`_near_dates`), a hint that never changes what matches.

    Returns ``account``, ``currency``, ``date_range`` (the stated period {start, end} or None),
    ``counts`` {submitted, matched, missing, near}, ``missing`` in submission order [{ordinal,
    posted_on, amount_minor, description, near_date}], ``reconciliation``
    (:func:`extraction.reconcile`'s result) and ``warnings``: no totals stated, and no row
    matched.
    """
    db.require_migrated(conn)
    acct = _transaction_account(conn, account)
    currency = acct["currency"]
    sub = extraction.validate(submission, currency,
                              investment_account=acct["type"] in INVESTMENT_ACCOUNT_TYPES)
    reconciliation = extraction.reconcile(sub, currency)
    first = min(r["posted_on"] for r in sub.rows)
    last = max(r["posted_on"] for r in sub.rows)
    unused = Counter({(r["posted_on"], r["amount_minor"]): r["n"] for r in conn.execute(
        "SELECT posted_on, amount_minor, COUNT(*) AS n FROM txn "
        "WHERE account_id = ? AND posted_on BETWEEN ? AND ? GROUP BY posted_on, amount_minor",
        (acct["account_id"], _days_from(first, -NEAR_DATE_DAYS),
         _days_from(last, NEAR_DATE_DAYS)))})
    missing = []
    for r in sub.rows:
        key = (r["posted_on"], r["amount_minor"])
        if unused[key] > 0:
            unused[key] -= 1
        else:
            missing.append({k: r[k] for k in ("ordinal", "posted_on", "amount_minor",
                                              "description")})
    near = _near_dates(missing, unused)  # only now: every exact match is taken
    for m in missing:
        m["near_date"] = near.get(m["ordinal"])
    matched = len(sub.rows) - len(missing)
    warnings = []
    if reconciliation["status"] == "not_reconciled":
        warnings.append(extraction.NOT_RECONCILED_WARNING)
    if not matched:
        warnings.append(_no_match_warning(len(sub.rows), acct["name"]))
    return {
        "account": acct["name"],
        "currency": currency,
        "date_range": ({"start": sub.period_start, "end": sub.period_end}
                       if sub.period_start or sub.period_end else None),
        "counts": {"submitted": len(sub.rows), "matched": matched, "missing": len(missing),
                   "near": len(near)},
        "missing": missing,
        "reconciliation": reconciliation,
        "warnings": warnings,
    }


def _near_dates(missing: list[dict], unused: Counter) -> dict[int, str]:
    """``ordinal -> stored date`` for the missing rows that have an unused stored row (``unused``:
    (date, amount) -> count) of the same amount at most :data:`NEAR_DATE_DAYS` days away.

    Per amount, rows in date order each take the earliest unused date in reach. Every window has
    the same width, so that names as many rows as possible, though not always the nearest date."""
    stored: dict[int, list[str]] = {}
    for (day, amount), count in sorted(unused.items()):
        stored.setdefault(amount, []).extend([day] * count)
    used: Counter = Counter()  # amount -> how many of its stored dates are taken or out of reach
    near = {}
    for m in sorted(missing, key=lambda m: (m["posted_on"], m["ordinal"])):
        amount = m["amount_minor"]
        days = stored.get(amount)
        if not days:
            continue
        earliest = _days_from(m["posted_on"], -NEAR_DATE_DAYS)
        while used[amount] < len(days) and days[used[amount]] < earliest:
            used[amount] += 1
        if (used[amount] < len(days)
                and days[used[amount]] <= _days_from(m["posted_on"], NEAR_DATE_DAYS)):
            near[m["ordinal"]] = days[used[amount]]
            used[amount] += 1
    return near


def _days_from(day: str, days: int) -> str:
    """The ISO date ``days`` after ``day`` (before, when negative), clamped to the dates Python
    supports."""
    try:
        return (date.fromisoformat(day) + timedelta(days=days)).isoformat()
    except OverflowError:
        return (date.min if days < 0 else date.max).isoformat()


def _no_match_warning(submitted: int, account: str) -> str:
    """No submitted row matched: more likely a wrong submission or account than a gap."""
    return (f"none of the {submitted} submitted row(s) matches a transaction of {account!r} by "
            "date and amount - check that the account is the right one, that money out is "
            "negative, that the dates are posting dates, and that the period was imported")


def binding_history(conn: sqlite3.Connection, *, account: str) -> list[dict]:
    """The account's statement-account bindings (both systems) in order: ``bound_at``,
    ``system`` (``ofx`` | ``csv``), ``kind`` ('first' or 'rebind') and the rebind note's
    ``label`` and ``effective_from`` (None when absent). Never returns the fingerprint."""
    db.require_migrated(conn)
    aid = accounts._account_id(conn, account)
    rows = conn.execute(
        "SELECT e.created_at, e.system, r.label, r.effective_from FROM external_ref e "
        "LEFT JOIN account_rebind r ON r.external_ref_id = e.external_ref_id "
        "WHERE e.entity_type = 'account' AND e.entity_id = ? AND e.system IN (?, ?) "
        "AND e.ref_kind = ? ORDER BY e.external_ref_id",
        (aid, OFX_SYSTEM, CSV_SYSTEM, FINGERPRINT_KIND))
    return [{"bound_at": r["created_at"], "system": r["system"],
             "kind": "first" if n == 0 else "rebind",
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


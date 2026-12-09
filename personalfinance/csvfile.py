"""CSV statements: the owner's private mapping profiles and a strict parser. No database access.

A CSV export has no standard columns, sign convention or transaction id, so every file is read
through a named **mapping profile** from the owner's private TOML file (outside this repository;
``--profiles-file`` / ``PF_PROFILES_FILE`` / ``[paths].profiles_file``)::

    [profile.examplebank]
    encoding = "utf-8-sig"        # optional (default utf-8-sig); decoded strictly, no fallback
    delimiter = ","               # optional (default ","); exactly one character
    skip_rows = 0                 # optional: physical records before the header / first row
    header = true                 # optional (default true): the first unskipped record names
                                  # the columns
    date = "Date"                 # required: a column, by header name or 1-based position
    date_format = "%m/%d/%Y"      # required: a datetime.strptime format
    amount = "Amount"             # one signed column ...
    positive_means = "in"         # ... and what its positive values mean ("in" or "out")
    # debit = 4                   # ... or two columns of unsigned magnitudes
    # credit = 5
    description = "Description"   # required
    payee = "Payee"               # optional
    id = "Reference"              # optional: the institution's transaction id
    currency = "USD"              # optional: must equal the account's currency
    account_id_column = "Account" # optional account identifier: a column with one value ...
    # account_id_cell = [1, 2]    # ... or a cell (record, field) inside the skipped rows
    currency_symbol = "$"         # optional: amounts such as "$1,250.00" (prefix only) ...
    thousands_separator = ","     # ... strict grouping; the other of "," / "." is the decimal
    negative_parentheses = true   # ... and "(12.34)" means -12.34 (default false)
    amount_decimals = 6           # optional: every amount has exactly 6 places; extra zeros
                                  # dropped (3 needs thousands_separator)
    skip_rows_where = { column = "Type", ends_with = ["- Cash receipt"] }
                                  # optional: leave rows out (equals / starts_with / ends_with)

The whole file is validated, not only the named profile. A file that does not match its profile
is refused whole (:class:`CsvError`); messages name the row and column and never echo a
description, an id or an account identifier.

**Dedup key.** With an ``id`` column: ``csv:id:<id>``. Without one:
``csv:<sha256 of "<ISO date>|<amount_minor>|<normalised description>">#<n>``, ``<n>`` the
0-based occurrence of that triple among the kept rows (those ``skip_rows_where`` does not leave
out), in file order. Its limits are documented in
``docs/Architecture.md`` (Ingest, CSV).
"""

from __future__ import annotations

import codecs
import csv
import hashlib
import io
import os
import stat
import tomllib
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import money, ofx
from .text import sanitize_text

MAX_ROWS = ofx.MAX_TRANSACTIONS
MAX_FIELD_CHARS = 1000
MAX_ID_LENGTH = ofx.MAX_FITID_LENGTH
MAX_PROFILES_BYTES = 1024 * 1024
MAX_SKIP_ROWS = 1000
MAX_AMOUNT_DECIMALS = 9
MAX_SKIP_MATCHES = 50
_SHOWN = 40

COLUMN_KEYS = ("date", "amount", "debit", "credit", "description", "payee", "id",
               "account_id_column")
FORMAT_KEYS = ("currency_symbol", "thousands_separator", "negative_parentheses",
               "amount_decimals")
PROFILE_KEYS = ("encoding", "delimiter", "skip_rows", "header", "date_format", "positive_means",
                "currency", "account_id_cell", "skip_rows_where") + COLUMN_KEYS + FORMAT_KEYS
POSITIVE_MEANS = ("in", "out")
THOUSANDS_SEPARATORS = (",", ".")
SKIP_MATCH_KEYS = ("equals", "starts_with", "ends_with")
MAX_SYMBOL_CHARS = 3

Column = str | int


class CsvError(ValueError):
    """A CSV file that does not match its profile; nothing is imported."""


class ProfileError(ValueError):
    """The profiles file is missing, unreadable or invalid, or names no such profile."""


@dataclass(frozen=True)
class Profile:
    name: str
    date: Column
    date_format: str
    description: Column
    amount: Column | None = None
    debit: Column | None = None
    credit: Column | None = None
    positive_means: str | None = None
    payee: Column | None = None
    id: Column | None = None
    currency: str | None = None
    account_id_column: Column | None = None
    account_id_cell: tuple[int, int] | None = None
    encoding: str = "utf-8-sig"
    delimiter: str = ","
    skip_rows: int = 0
    header: bool = True
    currency_symbol: str | None = None
    thousands_separator: str | None = None
    negative_parentheses: bool = False
    amount_decimals: int | None = None
    skip_rows_where: SkipRule | None = None


@dataclass(frozen=True)
class SkipRule:
    """``skip_rows_where``: a row is left out when its ``column`` cell (trimmed and sanitised)
    equals, starts with or ends with any listed text; case-sensitive, no patterns."""
    column: Column
    equals: tuple[str, ...] = ()
    starts_with: tuple[str, ...] = ()
    ends_with: tuple[str, ...] = ()

    def matches(self, value: str) -> bool:
        return (value in self.equals or any(value.startswith(p) for p in self.starts_with)
                or any(value.endswith(p) for p in self.ends_with))


@dataclass(frozen=True)
class Row:
    ordinal: int  # 1-based data-row number
    line: int  # the reader's line number at the end of the record
    posted_on: str
    amount_text: str
    negate: bool
    description: str
    payee: str | None
    txn_id: str | None


@dataclass(frozen=True)
class CsvStatement:
    rows: tuple[Row, ...]
    acct_id: str | None = field(repr=False, default=None)
    skipped: int = 0

    @property
    def account_tail(self) -> str | None:
        return ofx.mask_account(self.acct_id) if self.acct_id else None


# --- profiles -----------------------------------------------------------------------------

def _keys(names) -> str:
    return ", ".join(repr(sanitize_text(str(n))) for n in sorted(names, key=str))


def load_profile(path: str | Path, name: str) -> Profile:
    """The profile ``name`` from the TOML file at ``path``; the whole file is validated."""
    path = Path(path)
    where = f"profiles file {sanitize_text(str(path))}"
    try:
        info = os.stat(path)  # never opens the path, so it cannot block on a device
    except FileNotFoundError:
        raise ProfileError(f"{where} not found") from None
    except (OSError, ValueError) as exc:
        reason = getattr(exc, "strerror", None) or sanitize_text(str(exc))
        raise ProfileError(f"cannot read {where}: {reason}") from None
    if not stat.S_ISREG(info.st_mode):
        raise ProfileError(f"{where} is not a regular file")
    try:
        with path.open("rb") as fh:
            data = fh.read(MAX_PROFILES_BYTES + 1)
    except OSError as exc:
        raise ProfileError(f"cannot read {where}: {exc.strerror or exc}") from None
    if len(data) > MAX_PROFILES_BYTES:
        raise ProfileError(f"{where} is larger than {MAX_PROFILES_BYTES // (1024 * 1024)} MB")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ProfileError(f"{where} is not UTF-8 text") from None
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ProfileError(f"{where} is not valid TOML: {sanitize_text(str(exc))}") from None
    except RecursionError:
        raise ProfileError(f"{where} is not valid TOML: nested too deeply") from None
    except Exception as exc:  # any other parser failure on hostile input
        raise ProfileError(f"{where} could not be parsed as TOML "
                           f"({type(exc).__name__})") from None
    unknown = set(doc) - {"profile"}
    if unknown:
        raise ProfileError(f"{where}: unknown top-level key(s) {_keys(unknown)} - the file "
                           "holds only [profile.<name>] tables")
    tables = doc.get("profile", {})
    if not isinstance(tables, dict) or not all(isinstance(t, dict) for t in tables.values()):
        raise ProfileError(f"{where}: 'profile' must hold [profile.<name>] tables")
    profiles = {key: _profile(where, key, table) for key, table in tables.items()}
    if name not in profiles:
        available = _keys(profiles) if profiles else "none"
        raise ProfileError(f"{where} has no profile {sanitize_text(str(name))!r} "
                           f"(available: {available})")
    return profiles[name]


def _profile(where: str, name: str, table: dict) -> Profile:
    shown = f"profile {sanitize_text(name)!r}"

    def fail(problem: str) -> ProfileError:
        return ProfileError(f"{where}: {shown}: {problem}")

    unknown = set(table) - set(PROFILE_KEYS)
    if unknown:
        raise fail(f"unknown key(s) {_keys(unknown)} - allowed: {', '.join(PROFILE_KEYS)}")

    header = table.get("header", True)
    if not isinstance(header, bool):
        raise fail("header must be true or false")
    skip_rows = table.get("skip_rows", 0)
    if isinstance(skip_rows, bool) or not isinstance(skip_rows, int) or not (
            0 <= skip_rows <= MAX_SKIP_ROWS):
        raise fail(f"skip_rows must be an integer from 0 to {MAX_SKIP_ROWS}")
    encoding = table.get("encoding", "utf-8-sig")
    if not isinstance(encoding, str) or not encoding.strip():
        raise fail("encoding must be a codec name")
    try:
        codecs.lookup(encoding)
    except LookupError:
        raise fail(f"unknown encoding {sanitize_text(encoding)[:_SHOWN]!r}") from None
    delimiter = table.get("delimiter", ",")
    if not isinstance(delimiter, str) or len(delimiter) != 1 or delimiter in "\"\r\n":
        raise fail("delimiter must be exactly one character other than a quote, CR or LF")
    date_format = table.get("date_format")
    if not isinstance(date_format, str) or "%" not in date_format:
        raise fail("date_format must be a strptime format such as '%Y-%m-%d'")

    columns: dict[str, Column | None] = {}
    for key in COLUMN_KEYS:
        value = table.get(key)
        if value is None:
            columns[key] = None
        elif isinstance(value, bool) or not isinstance(value, (str, int)):
            raise fail(f"{key} must be a header name (text) or a 1-based column position")
        elif isinstance(value, int):
            if value < 1:
                raise fail(f"{key} must be a 1-based column position (1 or more)")
            columns[key] = value
        else:
            if not value.strip():
                raise fail(f"{key} must not be blank")
            if not header:
                raise fail(f"{key} names a header column but header = false - use a position")
            columns[key] = value.strip()
    for key in ("date", "description"):
        if columns[key] is None:
            raise fail(f"{key} is required")
    single = columns["amount"] is not None
    pair = (columns["debit"] is not None, columns["credit"] is not None)
    if single == any(pair) or (any(pair) and not all(pair)):
        raise fail("give either amount (one signed column) or both debit and credit")
    positive_means = table.get("positive_means")
    if single:
        if positive_means not in POSITIVE_MEANS:
            raise fail('positive_means must be "in" or "out" with a single amount column')
    elif positive_means is not None:
        raise fail("positive_means applies only to a single amount column")
    targets = [(k, v) for k, v in columns.items() if v is not None]
    seen: dict[Column, str] = {}
    for key, value in targets:
        if value in seen:
            raise fail(f"{seen[value]} and {key} point at the same column")
        seen[value] = key
    currency = table.get("currency")
    if currency is not None and (not isinstance(currency, str) or not (
            len(currency) == 3 and currency.isascii() and currency.isupper()
            and currency.isalpha())):
        raise fail("currency must be three upper-case letters")
    cell = table.get("account_id_cell")
    if cell is not None:
        if columns["account_id_column"] is not None:
            raise fail("give at most one of account_id_column and account_id_cell")
        if (not isinstance(cell, list) or len(cell) != 2 or any(
                isinstance(n, bool) or not isinstance(n, int) or n < 1 for n in cell)):
            raise fail("account_id_cell must be [record, field], both 1-based")
        if cell[0] > skip_rows:
            raise fail("account_id_cell must point inside the skipped rows (record <= "
                       "skip_rows)")
        cell = (cell[0], cell[1])
    negative_parentheses = table.get("negative_parentheses", False)
    if not isinstance(negative_parentheses, bool):
        raise fail("negative_parentheses must be true or false")
    thousands = table.get("thousands_separator")
    if thousands is not None and thousands not in THOUSANDS_SEPARATORS:
        raise fail('thousands_separator must be "," or "." (the other one is then the decimal '
                   "separator)")
    amount_decimals = table.get("amount_decimals")
    if amount_decimals is not None:
        if isinstance(amount_decimals, bool) or not isinstance(amount_decimals, int) or not (
                1 <= amount_decimals <= MAX_AMOUNT_DECIMALS):
            raise fail(f"amount_decimals must be an integer from 1 to {MAX_AMOUNT_DECIMALS}")
        if amount_decimals == 3 and thousands is None:
            raise fail("amount_decimals = 3 needs thousands_separator, so that a value such as "
                       "1,000 cannot be misread as 1.000")
    skip_rule = table.get("skip_rows_where")
    if skip_rule is not None:
        skip_rule = _skip_rule(fail, skip_rule, header)
    symbol = table.get("currency_symbol")
    if symbol is not None:
        if not isinstance(symbol, str) or not 1 <= len(symbol) <= MAX_SYMBOL_CHARS:
            raise fail(f"currency_symbol must be text of 1 to {MAX_SYMBOL_CHARS} characters")
        if symbol == thousands:
            raise fail("currency_symbol must differ from thousands_separator")
        if not symbol.isprintable() or any(c.isdigit() or c.isspace() or c in "+-().,"
                                           for c in symbol):
            raise fail("currency_symbol must not contain a digit, sign, parenthesis, "
                       "whitespace, '.' or ','")
    return Profile(
        name=name, date=columns["date"], date_format=date_format,
        description=columns["description"], amount=columns["amount"], debit=columns["debit"],
        credit=columns["credit"], positive_means=positive_means if single else None,
        payee=columns["payee"], id=columns["id"], currency=currency,
        account_id_column=columns["account_id_column"], account_id_cell=cell,
        encoding=encoding, delimiter=delimiter, skip_rows=skip_rows, header=header,
        currency_symbol=symbol, thousands_separator=thousands,
        negative_parentheses=negative_parentheses, amount_decimals=amount_decimals,
        skip_rows_where=skip_rule,
    )


def _skip_rule(fail, value, header: bool) -> SkipRule:
    """The validated ``skip_rows_where`` table; messages never echo the match texts."""
    if not isinstance(value, dict):
        raise fail('skip_rows_where must be a table such as { column = "Type", ends_with = '
                   '["..."] }')
    unknown = set(value) - {"column", *SKIP_MATCH_KEYS}
    if unknown:
        raise fail(f"skip_rows_where: unknown key(s) {_keys(unknown)} - allowed: column, "
                   f"{', '.join(SKIP_MATCH_KEYS)}")
    column = value.get("column")
    if isinstance(column, bool) or not isinstance(column, (str, int)):
        raise fail("skip_rows_where column must be a header name (text) or a 1-based column "
                   "position")
    if isinstance(column, int):
        if column < 1:
            raise fail("skip_rows_where column must be a 1-based column position (1 or more)")
    else:
        if not column.strip():
            raise fail("skip_rows_where column must not be blank")
        if not header:
            raise fail("skip_rows_where column names a header column but header = false - "
                       "use a position")
        column = column.strip()
    lists: dict[str, tuple[str, ...]] = {}
    for key in SKIP_MATCH_KEYS:
        if key not in value:
            continue
        entries = value[key]
        if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_SKIP_MATCHES:
            raise fail(f"skip_rows_where.{key} must be a non-empty list of up to "
                       f"{MAX_SKIP_MATCHES} text values")
        if any(not isinstance(e, str) or not e.strip() or len(e) > MAX_FIELD_CHARS
               for e in entries):
            raise fail(f"skip_rows_where.{key} entries must be non-blank text of at most "
                       f"{MAX_FIELD_CHARS} characters")
        lists[key] = tuple(entries)
    if not lists:
        raise fail(f"skip_rows_where needs at least one of {', '.join(SKIP_MATCH_KEYS)}")
    return SkipRule(column=column, **lists)


# --- parser -------------------------------------------------------------------------------

def _clean(value: str | None) -> str | None:
    """Sanitised, trimmed text; None when blank."""
    if value is None:
        return None
    cleaned = sanitize_text(value).strip()
    return cleaned or None


def _column_label(column: Column) -> str:
    return f"#{column}" if isinstance(column, int) else repr(sanitize_text(column))


def _blank(record: list[str]) -> bool:
    return all(not f.strip() for f in record)


def _resolve_column(role: str, column: Column, header: list[str] | None, width: int) -> int:
    """The 0-based index of ``column`` (a 1-based position or a header name) for ``role``."""
    if isinstance(column, int):
        if column > width:
            raise CsvError(f"{role} column {_column_label(column)} is missing (the file has "
                           f"{width} columns)")
        return column - 1
    hits = [i for i, h in enumerate(header or []) if h == column]
    if not hits:
        raise CsvError(f"{role} column {_column_label(column)} is missing from the header row")
    if len(hits) > 1:
        raise CsvError(f"{role} column {_column_label(column)} is ambiguous (it occurs "
                       f"{len(hits)} times in the header row)")
    return hits[0]


def parse(data: bytes, profile: Profile) -> CsvStatement:
    """Every data row of ``data`` read through ``profile``; any mismatch is a CsvError."""
    try:
        text = data.decode(profile.encoding)
    except UnicodeDecodeError as exc:
        raise CsvError(f"the file is not valid {sanitize_text(profile.encoding)} text (byte "
                       f"{exc.start}) - check the profile's encoding; nothing imported") from None
    if text.startswith("﻿"):
        text = text[1:]
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=profile.delimiter, strict=True)
    prefix = profile.skip_rows + (1 if profile.header else 0)
    records: list[tuple[int, list[str]]] = []
    data_rows = 0
    try:
        for record in reader:
            records.append((reader.line_num, record))
            if len(records) > prefix and record:
                data_rows += 1
                if data_rows > MAX_ROWS:
                    raise CsvError(f"the file has more than {MAX_ROWS} data rows")
    except csv.Error as exc:
        raise CsvError(f"line {reader.line_num}: malformed CSV "
                       f"({sanitize_text(str(exc))[:80]})") from None

    skipped = records[:profile.skip_rows]
    rest = records[profile.skip_rows:]
    acct_id = None
    if profile.account_id_cell is not None:
        rec_no, field_no = profile.account_id_cell
        where = f"account identifier cell (record {rec_no}, field {field_no})"
        if rec_no > len(skipped) or field_no > len(skipped[rec_no - 1][1]):
            raise CsvError(f"{where} is missing")
        acct_id = _clean(skipped[rec_no - 1][1][field_no - 1])
        if acct_id is None:
            raise CsvError(f"{where} is blank")

    header: list[str] | None = None
    if profile.header:
        if not rest:
            raise CsvError("the file has no header row and no data rows")
        header = [_clean(h) or "" for h in rest[0][1]]
        rest = rest[1:]
    while rest and _blank(rest[-1][1]):
        rest = rest[:-1]
    if not rest:
        raise CsvError("the file has no data rows")
    width = len(header) if header is not None else len(rest[0][1])

    roles = {key: getattr(profile, key) for key in COLUMN_KEYS}
    index: dict[str, int] = {}
    for role, column in roles.items():
        if column is not None:
            index[role] = _resolve_column(role, column, header, width)
    clash = [r for r, i in index.items() if list(index.values()).count(i) > 1]
    if clash:
        raise CsvError(f"the profile maps {', '.join(clash)} to the same column")
    rule = profile.skip_rows_where
    skip_at = (_resolve_column("skip_rows_where", rule.column, header, width)
               if rule is not None else None)
    left_out = 0

    formatted = (profile.currency_symbol is not None or profile.thousands_separator is not None
                 or profile.negative_parentheses)
    rows: list[Row] = []
    for ordinal, (line, record) in enumerate(rest, start=1):
        loc = f"data row {ordinal} (line {line})"
        if len(record) != width:
            raise CsvError(f"{loc}: has {len(record)} fields, expected {width}")
        if any(len(f) > MAX_FIELD_CHARS for f in record):
            raise CsvError(f"{loc}: a field is longer than {MAX_FIELD_CHARS} characters")
        if skip_at is not None and rule.matches(_clean(record[skip_at]) or ""):
            left_out += 1  # checked for shape only: its values are never read
            continue

        def cell(role: str, record: list[str] = record) -> str:
            return record[index[role]].strip()

        def fail(role: str, problem: str, loc: str = loc) -> CsvError:
            return CsvError(f"{loc}, {role} column {_column_label(roles[role])}: {problem}")

        raw_date = cell("date")
        if not raw_date:
            raise fail("date", "blank")
        try:
            posted_on = datetime.strptime(raw_date, profile.date_format).date().isoformat()
        except ValueError:
            raise fail("date", f"{sanitize_text(raw_date)[:_SHOWN]!r} does not match "
                               f"date_format {sanitize_text(profile.date_format)!r}") from None
        if "amount" in index:
            amount_text = cell("amount")
            if not amount_text:
                raise fail("amount", "blank")
            negate = profile.positive_means == "out"
        else:
            debit, credit = cell("debit"), cell("credit")
            if debit and credit:
                raise fail("debit", "debit and credit are both filled")
            if not debit and not credit:
                raise fail("debit", "debit and credit are both blank")
            role, amount_text = ("debit", debit) if debit else ("credit", credit)
            if amount_text[0] in "+-" or (profile.negative_parentheses
                                          and amount_text[0] == "("):
                raise fail(role, f"{sanitize_text(amount_text)[:_SHOWN]!r} must be an unsigned "
                                 "amount")
            negate = role == "debit"
        if formatted:
            amount_role = "amount" if "amount" in index else role
            try:
                amount_text = money.unformat_amount(
                    amount_text, symbol=profile.currency_symbol,
                    thousands=profile.thousands_separator,
                    parentheses=profile.negative_parentheses)
            except money.MoneyError as exc:
                raise fail(amount_role, str(exc)) from None
        description = _clean(cell("description"))
        if description is None:
            raise fail("description", "blank")
        payee = _clean(cell("payee")) if "payee" in index else None
        txn_id = None
        if "id" in index:
            txn_id = _clean(cell("id"))
            if txn_id is None:
                raise fail("id", "blank")
            if len(txn_id) > MAX_ID_LENGTH:
                raise fail("id", f"longer than {MAX_ID_LENGTH} characters")
        if "account_id_column" in index:
            value = _clean(cell("account_id_column"))
            if value is None:
                raise fail("account_id_column", "blank")
            if acct_id is None:
                acct_id = value
            elif value != acct_id:
                raise fail("account_id_column", "differs from the first data row's - one file "
                                                "must hold one account")
        rows.append(Row(ordinal=ordinal, line=line, posted_on=posted_on,
                        amount_text=amount_text, negate=negate, description=description,
                        payee=payee, txn_id=txn_id))

    if not rows:
        raise CsvError(f"every data row ({left_out}) is skipped by skip_rows_where - nothing "
                       "imported")
    ids = Counter(r.txn_id for r in rows if r.txn_id is not None)
    repeated = {i for i, n in ids.items() if n > 1}
    if repeated:
        ordinals = [str(r.ordinal) for r in rows if r.txn_id in repeated]
        raise CsvError(f"{len(repeated)} transaction id(s) occur more than once in this file "
                       f"(data rows {', '.join(ordinals)}) - the ids are not unique, so the file "
                       "cannot be imported safely")
    return CsvStatement(rows=tuple(rows), acct_id=acct_id, skipped=left_out)


# --- dedup key ----------------------------------------------------------------------------

def normalise_description(text: str) -> str:
    """NFKC, then casefold, then each whitespace run as one space with the ends stripped."""
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def dedup_key(row: Row, amount_minor: int, occurrence: int) -> str:
    """``csv:id:<id>`` with an id; else the hash of date, amount and description plus ``#n``."""
    if row.txn_id is not None:
        return "csv:id:" + row.txn_id
    triple = f"{row.posted_on}|{amount_minor}|{normalise_description(row.description)}"
    return f"csv:{hashlib.sha256(triple.encode('utf-8')).hexdigest()}#{occurrence}"

"""Agent-extracted statements: a strict validator for structured submissions. No database.

Some accounts (loans, credit lines) offer no OFX/QFX or CSV export, only a statement document
or an on-screen list. For those an agent reads the document and submits its rows as one JSON
object; the engine never parses the document (it only hashes it as the batch identity) and
validates the submission here::

    {
      "currency": "USD",                  # optional: must equal the account's currency
      "period_start": "2026-01-01",       # optional YYYY-MM-DD; rows must fall inside
      "period_end": "2026-01-31",         # optional YYYY-MM-DD; start <= end
      "opening_balance": "-1000.00",      # optional decimal text, both or neither; ledger
      "closing_balance": "-900.00",       #   sign: a debt owed is negative
      "period_total": "100.00",           # optional decimal text: the statement's net change
      "market_value": "10450.00",         # optional, investment/retirement accounts only
      "rows": [                           # required, 1 to MAX_ROWS
        {"posted_on": "2026-01-15",       # YYYY-MM-DD
         "amount": "150.00",              # decimal text, account-relative (+ in, - out)
         "description": "Payment",        # required, non-blank
         "payee": "Example Lending Co.",  # optional
         "currency": "USD",               # optional: must equal the account's currency
         "investment": {"action": "buy",  # optional, investment/retirement accounts only
                        "units": "2.5", "unit_price": "20.00"}}  # optional decimal text
      ]
    }

**Investment statements** (an ``investment`` or ``retirement`` account): each row may carry an
``investment`` object, given on every row or on none. ``action`` is one of
:data:`ACTION_INTERNAL`; ``internal`` is derived from it (buy, sell and reinvest are internal,
left out of spending and cash flow) and is never accepted. ``units`` and ``unit_price`` are kept
as sanitised text and never converted. As in the OFX path, a ``buy`` with a positive amount or a
``sell`` with a negative one is refused. ``market_value`` (needs ``period_end``; not with
``closing_balance``) is the statement's value, recorded as the batch's ``statement`` snapshot;
it never takes part in reconciliation, so these statements reconcile through
``period_total`` (the net cash movement).

Unknown keys are refused at both levels, amounts must be JSON strings (a number is refused, so
no float reaches the engine), and any problem refuses the whole submission
(:class:`ExtractionError`). Messages name the row (1-based) and field and never echo a
description, payee, amount or date. A description or payee holding a run of
:data:`ACCOUNT_DIGITS` or more ASCII digits is refused: account and card numbers are masked to
their last 4 digits before they are submitted.

**Reconciliation** (:func:`reconcile`): the row sum in minor units must equal
``closing - opening`` and/or ``period_total``, whichever are given; a mismatch is refused with no
override. With no stated totals the result is ``not_reconciled`` and the caller warns.

**Dedup key** (:func:`dedup_key`): ``ext:<sha256 of "<ISO date>|<amount_minor>|<normalised
description>">#<n>``, ``<n>`` the 0-based occurrence of that triple in the submission, the same
rule and limits as the CSV hash key (``docs/Architecture.md``, Ingest). :func:`key_hash` is the
part before ``#<n>``, shared by every occurrence; ``--add-missing`` matches rows by it and gives
an added row the account's next free ``<n>`` for its hash.
"""

from __future__ import annotations

import hashlib
import json
import re
import stat
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from . import csvfile, money, ofx
from .text import sanitize_text

MAX_SUBMISSION_BYTES = 1024 * 1024
MAX_FIELD_CHARS = csvfile.MAX_FIELD_CHARS
MAX_ROWS = ofx.MAX_TRANSACTIONS
KEY_PREFIX = "ext:"
ACCOUNT_DIGITS = 9

ROW_KEYS = frozenset({"posted_on", "amount", "description", "payee", "currency",
                      "investment"})
SUBMISSION_KEYS = frozenset({"rows", "currency", "period_start", "period_end",
                             "opening_balance", "closing_balance", "period_total",
                             "market_value"})

NOT_RECONCILED_WARNING = (
    "NOT reconciled: the submission states no opening/closing balance or period total, so its "
    "rows were not checked against the statement - review them against the document")

_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_DIGIT_RUN_RE = re.compile(rf"[0-9]{{{ACCOUNT_DIGITS},}}")
_NOTHING = " - nothing imported"


class ExtractionError(ValueError):
    """A submission that is invalid or does not reconcile; nothing is imported."""


@dataclass(frozen=True)
class Submission:
    """A validated submission; each row has the importer's shape: ``ordinal``,
    ``posted_on``, ``amount_minor``, ``payee``, ``description``, ``dedup_key``."""
    rows: tuple[dict, ...]
    period_start: str | None = None
    period_end: str | None = None
    opening_minor: int | None = None
    closing_minor: int | None = None
    total_minor: int | None = None
    market_minor: int | None = None


# An investment row's action -> its internal flag: the same pairs as ofx.INVESTMENT_TYPES and
# importer.INVESTMENT_ACTIONS (importing the importer here would be a cycle; a test pins them).
ACTION_INTERNAL: dict[str, bool] = {
    "buy": True, "sell": True, "reinvest": True,
    "income": False, "expense": False, "cash": False,
}
INVESTMENT_KEYS = frozenset({"action", "units", "unit_price"})


def _fail(where: str, problem: str) -> ExtractionError:
    return ExtractionError(f"submission {where}: {problem}{_NOTHING}")


def load_submission_file(path: str | Path) -> dict:
    """The JSON object in the file at ``path`` (UTF-8, a BOM allowed, at most
    :data:`MAX_SUBMISSION_BYTES`). Errors never echo the file's content."""
    path = Path(path)
    where = f"submission file {sanitize_text(str(path))}"
    try:
        info = path.stat()
    except FileNotFoundError:
        raise ExtractionError(f"{where} not found") from None
    except (OSError, ValueError) as exc:
        reason = getattr(exc, "strerror", None) or type(exc).__name__
        raise ExtractionError(f"cannot read {where}: {reason}") from None
    if not stat.S_ISREG(info.st_mode):
        raise ExtractionError(f"{where} is not a regular file")
    too_big = ExtractionError(
        f"{where} is larger than {MAX_SUBMISSION_BYTES // (1024 * 1024)} MB")
    if info.st_size > MAX_SUBMISSION_BYTES:
        raise too_big
    try:
        with path.open("rb") as fh:
            raw = fh.read(MAX_SUBMISSION_BYTES + 1)
    except OSError as exc:
        raise ExtractionError(f"cannot read {where}: {exc.strerror or type(exc).__name__}") \
            from None
    if len(raw) > MAX_SUBMISSION_BYTES:
        raise too_big
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ExtractionError(f"{where} is not UTF-8 text") from None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ExtractionError(f"{where} is not valid JSON (line {exc.lineno}, column "
                              f"{exc.colno})") from None
    except RecursionError:
        raise ExtractionError(f"{where} is not valid JSON: nested too deeply") from None
    except ValueError:  # e.g. an integer literal over Python's digit limit
        raise ExtractionError(f"{where} could not be read as JSON") from None
    if not isinstance(data, dict):
        raise ExtractionError(f"{where} must hold one JSON object")
    return data


def _date(value, where: str) -> str:
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        raise _fail(where, "must be a YYYY-MM-DD date (text)")
    try:
        date.fromisoformat(value)
    except ValueError:
        raise _fail(where, "is not a real calendar date") from None
    return value


def _amount(value, currency: str, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, str):
        raise _fail(where, "must be decimal text (a JSON string such as \"-12.34\"), not a "
                           "number")
    try:
        return money.parse_amount(value, currency)
    except money.MoneyError:
        raise _fail(where, f"is not a plain decimal amount with at most "
                           f"{money.exponent(currency)} decimal places for {currency} "
                           "(optional sign, no thousands separators)") from None


def _text(value, where: str, *, required: bool) -> str | None:
    if value is None:
        if required:
            raise _fail(where, "is required")
        return None
    if not isinstance(value, str):
        raise _fail(where, "must be text")
    if len(value) > MAX_FIELD_CHARS:
        raise _fail(where, f"is longer than {MAX_FIELD_CHARS} characters")
    cleaned = sanitize_text(value).strip() or None
    if cleaned is None:
        if required:
            raise _fail(where, "is blank")
        return None
    if _DIGIT_RUN_RE.search(cleaned):
        raise _fail(where, f"holds a run of {ACCOUNT_DIGITS} or more digits, which looks like "
                           "an account or card number - mask it to its last 4 digits")
    return cleaned


def _currency(value, currency: str, where: str) -> None:
    if value is None:
        return
    if value != currency:
        raise _fail(where, f"does not match the account's currency {currency}")


def _unknown(data: Mapping, allowed: frozenset, where: str) -> None:
    unknown = [k for k in data if k not in allowed]
    if unknown:
        raise _fail(where, f"unknown key(s) ({len(unknown)}) - allowed: "
                           f"{', '.join(sorted(allowed))}")


def _decimal_text(value, where: str) -> str | None:
    """An optional ``units`` / ``unit_price``: sanitised decimal text, never converted."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise _fail(where, "must be decimal text (a JSON string such as \"2.5\"), not a number")
    cleaned = sanitize_text(value).strip()
    if not cleaned:
        raise _fail(where, "is blank")
    if not ofx.is_decimal_text(cleaned):
        raise _fail(where, "is not a plain decimal number (optional sign, digits, at most one "
                           "'.' or ',')")
    return cleaned


def _investment(value, where: str) -> dict:
    """A row's ``investment`` object as the importer's ``{action, internal, units_text,
    unit_price_text}``; ``internal`` comes from the action, never from the submission."""
    if not isinstance(value, Mapping):
        raise _fail(where, "must be an object")
    if "internal" in value:
        raise _fail(f"{where}, internal", "is derived from action and must not be given")
    _unknown(value, INVESTMENT_KEYS, where)
    action = value.get("action")
    allowed = f"allowed: {', '.join(ACTION_INTERNAL)}"
    if action is None:
        raise _fail(f"{where}, action", f"is required - {allowed}")
    if not isinstance(action, str) or action not in ACTION_INTERNAL:
        raise _fail(f"{where}, action", f"is not a known action - {allowed}")
    return {
        "action": action,
        "internal": ACTION_INTERNAL[action],
        "units_text": _decimal_text(value.get("units"), f"{where}, units"),
        "unit_price_text": _decimal_text(value.get("unit_price"), f"{where}, unit_price"),
    }


def validate(data: Mapping, currency: str, *, investment_account: bool = False) -> Submission:
    """``data`` checked against the shape in the module docstring for an account in
    ``currency``; raises :class:`ExtractionError` on any problem. ``data`` is not modified.
    ``investment_account`` (the account is ``investment`` or ``retirement``) allows the row
    ``investment`` object and ``market_value``; both are refused otherwise."""
    if not isinstance(data, Mapping):
        raise ExtractionError(f"the submission must be a JSON object{_NOTHING}")
    unknown = [k for k in data if k not in SUBMISSION_KEYS]
    if unknown:
        raise ExtractionError(f"the submission has unknown key(s) ({len(unknown)}) - allowed: "
                              f"{', '.join(sorted(SUBMISSION_KEYS))}{_NOTHING}")
    _currency(data.get("currency"), currency, "currency")

    start = data.get("period_start")
    end = data.get("period_end")
    start = None if start is None else _date(start, "period_start")
    end = None if end is None else _date(end, "period_end")
    if start is not None and end is not None and start > end:
        raise _fail("period_start", "is after period_end")

    opening, closing = data.get("opening_balance"), data.get("closing_balance")
    if (opening is None) != (closing is None):
        raise _fail("opening_balance/closing_balance", "give both or neither")
    opening_minor = None if opening is None else _amount(opening, currency, "opening_balance")
    closing_minor = None if closing is None else _amount(closing, currency, "closing_balance")
    total = data.get("period_total")
    total_minor = None if total is None else _amount(total, currency, "period_total")
    market = data.get("market_value")
    market_minor = None
    if market is not None:
        if not investment_account:
            raise _fail("market_value", "only for an investment or retirement account")
        if end is None:
            raise _fail("market_value", "needs period_end")
        if closing is not None:
            raise _fail("market_value", "give it or closing_balance, not both - one statement "
                                        "balance per batch")
        market_minor = _amount(market, currency, "market_value")

    rows_in = data.get("rows")
    if not isinstance(rows_in, list) or not rows_in:
        raise _fail("rows", "must be a non-empty list of row objects")
    if len(rows_in) > MAX_ROWS:
        raise _fail("rows", f"has more than {MAX_ROWS} rows")

    rows: list[dict] = []
    seen: Counter = Counter()
    for ordinal, r in enumerate(rows_in, start=1):
        loc = f"row {ordinal}"
        if not isinstance(r, Mapping):
            raise _fail(loc, "must be an object")
        _unknown(r, ROW_KEYS, loc)
        posted_on = _date(r.get("posted_on"), f"{loc}, posted_on")
        if (start is not None and posted_on < start) or (end is not None and posted_on > end):
            raise _fail(f"{loc}, posted_on", "is outside the statement period")
        if "amount" not in r:
            raise _fail(f"{loc}, amount", "is required")
        amount_minor = _amount(r["amount"], currency, f"{loc}, amount")
        _currency(r.get("currency"), currency, f"{loc}, currency")
        description = _text(r.get("description"), f"{loc}, description", required=True)
        payee = _text(r.get("payee"), f"{loc}, payee", required=False)
        investment = None
        if "investment" in r:
            if not investment_account:
                raise _fail(f"{loc}, investment", "only for an investment or retirement account")
            investment = _investment(r["investment"], f"{loc}, investment")
            # As in the OFX path: a buy is money out, a sale money in (zero is not checked).
            if investment["action"] == "buy" and amount_minor > 0:
                raise _fail(f"{loc}, amount", "is positive for a buy - a purchase is money out "
                                              "of the account, so give it negative")
            if investment["action"] == "sell" and amount_minor < 0:
                raise _fail(f"{loc}, amount", "is negative for a sell - a sale is money into "
                                              "the account, so give it positive")
        triple = (posted_on, amount_minor, csvfile.normalise_description(description))
        occurrence = seen[triple]
        seen[triple] += 1
        out = {
            "ordinal": ordinal,
            "posted_on": posted_on,
            "amount_minor": amount_minor,
            "payee": payee,
            "description": description,
            "dedup_key": dedup_key(posted_on, amount_minor, description, occurrence),
        }
        if investment is not None:
            out["investment"] = investment
        rows.append(out)
    with_object = [r for r in rows if "investment" in r]
    if with_object and len(with_object) != len(rows):
        missing = next(r["ordinal"] for r in rows if "investment" not in r)
        raise _fail(f"row {missing}, investment", "is missing - give it on every row or on none")
    return Submission(rows=tuple(rows), period_start=start, period_end=end,
                      opening_minor=opening_minor, closing_minor=closing_minor,
                      total_minor=total_minor, market_minor=market_minor)


def reconcile(sub: Submission, currency: str) -> dict:
    """The row sum checked against the stated totals: ``{status, row_sum_minor,
    opening_minor, closing_minor, total_minor}``, status ``reconciled`` or
    ``not_reconciled`` (no totals stated). A mismatch raises :class:`ExtractionError`."""
    row_sum = sum(r["amount_minor"] for r in sub.rows)

    def fmt(minor: int) -> str:
        return f"{money.format_minor(minor, currency)} {currency}"

    checked = False
    if sub.opening_minor is not None and sub.closing_minor is not None:
        expected = sub.closing_minor - sub.opening_minor
        if row_sum != expected:
            raise ExtractionError(
                f"the rows sum to {fmt(row_sum)} but closing minus opening balance is "
                f"{fmt(expected)} ({fmt(sub.closing_minor)} - {fmt(sub.opening_minor)}) - the "
                f"extraction does not reconcile with the statement{_NOTHING}")
        checked = True
    if sub.total_minor is not None:
        if row_sum != sub.total_minor:
            raise ExtractionError(
                f"the rows sum to {fmt(row_sum)} but the period total is "
                f"{fmt(sub.total_minor)} - the extraction does not reconcile with the "
                f"statement{_NOTHING}")
        checked = True
    return {
        "status": "reconciled" if checked else "not_reconciled",
        "row_sum_minor": row_sum,
        "opening_minor": sub.opening_minor,
        "closing_minor": sub.closing_minor,
        "total_minor": sub.total_minor,
    }


def dedup_key(posted_on: str, amount_minor: int, description: str, occurrence: int) -> str:
    """``ext:<sha256 of "date|amount_minor|normalised description">#<occurrence>``."""
    triple = f"{posted_on}|{amount_minor}|{csvfile.normalise_description(description)}"
    return f"{KEY_PREFIX}{hashlib.sha256(triple.encode('utf-8')).hexdigest()}#{occurrence}"


def key_hash(key: str) -> str:
    """The part of an extraction :func:`dedup_key` before its last ``#``: the same for every
    occurrence of one (date, amount, description) triple."""
    return key.rpartition("#")[0]

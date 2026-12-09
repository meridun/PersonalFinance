"""Exact money parsing and formatting: decimal text <-> INTEGER minor units.

* **Never float, never rounding.** :func:`parse_amount` converts with :class:`decimal.Decimal`
  and refuses text with more fractional digits than the currency has (``12.345`` USD) rather
  than rounding it - an amount the engine cannot store exactly is an error, not a guess. A
  caller may instead declare an exact place count (a CSV profile's ``amount_decimals``): every
  amount must then carry exactly that many places, and places beyond the currency's must be
  zeros, which are dropped (``250.000000`` with 6 declared is 250.00 USD).
* **One strict shape.** An optional leading ``+``/``-``, ASCII digits, and at most one decimal
  separator, which may be ``.`` or ``,`` (OFX allows either). No thousands separators, no
  exponents, no NaN/Infinity, no inner whitespace. ``.50`` and ``12.`` are accepted (some
  exporters write them); a lone separator is not. A CSV profile may opt in to currency
  formatting; :func:`unformat_amount` rewrites such text into this shape first.
* **Currency exponent** (digits after the separator): 2 unless the currency is listed in
  :data:`CURRENCY_EXPONENTS` (zero- and three-decimal currencies).
* **Magnitude bound**: ``abs(amount_minor) < MAX_ABS_MINOR`` (10**15, i.e. ten trillion in a
  two-decimal currency) - far beyond any household amount, and well inside SQLite's 64-bit
  INTEGER, so a corrupt or hostile file cannot smuggle in an absurd value.
"""

from __future__ import annotations

import re
from decimal import Context, Decimal

# ISO 4217 minor-unit exponents that differ from the default of 2. Deliberately small and
# explicit; extend it when an account in another such currency appears.
CURRENCY_EXPONENTS = {
    # zero-decimal
    "CLP": 0, "ISK": 0, "JPY": 0, "KRW": 0, "PYG": 0, "UGX": 0, "VND": 0,
    # three-decimal
    "BHD": 3, "IQD": 3, "JOD": 3, "KWD": 3, "LYD": 3, "OMR": 3, "TND": 3,
}
DEFAULT_EXPONENT = 2

# Exclusive bound on abs(amount_minor).
MAX_ABS_MINOR = 10**15

# Longest amount text considered at all (sign + digits + separator); anything longer is
# rejected before any conversion work.
_MAX_TEXT = 40
# Enough precision that no text of _MAX_TEXT characters is ever rounded by Decimal.
_EXACT = Context(prec=_MAX_TEXT + 10)

_CURRENCY_RE = re.compile(r"[A-Z]{3}")
_AMOUNT_RE = re.compile(r"([+-]?)(?:([0-9]+)(?:[.,]([0-9]*))?|[.,]([0-9]+))")

# unformat_amount: longest currency-formatted text considered at all, and what may remain once
# the sign, parentheses and symbol are gone.
_MAX_FORMATTED_TEXT = 64
_PLAIN_CHARS = frozenset("0123456789.,")
_GROUPED = {sep: re.compile(rf"[0-9]{{1,3}}(?:{re.escape(sep)}[0-9]{{3}})+") for sep in ",."}

class MoneyError(ValueError):
    """Amount text that cannot be converted exactly to minor units."""


def exponent(currency: str) -> int:
    """Digits after the decimal separator for ``currency`` (three upper-case letters)."""
    if not isinstance(currency, str) or not _CURRENCY_RE.fullmatch(currency):
        raise MoneyError(f"currency must be three upper-case letters, got {currency!r}")
    return CURRENCY_EXPONENTS.get(currency, DEFAULT_EXPONENT)


def parse_amount(text: str, currency: str, *, decimals: int | None = None) -> int:
    """``text`` as an exact integer number of ``currency`` minor units.

    Surrounding whitespace is ignored; everything else must match the strict shape in the
    module docstring. With ``decimals``, the text must carry exactly that many decimal places
    and any beyond the currency's must be zeros. Raises :class:`MoneyError` (a
    ``ValueError``) otherwise.
    """
    return parse_scaled(text, exponent(currency), currency, decimals=decimals)


def parse_scaled(text: str, exp: int, unit: str, *, decimals: int | None = None) -> int:
    """``text`` as an exact integer number of ``10**-exp`` units, with the same strict shape,
    no-rounding rule and magnitude bound as :func:`parse_amount`; ``unit`` names the scale in
    error messages (a currency code there). ``decimals`` is the declared place count (see the
    module docstring); None keeps the strict default."""
    if not isinstance(text, str):
        raise MoneyError(f"amount must be text, got {type(text).__name__}")
    stripped = text.strip()
    if not stripped:
        raise MoneyError("amount is empty")
    if len(stripped) > _MAX_TEXT:
        raise MoneyError(f"amount is too long ({len(stripped)} characters)")
    match = _AMOUNT_RE.fullmatch(stripped)
    if match is None:
        raise MoneyError(
            f"amount {stripped!r} is not a plain decimal number (optional sign, digits, at "
            "most one '.' or ',' separator; no thousands separators or exponents)"
        )
    sign, whole, frac, frac_only = match.groups()
    if frac_only is not None:
        whole, frac = "0", frac_only
    frac = frac or ""
    if decimals is not None:
        if len(frac) != decimals:
            raise MoneyError(
                f"amount {stripped!r} has {len(frac)} decimal places but the profile's "
                f"amount_decimals is {decimals}"
            )
        if decimals > exp and not frac[exp:].strip("0"):
            frac = frac[:exp]
    if len(frac) > exp:
        raise MoneyError(
            f"amount {stripped!r} has {len(frac)} decimal places but {unit} has {exp} - "
            "refusing to round"
        )
    value = Decimal(f"{sign}{whole}.{frac or '0'}").scaleb(exp, context=_EXACT)
    minor = int(value)
    if value != minor:  # unreachable given the digit check above; kept as a hard guard
        raise MoneyError(f"amount {stripped!r} is not a whole number of {unit} minor units")
    if abs(minor) >= MAX_ABS_MINOR:
        raise MoneyError(f"amount {stripped!r} is implausibly large")
    return minor


def unformat_amount(text: str, *, symbol: str | None, thousands: str | None,
                    parentheses: bool) -> str:
    """Currency-formatted ``text`` rewritten as the plain decimal text :func:`parse_scaled`
    reads; it never converts a value itself, so the exact conversion stays on one path.

    ``symbol`` is stripped once, only as a prefix (at the start, after a sign or after an
    opening parenthesis). ``thousands`` (``","`` or ``"."``) is the grouping character, strictly
    placed (1 to 3 leading digits, then groups of exactly 3), and the other of the two is then
    the only decimal separator; without it the separator is left as is. With ``parentheses``,
    ``(x)`` wrapping the whole value means ``-x``. Anything else raises :class:`MoneyError`.
    """
    if not isinstance(text, str):
        raise MoneyError(f"amount must be text, got {type(text).__name__}")
    if thousands is not None and thousands not in _GROUPED:
        raise MoneyError(f"thousands separator must be ',' or '.', got {thousands!r}")
    stripped = text.strip()
    if len(stripped) > _MAX_FORMATTED_TEXT:
        raise MoneyError(f"amount is too long ({len(stripped)} characters)")
    shown = repr(stripped)
    body = stripped
    negative = False
    if parentheses:
        if body.startswith("("):
            if len(body) < 2 or not body.endswith(")"):
                raise MoneyError(f"amount {shown} has an unbalanced parenthesis")
            body = body[1:-1]
            negative = True
        if "(" in body or ")" in body:
            raise MoneyError(f"amount {shown} has unbalanced or misplaced parentheses")
    elif "(" in body or ")" in body:
        raise MoneyError(f"amount {shown}: parentheses are not accepted "
                         "(negative_parentheses is not set)")
    sign = ""
    if body[:1] in ("+", "-"):
        if negative:
            raise MoneyError(f"amount {shown} is parenthesised and also carries a sign")
        sign, body = body[0], body[1:]
    if symbol:
        if body.startswith(symbol):
            body = body[len(symbol):]
            if body[:1] in ("+", "-"):
                raise MoneyError(f"amount {shown}: the sign must come before the currency "
                                 "symbol")
        if symbol in body:
            raise MoneyError(f"amount {shown} has a misplaced currency symbol (accepted only "
                             "before the digits)")
    if any(c not in _PLAIN_CHARS for c in body):
        raise MoneyError(f"amount {shown} has characters other than digits, a separator and "
                         "the configured currency symbol")
    if not any(c.isdigit() for c in body):
        raise MoneyError(f"amount {shown} has no digits")
    if thousands:
        decimal = "." if thousands == "," else ","
        if body.count(decimal) > 1:
            raise MoneyError(f"amount {shown} has more than one decimal separator")
        whole, has_decimal, frac = body.partition(decimal)
        if thousands in frac or (thousands in whole
                                 and not _GROUPED[thousands].fullmatch(whole)):
            raise MoneyError(f"amount {shown} has a misplaced thousands separator "
                             f"{thousands!r}")
        body = whole.replace(thousands, "") + ("." + frac if has_decimal else "")
    return ("-" if negative else sign) + body


def format_minor(amount_minor: int, currency: str) -> str:
    """Human text for an amount in minor units, e.g. ``-1234`` USD -> ``-12.34``."""
    if isinstance(amount_minor, bool) or not isinstance(amount_minor, int):
        raise TypeError(f"amount_minor must be an int, got {type(amount_minor).__name__}")
    exp = exponent(currency)
    sign = "-" if amount_minor < 0 else ""
    whole, frac = divmod(abs(amount_minor), 10**exp)
    if exp == 0:
        return f"{sign}{whole}"
    return f"{sign}{whole}.{frac:0{exp}d}"

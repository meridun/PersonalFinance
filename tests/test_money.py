"""Exact amount parsing and formatting (personalfinance.money)."""

import pytest

from personalfinance import money


@pytest.mark.parametrize("text,currency,minor", [
    ("12.34", "USD", 1234),
    ("12,34", "USD", 1234),       # OFX allows a comma decimal separator
    ("-0.01", "USD", -1),
    ("+5.00", "USD", 500),
    ("12", "USD", 1200),
    ("12.5", "USD", 1250),
    (".50", "USD", 50),
    ("-.75", "USD", -75),
    ("12.", "USD", 1200),
    ("0", "USD", 0),
    ("-0.00", "USD", 0),
    ("  7.10\n", "USD", 710),      # surrounding whitespace is ignored
    ("00012.30", "USD", 1230),
    ("1234", "JPY", 1234),
    ("-500", "KRW", -500),
    ("1.234", "KWD", 1234),
    ("1.2", "BHD", 1200),
    ("9999999999999.99", "USD", 999999999999999),  # largest accepted magnitude
])
def test_parse_amount_accepts(text, currency, minor):
    assert money.parse_amount(text, currency) == minor
    assert type(money.parse_amount(text, currency)) is int


@pytest.mark.parametrize("text,currency", [
    ("", "USD"),
    ("   ", "USD"),
    ("12.345", "USD"),            # more decimals than the currency has: never rounded
    ("0.001", "USD"),
    ("1,234.56", "USD"),          # thousands separator
    ("1.234,56", "USD"),
    ("1,234", "JPY"),             # a separator at all, with decimals JPY does not have
    ("12.5", "JPY"),
    ("1.2345", "KWD"),
    ("1e3", "USD"),
    ("1E3", "USD"),
    ("NaN", "USD"),
    ("Infinity", "USD"),
    ("-inf", "USD"),
    ("1 2", "USD"),               # whitespace inside
    ("- 12", "USD"),
    ("12 .34", "USD"),
    (".", "USD"),
    ("-", "USD"),
    ("--1", "USD"),
    ("+-1", "USD"),
    ("1..2", "USD"),
    ("$12", "USD"),
    ("12-", "USD"),
    ("(12.00)", "USD"),
    ("\u0661\u0662", "USD"),      # non-ASCII digits
    ("10000000000000.00", "USD"),  # abs >= 10**15 minor units
    ("1" * 39, "USD"),
    ("1" * 41, "USD"),            # over the length cap
])
def test_parse_amount_rejects(text, currency):
    with pytest.raises(money.MoneyError):
        money.parse_amount(text, currency)


def test_money_error_is_value_error_and_too_many_decimals_says_no_rounding():
    with pytest.raises(ValueError, match="refusing to round"):
        money.parse_amount("12.345", "USD")


@pytest.mark.parametrize("currency", ["usd", "US", "USDX", "", None, "U5D"])
def test_bad_currency_rejected(currency):
    with pytest.raises(money.MoneyError):
        money.parse_amount("1.00", currency)


def test_parse_amount_rejects_non_text():
    with pytest.raises(money.MoneyError):
        money.parse_amount(12.5, "USD")


@pytest.mark.parametrize("minor,currency,text", [
    (-1234, "USD", "-12.34"),
    (5, "USD", "0.05"),
    (-5, "USD", "-0.05"),
    (0, "USD", "0.00"),
    (150000, "EUR", "1500.00"),
    (-5, "JPY", "-5"),
    (1, "KWD", "0.001"),
])
def test_format_minor(minor, currency, text):
    assert money.format_minor(minor, currency) == text
    assert money.parse_amount(text, currency) == minor


@pytest.mark.parametrize("bad", [1.5, "12", True, None])
def test_format_minor_requires_int(bad):
    with pytest.raises(TypeError):
        money.format_minor(bad, "USD")

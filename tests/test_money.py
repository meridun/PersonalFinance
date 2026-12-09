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


# --- unformat_amount: the opt-in CSV currency normaliser ----------------------------------

USD_FMT = dict(symbol="$", thousands=",", parentheses=True)


@pytest.mark.parametrize("text,kwargs,plain", [
    ("$1,250.00", USD_FMT, "1250.00"),
    ("($12.34)", USD_FMT, "-12.34"),
    ("$0.07", USD_FMT, "0.07"),
    ("-$5.00", USD_FMT, "-5.00"),
    ("+$5.00", USD_FMT, "+5.00"),
    ("1250.00", USD_FMT, "1250.00"),           # ungrouped still reads
    ("$.50", USD_FMT, ".50"),
    ("$1,234,567.89", USD_FMT, "1234567.89"),
    ("  $12.00 ", USD_FMT, "12.00"),
    ("1.250,00", dict(symbol=None, thousands=".", parentheses=False), "1250.00"),
    ("12,34", dict(symbol=None, thousands=".", parentheses=False), "12.34"),
    ("US$5", dict(symbol="US$", thousands=None, parentheses=False), "5"),
    ("12,34", dict(symbol="$", thousands=None, parentheses=False), "12,34"),  # no grouping key
])
def test_unformat_amount_accepts(text, kwargs, plain):
    assert money.unformat_amount(text, **kwargs) == plain


@pytest.mark.parametrize("text,kwargs,match", [
    ("1,25.00", USD_FMT, "thousands separator"),
    ("1,2500.00", USD_FMT, "thousands separator"),
    ("1250,00", USD_FMT, "thousands separator"),
    ("1,250.00.5", USD_FMT, "more than one decimal separator"),
    ("1.250,000,5", dict(symbol=None, thousands=".", parentheses=False),
     "more than one decimal separator"),
    ("12.34,5", dict(symbol=None, thousands=",", parentheses=False), "thousands separator"),
    ("(12.34", USD_FMT, "parenthes"),
    ("12.34)", USD_FMT, "parenthes"),
    ("((12.34))", USD_FMT, "parenthes"),
    ("(-12.34)", USD_FMT, "sign"),
    ("-(12.34)", USD_FMT, "parenthes"),
    ("()", USD_FMT, "no digits"),
    ("EUR12.00", USD_FMT, "currency symbol"),
    ("12.00$", USD_FMT, "currency symbol"),
    ("$-5.00", USD_FMT, "sign"),
    ("$$5.00", USD_FMT, "currency symbol"),
    ("$ 5.00", USD_FMT, "currency symbol"),
    ("(12.34)", dict(symbol="$", thousands=",", parentheses=False), "negative_parentheses"),
    ("$", USD_FMT, "no digits"),
    ("$" + "1" * 70, USD_FMT, "too long"),
])
def test_unformat_amount_refuses(text, kwargs, match):
    with pytest.raises(money.MoneyError, match=match):
        money.unformat_amount(text, **kwargs)


def test_unformat_amount_never_echoes_an_over_long_text():
    with pytest.raises(money.MoneyError) as info:
        money.unformat_amount("$" + "9" * 100, **USD_FMT)
    assert "9" * 20 not in str(info.value)


@pytest.mark.parametrize("text,minor", [
    ("$1,250.00", 125000), ("($12.34)", -1234), ("$0.07", 7), ("-$5.00", -500),
])
def test_unformat_then_parse_scaled_is_exact(text, minor):
    value = money.parse_scaled(money.unformat_amount(text, **USD_FMT), 2, "USD")
    assert value == minor and isinstance(value, int)


# --- declared place count (a CSV profile's amount_decimals) -------------------------------

@pytest.mark.parametrize("text,currency", [
    ("1,000", "USD"), ("1.000", "USD"), ("12,000", "JPY"), ("250.000", "USD"),
    ("250.000000", "USD"),
])
def test_default_still_refuses_grouping_like_amounts(text, currency):
    with pytest.raises(money.MoneyError, match="refusing to round"):
        money.parse_amount(text, currency)


@pytest.mark.parametrize("text,currency,decimals,minor", [
    ("250.000000", "USD", 6, 25000),
    ("-0.000000", "USD", 6, 0),
    ("-12.340000", "USD", 6, -1234),
    ("1.2340", "KWD", 4, 1234),
    ("1500.000", "JPY", 3, 1500),
])
def test_declared_decimals_drop_zero_extra_places(text, currency, decimals, minor):
    value = money.parse_amount(text, currency, decimals=decimals)
    assert value == minor and type(value) is int


def test_declared_decimals_refuse_nonzero_extra_digit():
    with pytest.raises(money.MoneyError,
                       match=r"'250.001000' has 6 decimal places but USD has 2 - refusing to "
                             "round"):
        money.parse_amount("250.001000", "USD", decimals=6)


@pytest.mark.parametrize("text", ["1,000", "250", "250.00", "250.0000000", "12."])
def test_declared_decimals_refuse_other_place_counts(text):
    with pytest.raises(money.MoneyError, match="the profile's amount_decimals is 6"):
        money.parse_amount(text, "USD", decimals=6)


def test_declared_decimals_at_or_below_exponent_only_pin_count():
    assert money.parse_amount("12.34", "USD", decimals=2) == 1234
    assert money.parse_scaled("1.5", 2, "USD", decimals=1) == 150
    with pytest.raises(money.MoneyError, match="amount_decimals is 2"):
        money.parse_amount("12.3", "USD", decimals=2)

"""Pairing a REINVEST with the INCOME entry of the same distribution (personalfinance.reinvest).

The import table that uses the pairing is tested in test_importer.py. All values are invented."""

import pytest

from personalfinance import reinvest
from personalfinance.reinvest import Entry, pair_income

FUND = ("CUSIP", "000000AA1")


def e(id_, day, amount=1234, key=FUND):
    return Entry(id_, key, amount, day)


@pytest.mark.parametrize("gap", [-5, -3, 0, 3, 5])
def test_pairs_up_to_five_days_apart_either_way(gap):
    assert reinvest.PAIR_DAYS == 5
    assert pair_income([e(1, 100)], [e(2, 100 + gap)]) == {1: 2}


@pytest.mark.parametrize("income", [
    e(2, 94), e(2, 106), e(2, 100, amount=1235), e(2, 100, amount=-1234),
    e(2, 100, key=("CUSIP", "000000BB2")), e(2, 100, key=("ISIN", "000000AA1"))])
def test_no_pair(income):
    assert pair_income([e(1, 100)], [income]) == {}


def test_no_key_or_no_amount_never_pairs():
    assert pair_income([e(1, 100, key=None)], [e(2, 100, key=None)]) == {}
    assert pair_income([e(1, 100, amount=0)], [e(2, 100, amount=0)]) == {}
    assert pair_income([e(1, 100, amount=-5)], [e(2, 100, amount=-5)]) == {}
    assert pair_income([], [e(2, 100)]) == {} == pair_income([e(1, 100)], [])


def test_nearest_date_wins_over_entry_order():
    assert pair_income([e(1, 100)], [e(2, 97), e(3, 101)]) == {1: 3}
    assert pair_income([e(1, 98), e(2, 100)], [e(3, 100)]) == {2: 3}


def test_ties_go_to_the_first_reinvestment_then_the_earlier_income_then_income_order():
    assert pair_income([e(1, 100), e(2, 100)], [e(3, 100)]) == {1: 3}
    assert pair_income([e(1, 100)], [e(2, 102), e(3, 98)]) == {1: 3}
    assert pair_income([e(1, 100)], [e(2, 100), e(3, 100)]) == {1: 2}


def test_each_entry_is_used_once():
    assert pair_income([e(1, 100), e(2, 100), e(3, 100)], [e(4, 100), e(5, 101)]) == {1: 4, 2: 5}
    assert pair_income([e(1, 100)], [e(4, 100), e(5, 100)]) == {1: 4}


def test_many_equal_entries_pair_in_order():
    n = 50_000  # must stay linear: a hostile file may repeat one entry this often
    got = pair_income([e(i, 100) for i in range(n)], [e(n + i, 103) for i in range(n)])
    assert got == {i: n + i for i in range(n)}

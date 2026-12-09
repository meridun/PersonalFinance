"""Agent-extracted statement submissions (personalfinance.extraction): validation,
reconciliation and the dedup key. Pure; no database.

Every row, description and number here is invented.
"""

import copy
import hashlib
import json

import pytest

from personalfinance import extraction

FAKE_ACCOUNT_NUMBER = "000098765432"


def sub(**overrides):
    base = {
        "period_start": "2026-01-01",
        "period_end": "2026-01-31",
        "opening_balance": "-1000.00",
        "closing_balance": "-900.00",
        "rows": [
            {"posted_on": "2026-01-15", "amount": "150.00",
             "description": "Payment - thank you", "payee": "Example Lending Co."},
            {"posted_on": "2026-01-31", "amount": "-50.00", "description": "Interest charge"},
        ],
    }
    base.update(overrides)
    return base


def row(**overrides):
    base = {"posted_on": "2026-01-10", "amount": "-1.00", "description": "Synthetic fee"}
    base.update(overrides)
    return base


def bare(*rows):
    return {"rows": list(rows)}


def refused(data, *secret, match=None, currency="USD"):
    with pytest.raises(extraction.ExtractionError, match=match) as info:
        extraction.validate(data, currency)
    message = str(info.value)
    for text in secret:
        assert text not in message
    return message


# --- valid submissions ----------------------------------------------------------------------

def test_valid_submission_yields_minor_units_and_keys():
    s = extraction.validate(sub(), "USD")
    assert [r["amount_minor"] for r in s.rows] == [15000, -5000]
    assert [r["ordinal"] for r in s.rows] == [1, 2]
    assert s.rows[0]["payee"] == "Example Lending Co."
    assert s.rows[1]["payee"] is None
    assert s.rows[0]["description"] == "Payment - thank you"
    assert (s.opening_minor, s.closing_minor, s.total_minor) == (-100000, -90000, None)
    assert (s.period_start, s.period_end) == ("2026-01-01", "2026-01-31")
    triple = "2026-01-15|15000|payment - thank you"
    assert s.rows[0]["dedup_key"] == (
        "ext:" + hashlib.sha256(triple.encode()).hexdigest() + "#0")


def test_identical_rows_get_occurrence_indexes():
    s = extraction.validate(bare(row(), row()), "USD")
    keys = [r["dedup_key"] for r in s.rows]
    assert keys[0].endswith("#0") and keys[1].endswith("#1")
    assert keys[0][:-2] == keys[1][:-2]


def test_key_folds_case_and_whitespace():
    a = extraction.dedup_key("2026-01-10", -100, "Synthetic  FEE ", 0)
    b = extraction.dedup_key("2026-01-10", -100, "synthetic fee", 0)
    assert a == b and a.startswith(extraction.KEY_PREFIX)
    assert extraction.dedup_key("2026-01-10", -100, "synthetic fee", 1) != a


def test_matching_currency_is_accepted_and_text_is_sanitised():
    s = extraction.validate(
        {"currency": "USD", "rows": [row(currency="USD", description="  Fee\x1b[31m  ")]},
        "USD")
    assert s.rows[0]["description"] == "Fee [31m"


def test_eight_digit_run_is_accepted():
    s = extraction.validate(bare(row(description="Ref 12345678")), "USD")
    assert s.rows[0]["description"] == "Ref 12345678"


# --- reconciliation -------------------------------------------------------------------------

def test_balances_reconcile():
    s = extraction.validate(sub(), "USD")
    rec = extraction.reconcile(s, "USD")
    assert rec == {"status": "reconciled", "row_sum_minor": 10000, "opening_minor": -100000,
                   "closing_minor": -90000, "total_minor": None}


def test_balance_mismatch_is_refused_without_row_text():
    s = extraction.validate(sub(closing_balance="-899.99"), "USD")
    with pytest.raises(extraction.ExtractionError) as info:
        extraction.reconcile(s, "USD")
    message = str(info.value)
    assert "100.00" in message and "100.01" in message
    assert "Payment" not in message and "Interest" not in message


def test_one_balance_alone_is_refused():
    refused(sub(closing_balance=None) | {"closing_balance": None}, match="both")
    data = sub()
    del data["opening_balance"]
    refused(data, match="both")


def test_period_total_matches_or_not():
    data = sub(period_total="100.00")
    del data["opening_balance"], data["closing_balance"]
    rec = extraction.reconcile(extraction.validate(data, "USD"), "USD")
    assert rec["status"] == "reconciled" and rec["total_minor"] == 10000
    data["period_total"] = "99.00"
    with pytest.raises(extraction.ExtractionError, match="period total"):
        extraction.reconcile(extraction.validate(data, "USD"), "USD")


def test_all_three_totals_must_agree():
    good = extraction.validate(sub(period_total="100.00"), "USD")
    assert extraction.reconcile(good, "USD")["status"] == "reconciled"
    bad = extraction.validate(sub(period_total="90.00"), "USD")
    with pytest.raises(extraction.ExtractionError, match="period total"):
        extraction.reconcile(bad, "USD")


def test_no_totals_is_not_reconciled():
    rec = extraction.reconcile(extraction.validate(bare(row()), "USD"), "USD")
    assert rec["status"] == "not_reconciled"
    assert rec["row_sum_minor"] == -100
    assert extraction.NOT_RECONCILED_WARNING


def test_loan_with_negative_balances_reconciles():
    data = bare(row(amount="100.00", description="Loan payment"))
    data.update(opening_balance="-1000.00", closing_balance="-900.00")
    rec = extraction.reconcile(extraction.validate(data, "USD"), "USD")
    assert rec["status"] == "reconciled"


# --- refusals -------------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["20240101", "2024-02-30", "2024-1-05", "", " 2024-01-05"])
def test_bad_dates_are_refused_without_echo(bad):
    message = refused(bare(row(), row(posted_on=bad)), match="row 2, posted_on")
    if bad.strip():
        assert bad.strip() not in message


def test_numeric_amount_is_refused():
    refused(bare(row(amount=12.5)), match="row 1, amount: .*text")
    refused(bare(row(amount=12)), match="row 1, amount")
    refused(bare(row(amount=True)), match="row 1, amount")


def test_over_precise_and_malformed_amounts_are_refused_without_echo():
    refused(bare(row(amount="-1.234")), "1.234", match="row 1, amount")
    refused(bare(row(amount="1,234.00")), "1,234", match="row 1, amount")
    refused(bare(row(amount="")), match="row 1, amount")


def test_currency_mismatch_is_refused():
    refused(bare(row(currency="EUR")), match="row 1, currency")
    refused({"currency": "EUR", "rows": [row()]}, match="currency")
    refused(bare(row()) | {"currency": 5}, match="currency")


def test_blank_description_is_refused():
    refused(bare(row(description="   ")), match="row 1, description")
    refused(bare(row(description="\x00\x1b")), match="row 1, description")
    no_desc = row()
    del no_desc["description"]
    refused(bare(no_desc), match="row 1, description")
    refused(bare(row(description=None)), match="row 1, description")


def test_over_long_field_is_refused():
    long = "x" * (extraction.MAX_FIELD_CHARS + 1)
    refused(bare(row(description=long)), long, match="row 1, description")
    refused(bare(row(payee=long)), long, match="row 1, payee")


def test_non_text_payee_is_refused():
    refused(bare(row(payee=7)), match="row 1, payee")


def test_unknown_keys_are_refused():
    refused(bare(row(account_number=FAKE_ACCOUNT_NUMBER)), FAKE_ACCOUNT_NUMBER,
            match="row 1: unknown key")
    refused(bare(row()) | {FAKE_ACCOUNT_NUMBER: "x"}, FAKE_ACCOUNT_NUMBER,
            match="unknown key")


def test_row_outside_the_period_is_refused():
    refused(sub(rows=[row(posted_on="2026-02-01")]), "2026-02-01",
            match="row 1, posted_on: is outside")
    refused({"period_start": "2026-01-11", "rows": [row()]}, match="row 1, posted_on")
    refused({"period_end": "2026-01-09", "rows": [row()]}, match="row 1, posted_on")


def test_start_after_end_is_refused():
    refused(sub(period_start="2026-02-01"), match="period_start")


def test_bad_period_dates_and_balances_are_refused():
    refused(sub(period_end="2026-13-01"), match="period_end")
    refused(sub(opening_balance=-1000), match="opening_balance")
    refused(sub(period_total="1.234"), "1.234", match="period_total")


def test_rows_shape_is_checked():
    refused({"rows": []}, match="rows")
    refused({}, match="rows")
    refused({"rows": "nope"}, match="rows")
    refused({"rows": ["nope"]}, match="row 1")
    refused([row()], match="object")


def test_too_many_rows_is_refused(monkeypatch):
    monkeypatch.setattr(extraction, "MAX_ROWS", 2)
    refused(bare(row(), row(), row()), match="more than 2")


@pytest.mark.parametrize("field", ["description", "payee"])
def test_nine_digit_run_is_refused_naming_only_row_and_field(field):
    text = f"Transfer to {FAKE_ACCOUNT_NUMBER}"
    message = refused(bare(row(), row(**{field: text})), FAKE_ACCOUNT_NUMBER, "Transfer",
                      match=f"row 2, {field}")
    assert "last 4" in message


def test_validation_does_not_mutate_the_submission():
    data = sub()
    before = copy.deepcopy(data)
    extraction.validate(data, "USD")
    assert data == before


# --- load_submission_file -------------------------------------------------------------------

def test_load_submission_file_reads_json_objects(tmp_path):
    path = tmp_path / "s.json"
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps(sub()).encode())
    assert extraction.load_submission_file(path) == sub()


def test_load_submission_file_refusals(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps([row()]))
    with pytest.raises(extraction.ExtractionError, match="object"):
        extraction.load_submission_file(path)
    path.write_text('{"rows": [' + FAKE_ACCOUNT_NUMBER + ',')
    with pytest.raises(extraction.ExtractionError, match="not valid JSON") as info:
        extraction.load_submission_file(path)
    assert FAKE_ACCOUNT_NUMBER not in str(info.value)
    path.write_bytes(b"{" + b" " * extraction.MAX_SUBMISSION_BYTES + b"}")
    with pytest.raises(extraction.ExtractionError, match="larger"):
        extraction.load_submission_file(path)
    path.write_text('{"rows": ' + "9" * 5000 + "}")
    with pytest.raises(extraction.ExtractionError, match="JSON") as info:
        extraction.load_submission_file(path)
    assert "999999999" not in str(info.value)
    path.write_bytes(b"\xff\xfe{}")
    with pytest.raises(extraction.ExtractionError, match="UTF-8"):
        extraction.load_submission_file(path)
    with pytest.raises(extraction.ExtractionError, match="not found"):
        extraction.load_submission_file(tmp_path / "missing.json")
    with pytest.raises(extraction.ExtractionError, match="regular file"):
        extraction.load_submission_file(tmp_path)


# --- investment statements (#91) ------------------------------------------------------------

def inv(action, amount="-1.00", **extra):
    return row(amount=amount, investment={"action": action, **extra})


def inv_sub(*rows, **overrides):
    return {"rows": list(rows), **overrides}


def validate_inv(data, currency="USD"):
    return extraction.validate(data, currency, investment_account=True)


def refused_inv(data, *secret, match=None, investment_account=True):
    with pytest.raises(extraction.ExtractionError, match=match) as info:
        extraction.validate(data, "USD", investment_account=investment_account)
    message = str(info.value)
    for text in secret:
        assert text not in message
    assert message.endswith("nothing imported")
    return message


@pytest.mark.parametrize(("action", "amount", "internal"), [
    ("buy", "-50.00", True), ("sell", "50.00", True), ("reinvest", "-30.00", True),
    ("income", "30.00", False), ("expense", "-2.00", False), ("cash", "50.00", False)])
def test_each_action_maps_to_its_internal_flag(action, amount, internal):
    s = validate_inv(inv_sub(inv(action, amount)))
    assert s.rows[0]["investment"] == {"action": action, "internal": internal,
                                       "units_text": None, "unit_price_text": None}


def test_action_table_matches_the_ofx_path():
    from personalfinance import importer, ofx

    assert set(extraction.ACTION_INTERNAL) == set(importer.INVESTMENT_ACTIONS)
    for action, internal, _ in ofx.INVESTMENT_TYPES.values():
        assert extraction.ACTION_INTERNAL[action] is internal


def test_units_and_unit_price_are_kept_as_sanitised_text():
    s = validate_inv(inv_sub(
        inv("buy", "-50.00", units=" 2.5\x00 ", unit_price="20,00"),
        inv("cash", "50.00", units=None)))
    assert s.rows[0]["investment"]["units_text"] == "2.5"
    assert s.rows[0]["investment"]["unit_price_text"] == "20,00"
    assert s.rows[1]["investment"]["units_text"] is None
    assert s.rows[1]["investment"]["unit_price_text"] is None
    # never arithmetic: the row sum is the amounts only
    assert extraction.reconcile(s, "USD")["row_sum_minor"] == 0


@pytest.mark.parametrize("bad", [12, 1.5, True, "", "   ", "1.2.3", "12abc", "9" * 41])
@pytest.mark.parametrize("field", ["units", "unit_price"])
def test_bad_units_and_unit_price_are_refused_without_echo(field, bad):
    message = refused_inv(inv_sub(inv("buy", **{field: bad})),
                          match=f"row 1, investment, {field}")
    if isinstance(bad, str) and bad.strip():
        assert bad not in message


def test_unknown_or_missing_action_is_refused_without_echo():
    message = refused_inv(inv_sub(inv("SECRETACTION")), "SECRETACTION",
                          match="row 1, investment, action")
    assert "buy" in message and "reinvest" in message
    refused_inv(inv_sub(row(investment={"units": "1"})), match="row 1, investment, action")
    refused_inv(inv_sub(inv(7)), match="row 1, investment, action")


def test_unknown_key_and_internal_are_refused():
    refused_inv(inv_sub(inv("buy", secret_key="x")), "secret_key",
                match="row 1, investment: unknown key")
    message = refused_inv(inv_sub(inv("cash", "1.00", internal=False)),
                          match="row 1, investment, internal")
    assert "derived from action" in message
    refused_inv(inv_sub(row(investment="buy")), match="row 1, investment")
    refused_inv(inv_sub(row(investment=None)), match="row 1, investment")


def test_investment_object_on_a_non_investment_account_is_refused():
    refused_inv(inv_sub(inv("cash", "1.00")), investment_account=False,
                match="row 1, investment: only for an investment or retirement account")


def test_mixed_submission_is_refused_naming_the_row():
    refused_inv(inv_sub(inv("cash", "1.00"), row(), inv("buy")),
                match="row 2, investment: is missing")
    refused_inv(inv_sub(row(), inv("buy")), match="row 1, investment: is missing")


def test_plain_submission_on_an_investment_account_is_unchanged():
    plain = extraction.validate(sub(), "USD")
    on_inv = validate_inv(sub())
    assert on_inv == plain
    assert all("investment" not in r for r in on_inv.rows)


@pytest.mark.parametrize(("action", "amount"), [("buy", "50.00"), ("sell", "-50.00")])
def test_wrong_sign_buy_or_sell_is_refused_without_echo(action, amount):
    message = refused_inv(inv_sub(inv("cash", "1.00"), inv(action, amount)), "50.00",
                          match="row 2, amount")
    assert ("money out" if action == "buy" else "money in") in message


@pytest.mark.parametrize(("action", "amount"), [
    ("buy", "-50.00"), ("sell", "50.00"), ("buy", "0.00"), ("sell", "0.00"),
    *[(a, s) for a in ("reinvest", "income", "expense", "cash") for s in ("5.00", "-5.00")]])
def test_right_sign_and_unchecked_actions_are_accepted(action, amount):
    validate_inv(inv_sub(inv(action, amount)))


def test_market_value_is_parsed_and_never_reconciled():
    data = inv_sub(inv("cash", "50.00"), inv("buy", "-50.00"), period_end="2026-01-31",
                   period_total="0.00", market_value="10450.00")
    s = validate_inv(data)
    assert s.market_minor == 1045000
    rec = extraction.reconcile(s, "USD")
    without = extraction.reconcile(validate_inv({k: v for k, v in data.items()
                                                 if k != "market_value"}), "USD")
    assert rec == without


def test_market_value_refusals():
    base = inv_sub(inv("cash", "50.00"), period_end="2026-01-31", market_value="100.00")
    refused_inv({k: v for k, v in base.items() if k != "period_end"},
                match="market_value: needs period_end")
    refused_inv(dict(base, opening_balance="0.00", closing_balance="50.00"),
                match="market_value: give it or closing_balance, not both")
    refused_inv(dict(base, rows=[row()]), investment_account=False,
                match="market_value: only for an investment or retirement account")
    refused_inv(dict(base, market_value=100), match="market_value")
    refused_inv(dict(base, market_value="1,000.00"), "1,000.00", match="market_value")


def test_new_fields_do_not_mutate_the_submission():
    data = inv_sub(inv("buy", "-5.00", units="1"), period_end="2026-01-31",
                   market_value="5.00")
    before = copy.deepcopy(data)
    validate_inv(data)
    assert data == before

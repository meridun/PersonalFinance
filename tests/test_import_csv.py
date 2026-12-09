"""CSV import (importer.import_csv / import_statement) end to end on a real SQLite database.

Every institution, description and account identifier here is invented.
"""

import hashlib
import shutil
from pathlib import Path

import pytest
from conftest import build_ofx, txn

from personalfinance import accounts, categories, csvfile, importer

FIXTURES = Path(__file__).resolve().parent / "fixtures"
TABLES = ("account", "import_batch", "txn", "external_ref")
CARD_A = "9999000011112222"
CARD_B = "9999000033334444"
HEADER = "Date,Description,Amount\n"


@pytest.fixture()
def books(conn):
    accounts.add_account(conn, name="Checking", type="checking")
    accounts.add_account(conn, name="Card", type="credit_card")
    accounts.add_account(conn, name="Euro", type="checking", currency="EUR")
    return conn


def key_path(conn):
    return importer.key_path_for(conn.execute("PRAGMA database_list").fetchone()["file"])


def profile(**overrides):
    base = dict(name="p", date="Date", date_format="%Y-%m-%d", description="Description",
                amount="Amount", positive_means="in")
    base.update(overrides)
    return csvfile.Profile(**base)


PAIR = profile(amount=None, positive_means=None, debit="Out", credit="In")
IDS = profile(id="Ref")
BOUND = profile(account_id_column="Card")


def imp(conn, path, prof=None, account="Checking", **kwargs):
    return importer.import_statement(conn, path, account=account, key_path=key_path(conn),
                                     profile=prof or profile(), **kwargs)


def counts(conn):
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES}


def txns(conn, account="Checking"):
    return [tuple(r) for r in conn.execute(
        "SELECT t.posted_on, t.amount_minor, t.currency, t.description FROM txn t "
        "JOIN account a USING (account_id) WHERE a.name = ? ORDER BY t.txn_id", (account,))]


def refused(conn, fn, match):
    before = counts(conn)
    with pytest.raises(ValueError, match=match) as info:
        fn()
    assert counts(conn) == before
    assert not conn.in_transaction
    return str(info.value)


# --- happy paths and signs ----------------------------------------------------------------

def test_signed_csv_end_to_end(books, tmp_path):
    path = tmp_path / "jan.csv"
    shutil.copyfile(FIXTURES / "csv_bank_v1.csv", path)
    prof = profile(payee="Payee")
    result = imp(books, path, prof)
    assert result["status"] == "imported" and result["format"] == "csv"
    assert result["counts"] == {"new": 3, "duplicate": 0, "conflict": 0}
    assert result["source_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert result["currency"] == "USD" and result["binding"] == "unbound"
    assert result["date_range"] is None and result["ledger_balance"] is None
    assert (result["first_posted_on"], result["last_posted_on"]) == ("2026-01-05", "2026-01-15")
    assert txns(books) == [("2026-01-05", -425, "USD", "Card purchase"),
                           ("2026-01-10", 150000, "USD", "Direct deposit"),
                           ("2026-01-15", -75, "USD", "Monthly service fee")]
    batch = books.execute("SELECT format, original_filename FROM import_batch").fetchone()
    assert tuple(batch) == ("csv", "jan.csv")
    assert all(isinstance(r[1], int) for r in txns(books))


def test_positive_means_out_stores_charges_negative(books, write_csv):
    path = write_csv("card.csv", HEADER + "2026-01-05,Charge,12.00\n2026-01-06,Payment,-50\n")
    imp(books, path, profile(positive_means="out"), account="Card")
    assert [r[1] for r in txns(books, "Card")] == [-1200, 5000]


def test_debit_credit_columns(books, write_csv):
    path = write_csv("dc.csv", "Date,Description,Out,In\n2026-01-05,Shop,4.25,\n"
                               "2026-01-06,Refund,,2.00\n")
    imp(books, path, PAIR)
    assert [r[1] for r in txns(books)] == [-425, 200]


def test_skipped_rows_positions_cp1252_and_semicolons(books, write_csv):
    prof = csvfile.Profile(name="p", date=1, date_format="%d/%m/%Y", description=2, debit=3,
                           credit=4, header=False, skip_rows=1, delimiter=";",
                           encoding="cp1252")
    path = write_csv("eu.csv", "Example Bank\n05/01/2026;Café;3,50;\n", encoding="cp1252")
    imp(books, path, prof, account="Euro")
    assert txns(books, "Euro") == [("2026-01-05", -350, "EUR", "Café")]


def test_dry_run_writes_nothing(books, write_csv):
    path = write_csv("a.csv", HEADER + "2026-01-05,x,-1.00\n")
    before = counts(books)
    result = imp(books, path, dry_run=True)
    assert result["status"] == "dry_run" and result["counts"]["new"] == 1
    assert counts(books) == before and not key_path(books).exists()


def test_rules_categorize_csv_rows(books, write_csv, tmp_path):
    categories.add_category(books, name="Food", kind="expense")
    rules_file = tmp_path / "rules.toml"
    rules_file.write_text('[[rule]]\nlabel = "coffee"\nmatch = "corner coffee"\n'
                          'category = "Food"\n', encoding="utf-8")
    path = write_csv("r.csv", HEADER + "2026-01-05,Corner Coffee,-4.25\n2026-01-06,Other,-1\n")
    result = imp(books, path, rules_file=rules_file)
    assert result["categorized"] == 1


# --- idempotence and overlapping exports --------------------------------------------------

def test_identical_file_is_already_imported(books, write_csv):
    path = write_csv("a.csv", HEADER + "2026-01-05,x,-1.00\n")
    imp(books, path)
    again = imp(books, path)
    assert again["status"] == "already_imported" and again["account_matches"] is True
    assert counts(books)["txn"] == 1


def test_overlapping_export_without_ids_including_identical_same_day_rows(books, write_csv):
    same = "2026-01-05,Corner Coffee,-4.25\n"
    first = write_csv("a.csv", HEADER + same * 3 + "2026-01-06,Shop,-9.00\n")
    second = write_csv("b.csv", HEADER + same * 3 + "2026-01-06,SHOP ,-9.00\n"
                       "2026-01-07,New row,-2.00\n" + "2026-01-08,Twin,-1.00\n" * 2)
    assert imp(books, first)["counts"] == {"new": 4, "duplicate": 0, "conflict": 0}
    result = imp(books, second)
    assert result["counts"] == {"new": 3, "duplicate": 4, "conflict": 0}
    assert counts(books)["txn"] == 7


def test_overlapping_export_with_ids(books, write_csv):
    head = "Date,Description,Amount,Ref\n"
    first = write_csv("a.csv", head + "2026-01-05,x,-1.00,R1\n2026-01-05,x,-1.00,R2\n")
    second = write_csv("b.csv", head + "2026-01-05,x,-1.00,R2\n2026-01-06,y,-3.00,R3\n")
    imp(books, first, IDS)
    assert imp(books, second, IDS)["counts"] == {"new": 1, "duplicate": 1, "conflict": 0}


def test_duplicate_rows_are_listed_with_the_matched_txn(books, write_csv):
    """#93: every row counted ``duplicate`` is listed with the txn it matched."""
    head = "Date,Description,Amount,Ref\n"
    imp(books, write_csv("a.csv", head + "2026-01-05,x,-1.00,R1\n2026-01-05,x,-1.00,R2\n"), IDS)
    r2 = books.execute("SELECT txn_id FROM txn ORDER BY txn_id").fetchall()[1][0]
    result = imp(books, write_csv("b.csv", head + "2026-01-06,y,-3.00,R3\n"
                                  "2026-01-05,x,-1.00,R2\n"), IDS)
    assert result["counts"] == {"new": 1, "duplicate": 1, "conflict": 0}
    assert result["duplicates"] == [{"ordinal": 2, "posted_on": "2026-01-05",
                                     "amount_minor": -100, "description": "x", "txn_id": r2}]


def test_id_conflict_is_reported_and_never_overwritten(books, write_csv):
    head = "Date,Description,Amount,Ref\n"
    imp(books, write_csv("a.csv", head + "2026-01-05,x,-1.00,R1\n"), IDS)
    result = imp(books, write_csv("b.csv", head + "2026-01-05,x,-2.00,R1\n"), IDS)
    assert result["counts"] == {"new": 0, "duplicate": 0, "conflict": 1}
    assert result["conflicts"][0]["existing"] == {"posted_on": "2026-01-05",
                                                  "amount_minor": -100}
    assert result["conflicts"][0]["incoming"]["amount_minor"] == -200
    assert txns(books) == [("2026-01-05", -100, "USD", "x")]


# --- the documented, undetectable limits (pinned) -----------------------------------------

def test_limit_split_boundary_day_keeps_the_larger_count(books, write_csv):
    same = "2026-01-31,Toll,-1.00\n"
    imp(books, write_csv("a.csv", HEADER + same * 2))  # export A cut the day: 2 of 3 rows
    result = imp(books, write_csv("b.csv", HEADER + same * 3))
    # Occurrences 0 and 1 match A's rows whichever two of the day A held; only #2 is new, so
    # the stored count is the larger of the two exports' counts for that day - never more.
    assert result["counts"] == {"new": 1, "duplicate": 2, "conflict": 0}
    assert counts(books)["txn"] == 3


def test_limit_split_boundary_day_can_miss_a_row(books, write_csv):
    same = "2026-01-31,Toll,-1.00\n"
    imp(books, write_csv("a.csv", HEADER + same * 2))  # the day's first two rows
    # Export B starts mid-day and holds only the third: index 0 matches row 1 - silently missed.
    result = imp(books, write_csv("b.csv", HEADER + same))
    assert result["counts"] == {"new": 0, "duplicate": 1, "conflict": 0}
    assert counts(books)["txn"] == 2


def test_limit_changed_description_imports_the_row_again(books, write_csv):
    imp(books, write_csv("a.csv", HEADER + "2026-01-05,PENDING Corner Coffee,-4.25\n"))
    result = imp(books, write_csv("b.csv", HEADER + "2026-01-05,Corner Coffee 0042,-4.25\n"))
    assert result["counts"]["new"] == 1 and counts(books)["txn"] == 2


# --- refusals: nothing written ------------------------------------------------------------

@pytest.mark.parametrize("text,prof,match", [
    ("Date,Memo,Amount\n2026-01-05,x,-1.00\n", None, "missing"),
    (HEADER + "2026-01-05,x,-1.00\n2026-01-06,y\n", None, "has 2 fields"),
    (HEADER + "2026-01-05,x,-1.00\n2026-13-01,y,-1.00\n", None, "date column"),
    (HEADER + "2026-01-05,x,-1.00\n2026-01-06,y,1.5e3\n", None, "not a plain decimal"),
    (HEADER + "2026-01-05,x,\"1,234.56\"\n", None, "not a plain decimal"),
    (HEADER + "2026-01-05,x,-1.005\n", None, "refusing to round"),
    ("Date,Description,Out,In\n2026-01-05,x,1.00,2.00\n", PAIR, "both filled"),
    (HEADER + "2026-01-05,,-1.00\n", None, "blank"),
    (HEADER, None, "no data rows"),
])
def test_files_not_matching_their_profile_write_nothing(books, write_csv, text, prof, match):
    imp(books, write_csv("seed.csv", HEADER + "2026-01-01,seed,-1.00\n"))
    path = write_csv("bad.csv", text)
    for dry_run in (True, False):
        refused(books, lambda d=dry_run: imp(books, path, prof, dry_run=d), match)


# --- currency-formatted amounts (opt-in profile keys) -------------------------------------

FMT = dict(currency_symbol="$", thousands_separator=",", negative_parentheses=True)
FMT_ROWS = ('Processed Date,Description,Amount\n01/31/2026,"Interest","$0.07"\n'
            '01/15/2026,"Payroll Deduction","$1,250.00"\n01/10/2026,"Distribution","($12.34)"\n')


def fmt_profile(**overrides):
    return profile(date="Processed Date", date_format="%m/%d/%Y", **{**FMT, **overrides})


def test_currency_formatted_csv_end_to_end(books, write_csv):
    result = imp(books, write_csv("fmt.csv", FMT_ROWS), fmt_profile())
    assert result["counts"] == {"new": 3, "duplicate": 0, "conflict": 0}
    assert txns(books) == [("2026-01-31", 7, "USD", "Interest"),
                           ("2026-01-15", 125000, "USD", "Payroll Deduction"),
                           ("2026-01-10", -1234, "USD", "Distribution")]
    assert all(isinstance(r[1], int) for r in txns(books))


def test_currency_formatted_minus_sign_and_dot_grouping(books, write_csv):
    imp(books, write_csv("m.csv", HEADER + "2026-01-05,x,-$5.00\n"), profile(**FMT))
    imp(books, write_csv("eu.csv", "Date;Description;Amount\n2026-01-05;y;1.250,00\n"),
        profile(delimiter=";", thousands_separator="."), account="Euro")
    assert [r[1] for r in txns(books)] == [-500]
    assert [r[1] for r in txns(books, "Euro")] == [125000]


def test_parentheses_then_positive_means_out_and_debit_sign(books, write_csv):
    imp(books, write_csv("out.csv", HEADER + '2026-01-05,Refund,($12.34)\n'),
        profile(positive_means="out", **FMT), account="Card")
    assert [r[1] for r in txns(books, "Card")] == [1234]
    pair = profile(amount=None, positive_means=None, debit="Out", credit="In", **FMT)
    imp(books, write_csv("dc.csv", 'Date,Description,Out,In\n2026-01-05,Rent,"$1,250.00",\n'),
        pair)
    assert [r[1] for r in txns(books)] == [-125000]


def test_formatted_file_without_the_keys_is_refused_unchanged(books, write_csv):
    path = write_csv("fmt.csv", FMT_ROWS)
    plain = profile(date="Processed Date", date_format="%m/%d/%Y")
    msg = refused(books, lambda: imp(books, path, plain), "not a plain decimal")
    assert msg == ("data row 1 (line 2), amount: amount '$0.07' is not a plain decimal number "
                   "(optional sign, digits, at most one '.' or ',' separator; no thousands "
                   "separators or exponents) - nothing imported")


@pytest.mark.parametrize("cell,prof,match", [
    ('"1,25.00"', FMT, "thousands separator"),
    ('"1,2500.00"', FMT, "thousands separator"),
    ("(12.34", FMT, "parenthes"),
    ("12.34)", FMT, "parenthes"),
    ("((12.34))", FMT, "parenthes"),
    ("(-12.34)", FMT, "sign"),
    ("-(12.34)", FMT, "parenthes"),
    ("EUR12.00", FMT, "currency symbol"),
    ("12.00$", FMT, "currency symbol"),
    ("(12.34)", dict(currency_symbol="$", thousands_separator=","), "negative_parentheses"),
])
def test_malformed_formatted_amounts_are_refused_whole(books, write_csv, cell, prof, match):
    path = write_csv("bad.csv", HEADER + "2026-01-04,ok,$1.00\n" + f"2026-01-05,x,{cell}\n")
    for dry_run in (True, False):
        msg = refused(books, lambda d=dry_run: imp(books, path, profile(**prof), dry_run=d),
                      match)
        assert msg.startswith("data row 2 (line 3), amount column 'Amount': ")


def test_parenthesised_debit_is_refused(books, write_csv):
    pair = profile(amount=None, positive_means=None, debit="Out", credit="In", **FMT)
    path = write_csv("dc.csv", "Date,Description,Out,In\n2026-01-05,Rent,($12.34),\n")
    refused(books, lambda: imp(books, path, pair), "must be an unsigned amount")


def test_plain_and_formatted_exports_share_dedup_keys(books, write_csv):
    plain = write_csv("plain.csv", "Processed Date,Description,Amount\n01/31/2026,Interest,0.07\n"
                                   "01/15/2026,Payroll Deduction,1250.00\n"
                                   "01/10/2026,Distribution,-12.34\n")
    assert imp(books, plain, fmt_profile())["counts"]["new"] == 3
    result = imp(books, write_csv("fmt.csv", FMT_ROWS), fmt_profile())
    assert result["counts"] == {"new": 0, "duplicate": 3, "conflict": 0}
    assert counts(books)["txn"] == 3


def test_profile_currency_must_match_the_account(books, write_csv):
    path = write_csv("a.csv", HEADER + "2026-01-05,x,-1.00\n")
    refused(books, lambda: imp(books, path, profile(currency="EUR")), "declares currency EUR")
    assert imp(books, path, profile(currency="EUR"), account="Euro")["status"] == "imported"


# --- format selection ---------------------------------------------------------------------

def test_csv_without_a_profile_and_ofx_with_one_are_refused(books, write_csv, write_ofx):
    csv_path = write_csv("a.CSV", HEADER + "2026-01-05,x,-1.00\n")
    refused(books, lambda: importer.import_statement(
        books, csv_path, account="Checking", key_path=key_path(books)), "needs a mapping profile")
    ofx_path = write_ofx("a.ofx", build_ofx([txn("F1")]))
    refused(books, lambda: imp(books, ofx_path), "applies only to .csv")
    plain = importer.import_statement(books, ofx_path, account="Checking",
                                      key_path=key_path(books))
    assert plain["format"] == "ofx"


def test_csv_holding_ofx_text_is_read_as_csv_never_by_the_ofx_parser(books, write_csv):
    path = write_csv("trick.csv", build_ofx([txn("F1")]))
    msg = refused(books, lambda: imp(books, path), "missing|fields")
    assert "OFX" not in msg


# --- account binding ----------------------------------------------------------------------

def bound_csv(write_csv, name, card, rows="2026-01-05,x,-1.00\n"):
    return write_csv(name, "Date,Description,Amount,Card\n" + "".join(
        f"{line},{card}\n" for line in rows.strip().split("\n")))


def csv_fingerprints(conn, account):
    return [r[0] for r in conn.execute(
        "SELECT r.ref_value FROM external_ref r JOIN account a ON a.account_id = r.entity_id "
        "WHERE r.system = 'csv' AND r.ref_kind = 'acct_fingerprint' AND a.name = ?", (account,))]


def test_identifier_binds_and_guards_like_ofx(books, write_csv):
    first = imp(books, bound_csv(write_csv, "a.csv", CARD_A), BOUND, account="Card")
    assert first["binding"] == "new" and first["account_tail"] == "****2222"
    assert len(csv_fingerprints(books, "Card")) == 1
    again = imp(books, bound_csv(write_csv, "b.csv", CARD_A, "2026-01-06,y,-1.00"), BOUND,
                account="Card")
    assert again["binding"] == "match"
    other = bound_csv(write_csv, "c.csv", CARD_B, "2026-01-07,z,-1.00")
    msg = refused(books, lambda: imp(books, other, BOUND, account="Card"), "bound to a different")
    assert CARD_B not in msg and "****4444" in msg
    elsewhere = bound_csv(write_csv, "d.csv", CARD_A, "2026-01-08,w,-1.00")
    msg = refused(books, lambda: imp(books, elsewhere, BOUND, account="Checking"),
                  "belongs to account 'Card'")
    assert CARD_A not in msg
    rebound = imp(books, other, BOUND, account="Card", rebind_account=True)
    assert rebound["binding"] == "added" and len(csv_fingerprints(books, "Card")) == 2


def test_raw_identifier_never_stored_or_returned(books, write_csv):
    result = imp(books, bound_csv(write_csv, "a.csv", CARD_A), BOUND, account="Card")
    assert CARD_A not in repr(result)
    for table in TABLES:
        for row in books.execute(f"SELECT * FROM {table}"):
            assert CARD_A not in " ".join(str(v) for v in tuple(row))


def test_unbound_import_succeeds_without_a_key_file(books, write_csv):
    result = imp(books, write_csv("a.csv", HEADER + "2026-01-05,x,-1.00\n"))
    assert result["binding"] == "unbound" and not key_path(books).exists()


def test_csv_binding_does_not_collide_with_an_ofx_binding(books, write_csv, write_ofx):
    importer.import_ofx(books, write_ofx("a.ofx", build_ofx([txn("F1")])), account="Checking",
                        key_path=key_path(books))
    result = imp(books, bound_csv(write_csv, "a.csv", CARD_A), BOUND, account="Checking")
    assert result["binding"] == "new"


def test_lost_key_guard_counts_csv_bindings(books, write_csv):
    imp(books, bound_csv(write_csv, "a.csv", CARD_A), BOUND, account="Card")
    key_path(books).unlink()
    later = bound_csv(write_csv, "b.csv", CARD_A, "2026-01-06,y,-1.00")
    refused(books, lambda: imp(books, later, BOUND, account="Card"),
            "missing although accounts are already bound")
    refused(books, lambda: importer.import_ofx(
        books, Path(FIXTURES / "card_v1.qfx"), account="Card", key_path=key_path(books)),
        "missing although accounts are already bound")


# --- institution change (#22) ---------------------------------------------------------------

def test_rebind_note_on_an_unbound_csv_import_is_refused(books, write_csv):
    path = write_csv("a.csv", HEADER + "2026-01-05,x,-1.00\n")
    refused(books, lambda: imp(books, path, rebind_account=True, rebind_label="moved"),
            "no binding to annotate")


def test_csv_overlapping_an_ofx_bound_account_reports_possible_duplicates(
        books, write_csv, write_ofx):
    importer.import_ofx(books, write_ofx("a.ofx", build_ofx([txn("F1")])), account="Checking",
                        key_path=key_path(books))
    result = imp(books, bound_csv(write_csv, "a.csv", CARD_A), BOUND, account="Checking")
    assert result["binding"] == "new" and result["counts"]["new"] == 1
    dups = result["possible_duplicates"]
    assert [(d["ordinal"], d["posted_on"], d["amount_minor"]) for d in dups] == [
        (1, "2026-01-05", -100)]
    assert len(dups[0]["txn_ids"]) == 1
    assert any("match existing rows of 'Checking'" in w for w in result["warnings"])
    assert len(txns(books)) == 2


def test_single_binding_csv_account_never_reports_possible_duplicates(books, write_csv):
    imp(books, bound_csv(write_csv, "a.csv", CARD_A), BOUND, account="Card")
    again = imp(books, bound_csv(write_csv, "b.csv", CARD_A, "2026-01-05,y,-1.00"), BOUND,
                account="Card")
    assert again["binding"] == "match" and again["counts"]["new"] == 1
    assert again["possible_duplicates"] == [] and again["rebind_note"] is None


# --- amount_decimals and skip_rows_where (opt-in profile keys) ----------------------------

INVEST = ("Date,FundName,TransName,Units,Amount,Price,Source\n"
          "01/15/26,Cash,Investment Purchase - Cash receipt,0.000000,250.000000,1.000000,\n"
          "01/15/26,EXAMPLE INDEX FD,Investment Purchase,2.500000,250.000000,100.000000,\n"
          "02/03/26,EXAMPLE INDEX FD,Investment Withdrawal - Cash disbursement,0.000000,"
          "-120.000000,96.000000,\n"
          "02/03/26,EXAMPLE INDEX FD,Investment Withdrawal,-1.250000,-120.000000,96.000000,\n")
SKIP_CASH = csvfile.SkipRule(column="TransName",
                             ends_with=("- Cash receipt", "- Cash disbursement"))


def invest_profile(**overrides):
    return profile(date_format="%m/%d/%y", description="TransName", **overrides)


def test_amount_decimals_import_exactly(books, write_csv):
    padded = write_csv("padded.csv", HEADER + "2026-01-05,Deposit,250.000000\n"
                                              "2026-01-06,Fee,-0.500000\n")
    result = imp(books, padded, profile(amount_decimals=6))
    assert result["counts"] == {"new": 2, "duplicate": 0, "conflict": 0}
    assert [r[1] for r in txns(books)] == [25000, -50]
    assert all(isinstance(r[1], int) for r in txns(books))
    plain = write_csv("plain.csv", HEADER + "2026-01-05,Deposit,250.00\n2026-01-06,Fee,-0.50\n")
    assert imp(books, plain)["counts"] == {"new": 0, "duplicate": 2, "conflict": 0}


def test_amount_decimals_with_formatting(books, write_csv):
    fmt = dict(currency_symbol="$", thousands_separator=",", amount_decimals=6)
    imp(books, write_csv("f.csv", HEADER + '2026-01-05,Payroll,"$1,250.000000"\n'),
        profile(**fmt))
    pair = profile(amount=None, positive_means=None, debit="Out", credit="In", **fmt)
    imp(books, write_csv("dc.csv", 'Date,Description,Out,In\n2026-01-06,Rent,"$1,000.000000",\n'
                                   "2026-01-07,Refund,,$2.500000\n"), pair)
    assert [r[1] for r in txns(books)] == [125000, -100000, 250]


def test_amount_decimals_nonzero_padding_refused_whole(books, write_csv):
    path = write_csv("bad.csv", HEADER + "2026-01-04,ok,1.000000\n2026-01-05,x,250.001000\n")
    for dry_run in (True, False):
        msg = refused(books, lambda d=dry_run: imp(books, path, profile(amount_decimals=6),
                                                   dry_run=d), "refusing to round")
        assert msg == ("data row 2 (line 3), amount: amount '250.001000' has 6 decimal places "
                       "but USD has 2 - refusing to round - nothing imported")


def test_amount_decimals_wrong_count_refused_whole(books, write_csv):
    path = write_csv("bad.csv", HEADER + "2026-01-04,ok,1.000000\n2026-01-05,x,\"1,000\"\n")
    msg = refused(books, lambda: imp(books, path, profile(amount_decimals=6)),
                  "amount_decimals is 6")
    assert msg.startswith("data row 2 (line 3), amount: ")


@pytest.mark.parametrize("cell,account", [
    ("250.000000", "Checking"), ('"1,000"', "Checking"), ("1.000", "Checking"),
    ('"12,000"', "Yen"),
])
def test_padded_amounts_refused_without_the_key(books, write_csv, cell, account):
    accounts.add_account(books, name="Yen", type="checking", currency="JPY")
    path = write_csv("p.csv", HEADER + f"2026-01-05,x,{cell}\n")
    refused(books, lambda: imp(books, path, account=account), "refusing to round")


def test_skip_rows_where_end_to_end(books, write_csv):
    path = write_csv("invest.csv", INVEST)
    result = imp(books, path, invest_profile(amount_decimals=6, skip_rows_where=SKIP_CASH))
    assert result["counts"] == {"new": 2, "duplicate": 0, "conflict": 0}
    assert result["skipped_rows"] == 2
    assert txns(books) == [("2026-01-15", 25000, "USD", "Investment Purchase"),
                           ("2026-02-03", -12000, "USD", "Investment Withdrawal")]


def test_skipped_rows_do_not_shift_occurrences(books, write_csv):
    kept = "2026-01-05,Coffee,-1.00,Fund\n"
    skip = "2026-01-05,Coffee,-1.00,Mirror\n"
    prof = profile(skip_rows_where=csvfile.SkipRule(column="Type", equals=("Mirror",)))
    head = "Date,Description,Amount,Type\n"
    file_a = write_csv("a.csv", head + skip + kept + skip + kept + skip)
    file_b = write_csv("b.csv", head + kept + kept)
    a = imp(books, file_a, prof)
    b = imp(books, file_b, prof, account="Card")
    assert (a["counts"], a["skipped_rows"]) == ({"new": 2, "duplicate": 0, "conflict": 0}, 3)
    assert (b["counts"], b["skipped_rows"]) == ({"new": 2, "duplicate": 0, "conflict": 0}, 0)
    keys = {name: sorted(r[0] for r in books.execute(
        "SELECT t.dedup_key FROM txn t JOIN account a USING (account_id) WHERE a.name = ?",
        (name,)))
        for name in ("Checking", "Card")}
    assert keys["Checking"] == keys["Card"] and len(keys["Card"]) == 2
    again = imp(books, write_csv("b2.csv", head + kept + kept + "\n"), prof)
    assert again["counts"] == {"new": 0, "duplicate": 2, "conflict": 0}


def test_skipped_rows_is_none_when_already_imported(books, write_csv):
    path = write_csv("invest.csv", INVEST)
    prof = invest_profile(amount_decimals=6, skip_rows_where=SKIP_CASH)
    imp(books, path, prof)
    again = imp(books, path, prof)
    assert again["status"] == "already_imported" and again["skipped_rows"] is None


def test_skipped_rows_zero_without_the_key(books, write_csv):
    result = imp(books, write_csv("a.csv", HEADER + "2026-01-05,x,-1.00\n"))
    assert result["skipped_rows"] == 0 and set(result["counts"]) == {"new", "duplicate",
                                                                      "conflict"}


def test_every_row_skipped_writes_nothing(books, write_csv):
    path = write_csv("all.csv", "Date,Description,Amount,Type\n2026-01-05,x,-1.00,Mirror\n")
    prof = profile(skip_rows_where=csvfile.SkipRule(column="Type", equals=("Mirror",)))
    refused(books, lambda: imp(books, path, prof), "every data row")

"""CSV mapping profiles and the strict CSV parser (personalfinance.csvfile); no database.

Every institution, column name, description and account identifier here is invented.
"""

from pathlib import Path

import pytest

from personalfinance import csvfile

REPO = Path(__file__).resolve().parent.parent
FAKE_CARD = "9999000011112222"

SIGNED = """
[profile.signed]
date = "Date"
date_format = "%Y-%m-%d"
amount = "Amount"
positive_means = "in"
description = "Description"
"""


def write_profiles(tmp_path, text, name="profiles.toml"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def profile(**overrides):
    base = dict(name="p", date="Date", date_format="%Y-%m-%d", description="Description",
                amount="Amount", positive_means="in")
    base.update(overrides)
    return csvfile.Profile(**base)


def parse(text, prof=None, encoding="utf-8"):
    return csvfile.parse(text.encode(encoding), prof or profile())


# --- profiles -----------------------------------------------------------------------------

def test_load_profile_reads_the_named_profile(tmp_path):
    path = write_profiles(tmp_path, SIGNED + """
[profile.pair]
header = false
skip_rows = 2
date = 1
date_format = "%d/%m/%Y"
debit = 3
credit = 4
description = 2
delimiter = ";"
encoding = "cp1252"
currency = "EUR"
account_id_cell = [1, 2]
""")
    signed = csvfile.load_profile(path, "signed")
    assert (signed.amount, signed.positive_means, signed.header) == ("Amount", "in", True)
    assert (signed.encoding, signed.delimiter, signed.skip_rows) == ("utf-8-sig", ",", 0)
    pair = csvfile.load_profile(path, "pair")
    assert (pair.debit, pair.credit, pair.positive_means) == (3, 4, None)
    assert (pair.delimiter, pair.encoding, pair.currency) == (";", "cp1252", "EUR")
    assert pair.account_id_cell == (1, 2)


def test_example_profiles_file_is_valid_and_fabricated():
    path = REPO / "profiles.example.toml"
    text = path.read_text(encoding="utf-8")
    names = ("example-signed", "example-debit-credit", "example-card", "example-currency")
    for name in names:
        assert csvfile.load_profile(path, name).name == name
    assert "EXAMPLE" in text and "invented" in text


def test_a_bom_is_accepted(tmp_path):
    path = tmp_path / "bom.toml"
    path.write_bytes(b"\xef\xbb\xbf" + SIGNED.encode("utf-8"))
    assert csvfile.load_profile(path, "signed").name == "signed"


def test_unknown_name_lists_the_available_names(tmp_path):
    path = write_profiles(tmp_path, SIGNED)
    with pytest.raises(csvfile.ProfileError, match=r"no profile 'nope' \(available: 'signed'\)"):
        csvfile.load_profile(path, "nope")


@pytest.mark.parametrize("extra,match", [
    ('colour = "red"\n', "unknown key"),
    ('debit = "Out"\ncredit = "In"\n', "either amount"),
    ('header = false\n', "header = false"),
    ('encoding = "no-such-codec"\n', "unknown encoding"),
    ('delimiter = ";;"\n', "delimiter"),
    ('skip_rows = -1\n', "skip_rows"),
    ('currency = "usd"\n', "currency"),
    ('payee = "Date"\n', "same column"),
    ('account_id_cell = [1, 1]\n', "inside the skipped rows"),
    ('thousands_separator = " "\n', "thousands_separator must"),
    ('thousands_separator = ",,"\n', "thousands_separator must"),
    ('thousands_separator = 1\n', "thousands_separator must"),
    ('currency_symbol = ""\n', "currency_symbol must"),
    ('currency_symbol = "1"\n', "currency_symbol must"),
    ('currency_symbol = "-"\n', "currency_symbol must"),
    ('currency_symbol = "+"\n', "currency_symbol must"),
    ('currency_symbol = "("\n', "currency_symbol must"),
    ('currency_symbol = ")"\n', "currency_symbol must"),
    ('currency_symbol = " "\n', "currency_symbol must"),
    ('currency_symbol = "."\n', "currency_symbol must"),
    ('currency_symbol = ","\n', "currency_symbol must"),
    ('currency_symbol = "ABCD"\n', "currency_symbol must"),
    ('currency_symbol = 5\n', "currency_symbol must"),
    ('currency_symbol = "\\t"\n', "currency_symbol must"),
    ('currency_symbol = ","\nthousands_separator = ","\n',
     "currency_symbol must differ from thousands_separator"),
    ('negative_parentheses = "yes"\n', "negative_parentheses must"),
])
def test_invalid_profiles_are_refused(tmp_path, extra, match):
    path = write_profiles(tmp_path, SIGNED + extra)
    with pytest.raises(csvfile.ProfileError, match=match) as info:
        csvfile.load_profile(path, "signed")
    assert "\n" not in str(info.value)


def test_currency_format_keys_load(tmp_path):
    path = write_profiles(tmp_path, SIGNED + 'currency_symbol = "$"\nthousands_separator = ","\n'
                                             'negative_parentheses = true\n')
    prof = csvfile.load_profile(path, "signed")
    assert (prof.currency_symbol, prof.thousands_separator, prof.negative_parentheses) == (
        "$", ",", True)
    plain = csvfile.load_profile(write_profiles(tmp_path, SIGNED, "plain.toml"), "signed")
    assert (plain.currency_symbol, plain.thousands_separator, plain.negative_parentheses) == (
        None, None, False)


@pytest.mark.parametrize("text,match", [
    ('[profile.x]\ndate = 1\ndate_format = "%Y"\ndescription = 2\n', "either amount"),
    ('[profile.x]\ndate = 1\ndate_format = "%Y"\ndescription = 2\namount = 3\n',
     "positive_means"),
    ('[profile.x]\ndate = 1\ndate_format = "%Y"\ndescription = 2\ndebit = 3\ncredit = 4\n'
     'positive_means = "in"\n', "only to a single amount"),
    ('[profile.x]\ndate = 1\ndate_format = "Y-m-d"\ndescription = 2\namount = 3\n'
     'positive_means = "in"\n', "date_format"),
    ('[profile.x]\ndate_format = "%Y"\ndescription = 2\namount = 3\npositive_means = "in"\n',
     "date is required"),
    ('title = "x"\n', "unknown top-level"),
    ("not = [valid", "not valid TOML"),
])
def test_invalid_profile_shapes_are_refused(tmp_path, text, match):
    path = write_profiles(tmp_path, text)
    with pytest.raises(csvfile.ProfileError, match=match):
        csvfile.load_profile(path, "x")


def test_the_whole_file_is_validated_not_only_the_named_profile(tmp_path):
    path = write_profiles(tmp_path, SIGNED + '[profile.broken]\ndate = 1\n')
    with pytest.raises(csvfile.ProfileError, match="'broken'"):
        csvfile.load_profile(path, "signed")


def test_missing_non_regular_oversized_and_non_utf8_profiles_files(tmp_path, monkeypatch):
    with pytest.raises(csvfile.ProfileError, match="not found"):
        csvfile.load_profile(tmp_path / "absent.toml", "x")
    with pytest.raises(csvfile.ProfileError, match="not a regular file"):
        csvfile.load_profile(tmp_path, "x")
    path = tmp_path / "latin.toml"
    path.write_bytes(b"# caf\xe9\n")
    with pytest.raises(csvfile.ProfileError, match="not UTF-8"):
        csvfile.load_profile(path, "x")
    monkeypatch.setattr(csvfile, "MAX_PROFILES_BYTES", 10)
    with pytest.raises(csvfile.ProfileError, match="larger than"):
        csvfile.load_profile(write_profiles(tmp_path, SIGNED), "signed")


# --- parser: shapes -----------------------------------------------------------------------

def test_signed_amount_by_header_name():
    st = parse("Date,Description,Amount\r\n2026-01-05,Corner Coffee,-4.25\r\n"
               "2026-01-06,Acme Payroll,1500.00\r\n")
    assert [(r.ordinal, r.posted_on, r.amount_text, r.negate, r.description) for r in st.rows] == [
        (1, "2026-01-05", "-4.25", False, "Corner Coffee"),
        (2, "2026-01-06", "1500.00", False, "Acme Payroll")]
    assert st.acct_id is None and st.account_tail is None


def test_positive_means_out_negates():
    st = parse("Date,Description,Amount\n2026-01-05,Card charge,12.00\n",
               profile(positive_means="out"))
    assert (st.rows[0].amount_text, st.rows[0].negate) == ("12.00", True)


def test_debit_credit_by_position_with_skipped_rows_and_no_header():
    prof = csvfile.Profile(name="p", date=1, date_format="%d/%m/%Y", description=2, debit=3,
                           credit=4, header=False, skip_rows=2)
    st = parse("Example Bank export\nGenerated,2026-02-01\n05/01/2026,Shop,4.25,\n"
               "06/01/2026,Refund,,2.00\n", prof)
    assert [(r.posted_on, r.amount_text, r.negate) for r in st.rows] == [
        ("2026-01-05", "4.25", True), ("2026-01-06", "2.00", False)]


FORMATTED = dict(currency_symbol="$", thousands_separator=",", negative_parentheses=True)


def test_currency_formatted_amounts_come_out_plain():
    st = parse('Date,Description,Amount\n2026-01-31,Interest,"$0.07"\n'
               '2026-01-15,Payroll Deduction,"$1,250.00"\n2026-01-10,Distribution,"($12.34)"\n',
               profile(**FORMATTED))
    assert [(r.amount_text, r.negate) for r in st.rows] == [
        ("0.07", False), ("1250.00", False), ("-12.34", False)]


def test_currency_formatted_debit_credit_come_out_plain():
    prof = profile(amount=None, positive_means=None, debit="Out", credit="In", **FORMATTED)
    st = parse('Date,Description,Out,In\n2026-01-05,Shop,"$1,250.00",\n'
               '2026-01-06,Refund,,$2.00\n', prof)
    assert [(r.amount_text, r.negate) for r in st.rows] == [("1250.00", True), ("2.00", False)]


@pytest.mark.parametrize("cell", ["($12.34)", "(12.34)"])
def test_parenthesised_debit_or_credit_is_refused_as_unsigned(cell):
    prof = profile(amount=None, positive_means=None, debit="Out", credit="In", **FORMATTED)
    with pytest.raises(csvfile.CsvError,
                       match=r"data row 1 \(line 2\), debit column 'Out': .*must be an unsigned"):
        parse(f"Date,Description,Out,In\n2026-01-05,Shop,{cell},\n", prof)
    with pytest.raises(csvfile.CsvError, match=r"credit column 'In': .*must be an unsigned"):
        parse(f"Date,Description,Out,In\n2026-01-05,Shop,,{cell}\n", prof)


def test_malformed_formatted_amount_names_row_line_and_column():
    with pytest.raises(csvfile.CsvError,
                       match=r"data row 2 \(line 3\), amount column 'Amount': .*thousands"):
        parse('Date,Description,Amount\n2026-01-05,x,$1.00\n2026-01-06,y,"1,25.00"\n',
              profile(**FORMATTED))


def test_cp1252_and_semicolon_delimiter():
    prof = profile(encoding="cp1252", delimiter=";")
    st = parse("Date;Description;Amount\n2026-01-05;Café Imaginaire;-3,50\n", prof,
               encoding="cp1252")
    assert (st.rows[0].description, st.rows[0].amount_text) == ("Café Imaginaire", "-3,50")


def test_wrong_encoding_is_refused_not_guessed():
    with pytest.raises(csvfile.CsvError, match="not valid utf-8"):
        parse("Date,Description,Amount\n2026-01-05,Café,-1.00\n", encoding="cp1252")


def test_payee_id_and_account_column():
    prof = profile(payee="Payee", id="Ref", account_id_column="Account")
    st = parse(f"Date,Description,Amount,Payee,Ref,Account\n"
               f"2026-01-05,Coffee,-1.00,Corner,R-1,{FAKE_CARD}\n"
               f"2026-01-06,Tea,-2.00,,R-2,{FAKE_CARD}\n", prof)
    assert [(r.payee, r.txn_id) for r in st.rows] == [("Corner", "R-1"), (None, "R-2")]
    assert st.acct_id == FAKE_CARD and st.account_tail == "****2222"
    assert FAKE_CARD not in repr(st)


def test_account_identifier_cell_in_the_skipped_rows():
    prof = profile(skip_rows=1, account_id_cell=(1, 2))
    st = parse(f"Account,{FAKE_CARD}\nDate,Description,Amount\n2026-01-05,Coffee,-1.00\n", prof)
    assert st.acct_id == FAKE_CARD


def test_trailing_blank_records_are_ignored():
    st = parse("Date,Description,Amount\n2026-01-05,Coffee,-1.00\n\n\n")
    assert len(st.rows) == 1


# --- parser: refusals ---------------------------------------------------------------------

HEADER = "Date,Description,Amount\n"


@pytest.mark.parametrize("text,prof,match", [
    ("Date,Memo,Amount\n2026-01-05,x,-1.00\n", None, "description column 'Description' is "
     "missing"),
    ("Date,Description,Amount,Amount\n2026-01-05,x,-1.00,1\n", None, "ambiguous"),
    (HEADER + "2026-01-05,x,-1.00,extra\n", None, r"data row 1 \(line 2\): has 4 fields"),
    (HEADER + "2026-01-05,x,-1.00\n\n2026-01-06,y,-2.00\n", None, "data row 2.*has 0 fields"),
    (HEADER + "05/01/2026,x,-1.00\n", None, "date column 'Date'.*does not match"),
    (HEADER + ",x,-1.00\n", None, "date column 'Date': blank"),
    (HEADER + "2026-01-05,,-1.00\n", None, "description column 'Description': blank"),
    (HEADER + "2026-01-05,x,\n", None, "amount column 'Amount': blank"),
    ("Date,Description,Out,In\n2026-01-05,x,1.00,2.00\n",
     profile(amount=None, positive_means=None, debit="Out", credit="In"), "both filled"),
    ("Date,Description,Out,In\n2026-01-05,x,,\n",
     profile(amount=None, positive_means=None, debit="Out", credit="In"), "both blank"),
    ("Date,Description,Out,In\n2026-01-05,x,-1.00,\n",
     profile(amount=None, positive_means=None, debit="Out", credit="In"), "unsigned"),
    ("Date,Description,Amount,Ref\n2026-01-05,x,-1.00,R1\n2026-01-06,y,-2.00,R1\n",
     profile(id="Ref"), r"occur more than once in this file \(data rows 1, 2\)"),
    (HEADER, None, "no data rows"),
    ("", None, "no header row and no data rows"),
    (HEADER + '2026-01-05,"x,-1.00\n', None, "malformed CSV"),
    (HEADER + "2026-01-05," + "x" * 1001 + ",-1.00\n", None, "longer than 1000"),
    ("Date,Description\n2026-01-05,x\n", profile(amount=3), "amount column #3 is missing"),
    ("Date,Description,Amount,Account\n2026-01-05,x,-1.00,A1\n2026-01-06,y,-1.00,A2\n",
     profile(account_id_column="Account"), "one file must hold one account"),
])
def test_files_not_matching_their_profile_are_refused(text, prof, match):
    with pytest.raises(csvfile.CsvError, match=match):
        parse(text, prof)


def test_more_than_max_rows_is_refused_while_reading(monkeypatch):
    monkeypatch.setattr(csvfile, "MAX_ROWS", 2)
    with pytest.raises(csvfile.CsvError, match="more than 2 data rows"):
        parse(HEADER + "2026-01-05,x,-1.00\n" * 3)


def test_refusals_never_echo_descriptions_ids_or_account_identifiers():
    secret = "Private Payee Name"
    cases = [
        (HEADER + f"2026-01-05,{secret},-1.00,extra\n", None),
        (HEADER + f"bad-date,{secret},-1.00\n", None),
        (f"Date,Description,Amount,Ref\n2026-01-05,{secret},-1.00,{secret}\n"
         f"2026-01-06,y,-2.00,{secret}\n", profile(id="Ref")),
        (f"Date,Description,Amount,Account\n2026-01-05,x,-1.00,{FAKE_CARD}\n"
         "2026-01-06,y,-1.00,0000\n", profile(account_id_column="Account")),
    ]
    for text, prof in cases:
        with pytest.raises(csvfile.CsvError) as info:
            parse(text, prof)
        assert secret not in str(info.value) and FAKE_CARD not in str(info.value)


# --- dedup key ----------------------------------------------------------------------------

def test_normalisation_nfkc_casefold_and_whitespace():
    assert csvfile.normalise_description("  CAFÉ\t Ａcme  Shop ") == "café acme shop"


def test_key_with_and_without_an_id():
    row = csvfile.Row(ordinal=1, line=2, posted_on="2026-01-05", amount_text="-1.00",
                      negate=False, description="Corner  COFFEE", payee=None, txn_id=None)
    same = csvfile.Row(ordinal=2, line=3, posted_on="2026-01-05", amount_text="-1.00",
                       negate=False, description="corner coffee", payee=None, txn_id=None)
    first = csvfile.dedup_key(row, -100, 0)
    assert first == csvfile.dedup_key(same, -100, 0)
    assert first.startswith("csv:") and first.endswith("#0")
    assert csvfile.dedup_key(row, -100, 1) == first[:-1] + "1"
    assert csvfile.dedup_key(row, -101, 0) != first
    with_id = csvfile.Row(**{**row.__dict__, "txn_id": "R-9"})
    assert csvfile.dedup_key(with_id, -100, 0) == "csv:id:R-9"

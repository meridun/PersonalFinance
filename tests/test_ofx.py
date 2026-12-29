"""The OFX/QFX parser (personalfinance.ofx) on synthetic fixtures and hostile variants."""

from pathlib import Path

import pytest
from conftest import (
    FAKE_ACCTID,
    FAKE_BANKID,
    FAKE_BROKERID,
    FAKE_CARD,
    FAKE_CUSIP,
    FAKE_CUSIP2,
    FAKE_INV_ACCTID,
    build_inv_ofx,
    build_ofx,
    inv_entry,
    txn,
)

from personalfinance import ofx

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def fixture(name):
    return (FIXTURES / name).read_bytes()


def parse_text(text, encoding="cp1252"):
    return ofx.parse(text.encode(encoding))


def only(doc):
    assert len(doc.statements) == 1
    return doc.statements[0]


# --- the two dialects ---------------------------------------------------------------------

def test_sgml_and_xml_fixtures_parse_to_the_same_model():
    v1 = ofx.parse(fixture("bank_v1_cp1252.ofx"))
    v2 = ofx.parse(fixture("bank_v2_utf8.ofx"))
    assert (v1.version, v2.version) == (1, 2)
    assert v1.statements == v2.statements
    st = only(v1)
    assert st.kind == "bank" and st.currency == "USD"
    assert (st.bank_id, st.acct_id) == (FAKE_BANKID, FAKE_ACCTID)
    assert (st.start, st.end) == ("2026-01-01", "2026-01-31")
    assert (st.ledger_balance_text, st.ledger_as_of) == ("2457.25", "2026-01-31")
    first, second, third = st.transactions
    # cp1252 (v1) and UTF-8 (v2) both decode the accented payee; &amp; is unescaped.
    assert first.name == "Caf\u00e9 Imaginaire"
    assert first.memo == "Card purchase & tip"
    assert first.posted_on == "2026-01-05"  # date as written, timezone ignored
    assert (first.amount_text, first.fitid, first.trntype) == ("-42.50", "SYN-B-0001", "DEBIT")
    assert [t.ordinal for t in st.transactions] == [1, 2, 3]
    assert third.memo is None and third.amount_text == "-.75"


def test_crlf_line_endings_parse_identically():
    raw = fixture("bank_v1_cp1252.ofx")
    assert ofx.parse(raw.replace(b"\n", b"\r\n")).statements == ofx.parse(raw).statements


def test_utf8_bom_before_xml_declaration():
    raw = fixture("bank_v2_utf8.ofx")
    assert ofx.parse(b"\xef\xbb\xbf" + raw).statements == ofx.parse(raw).statements


def test_credit_card_fixture_and_payee_name_fallback():
    st = only(ofx.parse(fixture("card_v1.qfx")))
    assert st.kind == "credit_card"
    assert st.bank_id is None and st.acct_id == FAKE_CARD
    assert [t.amount_text for t in st.transactions] == ["-23.45", "500.00", "-7.99"]
    assert st.transactions[1].name == "Payment - thank you"  # from <PAYEE><NAME>


def test_utf8_header_charset_and_undeclared_fallbacks():
    text = build_ofx([txn("A", name="Z\u00fcrich B\u00e4ckerei \u20ac")])
    utf8 = text.replace("ENCODING:USASCII", "ENCODING:UTF-8").encode("utf-8")
    assert only(ofx.parse(utf8)).transactions[0].name == "Z\u00fcrich B\u00e4ckerei \u20ac"
    # CHARSET:NONE: UTF-8 is tried first, then cp1252.
    none = text.replace("CHARSET:1252", "CHARSET:NONE")
    assert only(ofx.parse(none.encode("utf-8"))).transactions[0].name.startswith("Z\u00fcrich")
    assert only(ofx.parse(none.encode("cp1252"))).transactions[0].name.endswith("\u20ac")


def test_entities_cdata_and_literal_ampersands():
    text = build_ofx([txn(
        "A", name="A&amp;B &lt;x&gt; &#233;&#xE9; &quot;q&quot; &apos;", memo="AT&T &nbsp; &#0;"
    )])
    t = only(parse_text(text)).transactions[0]
    assert t.name == "A&B <x> \u00e9\u00e9 \"q\" '"
    assert t.memo == "AT&T &nbsp; &#0;"  # unknown and invalid references stay literal
    xml = fixture("bank_v2_utf8.ofx").decode("utf-8").replace(
        "<NAME>Acme Widgets Payroll</NAME>", "<NAME><![CDATA[Acme <&> Payroll]]></NAME>")
    assert ofx.parse(xml.encode("utf-8")).statements[0].transactions[1].name == "Acme <&> Payroll"


def test_empty_xml_leaves_and_self_closing_tags():
    xml = fixture("bank_v2_utf8.ofx").decode("utf-8")
    xml = xml.replace("<MEMO>Card purchase &amp; tip</MEMO>", "<MEMO></MEMO>")
    xml = xml.replace("<MEMO>Direct deposit</MEMO>", "<MEMO/>")
    st = ofx.parse(xml.encode("utf-8")).statements[0]
    assert st.transactions[0].memo is None and st.transactions[1].memo is None
    assert st.transactions[0].name == "Caf\u00e9 Imaginaire"


def test_control_characters_in_text_are_neutralised():
    text = build_ofx([txn("A", name="Evil\x1b[31mRed\x07", memo="line1\tline2")])
    t = only(parse_text(text)).transactions[0]
    assert "\x1b" not in t.name and "\x07" not in t.name
    assert t.memo == "line1 line2"


def test_comma_decimal_amount_text_is_kept_for_money():
    t = only(parse_text(build_ofx([txn("A", amt="-12,34")]))).transactions[0]
    assert t.amount_text == "-12,34"


# --- dates ----------------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("20260105", "2026-01-05"),
    ("20260105120000", "2026-01-05"),
    ("20260105235959.999", "2026-01-05"),
    ("20260105235959.999[-5:EST]", "2026-01-05"),
    ("20260105000000[+9:JST]", "2026-01-05"),
    ("20260105120000 [0:GMT]", "2026-01-05"),
    ("202601051200", "2026-01-05"),
    ("20240229", "2024-02-29"),
])
def test_dates_take_the_calendar_date_as_written(raw, expected):
    assert ofx.parse_date(raw, "DTPOSTED") == expected


@pytest.mark.parametrize("raw", [
    "20260230", "20261301", "20230229", "2026-01-05", "2026010", "", "202601051",
    "20260105[-5:EST", "x20260105", "20260105120000.1234567",
])
def test_bad_dates_rejected(raw):
    with pytest.raises(ofx.OfxError):
        ofx.parse_date(raw, "DTPOSTED")


def test_bad_transaction_date_names_the_ordinal():
    text = build_ofx([txn("A"), txn("B", dt="20260230")])
    with pytest.raises(ofx.OfxError, match=r"transaction 2: DTPOSTED .*not a real calendar"):
        parse_text(text)


# --- required fields ------------------------------------------------------------------------

@pytest.mark.parametrize("field", ["FITID", "DTPOSTED", "TRNAMT"])
def test_missing_transaction_field_names_field_and_ordinal(field):
    second = txn("B")
    second[field] = None
    with pytest.raises(ofx.OfxError, match=rf"statement 1, transaction 2: missing required "
                                           rf"{field}"):
        parse_text(build_ofx([txn("A"), second, txn("C")]))


@pytest.mark.parametrize("field", ["FITID", "TRNAMT"])
def test_blank_transaction_field_counts_as_missing(field):
    bad = txn("A")
    bad[field] = "   "
    with pytest.raises(ofx.OfxError, match=f"missing required {field}"):
        parse_text(build_ofx([bad]))


def test_missing_acctid_and_curdef():
    text = build_ofx([txn("A")]).replace(f"<ACCTID>{FAKE_ACCTID}\n", "")
    with pytest.raises(ofx.OfxError, match="missing required ACCTID"):
        parse_text(text)
    text = build_ofx([txn("A")]).replace("<CURDEF>USD\n", "")
    with pytest.raises(ofx.OfxError, match="missing required CURDEF"):
        parse_text(text)
    with pytest.raises(ofx.OfxError, match="CURDEF"):
        parse_text(build_ofx([txn("A")], currency="US1"))


def test_missing_bankid_is_allowed():
    text = build_ofx([txn("A")]).replace(f"<BANKID>{FAKE_BANKID}\n", "")
    st = only(parse_text(text))
    assert st.bank_id is None and st.acct_id == FAKE_ACCTID


def test_transaction_in_another_currency_is_refused():
    t = txn("A")
    t["CURRENCY"] = None
    text = build_ofx([t]).replace("</STMTTRN>", "<CURRENCY>\n<CURRATE>1.1\n<CURSYM>EUR\n"
                                                "</CURRENCY>\n</STMTTRN>")
    with pytest.raises(ofx.OfxError, match="another currency"):
        parse_text(text)


def test_statement_without_transactions_or_balance():
    st = only(parse_text(build_ofx([], balance=None)))
    assert st.transactions == () and st.ledger_balance_text is None


# --- refusals -------------------------------------------------------------------------------

@pytest.mark.parametrize("raw", [
    b"",
    b"Date,Description,Amount\n2026-01-05,Coffee,-4.50\n",
    b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj\n",
    b"<html><body>Sign in</body></html>",
    b"\x00\x01\x02\x03" * 100,
    b"OFXHEADER:100\nDATA:OFXSGML\n",  # header only
])
def test_non_ofx_rejected(raw):
    with pytest.raises(ofx.OfxError):
        ofx.parse(raw)


def test_truncated_file_rejected():
    raw = fixture("bank_v1_cp1252.ofx")
    cut = raw[: raw.index(b"</BANKTRANLIST>")]
    with pytest.raises(ofx.OfxError, match="truncated"):
        ofx.parse(cut)


@pytest.mark.parametrize("old,new", [
    ("</STMTRS>", "</NOSUCH>"),                 # close tag with no open element
    ("<TRNUID>1", "<TRNUID>1\n<>"),             # empty tag
    ("<TRNUID>1", "<TRNUID>1\n<BAD TAG>"),      # attributes / spaces in a name
    ("<TRNUID>1", "<TRNUID>1\n<!-- unterminated"),
    ("<TRNUID>1", "<TRNUID>1\n<ABC"),           # unterminated tag
    ("</BANKTRANLIST>", "stray text\n</BANKTRANLIST>"),
])
def test_malformed_markup_rejected(old, new):
    text = build_ofx([txn("A")])
    assert old in text
    with pytest.raises(ofx.OfxError):
        parse_text(text.replace(old, new, 1))


def test_doctype_and_entity_declarations_refused():
    xml = fixture("bank_v2_utf8.ofx").decode("utf-8").replace(
        "<OFX>", '<!DOCTYPE OFX [<!ENTITY x "boom">]>\n<OFX>', 1)
    with pytest.raises(ofx.OfxError):
        ofx.parse(xml.encode("utf-8"))


def test_oversized_file_rejected(monkeypatch):
    raw = fixture("bank_v1_cp1252.ofx")
    monkeypatch.setattr(ofx, "MAX_FILE_BYTES", len(raw) - 1)
    with pytest.raises(ofx.OfxError, match="larger than"):
        ofx.parse(raw)


def test_real_size_cap_is_20_mb():
    assert ofx.MAX_FILE_BYTES == 20 * 1024 * 1024
    with pytest.raises(ofx.OfxError, match="larger than 20 MB"):
        ofx.parse(b" " * (ofx.MAX_FILE_BYTES + 1))


def test_transaction_count_cap(monkeypatch):
    monkeypatch.setattr(ofx, "MAX_TRANSACTIONS", 2)
    parse_text(build_ofx([txn("A"), txn("B")]))
    with pytest.raises(ofx.OfxError, match="more than 2 transactions"):
        parse_text(build_ofx([txn("A"), txn("B"), txn("C")]))


def test_element_count_cap(monkeypatch):
    monkeypatch.setattr(ofx, "MAX_ELEMENTS", 50)
    with pytest.raises(ofx.OfxError, match="more than 50 elements"):
        parse_text(build_ofx([txn(str(n)) for n in range(10)]))


def test_nesting_depth_cap():
    deep = "".join(f"<A{i}>" for i in range(40)) + "".join(f"</A{i}>" for i in reversed(range(40)))
    text = build_ofx([txn("A")]).replace("<TRNUID>1", "<TRNUID>1\n" + deep, 1)
    with pytest.raises(ofx.OfxError, match="nested deeper"):
        parse_text(text)


def test_investment_statement_without_account_refused():
    # The blanket refusal is gone (#42): an investment statement is read like any other, so
    # one that names no account is refused for that.
    text = build_ofx([txn("A")]).replace(
        "</OFX>", "<INVSTMTMSGSRSV1>\n<INVSTMTTRNRS>\n<INVSTMTRS>\n<CURDEF>USD\n</INVSTMTRS>\n"
                  "</INVSTMTTRNRS>\n</INVSTMTMSGSRSV1>\n</OFX>")
    with pytest.raises(ofx.OfxError, match="statement 2: missing required ACCTID"):
        parse_text(text)


def test_no_statement_found():
    text = build_ofx([txn("A")])
    start, end = text.index("<BANKMSGSRSV1>"), text.index("</OFX>")
    with pytest.raises(ofx.OfxError, match="no bank or credit card statement"):
        parse_text(text[:start] + text[end:])


# --- account numbers stay out of messages -------------------------------------------------

def test_mask_account():
    assert ofx.mask_account("00001234567890") == "****7890"
    assert ofx.mask_account("1234") == "****"
    assert ofx.mask_account("") == "****"
    assert ofx.mask_account(None) == "****"


def test_statement_repr_and_errors_never_show_the_account_number():
    st = only(ofx.parse(fixture("bank_v1_cp1252.ofx")))
    assert FAKE_ACCTID not in repr(st) and FAKE_BANKID not in repr(st)
    assert st.account_tail == "****7890"
    bad = txn("B")
    bad["FITID"] = None
    with pytest.raises(ofx.OfxError) as info:
        parse_text(build_ofx([txn("A"), bad]))
    assert FAKE_ACCTID not in str(info.value) and FAKE_BANKID not in str(info.value)


# --- one of each: no guessing between repeated or misplaced elements ------------------------

def test_second_transaction_list_refused():
    text = build_ofx([txn("A")]).replace(
        "</BANKTRANLIST>", "</BANKTRANLIST>\n<BANKTRANLIST>\n<STMTTRN>\n<TRNTYPE>DEBIT\n"
        "<DTPOSTED>20260105\n<TRNAMT>-1.00\n<FITID>B\n</STMTTRN>\n</BANKTRANLIST>", 1)
    with pytest.raises(ofx.OfxError, match=r"statement 1: <BANKTRANLIST> occurs more than once"):
        parse_text(text)


@pytest.mark.parametrize("anchor", ["</BANKTRANLIST>", "<LEDGERBAL>", "</STMTTRNRS>"])
def test_stmttrn_outside_the_transaction_list_refused(anchor):
    stray = ("<STMTTRN>\n<TRNTYPE>DEBIT\n<DTPOSTED>20260105\n<TRNAMT>-9.00\n<FITID>STRAY\n"
             "</STMTTRN>\n")
    text = build_ofx([txn("A")])
    position = text.index(anchor) + (len(anchor) + 1 if anchor.startswith("</") else 0)
    with pytest.raises(ofx.OfxError, match="<STMTTRN> outside") as info:
        parse_text(text[:position] + stray + text[position:])
    assert "9.00" not in str(info.value) and "STRAY" not in str(info.value)


@pytest.mark.parametrize("field,extra", [
    ("TRNAMT", "-999.99"), ("FITID", "B2"), ("DTPOSTED", "20260107"), ("TRNTYPE", "CREDIT"),
    ("NAME", "Other payee"), ("MEMO", "other memo"),
])
def test_repeated_transaction_field_refused(field, extra):
    text = build_ofx([txn("A"), txn("B", memo="m"), txn("C")])
    text = text.replace("<FITID>B\n", f"<FITID>B\n<{field}>{extra}\n", 1)
    with pytest.raises(ofx.OfxError, match=rf"statement 1, transaction 2: <{field}> occurs more "
                                           r"than once") as info:
        parse_text(text)
    assert extra not in str(info.value)


def test_repeated_currency_aggregate_refused():
    text = build_ofx([txn("A")]).replace(
        "</STMTTRN>", "<CURRENCY>\n<CURSYM>USD\n</CURRENCY>\n<CURRENCY>\n<CURSYM>USD\n"
                      "</CURRENCY>\n</STMTTRN>", 1)
    with pytest.raises(ofx.OfxError, match="transaction 1: <CURRENCY> occurs more than once"):
        parse_text(text)


@pytest.mark.parametrize("old,new,name", [
    ("<CURDEF>USD\n", "<CURDEF>USD\n<CURDEF>EUR\n", "CURDEF"),
    (f"<ACCTID>{FAKE_ACCTID}\n", f"<ACCTID>{FAKE_ACCTID}\n<ACCTID>00009999999999\n", "ACCTID"),
    (f"<BANKID>{FAKE_BANKID}\n", f"<BANKID>{FAKE_BANKID}\n<BANKID>999000002\n", "BANKID"),
    ("<ACCTTYPE>CHECKING\n", "<ACCTTYPE>CHECKING\n<ACCTTYPE>SAVINGS\n", "ACCTTYPE"),
    ("<DTSTART>20260101\n", "<DTSTART>20260101\n<DTSTART>20250101\n", "DTSTART"),
    ("<DTEND>20260131\n", "<DTEND>20260131\n<DTEND>20270131\n", "DTEND"),
    ("<BALAMT>100.00\n", "<BALAMT>100.00\n<BALAMT>999.00\n", "BALAMT"),
    ("<DTASOF>20260131\n", "<DTASOF>20260131\n<DTASOF>20260201\n", "DTASOF"),
    ("</LEDGERBAL>\n", "</LEDGERBAL>\n<LEDGERBAL>\n<BALAMT>1.00\n</LEDGERBAL>\n", "LEDGERBAL"),
    ("</BANKACCTFROM>\n", f"</BANKACCTFROM>\n<BANKACCTFROM>\n<BANKID>{FAKE_BANKID}\n"
                          "<ACCTID>00009999999999\n</BANKACCTFROM>\n", "BANKACCTFROM"),
])
def test_repeated_statement_field_refused(old, new, name):
    text = build_ofx([txn("A")])
    assert old in text
    with pytest.raises(ofx.OfxError, match=rf"statement 1: <{name}> occurs more than once") as e:
        parse_text(text.replace(old, new, 1))
    for value in (FAKE_ACCTID, FAKE_BANKID, "00009999999999", "999.00"):
        assert value not in str(e.value)


def test_repeated_card_account_block_refused():
    text = build_ofx([txn("A")], kind="credit_card", acctid=FAKE_CARD).replace(
        "</CCACCTFROM>\n", "</CCACCTFROM>\n<CCACCTFROM>\n<ACCTID>9999000033334444\n"
                           "</CCACCTFROM>\n", 1)
    with pytest.raises(ofx.OfxError, match="<CCACCTFROM> occurs more than once"):
        parse_text(text)


# --- decoding: valid UTF-8 beats a mislabelled single-byte charset ---------------------------

def test_utf8_body_with_cp1252_header_decodes_as_utf8():
    text = build_ofx([txn("A", name="Caf\u00e9 \u4e2d")])
    assert "CHARSET:1252" in text
    assert only(ofx.parse(text.encode("utf-8"))).transactions[0].name == "Caf\u00e9 \u4e2d"


def test_utf8_body_with_latin1_xml_declaration_decodes_as_utf8():
    xml = fixture("bank_v2_utf8.ofx").decode("utf-8").replace(
        'encoding="UTF-8"', 'encoding="ISO-8859-1"')
    st = ofx.parse(xml.encode("utf-8")).statements[0]
    assert st.transactions[0].name == "Caf\u00e9 Imaginaire"


def test_genuine_cp1252_still_decodes_as_cp1252():
    raw = fixture("bank_v1_cp1252.ofx")
    assert b"Caf\xe9 " in raw  # a single 0xE9 byte: not valid UTF-8
    assert only(ofx.parse(raw)).transactions[0].name == "Caf\u00e9 Imaginaire"


# --- symbols and the replacement character (#62) ---------------------------------------------

SYMBOL_NAME = "Synthetic\u00ae Widgets\u2122 Shop"
SYMBOL_SECURITY = "Synthetic\u00ae Index Fund\u2122 (SYNIX)"


@pytest.mark.parametrize("name,cp1252", [
    ("bank_v1_symbols_cp1252.ofx", True),
    ("bank_v2_symbols_utf8.ofx", False),
])
def test_bank_name_symbols_decode_to_the_real_characters(name, cp1252):
    raw = fixture(name)
    if cp1252:  # the fixture really is single-byte cp1252, not UTF-8 saved by an editor
        assert b"\xae" in raw and b"\x99" in raw
        with pytest.raises(UnicodeDecodeError):
            raw.decode("utf-8")
    else:
        assert "\u00ae".encode() in raw and "\u2122".encode() in raw
    t = only(ofx.parse(raw)).transactions[0]
    assert t.name == SYMBOL_NAME and "\ufffd" not in t.name


@pytest.mark.parametrize("name,cp1252", [
    ("invest_v2_symbols_cp1252.qfx", True),
    ("invest_v2_symbols_utf8.qfx", False),
])
def test_security_name_symbols_decode_to_the_real_characters(name, cp1252):
    raw = fixture(name)
    if cp1252:
        assert b"\xae" in raw and b"\x99" in raw
        with pytest.raises(UnicodeDecodeError):
            raw.decode("utf-8")
    else:
        assert "\u00ae".encode() in raw and "\u2122".encode() in raw
    st = only(ofx.parse(raw))
    buy = next(t for t in st.transactions if t.ofx_type == "BUYMF")
    assert buy.name == SYMBOL_SECURITY
    assert all("\ufffd" not in (t.name or "") for t in st.transactions)


@pytest.mark.parametrize("fffd,encoding", [("\ufffd", "utf-8"), ("&#xFFFD;", "cp1252"),
                                           ("&#65533;", "cp1252")])
def test_replacement_character_in_bank_text_becomes_a_space(fffd, encoding):
    text = build_ofx([
        txn("A", name=f"Shop{fffd}{fffd}{fffd}Name", memo=f"memo{fffd}x"),
        txn("B", name=f"{fffd}", memo=f"{fffd} {fffd}"),
    ])
    a, b = only(parse_text(text, encoding)).transactions
    assert a.name == "Shop Name" and a.memo == "memo x"
    assert b.name is None and b.memo is None  # nothing left but the lost character


def test_replacement_character_in_payee_name_becomes_a_space():
    text = build_ofx([txn("A", name=None)]).replace(
        "</STMTTRN>", "<PAYEE>\n<NAME>Payee&#xFFFD;Name\n</PAYEE>\n</STMTTRN>", 1)
    assert only(parse_text(text)).transactions[0].name == "Payee Name"


@pytest.mark.parametrize("fffd,encoding", [("\ufffd", "utf-8"), ("&#xFFFD;", "cp1252")])
def test_replacement_character_in_investment_text_becomes_a_space(fffd, encoding):
    text = build_inv_ofx(
        [inv_entry("BUYMF", "I1", units="1", price="100.00", memo=f"Buy{fffd}{fffd}now"),
         inv_entry("INCOME", "I2", total="5.00", secid=FAKE_CUSIP2, incometype=f"DIV{fffd}"),
         inv_entry("INCOME", "I3", total="1.00", secid=f"ZZ{fffd}9", incometype="DIV")],
        seclist=((FAKE_CUSIP, f"Index{fffd}Fund", f"SYN{fffd}X"),
                 (FAKE_CUSIP2, f"{fffd}", None)))
    buy, income, unknown = only(parse_text(text, encoding)).transactions
    assert buy.name == "Index Fund (SYN X)" and buy.memo == "Buy now"
    assert income.name == FAKE_CUSIP2  # a name of only U+FFFD falls back to the identifier
    assert income.income_type == "DIV"
    assert unknown.name == "ZZ 9"  # security not in the SECLIST: the label is cleaned too
    for t in (buy, income, unknown):
        assert "\ufffd" not in (t.name or "") + (t.memo or "") + (t.income_type or "")


def test_replacement_character_in_identifiers_is_kept():
    text = build_ofx([txn("F&#xFFFD;1", name="Shop")])
    assert only(parse_text(text)).transactions[0].fitid == "F\ufffd1"


def test_bytes_invalid_for_utf8_and_cp1252_are_refused():
    raw = build_ofx([txn("A", name="Bad byte")]).encode("cp1252").replace(
        b"<NAME>Bad byte", b"<NAME>Bad\x81byte")
    assert b"\x81" in raw
    with pytest.raises(ofx.OfxError, match="cannot decode the file"):
        ofx.parse(raw)


# --- unsafe Unicode -------------------------------------------------------------------------

def test_bidi_and_zero_width_characters_neutralised_other_scripts_kept():
    text = build_ofx([txn("A", name="Shop\u202eFDP.exe\u200f",
                         memo="a\u200bb\ufeffc\u2066d\u2069")])
    t = only(ofx.parse(text.encode("utf-8"))).transactions[0]
    assert t.name == "Shop FDP.exe" and t.memo == "a b c d"
    keep = "\u4e2d\u6587 caf\u00e9 \u0645\u062a\u062c\u0631 \U0001f600 na\u0303o"
    assert ofx.sanitize_text(keep) == keep
    for ch in ("\u202a", "\u202e", "\u2066", "\u2069", "\u200e", "\u200f", "\u200b", "\ufeff",
               "\x1b", "\x9b", "\ue000", "\u2028"):
        assert ofx.sanitize_text(f"x{ch}y") == "x y"


# --- exactly one <OFX> element and nothing else ------------------------------------------------

EXTRA_STATEMENT = (
    "<BANKMSGSRSV1>\n<STMTTRNRS>\n<STMTRS>\n<CURDEF>USD\n<BANKACCTFROM>\n<ACCTID>00007777888899\n"
    "</BANKACCTFROM>\n<BANKTRANLIST>\n<STMTTRN>\n<TRNTYPE>DEBIT\n<DTPOSTED>20260105\n"
    "<TRNAMT>-5.00\n<FITID>EXTRA\n</STMTTRN>\n</BANKTRANLIST>\n</STMTRS>\n</STMTTRNRS>\n"
    "</BANKMSGSRSV1>\n"
)
EXTRA_TXN = ("<STMTTRN>\n<TRNTYPE>DEBIT\n<DTPOSTED>20260105\n<TRNAMT>-5.00\n<FITID>EXTRA\n"
             "</STMTTRN>\n")


@pytest.mark.parametrize("extra", [EXTRA_STATEMENT, EXTRA_TXN, "<NOTE>hello\n"])
@pytest.mark.parametrize("where", ["after", "before"])
def test_elements_outside_the_ofx_root_refused(extra, where):
    text = build_ofx([txn("A")])
    if where == "after":
        text = text + extra
    else:
        text = text.replace("<OFX>", extra + "<OFX>", 1)
    with pytest.raises(ofx.OfxError, match="outside") as info:
        parse_text(text)
    for value in ("00007777888899", "EXTRA", "5.00", "hello"):
        assert value not in str(info.value)


def test_text_after_the_ofx_root_refused():
    with pytest.raises(ofx.OfxError, match="unexpected text outside <OFX>"):
        parse_text(build_ofx([txn("A")]) + "trailing junk\n")
    xml = fixture("bank_v2_utf8.ofx") + b"junk"
    with pytest.raises(ofx.OfxError, match="unexpected text outside <OFX>"):
        ofx.parse(xml)


def test_junk_before_the_ofx_root_refused():
    with pytest.raises(ofx.OfxError, match="OFX header"):
        parse_text(build_ofx([txn("A")]).replace("NEWFILEUID:NONE", "NEWFILEUID:NONE\nhello there"))
    xml = fixture("bank_v2_utf8.ofx").replace(b"<OFX>", b"junk\n<OFX>", 1)
    with pytest.raises(ofx.OfxError, match="unexpected text outside <OFX>"):
        ofx.parse(xml)


def test_second_ofx_root_refused():
    text = build_ofx([txn("A")])
    with pytest.raises(ofx.OfxError, match="<OFX> occurs more than once"):
        parse_text(text + text[text.index("<OFX>"):])


def test_legitimate_document_shapes_still_parse():
    base = only(parse_text(build_ofx([txn("A")])))
    sgml = build_ofx([txn("A")])
    spaced = sgml.replace("DATA:OFXSGML\n", "\nDATA:OFXSGML\n\n\n")
    spaced = spaced.replace("</OFX>\n", "</OFX>\n\n  \n")
    crlf = sgml.replace("\n", "\r\n") + "\r\n\r\n"
    for text in (spaced, crlf):
        assert only(parse_text(text)) == base
    assert only(ofx.parse(b"\xef\xbb\xbf" + sgml.encode("cp1252"))) == base
    xml = fixture("bank_v2_utf8.ofx")
    assert xml.startswith(b"<?xml") and b"<?OFX " in xml
    expected = ofx.parse(xml).statements
    assert ofx.parse(xml + b"\n\n   \n").statements == expected
    assert ofx.parse(xml.replace(b"\n", b"\r\n")).statements == expected
    commented = xml.replace(b"<OFX>", b"<!-- exported -->\n<OFX>", 1) + b"<!-- end -->\n"
    assert ofx.parse(commented).statements == expected


# --- investment statements (#42) ----------------------------------------------------------

def inv(entries, **kwargs):
    return only(parse_text(build_inv_ofx(entries, **kwargs)))


def test_investment_statement_parses_to_the_investment_kind():
    st = inv([inv_entry("BUYMF", "B1", "-500.00", units="25.000", price="20.00")])
    assert st.kind == "investment" and st.currency == "USD"
    assert (st.bank_id, st.acct_id) == (FAKE_BROKERID, FAKE_INV_ACCTID)
    assert (st.start, st.end, st.as_of) == ("2026-01-01", "2026-01-31", "2026-01-31")
    assert st.cash_balance_text == "25.00"
    assert st.position_values == ("1000.00", "500.50")
    assert (st.ledger_balance_text, st.ledger_as_of) == (None, None)
    assert FAKE_INV_ACCTID not in repr(st) and FAKE_BROKERID not in repr(st)
    assert st.account_tail == "****3210"


@pytest.mark.parametrize("kind,total,action,internal", [
    ("BUYMF", "-500.00", "buy", True),
    ("BUYSTOCK", "-1.00", "buy", True),
    ("BUYDEBT", "-1.00", "buy", True),
    ("BUYOPT", "-1.00", "buy", True),
    ("BUYOTHER", "-1.00", "buy", True),
    ("SELLMF", "250.00", "sell", True),
    ("SELLSTOCK", "1.00", "sell", True),
    ("SELLDEBT", "1.00", "sell", True),
    ("SELLOPT", "1.00", "sell", True),
    ("SELLOTHER", "1.00", "sell", True),
    ("REINVEST", "-12.34", "reinvest", True),
    ("INCOME", "12.34", "income", False),
    ("RETOFCAP", "3.00", "income", False),
    ("INVEXPENSE", "-5.00", "expense", False),
    ("MARGININTEREST", "-2.00", "expense", False),
])
def test_each_supported_entry_maps_to_its_action(kind, total, action, internal):
    (t,) = inv([inv_entry(kind, "F1", total, units="1.5", price="2,25", incometype="DIV")]
               ).transactions
    assert (t.action, t.internal, t.amount_text, t.ofx_type) == (action, internal, total, kind)
    assert (t.fitid, t.posted_on, t.ordinal) == ("F1", "2026-01-10", 1)
    assert (t.units_text, t.unit_price_text) == ("1.5", "2,25")


def test_investment_bank_transaction_reads_its_stmttrn():
    (t,) = inv([inv_entry("INVBANKTRAN", "C1", "500.00", memo="From checking")]).transactions
    assert (t.action, t.internal, t.amount_text, t.fitid) == ("cash", False, "500.00", "C1")
    assert (t.name, t.memo, t.posted_on) == ("Synthetic contribution", "From checking",
                                             "2026-01-10")


def test_security_name_resolves_into_the_payee():
    a, b, c, d = inv([
        inv_entry("INCOME", "I1", "1.00", incometype="DIV", memo="Quarterly dividend"),
        inv_entry("INCOME", "I2", "1.00", secid="000000BB2"),
        inv_entry("INCOME", "I3", "1.00", secid="000000ZZ9"),
        inv_entry("INVEXPENSE", "E1", "-1.00", secid=None),
    ]).transactions
    assert a.name == "Synthetic Index Fund (SYNIX)" and a.income_type == "DIV"
    assert a.memo == "Quarterly dividend"
    assert b.name == "Synthetic Bond Fund"
    assert c.name == "000000ZZ9"  # not in the SECLIST: the identifier text
    assert d.name is None
    assert inv([inv_entry("INCOME", "I1", "1.00")], seclist=None).transactions[0].name \
        == FAKE_CUSIP


def test_investment_xml_fixture_parses():
    doc = ofx.parse(fixture("invest_v2.qfx"))
    st = only(doc)
    assert doc.version == 2 and st.kind == "investment"
    assert [t.action for t in st.transactions] == ["cash", "buy", "income", "reinvest",
                                                  "expense"]
    assert [t.amount_text for t in st.transactions] == ["500.00", "-500.00", "12.34",
                                                       "-12.34", "-5.00"]
    assert st.transactions[1].posted_on == "2026-01-06"  # DTTRADE, not DTSETTLE
    assert (st.as_of, st.cash_balance_text, st.position_values) == (
        "2026-01-31", "7.34", ("512.34", "100.00"))


# --- positions: unit price and money-market flag (#54) ---------------------------------------

MM_SECLIST = ((FAKE_CUSIP, "Synthetic Index Fund", "SYNIX", None),
              (FAKE_CUSIP2, "Synthetic Cash Fund", None, "MONEYMRKT"))


def test_positions_carry_type_value_unit_price_and_money_market_flag():
    st = inv([], positions=("1000.00", "25.00"), unit_prices=("20.00", "1.00"),
             seclist=MM_SECLIST)
    assert st.positions == (
        ofx.Position(ordinal=1, ofx_type="POSMF", market_value_text="1000.00",
                     unit_price_text="20.00", money_market=False),
        ofx.Position(ordinal=2, ofx_type="POSMF", market_value_text="25.00",
                     unit_price_text="1.00", money_market=True))
    assert st.position_values == ("1000.00", "25.00")


def test_direct_assetclass_marks_a_money_market_security():
    text = build_inv_ofx([], positions=("1.00", "25.00")).replace(
        "<MFINFO>\n<SECINFO>\n<SECID>\n<UNIQUEID>000000BB2",
        "<OTHERINFO>\n<SECINFO>\n<SECID>\n<UNIQUEID>000000BB2").replace(
        "<SECNAME>Synthetic Bond Fund\n</SECINFO>\n</MFINFO>",
        "<SECNAME>Synthetic Bond Fund\n</SECINFO>\n<ASSETCLASS>MONEYMRKT\n</OTHERINFO>")
    assert "</OTHERINFO>" in text
    st = only(parse_text(text))
    assert [p.money_market for p in st.positions] == [False, True]


@pytest.mark.parametrize("seclist", [
    # another asset class
    ((FAKE_CUSIP, "Index", None, None), (FAKE_CUSIP2, "Bonds", None, "INTLBOND")),
    # no asset class at all
    ((FAKE_CUSIP, "Index", None, None), (FAKE_CUSIP2, "Cash", None, None)),
    # the position's security is not in the SECLIST
    ((FAKE_CUSIP, "Index", None, "MONEYMRKT"),),
])
def test_positions_not_money_market(seclist):
    st = inv([], positions=("1.00", "25.00"), seclist=seclist)
    assert st.positions[1].money_market is False


def test_a_portion_set_mixing_money_market_with_another_class_is_not_money_market():
    text = build_inv_ofx([], positions=("1.00", "25.00"), seclist=MM_SECLIST).replace(
        "<PERCENT>100\n</PORTION>",
        "<PERCENT>50\n</PORTION>\n<PORTION>\n<ASSETCLASS>LARGESTOCK\n<PERCENT>50\n</PORTION>")
    st = only(parse_text(text))
    assert st.positions[1].money_market is False


def test_malformed_position_unit_price_is_none_and_the_file_still_parses():
    st = inv([], positions=("1000.00", "25.00"), unit_prices=("abc", "1.00.0"),
             seclist=MM_SECLIST)
    assert [p.unit_price_text for p in st.positions] == [None, None]
    assert st.position_values == ("1000.00", "25.00")


def inv_refused(entries, match, **kwargs):
    with pytest.raises(ofx.OfxError, match=match) as info:
        parse_text(build_inv_ofx(entries, **kwargs))
    text = str(info.value)
    assert FAKE_INV_ACCTID not in text and FAKE_BROKERID not in text
    return text


def test_investment_missing_fields_refused():
    inv_refused([inv_entry("INCOME", None, "1.00")],
                r"statement 1, transaction 1: missing required FITID")
    inv_refused([inv_entry("INCOME", "A", "1.00"), inv_entry("INCOME", "B", None)],
                r"statement 1, transaction 2: missing required TOTAL")
    inv_refused([inv_entry("BUYMF", "A", None)],
                r"statement 1, transaction 1: missing required TOTAL")
    inv_refused([inv_entry("INCOME", "A", "1.00", dt=None)],
                r"statement 1, transaction 1: missing required DTTRADE")
    inv_refused([inv_entry("INVBANKTRAN", "A", None)],
                r"statement 1, transaction 1: missing required TRNAMT")
    inv_refused([], r"statement 1: missing required ACCTID", acctid=None)


def test_investment_duplicate_singly_read_elements_refused():
    inv_refused([inv_entry("INCOME", "A", "1.00", extra=["<TOTAL>2.00"])],
                r"transaction 1: <TOTAL> occurs more than once")
    inv_refused([inv_entry("BUYMF", "A", "-1.00", units="1", extra=["<UNITS>2"])],
                r"transaction 1: <UNITS> occurs more than once")
    inv_refused([inv_entry("INCOME", "A", "1.00", extra=[
        "<INVTRAN>", "<FITID>Z", "<DTTRADE>20260110", "</INVTRAN>"])],
        r"transaction 1: <INVTRAN> occurs more than once")
    text = build_inv_ofx([]).replace("<INVBAL>", "<INVBAL>\n<AVAILCASH>1.00", 1)
    with pytest.raises(ofx.OfxError, match="<AVAILCASH> occurs more than once"):
        parse_text(text)
    text = build_inv_ofx([]).replace("</INVTRANLIST>", "</INVTRANLIST>\n<INVTRANLIST>\n"
                                     "</INVTRANLIST>", 1)
    with pytest.raises(ofx.OfxError, match="<INVTRANLIST> occurs more than once"):
        parse_text(text)


def test_investment_entries_outside_the_list_refused():
    stray = "\n".join(inv_entry("INCOME", "S", "1.00"))
    text = build_inv_ofx([inv_entry("INCOME", "A", "1.00")]).replace(
        "</INVTRANLIST>", "</INVTRANLIST>\n" + stray, 1)
    with pytest.raises(ofx.OfxError, match=r"statement 1: <INVTRAN> outside the statement's "
                                           r"<INVTRANLIST>"):
        parse_text(text)
    stray = "<STMTTRN>\n<TRNTYPE>DEBIT\n<DTPOSTED>20260105\n<TRNAMT>-1.00\n<FITID>S\n</STMTTRN>"
    text = build_inv_ofx([]).replace("</INVTRANLIST>", stray + "\n</INVTRANLIST>", 1)
    with pytest.raises(ofx.OfxError, match=r"statement 1: <STMTTRN> outside"):
        parse_text(text)


@pytest.mark.parametrize("kind", ["TRANSFER", "SPLIT", "JRNLSEC", "JRNLFUND", "CLOSUREOPT"])
def test_entries_without_a_cash_total_refused(kind):
    inv_refused([inv_entry("INCOME", "A", "1.00"), inv_entry(kind, "B", "1.00")],
                rf"statement 1, transaction 2: <{kind}> carries no cash amount - not "
                r"supported in a cash-level import")


def test_unknown_entry_refused():
    inv_refused([inv_entry("FUTUREENTRY", "B", "1.00")],
                r"statement 1, transaction 1: <FUTUREENTRY> is not a supported")


def test_buy_and_sell_sign_sanity():
    inv_refused([inv_entry("BUYSTOCK", "A", "500.00")],
                r"transaction 1: BUYSTOCK TOTAL 500.00 is positive")
    inv_refused([inv_entry("SELLMF", "A", "-5")], r"transaction 1: SELLMF TOTAL -5 is negative")
    assert inv([inv_entry("BUYMF", "A", "+0.00")]).transactions[0].amount_text == "+0.00"
    assert inv([inv_entry("SELLMF", "A", "-0")]).transactions[0].amount_text == "-0"


@pytest.mark.parametrize("bad", ["1e5", "1,000.00", "abc", "1." + "0" * 45, "--1"])
def test_malformed_units_or_price_refused(bad):
    inv_refused([inv_entry("BUYMF", "A", "-1.00", units=bad)], r"transaction 1: UNITS")
    inv_refused([inv_entry("BUYMF", "A", "-1.00", price=bad)], r"transaction 1: UNITPRICE")


def test_investment_foreign_currency_refused():
    inv_refused([inv_entry("INCOME", "A", "1.00", extra=[
        "<CURRENCY>", "<CURRATE>1.1", "<CURSYM>EUR", "</CURRENCY>"])],
        r"transaction 1: amount is in another currency")
    inv_refused([inv_entry("BUYMF", "A", "-1.00", extra=[
        "<ORIGCURRENCY>", "<CURRATE>1.1", "<CURSYM>EUR", "</ORIGCURRENCY>"])],
        r"transaction 1: amount is in another currency")
    ok = inv([inv_entry("INCOME", "A", "1.00", extra=[
        "<CURRENCY>", "<CURRATE>1", "<CURSYM>USD", "</CURRENCY>"])])
    assert ok.transactions[0].amount_text == "1.00"


def test_duplicate_security_list_key_refused():
    with pytest.raises(ofx.OfxError, match="SECLIST lists one security more than once"):
        parse_text(build_inv_ofx([], seclist=(("000000AA1", "A", None),
                                              ("000000AA1", "B", None))))


def test_transaction_cap_counts_investment_entries(monkeypatch):
    monkeypatch.setattr(ofx, "MAX_TRANSACTIONS", 3)
    entries = [inv_entry("INCOME", str(n), "1.00") for n in range(3)]
    assert len(inv(entries).transactions) == 3
    with pytest.raises(ofx.OfxError, match="more than 3 transactions"):
        parse_text(build_inv_ofx(entries + [inv_entry("BUYMF", "X", "-1.00")]))
    with pytest.raises(ofx.OfxError, match="more than 3 transactions"):
        parse_text(build_inv_ofx(entries + [inv_entry("INVBANKTRAN", "X", "1.00")]))


def test_bank_and_investment_statements_in_one_file():
    bank = build_ofx([txn("A")])
    invest = build_inv_ofx([inv_entry("INVBANKTRAN", "C", "1.00"),
                            inv_entry("INCOME", "D", "2.00")])
    body = invest[invest.index("<INVSTMTMSGSRSV1>"):invest.index("</OFX>")]
    doc = parse_text(bank.replace("</OFX>", body + "</OFX>"))
    assert [s.kind for s in doc.statements] == ["bank", "investment"]
    assert [len(s.transactions) for s in doc.statements] == [1, 2]


def test_is_decimal_text_matches_the_units_shape():
    for good in ("1", "-2.5", "+0,25", ".5", "10."):
        assert ofx.is_decimal_text(good)
    for bad in ("", "1.2.3", "1e5", "abc", "1 000", "9" * 41):
        assert not ofx.is_decimal_text(bad)


# --- the security key of an entry (#126) ----------------------------------------------------

@pytest.mark.parametrize("kind,total", [("INCOME", "1.00"), ("REINVEST", "-1.00"),
                                        ("BUYMF", "-1.00"), ("SELLSTOCK", "1.00")])
def test_investment_entry_carries_its_security_key(kind, total):
    (t,) = inv([inv_entry(kind, "F1", total)]).transactions
    assert t.security_key == ("CUSIP", FAKE_CUSIP)


def test_entries_naming_no_security_have_no_security_key():
    a, b = inv([inv_entry("INCOME", "I1", "1.00", secid=None),
                inv_entry("INVBANKTRAN", "C1", "1.00")]).transactions
    assert a.security_key is None and b.security_key is None
    (bank,) = only(ofx.parse(build_ofx([txn("T1", "-1.00")]).encode())).transactions
    assert bank.security_key is None

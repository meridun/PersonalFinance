"""The OFX/QFX parser (personalfinance.ofx) on synthetic fixtures and hostile variants."""

from pathlib import Path

import pytest

from conftest import FAKE_ACCTID, FAKE_BANKID, FAKE_CARD, build_ofx, txn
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


def test_investment_statements_refused():
    text = build_ofx([txn("A")]).replace(
        "</OFX>", "<INVSTMTMSGSRSV1>\n<INVSTMTTRNRS>\n<INVSTMTRS>\n<CURDEF>USD\n</INVSTMTRS>\n"
                  "</INVSTMTTRNRS>\n</INVSTMTMSGSRSV1>\n</OFX>")
    with pytest.raises(ofx.OfxError, match="investment statements are not supported yet"):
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

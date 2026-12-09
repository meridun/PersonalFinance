"""Shared test fixtures.

Every test runs with ``PF_DB`` / ``PF_CONFIG`` / ``PF_BACKUP_DIR`` / ``PF_INBOX_DIR`` /
``PF_DOCUMENTS_DIR`` / ``PF_PLAYBOOKS_DIR`` / ``PF_RULES_FILE`` / ``PF_PROFILES_FILE`` unset
and the working directory set to a fresh temp dir, so neither the developer's environment nor
a real ``./config.toml`` can leak into resolution - and no test can touch a real database.
"""

from __future__ import annotations

import pytest

from personalfinance import db


def all_migrations() -> list[str]:
    """The shipped migration filenames in run order, from the runner's own discovery.

    Every test that needs the newest migration or the full list reads this; the one literal
    pin is ``ALL_MIGRATIONS`` (and the count) in ``tests/test_db.py``."""
    return [p.name for p in db._migration_files(db.DEFAULT_MIGRATIONS_DIR)]


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    monkeypatch.delenv("PF_DB", raising=False)
    monkeypatch.delenv("PF_CONFIG", raising=False)
    monkeypatch.delenv("PF_BACKUP_DIR", raising=False)
    monkeypatch.delenv("PF_INBOX_DIR", raising=False)
    monkeypatch.delenv("PF_DOCUMENTS_DIR", raising=False)
    monkeypatch.delenv("PF_PLAYBOOKS_DIR", raising=False)
    monkeypatch.delenv("PF_RULES_FILE", raising=False)
    monkeypatch.delenv("PF_PROFILES_FILE", raising=False)
    monkeypatch.chdir(tmp_path)


@pytest.fixture()
def db_path(tmp_path):
    return tmp_path / "pf.db"


@pytest.fixture()
def conn(db_path):
    """A connection to a freshly migrated scratch database."""
    conn = db.connect(db_path)
    db.migrate(conn)
    yield conn
    conn.close()


# --- synthetic OFX ------------------------------------------------------------------------
# Every value here is invented: no real institution, account number, routing number or payee.

FAKE_ACCTID = "00001234567890"
FAKE_BANKID = "999000001"
FAKE_CARD = "9999000011112222"


def txn(fitid, amt="-1.00", dt="20260105", name="Synthetic payee", memo=None, **extra):
    """One STMTTRN as a dict of leaf values (None drops the element)."""
    return {"TRNTYPE": extra.pop("trntype", "DEBIT"), "DTPOSTED": dt, "TRNAMT": amt,
            "FITID": fitid, "NAME": name, "MEMO": memo, **extra}


def build_ofx(txns, *, kind="bank", acctid=FAKE_ACCTID, bankid=FAKE_BANKID, currency="USD",
              balance="100.00", start="20260101", end="20260131", extra_statements=0,
              header=None):
    """OFX 1.x SGML text for one bank or credit-card statement (plus optional copies)."""
    lines = header if header is not None else [
        "OFXHEADER:100", "DATA:OFXSGML", "VERSION:102", "SECURITY:NONE", "ENCODING:USASCII",
        "CHARSET:1252", "COMPRESSION:NONE", "OLDFILEUID:NONE", "NEWFILEUID:NONE", "",
    ]
    lines = list(lines) + ["<OFX>"]
    msgs, trnrs, stmtrs = (("BANKMSGSRSV1", "STMTTRNRS", "STMTRS") if kind == "bank"
                           else ("CREDITCARDMSGSRSV1", "CCSTMTTRNRS", "CCSTMTRS"))
    lines.append(f"<{msgs}>")
    for n in range(1 + extra_statements):
        lines += [f"<{trnrs}>", "<TRNUID>1", f"<{stmtrs}>", f"<CURDEF>{currency}"]
        if kind == "bank":
            lines += ["<BANKACCTFROM>", f"<BANKID>{bankid}", f"<ACCTID>{acctid}{n or ''}",
                      "<ACCTTYPE>CHECKING", "</BANKACCTFROM>"]
        else:
            lines += ["<CCACCTFROM>", f"<ACCTID>{acctid}{n or ''}", "</CCACCTFROM>"]
        lines += ["<BANKTRANLIST>", f"<DTSTART>{start}", f"<DTEND>{end}"]
        for t in txns:
            lines.append("<STMTTRN>")
            lines += [f"<{k}>{v}" for k, v in t.items() if v is not None]
            lines.append("</STMTTRN>")
        lines.append("</BANKTRANLIST>")
        if balance is not None:
            lines += ["<LEDGERBAL>", f"<BALAMT>{balance}", "<DTASOF>20260131", "</LEDGERBAL>"]
        lines += [f"</{stmtrs}>", f"</{trnrs}>"]
    lines += [f"</{msgs}>", "</OFX>", ""]
    return "\n".join(lines)


FAKE_BROKERID = "broker.example.invalid"
FAKE_INV_ACCTID = "00009876543210"
FAKE_CUSIP = "000000AA1"  # invented security identifier
FAKE_CUSIP2 = "000000BB2"
SECLIST = ((FAKE_CUSIP, "Synthetic Index Fund", "SYNIX"), (FAKE_CUSIP2, "Synthetic Bond Fund",
                                                           None))


def inv_entry(kind, fitid, total="-100.00", dt="20260110", *, units=None, price=None,
              secid=FAKE_CUSIP, memo=None, incometype=None, extra=None):
    """One INVTRANLIST entry as OFX 1.x SGML lines (None drops an element).

    ``kind`` is the OFX element name (BUYMF, SELLSTOCK, INCOME, REINVEST, INVEXPENSE, ...).
    ``INVBANKTRAN`` takes ``total`` as its STMTTRN TRNAMT. ``extra`` is a list of raw lines
    placed where the TOTAL goes (to inject hostile content)."""
    if kind == "INVBANKTRAN":
        lines = ["<INVBANKTRAN>", "<STMTTRN>", "<TRNTYPE>CREDIT", f"<DTPOSTED>{dt}"]
        if total is not None:
            lines.append(f"<TRNAMT>{total}")
        if fitid is not None:
            lines.append(f"<FITID>{fitid}")
        lines += ["<NAME>Synthetic contribution"]
        if memo is not None:
            lines.append(f"<MEMO>{memo}")
        lines += ["</STMTTRN>", "<SUBACCTFUND>CASH", "</INVBANKTRAN>"]
        return lines
    inner = ["<INVTRAN>"]
    if fitid is not None:
        inner.append(f"<FITID>{fitid}")
    if dt is not None:
        inner.append(f"<DTTRADE>{dt}")
    if memo is not None:
        inner.append(f"<MEMO>{memo}")
    inner.append("</INVTRAN>")
    if secid is not None:
        inner += ["<SECID>", f"<UNIQUEID>{secid}", "<UNIQUEIDTYPE>CUSIP", "</SECID>"]
    if incometype is not None:
        inner.append(f"<INCOMETYPE>{incometype}")
    if units is not None:
        inner.append(f"<UNITS>{units}")
    if price is not None:
        inner.append(f"<UNITPRICE>{price}")
    if total is not None:
        inner.append(f"<TOTAL>{total}")
    inner += list(extra or [])
    inner += ["<SUBACCTSEC>CASH", "<SUBACCTFUND>CASH"]
    if kind.startswith("BUY"):
        return [f"<{kind}>", "<INVBUY>", *inner, "</INVBUY>", "<BUYTYPE>BUY", f"</{kind}>"]
    if kind.startswith("SELL"):
        return [f"<{kind}>", "<INVSELL>", *inner, "</INVSELL>", "<SELLTYPE>SELL", f"</{kind}>"]
    return [f"<{kind}>", *inner, f"</{kind}>"]


def build_inv_ofx(entries, *, acctid=FAKE_INV_ACCTID, brokerid=FAKE_BROKERID, currency="USD",
                  dtasof="20260131", availcash="25.00", positions=("1000.00", "500.50"),
                  seclist=SECLIST, start="20260101", end="20260131", header=None,
                  unit_prices=None):
    """OFX 1.x SGML text for one investment statement. ``entries`` are :func:`inv_entry`
    line lists; ``positions`` are MKTVAL texts (None: no INVPOSLIST), position n referring to
    ``SECLIST[n % 2]``; ``unit_prices`` their UNITPRICE texts (default ``1.00`` each);
    ``availcash`` None drops INVBAL; ``seclist`` (uniqueid, name, ticker) triples or
    (uniqueid, name, ticker, asset_class) 4-tuples, a non-None asset class giving the MFINFO
    an MFASSETCLASS with one 100% PORTION of it (None: no SECLIST)."""
    lines = header if header is not None else [
        "OFXHEADER:100", "DATA:OFXSGML", "VERSION:102", "SECURITY:NONE", "ENCODING:USASCII",
        "CHARSET:1252", "COMPRESSION:NONE", "OLDFILEUID:NONE", "NEWFILEUID:NONE", "",
    ]
    lines = list(lines) + ["<OFX>", "<INVSTMTMSGSRSV1>", "<INVSTMTTRNRS>", "<TRNUID>1",
                           "<INVSTMTRS>"]
    if dtasof is not None:
        lines.append(f"<DTASOF>{dtasof}")
    lines.append(f"<CURDEF>{currency}")
    lines += ["<INVACCTFROM>", f"<BROKERID>{brokerid}"]
    if acctid is not None:
        lines.append(f"<ACCTID>{acctid}")
    lines += ["</INVACCTFROM>", "<INVTRANLIST>", f"<DTSTART>{start}", f"<DTEND>{end}"]
    for entry in entries:
        lines += entry
    lines.append("</INVTRANLIST>")
    if positions is not None:
        lines.append("<INVPOSLIST>")
        for n, mktval in enumerate(positions):
            price = unit_prices[n] if unit_prices is not None else "1.00"
            lines += ["<POSMF>", "<INVPOS>", "<SECID>",
                      f"<UNIQUEID>{SECLIST[n % len(SECLIST)][0]}", "<UNIQUEIDTYPE>CUSIP",
                      "</SECID>", "<HELDINACCT>CASH", "<POSTYPE>LONG", "<UNITS>10",
                      f"<UNITPRICE>{price}", f"<MKTVAL>{mktval}", "<DTPRICEASOF>20260131",
                      "</INVPOS>", "</POSMF>"]
        lines.append("</INVPOSLIST>")
    if availcash is not None:
        lines += ["<INVBAL>", f"<AVAILCASH>{availcash}", "<MARGINBALANCE>0",
                  "<SHORTBALANCE>0", "</INVBAL>"]
    lines += ["</INVSTMTRS>", "</INVSTMTTRNRS>", "</INVSTMTMSGSRSV1>"]
    if seclist is not None:
        lines += ["<SECLISTMSGSRSV1>", "<SECLIST>"]
        for uid, name, ticker, *rest in seclist:
            asset_class = rest[0] if rest else None
            lines += ["<MFINFO>", "<SECINFO>", "<SECID>", f"<UNIQUEID>{uid}",
                      "<UNIQUEIDTYPE>CUSIP", "</SECID>", f"<SECNAME>{name}"]
            if ticker is not None:
                lines.append(f"<TICKER>{ticker}")
            lines.append("</SECINFO>")
            if asset_class is not None:
                lines += ["<MFASSETCLASS>", "<PORTION>", f"<ASSETCLASS>{asset_class}",
                          "<PERCENT>100", "</PORTION>", "</MFASSETCLASS>"]
            lines.append("</MFINFO>")
        lines += ["</SECLIST>", "</SECLISTMSGSRSV1>"]
    lines += ["</OFX>", ""]
    return "\n".join(lines)


@pytest.fixture()
def write_ofx(tmp_path):
    """Write OFX text (cp1252) to tmp_path/<name>; returns the path."""
    def write(name, text, encoding="cp1252"):
        path = tmp_path / name
        path.write_bytes(text.encode(encoding))
        return path
    return write


@pytest.fixture()
def write_csv(tmp_path):
    """Write CSV text to tmp_path/<name> (bytes as given, no newline translation)."""
    def write(name, text, encoding="utf-8"):
        path = tmp_path / name
        path.write_bytes(text.encode(encoding))
        return path
    return write

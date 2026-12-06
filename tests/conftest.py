"""Shared test fixtures.

Every test runs with ``PF_DB`` / ``PF_CONFIG`` / ``PF_BACKUP_DIR`` / ``PF_INBOX_DIR`` /
``PF_DOCUMENTS_DIR`` / ``PF_PLAYBOOKS_DIR`` / ``PF_RULES_FILE`` / ``PF_PROFILES_FILE`` unset
and the working directory set to a fresh temp dir, so neither the developer's environment nor
a real ``./config.toml`` can leak into resolution - and no test can touch a real database.
"""

from __future__ import annotations

import pytest

from personalfinance import db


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

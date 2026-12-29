"""The import engine (personalfinance.importer) and ledger queries, on synthetic statements."""

import hashlib
import hmac
import json
import os
import shutil
import stat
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

from personalfinance import accounts, categories, db, importer, ledger, ofx

FIXTURES = Path(__file__).resolve().parent / "fixtures"
TABLES = ("account", "import_batch", "txn", "external_ref")


@pytest.fixture()
def fx(tmp_path):
    """Copy a fixture into tmp_path (so names and paths are the test's own)."""
    def copy(name, as_name=None):
        dst = tmp_path / (as_name or name)
        shutil.copyfile(FIXTURES / name, dst)
        return dst
    return copy


@pytest.fixture()
def books(conn):
    accounts.add_account(conn, name="Checking", type="checking")
    accounts.add_account(conn, name="Savings", type="savings")
    accounts.add_account(conn, name="Card", type="credit_card")
    accounts.add_account(conn, name="Euro", type="checking", currency="EUR")
    return conn


def key_path(conn):
    """The key file beside the connection's database file."""
    return importer.key_path_for(conn.execute("PRAGMA database_list").fetchone()["file"])


def imp(conn, path, **kwargs):
    """import_ofx with the key file beside the database, as the CLI and MCP pass it."""
    return importer.import_ofx(conn, path, key_path=key_path(conn), **kwargs)


def counts(conn):
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES}


def all_text(conn):
    """Every value in every core table, as one string (for leak checks)."""
    parts = []
    for table in db.CORE_TABLES:
        for row in conn.execute(f"SELECT * FROM {table}"):
            parts.extend(str(v) for v in tuple(row))
    return "\n".join(parts)


def txns(conn, account="Checking"):
    return conn.execute(
        "SELECT t.posted_on, t.amount_minor, t.currency, t.payee, t.description, t.dedup_key "
        "FROM txn t JOIN account a USING (account_id) WHERE a.name = ? ORDER BY t.txn_id",
        (account,),
    ).fetchall()


def fingerprints(conn, account):
    return [r[0] for r in conn.execute(
        "SELECT r.ref_value FROM external_ref r JOIN account a ON a.account_id = r.entity_id "
        "WHERE r.entity_type = 'account' AND r.system = 'ofx' "
        "AND r.ref_kind = 'acct_fingerprint' AND a.name = ? ORDER BY r.external_ref_id",
        (account,),
    )]


def refused(conn, fn, match):
    """Assert ``fn`` raises ValueError matching ``match`` and changes no row count."""
    before = counts(conn)
    with pytest.raises(ValueError, match=match) as info:
        fn()
    assert counts(conn) == before
    assert not conn.in_transaction
    return str(info.value)


# --- happy paths and signs ----------------------------------------------------------------

def test_bank_statement_end_to_end(books, fx):
    path = fx("bank_v1_cp1252.ofx")
    result = imp(books, path, account="Checking")
    assert result["status"] == "imported"
    assert result["counts"] == {"new": 3, "duplicate": 0, "conflict": 0}
    assert result["format"] == "ofx" and result["original_filename"] == "bank_v1_cp1252.ofx"
    assert result["source_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert result["date_range"] == {"start": "2026-01-01", "end": "2026-01-31"}
    assert result["ledger_balance"] == {"amount_minor": 245725, "as_of": "2026-01-31"}
    assert (result["first_posted_on"], result["last_posted_on"]) == ("2026-01-05", "2026-01-15")
    assert result["binding"] == "new" and result["account_tail"] == "****7890"
    # OFX sign already matches the schema: negative = money out of the account.
    assert [tuple(r) for r in txns(books)] == [
        ("2026-01-05", -4250, "USD", "Caf\u00e9 Imaginaire", "Card purchase & tip",
         "ofx:SYN-B-0001"),
        ("2026-01-10", 150000, "USD", "Acme Widgets Payroll", "Direct deposit",
         "ofx:SYN-B-0002"),
        ("2026-01-15", -75, "USD", "Monthly service fee", None, "ofx:SYN-B-0003"),
    ]
    batch = books.execute("SELECT * FROM import_batch").fetchone()
    assert (batch["format"], batch["original_filename"], batch["source_sha256"]) == (
        "ofx", "bank_v1_cp1252.ofx", result["source_sha256"])
    assert result["import_batch_id"] == batch["import_batch_id"]
    assert {r[0] for r in books.execute("SELECT import_batch_id FROM txn")} == {
        batch["import_batch_id"]}


def test_credit_card_statement_signs(books, fx):
    result = imp(books, fx("card_v1.qfx"), account="Card")
    assert result["format"] == "qfx" and result["counts"]["new"] == 3
    # On a card, a charge is money out (negative), a payment is money in (positive).
    assert [(r["amount_minor"], r["payee"]) for r in txns(books, "Card")] == [
        (-2345, "Bookshop on Nowhere Lane"), (50000, "Payment - thank you"),
        (-799, "Streaming Example Svc")]
    assert result["ledger_balance"] == {"amount_minor": -46856, "as_of": "2026-03-31"}


def test_bank_statement_into_savings_is_fine(books, write_ofx):
    path = write_ofx("s.ofx", build_ofx([txn("S1", amt="10.00")]))
    assert imp(books, path, account="Savings")["counts"]["new"] == 1


def test_format_from_extension_and_base_name_only(books, write_ofx, tmp_path):
    sub = tmp_path / "deep" / "dir"
    sub.mkdir(parents=True)
    path = sub / "Statement.QFX"
    path.write_bytes(build_ofx([txn("F1")]).encode("cp1252"))
    result = imp(books, path, account="Checking")
    assert result["format"] == "qfx"
    row = books.execute("SELECT format, original_filename FROM import_batch").fetchone()
    assert tuple(row) == ("qfx", "Statement.QFX")
    other = write_ofx("export.txt", build_ofx([txn("F2")], balance="1.00"))
    assert imp(books, other, account="Checking")["format"] == "ofx"


def test_blank_name_and_memo_stored_as_null(books, write_ofx):
    path = write_ofx("b.ofx", build_ofx([txn("N1", name="   ", memo="  ")]))
    imp(books, path, account="Checking")
    assert tuple(txns(books)[0])[3:5] == (None, None)


def test_statement_with_no_transactions_records_the_batch(books, write_ofx):
    result = imp(books, write_ofx("e.ofx", build_ofx([])), account="Checking")
    assert result["status"] == "imported" and result["counts"]["new"] == 0
    assert result["first_posted_on"] is None
    assert counts(books)["import_batch"] == 1


# --- idempotency and dedup ------------------------------------------------------------------

def test_same_file_twice_is_already_imported(books, fx):
    path = fx("bank_v1_cp1252.ofx")
    first = imp(books, path, account="Checking")
    before = counts(books)
    again = imp(books, path, account="Checking")
    assert again["status"] == "already_imported"
    assert again["import_batch_id"] == first["import_batch_id"]
    assert again["counts"] == {"new": 0, "duplicate": 0, "conflict": 0}
    assert counts(books) == before


def test_overlapping_file_inserts_only_new_rows(books, fx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    result = imp(books, fx("bank_v1_overlap.ofx"), account="Checking")
    assert result["counts"] == {"new": 2, "duplicate": 2, "conflict": 0}
    assert len(txns(books)) == 5
    assert counts(books)["import_batch"] == 2


def test_duplicate_rows_are_listed_with_the_matched_txn(books, fx):
    """#93: every row counted ``duplicate`` is listed; ``counts`` keep their keys."""
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    stored = {(r["posted_on"], r["amount_minor"]): r["txn_id"] for r in books.execute(
        "SELECT txn_id, posted_on, amount_minor FROM txn")}
    result = imp(books, fx("bank_v1_overlap.ofx"), account="Checking")
    assert result["counts"] == {"new": 2, "duplicate": 2, "conflict": 0}
    assert len(result["duplicates"]) == 2
    for d in result["duplicates"]:
        assert set(d) == {"ordinal", "posted_on", "amount_minor", "description", "txn_id"}
        assert stored[(d["posted_on"], d["amount_minor"])] == d["txn_id"]
    assert result["added"] == []


def test_all_duplicate_file_still_records_its_batch(books, fx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    result = imp(books, fx("bank_v2_utf8.ofx"), account="Checking")
    assert result["status"] == "imported"
    assert result["counts"] == {"new": 0, "duplicate": 3, "conflict": 0}
    assert counts(books)["import_batch"] == 2
    again = imp(books, fx("bank_v2_utf8.ofx"), account="Checking")
    assert again["status"] == "already_imported"


def test_conflict_is_reported_and_never_overwritten(books, write_ofx):
    imp(books, write_ofx("a.ofx", build_ofx(
        [txn("C1", amt="-10.00", dt="20260105"), txn("C2", amt="-20.00", dt="20260106")])),
        account="Checking")
    original = [tuple(r) for r in txns(books)]
    result = imp(books, write_ofx("b.ofx", build_ofx(
        [txn("C1", amt="-10.01", dt="20260105"), txn("C2", amt="-20.00", dt="20260107"),
         txn("C3", amt="-5.00")], balance="2.00")), account="Checking")
    assert result["counts"] == {"new": 1, "duplicate": 0, "conflict": 2}
    c1, c2 = result["conflicts"]
    assert c1["ordinal"] == 1 and c1["txn_id"] == 1
    assert c1["existing"] == {"posted_on": "2026-01-05", "amount_minor": -1000}
    assert c1["incoming"] == {"posted_on": "2026-01-05", "amount_minor": -1001}
    assert c2["existing"]["posted_on"] == "2026-01-06"
    assert c2["incoming"]["posted_on"] == "2026-01-07"
    assert [tuple(r) for r in txns(books)][:2] == original


def test_duplicate_fitid_inside_a_file_refused_atomically(books, write_ofx):
    path = write_ofx("d.ofx", build_ofx(
        [txn("D1", amt="-1.00"), txn("D2"), txn("D1", amt="-99.99"), txn("D3")]))
    msg = refused(books, lambda: imp(books, path, account="Checking"),
                  "1 FITID")
    assert "transactions 1, 3" in msg
    assert "99.99" not in msg and "D1" not in msg  # neither amounts nor the FITID itself
    assert fingerprints(books, "Checking") == []


# --- guards ---------------------------------------------------------------------------------

def test_unknown_account_refused_with_hint(books, fx):
    path = fx("bank_v1_cp1252.ofx")
    refused(books, lambda: imp(books, path, account="Nope"),
            "no account named 'Nope'.*pf account add")


def test_currency_mismatch_refused(books, fx):
    path = fx("bank_v1_cp1252.ofx")
    refused(books, lambda: imp(books, path, account="Euro"),
            r"currency USD does not match account 'Euro' \(EUR\)")


def test_card_statement_into_bank_account_refused(books, fx):
    path = fx("card_v1.qfx")
    refused(books, lambda: imp(books, path, account="Checking"),
            "credit card statement.*checking account")


def test_bank_statement_into_card_account_refused(books, fx):
    path = fx("bank_v1_cp1252.ofx")
    refused(books, lambda: imp(books, path, account="Card"),
            "bank statement.*credit_card account")


def test_multiple_statements_refused_with_masked_tails(books, write_ofx):
    path = write_ofx("m.ofx", build_ofx([txn("M1")], extra_statements=1))
    msg = refused(books, lambda: imp(books, path, account="Checking"),
                  "2 statements")
    assert "1: bank ****7890" in msg and "2: bank ****8901" in msg
    assert FAKE_ACCTID not in msg


def test_late_invalid_amount_writes_nothing(books, write_ofx):
    path = write_ofx("late.ofx", build_ofx(
        [txn("L1"), txn("L2"), txn("L3", amt="12.345")]))
    refused(books, lambda: imp(books, path, account="Checking"),
            "transaction 3: TRNAMT.*refusing to round")
    assert fingerprints(books, "Checking") == []


def test_database_failure_mid_import_rolls_back_everything(books, write_ofx):
    books.execute(
        "CREATE TEMP TRIGGER boom BEFORE INSERT ON txn WHEN NEW.dedup_key = 'ofx:X3' "
        "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"
    )
    path = write_ofx("x.ofx", build_ofx([txn("X1"), txn("X2"), txn("X3"), txn("X4")]))
    before = counts(books)
    with pytest.raises(Exception, match="synthetic failure"):
        imp(books, path, account="Checking")
    assert counts(books) == before and not books.in_transaction
    assert fingerprints(books, "Checking") == []


def test_open_transaction_refused(books, fx):
    books.execute("INSERT INTO institution (name, created_at) VALUES ('X', 'now')")
    assert books.in_transaction
    with pytest.raises(db.DbError, match="open transaction"):
        imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    books.rollback()


def test_missing_and_non_regular_files(books, tmp_path):
    with pytest.raises(ValueError, match="file not found"):
        imp(books, tmp_path / "nope.ofx", account="Checking")
    with pytest.raises(ValueError, match="not a regular file"):
        imp(books, tmp_path, account="Checking")


def test_oversized_file_refused_before_reading(books, write_ofx, monkeypatch):
    path = write_ofx("big.ofx", build_ofx([txn("B1")]))
    monkeypatch.setattr(ofx, "MAX_FILE_BYTES", 100)
    refused(books, lambda: imp(books, path, account="Checking"), "larger than")


def test_non_ofx_file_refused(books, tmp_path):
    path = tmp_path / "statement.ofx"
    path.write_text("Date,Amount\n2026-01-01,1.00\n", encoding="utf-8")
    refused(books, lambda: imp(books, path, account="Checking"),
            "not an OFX file")


def test_investment_file_refused_into_checking(books, write_ofx):
    path = write_ofx("inv.ofx", build_inv_ofx([inv_entry("INCOME", "I1", "1.00")]))
    msg = refused(books, lambda: imp(books, path, account="Checking"),
                  r"this is an investment statement \(\*\*\*\*3210\) but account 'Checking' "
                  r"is a checking account - nothing imported")
    assert FAKE_INV_ACCTID not in msg


# --- account binding ------------------------------------------------------------------------

def test_first_import_binds_by_keyed_fingerprint_without_storing_the_number(books, fx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    key = importer.load_key(key_path(books))
    expected = hmac.new(key, f"{FAKE_BANKID}|{FAKE_ACCTID}".encode(), hashlib.sha256).hexdigest()
    assert fingerprints(books, "Checking") == [expected]
    assert importer.account_fingerprint(key, FAKE_BANKID, FAKE_ACCTID) == expected
    # Not the plain (brute-forceable) sha256 of the identifiers.
    assert expected != hashlib.sha256(f"{FAKE_BANKID}|{FAKE_ACCTID}".encode()).hexdigest()
    assert importer.account_fingerprint(key, None, FAKE_CARD) == hmac.new(
        key, f"|{FAKE_CARD}".encode(), hashlib.sha256).hexdigest()
    dump = all_text(books)
    assert FAKE_ACCTID not in dump and FAKE_BANKID not in dump
    assert key.hex() not in dump.lower()


def test_different_acctid_into_bound_account_refused(books, fx, write_ofx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    other = write_ofx("other.ofx", build_ofx([txn("O1")], acctid="00005555666677"))
    msg = refused(books, lambda: imp(books, other, account="Checking"),
                  "bound to a different statement account.*--rebind-account")
    assert "****6677" in msg and "00005555666677" not in msg


def test_different_bankid_counts_as_a_different_account(books, fx, write_ofx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    other = write_ofx("other.ofx", build_ofx([txn("O1")], bankid="999000002"))
    refused(books, lambda: imp(books, other, account="Checking"),
            "bound to a different")


def test_same_fingerprint_into_another_account_refused(books, fx, write_ofx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    newer = write_ofx("newer.ofx", build_ofx([txn("N1")]))
    msg = refused(books, lambda: imp(books, newer, account="Savings"),
                  "belongs to account 'Checking', not 'Savings'")
    assert FAKE_ACCTID not in msg
    # --rebind-account never moves a fingerprint between accounts.
    refused(books, lambda: imp(books, newer, account="Savings", rebind_account=True),
            "belongs to account 'Checking'")


def test_rebind_account_adds_the_new_fingerprint(books, fx, write_ofx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    other = write_ofx("reissued.ofx", build_ofx([txn("R1")], acctid="00005555666677"))
    result = imp(books, other, account="Checking", rebind_account=True)
    assert result["binding"] == "added" and result["counts"]["new"] == 1
    key = importer.load_key(key_path(books))
    assert fingerprints(books, "Checking") == [
        importer.account_fingerprint(key, FAKE_BANKID, FAKE_ACCTID),
        importer.account_fingerprint(key, FAKE_BANKID, "00005555666677"),
    ]
    # Both statement accounts are now accepted without the flag.
    later = write_ofx("later.ofx", build_ofx([txn("R2")], acctid="00005555666677",
                                             balance="3.00"))
    assert imp(books, later, account="Checking")["binding"] == "match"
    imp(books, fx("bank_v1_overlap.ofx"), account="Checking")


def test_rebind_on_an_unbound_account_is_a_plain_first_bind(books, fx):
    result = imp(books, fx("bank_v1_cp1252.ofx"), account="Checking", rebind_account=True)
    assert result["binding"] == "new"


# --- fingerprint key ------------------------------------------------------------------------

def test_key_created_on_first_real_import_and_reused(books, fx):
    path = key_path(books)
    assert not path.exists()
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    raw = path.read_bytes()
    key = importer.load_key(path)
    assert len(key) == importer.KEY_BYTES and raw.strip() == key.hex().encode()
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert imp(books, fx("bank_v1_overlap.ofx"), account="Checking")["binding"] == "match"
    imp(books, fx("card_v1.qfx"), account="Card")
    assert path.read_bytes() == raw


def test_dry_run_never_creates_the_key(books, fx):
    result = imp(books, fx("bank_v1_cp1252.ofx"), account="Checking", dry_run=True)
    assert result["binding"] == "new" and not key_path(books).exists()


def test_refused_import_into_bound_account_does_not_create_a_key(books, fx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    key_path(books).unlink()
    refused(books, lambda: imp(books, fx("bank_v1_overlap.ofx"), account="Checking"),
            "is missing although accounts are already bound")
    assert not key_path(books).exists()


def test_create_key_never_overwrites(tmp_path):
    path = tmp_path / importer.KEY_FILENAME
    first = importer.create_key(path)
    assert importer.create_key(path) == first  # the lost race re-reads the winner's key
    assert importer.load_key(path) == first


@pytest.mark.parametrize("content", [
    b"", b"abc", b"zz" * 32, b"00" * 31, b"00" * 33, b"\xff" * 64, b"00" * 32 + b" 00",
])
def test_malformed_key_file_refused_and_kept(books, fx, content):
    path = key_path(books)
    path.write_bytes(content)
    for dry_run in (True, False):
        with pytest.raises(importer.KeyFileError, match="malformed"):
            imp(books, fx("bank_v1_cp1252.ofx"), account="Checking", dry_run=dry_run)
    assert path.read_bytes() == content and counts(books)["txn"] == 0


def test_key_path_that_is_a_directory_refused(books, fx):
    key_path(books).mkdir()
    with pytest.raises(importer.KeyFileError, match="not a regular file"):
        imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")


def test_same_identifiers_under_different_keys_differ():
    one, two = os.urandom(32), os.urandom(32)
    assert importer.account_fingerprint(one, FAKE_BANKID, FAKE_ACCTID) != \
        importer.account_fingerprint(two, FAKE_BANKID, FAKE_ACCTID)
    with pytest.raises(importer.KeyFileError):
        importer.account_fingerprint(b"short", FAKE_BANKID, FAKE_ACCTID)


@pytest.mark.parametrize("loss", ["missing", "replaced"])
def test_lost_key_refuses_bound_accounts_until_rebind(books, fx, write_ofx, loss):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    old_key = key_path(books).read_bytes()
    key_path(books).unlink()
    if loss == "replaced":
        importer.create_key(key_path(books))
    overlap = fx("bank_v1_overlap.ofx")
    expected = ("is missing although accounts are already bound" if loss == "missing"
                else "bound to a different")
    for dry_run in (True, False):
        msg = refused(books, lambda d=dry_run: imp(books, overlap, account="Checking", dry_run=d),
                      expected)
        assert "personalfinance.key" in msg and "--rebind-account" in msg
        if loss == "replaced":
            assert "lost or replaced" in msg
    assert (loss == "replaced") == key_path(books).exists()
    result = imp(books, overlap, account="Checking", rebind_account=True)
    assert result["binding"] == "added" and result["counts"] == {
        "new": 2, "duplicate": 2, "conflict": 0}
    assert key_path(books).exists() and key_path(books).read_bytes() != old_key
    later = write_ofx("later.ofx", build_ofx([txn("L9")], balance="7.00"))
    assert imp(books, later, account="Checking")["binding"] == "match"


def test_key_never_appears_in_results_or_database(books, fx):
    results = [imp(books, fx("bank_v1_cp1252.ofx"), account="Checking"),
               imp(books, fx("card_v1.qfx"), account="Card", dry_run=True)]
    key_hex = importer.load_key(key_path(books)).hex()
    assert key_hex not in json.dumps(results).lower()
    assert key_hex not in all_text(books).lower()


# --- dry run --------------------------------------------------------------------------------

def test_dry_run_reports_but_writes_nothing(books, fx):
    path = fx("bank_v1_cp1252.ofx")
    before = counts(books)
    result = imp(books, path, account="Checking", dry_run=True)
    assert result["status"] == "dry_run" and result["import_batch_id"] is None
    assert result["counts"] == {"new": 3, "duplicate": 0, "conflict": 0}
    assert result["binding"] == "new"
    assert counts(books) == before and not books.in_transaction
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    assert books.execute("SELECT 1 FROM import_batch WHERE source_sha256 = ?",
                         (sha,)).fetchone() is None
    assert imp(books, path, account="Checking")["status"] == "imported"


def test_dry_run_reports_conflicts_and_duplicates(books, fx, write_ofx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    changed = write_ofx("c.ofx", build_ofx([txn("SYN-B-0001", amt="-42.51"),
                                            txn("SYN-B-0002", amt="1500.00", dt="20260110")]))
    result = imp(books, changed, account="Checking", dry_run=True)
    assert result["counts"] == {"new": 0, "duplicate": 1, "conflict": 1}


def test_results_never_contain_the_account_number(books, fx, write_ofx):
    results = [imp(books, fx("bank_v1_cp1252.ofx"), account="Checking"),
               imp(books, fx("card_v1.qfx"), account="Card", dry_run=True)]
    text = json.dumps(results)
    for secret in (FAKE_ACCTID, FAKE_BANKID, FAKE_CARD):
        assert secret not in text


# --- ledger queries -------------------------------------------------------------------------

def test_list_transactions_order_filters_and_paging(books, fx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    imp(books, fx("bank_v1_overlap.ofx"), account="Checking")
    imp(books, fx("card_v1.qfx"), account="Card")
    rows = ledger.list_transactions(books)
    assert [r["posted_on"] for r in rows] == sorted((r["posted_on"] for r in rows),
                                                   reverse=True)
    assert len(rows) == 8
    assert set(rows[0]) == {"txn_id", "account", "owner", "owner_overridden", "posted_on",
                            "amount_minor", "currency", "payee", "description", "category",
                            "category_source", "category_rule", "import_batch_id", "note",
                            "tags"}
    assert [r["account"] for r in ledger.list_transactions(books, account="Card")] == ["Card"] * 3
    window = ledger.list_transactions(books, since="2026-01-10", until="2026-02-03")
    assert [r["posted_on"] for r in window] == ["2026-02-03", "2026-01-15", "2026-01-10"]
    page = ledger.list_transactions(books, limit=2, offset=1)
    assert [r["txn_id"] for r in page] == [r["txn_id"] for r in rows[1:3]]


def test_list_transactions_same_day_is_stable_and_category_named(books, write_ofx):
    imp(books, write_ofx("s.ofx", build_ofx(
        [txn("S1", dt="20260105"), txn("S2", dt="20260105")])), account="Checking")
    books.execute("INSERT INTO category (name, kind) VALUES ('Groceries', 'expense')")
    books.execute("UPDATE txn SET category_id = 1, category_source = 'manual' WHERE txn_id = 1")
    books.commit()
    rows = ledger.list_transactions(books)
    assert [r["txn_id"] for r in rows] == [2, 1]
    assert rows[1]["category"] == "Groceries" and rows[0]["category"] is None
    assert rows[1]["category_source"] == "manual" and rows[1]["category_rule"] is None


@pytest.mark.parametrize("kwargs,match", [
    ({"since": "2026-02-30"}, "since"),
    ({"until": "26-01-01"}, "until"),
    ({"since": "2026-02-01", "until": "2026-01-01"}, "before"),
    ({"limit": 0}, "limit"),
    ({"limit": 1001}, "limit"),
    ({"limit": True}, "limit"),
    ({"offset": -1}, "offset"),
    ({"account": "Nope"}, "no account named"),
])
def test_list_transactions_validates(books, kwargs, match):
    with pytest.raises(ValueError, match=match):
        ledger.list_transactions(books, **kwargs)


def test_list_import_batches(books, fx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    imp(books, fx("bank_v2_utf8.ofx"), account="Checking")
    imp(books, fx("card_v1.qfx"), account="Card")
    batches = ledger.list_import_batches(books)
    assert [(b["import_batch_id"], b["txn_count"], b["accounts"]) for b in batches] == [
        (3, 3, ["Card"]), (2, 0, []), (1, 3, ["Checking"])]
    assert batches[0]["format"] == "qfx" and batches[0]["original_filename"] == "card_v1.qfx"


def test_lost_key_cannot_bypass_the_cross_account_guard(books, fx, write_ofx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    key_path(books).unlink()
    # Checking's statement account into the unbound Savings account: refused, dry or real.
    same = write_ofx("same.ofx", build_ofx([txn("G1")]))
    for dry_run in (True, False):
        refused(books, lambda d=dry_run: imp(books, same, account="Savings", dry_run=d),
                "is missing although accounts are already bound")
    assert not key_path(books).exists()
    # Even a card statement into the unbound Card account waits for the key or a rebind.
    refused(books, lambda: imp(books, fx("card_v1.qfx"), account="Card"),
            "is missing although accounts are already bound")
    result = imp(books, fx("card_v1.qfx"), account="Card", rebind_account=True)
    assert result["binding"] == "new" and key_path(books).exists()


def test_restored_key_file_makes_bindings_match_again(books, fx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    saved = key_path(books).read_bytes()
    key_path(books).unlink()
    refused(books, lambda: imp(books, fx("bank_v1_overlap.ofx"), account="Checking"),
            "missing")
    key_path(books).write_bytes(saved)  # the owner's copy
    assert imp(books, fx("bank_v1_overlap.ofx"), account="Checking")["binding"] == "match"


# --- already_imported reports where the batch went --------------------------------------------

def test_already_imported_reports_batch_accounts(books, fx, write_ofx):
    path = fx("bank_v1_cp1252.ofx")
    first = imp(books, path, account="Checking")
    assert first["batch_accounts"] == ["Checking"] and first["account_matches"] is True
    same = imp(books, path, account="Checking")
    assert same["status"] == "already_imported"
    assert same["batch_accounts"] == ["Checking"] and same["account_matches"] is True
    other = imp(books, path, account="Savings")
    assert other["status"] == "already_imported" and other["account"] == "Savings"
    assert other["batch_accounts"] == ["Checking"] and other["account_matches"] is False
    # An all-duplicate batch records no account: unknown, not a match.
    dupes = imp(books, fx("bank_v2_utf8.ofx"), account="Checking")
    assert dupes["batch_accounts"] == [] and dupes["account_matches"] is True
    again = imp(books, fx("bank_v2_utf8.ofx"), account="Savings")
    assert again["batch_accounts"] == [] and again["account_matches"] is None
    dry = imp(books, write_ofx("d.ofx", build_ofx([txn("DR1")])), account="Checking",
              dry_run=True)
    assert dry["batch_accounts"] == ["Checking"] and dry["account_matches"] is True
    assert not books.execute("SELECT 1 FROM txn WHERE dedup_key = 'ofx:DR1'").fetchone()


def test_file_identity_stays_the_hash_alone(books, fx):
    """#58: only an extraction is keyed by (hash, account); an OFX file is one batch whatever
    account it is offered to, and the batch records the account it went into."""
    path = fx("bank_v1_cp1252.ofx")
    first = imp(books, path, account="Checking")
    before = counts(books)
    other = imp(books, path, account="Savings")
    assert other["status"] == "already_imported"
    assert other["import_batch_id"] == first["import_batch_id"]
    assert other["account_matches"] is False
    assert counts(books) == before
    assert books.execute("SELECT a.name FROM import_batch b JOIN account a "
                         "ON a.account_id = b.account_id").fetchone()[0] == "Checking"


def test_original_filename_is_sanitised(books, tmp_path):
    path = tmp_path / "stmt\u202egpj.ofx"
    path.write_bytes(build_ofx([txn("Q1")]).encode("cp1252"))
    result = imp(books, path, account="Checking")
    assert result["original_filename"] == "stmt gpj.ofx"
    row = books.execute("SELECT original_filename FROM import_batch").fetchone()
    assert row[0] == "stmt gpj.ofx"


# --- institution change: rebind notes and the overlap report (#22) ---------------------------
# Invented throughout: EXAMPLEBANK (bank_v1_*) moves the account to NEWEXAMPLEBANK
# (bank_v2_newplatform.ofx: another BANKID/ACCTID and another FITID scheme, NP-...).

NEW_PLATFORM_ACCTID = "00009999000011"


def rebind_rows(conn):
    return conn.execute("SELECT COUNT(*) FROM account_rebind").fetchone()[0]


def test_rebind_with_a_note_records_it_and_keeps_the_old_binding(books, fx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    result = imp(books, fx("bank_v2_newplatform.ofx"), account="Checking", rebind_account=True,
                 rebind_label="moved to the new platform", rebind_from="2026-01-08")
    assert result["binding"] == "added"
    assert result["rebind_note"] == {"label": "moved to the new platform",
                                     "effective_from": "2026-01-08"}
    row = books.execute(
        "SELECT r.label, r.effective_from, e.ref_value FROM account_rebind r "
        "JOIN external_ref e USING (external_ref_id)").fetchone()
    assert (row["label"], row["effective_from"]) == ("moved to the new platform", "2026-01-08")
    assert row["ref_value"] == fingerprints(books, "Checking")[1]
    history = importer.binding_history(books, account="Checking")
    assert [(h["kind"], h["label"], h["effective_from"]) for h in history] == [
        ("first", None, None), ("rebind", "moved to the new platform", "2026-01-08")]
    assert all(h["bound_at"] for h in history)
    assert NEW_PLATFORM_ACCTID not in json.dumps(history)
    assert fingerprints(books, "Checking")[0] not in json.dumps(history)


def test_after_a_rebind_old_and_new_platform_files_both_match(books, fx, write_ofx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    imp(books, fx("bank_v2_newplatform.ofx"), account="Checking", rebind_account=True,
        rebind_label="platform change")
    old = imp(books, fx("bank_v1_overlap.ofx"), account="Checking")
    new = imp(books, write_ofx("np2.ofx", build_ofx(
        [txn("NP-000201", dt="20260301", amt="-3.00")], bankid="999000077",
        acctid=NEW_PLATFORM_ACCTID)), account="Checking")
    assert old["binding"] == "match" and new["binding"] == "match"
    assert len(fingerprints(books, "Checking")) == 2


def test_rebind_without_a_note_keeps_todays_behavior(books, fx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    result = imp(books, fx("bank_v2_newplatform.ofx"), account="Checking", rebind_account=True)
    assert result["binding"] == "added" and result["rebind_note"] is None
    assert rebind_rows(books) == 0
    assert [h["kind"] for h in importer.binding_history(books, account="Checking")] == [
        "first", "rebind"]


@pytest.mark.parametrize("kwargs, match", [
    ({"rebind_label": "x"}, "need --rebind-account"),
    ({"rebind_from": "2026-01-08"}, "need --rebind-account"),
    ({"rebind_account": True, "rebind_label": "  "}, "rebind label must not be blank"),
    ({"rebind_account": True, "rebind_label": "a\u202eb"}, "rebind label must not contain"),
    ({"rebind_account": True, "rebind_from": "2026-1-8"}, "--rebind-from date must be a real"),
    ({"rebind_account": True, "rebind_from": "2999-01-01"}, "is in the future"),
])
def test_bad_rebind_notes_are_refused(books, fx, kwargs, match):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    refused(books, lambda: imp(books, fx("bank_v2_newplatform.ofx"), account="Checking",
                               **kwargs), match)
    assert rebind_rows(books) == 0


def test_a_note_on_a_match_or_first_binding_is_refused(books, fx):
    refused(books, lambda: imp(books, fx("bank_v1_cp1252.ofx"), account="Checking",
                               rebind_account=True, rebind_label="first"),
            "first binding, nothing to annotate")
    assert fingerprints(books, "Checking") == []
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    refused(books, lambda: imp(books, fx("bank_v1_overlap.ofx"), account="Checking",
                               rebind_account=True, rebind_from="2026-01-08"),
            "already bound to this account")
    assert rebind_rows(books) == 0


def test_overlapping_exports_with_other_fitids_are_reported(books, fx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    existing = {(r["posted_on"], r["amount_minor"]): r["txn_id"] for r in books.execute(
        "SELECT txn_id, posted_on, amount_minor FROM txn")}
    path = fx("bank_v2_newplatform.ofx")
    dry = imp(books, path, account="Checking", rebind_account=True, dry_run=True)
    before = counts(books)
    result = imp(books, path, account="Checking", rebind_account=True)
    for r in (dry, result):
        assert r["counts"] == {"new": 3, "duplicate": 0, "conflict": 0}
        assert r["possible_duplicates"] == [
            {"ordinal": 1, "posted_on": "2026-01-10", "amount_minor": 150000,
             "txn_ids": [existing[("2026-01-10", 150000)]]},
            {"ordinal": 2, "posted_on": "2026-01-15", "amount_minor": -75,
             "txn_ids": [existing[("2026-01-15", -75)]]},
        ]
        assert len(r["warnings"]) == 2
        assert "2 new transaction(s) match existing rows" in r["warnings"][0]
        assert "(2026-01-10 to 2026-01-15)" in r["warnings"][0]
    assert "would be imported" in dry["warnings"][0]
    assert "they were imported" in result["warnings"][0]
    assert counts(books)["txn"] == before["txn"] + 3  # nothing dropped or merged


def test_identical_fitids_still_dedup_without_a_possible_duplicate(books, fx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    imp(books, fx("bank_v2_newplatform.ofx"), account="Checking", rebind_account=True)
    result = imp(books, fx("bank_v1_overlap.ofx"), account="Checking")
    assert result["counts"] == {"new": 2, "duplicate": 2, "conflict": 0}
    assert result["possible_duplicates"] == [] and result["warnings"] == [
        "statement balance 2379.05 USD for 2026-01-31 differs from the stored statement "
        "balance 2457.25 USD - the stored value is kept"]


def test_single_fingerprint_account_never_runs_the_overlap_check(books, fx, write_ofx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    same_day = write_ofx("same.ofx", build_ofx([txn("OTHER-1", dt="20260110", amt="1500.00")],
                                                 balance=None))
    result = imp(books, same_day, account="Checking")
    assert result["counts"]["new"] == 1
    assert result["possible_duplicates"] == [] and result["warnings"] == []


def test_same_day_same_amount_rows_in_one_file_do_not_flag_each_other(books, fx, write_ofx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    twins = write_ofx("twins.ofx", build_ofx(
        [txn("NP-1", dt="20260301", amt="-5.00"), txn("NP-2", dt="20260301", amt="-5.00")],
        bankid="999000077", acctid=NEW_PLATFORM_ACCTID))
    result = imp(books, twins, account="Checking", rebind_account=True)
    assert result["counts"]["new"] == 2 and result["possible_duplicates"] == []


def test_cross_account_guard_still_refuses_with_a_note(books, fx):
    imp(books, fx("bank_v1_cp1252.ofx"), account="Checking")
    refused(books, lambda: imp(books, fx("bank_v1_overlap.ofx"), account="Savings",
                               rebind_account=True, rebind_label="moved"),
            "belongs to account 'Checking'")
    assert rebind_rows(books) == 0


def test_binding_history_validates(books, fx):
    assert importer.binding_history(books, account="Checking") == []
    with pytest.raises(ValueError, match="no account named 'Nope'"):
        importer.binding_history(books, account="Nope")


# --- investment statements (#42) ------------------------------------------------------------

INV_TABLES = ("txn", "txn_investment", "balance_snapshot", "import_batch", "external_ref")


@pytest.fixture()
def inv_books(books):
    accounts.add_account(books, name="Brokerage", type="investment")
    accounts.add_account(books, name="Pension", type="retirement")
    accounts.add_account(books, name="Misc", type="other")
    return books


def inv_counts(conn):
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in INV_TABLES}


def inv_refused(conn, fn, match):
    before = inv_counts(conn)
    with pytest.raises(ValueError, match=match) as info:
        fn()
    assert inv_counts(conn) == before
    assert not conn.in_transaction
    return str(info.value)


def inv_rows(conn, account="Brokerage"):
    return [tuple(r) for r in conn.execute(
        "SELECT t.amount_minor, t.payee, t.description, t.dedup_key, v.action, v.internal, "
        "v.units_text, v.unit_price_text FROM txn t JOIN account a USING (account_id) "
        "LEFT JOIN txn_investment v ON v.txn_id = t.txn_id WHERE a.name = ? ORDER BY t.txn_id",
        (account,))]


FIXTURE_ROWS = [
    (50000, "Synthetic contribution", "From checking", "ofx:SYN-I-0001", "cash", 0, None, None),
    (-50000, "Synthetic Index Fund (SYNIX)", "BUYMF: Purchase", "ofx:SYN-I-0002", "buy", 1,
     "25.000", "20.00"),
    (1234, "Synthetic Bond Fund", "INCOME DIV: Quarterly dividend", "ofx:SYN-I-0003", "income",
     0, None, None),
    (1234, "Synthetic Index Fund (SYNIX)", "INCOME DIV (reinvested)", "ofx:SYN-I-0004#income",
     "income", 0, None, None),
    (-1234, "Synthetic Index Fund (SYNIX)", "REINVEST DIV", "ofx:SYN-I-0004", "reinvest", 1,
     "0.617", "20.00"),
    (-500, None, "INVEXPENSE: Account fee", "ofx:SYN-I-0005", "expense", 0, None, None),
]


def test_investment_statement_end_to_end(inv_books, fx):
    result = imp(inv_books, fx("invest_v2.qfx"), account="Brokerage")
    assert result["status"] == "imported" and result["format"] == "qfx"
    assert result["counts"] == {"new": 6, "duplicate": 0, "conflict": 0}
    assert result["binding"] == "new" and result["account_tail"] == "****3210"
    assert result["date_range"] == {"start": "2026-01-01", "end": "2026-01-31"}
    assert result["ledger_balance"] == {"amount_minor": 61968, "as_of": "2026-01-31"}
    assert result["balance_snapshot"]["status"] == "recorded"
    assert result["warnings"] == []
    assert inv_rows(inv_books) == FIXTURE_ROWS
    assert sum(r[0] for r in FIXTURE_ROWS) == 734  # the cash moved; AVAILCASH in the file
    assert [tuple(r) for r in inv_books.execute(
        "SELECT as_of, balance_minor, source, import_batch_id FROM balance_snapshot")] == [
        ("2026-01-31", 61968, "statement", result["import_batch_id"])]
    for row in inv_books.execute("SELECT * FROM txn"):
        assert isinstance(row["amount_minor"], int)
    dump = json.dumps(result) + all_text(inv_books)
    assert FAKE_INV_ACCTID not in dump and FAKE_BROKERID not in dump


def test_investment_statement_imports_into_a_retirement_account(inv_books, write_ofx):
    path = write_ofx("ret.ofx", build_inv_ofx([
        inv_entry("INVBANKTRAN", "C1", "200.00"),
        inv_entry("BUYMF", "B1", "-200.00", units="10", price="20"),
        inv_entry("SELLSTOCK", "S1", "50.00", units="1", price="50"),
        inv_entry("INVEXPENSE", "E1", "-1.50", secid=None)]))
    result = imp(inv_books, path, account="Pension")
    assert result["status"] == "imported" and result["counts"]["new"] == 4
    assert [(r[0], r[4], r[5]) for r in inv_rows(inv_books, "Pension")] == [
        (20000, "cash", 0), (-20000, "buy", 1), (5000, "sell", 1), (-150, "expense", 0)]


@pytest.mark.parametrize("account,kind", [("Checking", "checking"), ("Card", "credit_card"),
                                          ("Misc", "other"), ("Savings", "savings")])
def test_investment_statement_refused_into_other_account_types(inv_books, fx, account, kind):
    msg = inv_refused(inv_books, lambda: imp(inv_books, fx("invest_v2.qfx"), account=account),
                      rf"this is an investment statement \(\*\*\*\*3210\) but account "
                      rf"'{account}' is a {kind} account - nothing imported")
    assert FAKE_INV_ACCTID not in msg
    assert not key_path(inv_books).exists()


@pytest.mark.parametrize("account", ["Brokerage", "Pension"])
def test_bank_and_card_statements_refused_into_investment_accounts(inv_books, fx, account):
    inv_refused(inv_books, lambda: imp(inv_books, fx("bank_v1_cp1252.ofx"), account=account),
                rf"this is a bank statement \(\*\*\*\*7890\) but account '{account}' is a "
                r"(investment|retirement) account - nothing imported")
    inv_refused(inv_books, lambda: imp(inv_books, fx("card_v1.qfx"), account=account),
                rf"this is a credit card statement .* but account '{account}' is a "
                r"(investment|retirement) account - nothing imported")


def test_investment_currency_must_match(inv_books, write_ofx):
    path = write_ofx("eur.ofx", build_inv_ofx([inv_entry("INCOME", "I1", "1.00")],
                                              currency="EUR"))
    inv_refused(inv_books, lambda: imp(inv_books, path, account="Brokerage"),
                "statement currency EUR does not match account 'Brokerage'")


def test_reinvestment_is_two_rows_netting_to_zero_whatever_the_file_sign(inv_books, write_ofx):
    path = write_ofx("r.ofx", build_inv_ofx([
        inv_entry("REINVEST", "R1", "-12.34", incometype="DIV", units="1", price="12.34"),
        inv_entry("REINVEST", "R2", "7.00", incometype="CGLONG")]))
    imp(inv_books, path, account="Brokerage")
    rows = inv_rows(inv_books)
    assert [(r[0], r[2], r[3], r[4], r[5]) for r in rows] == [
        (1234, "INCOME DIV (reinvested)", "ofx:R1#income", "income", 0),
        (-1234, "REINVEST DIV", "ofx:R1", "reinvest", 1),
        (700, "INCOME CGLONG (reinvested)", "ofx:R2#income", "income", 0),
        (-700, "REINVEST CGLONG", "ofx:R2", "reinvest", 1)]
    assert sum(r[0] for r in rows) == 0


def test_investment_reimport_and_conflicts(inv_books, write_ofx):
    entries = [inv_entry("INCOME", "I1", "10.00", incometype="DIV"),
               inv_entry("REINVEST", "R1", "-5.00", incometype="DIV")]
    first = write_ofx("a.ofx", build_inv_ofx(entries))
    imp(inv_books, first, account="Brokerage")
    before = inv_rows(inv_books)
    assert imp(inv_books, first, account="Brokerage")["status"] == "already_imported"
    changed = write_ofx("b.ofx", build_inv_ofx(
        [inv_entry("INCOME", "I1", "11.00", incometype="DIV"),
         inv_entry("REINVEST", "R1", "-6.00", incometype="DIV")], availcash="1.00"))
    result = imp(inv_books, changed, account="Brokerage")
    assert result["counts"] == {"new": 0, "duplicate": 0, "conflict": 3}
    assert [c["ordinal"] for c in result["conflicts"]] == [1, 2, 2]
    assert inv_rows(inv_books) == before
    same = write_ofx("c.ofx", build_inv_ofx(entries, availcash="2.00", dtasof="20260201"))
    assert imp(inv_books, same, account="Brokerage")["counts"] == {
        "new": 0, "duplicate": 3, "conflict": 0}
    assert inv_books.execute("SELECT COUNT(*) FROM txn_investment").fetchone()[0] == 3


def test_investment_dry_run_writes_nothing(inv_books, fx):
    before = inv_counts(inv_books)
    result = imp(inv_books, fx("invest_v2.qfx"), account="Brokerage", dry_run=True)
    assert result["status"] == "dry_run" and result["counts"]["new"] == 6
    assert result["balance_snapshot"]["status"] == "recorded"
    assert inv_counts(inv_books) == before


def test_investment_snapshot_is_cash_plus_positions(inv_books, write_ofx):
    path = write_ofx("a.ofx", build_inv_ofx([], availcash="25.00",
                                            positions=("1000.00", "500.50")))
    result = imp(inv_books, path, account="Brokerage")
    assert result["ledger_balance"] == {"amount_minor": 152550, "as_of": "2026-01-31"}
    path = write_ofx("b.ofx", build_inv_ofx([], availcash=None, positions=("10.00",),
                                            dtasof="20260228"))
    assert imp(inv_books, path, account="Brokerage")["ledger_balance"] == {
        "amount_minor": 1000, "as_of": "2026-02-28"}
    path = write_ofx("c.ofx", build_inv_ofx([], availcash="3.00", positions=None,
                                            dtasof="20260331"))
    assert imp(inv_books, path, account="Brokerage")["ledger_balance"] == {
        "amount_minor": 300, "as_of": "2026-03-31"}
    assert [tuple(r) for r in inv_books.execute(
        "SELECT as_of, balance_minor FROM balance_snapshot ORDER BY as_of")] == [
        ("2026-01-31", 152550), ("2026-02-28", 1000), ("2026-03-31", 300)]


@pytest.mark.parametrize("kwargs,why", [
    (dict(availcash=None, positions=None), "no positions or cash balance"),
    (dict(dtasof=None), "no DTASOF"),
    (dict(positions=("10.005",)), "does not convert exactly"),
    (dict(availcash="1.001"), "does not convert exactly"),
])
def test_investment_without_a_usable_value_records_no_snapshot(inv_books, write_ofx, kwargs,
                                                                why):
    path = write_ofx("a.ofx", build_inv_ofx([inv_entry("INCOME", "I1", "1.00")], **kwargs))
    result = imp(inv_books, path, account="Brokerage")
    assert result["status"] == "imported" and result["counts"]["new"] == 1
    assert result["ledger_balance"] is None and result["balance_snapshot"] is None
    assert len(result["warnings"]) == 1
    assert "no balance snapshot recorded" in result["warnings"][0]
    assert why in result["warnings"][0]
    assert inv_books.execute("SELECT COUNT(*) FROM balance_snapshot").fetchone()[0] == 0


# --- cash counted twice: AVAILCASH also listed as a cash-fund position (#54) ------------------

MM_SECLIST = ((FAKE_CUSIP, "Synthetic Index Fund", "SYNIX", None),
              (FAKE_CUSIP2, "Synthetic Cash Fund", None, "MONEYMRKT"))
NO_CLASS_SECLIST = ((FAKE_CUSIP, "Synthetic Index Fund", "SYNIX", None),
                    (FAKE_CUSIP2, "Synthetic Cash Fund", None, None))


def cash_ofx(write_ofx, name="a.ofx", **kwargs):
    """Position 1: 1000.00 index fund; position 2: a 25.00 holding at the given price/class."""
    args = dict(availcash="25.00", positions=("1000.00", "25.00"), seclist=MM_SECLIST)
    args.update(kwargs)
    return write_ofx(name, build_inv_ofx([inv_entry("INCOME", "I1", "1.00")], **args))


def parts(cash, positions, total, rule, source="auto", fund=()):
    return {"cash_minor": cash, "positions_minor": positions, "total_minor": total,
            "cash_rule": rule, "cash_rule_source": source, "cash_fund_positions": list(fund)}


def test_cash_fund_position_equal_to_availcash_leaves_availcash_out(inv_books, write_ofx):
    result = imp(inv_books, cash_ofx(write_ofx), account="Brokerage")
    assert result["status"] == "imported"
    assert result["ledger_balance"] == {"amount_minor": 102500, "as_of": "2026-01-31"}
    assert result["balance_parts"] == parts(2500, 102500, 102500, "omitted", fund=[2])
    assert len(result["warnings"]) == 1 and "left out of the balance" in result["warnings"][0]
    assert "--avail-cash add" in result["warnings"][0]
    assert [tuple(r) for r in inv_books.execute(
        "SELECT as_of, balance_minor FROM balance_snapshot")] == [("2026-01-31", 102500)]


def test_real_uninvested_cash_is_still_added(inv_books, write_ofx):
    result = imp(inv_books, cash_ofx(write_ofx, availcash="40.00"), account="Brokerage")
    assert result["ledger_balance"]["amount_minor"] == 106500
    assert result["balance_parts"] == parts(4000, 102500, 106500, "added")
    assert result["warnings"] == []


def test_zero_or_absent_availcash_is_unchanged(inv_books, write_ofx):
    zero = imp(inv_books, cash_ofx(write_ofx, availcash="0.00", positions=("1000.00", "0.00")),
               account="Brokerage")
    assert zero["balance_parts"] == parts(0, 100000, 100000, "added")
    assert zero["warnings"] == []
    none = imp(inv_books, cash_ofx(write_ofx, name="b.ofx", availcash=None, dtasof="20260228"),
               account="Brokerage")
    assert none["balance_parts"] == parts(None, 102500, 102500, "none")
    assert none["ledger_balance"]["amount_minor"] == 102500


def test_existing_investment_files_import_without_a_flag(inv_books, write_ofx, fx):
    result = imp(inv_books, fx("invest_v2.qfx"), account="Brokerage")
    assert result["status"] == "imported" and result["warnings"] == []
    assert result["balance_parts"] == parts(734, 61234, 61968, "added")
    plain = imp(inv_books, write_ofx("b.ofx", build_inv_ofx([], dtasof="20260228")),
                account="Brokerage")
    assert plain["status"] == "imported"
    assert plain["balance_parts"] == parts(2500, 150050, 152550, "added")


@pytest.mark.parametrize("kwargs", [
    dict(seclist=NO_CLASS_SECLIST),  # equal amount, no asset class
    dict(unit_prices=("20.00", "10.00")),  # equal amount, money market, unit price not 1
], ids=["no-asset-class", "unit-price-10"])
def test_coincidental_equal_amount_is_not_an_overlap(inv_books, write_ofx, kwargs):
    path = cash_ofx(write_ofx, **kwargs)
    dry = imp(inv_books, path, account="Brokerage", dry_run=True)
    assert dry["status"] == "dry_run"
    assert dry["balance_parts"] == parts(2500, 102500, 105000, "added")
    assert dry["ledger_balance"]["amount_minor"] == 105000
    assert len(dry["warnings"]) == 1
    assert "position 2" in dry["warnings"][0] and "--avail-cash add" in dry["warnings"][0]
    assert "--avail-cash omit" in dry["warnings"][0]
    # A real import without a choice is refused with nothing written.
    text = inv_refused(inv_books, lambda: imp(inv_books, path, account="Brokerage"),
                       "nothing imported")
    assert "position 2" in text and "--avail-cash add" in text and "--avail-cash omit" in text
    assert FAKE_INV_ACCTID not in text and FAKE_BROKERID not in text


def test_ambiguous_file_imports_with_either_override(inv_books, write_ofx):
    added = imp(inv_books, cash_ofx(write_ofx, seclist=NO_CLASS_SECLIST), account="Brokerage",
                avail_cash="add")
    assert added["status"] == "imported" and added["warnings"] == []
    assert added["balance_parts"] == parts(2500, 102500, 105000, "added", "override")
    omitted = imp(inv_books, cash_ofx(write_ofx, name="b.ofx", seclist=NO_CLASS_SECLIST,
                                      dtasof="20260228"),
                  account="Brokerage", avail_cash="omit")
    assert omitted["balance_parts"] == parts(2500, 102500, 102500, "omitted", "override")
    assert omitted["ledger_balance"]["amount_minor"] == 102500


def test_money_market_at_one_but_another_amount_adds_cash(inv_books, write_ofx):
    result = imp(inv_books, cash_ofx(write_ofx, positions=("1000.00", "30.00")),
                 account="Brokerage")
    assert result["balance_parts"] == parts(2500, 103000, 105500, "added")
    assert result["warnings"] == []


def test_overrides_force_either_treatment(inv_books, write_ofx):
    added = imp(inv_books, cash_ofx(write_ofx), account="Brokerage", avail_cash="add",
                dry_run=True)
    assert added["balance_parts"] == parts(2500, 102500, 105000, "added", "override", [2])
    assert added["warnings"] == []
    omitted = imp(inv_books, cash_ofx(write_ofx, name="b.ofx", availcash="40.00"),
                  account="Brokerage", avail_cash="omit", dry_run=True)
    assert omitted["balance_parts"] == parts(4000, 102500, 102500, "omitted", "override")


def test_dry_run_reports_the_parts_and_writes_nothing(inv_books, write_ofx):
    before = inv_counts(inv_books)
    result = imp(inv_books, cash_ofx(write_ofx), account="Brokerage", dry_run=True)
    assert result["balance_parts"] == parts(2500, 102500, 102500, "omitted", fund=[2])
    assert inv_counts(inv_books) == before


def test_bad_or_misplaced_avail_cash_is_refused(inv_books, books, write_ofx, tmp_path):
    path = cash_ofx(write_ofx)
    inv_refused(inv_books, lambda: imp(inv_books, path, account="Brokerage", avail_cash="drop"),
                "avail-cash")
    bank = write_ofx("bank.ofx", build_ofx([txn("F1")]))
    inv_refused(inv_books, lambda: imp(inv_books, bank, account="Checking", avail_cash="add"),
                "--avail-cash applies only to investment statements - nothing imported")
    inv_refused(inv_books, lambda: importer.import_statement(
        inv_books, tmp_path / "missing.csv", account="Checking", key_path=key_path(inv_books),
        avail_cash="omit"), "--avail-cash applies only to investment statements")


def test_non_investment_results_carry_no_balance_parts(inv_books, write_ofx):
    bank = write_ofx("bank.ofx", build_ofx([txn("F1")]))
    assert imp(inv_books, bank, account="Checking")["balance_parts"] is None


def test_investment_position_without_market_value_records_no_snapshot(inv_books, write_ofx):
    text = build_inv_ofx([], positions=("1.00",)).replace("<MKTVAL>1.00\n", "", 1)
    result = imp(inv_books, write_ofx("a.ofx", text), account="Brokerage")
    assert result["balance_snapshot"] is None
    assert "no balance snapshot recorded" in result["warnings"][0]


def test_investment_binding_and_rebind(inv_books, write_ofx):
    a = write_ofx("a.ofx", build_inv_ofx([inv_entry("INCOME", "I1", "1.00")]))
    b = write_ofx("b.ofx", build_inv_ofx([inv_entry("INCOME", "I2", "1.00")]))
    other = write_ofx("o.ofx", build_inv_ofx([inv_entry("INCOME", "I3", "1.00")],
                                             acctid="00001111222233"))
    assert imp(inv_books, a, account="Brokerage")["binding"] == "new"
    assert imp(inv_books, b, account="Brokerage")["binding"] == "match"
    inv_refused(inv_books, lambda: imp(inv_books, other, account="Brokerage"),
                "bound to a different statement account")
    result = imp(inv_books, other, account="Brokerage", rebind_account=True)
    assert result["binding"] == "added"
    key = importer.load_key(key_path(inv_books))
    assert fingerprints(inv_books, "Brokerage")[0] == importer.account_fingerprint(
        key, FAKE_BROKERID, FAKE_INV_ACCTID)
    # Another pf investment account cannot take the first brokerage account's files.
    c = write_ofx("c.ofx", build_inv_ofx([inv_entry("INCOME", "I4", "1.00")]))
    inv_refused(inv_books, lambda: imp(inv_books, c, account="Pension"),
                "belongs to account 'Brokerage'")


def test_investment_rules_categorize_income_and_fees(inv_books, fx, tmp_path):
    categories.add_category(inv_books, name="Investment income", kind="income")
    categories.add_category(inv_books, name="Fees", kind="expense")
    rules_file = tmp_path / "rules.toml"
    rules_file.write_text(
        '[[rule]]\nlabel = "dividends"\nmatch = "INCOME DIV"\ncategory = "Investment income"\n'
        '[[rule]]\nlabel = "fees"\nmatch = "INVEXPENSE"\ncategory = "Fees"\n',
        encoding="utf-8")
    result = imp(inv_books, fx("invest_v2.qfx"), account="Brokerage", rules_file=rules_file)
    assert result["categorized"] == 3
    got = [(r["dedup_key"], r["path"]) for r in inv_books.execute(
        "SELECT t.dedup_key, c.path FROM txn t LEFT JOIN category_path c "
        "ON c.category_id = t.category_id ORDER BY t.txn_id")]
    assert got == [("ofx:SYN-I-0001", None), ("ofx:SYN-I-0002", None),
                   ("ofx:SYN-I-0003", "Investment income"),
                   ("ofx:SYN-I-0004#income", "Investment income"), ("ofx:SYN-I-0004", None),
                   ("ofx:SYN-I-0005", "Fees")]


def test_investment_inexact_total_refused(inv_books, write_ofx):
    path = write_ofx("a.ofx", build_inv_ofx([inv_entry("INCOME", "I1", "1.00"),
                                             inv_entry("INCOME", "I2", "1.234")]))
    inv_refused(inv_books, lambda: imp(inv_books, path, account="Brokerage"),
                r"statement 1, transaction 2: TOTAL: ")
    path = write_ofx("b.ofx", build_inv_ofx([inv_entry("INVBANKTRAN", "C1", "1.234")]))
    inv_refused(inv_books, lambda: imp(inv_books, path, account="Brokerage"),
                r"statement 1, transaction 1: TRNAMT: ")


def test_investment_duplicate_fitid_refused(inv_books, write_ofx):
    path = write_ofx("a.ofx", build_inv_ofx([inv_entry("INCOME", "I1", "1.00"),
                                             inv_entry("BUYMF", "I1", "-1.00")]))
    inv_refused(inv_books, lambda: imp(inv_books, path, account="Brokerage"),
                r"FITID\(s\) occur more than once")


def test_txn_investment_action_is_checked_in_python(inv_books, write_ofx, monkeypatch):
    monkeypatch.setattr(importer, "INVESTMENT_ACTIONS", ("cash",))
    path = write_ofx("a.ofx", build_inv_ofx([inv_entry("INCOME", "I1", "1.00")]))
    inv_refused(inv_books, lambda: imp(inv_books, path, account="Brokerage"),
                "unknown investment action 'income'")


# --- a REINVEST whose income is also an INCOME entry (#126) ---------------------------------

def income(fitid="I1", total="12.34", dt="20260115", **kwargs):
    return inv_entry("INCOME", fitid, total, dt, **{"incometype": "MISC", **kwargs})


def reinvest(fitid="R1", total="-12.34", dt="20260115", **kwargs):
    return inv_entry("REINVEST", fitid, total, dt, **{"incometype": "MISC", **kwargs})


@pytest.fixture()
def load(inv_books, write_ofx):
    """Import the entries as one new file into Brokerage (every file's bytes differ)."""
    made = []

    def call(*entries, **kwargs):
        made.append(1)
        path = write_ofx(f"pair{len(made)}.ofx", build_inv_ofx(
            list(entries), positions=None, availcash=None, dtasof=f"202602{len(made):02d}"))
        return imp(inv_books, path, account="Brokerage", **kwargs)
    return call


def keys(conn):
    return [r[3] for r in inv_rows(conn)]


def states(result):
    return [p["state"] for p in result["income_pairs"]]


def income_minor(conn):
    """The account's counted income: what a report would sum."""
    return sum(r[0] for r in inv_rows(conn) if r[4] == "income")


DOUBLED = "income twice"


def test_same_day_pair_stores_the_income_once(inv_books, load):
    result = load(income(memo="Long-Term Capital Gains Distribution"),
                  reinvest(units="0.617", price="20.00"))
    assert result["counts"] == {"new": 2, "duplicate": 0, "conflict": 0}
    assert [(r[0], r[2], r[3], r[4], r[5], r[6]) for r in inv_rows(inv_books)] == [
        (1234, "INCOME MISC: Long-Term Capital Gains Distribution", "ofx:I1", "income", 0,
         None),
        (-1234, "REINVEST MISC", "ofx:R1", "reinvest", 1, "0.617")]
    assert result["income_pairs"] == [{
        "state": "single", "reinvest_ordinal": 2, "reinvest_posted_on": "2026-01-15",
        "income_ordinal": 1, "income_posted_on": "2026-01-15", "amount_minor": 1234}]
    assert not any(DOUBLED in w for w in result["warnings"])


@pytest.mark.parametrize("total", ["-12.34", "12.34"])
def test_pair_three_days_apart_with_other_income_types(inv_books, load, total):
    result = load(reinvest(total=total, dt="20260118"),
                  income(dt="20260115", incometype="DIV"))
    assert keys(inv_books) == ["ofx:R1", "ofx:I1"]
    assert result["income_pairs"] == [{
        "state": "single", "reinvest_ordinal": 1, "reinvest_posted_on": "2026-01-18",
        "income_ordinal": 2, "income_posted_on": "2026-01-15", "amount_minor": 1234}]


@pytest.mark.parametrize("other", [
    income(secid=FAKE_CUSIP2),
    income(total="12.35"),
    income(dt="20260109"),
    income(dt="20260121"),
    income(total="-12.34"),
    inv_entry("RETOFCAP", "I1", "12.34", "20260115"),
], ids=["security", "amount", "6 days before", "6 days after", "negative", "RETOFCAP"])
def test_reinvest_with_no_matching_income_keeps_two_rows(inv_books, load, other):
    result = load(other, reinvest())
    assert keys(inv_books) == ["ofx:I1", "ofx:R1#income", "ofx:R1"]
    assert result["income_pairs"] == []


def test_entries_without_a_security_never_pair(inv_books, load):
    result = load(income(secid=None), reinvest(secid=None))
    assert keys(inv_books) == ["ofx:I1", "ofx:R1#income", "ofx:R1"]
    assert result["income_pairs"] == []


def test_one_income_settles_only_one_of_two_equal_reinvestments(inv_books, load):
    result = load(income(), reinvest("R1"), reinvest("R2"))
    assert keys(inv_books) == ["ofx:I1", "ofx:R1", "ofx:R2#income", "ofx:R2"]
    assert states(result) == ["single"] and result["income_pairs"][0]["reinvest_ordinal"] == 2
    assert not any(DOUBLED in w for w in result["warnings"])


def test_stored_income_is_kept_and_the_income_entry_left_out(inv_books, load):
    load(reinvest())
    result = load(income(), reinvest())
    assert states(result) == ["kept_synthesized"]
    assert result["counts"] == {"new": 0, "duplicate": 2, "conflict": 0}
    assert keys(inv_books) == ["ofx:R1#income", "ofx:R1"]
    assert not any(DOUBLED in w for w in result["warnings"])


def test_reimported_pair_stays_single(inv_books, load):
    load(income(), reinvest())
    result = load(income(), reinvest())
    assert states(result) == ["single"]
    assert result["counts"] == {"new": 0, "duplicate": 2, "conflict": 0}
    assert keys(inv_books) == ["ofx:I1", "ofx:R1"]


def test_later_file_with_only_the_reinvestment_adds_no_income(inv_books, load):
    load(income(), reinvest())
    result = load(reinvest())
    assert result["income_pairs"] == [{
        "state": "reinvest_stored_alone", "reinvest_ordinal": 1,
        "reinvest_posted_on": "2026-01-15", "income_ordinal": None, "income_posted_on": None,
        "amount_minor": 1234}]
    assert result["counts"] == {"new": 0, "duplicate": 1, "conflict": 0}
    assert keys(inv_books) == ["ofx:I1", "ofx:R1"]


def test_stored_income_entry_pairs_with_a_new_reinvestment(inv_books, load):
    load(income())
    result = load(income(), reinvest())
    assert states(result) == ["single"]
    assert result["counts"] == {"new": 1, "duplicate": 1, "conflict": 0}
    assert keys(inv_books) == ["ofx:I1", "ofx:R1"]


def test_conflicting_income_entry_keeps_the_synthesized_income(inv_books, load):
    load(income(total="99.00"))
    result = load(income(), reinvest())
    assert states(result) == ["income_conflict"]
    assert result["counts"] == {"new": 2, "duplicate": 0, "conflict": 1}
    assert keys(inv_books) == ["ofx:I1", "ofx:R1#income", "ofx:R1"]


def test_unmatched_reinvestment_reimported_is_not_listed(inv_books, load):
    load(reinvest())
    result = load(reinvest())
    assert result["income_pairs"] == [] and result["counts"]["duplicate"] == 2
    assert keys(inv_books) == ["ofx:R1#income", "ofx:R1"]


def test_income_arriving_alone_later_is_stored_and_warned_about(inv_books, load):
    load(reinvest(dt="20260118"))
    assert states(load(income(), reinvest(dt="20260118"))) == ["kept_synthesized"]
    result = load(income())
    assert result["counts"]["new"] == 1 and result["income_pairs"] == []
    assert keys(inv_books) == ["ofx:R1#income", "ofx:R1", "ofx:I1"]
    (warning,) = [w for w in result["warnings"] if DOUBLED in w]
    assert "1 reinvestment(s)" in warning and "2026-01-15 to 2026-01-18" in warning
    assert "pf txn list-doubled-income" in warning
    assert "pf txn drop-doubled-income" in warning
    again = load(income(), reinvest(dt="20260118"))
    assert states(again) == ["both_stored"]
    assert again["counts"] == {"new": 0, "duplicate": 3, "conflict": 0}
    assert any(DOUBLED in w for w in again["warnings"])


def test_doubled_income_outside_the_file_is_not_warned_about(inv_books, load):
    load(reinvest())
    load(income())
    result = load(income("I9", "1.00"))
    assert not any(DOUBLED in w for w in result["warnings"])


def test_equal_reinvestments_split_across_overlapping_files(inv_books, load):
    load(income("I1"), reinvest("R1"))
    result = load(income("I1"), income("I2"), reinvest("R2"), reinvest("R1"))
    assert states(result) == ["single", "single"]
    assert keys(inv_books) == ["ofx:I1", "ofx:R1", "ofx:I2", "ofx:R2"]
    assert income_minor(inv_books) == 2 * 1234


def test_income_used_by_a_stored_reinvestment_settles_no_other(inv_books, load):
    load(income("I1"), reinvest("R1"))
    result = load(income("I1"), reinvest("R2"))
    assert result["income_pairs"] == []
    assert keys(inv_books) == ["ofx:I1", "ofx:R1", "ofx:R2#income", "ofx:R2"]
    assert not any(DOUBLED in w for w in result["warnings"])


def test_stored_single_reinvestment_uses_up_no_other_income(inv_books, load):
    load(income("I1"), reinvest("R1"))
    result = load(reinvest("R1"), income("I2"), reinvest("R2"))
    assert states(result) == ["reinvest_stored_alone", "single"]
    assert keys(inv_books) == ["ofx:I1", "ofx:R1", "ofx:I2", "ofx:R2"]


def test_stored_income_of_another_account_settles_nothing(inv_books, load, write_ofx):
    imp(inv_books, write_ofx("p.ofx", build_inv_ofx([income(), reinvest()], acctid="55554444",
                                                    positions=None, availcash=None)),
        account="Pension")
    load(reinvest())
    assert keys(inv_books) == ["ofx:R1#income", "ofx:R1"]


def test_dry_run_reports_the_same_pairs_and_writes_nothing(inv_books, load):
    entries = (income(), reinvest(), reinvest("R2", dt="20260116"))
    before = inv_counts(inv_books)
    dry = load(*entries, dry_run=True)
    assert states(dry) == ["single"] and inv_counts(inv_books) == before
    real = load(*entries)
    assert real["income_pairs"] == dry["income_pairs"] and real["counts"] == dry["counts"]


def test_an_income_id_shaped_like_a_synthesized_key_is_still_stored(inv_books, load):
    load(income("R1#income"), reinvest("R1"))
    assert keys(inv_books) == ["ofx:R1#income", "ofx:R1"] and income_minor(inv_books) == 1234


def test_income_pairs_name_no_identifier(inv_books, load):
    dump = json.dumps(load(income(), reinvest())["income_pairs"])
    assert "I1" not in dump and "R1" not in dump and FAKE_CUSIP not in dump


def test_every_result_has_income_pairs(books, fx):
    path = fx("bank_v1_cp1252.ofx")
    assert imp(books, path, account="Checking")["income_pairs"] == []
    assert imp(books, path, account="Checking")["income_pairs"] == []  # already_imported

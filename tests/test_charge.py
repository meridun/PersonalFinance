"""Unsettled charges (018_unsettled_charge, #136): the migration and its guards, record / update /
split / references, the derived state and the list, candidates, match and unmatch, batch revert
and drop-doubled-income, unchanged reports, the CLI and the docs.

Every name, amount, hash and order id here is invented; digit runs are obviously fake.
"""

import json
import re
import shutil
import sqlite3
from datetime import date
from pathlib import Path

import pytest
from conftest import build_inv_ofx, build_ofx, inv_entry, txn
from test_category import NOW, _objects, _toml, _txn

from personalfinance import (
    accounts,
    balances,
    categories,
    charges,
    cli,
    db,
    importer,
    ledger,
    reinvest,
    reports,
    rules,
    tags,
    transfers,
)

ROOT = Path(__file__).resolve().parent.parent
MIGRATION = "018_unsettled_charge.sql"
CARD = "Example Card"
SHA_A, SHA_B = "a1" * 32, "b2" * 32
SPLIT = {"parts": [{"amount": "-60.00", "category": "Household"},
                   {"amount": "-24.00", "category": "Food:Groceries", "label": "weekly shop",
                    "tags": ["shared"]}]}
TABLES = ("charge", "charge_tag", "charge_part", "charge_part_tag", "charge_document_note",
          "charge_match")
LEDGER = ("txn", "txn_tag", "txn_part", "txn_part_tag", "txn_document_note", "external_ref")
FIXED = ("account_id, posted_on, amount_minor, currency, description, payee, import_batch_id, "
         "dedup_key, owner_override_id, created_at")


@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(charges, "_today", lambda: date(2030, 6, 10))


def _setup(conn):
    """Accounts 1 Example Card, 2 Checking, 3 Euro (EUR), 4 Brokerage; the issue's categories."""
    accounts.add_owner(conn, name="Alex")
    accounts.add_account(conn, name=CARD, type="credit_card")
    accounts.add_account(conn, name="Checking", type="checking")
    accounts.add_account(conn, name="Euro", type="checking", currency="EUR")
    accounts.add_account(conn, name="Brokerage", type="investment")
    for name, kind, parent in (("Household", "expense", None), ("Food", "expense", None),
                               ("Groceries", None, "Food"), ("Travel", "expense", None)):
        categories.add_category(conn, name=name, kind=kind, parent=parent)
    for name in ("shared", "gift"):
        tags.add_tag(conn, name=name)


@pytest.fixture()
def books(conn):
    _setup(conn)
    return conn


@pytest.fixture()
def pf(capsys, tmp_path):
    db_path = tmp_path / "data" / "pf.db"

    def call(*argv):
        try:
            rc = cli.main(["--db", str(db_path), "--backup-dir", str(tmp_path / "backups"),
                           *map(str, argv)])
        except SystemExit as exc:  # an unknown verb or flag
            rc = exc.code
        out = capsys.readouterr()
        return rc, out.out, out.err

    assert call("migrate")[0] == 0
    call.conn = db.connect(db_path)
    _setup(call.conn)
    yield call
    call.conn.close()


def rec(conn, amount="-84.00", on="2030-05-30", description="Example Store", account=CARD, **kw):
    return charges.record_charge(conn, charged_on=on, amount=amount, description=description,
                                 account=account, **kw)


def full(conn, **kw):
    """The issue's Example Store charge with every kind of detail; returns its id."""
    cid = rec(conn, category="Household", tags=["gift"], note="for the kitchen",
              **kw)["charge_id"]
    charges.split_charge(conn, charge_id=cid, submission=SPLIT)
    charges.record_charge_document(conn, charge_id=cid, sha256=SHA_A, note="till slip")
    charges.record_charge_order(conn, charge_id=cid, source="example-shop", order="EX-1001")
    return cid


def row(conn, cid, **kw):
    rows = charges.list_charges(conn, state="all", **kw)["charges"] or []
    return next((c for c in rows if c["charge_id"] == cid), {})


def store_txn(conn, amount=-8400, on="2030-06-02", key="t1", account_id=1, **kw):
    return _txn(conn, account_id, on, key, amount, payee="EXMPL STORE 0042", **kw)


def dump(conn, tables=TABLES + LEDGER):
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2")]
            for t in tables}


def fixed(conn, txn_id):
    return tuple(conn.execute(f"SELECT {FIXED} FROM txn WHERE txn_id = ?", (txn_id,)).fetchone())


def candidate_ids(conn, cid):
    found = charges.find_candidates(conn, charge_id=cid)["charges"] or [{"candidates": None}]
    return [c["txn_id"] for c in found[0]["candidates"] or []]


# --- migration ------------------------------------------------------------------------------

def test_migration_018_only_adds(tmp_path, db_path):
    migs = tmp_path / "migs"
    migs.mkdir()
    for path in db.DEFAULT_MIGRATIONS_DIR.glob("*.sql"):
        if path.name < "018":
            shutil.copy(path, migs)
    conn = db.connect(db_path)
    try:
        db.migrate(conn, migs)
        accounts_sql = ("INSERT INTO account (owner_id, name, type, created_at) "
                        "VALUES (1, 'Checking', 'checking', ?)")
        conn.execute(accounts_sql, (NOW,))
        _txn(conn, 1, "2026-01-05", "k1", -100, payee="Synthetic payee")
        before, data = _objects(conn), dump(conn, LEDGER)
        shutil.copy(db.DEFAULT_MIGRATIONS_DIR / MIGRATION, migs)
        assert db.migrate(conn, migs) == [MIGRATION]
        after = _objects(conn)
        assert {k: after[k] for k in before} == before and dump(conn, LEDGER) == data
        assert set(after) - set(before) == {("table", t) for t in TABLES} | {
            ("view", "charge_owner")} | {("trigger", t) for t in (
                "charge_match_insert_guard", "charge_match_immutable", "charge_matched_frozen",
                "external_ref_charge_target", "charge_document_note_target",
                "charge_document_note_immutable", "charge_references_removed")}
        assert all(after[("table", t)].rstrip().endswith("STRICT") for t in TABLES)
    finally:
        conn.close()


def _raw_charge(conn, amount=-8400, currency="USD", account_id=1):
    with conn:
        return conn.execute(
            "INSERT INTO charge (account_id, charged_on, amount_minor, currency, description, "
            "created_at) VALUES (?, '2030-05-30', ?, ?, 'x', ?)",
            (account_id, amount, currency, NOW)).lastrowid


def _raw_match(conn, cid, tid, verb="INSERT"):
    with conn:
        conn.execute(f"{verb} INTO charge_match (charge_id, txn_id, created_at) "
                     "VALUES (?, ?, ?)", (cid, tid, NOW))


@pytest.mark.parametrize("charge", [
    {"currency": "EUR"}, {"amount": 8400}, {"account_id": 2}], ids=str)
def test_match_guard_refuses_another_currency_sign_or_account(books, charge):
    tid = store_txn(books)
    cid = _raw_charge(books, **charge)
    with pytest.raises(sqlite3.IntegrityError, match="currency, sign and account"):
        _raw_match(books, cid, tid)


def test_match_guard_refuses_missing_internal_and_second_matches(books):
    one, two = store_txn(books), store_txn(books, key="t2")
    a, b = _raw_charge(books), _raw_charge(books, account_id=None)
    for cid, tid in ((99, one), (a, 99)):
        with pytest.raises(sqlite3.IntegrityError):
            _raw_match(books, cid, tid)
    with books:
        books.execute("INSERT INTO txn_investment (txn_id, action, internal, created_at) "
                      "VALUES (?, 'buy', 1, ?)", (two, NOW))
    with pytest.raises(sqlite3.IntegrityError, match="internal"):
        _raw_match(books, a, two)
    _raw_match(books, a, one)
    three = store_txn(books, key="t3")
    for verb in ("INSERT", "REPLACE", "INSERT OR REPLACE"):
        for pair in ((b, one), (a, three)):
            with pytest.raises(sqlite3.IntegrityError, match="never replaced"):
                _raw_match(books, *pair, verb=verb)
    for sql in ("UPDATE charge_match SET txn_id = 3", "UPDATE charge SET note = 'x'",
                "DELETE FROM txn WHERE txn_id = 1", "DELETE FROM charge WHERE charge_id = 1"):
        with pytest.raises(sqlite3.IntegrityError), books:
            books.execute(sql)
    assert [tuple(r)[:2] for r in books.execute("SELECT * FROM charge_match")] == [(a, one)]


def test_reference_guards(books):
    insert = ("INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, ref_value, "
              "created_at) VALUES ('charge', ?, ?, 'k', 'v', ?)")
    for system in ("filingcabinet", "order", "other"):
        with pytest.raises(sqlite3.IntegrityError, match="existing charge"), books:
            books.execute(insert, (99, system, NOW))
    cid = _raw_charge(books)
    note = ("INSERT INTO charge_document_note (external_ref_id, note, created_at) "
            "VALUES (?, 'x', ?)")
    with books:
        other = books.execute(insert, (cid, "order", NOW)).lastrowid
        doc = books.execute(insert, (cid, "filingcabinet", NOW)).lastrowid
        books.execute(note, (doc, NOW))
    with pytest.raises(sqlite3.IntegrityError, match="needs a charge document"), books:
        books.execute(note, (other, NOW))
    with pytest.raises(sqlite3.IntegrityError, match="never changes"), books:
        books.execute("UPDATE charge_document_note SET note = 'y'")
    with books:
        books.execute("DELETE FROM charge")
    assert dump(books)["external_ref"] == dump(books)["charge_document_note"] == []


# --- record and update ----------------------------------------------------------------------

def test_record_with_and_without_an_account(books):
    got = rec(books)
    assert got == {
        "charge_id": 1, "state": "recorded", "charged_on": "2030-05-30", "amount_minor": -8400,
        "currency": "USD", "description": "Example Store", "account": CARD, "owner": "Primary",
        "category": None, "note": None, "tags": [], "age_days": 11, "possible_duplicates": []}
    bare = rec(books, "-30.00", "2030-05-31", "Example Hardware", account=None, currency="usd")
    assert (bare["account"], bare["owner"], bare["currency"]) == (None, None, "USD")
    refund = rec(books, "12.50", account="Euro")
    assert (refund["amount_minor"], refund["currency"]) == (1250, "EUR")
    again = rec(books, account=None, currency="USD")
    assert again["possible_duplicates"] == [1]
    assert books.execute("SELECT COUNT(*) FROM txn").fetchone()[0] == 0


@pytest.mark.parametrize("detail", [
    {"category": "Food:Groceries"}, {"tags": ["Shared"]}, {"note": "lunch"}], ids=str)
def test_each_plain_detail_is_optional_and_attaches_alone(books, detail):
    got = rec(books, **detail)
    want = {"category": None, "tags": [], "note": None,
            **{k: ["shared"] if k == "tags" else v for k, v in detail.items()}}
    assert {k: got[k] for k in want} == want
    assert not {"parts", "documents", "orders"} & set(got)


@pytest.mark.parametrize("kw, message", [
    ({"amount": "0.00"}, "non-zero"), ({"amount": "1.234"}, "refusing to round"),
    ({"amount": -84.0}, "text"), ({"on": "2030-06-11"}, "future"),
    ({"on": "2030-02-30"}, "real date"), ({"on": None}, "date"), ({"description": " "}, "blank"),
    ({"description": "card 123456789"}, "9 or more digits"),
    ({"description": "bad\x07text"}, "control"), ({"description": "x" * 201}, "200"),
    ({"note": "card 123456789"}, "9 or more digits"), ({"note": "\u202eflip"}, "control"),
    ({"category": "Nope"}, "no category"), ({"tags": ["nope"]}, "no tag"),
    ({"account": "Nope"}, "no account"), ({"account": None}, "currency"),
    ({"currency": "EUR"}, "USD"), ({"account": None, "currency": "dollars"}, "three letters"),
], ids=str)
def test_record_refusals_write_and_echo_nothing(books, kw, message):
    before = dump(books)
    with pytest.raises(ValueError, match=message) as err:
        rec(books, **kw)
    assert dump(books) == before and not books.in_transaction
    assert not any(s in str(err.value) for s in ("123456789", "flip", "bad"))


def test_account_and_other_fields_can_be_set_corrected_and_cleared(books):
    cid = rec(books, "-30.00", account=None, currency="USD")["charge_id"]

    def update(**kw):
        return charges.update_charge(books, charge_id=cid, **kw)

    assert update(account=CARD)["account"] == CARD
    assert update(account="Checking")["account"] == "Checking"
    got = update(clear=["account"])
    assert (got["account"], got["owner"]) == (None, None)
    got = update(charged_on="2030-06-01", amount="-31.00", description="Example Hardware",
                 category="Household", note="drill", add_tags=["gift", "shared"])
    assert (got["charged_on"], got["amount_minor"], got["description"], got["category"],
            got["note"], got["tags"]) == ("2030-06-01", -3100, "Example Hardware", "Household",
                                          "drill", ["gift", "shared"])
    got = update(clear=["category", "note"], remove_tags=["gift"])
    assert (got["category"], got["note"], got["tags"]) == (None, None, ["shared"])
    got = update(currency="EUR", amount="-28.00", account="Euro")
    assert (got["currency"], got["amount_minor"], got["account"]) == ("EUR", -2800, "Euro")


@pytest.mark.parametrize("kw, message", [
    ({}, "at least one"), ({"note": "x", "clear": ["note"]}, "both"),
    ({"clear": ["amount"]}, "clear"), ({"clear": "note"}, "clear"),
    ({"account": "Euro"}, "EUR"), ({"currency": "EUR"}, "amount"),
    ({"currency": "EUR", "amount": "-1.00"}, "USD"),
    ({"add_tags": ["gift"], "remove_tags": ["gift"]}, "both"),
    ({"amount": "-84.00"}, "nothing to change"), ({"amount": "0"}, "non-zero"),
    ({"charged_on": "2030-06-11"}, "future"), ({"charge_id": 99, "note": "x"}, "no charge #99"),
], ids=str)
def test_update_refusals_write_nothing(books, kw, message):
    rec(books)
    before = dump(books)
    with pytest.raises(ValueError, match=message):
        charges.update_charge(books, **{"charge_id": 1, **kw})
    assert dump(books) == before and not books.in_transaction


def test_split_sets_replaces_and_settles_an_amount(books):
    cid = rec(books)["charge_id"]

    def split(submission=SPLIT, **kw):
        return charges.split_charge(books, charge_id=cid, submission=submission, **kw)

    before = dump(books)
    assert split(dry_run=True)["status"] == "dry_run" and dump(books) == before
    done = split()
    assert (done["status"], done["replaced"], done["parts_sum_minor"]) == ("split", 0, -8400)
    assert row(books, cid)["parts"] == [
        {"position": 1, "amount_minor": -6000, "category": "Household", "label": None,
         "tags": []},
        {"position": 2, "amount_minor": -2400, "category": "Food:Groceries",
         "label": "weekly shop", "tags": ["shared"]}]
    with pytest.raises(ValueError, match="already has these parts"):
        split()
    with pytest.raises(ValueError, match="charge split"):
        charges.update_charge(books, charge_id=cid, amount="-90.00")
    bigger = {"parts": [{"amount": "-90.00", "category": "Household"}]}
    with pytest.raises(ValueError, match="do not sum"):
        split(bigger)
    with pytest.raises(ValueError, match="pf charge unsplit"):
        split({"parts": []})
    assert split(bigger, amount="-90.00")["replaced"] == 2
    assert row(books, cid)["amount_minor"] == -9000
    assert charges.unsplit_charge(books, charge_id=cid)["removed"] == 1
    assert "parts" not in row(books, cid)
    with pytest.raises(ValueError, match="no parts"):
        charges.unsplit_charge(books, charge_id=cid)


def test_documents_and_orders_follow_the_transaction_contracts(books):
    cid = rec(books)["charge_id"]

    def doc(note=None):
        return charges.record_charge_document(books, charge_id=cid, sha256=SHA_A.upper(),
                                              note=note)["status"]

    assert [doc(), doc(), doc("till slip"), doc("till slip")] == [
        "recorded", "unchanged", "note_added", "unchanged"]
    with pytest.raises(ValueError, match="different note.*nothing recorded") as err:
        doc("other words")
    assert "other words" not in str(err.value)

    def order(source="Example-Shop", number="EX-1001"):
        return charges.record_charge_order(books, charge_id=cid, source=source, order=number)

    assert [order()["status"], order()["status"]] == ["recorded", "unchanged"]
    with pytest.raises(ValueError, match="nothing recorded") as err:
        order(number="1234567890123")
    assert "1234567890123" not in str(err.value)
    got = row(books, cid)
    assert got["documents"] == [{"sha256": SHA_A, "note": "till slip"}]
    assert got["orders"] == [{"source": "example-shop", "order": "EX-1001"}]
    gone = charges.detach_charge_document(books, charge_id=cid, sha256=SHA_A)
    assert (gone["sha256"], gone["document_note"]) == (SHA_A, "till slip")
    gone = charges.detach_charge_order(books, charge_id=cid, source="example-shop",
                                       order="EX-1001")
    assert gone["order"] == "EX-1001" and not {"documents", "orders"} & set(row(books, cid))
    for call in (lambda: charges.detach_charge_document(books, charge_id=cid, sha256=SHA_A),
                 lambda: charges.detach_charge_order(books, charge_id=cid, source="example-shop",
                                                     order="EX-1001"),
                 lambda: charges.record_charge_document(books, charge_id=99, sha256=SHA_A)):
        with pytest.raises(ValueError, match="nothing (detached|recorded)"):
            call()


# --- state and list -------------------------------------------------------------------------

def test_list_states_ages_and_totals(books):
    a = rec(books)["charge_id"]
    b = rec(books, "-30.00", "2030-05-31", "Example Hardware", None, currency="USD")["charge_id"]
    c = rec(books, "-15.00", "2030-06-02", "Example Books", "Euro")["charge_id"]
    got = charges.list_charges(books)
    assert [(x["charge_id"], x["state"], x["age_days"]) for x in got["charges"]] == [
        (c, "recorded", 8), (b, "recorded", 10), (a, "recorded", 11)]
    assert got["total"] == 3 and got["no_account_left_out"] == 0
    assert got["unsettled_totals"] == [
        {"currency": "EUR", "count": 1, "total_minor": -1500, "no_account_count": 0,
         "no_account_total_minor": 0},
        {"currency": "USD", "count": 2, "total_minor": -11400, "no_account_count": 1,
         "no_account_total_minor": -3000}]
    late = charges.list_charges(books, today="2031-05-30")["charges"]
    assert [x["age_days"] for x in late] == [362, 364, 365]  # it never expires
    tid = store_txn(books)
    charges.match_charge(books, charge_id=a, txn_id=tid)
    assert [x["charge_id"] for x in charges.list_charges(books, limit=1)["charges"]] == [c]
    for state, want in (("unsettled", [c, b]), ("recorded", [c, b]), ("posted", [a]),
                        ("all", [c, b, a])):
        got = charges.list_charges(books, state=state)
        assert [x["charge_id"] for x in got["charges"]] == want, state
        assert got["total"] == len(want)
        assert [t["total_minor"] for t in got["unsettled_totals"]] == [-1500, -3000]
    posted = row(books, a)
    assert (posted["state"], posted["age_days"]) == ("posted", None)
    assert posted["posted"] == {"txn_id": tid, "posted_on": "2030-06-02", "amount_minor": -8400}
    for state in ("pending", "open", None):
        with pytest.raises(ValueError, match="state must be one of"):
            charges.list_charges(books, state=state)


def test_list_filters_leave_no_account_charges_out_and_owner_follows_the_date(books):
    accounts.set_account_owner(books, account=CARD, owner="Alex", effective_from="2026-06-01")
    old, new = (rec(books, on=on)["charge_id"] for on in ("2026-05-31", "2026-06-01"))
    rec(books, "-30.00", account=None, currency="USD")
    assert [row(books, i)["owner"] for i in (old, new)] == ["Primary", "Alex"]
    for kw, want in (({"owner": "Alex"}, [new]), ({"owner": "Primary"}, [old]),
                     ({"account": CARD}, [new, old]), ({"account": "Checking"}, [])):
        got = charges.list_charges(books, **kw)
        assert [x["charge_id"] for x in got["charges"]] == want, kw
        assert got["no_account_left_out"] == 1
        assert sum(t["count"] for t in got["unsettled_totals"]) == len(want)
    with pytest.raises(ValueError, match="no owner"):
        charges.list_charges(books, owner="Nobody")


# --- candidates -----------------------------------------------------------------------------

def test_candidates_include_earlier_imports_and_show_the_difference(books):
    earlier = store_txn(books, -4800, "2030-06-03")  # stored before the charge is written down
    cid = rec(books, "-40.00", "2030-06-01", "Example Cafe")["charge_id"]
    other = rec(books, "-45.00", "2030-06-01")["charge_id"]
    entry = charges.find_candidates(books, charge_id=cid)["charges"][0]
    assert entry["charge_id"] == cid and entry["candidates_truncated"] == 0
    (got,) = entry["candidates"]
    assert (got["txn_id"], got["amount_difference_minor"], got["days_after"],
            got["also_candidate_for"]) == (earlier, -800, 2, [other])
    assert got["payee"] == "EXMPL STORE 0042" and got["account"] == CARD
    assert len(charges.find_candidates(books)["charges"]) == 2
    assert row(books, cid)["state"] == "recorded"  # one candidate matches nothing


@pytest.mark.parametrize("amount, on, fits", [
    (-10000, "2030-05-27", True), (-10000, "2030-05-26", False),
    (-10000, "2030-06-13", True), (-10000, "2030-06-14", False),
    (-12500, "2030-05-30", True), (-12501, "2030-05-30", False),
    (-7500, "2030-05-30", True), (-7499, "2030-05-30", False),
    (10000, "2030-05-30", False)])
def test_candidate_limits(books, amount, on, fits):
    tid = store_txn(books, amount, on)
    cid = rec(books, "-100.00")["charge_id"]
    assert charges.find_candidates(books, charge_id=cid)["charges"]
    assert candidate_ids(books, cid) == ([tid] if fits else [])


def test_candidate_accounts_exclusions_and_order(books):
    far = store_txn(books, -8500, "2030-05-30", "a")
    near = store_txn(books, -8400, "2030-06-02", "b")
    closest = store_txn(books, -8400, "2030-05-31", "c")
    elsewhere = store_txn(books, -8400, "2030-05-30", "d", account_id=2)
    internal = store_txn(books, -8400, "2030-05-30", "e", account_id=4)
    with books:
        books.execute("INSERT INTO txn_investment (txn_id, action, internal, created_at) "
                      "VALUES (?, 'buy', 1, ?)", (internal, NOW))
    cid = rec(books)["charge_id"]
    loose = rec(books, account=None, currency="USD")["charge_id"]
    assert candidate_ids(books, cid) == [closest, near, far]
    assert candidate_ids(books, loose) == [elsewhere, closest, near, far]
    leg = _txn(books, 2, "2030-05-31", "in", 8400)
    transfers.link_pair(books, txn_ids=[closest, leg])
    charges.match_charge(books, charge_id=loose, txn_id=near)
    assert candidate_ids(books, cid) == [far]
    with pytest.raises(ValueError, match="is posted"):
        charges.find_candidates(books, charge_id=loose)
    for n in range(25):
        store_txn(books, -8400, "2030-05-30", f"many{n}")
    entry = charges.find_candidates(books, charge_id=cid)["charges"][0]
    assert (len(entry["candidates"]), entry["candidates_truncated"]) == (20, 6)


def test_a_reversed_sign_is_counted_only_without_candidates(books):
    store_txn(books, -8400, "2030-06-02", "a")
    store_txn(books, -8400, "2030-07-30", "late")
    store_txn(books, -8400, "2030-06-02", "elsewhere", account_id=2)
    wrong = rec(books, "84.00")["charge_id"]
    unlike = rec(books, "20.00")["charge_id"]
    right = rec(books)["charge_id"]
    before = dump(books)

    def entry(cid):
        return charges.find_candidates(books, charge_id=cid)["charges"][0]
    assert entry(wrong)["candidates"] == [] and entry(wrong).get("opposite_sign_count") == 1
    assert "opposite_sign_count" not in entry(unlike)  # nothing fits either way
    assert "opposite_sign_count" not in entry(right)
    listed = {c["charge_id"]: c.get("opposite_sign_count")
              for c in charges.find_candidates(books)["charges"]}
    assert listed == {wrong: 1, unlike: None, right: None}
    assert dump(books) == before
    store_txn(books, 8400, "2030-06-02", "refund")  # a candidate, so no hint
    assert len(entry(wrong)["candidates"]) == 1 and "opposite_sign_count" not in entry(wrong)


def test_an_import_matches_nothing(books, write_ofx):
    cid = rec(books)["charge_id"]
    key = importer.key_path_for(books.execute("PRAGMA database_list").fetchone()["file"])
    got = importer.import_ofx(books, write_ofx("a.ofx", build_ofx(
        [txn("A1", "-84.00", "20300602")], kind="card", balance=None)), account=CARD,
        key_path=key)
    assert got["status"] == "imported" and "charge" not in json.dumps(got)
    assert row(books, cid)["state"] == "recorded" and len(candidate_ids(books, cid)) == 1
    assert dump(books)["charge_match"] == []


# --- match ----------------------------------------------------------------------------------

def test_match_carries_every_detail_and_changes_no_fixed_column(books):
    cid, tid = full(books), store_txn(books)
    columns, before = fixed(books, tid), dump(books)
    dry = charges.match_charge(books, charge_id=cid, txn_id=tid, dry_run=True)
    assert dry["status"] == "dry_run" and dry["refusal"] is None and dump(books) == before
    got = charges.match_charge(books, charge_id=cid, txn_id=tid)
    assert got["status"] == "matched" and "refusal" not in got
    same = ("amount_difference_minor", "days_after", "carried", "conflicts",
            "kept_on_transaction", "replaced_category")
    assert {k: got[k] for k in same} == {k: dry[k] for k in same}
    assert (got["amount_difference_minor"], got["days_after"]) == (0, 3)
    assert set(got["carried"]) == {"category", "note", "parts", "tags", "documents", "orders"}
    assert fixed(books, tid) == columns
    t = ledger.get_transaction(books, txn_id=tid)
    assert (t["category"], t["category_source"], t["note"]) == ("Household", "manual",
                                                               "for the kitchen")
    assert t["tags"] == [{"name": "gift", "source": "manual", "rule": None}]
    assert [p["amount_minor"] for p in t["parts"]] == [-6000, -2400]
    assert t["parts"] == row(books, cid)["parts"]  # the charge keeps its own copy
    assert t["documents"] == [{"sha256": SHA_A, "note": "till slip"}]
    assert t["orders"] == [{"source": "example-shop", "order": "EX-1001"}]
    assert row(books, cid)["state"] == "posted" and got["charge"]["state"] == "posted"
    spent = reports.spending(books)["currencies"]
    assert [c["total_minor"] for c in spent] == [8400]  # counted once
    assert charges.list_charges(books)["unsettled_totals"] == []


def test_match_is_one_to_one_and_guards_the_pair(books):
    a, b = rec(books)["charge_id"], rec(books)["charge_id"]
    one, two = store_txn(books), store_txn(books, key="t2")
    charges.match_charge(books, charge_id=a, txn_id=one)
    bad = [(b, one, "already matched"), (a, two, "is posted"), (b, 99, "no transaction #99"),
           (99, two, "no charge #99"),
           (b, store_txn(books, 8400, key="t3"), "sign"),
           (b, store_txn(books, key="t4", account_id=2), "account")]
    euro = store_txn(books, key="t5", account_id=3)
    with books:
        books.execute("UPDATE txn SET currency = 'EUR' WHERE txn_id = ?", (euro,))
    loose = rec(books, account=None, currency="USD")["charge_id"]
    buy = store_txn(books, key="t6", account_id=4)
    with books:
        books.execute("INSERT INTO txn_investment (txn_id, action, internal, created_at) "
                      "VALUES (?, 'buy', 1, ?)", (buy, NOW))
    before = dump(books)
    for cid, tid, message in [*bad, (loose, euro, "currencies"), (loose, buy, "internal")]:
        for dry_run in (True, False):
            with pytest.raises(ValueError, match=message):
                charges.match_charge(books, charge_id=cid, txn_id=tid, dry_run=dry_run)
    assert dump(books) == before and not books.in_transaction


def test_no_account_charge_matches_and_a_far_row_can_be_named(books):
    cid = rec(books, "-30.00", "2030-05-31", "Example Hardware", None,
              currency="USD")["charge_id"]
    tid = _txn(books, 2, "2030-07-20", "far", -9000)
    assert charges.find_candidates(books, charge_id=cid)["charges"][0]["candidates"] == []
    got = charges.match_charge(books, charge_id=cid, txn_id=tid)
    assert (got["amount_difference_minor"], got["days_after"]) == (-6000, 50)
    assert got["charge"]["account"] == "Checking"
    charges.unmatch_charge(books, charge_id=cid)
    assert row(books, cid)["account"] is None


def _conflicted(books):
    """A full charge and a transaction with its own version of every detail."""
    cid, tid = full(books), store_txn(books)
    ledger.set_txn_category(books, txn_ids=[tid], category="Travel")
    ledger.set_txn_note(books, txn_id=tid, note="mine")
    ledger.split_txn(books, txn_id=tid, submission={
        "parts": [{"amount": "-84.00", "category": "Travel"}]})
    ledger.record_txn_document(books, txn_id=tid, sha256=SHA_A, note="other slip")
    return cid, tid


KEEPS = ("keep_category", "keep_note", "keep_parts", "keep_document_notes")


def test_conflicts_refuse_until_each_is_answered(books):
    cid, tid = _conflicted(books)
    before = dump(books)
    dry = charges.match_charge(books, charge_id=cid, txn_id=tid, dry_run=True)
    assert [c["detail"] for c in dry["conflicts"]] == ["category", "note", "parts",
                                                       "document_note"]
    assert (dry["conflicts"][0]["transaction"], dry["conflicts"][0]["charge"]) == (
        "Travel", "Household")
    for missing in KEEPS:
        kw = {k: "charge" for k in KEEPS if k != missing}
        with pytest.raises(ValueError, match="--" + missing.replace("_", "-")) as err:
            charges.match_charge(books, charge_id=cid, txn_id=tid, **kw)
        assert not any(s in str(err.value) for s in ("mine", "kitchen", "slip"))
    with pytest.raises(ValueError, match="transaction or charge"):
        charges.match_charge(books, charge_id=cid, txn_id=tid, keep_note="both")
    assert dump(books) == before and not books.in_transaction


@pytest.mark.parametrize("keep, category, note, parts, slip", [
    ("transaction", "Travel", "mine", 1, "other slip"),
    ("charge", "Household", "for the kitchen", 2, "till slip")])
def test_conflict_choices(books, keep, category, note, parts, slip):
    cid, tid = _conflicted(books)
    got = charges.match_charge(books, charge_id=cid, txn_id=tid, **dict.fromkeys(KEEPS, keep))
    t = ledger.get_transaction(books, txn_id=tid)
    assert (t["category"], t["note"], len(t["parts"]), t["documents"]) == (
        category, note, parts, [{"sha256": SHA_A, "note": slip}])
    assert [g["name"] for g in t["tags"]] == ["gift"] and len(t["orders"]) == 1
    assert len(got["kept_on_transaction"]) == (4 if keep == "transaction" else 0)


def test_a_rule_category_is_replaced_and_named(books, tmp_path):
    path = tmp_path / "rules.toml"
    path.write_text(_toml({"label": "store", "match": "exmpl", "category": "Travel"}),
                    encoding="utf-8")
    cid, plain = rec(books, category="Household")["charge_id"], rec(books)["charge_id"]
    tid, other = store_txn(books), store_txn(books, key="t2")
    rules.categorize(books, rules_file=path)
    want = {"category": "Travel", "rule": "store"}
    dry = charges.match_charge(books, charge_id=cid, txn_id=tid, dry_run=True)
    assert (dry["replaced_category"], dry["conflicts"], dry["refusal"]) == (want, [], None)
    with pytest.raises(ValueError, match="--keep-category"):  # there is nothing to choose
        charges.match_charge(books, charge_id=cid, txn_id=tid, keep_category="charge")
    assert charges.match_charge(books, charge_id=cid, txn_id=tid)["replaced_category"] == want
    got = charges.match_charge(books, charge_id=plain, txn_id=other)
    assert got["replaced_category"] is None and "category" not in got["carried"]
    rules.categorize(books, rules_file=path)
    rows = ledger.transaction_rows(books, [tid, other])
    assert [(rows[i]["category"], rows[i]["category_source"]) for i in (tid, other)] == [
        ("Household", "manual"), ("Travel", "rule")]


def test_a_rule_tag_becomes_manual_and_survives_the_rules(books, tmp_path):
    path = tmp_path / "rules.toml"
    path.write_text(_toml({"label": "store", "match": "exmpl", "tags": ["gift"]}),
                    encoding="utf-8")
    cid, tid = rec(books, tags=["gift"])["charge_id"], store_txn(books)
    rules.categorize(books, rules_file=path)

    def tag_rows():
        return [(g["name"], g["source"]) for g in
                ledger.get_transaction(books, txn_id=tid)["tags"]]
    assert tag_rows() == [("gift", "rule")]
    assert charges.match_charge(books, charge_id=cid, txn_id=tid)["carried"] == {
        "tags": ["gift"]}
    path.write_text(_toml({"label": "other", "match": "nothing", "category": "Travel"}),
                    encoding="utf-8")
    rules.categorize(books, rules_file=path)
    assert tag_rows() == [("gift", "manual")]


def test_a_category_on_a_split_transaction_is_flagged(books):
    plain, cid = store_txn(books, key="t0"), rec(books, category="Household")["charge_id"]
    tid = store_txn(books)
    ledger.split_txn(books, txn_id=tid, submission=SPLIT)

    def flag(charge_id, txn_id, **kw):
        return charges.match_charge(books, charge_id=charge_id, txn_id=txn_id,
                                    **kw).get("category_unused")
    assert flag(cid, plain, dry_run=True) is False  # not split
    bare = rec(books)["charge_id"]
    assert flag(bare, tid, dry_run=True) is False  # no category carried
    assert flag(cid, tid, dry_run=True) is True
    assert flag(cid, tid) is True
    whole = full(books)  # its own parts are carried: the transaction was not split before
    assert flag(whole, plain) is False


def test_parts_that_do_not_sum_wait_for_the_owner(books):
    cid = rec(books)["charge_id"]
    charges.split_charge(books, charge_id=cid, submission=SPLIT)
    tid = store_txn(books, -9000)
    before = dump(books)
    dry = charges.match_charge(books, charge_id=cid, txn_id=tid, dry_run=True)
    assert dry["amount_difference_minor"] == -600 and "pf charge split" in dry["refusal"]
    with pytest.raises(ValueError, match="--amount"):
        charges.match_charge(books, charge_id=cid, txn_id=tid)
    assert dump(books) == before
    settled = {"parts": [*SPLIT["parts"], {"amount": "-6.00", "category": "Food"}]}
    charges.split_charge(books, charge_id=cid, submission=settled, amount="-90.00")
    assert charges.match_charge(books, charge_id=cid, txn_id=tid)["status"] == "matched"
    parts = ledger.get_transaction(books, txn_id=tid)["parts"]
    assert [p["amount_minor"] for p in parts] == [-6000, -2400, -600]


def test_parts_are_refused_on_a_transfer_leg(books):
    cid = rec(books)["charge_id"]
    tid = store_txn(books)
    transfers.link_pair(books, txn_ids=[tid, _txn(books, 2, "2030-06-02", "in", 8400)])
    charges.split_charge(books, charge_id=cid, submission=SPLIT)
    with pytest.raises(ValueError, match="confirmed transfer leg"):
        charges.match_charge(books, charge_id=cid, txn_id=tid)
    charges.unsplit_charge(books, charge_id=cid)
    assert charges.match_charge(books, charge_id=cid, txn_id=tid)["status"] == "matched"


def test_a_failure_while_matching_rolls_both_sides_back(books, monkeypatch):
    cid, tid = full(books), store_txn(books)
    before = dump(books)

    def boom(*args):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(ledger, "_store_document", boom)
    with pytest.raises(sqlite3.OperationalError):
        charges.match_charge(books, charge_id=cid, txn_id=tid)
    assert dump(books) == before and not books.in_transaction


# --- unmatch and remove ---------------------------------------------------------------------

def test_unmatch_returns_the_charge_and_lists_what_stays(books):
    cid, tid = full(books), store_txn(books)
    recorded = row(books, cid)
    charges.match_charge(books, charge_id=cid, txn_id=tid)
    ledger.set_txn_note(books, txn_id=tid, note="edited later")
    before = dump(books)
    dry = charges.unmatch_charge(books, charge_id=cid, dry_run=True)
    assert dry["status"] == "dry_run" and dump(books) == before
    got = charges.unmatch_charge(books, charge_id=cid)
    assert got["status"] == "unmatched" and got["still_on_transaction"] == dry[
        "still_on_transaction"]
    assert set(got["still_on_transaction"]) == {"category", "parts", "tags", "documents",
                                                "orders"}
    assert row(books, cid) == recorded == got["charge"]
    after = dump(books)
    assert after.pop("charge_match") == [] and before.pop("charge_match") and after == before
    with pytest.raises(ValueError, match="not matched"):
        charges.unmatch_charge(books, charge_id=cid)
    got = charges.match_charge(books, charge_id=cid, txn_id=tid, keep_note="charge")
    assert got["status"] == "matched"


def test_a_posted_charge_is_frozen(books):
    cid, tid = full(books), store_txn(books)
    charges.match_charge(books, charge_id=cid, txn_id=tid)
    before = dump(books)
    ref = {"charge_id": cid, "source": "example-shop", "order": "EX-1001"}
    for call in (
        lambda: charges.update_charge(books, charge_id=cid, note="x"),
        lambda: charges.update_charge(books, charge_id=cid, add_tags=["shared"]),
        lambda: charges.split_charge(books, charge_id=cid, submission=SPLIT),
        lambda: charges.unsplit_charge(books, charge_id=cid),
        lambda: charges.record_charge_document(books, charge_id=cid, sha256=SHA_B),
        lambda: charges.detach_charge_document(books, charge_id=cid, sha256=SHA_A),
        lambda: charges.record_charge_order(books, **ref),
        lambda: charges.detach_charge_order(books, **ref),
        lambda: charges.remove_charge(books, charge_id=cid),
    ):
        with pytest.raises(ValueError, match=rf"transaction #{tid}.*pf charge unmatch"):
            call()
    assert dump(books) == before and not books.in_transaction


def test_remove_returns_the_whole_charge_and_leaves_nothing(books):
    cid = full(books)
    whole = row(books, cid)
    assert charges.remove_charge(books, charge_id=cid) == whole
    assert not any(dump(books).values())
    with pytest.raises(ValueError, match="no charge #"):
        charges.remove_charge(books, charge_id=cid)


# --- batch revert and drop-doubled-income ----------------------------------------------------

def _import(conn, write_ofx, amount="-84.00"):
    key = importer.key_path_for(conn.execute("PRAGMA database_list").fetchone()["file"])
    path = write_ofx("card.ofx", build_ofx([txn("A1", amount, "20300602")], kind="card",
                                           balance=None))
    got = importer.import_ofx(conn, path, account=CARD, key_path=key)
    return got["import_batch_id"], ledger.list_transactions(conn)[0]["txn_id"]


@pytest.mark.parametrize("what", ["receipt", "order", "nothing", "everything"])
def test_revert_needs_force_and_returns_the_charge(books, write_ofx, what):
    if what == "everything":
        cid = full(books)
    else:
        cid = rec(books)["charge_id"]
        if what == "receipt":
            charges.record_charge_document(books, charge_id=cid, sha256=SHA_A)
        if what == "order":
            charges.record_charge_order(books, charge_id=cid, source="shop", order="EX-1")
    recorded = row(books, cid)
    batch, tid = _import(books, write_ofx)
    assert "charges" not in ledger.plan_batch_revert(books, batch_id=batch)
    charges.match_charge(books, charge_id=cid, txn_id=tid)
    plan = ledger.plan_batch_revert(books, batch_id=batch)
    assert plan["charges"] == [{
        "charge_id": cid, "txn_id": tid, "charged_on": "2030-05-30", "amount_minor": -8400,
        "currency": "USD", "description": "Example Store"}]
    assert tuple(plan["removed"]) == ledger.REVERT_TABLES
    before = dump(books)
    with pytest.raises(ValueError, match=f"matched charge #{cid} on transaction #{tid}.*--force"):
        ledger.revert_import_batch(books, batch_id=batch)
    assert dump(books) == before
    done = ledger.revert_import_batch(books, batch_id=batch, force=True)
    assert done["status"] == "reverted" and done["charges"] == plan["charges"]
    assert row(books, cid) == recorded and recorded["state"] == "recorded"
    assert books.execute("PRAGMA foreign_key_check").fetchall() == []
    batch, tid = _import(books, write_ofx)
    assert candidate_ids(books, cid) == [tid]
    assert charges.match_charge(books, charge_id=cid, txn_id=tid)["status"] == "matched"


def test_drop_doubled_income_follows_the_same_rule(books, write_ofx):
    key = importer.key_path_for(books.execute("PRAGMA database_list").fetchone()["file"])
    path = write_ofx("inv.ofx", build_inv_ofx(
        [inv_entry("INCOME", "I1", "12.34", "20300601", incometype="MISC"),
         inv_entry("REINVEST", "R1", "-12.34", "20300601", incometype="MISC")],
        positions=None, availcash=None, dtasof="20300605"))
    importer.import_ofx(books, path, account="Brokerage", key_path=key)
    ids = {r["dedup_key"]: r["txn_id"] for r in books.execute("SELECT * FROM txn")}
    reinvest.restore_income(books, txn_id=ids["ofx:R1"])
    gone = books.execute("SELECT txn_id FROM txn WHERE dedup_key = 'ofx:R1#income'"
                         ).fetchone()[0]
    assert "charges" not in reinvest.plan_drop(books, txn_ids=[ids["ofx:R1"]])
    kept = rec(books, "12.34", "2030-06-01", account="Brokerage")["charge_id"]
    charges.match_charge(books, charge_id=kept, txn_id=ids["ofx:I1"])
    plan = reinvest.plan_drop(books, txn_ids=[ids["ofx:R1"]])
    assert "charges" not in plan and reinvest.drop_refusal(plan) is None
    cid = rec(books, "12.34", "2030-06-01", account="Brokerage")["charge_id"]
    charges.match_charge(books, charge_id=cid, txn_id=gone)
    plan = reinvest.plan_drop(books, txn_ids=[ids["ofx:R1"]])
    assert [(c["charge_id"], c["txn_id"]) for c in plan["charges"]] == [(cid, gone)]
    with pytest.raises(ValueError, match=f"matched charge #{cid} on transaction #{gone}"):
        reinvest.drop_doubled(books, txn_ids=[ids["ofx:R1"]])
    done = reinvest.drop_doubled(books, txn_ids=[ids["ofx:R1"]], force=True)
    assert done["status"] == "dropped" and done["charges"] == plan["charges"]
    assert [row(books, i)["state"] for i in (cid, kept)] == ["recorded", "posted"]


# --- everything else is unchanged -------------------------------------------------------------

def test_reports_balances_and_counts_ignore_recorded_charges(books):
    for n, (on, amount) in enumerate((("2026-05-02", -5000), ("2026-05-20", 90000))):
        store_txn(books, amount, on, f"r{n}")
    for on, amount in (("2026-05-01", "0.00"), ("2026-05-31", "850.00")):
        balances.add_snapshot(books, account=CARD, as_of=on, amount=amount)

    def figures():
        counts = db.status(books)["counts"]
        counts.pop("external_ref")  # every reference row, so a charge's receipt too
        return [reports.spending(books), reports.spending(books, by="tag"),
                reports.cashflow(books), reports.owner_ledger(books),
                reports.net_worth(books, as_of="2026-06-10"), balances.list_snapshots(books),
                counts, categories.list_categories(books), tags.list_tags(books),
                ledger.list_transactions(books), ledger.count_transactions(books),
                accounts.list_accounts(books), transfers.find_candidates(books)]

    before = figures()
    cid = full(books)
    rec(books, "-30.00", account=None, currency="USD", category="Travel", tags=["gift"])
    assert row(books, cid)["state"] == "recorded"
    assert figures() == before


# --- CLI ------------------------------------------------------------------------------------

def test_cli_records_lists_matches_and_reverts(pf, tmp_path, write_ofx):
    rc, out, err = pf("charge", "record", "--date", "2030-05-30", "--amount", "-84.00",
                      "--description", "Example Store", "--account", CARD, "--tag", "gift",
                      "--tag", "shared", "--category", "Household")
    assert (rc, err) == (0, "") and out.startswith("recorded charge #1")
    sub = tmp_path / "parts.json"
    sub.write_text(json.dumps(SPLIT), encoding="utf-8")
    assert "nothing written" in pf("charge", "split", "--charge", 1, "--submission", sub,
                                   "--dry-run")[1]
    assert pf("charge", "split", "--charge", 1, "--submission", sub)[0] == 0
    assert pf("charge", "record-filed", "--charge", 1, "--sha256", SHA_A, "--note", "till")[
        1] == f"recorded charge #1 filed {SHA_A}\n"
    assert pf("charge", "record-order", "--charge", 1, "--source", "shop", "--order", "EX-1")[
        1] == "recorded charge #1 order shop EX-1\n"
    assert pf("charge", "update", "--charge", 1, "--note", "kitchen", "--remove-tag",
              "shared")[0] == 0
    rc, out, _ = pf("charge", "list")
    for text in ("#1  2030-05-30", "recorded", "11 days", "-84.00 USD", CARD, "[Household]",
                 "{gift}", "note: kitchen", "part 2", f"filed {SHA_A}  till", "order shop EX-1",
                 "unsettled: 1 charge(s), -84.00 USD"):
        assert text in out, text
    batch, tid = _import(pf.conn, write_ofx)
    rc, out, _ = pf("charge", "candidates", "--charge", 1)
    assert rc == 0 and f"#{tid}  2030-06-02" in out and "difference 0.00" in out
    rc, out, _ = pf("charge", "match", "--charge", 1, "--txn", tid, "--dry-run")
    assert rc == 0 and "nothing written" in out and "carries category" in out
    rc, out, _ = pf("charge", "match", "--charge", 1, "--txn", tid)
    assert rc == 0 and out.startswith(f"matched charge #1 to txn #{tid}")
    assert f"posted as txn #{tid}" in pf("charge", "list", "--state", "posted")[1]
    assert pf("charge", "list")[1] == "no charges\n"
    rc, out, _ = pf("batch", "revert", batch, "--dry-run")
    line = f"charge #1 (matched to txn #{tid})"
    assert rc == 0 and f"{line} would return to recorded" in out
    assert f"    matched charge #1 on transaction #{tid}\n" in out
    rc, _, err = pf("batch", "revert", batch)
    assert rc == 1 and "matched charge #1" in err
    rc, out, _ = pf("batch", "revert", batch, "--force")
    assert rc == 0 and f"{line} returned to recorded" in out
    rc, out, _ = pf("charge", "remove", "--charge", 1)
    for text in ("removed charge #1", "-84.00 USD", "kitchen", "part 1", SHA_A, "EX-1", "gift"):
        assert text in out, text


def test_cli_unmatch_detach_unsplit_and_json(pf):
    cid, tid = full(pf.conn), store_txn(pf.conn)
    rc, out, _ = pf("charge", "match", "--charge", cid, "--txn", tid, "--json")
    assert rc == 0 and json.loads(out)["status"] == "matched"
    assert "nothing written" in pf("charge", "unmatch", "--charge", cid, "--dry-run")[1]
    rc, out, _ = pf("charge", "unmatch", "--charge", cid)
    assert rc == 0 and "still on txn" in out and "before the match" in out
    assert pf("charge", "detach-filed", "--charge", cid, "--sha256", SHA_A)[1] == (
        f"detached {SHA_A} from charge #{cid}\n")
    assert pf("charge", "detach-order", "--charge", cid, "--source", "example-shop", "--order",
              "EX-1001")[1] == f"detached order example-shop EX-1001 from charge #{cid}\n"
    assert "2 part(s) removed" in pf("charge", "unsplit", "--charge", cid)[1]
    rc, out, _ = pf("charge", "update", "--charge", cid, "--clear", "account", "--clear", "note",
                    "--json")
    assert rc == 0 and json.loads(out)["account"] is None
    rc, out, _ = pf("charge", "list", "--account", CARD)
    assert out == "no charges\n1 unsettled charge(s) with no account left out\n"
    assert "no account" in pf("charge", "list")[1]
    for verb in ("list", "candidates"):
        assert "charges" in json.loads(pf("charge", verb, "--json")[1])
    rc, _, err = pf("charge", "list", "--state", "pending")
    assert rc != 0 and "pending" in err
    rc, out, err = pf("charge", "remove", "--charge", 99)
    assert rc == 1 and not out and err.startswith("error: no charge #99")


def test_cli_match_shows_conflicts_and_a_rule_replacement(pf):
    cid, tid = _conflicted(pf.conn)
    rc, out, _ = pf("charge", "match", "--charge", cid, "--txn", tid, "--dry-run")
    assert rc == 0 and "a real run is refused" in out
    for text in ("--keep-category", "Travel", "Household", "--keep-note", "mine", "--keep-parts",
                 "--keep-document-notes", "other slip"):
        assert text in out, text
    keep = [x for k in KEEPS for x in ("--" + k.replace("_", "-"), "transaction")]
    assert pf("charge", "match", "--charge", cid, "--txn", tid, *keep)[0] == 0
    other = rec(pf.conn, category="Household")["charge_id"]
    ruled = store_txn(pf.conn, key="t2")
    with pf.conn:
        pf.conn.execute("UPDATE txn SET category_id = 4, category_source = 'rule', "
                        "category_rule = 'store' WHERE txn_id = ?", (ruled,))
    for extra in (("--dry-run",), ()):
        out = pf("charge", "match", "--charge", other, "--txn", ruled, *extra)[1]
        assert "replaces the category [Travel] set by rule store" in out


def test_cli_says_the_sign_may_be_wrong(pf):
    store_txn(pf.conn)
    wrong = rec(pf.conn, "84.00")["charge_id"]
    out = pf("charge", "candidates", "--charge", wrong)[1]
    assert "no candidates" in out and "1 transaction(s) would fit with the opposite sign" in out
    assert "the charge's sign may be wrong" in out
    right = rec(pf.conn)["charge_id"]
    assert "sign" not in pf("charge", "candidates", "--charge", right)[1]


def test_cli_says_a_category_changes_no_figure_on_a_split_transaction(pf):
    text = "is already split, so reports use its parts: the category changes no figure"
    cid, tid = rec(pf.conn, category="Household")["charge_id"], store_txn(pf.conn)
    match = ("charge", "match", "--charge", cid, "--txn", tid)
    assert text not in pf(*match, "--dry-run")[1]
    ledger.split_txn(pf.conn, txn_id=tid, submission=SPLIT)
    for extra in (("--dry-run",), ()):
        assert f"txn #{tid} {text}" in pf(*match, *extra)[1]


# --- docs -----------------------------------------------------------------------------------

def _section(name, heading):
    text = (ROOT / name).read_text(encoding="utf-8")
    match = re.search(rf"^{heading}\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    assert match, f"{name} has no {heading!r}"
    return " ".join(match.group(1).split())


def test_architecture_describes_the_states_and_the_room_for_pending():
    body = _section("docs/Architecture.md", "## Unsettled charges")
    for text in ("**Recorded**", "**Pending**", "**Posted**", "can be skipped", "`pending_item`",
                 "nullable unique `charge_id`", "only adds", "Disappears", "Standing alone",
                 "`charge_match`"):
        assert text in body, text


def test_agents_procedure_asks_the_owner_before_matching():
    body = _section("AGENTS.md", "## Recording an unsettled charge")
    for text in ("charge_record(", "charge_candidates(", "charge_match(", "dry_run=true",
                 "charge_split(", "charge_list", "on your own initiative", "pf charge unmatch",
                 "`opposite_sign_count`", "`category_unused`"):
        assert text in body, text
    assert "charge_candidates" in _section("AGENTS.md", "## Import procedure")
    assert "charge_candidates" in _section("AGENTS.md", "## Extraction procedure")

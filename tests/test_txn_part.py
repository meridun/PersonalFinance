"""Transaction parts (016_txn_part, #103): the migration, split / replace / unsplit, the
refusals, part tags, the transfer exclusion in both directions, the dry run, survival across a
re-import and `pf categorize`, batch revert, byte-identical output on a ledger with no parts,
the CLI and the MCP surface.

Every name, payee, label and amount here is invented; digit runs are obviously fake.
"""

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from conftest import all_migrations, build_ofx, txn
from test_category import COFFEE, NOW, _setup, _toml, _txn, run

from personalfinance import categories, cli, db, ledger, mcp_server, rules, tags, transfers

ROOT = Path(__file__).resolve().parent.parent
PART_TABLES = ("txn_part", "txn_part_tag")

# The net salary (#3, +1500.00): gross pay in, tax and a deduction out (mixed signs and kinds).
SALARY = {"parts": [
    {"amount": "1800.00", "category": "Income:Salary", "label": "gross pay"},
    {"amount": "-250.00", "category": "Food", "label": "income tax withheld"},
    {"amount": "-50.00", "category": "Food:Groceries", "label": "canteen deduction"},
]}
# The market run (#2, -50.00): groceries and coffee beans, one part tagged.
MARKET = {"parts": [
    {"amount": "-42.00", "category": "Food:Groceries", "label": "weekly groceries"},
    {"amount": "-8.00", "category": "Food:Coffee", "label": "coffee beans", "tags": ["gift"]},
]}


@pytest.fixture()
def books(conn):
    _setup(conn)
    tags.add_tag(conn, name="gift")
    tags.add_tag(conn, name="HSA")
    return conn


def _counts(conn):
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in PART_TABLES}


def _txn_table(conn):
    return [tuple(r) for r in conn.execute("SELECT * FROM txn ORDER BY txn_id")]


def _row(conn, txn_id):
    return ledger.transaction_rows(conn, [txn_id])[txn_id]


def _parts(n, total_minor):
    """``n`` parts of -1.00 except the first, which takes the rest of ``total_minor``."""
    rest = total_minor + (n - 1) * 100
    first = f"{rest / 100:.2f}"
    return {"parts": [{"amount": first, "category": "Food"}]
            + [{"amount": "-1.00", "category": "Food"} for _ in range(n - 1)]}


# --- migration ------------------------------------------------------------------------------

def test_migration_016_is_newest_and_adds_two_strict_tables(conn):
    assert all_migrations()[-1] == "016_txn_part.sql"
    assert db.applied_versions(conn)[-1] == "016_txn_part.sql"
    for table in PART_TABLES:
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()[0]
        assert sql.rstrip().endswith("STRICT")
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'idx_txn_part_tag_tag'"
                        ).fetchone() is not None


def test_migration_016_leaves_txn_untouched(tmp_path, db_path):
    import shutil
    migs = tmp_path / "migs015"
    migs.mkdir()
    for path in sorted(db.DEFAULT_MIGRATIONS_DIR.glob("*.sql")):
        if path.name < "016":
            shutil.copy(path, migs)
    conn = db.connect(db_path)
    try:
        db.migrate(conn, migs)
        conn.execute("INSERT INTO account (owner_id, name, type, created_at) "
                     "VALUES (1, 'Checking', 'checking', ?)", (NOW,))
        _txn(conn, 1, "2026-01-05", "k1", -100, payee="Synthetic payee")
        schema = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'txn'").fetchone()[0]
        before = _txn_table(conn)
        shutil.copy(db.DEFAULT_MIGRATIONS_DIR / "016_txn_part.sql", migs)
        assert db.migrate(conn, migs) == ["016_txn_part.sql"]
        assert _txn_table(conn) == before
        assert conn.execute("SELECT sql FROM sqlite_master WHERE name = 'txn'"
                            ).fetchone()[0] == schema
    finally:
        conn.close()


def test_migration_016_checks_refuse_zero_amount_and_long_label(books):
    for amount, label in ((0, None), (-100, "x" * 201), (-100, "")):
        with pytest.raises(sqlite3.IntegrityError):
            books.execute("INSERT INTO txn_part (txn_id, position, amount_minor, category_id, "
                          "label, created_at) VALUES (1, 1, ?, 1, ?, ?)", (amount, label, NOW))


# --- split, replace, unsplit ----------------------------------------------------------------

def test_split_replace_and_unsplit_never_change_the_transaction(books):
    ledger.set_txn_category(books, txn_ids=[2], category="Food")
    ledger.set_txn_tags(books, txn_ids=[2], add=["HSA"])
    ledger.set_txn_owner(books, txn_id=2, owner="Alex")
    ledger.set_txn_note(books, txn_id=2, note="weekly shop")
    table = _txn_table(books)
    fixed = _row(books, 2)

    result = ledger.split_txn(books, txn_id=2, submission=MARKET)
    assert result["status"] == "split" and result["replaced"] == 0
    assert result["parts_sum_minor"] == -5000 == result["amount_minor"]
    assert [(p["position"], p["amount_minor"], p["category"], p["label"], p["tags"])
            for p in result["parts"]] == [
        (1, -4200, "Food:Groceries", "weekly groceries", []),
        (2, -800, "Food:Coffee", "coffee beans", ["gift"])]
    assert _txn_table(books) == table and _row(books, 2) == fixed

    replaced = ledger.split_txn(books, txn_id=2, submission={"parts": [
        {"amount": "-50.00", "category": "Food:Groceries", "tags": ["HSA"]}]})
    assert replaced["replaced"] == 2 and len(replaced["parts"]) == 1
    assert _counts(books) == {"txn_part": 1, "txn_part_tag": 1}
    assert _txn_table(books) == table and _row(books, 2) == fixed

    removed = ledger.unsplit_txn(books, txn_id=2)
    assert removed == {"txn_id": 2, "removed": 1, "status": "unsplit", "category": "Food"}
    assert _counts(books) == {"txn_part": 0, "txn_part_tag": 0}
    assert _txn_table(books) == table and _row(books, 2) == fixed


def test_unsplit_without_parts_and_identical_resplit_are_refused(books):
    with pytest.raises(ValueError, match="has no parts to remove"):
        ledger.unsplit_txn(books, txn_id=2)
    ledger.split_txn(books, txn_id=2, submission=MARKET)
    before = [tuple(r) for r in books.execute("SELECT * FROM txn_part")]
    with pytest.raises(ValueError, match="already has these parts"):
        ledger.split_txn(books, txn_id=2, submission=MARKET)
    assert [tuple(r) for r in books.execute("SELECT * FROM txn_part")] == before


def test_mixed_signs_and_kinds_are_accepted_when_they_sum(books):
    result = ledger.split_txn(books, txn_id=3, submission=SALARY)
    assert [p["amount_minor"] for p in result["parts"]] == [180000, -25000, -5000]
    kinds = {c["path"]: c["kind"] for c in categories.list_categories(books)}
    assert {kinds[p["category"]] for p in result["parts"]} == {"income", "expense"}


def test_exactly_500_parts_are_accepted(books):
    result = ledger.split_txn(books, txn_id=2, submission=_parts(500, -5000))
    assert len(result["parts"]) == 500 and result["parts_sum_minor"] == -5000


def _refused(books, txn_id, submission, match):
    before = _counts(books)
    with pytest.raises(ValueError, match=match) as err:
        ledger.split_txn(books, txn_id=txn_id, submission=submission)
    assert _counts(books) == before
    return str(err.value)


@pytest.mark.parametrize("submission, match", [
    ({"parts": [{"amount": "-40.00", "category": "Food"}]}, "do not sum"),
    ({"parts": [{"amount": "-50.00", "category": "Food:Nope"}]}, "no category"),
    ({"parts": [{"amount": "-50.00", "category": "Food", "tags": ["nope"]}]}, "no tag"),
    ({"parts": [{"amount": "-50.00", "category": "Food", "tags": ["gift", "GIFT"]}]},
     "duplicate"),
    ({"parts": [{"amount": "-50.00", "category": "Food", "label": "x" * 201}]}, "200"),
    ({"parts": [{"amount": "-50.00", "category": "Food", "label": "a\x1bb"}]}, "control"),
    ({"parts": [{"amount": "-50.00", "category": "Food", "label": "order 123456789"}]},
     "9 or more digits"),
    ({"parts": [{"amount": "-50.00", "category": "Food", "label": "   "}]}, "blank"),
    ({"parts": []}, "at least one"),
    ({"parts": [{"amount": "0.00", "category": "Food"},
                {"amount": "-50.00", "category": "Food"}]}, "non-zero"),
    ({"parts": [{"amount": -50, "category": "Food"}]}, "string"),
    ({"parts": [{"amount": "-50.00"}]}, "category"),
    ({"parts": [{"category": "Food"}]}, "amount"),
    ({"parts": [{"amount": "-50.00", "category": "Food", "qty": 1}]}, "unknown key"),
    ({"parts": [{"amount": "-50.00", "category": "Food"}], "extra": 1}, "unknown key"),
    ({}, "parts"),
    ([], "object"),
])
def test_bad_submissions_are_refused_and_nothing_is_stored(books, submission, match):
    message = _refused(books, 2, submission, match)
    assert "123456789" not in message


def test_more_than_500_parts_are_refused(books):
    _refused(books, 2, _parts(501, -5000), "500")


def test_sum_refusal_names_both_totals(books):
    message = _refused(books, 2, {"parts": [{"amount": "-40.00", "category": "Food"}]},
                       "do not sum")
    assert "-40.00" in message and "-50.00" in message and "nothing stored" in message


def test_unknown_txn_transfer_leg_and_investment_row_are_refused(books):
    _refused(books, 99, MARKET, "no transaction #99")
    a = _txn(books, 1, "2026-01-20", "t1", -1000)
    b = _txn(books, 2, "2026-01-20", "t2", 1000)
    transfers.link_pair(books, txn_ids=[a, b])
    _refused(books, a, {"parts": [{"amount": "-10.00", "category": "Food"}]},
             "confirmed transfer leg")
    _refused(books, b, {"parts": [{"amount": "10.00", "category": "Food"}]},
             "confirmed transfer leg")
    with books:
        books.execute("INSERT INTO txn_investment (txn_id, action, internal, created_at) "
                      "VALUES (6, 'income', 0, ?)", (NOW,))
    _refused(books, 6, {"parts": [{"amount": "-9.99", "category": "Food"}]},
             "investment-statement")


# --- part tags ------------------------------------------------------------------------------

def test_part_tags_are_separate_from_transaction_tags(books):
    ledger.split_txn(books, txn_id=2, submission=MARKET)
    assert _row(books, 2)["tags"] == []
    # `--tag` matches part tags too (#104): #2 is listed through its part's tag.
    assert [r["txn_id"] for r in ledger.list_transactions(books, tag="gift")] == [2]
    ledger.set_txn_tags(books, txn_ids=[2], add=["HSA"])
    ledger.set_txn_tags(books, txn_ids=[2], remove=["HSA"])
    shown = ledger.get_transaction(books, txn_id=2)
    assert shown["tags"] == [] and shown["parts"][1]["tags"] == ["gift"]
    assert _counts(books)["txn_part_tag"] == 1


# --- dry run --------------------------------------------------------------------------------

def test_dry_run_writes_nothing_and_reports_the_parts_and_sum(books):
    result = ledger.split_txn(books, txn_id=2, submission=MARKET, dry_run=True)
    assert result["status"] == "dry_run" and result["parts_sum_minor"] == -5000
    assert len(result["parts"]) == 2
    assert _counts(books) == {"txn_part": 0, "txn_part_tag": 0}


def test_dry_run_still_refuses(books):
    with pytest.raises(ValueError, match="do not sum"):
        ledger.split_txn(books, txn_id=2, dry_run=True,
                         submission={"parts": [{"amount": "-1.00", "category": "Food"}]})


# --- atomic replace -------------------------------------------------------------------------

def test_failed_replace_leaves_the_previous_parts(books, monkeypatch):
    ledger.split_txn(books, txn_id=2, submission=MARKET)
    before = [tuple(r) for r in books.execute("SELECT * FROM txn_part ORDER BY 1")]
    tags_before = [tuple(r) for r in books.execute("SELECT * FROM txn_part_tag ORDER BY 1, 2")]

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("simulated failure mid-replace")

    monkeypatch.setattr(ledger, "_insert_parts", boom)
    with pytest.raises(sqlite3.OperationalError):
        ledger.split_txn(books, txn_id=2, submission={"parts": [
            {"amount": "-50.00", "category": "Food"}]})
    assert not books.in_transaction
    assert [tuple(r) for r in books.execute("SELECT * FROM txn_part ORDER BY 1")] == before
    assert [tuple(r) for r in books.execute(
        "SELECT * FROM txn_part_tag ORDER BY 1, 2")] == tags_before


# --- transfers, both directions -------------------------------------------------------------

@pytest.fixture()
def pairs(books):
    """Two unambiguous candidate pairs: #7 (Checking -10.00) / #8 (Card +10.00) and #9
    (Checking -20.00) / #10 (Card +20.00)."""
    ids = [_txn(books, 1, "2026-02-01", "p1", -1000), _txn(books, 2, "2026-02-01", "p2", 1000),
           _txn(books, 1, "2026-03-01", "p3", -2000), _txn(books, 2, "2026-03-01", "p4", 2000)]
    assert ids == [7, 8, 9, 10]
    return books


def test_link_pair_refuses_a_leg_with_parts(pairs):
    ledger.split_txn(pairs, txn_id=8, submission={"parts": [
        {"amount": "6.00", "category": "Food"}, {"amount": "4.00", "category": "Food"}]})
    for order in ([7, 8], [8, 7]):
        with pytest.raises(ValueError) as err:
            transfers.link_pair(pairs, txn_ids=order)
        assert "transaction #8 has parts" in str(err.value)
        assert "pf txn unsplit --txn 8" in str(err.value) and "nothing linked" in str(err.value)
    assert pairs.execute("SELECT COUNT(*) FROM transfer_link").fetchone()[0] == 0
    assert not pairs.in_transaction
    ledger.unsplit_txn(pairs, txn_id=8)
    assert transfers.link_pair(pairs, txn_ids=[7, 8])["out"]["txn_id"] == 7


def test_link_pair_names_the_lower_id_when_both_legs_have_parts(pairs):
    ledger.split_txn(pairs, txn_id=7, submission={"parts": [{"amount": "-10.00",
                                                             "category": "Food"}]})
    ledger.split_txn(pairs, txn_id=8, submission={"parts": [{"amount": "10.00",
                                                             "category": "Food"}]})
    with pytest.raises(ValueError, match="transaction #7 has parts"):
        transfers.link_pair(pairs, txn_ids=[8, 7])


def test_link_unambiguous_skips_and_counts_pairs_with_parts(pairs):
    ledger.split_txn(pairs, txn_id=7, submission={"parts": [{"amount": "-10.00",
                                                             "category": "Food"}]})
    result = transfers.link_unambiguous(pairs)
    assert [(link["out"]["txn_id"], link["in"]["txn_id"]) for link in result["linked"]] == [
        (9, 10)]
    assert result["parts_skipped"] == 1 and result["ambiguous_skipped"] == 0
    ledger.unsplit_txn(pairs, txn_id=7)
    again = transfers.link_unambiguous(pairs)
    assert [link["out"]["txn_id"] for link in again["linked"]] == [7]
    assert again["parts_skipped"] == 0


def test_dismiss_of_a_pair_with_parts_still_works(pairs):
    ledger.split_txn(pairs, txn_id=7, submission={"parts": [{"amount": "-10.00",
                                                             "category": "Food"}]})
    assert transfers.dismiss_pair(pairs, txn_ids=[7, 8])["already_dismissed"] is False


# --- survival -------------------------------------------------------------------------------

def test_parts_survive_reimport_and_categorize(capsys, tmp_path, write_ofx):
    db_path = tmp_path / "data" / "pf.db"
    assert run(capsys, "--db", db_path, "migrate")[0] == 0
    conn = db.connect(db_path)
    _setup(conn)
    tags.add_tag(conn, name="gift")
    conn.close()
    stmt = write_ofx("jan.ofx", build_ofx([txn("C1", amt="-4.50", name="CORNER COFFEE #12")]))
    assert run(capsys, "--db", db_path, "import", stmt, "--account", "Checking")[0] == 0
    conn = db.connect(db_path)
    try:
        tid = conn.execute("SELECT txn_id FROM txn WHERE import_batch_id = 1").fetchone()[0]
        ledger.split_txn(conn, txn_id=tid, submission={"parts": [
            {"amount": "-3.00", "category": "Food:Coffee", "label": "latte"},
            {"amount": "-1.50", "category": "Food", "label": "pastry", "tags": ["gift"]}]})
        parts = ledger.get_transaction(conn, txn_id=tid)["parts"]
    finally:
        conn.close()
    rc, out, _ = run(capsys, "--db", db_path, "import", stmt, "--account", "Checking", "--json")
    assert rc == 0 and json.loads(out)["counts"]["new"] == 0
    rules_file = tmp_path / "private" / "rules.toml"
    rules_file.parent.mkdir()
    rules_file.write_text(_toml(COFFEE), encoding="utf-8")
    conn = db.connect(db_path)
    try:
        assert ledger.get_transaction(conn, txn_id=tid)["parts"] == parts
        rules.categorize(conn, rules_file=rules_file)
        row = ledger.get_transaction(conn, txn_id=tid)
        assert row["category"] == "Food:Coffee" and row["parts"] == parts
    finally:
        conn.close()


# --- list, show, byte-identical output ------------------------------------------------------

def test_parts_key_only_on_rows_with_parts(books):
    assert all("parts" not in r for r in ledger.list_transactions(books))
    ledger.split_txn(books, txn_id=2, submission=MARKET)
    rows = {r["txn_id"]: r for r in ledger.list_transactions(books)}
    assert [p["label"] for p in rows[2]["parts"]] == ["weekly groceries", "coffee beans"]
    assert all("parts" not in r for t, r in rows.items() if t != 2)
    assert ledger.get_transaction(books, txn_id=1)["parts"] == []
    with pytest.raises(ValueError, match="no transaction #99"):
        ledger.get_transaction(books, txn_id=99)


@pytest.fixture()
def pf(capsys, tmp_path):
    db_path = tmp_path / "data" / "pf.db"

    def call(*argv):
        return run(capsys, "--db", db_path, *argv)

    assert call("migrate")[0] == 0
    conn = db.connect(db_path)
    _setup(conn)
    tags.add_tag(conn, name="gift")
    conn.close()
    call.db_path = db_path
    return call


def _submission(tmp_path, data, name="parts.json"):
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


OUTPUTS = (("txn", "list"), ("report", "spending"), ("report", "spending", "--by", "tag"),
           ("report", "cashflow"), ("report", "cashflow", "--by", "tag"),
           ("report", "owner-ledger"), ("report", "net-worth", "--as-of", "2026-12-31"),
           ("status",), ("tag", "list"))


def _capture(pf):
    out = {}
    for argv in OUTPUTS:
        for extra in ((), ("--json",)):
            rc, text, err = pf(*argv, *extra)
            assert rc == 0, (argv, err)
            out[argv + extra] = text
    return out


def test_no_parts_gives_byte_identical_list_and_report_output(pf, tmp_path):
    before = _capture(pf)
    path = _submission(tmp_path, MARKET)
    assert pf("txn", "split", "--txn", 2, "--submission", path)[0] == 0
    during = _capture(pf)
    # Spending reads parts while itemized (#104); balances and tag lists do not. Cash flow's
    # captures change by design too (the parts note, the --by tag rows), so they are not
    # compared here.
    for extra in ((), ("--json",)):
        assert during[("report", "spending") + extra] != before[("report", "spending") + extra]
    unchanged = [k for k in before if k[:2] in (("report", "owner-ledger"),
                                                ("report", "net-worth"))
                 or k[0] in ("status", "tag")]
    assert {k: during[k] for k in unchanged} == {k: before[k] for k in unchanged}
    assert during[("txn", "list")] != before[("txn", "list")]
    assert pf("txn", "unsplit", "--txn", 2)[0] == 0
    assert _capture(pf) == before


def test_cli_split_dry_run_show_list_and_unsplit(pf, tmp_path):
    path = _submission(tmp_path, MARKET)
    rc, out, _ = pf("txn", "split", "--txn", 2, "--submission", path, "--dry-run")
    lines = out.splitlines()
    assert rc == 0
    assert lines[0] == "dry run: txn #2 -50.00 USD: 2 part(s) sum -50.00 USD - nothing written"
    assert lines[1] == "  part 1  -42.00 USD  [Food:Groceries]  weekly groceries"
    assert lines[2] == "  part 2  -8.00 USD  [Food:Coffee]  {gift}  coffee beans"
    assert pf("txn", "show", "--txn", 2)[1].splitlines()[1] == "  no parts"

    rc, out, _ = pf("txn", "split", "--txn", 2, "--submission", path)
    assert rc == 0 and out.splitlines()[0] == "txn #2: 2 part(s) set"
    line = next(x for x in pf("txn", "list")[1].splitlines() if x.startswith("#2 "))
    assert line.endswith("  (2 parts)")
    rows = json.loads(pf("txn", "list", "--json")[1])
    assert [len(r["parts"]) for r in rows if "parts" in r] == [2]

    rc, out, _ = pf("txn", "show", "--txn", 2)
    assert rc == 0 and out.splitlines()[0].startswith("#2  2026-01-06")
    assert out.splitlines()[1:] == lines[1:3]
    shown = json.loads(pf("txn", "show", "--txn", 2, "--json")[1])
    assert shown["txn_id"] == 2 and len(shown["parts"]) == 2

    other = _submission(tmp_path, {"parts": [{"amount": "-50.00", "category": "Food"}]}, "b.json")
    rc, out, _ = pf("txn", "split", "--txn", 2, "--submission", other, "--json")
    assert rc == 0 and json.loads(out)["replaced"] == 2

    rc, out, _ = pf("txn", "unsplit", "--txn", 2)
    assert rc == 0 and out.strip() == "txn #2: 1 part(s) removed; it is uncategorized"
    rc, out, err = pf("txn", "unsplit", "--txn", 2)
    assert rc == 1 and "has no parts to remove" in err


def test_cli_refused_split_does_not_echo_and_exits_1(pf, tmp_path):
    path = _submission(tmp_path, {"parts": [
        {"amount": "-50.00", "category": "Food", "label": "card 123456789"}]})
    rc, out, err = pf("txn", "split", "--txn", 2, "--submission", path)
    assert rc == 1 and "error:" in err and "123456789" not in out + err
    rc, _, err = pf("txn", "split", "--txn", 2, "--submission", tmp_path / "missing.json")
    assert rc == 1 and "not found" in err


def test_cli_bulk_confirm_prints_the_parts_skipped_line_only_when_non_zero(pf, tmp_path):
    conn = db.connect(pf.db_path)
    try:
        for key, account, day, amount in (("p1", 1, "2026-02-01", -1000),
                                          ("p2", 2, "2026-02-01", 1000),
                                          ("p3", 1, "2026-03-01", -2000),
                                          ("p4", 2, "2026-03-01", 2000)):
            _txn(conn, account, day, key, amount)
    finally:
        conn.close()
    path = _submission(tmp_path, {"parts": [{"amount": "-10.00", "category": "Food"}]})
    assert pf("txn", "split", "--txn", 7, "--submission", path)[0] == 0
    rc, out, _ = pf("transfer", "confirm", "--all-unambiguous")
    assert rc == 0 and "skipped 1 pair(s) with parts on a leg" in out
    assert "linked 1, ambiguous groups left for you 0" in out
    assert pf("txn", "unsplit", "--txn", 7)[0] == 0
    rc, out, _ = pf("transfer", "confirm", "--all-unambiguous")
    assert rc == 0 and "skipped" not in out
    rc, out, _ = pf("transfer", "confirm", "--all-unambiguous", "--json")
    assert json.loads(out) == {"linked": [], "ambiguous_skipped": 0, "parts_skipped": 0}


def test_cli_explicit_confirm_of_a_split_leg_is_refused(pf, tmp_path):
    conn = db.connect(pf.db_path)
    try:
        _txn(conn, 1, "2026-02-01", "p1", -1000)
        _txn(conn, 2, "2026-02-01", "p2", 1000)
    finally:
        conn.close()
    path = _submission(tmp_path, {"parts": [{"amount": "10.00", "category": "Food"}]})
    assert pf("txn", "split", "--txn", 8, "--submission", path)[0] == 0
    rc, _, err = pf("transfer", "confirm", "--txn", 7, "--txn", 8)
    assert rc == 1 and "pf txn unsplit --txn 8" in err


# --- batch revert ---------------------------------------------------------------------------

def test_batch_revert_blocks_on_parts_and_force_removes_them(capsys, tmp_path, write_ofx):
    db_path = tmp_path / "data" / "pf.db"
    assert run(capsys, "--db", db_path, "migrate")[0] == 0
    conn = db.connect(db_path)
    _setup(conn)
    tags.add_tag(conn, name="gift")
    conn.close()
    stmt = write_ofx("jan.ofx", build_ofx([txn("C1", amt="-4.50", name="CORNER COFFEE #12")]))
    assert run(capsys, "--db", db_path, "import", stmt, "--account", "Checking")[0] == 0
    conn = db.connect(db_path)
    try:
        tid = conn.execute("SELECT txn_id FROM txn WHERE import_batch_id = 1").fetchone()[0]
        ledger.split_txn(conn, txn_id=tid, submission={"parts": [
            {"amount": "-3.00", "category": "Food:Coffee", "tags": ["gift"]},
            {"amount": "-1.50", "category": "Food"}]})
        part_ids = [r[0] for r in conn.execute("SELECT txn_part_id FROM txn_part ORDER BY 1")]
        plan = ledger.plan_batch_revert(conn, batch_id=1)
        assert plan["blockers"]["parts"] == [tid]
        assert plan["removed"]["txn_part"] == part_ids
        assert plan["removed"]["txn_part_tag"] == [[part_ids[0], 1]]
        with pytest.raises(ValueError, match=f"parts #{tid}"):
            ledger.revert_import_batch(conn, batch_id=1)
        assert _counts(conn) == {"txn_part": 2, "txn_part_tag": 1}
    finally:
        conn.close()
    rc, out, _ = run(capsys, "--db", db_path, "batch", "revert", 1, "--dry-run")
    assert rc == 0 and f"  txn_part_tag 1: #{part_ids[0]}/#1" in out
    assert f"  txn_part 2: #{part_ids[0]}, #{part_ids[1]}" in out and f"parts: #{tid}" in out
    rc, out, _ = run(capsys, "--db", db_path, "--backup-dir", tmp_path / "backups", "batch",
                     "revert", 1, "--force")
    assert rc == 0
    conn = db.connect(db_path)
    try:
        assert _counts(conn) == {"txn_part": 0, "txn_part_tag": 0}
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()


# --- MCP ------------------------------------------------------------------------------------

@pytest.fixture()
def live(tmp_path, monkeypatch):
    db_path = tmp_path / "data" / "pf.db"
    conn = db.connect(db_path)
    db.migrate(conn)
    _setup(conn)
    tags.add_tag(conn, name="gift")
    conn.close()
    monkeypatch.setenv("PF_DB", str(db_path))
    return db_path


def _live_counts(db_path):
    conn = db.connect_readonly(db_path)
    try:
        return _counts(conn)
    finally:
        conn.close()


def test_mcp_split_dry_run_then_write_and_list(live):
    assert "txn_split" in mcp_server.WRITE_TOOLS
    dry = mcp_server.txn_split(2, MARKET["parts"], dry_run=True)
    assert dry["status"] == "dry_run" and dry["parts_sum_minor"] == -5000
    assert _live_counts(live) == {"txn_part": 0, "txn_part_tag": 0}
    done = mcp_server.txn_split(2, MARKET["parts"])
    assert done["status"] == "split" and _live_counts(live) == {"txn_part": 2, "txn_part_tag": 1}
    conn = mcp_server._connect()
    try:
        rows = {r["txn_id"]: r for r in mcp_server.txn_list(conn)}
    finally:
        conn.close()
    assert len(rows[2]["parts"]) == 2
    assert all("parts" not in r for t, r in rows.items() if t != 2)


@pytest.mark.parametrize("args", [
    (2, [{"amount": "-1.00", "category": "Food"}], False),
    (2, [{"amount": "-50.00", "category": "Food", "label": "card 123456789"}], False),
    (99, [{"amount": "-50.00", "category": "Food"}], False),
    (2, MARKET["parts"], "yes"),
])
def test_mcp_bad_split_is_a_tool_error(live, args):
    with pytest.raises(mcp_server.ToolError) as err:
        mcp_server.txn_split(*args)
    assert "123456789" not in str(err.value)
    assert _live_counts(live) == {"txn_part": 0, "txn_part_tag": 0}


def test_mcp_registered_tool_shape():
    pytest.importorskip("mcp.server.fastmcp")
    tools = {t.name: t for t in asyncio.run(mcp_server.build_server().list_tools())}
    tool = tools["txn_split"]
    assert tool.annotations.readOnlyHint is False and tool.annotations.destructiveHint is True
    assert set(tool.inputSchema["properties"]) == {"txn_id", "parts", "dry_run"}


# --- docs -----------------------------------------------------------------------------------

def test_docs_name_parts():
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "txn_split" in agents and "## Itemizing a transaction" in agents
    arch = (ROOT / "docs" / "Architecture.md").read_text(encoding="utf-8")
    assert "016_txn_part.sql" in arch and "txn_part_tag" in arch
    assert cli is not None

"""Pairing a REINVEST with the INCOME entry of the same distribution (personalfinance.reinvest),
and the verbs for income already stored twice: `pf txn list-doubled-income`,
`drop-doubled-income` and `restore-reinvest-income`.

The import table that uses the pairing is tested in test_importer.py. All values are invented."""

import json
import sqlite3

import pytest
from conftest import FAKE_CUSIP2, build_inv_ofx, inv_entry

from personalfinance import (
    accounts,
    backup,
    categories,
    cli,
    db,
    importer,
    ledger,
    mcp_server,
    reinvest,
    tags,
    transfers,
)
from personalfinance.reinvest import Entry, pair_income

FUND = ("CUSIP", "000000AA1")


def e(id_, day, amount=1234, key=FUND):
    return Entry(id_, key, amount, day)


@pytest.mark.parametrize("gap", [-5, -3, 0, 3, 5])
def test_pairs_up_to_five_days_apart_either_way(gap):
    assert reinvest.PAIR_DAYS == 5
    assert pair_income([e(1, 100)], [e(2, 100 + gap)]) == {1: 2}


@pytest.mark.parametrize("income", [
    e(2, 94), e(2, 106), e(2, 100, amount=1235), e(2, 100, amount=-1234),
    e(2, 100, key=("CUSIP", "000000BB2")), e(2, 100, key=("ISIN", "000000AA1"))])
def test_no_pair(income):
    assert pair_income([e(1, 100)], [income]) == {}


def test_no_key_or_no_amount_never_pairs():
    assert pair_income([e(1, 100, key=None)], [e(2, 100, key=None)]) == {}
    assert pair_income([e(1, 100, amount=0)], [e(2, 100, amount=0)]) == {}
    assert pair_income([e(1, 100, amount=-5)], [e(2, 100, amount=-5)]) == {}
    assert pair_income([], [e(2, 100)]) == {} == pair_income([e(1, 100)], [])


def test_nearest_date_wins_over_entry_order():
    assert pair_income([e(1, 100)], [e(2, 97), e(3, 101)]) == {1: 3}
    assert pair_income([e(1, 98), e(2, 100)], [e(3, 100)]) == {2: 3}


def test_ties_go_to_the_first_reinvestment_then_the_earlier_income_then_income_order():
    assert pair_income([e(1, 100), e(2, 100)], [e(3, 100)]) == {1: 3}
    assert pair_income([e(1, 100)], [e(2, 102), e(3, 98)]) == {1: 3}
    assert pair_income([e(1, 100)], [e(2, 100), e(3, 100)]) == {1: 2}


def test_each_entry_is_used_once():
    assert pair_income([e(1, 100), e(2, 100), e(3, 100)], [e(4, 100), e(5, 101)]) == {1: 4, 2: 5}
    assert pair_income([e(1, 100)], [e(4, 100), e(5, 100)]) == {1: 4}


def test_many_equal_entries_pair_in_order():
    n = 50_000  # must stay linear: a hostile file may repeat one entry this often
    got = pair_income([e(i, 100) for i in range(n)], [e(n + i, 103) for i in range(n)])
    assert got == {i: n + i for i in range(n)}


# --- rows already stored: list, drop, restore -----------------------------------------------

def _entry(kind, fitid, total, dt, **kwargs):
    return inv_entry(kind, fitid, total, dt, **{"incometype": "MISC", **kwargs})


def income(fitid="I1", total="12.34", dt="20260115", **kwargs):
    return _entry("INCOME", fitid, total, dt, **kwargs)


def reinvestment(fitid="R1", total="-12.34", dt="20260115", **kwargs):
    return _entry("REINVEST", fitid, total, dt, **kwargs)


@pytest.fixture()
def load(conn, write_ofx):
    """Import the entries as one new file (every file's bytes differ)."""
    accounts.add_account(conn, name="Brokerage", type="investment")
    accounts.add_account(conn, name="Pension", type="retirement")
    accounts.add_account(conn, name="Checking", type="checking")
    made = []

    def call(*entries, account="Brokerage"):
        made.append(1)
        path = write_ofx(f"f{len(made)}.ofx", build_inv_ofx(
            list(entries), positions=None, availcash=None, dtasof=f"202602{len(made):02d}",
            acctid=f"5555{len(account):04d}"))
        key = importer.key_path_for(conn.execute("PRAGMA database_list").fetchone()["file"])
        result = importer.import_ofx(conn, path, account=account, key_path=key)
        assert result["status"] == "imported"
        return result
    return call


def tid(conn, key, account="Brokerage"):
    row = conn.execute("SELECT txn_id FROM txn JOIN account USING (account_id) "
                       "WHERE dedup_key = ? AND name = ?", ("ofx:" + key, account)).fetchone()
    return row and row[0]


def keys(conn, account="Brokerage"):
    return [r[0][4:] for r in conn.execute(
        "SELECT dedup_key FROM txn JOIN account USING (account_id) WHERE name = ? "
        "ORDER BY txn_id", (account,))]


def double(conn, load, *, n=1, dt="20260118"):
    """Doubled income as the old importer stored it: import the pair, put the row back."""
    load(income(f"I{n}"), reinvestment(f"R{n}", dt=dt))
    reinvest.restore_income(conn, txn_id=tid(conn, f"R{n}"))
    assert tid(conn, f"R{n}#income") is not None
    return tid(conn, f"R{n}")


def dump(conn):
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2")]
            for t in ledger.REVERT_TABLES}


def pf(capsys, db_path, *argv):
    rc = cli.main(["--db", str(db_path), *map(str, argv)])
    out = capsys.readouterr()
    return rc, out.out, out.err


def food(conn, kind="expense", name="Food"):
    categories.add_category(conn, name=name, kind=kind)
    return name


def checking_leg(conn, amount):
    with conn:
        return conn.execute(
            "INSERT INTO txn (account_id, posted_on, amount_minor, dedup_key, created_at) "
            "SELECT account_id, '2026-01-15', ?, 'csv:leg', '2026-01-15T00:00:00+00:00' "
            "FROM account WHERE name = 'Checking'", (amount,)).lastrowid


def edit(conn, kind, txn_id):
    """One owner edit (a :data:`ledger.REVERT_BLOCKERS` key) on an income row of 12.34 that
    leaves it counted as income (a transfer link does not)."""
    if kind == "manual_category":
        ledger.set_txn_category(conn, txn_ids=[txn_id],
                                category=food(conn, "income", "Dividends"))
    elif kind == "note":
        ledger.set_txn_note(conn, txn_id=txn_id, note="checked")
    elif kind == "owner_override":
        accounts.add_owner(conn, name="Partner")
        ledger.set_txn_owner(conn, txn_id=txn_id, owner="Partner")
    elif kind == "manual_tag":
        tags.add_tag(conn, name="Trip")
        ledger.set_txn_tags(conn, txn_ids=[txn_id], add=["Trip"])
    elif kind == "transfer_link":
        transfers.link_pair(conn, txn_ids=[checking_leg(conn, -1234), txn_id])
    elif kind == "transfer_dismissal":
        transfers.dismiss_pair(conn, txn_ids=[checking_leg(conn, -1234), txn_id])
    else:
        add_part(conn, txn_id, food(conn, "income", "Dividends"))


def add_part(conn, txn_id, category):
    """`pf txn split` refuses investment rows, so a part can only be there by hand."""
    with conn:
        conn.execute("INSERT INTO txn_part (txn_id, position, amount_minor, category_id, "
                     "created_at) SELECT ?, 1, 1234, category_id, '2026-01-15T00:00:00+00:00' "
                     "FROM category WHERE name = ?", (txn_id, category))


def rule_category(conn, txn_id, category):
    with conn:
        conn.execute("UPDATE txn SET category_source = 'rule', category_rule = 'r1', category_id "
                     "= (SELECT category_id FROM category WHERE name = ?) WHERE txn_id = ?",
                     (category, txn_id))


# --- listing ---

def test_listing_names_an_old_double_with_its_batch_and_file(conn, load):
    # Inserted row by row, not through restore_income: the shape the old importer wrote.
    result = load(income(), reinvestment(dt="20260118"))
    with conn:
        new = conn.execute(
            "INSERT INTO txn (account_id, posted_on, amount_minor, currency, description, payee, "
            "import_batch_id, dedup_key, created_at) SELECT account_id, posted_on, "
            "-amount_minor, currency, 'INCOME MISC (reinvested)', payee, import_batch_id, "
            "dedup_key || '#income', created_at FROM txn WHERE dedup_key = 'ofx:R1'").lastrowid
        conn.execute("INSERT INTO txn_investment (txn_id, action, internal, created_at) "
                     "VALUES (?, 'income', 0, '2026-01-15T00:00:00+00:00')", (new,))
    (row,) = reinvest.list_doubled(conn)
    payee = conn.execute("SELECT payee FROM txn WHERE txn_id = ?", (new,)).fetchone()[0]
    assert row == {
        "account": "Brokerage", "currency": "USD", "amount_minor": 1234, "payee": payee,
        "reinvest_txn_id": tid(conn, "R1"), "reinvest_posted_on": "2026-01-18",
        "synthesized_txn_id": new, "income_txn_id": tid(conn, "I1"),
        "income_posted_on": "2026-01-15", "import_batch_id": result["import_batch_id"],
        "original_filename": "f1.ofx"}


def test_correct_rows_are_not_listed(conn, load):
    load(income(), reinvestment())
    load(reinvestment("R2", total="-5.00"))
    assert reinvest.list_doubled(conn) == []


def test_income_used_by_a_single_reinvestment_makes_no_double(conn, load):
    load(income(), reinvestment("R1"), reinvestment("R2"))
    assert keys(conn) == ["I1", "R1", "R2#income", "R2"]
    assert reinvest.list_doubled(conn) == []


def test_listing_matches_only_income_of_the_same_security_and_account(conn, load):
    load(reinvestment())
    load(income("I2", secid=FAKE_CUSIP2), inv_entry("RETOFCAP", "I3", "12.34", "20260115"))
    load(income("I4"), account="Pension")
    assert reinvest.list_doubled(conn) == []


def test_listing_is_newest_first_and_filters_by_account(conn, load):
    old = double(conn, load, n=1, dt="20260116")
    new = double(conn, load, n=2, dt="20260117")
    load(reinvestment("P1"), account="Pension")
    load(income("P2"), account="Pension")
    pension = tid(conn, "P1", "Pension")
    ids = [r["reinvest_txn_id"] for r in reinvest.list_doubled(conn)]
    assert ids == [new, old, pension]
    assert [r["reinvest_txn_id"] for r in reinvest.list_doubled(conn, account="Pension")] == [
        pension]
    with pytest.raises(ValueError, match="no account named"):
        reinvest.list_doubled(conn, account="Nowhere")


def test_cli_listing(conn, load, capsys, db_path):
    rc, out, _ = pf(capsys, db_path, "txn", "list-doubled-income")
    assert rc == 0 and out == "no reinvestment has its income stored twice\n"
    r = double(conn, load)
    rc, out, _ = pf(capsys, db_path, "txn", "list-doubled-income", "--account", "Brokerage")
    assert rc == 0 and out.startswith(f"#{r}  2026-01-18  12.34 USD  Brokerage  ")
    assert f"#{tid(conn, 'R1#income')} (from the REINVEST entry, batch #1 f1.ofx)" in out
    assert f"#{tid(conn, 'I1')} (INCOME entry, 2026-01-15)" in out
    rc, out, _ = pf(capsys, db_path, "txn", "list-doubled-income", "--json")
    assert rc == 0 and json.loads(out) == reinvest.list_doubled(conn)


def test_reinvestment_then_pair_then_income_alone_is_recovered(conn, load):
    load(reinvestment(dt="20260118"))
    load(income(), reinvestment(dt="20260118"))
    assert reinvest.list_doubled(conn) == []
    warned = load(income())
    assert any("income twice" in w for w in warned["warnings"])
    (row,) = reinvest.list_doubled(conn)
    reinvest.drop_doubled(conn, txn_ids=[row["reinvest_txn_id"]])
    assert keys(conn) == ["R1", "I1"] and reinvest.list_doubled(conn) == []


# --- drop ---

def test_drop_removes_only_the_synthesized_row(conn, load):
    r = double(conn, load)
    # Three rows of the same batch, each edited, and one in a transfer link.
    load(income("I8", "8.00"), inv_entry("INVBANKTRAN", "C1", "20.00"),
         reinvestment("R9", "-9.00"))
    with conn:  # one batch, as if a single file had held them all
        conn.execute("UPDATE txn SET import_batch_id = 1 WHERE import_batch_id = 2")
    i8, c1, r9 = tid(conn, "I8"), tid(conn, "C1"), tid(conn, "R9#income")
    ledger.set_txn_category(conn, txn_ids=[i8], category=food(conn))
    tags.add_tag(conn, name="Trip")
    ledger.set_txn_tags(conn, txn_ids=[r9], add=["Trip"])
    ledger.set_txn_note(conn, txn_id=r, note="keep")
    transfers.link_pair(conn, txn_ids=[checking_leg(conn, -2000), c1])
    gone = tid(conn, "R1#income")
    before = dump(conn)
    result = reinvest.drop_doubled(conn, txn_ids=[r])
    assert result["status"] == "dropped"
    assert {t: ids for t, ids in result["removed"].items() if ids} == {
        "txn": [gone], "txn_investment": [gone]}
    after = dump(conn)
    assert after.pop("txn") == [row for row in before.pop("txn") if row[0] != gone]
    assert after.pop("txn_investment") == [
        row for row in before.pop("txn_investment") if row[0] != gone]
    assert after == before
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("kind", list(ledger.REVERT_BLOCKERS))
def test_owner_edit_on_the_removed_row_needs_force(conn, load, kind):
    r = double(conn, load)
    gone = tid(conn, "R1#income")
    edit(conn, kind, gone)
    plan = reinvest.plan_drop(conn, txn_ids=[r])
    assert {k: v for k, v in plan["blockers"].items() if v} == {kind: [gone]}
    before = dump(conn)
    with pytest.raises(ValueError, match=f"{ledger.REVERT_BLOCKERS[kind]} #{gone}.*--force"):
        reinvest.drop_doubled(conn, txn_ids=[r])
    assert dump(conn) == before and not conn.in_transaction
    assert reinvest.drop_doubled(conn, txn_ids=[r], force=True)["status"] == "dropped"
    assert keys(conn) == ["I1", "R1"]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("kind", [k for k in ledger.REVERT_BLOCKERS if k != "transfer_link"])
def test_owner_edit_on_the_kept_row_needs_force(conn, load, kind):
    r = double(conn, load)
    kept = tid(conn, "I1")
    edit(conn, kind, kept)
    plan = reinvest.plan_drop(conn, txn_ids=[r])
    assert {k: v for k, v in plan["kept_blockers"].items() if v} == {kind: [kept]}
    assert plan["kept_not_counted"] == [] and not any(plan["blockers"].values())
    before = dump(conn)
    with pytest.raises(ValueError, match=f"{ledger.REVERT_BLOCKERS[kind]} #{kept}.*--force"):
        reinvest.drop_doubled(conn, txn_ids=[r])
    assert dump(conn) == before
    assert reinvest.drop_doubled(conn, txn_ids=[r], force=True)["status"] == "dropped"
    assert keys(conn) == ["I1", "R1"]


@pytest.mark.parametrize("how", ["manual", "rule", "part", "expense", "transfer_link"])
def test_kept_row_not_counted_as_income_refuses_even_with_force(conn, load, how):
    r = double(conn, load)
    kept = tid(conn, "I1")
    name = food(conn, "expense" if how == "expense" else "transfer", "Moved")
    if how in ("manual", "expense"):
        ledger.set_txn_category(conn, txn_ids=[kept], category=name)
    elif how == "rule":
        rule_category(conn, kept, name)
    elif how == "part":
        add_part(conn, kept, name)
    else:
        edit(conn, "transfer_link", kept)
    assert reinvest.plan_drop(conn, txn_ids=[r])["kept_not_counted"] == [kept]
    before = dump(conn)
    for force in (False, True):
        with pytest.raises(ValueError, match=f"#{kept}.*not count.*nothing changed"):
            reinvest.drop_doubled(conn, txn_ids=[r], force=force)
    assert dump(conn) == before


def test_dropping_equal_pairs_one_at_a_time_never_loses_income(conn, load):
    # After the first drop the freed reinvestment takes the INCOME row that no longer counts,
    # which would leave a counted one for the second and one income for two distributions.
    a, b = double(conn, load, n=1, dt="20260115"), double(conn, load, n=2, dt="20260115")
    moved = tid(conn, "I1")
    ledger.set_txn_category(conn, txn_ids=[moved], category=food(conn, "transfer", "Moved"))
    assert reinvest.drop_doubled(conn, txn_ids=[b])["status"] == "dropped"
    with pytest.raises(ValueError, match=f"#{moved}.*not count"):
        reinvest.drop_doubled(conn, txn_ids=[a], force=True)
    ledger.set_txn_category(conn, txn_ids=[moved], category=None)
    assert reinvest.drop_doubled(conn, txn_ids=[a])["status"] == "dropped"
    assert keys(conn) == ["I1", "R1", "I2", "R2"]


def test_each_id_has_one_outcome(conn, load, capsys, db_path):
    single = tid(conn, "R1") if load(income(), reinvestment()) else None
    unpaired = tid(conn, "R2") if load(reinvestment("R2", "-5.00")) else None
    doubled = double(conn, load, n=3)
    plan = reinvest.plan_drop(conn, txn_ids=[single, doubled])
    assert [p["outcome"] for p in plan["pairs"]] == ["already_single", "remove"]
    assert plan["pairs"][1] == {**reinvest.list_doubled(conn)[0], "outcome": "remove"}
    before = dump(conn)
    with pytest.raises(ValueError, match=f"#{unpaired} .*no stored INCOME.*nothing changed"):
        reinvest.drop_doubled(conn, txn_ids=[doubled, unpaired], force=True)
    for other in (999, tid(conn, "I1"), tid(conn, "R3#income")):
        with pytest.raises(ValueError, match=f"#{other} .*list-doubled-income"):
            reinvest.drop_doubled(conn, txn_ids=[doubled, other], force=True)
    with pytest.raises(ValueError, match="only once"):
        reinvest.plan_drop(conn, txn_ids=[doubled, doubled])
    assert dump(conn) == before


def test_several_ids_go_together_and_one_refusal_stops_all(conn, load):
    a, b = double(conn, load, n=1), double(conn, load, n=2)
    note_on = tid(conn, "R2#income")
    ledger.set_txn_note(conn, txn_id=note_on, note="checked")
    before = dump(conn)
    with pytest.raises(ValueError, match="note"):
        reinvest.drop_doubled(conn, txn_ids=[a, b])
    assert dump(conn) == before
    ledger.set_txn_note(conn, txn_id=note_on, note=None)
    result = reinvest.drop_doubled(conn, txn_ids=[a, b])
    assert len(result["removed"]["txn"]) == 2 and keys(conn) == ["I1", "R1", "I2", "R2"]


def test_receipt_and_order_on_the_removed_row_go_with_it(conn, load):
    r = double(conn, load)
    gone = tid(conn, "R1#income")
    ledger.record_txn_document(conn, txn_id=gone, sha256="ab" * 32, note="slip")
    ledger.record_txn_order(conn, txn_id=gone, source="shop", order="X-1")
    result = reinvest.drop_doubled(conn, txn_ids=[r])
    assert len(result["removed"]["external_ref"]) == 2
    assert len(result["removed"]["txn_document_note"]) == 1
    assert conn.execute("SELECT COUNT(*) FROM external_ref WHERE entity_type = 'txn'"
                        ).fetchone()[0] == 0
    assert dump(conn)["txn_document_note"] == []


def test_failure_part_way_rolls_back(conn, load):
    a, b = double(conn, load, n=1), double(conn, load, n=2)
    before = dump(conn)
    conn.execute(f"CREATE TEMP TRIGGER boom BEFORE DELETE ON main.txn "
                 f"WHEN OLD.txn_id = {tid(conn, 'R2#income')} "
                 "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
    with pytest.raises(sqlite3.DatabaseError, match="synthetic failure"):
        reinvest.drop_doubled(conn, txn_ids=[a, b])
    conn.execute("DROP TRIGGER temp.boom")
    assert dump(conn) == before and not conn.in_transaction


def test_cli_drop_dry_run_then_real_then_again(conn, load, capsys, db_path, tmp_path):
    r = double(conn, load)
    gone, kept = tid(conn, "R1#income"), tid(conn, "I1")
    backups = tmp_path / "backups"
    argv = ("--backup-dir", backups, "txn", "drop-doubled-income", "--txn", r)
    before = dump(conn)
    rc, out, _ = pf(capsys, db_path, *argv, "--dry-run")
    assert rc == 0 and out.startswith("dry run: nothing written\n")
    assert f"would remove income row #{gone}, 12.34 USD; income row #{kept} stays" in out
    assert f"  txn 1: #{gone}" in out and "refused" not in out
    rc, out, _ = pf(capsys, db_path, *argv, "--dry-run", "--json")
    plan = json.loads(out)
    assert rc == 0 and plan["status"] == "planned" and plan["snapshot"] is None
    assert dump(conn) == before and not backups.exists()

    rc, out, err = pf(capsys, db_path, *argv)
    assert rc == 0, err
    (snapshot,) = backup.list_snapshots(backups)
    assert out.splitlines()[0] == f"snapshot {snapshot}" and "removed income row" in out
    old = sqlite3.connect(snapshot)
    try:
        assert old.execute("SELECT COUNT(*) FROM txn WHERE txn_id = ?", (gone,)).fetchone()[0]
    finally:
        old.close()
    assert keys(conn) == ["I1", "R1"]

    after = dump(conn)
    rc, out, _ = pf(capsys, db_path, *argv)
    assert rc == 0 and "nothing to remove" in out and "snapshot" not in out
    rc, out, _ = pf(capsys, db_path, *argv, "--json")
    again = json.loads(out)
    assert again["status"] == "nothing_to_drop" and again["snapshot"] is None
    assert again["removed"].keys() == plan["removed"].keys()
    assert again["blockers"].keys() == plan["blockers"].keys() == set(ledger.REVERT_BLOCKERS)
    assert dump(conn) == after and backup.list_snapshots(backups) == [snapshot]


def test_cli_drop_refusals_write_nothing(conn, load, capsys, db_path, tmp_path, monkeypatch):
    r = double(conn, load)
    backups = tmp_path / "backups"
    drop = ("txn", "drop-doubled-income", "--txn", r)
    before = dump(conn)
    rc, _, err = pf(capsys, db_path, *drop)
    assert rc == 1 and "backup" in err and "nothing changed" in err
    ledger.set_txn_note(conn, txn_id=tid(conn, "R1#income"), note="checked")
    noted = dump(conn)
    rc, out, _ = pf(capsys, db_path, *drop, "--dry-run")
    assert rc == 0 and "a real run is refused: " in out and "note #" in out
    rc, _, err = pf(capsys, db_path, "--backup-dir", backups, *drop)
    assert rc == 1 and "--force" in err and not backups.exists()
    assert dump(conn) == noted != before

    def boom(path):
        raise db.DbError("synthetic verify failure")
    monkeypatch.setattr(backup, "verify_snapshot", boom)
    rc, _, err = pf(capsys, db_path, "--backup-dir", backups, *drop, "--force")
    assert rc == 1 and "synthetic verify failure" in err and dump(conn) == noted
    monkeypatch.undo()
    rc, _, err = pf(capsys, db_path, "--backup-dir", backups, *drop, "--force")
    assert rc == 0 and keys(conn) == ["I1", "R1"], err


def test_drop_says_when_the_kept_row_is_uncategorized(conn, load, capsys, db_path, tmp_path):
    r = double(conn, load)
    gone, kept = tid(conn, "R1#income"), tid(conn, "I1")
    argv = ("--backup-dir", tmp_path / "backups", "txn", "drop-doubled-income", "--txn", r)
    assert reinvest.plan_drop(conn, txn_ids=[r])["kept_uncategorized"] == []  # neither has one
    name = food(conn, "income", "Dividends")
    rule_category(conn, gone, name)
    line = f"the income row that stays, #{kept}, is uncategorized"
    rc, out, _ = pf(capsys, db_path, *argv, "--dry-run")
    assert rc == 0 and line in out
    rc, out, _ = pf(capsys, db_path, *argv, "--dry-run", "--json")
    assert json.loads(out)["kept_uncategorized"] == [kept]
    rule_category(conn, kept, name)
    assert reinvest.plan_drop(conn, txn_ids=[r])["kept_uncategorized"] == []
    with conn:
        conn.execute("UPDATE txn SET category_id = NULL, category_source = NULL, "
                     "category_rule = NULL WHERE txn_id = ?", (kept,))
    rc, out, _ = pf(capsys, db_path, *argv)
    assert rc == 0 and line in out and keys(conn) == ["I1", "R1"]


# --- restore ---

def income_rows(conn):
    return sorted(tuple(r) for r in conn.execute(
        "SELECT t.posted_on, t.amount_minor, t.currency, t.payee, t.description, t.dedup_key, "
        "t.category_id, v.action, v.internal, v.units_text, v.unit_price_text "
        "FROM txn t JOIN txn_investment v USING (txn_id) JOIN account a USING (account_id) "
        "WHERE a.name = 'Brokerage' AND t.dedup_key LIKE '%R_%'"))


@pytest.mark.parametrize("kwargs", [
    {"memo": "Reinvestment: long-term"}, {"memo": None}, {"incometype": None, "memo": "Plain"},
    {"incometype": None, "memo": None}, {"total": "12.34"}])
def test_restore_writes_the_row_an_unpaired_import_stores(conn, load, kwargs):
    entry = reinvestment(units="0.617", price="20.00", **kwargs)
    first = load(entry)
    unpaired = income_rows(conn)
    assert len(unpaired) == 2
    ledger.revert_import_batch(conn, batch_id=first["import_batch_id"])
    paired = load(income(), entry)
    r = tid(conn, "R1")
    result = reinvest.restore_income(conn, txn_id=r)
    assert result["status"] == "restored"
    assert result["synthesized_txn_id"] == tid(conn, "R1#income")
    assert income_rows(conn) == unpaired
    assert conn.execute("SELECT import_batch_id FROM txn WHERE txn_id = ?",
                        (result["synthesized_txn_id"],)).fetchone()[0] == (
        paired["import_batch_id"])


def test_restore_undoes_a_drop_and_a_second_run_is_a_no_op(conn, load, capsys, db_path):
    r = double(conn, load)
    before = income_rows(conn)
    reinvest.drop_doubled(conn, txn_ids=[r])
    dropped = dump(conn)
    restore = ("txn", "restore-reinvest-income", "--txn", r)
    rc, out, _ = pf(capsys, db_path, *restore, "--dry-run")
    assert rc == 0 and out.startswith("dry run: would add") and dump(conn) == dropped
    rc, out, _ = pf(capsys, db_path, *restore)
    assert rc == 0 and "added income row #" in out and "no category until" in out
    assert income_rows(conn) == before
    again = dump(conn)
    rc, out, _ = pf(capsys, db_path, *restore)
    assert rc == 0 and "nothing to restore" in out
    rc, out, _ = pf(capsys, db_path, *restore, "--json")
    assert json.loads(out)["status"] == "nothing_to_restore" and dump(conn) == again


def test_restore_refuses_anything_but_an_ofx_reinvestment(conn, load):
    double(conn, load)
    with conn:
        extracted = conn.execute(
            "INSERT INTO txn (account_id, posted_on, amount_minor, dedup_key, created_at) "
            "VALUES (1, '2026-01-15', -500, 'ext:abc#1', '2026-01-15T00:00:00+00:00')").lastrowid
        conn.execute("INSERT INTO txn_investment (txn_id, action, internal, created_at) "
                     "VALUES (?, 'reinvest', 1, '2026-01-15T00:00:00+00:00')", (extracted,))
    before = dump(conn)
    for other in (999, tid(conn, "I1"), tid(conn, "R1#income"), extracted):
        with pytest.raises(ValueError, match=f"#{other} .*nothing changed"):
            reinvest.restore_income(conn, txn_id=other)
        with pytest.raises(ValueError, match=f"#{other} "):
            reinvest.plan_drop(conn, txn_ids=[other])
    assert dump(conn) == before


def test_restore_refuses_when_another_row_holds_the_key(conn, load):
    load(income("R1#income", dt="20260112"), reinvestment("R1"))
    before = dump(conn)
    with pytest.raises(ValueError, match=f"#{tid(conn, 'R1#income')}.*nothing changed"):
        reinvest.restore_income(conn, txn_id=tid(conn, "R1"))
    assert dump(conn) == before and not conn.in_transaction


def test_the_verbs_have_no_mcp_tool():
    names = " ".join(mcp_server.TOOL_NAMES)
    assert "doubled" not in names and "restore" not in names and "reinvest" not in names

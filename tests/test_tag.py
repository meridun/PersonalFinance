"""Transaction tags (007_tag): the migration, tag verbs, per-transaction set and clear, the
`txn list` filter, rule tagging, the report filter and grouping, the CLI and the MCP surface.

Every name, payee, tag and rule here is invented.
"""

import json
import shutil
import sqlite3

import pytest
from conftest import all_migrations, build_ofx, txn
from test_category import COFFEE, NOW, _setup, _toml, _txn, run

from personalfinance import categories, db, ledger, mcp_server, reports, rules, tags


@pytest.fixture()
def books(conn):
    _setup(conn)
    return conn


@pytest.fixture()
def tagged(books):
    """Tags trip, hsa and errand (no links yet)."""
    for name in ("trip", "hsa", "errand"):
        tags.add_tag(books, name=name)
    return books


@pytest.fixture()
def rules_path(tmp_path):
    path = tmp_path / "private" / "rules.toml"
    path.parent.mkdir()

    def write(*entries):
        path.write_text(_toml(*entries), encoding="utf-8")
        return path
    return write


def _links(conn):
    return {(r["txn_id"], r["name"]): (r["source"], r["rule"]) for r in conn.execute(
        "SELECT x.txn_id, g.name, x.source, x.rule FROM txn_tag x "
        "JOIN tag g ON g.tag_id = x.tag_id")}


def _categories(conn):
    return {r["txn_id"]: (r["category_id"], r["category_source"], r["category_rule"])
            for r in conn.execute("SELECT txn_id, category_id, category_source, category_rule "
                                  "FROM txn")}


TRIP = {"label": "trip-tag", "match": "coffee", "tags": ["trip"]}
HSA = {"label": "hsa-tag", "match": "corner", "tags": ["hsa"]}


# --- migration ------------------------------------------------------------------------------

def test_migration_007_on_a_populated_006_database(tmp_path, db_path):
    migs = tmp_path / "migs006"
    migs.mkdir()
    for path in sorted(db.DEFAULT_MIGRATIONS_DIR.glob("00[1-6]_*.sql")):
        shutil.copy(path, migs)
    conn = db.connect(db_path)
    try:
        assert len(db.migrate(conn, migs)) == 6
        conn.execute("INSERT INTO account (owner_id, name, type, created_at) "
                     "VALUES (1, 'Checking', 'checking', ?)", (NOW,))
        _txn(conn, 1, "2026-01-05", "k1", -100)
        _txn(conn, 1, "2026-01-06", "k2", 250)
        before = [tuple(r) for r in conn.execute("SELECT * FROM txn ORDER BY txn_id")]
        objects = {(r["type"], r["name"]): r["sql"] for r in conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}

        shutil.copy(db.DEFAULT_MIGRATIONS_DIR / "007_tag.sql", migs)
        assert db.migrate(conn, migs) == ["007_tag.sql"]

        assert [tuple(r) for r in conn.execute("SELECT * FROM txn ORDER BY txn_id")] == before
        after = {(r["type"], r["name"]): r["sql"] for r in conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
        assert {k: after[k] for k in objects} == objects
        for table in ("tag", "txn_tag"):
            assert "STRICT" in after[("table", table)]
        assert ("index", "idx_txn_tag_tag") in after
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        conn.execute("INSERT INTO tag (name, name_key, created_at) VALUES ('Trip', 'trip', ?)",
                     (NOW,))
        insert = ("INSERT INTO txn_tag (txn_id, tag_id, source, rule, created_at) "
                  "VALUES (1, 1, ?, ?, ?)")
        for source, rule in (("rule", None), ("manual", "r"), ("other", None)):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(insert, (source, rule, NOW))
        conn.execute(insert, ("rule", "r", NOW))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO tag (name, name_key, created_at) "
                         "VALUES ('TRIP', 'trip', ?)", (NOW,))
    finally:
        conn.close()


def test_cli_migrate_upgrades_and_status_ignores_tags(capsys, tmp_path):
    db_path = tmp_path / "pf.db"
    assert run(capsys, "--db", db_path, "migrate")[0] == 0
    rc, out, _ = run(capsys, "--db", db_path, "status", "--json")
    result = json.loads(out)
    assert rc == 0 and result["schema_version"] == all_migrations()[-1]
    assert "tag" not in result["counts"] and "txn_tag" not in result["counts"]


# --- tag verbs ------------------------------------------------------------------------------

def test_add_list_rename(books):
    added = tags.add_tag(books, name="  Trip ")
    assert added == {"tag_id": 1, "name": "Trip", "txn_count": 0}
    tags.add_tag(books, name="hsa")
    assert [t["name"] for t in tags.list_tags(books)] == ["hsa", "Trip"]
    assert tags.tag_id(books, "TRIP") == 1
    ledger.set_txn_tags(books, txn_ids=[1, 2], add=["Trip"])
    renamed = tags.rename_tag(books, tag="trip", to="Travel")
    assert renamed == {"tag_id": 1, "name": "Travel", "txn_count": 2}
    assert {k for k in _links(books)} == {(1, "Travel"), (2, "Travel")}
    assert tags.rename_tag(books, tag="travel", to="TRAVEL")["name"] == "TRAVEL"  # case only
    with pytest.raises(ValueError, match="already called"):
        tags.rename_tag(books, tag="TRAVEL", to="TRAVEL")
    with pytest.raises(ValueError, match="already exists"):
        tags.rename_tag(books, tag="TRAVEL", to="HSA")


def test_duplicates_and_bad_names_refused(books):
    tags.add_tag(books, name="Straße")
    for dup in ("STRASSE", "straße", "Straße"):
        with pytest.raises(ValueError, match="already exists"):
            tags.add_tag(books, name=dup)
    tags.add_tag(books, name="for:alex")  # ':' is allowed in a flat name
    for bad in ("", "   ", "Co‮ffee", "a\u001b[31m"):
        with pytest.raises(ValueError):
            tags.add_tag(books, name=bad)
    assert len(tags.list_tags(books)) == 2


def test_tag_id_never_creates(books):
    with pytest.raises(ValueError, match="pf tag add"):
        tags.tag_id(books, "nope")
    assert tags.list_tags(books) == []


# --- set / clear ----------------------------------------------------------------------------

def test_set_and_clear_never_touch_the_category(tagged):
    ledger.set_txn_category(tagged, txn_ids=[1], category="Food:Coffee")
    cats = _categories(tagged)
    rows = ledger.set_txn_tags(tagged, txn_ids=[1, 2], add=["trip", "hsa"])
    assert [r["txn_id"] for r in rows] == [1, 2]
    assert [t["name"] for t in rows[0]["tags"]] == ["hsa", "trip"]
    assert rows[0]["tags"][0] == {"name": "hsa", "source": "manual", "rule": None}
    ledger.set_txn_tags(tagged, txn_ids=[1], remove=["hsa"])
    ledger.set_txn_tags(tagged, txn_ids=[2], remove=["trip", "hsa"])
    assert _categories(tagged) == cats
    assert set(_links(tagged)) == {(1, "trip")}
    listed = {r["txn_id"]: r["tags"] for r in ledger.list_transactions(tagged)}
    assert listed[2] == [] and [t["name"] for t in listed[1]] == ["trip"]
    assert listed[1][0]["source"] == "manual"


def test_set_tags_is_all_or_nothing_and_refuses_no_ops(tagged):
    with pytest.raises(ValueError, match="no tag"):
        ledger.set_txn_tags(tagged, txn_ids=[1], add=["trip", "nope"])
    with pytest.raises(ValueError, match="no transaction #99"):
        ledger.set_txn_tags(tagged, txn_ids=[1, 99], add=["trip"])
    assert _links(tagged) == {}
    with pytest.raises(ValueError, match="nothing to change"):
        ledger.set_txn_tags(tagged, txn_ids=[1], remove=["trip"])
    with pytest.raises(ValueError, match="both"):
        ledger.set_txn_tags(tagged, txn_ids=[1], add=["trip"], remove=["TRIP"])
    with pytest.raises(ValueError, match="add or remove"):
        ledger.set_txn_tags(tagged, txn_ids=[1])
    with pytest.raises(ValueError, match="only once"):
        ledger.set_txn_tags(tagged, txn_ids=[1, 1], add=["trip"])
    ledger.set_txn_tags(tagged, txn_ids=[1], add=["trip"])
    with pytest.raises(ValueError, match="nothing to change"):
        ledger.set_txn_tags(tagged, txn_ids=[1], add=["trip"])


def test_manual_add_converts_a_rule_link(tagged, rules_path):
    rules.categorize(tagged, rules_file=rules_path(TRIP))
    assert _links(tagged)[(1, "trip")] == ("rule", "trip-tag")
    ledger.set_txn_tags(tagged, txn_ids=[1], add=["trip"])
    assert _links(tagged)[(1, "trip")] == ("manual", None)


# --- txn list --tag -------------------------------------------------------------------------

def test_txn_list_tag_filter_combines(tagged):
    ledger.set_txn_category(tagged, txn_ids=[1, 2], category="Food:Coffee")
    ledger.set_txn_tags(tagged, txn_ids=[1, 3, 6], add=["trip"])
    ids = [r["txn_id"] for r in ledger.list_transactions(tagged, tag="TRIP")]
    assert ids == [6, 3, 1]
    assert [r["txn_id"] for r in ledger.list_transactions(
        tagged, tag="trip", category="Food:Coffee")] == [1]
    assert [r["txn_id"] for r in ledger.list_transactions(
        tagged, tag="trip", uncategorized=True)] == [6, 3]
    assert [r["txn_id"] for r in ledger.list_transactions(
        tagged, tag="trip", owner="Primary")] == [6, 3, 1]
    assert ledger.list_transactions(tagged, tag="trip", owner="Alex") == []
    with pytest.raises(ValueError, match="no tag"):
        ledger.list_transactions(tagged, tag="nope")


# --- rules ----------------------------------------------------------------------------------

@pytest.mark.parametrize(("value", "message"), [
    ("trip", "'tags' must be an array"),
    ([], "'tags' must be an array"),
    ([""], "'tags' must be an array"),
    (["nope"], "no tag"),
    (["trip", "TRIP"], "duplicate tag"),
])
def test_rule_tags_are_validated(tagged, rules_path, value, message):
    with pytest.raises(rules.RulesError, match=message):
        rules.load_rules(tagged, rules_path({"label": "x", "match": "y", "tags": value}))


def test_rule_needs_category_or_tags(tagged, rules_path):
    with pytest.raises(rules.RulesError,
                       match="missing required key 'category' \\(a rule needs 'category', "
                             "'tags' or both\\)"):
        rules.load_rules(tagged, rules_path({"label": "x", "match": "y"}))


def test_tag_only_rule_does_not_block_a_category_rule(tagged, rules_path):
    result = rules.categorize(tagged, rules_file=rules_path(TRIP, HSA, COFFEE))
    assert _categories(tagged)[1] == (2, "rule", "coffee")
    assert _categories(tagged)[4] == (2, "rule", "coffee")
    assert _links(tagged) == {(1, "trip"): ("rule", "trip-tag"), (4, "trip"): ("rule", "trip-tag"),
                              (1, "hsa"): ("rule", "hsa-tag"), (4, "hsa"): ("rule", "hsa-tag")}
    assert result["counts"]["assigned"] == 2
    assert result["tag_counts"] == {"added": 4, "removed": 0, "relabelled": 0, "unchanged": 0,
                                    "manual_kept": 0}
    assert result["rules"] == [{"label": "trip-tag", "matched": 2},
                               {"label": "hsa-tag", "matched": 2},
                               {"label": "coffee", "matched": 2}]
    again = rules.categorize(tagged, rules_file=rules_path(TRIP, HSA, COFFEE))
    assert again["tag_counts"]["unchanged"] == 4 and again["tag_counts"]["added"] == 0


def test_matchless_tag_rule_adds_tags_and_does_not_block_category(tagged, rules_path):
    card_trip = {"label": "card-trip", "account": "Card", "tags": ["trip"]}
    rules.categorize(tagged, rules_file=rules_path(card_trip, COFFEE))
    assert _links(tagged) == {(4, "trip"): ("rule", "card-trip"),
                              (5, "trip"): ("rule", "card-trip")}
    assert _categories(tagged)[4] == (2, "rule", "coffee")
    assert _categories(tagged)[1] == (2, "rule", "coffee")
    assert _categories(tagged)[5] == (None, None, None)


def test_rule_with_category_and_tags(tagged, rules_path):
    rules.categorize(tagged, rules_file=rules_path({**COFFEE, "tags": ["trip"]}))
    assert _categories(tagged)[1] == (2, "rule", "coffee")
    assert _links(tagged)[(1, "trip")] == ("rule", "coffee")


def test_rule_tags_removed_and_relabelled(tagged, rules_path):
    other = {"label": "other-trip", "match": "kiosk", "tags": ["trip"]}
    rules.categorize(tagged, rules_file=rules_path(TRIP, other))
    assert _links(tagged)[(4, "trip")] == ("rule", "trip-tag")
    result = rules.categorize(tagged, rules_file=rules_path(other))
    assert _links(tagged) == {(4, "trip"): ("rule", "other-trip")}
    assert result["tag_counts"]["removed"] == 1 and result["tag_counts"]["relabelled"] == 1
    rules.categorize(tagged, rules_file=rules_path(COFFEE))
    assert _links(tagged) == {}


def _tag_change(tag, change, old, new):
    return {"tag": tag, "change": change, "old_rule": old, "new_rule": new}


def test_dry_run_lists_tag_removed_and_relabelled(tagged, rules_path):
    other = {"label": "other-trip", "match": "kiosk", "tags": ["trip"]}
    rules.categorize(tagged, rules_file=rules_path(TRIP, other))
    before = _links(tagged)
    dry = rules.categorize(tagged, rules_file=rules_path(other, HSA), dry_run=True)
    assert _links(tagged) == before
    listed = {r["txn_id"]: r for r in dry["rows"]}
    assert [r["txn_id"] for r in dry["rows"]] == [1, 4]
    assert listed[1]["tag_changes"] == [_tag_change("hsa", "added", None, "hsa-tag"),
                                        _tag_change("trip", "removed", "trip-tag", None)]
    assert listed[4]["tag_changes"] == [_tag_change("hsa", "added", None, "hsa-tag"),
                                        _tag_change("trip", "relabelled", "trip-tag",
                                                    "other-trip")]
    assert all(r["category_change"] is None and r["old_category"] is None
               and r["new_category"] is None for r in dry["rows"])


def test_dry_run_manual_category_row_only_for_tags(tagged, rules_path):
    ledger.set_txn_category(tagged, txn_ids=[1, 2], category="Food:Groceries")
    dry = rules.categorize(tagged, rules_file=rules_path(TRIP, COFFEE), dry_run=True)
    listed = {r["txn_id"]: r for r in dry["rows"]}
    assert set(listed) == {1, 4}
    assert listed[1]["category_change"] is None
    assert (listed[1]["old_category"], listed[1]["new_category"]) == (None, None)
    assert listed[1]["tag_changes"] == [_tag_change("trip", "added", None, "trip-tag")]
    assert listed[4]["category_change"] == "assigned"
    assert listed[4]["new_category"] == "Food:Coffee" and listed[4]["new_rule"] == "coffee"


def test_manual_tags_win(tagged, rules_path):
    ledger.set_txn_tags(tagged, txn_ids=[1, 2], add=["trip"])
    result = rules.categorize(tagged, rules_file=rules_path(TRIP))
    assert _links(tagged) == {(1, "trip"): ("manual", None), (2, "trip"): ("manual", None),
                              (4, "trip"): ("rule", "trip-tag")}
    assert result["tag_counts"]["manual_kept"] == 1
    rules.categorize(tagged, rules_file=rules_path(COFFEE))
    assert _links(tagged) == {(1, "trip"): ("manual", None), (2, "trip"): ("manual", None)}


def test_rule_tags_apply_to_manually_categorized_rows(tagged, rules_path):
    ledger.set_txn_category(tagged, txn_ids=[1], category="Food:Groceries")
    result = rules.categorize(tagged, rules_file=rules_path(TRIP, COFFEE))
    assert _categories(tagged)[1] == (3, "manual", None)
    assert _links(tagged)[(1, "trip")] == ("rule", "trip-tag")
    assert result["counts"]["manual_skipped"] == 1


def test_back_tagging_scopes_and_dry_run(tagged, rules_path):
    path = rules_path(TRIP)
    dry = rules.categorize(tagged, rules_file=path, dry_run=True)
    assert dry["tag_counts"]["added"] == 2 and _links(tagged) == {}
    rules.categorize(tagged, rules_file=path, since="2026-01-08")
    assert set(_links(tagged)) == {(4, "trip")}
    rules.categorize(tagged, rules_file=rules_path(HSA), account="Checking")
    assert set(_links(tagged)) == {(4, "trip"), (1, "hsa")}


def test_import_applies_rule_tags(capsys, tmp_path, rules_path, write_ofx):
    db_path = tmp_path / "data" / "pf.db"
    assert run(capsys, "--db", db_path, "migrate")[0] == 0
    conn = db.connect(db_path)
    _setup(conn)
    tags.add_tag(conn, name="trip")
    conn.close()
    stmt = write_ofx("jan.ofx", build_ofx([txn("C1", amt="-4.50", name="CORNER COFFEE #12"),
                                           txn("C2", amt="-1.00", name="Elsewhere")]))
    rc, out, _ = run(capsys, "--db", db_path, "--rules-file", rules_path(TRIP), "import", stmt,
                     "--account", "Checking", "--json")
    assert rc == 0 and json.loads(out)["categorized"] == 0
    conn = db.connect(db_path)
    try:
        batch = {r["txn_id"] for r in conn.execute(
            "SELECT txn_id FROM txn WHERE import_batch_id = 1")}
        assert {(t, n) for (t, n) in _links(conn)} == {(min(batch), "trip")}
    finally:
        conn.close()


# --- reports --------------------------------------------------------------------------------

@pytest.fixture()
def report_books(tagged):
    """Uncategorized: outflows 1 (-450), 2 (-5000), 4 (-300), 6 (-999); inflows 3, 5.
    trip on 1 and 2; hsa on 2 and 6."""
    ledger.set_txn_tags(tagged, txn_ids=[1, 2], add=["trip"])
    ledger.set_txn_tags(tagged, txn_ids=[2, 6], add=["hsa"])
    return tagged


def test_spending_tag_filter_matches_sql(report_books):
    result = reports.spending(report_books, tag="TRIP")
    expected = -report_books.execute(
        "SELECT SUM(t.amount_minor) FROM txn t JOIN txn_tag x ON x.txn_id = t.txn_id "
        "JOIN tag g ON g.tag_id = x.tag_id WHERE g.name = 'trip' AND t.amount_minor < 0"
    ).fetchone()[0]
    assert result["tag"] == "trip" and result["currencies"][0]["total_minor"] == expected
    with pytest.raises(ValueError, match="no tag"):
        reports.spending(report_books, tag="nope")


def test_spending_by_tag_is_non_additive(report_books):
    plain = reports.spending(report_books)
    result = reports.spending(report_books, by="tag")
    group = result["currencies"][0]
    assert result["by"] == "tag" and result["tag"] is None
    assert group["total_minor"] == plain["currencies"][0]["total_minor"] == 6749
    assert [(r["tag"], r["spend_minor"], r["txn_count"]) for r in group["rows"]] == [
        ("hsa", 5999, 2), ("trip", 5450, 2), (reports.UNTAGGED, 300, 1)]
    assert group["rows"][1]["share_pct"] == round(100 * 5450 / 6749, 1)
    assert any("non-additive" in n for n in result["notes"])
    with pytest.raises(ValueError, match="category or tag"):
        reports.spending(report_books, by="owner")


def test_spending_without_grouping_is_unchanged(report_books):
    result = reports.spending(report_books)
    assert result["by"] == "category" and result["tag"] is None
    assert [r["category"] for r in result["currencies"][0]["rows"]] == ["(uncategorized)"]


def test_cashflow_tag_filter_and_grouping(report_books):
    filtered = reports.cashflow(report_books, tag="hsa")
    assert filtered["tag"] == "hsa" and filtered["by"] == "month"
    assert filtered["currencies"][0]["totals"] == {"income_minor": 0, "expenses_minor": -5999,
                                                   "net_minor": -5999,
                                                   "transfers_in_minor": 0,
                                                   "transfers_out_minor": 0,
                                                   "transfer_line_count": 0}
    plain = reports.cashflow(report_books)
    grouped = reports.cashflow(report_books, by="tag")
    g = grouped["currencies"][0]
    assert "months" not in g and g["totals"] == plain["currencies"][0]["totals"]
    assert [(r["tag"], r["income_minor"], r["expenses_minor"], r["net_minor"], r["txn_count"])
            for r in g["tags"]] == [("hsa", 0, -5999, -5999, 2), ("trip", 0, -5450, -5450, 2),
                                    (reports.UNTAGGED, 152000, -300, 151700, 3)]
    with pytest.raises(ValueError, match="month or tag"):
        reports.cashflow(report_books, by="category")


def test_cashflow_by_tag_reports_transfer_kind_rows_separately(report_books):
    """#2 (-5000, tagged trip and hsa) is a transfer: both tag rows show it, totals once."""
    categories.add_category(report_books, name="Moves", kind="transfer")
    ledger.set_txn_category(report_books, txn_ids=[2], category="Moves")

    def flow(row):
        return tuple(row.get(key) for key in (
            "income_minor", "expenses_minor", "net_minor", "transfers_in_minor",
            "transfers_out_minor", "transfer_line_count"))

    group = reports.cashflow(report_books, by="tag")["currencies"][0]
    assert [(r["tag"], flow(r), r["txn_count"]) for r in group["tags"]] == [
        ("hsa", (0, -999, -999, 0, -5000, 1), 2),
        ("trip", (0, -450, -450, 0, -5000, 1), 2),
        (reports.UNTAGGED, (152000, -300, 151700, 0, 0, 0), 3)]
    assert flow(group["totals"]) == (152000, -1749, 150251, 0, -5000, 1)
    assert group["totals"] == reports.cashflow(report_books)["currencies"][0]["totals"]
    filtered = reports.cashflow(report_books, tag="trip")["currencies"][0]
    assert flow(filtered["totals"]) == (0, -450, -450, 0, -5000, 1)


# --- CLI ------------------------------------------------------------------------------------

@pytest.fixture()
def pf(capsys, tmp_path):
    db_path = tmp_path / "data" / "pf.db"

    def call(*argv):
        return run(capsys, "--db", db_path, *argv)

    assert call("migrate")[0] == 0
    conn = db.connect(db_path)
    _setup(conn)
    conn.close()
    call.db_path = db_path
    return call


def test_cli_tag_verbs_and_set_tags(pf):
    rc, out, _ = pf("tag", "add", "--name", "trip")
    assert rc == 0 and "added tag #1: trip" in out
    rc, _, err = pf("tag", "add", "--name", "TRIP")
    assert rc == 1 and "already exists" in err
    rc, out, _ = pf("tag", "rename", "--tag", "trip", "--to", "Travel")
    assert rc == 0 and "Travel" in out
    rc, out, _ = pf("txn", "set-tags", "--txn", "1", "--txn", "2", "--add", "travel", "--json")
    assert rc == 0 and [t["name"] for t in json.loads(out)[0]["tags"]] == ["Travel"]
    rc, out, _ = pf("tag", "list", "--json")
    assert json.loads(out) == [{"tag_id": 1, "name": "Travel", "txn_count": 2}]
    rc, out, _ = pf("txn", "list", "--tag", "travel")
    assert rc == 0 and "{Travel}" in out and len(out.strip().splitlines()) == 2
    rc, out, _ = pf("txn", "set-tags", "--txn", "1", "--remove", "Travel")
    assert rc == 0 and "txn #1: no tags" in out
    rc, _, err = pf("txn", "set-tags", "--txn", "1")
    assert rc != 0


def test_cli_rule_link_removal_hint_and_categorize_line(pf, rules_path):
    pf("tag", "add", "--name", "trip")
    path = rules_path(TRIP)
    rc, out, _ = pf("--rules-file", path, "categorize")
    assert rc == 0 and "tags: added 2" in out
    rc, out, _ = pf("--rules-file", path, "categorize")
    assert "tags: added 0, removed 0, relabelled 0, unchanged 2" in out
    rc, out, _ = pf("--rules-file", rules_path(COFFEE), "categorize")
    assert rc == 0 and "tags: added 0, removed 2" in out
    rc, out, _ = pf("--rules-file", rules_path(COFFEE), "categorize")
    assert rc == 0 and "tags:" not in out  # no tag count is non-zero
    pf("--rules-file", rules_path(TRIP), "categorize")
    rc, out, _ = pf("txn", "set-tags", "--txn", "1", "--remove", "trip")
    assert rc == 0 and "rules may add" in out


def test_cli_reports_by_tag(pf):
    pf("tag", "add", "--name", "trip")
    pf("txn", "set-tags", "--txn", "1", "--txn", "2", "--add", "trip")
    conn = db.connect(pf.db_path)
    try:
        engine = reports.spending(conn, by="tag")
        flow = reports.cashflow(conn, tag="trip")
    finally:
        conn.close()
    rc, out, _ = pf("report", "spending", "--by", "tag", "--json")
    assert rc == 0 and json.loads(out) == engine
    rc, out, _ = pf("report", "cashflow", "--tag", "trip", "--json")
    assert rc == 0 and json.loads(out) == flow
    rc, out, _ = pf("report", "spending", "--by", "tag")
    assert rc == 0 and "trip" in out and "non-additive" in out
    rc, out, _ = pf("report", "cashflow", "--by", "tag")
    assert rc == 0 and "(untagged)" in out
    with pytest.raises(SystemExit):  # owner-ledger has no tag filter
        pf("report", "owner-ledger", "--tag", "trip")


# --- MCP ------------------------------------------------------------------------------------

@pytest.fixture()
def live(tmp_path, monkeypatch):
    db_path = tmp_path / "data" / "pf.db"
    db_path.parent.mkdir()
    conn = db.connect(db_path)
    db.migrate(conn)
    _setup(conn)
    tags.add_tag(conn, name="trip")
    conn.close()
    monkeypatch.setenv("PF_DB", str(db_path))
    return db_path


def test_mcp_tag_tools_mirror_the_engine(live):
    rows = mcp_server.txn_set_tags([1, 2], add=["trip"])
    assert [t["name"] for t in rows[1]["tags"]] == ["trip"]
    with pytest.raises(mcp_server.ToolError, match="no tag"):
        mcp_server.txn_set_tags([1], add=["new-one"])  # never creates a tag
    conn = mcp_server._connect()
    try:
        assert mcp_server.tag_list(conn) == tags.list_tags(conn)
        assert [r["txn_id"] for r in mcp_server.txn_list(conn, tag="trip")] == [2, 1]
        assert mcp_server.report_spending(conn, by="tag") == reports.spending(conn, by="tag")
        assert mcp_server.report_cashflow(conn, tag="trip") == reports.cashflow(conn, tag="trip")
        with pytest.raises(mcp_server.ToolError, match="no tag"):
            mcp_server.report_spending(conn, tag="nope")
    finally:
        conn.close()
    conn = db.connect(live)
    try:
        assert [t["name"] for t in tags.list_tags(conn)] == ["trip"]
    finally:
        conn.close()
    assert "tag_list" in mcp_server.READ_ONLY_TOOLS
    assert "txn_set_tags" in mcp_server.WRITE_TOOLS

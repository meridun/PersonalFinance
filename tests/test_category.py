"""Categories and categorization rules (004_category_source): the migration, database-level
invariants, category verbs, the rules file, `categorize`, import-time categorization,
`txn set-category`, the new `txn list` filters and the MCP surface.

Every name, payee and rule here is invented.
"""

import asyncio
import json
import os
import shlex
import shutil
import sqlite3
import tomllib
from pathlib import Path

import pytest
from conftest import build_ofx, txn

from personalfinance import accounts, categories, cli, config, db, ledger, mcp_server, rules, tags

NOW = "2026-01-01T00:00:00+00:00"
HOSTILE = "Co\u202effee\u200b"      # a bidi override and a zero-width space
ESC = "\u001b[31m"                   # a terminal escape sequence
UNSAFE = ("\u202e", "\u200b", "\u001b")


def run(capsys, *argv):
    rc = cli.main([str(a) for a in argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


def assert_clean(*texts):
    for text in texts:
        for ch in UNSAFE:
            assert ch not in text


def _txn(conn, account_id, posted_on, key, amount, payee=None, description=None):
    cur = conn.execute(
        "INSERT INTO txn (account_id, posted_on, amount_minor, payee, description, dedup_key, "
        "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (account_id, posted_on, amount, payee, description, key, NOW))
    conn.commit()
    return cur.lastrowid


def _toml(*entries):
    """A rules file body: one [[rule]] table per dict (json.dumps quoting is valid TOML)."""
    out = []
    for entry in entries:
        out.append("[[rule]]")
        out += [f"{json.dumps(k) if not k.isidentifier() else k} = {json.dumps(v)}"
                for k, v in entry.items()]
        out.append("")
    return "\n".join(out)


COFFEE = {"label": "coffee", "match": "corner coffee", "category": "Food:Coffee"}
MARKET = {"label": "market", "match": "example market", "category": "Food:Groceries",
          "direction": "out"}
PAYROLL = {"label": "payroll", "match": "acme widgets payroll", "category": "Income:Salary"}


def _setup(conn):
    """Owners Primary and Alex; Checking (1) and Card (2); Food (1) > Coffee (2), Groceries
    (3); Income (4) > Salary (5); six uncategorized transactions."""
    accounts.add_owner(conn, name="Alex")
    accounts.add_account(conn, name="Checking", type="checking")
    accounts.add_account(conn, name="Card", type="credit_card")
    for name, kind, parent in (("Food", "expense", None), ("Coffee", None, "Food"),
                               ("Groceries", None, "Food"), ("Income", "income", None),
                               ("Salary", None, "Income")):
        categories.add_category(conn, name=name, kind=kind, parent=parent)
    _txn(conn, 1, "2026-01-05", "k1", -450, payee="CORNER COFFEE #12")
    _txn(conn, 1, "2026-01-06", "k2", -5000, payee="Example Market", description="POS")
    _txn(conn, 1, "2026-01-07", "k3", 150000, description="ACME WIDGETS PAYROLL ref 1")
    _txn(conn, 2, "2026-01-08", "k4", -300, payee="Corner Coffee Kiosk")
    _txn(conn, 2, "2026-01-09", "k5", 2000, payee="Example Market refund")
    _txn(conn, 1, "2026-01-10", "k6", -999, payee="Unknown shop")


@pytest.fixture()
def books(conn):
    _setup(conn)
    return conn


@pytest.fixture()
def rules_path(tmp_path):
    """Write a rules file outside the database directory; returns its path."""
    path = tmp_path / "private" / "rules.toml"
    path.parent.mkdir()

    def write(*entries, text=None):
        path.write_text(text if text is not None else _toml(*entries), encoding="utf-8")
        return path
    write.path = path
    return write


def _state(conn):
    return {r["txn_id"]: (r["category_id"], r["category_source"], r["category_rule"])
            for r in conn.execute("SELECT txn_id, category_id, category_source, category_rule "
                                  "FROM txn")}


def _categorize(conn, path, **kwargs):
    return rules.categorize(conn, rules_file=path, **kwargs)


# --- migration from a populated 003 database ------------------------------------------------

def _objects(conn):
    return {(r["type"], r["name"]): r["sql"] for r in conn.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}


def test_migration_from_a_populated_003_database(tmp_path, db_path):
    migs = tmp_path / "migs003"
    migs.mkdir()
    for name in ("001_init.sql", "002_owner.sql", "003_owner_period.sql"):
        shutil.copy(db.DEFAULT_MIGRATIONS_DIR / name, migs)
    conn = db.connect(db_path)
    try:
        assert len(db.migrate(conn, migs)) == 3
        conn.execute("INSERT INTO owner (name, created_at) VALUES ('Alex', ?)", (NOW,))
        conn.execute("INSERT INTO account (owner_id, name, type, created_at) "
                     "VALUES (1, 'Checking', 'checking', ?)", (NOW,))
        conn.execute("INSERT INTO account_owner_period (account_id, owner_id, effective_from, "
                     "created_at) VALUES (1, 2, '2025-06-01', ?)", (NOW,))
        conn.execute("INSERT INTO category (name, kind) VALUES ('Food', 'expense')")
        conn.execute("INSERT INTO category (parent_id, name, kind) VALUES (1, 'Coffee', "
                     "'expense')")
        _txn(conn, 1, "2025-01-15", "k1", -100)
        _txn(conn, 1, "2025-07-15", "k2", 999)
        conn.execute("UPDATE txn SET category_id = 2 WHERE txn_id = 1")  # set by hand
        conn.execute("INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, "
                     "ref_value, created_at) VALUES ('txn', 1, 'example', 'id', 'x', ?)", (NOW,))
        conn.commit()
        tables = ("owner", "account", "account_owner_period", "category", "txn",
                  "external_ref")
        before = {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")]
                  for t in tables}
        objects_before = _objects(conn)

        assert db.migrate(conn) == ["004_category_source.sql", "005_transfer_link.sql",
                                    "006_account_rebind.sql", "007_tag.sql",
                                    "008_balance.sql", "009_investment.sql",
                                    "010_account_group.sql", "011_balance_document.sql",
                                    "012_import_batch_account.sql", "013_transfer_dismissal.sql",
                                    "014_txn_note.sql"]

        for t in tables:
            after = [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")]
            if t == "txn":  # gains three trailing columns: hand-set categories become manual
                assert [r[-3:] for r in after] == [("manual", None, None), (None, None, None)]
                after = [r[:-3] for r in after]
            if t == "account":  # 010 adds account_group and valuation_only
                assert [r[-2:] for r in after] == [(None, 0)]
                after = [r[:-2] for r in after]
            assert after == before[t], t
        objects_after = _objects(conn)
        added = (", category_source TEXT\n  CHECK (category_source IS NULL OR category_source "
                 "IN ('manual', 'rule')), category_rule TEXT\n  CHECK (category_rule IS NULL "
                 "OR length(trim(category_rule)) > 0), note TEXT\n  CHECK (note IS NULL OR "
                 "length(note) BETWEEN 1 AND 200)")
        added_account = (", account_group TEXT\n  CHECK (account_group IS NULL OR "
                         "length(trim(account_group)) > 0), valuation_only INTEGER NOT NULL "
                         "DEFAULT 0\n  CHECK (valuation_only IN (0, 1))")
        for key, sql in objects_before.items():
            if key == ("table", "txn"):
                assert objects_after[key].replace(added, "") == sql
            elif key == ("table", "account"):
                assert objects_after[key].replace(added_account, "") == sql
            elif key == ("table", "import_batch"):  # 012 rebuilds it: identity moves to indexes
                rebuilt = " ".join(objects_after[key].split())
                assert "account_id INTEGER REFERENCES account(account_id)" in rebuilt
                assert "source_sha256 TEXT NOT NULL," in rebuilt
                assert "UNIQUE" not in rebuilt
            else:
                assert objects_after[key] == sql, key
        assert {("view", "category_path"), ("trigger", "txn_category_provenance_insert"),
                ("trigger", "txn_category_provenance_update")} <= set(objects_after)
        assert {("index", "idx_import_batch_file_identity"),
                ("index", "idx_import_batch_extraction_identity")} <= set(objects_after)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        rows = {r["txn_id"]: r for r in ledger.list_transactions(conn)}
        assert (rows[1]["category"], rows[1]["category_source"], rows[1]["owner"]) == (
            "Food:Coffee", "manual", "Primary")
        assert (rows[2]["category"], rows[2]["category_source"], rows[2]["owner"]) == (
            None, None, "Alex")
    finally:
        conn.close()


# --- database-level invariants under raw SQL ------------------------------------------------

@pytest.mark.parametrize("sql", [
    "UPDATE txn SET category_id = 1 WHERE txn_id = 1",
    "UPDATE txn SET category_source = 'manual' WHERE txn_id = 1",
    "UPDATE txn SET category_id = 1, category_source = 'rule' WHERE txn_id = 1",
    "UPDATE txn SET category_id = 1, category_source = 'manual', category_rule = 'x' "
    "WHERE txn_id = 1",
    "UPDATE txn SET category_id = NULL WHERE txn_id = 2",
    "UPDATE txn SET category_source = NULL WHERE txn_id = 2",
    "UPDATE txn SET category_rule = 'r' WHERE txn_id = 2",
    "UPDATE txn SET category_rule = NULL WHERE txn_id = 3",
    "UPDATE txn SET category_source = 'manual' WHERE txn_id = 3",
    "UPDATE OR REPLACE txn SET category_id = 1 WHERE txn_id = 1",
    "INSERT INTO txn (account_id, posted_on, amount_minor, dedup_key, created_at, "
    "category_id) VALUES (1, '2026-02-01', 1, 'new', 'x', 1)",
    "INSERT INTO txn (account_id, posted_on, amount_minor, dedup_key, created_at, "
    "category_rule) VALUES (1, '2026-02-01', 1, 'new', 'x', 'r')",
    "REPLACE INTO txn (txn_id, account_id, posted_on, amount_minor, dedup_key, created_at, "
    "category_id) VALUES (1, 1, '2026-01-05', -450, 'k1', 'x', 1)",
    "INSERT INTO txn (account_id, posted_on, amount_minor, dedup_key, created_at) "
    "VALUES (1, '2026-01-05', -450, 'k1', 'x') "
    "ON CONFLICT (account_id, dedup_key) DO UPDATE SET category_id = 1",
])
def test_provenance_triggers_refuse_inconsistent_rows(books, sql):
    books.execute("UPDATE txn SET category_id = 2, category_source = 'manual' WHERE txn_id = 2")
    books.execute("UPDATE txn SET category_id = 2, category_source = 'rule', "
                  "category_rule = 'coffee' WHERE txn_id = 3")
    books.commit()
    before = _state(books)
    with pytest.raises(sqlite3.IntegrityError, match="category_source/category_rule"):
        books.execute(sql)
    books.rollback()
    assert _state(books) == before


@pytest.mark.parametrize("sql", [
    "UPDATE txn SET category_id = 1, category_source = 'auto' WHERE txn_id = 1",
    "UPDATE txn SET category_id = 1, category_source = 'rule', category_rule = '  ' "
    "WHERE txn_id = 1",
])
def test_provenance_column_checks(books, sql):
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        books.execute(sql)


def test_provenance_accepts_the_three_consistent_states(books):
    books.execute("UPDATE txn SET category_id = 1, category_source = 'manual' WHERE txn_id = 1")
    books.execute("UPDATE txn SET category_id = 1, category_source = 'rule', "
                  "category_rule = 'r' WHERE txn_id = 2")
    books.execute("UPDATE txn SET category_id = NULL, category_source = NULL, "
                  "category_rule = NULL WHERE txn_id = 2")
    assert _state(books)[1] == (1, "manual", None) and _state(books)[2] == (None, None, None)


# --- categories -----------------------------------------------------------------------------

@pytest.fixture()
def pf(capsys, tmp_path):
    """Run pf against a migrated scratch database set up by _setup()."""
    db_path = tmp_path / "data" / "pf.db"

    def call(*argv):
        return run(capsys, "--db", db_path, *argv)

    assert call("migrate")[0] == 0
    conn = db.connect(db_path)
    _setup(conn)
    conn.close()
    call.db_path = db_path
    return call


def test_category_add_list_and_kind_inheritance(pf):
    rc, out, _ = pf("category", "add", "--name", "Food Bar", "--kind", "expense")
    assert rc == 0 and out == "added category #6: Food Bar (expense)\n"
    rc, out, _ = pf("category", "add", "--name", " Beans ", "--parent", "Food : Coffee")
    assert rc == 0 and out == "added category #7: Food:Coffee:Beans (expense)\n"
    rc, out, _ = pf("category", "add", "--name", "Bonus", "--parent", "Income",
                    "--kind", "income")
    assert rc == 0 and "Income:Bonus (income)" in out
    conn = db.connect(pf.db_path)
    conn.execute("UPDATE txn SET category_id = 7, category_source = 'manual' WHERE txn_id = 1")
    conn.commit()
    conn.close()
    rc, out, _ = pf("category", "list")
    assert out.splitlines() == [
        "#1  Food  expense  0 txn(s)",
        "#2  Food:Coffee  expense  0 txn(s)",
        "#7  Food:Coffee:Beans  expense  1 txn(s)",
        "#3  Food:Groceries  expense  0 txn(s)",
        "#6  Food Bar  expense  0 txn(s)",
        "#4  Income  income  0 txn(s)",
        "#8  Income:Bonus  income  0 txn(s)",
        "#5  Income:Salary  income  0 txn(s)",
    ]
    rc, out, _ = pf("category", "list", "--json")
    rows = json.loads(out)
    assert rows[2] == {"category_id": 7, "path": "Food:Coffee:Beans", "name": "Beans",
                       "kind": "expense", "parent": "Food:Coffee", "txn_count": 1}
    assert rows[0]["parent"] is None


def test_category_list_empty(capsys, db_path):
    run(capsys, "--db", db_path, "migrate")
    rc, out, _ = run(capsys, "--db", db_path, "category", "list")
    assert rc == 0 and out.startswith("no categories yet")


@pytest.mark.parametrize("argv,match", [
    (("--name", "Food:Snacks", "--kind", "expense"), "must not contain ':'"),
    (("--name", "  ", "--kind", "expense"), "must not be blank"),
    (("--name", HOSTILE, "--kind", "expense"), "control, format"),
    (("--name", "Snacks"), "top-level category needs --kind"),
    (("--name", "Snacks", "--parent", "Food", "--kind", "income"), "parent's kind (expense)"),
    (("--name", "Snacks", "--parent", "Drinks"), "no category 'Drinks'"),
    (("--name", "Snacks", "--parent", "Food:Drinks"), "no category 'Food:Drinks'"),
    (("--name", "Snacks", "--parent", "Food::Coffee"), "must not be blank"),
    (("--name", "Snacks", "--parent", f"Food:{ESC}"), "control, format"),
    (("--name", "Coffee", "--parent", "Food"), "'Food:Coffee' already exists"),
    (("--name", "Food", "--kind", "income"), "'Food' already exists"),
])
def test_category_add_refusals(pf, argv, match):
    rc, out, err = pf("category", "add", *argv)
    assert rc == 1 and out == "" and err.startswith("error: ") and match in err
    assert err.count("\n") == 1
    assert_clean(err)
    assert len(json.loads(pf("category", "list", "--json")[1])) == 5


def test_category_add_engine_refuses_unknown_kind(books):
    with pytest.raises(ValueError, match="unknown category kind"):
        categories.add_category(books, name="Gifts", kind="gift")


def test_same_name_under_different_parents(books):
    a = categories.add_category(books, name="Other", parent="Food")
    b = categories.add_category(books, name="Other", parent="Income")
    assert (a["path"], b["path"], b["kind"]) == ("Food:Other", "Income:Other", "income")
    assert categories.category_id(books, "Income:Other") == b["category_id"]


def test_category_rename(pf):
    pf("txn", "set-category", "--txn", "1", "--category", "Food:Coffee")
    rc, out, _ = pf("category", "rename", "--category", "Food:Coffee", "--to", "Cafes")
    assert rc == 0 and out == "renamed category #2 to Food:Cafes\n"
    rc, out, _ = pf("category", "rename", "--category", "Food", "--to", "Eating")
    assert rc == 0 and out == "renamed category #1 to Eating\n"
    rows = json.loads(pf("txn", "list", "--json")[1])
    assert {r["txn_id"]: r["category"] for r in rows}[1] == "Eating:Cafes"


@pytest.mark.parametrize("argv,match", [
    (("--category", "Food:Tea", "--to", "X"), "no category 'Food:Tea'"),
    (("--category", "Food:Coffee", "--to", "A:B"), "must not contain ':'"),
    (("--category", "Food:Coffee", "--to", HOSTILE), "control, format"),
    (("--category", "Food:Coffee", "--to", "Coffee"), "already called 'Coffee'"),
    (("--category", "Food:Coffee", "--to", "Groceries"), "'Food:Groceries' already exists"),
])
def test_category_rename_refusals(pf, argv, match):
    rc, _, err = pf("category", "rename", *argv)
    assert rc == 1 and match in err and err.count("\n") == 1
    assert_clean(err)


def test_hostile_names_from_raw_sql_never_reach_the_terminal(pf):
    conn = db.connect(pf.db_path)
    conn.execute("INSERT INTO category (parent_id, name, kind) VALUES (1, ?, 'expense')",
                 (HOSTILE + ESC,))
    conn.execute("UPDATE txn SET category_id = 6, category_source = 'manual' WHERE txn_id = 1")
    conn.commit()
    conn.close()
    for argv in (("category", "list"), ("txn", "list"), ("txn", "set-category", "--txn", "2",
                                                         "--category", "Food:Groceries")):
        rc, out, err = pf(*argv)
        assert rc == 0
        assert_clean(out, err)
    assert "[Food:Co ffee [31m]" in pf("txn", "list")[1]


# --- the rules file -------------------------------------------------------------------------

@pytest.mark.parametrize("text,match", [
    ("[[rule]\nlabel = 'x'\n", "is not valid TOML"),
    ("title = 'mine'\n", "unknown top-level key(s) 'title'"),
    ("rule = 'coffee'\n", "must be an array of tables"),
    ("rule = [1, 2]\n", "must be an array of tables"),
    (_toml({**COFFEE, "amount": "5"}), "rule 1 ('coffee'): unknown key(s) 'amount'"),
    (_toml({"match": "x", "category": "Food"}), "rule 1: missing required key 'label'"),
    (_toml({"label": "a", "category": "Food"}), "rule 1 ('a'): missing required key 'match'"),
    (_toml(COFFEE, {"label": "b", "category": "Food"}),
     "rule 2 ('b'): missing required key 'match' (a rule without 'match' needs at least one of"),
    (_toml({"label": "a", "match": "x"}), "rule 1 ('a'): missing required key 'category'"),
    (_toml(COFFEE, {**MARKET, "match": "  "}), "rule 2 ('market'): 'match' must not be empty"),
    (_toml({**COFFEE, "account": ""}), "rule 1 ('coffee'): 'account' must not be empty"),
    ("[[rule]]\nlabel = 5\nmatch = 'x'\ncategory = 'Food'\n", "rule 1: 'label' must be a "
     "string"),
    (_toml(COFFEE) + "[[rule]]\nlabel = 'b'\nmatch = ['x']\ncategory = 'Food'\n",
     "rule 2 ('b'): 'match' must be a string"),
    (_toml(COFFEE, MARKET, {**PAYROLL, "label": "coffee"}),
     "rule 3 ('coffee'): duplicate label (rule 1 has it too)"),
    (_toml({**COFFEE, "category": "Food:Tea"}), "rule 1 ('coffee'): no category 'Food:Tea'"),
    (_toml({**COFFEE, "category": "Food:"}), "rule 1 ('coffee'): each level of a category "
     "path must not be blank"),
    (_toml({**COFFEE, "account": "Savings"}), "rule 1 ('coffee'): no account named 'Savings'"),
    (_toml({**COFFEE, "owner": "Sam"}), "rule 1 ('coffee'): no owner named 'Sam'"),
    (_toml({**COFFEE, "direction": "both"}), "rule 1 ('coffee'): 'direction' must be"),
    (_toml({**COFFEE, "account": []}), "rule 1 ('coffee'): 'account' must be an account name "
     "or an array"),
    (_toml({**COFFEE, "account": ["Card", 1]}), "rule 1 ('coffee'): 'account' must be an "
     "account name or an array"),
    (_toml({**COFFEE, "account": ["Card", " "]}), "rule 1 ('coffee'): 'account' must be an "
     "account name or an array"),
    (_toml({**COFFEE, "account": 5}), "rule 1 ('coffee'): 'account' must be an account name "
     "or an array"),
    (_toml(COFFEE).replace("[[rule]]\n", "[[rule]]\naccount = {a = 1}\n"),
     "rule 1 ('coffee'): 'account' must be an account name or an array"),
    (_toml({**COFFEE, "account": ["Card", "Savings"]}),
     "rule 1 ('coffee'): no account named 'Savings'"),
])
def test_rules_file_validation(books, rules_path, text, match):
    path = rules_path(text=text)
    with pytest.raises(rules.RulesError) as info:
        rules.load_rules(books, path)
    assert match in str(info.value) and str(path) in str(info.value)


@pytest.mark.parametrize("entry", [
    {**COFFEE, "label": HOSTILE},
    {**COFFEE, "label": "co" + ESC},
    {**COFFEE, "match": "corner" + ESC},
    {**COFFEE, "category": "Food:" + HOSTILE},
    {**COFFEE, "account": ESC},
    {**COFFEE, "account": ["Card", ESC]},
    {**COFFEE, "direction": ESC},
    {**COFFEE, ESC + "key": "x"},
])
def test_rules_file_hostile_text_is_never_echoed(books, rules_path, entry):
    path = rules_path(entry)
    with pytest.raises(rules.RulesError) as info:
        rules.load_rules(books, path)
    assert_clean(str(info.value))
    assert "rule 1" in str(info.value)


def test_rules_file_unreadable_cases(books, rules_path, tmp_path):
    with pytest.raises(rules.RulesError, match="not found"):
        rules.load_rules(books, tmp_path / "nope.toml")
    rules_path.path.write_bytes(b"[[rule]]\nlabel = '\xff'\n")
    with pytest.raises(rules.RulesError, match="not UTF-8"):
        rules.load_rules(books, rules_path.path)
    with pytest.raises(rules.RulesError, match="not a regular file"):
        rules.load_rules(books, tmp_path)  # a directory
    assert rules.load_rules(books, rules_path(text="")) == []


def test_rules_file_resolution_precedence(tmp_path, monkeypatch):
    cfgdir = tmp_path / "cfg"
    cfgdir.mkdir()
    cfg = cfgdir / "c.toml"
    cfg.write_text("[paths]\nrules_file = 'private/rules.toml'\n", encoding="utf-8")
    assert config.resolve_rules_file(None, str(cfg)) == cfgdir / "private" / "rules.toml"
    monkeypatch.setenv("PF_RULES_FILE", str(tmp_path / "env.toml"))
    assert config.resolve_rules_file(None, str(cfg)) == tmp_path / "env.toml"
    assert config.resolve_rules_file(str(tmp_path / "flag.toml"), str(cfg)) == \
        tmp_path / "flag.toml"
    monkeypatch.delenv("PF_RULES_FILE")
    cfg.write_text("[paths]\n", encoding="utf-8")
    with pytest.raises(config.NoRulesFile, match="rules_file"):
        config.resolve_rules_file(None, str(cfg))
    cfg.write_text("[paths]\nrules_file = 5\n", encoding="utf-8")
    with pytest.raises(config.ConfigError, match="must be a string"):
        config.resolve_rules_file(None, str(cfg))


# --- categorize -----------------------------------------------------------------------------

def test_categorize_assigned_changed_cleared_unchanged_manual(books, rules_path):
    ledger.set_txn_category(books, txn_ids=[6], category="Food:Groceries")  # manual
    path = rules_path(COFFEE, MARKET, PAYROLL)
    result = _categorize(books, path)
    assert result["status"] == "categorized" and result["rules_file"] == str(path)
    assert result["counts"] == {"assigned": 4, "changed": 0, "cleared": 0, "unchanged": 1,
                                "manual_skipped": 1, "uncategorized_remaining": 1}
    assert result["rules"] == [{"label": "coffee", "matched": 2},
                               {"label": "market", "matched": 1},
                               {"label": "payroll", "matched": 1}]
    assert _state(books) == {1: (2, "rule", "coffee"), 2: (3, "rule", "market"),
                             3: (5, "rule", "payroll"), 4: (2, "rule", "coffee"),
                             5: (None, None, None), 6: (3, "manual", None)}
    # Re-running is a no-op.
    again = _categorize(books, path)
    assert again["counts"]["unchanged"] == 5 and again["counts"]["assigned"] == 0
    # Coffee now goes to Food, payroll is gone, market is relabelled; the manual row stays.
    path = rules_path({**COFFEE, "category": "Food"}, {**MARKET, "label": "shop"},
                      {"label": "everything", "match": "unknown", "category": "Food"})
    result = _categorize(books, path)
    assert result["counts"] == {"assigned": 0, "changed": 3, "cleared": 1, "unchanged": 1,
                                "manual_skipped": 1, "uncategorized_remaining": 2}
    assert _state(books) == {1: (1, "rule", "coffee"), 2: (3, "rule", "shop"),
                             3: (None, None, None), 4: (1, "rule", "coffee"),
                             5: (None, None, None), 6: (3, "manual", None)}


def test_categorize_first_match_wins(books, rules_path):
    general = {"label": "corner", "match": "corner", "category": "Food"}
    _categorize(books, rules_path(COFFEE, general))
    assert _state(books)[1] == (2, "rule", "coffee")
    result = _categorize(books, rules_path(general, COFFEE))
    assert _state(books)[1] == (1, "rule", "corner")
    assert result["counts"]["changed"] == 2
    assert result["rules"] == [{"label": "corner", "matched": 2},
                               {"label": "coffee", "matched": 0}]


def test_categorize_matches_payee_or_description_case_insensitively(books, rules_path):
    _categorize(books, rules_path({"label": "pos", "match": "pos", "category": "Food"},
                                  {"label": "ref", "match": "REF 1", "category": "Income"},
                                  {"label": "s", "match": "STRASSE", "category": "Food"}))
    _txn(books, 1, "2026-01-11", "k7", -1, payee="Stra\u00dfe 5")
    _categorize(books, rules_path.path)
    state = _state(books)
    assert state[2] == (1, "rule", "pos") and state[3] == (4, "rule", "ref")
    assert state[7] == (1, "rule", "s")  # casefold: "\u00df" matches "ss"


def test_categorize_rule_scopes_account_direction_and_derived_owner(books, rules_path):
    # Checking changes to Alex on 2026-01-07: txns 3 (on the boundary) and 6 are Alex's.
    accounts.set_account_owner(books, account="Checking", owner="Alex",
                               effective_from="2026-01-07")
    path = rules_path(
        {"label": "card coffee", "match": "coffee", "category": "Food:Coffee",
         "account": "Card"},
        {"label": "refund", "match": "example market", "category": "Income",
         "direction": "in"},
        {"label": "alex", "match": "o", "category": "Food", "owner": "Alex"},
        {"label": "primary out", "match": "p", "category": "Food:Groceries",
         "owner": "Primary", "direction": "out"},
    )
    result = _categorize(books, path)
    state = _state(books)
    assert state[4] == (2, "rule", "card coffee")
    assert state[1] == (None, None, None)          # coffee, but not on the Card account
    assert state[5] == (4, "rule", "refund")       # money in
    assert state[2] == (3, "rule", "primary out")  # "Example Market", out, Primary's
    assert state[3] == (1, "rule", "alex")         # on the boundary: Alex's
    assert state[6] == (1, "rule", "alex")
    assert result["counts"]["uncategorized_remaining"] == 1
    # A per-transaction owner override moves txn 6 back to Primary.
    books.execute("UPDATE txn SET owner_override_id = 1 WHERE txn_id = 6")
    books.commit()
    result = _categorize(books, path)
    assert _state(books)[6] == (3, "rule", "primary out") and result["counts"]["changed"] == 1


def test_categorize_scope_flags(books, rules_path):
    path = rules_path(COFFEE, MARKET, PAYROLL)
    result = _categorize(books, path, account="Card")
    assert result["counts"]["assigned"] == 1 and _state(books)[1] == (None, None, None)
    result = _categorize(books, path, since="2026-01-06", until="2026-01-07")
    assert result["counts"]["assigned"] == 2
    assert _state(books)[2][2] == "market" and _state(books)[3][2] == "payroll"
    assert _state(books)[1] == (None, None, None)
    for kwargs, match in (({"account": "Nope"}, "no account named"),
                          ({"since": "2026-02-30"}, "since"),
                          ({"since": "2026-02-01", "until": "2026-01-01"}, "before since")):
        with pytest.raises(ValueError, match=match):
            _categorize(books, path, **kwargs)


def test_categorize_dry_run_writes_nothing(books, rules_path):
    path = rules_path(COFFEE, MARKET, PAYROLL)
    before = _state(books)
    dry = _categorize(books, path, dry_run=True)
    assert dry["status"] == "dry_run" and _state(books) == before
    assert not books.in_transaction
    real = _categorize(books, path)
    assert real["counts"] == dry["counts"] and real["rules"] == dry["rules"]
    assert _state(books) != before


def test_categorize_is_atomic(books, rules_path):
    books.execute("CREATE TRIGGER fail_txn_4 BEFORE UPDATE ON txn WHEN NEW.txn_id = 4 "
                  "BEGIN SELECT RAISE(ABORT, 'boom'); END")
    books.commit()
    before = _state(books)
    with pytest.raises(sqlite3.IntegrityError, match="boom"):
        _categorize(books, rules_path(COFFEE, MARKET, PAYROLL))
    assert _state(books) == before and not books.in_transaction


def test_categorize_invalid_rules_file_writes_nothing(books, rules_path):
    _categorize(books, rules_path(COFFEE))
    before = _state(books)
    with pytest.raises(rules.RulesError, match="no category"):
        _categorize(books, rules_path(MARKET, {**COFFEE, "category": "Food:Tea"}))
    assert _state(books) == before


# --- dry-run row list (#59) -----------------------------------------------------------------

def _row_entry(txn_id, account, posted_on, payee, description=None, change=None,
               old=(None, None), new=(None, None), tag_changes=()):
    return {"txn_id": txn_id, "account": account, "posted_on": posted_on, "payee": payee,
            "description": description, "category_change": change,
            "old_category": old[0], "old_rule": old[1],
            "new_category": new[0], "new_rule": new[1], "tag_changes": list(tag_changes)}


def test_dry_run_lists_rows_cleared_by_narrowing_a_rule(books, rules_path):
    _categorize(books, rules_path(COFFEE))
    before = _state(books)
    dry = _categorize(books, rules_path({**COFFEE, "account": "Checking"}), dry_run=True)
    assert dry["counts"]["cleared"] == 1
    assert dry["rows"] == [_row_entry(4, "Card", "2026-01-08", "Corner Coffee Kiosk",
                                      change="cleared", old=("Food:Coffee", "coffee"))]
    assert _state(books) == before and not books.in_transaction


def test_dry_run_lists_changed_and_assigned_rows(books, rules_path):
    _categorize(books, rules_path(COFFEE))
    kiosk = {"label": "kiosk", "match": "kiosk", "category": "Food:Groceries"}
    dry = _categorize(books, rules_path(kiosk, COFFEE, MARKET), dry_run=True)
    assert dry["rows"] == [
        _row_entry(4, "Card", "2026-01-08", "Corner Coffee Kiosk", change="changed",
                   old=("Food:Coffee", "coffee"), new=("Food:Groceries", "kiosk")),
        _row_entry(2, "Checking", "2026-01-06", "Example Market", "POS", change="assigned",
                   new=("Food:Groceries", "market")),
    ]
    n = dry["counts"]
    assert len(dry["rows"]) == n["assigned"] + n["changed"] + n["cleared"]


def test_real_run_has_no_row_list_and_matches_dry_run_counts(books, rules_path):
    _categorize(books, rules_path(COFFEE))
    path = rules_path({**COFFEE, "account": "Checking"}, MARKET, PAYROLL)
    dry = _categorize(books, path, dry_run=True)
    real = _categorize(books, path)
    assert "rows" in dry and "rows" not in real
    assert real["counts"] == dry["counts"] and real["tag_counts"] == dry["tag_counts"]
    books.execute("BEGIN")
    try:
        plain = rules.apply_rules(books, rules.load_rules(books, path), [], [])
    finally:
        books.rollback()
    assert "rows" not in plain


def test_dry_run_rows_order_cleared_and_changed_first(pf, rules_path, monkeypatch):
    conn = db.connect(pf.db_path)
    try:
        tags.add_tag(conn, name="trip")
    finally:
        conn.close()
    kiosk = {"label": "kiosk", "match": "kiosk", "category": "Food:Coffee"}
    shop = {"label": "shop-tag", "match": "unknown shop", "tags": ["trip"]}
    assert pf("--rules-file", rules_path(kiosk, shop), "categorize")[0] == 0
    # Row 4 (newest category change) is cleared, row 6 loses its rule tag, 1-3 are assigned.
    path = rules_path({**COFFEE, "account": "Checking"}, MARKET, PAYROLL)
    rc, out, _ = pf("--rules-file", path, "categorize", "--dry-run", "--json")
    rows = json.loads(out)["rows"]
    assert [r["txn_id"] for r in rows] == [4, 6, 1, 2, 3]
    assert rows[1]["tag_changes"] == [{"tag": "trip", "change": "removed",
                                       "old_rule": "shop-tag", "new_rule": None}]
    monkeypatch.setattr(cli, "DRY_RUN_ROW_CAP", 1)
    rc, out, _ = pf("--rules-file", path, "categorize", "--dry-run")
    lines = out.splitlines()
    assert lines[-2] == ("    #4  2026-01-08  Card  Corner Coffee Kiosk  "
                         "category Food:Coffee [kiosk] -> none")
    assert lines[-1] == "  ... and 4 more"


def test_cli_categorize_lists_rows_and_caps_text(pf, rules_path, monkeypatch):
    conn = db.connect(pf.db_path)
    try:
        _txn(conn, 2, "2026-01-01", "k7", -100, payee=f"Corner Coffee {HOSTILE}{ESC}")
    finally:
        conn.close()
    path = rules_path(COFFEE, MARKET, PAYROLL)
    monkeypatch.setattr(cli, "DRY_RUN_ROW_CAP", 2)
    rc, out, err = pf("--rules-file", path, "categorize", "--dry-run")
    assert rc == 0 and err == ""
    lines = out.splitlines()
    start = lines.index("  rows that would change: 5")
    assert len(lines[start + 1:]) == 3 and lines[-1] == "  ... and 3 more"
    assert lines[start + 1].startswith("    #7  2026-01-01  Card  Corner Coffee ")
    assert lines[start + 1].endswith("  category none -> Food:Coffee [coffee]")
    assert lines[start + 2] == ("    #1  2026-01-05  Checking  CORNER COFFEE #12  "
                                "category none -> Food:Coffee [coffee]")
    assert_clean(out)
    rc, out, _ = pf("--rules-file", path, "categorize", "--dry-run", "--json")
    assert [r["txn_id"] for r in json.loads(out)["rows"]] == [7, 1, 2, 3, 4]
    rc, out, _ = pf("--rules-file", path, "categorize")
    assert "rows that would change" not in out and "more" not in out


def test_cli_categorize(pf, rules_path):
    path = rules_path(COFFEE, MARKET, PAYROLL)
    rc, out, err = pf("--rules-file", path, "categorize", "--dry-run")
    assert rc == 0 and err == ""
    assert out.splitlines() == [
        f"dry run: rules from {path} - nothing written",
        "  assigned 4, changed 0, cleared 0, unchanged 2, manual (skipped) 0",
        "  uncategorized remaining 2",
        "  rows that would change: 4",
        "    #1  2026-01-05  Checking  CORNER COFFEE #12  category none -> Food:Coffee [coffee]",
        "    #2  2026-01-06  Checking  Example Market - POS  "
        "category none -> Food:Groceries [market]",
        "    #3  2026-01-07  Checking  ACME WIDGETS PAYROLL ref 1  "
        "category none -> Income:Salary [payroll]",
        "    #4  2026-01-08  Card  Corner Coffee Kiosk  category none -> Food:Coffee [coffee]",
    ]
    rc, out, _ = pf("--rules-file", path, "categorize", "--account", "Checking", "--json")
    result = json.loads(out)
    assert result["status"] == "categorized" and result["counts"]["assigned"] == 3
    assert [r["matched"] for r in result["rules"]] == [1, 1, 1]
    rc, out, _ = pf("--rules-file", path, "categorize", "--since", "2026-01-08")
    assert out.startswith(f"categorized with rules from {path}") and "assigned 1," in out


def test_e2e_cli_dry_run_after_narrowing_a_rule(pf, rules_path):
    """Verify's real run (#59): narrow a tagged rule to one account through the CLI; the dry
    run lists the changed, relabelled and manual-row tag changes, writes nothing, and its
    counts equal the real run's, which prints no row list."""
    assert pf("tag", "add", "--name", "trip")[0] == 0
    path = rules_path({**COFFEE, "tags": ["trip"]}, MARKET, PAYROLL)
    assert pf("--rules-file", path, "categorize")[0] == 0
    assert pf("txn", "set-category", "--txn", "4", "--category", "Food")[0] == 0
    path = rules_path({**COFFEE, "account": "Checking"},
                      {"label": "trip2", "match": "corner coffee", "account": "Checking",
                       "tags": ["trip"]},
                      {**MARKET, "label": "market2", "category": "Food"}, PAYROLL)
    conn = db.connect_readonly(pf.db_path)
    try:
        before = _state(conn)
    finally:
        conn.close()
    rc, out, err = pf("--rules-file", path, "categorize", "--dry-run")
    assert rc == 0 and err == ""
    lines = out.splitlines()
    assert lines[lines.index("  rows that would change: 3") + 1:] == [
        "    #2  2026-01-06  Checking  Example Market - POS  "
        "category Food:Groceries [market] -> Food [market2]",
        "    #1  2026-01-05  Checking  CORNER COFFEE #12  tag trip coffee -> trip2",
        "    #4  2026-01-08  Card  Corner Coffee Kiosk  tag trip coffee -> none",
    ]
    rc, out, _ = pf("--rules-file", path, "categorize", "--dry-run", "--json")
    dry = json.loads(out)
    assert [(r["txn_id"], r["category_change"]) for r in dry["rows"]] == [
        (2, "changed"), (1, None), (4, None)]
    conn = db.connect_readonly(pf.db_path)
    try:
        assert _state(conn) == before
    finally:
        conn.close()
    rc, out, _ = pf("--rules-file", path, "categorize", "--json")
    real = json.loads(out)
    assert "rows" not in real
    assert (real["counts"], real["tag_counts"]) == (dry["counts"], dry["tag_counts"])


def test_cli_categorize_needs_a_valid_rules_file(pf, rules_path, monkeypatch):
    rc, _, err = pf("categorize")
    assert rc == 1 and "no rules file configured" in err
    assert "--rules-file" in err and "PF_RULES_FILE" in err
    monkeypatch.setenv("PF_RULES_FILE", str(rules_path({**COFFEE, "label": HOSTILE})))
    rc, out, err = pf("categorize")
    assert rc == 1 and out == "" and err.startswith("error: rules file ")
    assert "rule 1" in err and err.count("\n") == 1
    assert_clean(err)
    rules_path(text="[[rule]]\nlabel = 'x'\nmatch = '\\u001b[2J'\ncategory = 'Food'\n"
                    "\"\\u001b\" = 1\n")
    rc, _, err = pf("categorize")
    assert rc == 1 and "rule 1 ('x')" in err
    assert_clean(err)
    assert all(r["category"] is None for r in json.loads(pf("txn", "list", "--json")[1]))


# --- import-time categorization -------------------------------------------------------------

STATEMENT = build_ofx([
    txn("C1", amt="-4.50", name="CORNER COFFEE #12"),
    txn("C2", amt="-20.00", name="Example Market", dt="20260106"),
    txn("C3", amt="-1.00", name="Somewhere else", dt="20260107"),
])


def test_import_categorizes_new_rows(pf, rules_path, write_ofx):
    stmt = write_ofx("jan.ofx", STATEMENT)
    path = rules_path(COFFEE, MARKET)
    rc, out, err = pf("--rules-file", path, "import", stmt, "--account", "Checking",
                      "--dry-run")
    assert rc == 0 and "new 3, duplicate 0, conflict 0" in out and "categorized 2" in out
    assert err == ""
    rc, out, err = pf("--rules-file", path, "import", stmt, "--account", "Checking", "--json")
    result = json.loads(out)
    assert rc == 0 and result["categorized"] == 2 and result["counts"]["new"] == 3
    assert result["warnings"] and "no snapshot taken" in result["warnings"][0]
    rows = json.loads(pf("txn", "list", "--json", "--since", "2026-01-05", "--account",
                         "Checking")[1])
    imported = {r["payee"]: (r["category"], r["category_source"], r["category_rule"])
                for r in rows if r["import_batch_id"] == 1}
    assert imported == {"CORNER COFFEE #12": ("Food:Coffee", "rule", "coffee"),
                        "Example Market": ("Food:Groceries", "rule", "market"),
                        "Somewhere else": (None, None, None)}
    # Only the import's own rows: the older uncategorized rows were not touched.
    assert all(r["category"] is None for r in rows if r["import_batch_id"] is None)


def test_import_without_rules_file_reports_zero(pf, write_ofx):
    rc, out, _ = pf("import", write_ofx("jan.ofx", STATEMENT), "--account", "Checking",
                    "--json")
    result = json.loads(out)
    assert rc == 0 and result["categorized"] == 0
    assert result["warnings"] == [w for w in result["warnings"] if "snapshot" in w]


@pytest.mark.parametrize("dry_run", [False, True])
def test_import_with_invalid_rules_file_proceeds_uncategorized(pf, rules_path, write_ofx,
                                                               dry_run):
    stmt = write_ofx("jan.ofx", STATEMENT)
    path = rules_path(COFFEE, {**MARKET, "label": "mar" + ESC, "category": "Food:Tea"})
    argv = ["--rules-file", path, "import", stmt, "--account", "Checking", "--json"]
    rc, out, err = pf(*argv, *(["--dry-run"] if dry_run else []))
    result = json.loads(out)
    assert rc == 0 and result["categorized"] == 0
    assert result["counts"]["new"] == 3
    warning = result["warnings"][0]
    assert "rule 2" in warning and "left uncategorized" in warning
    assert err.startswith("warning: rules file ") and "rule 2" in err
    assert_clean(err)
    rows = json.loads(pf("txn", "list", "--json")[1])
    assert len(rows) == (6 if dry_run else 9)
    assert all(r["category"] is None for r in rows)
    # A missing rules file is a warning too.
    rc, out, err = pf("--rules-file", path.parent / "gone.toml", "import",
                      write_ofx("feb.ofx", build_ofx([txn("F1")])), "--account", "Checking",
                      *(["--dry-run"] if dry_run else []))
    assert rc == 0 and "not found" in err and "categorized 0" in out


def test_import_text_output_shows_the_categorized_count(pf, rules_path, write_ofx):
    rc, out, _ = pf("--rules-file", rules_path(COFFEE), "import",
                    write_ofx("jan.ofx", STATEMENT), "--account", "Checking")
    assert rc == 0 and "  categorized 1\n" in out


# --- txn set-category -----------------------------------------------------------------------

def test_set_category_single_multiple_and_clear(pf, rules_path):
    pf("--rules-file", rules_path(COFFEE), "categorize")
    rc, out, _ = pf("txn", "set-category", "--txn", "1", "--txn", "6", "--category",
                    "Food:Groceries")
    assert rc == 0 and out.splitlines() == ["txn #1: category Food:Groceries (manual)",
                                            "txn #6: category Food:Groceries (manual)"]
    rows = {r["txn_id"]: r for r in json.loads(pf("txn", "list", "--json")[1])}
    assert (rows[1]["category"], rows[1]["category_source"], rows[1]["category_rule"]) == (
        "Food:Groceries", "manual", None)
    # The rules never overwrite a manual category.
    rc, out, _ = pf("--rules-file", rules_path.path, "categorize", "--json")
    assert json.loads(out)["counts"]["manual_skipped"] == 2
    rc, out, _ = pf("txn", "set-category", "--txn", "1", "--clear")
    assert rc == 0 and out == "txn #1: category cleared (rules may assign one again)\n"
    rc, out, _ = pf("--rules-file", rules_path.path, "categorize", "--json")
    assert json.loads(out)["counts"]["assigned"] == 1
    rows = {r["txn_id"]: r for r in json.loads(pf("txn", "list", "--json")[1])}
    assert (rows[1]["category"], rows[1]["category_rule"]) == ("Food:Coffee", "coffee")


@pytest.mark.parametrize("argv,match", [
    (("--txn", "2", "--clear"), "#2 has no category to clear"),
    (("--txn", "1", "--txn", "2", "--category", "Food:Coffee"),
     "#1 already has that category (set manually)"),
    (("--txn", "3", "--txn", "99", "--category", "Food"), "no transaction #99"),
    (("--txn", "3", "--txn", "3", "--category", "Food"), "only once"),
    (("--txn", "0", "--category", "Food"), "txn id must be between 1"),
    (("--txn", str(2**63), "--category", "Food"), "txn id must be between 1"),
    (("--txn", "3", "--category", "Food:Tea"), "no category 'Food:Tea'"),
    (("--txn", "3", "--category", HOSTILE), "control, format"),
])
def test_set_category_refusals_are_all_or_nothing(pf, argv, match):
    pf("txn", "set-category", "--txn", "1", "--category", "Food:Coffee")
    conn = db.connect_readonly(pf.db_path)
    before = _state(conn)
    conn.close()
    rc, out, err = pf("txn", "set-category", *argv)
    assert rc == 1 and out == "" and match in err and err.count("\n") == 1
    assert_clean(err)
    conn = db.connect_readonly(pf.db_path)
    assert _state(conn) == before
    conn.close()


def test_set_category_engine_limits(books):
    with pytest.raises(ValueError, match="at most 500"):
        ledger.set_txn_category(books, txn_ids=list(range(1, 502)), category="Food")
    with pytest.raises(ValueError, match="at least one"):
        ledger.set_txn_category(books, txn_ids=[], category="Food")
    for bad in ("1", 1, None, [True], [1.0]):
        with pytest.raises(ValueError):
            ledger.set_txn_category(books, txn_ids=bad, category="Food")
    assert all(v == (None, None, None) for v in _state(books).values())
    rows = ledger.set_txn_category(books, txn_ids=list(range(6, 0, -1)), category="Food")
    assert [r["txn_id"] for r in rows] == [6, 5, 4, 3, 2, 1]


# --- txn list filters -----------------------------------------------------------------------

def test_txn_list_category_filters_with_paging(pf):
    pf("txn", "set-category", "--txn", "1", "--txn", "4", "--category", "Food:Coffee")
    pf("txn", "set-category", "--txn", "2", "--category", "Food:Groceries")
    pf("txn", "set-category", "--txn", "6", "--category", "Food")

    def ids(*argv):
        rc, out, err = pf("txn", "list", "--json", *argv)
        assert rc == 0, err
        return [r["txn_id"] for r in json.loads(out)]

    assert ids("--uncategorized") == [5, 3]
    assert ids("--category", "Food") == [6]
    assert ids("--category", "Food", "--include-children") == [6, 4, 2, 1]
    assert ids("--category", "Food", "--include-children", "--limit", "2", "--offset", "1") \
        == [4, 2]
    assert ids("--category", "Food:Coffee", "--account", "Card") == [4]
    assert ids("--category", "Income", "--include-children") == []
    assert ids("--uncategorized", "--since", "2026-01-08") == [5]
    rc, out, _ = pf("txn", "list", "--category", "Food:Coffee")
    assert out.splitlines()[0].endswith("Corner Coffee Kiosk  [Food:Coffee]")


@pytest.mark.parametrize("kwargs,match", [
    ({"uncategorized": True, "category": "Food"}, "not both"),
    ({"include_children": True}, "needs a category"),
    ({"category": "Food:Tea"}, "no category 'Food:Tea'"),
    ({"category": ""}, "must not be blank"),
])
def test_txn_list_filter_refusals(books, kwargs, match):
    with pytest.raises(ValueError, match=match):
        ledger.list_transactions(books, **kwargs)


@pytest.mark.parametrize("kwargs,match", [
    ({"uncategorized": True, "category": "Food"}, "not both"),
    ({"include_children": True}, "needs a category"),
    ({"category": "Food:Tea"}, "no category 'Food:Tea'"),
    ({"category": ""}, "must not be blank"),
    ({"account": "Nope"}, "no account named 'Nope'"),
    ({"owner": "Nobody"}, "Nobody"),
    ({"tag": "nope"}, "nope"),
    ({"since": "2026-02-01", "until": "2026-01-01"}, "is before since"),
    ({"since": "2026-13-01"}, "since"),
])
def test_txn_count_filter_refusals(books, kwargs, match):
    with pytest.raises(ValueError, match=match) as listed:
        ledger.list_transactions(books, **kwargs)
    with pytest.raises(ValueError, match=match) as counted:
        ledger.count_transactions(books, **kwargs)
    assert str(counted.value) == str(listed.value)


def test_txn_count_matches_list_for_every_filter(books):
    ledger.set_txn_category(books, txn_ids=[1, 4], category="Food:Coffee")
    ledger.set_txn_category(books, txn_ids=[6], category="Food")
    tags.add_tag(books, name="trip")
    ledger.set_txn_tags(books, txn_ids=[1, 4, 5], add=["trip"])
    ledger.set_txn_owner(books, txn_id=2, owner="Alex")
    filters = [
        {}, {"account": "Checking"}, {"owner": "Alex"}, {"since": "2026-01-07"},
        {"until": "2026-01-07"}, {"since": "2026-01-06", "until": "2026-01-09"},
        {"uncategorized": True}, {"category": "Food"},
        {"category": "Food", "include_children": True}, {"tag": "trip"},
        {"tag": "trip", "account": "Card"}, {"owner": "Alex", "uncategorized": True},
        {"since": "2027-01-01"},
    ]
    counts = []
    for f in filters:
        count = ledger.count_transactions(books, **f)
        assert count == len(ledger.list_transactions(books, **f, limit=1000)), f
        counts.append(count)
    assert counts[:4] == [6, 4, 1, 4] and counts[-1] == 0
    assert counts[8] == 3 and counts[9] == 3 and counts[10] == 2


def test_txn_list_cli_refuses_both_filters(pf):
    with pytest.raises(SystemExit):
        cli.main(["--db", str(pf.db_path), "txn", "list", "--uncategorized", "--category",
                  "Food"])
    rc, _, err = pf("txn", "list", "--include-children")
    assert rc == 1 and "needs a category" in err


# --- MCP ------------------------------------------------------------------------------------

@pytest.fixture()
def live(tmp_path, monkeypatch):
    """A set-up database and rules file wired through PF_DB / PF_RULES_FILE / PF_INBOX_DIR."""
    db_path = tmp_path / "data" / "pf.db"
    conn = db.connect(db_path)
    db.migrate(conn)
    _setup(conn)
    conn.close()
    path = tmp_path / "private" / "rules.toml"
    path.parent.mkdir()
    path.write_text(_toml(COFFEE, MARKET, PAYROLL), encoding="utf-8")
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "jan.ofx").write_bytes(STATEMENT.encode("cp1252"))
    monkeypatch.setenv("PF_DB", str(db_path))
    monkeypatch.setenv("PF_RULES_FILE", str(path))
    monkeypatch.setenv("PF_INBOX_DIR", str(inbox))
    return db_path, path


def _live_state(db_path):
    conn = db.connect_readonly(db_path)
    try:
        return _state(conn)
    finally:
        conn.close()


def test_mcp_category_list_and_txn_list(live):
    conn = mcp_server._connect()
    try:
        assert mcp_server.category_list(conn) == categories.list_categories(conn)
        assert [c["path"] for c in mcp_server.category_list(conn)][:3] == [
            "Food", "Food:Coffee", "Food:Groceries"]
        # Old positional calls still work; the new parameters come last.
        assert mcp_server.txn_list(conn, "Checking", None, None, 2, 0) == \
            ledger.list_transactions(conn, account="Checking", limit=2)
        assert len(mcp_server.txn_list(conn, uncategorized=True)) == 6
        with pytest.raises(mcp_server.ToolError, match="no category"):
            mcp_server.txn_list(conn, category="Food:Tea")
    finally:
        conn.close()


def test_mcp_categorize(live, monkeypatch):
    db_path, path = live
    before = _live_state(db_path)
    dry = mcp_server.categorize(dry_run=True)
    assert dry["status"] == "dry_run" and dry["counts"]["assigned"] == 4
    assert _live_state(db_path) == before
    result = mcp_server.categorize(account="Card")
    assert result["counts"]["assigned"] == 1
    result = mcp_server.categorize(since="2026-01-01", until="2026-01-31")
    assert result["counts"] == {"assigned": 3, "changed": 0, "cleared": 0, "unchanged": 3,
                                "manual_skipped": 0, "uncategorized_remaining": 2}
    conn = mcp_server._connect()
    try:
        assert len(mcp_server.txn_list(conn, category="Food", include_children=True)) == 3
    finally:
        conn.close()
    with pytest.raises(mcp_server.ToolError, match="until"):
        mcp_server.categorize(since="2026-02-01", until="2026-01-01")
    path.write_text(_toml({**COFFEE, "category": "Nope" + ESC}), encoding="utf-8")
    with pytest.raises(mcp_server.ToolError, match="rule 1") as info:
        mcp_server.categorize()
    assert_clean(str(info.value))
    monkeypatch.delenv("PF_RULES_FILE")
    with pytest.raises(mcp_server.ToolError) as info:
        mcp_server.categorize()
    assert "PF_RULES_FILE" in str(info.value) and "--" not in str(info.value)


def test_categorize_dry_run_rows_are_bounded(live, monkeypatch):
    db_path, _ = live
    dry = mcp_server.categorize(dry_run=True)
    assert len(dry["rows"]) == 4 and dry["rows_truncated"] == 0
    monkeypatch.setattr(mcp_server, "MCP_ROW_CAP", 1)
    dry = mcp_server.categorize(dry_run=True)
    assert [r["txn_id"] for r in dry["rows"]] == [1] and dry["rows_truncated"] == 3
    real = mcp_server.categorize()
    assert "rows" not in real and "rows_truncated" not in real
    assert real["counts"] == dry["counts"]


def test_mcp_txn_set_category(live):
    db_path, _ = live
    rows = mcp_server.txn_set_category([1, 2], "Food:Coffee")
    assert [(r["txn_id"], r["category"], r["category_source"]) for r in rows] == [
        (1, "Food:Coffee", "manual"), (2, "Food:Coffee", "manual")]
    rows = mcp_server.txn_set_category([2], None)
    assert rows[0]["category"] is None and rows[0]["category_source"] is None
    before = _live_state(db_path)
    for args, match in ((([1, 3], "Food:Coffee"), "already has that category"),
                        (([3, 4], None), "no category to clear"),
                        ((list(range(1, 502)), "Food"), "at most 500"),
                        (("1", "Food"), "list of integers"),
                        (([3], "Food:Tea"), "no category")):
        with pytest.raises(mcp_server.ToolError, match=match):
            mcp_server.txn_set_category(*args)
    assert _live_state(db_path) == before


def test_mcp_import_file_categorizes_and_warns(live, tmp_path):
    db_path, path = live
    dry = mcp_server.import_file("jan.ofx", "Checking", dry_run=True)
    assert dry["categorized"] == 2 and dry["warnings"] == []
    path.write_text("not toml [", encoding="utf-8")
    result = mcp_server.import_file("jan.ofx", "Checking")
    assert result["status"] == "imported" and result["categorized"] == 0
    assert "not valid TOML" in result["warnings"][0]
    assert "no snapshot taken" in result["warnings"][1]
    assert _live_state(db_path)[7] == (None, None, None)


def test_mcp_paths_reports_the_rules_file(live):
    _, path = live
    assert mcp_server.paths()["rules_file"] == {"path": str(path), "exists": True}


# --- verifier findings ----------------------------------------------------------------------

DEEP = b"x = " + b"[" * 5000 + b"]" * 5000


def test_deeply_nested_rules_file_is_a_short_rules_error(books, rules_path):
    rules_path.path.write_bytes(DEEP)
    with pytest.raises(rules.RulesError, match="nested too deeply") as info:
        rules.load_rules(books, rules_path.path)
    assert len(str(info.value)) < 300


def test_any_parser_failure_is_a_rules_error(books, rules_path, monkeypatch):
    def explode(text):
        raise ValueError("internal parser failure")
    monkeypatch.setattr(tomllib, "loads", explode)
    with pytest.raises(rules.RulesError, match=r"could not be parsed as TOML \(ValueError\)"):
        rules.load_rules(books, rules_path(COFFEE))


def test_deeply_nested_rules_file_through_the_cli(pf, rules_path, write_ofx):
    rules_path.path.write_bytes(DEEP)
    rc, out, err = pf("--rules-file", rules_path.path, "categorize")
    assert rc == 1 and out == "" and err.count("\n") == 1
    assert err.startswith("error: rules file ") and "nested too deeply" in err
    rc, out, err = pf("--rules-file", rules_path.path, "import",
                      write_ofx("jan.ofx", STATEMENT), "--account", "Checking", "--json")
    result = json.loads(out)
    assert rc == 0 and result["status"] == "imported" and result["counts"]["new"] == 3
    assert "nested too deeply" in result["warnings"][0] and "Traceback" not in err
    assert len(json.loads(pf("txn", "list", "--json")[1])) == 9


def test_deeply_nested_rules_file_through_mcp(live):
    db_path, path = live
    path.write_bytes(DEEP)
    with pytest.raises(mcp_server.ToolError, match="nested too deeply") as info:
        mcp_server.categorize()
    assert len(str(info.value)) < 300
    result = mcp_server.import_file("jan.ofx", "Checking")
    assert result["status"] == "imported" and "nested too deeply" in result["warnings"][0]


def _call(server, name, args):
    return asyncio.run(server.call_tool(name, args))


@pytest.mark.parametrize("name,args", [
    ("txn_set_category", {"txn_ids": [True], "category": "Food"}),
    ("txn_set_category", {"txn_ids": ["1"], "category": "Food"}),
    ("txn_set_category", {"txn_ids": [1.0], "category": "Food"}),
    ("txn_set_category", {"txn_ids": [1], "category": 5}),
    ("txn_set_category", {"txn_ids": [1], "category": True}),
    ("categorize", {"dry_run": "yes"}),
    ("categorize", {"dry_run": "true"}),
    ("categorize", {"dry_run": 1}),
    ("txn_list", {"uncategorized": "yes"}),
    ("txn_list", {"category": "Food", "include_children": "1"}),
    ("txn_count", {"uncategorized": "yes"}),
    ("txn_count", {"category": "Food", "include_children": "1"}),
])
def test_mcp_strict_arguments_through_call_tool(live, name, args):
    pytest.importorskip("mcp.server.fastmcp")
    from mcp.server.fastmcp.exceptions import ToolError as SdkToolError

    db_path, _ = live
    server = mcp_server.build_server()
    before = _live_state(db_path)
    with pytest.raises(SdkToolError, match="validation error"):
        _call(server, name, args)
    assert _live_state(db_path) == before


def test_mcp_strict_arguments_accept_real_values(live):
    pytest.importorskip("mcp.server.fastmcp")
    db_path, _ = live
    server = mcp_server.build_server()
    _call(server, "txn_set_category", {"txn_ids": [1, 2], "category": "Food"})
    _call(server, "categorize", {"dry_run": True})
    _call(server, "txn_list", {"category": "Food", "include_children": True})
    state = _live_state(db_path)
    assert state[1] == state[2] == (1, "manual", None) and state[3] == (None, None, None)
    _call(server, "txn_set_category", {"txn_ids": [1], "category": None})
    assert _live_state(db_path)[1] == (None, None, None)


def test_mcp_tool_functions_refuse_non_boolean_flags(live):
    db_path, _ = live
    before = _live_state(db_path)
    with pytest.raises(mcp_server.ToolError, match="dry_run must be true or false"):
        mcp_server.categorize(dry_run="yes")
    with pytest.raises(mcp_server.ToolError, match="category must be"):
        mcp_server.txn_set_category([1], 5)
    with pytest.raises(mcp_server.ToolError, match="txn id must be an integer"):
        mcp_server.txn_set_category([True], "Food")
    conn = mcp_server._connect()
    try:
        with pytest.raises(mcp_server.ToolError, match="uncategorized must be"):
            mcp_server.txn_list(conn, uncategorized="yes")
        with pytest.raises(mcp_server.ToolError, match="include_children must be"):
            mcp_server.txn_list(conn, category="Food", include_children=1)
    finally:
        conn.close()
    assert _live_state(db_path) == before


@pytest.fixture()
def hostile_dir(tmp_path):
    path = tmp_path / ("priv" + "\u202e" + "dir")
    try:
        path.mkdir()
    except OSError:
        pytest.skip("this file system refuses U+202E in a name")
    return path


def test_cli_sanitizes_rules_file_paths(pf, hostile_dir):
    path = hostile_dir / "rules.toml"
    path.write_text(_toml(COFFEE), encoding="utf-8")
    rc, out, err = pf("--rules-file", path, "categorize", "--dry-run")
    assert rc == 0 and out.startswith("dry run: rules from ")
    assert_clean(out, err)
    rc, out, _ = pf("--rules-file", path, "--backup-dir", hostile_dir / "bk", "paths")
    assert rc == 0 and "rules_file" in out and "backup_dir" in out
    assert_clean(out)
    path.write_text(_toml({**COFFEE, "category": "Nope"}), encoding="utf-8")
    rc, out, err = pf("--rules-file", path, "categorize")
    assert rc == 1
    assert_clean(err)


@pytest.mark.skipif(os.name != "nt", reason="Windows device names")
@pytest.mark.parametrize("device", ["CON", "NUL", "con"])
def test_rules_file_refuses_windows_devices(books, device):
    with pytest.raises(rules.RulesError, match="not a regular file"):
        rules.load_rules(books, device)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes (POSIX)")
def test_rules_file_refuses_a_fifo_without_blocking(books, tmp_path):
    fifo = tmp_path / "rules.toml"
    os.mkfifo(fifo)
    with pytest.raises(rules.RulesError, match="not a regular file"):
        rules.load_rules(books, fifo)


@pytest.mark.skipif(os.name != "nt", reason="Windows device names")
def test_cli_categorize_with_a_device_rules_file(pf):
    rc, out, err = pf("--rules-file", "CON", "categorize")
    assert rc == 1 and "not a regular file" in err


def test_match_is_used_exactly_as_written(books, rules_path):
    _txn(books, 1, "2026-01-12", "k7", -100, payee="MERCHANT10")
    _txn(books, 1, "2026-01-13", "k8", -100, payee="Merchant1 store")
    _txn(books, 1, "2026-01-14", "k9", -100, payee="Merchant1")
    rule = {"label": "m1", "match": "merchant1 ", "category": "Food"}
    loaded = rules.load_rules(books, rules_path(rule))
    assert loaded[0].needle == "merchant1 "
    _categorize(books, rules_path.path)
    state = _state(books)
    assert state[8] == (1, "rule", "m1")
    assert state[7] == state[9] == (None, None, None)
    _categorize(books, rules_path({**rule, "match": " coffee"}))
    state = _state(books)
    assert state[1] == state[4] == (1, "rule", "m1")  # "CORNER COFFEE", "Corner Coffee Kiosk"
    assert state[8] == (None, None, None)


@pytest.mark.parametrize("match,error", [
    ("", "'match' must not be empty"),
    (" \t ", "'match' must not be empty"),
    ("   ", "'match' must not be empty"),
    ("a\tb", "control, format"),
    ("cafe\u200b", "control, format"),
])
def test_match_refusals(books, rules_path, match, error):
    with pytest.raises(rules.RulesError, match=error):
        rules.load_rules(books, rules_path({**COFFEE, "match": match}))


def test_label_is_still_trimmed(books, rules_path):
    assert rules.load_rules(books, rules_path({**COFFEE, "label": "  coffee "}))[0].label == \
        "coffee"


def test_rules_file_with_a_utf8_bom(books, rules_path):
    rules_path.path.write_bytes(b"\xef\xbb\xbf" + _toml(COFFEE, MARKET).encode("utf-8"))
    assert [r.label for r in rules.load_rules(books, rules_path.path)] == ["coffee", "market"]


EXAMPLE = Path(__file__).resolve().parent.parent / "rules.example.toml"


def test_rules_example_validates_after_the_commands_in_its_header(capsys, tmp_path):
    db_path = tmp_path / "data" / "pf.db"
    assert run(capsys, "--db", db_path, "migrate")[0] == 0
    commands = [line[len("#   pf "):] for line in EXAMPLE.read_text("utf-8").splitlines()
                if line.startswith("#   pf ")]
    assert len(commands) == 11
    conn = db.connect(db_path)
    try:
        with pytest.raises(rules.RulesError):  # nothing it names exists yet
            rules.load_rules(conn, EXAMPLE)
        for command in commands:
            rc, _, err = run(capsys, "--db", db_path, *shlex.split(command))
            assert rc == 0, (command, err)
        loaded = rules.load_rules(conn, EXAMPLE)
    finally:
        conn.close()
    assert [r.label for r in loaded] == ["coffee", "groceries", "alex payroll",
                                         "corner fuel pump", "corner fuel shop",
                                         "paid-for-a-friend", "checking leftovers"]
    assert (loaded[3].min_amount, loaded[3].max_amount) == (20000, None)
    assert (loaded[4].min_amount, loaded[4].max_amount) == (None, 20000)
    assert loaded[6].needle is None
    assert len(set(loaded[1].account_ids)) == 2


def test_category_paths_are_case_sensitive_but_match_is_not(books, rules_path):
    with pytest.raises(ValueError, match="no category 'food:coffee'"):
        categories.category_id(books, "food:coffee")
    with pytest.raises(rules.RulesError, match="no category 'FOOD'"):
        rules.load_rules(books, rules_path({**COFFEE, "category": "FOOD"}))
    _categorize(books, rules_path({**COFFEE, "match": "CoRnEr CoFfEe"}))
    assert _state(books)[1] == (2, "rule", "coffee")


# --- amount bounds (min_amount / max_amount) -------------------------------------------------

PUMP = {"label": "pump", "match": "corner fuel", "category": "Food:Groceries",
        "min_amount": "20.00"}
SHOP = {"label": "shop", "match": "corner fuel", "category": "Food", "max_amount": "20.00"}


def _row(amount, currency="USD", account_id=1, owner_id=1, payee="Corner Fuel #3"):
    return {"txn_id": 1, "account_id": account_id, "owner_id": owner_id,
            "amount_minor": amount, "currency": currency, "payee": payee, "description": None}


def _label(loaded, amount, **kwargs):
    rule = rules.first_match(loaded, _row(amount, **kwargs))
    return rule.label if rule else None


@pytest.mark.parametrize("sign", [1, -1])
def test_amount_bounds_inclusive_min_exclusive_max(books, rules_path, sign):
    lo = rules.load_rules(books, rules_path({**COFFEE, "match": "fuel", "min_amount": "20.00"}))
    hi = rules.load_rules(books, rules_path({**COFFEE, "match": "fuel", "max_amount": "20.00"}))
    both = rules.load_rules(books, rules_path({**COFFEE, "match": "fuel", "min_amount": "5",
                                               "max_amount": "20.00"}))
    for amount, low, high, between in ((1999, None, "coffee", "coffee"),
                                       (2000, "coffee", None, None),
                                       (2001, "coffee", None, None),
                                       (499, None, "coffee", None),
                                       (500, None, "coffee", "coffee")):
        assert _label(lo, sign * amount) == low, amount
        assert _label(hi, sign * amount) == high, amount
        assert _label(both, sign * amount) == between, amount


def test_complementary_bounds_partition_every_amount_exactly_once(books, rules_path):
    pump_only = rules.load_rules(books, rules_path(PUMP))
    shop_only = rules.load_rules(books, rules_path(SHOP))
    for amount in range(-5000, 5001, 7):
        hits = [_label(pump_only, amount), _label(shop_only, amount)]
        assert hits.count(None) == 1, amount
        expected = "pump" if abs(amount) >= 2000 else "shop"
        assert [h for h in hits if h] == [expected], amount
    for amount in range(1990, 2011):
        assert _label(pump_only + shop_only, amount) == ("pump" if amount >= 2000 else "shop")
        assert _label(pump_only + shop_only, -amount) == _label(pump_only + shop_only, amount)


def test_zero_amount(books, rules_path):
    zero_min = rules.load_rules(books, rules_path({**PUMP, "min_amount": 0}))
    assert _label(zero_min, 0) == "pump"
    assert _label(rules.load_rules(books, rules_path(SHOP)), 0) == "shop"
    assert _label(rules.load_rules(books, rules_path({**PUMP, "min_amount": "0.01"})), 0) is None


def test_string_and_integer_bounds_are_equivalent(books, rules_path):
    forms = ["20", "20.00", "20.0", "20.", "+20", " 20 ", "20,00", "20.000"]
    for form in forms + [20]:
        loaded = rules.load_rules(books, rules_path({**PUMP, "min_amount": form}))
        assert loaded[0].min_amount == 20000, form
    assert rules.load_rules(books, rules_path({**SHOP, "max_amount": ".5"}))[0].max_amount == 500
    assert rules.load_rules(books, rules_path({**SHOP, "max_amount": "0.005"}))[0] \
        .max_amount == 5


def test_amount_bounds_combine_with_direction_account_and_owner(books, rules_path):
    loaded = rules.load_rules(books, rules_path(
        {**PUMP, "label": "refund", "direction": "in"},
        {**PUMP, "label": "card", "account": "Card"},
        {**PUMP, "label": "alex", "owner": "Alex"},
        {**PUMP, "label": "other"},
        SHOP))
    assert _label(loaded, 2500) == "refund"
    assert _label(loaded, -2500, account_id=2, owner_id=2) == "card"
    assert _label(loaded, -2500, owner_id=2) == "alex"
    assert _label(loaded, -2500) == "other"
    assert _label(loaded, 1500) == "shop" and _label(loaded, -1500, account_id=2) == "shop"
    assert _label(loaded, -2500, payee="Elsewhere") is None


def test_rules_without_bounds_are_unchanged(books, rules_path):
    loaded = rules.load_rules(books, rules_path(COFFEE))
    assert (loaded[0].min_amount, loaded[0].max_amount) == (None, None)
    for amount in (0, 1, -1, 10**14, -(10**14)):
        assert _label(loaded, amount, payee="corner coffee") == "coffee"


# --- rules without match (#60) ---------------------------------------------------------------

def test_matchless_rule_with_account_categorizes_rows_without_text(books, rules_path):
    blank = _txn(books, 2, "2026-01-11", "k7", -700, payee=None, description="")
    path = rules_path(COFFEE, {"label": "card rest", "account": "Card", "category": "Food"})
    assert rules.load_rules(books, path)[1].needle is None
    _categorize(books, path)
    state = _state(books)
    assert state[4] == (2, "rule", "coffee")                     # Card coffee: file order
    assert state[5] == state[blank] == (1, "rule", "card rest")  # the rest of Card
    assert state[1] == (2, "rule", "coffee")
    assert state[2] == state[3] == state[6] == (None, None, None)  # Checking untouched


@pytest.mark.parametrize("condition,hit,miss", [
    ({"direction": "out"}, {"amount": -100}, {"amount": 100}),
    ({"owner": "Alex"}, {"amount": -100, "owner_id": 2}, {"amount": -100, "owner_id": 1}),
    ({"min_amount": "20.00"}, {"amount": -2500}, {"amount": -1500}),
    ({"max_amount": "20.00"}, {"amount": -1500}, {"amount": -2500}),
])
def test_matchless_rule_with_one_other_condition(books, rules_path, condition, hit, miss):
    loaded = rules.load_rules(books, rules_path({"label": "only", "category": "Food",
                                                 **condition}))
    assert loaded[0].needle is None
    assert rules.matches(loaded[0], _row(payee=None, **hit))
    assert not rules.matches(loaded[0], _row(payee=None, **miss))


def test_matchless_rule_without_conditions_applies_nothing(books, rules_path):
    before = _state(books)
    path = rules_path(COFFEE, {"label": "b", "category": "Food"})
    with pytest.raises(rules.RulesError, match=r"rule 2 \('b'\): missing required key 'match'"):
        _categorize(books, path)
    assert _state(books) == before


# --- account lists (#61) ---------------------------------------------------------------------

def test_rule_account_list_matches_any_listed_account(books, rules_path):
    _categorize(books, rules_path({**COFFEE, "match": "coffee", "account": ["Checking", "Card"]}))
    state = _state(books)
    assert state[1] == state[4] == (2, "rule", "coffee")
    assert all(state[t] == (None, None, None) for t in (2, 3, 5, 6))
    _categorize(books, rules_path({**COFFEE, "match": "coffee", "account": ["Card"]}))
    state = _state(books)
    assert state[4] == (2, "rule", "coffee")
    assert state[1] == (None, None, None)  # Checking is not listed: re-derived, cleared


def test_rule_account_list_never_matches_an_unlisted_account(books, rules_path):
    accounts.add_account(books, name="Savings", type="savings")
    loaded = rules.load_rules(books, rules_path({**COFFEE, "account": ["Checking", "Card"]}))
    row = dict(_row(-100, payee="corner coffee"))
    assert [rules.matches(loaded[0], {**row, "account_id": a}) for a in (1, 2, 3)] == \
        [True, True, False]


def test_rule_account_single_string_unchanged(books, rules_path):
    loaded = rules.load_rules(books, rules_path({**COFFEE, "match": "coffee", "account": "Card"}))
    assert loaded[0].account_ids == (2,)
    _categorize(books, rules_path({**COFFEE, "match": "coffee", "account": "Card"}))
    state = _state(books)
    assert state[4] == (2, "rule", "coffee") and state[1] == (None, None, None)


def test_rule_account_one_element_list_equals_string_and_repeats_dedupe(books, rules_path):
    one = rules.load_rules(books, rules_path({**COFFEE, "account": ["Card"]}))[0]
    bare = rules.load_rules(books, rules_path({**COFFEE, "account": "Card"}))[0]
    assert one == bare and one.account_ids == (2,)
    assert rules.load_rules(books, rules_path(
        {**COFFEE, "account": ["Card", "Card"]}))[0].account_ids == (2,)
    assert rules.load_rules(books, rules_path(
        {**COFFEE, "account": ["Card", "Checking", "Card"]}))[0].account_ids == (2, 1)


def test_rule_account_list_unknown_name_applies_nothing(books, rules_path):
    before = _state(books)
    path = rules_path({**COFFEE, "match": "coffee", "account": ["Card", "Savings"]})
    with pytest.raises(rules.RulesError, match=r"rule 1 \('coffee'\): no account named"):
        _categorize(books, path)
    assert _state(books) == before


def test_categorize_json_rule_counts_per_rule_with_account_list(books, rules_path):
    result = _categorize(books, rules_path(
        {**COFFEE, "match": "coffee", "account": ["Checking", "Card"]}, MARKET))
    assert result["rules"] == [{"label": "coffee", "matched": 2},
                               {"label": "market", "matched": 1}]


def test_amount_bounds_follow_each_currency_exponent(books, rules_path):
    loaded = rules.load_rules(books, rules_path({**PUMP, "min_amount": "20.005"}))
    assert _label(loaded, 2000) is None and _label(loaded, 2001) == "pump"     # USD cents
    assert _label(loaded, 20, currency="JPY") is None
    assert _label(loaded, 21, currency="JPY") == "pump"
    assert _label(loaded, 20004, currency="KWD") is None
    assert _label(loaded, 20005, currency="KWD") == "pump"


def test_categorize_honours_amount_bounds(books, rules_path):
    _txn(books, 1, "2026-01-11", "k7", -4500, payee="CORNER FUEL 12")
    _txn(books, 1, "2026-01-12", "k8", -2000, payee="Corner Fuel")
    _txn(books, 1, "2026-01-13", "k9", -1999, payee="corner fuel")
    _txn(books, 2, "2026-01-14", "k10", 350, payee="Corner Fuel refund")
    result = _categorize(books, rules_path(PUMP, SHOP))
    assert result["rules"] == [{"label": "pump", "matched": 2},
                               {"label": "shop", "matched": 2}]
    state = _state(books)
    assert state[7] == state[8] == (3, "rule", "pump")
    assert state[9] == state[10] == (1, "rule", "shop")


@pytest.mark.parametrize("value,match", [
    (20.0, "not a TOML float"),
    (True, "not bool"),
    (False, "not bool"),
    ([20], "not list"),
    ("-20", "must not be negative"),
    ("-0", "must not be negative"),
    (" -1.00", "must not be negative"),
    (-5, "must not be negative"),
    ("20.0001", "4 decimal places"),
    ("twenty", "not a plain decimal number"),
    ("$20", "not a plain decimal number"),
    ("1,000.00", "not a plain decimal number"),
    ("2e3", "not a plain decimal number"),
    ("2 0", "not a plain decimal number"),
    ("", "amount is empty"),
    ("   ", "amount is empty"),
    ("1000000000000", "implausibly large"),
    (10**12, "implausibly large"),
    (2**63 - 1, "implausibly large"),
    ("9" * 41, "too long"),
])
def test_amount_bound_refusals(books, rules_path, value, match):
    for key in ("min_amount", "max_amount"):
        path = rules_path(COFFEE, {**SHOP, key: value} if key == "max_amount"
                          else {**PUMP, key: value})
        with pytest.raises(rules.RulesError) as info:
            rules.load_rules(books, path)
        message = str(info.value)
        assert "rule 2 (" in message and f"'{key}'" in message and match in message, message
        assert str(path) in message


def test_amount_bound_refusals_for_tables_dates_and_order(books, rules_path):
    head = _toml(COFFEE) + "[[rule]]\nlabel = 'x'\nmatch = 'y'\ncategory = 'Food'\n"
    for value, match in (("{ a = 1 }", "not dict"), ("2026-01-01", "not date")):
        with pytest.raises(rules.RulesError, match=match) as info:
            rules.load_rules(books, rules_path(text=head + f"min_amount = {value}\n"))
        assert "rule 2 ('x'): 'min_amount'" in str(info.value)
    for lo, hi in (("20", "20.00"), ("30", 20)):
        with pytest.raises(rules.RulesError, match="rule 1 \\('pump'\\): 'min_amount' must be "
                                                   "less than 'max_amount'"):
            rules.load_rules(books, rules_path({**PUMP, "min_amount": lo, "max_amount": hi}))
    for extra in ({"max_amount": 0}, {"max_amount": "0.000"}, {"min_amount": 0, "max_amount": "0"}):
        with pytest.raises(rules.RulesError, match="rule 1 \\('pump'\\): 'max_amount' must be "
                                                   "greater than 0"):
            rules.load_rules(books, rules_path({**PUMP, **extra}))
    loaded = rules.load_rules(books, rules_path({**PUMP, "min_amount": "19.99",
                                                 "max_amount": 20}))
    assert (loaded[0].min_amount, loaded[0].max_amount) == (19990, 20000)


@pytest.mark.parametrize("value", [ESC + "20", "2\u202e0", "20\u200b", HOSTILE, "20" + ESC])
def test_amount_bound_hostile_text_is_never_echoed(pf, rules_path, value):
    path = rules_path(COFFEE, {**PUMP, "max_amount": value})
    with pytest.raises(rules.RulesError) as info:
        conn = db.connect(pf.db_path)
        try:
            rules.load_rules(conn, path)
        finally:
            conn.close()
    assert_clean(str(info.value))
    assert "rule 2 ('pump'): 'max_amount'" in str(info.value)
    rc, out, err = pf("--rules-file", path, "categorize")
    assert rc == 1 and out == "" and err.count("\n") == 1 and "'max_amount'" in err
    assert_clean(err)


def test_import_honours_amount_bounds(pf, rules_path, write_ofx):
    stmt = write_ofx("fuel.ofx", build_ofx([
        txn("F1", amt="-45.00", name="CORNER FUEL 12"),
        txn("F2", amt="-20.00", name="Corner Fuel", dt="20260106"),
        txn("F3", amt="-19.99", name="Corner Fuel", dt="20260107"),
        txn("F4", amt="3.50", name="Corner Fuel refund", dt="20260108"),
    ]))
    rc, out, err = pf("--rules-file", rules_path(PUMP, SHOP), "import", stmt, "--account",
                      "Checking", "--json")
    result = json.loads(out)
    assert rc == 0 and result["categorized"] == 4, err
    rows = json.loads(pf("txn", "list", "--json")[1])
    got = {r["amount_minor"]: r["category_rule"] for r in rows if r["import_batch_id"] == 1}
    assert got == {-4500: "pump", -2000: "pump", -1999: "shop", 350: "shop"}

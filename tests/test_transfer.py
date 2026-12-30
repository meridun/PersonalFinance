"""Transfers between the owner's own accounts (005_transfer_link): the migration, the
candidate rule (same-day, offset-day, window bound, ambiguous, one-sided), linking and
unlinking (reversible, never touching txn rows), the refusals, bulk confirm, the
database-level guards against raw SQL, the `pf transfer` verbs and the read-only MCP tools;
dismissed pairs (013_transfer_dismissal, #63).

Every account, payee and amount here is invented.
"""

import asyncio
import json
import shutil
import sqlite3

import pytest
from conftest import all_migrations

from personalfinance import accounts, cli, db, ledger, mcp_server, transfers

NOW = "2026-01-01T00:00:00+00:00"
HOSTILE = "Sav‮ings​"      # a bidi override and a zero-width space
UNSAFE = ("‮", "​", "\u001b")


def run(capsys, *argv):
    rc = cli.main([str(a) for a in argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


def _txn(conn, account_id, posted_on, key, amount, currency="USD", payee=None):
    cur = conn.execute(
        "INSERT INTO txn (account_id, posted_on, amount_minor, currency, payee, dedup_key, "
        "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (account_id, posted_on, amount, currency, payee, key, NOW))
    conn.commit()
    return cur.lastrowid


@pytest.fixture()
def books(conn):
    """Checking (1), Savings (2), Card (3), Euro (4, EUR), Alex savings (5, owner Alex)."""
    accounts.add_owner(conn, name="Alex")
    accounts.add_account(conn, name="Checking", type="checking")
    accounts.add_account(conn, name="Savings", type="savings")
    accounts.add_account(conn, name="Card", type="credit_card")
    accounts.add_account(conn, name="Euro", type="savings", currency="EUR")
    accounts.add_account(conn, name="Alex savings", type="savings", owner="Alex")
    return conn


def _txn_state(conn):
    return [tuple(r) for r in conn.execute("SELECT * FROM txn ORDER BY txn_id")]


def _pairs(result):
    return [(p["out"]["txn_id"], p["in"]["txn_id"]) for p in result["unambiguous"]]


# --- migration ------------------------------------------------------------------------------

def test_migrate_applies_005(conn):
    assert "013_transfer_dismissal.sql" in db.applied_versions(conn)
    names = {(r["type"], r["name"]) for r in conn.execute(
        "SELECT type, name FROM sqlite_master")}
    assert {("table", "transfer_link"), ("trigger", "transfer_link_insert_guard"),
            ("trigger", "transfer_link_immutable"), ("trigger", "txn_linked_immutable"),
            ("index", "idx_txn_amount")} <= names


def test_migration_from_a_populated_004_database(tmp_path, db_path):
    migs = tmp_path / "migs004"
    migs.mkdir()
    for name in ("001_init.sql", "002_owner.sql", "003_owner_period.sql",
                 "004_category_source.sql"):
        shutil.copy(db.DEFAULT_MIGRATIONS_DIR / name, migs)
    conn = db.connect(db_path)
    try:
        assert len(db.migrate(conn, migs)) == 4
        conn.execute("INSERT INTO account (owner_id, name, type, created_at) "
                     "VALUES (1, 'Checking', 'checking', ?)", (NOW,))
        conn.execute("INSERT INTO account (owner_id, name, type, created_at) "
                     "VALUES (1, 'Savings', 'savings', ?)", (NOW,))
        _txn(conn, 1, "2026-01-05", "k1", -2500)
        _txn(conn, 2, "2026-01-05", "k2", 2500)
        before = _txn_state(conn)
        assert db.migrate(conn) == all_migrations()[4:]
        after = _txn_state(conn)  # 014 adds a trailing, NULL note column
        assert [r[-1] for r in after] == [None] * len(before)
        assert [r[:-1] for r in after] == before
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert _pairs(transfers.find_candidates(conn)) == [(1, 2)]
    finally:
        conn.close()


def test_pf_migrate_applies_005(capsys, db_path):
    rc, out, _ = run(capsys, "--db", db_path, "migrate")
    assert rc == 0
    assert "applied 005_transfer_link.sql" in out


# --- candidates -----------------------------------------------------------------------------

def test_same_day_pair_is_unambiguous(books):
    o = _txn(books, 1, "2026-01-10", "o", -5000)
    i = _txn(books, 2, "2026-01-10", "i", 5000)
    result = transfers.find_candidates(books)
    assert result["window_days"] == transfers.DEFAULT_WINDOW_DAYS == 3
    assert _pairs(result) == [(o, i)]
    pair = result["unambiguous"][0]
    assert pair["days_apart"] == 0 and pair["cross_owner"] is False
    assert pair["out"] == ledger.transaction_rows(books, [o])[o]
    assert result["ambiguous"] == []


def test_offset_day_pair_and_the_window_bound(books):
    o3 = _txn(books, 1, "2026-01-10", "o3", -700)
    i3 = _txn(books, 2, "2026-01-13", "i3", 700)        # 3 days: inside the default window
    o4 = _txn(books, 1, "2026-02-10", "o4", -800)
    i4 = _txn(books, 3, "2026-02-06", "i4", 800)        # 4 days (in leg first): outside
    assert _pairs(transfers.find_candidates(books)) == [(o3, i3)]
    wide = transfers.find_candidates(books, window_days=4)
    assert _pairs(wide) == [(o3, i3), (o4, i4)]
    assert [p["days_apart"] for p in wide["unambiguous"]] == [3, 4]
    assert _pairs(transfers.find_candidates(books, window_days=2)) == []
    assert _pairs(transfers.find_candidates(books, window_days=0)) == []


def test_never_candidates(books):
    _txn(books, 1, "2026-01-10", "same-acct-out", -100)
    _txn(books, 1, "2026-01-10", "same-acct-in", 100)
    _txn(books, 2, "2026-01-11", "usd", -200)
    _txn(books, 4, "2026-01-11", "eur", 200, currency="EUR")
    _txn(books, 2, "2026-01-12", "neg1", -300)
    _txn(books, 3, "2026-01-12", "neg2", -300)
    _txn(books, 2, "2026-01-13", "zero1", 0)
    _txn(books, 3, "2026-01-13", "zero2", 0)
    assert transfers.find_candidates(books, window_days=31) == {
        "window_days": 31, "unambiguous": [], "ambiguous": []}


def test_cross_owner_pairs_are_candidates_and_flagged(books):
    o = _txn(books, 1, "2026-01-10", "o", -900)
    i = _txn(books, 5, "2026-01-11", "i", 900)
    (pair,) = transfers.find_candidates(books)["unambiguous"]
    assert (pair["out"]["txn_id"], pair["in"]["txn_id"]) == (o, i)
    assert pair["cross_owner"] is True
    assert (pair["out"]["owner"], pair["in"]["owner"]) == ("Primary", "Alex")


def test_ambiguous_groups_list_every_option(books):
    o = _txn(books, 1, "2026-01-10", "o", -1000)
    i1 = _txn(books, 2, "2026-01-10", "i1", 1000)
    i2 = _txn(books, 3, "2026-01-11", "i2", 1000)
    o1 = _txn(books, 1, "2026-03-01", "o1", -2000)
    o2 = _txn(books, 3, "2026-03-02", "o2", -2000)
    i = _txn(books, 2, "2026-03-02", "i", 2000)
    result = transfers.find_candidates(books)
    assert result["unambiguous"] == []
    first, second = result["ambiguous"]
    assert [leg["txn_id"] for leg in first["legs"]] == [o, i1, i2]
    assert [(p["out_txn_id"], p["in_txn_id"], p["days_apart"]) for p in first["pairs"]] == [
        (o, i1, 0), (o, i2, 1)]
    assert [leg["txn_id"] for leg in second["legs"]] == [o1, o2, i]
    assert [(p["out_txn_id"], p["in_txn_id"]) for p in second["pairs"]] == [(o1, i), (o2, i)]


def test_one_sided_transfer_stays_visible_and_unlinked(books, capsys, db_path):
    lone = _txn(books, 1, "2026-01-10", "lone", -4200)
    result = transfers.find_candidates(books, window_days=31)
    assert result["unambiguous"] == [] and result["ambiguous"] == []
    assert transfers.link_unambiguous(books)["linked"] == []
    assert transfers.list_links(books) == []
    assert [t["txn_id"] for t in ledger.list_transactions(books)] == [lone]
    rc, out, _ = run(capsys, "--db", db_path, "txn", "list", "--json")
    assert rc == 0 and [t["txn_id"] for t in json.loads(out)] == [lone]


def test_linked_txns_are_not_candidates(books):
    o = _txn(books, 1, "2026-01-10", "o", -1000)
    i1 = _txn(books, 2, "2026-01-10", "i1", 1000)
    i2 = _txn(books, 3, "2026-01-11", "i2", 1000)
    transfers.link_pair(books, txn_ids=[o, i1])
    assert transfers.find_candidates(books) == {
        "window_days": 3, "unambiguous": [], "ambiguous": []}
    assert i2 in {t["txn_id"] for t in ledger.list_transactions(books)}


@pytest.mark.parametrize("bad", [-1, 32, True, "3", 2.0, None])
def test_window_is_validated(books, bad):
    with pytest.raises(ValueError, match="window"):
        transfers.find_candidates(books, window_days=bad)
    with pytest.raises(ValueError, match="window"):
        transfers.link_unambiguous(books, window_days=bad)


def test_find_candidates_needs_a_migrated_database(tmp_path):
    conn = db.connect(tmp_path / "empty.db")
    try:
        with pytest.raises(db.NotMigratedError):
            transfers.find_candidates(conn)
    finally:
        conn.close()


# --- link and unlink ------------------------------------------------------------------------

def test_link_orients_by_sign_in_either_order(books):
    o = _txn(books, 1, "2026-01-10", "o", -1500)
    i = _txn(books, 2, "2026-01-12", "i", 1500)
    link = transfers.link_pair(books, txn_ids=[i, o])
    assert (link["out"]["txn_id"], link["in"]["txn_id"]) == (o, i)
    assert link["days_apart"] == 2 and link["cross_owner"] is False
    assert link["transfer_link_id"] == 1 and link["created_at"]
    transfers.unlink(books, txn_id=o)
    again = transfers.link_pair(books, txn_ids=[o, i])
    assert (again["out"]["txn_id"], again["in"]["txn_id"]) == (o, i)


def test_link_and_unlink_never_change_txn_rows(books):
    o = _txn(books, 1, "2026-01-10", "o", -1500, payee="Transfer out")
    i = _txn(books, 2, "2026-01-12", "i", 1500, payee="Transfer in")
    _txn(books, 3, "2026-01-11", "other", -99)
    before = _txn_state(books)
    link = transfers.link_pair(books, txn_ids=[o, i])
    assert _txn_state(books) == before
    assert transfers.list_links(books) == [link]
    removed = transfers.unlink(books, txn_id=i)          # either leg finds the link
    assert removed == link
    assert _txn_state(books) == before
    assert transfers.list_links(books) == []
    assert books.execute("SELECT COUNT(*) FROM transfer_link").fetchone()[0] == 0


def test_list_links_newest_first(books):
    o1 = _txn(books, 1, "2026-01-10", "o1", -100)
    i1 = _txn(books, 2, "2026-01-10", "i1", 100)
    o2 = _txn(books, 1, "2026-02-10", "o2", -200)
    i2 = _txn(books, 2, "2026-02-10", "i2", 200)
    transfers.link_pair(books, txn_ids=[o1, i1])
    transfers.link_pair(books, txn_ids=[o2, i2])
    assert [link["out"]["txn_id"] for link in transfers.list_links(books)] == [o2, o1]


def test_explicit_confirm_ignores_the_window(books):
    o = _txn(books, 1, "2026-01-01", "o", -100)
    i = _txn(books, 2, "2026-03-01", "i", 100)
    assert transfers.link_pair(books, txn_ids=[o, i])["days_apart"] == 59


@pytest.fixture()
def refusals(books):
    ids = {
        "o": _txn(books, 1, "2026-01-10", "o", -1000),
        "i": _txn(books, 2, "2026-01-10", "i", 1000),
        "linked_o": _txn(books, 1, "2026-01-11", "lo", -500),
        "linked_i": _txn(books, 2, "2026-01-11", "li", 500),
        "same_acct": _txn(books, 1, "2026-01-10", "sa", 1000),
        "eur": _txn(books, 4, "2026-01-10", "eur", 1000, currency="EUR"),
        "other_amt": _txn(books, 3, "2026-01-10", "oa", 999),
        "neg": _txn(books, 3, "2026-01-10", "neg", -1000),
        "zero_a": _txn(books, 1, "2026-01-10", "z1", 0),
        "zero_b": _txn(books, 2, "2026-01-10", "z2", 0),
    }
    transfers.link_pair(books, txn_ids=[ids["linked_o"], ids["linked_i"]])
    return books, ids


@pytest.mark.parametrize(("legs", "message"), [
    (("linked_o", "i"), r"already linked to #4 - `pf transfer unlink --txn 3`"),
    (("o", "linked_i"), r"already linked to #3 - `pf transfer unlink --txn 4`"),
    (("o", "same_acct"), "same account"),
    (("o", "eur"), "currencies differ"),
    (("o", "other_amt"), r"not opposite: #1 -10\.00, #7 9\.99"),
    (("o", "neg"), "not opposite"),
    (("zero_a", "zero_b"), "not opposite"),
])
def test_link_refusals(refusals, legs, message):
    conn, ids = refusals
    before = (_txn_state(conn), transfers.list_links(conn))
    with pytest.raises(ValueError, match=message):
        transfers.link_pair(conn, txn_ids=[ids[legs[0]], ids[legs[1]]])
    assert (_txn_state(conn), transfers.list_links(conn)) == before
    assert not conn.in_transaction


@pytest.mark.parametrize(("txn_ids", "message"), [
    ([1], "exactly two"),
    ([1, 2, 3], "exactly two"),
    ([1, 1], "two different"),
    ([1, 999], r"no transaction #999 - see `pf txn list`"),
    ([1, True], "integer"),
    ("12", "list"),
])
def test_link_argument_refusals(refusals, txn_ids, message):
    conn, _ = refusals
    with pytest.raises(ValueError, match=message):
        transfers.link_pair(conn, txn_ids=txn_ids)
    assert not conn.in_transaction


def test_unlink_refusals(refusals):
    conn, ids = refusals
    with pytest.raises(ValueError, match=f"transaction #{ids['o']} is not linked"):
        transfers.unlink(conn, txn_id=ids["o"])
    with pytest.raises(ValueError, match="no transaction #999"):
        transfers.unlink(conn, txn_id=999)
    assert not conn.in_transaction


# --- bulk confirm ---------------------------------------------------------------------------

def test_link_unambiguous_skips_ambiguous_groups(books):
    o = _txn(books, 1, "2026-01-10", "o", -1000)
    i = _txn(books, 2, "2026-01-11", "i", 1000)
    amb_o = _txn(books, 1, "2026-02-10", "ao", -3000)
    amb_i1 = _txn(books, 2, "2026-02-10", "ai1", 3000)
    amb_i2 = _txn(books, 3, "2026-02-12", "ai2", 3000)
    lone = _txn(books, 3, "2026-03-01", "lone", -1)
    before = _txn_state(books)
    result = transfers.link_unambiguous(books)
    assert [(link["out"]["txn_id"], link["in"]["txn_id"]) for link in result["linked"]] == [
        (o, i)]
    assert result["ambiguous_skipped"] == 1
    linked = {link["out"]["txn_id"] for link in transfers.list_links(books)} | {
        link["in"]["txn_id"] for link in transfers.list_links(books)}
    assert linked == {o, i}
    assert not linked & {amb_o, amb_i1, amb_i2, lone}
    assert _txn_state(books) == before
    again = transfers.link_unambiguous(books)
    assert again == {"linked": [], "ambiguous_skipped": 1, "parts_skipped": 0}
    assert not books.in_transaction


# --- database-level guards (raw SQL) --------------------------------------------------------

def _insert_link(conn, out_id, in_id, verb="INSERT"):
    conn.execute(f"{verb} INTO transfer_link (out_txn_id, in_txn_id, created_at) "
                 "VALUES (?, ?, ?)", (out_id, in_id, NOW))


def test_raw_sql_guards(books):
    o = _txn(books, 1, "2026-01-10", "o", -1000)
    i = _txn(books, 2, "2026-01-10", "i", 1000)
    i2 = _txn(books, 3, "2026-01-10", "i2", 1000)
    same = _txn(books, 1, "2026-01-10", "same", 1000)
    eur = _txn(books, 4, "2026-01-10", "eur", 1000, currency="EUR")
    for out_id, in_id in ((i, o), (o, same), (o, eur), (o, 999), (o, o)):
        with pytest.raises(sqlite3.IntegrityError):
            _insert_link(books, out_id, in_id)
    books.rollback()
    _insert_link(books, o, i)
    books.commit()
    for verb in ("INSERT", "INSERT OR REPLACE", "REPLACE"):
        with pytest.raises(sqlite3.IntegrityError, match="already linked"):
            _insert_link(books, o, i2, verb)
    books.rollback()
    with pytest.raises(sqlite3.IntegrityError):
        books.execute("UPDATE transfer_link SET in_txn_id = ?", (i2,))
    with pytest.raises(sqlite3.IntegrityError):
        books.execute("UPDATE transfer_link SET created_at = 'x'")
    for column, value in (("amount_minor", -999), ("currency", "EUR"), ("account_id", 3)):
        with pytest.raises(sqlite3.IntegrityError, match="linked"):
            books.execute(f"UPDATE txn SET {column} = ? WHERE txn_id = ?", (value, o))
    with pytest.raises(sqlite3.IntegrityError):
        books.execute("DELETE FROM txn WHERE txn_id = ?", (o,))
    with pytest.raises(sqlite3.IntegrityError, match="linked"):
        books.execute("REPLACE INTO txn (txn_id, account_id, posted_on, amount_minor, "
                      "dedup_key, created_at) VALUES (?, 1, '2026-01-10', -5, 'o', ?)",
                      (o, NOW))
    books.rollback()
    books.execute("UPDATE txn SET posted_on = '2026-01-20', payee = 'x' WHERE txn_id = ?", (o,))
    books.execute("UPDATE txn SET amount_minor = 5 WHERE txn_id = ?", (i2,))  # not linked
    books.execute("DELETE FROM transfer_link")
    books.commit()
    assert transfers.list_links(books) == []


# --- CLI ------------------------------------------------------------------------------------

@pytest.fixture()
def cli_books(books, db_path):
    ids = {
        "o": _txn(books, 1, "2026-01-10", "o", -1000, payee=HOSTILE),
        "i": _txn(books, 2, "2026-01-11", "i", 1000),
        "ao": _txn(books, 1, "2026-02-10", "ao", -3000),
        "ai1": _txn(books, 2, "2026-02-10", "ai1", 3000),
        "ai2": _txn(books, 3, "2026-02-12", "ai2", 3000),
    }
    return db_path, ids


def test_cli_candidates_json_and_text(capsys, cli_books, books):
    db_path, _ = cli_books
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "candidates", "--json")
    assert rc == 0 and json.loads(out) == transfers.find_candidates(books)
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "candidates", "--window-days", "0",
                     "--json")
    assert rc == 0 and json.loads(out)["window_days"] == 0
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "candidates")
    assert rc == 0
    assert "#1" in out and "#2" in out and "ambiguous:" in out and "-10.00" in out
    for ch in UNSAFE:
        assert ch not in out


def test_cli_candidates_bad_window(capsys, cli_books):
    db_path, _ = cli_books
    rc, out, err = run(capsys, "--db", db_path, "transfer", "candidates", "--window-days", "99")
    assert rc == 1 and err.startswith("error:") and "window" in err and out == ""


def test_cli_confirm_list_unlink(capsys, cli_books, books):
    db_path, ids = cli_books
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "confirm", "--txn", ids["i"],
                     "--txn", ids["o"], "--json")
    assert rc == 0
    link = json.loads(out)
    assert (link["out"]["txn_id"], link["in"]["txn_id"]) == (ids["o"], ids["i"])
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "list", "--json")
    assert rc == 0 and json.loads(out) == [link]
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "list")
    assert rc == 0 and f"#{ids['o']}" in out and "Sav" in out
    for ch in UNSAFE:
        assert ch not in out
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "unlink", "--txn", ids["o"], "--json")
    assert rc == 0 and json.loads(out) == link
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "list")
    assert rc == 0 and "no transfer links" in out
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "confirm", "--txn", ids["i"],
                     "--txn", ids["o"])
    assert rc == 0 and "linked" in out
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "unlink", "--txn", ids["i"])
    assert rc == 0 and "unlinked" in out
    rc, _, err = run(capsys, "--db", db_path, "transfer", "unlink", "--txn", ids["i"])
    assert rc == 1 and "is not linked" in err


def test_cli_confirm_all_unambiguous(capsys, cli_books, books):
    db_path, ids = cli_books
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "confirm", "--all-unambiguous",
                     "--json")
    assert rc == 0
    result = json.loads(out)
    assert [(x["out"]["txn_id"], x["in"]["txn_id"]) for x in result["linked"]] == [
        (ids["o"], ids["i"])]
    assert result["ambiguous_skipped"] == 1
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "confirm", "--all-unambiguous")
    assert rc == 0 and "linked 0" in out and "ambiguous" in out


def test_cli_confirm_argument_errors(capsys, cli_books):
    db_path, ids = cli_books
    with pytest.raises(SystemExit) as exc:
        run(capsys, "--db", db_path, "transfer", "confirm", "--txn", ids["o"],
            "--all-unambiguous")
    assert exc.value.code == 2
    with pytest.raises(SystemExit):
        run(capsys, "--db", db_path, "transfer", "confirm")
    capsys.readouterr()  # drop argparse's usage text
    rc, _, err = run(capsys, "--db", db_path, "transfer", "confirm", "--txn", ids["o"],
                     "--txn", ids["i"], "--window-days", "5")
    assert rc == 1 and err.startswith("error:") and "--window-days" in err
    rc, _, err = run(capsys, "--db", db_path, "transfer", "confirm", "--txn", ids["o"])
    assert rc == 1 and "exactly two" in err
    assert transfers.list_links(db.open_existing(db_path)) == []


# --- MCP ------------------------------------------------------------------------------------

def test_mcp_read_tools_mirror_engine(cli_books, monkeypatch):
    db_path, ids = cli_books
    monkeypatch.setenv("PF_DB", str(db_path))
    rw = db.open_existing(db_path, readonly=False)
    try:
        transfers.link_pair(rw, txn_ids=[ids["o"], ids["i"]])
    finally:
        rw.close()
    conn = mcp_server._connect()
    try:
        assert mcp_server.transfer_candidates(conn) == transfers.find_candidates(conn)
        assert mcp_server.transfer_candidates(conn, 5) == transfers.find_candidates(
            conn, window_days=5)
        assert mcp_server.transfer_list(conn) == transfers.list_links(conn)
        assert len(mcp_server.transfer_list(conn)) == 1
        with pytest.raises(mcp_server.ToolError, match="window"):
            mcp_server.transfer_candidates(conn, 99)
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM transfer_link")
    finally:
        conn.close()


def test_mcp_transfer_tools_are_read_only():
    assert {"transfer_candidates", "transfer_list"} <= set(mcp_server.READ_ONLY_TOOLS)
    assert not {"transfer_candidates", "transfer_list"} & set(mcp_server.WRITE_TOOLS)
    for verb in ("transfer_confirm", "transfer_link", "transfer_unlink", "link_pair"):
        assert verb not in mcp_server.TOOL_NAMES and not hasattr(mcp_server, verb)


def test_mcp_server_registers_transfer_tools_read_only():
    pytest.importorskip("mcp")
    server = mcp_server.build_server()
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    for name in ("transfer_candidates", "transfer_list"):
        assert tools[name].annotations.readOnlyHint is True


# --- dismissals (#63) -----------------------------------------------------------------------

DISMISSAL = "013_transfer_dismissal.sql"


def _dismissed(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT low_txn_id, high_txn_id FROM transfer_dismissal ORDER BY 1, 2")]


def _all_rows(conn):
    return {table: [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY 1")]
            for table in ("txn", "category", "tag", "txn_tag", "transfer_link")}


def test_migrate_applies_013(conn):
    assert DISMISSAL in db.applied_versions(conn)
    names = {(r["type"], r["name"]) for r in conn.execute(
        "SELECT type, name FROM sqlite_master")}
    assert {("table", "transfer_dismissal"),
            ("trigger", "transfer_dismissal_immutable")} <= names
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'transfer_dismissal'"
                       ).fetchone()[0]
    assert sql.rstrip().endswith("STRICT")
    assert "transfer_dismissal" not in db.CORE_TABLES


def test_migration_013_on_a_populated_012_database(tmp_path, db_path):
    migs = tmp_path / "migs012"
    migs.mkdir()
    for path in sorted(db.DEFAULT_MIGRATIONS_DIR.glob("0*.sql")):
        if path.name < DISMISSAL:
            shutil.copy(path, migs)
    conn = db.connect(db_path)
    try:
        assert len(db.migrate(conn, migs)) == 12
        for name, kind in (("Checking", "checking"), ("Savings", "savings")):
            conn.execute("INSERT INTO account (owner_id, name, type, created_at) "
                         "VALUES (1, ?, ?, ?)", (name, kind, NOW))
        o = _txn(conn, 1, "2026-01-05", "k1", -2500)
        i = _txn(conn, 2, "2026-01-05", "k2", 2500)
        lo = _txn(conn, 1, "2026-01-06", "k3", -700)
        li = _txn(conn, 2, "2026-01-06", "k4", 700)
        conn.execute("INSERT INTO transfer_link (out_txn_id, in_txn_id, created_at) "
                     "VALUES (?, ?, ?)", (lo, li, NOW))
        conn.commit()
        before = (_txn_state(conn), [tuple(r) for r in conn.execute(
            "SELECT * FROM transfer_link")])
        shutil.copy(db.DEFAULT_MIGRATIONS_DIR / DISMISSAL, migs)
        assert db.migrate(conn, migs) == [DISMISSAL]
        assert (_txn_state(conn), [tuple(r) for r in conn.execute(
            "SELECT * FROM transfer_link")]) == before
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert _dismissed(conn) == []
        db.migrate(conn)  # the remaining migrations: find_candidates needs all of them
        assert _pairs(transfers.find_candidates(conn)) == [(o, i)]
    finally:
        conn.close()


def test_dismissed_unambiguous_pair_is_not_a_candidate(books, db_path, monkeypatch):
    o = _txn(books, 1, "2026-01-10", "o", -5000)
    i = _txn(books, 2, "2026-01-10", "i", 5000)
    o2 = _txn(books, 1, "2026-02-10", "o2", -600)
    i2 = _txn(books, 3, "2026-02-11", "i2", 600)
    assert _pairs(transfers.find_candidates(books)) == [(o, i), (o2, i2)]
    d = transfers.dismiss_pair(books, txn_ids=[o, i])
    assert d["already_dismissed"] is False and d["transfer_dismissal_id"] == 1
    assert (d["out"]["txn_id"], d["in"]["txn_id"]) == (o, i)
    assert d["days_apart"] == 0 and d["cross_owner"] is False and d["created_at"]
    assert _dismissed(books) == [(o, i)]
    assert _pairs(transfers.find_candidates(books, window_days=31)) == [(o2, i2)]
    monkeypatch.setenv("PF_DB", str(db_path))
    conn = mcp_server._connect()
    try:
        assert _pairs(mcp_server.transfer_candidates(conn)) == [(o2, i2)]
    finally:
        conn.close()


def test_dismissal_inside_an_ambiguous_group_recomputes_the_group(books):
    # Two options: dismissing one leaves the other as an unambiguous pair.
    o = _txn(books, 1, "2026-01-10", "o", -1000)
    i1 = _txn(books, 2, "2026-01-10", "i1", 1000)
    i2 = _txn(books, 3, "2026-01-11", "i2", 1000)
    # Three options: dismissing one leaves a smaller ambiguous group.
    ao = _txn(books, 1, "2026-03-01", "ao", -2000)
    ai1 = _txn(books, 2, "2026-03-01", "ai1", 2000)
    ai2 = _txn(books, 3, "2026-03-02", "ai2", 2000)
    ai3 = _txn(books, 5, "2026-03-02", "ai3", 2000)
    before = transfers.find_candidates(books)
    assert before["unambiguous"] == [] and len(before["ambiguous"]) == 2
    transfers.dismiss_pair(books, txn_ids=[i2, o])
    transfers.dismiss_pair(books, txn_ids=[ao, ai2])
    result = transfers.find_candidates(books)
    assert _pairs(result) == [(o, i1)]
    (group,) = result["ambiguous"]
    assert [leg["txn_id"] for leg in group["legs"]] == [ao, ai1, ai3]
    assert [(p["out_txn_id"], p["in_txn_id"]) for p in group["pairs"]] == [(ao, ai1), (ao, ai3)]
    bulk = transfers.link_unambiguous(books)
    assert [(x["out"]["txn_id"], x["in"]["txn_id"]) for x in bulk["linked"]] == [(o, i1)]
    assert bulk["ambiguous_skipped"] == 1


def test_dismiss_changes_no_rows(books):
    from personalfinance import categories, tags
    categories.add_category(books, name="Groceries", kind="expense")
    tags.add_tag(books, name="trip")
    o = _txn(books, 1, "2026-01-10", "o", -1500, payee="Card charge")
    i = _txn(books, 2, "2026-01-10", "i", 1500, payee="Deposit")
    lo = _txn(books, 1, "2026-01-11", "lo", -300)
    li = _txn(books, 3, "2026-01-11", "li", 300)
    ledger.set_txn_category(books, txn_ids=[o], category="Groceries")
    ledger.set_txn_tags(books, txn_ids=[i], add=["trip"])
    transfers.link_pair(books, txn_ids=[lo, li])
    before = _all_rows(books)
    transfers.dismiss_pair(books, txn_ids=[o, i])
    assert _dismissed(books) == [(o, i)]
    assert _all_rows(books) == before
    transfers.undismiss_pair(books, txn_ids=[o, i])
    assert _all_rows(books) == before
    assert _dismissed(books) == []


def test_dismiss_is_idempotent_and_order_independent(books):
    o = _txn(books, 1, "2026-01-10", "o", -1000)
    i = _txn(books, 2, "2026-01-10", "i", 1000)
    first = transfers.dismiss_pair(books, txn_ids=[i, o])
    again = transfers.dismiss_pair(books, txn_ids=[i, o])
    reversed_ = transfers.dismiss_pair(books, txn_ids=[o, i])
    assert first["already_dismissed"] is False
    assert again["already_dismissed"] is True and reversed_["already_dismissed"] is True
    strip = {k: v for k, v in first.items() if k != "already_dismissed"}
    for repeat in (again, reversed_):
        assert {k: v for k, v in repeat.items() if k != "already_dismissed"} == strip
    assert _dismissed(books) == [(o, i)]
    assert not books.in_transaction


@pytest.mark.parametrize(("legs", "message"), [
    (("linked_o", "i"), r"already linked to #4 - `pf transfer unlink --txn 3`"),
    (("o", "linked_i"), r"already linked to #3 - `pf transfer unlink --txn 4`"),
    (("linked_o", "linked_i"), "already linked"),
    (("o", "same_acct"), "same account"),
    (("o", "eur"), "currencies differ"),
    (("o", "other_amt"), "not opposite"),
    (("zero_a", "zero_b"), "not opposite"),
])
def test_dismiss_refusals(refusals, legs, message):
    conn, ids = refusals
    before = _all_rows(conn)
    with pytest.raises(ValueError, match=message):
        transfers.dismiss_pair(conn, txn_ids=[ids[legs[0]], ids[legs[1]]])
    assert _all_rows(conn) == before and _dismissed(conn) == []
    assert not conn.in_transaction


@pytest.mark.parametrize(("txn_ids", "message"), [
    ([1], "exactly two"),
    ([1, 2, 3], "exactly two"),
    ([1, 1], "two different"),
    ([1, 999], r"no transaction #999 - see `pf txn list`"),
    ([1, True], "integer"),
    ("12", "list"),
])
def test_dismiss_argument_refusals(refusals, txn_ids, message):
    conn, _ = refusals
    with pytest.raises(ValueError, match=message):
        transfers.dismiss_pair(conn, txn_ids=txn_ids)
    with pytest.raises(ValueError, match=message if txn_ids != [1, 999] else "999"):
        transfers.undismiss_pair(conn, txn_ids=txn_ids)
    assert _dismissed(conn) == []
    assert not conn.in_transaction


def test_undismiss_restores_the_candidate(books):
    o = _txn(books, 1, "2026-01-10", "o", -1000)
    i = _txn(books, 2, "2026-01-12", "i", 1000)
    far_o = _txn(books, 1, "2026-05-01", "fo", -77)
    far_i = _txn(books, 2, "2026-06-01", "fi", 77)    # 31 days: only in the widest window
    d = transfers.dismiss_pair(books, txn_ids=[o, i])
    transfers.dismiss_pair(books, txn_ids=[far_o, far_i])
    assert _pairs(transfers.find_candidates(books, window_days=31)) == []
    removed = transfers.undismiss_pair(books, txn_ids=[i, o])
    assert {k: v for k, v in d.items() if k != "already_dismissed"} == removed
    assert _pairs(transfers.find_candidates(books)) == [(o, i)]
    transfers.undismiss_pair(books, txn_ids=[far_o, far_i])
    assert _pairs(transfers.find_candidates(books)) == [(o, i)]       # outside the window
    assert _pairs(transfers.find_candidates(books, window_days=31)) == [(o, i), (far_o, far_i)]


def test_undismiss_of_a_pair_not_dismissed(books):
    o = _txn(books, 1, "2026-01-10", "o", -1000)
    i = _txn(books, 2, "2026-01-10", "i", 1000)
    with pytest.raises(ValueError, match=rf"#{o} and #{i} are not a dismissed pair - see "
                                         r"`pf transfer list --dismissed`"):
        transfers.undismiss_pair(books, txn_ids=[i, o])
    assert not books.in_transaction


def test_list_dismissals_newest_first(books):
    o1 = _txn(books, 1, "2026-01-10", "o1", -100)
    i1 = _txn(books, 2, "2026-01-10", "i1", 100)
    o2 = _txn(books, 1, "2026-02-10", "o2", -200)
    i2 = _txn(books, 2, "2026-02-10", "i2", 200)
    assert transfers.list_dismissals(books) == []
    d2 = transfers.dismiss_pair(books, txn_ids=[o2, i2])
    d1 = transfers.dismiss_pair(books, txn_ids=[o1, i1])
    listed = transfers.list_dismissals(books)
    assert [x["transfer_dismissal_id"] for x in listed] == [
        d1["transfer_dismissal_id"], d2["transfer_dismissal_id"]]
    assert [{k: v for k, v in d.items() if k != "already_dismissed"} for d in (d1, d2)] == listed
    assert transfers.list_links(books) == []


def test_confirm_links_a_dismissed_pair(books):
    o = _txn(books, 1, "2026-01-10", "o", -1000)
    i = _txn(books, 2, "2026-01-10", "i", 1000)
    transfers.dismiss_pair(books, txn_ids=[o, i])
    assert transfers.link_unambiguous(books) == {"linked": [], "ambiguous_skipped": 0,
                                                 "parts_skipped": 0}
    link = transfers.link_pair(books, txn_ids=[o, i])
    assert (link["out"]["txn_id"], link["in"]["txn_id"]) == (o, i)
    assert transfers.list_links(books) == [link]
    assert _dismissed(books) == [(o, i)]          # inert while linked
    with pytest.raises(ValueError, match="already linked"):
        transfers.dismiss_pair(books, txn_ids=[o, i])
    transfers.unlink(books, txn_id=o)
    assert _pairs(transfers.find_candidates(books)) == []


def test_raw_sql_dismissal_guards(books):
    o = _txn(books, 1, "2026-01-10", "o", -1000)
    i = _txn(books, 2, "2026-01-10", "i", 1000)
    transfers.dismiss_pair(books, txn_ids=[o, i])
    insert = ("INSERT INTO transfer_dismissal (low_txn_id, high_txn_id, created_at) "
              "VALUES (?, ?, ?)")
    for low, high in ((o, i), (i, o), (o, o), (o, 999)):
        with pytest.raises(sqlite3.IntegrityError):
            books.execute(insert, (low, high, NOW))
    books.rollback()
    with pytest.raises(sqlite3.IntegrityError, match="cannot change"):
        books.execute("UPDATE transfer_dismissal SET created_at = 'x'")
    books.rollback()
    with pytest.raises(sqlite3.IntegrityError):
        books.execute("DELETE FROM txn WHERE txn_id = ?", (o,))
    books.rollback()
    assert _dismissed(books) == [(o, i)]


def test_cli_dismiss_undismiss_list_dismissed(capsys, cli_books, books):
    db_path, ids = cli_books
    rc, plain_before, _ = run(capsys, "--db", db_path, "transfer", "list")
    assert rc == 0 and "no transfer links" in plain_before
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "list", "--dismissed")
    assert rc == 0 and "no dismissed pairs" in out
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "dismiss", "--txn", ids["i"],
                     "--txn", ids["o"])
    assert rc == 0 and out.startswith("dismissed #1") and "Sav" in out
    for ch in UNSAFE:
        assert ch not in out
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "dismiss", "--txn", ids["o"],
                     "--txn", ids["i"], "--json")
    assert rc == 0
    d = json.loads(out)
    assert d["already_dismissed"] is True
    assert (d["out"]["txn_id"], d["in"]["txn_id"]) == (ids["o"], ids["i"])
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "dismiss", "--txn", ids["o"],
                     "--txn", ids["i"])
    assert rc == 0 and out.startswith("already dismissed #1")
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "candidates", "--json")
    assert rc == 0 and json.loads(out)["unambiguous"] == []
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "list", "--dismissed", "--json")
    assert rc == 0 and json.loads(out) == transfers.list_dismissals(books)
    assert len(json.loads(out)) == 1
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "list", "--dismissed")
    assert rc == 0 and "#1" in out and f"#{ids['o']}" in out and f"#{ids['i']}" in out
    for ch in UNSAFE:
        assert ch not in out
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "list")
    assert rc == 0 and out == plain_before
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "list", "--json")
    assert rc == 0 and json.loads(out) == []
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "undismiss", "--txn", ids["o"],
                     "--txn", ids["i"])
    assert rc == 0 and out.startswith("undismissed #1")
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "candidates", "--json")
    assert rc == 0 and [p["out"]["txn_id"] for p in json.loads(out)["unambiguous"]] == [
        ids["o"]]
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "dismiss", "--txn", ids["o"],
                     "--txn", ids["i"], "--json")
    assert rc == 0
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "undismiss", "--txn", ids["o"],
                     "--txn", ids["i"], "--json")
    assert rc == 0 and json.loads(out)["out"]["txn_id"] == ids["o"]


def test_cli_candidates_hint_mentions_dismiss(capsys, cli_books):
    db_path, _ = cli_books
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "candidates")
    assert rc == 0 and "pf transfer dismiss --txn A --txn B" in out


def test_cli_dismiss_refusals(capsys, cli_books, books):
    db_path, ids = cli_books
    for argv, message in (
            ((ids["o"], 999), "no transaction #999"),
            ((ids["o"], ids["o"]), "two different"),
            ((ids["o"],), "exactly two")):
        txn_args = [a for t in argv for a in ("--txn", t)]
        rc, out, err = run(capsys, "--db", db_path, "transfer", "dismiss", *txn_args)
        assert rc == 1 and err.startswith("error:") and message in err and out == ""
    transfers.link_pair(books, txn_ids=[ids["o"], ids["i"]])
    rc, out, err = run(capsys, "--db", db_path, "transfer", "dismiss", "--txn", ids["o"],
                       "--txn", ids["i"])
    assert rc == 1 and err.startswith("error:") and "already linked" in err
    rc, out, err = run(capsys, "--db", db_path, "transfer", "undismiss", "--txn", ids["ao"],
                       "--txn", ids["ai1"])
    assert rc == 1 and err.startswith("error:") and "not a dismissed pair" in err
    with pytest.raises(SystemExit) as exc:
        run(capsys, "--db", db_path, "transfer", "dismiss")
    assert exc.value.code == 2
    capsys.readouterr()
    assert _dismissed(books) == []


def test_mcp_has_no_dismiss_tool():
    for verb in ("transfer_dismiss", "transfer_undismiss", "dismiss_pair", "undismiss_pair",
                 "transfer_list_dismissed"):
        assert verb not in mcp_server.TOOL_NAMES and not hasattr(mcp_server, verb)


# --- investment contributions (#42) ---------------------------------------------------------

def test_investment_contribution_pairs_with_its_checking_leg(books, tmp_path):
    from pathlib import Path

    from conftest import build_ofx, txn

    from personalfinance import importer

    accounts.add_account(books, name="Brokerage", type="investment")
    key = importer.key_path_for(tmp_path / "pf.db")
    bank = tmp_path / "bank.ofx"
    bank.write_text(build_ofx([txn("K1", "-500.00", "20260105", name="To brokerage")]),
                    encoding="cp1252")
    importer.import_ofx(books, bank, account="Checking", key_path=key)
    inv = tmp_path / "inv.qfx"
    inv.write_bytes((Path(__file__).resolve().parent / "fixtures" / "invest_v2.qfx")
                    .read_bytes())
    importer.import_ofx(books, inv, account="Brokerage", key_path=key)
    ids = {r["dedup_key"]: r["txn_id"] for r in books.execute(
        "SELECT txn_id, dedup_key FROM txn")}
    pairs = _pairs(transfers.find_candidates(books))
    assert (ids["ofx:K1"], ids["ofx:SYN-I-0001"]) in pairs


# --- internal investment rows (#127) --------------------------------------------------------

def _invest(conn, txn_id, action):
    internal = int(action in ("buy", "sell", "reinvest"))
    with conn:
        conn.execute("INSERT INTO txn_investment (txn_id, action, internal, created_at) "
                     "VALUES (?, ?, ?, ?)", (txn_id, action, internal, NOW))


def test_internal_buy_and_sale_are_never_candidates(books, capsys, db_path, monkeypatch):
    _invest(books, _txn(books, 1, "2026-03-02", "buy", -50000), "buy")
    _invest(books, _txn(books, 2, "2026-03-02", "sell", 50000), "sell")
    empty = {"window_days": 3, "unambiguous": [], "ambiguous": []}
    assert transfers.find_candidates(books) == empty
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "candidates", "--json")
    assert rc == 0 and json.loads(out) == empty
    monkeypatch.setenv("PF_DB", str(db_path))
    conn = mcp_server._connect()
    try:
        assert mcp_server.transfer_candidates(conn) == empty
    finally:
        conn.close()


@pytest.mark.parametrize(("action", "amount"), [
    ("buy", -50000), ("reinvest", -7), ("reinvest", 7), ("sell", 50000)])
def test_one_internal_leg_is_never_a_candidate(books, action, amount):
    _invest(books, _txn(books, 1, "2026-06-30", "inv", amount), action)
    _txn(books, 2, "2026-06-30", "bank", -amount)
    assert transfers.find_candidates(books, window_days=31) == {
        "window_days": 31, "unambiguous": [], "ambiguous": []}
    assert transfers.link_unambiguous(books)["linked"] == []


@pytest.fixture()
def beside_internal(books):
    """A buy, a sale and a real cash pair, all of 500.00 and within the window."""
    buy = _txn(books, 1, "2026-03-02", "buy", -50000)
    sale = _txn(books, 2, "2026-03-02", "sell", 50000)
    _invest(books, buy, "buy")
    _invest(books, sale, "sell")
    o = _txn(books, 3, "2026-03-03", "o", -50000)
    i = _txn(books, 5, "2026-03-03", "i", 50000)
    return books, o, i


def test_cash_pair_beside_internal_rows_is_unambiguous(beside_internal):
    conn, o, i = beside_internal
    result = transfers.find_candidates(conn)
    assert _pairs(result) == [(o, i)] and result["ambiguous"] == []
    bulk = transfers.link_unambiguous(conn)
    assert [(x["out"]["txn_id"], x["in"]["txn_id"]) for x in bulk["linked"]] == [(o, i)]
    assert bulk["ambiguous_skipped"] == 0


def test_cli_confirm_all_links_only_the_cash_pair(beside_internal, capsys, db_path):
    conn, o, i = beside_internal
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "confirm", "--all-unambiguous",
                     "--json")
    assert rc == 0
    assert [(x["out"]["txn_id"], x["in"]["txn_id"]) for x in json.loads(out)["linked"]] == [
        (o, i)]
    assert len(transfers.list_links(conn)) == 1


@pytest.mark.parametrize("swap", [False, True])
@pytest.mark.parametrize(("out_action", "in_action", "named"), [
    ("buy", None, "#1 (buy)"), (None, "sell", "#2 (sell)"), ("reinvest", "sell", "#1 (reinvest)"),
    ("cash", "sell", "#2 (sell)")])
def test_explicit_link_of_an_internal_row_is_refused(books, out_action, in_action, named, swap):
    ids = [_txn(books, 1, "2026-03-02", "o", -50000), _txn(books, 2, "2026-03-02", "i", 50000)]
    for txn_id, action in zip(ids, (out_action, in_action), strict=True):
        if action:
            _invest(books, txn_id, action)
    with pytest.raises(ValueError) as exc:
        transfers.link_pair(books, txn_ids=ids[::-1] if swap else ids)
    assert str(exc.value) == (
        f"transaction {named} only moves money between cash and holdings inside its account, "
        "so it is never a transfer leg; nothing linked")
    assert transfers.list_links(books) == []
    assert not books.in_transaction


def test_cli_confirm_refuses_an_internal_row(books, capsys, db_path):
    o = _txn(books, 1, "2026-03-02", "o", -50000)
    i = _txn(books, 2, "2026-03-02", "i", 50000)
    _invest(books, o, "buy")
    rc, out, err = run(capsys, "--db", db_path, "transfer", "confirm", "--txn", o, "--txn", i)
    assert rc == 1 and out == ""
    assert err.startswith(f"error: transaction #{o} (buy) ")
    assert transfers.list_links(books) == []


def test_existing_link_and_dismissal_on_internal_rows_are_kept(books):
    o = _txn(books, 1, "2026-03-02", "o", -50000)
    i = _txn(books, 2, "2026-03-02", "i", 50000)
    link = transfers.link_pair(books, txn_ids=[o, i])
    _invest(books, o, "buy")
    _invest(books, i, "sell")
    assert transfers.list_links(books) == [link]
    assert transfers.unlink(books, txn_id=o) == link
    assert transfers.list_links(books) == []
    with pytest.raises(ValueError, match="never a transfer leg"):
        transfers.link_pair(books, txn_ids=[o, i])
    assert transfers.dismiss_pair(books, txn_ids=[o, i])["already_dismissed"] is False
    assert [(d["out"]["txn_id"], d["in"]["txn_id"]) for d in transfers.list_dismissals(books)
            ] == [(o, i)]
    transfers.undismiss_pair(books, txn_ids=[o, i])
    assert transfers.list_dismissals(books) == []
    assert _pairs(transfers.find_candidates(books)) == []


def test_non_internal_investment_row_still_pairs_and_links(books):
    o = _txn(books, 1, "2026-03-02", "o", -50000)
    i = _txn(books, 2, "2026-03-02", "i", 50000)
    _invest(books, i, "cash")
    assert _pairs(transfers.find_candidates(books)) == [(o, i)]
    link = transfers.link_pair(books, txn_ids=[o, i])
    assert (link["out"]["txn_id"], link["in"]["txn_id"]) == (o, i)


def test_list_non_cash_links(books, capsys, db_path):
    assert transfers.list_links(books, non_cash=True) == []
    outs = []
    for day, (leg, action) in enumerate(
            ((0, None), (1, "cash"), (0, "buy"), (1, "income")), start=1):
        pair = [_txn(books, 1, f"2026-04-0{day}", f"o{day}", -100 * day),
                _txn(books, 2, f"2026-04-0{day}", f"i{day}", 100 * day)]
        transfers.link_pair(books, txn_ids=pair)
        if action:
            _invest(books, pair[leg], action)
        outs.append(pair[0])
    every = transfers.list_links(books)
    assert [x["out"]["txn_id"] for x in every] == outs[::-1]
    assert not any({"out_action", "in_action"} & set(x) for x in every)
    found = transfers.list_links(books, non_cash=True)
    assert [x["out"]["txn_id"] for x in found] == [outs[3], outs[2]]
    assert [(x["out"]["txn_id"], x["out_action"], x["in_action"]) for x in found] == [
        (outs[3], None, "income"), (outs[2], "buy", None)]
    assert [{k: v for k, v in x.items() if k not in ("out_action", "in_action")}
            for x in found] == every[:2]
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "list", "--non-cash", "--json")
    assert rc == 0 and json.loads(out) == found
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "list", "--non-cash")
    lines = out.splitlines()
    assert rc == 0 and len(lines) == 6
    assert [line.endswith(("  [buy]", "  [income]")) for line in lines] == [
        False, False, True, False, True, False]
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "list")
    assert rc == 0 and len(out.splitlines()) == 12 and "[" not in out


def test_cli_list_non_cash_empty_and_exclusive(books, capsys, db_path):
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "list", "--non-cash")
    assert rc == 0 and out == "no transfer links with a non-cash investment leg\n"
    rc, out, _ = run(capsys, "--db", db_path, "transfer", "list", "--non-cash", "--json")
    assert rc == 0 and json.loads(out) == []
    with pytest.raises(SystemExit) as exc:
        run(capsys, "--db", db_path, "transfer", "list", "--non-cash", "--dismissed")
    assert exc.value.code == 2


def test_imported_internal_rows_through_the_cli(tmp_path, capsys):
    """Smoke: statements imported and every transfer verb run through the CLI."""
    from conftest import build_inv_ofx, build_ofx, inv_entry, txn

    def pf(*argv):
        return run(capsys, "--db", tmp_path / "pf.db", "--backup-dir", tmp_path / "backups", *argv)

    def listed(*argv):
        rc, out, err = pf("transfer", *argv, "--json")
        assert rc == 0, err
        return json.loads(out)

    assert pf("migrate")[0] == 0
    statements = {
        "Fund A": ("investment", build_inv_ofx([
            inv_entry("INVBANKTRAN", "A1", "800.00", "20260105"),
            inv_entry("BUYMF", "A2", "-500.00", "20260110", units="5", price="100"),
            inv_entry("REINVEST", "A3", "-0.07", "20260120", units="0.01", price="7",
                      incometype="DIV")])),
        "Fund B": ("investment", build_inv_ofx([
            inv_entry("SELLMF", "B1", "500.00", "20260110", units="-5", price="100")],
            acctid="00001111222233")),
        "Checking": ("checking", build_ofx([
            txn("C1", "-800.00", "20260105"), txn("C2", "-500.00", "20260111"),
            txn("C3", "0.07", "20260120")])),
        "Savings": ("savings", build_ofx([txn("D1", "500.00", "20260111")],
                                         acctid="000099998888")),
    }
    for name, (kind, text) in statements.items():
        path = tmp_path / f"{name}.ofx"
        path.write_text(text, encoding="cp1252")
        assert pf("account", "add", "--name", name, "--type", kind)[0] == 0
        rc, _, err = pf("import", "--account", name, path)
        assert rc == 0, err
    conn = db.open_existing(tmp_path / "pf.db")
    try:
        ids = {r["dedup_key"].removeprefix("ofx:"): r["txn_id"] for r in conn.execute(
            "SELECT txn_id, dedup_key FROM txn")}
    finally:
        conn.close()

    real = {(ids["C1"], ids["A1"]), (ids["C2"], ids["D1"])}
    found = listed("candidates")
    assert set(_pairs(found)) == real and found["ambiguous"] == []
    for a, b, named in (("A2", "B1", "A2"), ("C2", "B1", "B1"), ("A3", "C3", "A3")):
        rc, _, err = pf("transfer", "confirm", "--txn", ids[a], "--txn", ids[b])
        assert rc == 1 and err.startswith(f"error: transaction #{ids[named]} ")
    assert listed("list") == []
    assert pf("transfer", "confirm", "--all-unambiguous")[0] == 0
    assert {(x["out"]["txn_id"], x["in"]["txn_id"]) for x in listed("list")} == real
    assert listed("list", "--non-cash") == []

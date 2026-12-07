"""Editing an account after creation: `pf account rename` and `pf account set-dates` (#64).

Every account, file and amount here is fabricated (conftest.build_ofx and hand-made rows).
"""

import json

import pytest
from conftest import build_ofx, txn

from personalfinance import (
    accounts,
    balances,
    categories,
    cli,
    importer,
    ledger,
    mcp_server,
    reports,
    rules,
    transfers,
)

NOW = "2026-01-01T00:00:00+00:00"
TABLES = ("account", "txn", "balance_snapshot", "external_ref", "transfer_link",
          "account_owner_period", "import_batch")


def run(capsys, *argv):
    rc = cli.main([str(a) for a in argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


def state(conn):
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")]
            for t in TABLES}


def raw_txn(conn, account_id, posted_on, amount, key):
    return conn.execute(
        "INSERT INTO txn (account_id, posted_on, amount_minor, dedup_key, created_at) "
        "VALUES (?, ?, ?, ?, ?)", (account_id, posted_on, amount, key, NOW)).lastrowid


def _key(conn):
    return importer.key_path_for(conn.execute("PRAGMA database_list").fetchone()["file"])


@pytest.fixture()
def books(conn, write_ofx):
    """Checking (1): two imported txns (2026-01-05, 2026-01-20), its OFX binding and a
    statement balance on 2026-01-31, a second owner period; Savings (2): one txn linked to a
    Checking txn as a transfer."""
    accounts.add_owner(conn, name="Alex")
    accounts.add_account(conn, name="Checking", type="checking")
    accounts.add_account(conn, name="Savings", type="savings")
    ofx = write_ofx("jan.ofx", build_ofx([txn("A1", amt="-25.00", dt="20260105"),
                                          txn("A2", amt="-1.00", dt="20260120")]))
    result = importer.import_ofx(conn, ofx, account="Checking", key_path=_key(conn))
    assert result["status"] == "imported"
    out_leg = conn.execute("SELECT txn_id FROM txn WHERE account_id = 1 AND amount_minor = "
                           "-2500").fetchone()[0]
    in_leg = raw_txn(conn, 2, "2026-01-06", 2500, "s1")
    conn.commit()
    transfers.link_pair(conn, txn_ids=[out_leg, in_leg])
    accounts.set_account_owner(conn, account="Checking", owner="Alex",
                               effective_from="2026-01-10")
    return conn


# --- rename ---------------------------------------------------------------------------------

def test_rename_keeps_every_reference(books):
    before = {t: rows for t, rows in state(books).items() if t != "account"}
    txns = ledger.list_transactions(books, account="Checking")
    snaps = balances.list_snapshots(books, account="Checking")
    bindings = importer.binding_history(books, account="Checking")
    history = accounts.owner_history(books, account="Checking")
    links = transfers.list_links(books)

    acct = accounts.rename_account(books, account="Checking", name="Joint Checking")

    assert (acct["account_id"], acct["name"]) == (1, "Joint Checking")
    assert {t: rows for t, rows in state(books).items() if t != "account"} == before
    assert ledger.list_transactions(books, account="Joint Checking") == [
        {**t, "account": "Joint Checking"} for t in txns]
    assert [s["balance_minor"] for s in balances.list_snapshots(
        books, account="Joint Checking")] == [s["balance_minor"] for s in snaps]
    assert importer.binding_history(books, account="Joint Checking") == bindings
    assert accounts.owner_history(books, account="Joint Checking") == history
    assert len(transfers.list_links(books)) == len(links) == 1
    assert [a["name"] for a in accounts.list_accounts(books)] == ["Joint Checking", "Savings"]
    with pytest.raises(ValueError, match="no account named 'Checking'"):
        ledger.list_transactions(books, account="Checking")


def test_the_old_name_is_free_after_a_rename(books):
    accounts.rename_account(books, account="Checking", name="Joint Checking")
    acct = accounts.add_account(books, name="Checking", type="checking")
    assert acct["account_id"] == 3
    assert ledger.list_transactions(books, account="Checking") == []


@pytest.mark.parametrize("account, name, match", [
    ("Checking", "Savings", "an account named 'Savings' already exists"),
    ("Checking", "   ", "new account name must not be blank"),
    ("Checking", "", "new account name must not be blank"),
    ("Checking", "bad\x07name", "new account name must not contain"),
    ("Checking", "bi‮di", "new account name must not contain"),
    ("Nope", "Other", "no account named 'Nope'"),
    ("Checking", " Checking ", "already named 'Checking'"),
])
def test_rename_refusals_change_nothing(books, account, name, match):
    before = state(books)
    with pytest.raises(ValueError, match=match):
        accounts.rename_account(books, account=account, name=name)
    assert state(books) == before
    assert not books.in_transaction


def test_rules_naming_the_old_account_are_reported_after_a_rename(books, tmp_path):
    path = tmp_path / "rules.toml"
    rule = ('[[rule]]\nlabel = "coffee"\nmatch = "synthetic"\ncategory = "Food"\n'
            'account = "{}"\n')
    categories.add_category(books, name="Food", kind="expense")
    path.write_text(rule.format("Checking"), encoding="utf-8")
    assert len(rules.load_rules(books, path)) == 1
    accounts.rename_account(books, account="Checking", name="Joint Checking")
    with pytest.raises(rules.RulesError,
                       match=r"rule 1 \('coffee'\): no account named 'Checking'"):
        rules.load_rules(books, path)
    path.write_text(rule.format("Joint Checking"), encoding="utf-8")
    assert rules.load_rules(books, path)[0].account_ids == (1,)


def test_cli_categorize_reports_a_rule_naming_the_old_account(books, capsys, db_path,
                                                              tmp_path):
    categories.add_category(books, name="Food", kind="expense")
    path = tmp_path / "rules.toml"
    path.write_text('[[rule]]\nlabel = "coffee"\nmatch = "synthetic"\ncategory = "Food"\n'
                    'account = "Checking"\n', encoding="utf-8")
    rc, out, err = run(capsys, "--db", db_path, "account", "rename", "--account", "Checking",
                       "--name", "Joint Checking")
    assert rc == 0 and out == "account #1: renamed Checking to Joint Checking\n"
    rc, out, err = run(capsys, "--db", db_path, "--rules-file", path, "categorize")
    assert rc == 1 and "rule 1 ('coffee'): no account named 'Checking'" in err


def test_cli_rename(books, capsys, db_path):
    rc, out, _ = run(capsys, "--db", db_path, "account", "rename", "--account", "Savings",
                     "--name", "Rainy Day", "--json")
    assert rc == 0 and json.loads(out)["name"] == "Rainy Day"
    rc, out, _ = run(capsys, "--db", db_path, "account", "list")
    assert "#2  Rainy Day  savings" in out
    rc, _, err = run(capsys, "--db", db_path, "account", "rename", "--account", "Rainy Day",
                     "--name", "Checking")
    assert rc == 1 and "an account named 'Checking' already exists" in err
    rc, _, err = run(capsys, "--db", db_path, "account", "rename", "--account", "Nope",
                     "--name", "X")
    assert rc == 1 and "no account named 'Nope'" in err
    with pytest.raises(SystemExit):
        cli.main(["--db", str(db_path), "account", "rename", "--account", "Savings"])


# --- set-dates ------------------------------------------------------------------------------

def _dates(conn, name="Checking"):
    row = conn.execute("SELECT opened_on, closed_on FROM account WHERE name = ?",
                       (name,)).fetchone()
    return (row["opened_on"], row["closed_on"])


def test_set_dates_sets_and_reopens(books):
    acct = accounts.set_account_dates(books, account="Checking", opened_on="2025-12-01")
    assert (acct["opened_on"], acct["closed_on"]) == ("2025-12-01", None)
    acct = accounts.set_account_dates(books, account="Checking", closed_on="2026-03-01")
    assert (acct["opened_on"], acct["closed_on"]) == ("2025-12-01", "2026-03-01")
    acct = accounts.set_account_dates(books, account="Checking", reopen=True)
    assert (acct["opened_on"], acct["closed_on"]) == ("2025-12-01", None)
    acct = accounts.set_account_dates(books, account="Checking", reopen=True)  # idempotent
    assert acct["closed_on"] is None
    acct = accounts.set_account_dates(books, account="Checking", opened_on="2025-11-01",
                                      closed_on="2026-04-01")
    assert _dates(books) == ("2025-11-01", "2026-04-01")
    acct = accounts.set_account_dates(books, account="Checking", opened_on="2025-10-01",
                                      reopen=True)
    assert _dates(books) == ("2025-10-01", None)


def test_set_dates_accepts_the_boundary_dates(books):
    # latest txn 2026-01-20, latest balance 2026-01-31, earliest txn 2026-01-05
    accounts.set_account_dates(books, account="Checking", opened_on="2026-01-05",
                               closed_on="2026-01-31")
    assert _dates(books) == ("2026-01-05", "2026-01-31")
    accounts.set_account_dates(books, account="Savings", closed_on="2026-01-06")
    assert _dates(books, "Savings") == (None, "2026-01-06")


@pytest.mark.parametrize("kwargs, match", [
    ({}, "pass --opened, --closed or --reopen"),
    ({"closed_on": "2026-03-01", "reopen": True}, "pass either --closed or --reopen, not both"),
    ({"opened_on": "2026-02-30"}, "opened date must be a real date"),
    ({"closed_on": "2026/03/01"}, "closed date must be a real date"),
    ({"reopen": 1}, "reopen must be true or false"),
    ({"closed_on": "2026-01-19"},
     "closed date 2026-01-19 is before the account's latest transaction on 2026-01-20"),
    ({"opened_on": "2026-01-06"},
     "opened date 2026-01-06 is after the account's earliest transaction on 2026-01-05"),
    ({"opened_on": "2025-06-01", "closed_on": "2025-05-31"},
     "closed date 2025-05-31 is before the opened date 2025-06-01"),
    ({"closed_on": "2026-01-30"},
     "closed date 2026-01-30 is before the account's latest balance on 2026-01-31"),
])
def test_set_dates_refusals_write_nothing(books, kwargs, match):
    before = state(books)
    with pytest.raises(ValueError, match=match):
        accounts.set_account_dates(books, account="Checking", **kwargs)
    assert state(books) == before
    assert not books.in_transaction


def test_set_dates_closed_before_a_stored_opened_date_is_refused(books):
    accounts.set_account_dates(books, account="Savings", opened_on="2026-01-01")
    before = state(books)
    with pytest.raises(ValueError, match="closed date 2025-12-31 is before the opened date "
                                         "2026-01-01"):
        accounts.set_account_dates(books, account="Savings", closed_on="2025-12-31")
    assert state(books) == before


def test_set_dates_refuses_an_unknown_account(books):
    with pytest.raises(ValueError, match="no account named 'Nope'"):
        accounts.set_account_dates(books, account="Nope", reopen=True)


def test_a_valuation_only_account_is_checked_against_its_balances(books):
    accounts.add_account(books, name="House", type="other", valuation_only=True)
    balances.add_snapshot(books, account="House", as_of="2026-01-31", amount="250000")
    before = state(books)
    with pytest.raises(ValueError, match="closed date 2026-01-30 is before the account's "
                                         "latest balance on 2026-01-31"):
        accounts.set_account_dates(books, account="House", closed_on="2026-01-30")
    assert state(books) == before
    accounts.set_account_dates(books, account="House", closed_on="2026-01-31")
    assert _dates(books, "House") == (None, "2026-01-31")


def _in_net_worth(conn, on, name="Checking"):
    return name in [a["account"] for a in reports.net_worth(conn, as_of=on)["accounts"]]


def test_a_closed_date_removes_the_account_from_net_worth_and_reopen_restores_it(books):
    assert _in_net_worth(books, "2026-02-01")
    accounts.set_account_dates(books, account="Checking", closed_on="2026-02-01")
    assert _in_net_worth(books, "2026-01-31")
    assert not _in_net_worth(books, "2026-02-01")
    assert not _in_net_worth(books, "2026-03-01")
    accounts.set_account_dates(books, account="Checking", reopen=True)
    assert _in_net_worth(books, "2026-02-01") and _in_net_worth(books, "2026-03-01")


def test_cli_set_dates(books, capsys, db_path):
    rc, out, _ = run(capsys, "--db", db_path, "account", "set-dates", "--account", "Checking",
                     "--opened", "2025-12-01", "--closed", "2026-02-01")
    assert rc == 0 and out == "account #1: Checking opened 2025-12-01, closed 2026-02-01\n"
    rc, out, _ = run(capsys, "--db", db_path, "account", "list")
    assert "closed 2026-02-01" in out
    rc, out, _ = run(capsys, "--db", db_path, "account", "set-dates", "--account", "Checking",
                     "--reopen")
    assert rc == 0 and out == "account #1: Checking opened 2025-12-01, open\n"
    rc, out, _ = run(capsys, "--db", db_path, "account", "set-dates", "--account", "Savings",
                     "--closed", "2026-02-01", "--json")
    assert rc == 0 and json.loads(out)["closed_on"] == "2026-02-01"
    rc, out, _ = run(capsys, "--db", db_path, "account", "set-dates", "--account", "Savings",
                     "--reopen")
    assert rc == 0 and out == "account #2: Savings opened unknown, open\n"
    before = state(books)
    rc, _, err = run(capsys, "--db", db_path, "account", "set-dates", "--account", "Checking")
    assert rc == 1 and "pass --opened, --closed or --reopen" in err
    rc, _, err = run(capsys, "--db", db_path, "account", "set-dates", "--account", "Checking",
                     "--closed", "2026-01-19")
    assert rc == 1 and "latest transaction on 2026-01-20" in err
    rc, _, err = run(capsys, "--db", db_path, "account", "set-dates", "--account", "Checking",
                     "--opened", "2026-13-01")
    assert rc == 1 and "opened date must be a real date" in err
    with pytest.raises(SystemExit):
        cli.main(["--db", str(db_path), "account", "set-dates", "--account", "Checking",
                  "--closed", "2026-03-01", "--reopen"])
    assert state(books) == before


# --- not an MCP tool ------------------------------------------------------------------------

def test_neither_verb_is_an_mcp_tool():
    for name in mcp_server.TOOL_NAMES:
        assert "rename" not in name and "set_dates" not in name
    assert not hasattr(mcp_server, "account_rename")
    assert not hasattr(mcp_server, "account_set_dates")

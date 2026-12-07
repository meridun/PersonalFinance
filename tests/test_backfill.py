"""The one-time balance backfill (balances.backfill) and `pf balance backfill`.

Every account, file and amount here is fabricated; files are written to tmp_path.
"""

import json
from datetime import date, timedelta

import pytest

from personalfinance import accounts, balances, cli

NOW = "2026-01-01T00:00:00+00:00"
TOMORROW = (date.today() + timedelta(days=1)).isoformat()


def run(capsys, *argv):
    rc = cli.main([str(a) for a in argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


@pytest.fixture()
def books(conn):
    accounts.add_account(conn, name="Checking", type="checking")                 # 1
    accounts.add_account(conn, name="Card", type="credit_card")                  # 2
    accounts.add_account(conn, name="Yen", type="cash", currency="JPY")          # 3
    accounts.add_account(conn, name="House", type="other", valuation_only=True)  # 4
    return conn


@pytest.fixture()
def write(tmp_path):
    def make(text, name="balances.csv", encoding="utf-8"):
        path = tmp_path / name
        path.write_bytes(text.encode(encoding) if isinstance(text, str) else text)
        return path
    return make


def rows(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT account_id, as_of, balance_minor, source FROM balance_snapshot "
        "ORDER BY balance_snapshot_id")]


def stored(conn, account_id, as_of, minor, source):
    conn.execute("INSERT INTO balance_snapshot (account_id, as_of, balance_minor, source, "
                 "created_at) VALUES (?, ?, ?, ?, ?)", (account_id, as_of, minor, source, NOW))
    conn.commit()


GOOD = ("account,date,balance\n"
        "Checking,2025-01-31,1000.50\n"
        "Card,2025-01-31,-250\n"
        "Yen,2025-01-31,5000\n")


def test_dry_run_reports_and_writes_nothing(books, write):
    path = write(GOOD)
    result = balances.backfill(books, path)
    assert result["applied"] is False and result["rows"] == 3
    assert result["duplicate_rows"] == 0
    assert [(r["line"], r["account"], r["as_of"], r["balance_minor"], r["currency"])
            for r in result["recorded"]] == [
        (2, "Checking", "2025-01-31", 100050, "USD"),
        (3, "Card", "2025-01-31", -25000, "USD"),
        (4, "Yen", "2025-01-31", 5000, "JPY")]
    assert result["unchanged"] == [] and result["conflicts"] == []
    # The dry run inserted inside its transaction and rolled it back.
    assert rows(books) == [] and not books.in_transaction


def test_apply_records_backfill_snapshots(books, write):
    result = balances.backfill(books, write(GOOD), apply=True)
    assert result["applied"] is True and len(result["recorded"]) == 3
    assert rows(books) == [(1, "2025-01-31", 100050, "backfill"),
                           (2, "2025-01-31", -25000, "backfill"),
                           (3, "2025-01-31", 5000, "backfill")]
    again = balances.backfill(books, write(GOOD), apply=True)
    assert again["recorded"] == [] and len(again["unchanged"]) == 3
    assert len(rows(books)) == 3


def test_header_case_spaces_bom_and_blank_lines_are_accepted(books, write):
    path = write("﻿Account , DATE,balance\n\nChecking,2025-01-31,1\n\n", encoding="utf-8")
    result = balances.backfill(books, path, apply=True)
    assert result["rows"] == 1 and rows(books) == [(1, "2025-01-31", 100, "backfill")]


def test_identical_repeated_rows_are_collapsed(books, write):
    path = write("account,date,balance\nChecking,2025-01-31,1\nChecking,2025-01-31,1.00\n")
    result = balances.backfill(books, path, apply=True)
    assert result["rows"] == 2 and result["duplicate_rows"] == 1
    assert [r["line"] for r in result["recorded"]] == [2]
    assert rows(books) == [(1, "2025-01-31", 100, "backfill")]


@pytest.mark.parametrize("line, match", [
    ("Nobody,2025-01-31,1", "no account named 'Nobody'"),
    ("Checking,2025-1-31,1", "real date"),
    ("Checking,2026-02-30,1", "real date"),
    (f"Checking,{TOMORROW},1", "future"),
    ("Checking,2025-01-31,1.001", ""),
    ("Yen,2025-01-31,1.5", ""),
    ("Checking,2025-01-31,lots", ""),
    ("Checking,2025-01-31", "3 fields"),
    ("Checking,2025-01-31,1,extra", "3 fields"),
])
def test_a_bad_row_fails_naming_the_line_and_writes_nothing(books, write, line, match):
    path = write(f"account,date,balance\nCard,2025-01-31,-1\n{line}\n")
    for apply in (False, True):
        with pytest.raises(ValueError, match="line 3") as info:
            balances.backfill(books, path, apply=apply)
        assert match in str(info.value)
        assert rows(books) == [] and not books.in_transaction


def test_a_repeated_key_with_a_different_balance_names_both_lines(books, write):
    path = write("account,date,balance\nChecking,2025-01-31,1\nCard,2025-01-31,1\n"
                 "Checking,2025-01-31,2\n")
    with pytest.raises(ValueError, match="line 4") as info:
        balances.backfill(books, path, apply=True)
    assert "line 2" in str(info.value) and rows(books) == []


@pytest.mark.parametrize("text, match", [
    ("acct,date,balance\nChecking,2025-01-31,1\n", "header"),
    ("account,date\nChecking,2025-01-31\n", "header"),
    ("account,date,balance,extra\nChecking,2025-01-31,1,x\n", "header"),
    ("account,date,balance\n", "no balance rows"),
    ("account,date,balance\n\n\n", "no balance rows"),
    ("", "header"),
])
def test_a_bad_header_or_an_empty_file_is_refused(books, write, text, match):
    with pytest.raises(ValueError, match=match):
        balances.backfill(books, write(text), apply=True)
    assert rows(books) == []


def test_a_stored_backfill_with_another_value_is_a_conflict_and_kept(books, write):
    stored(books, 1, "2025-01-31", 777, "backfill")
    stored(books, 2, "2025-01-31", -25000, "backfill")
    stored(books, 3, "2025-01-31", 1, "manual")   # another source never conflicts
    result = balances.backfill(books, write(GOOD), apply=True)
    assert [(c["line"], c["account"], c["balance_minor"], c["existing_minor"])
            for c in result["conflicts"]] == [(2, "Checking", 100050, 777)]
    assert [u["account"] for u in result["unchanged"]] == ["Card"]
    assert [r["account"] for r in result["recorded"]] == ["Yen"]
    assert (1, "2025-01-31", 777, "backfill") in rows(books)
    assert (3, "2025-01-31", 5000, "backfill") in rows(books)
    assert (3, "2025-01-31", 1, "manual") in rows(books)


def test_a_valuation_only_account_accepts_backfill_rows(books, write):
    path = write("account,date,balance\nHouse,2024-12-31,350000\n")
    balances.backfill(books, path, apply=True)
    assert rows(books) == [(4, "2024-12-31", 35000000, "backfill")]


def test_over_the_size_cap_is_refused(books, write, monkeypatch):
    monkeypatch.setattr(balances, "BACKFILL_MAX_BYTES", 40)
    with pytest.raises(ValueError, match="larger than"):
        balances.backfill(books, write(GOOD), apply=True)
    assert rows(books) == []


def test_over_the_row_cap_is_refused(books, write, monkeypatch):
    monkeypatch.setattr(balances, "BACKFILL_MAX_ROWS", 2)
    with pytest.raises(ValueError, match="more than 2"):
        balances.backfill(books, write(GOOD), apply=True)
    assert rows(books) == []


def test_a_field_over_the_cap_is_refused_and_not_echoed(books, write, monkeypatch):
    monkeypatch.setattr(balances, "BACKFILL_MAX_FIELD_CHARS", 8)
    with pytest.raises(ValueError, match="line 2") as info:
        balances.backfill(books, write("account,date,balance\nCheckingXYZ,2025-01-31,1\n"))
    assert "CheckingXYZ" not in str(info.value)


def test_undecodable_bytes_are_refused(books, write):
    with pytest.raises(ValueError, match="not UTF-8"):
        balances.backfill(books, write(b"account,date,balance\nChecking,2025-01-31,\xff\n"),
                          apply=True)
    assert rows(books) == []


def test_a_missing_path_or_a_directory_is_refused(books, tmp_path):
    with pytest.raises(ValueError, match="not found"):
        balances.backfill(books, tmp_path / "nope.csv")
    with pytest.raises(ValueError, match="not a regular file"):
        balances.backfill(books, tmp_path)


def test_the_database_must_be_migrated_before_the_file_matters(tmp_path, write):
    from personalfinance import db
    conn = db.connect(tmp_path / "raw.db")
    try:
        with pytest.raises(db.DbError):
            balances.backfill(conn, write(GOOD))
    finally:
        conn.close()


# --- CLI ------------------------------------------------------------------------------------

def test_cli_dry_run_then_apply(books, write, capsys, db_path):
    books.commit()
    path = write(GOOD)
    rc, out, _ = run(capsys, "--db", db_path, "balance", "backfill", path)
    lines = out.splitlines()
    assert rc == 0 and lines[0] == "dry run - nothing recorded (run again with --apply)"
    assert "would record 3" in lines and "conflicts 0" in lines
    assert rows(books) == []
    rc, out, _ = run(capsys, "--db", db_path, "balance", "backfill", path, "--apply")
    lines = out.splitlines()
    assert rc == 0 and lines[0] == "backfill applied" and "recorded 3" in lines
    assert len(rows(books)) == 3


def test_cli_json_equals_the_engine(books, write, capsys, db_path):
    stored(books, 1, "2025-01-31", 777, "backfill")
    path = write(GOOD)
    rc, out, _ = run(capsys, "--db", db_path, "balance", "backfill", path, "--json")
    assert rc == 0 and json.loads(out) == balances.backfill(books, path)


def test_cli_conflict_line(books, write, capsys, db_path):
    stored(books, 1, "2025-01-31", 777, "backfill")
    rc, out, _ = run(capsys, "--db", db_path, "balance", "backfill", write(GOOD), "--apply")
    assert rc == 0
    assert ("conflict: line 2  Checking  2025-01-31  file 1000.50  stored 7.77 USD - stored "
            "value kept") in out.splitlines()


def test_cli_bad_row_exits_1_and_never_echoes_control_characters(books, write, capsys,
                                                                db_path):
    books.commit()
    path = write("account,date,balance\nEvil\x1b[2J\x07,2025-01-31,1\n")
    rc, out, err = run(capsys, "--db", db_path, "balance", "backfill", path, "--apply")
    assert rc == 1 and err.startswith("error: ") and "line 2" in err
    assert "\x1b" not in out + err and "\x07" not in out + err
    assert rows(books) == []

"""The CLI end to end through main(): migrate, status, account add/list."""

import json

import pytest

from personalfinance import cli


def run(capsys, *argv):
    rc = cli.main(list(argv))
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_migrate_then_up_to_date(capsys, db_path):
    rc, out, _ = run(capsys, "--db", str(db_path), "migrate")
    assert rc == 0 and "applied 001_init.sql" in out
    rc, out, _ = run(capsys, "--db", str(db_path), "migrate")
    assert rc == 0 and "up to date" in out


def test_account_add_and_list(capsys, db_path):
    run(capsys, "--db", str(db_path), "migrate")
    rc, out, _ = run(
        capsys, "--db", str(db_path), "account", "add", "--name", "Everyday checking",
        "--type", "checking", "--institution", "Example Bank", "--opened", "2020-01-31",
    )
    assert rc == 0 and "added account #1: Everyday checking (checking)" in out
    rc, _, _ = run(capsys, "--db", str(db_path), "account", "add", "--name", "Card",
                   "--type", "credit_card")
    assert rc == 0

    rc, out, _ = run(capsys, "--db", str(db_path), "account", "list", "--json")
    assert rc == 0
    rows = json.loads(out)
    assert [r["name"] for r in rows] == ["Card", "Everyday checking"]
    checking = rows[1]
    assert checking["institution"] == "Example Bank"
    assert checking["currency"] == "USD"
    assert checking["opened_on"] == "2020-01-31"

    rc, out, _ = run(capsys, "--db", str(db_path), "account", "list")
    assert "Everyday checking  checking  USD  @ Example Bank" in out


def test_account_add_duplicate_name_fails(capsys, db_path):
    run(capsys, "--db", str(db_path), "migrate")
    run(capsys, "--db", str(db_path), "account", "add", "--name", "A", "--type", "cash")
    rc, _, err = run(capsys, "--db", str(db_path), "account", "add", "--name", "A",
                     "--type", "cash")
    assert rc == 1 and "already exists" in err


def test_account_add_bad_type_rejected_by_argparse(capsys, db_path):
    run(capsys, "--db", str(db_path), "migrate")
    with pytest.raises(SystemExit):
        cli.main(["--db", str(db_path), "account", "add", "--name", "A", "--type", "bogus"])


def test_status_counts(capsys, db_path):
    run(capsys, "--db", str(db_path), "migrate")
    run(capsys, "--db", str(db_path), "account", "add", "--name", "A", "--type", "savings",
        "--institution", "Example Bank")
    rc, out, _ = run(capsys, "--db", str(db_path), "status", "--json")
    assert rc == 0
    result = json.loads(out)
    assert result["schema_version"] == "001_init.sql"
    assert result["counts"]["account"] == 1
    assert result["counts"]["institution"] == 1


def test_read_commands_refuse_missing_db_without_creating_it(capsys, tmp_path):
    missing = tmp_path / "nope.db"
    rc, _, err = run(capsys, "--db", str(missing), "status")
    assert rc == 1 and "error: no database" in err
    assert not missing.exists()


def test_env_var_db_used(capsys, monkeypatch, db_path):
    monkeypatch.setenv("PF_DB", str(db_path))
    rc, out, _ = run(capsys, "migrate")
    assert rc == 0 and db_path.is_file()

"""The CLI end to end through main(): migrate, status, account add/list."""

import json

import pytest
from conftest import all_migrations

from personalfinance import cli


def run(capsys, *argv):
    rc = cli.main(list(argv))
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_migrate_then_up_to_date(capsys, db_path):
    rc, out, _ = run(capsys, "--db", str(db_path), "migrate")
    assert rc == 0 and "applied 001_init.sql" in out and "applied 002_owner.sql" in out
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
    assert result["schema_version"] == all_migrations()[-1]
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


# --- pf paths -------------------------------------------------------------------------

KEY_TEXT = "ab" * 32  # stand-in key file contents; must never be printed


@pytest.fixture()
def configured(capsys, tmp_path):
    """A config naming every directory, a migrated database with an account, and a key file."""
    for name in ("data", "inbox", "documents", "backups", "playbooks"):
        (tmp_path / name).mkdir()
    cfg = tmp_path / "c.toml"
    cfg.write_text("[paths]\ndata_dir = 'data'\ninbox_dir = 'inbox'\nbackup_dir = 'backups'\n"
                   "playbooks_dir = 'playbooks'\nrules_file = 'rules.toml'\n"
                   "documents_dir = 'documents'\n", encoding="utf-8")
    assert run(capsys, "--config", str(cfg), "migrate")[0] == 0
    assert run(capsys, "--config", str(cfg), "account", "add", "--name", "Secret savings",
               "--type", "savings", "--institution", "Example Bank")[0] == 0
    (tmp_path / "data" / "personalfinance.key").write_text(KEY_TEXT, encoding="ascii")
    return cfg


def test_paths_json_everything_configured(capsys, tmp_path, configured):
    rc, out, err = run(capsys, "--config", str(configured), "paths", "--json")
    assert rc == 0 and err == ""
    assert json.loads(out) == {
        "db": {"path": str(tmp_path / "data" / "personalfinance.db"), "exists": True},
        "inbox_dir": {"path": str(tmp_path / "inbox"), "exists": True},
        "documents_dir": {"path": str(tmp_path / "documents"), "exists": True},
        "backup_dir": {"path": str(tmp_path / "backups"), "exists": True},
        "playbooks_dir": {"path": str(tmp_path / "playbooks"), "exists": True},
        "rules_file": {"path": str(tmp_path / "rules.toml"), "exists": False},
    }
    assert KEY_TEXT not in out and "personalfinance.key" not in out
    assert "Secret savings" not in out and "Example Bank" not in out


def test_paths_human_everything_configured(capsys, tmp_path, configured):
    (tmp_path / "playbooks").rmdir()
    rc, out, _ = run(capsys, "--config", str(configured), "paths")
    assert rc == 0
    assert out.splitlines() == [
        f"db             {tmp_path / 'data' / 'personalfinance.db'} (exists)",
        f"inbox_dir      {tmp_path / 'inbox'} (exists)",
        f"documents_dir  {tmp_path / 'documents'} (exists)",
        f"backup_dir     {tmp_path / 'backups'} (exists)",
        f"playbooks_dir  {tmp_path / 'playbooks'} (missing)",
        f"rules_file     {tmp_path / 'rules.toml'} (missing)",
    ]
    assert KEY_TEXT not in out and ".key" not in out and "Secret savings" not in out


def test_paths_flags_and_env_override_config(capsys, tmp_path, configured, monkeypatch):
    monkeypatch.setenv("PF_PLAYBOOKS_DIR", str(tmp_path / "envpb"))
    monkeypatch.setenv("PF_RULES_FILE", str(tmp_path / "env-rules.toml"))
    rc, out, _ = run(capsys, "--config", str(configured), "--inbox-dir", str(tmp_path / "fl"),
                     "paths", "--json")
    got = json.loads(out)
    assert rc == 0
    assert got["inbox_dir"] == {"path": str(tmp_path / "fl"), "exists": False}
    assert got["playbooks_dir"] == {"path": str(tmp_path / "envpb"), "exists": False}
    assert got["rules_file"] == {"path": str(tmp_path / "env-rules.toml"), "exists": False}
    (tmp_path / "flag-rules.toml").write_text("", encoding="utf-8")
    rc, out, _ = run(capsys, "--config", str(configured), "--rules-file",
                     str(tmp_path / "flag-rules.toml"), "paths", "--json")
    assert json.loads(out)["rules_file"] == {"path": str(tmp_path / "flag-rules.toml"),
                                             "exists": True}


def test_paths_documents_dir_flag_and_env_override_config(capsys, tmp_path, configured,
                                                          monkeypatch):
    monkeypatch.setenv("PF_DOCUMENTS_DIR", str(tmp_path / "envdocs"))
    rc, out, _ = run(capsys, "--config", str(configured), "paths", "--json")
    assert rc == 0
    assert json.loads(out)["documents_dir"] == {"path": str(tmp_path / "envdocs"),
                                                "exists": False}
    rc, out, _ = run(capsys, "--config", str(configured), "--documents-dir",
                     str(tmp_path / "flagdocs"), "paths", "--json")
    assert rc == 0
    assert json.loads(out)["documents_dir"] == {"path": str(tmp_path / "flagdocs"),
                                                "exists": False}


def test_paths_nothing_configured_needs_no_database_or_config(capsys, tmp_path):
    rc, out, err = run(capsys, "paths")
    assert rc == 0 and err == ""
    assert out.splitlines() == [
        "db             not configured",
        "inbox_dir      not configured",
        "documents_dir  not configured",
        "backup_dir     not configured",
        "playbooks_dir  not configured",
        "rules_file     not configured",
    ]
    rc, out, _ = run(capsys, "paths", "--json")
    assert rc == 0
    assert all(v == {"path": None, "exists": False} for v in json.loads(out).values())
    assert list(tmp_path.iterdir()) == []  # nothing created


def test_paths_malformed_config_is_one_line_error(capsys, tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text("[paths\ndata_dir = 'x'\n", encoding="utf-8")
    rc, out, err = run(capsys, "--config", str(cfg), "paths")
    assert rc == 1 and out == ""
    assert err.startswith("error: malformed config") and err.count("\n") == 1

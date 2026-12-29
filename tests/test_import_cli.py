"""`pf import`, `pf txn list`, `pf batch list` end to end through cli.main()."""

import json
import shutil
from pathlib import Path

import pytest
from conftest import (
    FAKE_ACCTID,
    FAKE_BANKID,
    FAKE_CARD,
    build_inv_ofx,
    build_ofx,
    inv_entry,
    txn,
)

from personalfinance import backup, cli

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SECRETS = (FAKE_ACCTID, FAKE_BANKID, FAKE_CARD)


def run(capsys, *argv):
    rc = cli.main([str(a) for a in argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


@pytest.fixture()
def pf(capsys, tmp_path):
    """Run pf against a migrated scratch database with Checking and Card accounts."""
    db_path = tmp_path / "data" / "pf.db"

    def call(*argv):
        return run(capsys, "--db", db_path, *argv)

    assert call("migrate")[0] == 0
    assert call("account", "add", "--name", "Checking", "--type", "checking")[0] == 0
    assert call("account", "add", "--name", "Card", "--type", "credit_card")[0] == 0
    call.db_path = db_path
    return call


@pytest.fixture()
def inbox(tmp_path):
    path = tmp_path / "inbox"
    path.mkdir()
    for name in ("bank_v1_cp1252.ofx", "bank_v1_overlap.ofx", "bank_v2_utf8.ofx", "card_v1.qfx"):
        shutil.copyfile(FIXTURES / name, path / name)
    return path


def assert_no_secrets(*texts):
    for text in texts:
        for secret in SECRETS:
            assert secret not in text


# --- import output --------------------------------------------------------------------------

def test_import_human_output(pf, inbox):
    rc, out, err = pf("import", inbox / "bank_v1_cp1252.ofx", "--account", "Checking")
    assert rc == 0
    assert "imported bank_v1_cp1252.ofx into 'Checking' as batch #1" in out
    assert "new 3, duplicate 0, conflict 0" in out
    assert "statement 2026-01-01 to 2026-01-31" in out
    assert "ledger balance 2457.25 USD as of 2026-01-31" in out
    assert err.startswith("warning: no snapshot taken")  # no backup dir configured
    assert_no_secrets(out, err)


def test_import_json_output(pf, inbox):
    rc, out, _ = pf("import", inbox / "card_v1.qfx", "--account", "Card", "--json")
    assert rc == 0
    result = json.loads(out)
    assert result["status"] == "imported" and result["format"] == "qfx"
    assert result["counts"] == {"new": 3, "duplicate": 0, "conflict": 0}
    assert result["ledger_balance"] == {"amount_minor": -46856, "as_of": "2026-03-31"}
    assert result["snapshot"] is None
    assert_no_secrets(out)


def test_dry_run_and_already_imported_output(pf, inbox):
    rc, out, err = pf("import", inbox / "bank_v1_cp1252.ofx", "--account", "Checking",
                      "--dry-run")
    assert rc == 0 and out.startswith("dry run: bank_v1_cp1252.ofx into 'Checking'")
    assert "nothing written" in out and err == ""
    rc, out, _ = pf("txn", "list", "--json")
    assert json.loads(out) == []
    pf("import", inbox / "bank_v1_cp1252.ofx", "--account", "Checking")
    rc, out, err = pf("import", inbox / "bank_v1_cp1252.ofx", "--account", "Checking")
    assert rc == 0 and out.startswith("already imported: bank_v1_cp1252.ofx is batch #1")
    assert "into 'Checking' - nothing written" in out
    assert err == ""


def test_already_imported_into_another_account_is_impossible_to_miss(pf, inbox):
    pf("account", "add", "--name", "Savings", "--type", "savings")
    pf("import", inbox / "bank_v1_cp1252.ofx", "--account", "Checking")
    rc, out, err = pf("import", inbox / "bank_v1_cp1252.ofx", "--account", "Savings")
    assert rc == 0
    assert "is batch #1" in out and "into 'Checking'" in out
    assert "note: not into 'Savings', the account you asked for" in out
    assert err.startswith("warning: you asked for account 'Savings'") and "'Checking'" in err
    rc, out, err = pf("import", inbox / "bank_v1_cp1252.ofx", "--account", "Savings", "--json")
    result = json.loads(out)
    assert result["account"] == "Savings" and result["batch_accounts"] == ["Checking"]
    assert result["account_matches"] is False and err.startswith("warning:")
    # All-duplicate batch: the account is unknown, and the human line says so.
    pf("import", inbox / "bank_v2_utf8.ofx", "--account", "Checking")
    rc, out, err = pf("import", inbox / "bank_v2_utf8.ofx", "--account", "Checking")
    assert "no account is recorded" in out and err == ""


def test_conflicts_listed_in_human_output(pf, tmp_path):
    a = tmp_path / "a.ofx"
    a.write_bytes(build_ofx([txn("K1", amt="-10.00")]).encode("cp1252"))
    b = tmp_path / "b.ofx"
    b.write_bytes(build_ofx([txn("K1", amt="-12.00")], balance="5.00").encode("cp1252"))
    pf("import", a, "--account", "Checking")
    rc, out, _ = pf("import", b, "--account", "Checking")
    assert rc == 0 and "conflict 1" in out
    assert ("conflict: transaction 1 in the file vs txn #1: ledger 2026-01-05 -10.00, "
            "file 2026-01-05 -12.00 - not changed") in out


@pytest.mark.parametrize("name,account,match", [
    ("card_v1.qfx", "Checking", "credit card statement"),
    ("bank_v1_cp1252.ofx", "Card", "bank statement"),
    ("bank_v1_cp1252.ofx", "Nope", "no account named"),
])
def test_refusals_are_one_error_line_without_account_numbers(pf, inbox, name, account, match):
    rc, out, err = pf("import", inbox / name, "--account", account)
    assert rc == 1 and out == ""
    assert err.startswith("error: ") and match in err and err.count("\n") == 1
    assert_no_secrets(out, err)


def test_binding_refusal_and_rebind_through_cli(pf, inbox, tmp_path):
    pf("import", inbox / "bank_v1_cp1252.ofx", "--account", "Checking")
    other = tmp_path / "other.ofx"
    other.write_bytes(build_ofx([txn("Z1")], acctid="00005555666677").encode("cp1252"))
    rc, out, err = pf("import", other, "--account", "Checking")
    assert rc == 1 and "bound to a different" in err and "****6677" in err
    assert "00005555666677" not in err
    rc, out, err = pf("import", other, "--account", "Checking", "--rebind-account")
    assert rc == 0 and "new 1" in out
    # Same statement account into another account: refused, naming the bound account.
    second = tmp_path / "second.ofx"
    second.write_bytes(build_ofx([txn("Z2")]).encode("cp1252"))
    pf("account", "add", "--name", "Savings", "--type", "savings")
    rc, _, err = pf("import", second, "--account", "Savings", "--rebind-account")
    assert rc == 1 and "belongs to account 'Checking'" in err
    assert_no_secrets(err)


def test_multi_statement_and_parse_errors_hide_account_numbers(pf, tmp_path):
    multi = tmp_path / "multi.ofx"
    multi.write_bytes(build_ofx([txn("A")], extra_statements=2).encode("cp1252"))
    rc, _, err = pf("import", multi, "--account", "Checking")
    assert rc == 1 and "3 statements" in err and "****7890" in err
    missing = tmp_path / "missing.ofx"
    bad = txn("B")
    bad["TRNAMT"] = None
    missing.write_bytes(build_ofx([txn("A"), bad]).encode("cp1252"))
    rc, _, err2 = pf("import", missing, "--account", "Checking")
    assert rc == 1 and "transaction 2: missing required TRNAMT" in err2
    assert_no_secrets(err, err2)


# --- inbox resolution -----------------------------------------------------------------------

def test_bare_name_resolves_against_inbox_flag(pf, inbox):
    rc, out, _ = pf("--inbox-dir", inbox, "import", "bank_v1_cp1252.ofx", "--account",
                    "Checking")
    assert rc == 0 and "new 3" in out


def test_bare_name_resolves_against_env_and_config(pf, inbox, tmp_path, monkeypatch):
    monkeypatch.setenv("PF_INBOX_DIR", str(inbox))
    rc, out, _ = pf("import", "card_v1.qfx", "--account", "Card")
    assert rc == 0 and "new 3" in out
    monkeypatch.delenv("PF_INBOX_DIR")
    cfg = tmp_path / "c.toml"
    cfg.write_text("[paths]\ninbox_dir = 'inbox'\n", encoding="utf-8")
    rc, out, _ = pf("--config", cfg, "import", "bank_v2_utf8.ofx", "--account", "Checking")
    assert rc == 0 and "new 3" in out


def test_file_in_cwd_wins_over_inbox(pf, inbox, tmp_path):
    # cwd is tmp_path (conftest); put a different file of the same name there.
    (tmp_path / "card_v1.qfx").write_bytes(
        build_ofx([txn("W1")], kind="credit_card", acctid=FAKE_CARD).encode("cp1252"))
    rc, out, _ = pf("--inbox-dir", inbox, "import", "card_v1.qfx", "--account", "Card")
    assert rc == 0 and "new 1" in out


def test_bare_name_without_inbox_is_friendly(pf):
    rc, _, err = pf("import", "statement.ofx", "--account", "Checking")
    assert rc == 1
    assert "file not found: statement.ofx" in err and "--inbox-dir" in err
    assert "PF_INBOX_DIR" in err


def test_missing_path_is_friendly(pf, tmp_path):
    rc, _, err = pf("import", tmp_path / "nope" / "x.ofx", "--account", "Checking")
    assert rc == 1 and "error: file not found" in err


# --- post-import snapshot -------------------------------------------------------------------

def test_snapshot_after_import_when_backup_dir_configured(pf, inbox, tmp_path):
    bdir = tmp_path / "backups"
    rc, out, err = pf("--backup-dir", bdir, "import", inbox / "bank_v1_cp1252.ofx",
                      "--account", "Checking", "--json")
    assert rc == 0 and err == ""
    result = json.loads(out)
    snaps = backup.list_snapshots(bdir)
    assert len(snaps) == 1 and result["snapshot"] == str(snaps[0])
    conn = backup._open_immutable(snaps[0])
    try:
        assert conn.execute("SELECT COUNT(*) FROM txn").fetchone()[0] == 3
    finally:
        conn.close()
    rc, out, _ = pf("--backup-dir", bdir, "import", inbox / "card_v1.qfx", "--account", "Card")
    assert rc == 0 and "snapshot " in out


def test_no_snapshot_on_dry_run_or_zero_new_rows(pf, inbox, tmp_path):
    bdir = tmp_path / "backups"
    rc, out, err = pf("--backup-dir", bdir, "import", inbox / "bank_v1_cp1252.ofx",
                      "--account", "Checking", "--dry-run", "--json")
    assert rc == 0 and err == "" and json.loads(out)["snapshot"] is None
    assert backup.list_snapshots(bdir) == []
    pf("--backup-dir", bdir, "import", inbox / "bank_v1_cp1252.ofx", "--account", "Checking")
    assert len(backup.list_snapshots(bdir)) == 1
    rc, out, err = pf("--backup-dir", bdir, "import", inbox / "bank_v2_utf8.ofx",
                      "--account", "Checking", "--json")
    result = json.loads(out)
    assert rc == 0 and err == "" and result["counts"]["new"] == 0
    assert result["snapshot"] is None and len(backup.list_snapshots(bdir)) == 1


def test_no_backup_dir_warns_and_still_exits_zero(pf, inbox):
    rc, out, err = pf("import", inbox / "bank_v1_cp1252.ofx", "--account", "Checking", "--json")
    assert rc == 0 and json.loads(out)["snapshot"] is None
    assert err.startswith("warning: no snapshot taken") and "committed" in err
    rc, out, _ = pf("txn", "list", "--json")
    assert len(json.loads(out)) == 3


def test_failed_snapshot_warns_and_import_stays_committed(pf, inbox):
    # The live database's own directory is refused as a backup directory.
    rc, out, err = pf("--backup-dir", pf.db_path.parent, "import",
                      inbox / "bank_v1_cp1252.ofx", "--account", "Checking")
    assert rc == 0 and "imported" in out
    assert err.startswith("warning: snapshot after import failed")
    assert len(json.loads(pf("txn", "list", "--json")[1])) == 3


# --- txn list / batch list ------------------------------------------------------------------

def test_txn_list_human_and_json(pf, inbox):
    rc, out, _ = pf("txn", "list")
    assert rc == 0 and out == "no transactions\n"
    pf("import", inbox / "bank_v1_cp1252.ofx", "--account", "Checking")
    pf("import", inbox / "card_v1.qfx", "--account", "Card")
    rc, out, _ = pf("txn", "list", "--account", "Checking")
    lines = out.splitlines()
    assert len(lines) == 3
    assert lines[0].startswith("#3  2026-01-15") and "-0.75 USD  Checking" in lines[0]
    assert "1500.00 USD  Checking  Acme Widgets Payroll - Direct deposit" in lines[1]
    rc, out, _ = pf("txn", "list", "--since", "2026-03-10", "--limit", "1", "--json")
    rows = json.loads(out)
    assert [(r["posted_on"], r["amount_minor"], r["account"]) for r in rows] == [
        ("2026-03-20", -799, "Card")]
    rc, out, _ = pf("txn", "list", "--offset", "5", "--json")
    assert [r["txn_id"] for r in json.loads(out)] == [1]


@pytest.mark.parametrize("argv,match", [
    (("--limit", "0"), "limit"),
    (("--limit", "5000"), "limit"),
    (("--since", "2026-13-01"), "since"),
    (("--account", "Nope"), "no account named"),
])
def test_txn_list_bad_arguments(pf, argv, match):
    rc, _, err = pf("txn", "list", *argv)
    assert rc == 1 and err.startswith("error: ") and match in err


def test_txn_list_truncation_footer(pf, inbox):
    pf("import", inbox / "bank_v1_cp1252.ofx", "--account", "Checking")
    pf("import", inbox / "card_v1.qfx", "--account", "Card")
    total = len(json.loads(pf("txn", "list", "--json", "--limit", "1000")[1]))
    assert total == 6
    rc, out, _ = pf("txn", "list", "--limit", "2")
    lines = out.splitlines()
    assert rc == 0 and len(lines) == 3
    assert lines[-1] == "showing 1-2 of 6 (truncated; use --limit/--offset)"
    rc, out, _ = pf("txn", "list", "--limit", "2", "--offset", "2")
    assert out.splitlines()[-1] == "showing 3-4 of 6 (truncated; use --limit/--offset)"
    rc, out, _ = pf("txn", "list")
    assert len(out.splitlines()) == 6 and "showing" not in out
    rc, out, _ = pf("txn", "list", "--limit", "2", "--offset", "4")
    assert len(out.splitlines()) == 2 and "showing" not in out
    rc, out, _ = pf("txn", "list", "--offset", "9")
    assert rc == 0 and out == "no transactions at offset 9 (6 match; use --limit/--offset)\n"
    rc, out, _ = pf("txn", "list", "--account", "Nope", "--offset", "9")
    assert rc == 1
    rc, out, _ = pf("txn", "list", "--since", "2027-01-01", "--offset", "3")
    assert out == "no transactions\n"
    rc, out, _ = pf("txn", "list", "--json", "--limit", "2")
    rows = json.loads(out)
    assert isinstance(rows, list) and len(rows) == 2


def test_txn_count_human_and_json(pf, inbox):
    rc, out, _ = pf("txn", "count")
    assert rc == 0 and out == "0\n"
    pf("import", inbox / "bank_v1_cp1252.ofx", "--account", "Checking")
    pf("import", inbox / "card_v1.qfx", "--account", "Card")
    listed = json.loads(pf("txn", "list", "--json", "--limit", "1000")[1])
    rc, out, _ = pf("txn", "count")
    assert rc == 0 and out == f"{len(listed)}\n"
    rc, out, _ = pf("txn", "count", "--account", "Checking")
    assert out == "3\n"
    rc, out, _ = pf("txn", "count", "--json", "--since", "2026-03-10")
    assert json.loads(out) == {"total": len(json.loads(
        pf("txn", "list", "--json", "--since", "2026-03-10")[1]))}
    rc, out, _ = pf("txn", "count", "--json")
    assert json.loads(out) == {"total": 6}
    for argv, match in ((("--since", "2026-13-01"), "since"),
                        (("--account", "Nope"), "no account named"),
                        (("--include-children",), "needs a category")):
        rc, _, err = pf("txn", "count", *argv)
        rc2, _, err2 = pf("txn", "list", *argv)
        assert rc == rc2 == 1 and match in err and err == err2
    with pytest.raises(SystemExit):
        cli.main(["--db", str(pf.db_path), "txn", "count", "--uncategorized", "--category",
                  "Food"])
    with pytest.raises(SystemExit):
        cli.main(["--db", str(pf.db_path), "txn", "count", "--limit", "5"])


def test_batch_list_human_and_json(pf, inbox):
    rc, out, _ = pf("batch", "list")
    assert rc == 0 and out == "no import batches\n"
    pf("import", inbox / "bank_v1_cp1252.ofx", "--account", "Checking")
    pf("import", inbox / "bank_v2_utf8.ofx", "--account", "Checking")
    rc, out, _ = pf("batch", "list")
    lines = out.splitlines()
    assert lines[0].startswith("#2 ") and "bank_v2_utf8.ofx  0 txn(s)" in lines[0]
    assert lines[1].startswith("#1 ") and "bank_v1_cp1252.ofx  3 txn(s)  -> Checking" in lines[1]
    rc, out, _ = pf("batch", "list", "--json")
    rows = json.loads(out)
    assert [(r["import_batch_id"], r["txn_count"], r["accounts"]) for r in rows] == [
        (2, 0, []), (1, 3, ["Checking"])]


def test_read_commands_refuse_missing_db(capsys, tmp_path):
    missing = tmp_path / "nope.db"
    for argv in (("txn", "list"), ("batch", "list")):
        rc, _, err = run(capsys, "--db", missing, *argv)
        assert rc == 1 and "no database" in err
    assert not missing.exists()


# --- fingerprint key ------------------------------------------------------------------------

def test_key_file_lives_beside_the_database_and_never_in_output(pf, inbox, tmp_path):
    key = pf.db_path.parent / "personalfinance.key"
    rc, out, err = pf("import", inbox / "bank_v1_cp1252.ofx", "--account", "Checking",
                      "--dry-run", "--json")
    assert rc == 0 and json.loads(out)["binding"] == "new" and not key.exists()
    rc, out, err = pf("--backup-dir", tmp_path / "backups", "import",
                      inbox / "bank_v1_cp1252.ofx", "--account", "Checking", "--json")
    assert rc == 0 and key.is_file()
    key_hex = key.read_text(encoding="ascii").strip()
    outputs = [out, err]
    for argv in (("txn", "list", "--json"), ("batch", "list", "--json"), ("status", "--json")):
        outputs.extend(pf(*argv)[1:])
    assert all(key_hex not in text.lower() for text in outputs)
    # The snapshot holds only the database: no key inside it.
    snap = backup.list_snapshots(tmp_path / "backups")[0]
    assert key_hex.encode() not in snap.read_bytes()


def test_malformed_key_file_is_one_error_line(pf, inbox):
    (pf.db_path.parent / "personalfinance.key").write_text("not a key\n", encoding="ascii")
    rc, out, err = pf("import", inbox / "bank_v1_cp1252.ofx", "--account", "Checking")
    assert rc == 1 and out == "" and err.count("\n") == 1
    assert err.startswith("error: key file") and "malformed" in err


def test_restore_force_keeps_the_key_and_bindings_still_match(pf, inbox, tmp_path):
    bdir = tmp_path / "backups"
    pf("--backup-dir", bdir, "import", inbox / "bank_v1_cp1252.ofx", "--account", "Checking")
    key = pf.db_path.parent / "personalfinance.key"
    before = key.read_bytes()
    snapshot = backup.list_snapshots(bdir)[0]
    pf("import", inbox / "card_v1.qfx", "--account", "Card")  # a later change to undo
    rc, out, err = pf("restore", snapshot, "--force")
    assert rc == 0, err
    assert key.read_bytes() == before
    assert not list(pf.db_path.parent.glob("personalfinance.key.replaced-*"))
    rc, out, _ = pf("import", inbox / "bank_v1_overlap.ofx", "--account", "Checking", "--json")
    result = json.loads(out)
    assert rc == 0 and result["binding"] == "match"
    assert result["counts"] == {"new": 2, "duplicate": 2, "conflict": 0}


def test_lost_key_refusal_and_cli_rebind(pf, inbox):
    pf("import", inbox / "bank_v1_cp1252.ofx", "--account", "Checking")
    (pf.db_path.parent / "personalfinance.key").unlink()
    rc, _, err = pf("import", inbox / "bank_v1_overlap.ofx", "--account", "Checking")
    assert rc == 1 and "missing although accounts are already bound" in err
    assert "--rebind-account" in err
    assert_no_secrets(err)
    rc, out, _ = pf("import", inbox / "bank_v1_overlap.ofx", "--account", "Checking",
                    "--rebind-account")
    assert rc == 0 and "new 2, duplicate 2" in out


# --- CSV through a mapping profile ----------------------------------------------------------

CSV_PROFILES = """
[profile.bank]
date = "Date"
date_format = "%Y-%m-%d"
description = "Description"
payee = "Payee"
amount = "Amount"
positive_means = "in"
"""


@pytest.fixture()
def csv_setup(tmp_path):
    """The fabricated CSV fixture and a private profiles file outside any repository."""
    path = tmp_path / "jan.csv"
    shutil.copyfile(FIXTURES / "csv_bank_v1.csv", path)
    profiles = tmp_path / "private" / "profiles.toml"
    profiles.parent.mkdir()
    profiles.write_text(CSV_PROFILES, encoding="utf-8")
    return path, profiles


def test_csv_import_human_output_and_unbound_line(pf, csv_setup, tmp_path):
    path, profiles = csv_setup
    rc, out, err = pf("--backup-dir", tmp_path / "backups", "import", path, "--account",
                      "Checking", "--profile", "bank", "--profiles-file", profiles)
    assert rc == 0 and err == ""
    assert "imported jan.csv into 'Checking' as batch #1" in out
    assert "new 3, duplicate 0, conflict 0" in out
    assert "account binding: none" in out and "--account was the only guard" in out
    assert "ledger balance" not in out and "snapshot " in out


def test_csv_import_json_dry_run_and_already_imported(pf, csv_setup):
    path, profiles = csv_setup
    args = ("import", path, "--account", "Checking", "--profile", "bank",
            "--profiles-file", profiles, "--json")
    rc, out, _ = pf(*args, "--dry-run")
    dry = json.loads(out)
    assert rc == 0 and dry["status"] == "dry_run" and dry["format"] == "csv"
    assert dry["counts"]["new"] == 3 and dry["snapshot"] is None
    rc, out, _ = pf(*args)
    result = json.loads(out)
    assert result["status"] == "imported" and result["binding"] == "unbound"
    rc, out, _ = pf(*args)
    assert json.loads(out)["status"] == "already_imported"


def test_profiles_file_resolves_from_env_and_config(pf, csv_setup, tmp_path, monkeypatch):
    path, profiles = csv_setup
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"[paths]\nprofiles_file = '{profiles}'\n", encoding="utf-8")
    rc, out, err = pf("--config", cfg, "import", path, "--account", "Checking",
                      "--profile", "bank", "--dry-run")
    assert rc == 0, err
    monkeypatch.setenv("PF_PROFILES_FILE", str(profiles))
    rc, out, err = pf("import", path, "--account", "Checking", "--profile", "bank",
                      "--dry-run")
    assert rc == 0, err


@pytest.mark.parametrize("setup,match", [
    ("none", "PF_PROFILES_FILE"),
    ("missing", "not found"),
    ("invalid", "not valid TOML"),
    ("unknown", "no profile 'other'"),
])
def test_profile_problems_are_one_error_line(pf, csv_setup, tmp_path, setup, match):
    path, profiles = csv_setup
    argv = ["import", path, "--account", "Checking", "--profile",
            "other" if setup == "unknown" else "bank"]
    if setup == "missing":
        argv += ["--profiles-file", tmp_path / "absent.toml"]
    elif setup == "invalid":
        bad = tmp_path / "bad.toml"
        bad.write_text("not = [valid", encoding="utf-8")
        argv += ["--profiles-file", bad]
    elif setup == "unknown":
        argv += ["--profiles-file", profiles]
    rc, out, err = pf(*argv)
    assert rc == 1 and out == "" and match in err and err.count("\n") == 1


def test_csv_import_prints_skipped_count(pf, csv_setup, tmp_path):
    path, profiles = csv_setup
    rc, out, err = pf("import", path, "--account", "Checking", "--profile", "bank",
                      "--profiles-file", profiles, "--dry-run")
    assert rc == 0, err
    assert "skipped" not in out
    profiles.write_text(CSV_PROFILES + 'skip_rows_where = { column = "Description", '
                                       'equals = ["Monthly service fee"] }\n',
                        encoding="utf-8")
    rc, out, err = pf("import", path, "--account", "Checking", "--profile", "bank",
                      "--profiles-file", profiles)
    assert rc == 0, err
    assert "new 2, duplicate 0, conflict 0" in out
    assert "  skipped 1 (skip_rows_where)\n" in out
    rc, out, err = pf("import", path, "--account", "Checking", "--profile", "bank",
                      "--profiles-file", profiles, "--json")
    assert json.loads(out)["skipped_rows"] is None  # already imported, never parsed


def test_csv_without_profile_is_refused_with_a_hint(pf, csv_setup):
    path, _ = csv_setup
    rc, out, err = pf("import", path, "--account", "Checking")
    assert rc == 1 and "needs a mapping profile (--profile <name>)" in err


# --- institution change (#22) ---------------------------------------------------------------

def test_rebind_note_overlap_warning_and_binding_history(pf, inbox, tmp_path):
    shutil.copyfile(FIXTURES / "bank_v2_newplatform.ofx", inbox / "bank_v2_newplatform.ofx")
    pf("import", inbox / "bank_v1_cp1252.ofx", "--account", "Checking")
    rc, out, err = pf("import", inbox / "bank_v2_newplatform.ofx", "--account", "Checking",
                      "--rebind-account", "--rebind-label", "moved to the new platform",
                      "--rebind-from", "2026-01-08")
    assert rc == 0
    assert "rebind note: moved to the new platform from 2026-01-08" in out
    assert "2 new transaction(s) match existing rows" in err
    assert "pf txn list --account Checking --since 2026-01-10 --until 2026-01-15" in err
    rc, out, _ = pf("account", "binding-history", "--account", "Checking")
    assert rc == 0
    lines = out.splitlines()
    assert len(lines) == 2 and "  first" in lines[0]
    assert "  ofx  rebind  from 2026-01-08  moved to the new platform" in lines[1]
    rc, out, _ = pf("account", "binding-history", "--account", "Checking", "--json")
    history = json.loads(out)
    assert [h["kind"] for h in history] == ["first", "rebind"]
    assert_no_secrets(out)
    assert "00009999000011" not in out and "999000077" not in out


def test_overlap_report_in_json_output(pf, inbox):
    shutil.copyfile(FIXTURES / "bank_v2_newplatform.ofx", inbox / "bank_v2_newplatform.ofx")
    pf("import", inbox / "bank_v1_cp1252.ofx", "--account", "Checking")
    rc, out, err = pf("import", inbox / "bank_v2_newplatform.ofx", "--account", "Checking",
                      "--rebind-account", "--json")
    assert rc == 0
    result = json.loads(out)
    assert [d["posted_on"] for d in result["possible_duplicates"]] == ["2026-01-10",
                                                                       "2026-01-15"]
    assert result["rebind_note"] is None
    assert "match existing rows" in err


def test_rebind_label_without_rebind_account_writes_nothing(pf, inbox):
    shutil.copyfile(FIXTURES / "bank_v2_newplatform.ofx", inbox / "bank_v2_newplatform.ofx")
    pf("import", inbox / "bank_v1_cp1252.ofx", "--account", "Checking")
    rc, out, err = pf("import", inbox / "bank_v2_newplatform.ofx", "--account", "Checking",
                      "--rebind-label", "moved")
    assert rc == 1 and out == "" and "need --rebind-account" in err
    rc, out, _ = pf("batch", "list", "--json")
    assert len(json.loads(out)) == 1


# --- investment statements (#42) ------------------------------------------------------------

def test_investment_import_output(pf, tmp_path):
    from conftest import FAKE_BROKERID, FAKE_INV_ACCTID

    assert pf("account", "add", "--name", "Brokerage", "--type", "investment")[0] == 0
    path = tmp_path / "inv.qfx"
    shutil.copyfile(FIXTURES / "invest_v2.qfx", path)
    rc, out, err = pf("import", path, "--account", "Brokerage", "--dry-run")
    assert rc == 0 and out.startswith("dry run: inv.qfx into 'Brokerage'")
    assert "new 6, duplicate 0, conflict 0" in out
    rc, out, err = pf("import", path, "--account", "Brokerage")
    assert rc == 0 and "new 6, duplicate 0, conflict 0" in out
    assert "ledger balance 619.68 USD as of 2026-01-31" in out
    rc, out, err = pf("import", path, "--account", "Checking")
    assert rc == 0 and "already imported" in out
    path2 = tmp_path / "inv2.ofx"
    path2.write_bytes(path.read_bytes().replace(b"SYN-I-", b"SYN-J-"))
    rc, out, err = pf("import", path2, "--account", "Checking")
    assert rc != 0 and "this is an investment statement" in err
    for text in (out, err):
        assert FAKE_INV_ACCTID not in text and FAKE_BROKERID not in text


# --- cash counted twice (#54) ----------------------------------------------------------------

def test_cash_fund_import_shows_the_balance_parts(pf, tmp_path):
    assert pf("account", "add", "--name", "Brokerage", "--type", "investment")[0] == 0
    path = tmp_path / "cash.qfx"
    shutil.copyfile(FIXTURES / "invest_v2_cashfund.qfx", path)
    rc, out, err = pf("import", path, "--account", "Brokerage", "--dry-run")
    assert rc == 0
    assert ("balance parts: positions 619.68 + cash 7.34 omitted (cash fund: position 3) = "
            "619.68 USD (auto)") in out
    assert "ledger balance 619.68 USD as of 2026-01-31" in out
    assert "left out of the balance" in err
    rc, out, err = pf("import", path, "--account", "Brokerage", "--dry-run", "--avail-cash",
                      "add")
    assert rc == 0 and "ledger balance 627.02 USD" in out
    assert "positions 619.68 + cash 7.34 added = 627.02 USD (--avail-cash add)" in out
    rc, out, err = pf("import", path, "--account", "Brokerage", "--json")
    assert rc == 0 and json.loads(out)["balance_parts"]["cash_rule"] == "omitted"


def test_ambiguous_cash_needs_an_avail_cash_choice(pf, tmp_path):
    from conftest import FAKE_CUSIP, FAKE_CUSIP2, build_inv_ofx

    assert pf("account", "add", "--name", "Brokerage", "--type", "investment")[0] == 0
    path = tmp_path / "amb.ofx"
    path.write_bytes(build_inv_ofx([], availcash="25.00", positions=("1000.00", "25.00"),
                                   seclist=((FAKE_CUSIP, "Index", None),
                                            (FAKE_CUSIP2, "Cash", None))).encode("cp1252"))
    rc, out, err = pf("import", path, "--account", "Brokerage", "--dry-run")
    assert rc == 0 and "positions 1025.00 + cash 25.00 added = 1050.00 USD (auto)" in out
    assert "--avail-cash omit" in err
    rc, out, err = pf("import", path, "--account", "Brokerage")
    assert rc != 0 and "nothing imported" in err and "--avail-cash" in err
    rc, out, err = pf("import", path, "--account", "Brokerage", "--avail-cash", "omit")
    assert rc == 0 and "ledger balance 1025.00 USD" in out
    assert "(--avail-cash omit)" in out


def test_avail_cash_on_a_bank_file_is_refused(pf, tmp_path):
    path = tmp_path / "jan.ofx"
    path.write_bytes(build_ofx([txn("F1")]).encode("cp1252"))
    rc, out, err = pf("import", path, "--account", "Checking", "--avail-cash", "add")
    assert rc != 0 and "--avail-cash applies only to investment statements" in err


# --- symbols and the replacement character (#62) -------------------------------------------

def test_symbols_import_and_list_with_the_real_characters(pf, tmp_path):
    assert pf("account", "add", "--name", "Brokerage", "--type", "investment")[0] == 0
    for name, account in (("bank_v1_symbols_cp1252.ofx", "Checking"),
                          ("invest_v2_symbols_cp1252.qfx", "Brokerage")):
        shutil.copyfile(FIXTURES / name, tmp_path / name)
        rc, out, err = pf("import", tmp_path / name, "--account", account)
        assert rc == 0, err
    rc, out, _ = pf("txn", "list", "--limit", "100")
    assert "Synthetic\u00ae Widgets\u2122 Shop" in out
    assert "Synthetic\u00ae Index Fund\u2122 (SYNIX)" in out
    rows = json.loads(pf("txn", "list", "--limit", "100", "--json")[1])
    payees = {r["payee"] for r in rows}
    assert {"Synthetic\u00ae Widgets\u2122 Shop", "Synthetic\u00ae Index Fund\u2122 (SYNIX)"} \
        <= payees
    assert "\ufffd" not in out


def test_replacement_character_never_reaches_txn_list(pf, tmp_path):
    from conftest import FAKE_CUSIP, build_inv_ofx, inv_entry

    assert pf("account", "add", "--name", "Brokerage", "--type", "investment")[0] == 0
    bank = tmp_path / "lossy.ofx"
    bank.write_bytes(build_ofx([txn("L1", name="Lossy\ufffd\ufffdShop",
                                    memo="note&#xFFFD;here")]).encode("utf-8"))
    inv = tmp_path / "lossy_inv.ofx"
    inv.write_bytes(build_inv_ofx(
        [inv_entry("BUYMF", "L2", units="1", price="100.00", memo="Buy\ufffd")],
        seclist=((FAKE_CUSIP, "Lossy\ufffdFund", "LSY"),)).encode("utf-8"))
    assert pf("import", bank, "--account", "Checking")[0] == 0
    assert pf("import", inv, "--account", "Brokerage")[0] == 0
    rc, out, _ = pf("txn", "list")
    assert rc == 0 and "\ufffd" not in out
    assert "Lossy Shop - note here" in out and "Lossy Fund (LSY)" in out
    rc, out, _ = pf("txn", "list", "--json")
    rows = json.loads(out)
    assert len(rows) == 2 and "\ufffd" not in out and "\ufffd" not in out.lower()
    for r in rows:
        assert "\ufffd" not in (r["payee"] or "") + (r["description"] or "")


def test_undecodable_file_is_refused_with_nothing_imported(pf, tmp_path):
    path = tmp_path / "bad.ofx"
    path.write_bytes(build_ofx([txn("U1", name="Bad byte")]).encode("cp1252").replace(
        b"<NAME>Bad byte", b"<NAME>Bad\x81byte"))
    rc, out, err = pf("import", path, "--account", "Checking")
    assert rc != 0 and "cannot decode the file" in err
    assert json.loads(pf("txn", "list", "--json")[1]) == []


def test_reimport_leaves_existing_descriptions_as_they_are(pf, tmp_path):
    old = tmp_path / "old.ofx"
    old.write_bytes(build_ofx([txn("R1", name="Old name")]).encode("cp1252"))
    assert pf("import", old, "--account", "Checking")[0] == 0
    new = tmp_path / "new.ofx"  # same FITID, date and amount, another name: a duplicate
    new.write_bytes(build_ofx([txn("R1", name="New name")], balance="99.00").encode("cp1252"))
    rc, out, _ = pf("import", new, "--account", "Checking")
    assert rc == 0 and "new 0, duplicate 1, conflict 0" in out
    rows = json.loads(pf("txn", "list", "--json")[1])
    assert [r["payee"] for r in rows] == ["Old name"]


# --- a REINVEST whose income is also an INCOME entry (#126) ---------------------------------

def _inv_file(path, *entries):
    path.write_bytes(build_inv_ofx(list(entries), positions=None, availcash=None).encode())
    return path


def test_income_pairs_are_printed(pf, tmp_path):
    assert pf("account", "add", "--name", "Brokerage", "--type", "investment")[0] == 0
    path = _inv_file(tmp_path / "pair.ofx", inv_entry("INCOME", "I1", "12.34", "20260115"),
                     inv_entry("REINVEST", "R1", "-12.34", "20260118"))
    line = ("  income pair: REINVEST (transaction 2, 2026-01-18) and INCOME (transaction 1, "
            "2026-01-15), 12.34: income counted once, from the INCOME entry")
    for extra in (("--dry-run",), ()):
        rc, out, _ = pf("import", path, "--account", "Brokerage", *extra)
        assert rc == 0 and line in out.splitlines() and "new 2, duplicate 0" in out


def test_income_pairs_in_json(pf, tmp_path):
    assert pf("account", "add", "--name", "Brokerage", "--type", "investment")[0] == 0
    path = _inv_file(tmp_path / "pair.ofx", inv_entry("INCOME", "I1", "12.34"),
                     inv_entry("REINVEST", "R1", "-12.34"))
    for extra in (("--dry-run",), ()):
        rc, out, _ = pf("import", path, "--account", "Brokerage", "--json", *extra)
        pairs = json.loads(out)["income_pairs"]
        assert rc == 0 and [(p["state"], p["amount_minor"]) for p in pairs] == [("single", 1234)]


def test_every_income_pair_state_is_worded(pf, tmp_path):
    assert pf("account", "add", "--name", "Brokerage", "--type", "investment")[0] == 0

    def load(name, *entries):
        rc, out, err = pf("import", _inv_file(tmp_path / name, *entries), "--account",
                          "Brokerage")
        assert rc == 0
        return out, err

    one = inv_entry("REINVEST", "R1", "-12.34")
    paid = inv_entry("INCOME", "I1", "12.34")
    load("a.ofx", one)
    out, _ = load("b.ofx", paid, one)
    assert "income already stored from the REINVEST entry, INCOME entry left out" in out
    out, err = load("c.ofx", paid)
    assert "warning: " in err and "income twice" in err
    out, err = load("d.ofx", one, paid)
    assert "both income rows are stored" in out and "income twice" in err
    load("e.ofx", inv_entry("INCOME", "I2", "5.00"), inv_entry("REINVEST", "R2", "-5.00"))
    out, _ = load("f.ofx", inv_entry("REINVEST", "R2", "-5.00"))
    assert ("  income pair: REINVEST (transaction 1, 2026-01-10), 5.00: already stored "
            "without an income row, none added") in out.splitlines()
    load("g.ofx", inv_entry("INCOME", "I3", "7.00"))
    out, _ = load("h.ofx", inv_entry("INCOME", "I3", "8.00"), inv_entry("REINVEST", "R3", "-8.00"))
    assert "INCOME entry conflicts with its stored row, REINVEST income row used" in out

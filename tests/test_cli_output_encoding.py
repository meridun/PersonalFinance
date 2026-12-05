"""The CLI never fails because of output encoding (a real subprocess with redirected pipes).

On Windows a redirected stdout/stderr uses the locale code page (cp1252), which cannot encode
most of the world's text. A payee from an imported file must never turn a committed import, or
a listing, into exit 1.
"""

import os
import subprocess
import sys

import pytest
from conftest import build_ofx, txn

from personalfinance import accounts, cli, db

CJK = chr(0x4E2D) + chr(0x6587)
BIDI = chr(0x202E)
ESCAPED = chr(92) + "u4e2d"  # what backslashreplace writes for the first CJK character


def _env(ioencoding):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("PF_") and k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
    if ioencoding:
        env["PYTHONIOENCODING"] = ioencoding
    return env


@pytest.mark.parametrize("ioencoding", [None, "cp1252"])
def test_import_and_listings_survive_unencodable_text(tmp_path, ioencoding):
    db_path = tmp_path / "data" / "pf.db"
    env = _env(ioencoding)

    def pf(*argv):
        return subprocess.run(
            [sys.executable, "-m", "personalfinance.cli", "--db", str(db_path),
             *map(str, argv)],
            cwd=tmp_path, env=env, capture_output=True, timeout=60,
        )

    def text(raw):
        return raw.decode("utf-8", errors="replace") + raw.decode("cp1252", errors="replace")

    account = f"Konto {CJK}"
    assert pf("migrate").returncode == 0
    added = pf("account", "add", "--name", account, "--type", "checking")
    assert added.returncode == 0, added.stderr
    statement = tmp_path / f"stmt-{CJK}.ofx"
    statement.write_bytes(build_ofx([
        txn("E1", name=f"Shop {CJK}", memo=f"memo {CJK}"),
        txn("E2", name=f"Caf{chr(0xE9)}"),
        txn("E3", name=f"x{BIDI}y {chr(0x1F600)}"),
    ]).encode("utf-8"))

    done = pf("import", statement, "--account", account)
    assert done.returncode == 0, done.stderr  # committed, and reported as such
    out = text(done.stdout)
    assert "new 3" in out and (CJK in out or ESCAPED in out)

    listing = pf("txn", "list")
    assert listing.returncode == 0, listing.stderr
    rows = [line for line in text(listing.stdout).splitlines() if line.startswith("#")]
    assert len(rows) == 6  # 3 rows, each decoded twice by text()
    if ioencoding == "cp1252":
        assert ESCAPED in listing.stdout.decode("cp1252")
    for argv in (("batch", "list"), ("account", "list"), ("txn", "list", "--json")):
        result = pf(*argv)
        assert result.returncode == 0, (argv, result.stderr)
    # An error naming the account still prints as one line and exits 1, never a traceback.
    again = pf("account", "add", "--name", account, "--type", "checking")
    assert again.returncode == 1 and b"Traceback" not in again.stderr
    assert text(again.stderr).startswith("error: ")


# --- a closed stdout never turns a committed write into a failure -------------------------------

def test_import_with_closed_stdout_exits_zero_and_commits(tmp_path):
    db_path = tmp_path / "data" / "pf.db"
    env = _env(None)
    base = [sys.executable, "-m", "personalfinance.cli", "--db", str(db_path)]
    assert subprocess.run(base + ["migrate"], cwd=tmp_path, env=env,
                          capture_output=True).returncode == 0
    assert subprocess.run(base + ["account", "add", "--name", "A", "--type", "checking"],
                          cwd=tmp_path, env=env, capture_output=True).returncode == 0
    statement = tmp_path / "s.ofx"
    statement.write_bytes(build_ofx([txn("C1"), txn("C2")]).encode("cp1252"))
    for argv in (["import", str(statement), "--account", "A"], ["txn", "list"]):
        proc = subprocess.Popen(base + argv, cwd=tmp_path, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        proc.stdout.close()  # the reader goes away before the command prints anything
        err = proc.stderr.read()
        proc.stderr.close()
        assert proc.wait(timeout=60) == 0, err
        assert b"Traceback" not in err and b"Exception ignored" not in err
    conn = db.connect_readonly(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM txn").fetchone()[0] == 2
    finally:
        conn.close()


def test_output_guard_swallows_write_and_flush_failures():
    class Broken:
        def write(self, text):
            raise OSError(22, "Invalid argument")

        def flush(self):
            raise OSError(22, "Invalid argument")

    guard = cli._OutputGuard(Broken())
    assert guard.write("hello") == 5 and guard.failed
    guard.write("more")
    guard.flush()


# --- unsafe characters never reach the terminal raw --------------------------------------------

def test_error_and_warning_lines_are_sanitised(capsys, tmp_path):
    db_path = tmp_path / "pf.db"
    assert cli.main(["--db", str(db_path), "migrate"]) == 0
    capsys.readouterr()
    missing = tmp_path / f"stmt{BIDI}fdp.ofx"
    rc = cli.main(["--db", str(db_path), "import", str(missing), "--account", "A"])
    err = capsys.readouterr().err
    assert rc == 1 and err.startswith("error: ") and BIDI not in err


@pytest.mark.parametrize("bad", [f"Shop{BIDI}x", "Tab\there", f"Zero{chr(0x200B)}width",
                                 f"Iso{chr(0x2066)}late"])
def test_account_names_with_unsafe_characters_rejected(capsys, tmp_path, bad):
    db_path = tmp_path / "pf.db"
    cli.main(["--db", str(db_path), "migrate"])
    capsys.readouterr()
    rc = cli.main(["--db", str(db_path), "account", "add", "--name", bad, "--type", "cash"])
    err = capsys.readouterr().err
    assert rc == 1 and "must not contain control, format" in err and err.count("\n") == 1
    rc = cli.main(["--db", str(db_path), "account", "add", "--name", "Cash",
                   "--institution", bad, "--type", "cash"])
    assert rc == 1
    with pytest.raises(ValueError, match="must not contain"):
        accounts.clean_name(bad, "account name")
    assert accounts.clean_name(f"  Caf{chr(0xE9)} {CJK}{chr(0xA0)}x ", "n") == \
        f"Caf{chr(0xE9)} {CJK}{chr(0xA0)}x"

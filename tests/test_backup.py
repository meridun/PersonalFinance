"""Snapshots, pruning and restore (personalfinance.backup) and the CLI around them.

Everything runs in pytest temp dirs on synthetic data. Snapshot contents are read through
``backup._open_immutable`` so reading never creates sidecar files of its own.
"""

import json
import os
import shutil
import sqlite3
from datetime import UTC, datetime

import pytest

from personalfinance import backup, cli, db

NOW = "2026-01-01T00:00:00+00:00"
ALL_MIGRATIONS = ["001_init.sql", "002_owner.sql", "003_owner_period.sql",
                  "004_category_source.sql", "005_transfer_link.sql",
                  "006_account_rebind.sql", "007_tag.sql",
                  "008_balance.sql", "009_investment.sql", "010_account_group.sql",
                  "011_balance_document.sql",
                  "012_import_batch_account.sql", "013_transfer_dismissal.sql",
                  "014_txn_note.sql"]
PINNED = datetime(2026, 3, 15, 12, 0, 0, tzinfo=UTC)


def run(capsys, *argv):
    rc = cli.main([str(a) for a in argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


def _add_account(conn, name):
    conn.execute("INSERT INTO account (name, type, owner_id, created_at) VALUES "
                 "(?, 'checking', (SELECT owner_id FROM owner WHERE is_default = 1), ?)",
                 (name, NOW))
    conn.commit()


def _account_names(path):
    conn = backup._open_immutable(path)
    try:
        return [r[0] for r in conn.execute("SELECT name FROM account ORDER BY name")]
    finally:
        conn.close()


def _listing(directory):
    return sorted(os.listdir(directory)) if directory.exists() else []


def _sidecar(path, suffix):
    return path.with_name(path.name + suffix)


@pytest.fixture()
def live(tmp_path):
    """A migrated database (WAL mode, closed) holding one account, in its own directory."""
    path = tmp_path / "data" / "pf.db"
    conn = db.connect(path)
    db.migrate(conn)
    _add_account(conn, "Old checking")
    conn.close()
    return path


@pytest.fixture()
def bdir(tmp_path):
    return tmp_path / "backups"


@pytest.fixture()
def pinned(monkeypatch):
    monkeypatch.setattr(backup, "_utcnow", lambda: PINNED)
    return PINNED


# --- naming ---------------------------------------------------------------------------

@pytest.mark.parametrize("name,ok", [
    ("personalfinance-20261203T120000Z.db", True),
    ("personalfinance-20261203T120000Z-1.db", True),
    ("personalfinance-20261203T120000Z-12.db", True),
    ("personalfinance-20261203T120000Z-0.db", False),
    ("personalfinance-20261203T120000Z-01.db", False),
    ("personalfinance-20261203T120000Z.db-wal", False),
    ("personalfinance-20261203T120000Z.db.partial", False),
    ("personalfinance-backup-abc123.partial", False),
    ("x-personalfinance-20261203T120000Z.db", False),
    ("PERSONALFINANCE-20261203T120000Z.DB", False),
    ("personalfinance-20261203T1200Z.db", False),
    ("personalfinance.db", False),
])
def test_snapshot_name_regex(name, ok):
    assert bool(backup.SNAPSHOT_RE.fullmatch(name)) == ok


# --- create_backup ------------------------------------------------------------------------

def test_backup_of_wal_database_is_verified_single_file_and_faithful(live, bdir):
    writer = db.connect(live)
    try:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        assert writer.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        _add_account(writer, "New savings")
        assert _sidecar(live, "-wal").stat().st_size > 0
        assert _account_names(live) == ["Old checking"]  # main file alone lacks the WAL row
        before = (live.read_bytes(), live.stat().st_mtime_ns)

        snap = backup.create_backup(live, bdir)

        assert (live.read_bytes(), live.stat().st_mtime_ns) == before
    finally:
        writer.close()
    assert backup.SNAPSHOT_RE.fullmatch(snap.name)
    assert snap.parent == bdir
    assert _listing(bdir) == [snap.name]
    snap_bytes = snap.read_bytes()
    assert backup.verify_snapshot(snap) == ALL_MIGRATIONS
    assert _account_names(snap) == ["New savings", "Old checking"]
    assert _listing(bdir) == [snap.name]  # verify/read created no sidecars
    assert snap.read_bytes() == snap_bytes


def test_backup_creates_missing_backup_dir(live, tmp_path):
    target = tmp_path / "deep" / "er" / "backups"
    snap = backup.create_backup(live, target)
    assert snap.parent == target and snap.is_file()


def test_name_collision_gets_suffix_and_never_overwrites(live, bdir, pinned):
    first = backup.create_backup(live, bdir)
    first_bytes = first.read_bytes()
    second = backup.create_backup(live, bdir)
    third = backup.create_backup(live, bdir)
    assert first.name == "personalfinance-20260315T120000Z.db"
    assert second.name == "personalfinance-20260315T120000Z-1.db"
    assert third.name == "personalfinance-20260315T120000Z-2.db"
    assert first.read_bytes() == first_bytes
    assert backup.list_snapshots(bdir) == [third, second, first]


def test_failed_backup_leaves_no_snapshot(live, bdir, monkeypatch, pinned):
    earlier = backup.create_backup(live, bdir)

    def broken(path):
        raise db.DbError("simulated integrity failure")

    monkeypatch.setattr(backup, "verify_snapshot", broken)
    with pytest.raises(db.DbError, match="simulated"):
        backup.create_backup(live, bdir)
    assert _listing(bdir) == [earlier.name]


def test_non_pf_and_non_sqlite_sources_refused(tmp_path, bdir):
    plain = tmp_path / "plain.db"
    raw = sqlite3.connect(plain)
    raw.execute("CREATE TABLE other (x)")
    raw.commit()
    raw.close()
    text = tmp_path / "notes.db"
    text.write_text("not a database, just some text " * 10)

    with pytest.raises(db.DbError, match="not a PersonalFinance database"):
        backup.create_backup(plain, bdir)
    with pytest.raises(db.DbError, match="not a usable SQLite database"):
        backup.create_backup(text, bdir)
    with pytest.raises(db.DbError, match="no database"):
        backup.create_backup(tmp_path / "missing.db", bdir)
    assert _listing(bdir) == []


def test_backup_into_live_database_directory_refused(live):
    with pytest.raises(db.DbError, match="own directory"):
        backup.create_backup(live, live.parent)
    sneaky = live.parent / "sub" / ".."
    (live.parent / "sub").mkdir()
    with pytest.raises(db.DbError, match="own directory"):
        backup.create_backup(live, sneaky)
    assert sorted(p.name for p in live.parent.iterdir()) == ["pf.db", "sub"]


def test_behind_schema_database_can_be_backed_up(tmp_path, bdir):
    path = tmp_path / "data" / "behind.db"
    conn = db.connect(path)
    db.migrate(conn, tmp_path)  # tmp_path has no .sql files: schema_migrations only
    conn.close()
    snap = backup.create_backup(path, bdir)
    assert backup.verify_snapshot(snap) == []


# --- verify_snapshot --------------------------------------------------------------------

def _corrupt(kind, good, path):
    data = good.read_bytes()
    if kind == "text":
        path.write_text("this is not a database at all " * 20)
    elif kind == "empty":
        path.write_bytes(b"")
    elif kind == "truncated":
        path.write_bytes(data[: len(data) // 2])
    elif kind == "scrambled":
        page = 4096
        assert len(data) > 4 * page
        path.write_bytes(data[: 2 * page] + b"\xa5" * (2 * page) + data[4 * page:])
    elif kind == "foreign":
        raw = sqlite3.connect(path)
        raw.execute("CREATE TABLE other (x)")
        raw.commit()
        raw.close()
    return path


BAD_KINDS = ["text", "empty", "truncated", "scrambled", "foreign"]


@pytest.mark.parametrize("kind", BAD_KINDS)
def test_verify_rejects_bad_snapshots(live, bdir, tmp_path, kind):
    good = backup.create_backup(live, bdir)
    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    bad = _corrupt(kind, good, bad_dir / "personalfinance-20260101T000000Z.db")
    before = bad.read_bytes()
    with pytest.raises(db.DbError):
        backup.verify_snapshot(bad)
    assert _listing(bad_dir) == [bad.name]
    assert bad.read_bytes() == before


def test_verify_rejects_missing_and_directory(tmp_path):
    with pytest.raises(db.DbError, match="not a snapshot"):
        backup.verify_snapshot(tmp_path / "missing.db")
    with pytest.raises(db.DbError, match="not a snapshot"):
        backup.verify_snapshot(tmp_path)


# --- list_snapshots / prune ---------------------------------------------------------------

def _touch(directory, name, mtime=None):
    path = directory / name
    path.write_bytes(b"x")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def test_list_snapshots_orders_by_name_timestamp_not_mtime(bdir):
    bdir.mkdir()
    old = _touch(bdir, "personalfinance-20250101T000000Z.db", mtime=2_000_000_000)
    new = _touch(bdir, "personalfinance-20260101T000000Z.db", mtime=1_000_000_000)
    new1 = _touch(bdir, "personalfinance-20260101T000000Z-1.db", mtime=1_000_000_000)
    _touch(bdir, "notes.txt")
    assert backup.list_snapshots(bdir) == [new1, new, old]
    assert backup.list_snapshots(bdir / "missing") == []


def test_prune_keeps_newest_n_plus_monthly_newest_and_nothing_else_touched(bdir):
    bdir.mkdir()
    names = {
        "personalfinance-20251201T000000Z.db": False,  # Dec, older of two
        "personalfinance-20251215T000000Z.db": True,   # newest of December, kept forever
        "personalfinance-20260110T000000Z.db": False,
        "personalfinance-20260120T000000Z.db": True,   # newest of January
        "personalfinance-20260205T000000Z.db": False,
        "personalfinance-20260225T000000Z.db": True,   # newest of February
        "personalfinance-20260301T000000Z.db": False,
        "personalfinance-20260302T000000Z.db": True,   # newest 2
        "personalfinance-20260303T000000Z.db": True,   # newest 2 (and of March)
    }
    for name in names:
        _touch(bdir, name)
    others = [
        "notes.txt",
        "personalfinance.db",
        "personalfinance-20200101T000000Z.db.partial",
        "personalfinance-20200101T000000Z.db-wal",
        "personalfinance-20201399T000000Z.db",  # right shape, impossible date
        "personalfinance-backup-xyz.partial",
    ]
    for name in others:
        _touch(bdir, name)
    sub = bdir / "old"
    sub.mkdir()
    _touch(sub, "personalfinance-20200101T000000Z.db")
    (bdir / "personalfinance-20200102T000000Z.db").mkdir()  # a directory with a snapshot name

    deleted = backup.prune(bdir, keep_last=2)

    assert sorted(p.name for p in deleted) == sorted(n for n, keep in names.items() if not keep)
    remaining = set(os.listdir(bdir))
    assert remaining == ({n for n, keep in names.items() if keep} | set(others)
                         | {"old", "personalfinance-20200102T000000Z.db"})
    assert os.listdir(sub) == ["personalfinance-20200101T000000Z.db"]


def test_prune_keep_last_larger_than_count_deletes_nothing(bdir):
    bdir.mkdir()
    for day in range(1, 6):
        _touch(bdir, f"personalfinance-202603{day:02d}T000000Z.db")
    assert backup.prune(bdir, keep_last=14) == []
    assert len(backup.list_snapshots(bdir)) == 5


def test_prune_never_deletes_the_protected_new_snapshot(bdir, live, monkeypatch):
    bdir.mkdir()
    for day in range(2, 5):
        _touch(bdir, f"personalfinance-202603{day:02d}T000000Z.db")
    # A clock set backwards dates the new snapshot before the others, in the same month.
    monkeypatch.setattr(backup, "_utcnow",
                        lambda: datetime(2026, 3, 1, 0, 0, 0, tzinfo=UTC))
    new = backup.create_backup(live, bdir)
    assert backup.list_snapshots(bdir)[-1] == new
    deleted = backup.prune(bdir, keep_last=1, protect=new)
    assert new.is_file() and new not in deleted
    assert sorted(p.name for p in deleted) == [
        "personalfinance-20260302T000000Z.db", "personalfinance-20260303T000000Z.db"]


@pytest.mark.parametrize("bad", [0, -1, True, "3", 2.0])
def test_prune_rejects_bad_keep_last(bdir, bad):
    bdir.mkdir()
    with pytest.raises(ValueError):
        backup.prune(bdir, keep_last=bad)


# --- restore ------------------------------------------------------------------------------

def test_restore_refuses_existing_target_without_force(live, bdir):
    snap = backup.create_backup(live, bdir)
    before = (live.read_bytes(), _listing(live.parent))
    with pytest.raises(db.DbError, match="--force"):
        backup.restore(snap, live)
    assert (live.read_bytes(), _listing(live.parent)) == before


def test_restore_refuses_stale_sidecar_without_force(live, bdir, tmp_path):
    snap = backup.create_backup(live, bdir)
    target = tmp_path / "other" / "pf.db"
    target.parent.mkdir()
    _sidecar(target, "-wal").write_bytes(b"stale wal")
    with pytest.raises(db.DbError, match="--force"):
        backup.restore(snap, target)
    assert _listing(target.parent) == ["pf.db-wal"]


def test_restore_force_moves_db_and_sidecars_aside(live, bdir, pinned):
    snap = backup.create_backup(live, bdir)
    conn = db.connect(live)
    _add_account(conn, "Added after snapshot")
    conn.close()
    old_db = live.read_bytes()
    _sidecar(live, "-wal").write_bytes(b"stale wal bytes")
    _sidecar(live, "-shm").write_bytes(b"stale shm bytes")

    result = backup.restore(snap, live, force=True)

    aside = live.with_name("pf.db.replaced-20260315T120000Z")
    assert result["moved_aside"] == [str(aside), str(_sidecar(aside, "-wal")),
                                     str(_sidecar(aside, "-shm"))]
    assert aside.read_bytes() == old_db
    assert _sidecar(aside, "-wal").read_bytes() == b"stale wal bytes"
    assert _sidecar(aside, "-shm").read_bytes() == b"stale shm bytes"
    assert _listing(live.parent) == sorted(
        ["pf.db", aside.name, aside.name + "-wal", aside.name + "-shm"])
    assert live.read_bytes() == snap.read_bytes()
    assert _account_names(live) == ["Old checking"]
    assert result["schema_version"] == ALL_MIGRATIONS[-1]
    assert result["pending_migrations"] == []


def test_restore_aside_name_collision_gets_suffix(live, bdir, pinned):
    snap = backup.create_backup(live, bdir)
    taken = live.with_name("pf.db.replaced-20260315T120000Z")
    taken.write_bytes(b"an earlier aside")
    result = backup.restore(snap, live, force=True)
    assert result["moved_aside"][0] == str(live.with_name("pf.db.replaced-20260315T120000Z-1"))
    assert taken.read_bytes() == b"an earlier aside"


def test_restore_puts_old_files_back_when_final_step_fails(live, bdir, monkeypatch):
    snap = backup.create_backup(live, bdir)
    _sidecar(live, "-wal").write_bytes(b"wal")
    before = {name: (live.parent / name).read_bytes() for name in _listing(live.parent)}

    def boom(src, dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="simulated"):
        backup.restore(snap, live, force=True)
    monkeypatch.undo()
    after = {name: (live.parent / name).read_bytes() for name in _listing(live.parent)}
    assert after == before


@pytest.mark.skipif(os.name != "nt", reason="Windows refuses to rename an open file")
def test_restore_over_open_database_fails_cleanly_on_windows(live, bdir):
    snap = backup.create_backup(live, bdir)
    holder = db.connect(live)  # e.g. a running MCP server
    try:
        holder.execute("SELECT COUNT(*) FROM account").fetchone()
        before = (live.read_bytes(), _listing(live.parent))
        with pytest.raises(OSError):
            backup.restore(snap, live, force=True)
        assert (live.read_bytes(), _listing(live.parent)) == before
        assert holder.execute("SELECT COUNT(*) FROM account").fetchone()[0] == 1
    finally:
        holder.close()


@pytest.mark.parametrize("kind", BAD_KINDS)
def test_restore_refuses_bad_snapshot_and_leaves_target_untouched(live, bdir, tmp_path, kind):
    good = backup.create_backup(live, bdir)
    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    bad = _corrupt(kind, good, bad_dir / "personalfinance-20260101T000000Z.db")
    before = (live.read_bytes(), _listing(live.parent))
    with pytest.raises(db.DbError):
        backup.restore(bad, live, force=True)
    assert (live.read_bytes(), _listing(live.parent)) == before


def _wal_source(tmp_path, schema_in_wal):
    """A ``*.replaced-<ts>`` file whose committed rows (and optionally schema) live only in
    its ``-wal``: built by copying a database and its WAL while the writer is still open."""
    work = tmp_path / "work" / "w.db"
    work.parent.mkdir()
    if schema_in_wal:
        conn = db.connect(work)
        conn.execute("PRAGMA user_version=1")  # gives the main file a page before WAL starts
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        db.migrate(conn)
    else:
        conn = db.connect(work)
        db.migrate(conn)
        conn.close()
        conn = db.connect(work)
        conn.execute("PRAGMA wal_autocheckpoint=0")
    try:
        _add_account(conn, "Only in WAL")
        src = tmp_path / "aside" / "pf.db.replaced-20260101T000000Z"
        src.parent.mkdir()
        shutil.copyfile(work, src)
        shutil.copyfile(_sidecar(work, "-wal"), _sidecar(src, "-wal"))
    finally:
        conn.close()
    return src


@pytest.mark.parametrize("schema_in_wal", [False, True])
def test_restore_from_source_with_wal_keeps_wal_only_rows(capsys, tmp_path, schema_in_wal):
    src = _wal_source(tmp_path, schema_in_wal)
    if schema_in_wal:
        with pytest.raises(db.DbError):  # the main file alone is not even a PF database
            backup.verify_snapshot(src)
    else:
        assert _account_names(src) == []  # the main file alone lacks the row
    before = (src.read_bytes(), _sidecar(src, "-wal").read_bytes())

    target = tmp_path / "restored" / "pf.db"
    result = backup.restore(src, target)

    assert _account_names(target) == ["Only in WAL"]
    assert result["schema_version"] == ALL_MIGRATIONS[-1] and result["pending_migrations"] == []
    assert _listing(target.parent) == ["pf.db"]
    assert target.read_bytes()[18:20] == b"\x02\x02"  # WAL journal mode
    assert (src.read_bytes(), _sidecar(src, "-wal").read_bytes()) == before
    rc, out, _ = run(capsys, "--db", target, "status", "--json")
    assert rc == 0 and json.loads(out)["counts"]["account"] == 1


def test_cli_undo_restore_from_replaced_file_with_wal(capsys, live, tmp_path):
    src = _wal_source(tmp_path, schema_in_wal=False)
    rc, out, _ = run(capsys, "--db", live, "restore", src, "--force")
    assert rc == 0 and "moved aside" in out
    assert _account_names(live) == ["Only in WAL"]


def test_restore_from_source_with_empty_wal(live, bdir, tmp_path):
    snap = backup.create_backup(live, bdir)
    src = tmp_path / "src" / snap.name
    src.parent.mkdir()
    shutil.copyfile(snap, src)
    _sidecar(src, "-wal").write_bytes(b"")
    target = tmp_path / "restored" / "pf.db"
    result = backup.restore(src, target)
    assert result["schema_version"] == ALL_MIGRATIONS[-1]
    assert _account_names(target) == ["Old checking"]
    assert _listing(target.parent) == ["pf.db"]


def test_restore_refuses_source_with_journal(live, bdir, tmp_path):
    snap = backup.create_backup(live, bdir)
    src = tmp_path / "src" / snap.name
    src.parent.mkdir()
    shutil.copyfile(snap, src)
    _sidecar(src, "-journal").write_bytes(b"possibly a hot journal")
    before = (live.read_bytes(), _listing(live.parent))
    with pytest.raises(db.DbError, match="-journal"):
        backup.restore(src, live, force=True)
    assert (live.read_bytes(), _listing(live.parent)) == before


def test_restore_refuses_unreadable_source_with_wal(live, tmp_path):
    src = tmp_path / "src" / "pf.db.replaced-20260101T000000Z"
    src.parent.mkdir()
    src.write_text("not a database, just some text " * 10)
    _sidecar(src, "-wal").write_bytes(b"x" * 64)
    before = (live.read_bytes(), _listing(live.parent))
    with pytest.raises(db.DbError, match="-wal"):
        backup.restore(src, live, force=True)
    assert (live.read_bytes(), _listing(live.parent)) == before


def test_restore_refuses_same_file(live, bdir):
    snap = backup.create_backup(live, bdir)
    before = snap.read_bytes()
    with pytest.raises(db.DbError, match="same file"):
        backup.restore(snap, snap, force=True)
    assert snap.read_bytes() == before
    assert _listing(bdir) == [snap.name]


def test_restore_into_missing_target_and_parent(live, bdir, tmp_path, capsys):
    snap = backup.create_backup(live, bdir)
    target = tmp_path / "fresh" / "nested" / "pf.db"
    result = backup.restore(snap, target)
    assert result["moved_aside"] == []
    assert _listing(target.parent) == ["pf.db"]
    assert _account_names(target) == ["Old checking"]
    rc, out, _ = run(capsys, "--db", target, "status", "--json")
    assert rc == 0 and json.loads(out)["counts"]["account"] == 1


# --- CLI: backup / restore ----------------------------------------------------------------

def test_cli_backup_text_and_json(capsys, live, bdir):
    rc, out, _ = run(capsys, "--db", live, "--backup-dir", bdir, "backup")
    assert rc == 0 and "snapshot " in out and "pruned 0 old snapshot(s)" in out
    rc, out, _ = run(capsys, "--db", live, "--backup-dir", bdir, "backup", "--json")
    assert rc == 0
    result = json.loads(out)
    assert backup.SNAPSHOT_RE.fullmatch(os.path.basename(result["snapshot"]))
    assert result["pruned"] == []
    assert len(backup.list_snapshots(bdir)) == 2


def test_cli_backup_prunes_with_configured_keep_last(capsys, live, bdir, tmp_path, pinned):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f"[paths]\nbackup_dir = '{bdir}'\n\n[backup]\nkeep_last = 1\n",
                   encoding="utf-8")
    bdir.mkdir()
    _touch(bdir, "personalfinance-20260301T000000Z.db")
    _touch(bdir, "personalfinance-20260302T000000Z.db")
    _touch(bdir, "personalfinance-20260210T000000Z.db")  # only February snapshot: kept

    rc, out, _ = run(capsys, "--db", live, "--config", cfg, "backup", "--no-prune")
    assert rc == 0 and "pruning skipped" in out
    assert len(backup.list_snapshots(bdir)) == 4

    rc, out, _ = run(capsys, "--db", live, "--config", cfg, "backup")
    assert rc == 0 and "pruned 3 old snapshot(s)" in out
    assert [p.name for p in backup.list_snapshots(bdir)] == [
        "personalfinance-20260315T120000Z-1.db", "personalfinance-20260210T000000Z.db"]


def test_cli_backup_uses_env_backup_dir(capsys, live, bdir, monkeypatch):
    monkeypatch.setenv("PF_BACKUP_DIR", str(bdir))
    rc, _, _ = run(capsys, "--db", live, "backup")
    assert rc == 0 and len(backup.list_snapshots(bdir)) == 1


def test_cli_backup_without_backup_dir_is_friendly(capsys, live):
    rc, _, err = run(capsys, "--db", live, "backup")
    assert rc == 1 and err.startswith("error: no backup directory configured")
    assert "--backup-dir" in err and "PF_BACKUP_DIR" in err


def test_cli_backup_into_db_dir_refused(capsys, live):
    rc, _, err = run(capsys, "--db", live, "--backup-dir", live.parent, "backup")
    assert rc == 1 and "own directory" in err
    assert _listing(live.parent) == ["pf.db"]


def test_cli_restore_force_flow_and_bare_name(capsys, live, bdir):
    snap = backup.create_backup(live, bdir)
    rc, _, err = run(capsys, "--db", live, "--backup-dir", bdir, "restore", snap.name)
    assert rc == 1 and "--force" in err
    rc, out, _ = run(capsys, "--db", live, "--backup-dir", bdir, "restore", snap.name, "--force")
    assert rc == 0 and f"restored {snap}" in out and "moved aside" in out
    assert "run `pf migrate`" not in out
    rc, out, _ = run(capsys, "--db", live, "status")
    assert rc == 0 and ALL_MIGRATIONS[-1] in out


def test_cli_restore_bare_name_without_backup_dir(capsys, live):
    rc, _, err = run(capsys, "--db", live, "restore", "personalfinance-20260101T000000Z.db")
    assert rc == 1 and err.startswith("error: snapshot not found")


def test_behind_schema_snapshot_restores_and_status_reports_behind(capsys, tmp_path, bdir):
    empty_migs = tmp_path / "empty-migs"
    empty_migs.mkdir()
    old = tmp_path / "old" / "pf.db"
    assert run(capsys, "--db", old, "migrate", "--migrations-dir", empty_migs)[0] == 0
    snap = backup.create_backup(old, bdir)

    target = tmp_path / "restored" / "pf.db"
    rc, out, _ = run(capsys, "--db", target, "restore", snap)
    assert rc == 0 and "pending: 001_init.sql" in out and "run `pf migrate`" in out
    rc, _, err = run(capsys, "--db", target, "status")
    assert rc == 1 and "schema is behind" in err and "pf migrate" in err

    rc, out, _ = run(capsys, "--db", target, "--backup-dir", bdir, "migrate")
    assert rc == 0 and "applied 001_init.sql" in out
    assert run(capsys, "--db", target, "status")[0] == 0


# --- CLI: migrate takes a snapshot first ----------------------------------------------------

@pytest.fixture()
def pending(tmp_path, live):
    """``live`` fully migrated plus a migrations dir with one more pending migration."""
    migs = tmp_path / "migs"
    migs.mkdir()
    for name in ALL_MIGRATIONS:
        shutil.copy(db.DEFAULT_MIGRATIONS_DIR / name, migs)
    (migs / "999_more.sql").write_text("CREATE TABLE more (x INTEGER) STRICT;", encoding="utf-8")
    return live, migs


def _applied(path):
    conn = backup._open_immutable(path)
    try:
        return db.applied_versions(conn)
    finally:
        conn.close()


def test_migrate_with_pending_takes_snapshot_first(capsys, pending, bdir):
    live, migs = pending
    rc, out, _ = run(capsys, "--db", live, "--backup-dir", bdir, "migrate",
                     "--migrations-dir", migs)
    assert rc == 0 and "snapshot " in out and "applied 999_more.sql" in out
    snaps = backup.list_snapshots(bdir)
    assert len(snaps) == 1 and str(snaps[0]) in out
    assert backup.verify_snapshot(snaps[0]) == ALL_MIGRATIONS  # the pre-migrate state
    assert _applied(live) == ALL_MIGRATIONS + ["999_more.sql"]


def test_migrate_with_pending_refuses_without_backup_dir(capsys, pending):
    live, migs = pending
    rc, _, err = run(capsys, "--db", live, "migrate", "--migrations-dir", migs)
    assert rc == 1 and err.startswith("error: no backup directory configured")
    assert "--no-backup" in err and "--backup-dir" in err and err.count("\n") == 1
    assert _applied(live) == ALL_MIGRATIONS


def test_migrate_no_backup_flag_skips_snapshot(capsys, pending, bdir):
    live, migs = pending
    rc, out, _ = run(capsys, "--db", live, "migrate", "--migrations-dir", migs, "--no-backup")
    assert rc == 0 and "applied 999_more.sql" in out and "snapshot" not in out
    assert not bdir.exists()


def test_migrate_does_not_migrate_when_snapshot_fails(capsys, pending, bdir, monkeypatch):
    live, migs = pending

    def broken(path):
        raise db.DbError("simulated integrity failure")

    monkeypatch.setattr(backup, "verify_snapshot", broken)
    rc, _, err = run(capsys, "--db", live, "--backup-dir", bdir, "migrate",
                     "--migrations-dir", migs)
    assert rc == 1 and "simulated" in err
    assert _applied(live) == ALL_MIGRATIONS
    assert backup.list_snapshots(bdir) == []


def test_migrate_refuses_backup_dir_equal_to_db_dir(capsys, pending):
    live, migs = pending
    rc, _, err = run(capsys, "--db", live, "--backup-dir", live.parent, "migrate",
                     "--migrations-dir", migs)
    assert rc == 1 and "own directory" in err
    assert _applied(live) == ALL_MIGRATIONS


def test_migrate_new_or_up_to_date_needs_no_backup(capsys, tmp_path, bdir):
    path = tmp_path / "data" / "new.db"
    rc, out, _ = run(capsys, "--db", path, "--backup-dir", bdir, "migrate")
    assert rc == 0 and "snapshot" not in out
    rc, out, _ = run(capsys, "--db", path, "--backup-dir", bdir, "migrate")
    assert rc == 0 and "up to date" in out and "snapshot" not in out
    rc, out, _ = run(capsys, "--db", path, "migrate")  # no backup dir needed either
    assert rc == 0 and "up to date" in out
    assert not bdir.exists()

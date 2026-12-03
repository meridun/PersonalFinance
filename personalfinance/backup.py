"""Verified single-file snapshots of the database, retention pruning, and restore.

* **One name, one regex.** Snapshots are ``personalfinance-YYYYMMDDTHHMMSSZ.db`` (UTC), with
  ``-1``, ``-2``, ... before ``.db`` when the name is taken. :data:`SNAPSHOT_RE` is the only
  definition of that name; listing and pruning act on matching regular files directly inside
  the backup directory and on nothing else. Work in progress uses names that never match.
* **The live database is never altered.** :func:`create_backup` reads it on a read-only
  connection through SQLite's online backup API, verifies the copy (``integrity_check``), and
  only then gives it its final name, never overwriting an existing snapshot.
* **Snapshots are opened immutable** (URI ``mode=ro&immutable=1``): the copied header may say
  WAL mode, and an immutable open neither changes the file nor creates sidecars beside it.
* **Restore never silently destroys data.** An existing database is refused without ``force``;
  with it, the database and its sidecars are renamed aside to ``<name>.replaced-<UTC>``, and put
  back if anything fails, so the end state is fully old or fully new.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from . import db

SNAPSHOT_RE = re.compile(r"personalfinance-([0-9]{8}T[0-9]{6}Z)(?:-([1-9][0-9]*))?\.db")
# Matched with fullmatch only. strftime/strptime format of the timestamp group:
_STAMP = "%Y%m%dT%H%M%SZ"
# Files SQLite may keep beside a database; a stale one next to a restored file would be replayed.
SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
_MAX_SUFFIX = 1000


def _utcnow() -> datetime:
    """Current UTC time; a seam so tests can pin the clock."""
    return datetime.now(timezone.utc)


def _parse_name(name: str) -> tuple[datetime, int] | None:
    """(UTC timestamp, collision suffix) of a snapshot file name; None for any other name."""
    match = SNAPSHOT_RE.fullmatch(name)
    if not match:
        return None
    try:
        stamp = datetime.strptime(match.group(1), _STAMP).replace(tzinfo=timezone.utc)
    except ValueError:  # matches the shape but is not a real time, e.g. month 13
        return None
    return stamp, int(match.group(2) or 0)


def _sidecars(path: Path) -> list[Path]:
    return [path.with_name(path.name + suffix) for suffix in SIDECAR_SUFFIXES]


def _remove_quietly(*paths: Path) -> None:
    for path in paths:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass  # best effort; the caller is already reporting the real failure


def _same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:  # either side missing or unreadable: not provably the same file
        return False


def _open_immutable(path: Path) -> sqlite3.Connection:
    """Read-only, immutable connection: never writes, never creates ``-wal``/``-shm``."""
    uri = Path(path).resolve().as_uri() + "?mode=ro&immutable=1"
    try:
        return sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise db.DbError(f"cannot open {path}: {exc}") from exc


def verify_snapshot(path: str | Path) -> list[str]:
    """Check a snapshot file; returns its applied migration versions, in order.

    It must be a non-empty file, SQLite, pass ``PRAGMA integrity_check`` with exactly ``ok``,
    and have ``schema_migrations``. Raises :class:`db.DbError` otherwise. The file is opened
    immutable, so it is not modified and nothing is created next to it.
    """
    path = Path(path)
    if not db.database_exists(path):
        raise db.DbError(f"not a snapshot: {path} is missing, empty or not a file")
    conn = _open_immutable(path)
    try:
        try:
            rows = [tuple(row) for row in conn.execute("PRAGMA integrity_check").fetchall()]
        except sqlite3.DatabaseError as exc:
            raise db.DbError(f"{path} is not a usable SQLite database: {exc}") from exc
        if rows != [("ok",)]:
            detail = rows[0][0] if rows else "no result"
            raise db.DbError(f"{path} failed the SQLite integrity check: {detail}")
        if "schema_migrations" not in db._user_tables(conn, str(path)):
            raise db.DbError(
                f"{path} is not a PersonalFinance database (no schema_migrations table)"
            )
        return db.applied_versions(conn)
    finally:
        conn.close()


def _rename_no_replace(src: Path, dst: Path) -> None:
    """Rename ``src`` to ``dst``; raises :class:`FileExistsError` rather than overwrite."""
    if os.name == "nt":
        os.rename(src, dst)  # MoveFileEx without REPLACE_EXISTING: fails if dst exists
        return
    try:
        os.link(src, dst)  # fails if dst exists
    except FileExistsError:
        raise
    except OSError:
        # No hard links on this filesystem: check, then replace (narrow race accepted).
        if os.path.lexists(dst):
            raise FileExistsError(dst) from None
        os.replace(src, dst)
        return
    _remove_quietly(src)


def _place_snapshot(partial: Path, backup_dir: Path, stamp: datetime) -> Path:
    """Give a verified copy its snapshot name, adding ``-N`` on a clash; never overwrites."""
    base = f"personalfinance-{stamp.strftime(_STAMP)}"
    for n in range(_MAX_SUFFIX):
        final = backup_dir / (f"{base}.db" if n == 0 else f"{base}-{n}.db")
        if os.path.lexists(final):
            continue
        try:
            _rename_no_replace(partial, final)
        except FileExistsError:
            continue
        return final
    raise db.DbError(f"too many snapshots named {base}*.db in {backup_dir}")


def create_backup(db_path: str | Path, backup_dir: str | Path) -> Path:
    """Write a verified snapshot of the database into ``backup_dir``; returns its path.

    The source must be an existing PersonalFinance database (has ``schema_migrations``; it
    need not be fully migrated) and is read on a read-only connection. The copy is made with
    the online backup API into a ``*.partial`` file, checked with :func:`verify_snapshot`, and
    then renamed. On any failure the partial file is removed: a failed backup leaves no file
    matching :data:`SNAPSHOT_RE`.
    """
    db_path = Path(db_path)
    backup_dir = Path(backup_dir)
    if not db.database_exists(db_path):
        raise db.DbError(f"no database at {db_path} - nothing to back up")
    if _same_file(backup_dir, db_path.parent):
        raise db.DbError(
            f"refusing to back up into the live database's own directory ({backup_dir}) - "
            "use a separate backup directory"
        )
    stamp = _utcnow()
    partial: Path | None = None
    try:
        src = db.connect_readonly(db_path)
        try:
            if "schema_migrations" not in db._user_tables(src, str(db_path)):
                raise db.DbError(
                    f"refusing to back up {db_path}: not a PersonalFinance database "
                    "(no schema_migrations table)"
                )
            backup_dir.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(
                prefix="personalfinance-backup-", suffix=".partial", dir=backup_dir
            )
            os.close(fd)
            partial = Path(name)
            dst = sqlite3.connect(partial)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        verify_snapshot(partial)
        leftovers = [p for p in _sidecars(partial) if os.path.lexists(p)]
        if leftovers:
            raise db.DbError(f"backup copy is not a single file (found {leftovers[0].name})")
        return _place_snapshot(partial, backup_dir, stamp)
    except BaseException:
        if partial is not None:
            _remove_quietly(partial, *_sidecars(partial))
        raise


def _snapshots(backup_dir: str | Path) -> list[tuple[datetime, int, Path]]:
    """Snapshot files directly in ``backup_dir`` (regular files only), newest first."""
    backup_dir = Path(backup_dir)
    if not backup_dir.is_dir():
        return []
    found = []
    with os.scandir(backup_dir) as entries:
        for entry in entries:
            parsed = _parse_name(entry.name)
            if parsed is None or entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            found.append((parsed[0], parsed[1], Path(entry.path)))
    found.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return found


def list_snapshots(backup_dir: str | Path) -> list[Path]:
    """Snapshot files in ``backup_dir``, newest first by the timestamp in the name."""
    return [path for _, _, path in _snapshots(backup_dir)]


def prune(backup_dir: str | Path, keep_last: int = 14, *, protect: Path | None = None
          ) -> list[Path]:
    """Delete old snapshots; returns the deleted paths.

    Keeps the newest ``keep_last`` snapshots plus the newest snapshot of every calendar month
    (UTC, from the file name) forever, and ``protect`` (the snapshot just written, which a clock
    set backwards could otherwise date among the oldest). Only files matching
    :data:`SNAPSHOT_RE` directly in ``backup_dir`` are candidates. Call only after a backup
    succeeded and was verified.
    """
    if isinstance(keep_last, bool) or not isinstance(keep_last, int) or keep_last < 1:
        raise ValueError(f"keep_last must be an integer of at least 1, not {keep_last!r}")
    snapshots = _snapshots(backup_dir)
    keep: set[Path] = set()
    for _, _, path in snapshots:
        if protect is not None and _same_file(path, protect):
            keep.add(path)
    months_kept: set[tuple[int, int]] = set()
    for index, (stamp, _, path) in enumerate(snapshots):
        month = (stamp.year, stamp.month)
        if index < keep_last or month not in months_kept:
            keep.add(path)
        months_kept.add(month)
    deleted = []
    for _, _, path in snapshots:
        if path not in keep:
            try:
                path.unlink()
            except FileNotFoundError:
                continue  # already gone (e.g. removed by the sync client)
            deleted.append(path)
    return deleted


def _copy_durably(src: Path, dst: Path) -> None:
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        shutil.copyfileobj(fin, fout, 1024 * 1024)
        fout.flush()
        os.fsync(fout.fileno())


def _copy_honouring_wal(src: Path, dst: Path) -> None:
    """Copy ``src`` together with its ``-wal`` into ``dst`` via the online backup API.

    Reads on a normal read-only connection (which may create a ``-shm`` beside ``src``), so
    committed WAL frames are included. Any failure is a one-line :class:`db.DbError` naming
    the sidecar; there is deliberately no main-file-only fallback.
    """
    wal = src.with_name(src.name + "-wal")
    try:
        conn = db.connect_readonly(src)
    except db.DbError as exc:
        raise db.DbError(f"cannot read {src} together with its {wal.name}: {exc}") from exc
    try:
        out = sqlite3.connect(dst)
        try:
            conn.backup(out)
        finally:
            out.close()
    except sqlite3.Error as exc:
        raise db.DbError(f"cannot read {src} together with its {wal.name}: {exc}") from exc
    finally:
        conn.close()


def _move_back(moved: list[tuple[Path, Path]]) -> list[tuple[Path, Path]]:
    """Undo aside-renames, newest first; returns the (original, aside) pairs that failed."""
    failed = []
    for original, aside in reversed(moved):
        try:
            os.rename(aside, original)
        except OSError:
            failed.append((original, aside))
    return failed


def _move_aside(db_path: Path, existing: list[Path]) -> list[tuple[Path, Path]]:
    """Rename the database and its sidecars to ``<name>.replaced-<UTC>[-N]`` + suffix."""
    stamp = _utcnow().strftime(_STAMP)
    for n in range(_MAX_SUFFIX):
        tag = f".replaced-{stamp}" if n == 0 else f".replaced-{stamp}-{n}"
        aside = db_path.name + tag
        plan = [(p, p.with_name(aside + p.name[len(db_path.name):])) for p in existing]
        if not any(os.path.lexists(dst) for _, dst in plan):
            break
    else:
        raise db.DbError(f"too many {db_path.name}.replaced-{stamp}* files in {db_path.parent}")
    moved: list[tuple[Path, Path]] = []
    try:
        for src, dst in plan:
            os.rename(src, dst)
            moved.append((src, dst))
    except BaseException as exc:
        failed = _move_back(moved)
        if failed:
            raise db.DbError(_stranded_message(exc, failed)) from exc
        raise
    return moved


def _stranded_message(exc: BaseException, failed: list[tuple[Path, Path]]) -> str:
    where = ", ".join(f"{aside} (was {original})" for original, aside in failed)
    return f"restore failed ({exc}) and could not move the old files back: {where}"


def restore(
    snapshot: str | Path,
    db_path: str | Path,
    *,
    force: bool = False,
    migrations_dir: str | Path = db.DEFAULT_MIGRATIONS_DIR,
) -> dict:
    """Replace the database at ``db_path`` with a verified copy of ``snapshot``.

    Refuses an unverifiable snapshot, a snapshot that is the target itself, and - unless
    ``force`` - an existing target (database file or any sidecar). With ``force`` the old
    database and sidecars are renamed aside, not deleted (the old database may be corrupt), and
    renamed back if anything later fails. The snapshot is copied to a temporary file beside the
    target, verified, then moved into place. Does not migrate.

    A source without sidecars (every ``pf backup`` snapshot) is verified and byte-copied. A
    source with a ``-wal``/``-shm`` (e.g. a ``*.replaced-<UTC>`` file being restored back) is
    copied through a WAL-honouring read-only connection, so WAL-only commits are kept; a source
    with a ``-journal`` (possibly a hot journal a read-only reader cannot roll back) is refused.
    In both cases the verified temporary copy is the authority for the result.

    Returns ``snapshot``, ``db``, ``moved_aside`` (new paths of the old files),
    ``schema_version`` and ``pending_migrations`` (against ``migrations_dir``).
    """
    snapshot = Path(snapshot)
    db_path = Path(db_path)
    journal = snapshot.with_name(snapshot.name + "-journal")
    if os.path.lexists(journal):
        raise db.DbError(
            f"refusing to restore from {snapshot}: it has a {journal.name} sidecar (possibly a "
            "hot rollback journal) - open it read-write with SQLite first to recover it"
        )
    with_wal = any(os.path.lexists(snapshot.with_name(snapshot.name + suffix))
                   for suffix in ("-wal", "-shm"))
    if with_wal:
        if not db.database_exists(snapshot):
            raise db.DbError(f"not a snapshot: {snapshot} is missing, empty or not a file")
    else:
        verify_snapshot(snapshot)
    if db_path.is_dir():
        raise db.DbError(f"cannot restore to {db_path}: it is a directory")
    if _same_file(snapshot, db_path):
        raise db.DbError(f"snapshot and target are the same file: {db_path}")

    existing = [p for p in (db_path, *_sidecars(db_path)) if os.path.lexists(p)]
    if existing and not force:
        raise db.DbError(
            f"{existing[0]} already exists - pass --force to move the current database aside "
            "(renamed to *.replaced-<timestamp>) and restore over it"
        )

    db_path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f"{db_path.name}.", suffix=".restoring",
                                dir=db_path.parent)
    os.close(fd)
    tmp = Path(name)
    moved: list[tuple[Path, Path]] = []
    try:
        if with_wal:
            _copy_honouring_wal(snapshot, tmp)
        else:
            _copy_durably(snapshot, tmp)
        applied = verify_snapshot(tmp)
        leftovers = [p for p in _sidecars(tmp) if os.path.lexists(p)]
        if leftovers:
            raise db.DbError(f"restore copy is not a single file (found {leftovers[0].name})")
        conn = _open_immutable(tmp)
        try:
            pending = [p.name for p in db.pending_migrations(conn, migrations_dir)]
        finally:
            conn.close()
        if existing:
            moved = _move_aside(db_path, existing)
        os.replace(tmp, db_path)
    except BaseException as exc:
        _remove_quietly(tmp, *_sidecars(tmp))
        failed = _move_back(moved)
        if failed:
            raise db.DbError(_stranded_message(exc, failed)) from exc
        raise
    return {
        "snapshot": str(snapshot),
        "db": str(db_path),
        "moved_aside": [str(aside) for _, aside in moved],
        "schema_version": applied[-1] if applied else None,
        "pending_migrations": pending,
    }

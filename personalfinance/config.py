"""Config and database path resolution, shared by the CLI and the MCP wrapper.

Config path: ``--config`` flag > ``PF_CONFIG`` env var > ``./config.toml``. An explicitly named
config (flag or env) must exist; the implicit ``./config.toml`` may be absent.
Database path: ``--db`` flag > ``PF_DB`` env var > ``[paths].data_dir`` + ``/personalfinance.db``;
a relative ``data_dir`` is resolved against the config file's directory.
Backup directory: ``--backup-dir`` flag > ``PF_BACKUP_DIR`` env var > ``[paths].backup_dir``,
resolved the same way. Snapshot retention: ``[backup].keep_last`` (default 14).
Inbox (where downloaded statement files are dropped): ``--inbox-dir`` flag > ``PF_INBOX_DIR``
env var > ``[paths].inbox_dir``, resolved the same way.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

DB_FILENAME = "personalfinance.db"
DEFAULT_KEEP_LAST = 14


class ConfigError(RuntimeError):
    """Unusable configuration: missing explicit file, malformed TOML, wrong value types."""


class NoDatabasePath(ConfigError):
    """Nothing configured a database path. Each front door words its own hint."""


class NoBackupDir(ConfigError):
    """Nothing configured a backup directory. Each front door words its own hint."""


class NoInboxDir(ConfigError):
    """Nothing configured an inbox directory. Each front door words its own hint."""


def resolve_config_path(config_arg: str | None = None) -> tuple[Path, bool]:
    """The config path and whether it was named explicitly (flag or ``PF_CONFIG``)."""
    explicit = config_arg or os.environ.get("PF_CONFIG")
    return Path(explicit or "config.toml"), bool(explicit)


def load_config(config_arg: str | None = None) -> dict:
    """The parsed config file, or ``{}`` when the implicit ``./config.toml`` is absent."""
    path, explicit = resolve_config_path(config_arg)
    if not path.is_file():
        if explicit:
            raise ConfigError(f"config file not found: {path}")
        return {}
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"malformed config {path}: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"cannot read config {path}: {exc}") from exc


def resolve_db_path(db_arg: str | None = None, config_arg: str | None = None) -> Path:
    if db_arg:
        return Path(db_arg)
    env_db = os.environ.get("PF_DB")
    if env_db:
        return Path(env_db)
    path, _ = resolve_config_path(config_arg)
    paths = load_config(config_arg).get("paths", {})
    if not isinstance(paths, dict):
        raise ConfigError(f"[paths] in {path} must be a table")
    data_dir = paths.get("data_dir")
    if data_dir is None or data_dir == "":
        raise NoDatabasePath(f"no database path configured ([paths].data_dir in {path})")
    if not isinstance(data_dir, str):
        raise ConfigError(f"[paths].data_dir in {path} must be a string")
    data_dir = Path(data_dir)
    if not data_dir.is_absolute():
        data_dir = path.resolve().parent / data_dir
    return data_dir / DB_FILENAME


def resolve_backup_dir(backup_arg: str | None = None, config_arg: str | None = None) -> Path:
    """The snapshot directory: flag > ``PF_BACKUP_DIR`` > ``[paths].backup_dir``."""
    if backup_arg:
        return Path(backup_arg)
    env_dir = os.environ.get("PF_BACKUP_DIR")
    if env_dir:
        return Path(env_dir)
    path, _ = resolve_config_path(config_arg)
    paths = load_config(config_arg).get("paths", {})
    if not isinstance(paths, dict):
        raise ConfigError(f"[paths] in {path} must be a table")
    backup_dir = paths.get("backup_dir")
    if backup_dir is None or backup_dir == "":
        raise NoBackupDir(f"no backup directory configured ([paths].backup_dir in {path})")
    if not isinstance(backup_dir, str):
        raise ConfigError(f"[paths].backup_dir in {path} must be a string")
    backup_dir = Path(backup_dir)
    if not backup_dir.is_absolute():
        backup_dir = path.resolve().parent / backup_dir
    return backup_dir


def resolve_inbox_dir(inbox_arg: str | None = None, config_arg: str | None = None) -> Path:
    """The statement inbox: flag > ``PF_INBOX_DIR`` > ``[paths].inbox_dir``."""
    if inbox_arg:
        return Path(inbox_arg)
    env_dir = os.environ.get("PF_INBOX_DIR")
    if env_dir:
        return Path(env_dir)
    path, _ = resolve_config_path(config_arg)
    paths = load_config(config_arg).get("paths", {})
    if not isinstance(paths, dict):
        raise ConfigError(f"[paths] in {path} must be a table")
    inbox_dir = paths.get("inbox_dir")
    if inbox_dir is None or inbox_dir == "":
        raise NoInboxDir(f"no inbox directory configured ([paths].inbox_dir in {path})")
    if not isinstance(inbox_dir, str):
        raise ConfigError(f"[paths].inbox_dir in {path} must be a string")
    inbox_dir = Path(inbox_dir)
    if not inbox_dir.is_absolute():
        inbox_dir = path.resolve().parent / inbox_dir
    return inbox_dir


def resolve_keep_last(config_arg: str | None = None) -> int:
    """``[backup].keep_last``: how many newest snapshots pruning always keeps (>= 1)."""
    path, _ = resolve_config_path(config_arg)
    section = load_config(config_arg).get("backup", {})
    if not isinstance(section, dict):
        raise ConfigError(f"[backup] in {path} must be a table")
    keep_last = section.get("keep_last", DEFAULT_KEEP_LAST)
    if isinstance(keep_last, bool) or not isinstance(keep_last, int):
        raise ConfigError(f"[backup].keep_last in {path} must be an integer")
    if keep_last < 1:
        raise ConfigError(f"[backup].keep_last in {path} must be at least 1")
    return keep_last

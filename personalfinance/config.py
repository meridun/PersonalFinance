"""Config and database path resolution, shared by the CLI and the MCP wrapper.

Config path: ``--config`` flag > ``PF_CONFIG`` env var > ``./config.toml``. An explicitly named
config (flag or env) must exist; the implicit ``./config.toml`` may be absent.
Database path: ``--db`` flag > ``PF_DB`` env var > ``[paths].data_dir`` + ``/personalfinance.db``;
a relative ``data_dir`` is resolved against the config file's directory.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

DB_FILENAME = "personalfinance.db"


class ConfigError(RuntimeError):
    """Unusable configuration: missing explicit file, malformed TOML, wrong value types."""


class NoDatabasePath(ConfigError):
    """Nothing configured a database path. Each front door words its own hint."""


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

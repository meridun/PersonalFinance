"""Config and database path resolution, shared by the CLI and the MCP wrapper.

Config path: ``--config`` flag > ``PF_CONFIG`` env var > ``./config.toml``. An explicitly named
config (flag or env) must exist; the implicit ``./config.toml`` may be absent.
Database path: ``--db`` flag > ``PF_DB`` env var > ``[paths].data_dir`` + ``/personalfinance.db``;
a relative ``data_dir`` is resolved against the config file's directory.
Backup directory: ``--backup-dir`` flag > ``PF_BACKUP_DIR`` env var > ``[paths].backup_dir``,
resolved the same way. Snapshot retention: ``[backup].keep_last`` (default 14).
Inbox (where downloaded statement files are dropped): ``--inbox-dir`` flag > ``PF_INBOX_DIR``
env var > ``[paths].inbox_dir``, resolved the same way.
Documents (statement PDFs and other account documents kept as the institution's record; never
imported): ``--documents-dir`` flag > ``PF_DOCUMENTS_DIR`` env var > ``[paths].documents_dir``,
resolved the same way.
Playbooks (the owner's private per-institution retrieval notes, outside this repository):
``--playbooks-dir`` flag > ``PF_PLAYBOOKS_DIR`` env var > ``[paths].playbooks_dir``, resolved
the same way.
Rules file (the owner's private categorization rules, outside this repository): ``--rules-file``
flag > ``PF_RULES_FILE`` env var > ``[paths].rules_file``, resolved the same way.
CSV mapping profiles (the owner's private per-institution CSV layouts, outside this repository):
``--profiles-file`` flag > ``PF_PROFILES_FILE`` env var > ``[paths].profiles_file``, resolved the
same way.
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


class NoDocumentsDir(ConfigError):
    """Nothing configured a documents directory. Each front door words its own hint."""


class NoPlaybooksDir(ConfigError):
    """Nothing configured a playbooks directory. Each front door words its own hint."""


class NoRulesFile(ConfigError):
    """Nothing configured a rules file. Each front door words its own hint."""


class NoProfilesFile(ConfigError):
    """Nothing configured a CSV profiles file. Each front door words its own hint."""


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


def _resolve_dir(arg: str | None, env_var: str, key: str, missing: type[ConfigError],
                 what: str, config_arg: str | None) -> Path:
    """A path setting: flag > env var > ``[paths].<key>`` (relative to the config dir)."""
    if arg:
        return Path(arg)
    env_dir = os.environ.get(env_var)
    if env_dir:
        return Path(env_dir)
    path, _ = resolve_config_path(config_arg)
    paths = load_config(config_arg).get("paths", {})
    if not isinstance(paths, dict):
        raise ConfigError(f"[paths] in {path} must be a table")
    value = paths.get(key)
    if value is None or value == "":
        raise missing(f"no {what} configured ([paths].{key} in {path})")
    if not isinstance(value, str):
        raise ConfigError(f"[paths].{key} in {path} must be a string")
    value = Path(value)
    if not value.is_absolute():
        value = path.resolve().parent / value
    return value


def resolve_backup_dir(backup_arg: str | None = None, config_arg: str | None = None) -> Path:
    """The snapshot directory: flag > ``PF_BACKUP_DIR`` > ``[paths].backup_dir``."""
    return _resolve_dir(backup_arg, "PF_BACKUP_DIR", "backup_dir", NoBackupDir,
                        "backup directory", config_arg)


def resolve_inbox_dir(inbox_arg: str | None = None, config_arg: str | None = None) -> Path:
    """The statement inbox: flag > ``PF_INBOX_DIR`` > ``[paths].inbox_dir``."""
    return _resolve_dir(inbox_arg, "PF_INBOX_DIR", "inbox_dir", NoInboxDir,
                        "inbox directory", config_arg)


def resolve_documents_dir(documents_arg: str | None = None,
                          config_arg: str | None = None) -> Path:
    """Statement PDFs and other account documents: flag > ``PF_DOCUMENTS_DIR`` >
    ``[paths].documents_dir``.

    Unlike its siblings, the not-configured error names all three sources itself: no command
    consumes this directory, so there is no front door to word the hint.
    """
    try:
        return _resolve_dir(documents_arg, "PF_DOCUMENTS_DIR", "documents_dir", NoDocumentsDir,
                            "documents directory", config_arg)
    except NoDocumentsDir as exc:
        path, _ = resolve_config_path(config_arg)
        raise NoDocumentsDir(
            "no documents directory configured (pass --documents-dir, set PF_DOCUMENTS_DIR, "
            f"or set [paths].documents_dir in {path})"
        ) from exc


def resolve_playbooks_dir(playbooks_arg: str | None = None,
                          config_arg: str | None = None) -> Path:
    """The private playbooks directory: flag > ``PF_PLAYBOOKS_DIR`` > ``[paths].playbooks_dir``."""
    return _resolve_dir(playbooks_arg, "PF_PLAYBOOKS_DIR", "playbooks_dir", NoPlaybooksDir,
                        "playbooks directory", config_arg)


def resolve_rules_file(rules_arg: str | None = None, config_arg: str | None = None) -> Path:
    """The private categorization rules file: flag > ``PF_RULES_FILE`` > ``[paths].rules_file``."""
    return _resolve_dir(rules_arg, "PF_RULES_FILE", "rules_file", NoRulesFile, "rules file",
                        config_arg)


def resolve_profiles_file(profiles_arg: str | None = None,
                          config_arg: str | None = None) -> Path:
    """The private CSV mapping profiles file: flag > ``PF_PROFILES_FILE`` >
    ``[paths].profiles_file``."""
    return _resolve_dir(profiles_arg, "PF_PROFILES_FILE", "profiles_file", NoProfilesFile,
                        "CSV profiles file", config_arg)


def resolve_paths(db_arg: str | None = None, backup_arg: str | None = None,
                  inbox_arg: str | None = None, playbooks_arg: str | None = None,
                  config_arg: str | None = None, rules_arg: str | None = None,
                  documents_arg: str | None = None) -> dict[str, dict]:
    """Where everything lives, for ``pf paths`` and the MCP ``paths`` tool.

    ``{name: {"path": <absolute path or None when not configured>, "exists": bool}}`` for
    ``db``, ``inbox_dir``, ``documents_dir``, ``backup_dir``, ``playbooks_dir`` and
    ``rules_file``. Opens no
    database and reads nothing but the config file; the key file is deliberately not listed. A
    malformed config raises :class:`ConfigError`.
    """
    resolvers = (
        ("db", NoDatabasePath, lambda: resolve_db_path(db_arg, config_arg)),
        ("inbox_dir", NoInboxDir, lambda: resolve_inbox_dir(inbox_arg, config_arg)),
        ("documents_dir", NoDocumentsDir,
         lambda: resolve_documents_dir(documents_arg, config_arg)),
        ("backup_dir", NoBackupDir, lambda: resolve_backup_dir(backup_arg, config_arg)),
        ("playbooks_dir", NoPlaybooksDir,
         lambda: resolve_playbooks_dir(playbooks_arg, config_arg)),
        ("rules_file", NoRulesFile, lambda: resolve_rules_file(rules_arg, config_arg)),
    )
    report = {}
    for name, missing, resolve in resolvers:
        try:
            path = resolve().absolute()
        except missing:
            report[name] = {"path": None, "exists": False}
        else:
            report[name] = {"path": str(path), "exists": path.exists()}
    return report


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


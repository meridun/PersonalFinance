"""Config + database path resolution precedence."""

from pathlib import Path

import pytest

from personalfinance import config


def _write_config(path: Path, data_dir: Path) -> Path:
    path.write_text(f"[paths]\ndata_dir = '{data_dir}'\n", encoding="utf-8")
    return path


def test_db_flag_beats_env_and_config(tmp_path, monkeypatch):
    monkeypatch.setenv("PF_DB", str(tmp_path / "env.db"))
    cfg = _write_config(tmp_path / "c.toml", tmp_path / "cfgdata")
    got = config.resolve_db_path(str(tmp_path / "flag.db"), str(cfg))
    assert got == tmp_path / "flag.db"


def test_env_beats_config(tmp_path, monkeypatch):
    monkeypatch.setenv("PF_DB", str(tmp_path / "env.db"))
    cfg = _write_config(tmp_path / "c.toml", tmp_path / "cfgdata")
    assert config.resolve_db_path(None, str(cfg)) == tmp_path / "env.db"


def test_config_data_dir_used_last(tmp_path):
    cfg = _write_config(tmp_path / "c.toml", tmp_path / "cfgdata")
    assert config.resolve_db_path(None, str(cfg)) == tmp_path / "cfgdata" / "personalfinance.db"


def test_config_path_flag_beats_env_beats_cwd(tmp_path, monkeypatch):
    _write_config(tmp_path / "config.toml", tmp_path / "cwd")  # ./config.toml (cwd = tmp_path)
    env_cfg = _write_config(tmp_path / "env.toml", tmp_path / "envcfg")
    flag_cfg = _write_config(tmp_path / "flag.toml", tmp_path / "flagcfg")

    assert config.resolve_db_path() == tmp_path / "cwd" / "personalfinance.db"
    monkeypatch.setenv("PF_CONFIG", str(env_cfg))
    assert config.resolve_db_path() == tmp_path / "envcfg" / "personalfinance.db"
    assert config.resolve_db_path(None, str(flag_cfg)) == tmp_path / "flagcfg" / "personalfinance.db"


def test_nothing_configured_raises(tmp_path):
    with pytest.raises(config.NoDatabasePath, match="data_dir"):
        config.resolve_db_path()


# --- backup directory and retention ---------------------------------------------------

def _write_backup_config(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    return path


def test_backup_dir_flag_beats_env_beats_config(tmp_path, monkeypatch):
    cfg = _write_backup_config(tmp_path / "c.toml",
                               f"[paths]\nbackup_dir = '{tmp_path / 'cfgbk'}'\n")
    assert config.resolve_backup_dir(None, str(cfg)) == tmp_path / "cfgbk"
    monkeypatch.setenv("PF_BACKUP_DIR", str(tmp_path / "envbk"))
    assert config.resolve_backup_dir(None, str(cfg)) == tmp_path / "envbk"
    assert config.resolve_backup_dir(str(tmp_path / "flagbk"), str(cfg)) == tmp_path / "flagbk"


def test_relative_backup_dir_resolves_against_config_dir(tmp_path):
    cfgdir = tmp_path / "cfg"
    cfgdir.mkdir()
    cfg = _write_backup_config(cfgdir / "c.toml", "[paths]\nbackup_dir = 'snaps'\n")
    assert config.resolve_backup_dir(None, str(cfg)) == cfgdir / "snaps"


@pytest.mark.parametrize("body", ["", "[paths]\n", "[paths]\nbackup_dir = ''\n"])
def test_no_backup_dir_raises(tmp_path, body):
    cfg = _write_backup_config(tmp_path / "c.toml", body)
    with pytest.raises(config.NoBackupDir, match="backup_dir"):
        config.resolve_backup_dir(None, str(cfg))
    assert issubclass(config.NoBackupDir, config.ConfigError)


@pytest.mark.parametrize("body", ["[paths]\nbackup_dir = 5\n", "paths = 'x'\n",
                                  "[paths]\nbackup_dir = ['a']\n"])
def test_backup_dir_wrong_type_rejected(tmp_path, body):
    cfg = _write_backup_config(tmp_path / "c.toml", body)
    with pytest.raises(config.ConfigError) as info:
        config.resolve_backup_dir(None, str(cfg))
    assert not isinstance(info.value, config.NoBackupDir)


def test_keep_last_default_and_configured(tmp_path):
    assert config.resolve_keep_last() == 14
    cfg = _write_backup_config(tmp_path / "c.toml", "[backup]\nkeep_last = 3\n")
    assert config.resolve_keep_last(str(cfg)) == 3


@pytest.mark.parametrize("value", ["0", "-1", "true", "'5'", "2.5"])
def test_keep_last_validated(tmp_path, value):
    cfg = _write_backup_config(tmp_path / "c.toml", f"[backup]\nkeep_last = {value}\n")
    with pytest.raises(config.ConfigError, match="keep_last"):
        config.resolve_keep_last(str(cfg))


def test_backup_section_must_be_table(tmp_path):
    cfg = _write_backup_config(tmp_path / "c.toml", "backup = 3\n")
    with pytest.raises(config.ConfigError, match=r"\[backup\]"):
        config.resolve_keep_last(str(cfg))


# --- inbox directory ------------------------------------------------------------------

def test_inbox_dir_flag_beats_env_beats_config(tmp_path, monkeypatch):
    cfg = _write_backup_config(tmp_path / "c.toml",
                               f"[paths]\ninbox_dir = '{tmp_path / 'cfgin'}'\n")
    assert config.resolve_inbox_dir(None, str(cfg)) == tmp_path / "cfgin"
    monkeypatch.setenv("PF_INBOX_DIR", str(tmp_path / "envin"))
    assert config.resolve_inbox_dir(None, str(cfg)) == tmp_path / "envin"
    assert config.resolve_inbox_dir(str(tmp_path / "flagin"), str(cfg)) == tmp_path / "flagin"


def test_relative_inbox_dir_resolves_against_config_dir(tmp_path):
    cfgdir = tmp_path / "cfg"
    cfgdir.mkdir()
    cfg = _write_backup_config(cfgdir / "c.toml", "[paths]\ninbox_dir = 'drop'\n")
    assert config.resolve_inbox_dir(None, str(cfg)) == cfgdir / "drop"


@pytest.mark.parametrize("body", ["", "[paths]\n", "[paths]\ninbox_dir = ''\n"])
def test_no_inbox_dir_raises(tmp_path, body):
    cfg = _write_backup_config(tmp_path / "c.toml", body)
    with pytest.raises(config.NoInboxDir, match="inbox_dir"):
        config.resolve_inbox_dir(None, str(cfg))
    assert issubclass(config.NoInboxDir, config.ConfigError)


@pytest.mark.parametrize("body", ["[paths]\ninbox_dir = 5\n", "paths = 'x'\n"])
def test_inbox_dir_wrong_type_rejected(tmp_path, body):
    cfg = _write_backup_config(tmp_path / "c.toml", body)
    with pytest.raises(config.ConfigError) as info:
        config.resolve_inbox_dir(None, str(cfg))
    assert not isinstance(info.value, config.NoInboxDir)

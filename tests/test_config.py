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

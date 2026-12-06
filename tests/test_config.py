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
    flag_db = tmp_path / "flagcfg" / "personalfinance.db"
    assert config.resolve_db_path(None, str(flag_cfg)) == flag_db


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


# --- documents directory --------------------------------------------------------------

def test_documents_dir_flag_beats_env_beats_config(tmp_path, monkeypatch):
    cfg = _write_backup_config(tmp_path / "c.toml",
                               f"[paths]\ndocuments_dir = '{tmp_path / 'cfgdoc'}'\n")
    assert config.resolve_documents_dir(None, str(cfg)) == tmp_path / "cfgdoc"
    monkeypatch.setenv("PF_DOCUMENTS_DIR", str(tmp_path / "envdoc"))
    assert config.resolve_documents_dir(None, str(cfg)) == tmp_path / "envdoc"
    assert config.resolve_documents_dir(str(tmp_path / "flagdoc"), str(cfg)) == \
        tmp_path / "flagdoc"


def test_relative_documents_dir_resolves_against_config_dir(tmp_path):
    cfgdir = tmp_path / "cfg"
    cfgdir.mkdir()
    cfg = _write_backup_config(cfgdir / "c.toml", "[paths]\ndocuments_dir = 'docs'\n")
    assert config.resolve_documents_dir(None, str(cfg)) == cfgdir / "docs"


@pytest.mark.parametrize("body", ["", "[paths]\n", "[paths]\ndocuments_dir = ''\n"])
def test_no_documents_dir_raises(tmp_path, body):
    cfg = _write_backup_config(tmp_path / "c.toml", body)
    with pytest.raises(config.NoDocumentsDir) as info:
        config.resolve_documents_dir(None, str(cfg))
    msg = str(info.value)
    assert "[paths].documents_dir" in msg and "PF_DOCUMENTS_DIR" in msg
    assert "--documents-dir" in msg
    assert issubclass(config.NoDocumentsDir, config.ConfigError)


@pytest.mark.parametrize("body", ["[paths]\ndocuments_dir = 5\n", "paths = 'x'\n",
                                  "[paths]\ndocuments_dir = ['a']\n"])
def test_documents_dir_wrong_type_rejected(tmp_path, body):
    cfg = _write_backup_config(tmp_path / "c.toml", body)
    with pytest.raises(config.ConfigError) as info:
        config.resolve_documents_dir(None, str(cfg))
    assert not isinstance(info.value, config.NoDocumentsDir)


# --- playbooks directory --------------------------------------------------------------

def test_playbooks_dir_flag_beats_env_beats_config(tmp_path, monkeypatch):
    cfg = _write_backup_config(tmp_path / "c.toml",
                               f"[paths]\nplaybooks_dir = '{tmp_path / 'cfgpb'}'\n")
    assert config.resolve_playbooks_dir(None, str(cfg)) == tmp_path / "cfgpb"
    monkeypatch.setenv("PF_PLAYBOOKS_DIR", str(tmp_path / "envpb"))
    assert config.resolve_playbooks_dir(None, str(cfg)) == tmp_path / "envpb"
    assert config.resolve_playbooks_dir(str(tmp_path / "flagpb"), str(cfg)) == tmp_path / "flagpb"


def test_relative_playbooks_dir_resolves_against_config_dir(tmp_path):
    cfgdir = tmp_path / "cfg"
    cfgdir.mkdir()
    cfg = _write_backup_config(cfgdir / "c.toml", "[paths]\nplaybooks_dir = 'notes'\n")
    assert config.resolve_playbooks_dir(None, str(cfg)) == cfgdir / "notes"


@pytest.mark.parametrize("body", ["", "[paths]\n", "[paths]\nplaybooks_dir = ''\n"])
def test_no_playbooks_dir_raises(tmp_path, body):
    cfg = _write_backup_config(tmp_path / "c.toml", body)
    with pytest.raises(config.NoPlaybooksDir, match="playbooks_dir"):
        config.resolve_playbooks_dir(None, str(cfg))
    assert issubclass(config.NoPlaybooksDir, config.ConfigError)


@pytest.mark.parametrize("body", ["[paths]\nplaybooks_dir = 5\n", "paths = 'x'\n",
                                  "[paths]\nplaybooks_dir = ['a']\n"])
def test_playbooks_dir_wrong_type_rejected(tmp_path, body):
    cfg = _write_backup_config(tmp_path / "c.toml", body)
    with pytest.raises(config.ConfigError) as info:
        config.resolve_playbooks_dir(None, str(cfg))
    assert not isinstance(info.value, config.NoPlaybooksDir)


# --- CSV mapping profiles file ----------------------------------------------------------

def test_profiles_file_flag_beats_env_beats_config(tmp_path, monkeypatch):
    cfg = _write_backup_config(tmp_path / "c.toml",
                               f"[paths]\nprofiles_file = '{tmp_path / 'cfg.toml'}'\n")
    assert config.resolve_profiles_file(None, str(cfg)) == tmp_path / "cfg.toml"
    monkeypatch.setenv("PF_PROFILES_FILE", str(tmp_path / "env.toml"))
    assert config.resolve_profiles_file(None, str(cfg)) == tmp_path / "env.toml"
    assert config.resolve_profiles_file(str(tmp_path / "flag.toml"), str(cfg)) == (
        tmp_path / "flag.toml")


def test_relative_profiles_file_resolves_against_config_dir(tmp_path):
    cfgdir = tmp_path / "cfg"
    cfgdir.mkdir()
    cfg = _write_backup_config(cfgdir / "c.toml", "[paths]\nprofiles_file = 'p.toml'\n")
    assert config.resolve_profiles_file(None, str(cfg)) == cfgdir / "p.toml"


@pytest.mark.parametrize("body", ["", "[paths]\n", "[paths]\nprofiles_file = ''\n"])
def test_no_profiles_file_raises(tmp_path, body):
    cfg = _write_backup_config(tmp_path / "c.toml", body)
    with pytest.raises(config.NoProfilesFile, match="profiles_file"):
        config.resolve_profiles_file(None, str(cfg))
    assert issubclass(config.NoProfilesFile, config.ConfigError)


# --- resolve_paths --------------------------------------------------------------------

def test_resolve_paths_nothing_configured():
    assert config.resolve_paths() == {
        name: {"path": None, "exists": False}
        for name in ("db", "inbox_dir", "documents_dir", "backup_dir", "playbooks_dir",
                     "rules_file")
    }
    assert list(config.resolve_paths()) == ["db", "inbox_dir", "documents_dir", "backup_dir",
                                            "playbooks_dir", "rules_file"]


def test_resolve_paths_absolute_and_existence(tmp_path):
    (tmp_path / "inbox").mkdir()
    cfg = _write_backup_config(
        tmp_path / "c.toml",
        "[paths]\ndata_dir = 'data'\ninbox_dir = 'inbox'\nbackup_dir = 'bk'\n"
        "rules_file = 'rules.toml'\ndocuments_dir = 'documents'\n",
    )
    (tmp_path / "rules.toml").write_text("", encoding="utf-8")
    got = config.resolve_paths(None, None, None, "pb", str(cfg))
    assert got == {
        "db": {"path": str(tmp_path / "data" / "personalfinance.db"), "exists": False},
        "inbox_dir": {"path": str(tmp_path / "inbox"), "exists": True},
        "documents_dir": {"path": str(tmp_path / "documents"), "exists": False},
        "backup_dir": {"path": str(tmp_path / "bk"), "exists": False},
        # A relative flag resolves against the current directory (tmp_path here).
        "playbooks_dir": {"path": str(tmp_path / "pb"), "exists": False},
        "rules_file": {"path": str(tmp_path / "rules.toml"), "exists": True},
    }


def test_resolve_paths_documents_arg_keyword(tmp_path):
    (tmp_path / "kept").mkdir()
    got = config.resolve_paths(documents_arg=str(tmp_path / "kept"))
    assert got["documents_dir"] == {"path": str(tmp_path / "kept"), "exists": True}


def test_resolve_paths_malformed_config_raises(tmp_path):
    cfg = _write_backup_config(tmp_path / "c.toml", "[paths\n")
    with pytest.raises(config.ConfigError, match="malformed"):
        config.resolve_paths(config_arg=str(cfg))

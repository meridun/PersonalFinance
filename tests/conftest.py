"""Shared test fixtures.

Every test runs with ``PF_DB`` / ``PF_CONFIG`` / ``PF_BACKUP_DIR`` unset and the working
directory set to a
fresh temp dir, so neither the developer's environment nor a real ``./config.toml`` can
leak into resolution - and no test can touch a real database.
"""

from __future__ import annotations

import pytest

from personalfinance import db


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    monkeypatch.delenv("PF_DB", raising=False)
    monkeypatch.delenv("PF_CONFIG", raising=False)
    monkeypatch.delenv("PF_BACKUP_DIR", raising=False)
    monkeypatch.chdir(tmp_path)


@pytest.fixture()
def db_path(tmp_path):
    return tmp_path / "pf.db"


@pytest.fixture()
def conn(db_path):
    """A connection to a freshly migrated scratch database."""
    conn = db.connect(db_path)
    db.migrate(conn)
    yield conn
    conn.close()

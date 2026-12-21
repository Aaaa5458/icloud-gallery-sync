from __future__ import annotations

import sqlite3

import pytest

from igsync.errors import StateError
from igsync.state import State

V1_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE local_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    size INTEGER NOT NULL,
    mtime_ns INTEGER,
    sha256 TEXT,
    md5 TEXT,
    sha1 TEXT,
    media_type TEXT,
    state TEXT NOT NULL DEFAULT 'present',
    origin TEXT,
    synced_sha256 TEXT,
    upload_state TEXT,
    upload_attempts INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT,
    last_error TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE remote_assets (
    asset_id TEXT PRIMARY KEY,
    master_id TEXT,
    filename TEXT,
    media_type TEXT,
    is_live INTEGER NOT NULL DEFAULT 0,
    size INTEGER,
    fingerprint TEXT,
    asset_date TEXT,
    added_date TEXT,
    present INTEGER NOT NULL DEFAULT 1,
    first_seen TEXT NOT NULL,
    last_seen TEXT
);
CREATE TABLE remote_resources (
    asset_id TEXT NOT NULL,
    role TEXT NOT NULL,
    resource_key TEXT NOT NULL,
    filename TEXT,
    size INTEGER,
    fingerprint TEXT,
    media_type TEXT,
    PRIMARY KEY (asset_id, role)
);
CREATE TABLE links (
    local_file_id INTEGER NOT NULL,
    asset_id TEXT NOT NULL,
    role TEXT NOT NULL,
    relation TEXT NOT NULL,
    linked_sha256 TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (local_file_id, asset_id, role)
);
"""


def _make_v1(path, *, user_version=1):
    conn = sqlite3.connect(path)
    conn.executescript(V1_SCHEMA)
    conn.execute(
        """
        INSERT INTO local_files
            (path, size, mtime_ns, sha256, md5, sha1, media_type, state, origin,
             synced_sha256, first_seen, last_seen, updated_at)
        VALUES ('/tmp/IMG_0001.JPG', 12, 100, 'aa', 'bb', 'cc', 'image',
                'present', 'discovered', 'aa', 't0', 't0', 't0')
        """
    )
    conn.execute("INSERT INTO links VALUES (1, 'ASSET-1', 'primary', 'uploaded', 'aa', 't0')")
    conn.execute(f"PRAGMA user_version = {user_version}")
    conn.commit()
    conn.close()


def test_state_migrates_v1_database_preserving_data(tmp_path):
    db = tmp_path / "state.sqlite3"
    _make_v1(db)

    with State(db) as state:
        row = state.get_local_by_path("/tmp/IMG_0001.JPG")
        assert row is not None
        assert row.id == 1 and row.sha256 == "aa" and row.synced_sha256 == "aa"
        assert row.dev is None and row.ino is None
        assert row.upload_started_at is None
        assert len(state.links_for_local(1)) == 1
        assert state.conn.execute("PRAGMA user_version").fetchone()[0] == 2
        cols = {
            r[1] for r in state.conn.execute("PRAGMA table_info(local_files)")
        }
        assert {"dev", "ino", "upload_started_at"} <= cols
        assert state.counts()["links"] == 1

    backup = tmp_path / "state.sqlite3.bak-v1"
    assert backup.is_file()
    backup_conn = sqlite3.connect(backup)
    assert backup_conn.execute("PRAGMA user_version").fetchone()[0] == 1
    assert backup_conn.execute("SELECT COUNT(*) FROM local_files").fetchone()[0] == 1
    backup_conn.close()


def test_failed_migration_rolls_back_and_keeps_backup(tmp_path, monkeypatch):
    db = tmp_path / "state.sqlite3"
    _make_v1(db)
    from igsync import state as state_module

    def broken(conn):
        conn.execute("ALTER TABLE local_files ADD COLUMN should_not_exist INTEGER")
        raise RuntimeError("boom")

    monkeypatch.setitem(state_module.MIGRATIONS, 2, broken)
    with pytest.raises(StateError, match="迁移到 v2 失败"):
        State(db)

    check = sqlite3.connect(db)
    assert check.execute("PRAGMA user_version").fetchone()[0] == 1
    cols = {r[1] for r in check.execute("PRAGMA table_info(local_files)")}
    assert "should_not_exist" not in cols
    assert "dev" not in cols
    assert check.execute("SELECT COUNT(*) FROM local_files").fetchone()[0] == 1
    check.close()
    assert (tmp_path / "state.sqlite3.bak-v1").is_file()


def test_state_rejects_newer_schema_version(tmp_path):
    db = tmp_path / "state.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE local_files (id INTEGER PRIMARY KEY)")
    conn.execute("PRAGMA user_version = 99")
    conn.commit()
    conn.close()
    with pytest.raises(StateError, match="高于当前程序支持"):
        State(db)


def test_readonly_state_reads_v1_database_without_migrating(tmp_path):
    db = tmp_path / "state.sqlite3"
    _make_v1(db)
    with State(db, readonly=True) as state:
        rows = state.list_present_local()
        assert len(rows) == 1
        assert rows[0].path == "/tmp/IMG_0001.JPG"
        assert rows[0].dev is None
    check = sqlite3.connect(db)
    assert check.execute("PRAGMA user_version").fetchone()[0] == 1
    check.close()

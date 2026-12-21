"""SQLite state store for the sync engine.

The state is the source of truth for three relationships:

* which local files exist and what their content hashes are;
* which iCloud assets and resources are known;
* which local files already represent a remote asset/resource.

Links are deliberately kept when a local file disappears or a remote asset is
tombstoned. That is what stops a deleted photo from being uploaded again on the
next scan.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .errors import StateError
from .hashing import FileHashes
from .models import RemoteAsset, RemoteResource

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS local_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    size INTEGER NOT NULL,
    mtime_ns INTEGER,
    dev INTEGER,
    ino INTEGER,
    sha256 TEXT,
    md5 TEXT,
    sha1 TEXT,
    media_type TEXT,
    state TEXT NOT NULL DEFAULT 'present',
    origin TEXT,
    synced_sha256 TEXT,
    upload_state TEXT,
    upload_started_at TEXT,
    upload_attempts INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT,
    last_error TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_local_sha ON local_files(sha256);
CREATE INDEX IF NOT EXISTS idx_local_synced_sha ON local_files(synced_sha256);
CREATE INDEX IF NOT EXISTS idx_local_state ON local_files(state);
CREATE INDEX IF NOT EXISTS idx_local_dev_ino ON local_files(dev, ino);

CREATE TABLE IF NOT EXISTS remote_assets (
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
CREATE INDEX IF NOT EXISTS idx_remote_master ON remote_assets(master_id);
CREATE INDEX IF NOT EXISTS idx_remote_present ON remote_assets(present);
CREATE INDEX IF NOT EXISTS idx_remote_asset_name_size
    ON remote_assets(filename COLLATE NOCASE, size);

CREATE TABLE IF NOT EXISTS remote_resources (
    asset_id TEXT NOT NULL,
    role TEXT NOT NULL,
    resource_key TEXT NOT NULL,
    filename TEXT,
    size INTEGER,
    fingerprint TEXT,
    media_type TEXT,
    PRIMARY KEY (asset_id, role),
    FOREIGN KEY (asset_id) REFERENCES remote_assets(asset_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_remote_resource_fp ON remote_resources(fingerprint);
CREATE INDEX IF NOT EXISTS idx_remote_resource_name_size
    ON remote_resources(filename COLLATE NOCASE, size);

CREATE TABLE IF NOT EXISTS links (
    local_file_id INTEGER NOT NULL,
    asset_id TEXT NOT NULL,
    role TEXT NOT NULL,
    relation TEXT NOT NULL,
    linked_sha256 TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (local_file_id, asset_id, role),
    FOREIGN KEY (local_file_id) REFERENCES local_files(id) ON DELETE CASCADE,
    FOREIGN KEY (asset_id) REFERENCES remote_assets(asset_id)
);
CREATE INDEX IF NOT EXISTS idx_links_asset_role ON links(asset_id, role);
CREATE INDEX IF NOT EXISTS idx_links_local ON links(local_file_id);
"""


def _migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
    """v1 → v2：记录文件身份 (dev, ino) 与上传意图时间。

    SQLite 的 ADD COLUMN 是常数时间元数据操作；用 PRAGMA table_info
    检查列是否存在，保证重复执行或手工修复过的库也能迁移。
    """

    columns = {row[1] for row in conn.execute("PRAGMA table_info(local_files)")}
    additions = (
        ("dev", "INTEGER"),
        ("ino", "INTEGER"),
        ("upload_started_at", "TEXT"),
    )
    for name, decl in additions:
        if name not in columns:
            conn.execute(f"ALTER TABLE local_files ADD COLUMN {name} {decl}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_local_dev_ino ON local_files(dev, ino)"
    )


# 目标版本号 -> 迁移函数（从 version-1 升级到 version）
MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {
    2: _migrate_v1_to_v2,
}


@dataclass
class LocalFile:
    id: int
    path: str
    size: int
    mtime_ns: int | None
    sha256: str | None
    md5: str | None
    sha1: str | None
    media_type: str | None
    state: str
    origin: str | None
    synced_sha256: str | None
    upload_state: str | None
    upload_attempts: int
    next_retry_at: str | None
    last_error: str | None
    first_seen: str
    last_seen: str | None
    updated_at: str
    hashes: FileHashes | None = None
    dev: int | None = None
    ino: int | None = None
    upload_started_at: str | None = None

    def content_hashes(self) -> FileHashes | None:
        if self.hashes is not None:
            return self.hashes
        if self.sha256 and self.md5 and self.sha1:
            return FileHashes(sha256=self.sha256, md5=self.md5, sha1=self.sha1)
        return None


@dataclass
class LocalLink:
    local_file_id: int
    asset_id: str
    role: str
    relation: str
    linked_sha256: str | None
    created_at: str


@dataclass
class PendingRemoteResource:
    asset_id: str
    role: str
    resource_key: str
    filename: str
    size: int | None
    fingerprint: str | None
    media_type: str
    asset_filename: str
    asset_media_type: str
    asset_is_live: bool
    asset_date: str | None
    added_date: str | None


def _utc_iso(value: datetime | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


class State:
    def __init__(
        self, path: str | os.PathLike[str], *, readonly: bool = False
    ) -> None:
        self.path = Path(path)
        self.readonly = readonly
        if readonly:
            # 只读视图：绝不做 WAL / 建表 / user_version 等写操作。
            # 同步或预览任务持有写事务时，网页端的状态轮询与云端清单读取
            # 若还执行 PRAGMA journal_mode=WAL 会被写锁阻塞，表现为「正在读取
            # 云端清单…」一直转、进度条不刷新。WAL 模式下只读连接能读到已提交
            # 的最新数据，且与后台写事务并发不冲突。
            self.conn = sqlite3.connect(
                f"file:{quote(str(self.path))}?mode=ro", uri=True, timeout=10
            )
            self.conn.row_factory = sqlite3.Row
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        try:
            self._init_schema()
        except Exception:
            self.conn.close()
            raise
        self.conn.commit()
        # 状态库含文件哈希与资产清单，必须 owner-only（WAL 附属文件一并收）
        from .security import harden_file

        for suffix in ("", "-wal", "-shm", "-journal"):
            harden_file(str(self.path) + suffix)

    def _init_schema(self) -> None:
        """新建库或按版本逐级迁移；迁移前保留一份只读快照。"""

        conn = self.conn
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        has_tables = (
            conn.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type = 'table' AND name = 'local_files'"
            ).fetchone()
            is not None
        )
        if not has_tables:
            conn.executescript(SCHEMA)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            return
        if version == 0:
            # 历史遗留库：建表时还没写 user_version，按 v1 处理。
            version = 1
        if version > SCHEMA_VERSION:
            raise StateError(
                f"状态库版本 {version} 高于当前程序支持的 {SCHEMA_VERSION}，"
                "请升级 igsync 后再打开，避免损坏数据"
            )
        if version < SCHEMA_VERSION:
            backup = self._backup_before_migration(version)
            for target in range(version + 1, SCHEMA_VERSION + 1):
                migrate = MIGRATIONS.get(target)
                if migrate is None:
                    raise StateError(f"缺少状态库迁移步骤：v{target - 1} → v{target}")
                conn.commit()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    migrate(conn)
                    conn.execute(f"PRAGMA user_version = {target}")
                    conn.commit()
                except Exception as exc:
                    conn.rollback()
                    raise StateError(
                        f"状态库迁移到 v{target} 失败，已回滚"
                        f"（备份：{backup or '未生成'}）：{exc}"
                    ) from exc
        # 幂等补齐索引/缺失表，也让只读之外的新库结构保持一致。
        conn.executescript(SCHEMA)

    def _backup_before_migration(self, version: int) -> Path | None:
        target = self.path.with_name(f"{self.path.name}.bak-v{version}")
        try:
            if target.exists():
                target.unlink()
            self.conn.commit()
            self.conn.execute("VACUUM INTO ?", (str(target),))
            from .security import harden_file

            harden_file(str(target))
            return target
        except (OSError, sqlite3.Error) as exc:
            logger.warning("状态库迁移前备份失败，继续执行迁移：%s", exc)
            try:
                if target.exists():
                    target.unlink()
            except OSError:
                pass
            return None

    def close(self) -> None:
        try:
            if not self.readonly:
                self.conn.commit()
        finally:
            self.conn.close()

    def __enter__(self) -> State:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ---- metadata -----------------------------------------------------
    def meta_get(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return default if row is None else row["value"]

    def meta_set(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO meta(key, value) VALUES(?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def meta_unset(self, key: str) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM meta WHERE key = ?", (key,))

    # ---- local files --------------------------------------------------
    @staticmethod
    def _local_from_row(row: sqlite3.Row) -> LocalFile:
        keys = row.keys()

        def col(name: str) -> Any:
            # 只读连接可能打开尚未迁移的 v1 库；新列缺失时按 NULL 处理。
            return row[name] if name in keys else None

        hashes = None
        if row["sha256"] and row["md5"] and row["sha1"]:
            hashes = FileHashes(row["sha256"], row["md5"], row["sha1"])
        return LocalFile(
            id=row["id"],
            path=row["path"],
            size=row["size"],
            mtime_ns=row["mtime_ns"],
            sha256=row["sha256"],
            md5=row["md5"],
            sha1=row["sha1"],
            media_type=row["media_type"],
            state=row["state"],
            origin=row["origin"],
            synced_sha256=row["synced_sha256"],
            upload_state=row["upload_state"],
            upload_attempts=row["upload_attempts"],
            next_retry_at=row["next_retry_at"],
            last_error=row["last_error"],
            first_seen=row["first_seen"],
            last_seen=row["last_seen"],
            updated_at=row["updated_at"],
            hashes=hashes,
            dev=col("dev"),
            ino=col("ino"),
            upload_started_at=col("upload_started_at"),
        )

    def get_local(self, local_id: int) -> LocalFile | None:
        row = self.conn.execute("SELECT * FROM local_files WHERE id = ?", (local_id,)).fetchone()
        return None if row is None else self._local_from_row(row)

    def get_local_by_path(self, path: str) -> LocalFile | None:
        row = self.conn.execute(
            "SELECT * FROM local_files WHERE path = ?", (str(path),)
        ).fetchone()
        return None if row is None else self._local_from_row(row)

    def insert_local(
        self,
        *,
        path: str,
        size: int,
        mtime_ns: int | None,
        hashes: FileHashes,
        media_type: str | None,
        origin: str,
        now: str,
        dev: int | None = None,
        ino: int | None = None,
    ) -> int:
        with self.conn:
            cursor = self.conn.execute(
                """
                INSERT INTO local_files
                    (path, size, mtime_ns, dev, ino, sha256, md5, sha1, media_type,
                     state, origin, first_seen, last_seen, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'present', ?, ?, ?, ?)
                """,
                (
                    str(path),
                    size,
                    mtime_ns,
                    dev,
                    ino,
                    hashes.sha256,
                    hashes.md5,
                    hashes.sha1,
                    media_type,
                    origin,
                    now,
                    now,
                    now,
                ),
            )
            return int(cursor.lastrowid)

    def update_local_content(
        self,
        local_id: int,
        *,
        size: int,
        mtime_ns: int | None,
        hashes: FileHashes,
        media_type: str | None,
        now: str,
        dev: int | None = None,
        ino: int | None = None,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE local_files SET
                    size = ?, mtime_ns = ?, dev = COALESCE(?, dev), ino = COALESCE(?, ino),
                    sha256 = ?, md5 = ?, sha1 = ?,
                    media_type = ?, state = 'present', origin = COALESCE(origin, 'discovered'),
                    last_seen = ?, updated_at = ?,
                    upload_state = NULL, upload_attempts = 0,
                    upload_started_at = NULL,
                    next_retry_at = NULL, last_error = NULL
                WHERE id = ?
                """,
                (
                    size,
                    mtime_ns,
                    dev,
                    ino,
                    hashes.sha256,
                    hashes.md5,
                    hashes.sha1,
                    media_type,
                    now,
                    now,
                    local_id,
                ),
            )

    def touch_local(
        self,
        local_id: int,
        now: str,
        *,
        dev: int | None = None,
        ino: int | None = None,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE local_files SET
                    last_seen = ?, updated_at = ?,
                    dev = COALESCE(?, dev), ino = COALESCE(?, ino)
                WHERE id = ?
                """,
                (now, now, dev, ino, local_id),
            )

    def relocate_local(
        self,
        local_id: int,
        *,
        path: str,
        dev: int | None,
        ino: int | None,
        size: int,
        mtime_ns: int | None,
        now: str,
    ) -> None:
        """文件被重命名/移动：保留行 id、链接与同步状态，只换路径。"""

        with self.conn:
            self.conn.execute(
                """
                UPDATE local_files SET
                    path = ?, state = 'present', dev = ?, ino = ?,
                    size = ?, mtime_ns = ?, last_seen = ?, updated_at = ?
                WHERE id = ?
                """,
                (str(path), dev, ino, size, mtime_ns, now, now, local_id),
            )

    def mark_local_present(self, local_id: int, now: str) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE local_files SET state = 'present', last_seen = ?, updated_at = ?
                WHERE id = ?
                """,
                (now, now, local_id),
            )

    def mark_local_missing(self, local_id: int, now: str) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE local_files SET state = 'missing', updated_at = ?
                WHERE id = ?
                """,
                (now, local_id),
            )

    def set_local_synced(self, local_id: int, sha256: str, now: str) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE local_files SET
                    synced_sha256 = ?, upload_state = NULL, upload_attempts = 0,
                    upload_started_at = NULL, next_retry_at = NULL,
                    last_error = NULL, updated_at = ?
                WHERE id = ?
                """,
                (sha256, now, local_id),
            )

    def mark_upload_started(self, local_id: int, sha256: str, now: str) -> None:
        """上传调用前的意图日志：崩溃后据此恢复，避免重复上传。"""

        with self.conn:
            self.conn.execute(
                """
                UPDATE local_files SET
                    upload_state = 'uploading', upload_started_at = ?,
                    next_retry_at = NULL, last_error = NULL,
                    updated_at = ?
                WHERE id = ? AND sha256 = ?
                """,
                (now, now, local_id, sha256),
            )

    def mark_upload_pending(self, local_id: int, sha256: str, now: str) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE local_files SET
                    synced_sha256 = ?, upload_state = 'uploaded_pending',
                    upload_attempts = 0, upload_started_at = NULL,
                    next_retry_at = NULL, last_error = NULL, updated_at = ?
                WHERE id = ?
                """,
                (sha256, now, local_id),
            )

    def expire_stale_upload_pending(
        self, cutoff: str, now: str
    ) -> int:
        """待云端确认超过时限仍未认领：清掉已同步标记，回退为重新上传。"""

        with self.conn:
            cursor = self.conn.execute(
                """
                UPDATE local_files SET
                    synced_sha256 = NULL, upload_state = NULL,
                    upload_attempts = 0, upload_started_at = NULL,
                    next_retry_at = NULL, last_error = NULL, updated_at = ?
                WHERE state = 'present'
                  AND upload_state = 'uploaded_pending'
                  AND updated_at <= ?
                """,
                (now, cutoff),
            )
            return int(cursor.rowcount or 0)

    def count_upload_pending(self) -> int:
        row = self.conn.execute(
            """
            SELECT COUNT(*) AS n FROM local_files
            WHERE state = 'present' AND upload_state = 'uploaded_pending'
            """
        ).fetchone()
        return int(row["n"]) if row is not None else 0

    def record_upload_failure(
        self, local_id: int, *, error: str, now: str, retry_at: str | None
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE local_files SET
                    upload_state = 'failed',
                    upload_attempts = upload_attempts + 1,
                    upload_started_at = NULL,
                    last_error = ?, next_retry_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (error[:2000], retry_at, now, local_id),
            )

    def list_upload_intents(self) -> list[LocalFile]:
        """处于「上传中」或「已接受待云端索引」的本地行。"""

        rows = self.conn.execute(
            """
            SELECT * FROM local_files
            WHERE state = 'present' AND upload_state IN ('uploading', 'uploaded_pending')
            ORDER BY path
            """
        ).fetchall()
        return [self._local_from_row(row) for row in rows]

    def find_local_by_dev_ino(self, dev: int, ino: int) -> list[LocalFile]:
        """按文件系统身份查找历史行（用于识别重命名）。"""

        rows = self.conn.execute(
            """
            SELECT * FROM local_files
            WHERE dev = ? AND ino = ?
            ORDER BY updated_at DESC, id DESC
            """,
            (dev, ino),
        ).fetchall()
        return [self._local_from_row(row) for row in rows]

    def candidates_for_move_by_sha(self, sha256: str) -> list[LocalFile]:
        """复制后删除原件（inode 改变）时，按已同步内容找回可复用的旧行。"""

        rows = self.conn.execute(
            """
            SELECT * FROM local_files
            WHERE sha256 = ? AND synced_sha256 = ?
            ORDER BY updated_at DESC, id DESC
            """,
            (sha256, sha256),
        ).fetchall()
        return [self._local_from_row(row) for row in rows]

    def list_present_local(self) -> list[LocalFile]:
        rows = self.conn.execute(
            "SELECT * FROM local_files WHERE state = 'present' ORDER BY path"
        ).fetchall()
        return [self._local_from_row(row) for row in rows]

    def list_unsynced_local(self) -> list[LocalFile]:
        rows = self.conn.execute(
            """
            SELECT * FROM local_files
            WHERE state = 'present'
              AND sha256 IS NOT NULL
              AND (synced_sha256 IS NULL OR synced_sha256 != sha256)
            ORDER BY path
            """
        ).fetchall()
        return [self._local_from_row(row) for row in rows]

    def find_local_by_sha(
        self, sha256: str, *, exclude_id: int | None = None
    ) -> list[LocalFile]:
        if exclude_id is None:
            rows = self.conn.execute(
                "SELECT * FROM local_files WHERE sha256 = ? AND state = 'present'",
                (sha256,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT * FROM local_files
                WHERE sha256 = ? AND state = 'present' AND id != ?
                """,
                (sha256, exclude_id),
            ).fetchall()
        return [self._local_from_row(row) for row in rows]

    def find_synced_local_by_sha(
        self, sha256: str, *, exclude_id: int | None = None
    ) -> list[LocalFile]:
        if exclude_id is None:
            rows = self.conn.execute(
                """
                SELECT * FROM local_files
                WHERE sha256 = ? AND synced_sha256 = ? AND state = 'present'
                ORDER BY id
                """,
                (sha256, sha256),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT * FROM local_files
                WHERE sha256 = ? AND synced_sha256 = ? AND state = 'present' AND id != ?
                ORDER BY id
                """,
                (sha256, sha256, exclude_id),
            ).fetchall()
        return [self._local_from_row(row) for row in rows]

    # ---- remote assets/resources ---------------------------------------
    @staticmethod
    def _remote_from_row(row: sqlite3.Row, resources: Iterable[RemoteResource]) -> RemoteAsset:
        return RemoteAsset(
            asset_id=row["asset_id"],
            master_id=row["master_id"],
            filename=row["filename"] or "",
            media_type=row["media_type"] or "image",
            is_live_photo=bool(row["is_live"]),
            size=row["size"],
            asset_date=row["asset_date"],
            added_date=row["added_date"],
            fingerprint=row["fingerprint"],
            resources={resource.role: resource for resource in resources},
            present=bool(row["present"]),
        )

    def upsert_remote(self, asset: RemoteAsset, now: str) -> None:
        primary_fingerprint = asset.fingerprint
        if not primary_fingerprint and "primary" in asset.resources:
            primary_fingerprint = asset.resources["primary"].fingerprint
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO remote_assets
                    (asset_id, master_id, filename, media_type, is_live, size,
                     fingerprint, asset_date, added_date, present, first_seen, last_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(asset_id) DO UPDATE SET
                    master_id = COALESCE(excluded.master_id, remote_assets.master_id),
                    filename = COALESCE(NULLIF(excluded.filename, ''), remote_assets.filename),
                    media_type = COALESCE(NULLIF(excluded.media_type, ''), remote_assets.media_type),
                    is_live = excluded.is_live,
                    size = COALESCE(excluded.size, remote_assets.size),
                    fingerprint = COALESCE(excluded.fingerprint, remote_assets.fingerprint),
                    asset_date = COALESCE(excluded.asset_date, remote_assets.asset_date),
                    added_date = COALESCE(excluded.added_date, remote_assets.added_date),
                    present = 1,
                    last_seen = excluded.last_seen
                """,
                (
                    asset.asset_id,
                    asset.master_id,
                    asset.filename,
                    asset.media_type,
                    int(asset.is_live_photo),
                    asset.size,
                    primary_fingerprint,
                    _utc_iso(asset.asset_date),
                    _utc_iso(asset.added_date),
                    now,
                    now,
                ),
            )
            if asset.resources:
                self.conn.execute(
                    "DELETE FROM remote_resources WHERE asset_id = ?", (asset.asset_id,)
                )
                for resource in asset.resources.values():
                    self.conn.execute(
                        """
                        INSERT INTO remote_resources
                            (asset_id, role, resource_key, filename, size, fingerprint, media_type)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            asset.asset_id,
                            resource.role,
                            resource.key,
                            resource.filename,
                            resource.size,
                            resource.fingerprint,
                            resource.media_type,
                        ),
                    )

    def _resources_for_asset(self, asset_id: str) -> list[RemoteResource]:
        rows = self.conn.execute(
            "SELECT * FROM remote_resources WHERE asset_id = ? ORDER BY role",
            (asset_id,),
        ).fetchall()
        return [
            RemoteResource(
                role=row["role"],
                key=row["resource_key"],
                filename=row["filename"] or "",
                size=row["size"],
                fingerprint=row["fingerprint"],
                media_type=row["media_type"] or "image",
            )
            for row in rows
        ]

    def get_remote_asset(self, asset_id: str) -> RemoteAsset | None:
        row = self.conn.execute(
            "SELECT * FROM remote_assets WHERE asset_id = ?", (asset_id,)
        ).fetchone()
        if row is None:
            return None
        return self._remote_from_row(row, self._resources_for_asset(asset_id))

    def remote_assets_by_filename_size(
        self, filename: str, size: int
    ) -> list[RemoteAsset]:
        """Candidates for recovering an upload whose outcome was ambiguous."""

        rows = self.conn.execute(
            """
            SELECT * FROM remote_assets
            WHERE present = 1 AND filename = ? AND size = ?
            ORDER BY added_date, asset_id
            """,
            (filename, size),
        ).fetchall()
        return [
            self._remote_from_row(row, self._resources_for_asset(row["asset_id"]))
            for row in rows
        ]

    def remote_resources_by_filename_size(
        self, filename: str, size: int
    ) -> list[tuple[str, str, str | None, str | None]]:
        """按「文件名（忽略大小写）+ 字节数」查找 iCloud 中已存在的资源。

        真实 iCloud 的 resOriginalFingerprint 常是不透明串，不能直接和本地
        内容哈希比对；上传前用这条查询做保守去重，避免把 iCloud 里已有的
        照片重新上传一遍。资源表（含实况视频）与资产表都会查；同时带出
        已链接本地文件的内容哈希，用来排除同名同大小但内容不同的资产。
        """

        rows = self.conn.execute(
            """
            SELECT rr.asset_id, rr.role, rr.fingerprint,
                   (SELECT l.linked_sha256 FROM links l
                    WHERE l.asset_id = rr.asset_id AND l.role = rr.role
                    ORDER BY l.created_at DESC LIMIT 1) AS linked_sha256
            FROM remote_resources rr
            JOIN remote_assets ra ON ra.asset_id = rr.asset_id
            WHERE ra.present = 1
              AND rr.size = ?
              AND rr.filename IS NOT NULL
              AND rr.filename != ''
              AND rr.filename = ? COLLATE NOCASE
            UNION
            SELECT ra.asset_id, 'primary', ra.fingerprint,
                   (SELECT l.linked_sha256 FROM links l
                    WHERE l.asset_id = ra.asset_id AND l.role = 'primary'
                    ORDER BY l.created_at DESC LIMIT 1) AS linked_sha256
            FROM remote_assets ra
            WHERE ra.present = 1
              AND ra.size = ?
              AND ra.filename IS NOT NULL
              AND ra.filename != ''
              AND ra.filename = ? COLLATE NOCASE
              AND NOT EXISTS (
                  SELECT 1 FROM remote_resources rr2
                  WHERE rr2.asset_id = ra.asset_id AND rr2.role = 'primary'
              )
            """,
            (size, filename, size, filename),
        ).fetchall()
        return [
            (
                row["asset_id"],
                row["role"],
                row["fingerprint"],
                row["linked_sha256"],
            )
            for row in rows
        ]

    def all_linked_sha256(self) -> list[tuple[str, str, str]]:
        """已有链接记录里保存的本地内容哈希（用于远端匹配兜底）。"""

        rows = self.conn.execute(
            """
            SELECT l.asset_id, l.role, l.linked_sha256
            FROM links l
            JOIN remote_assets ra ON ra.asset_id = l.asset_id
            WHERE ra.present = 1
              AND l.linked_sha256 IS NOT NULL
              AND l.linked_sha256 != ''
            ORDER BY l.asset_id, l.role
            """
        ).fetchall()
        return [
            (row["asset_id"], row["role"], row["linked_sha256"]) for row in rows
        ]

    def list_remote_assets_page(
        self,
        *,
        offset: int = 0,
        limit: int = 40,
        media_type: str | None = None,
        query: str = "",
    ) -> tuple[int, list[dict[str, Any]]]:
        """iCloud 内容清单分页（供应用内「云端」页浏览）。

        直接读本地索引库，不发起网络请求；每条带 primary 资源的链接状态，
        供界面显示已下载 / 已上传 / 仅云端。
        """

        offset = max(0, int(offset))
        limit = max(1, min(100, int(limit)))
        where = ["ra.present = 1"]
        params: list[Any] = []
        if media_type in {"image", "video"}:
            where.append("ra.media_type = ?")
            params.append(media_type)
        q = (query or "").strip()
        if q:
            escaped = (
                q.replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            where.append("ra.filename LIKE ? ESCAPE '\\'")
            params.append(f"%{escaped}%")
        clause = " AND ".join(where)
        total_row = self.conn.execute(
            f"SELECT COUNT(*) AS n FROM remote_assets ra WHERE {clause}",
            params,
        ).fetchone()
        total = int(total_row["n"]) if total_row is not None else 0
        rows = self.conn.execute(
            f"""
            SELECT ra.asset_id, ra.filename, ra.media_type, ra.size, ra.is_live,
                   ra.asset_date, ra.added_date,
                   (SELECT l.relation FROM links l
                    WHERE l.asset_id = ra.asset_id AND l.role = 'primary'
                    ORDER BY CASE l.relation
                        WHEN 'downloaded' THEN 0 WHEN 'matched' THEN 1 ELSE 2 END
                    LIMIT 1) AS relation,
                   (SELECT lf.path FROM links l
                    JOIN local_files lf ON lf.id = l.local_file_id
                    WHERE l.asset_id = ra.asset_id AND l.role = 'primary'
                    ORDER BY CASE l.relation WHEN 'downloaded' THEN 0 ELSE 1 END
                    LIMIT 1) AS local_path
            FROM remote_assets ra
            WHERE {clause}
            ORDER BY COALESCE(ra.added_date, ra.asset_date, '') DESC,
                     ra.asset_id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()
        items = [{key: row[key] for key in row.keys()} for row in rows]
        return total, items

    def mark_remote_missing(self, asset_id: str, now: str) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE remote_assets SET present = 0, last_seen = ? WHERE asset_id = ?",
                (now, asset_id),
            )

    def mark_remote_missing_by_record(self, record_name: str, now: str) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE remote_assets SET present = 0, last_seen = ?
                WHERE asset_id = ? OR master_id = ?
                """,
                (now, record_name, record_name),
            )

    def all_remote_resource_fingerprints(self) -> list[tuple[str, str, str]]:
        rows = self.conn.execute(
            """
            SELECT rr.asset_id, rr.role, rr.fingerprint
            FROM remote_resources rr
            JOIN remote_assets ra ON ra.asset_id = rr.asset_id
            WHERE ra.present = 1 AND rr.fingerprint IS NOT NULL AND rr.fingerprint != ''
            ORDER BY rr.asset_id, rr.role
            """
        ).fetchall()
        return [(row["asset_id"], row["role"], row["fingerprint"]) for row in rows]

    def pending_remote_resources(self) -> list[PendingRemoteResource]:
        rows = self.conn.execute(
            """
            SELECT rr.asset_id, rr.role, rr.resource_key, rr.filename, rr.size,
                   rr.fingerprint, rr.media_type,
                   ra.filename AS asset_filename, ra.media_type AS asset_media_type,
                   ra.is_live AS asset_is_live, ra.asset_date, ra.added_date
            FROM remote_assets ra
            JOIN remote_resources rr ON rr.asset_id = ra.asset_id
            LEFT JOIN links l ON l.asset_id = rr.asset_id AND l.role = rr.role
            WHERE ra.present = 1 AND l.local_file_id IS NULL
            ORDER BY COALESCE(ra.added_date, ra.asset_date, '') DESC,
                     CASE rr.role WHEN 'primary' THEN 0 ELSE 1 END,
                     rr.asset_id
            """
        ).fetchall()
        return [
            PendingRemoteResource(
                asset_id=row["asset_id"],
                role=row["role"],
                resource_key=row["resource_key"],
                filename=row["filename"] or "",
                size=row["size"],
                fingerprint=row["fingerprint"],
                media_type=row["media_type"] or "image",
                asset_filename=row["asset_filename"] or "",
                asset_media_type=row["asset_media_type"] or "image",
                asset_is_live=bool(row["asset_is_live"]),
                asset_date=row["asset_date"],
                added_date=row["added_date"],
            )
            for row in rows
        ]

    # ---- links ---------------------------------------------------------
    def add_link(
        self,
        local_file_id: int,
        asset_id: str,
        role: str,
        relation: str,
        linked_sha256: str | None,
        now: str,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO links
                    (local_file_id, asset_id, role, relation, linked_sha256, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(local_file_id, asset_id, role) DO UPDATE SET
                    relation = excluded.relation,
                    linked_sha256 = excluded.linked_sha256
                """,
                (local_file_id, asset_id, role, relation, linked_sha256, now),
            )

    def has_link(self, asset_id: str, role: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM links WHERE asset_id = ? AND role = ? LIMIT 1",
            (asset_id, role),
        ).fetchone()
        return row is not None

    def links_for_local(self, local_file_id: int) -> list[LocalLink]:
        rows = self.conn.execute(
            "SELECT * FROM links WHERE local_file_id = ? ORDER BY asset_id, role",
            (local_file_id,),
        ).fetchall()
        return [
            LocalLink(
                local_file_id=row["local_file_id"],
                asset_id=row["asset_id"],
                role=row["role"],
                relation=row["relation"],
                linked_sha256=row["linked_sha256"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def links_for_asset(self, asset_id: str) -> list[LocalLink]:
        rows = self.conn.execute(
            "SELECT * FROM links WHERE asset_id = ? ORDER BY role, local_file_id",
            (asset_id,),
        ).fetchall()
        return [
            LocalLink(
                local_file_id=row["local_file_id"],
                asset_id=row["asset_id"],
                role=row["role"],
                relation=row["relation"],
                linked_sha256=row["linked_sha256"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    # ---- reporting -------------------------------------------------------
    def counts(self) -> dict[str, int]:
        queries = {
            "local_present": "SELECT COUNT(*) FROM local_files WHERE state = 'present'",
            "local_missing": "SELECT COUNT(*) FROM local_files WHERE state = 'missing'",
            "local_synced": (
                "SELECT COUNT(*) FROM local_files WHERE state = 'present' "
                "AND sha256 IS NOT NULL AND sha256 = synced_sha256"
            ),
            "local_pending_upload": (
                "SELECT COUNT(*) FROM local_files WHERE state = 'present' "
                "AND sha256 IS NOT NULL "
                "AND (synced_sha256 IS NULL OR synced_sha256 != sha256)"
            ),
            "remote_present": "SELECT COUNT(*) FROM remote_assets WHERE present = 1",
            "remote_photos": (
                "SELECT COUNT(*) FROM remote_assets "
                "WHERE present = 1 AND media_type = 'image'"
            ),
            "remote_videos": (
                "SELECT COUNT(*) FROM remote_assets "
                "WHERE present = 1 AND media_type = 'video'"
            ),
            "remote_missing": "SELECT COUNT(*) FROM remote_assets WHERE present = 0",
            "remote_resources": (
                "SELECT COUNT(*) FROM remote_resources rr JOIN remote_assets ra "
                "ON ra.asset_id = rr.asset_id WHERE ra.present = 1"
            ),
            "links": "SELECT COUNT(*) FROM links",
        }
        return {name: int(self.conn.execute(sql).fetchone()[0]) for name, sql in queries.items()}

    def set_upload_state_meta(self, **values: str) -> None:
        """Convenience for recording last-run timestamps from the engine."""

        for key, value in values.items():
            self.meta_set(key, value)


def dump_meta(state: State) -> dict[str, str | None]:
    """Small helper used by `status` and tests."""

    rows = state.conn.execute("SELECT key, value FROM meta").fetchall()
    return {row["key"]: row["value"] for row in rows}

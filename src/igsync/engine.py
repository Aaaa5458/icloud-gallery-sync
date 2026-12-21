"""The bidirectional sync engine.

Design goals, in order:

1. never create a second copy of the same bytes, in either direction;
2. never delete or overwrite user files implicitly;
3. converge after crashes, interrupted downloads, and an initial library that
   already has overlapping content on both sides.

Sync scope is additive: new items travel in both directions, deletions are
recorded but are not propagated. That is the safe default; a delete on the
phone can never destroy an iCloud photo, and a delete in iCloud never removes a
local original. The state keeps tombstones so deleted items are not resurrected.
"""

from __future__ import annotations

import logging
import os
import shutil
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from .config import Config
from .errors import AuthRequiredError, BackendError
from .hashing import (
    FileHashes,
    fingerprint_is_specific_hash,
    fingerprint_matches,
    fingerprint_variants,
    hash_file,
    normalize_fingerprint,
    sha256_variants,
)
from .media import (
    default_upload_media_type,
    is_ignored_file,
    sanitize_filename,
)
from .models import RemoteAsset, UploadResult
from .progress import ProgressReporter, SpeedMeter
from .state import LocalFile, PendingRemoteResource, State

logger = logging.getLogger(__name__)

# 「上传中」意图超过该时长仍未落库，视为上次进程中断后的结果未知。
UPLOAD_INTENT_STALE_SECONDS = 15 * 60

# 「已接受但未返回 asset_id」超过该时长仍未在云端认领，回退为重新上传。
UPLOAD_PENDING_STALE_SECONDS = 24 * 3600


class CloudBackend(Protocol):
    def current_cursor(self) -> str | None: ...

    def list_assets(self): ...

    def list_recent(self, limit: int | None = None): ...

    def get_asset(self, asset_id: str) -> RemoteAsset | None: ...

    def changes(self, cursor: str | None): ...

    def download(self, asset_id: str, resource_key: str, destination: Path) -> None: ...

    def upload(self, path: str) -> UploadResult: ...


@dataclass
class SyncStats:
    scanned_local: int = 0
    new_local: int = 0
    changed_local: int = 0
    missing_local: int = 0
    remote_listed: int = 0
    remote_changed: int = 0
    remote_deleted: int = 0
    downloaded: int = 0
    matched: int = 0
    uploaded: int = 0
    upload_pending: int = 0
    matched_by_name_size: int = 0
    suspected_duplicates: int = 0
    deferred_downloads: int = 0
    skipped: int = 0
    errors: int = 0

    def add(self, other: SyncStats) -> None:
        for field_name in self.__dataclass_fields__:
            setattr(self, field_name, getattr(self, field_name) + getattr(other, field_name))

    def summary(self) -> str:
        return (
            f"downloaded={self.downloaded} uploaded={self.uploaded} "
            f"matched={self.matched} name_size={self.matched_by_name_size} "
            f"suspected={self.suspected_duplicates} listed={self.remote_listed} "
            f"changed={self.remote_changed} deleted={self.remote_deleted} "
            f"new_local={self.new_local} changed_local={self.changed_local} "
            f"pending={self.upload_pending} deferred={self.deferred_downloads} "
            f"errors={self.errors}"
        )

    def has_activity(self) -> bool:
        ignored = {
            "scanned_local",
            "skipped",
        }
        return any(
            getattr(self, field_name)
            for field_name in self.__dataclass_fields__
            if field_name not in ignored
        )


@dataclass
class PlanStats:
    """What a real sync would do, computed without uploading or downloading."""

    remote_downloads: int = 0
    remote_download_bytes: int = 0
    local_uploads: int = 0
    local_upload_bytes: int = 0
    already_local: int = 0
    already_remote: int = 0
    matched_by_name_size: int = 0
    suspected_duplicates: int = 0
    upload_pending: int = 0
    filtered_out: int = 0
    available_bytes: int | None = None
    space_ok: bool = True

    def summary(self) -> str:
        return (
            f"download={self.remote_downloads} "
            f"upload={self.local_uploads} "
            f"already_local={self.already_local} "
            f"already_remote={self.already_remote} "
            f"name_size={self.matched_by_name_size} "
            f"suspected={self.suspected_duplicates} "
            f"pending={self.upload_pending} "
            f"filtered={self.filtered_out}"
        )


def _utc_now(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _utc_dt(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, tz=timezone.utc)


def _parse_iso(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class Engine:
    def __init__(
        self,
        config: Config,
        state: State,
        backend: CloudBackend,
        *,
        clock: Callable[[], float] = time.time,
        media_scanner: Callable[[list[Path]], None] | None = None,
        log: logging.Logger | None = None,
        progress: ProgressReporter | None = None,
        stop_event: Any | None = None,
        gallery_refresh: Callable[[], Any] | None = None,
    ) -> None:
        self.config = config
        self.state = state
        self.backend = backend
        self.clock = clock
        self.media_scanner = media_scanner
        self.log = log or logger
        self.mirror_dir = Path(config.mirror_dir)
        self.temp_dir = self.mirror_dir / ".igsync-tmp"
        self.upload_roots = [Path(root) for root in config.upload_dirs]
        self.state_dir = Path(config.state_dir)
        self.cookie_dir = Path(config.cookie_dir) if config.cookie_dir else None
        self.stop_event = stop_event
        self._gallery_refresh = gallery_refresh
        self._last_space_warning_at = float("-inf")
        self._progress = progress or ProgressReporter()
        self._speed = SpeedMeter(clock)

    def _stop_requested(self) -> bool:
        event = self.stop_event
        return bool(event is not None and event.is_set())

    def _report(self, **kwargs: Any) -> None:
        """Record progress; reporting must never break a sync."""

        try:
            self._progress.report(**kwargs)
        except Exception:  # noqa: BLE001 - progress is advisory only
            pass

    # ---- path helpers --------------------------------------------------
    def _is_within(self, path: Path, root: Path) -> bool:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            return False

    def _containing_upload_root(self, path: Path) -> Path | None:
        for root in self.upload_roots:
            if self._is_within(path, root):
                return root
        return None

    def _is_internal_path(self, path: Path) -> bool:
        roots = [self.mirror_dir, self.state_dir]
        if self.cookie_dir is not None:
            roots.append(self.cookie_dir)
        return any(self._is_within(path, root) for root in roots)

    def _candidate_ok(self, row: LocalFile) -> bool:
        """True when the stat data still matches the hashes stored for a row."""

        if row.state != "present":
            return False
        try:
            stat = os.stat(row.path)
        except OSError:
            return False
        if stat.st_size != row.size:
            return False
        if row.mtime_ns is not None and stat.st_mtime_ns != row.mtime_ns:
            return False
        return True

    def _download_cutoff(self) -> datetime | None:
        if self.config.download_since_days is None:
            return None
        return _utc_dt(self.clock()) - timedelta(days=self.config.download_since_days)

    def _download_allowed(
        self, item: PendingRemoteResource, cutoff: datetime | None = None
    ) -> bool:
        if item.media_type not in self.config.download_media_types:
            return False
        if cutoff is None:
            cutoff = self._download_cutoff()
        if cutoff is None:
            return True
        when = _parse_iso(item.added_date) or _parse_iso(item.asset_date)
        # 无时间戳的资产不能因「只下载最近 N 天」被静默漏掉。
        return when is None or when >= cutoff

    def _available_download_bytes(self) -> int:
        self.mirror_dir.mkdir(parents=True, exist_ok=True)
        return shutil.disk_usage(self.mirror_dir).free

    @staticmethod
    def _fmt_bytes(value: int) -> str:
        size = float(value)
        for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
            if size < 1024 or unit == "TiB":
                return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
            size /= 1024
        return f"{value} B"

    def _warn_space(self, needed: int, free: int) -> None:
        now = self.clock()
        if now - self._last_space_warning_at < 3600:
            return
        self._last_space_warning_at = now
        self.log.warning(
            "待下载约 %s，但下载目录只剩 %s（保留 %s）。本轮跳过下载，"
            "仍会上传本地新文件。可设置 download_since_days / download_media_types "
            "或释放空间。",
            self._fmt_bytes(needed),
            self._fmt_bytes(free),
            self._fmt_bytes(self.config.min_free_bytes),
        )

    # ---- local scanning ------------------------------------------------
    def scan_local(self) -> SyncStats:
        stats = SyncStats()
        self._report(phase="scan", current=0, filename=None)
        now_epoch = self.clock()
        now = _utc_now(now_epoch)
        if self.config.gallery_only:
            return self._scan_gallery_local(stats, now, now_epoch)
        active_roots: set[Path] = set()
        stopped = False

        for root in self.upload_roots:
            if not root.is_dir():
                continue
            active_roots.add(root)
            for dirpath, dirnames, filenames in os.walk(
                root, followlinks=False, onerror=self._walk_error
            ):
                if self._stop_requested():
                    stopped = True
                    break
                current = Path(dirpath)
                kept: list[str] = []
                for name in sorted(dirnames):
                    child = current / name
                    if name.startswith(".") or self._is_internal_path(child):
                        continue
                    if child.is_symlink():
                        continue
                    kept.append(name)
                dirnames[:] = kept

                for name in sorted(filenames):
                    if is_ignored_file(name):
                        continue
                    self._scan_local_file(current / name, stats, now, now_epoch)
            if stopped:
                self.log.info("同步已手动停止，本地扫描中断")
                break

        # Detect deletions only for directories that were actually available
        # this pass. A temporarily unmounted SD card must not mark the library
        # as missing.
        if not stopped:
            for row in self.state.list_present_local():
                path = Path(row.path)
                if self._is_internal_path(path):
                    continue
                root = self._containing_upload_root(path)
                if root is None or root not in active_roots:
                    continue
                if not path.exists():
                    self.state.mark_local_missing(row.id, now)
                    stats.missing_local += 1
                    self.log.debug("local file is gone: %s", path)

        return stats

    def _scan_local_file(
        self,
        path: Path,
        stats: SyncStats,
        now: str,
        now_epoch: float,
    ) -> None:
        if is_ignored_file(path.name):
            return
        media_type = default_upload_media_type(path)
        if media_type is None:
            return
        if path.is_symlink():
            return
        stats.scanned_local += 1
        if stats.scanned_local % 25 == 0:
            self._report(
                phase="scan",
                current=stats.scanned_local,
                filename=path.name,
            )
        try:
            stat = path.stat()
        except OSError:
            return
        if stat.st_size <= 0:
            return
        row = self.state.get_local_by_path(str(path))
        settled = now_epoch - stat.st_mtime >= self.config.settle_seconds
        dev = stat.st_dev
        ino = stat.st_ino or None
        if row is None:
            # 同一文件系统对象（dev, ino）换了路径：系统相册里改名/移动，
            # 直接迁移旧行，保留链接与同步状态，避免重复上传。
            renamed = self._find_renamed_row(stat, str(path))
            if renamed is not None:
                if (
                    renamed.size == stat.st_size
                    and renamed.mtime_ns == stat.st_mtime_ns
                    and renamed.sha256
                ):
                    self.state.relocate_local(
                        renamed.id,
                        path=str(path),
                        dev=dev,
                        ino=ino,
                        size=stat.st_size,
                        mtime_ns=stat.st_mtime_ns,
                        now=now,
                    )
                    self.log.debug("renamed local file: %s -> %s", renamed.path, path)
                    return
                if not settled:
                    return
                try:
                    hashes = hash_file(path)
                except OSError as exc:
                    self.log.warning("Cannot hash %s: %s", path, exc)
                    stats.errors += 1
                    return
                self._relocate_existing_row(
                    renamed, path, stat, hashes, media_type, now, stats
                )
                return
            if not settled:
                return
            try:
                hashes = hash_file(path)
            except OSError as exc:
                self.log.warning("Cannot hash %s: %s", path, exc)
                stats.errors += 1
                return
            # 复制到新路径后删除原件（inode 已变）：按已同步内容复用旧行。
            moved_by_content = self._find_content_move_candidate(
                hashes.sha256, str(path)
            )
            if moved_by_content is not None:
                self.state.relocate_local(
                    moved_by_content.id,
                    path=str(path),
                    dev=dev,
                    ino=ino,
                    size=stat.st_size,
                    mtime_ns=stat.st_mtime_ns,
                    now=now,
                )
                self.log.debug(
                    "moved local file by content: %s -> %s",
                    moved_by_content.path,
                    path,
                )
                return
            self.state.insert_local(
                path=str(path),
                size=stat.st_size,
                mtime_ns=stat.st_mtime_ns,
                hashes=hashes,
                media_type=media_type,
                origin="discovered",
                now=now,
                dev=dev,
                ino=ino,
            )
            stats.new_local += 1
            self.log.debug("new local file: %s", path)
            return

        if row.state != "present":
            # The file reappeared. Mark it present and inspect it
            # like any other changed file.
            self.state.mark_local_present(row.id, now)
            row = self.state.get_local(row.id) or row

        if (
            row.size == stat.st_size
            and row.mtime_ns == stat.st_mtime_ns
            and row.sha256
        ):
            return
        if not settled:
            return
        try:
            hashes = hash_file(path)
        except OSError as exc:
            self.log.warning("Cannot hash %s: %s", path, exc)
            stats.errors += 1
            return
        if row.sha256 == hashes.sha256:
            # Metadata/mtime-only churn: refresh the cheap fields
            # without throwing away an upload backoff.
            self.state.touch_local(row.id, now, dev=dev, ino=ino)
            return
        self.state.update_local_content(
            row.id,
            size=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
            hashes=hashes,
            media_type=media_type,
            now=now,
            dev=dev,
            ino=ino,
        )
        stats.changed_local += 1
        self.log.debug("changed local file: %s", path)

    def _find_renamed_row(self, stat: os.stat_result, new_path: str) -> LocalFile | None:
        if not getattr(stat, "st_ino", 0):
            return None
        for row in self.state.find_local_by_dev_ino(stat.st_dev, stat.st_ino):
            if row.path == new_path:
                continue
            if Path(row.path).exists():
                continue
            return row
        return None

    def _find_content_move_candidate(
        self, sha256: str, new_path: str
    ) -> LocalFile | None:
        for row in self.state.candidates_for_move_by_sha(sha256):
            if row.path == new_path:
                continue
            if Path(row.path).exists():
                continue
            return row
        return None

    def _relocate_existing_row(
        self,
        row: LocalFile,
        path: Path,
        stat: os.stat_result,
        hashes: FileHashes,
        media_type: str | None,
        now: str,
        stats: SyncStats,
    ) -> None:
        dev = stat.st_dev
        ino = stat.st_ino or None
        self.state.relocate_local(
            row.id,
            path=str(path),
            dev=dev,
            ino=ino,
            size=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
            now=now,
        )
        if row.sha256 != hashes.sha256:
            # 改名同时改了内容：沿用同一行但按新内容重新上传。
            self.state.update_local_content(
                row.id,
                size=stat.st_size,
                mtime_ns=stat.st_mtime_ns,
                hashes=hashes,
                media_type=media_type,
                now=now,
                dev=dev,
                ino=ino,
            )
            stats.changed_local += 1
            self.log.debug("renamed and changed local file: %s -> %s", row.path, path)
        else:
            self.log.debug("renamed local file: %s -> %s", row.path, path)

    def _gallery_manifest_paths(self) -> set[str]:
        """读取当前系统相册清单里的路径集合；清单不存在视为空来源。"""

        manifest = self.state_dir / "gallery_media.txt"
        try:
            lines = manifest.read_text(encoding="utf-8").splitlines()
        except OSError:
            return set()
        paths: set[str] = set()
        for raw in lines:
            cleaned = raw.strip()
            if not cleaned:
                continue
            path = Path(cleaned)
            if self._is_internal_path(path):
                continue
            paths.add(str(path))
        return paths

    def _scan_gallery_local(
        self,
        stats: SyncStats,
        now: str,
        now_epoch: float,
    ) -> SyncStats:
        """仅按 Android 系统相册（MediaStore）清单扫描上传来源。

        用户选择「仅上传系统相册内容」时，上传来源不再由 upload_dirs
        递归决定，而是由系统相册媒体清单决定：Pictures 目录里的缓存图、
        表情、应用素材等不在相册中的文件不会被扫描/上传。
        """

        if self._gallery_refresh is not None:
            try:
                self._gallery_refresh()
            except Exception as exc:  # noqa: BLE001 - 刷新失败要显式提示
                self.log.warning("刷新系统相册清单失败：%s", exc)
        manifest = self.state_dir / "gallery_media.txt"
        try:
            lines = manifest.read_text(encoding="utf-8").splitlines()
        except OSError:
            self.log.warning(
                "系统相册清单不可用，本轮跳过上传扫描；"
                "请确认应用具备相册/文件访问权限，或关闭「仅上传系统相册内容」"
            )
            return stats

        seen: set[str] = set()
        completed = True
        for index, raw in enumerate(lines, start=1):
            if self._stop_requested():
                completed = False
                self.log.info("同步已手动停止，系统相册扫描中断")
                break
            cleaned = raw.strip()
            if not cleaned:
                continue
            path = Path(cleaned)
            if self._is_internal_path(path):
                continue
            if index % 25 == 0:
                self._report(phase="scan", current=index, filename=path.name)
            seen.add(str(path))
            self._scan_local_file(path, stats, now, now_epoch)

        if completed:
            # 相册清单是完整来源：不在清单里的旧上传行（例如以前误扫进来的
            # Pictures 杂项）标记为 missing，避免继续被上传。
            for row in self.state.list_present_local():
                path = Path(row.path)
                if self._is_internal_path(path):
                    continue
                if str(path) in seen:
                    continue
                self.state.mark_local_missing(row.id, now)
                stats.missing_local += 1
                self.log.debug("not in system gallery anymore: %s", path)
        return stats

    def _walk_error(self, error: OSError) -> None:
        self.log.warning("Cannot scan directory: %s", error)

    # ---- remote refresh ------------------------------------------------
    def refresh_remote(self) -> SyncStats:
        stats = SyncStats()
        self._report(phase="scan", filename="iCloud 索引")
        now = _utc_now(self.clock())
        initialized = self.state.meta_get("remote_initialized") == "1"
        if not initialized:
            cursor = self.backend.current_cursor()
            count = 0
            for asset in self.backend.list_assets():
                if self._stop_requested():
                    self.log.info("同步已手动停止，iCloud 索引扫描中断")
                    return stats
                self.state.upsert_remote(asset, now)
                count += 1
                if count % 500 == 0:
                    self.log.info("listed %s iCloud assets", count)
            self.state.meta_set("remote_cursor", cursor or "")
            self.state.meta_set("remote_initialized", "1")
            self.state.meta_set("remote_listed_at", now)
            stats.remote_listed = count
            if count == 0:
                # list_assets 已对「所有照片」做过「最近添加」回退；两者都为空
                # 才到这里。给出明确提示，避免把临时异常静默当成空库。
                self.log.warning(
                    "initial iCloud listing returned 0 assets (library appears empty; "
                    "if photos exist, check cookie/partition diagnostics and run "
                    "`igsync reset-remote`)"
                )
            else:
                self.log.info("initial iCloud listing complete: %s assets", count)
            return stats

        cursor = self.state.meta_get("remote_cursor") or None
        batch = self.backend.changes(cursor)
        changed = list(dict.fromkeys(batch.changed_assets))
        if changed:
            # Fetching one changed asset by ID used to fall back to scanning the
            # whole library on some pyicloud versions (and can take minutes for
            # brand-new uploads). The "Recently Added" index is fast and always
            # contains new assets, so list a bounded window and upsert that.
            recent_limit = min(5000, max(100, len(changed) * 4 + 50))
            recent_ids: set[str] = set()
            for asset in self.backend.list_recent(recent_limit):
                if self._stop_requested():
                    self.log.info("同步已手动停止，iCloud 增量刷新中断")
                    return stats
                self.state.upsert_remote(asset, now)
                recent_ids.add(asset.asset_id)
            found_changed = [asset_id for asset_id in changed if asset_id in recent_ids]
            missing_changed = [asset_id for asset_id in changed if asset_id not in recent_ids]
            stats.remote_changed += len(found_changed)
            if missing_changed:
                # Usually metadata-only changes to older assets. They do not
                # add a usable resource; avoid the slow by-ID fallback.
                self.log.debug(
                    "%s changed assets were not in the newest %s assets",
                    len(missing_changed),
                    recent_limit,
                )
        for record_name in batch.deleted_records:
            self.state.mark_remote_missing_by_record(record_name, now)
            stats.remote_deleted += 1
        # Master-only updates are metadata changes (favorite, location, etc.).
        # They do not add a downloadable resource, so no extra fetch is needed.
        if batch.cursor:
            self.state.meta_set("remote_cursor", batch.cursor)
        self.state.meta_set("remote_checked_at", now)
        return stats

    # ---- fingerprint helpers ---------------------------------------------
    def _remote_fingerprint_index(self) -> dict[str, list[tuple[str, str]]]:
        index: dict[str, list[tuple[str, str]]] = {}
        for asset_id, role, fingerprint in self.state.all_remote_resource_fingerprints():
            key = normalize_fingerprint(fingerprint)
            if key:
                index.setdefault(key, []).append((asset_id, role))
        # 已经建立过链接的资产，即使云端指纹不透明，也以链接里记录的本地
        # 内容哈希参与匹配，避免本地新行把已知云端内容再上传一遍。
        for asset_id, role, linked_sha256 in self.state.all_linked_sha256():
            for variant in sha256_variants(linked_sha256):
                bucket = index.setdefault(variant, [])
                pair = (asset_id, role)
                if pair not in bucket:
                    bucket.append(pair)
        return index

    def _local_variant_index(self) -> dict[str, list[LocalFile]]:
        index: dict[str, list[LocalFile]] = {}
        for row in self.state.list_present_local():
            if row.hashes is None or not self._candidate_ok(row):
                continue
            for variant in fingerprint_variants(row.hashes):
                index.setdefault(variant, []).append(row)
        return index

    @staticmethod
    def _add_local_to_index(index: dict[str, list[LocalFile]], row: LocalFile) -> None:
        hashes = row.content_hashes()
        if hashes is None:
            return
        for variant in fingerprint_variants(hashes):
            bucket = index.setdefault(variant, [])
            if not any(existing.id == row.id for existing in bucket):
                bucket.append(row)

    def _match_remote_by_local_hashes(
        self,
        hashes: FileHashes,
        index: dict[str, list[tuple[str, str]]],
    ) -> list[tuple[str, str]]:
        matches: list[tuple[str, str]] = []
        for variant in fingerprint_variants(hashes):
            matches.extend(index.get(variant, []))
        # Stable, de-duplicated order.
        return list(dict.fromkeys(matches))

    def _match_remote_by_filename_size(
        self,
        row: LocalFile,
        hashes: FileHashes,
    ) -> list[tuple[str, str]]:
        """按「同名 + 同大小」匹配 iCloud 已有资源，兜底不透明指纹。

        真实 iCloud 的 resOriginalFingerprint 往往是无法换算成本地哈希的
        不透明串，只靠指纹比对会把 iCloud 里已有的照片再次上传。只有远端
        指纹明确是十六进制内容哈希、且与本地哈希不同时才排除，避免把同名
        同大小但内容不同的文件误判成同一张。

        ``dedupe_mode == "strict"`` 时不使用该兜底，同理同名同大小但无法
        确认内容的文件会继续上传，并在统计里记为疑似重复。
        """

        if self.config.dedupe_mode == "strict":
            return []
        filename = Path(row.path).name
        if not filename or not row.size:
            return []
        matches: list[tuple[str, str]] = []
        for (
            asset_id,
            role,
            fingerprint,
            linked_sha256,
        ) in self.state.remote_resources_by_filename_size(filename, row.size):
            if linked_sha256 and linked_sha256 != hashes.sha256:
                # 这个云端资产已经由另一个已知内容不同的本地文件链接过，
                # 同名的另一个文件不能当作同一张。
                continue
            if fingerprint_is_specific_hash(fingerprint) and not fingerprint_matches(
                hashes, fingerprint
            ):
                continue
            matches.append((asset_id, role))
        return list(dict.fromkeys(matches))

    def _has_filename_size_candidate(self, row: LocalFile) -> bool:
        filename = Path(row.path).name
        if not filename or not row.size:
            return False
        return bool(
            self.state.remote_resources_by_filename_size(filename, row.size)
        )

    def _expire_upload_pending(self, now_dt: datetime) -> int:
        now = now_dt.isoformat()
        cutoff = (
            now_dt - timedelta(seconds=UPLOAD_PENDING_STALE_SECONDS)
        ).isoformat()
        expired = self.state.expire_stale_upload_pending(cutoff, now)
        if expired:
            self.log.warning(
                "有 %s 个上传待确认超过 24 小时仍未在云端认领，已回退为重新上传",
                expired,
            )
        return expired

    def _upload_intent_index(self) -> dict[tuple[str, int], list[LocalFile]]:
        index: dict[tuple[str, int], list[LocalFile]] = {}
        for row in self.state.list_upload_intents():
            if not row.sha256 or not row.size:
                continue
            if row.upload_state == "uploading":
                started = _parse_iso(row.upload_started_at)
                if started is not None:
                    age = self.clock() - started.timestamp()
                    if age < 0 or age > 86400 * 2:
                        # 太久以前的意图不再自动认领，走 reconcile_local 的保守恢复
                        continue
            if not self._candidate_ok(row):
                continue
            name = Path(row.path).name.lower()
            index.setdefault((name, row.size), []).append(row)
        return index

    def _claim_upload_intent(
        self,
        item: PendingRemoteResource,
        intents: dict[tuple[str, int], list[LocalFile]],
        now: str,
    ) -> bool:
        """远端出现的新资产正好对应本地未落库的上传意图：直接建链接，不下载。"""

        if item.role != "primary" or item.size is None:
            return False
        names = {
            name.lower()
            for name in (item.filename, item.asset_filename)
            if name
        }
        if not names:
            return False
        added = _parse_iso(item.added_date) or _parse_iso(item.asset_date)
        for name in names:
            for row in intents.get((name, item.size), []):
                hashes = row.content_hashes()
                if hashes is None:
                    continue
                # 远端指纹明确是内容哈希且与本地不同：同名同大小也绝不是同一张。
                if fingerprint_is_specific_hash(
                    item.fingerprint
                ) and not fingerprint_matches(hashes, item.fingerprint):
                    continue
                if row.upload_state == "uploading" and row.upload_started_at:
                    reference = _parse_iso(row.upload_started_at)
                else:
                    reference = _parse_iso(row.updated_at)
                if reference is not None and added is not None:
                    earliest = reference - timedelta(minutes=10)
                    latest = reference + timedelta(days=1)
                    if not (earliest <= added <= latest):
                        continue
                relation = "uploaded" if row.upload_state == "uploaded_pending" else "recovered"
                self.state.add_link(
                    row.id, item.asset_id, item.role, relation, row.sha256, now
                )
                self.state.set_local_synced(row.id, row.sha256 or "", now)
                self.log.info(
                    "linked upload intent %s to remote %s (%s)",
                    row.path,
                    item.asset_id,
                    relation,
                )
                return True
        return False

    # ---- remote -> local -------------------------------------------------
    def reconcile_remote(self) -> SyncStats:
        stats = SyncStats()
        done_report = dict(phase="download", current=0, total=0, done=True)
        all_pending = self.state.pending_remote_resources()
        if not all_pending:
            self._report(**done_report)
            return stats
        now = _utc_now(self.clock())
        # 先把「上传中 / 等待云端索引」的本地意图与远端新资产认领对齐，
        # 避免把刚上传成功的文件再完整下载一遍（也不受下载过滤影响）。
        intents = self._upload_intent_index()
        if intents:
            claimed: set[tuple[str, str]] = set()
            for item in all_pending:
                if self._claim_upload_intent(item, intents, now):
                    stats.matched += 1
                    claimed.add((item.asset_id, item.role))
            if claimed:
                all_pending = [
                    item
                    for item in all_pending
                    if (item.asset_id, item.role) not in claimed
                ]
                if not all_pending:
                    self._report(**done_report)
                    return stats
        cutoff = self._download_cutoff()
        pending = [item for item in all_pending if self._download_allowed(item, cutoff)]
        stats.skipped += len(all_pending) - len(pending)
        if not pending:
            self._report(**done_report)
            return stats

        # 空间保护逐项判断：预算 = 可用空间 - 保留空间，本轮累计 planned_bytes。
        # 放不下的大文件只跳过自身，不再让一个超大视频拖住整轮下载。
        free = self._available_download_bytes()
        budget = max(0, free - self.config.min_free_bytes)
        planned_bytes = 0

        local_index = self._local_variant_index()
        scan_paths: list[Path] = []

        total_pending = len(pending)
        total_bytes = sum((item.size or 0) for item in pending)
        done_bytes = 0
        self._speed.reset(0)
        self._report(
            phase="download", current=0, total=total_pending,
            bytes_done=0, bytes_total=total_bytes,
        )
        for index, item in enumerate(pending, start=1):
            if self._stop_requested():
                self.log.info(
                    "同步已手动停止，剩余 %s 项下载留待下次", total_pending - index + 1
                )
                break
            self._report(
                phase="download",
                current=index,
                total=total_pending,
                filename=item.filename,
                bytes_done=done_bytes,
                bytes_total=total_bytes,
                speed_bps=self._speed.bps(done_bytes),
            )
            done_bytes += item.size or 0
            if self.state.has_link(item.asset_id, item.role):
                continue
            row = None
            normalized = normalize_fingerprint(item.fingerprint)
            if normalized:
                for candidate in local_index.get(normalized, []):
                    if self._candidate_ok(candidate):
                        row = candidate
                        break
            if row is not None and row.sha256:
                self.state.add_link(
                    row.id, item.asset_id, item.role, "matched", row.sha256, now
                )
                self.state.set_local_synced(row.id, row.sha256, now)
                stats.matched += 1
                self.log.debug(
                    "matched %s/%s to local %s", item.asset_id, item.role, row.path
                )
                continue

            if item.size is not None:
                if planned_bytes + item.size > budget:
                    stats.deferred_downloads += 1
                    self._warn_space(item.size, max(0, budget - planned_bytes))
                    continue
                planned_bytes += item.size

            try:
                outcome, new_row = self._download_resource(item, local_index, now, stats)
            except AuthRequiredError:
                raise
            except Exception as exc:  # noqa: BLE001 - one bad asset must not stop the rest
                stats.errors += 1
                self.log.warning(
                    "Download failed for %s/%s: %s", item.asset_id, item.role, exc
                )
                continue
            if outcome == "downloaded" and new_row is not None:
                scan_paths.append(Path(new_row.path))

        if scan_paths and self.media_scanner is not None:
            try:
                self.media_scanner(scan_paths)
            except Exception as exc:  # noqa: BLE001 - gallery refresh is best-effort
                self.log.warning("Media scan failed: %s", exc)
        if stats.has_activity():
            self.log.info("remote reconcile: %s", stats.summary())
        self._report(
            phase="download",
            current=total_pending,
            total=total_pending,
            bytes_done=total_bytes,
            bytes_total=total_bytes,
            done=True,
        )
        return stats

    def _download_resource(
        self,
        item: PendingRemoteResource,
        local_index: dict[str, list[LocalFile]],
        now: str,
        stats: SyncStats,
    ) -> tuple[str, LocalFile | None]:
        self.mirror_dir.mkdir(parents=True, exist_ok=True)
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        suffix = Path(item.filename).suffix if item.filename else ".part"
        temp_path = self.temp_dir / f"igsync-{uuid.uuid4().hex}{suffix}"
        try:
            self.backend.download(item.asset_id, item.resource_key, temp_path)
            if not temp_path.is_file():
                raise BackendError("backend did not create a download file")
            # 下载传输期间保持 download 阶段；拿到完整文件后再切到校验
            # （此前一进函数就报 verify，通知栏/状态页会把下载中显示成校验中）。
            self._report(phase="verify", filename=item.filename)
            size = temp_path.stat().st_size
            if item.size is not None and size != item.size:
                self.log.warning(
                    "Size mismatch for %s/%s: expected %s, got %s",
                    item.asset_id,
                    item.resource_key,
                    item.size,
                    size,
                )
            if size == 0:
                raise BackendError("downloaded file is empty")
            hashes = hash_file(temp_path)

            # Bytes are authoritative. Even when Apple's fingerprint format is
            # unknown, a hash collision with an existing local file means the
            # file is already here.
            for candidate in self.state.find_local_by_sha(hashes.sha256):
                if not self._candidate_ok(candidate):
                    continue
                if candidate.sha256:
                    self.state.add_link(
                        candidate.id, item.asset_id, item.role, "matched",
                        candidate.sha256, now,
                    )
                    self.state.set_local_synced(candidate.id, candidate.sha256, now)
                    stats.matched += 1
                    self.log.debug(
                        "downloaded bytes for %s/%s matched existing %s",
                        item.asset_id,
                        item.role,
                        candidate.path,
                    )
                    return "matched", None

            target = self._target_path(item)
            adopted: LocalFile | None = None
            if target.exists() or self.state.get_local_by_path(str(target)) is not None:
                if target.is_file() and self.state.get_local_by_path(str(target)) is None:
                    try:
                        existing_hashes = hash_file(target)
                    except OSError:
                        existing_hashes = None
                    if existing_hashes is not None and existing_hashes.sha256 == hashes.sha256:
                        local_id = self.state.insert_local(
                            path=str(target),
                            size=target.stat().st_size,
                            mtime_ns=target.stat().st_mtime_ns,
                            hashes=hashes,
                            media_type=item.media_type,
                            origin="download",
                            now=now,
                        )
                        adopted = self.state.get_local(local_id)
                if adopted is None:
                    target = self._unique_target(target)

            if adopted is None:
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(temp_path, target)
                local_id = self.state.insert_local(
                    path=str(target),
                    size=target.stat().st_size,
                    mtime_ns=target.stat().st_mtime_ns,
                    hashes=hashes,
                    media_type=item.media_type,
                    origin="download",
                    now=now,
                )
                adopted = self.state.get_local(local_id)
            if adopted is None:
                raise BackendError("could not register downloaded local file")
            self.state.add_link(
                adopted.id, item.asset_id, item.role, "downloaded",
                adopted.sha256, now,
            )
            self.state.set_local_synced(adopted.id, adopted.sha256 or hashes.sha256, now)
            self._add_local_to_index(local_index, adopted)
            stats.downloaded += 1
            self.log.info("downloaded %s -> %s", item.asset_id, adopted.path)
            return "downloaded", adopted
        finally:
            try:
                if temp_path.exists():
                    temp_path.unlink()
            except OSError:
                pass

    def _target_path(self, item: PendingRemoteResource) -> Path:
        filename = item.filename or item.asset_filename
        if not filename:
            default_ext = ".mov" if item.media_type == "video" else ".jpg"
            filename = f"{item.asset_id}{default_ext}"
        filename = sanitize_filename(filename)
        if "." not in filename:
            if item.media_type == "video":
                filename += ".mov"
            else:
                filename += ".jpg"
        base = self.mirror_dir
        if self.config.folder_structure == "year_month":
            when = _parse_iso(item.asset_date) or _parse_iso(item.added_date)
            if when is not None:
                base = base / f"{when.year:04d}" / f"{when.month:02d}"
        return base / filename

    def _unique_target(self, target: Path) -> Path:
        stem = target.stem
        suffix = target.suffix
        for index in range(2, 10000):
            candidate = target.with_name(f"{stem} ({index}){suffix}")
            if not candidate.exists() and self.state.get_local_by_path(str(candidate)) is None:
                return candidate
        raise BackendError(f"cannot find a free filename for {target}")

    # ---- local -> remote -------------------------------------------------
    def reconcile_local(self) -> SyncStats:
        stats = SyncStats()
        now_dt = _utc_dt(self.clock())
        now = now_dt.isoformat()
        self._expire_upload_pending(now_dt)
        remote_index = self._remote_fingerprint_index()
        pending = self.state.list_unsynced_local()
        if not pending:
            stats.upload_pending = self.state.count_upload_pending()
            self._report(phase="upload", current=0, total=0, done=True)
            return stats

        total_pending = len(pending)
        self._report(phase="upload", current=0, total=total_pending)
        for index, row in enumerate(pending, start=1):
            if self._stop_requested():
                self.log.info(
                    "同步已手动停止，剩余 %s 项上传留待下次", total_pending - index + 1
                )
                break
            self._report(
                phase="upload",
                current=index,
                total=total_pending,
                filename=Path(row.path).name,
                retry_count=row.upload_attempts or None,
            )
            hashes = row.content_hashes()
            if hashes is None or row.sha256 is None:
                continue
            path = Path(row.path)
            if not self._candidate_ok(row):
                if row.state == "present" and not path.exists():
                    self.state.mark_local_missing(row.id, now)
                continue

            if row.upload_state == "uploading":
                started = _parse_iso(row.upload_started_at) or _parse_iso(row.updated_at)
                if (
                    started is not None
                    and (now_dt - started).total_seconds()
                    < UPLOAD_INTENT_STALE_SECONDS
                ):
                    # 可能仍在另一处上传中（或刚崩溃不久），稍后再判定结果。
                    stats.skipped += 1
                    continue
                recovered = self._find_ambiguous_upload(row, reference=started)
                if recovered is not None:
                    self.state.add_link(
                        row.id,
                        recovered.asset_id,
                        "primary",
                        "recovered",
                        row.sha256,
                        now,
                    )
                    self.state.set_local_synced(row.id, row.sha256, now)
                    stats.matched += 1
                    self.log.info(
                        "previous upload of %s was found in iCloud as %s",
                        row.path,
                        recovered.asset_id,
                    )
                    continue
                if self.config.strict_upload_recovery:
                    stats.skipped += 1
                    self.log.warning(
                        "上传结果未知且无法确认：%s（strict_upload_recovery 已开启，"
                        "跳过等待人工确认，避免重复上传）",
                        row.path,
                    )
                    continue
                self.log.warning(
                    "上传结果未知且无法确认：%s，将按默认策略重新上传（可开启 "
                    "strict_upload_recovery 改为跳过）",
                    row.path,
                )

            matches = self._match_remote_by_local_hashes(hashes, remote_index)
            if matches:
                for asset_id, role in matches:
                    self.state.add_link(
                        row.id, asset_id, role, "matched", row.sha256, now
                    )
                self.state.set_local_synced(row.id, row.sha256, now)
                stats.matched += 1
                self.log.debug("local %s already exists in iCloud", row.path)
                continue

            by_name_size = self._match_remote_by_filename_size(row, hashes)
            if by_name_size:
                for asset_id, role in by_name_size:
                    self.state.add_link(
                        row.id, asset_id, role, "matched", row.sha256, now
                    )
                self.state.set_local_synced(row.id, row.sha256, now)
                stats.matched += 1
                stats.matched_by_name_size += 1
                self.log.info(
                    "local %s already exists in iCloud (same name and size: %s)",
                    row.path,
                    by_name_size[0][0],
                )
                continue

            peers = self.state.find_synced_local_by_sha(row.sha256, exclude_id=row.id)
            peer_links = None
            for peer in peers:
                if self._candidate_ok(peer):
                    peer_links = self.state.links_for_local(peer.id)
                    break
            if peer_links is not None:
                for link in peer_links:
                    self.state.add_link(
                        row.id, link.asset_id, link.role, "matched", row.sha256, now
                    )
                self.state.set_local_synced(row.id, row.sha256, now)
                stats.matched += 1
                continue

            # A 5xx after the bytes were sent can still mean Apple created the
            # asset (and only the response failed). Before uploading the same
            # bytes again, look for a same-name/same-size asset added just
            # after the failed attempt. This is deliberately narrow so normal
            # retries are not suppressed.
            if row.upload_state == "failed" and row.upload_attempts > 0:
                recovered = self._find_ambiguous_upload(row)
                if recovered is not None:
                    self.state.add_link(
                        row.id,
                        recovered.asset_id,
                        "primary",
                        "recovered",
                        row.sha256,
                        now,
                    )
                    self.state.set_local_synced(row.id, row.sha256, now)
                    stats.matched += 1
                    self.log.info(
                        "previous upload of %s was found in iCloud as %s",
                        row.path,
                        recovered.asset_id,
                    )
                    continue

            if row.upload_attempts >= self.config.max_upload_attempts:
                stats.skipped += 1
                continue
            if row.next_retry_at:
                retry_at = _parse_iso(row.next_retry_at)
                if retry_at is not None and retry_at > now_dt:
                    stats.skipped += 1
                    continue
            if (
                self.config.dedupe_mode == "strict"
                and self._has_filename_size_candidate(row)
            ):
                stats.suspected_duplicates += 1
                self.log.warning(
                    "严格去重模式：iCloud 已有同名同大小资产，但指纹无法确认内容一致："
                    "%s；将继续上传（如确认重复可切回 balanced 模式）",
                    row.path,
                )

            # 先落「上传中」意图，再发请求：若在 iCloud 已创建资产后进程被杀，
            # 下一轮能据此恢复链接而不是再上传一份。
            self.state.mark_upload_started(row.id, row.sha256, now)
            try:
                result = self.backend.upload(str(path))
            except AuthRequiredError as exc:
                self.state.record_upload_failure(
                    row.id, error=str(exc), now=now, retry_at=None
                )
                raise
            except Exception as exc:  # noqa: BLE001 - retry this file later
                attempts = row.upload_attempts + 1
                seconds = min(30 * (2 ** (attempts - 1)), 3600)
                retry_at = now_dt + timedelta(seconds=seconds)
                self.state.record_upload_failure(
                    row.id,
                    error=str(exc),
                    now=now,
                    retry_at=retry_at.isoformat(),
                )
                stats.errors += 1
                self.log.warning("Upload failed for %s: %s", path, exc)
                continue

            media_type = row.media_type or default_upload_media_type(path) or "image"
            if result.asset_id:
                if result.asset is not None:
                    self.state.upsert_remote(result.asset, now)
                else:
                    self.state.upsert_remote(
                        RemoteAsset(
                            asset_id=result.asset_id,
                            master_id=result.master_id,
                            filename=path.name,
                            media_type=media_type,
                            size=row.size,
                        ),
                        now,
                    )
                self.state.add_link(
                    row.id, result.asset_id, "primary", "uploaded", row.sha256, now
                )
                self.state.set_local_synced(row.id, row.sha256, now)
                stats.uploaded += 1
                self.log.info("uploaded %s -> %s", path, result.asset_id)
            else:
                self.state.mark_upload_pending(row.id, row.sha256, now)
                stats.upload_pending += 1
                self.log.warning(
                    "Upload of %s was accepted but not indexed yet; it will be linked "
                    "when iCloud reports the asset",
                    path,
                )
        stats.upload_pending = self.state.count_upload_pending()
        if stats.has_activity():
            self.log.info("local reconcile: %s", stats.summary())
        # 标记上传阶段结束，状态页/通知栏才能从「上传中」回到守护态
        self._report(
            phase="upload",
            current=total_pending,
            total=total_pending,
            done=True,
        )
        return stats

    def _find_ambiguous_upload(
        self, row: LocalFile, *, reference: datetime | None = None
    ) -> RemoteAsset | None:
        failed_at = reference or _parse_iso(row.updated_at)
        if failed_at is None:
            return None
        candidates = self.state.remote_assets_by_filename_size(
            Path(row.path).name, row.size
        )
        if not candidates:
            return None
        earliest = failed_at - timedelta(minutes=10)
        latest = failed_at + timedelta(days=1)
        hashes = row.content_hashes()
        best: RemoteAsset | None = None
        best_delta: float | None = None
        for asset in candidates:
            if hashes is not None:
                primary = asset.resources.get("primary")
                fingerprint = (
                    primary.fingerprint
                    if primary is not None and primary.fingerprint
                    else asset.fingerprint
                )
                # 远端指纹明确是内容哈希且与本地不同，不是这次上传的结果。
                if fingerprint_is_specific_hash(
                    fingerprint
                ) and not fingerprint_matches(hashes, fingerprint):
                    continue
            if row.media_type and asset.media_type and asset.media_type != row.media_type:
                continue
            added = _parse_iso(asset.added_date) or _parse_iso(asset.asset_date)
            if added is None or not (earliest <= added <= latest):
                continue
            delta = abs((added - failed_at).total_seconds())
            if best is None or best_delta is None or delta < best_delta:
                best = asset
                best_delta = delta
        return best

    # ---- driving the loop ------------------------------------------------
    def sync_once(self) -> SyncStats:
        """Run one full scan + initial/incremental remote pass."""

        stats = SyncStats()
        stats.add(self.scan_local())
        if not self._stop_requested():
            stats.add(self.refresh_remote())
        if not self._stop_requested():
            stats.add(self.reconcile_remote())
        if not self._stop_requested():
            stats.add(self.reconcile_local())
        self.state.meta_set("last_sync_at", _utc_now(self.clock()))
        self._report(phase="verify", done=True)
        if self._stop_requested():
            self.log.info("同步已手动停止（已完成部分已保存，下次继续）")
        return stats

    def plan_once(self) -> PlanStats:
        """Scan + list, then report pending transfers without transferring.

        Local files are hashed and the iCloud index is refreshed, both of which
        are harmless and reusable by the next real sync. No link, no upload and
        no download is performed.
        """

        self.scan_local()
        self.refresh_remote()
        self._expire_upload_pending(_utc_dt(self.clock()))
        plan = PlanStats()
        local_index = self._local_variant_index()
        cutoff = self._download_cutoff()
        for item in self.state.pending_remote_resources():
            if self._stop_requested():
                break
            if self.state.has_link(item.asset_id, item.role):
                continue
            if not self._download_allowed(item, cutoff):
                plan.filtered_out += 1
                continue
            normalized = normalize_fingerprint(item.fingerprint)
            matched = bool(normalized) and any(
                self._candidate_ok(candidate)
                for candidate in local_index.get(normalized, [])
            )
            if matched:
                plan.already_local += 1
            else:
                plan.remote_downloads += 1
                plan.remote_download_bytes += item.size or 0

        # 「仅上传系统相册内容」时，待上传必须严格来自当前相册清单；
        # 旧版全目录扫描残留的 local_files 行不能再混进统计或后续上传。
        allowed_paths = (
            self._gallery_manifest_paths() if self.config.gallery_only else None
        )
        remote_index = self._remote_fingerprint_index()
        stale_ids: set[int] = set()
        for row in self.state.list_unsynced_local():
            if self._stop_requested():
                break
            if allowed_paths is not None and row.path not in allowed_paths:
                stale_ids.add(row.id)
                continue
            if row.sha256 is None or not self._candidate_ok(row):
                continue
            hashes = row.content_hashes()
            if hashes is None:
                continue
            if self._match_remote_by_local_hashes(hashes, remote_index):
                plan.already_remote += 1
                continue
            if self._match_remote_by_filename_size(row, hashes):
                plan.already_remote += 1
                plan.matched_by_name_size += 1
                continue
            if (
                self.config.dedupe_mode == "strict"
                and self._has_filename_size_candidate(row)
            ):
                plan.suspected_duplicates += 1
            peer = None
            for candidate in self.state.find_synced_local_by_sha(row.sha256, exclude_id=row.id):
                if self._candidate_ok(candidate):
                    peer = candidate
                    break
            if peer is not None:
                plan.already_remote += 1
                continue
            if row.upload_attempts >= self.config.max_upload_attempts:
                continue
            plan.local_uploads += 1
            plan.local_upload_bytes += row.size
        # 清单外仍标 present 的已同步行也一并收敛，防止它们经其他路径被重传。
        if allowed_paths is not None and not self._stop_requested():
            for row in self.state.list_present_local():
                if row.path in allowed_paths or self._is_internal_path(Path(row.path)):
                    continue
                stale_ids.add(row.id)
            if stale_ids:
                now = _utc_now(self.clock())
                for local_id in stale_ids:
                    self.state.mark_local_missing(local_id, now)
                self.log.info(
                    "仅相册模式：已将 %s 条不在系统相册清单中的旧本地记录标为失效",
                    len(stale_ids),
                )
        plan.upload_pending = self.state.count_upload_pending()
        plan.available_bytes = self._available_download_bytes()
        if plan.remote_downloads:
            plan.space_ok = plan.remote_download_bytes <= max(
                0, plan.available_bytes - self.config.min_free_bytes
            )
        self.log.info("plan: %s", plan.summary())
        self._report(phase="scan", done=True)
        return plan

    def _run_local_cycle(self) -> SyncStats:
        stats = SyncStats()
        stats.add(self.scan_local())
        stats.add(self.reconcile_local())
        return stats

    def _run_remote_cycle(self) -> SyncStats:
        stats = SyncStats()
        stats.add(self.refresh_remote())
        stats.add(self.reconcile_remote())
        return stats

    def run_loop(self, stop_event=None, *, max_cycles: int | None = None) -> None:
        """Sync forever (or until stop_event is set).

        Local changes are detected by a filesystem scan every
        ``poll_local_seconds``. iCloud changes are pulled with Apple's
        CloudKit change token every ``poll_remote_seconds``. This is near-real
        time; Apple offers no webhook/push channel usable by this tool.
        """

        initial = self.sync_once()
        self.log.info("initial sync: %s", initial.summary())
        next_local = self.clock() + self.config.poll_local_seconds
        next_remote = self.clock() + self.config.poll_remote_seconds
        local_backoff = 1.0
        remote_backoff = 1.0
        cycles = 0

        while stop_event is None or not stop_event.is_set():
            if max_cycles is not None and cycles >= max_cycles:
                return
            now = self.clock()
            sleep_for = min(next_local, next_remote) - now
            if sleep_for > 0:
                time.sleep(min(sleep_for, 2.0))

            now = self.clock()
            if now >= next_local:
                try:
                    stats = self._run_local_cycle()
                    local_backoff = 1.0
                    if stats.has_activity():
                        self.log.info("local cycle: %s", stats.summary())
                except AuthRequiredError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    self.log.error("Local cycle failed: %s", exc)
                    local_backoff = min(local_backoff * 2, 60.0)
                next_local = now + max(0.5, self.config.poll_local_seconds * local_backoff)

            if now >= next_remote:
                try:
                    stats = self._run_remote_cycle()
                    remote_backoff = 1.0
                    # A new remote asset can satisfy an existing local file;
                    # link it immediately instead of waiting for the next
                    # local scan.
                    more = self.reconcile_local()
                    stats.add(more)
                    if stats.has_activity():
                        self.log.info("remote cycle: %s", stats.summary())
                except AuthRequiredError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    self.log.error("Remote cycle failed: %s", exc)
                    remote_backoff = min(remote_backoff * 2, 300.0)
                next_remote = now + max(
                    0.5, self.config.poll_remote_seconds * remote_backoff
                )
            cycles += 1

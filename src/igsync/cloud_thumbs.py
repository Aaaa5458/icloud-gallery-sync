"""按需加载并缓存 iCloud 照片缩略图，供应用内「云端」页显示画面。

缩略图优先复用状态库中已关联的本地文件（例如「已上传」的照片）：这类资产刚
上传完 iCloud 端往往还没生成缩略图资源，去云端拉取会一直失败；本地既有原文件，
直接读取即可。本地没有文件时再按需拉取 iCloud 的小尺寸 JPEG 资源
（照片 ``thumb`` / 视频 ``thumb_image``），缓存为本地文件；不需要 Pillow。
大图查看走 :func:`get_cloud_preview`，同样先本地后云端。
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .config import Config
from .pyicloud_backend import PyiCloudBackend

logger = logging.getLogger(__name__)

# 照片：thumb = resJPEGThumb；视频：thumb_image = resJPEGThumb（封面）。
# thumb 对视频是 resVidSmall（MP4），通过图片魔数校验自动跳过。
# original 仅作极小原图兜底（见 _MAX_ORIGINAL_BYTES），避免下载大文件。
_THUMB_KEYS = ("thumb_image", "thumb", "medium_image", "medium", "original")
_MAX_BYTES = 1024 * 1024
_MAX_ORIGINAL_BYTES = 256 * 1024
_MAX_CACHE_FILES = 600
# 大图预览上限：允许比缩略图更大，但仍设硬上限避免误把超大原图整段读入内存。
_MAX_PREVIEW_BYTES = 12 * 1024 * 1024
_MAGIC_TYPES = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"RIFF", "image/webp"),
)
_VIDEO_MAGIC = (b"ftyp",)  # ISO BMFF（mp4/mov/heic 容器）
_VIDEO_TYPES = {
    "mp4": "video/mp4",
    "m4v": "video/mp4",
    "mov": "video/quicktime",
}

_cache_lock = threading.Lock()
_asset_locks_guard = threading.Lock()
_asset_locks: dict[str, threading.Lock] = {}
_backend_lock = threading.Lock()
_backends: dict[int, PyiCloudBackend] = {}
_download_sema = threading.Semaphore(2)
# 单张失败退避：iCloud 限流/超时时不要对同一资产反复发起请求
_failed_guard = threading.Lock()
_failed_at: dict[str, float] = {}
_FAIL_COOLDOWN = 60.0
# 全局熔断：连续多张失败说明 iCloud/CDN 整体受限，短暂停止所有对外请求，
# 保护本地 HTTP 服务（/api/status、/api/cloud 才不会跟着 20 秒超时）。
_CIRCUIT_FAILURES = 6
_CIRCUIT_COOLDOWN = 30.0
_consecutive_failures = 0
_circuit_open_until = 0.0


def _should_skip(asset_id: str) -> bool:
    now = time.monotonic()
    with _failed_guard:
        if _circuit_open_until > now:
            return True
        until = _failed_at.get(asset_id, 0.0)
        if until > now:
            return True
        _failed_at.pop(asset_id, None)
        return False


def _mark_failed(asset_id: str) -> None:
    global _consecutive_failures, _circuit_open_until
    with _failed_guard:
        now = time.monotonic()
        _failed_at[asset_id] = now + _FAIL_COOLDOWN
        _consecutive_failures += 1
        if _consecutive_failures >= _CIRCUIT_FAILURES:
            _circuit_open_until = now + _CIRCUIT_COOLDOWN
            _consecutive_failures = 0
            logger.info("云端媒体连续失败，熔断 %.0f 秒以保护本地服务", _CIRCUIT_COOLDOWN)
        if len(_failed_at) > 512:
            cutoff = now
            for key in [k for k, v in _failed_at.items() if v <= cutoff]:
                _failed_at.pop(key, None)


def _mark_ok(asset_id: str) -> None:
    global _consecutive_failures
    with _failed_guard:
        _failed_at.pop(asset_id, None)
        _consecutive_failures = 0


def _fetch_resource_bytes(
    backend: Any,
    asset_id: str,
    keys: tuple[str, ...],
    max_bytes: int,
    *,
    size_limits: dict[str, int] | None = None,
    accept: Any,
) -> tuple[bytes, str, str] | None:
    """优先走全库资源索引直接下载（零按 ID query）；老后端回退单条查询。

    ``accept(data, filename)`` 返回识别出的 Content-Type 或 ``None``；
    魔数不符（如视频封面是 MP4）就继续试下一个资源键。
    返回 ``(字节, Content-Type, 文件名)``。
    """

    has_index = callable(getattr(backend, "photo_resources", None)) and callable(
        getattr(backend, "download_url", None)
    )
    if has_index:
        looked = backend.photo_resources(asset_id)
        if looked is None:
            return None
        filename, resources = looked
        errors: list[str] = []
        for key in keys:
            entry = resources.get(key)
            if not entry or not entry.get("url"):
                continue
            size = entry.get("size")
            limit = (size_limits or {}).get(key, max_bytes)
            if isinstance(size, int) and size > limit:
                continue
            try:
                with tempfile.TemporaryDirectory(prefix="igsync-media-") as tmpdir:
                    target = Path(tmpdir) / "media.bin"
                    backend.download_url(entry["url"], target, max_bytes=limit)
                    data = target.read_bytes()
                ctype = accept(data, filename)
                if ctype:
                    return data, ctype, filename
            except Exception as exc:  # noqa: BLE001 - 单个资源失败继续试下一个键
                errors.append(f"{key}:{exc}")
        if errors:
            logger.info("云端资源下载失败 %s：%s", asset_id, "; ".join(errors[:3]))
        return None
    # 兼容未提供全库索引的旧后端（含单元测试替身）
    photo = backend._get_photo(asset_id)
    if photo is None:
        return None
    resources = dict(getattr(photo, "resources", {}) or {})
    filename = str(getattr(photo, "filename", "") or "")
    errors = []
    for key in keys:
        resource = resources.get(key)
        size = getattr(resource, "size", None)
        limit = (size_limits or {}).get(key, max_bytes)
        if isinstance(size, int) and size > limit:
            continue
        try:
            with tempfile.TemporaryDirectory(prefix="igsync-media-") as tmpdir:
                target = Path(tmpdir) / "media.bin"
                backend.download(asset_id, key, target)
                if not target.is_file():
                    continue
                data = target.read_bytes()
            ctype = accept(data, filename)
            if ctype:
                return data, ctype, filename
        except Exception as exc:  # noqa: BLE001 - 单个资源失败继续试下一个键
            errors.append(f"{key}:{exc}")
    if errors:
        logger.info("云端资源下载失败 %s：%s", asset_id, "; ".join(errors[:3]))
    return None


def _backend_for(config: Config, api: Any) -> PyiCloudBackend:
    """复用同一 api 对象的 backend，避免并发加载缩略图时重复初始化照片服务。

    ``api`` 为 ``None`` 时（例如重启 App 后从磁盘 cookie 恢复登录态），
    交给 :class:`PyiCloudBackend` 的 ``connect()`` 按 cookie 目录重建服务，
    与同步引擎走同一条会话恢复路径。
    """

    key = (id(api), config.cookie_dir)
    with _backend_lock:
        backend = _backends.get(key)
        if backend is None:
            backend = PyiCloudBackend(config, api=api)
            _backends[key] = backend
            if len(_backends) > 4:
                _backends.clear()
        return backend


def _image_content_type(data: bytes) -> str | None:
    if not data or len(data) > _MAX_BYTES:
        return None
    for magic, ctype in _MAGIC_TYPES:
        if data.startswith(magic):
            if ctype == "image/webp" and data[8:12] != b"WEBP":
                continue
            return ctype
    return None


def _media_content_type(data: bytes, filename: str = "") -> str | None:
    """大图查看用：识别图片或视频，允许比缩略图更大的体积。"""
    if not data or len(data) > _MAX_PREVIEW_BYTES:
        return None
    for magic, ctype in _MAGIC_TYPES:
        if data.startswith(magic):
            if ctype == "image/webp" and data[8:12] != b"WEBP":
                continue
            return ctype
    # ISO BMFF：ftyp 出现在第 4~8 字节（skip size + 'ftyp'）
    if len(data) >= 12 and data[4:8] in _VIDEO_MAGIC:
        ext = Path(filename).suffix.lower().lstrip(".")
        return _VIDEO_TYPES.get(ext, "video/mp4")
    return None


def _safe_local_path(config: Config, raw: str) -> Path | None:
    """把状态库里的本地路径限制在已配置的目录内，防止越权读取任意文件。"""
    if not raw:
        return None
    try:
        candidate = Path(raw).expanduser().resolve()
    except (OSError, RuntimeError):
        return None
    roots = [config.mirror_dir, *config.upload_dirs]
    for root in roots:
        if not root:
            continue
        try:
            base = Path(root).expanduser().resolve()
            candidate.relative_to(base)
            return candidate
        except (OSError, RuntimeError, ValueError):
            continue
    return None


def _linked_local_path(config: Config, asset_id: str) -> Path | None:
    """只读查询该资产关联的本地文件（优先 downloaded / matched，再其他）。"""
    if not os.path.isfile(config.state_db_path):
        return None
    try:
        conn = sqlite3.connect(
            f"file:{config.state_db_path}?mode=ro", uri=True, timeout=10
        )
    except sqlite3.Error:
        return None
    try:
        row = conn.execute(
            """
            SELECT lf.path FROM links l
            JOIN local_files lf ON lf.id = l.local_file_id
            WHERE l.asset_id = ? AND l.role = 'primary'
              AND lf.state = 'present'
            ORDER BY CASE l.relation
                WHEN 'downloaded' THEN 0 WHEN 'matched' THEN 1 ELSE 2 END
            LIMIT 1
            """,
            (asset_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if not row or not row[0]:
        return None
    return _safe_local_path(config, str(row[0]))


def _cache_path(config: Config, asset_id: str) -> Path:
    digest = hashlib.sha256(asset_id.encode("utf-8")).hexdigest()
    return Path(config.state_dir) / "thumbs" / f"{digest}.img"


def _asset_lock(asset_id: str) -> threading.Lock:
    with _asset_locks_guard:
        lock = _asset_locks.get(asset_id)
        if lock is None:
            lock = threading.Lock()
            _asset_locks[asset_id] = lock
            if len(_asset_locks) > 128:
                _asset_locks.clear()
        return lock


def _asset_known(config: Config, asset_id: str) -> bool:
    """只允许为云端索引中存在的资产取图，避免被当作任意 URL 下载器。"""

    if not os.path.isfile(config.state_db_path):
        return False
    try:
        conn = sqlite3.connect(
            f"file:{config.state_db_path}?mode=ro", uri=True, timeout=10
        )
    except sqlite3.Error:
        return False
    try:
        row = conn.execute(
            "SELECT 1 FROM remote_assets WHERE asset_id = ? AND present = 1",
            (asset_id,),
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def _prune_cache(directory: Path) -> None:
    try:
        files = sorted(
            (p for p in directory.iterdir() if p.is_file()),
            key=lambda p: p.stat().st_mtime_ns,
        )
    except OSError:
        return
    for old in files[: max(0, len(files) - _MAX_CACHE_FILES)]:
        try:
            old.unlink()
        except OSError:
            pass


def _save_cache(path: Path, data: bytes) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".thumb-", dir=str(path.parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        with _cache_lock:
            _prune_cache(path.parent)
    except OSError as exc:
        logger.debug("cache cloud thumb failed: %s", exc)


def get_cloud_thumb(
    config: Config, api: Any, asset_id: str
) -> tuple[bytes, str] | None:
    """返回 ``(图片字节, Content-Type)``；不可用时返回 ``None``。"""

    if not asset_id or not _asset_known(config, asset_id):
        return None
    cache = _cache_path(config, asset_id)
    if cache.is_file():
        try:
            data = cache.read_bytes()
            ctype = _image_content_type(data)
            if ctype:
                return data, ctype
        except OSError:
            pass
    # 本地已有文件（例如「已上传」的照片）：直接复用，避免云端缩略图尚未生成
    # 或刚上传未被索引时一直拉不到图。仅图片可直接用作 <img>，视频走云端封面。
    local = _linked_local_path(config, asset_id)
    if local is not None:
        try:
            data = local.read_bytes()
            ctype = _image_content_type(data)
            if ctype:
                _save_cache(cache, data)
                return data, ctype
        except OSError:
            pass
    if _should_skip(asset_id):
        return None
    with _asset_lock(asset_id):
        # 并发请求可能在等待锁期间已经写入缓存
        if cache.is_file():
            try:
                data = cache.read_bytes()
                ctype = _image_content_type(data)
                if ctype:
                    return data, ctype
            except OSError:
                pass
        backend = _backend_for(config, api)
        with _download_sema:
            try:
                limits = {
                    key: (_MAX_ORIGINAL_BYTES if key == "original" else _MAX_BYTES)
                    for key in _THUMB_KEYS
                }
                fetched = _fetch_resource_bytes(
                    backend,
                    asset_id,
                    _THUMB_KEYS,
                    _MAX_BYTES,
                    size_limits=limits,
                    accept=lambda data, _name: _image_content_type(data),
                )
            except Exception as exc:  # noqa: BLE001 - 单张失败不影响清单
                logger.info("云端缩略图读取失败 %s：%s", asset_id, exc)
                _mark_failed(asset_id)
                return None
            if fetched is not None:
                data, ctype, _ = fetched
                _save_cache(cache, data)
                _mark_ok(asset_id)
                return data, ctype
        _mark_failed(asset_id)
        return None


def get_cloud_preview(
    config: Config, api: Any, asset_id: str
) -> tuple[bytes, str, str] | None:
    """返回 ``(字节, Content-Type, 文件扩展名)`` 供点击后全屏查看。

    优先级与缩略图一致：状态库已关联的本地文件 -> iCloud 原图/原视频。
    本地路径经过目录白名单校验，且资源类型按魔数识别，避免把脚本/HTML 当媒体返回。
    """

    if not asset_id or len(asset_id) > 128 or not _asset_known(config, asset_id):
        return None
    local = _linked_local_path(config, asset_id)
    if local is not None:
        try:
            data = local.read_bytes()
            ctype = _media_content_type(data, local.name)
            if ctype:
                return data, ctype, local.suffix.lower().lstrip(".")
        except OSError:
            pass
    if _should_skip(asset_id):
        return None
    backend = _backend_for(config, api)
    with _download_sema:
        try:
            # 原图优先（用户点开就是要看清楚）；原图缺失再退中图/封面。
            fetched = _fetch_resource_bytes(
                backend,
                asset_id,
                ("original", "medium", "original_video", "medium_video", "thumb_image"),
                _MAX_PREVIEW_BYTES,
                accept=lambda data, name: _media_content_type(data, name),
            )
        except Exception as exc:  # noqa: BLE001 - 单张失败不影响浏览
            logger.info("云端大图读取失败 %s：%s", asset_id, exc)
            return None
        if fetched is not None:
            data, ctype, filename = fetched
            ext = Path(filename).suffix.lower().lstrip(".") or (
                "mp4" if str(ctype).startswith("video/") else "jpg"
            )
            return data, ctype, ext
    return None

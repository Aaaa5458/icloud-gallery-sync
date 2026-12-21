"""按需加载并缓存 iCloud 照片缩略图，供应用内「云端」页显示画面。

只读取 iCloud 的小尺寸 JPEG 资源（照片 ``thumb`` / 视频 ``thumb_image``），
缓存为本地文件；既不下载原图，也不需要 Pillow 等原生图像库。
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import tempfile
import threading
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
_MAGIC_TYPES = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"RIFF", "image/webp"),
)

_cache_lock = threading.Lock()
_asset_locks_guard = threading.Lock()
_asset_locks: dict[str, threading.Lock] = {}
_backend_lock = threading.Lock()
_backends: dict[int, PyiCloudBackend] = {}
_download_sema = threading.Semaphore(2)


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
                photo = backend._get_photo(asset_id)
            except Exception as exc:  # noqa: BLE001 - 单张失败不影响清单
                logger.info("云端缩略图读取失败 %s：%s", asset_id, exc)
                return None
            resources = dict(getattr(photo, "resources", {}) or {})
            errors: list[str] = []
            for key in _THUMB_KEYS:
                resource = resources.get(key)
                size = getattr(resource, "size", None)
                limit = _MAX_ORIGINAL_BYTES if key == "original" else _MAX_BYTES
                if isinstance(size, int) and size > limit:
                    continue
                try:
                    with tempfile.TemporaryDirectory(prefix="igsync-thumb-") as tmpdir:
                        target = Path(tmpdir) / "thumb.bin"
                        backend.download(asset_id, key, target)
                        if not target.is_file():
                            continue
                        data = target.read_bytes()
                    ctype = _image_content_type(data)
                    if ctype:
                        _save_cache(cache, data)
                        return data, ctype
                except Exception as exc:  # noqa: BLE001 - 单张失败不影响清单
                    errors.append(f"{key}:{exc}")
            if errors:
                logger.info(
                    "云端缩略图下载失败 %s：%s", asset_id, "; ".join(errors[:3])
                )
        return None

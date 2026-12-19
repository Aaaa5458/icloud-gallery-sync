"""Android bridge: starts the local dashboard and controls the sync engine.

Called from Java (MainActivity / SyncService) through Chaquopy. Everything is
idempotent so both the activity and the service may call `start`.
"""

from __future__ import annotations

import json
import logging
import os
import threading

_lock = threading.Lock()
_server = None
_context = None

logger = logging.getLogger("igsync.android")


def _ensure_config() -> str:
    from igsync.config import Config, default_config_path, save_config

    path = default_config_path()
    if not os.path.exists(path):
        config = Config.defaults()
        config.validate()
        save_config(config, path)
        logger.info("created default config at %s", path)
    return path


def android_media_scanner_factory(config):
    """Engine media scanner backed by Android's MediaScannerConnection."""

    def scan(paths):
        if not paths:
            return
        try:
            from java import jclass

            scanner = jclass("android.media.MediaScannerConnection")
            arr = [str(p) for p in paths]
            scanner.scanFile(_context, arr, None, None)
            logger.info("media scan requested for %s file(s)", len(arr))
        except Exception as error:  # noqa: BLE001
            logger.warning("media scan failed: %s", error)

    return scan


def start(context=None):
    """Start the dashboard server once; return the URL to open in WebView."""

    global _server, _context
    with _lock:
        if context is not None:
            _context = context
        if _server is None:
            from igsync.appui import AppWebServer
            from igsync.config import load_config

            path = _ensure_config()
            config = load_config(path)
            server = AppWebServer(
                config,
                path,
                port=8787,
                media_scanner_factory=android_media_scanner_factory,
            )
            server.start_background()
            _server = server
            logger.info("dashboard started at %s", server.url)
        return _server.url


def maybe_auto_start() -> bool:
    """Start the auto-sync loop when the config asks for it."""

    if _server is None:
        return False
    return _server.app.controller.maybe_auto_start()


def stop_sync() -> bool:
    if _server is None:
        return False
    try:
        _server.app.controller.stop()
    except Exception:  # noqa: BLE001
        return False
    return True


def self_check() -> dict:
    """环境自检：Java 预加载为主，ctypes 符号可见性为辅。

    主检不依赖 Python 的 ctypes —— 若 _ctypes 本身损坏，这里会明确报出来，
    而不是让自检先崩掉。
    """

    out: dict[str, object] = {
        "java_load": "未执行",
        "java_detail": "",
        "native_lib_dir": "",
        "libffi_file": "未知",
        "symbol": "未检测",
        "ctypes_import": "未检测",
    }
    try:
        from java import jclass

        activity = jclass("com.aaaa5458.icloudgallery.MainActivity")
        out["java_load"] = str(activity.libffiStatus)
        out["java_detail"] = str(activity.libffiDetail)
        out["native_lib_dir"] = str(activity.nativeLibDir)
    except Exception as error:  # noqa: BLE001
        out["java_detail"] = f"读取 Java 状态失败：{error}"

    lib_dir = str(out.get("native_lib_dir") or "")
    if lib_dir:
        import os as _os

        target = _os.path.join(lib_dir, "libffi.so")
        out["libffi_file"] = (
            f"存在（{_os.path.getsize(target)} 字节）"
            if _os.path.isfile(target)
            else f"缺失：{target}"
        )

    # 次检：符号是否真的进入全局作用域
    try:
        import ctypes

        out["ctypes_import"] = "正常"
        mode = getattr(ctypes, "RTLD_GLOBAL", 2)
        ctypes.CDLL("libffi.so", mode=mode)
        ctypes.c_void_p.in_dll(ctypes.CDLL(None), "ffi_type_sint8")
        out["symbol"] = "可见"
    except Exception as error:  # noqa: BLE001
        out["ctypes_import"] = out.get("ctypes_import")
        out["symbol"] = f"不可见：{error}"
    return out


def status_json() -> str:
    if _server is None:
        return "{}"
    return json.dumps(_server.app.status(), ensure_ascii=False, default=str)

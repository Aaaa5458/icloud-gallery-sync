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


def status_json() -> str:
    if _server is None:
        return "{}"
    return json.dumps(_server.app.status(), ensure_ascii=False, default=str)

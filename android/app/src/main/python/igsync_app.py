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
    from igsync.config import ensure_config_file

    path = ensure_config_file()
    logger.info("config ready at %s", path)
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


def refresh_gallery_manifest() -> int:
    """把系统相册（MediaStore）媒体路径写入清单，供「仅上传系统相册」模式使用。"""

    if _context is None:
        return 0
    try:
        from java import jclass

        bridge = jclass("com.aaaa5458.icloudgallery.GalleryMedia")
        raw = str(bridge.listPaths(_context) or "")
    except Exception as error:  # noqa: BLE001
        logger.warning("refresh gallery manifest failed: %s", error)
        return 0
    try:
        from igsync.config import load_config

        config = load_config(_ensure_config())
        target = os.path.join(config.state_dir, "gallery_media.txt")
        os.makedirs(config.state_dir, exist_ok=True)
        paths = []
        seen = set()
        for line in raw.splitlines():
            cleaned = line.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                paths.append(cleaned)
        from igsync.security import atomic_write_text

        atomic_write_text(target, "\n".join(paths) + ("\n" if paths else ""))
        logger.info("system gallery manifest refreshed: %s item(s)", len(paths))
        return len(paths)
    except Exception as error:  # noqa: BLE001
        logger.warning("write gallery manifest failed: %s", error)
        return 0


def start(context=None):
    """Start the dashboard server once; return the URL to open in WebView."""

    # 启动必打：证明真机跑的是这次构建的代码（而非旧缓存/旧 pyc）
    try:
        import igsync as _ig
        from igsync import __version__ as _v
        logger.info(
            "VERSION=%s ENGINE_PATH=%s", _v, getattr(_ig, "__file__", "?")
        )
    except Exception:  # noqa: BLE001
        logger.info("VERSION=unknown (igsync 未加载)")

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
                on_auto_schedule=schedule_auto_sync,
                on_auto_cancel=cancel_auto_schedule,
                gallery_refresh=refresh_gallery_manifest,
            )
            server.start_background()
            _server = server
            logger.info("dashboard started at %s", server.url)
            # 开机后（BootReceiver 只恢复了 WorkManager 周期任务）按当前设置
            # 精确对齐调度，或直接取消，避免开关状态与服务不同步。
            ensure_auto_schedule()
        return _server.url


def maybe_auto_start() -> bool:
    """Start the auto-sync loop when the config asks for it."""

    if _server is None:
        return False
    return _server.app.controller.maybe_auto_start()


def auto_sync_allowed(on_unmetered, charging, manual=False) -> str:
    """WorkManager tick asks the Python policy for a go/no-go.

    Returns "allowed=<bool> reason=<text>" - the switches live in Python so
    the periodic worker, boot receiver and manual tap all agree.
    """

    try:
        from igsync.config import load_config
        from igsync.scheduler import evaluate_auto_sync

        config = load_config(_ensure_config())
        decision = evaluate_auto_sync(
            auto_sync=config.auto_sync,
            auto_wifi_only=config.auto_wifi_only,
            auto_charging_only=config.auto_charging_only,
            auto_interval_hours=config.auto_interval_hours,
            on_unmetered=bool(on_unmetered),
            charging=bool(charging),
            hours_since_last=None,
            manual=bool(manual),
        )
        return f"allowed={decision.allowed} reason={decision.reason}"
    except Exception as error:  # noqa: BLE001
        logger.info("auto_sync_allowed failed: %s", error)
        return f"allowed=False reason=判定失败:{error}"


def cancel_auto_schedule() -> bool:
    """注销 WorkManager 周期任务（关自动同步 / 注销登录时调用）。"""

    if _context is None:
        return False
    try:
        from java import jclass

        scheduler = jclass("com.aaaa5458.icloudgallery.SyncScheduler")
        scheduler.cancel(_context)
        logger.info("auto-sync schedule cancelled")
        return True
    except Exception as error:  # noqa: BLE001
        logger.info("cancel_auto_schedule failed: %s", error)
        return False


def schedule_auto_sync(
    interval_hours: int, wifi_only: bool, charging_only: bool = False
) -> bool:
    """按当前子开关注册 WorkManager 周期任务。"""

    if _context is None:
        return False
    try:
        from java import jclass

        scheduler = jclass("com.aaaa5458.icloudgallery.SyncScheduler")
        scheduler.schedule(
            _context, int(interval_hours), bool(wifi_only), bool(charging_only)
        )
        logger.info(
            "auto-sync scheduled: every %sh wifiOnly=%s chargingOnly=%s",
            interval_hours, wifi_only, charging_only,
        )
        return True
    except Exception as error:  # noqa: BLE001
        logger.info("schedule_auto_sync failed: %s", error)
        return False


def ensure_auto_schedule() -> bool:
    """按磁盘配置对齐 WorkManager 调度（服务启动/开机恢复时调用）。"""

    try:
        from igsync.config import load_config

        config = load_config(_ensure_config())
        if not config.auto_sync:
            return cancel_auto_schedule()
        return schedule_auto_sync(
            config.auto_interval_hours,
            config.auto_wifi_only,
            config.auto_charging_only,
        )
    except Exception as error:  # noqa: BLE001
        logger.info("ensure_auto_schedule failed: %s", error)
        return False


def stop_sync() -> bool:
    # 停止自动同步要一并注销周期任务，否则下次 tick 还会拉起
    cancel_auto_schedule()
    return stop_transfers_only()


def stop_transfers_only() -> bool:
    """只停止当前传输，保留自动同步周期任务（Android 15 FGS 超时收尾用）。"""

    if _server is None:
        return False
    try:
        _server.app.controller.stop()
    except Exception:  # noqa: BLE001
        return False
    return True


def _elf_dynamic(path: str) -> dict:
    """读 ELF 动态段：NEEDED / SONAME / RPATH / RUNPATH。"""

    import struct as _struct

    out = {"needed": [], "soname": None, "rpath": None, "runpath": None}
    try:
        with open(path, "rb") as fh:
            blob = fh.read()
    except OSError:
        return out
    if blob[:4] != b"\x7fELF" or blob[4] != 2:
        return out
    e_phoff = _struct.unpack_from("<Q", blob, 0x20)[0]
    e_phentsize = _struct.unpack_from("<H", blob, 0x36)[0]
    e_phnum = _struct.unpack_from("<H", blob, 0x38)[0]
    dyn_off = dyn_size = None
    for i in range(e_phnum):
        o = e_phoff + i * e_phentsize
        if _struct.unpack_from("<I", blob, o)[0] == 2:  # PT_DYNAMIC
            dyn_off = _struct.unpack_from("<Q", blob, o + 8)[0]
            dyn_size = _struct.unpack_from("<Q", blob, o + 0x20)[0]
    if dyn_off is None:
        return out
    strtab_va = None
    entries = []
    off = dyn_off
    while off < dyn_off + dyn_size:
        tag, val = _struct.unpack_from("<QQ", blob, off)
        if tag == 0:
            break
        entries.append((tag, val))
        if tag == 5:  # DT_STRTAB
            strtab_va = val
        off += 16
    if strtab_va is None:
        return out
    # STRAB 是虚拟地址，转成文件偏移
    strtab_off = None
    for i in range(e_phnum):
        o = e_phoff + i * e_phentsize
        if _struct.unpack_from("<I", blob, o)[0] != 1:  # PT_LOAD
            continue
        pv = _struct.unpack_from("<Q", blob, o + 0x10)[0]
        pf = _struct.unpack_from("<Q", blob, o + 0x20)[0]
        po = _struct.unpack_from("<Q", blob, o + 8)[0]
        if pv <= strtab_va < pv + pf:
            strtab_off = po + (strtab_va - pv)
            break
    if strtab_off is None:
        return out

    def read_str(v: int) -> str:
        end = blob.index(b"\x00", strtab_off + v)
        return blob[strtab_off + v:end].decode(errors="replace")

    for tag, val in entries:
        if tag == 1:
            out["needed"].append(read_str(val))
        elif tag == 14:
            out["soname"] = read_str(val)
        elif tag == 15:
            out["rpath"] = read_str(val)
        elif tag == 29:
            out["runpath"] = read_str(val)
    return out


def _mapped_libffi() -> list:
    """/proc/self/maps 里实际映射的 libffi 路径（去重）。"""

    seen = []
    try:
        with open("/proc/self/maps", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if "libffi" in line and line.strip() not in seen:
                    seen.append(line.strip())
    except OSError as error:
        return [f"读取失败：{error}"]
    return seen


def self_check() -> dict:
    """环境自检：Java 预加载为主，ctypes 符号可见性为辅。

    主检不依赖 Python 的 ctypes —— 若 _ctypes 本身损坏，这里会明确报出来，
    而不是让自检先崩掉。所有诊断输出都保留，便于一次性定位命名空间问题。
    """

    import os as _os

    out: dict[str, object] = {
        "java_load": "未执行",
        "java_detail": "",
        "native_lib_dir": "",
        "libffi_file": "未知",
        "symbol": "未检测",
        "ctypes_import": "未检测",
        "loaded_by": "",
        "mapped": "",
        "deps": "",
        "copies": "",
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
    target = _os.path.join(lib_dir, "libffi.so") if lib_dir else ""
    if target and _os.path.isfile(target):
        out["libffi_file"] = f"存在（{_os.path.getsize(target)} 字节）"
    elif target:
        out["libffi_file"] = f"缺失：{target}"

    # 找出 APK / 数据目录里所有 libffi 副本，确认加载的是哪一份
    copies = []
    for root in (lib_dir, _os.path.join(_os.environ.get("HOME", ""), "chaquopy")):
        if not root or not _os.path.isdir(root):
            continue
        for dirpath, _dirs, files in _os.walk(root):
            for name in files:
                if name.startswith("libffi.so"):
                    copies.append(_os.path.join(dirpath, name))
    out["copies"] = "\n".join(copies) or "仅 jniLibs 一份"

    # 次检：用绝对路径 + RTLD_GLOBAL 加载，再查符号
    try:
        import ctypes

        out["ctypes_import"] = "正常"
        mode = getattr(ctypes, "RTLD_GLOBAL", 2)
        if target and _os.path.isfile(target):
            ctypes.CDLL(target, mode=mode)
            out["loaded_by"] = target
        else:
            ctypes.CDLL("libffi.so", mode=mode)
            out["loaded_by"] = "libffi.so（按名称）"
        ctypes.c_void_p.in_dll(ctypes.CDLL(None), "ffi_type_sint8")
        out["symbol"] = "可见"
    except Exception as error:  # noqa: BLE001
        out["symbol"] = f"不可见：{error}"

    # 诊断：实际映射 + 依赖关系，用于判断是不是命名空间隔离
    out["mapped"] = "\n".join(_mapped_libffi()) or "（未映射任何 libffi）"
    deps = []
    for probe in (target,):
        if probe and _os.path.isfile(probe):
            info = _elf_dynamic(probe)
            deps.append(
                f"{_os.path.basename(probe)}: NEEDED={info['needed']} "
                f"SONAME={info['soname']} RPATH={info['rpath']} "
                f"RUNPATH={info['runpath']}"
            )
    home = _os.environ.get("HOME", "")
    for root in (_os.path.join(home, "chaquopy"), lib_dir):
        if not root or not _os.path.isdir(root):
            continue
        for dirpath, _dirs, files in _os.walk(root):
            for name in files:
                if name.startswith(("_cffi_backend", "_ctypes")) and name.endswith(".so"):
                    info = _elf_dynamic(_os.path.join(dirpath, name))
                    deps.append(
                        f"{name}: NEEDED={info['needed']} "
                        f"RPATH={info['rpath']} RUNPATH={info['runpath']}"
                    )
    out["deps"] = "\n".join(deps) or "（未找到相关 .so）"
    return out



def status_json() -> str:
    if _server is None:
        return "{}"
    return json.dumps(_server.app.status(), ensure_ascii=False, default=str)


def notification_state() -> str:
    """Compact status polled by SyncService to refresh the notification shade.

    Kept small and side-effect free: it only reads the in-memory job status.
    """
    if _server is None:
        return "{}"
    try:
        status = _server.app.status()
        progress = status.get("progress") or {}

        def _int(value):
            try:
                return int(value or 0)
            except (TypeError, ValueError):
                return 0

        payload = {
            "busy": bool(status.get("busy")),
            "mode": status.get("mode") or "idle",
            "phase": progress.get("phase") or "",
            "done": bool(progress.get("done")),
            "current": _int(progress.get("current")),
            "total": _int(progress.get("total")),
            "filename": progress.get("filename") or "",
            "bytes_done": _int(progress.get("bytes_done")),
            "bytes_total": _int(progress.get("bytes_total")),
            "speed_bps": progress.get("speed_bps") or 0,
            "last_error": status.get("last_error") or "",
        }
        return json.dumps(payload, ensure_ascii=False)
    except Exception:  # noqa: BLE001 - notification is advisory only
        return "{}"

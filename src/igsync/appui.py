"""Full local dashboard: config, login, preview, sync control, status and logs.

This page backs both the Android app's WebView and `igsync web`. It binds to
127.0.0.1 only and is protected by a random one-time token, like the original
login page. The login/2FA flow is shared with :mod:`igsync.webui`.
"""

from __future__ import annotations

import logging
import shutil
import threading
from collections import deque
from dataclasses import asdict
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .config import Config, load_config, save_config
from .engine import Engine
from .errors import SyncError
from .lock import ProcessLock
from .media_scan import MediaScanner
from .pyicloud_backend import PyiCloudBackend
from .state import State
from .webui import (
    LoginWebApp,
    WebError,
    _Handler,
    _iso_now,
)

logger = logging.getLogger(__name__)

_JOB_KINDS = {"plan", "sync", "auto"}


class SyncController:
    """Runs preview/sync/auto-sync jobs in a background thread."""

    def __init__(
        self,
        config_path: str,
        *,
        backend_factory=None,
        media_scanner_factory=None,
    ) -> None:
        self.config_path = config_path
        self._backend_factory = backend_factory or (lambda cfg: PyiCloudBackend(cfg))
        self._media_scanner_factory = media_scanner_factory or (
            lambda cfg: MediaScanner(cfg, log=logging.getLogger("igsync.media_scan"))
        )
        self._lock = threading.RLock()
        self._job_slot = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._mode = "idle"
        self._started_at: str | None = None
        self._finished_at: str | None = None
        self._last_result: dict[str, Any] | None = None
        self._last_error: str | None = None
        self._logs: deque[dict[str, Any]] = deque(maxlen=800)
        self._log_seq = 0
        self._install_log_sink()

    # ---- logging sink -------------------------------------------------
    def _install_log_sink(self) -> None:
        controller = self

        class _Sink(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                controller._append_log(record)

        handler = _Sink()
        handler.setLevel(logging.INFO)
        logging.getLogger("igsync").addHandler(handler)
        self._log_handler = handler

    def _append_log(self, record: logging.LogRecord) -> None:
        try:
            text = record.getMessage()
        except Exception:  # noqa: BLE001
            text = str(record.msg)
        stamp = datetime.now().strftime("%H:%M:%S")
        prefix = {"WARNING": "⚠ ", "ERROR": "✗ ", "CRITICAL": "✗ "}.get(record.levelname, "")
        with self._lock:
            self._log_seq += 1
            self._logs.append(
                {"seq": self._log_seq, "text": f"[{stamp}] {prefix}{text}"}
            )

    def logs(self, after: int = 0) -> dict[str, Any]:
        with self._lock:
            lines = [item for item in self._logs if item["seq"] > after]
            return {"next": self._log_seq, "lines": lines[-400:]}

    # ---- job control --------------------------------------------------
    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "mode": self._mode,
                "busy": self._mode != "idle",
                "started_at": self._started_at,
                "finished_at": self._finished_at,
                "last_result": self._last_result,
                "last_error": self._last_error,
                "logs_next": self._log_seq,
            }

    def start(self, kind: str) -> dict[str, Any]:
        if kind not in _JOB_KINDS:
            raise WebError("未知任务类型。")
        with self._lock:
            if self._mode != "idle":
                raise WebError(f"已有任务在运行（{self._mode}），请等它完成或停止。")
            if not self._job_slot.acquire(blocking=False):
                raise WebError("另一个任务还在运行。")
            self._mode = kind
            self._stop.clear()
            self._started_at = _iso_now()
            self._finished_at = None
            self._last_result = None
            self._last_error = None
            thread = threading.Thread(
                target=self._run,
                args=(kind,),
                daemon=True,
                name=f"igsync-{kind}",
            )
            self._thread = thread
        thread.start()
        return {"ok": True, "mode": kind}

    def stop(self) -> dict[str, Any]:
        with self._lock:
            if self._mode == "auto":
                self._stop.set()
                return {"ok": True, "stopping": True}
            if self._mode != "idle":
                raise WebError("当前任务是一次性预览/同步，无法中途停止，等它完成即可。")
            return {"ok": True}

    def maybe_auto_start(self) -> bool:
        """Start the auto loop when the config asks for it (Android boot)."""

        try:
            config = load_config(self.config_path)
        except Exception:  # noqa: BLE001
            return False
        if not config.auto_sync:
            return False
        try:
            self.start("auto")
        except WebError:
            return False
        return True

    def wait_idle(self, timeout: float | None = None) -> bool:
        thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    # ---- worker -------------------------------------------------------
    def _run(self, kind: str) -> None:
        state = None
        try:
            config = load_config(self.config_path)
            level = getattr(logging, config.log_level.upper(), logging.INFO)
            logging.getLogger("igsync").setLevel(level)
            with ProcessLock(Path(config.state_dir) / "sync.lock"):
                state = State(config.state_db_path)
                backend = self._backend_factory(config)
                connect = getattr(backend, "connect", None)
                if callable(connect):
                    connect()
                engine = Engine(
                    config,
                    state,
                    backend,
                    media_scanner=self._media_scanner_factory(config),
                    log=logging.getLogger("igsync.engine"),
                )
                if kind == "plan":
                    payload = asdict(engine.plan_once())
                elif kind == "sync":
                    payload = asdict(engine.sync_once())
                else:
                    engine.run_loop(stop_event=self._stop)
                    payload = {"stopped": True}
                with self._lock:
                    self._last_result = payload
        except Exception as exc:  # noqa: BLE001
            logger.info("job %s ended with error: %s", kind, exc)
            with self._lock:
                self._last_error = str(exc)
        finally:
            if state is not None:
                try:
                    state.close()
                except Exception:  # noqa: BLE001
                    pass
            with self._lock:
                self._mode = "idle"
                self._finished_at = _iso_now()
                self._thread = None
                self._job_slot.release()


class AppWebApp(LoginWebApp):
    """LoginWebApp plus config editing, job control and live status."""

    def __init__(
        self, config: Config, config_path: str, *, media_scanner_factory=None
    ) -> None:
        super().__init__(config, config_path)
        self.controller = SyncController(
            config_path, media_scanner_factory=media_scanner_factory
        )

    # ---- status -------------------------------------------------------
    def status(self) -> dict[str, Any]:
        data = super().status()
        try:
            config = load_config(self.config_path)
        except Exception:  # noqa: BLE001
            config = self.config
        data["config"] = {
            "apple_id": config.apple_id,
            "region": config.region,
            "mirror_dir": config.mirror_dir,
            "upload_dirs": list(config.upload_dirs),
            "download_media_types": list(config.download_media_types),
            "download_since_days": config.download_since_days,
            "min_free_bytes": config.min_free_bytes,
            "auto_sync": config.auto_sync,
        }
        data.update(self.controller.status())
        try:
            usage = shutil.disk_usage(config.mirror_dir or str(Path.home()))
            data["space"] = {"free": usage.free, "total": usage.total}
        except OSError:
            data["space"] = None
        last_sync = None
        try:
            if Path(config.state_db_path).exists():
                state = State(config.state_db_path)
                try:
                    last_sync = state.meta_get("last_sync_at")
                finally:
                    state.close()
        except Exception:  # noqa: BLE001
            pass
        data["last_sync_at"] = last_sync
        return data

    def logs(self, after: int = 0) -> dict[str, Any]:
        return self.controller.logs(after)

    # ---- config -------------------------------------------------------
    def update_config(self, data: dict[str, Any]) -> dict[str, Any]:
        config = load_config(self.config_path)
        if "region" in data:
            region = str(data["region"]).strip().lower()
            if region not in {"auto", "cn", "global"}:
                raise WebError("区域无效。")
            config.region = region
        if "mirror_dir" in data:
            value = str(data["mirror_dir"]).strip()
            if not value:
                raise WebError("下载目录不能为空。")
            config.mirror_dir = value
        if "upload_dirs" in data:
            raw = data["upload_dirs"]
            if isinstance(raw, str):
                lines = raw.splitlines()
            elif isinstance(raw, list):
                lines = [str(item) for item in raw]
            else:
                raise WebError("上传目录格式无效。")
            config.upload_dirs = [line.strip() for line in lines if line.strip()]
        if "download_media_types" in data:
            raw = data["download_media_types"]
            if not isinstance(raw, list):
                raise WebError("媒体类型格式无效。")
            items = [str(item).lower() for item in raw]
            if any(item not in {"image", "video"} for item in items):
                raise WebError("媒体类型只能是 image / video。")
            config.download_media_types = items
        if "download_since_days" in data:
            raw = data["download_since_days"]
            if raw in (None, "", 0, "0"):
                config.download_since_days = None
            else:
                try:
                    value = float(raw)
                except (TypeError, ValueError) as exc:
                    raise WebError("天数无效。") from exc
                if value <= 0:
                    raise WebError("天数必须大于 0。")
                config.download_since_days = value
        if "min_free_bytes" in data:
            try:
                value = int(data["min_free_bytes"])
            except (TypeError, ValueError) as exc:
                raise WebError("保留空间无效。") from exc
            if value < 0:
                raise WebError("保留空间不能为负数。")
            config.min_free_bytes = value
        if "auto_sync" in data:
            config.auto_sync = bool(data["auto_sync"])
        try:
            save_config(config, self.config_path)
        except SyncError as exc:
            raise WebError(str(exc)) from exc
        self.config = load_config(self.config_path)
        return self.status()

    # ---- jobs ---------------------------------------------------------
    def start_job(self, kind: str) -> dict[str, Any]:
        return self.controller.start(kind)

    def stop_job(self) -> dict[str, Any]:
        return self.controller.stop()

    def logout(self) -> dict[str, Any]:
        removed = 0
        directory = Path(self.config.cookie_dir)
        if directory.is_dir():
            for pattern in ("*.cookiejar", "*.session"):
                for item in directory.glob(pattern):
                    try:
                        item.unlink()
                        removed += 1
                    except OSError:
                        pass
        self.last_success = None
        return {"ok": True, "removed": removed}


class _AppHandler(_Handler):
    """Adds dashboard routes on top of the login page routes."""

    server_version = "igsync-app"

    @property
    def app(self) -> AppWebApp:
        return self.server.app  # type: ignore[attr-defined]

    # GET / and /api/logs are handled here; everything else falls through.
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        if parsed.path in {"/", "/index.html"}:
            token = parse_qs(parsed.query).get("t", [None])[0]
            if token == self.app.token:
                self._send(
                    302,
                    b"",
                    "text/plain; charset=utf-8",
                    extra={
                        "Location": "/",
                        "Set-Cookie": "igsync_access="
                        + self.app.token
                        + "; HttpOnly; SameSite=Strict; Path=/",
                    },
                )
                return
            if not self._authorized():
                self._forbidden()
                return
            self._send(200, APP_PAGE.encode("utf-8"), "text/html; charset=utf-8")
            return
        if parsed.path == "/api/logs":
            if not self._authorized():
                self._forbidden()
                return
            try:
                after = int(parse_qs(parsed.query).get("after", ["0"])[0])
            except ValueError:
                after = 0
            self._json(200, self.app.logs(after))
            return
        super().do_GET()

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        mine = {
            "/api/config",
            "/api/plan",
            "/api/sync",
            "/api/auto/start",
            "/api/auto/stop",
            "/api/logout",
        }
        if path not in mine:
            super().do_POST()
            return
        if not self._authorized():
            self._forbidden()
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length < 0 or length > 64 * 1024:
            self._json(413, {"error": "request too large"})
            return
        raw = self.rfile.read(length) if length else b""
        data: dict[str, Any] = {}
        if raw:
            import json as _json_mod

            try:
                parsed = _json_mod.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._json(400, {"error": "invalid JSON"})
                return
            if not isinstance(parsed, dict):
                self._json(400, {"error": "invalid request"})
                return
            data = parsed
        try:
            if path == "/api/config":
                self._json(200, self.app.update_config(data))
            elif path == "/api/plan":
                self._json(200, self.app.start_job("plan"))
            elif path == "/api/sync":
                self._json(200, self.app.start_job("sync"))
            elif path == "/api/auto/start":
                self._json(200, self.app.start_job("auto"))
            elif path == "/api/auto/stop":
                self._json(200, self.app.stop_job())
            elif path == "/api/logout":
                self._json(200, self.app.logout())
            else:  # pragma: no cover - guarded above
                self._json(404, {"error": "not found"})
        except WebError as error:
            self._json(400, {"error": str(error)})
        except Exception as error:  # noqa: BLE001
            logger.exception("Unhandled dashboard error")
            self._json(500, {"error": f"服务器错误：{error}"})


class AppWebServer:
    def __init__(
        self,
        config: Config,
        config_path: str,
        *,
        port: int = 8787,
        media_scanner_factory=None,
    ) -> None:
        self.config = config
        self.config_path = config_path
        self.port = port
        self.app = AppWebApp(
            config, config_path, media_scanner_factory=media_scanner_factory
        )
        self.httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?t={self.app.token}"

    def serve_forever(self) -> None:
        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), _AppHandler)
        self.httpd.app = self.app  # type: ignore[attr-defined]
        print(f"打开：{self.url}", flush=True)
        print("页面只监听 127.0.0.1；密码只用于本机登录，不会写入配置。", flush=True)
        try:
            self.httpd.serve_forever()
        finally:
            self.httpd.server_close()

    def start_background(self) -> None:
        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), _AppHandler)
        self.httpd.app = self.app  # type: ignore[attr-defined]
        self._thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True, name="igsync-web"
        )
        self._thread.start()

    def close(self) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()


def _fs(bytes_value: int | None) -> str:
    if not bytes_value:
        return "0 B"
    size = float(bytes_value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{bytes_value} B"


APP_PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>相镜 · iCloud 同步</title>
<style>
:root { --bg:#eef2f7; --card:#fff; --text:#111827; --muted:#6b7280; --line:#e5e7eb;
        --primary:#2563eb; --danger:#b91c1c; --ok:#047857; --warn:#b45309; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#0f172a; --card:#111827; --text:#f9fafb; --muted:#9ca3af; --line:#374151;
          --primary:#60a5fa; --danger:#f87171; --ok:#34d399; --warn:#fbbf24; }
}
* { box-sizing:border-box; }
body { margin:0; padding:18px 12px 44px; background:var(--bg); color:var(--text);
       font:15px/1.5 system-ui,-apple-system,"PingFang SC","Noto Sans SC",sans-serif; }
main { max-width:520px; margin:0 auto; }
h1 { font-size:22px; margin:2px 0 2px; }
h1 small { font-weight:500; color:var(--muted); font-size:12px; margin-left:6px; }
h2 { font-size:15px; margin:0 0 10px; }
p { margin:6px 0; }
.muted { color:var(--muted); font-size:13px; }
section { background:var(--card); border:1px solid var(--line); border-radius:13px;
          padding:14px; margin-top:12px; }
label { display:block; margin:10px 0 0; font-size:13px; color:var(--muted); }
input, select, textarea { width:100%; margin-top:4px; padding:10px 11px; font:inherit;
       color:var(--text); background:var(--card); border:1px solid var(--line);
       border-radius:9px; }
textarea { min-height:76px; resize:vertical; }
input:focus, select:focus, textarea:focus {
  outline:2px solid color-mix(in srgb, var(--primary) 45%, transparent);
  border-color:var(--primary); }
button { display:inline-flex; align-items:center; justify-content:center; min-height:42px;
         margin:10px 8px 0 0; padding:0 15px; font:inherit; font-weight:600; cursor:pointer;
         color:#fff; background:var(--primary); border:0; border-radius:9px; }
button.secondary { color:var(--text); background:transparent; border:1px solid var(--line); }
button.danger { background:var(--danger); }
button:disabled { opacity:.5; cursor:default; }
.row { display:flex; gap:10px; }
.row > * { flex:1; }
.grid { display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-top:8px; }
.chip { display:flex; justify-content:space-between; gap:10px; padding:7px 2px;
        border-bottom:1px dashed var(--line); font-size:13px; }
.chip:last-child { border-bottom:0; }
.chip b { font-weight:600; }
.badge { display:inline-block; padding:2px 9px; border-radius:99px; font-size:12px;
         font-weight:600; background:var(--line); color:var(--text); }
.badge.run { background:color-mix(in srgb, var(--primary) 18%, transparent); color:var(--primary); }
.badge.err { background:color-mix(in srgb, var(--danger) 15%, transparent); color:var(--danger); }
.badge.ok { background:color-mix(in srgb, var(--ok) 15%, transparent); color:var(--ok); }
#message { min-height:1.3em; margin:10px 0 0; font-size:13px; white-space:pre-wrap; }
#message.error { color:var(--danger); }
#message.ok { color:var(--ok); }
#log-box { margin:0; padding:10px; max-height:280px; overflow:auto; background:var(--bg);
           border:1px solid var(--line); border-radius:9px;
           font:12px/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
           white-space:pre-wrap; word-break:break-all; }
#result-box { margin:0; padding:10px; background:var(--bg); border:1px solid var(--line);
              border-radius:9px; font:13px/1.6 ui-monospace,Menlo,Consolas,monospace;
              white-space:pre-wrap; }
[hidden] { display:none !important; }
code { font-family:ui-monospace,Menlo,Consolas,monospace; font-size:12px; }
.radio-item { display:flex; align-items:center; gap:7px; padding:7px 2px;
              border-bottom:1px dashed var(--line); font-size:14px; }
.radio-item input { width:auto; margin:0; }
.radio-item span { color:var(--muted); font-size:12px; margin-left:auto; }
</style>
</head>
<body>
<main>
  <h1>相镜 <small>iCloud Gallery Sync</small></h1>
  <p class="muted" id="headline">正在读取状态…</p>

  <section>
    <h2>状态 <span class="badge" id="mode-badge">…</span></h2>
    <div class="grid">
      <div class="chip"><span>登录会话</span><b id="s-session">…</b></div>
      <div class="chip"><span>Apple ID</span><b id="s-email">…</b></div>
      <div class="chip"><span>云端资产</span><b id="s-remote">…</b></div>
      <div class="chip"><span>本地文件</span><b id="s-local">…</b></div>
      <div class="chip"><span>已关联（去重）</span><b id="s-links">…</b></div>
      <div class="chip"><span>剩余空间</span><b id="s-space">…</b></div>
      <div class="chip"><span>上次同步</span><b id="s-lastsync">…</b></div>
      <div class="chip"><span>运行任务</span><b id="s-mode">…</b></div>
    </div>
  </section>

  <section>
    <h2>同步范围</h2>
    <div class="radio-item"><input type="radio" name="scope" id="scope-all" value="all">
      <label for="scope-all" style="margin:0;color:var(--text)">全部照片和视频</label>
      <span>注意空间</span></div>
    <div class="radio-item"><input type="radio" name="scope" id="scope-images" value="images">
      <label for="scope-images" style="margin:0;color:var(--text)">只下载图片</label>
      <span>跳过视频</span></div>
    <div class="radio-item"><input type="radio" name="scope" id="scope-days" value="days">
      <label for="scope-days" style="margin:0;color:var(--text)">只下载最近…</label>
      <span id="days-hint"></span></div>
    <div class="radio-item"><input type="radio" name="scope" id="scope-upload" value="upload_only">
      <label for="scope-upload" style="margin:0;color:var(--text)">只上传本机照片</label>
      <span>不下载</span></div>
    <div class="row">
      <div><label>最近天数
        <input id="cfg-days" type="number" min="1" step="1" inputmode="numeric"
               placeholder="30"></label></div>
      <div><label>保留空间 (MiB)
        <input id="cfg-free" type="number" min="0" step="64" inputmode="numeric"
               placeholder="512"></label></div>
    </div>
    <div class="radio-item" style="border-bottom:0">
      <input type="checkbox" id="cfg-auto">
      <label for="cfg-auto" style="margin:0;color:var(--text)">打开应用后自动同步</label>
    </div>
  </section>

  <section>
    <h2>目录</h2>
    <label>iCloud 下载目录
      <input id="cfg-mirror" placeholder="/sdcard/Pictures/iCloud"></label>
    <label>要上传的本地目录（每行一个）
      <textarea id="cfg-uploads" placeholder="/sdcard/DCIM/Camera"></textarea></label>
  </section>

  <section>
    <h2>操作</h2>
    <button id="btn-save">保存设置</button>
    <button class="secondary" id="btn-plan">预览（不传输）</button>
    <button class="secondary" id="btn-sync">同步一次</button>
    <button id="btn-auto">开始自动同步</button>
    <button class="secondary" id="btn-login">登录 / 换账号</button>
    <button class="secondary danger" id="btn-logout">退出登录</button>
    <p id="message" role="status"></p>
  </section>

  <section id="login-section" hidden>
    <h2>登录 Apple 账号</h2>
    <label>Apple ID
      <input id="email" type="email" autocomplete="username" inputmode="email"></label>
    <label>密码
      <input id="password" type="password" autocomplete="current-password"></label>
    <label>账号区域
      <select id="region">
        <option value="auto">自动（默认）</option>
        <option value="cn">中国大陆（iCloud.com.cn）</option>
        <option value="global">其他地区</option>
      </select></label>
    <button class="block" id="login-button">登录</button>
    <p class="hint muted">密码只发送到本机 127.0.0.1 的这个页面，仅用于本次 Apple 登录，
      不会写入配置文件、状态库或日志。登录成功后只保存会话 Cookie。</p>
    <div id="twofa-section" hidden>
      <h2>输入验证码</h2>
      <p id="twofa-notice" class="muted"></p>
      <label>6 位验证码
        <input id="twofa-code" inputmode="numeric" autocomplete="one-time-code"
               maxlength="10"></label>
      <button id="twofa-submit">验证并登录</button>
      <button class="secondary" id="twofa-resend">重新发送</button>
      <button class="secondary" id="twofa-cancel">取消</button>
    </div>
    <div id="twosa-section" hidden>
      <h2>两步验证</h2>
      <p class="muted">选择接收验证码的受信任设备。</p>
      <select id="twosa-device"></select>
      <button id="twosa-send">发送验证码</button>
      <div id="twosa-form" hidden>
        <label>验证码 <input id="twosa-code" inputmode="numeric"></label>
        <button id="twosa-submit">验证并登录</button>
        <button class="secondary" id="twosa-cancel">取消</button>
      </div>
    </div>
  </section>

  <section>
    <h2>上次结果</h2>
    <pre id="result-box">（还没有运行过）</pre>
  </section>

  <section>
    <h2>日志</h2>
    <pre id="log-box">…</pre>
    <button class="secondary" id="btn-clearlog" style="margin-top:6px">清屏（仅显示）</button>
  </section>
</main>
<script>
const $ = (id) => document.getElementById(id);
const msg = (text, kind) => {
  const el = $("message");
  el.textContent = text || "";
  el.className = kind || "";
};
function fmtBytes(v) {
  if (!v && v !== 0) return "—";
  let n = Number(v), units = ["B","KiB","MiB","GiB","TiB"], i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return (i === 0 ? n.toFixed(0) : n.toFixed(1)) + " " + units[i];
}
async function call(path, body, method) {
  const m = method || (body === undefined ? "GET" : "POST");
  const res = await fetch(path, {
    method: m,
    headers: body === undefined ? {} : {"Content-Type": "application/json"},
    body: body === undefined ? undefined : JSON.stringify(body),
    credentials: "same-origin",
  });
  let data = {};
  try { data = await res.json(); } catch (e) { /* empty */ }
  if (!res.ok) throw new Error(data.error || ("请求失败（" + res.status + "）"));
  return data;
}

let logCursor = 0;
let statusData = null;

function renderStatus(d) {
  statusData = d;
  const c = d.counts || {}, cfg = d.config || {};
  $("s-session").textContent = d.session_exists ? "已保存" : "未登录";
  $("s-email").textContent = cfg.apple_id || "未设置";
  $("s-remote").textContent = (c.remote_present === undefined) ? "—" : c.remote_present;
  $("s-local").textContent = (c.local_present === undefined) ? "—" : c.local_present;
  $("s-links").textContent = (c.links === undefined) ? "—" : c.links;
  $("s-space").textContent = d.space ? (fmtBytes(d.space.free) + " / " + fmtBytes(d.space.total)) : "—";
  $("s-lastsync").textContent = d.last_sync_at ? d.last_sync_at.slice(0, 16).replace("T", " ") : "从未";
  const modeNames = {idle:"空闲", plan:"预览中", sync:"同步中", auto:"自动同步运行中"};
  $("s-mode").textContent = modeNames[d.mode] || d.mode;
  const badge = $("mode-badge");
  if (d.last_error) { badge.textContent = "上次出错"; badge.className = "badge err"; }
  else if (d.busy) { badge.textContent = "运行中"; badge.className = "badge run"; }
  else if (d.last_result) { badge.textContent = "完成"; badge.className = "badge ok"; }
  else { badge.textContent = "空闲"; badge.className = "badge"; }
  if (!d.session_exists) $("headline").textContent = "先登录 Apple 账号，再设置同步范围。";
  else if (d.busy) $("headline").textContent = "正在运行：" + (modeNames[d.mode] || d.mode) + "…";
  else $("headline").textContent = "已登录。可以预览、同步一次，或开始自动同步。";

  $("btn-auto").textContent = d.mode === "auto" ? "停止自动同步" : "开始自动同步";
  $("btn-plan").disabled = d.busy;
  $("btn-sync").disabled = d.busy;
  $("btn-auto").disabled = d.busy && d.mode !== "auto";

  if (!document.activeElement || !document.activeElement.matches("input,textarea,select")) {
    $("cfg-mirror").value = cfg.mirror_dir || "";
    $("cfg-uploads").value = (cfg.upload_dirs || []).join("\n");
    $("cfg-free").value = cfg.min_free_bytes ? Math.round(cfg.min_free_bytes / 1048576) : "";
    $("cfg-days").value = cfg.download_since_days || "";
    $("cfg-auto").checked = !!cfg.auto_sync;
    const types = cfg.download_media_types || [];
    const since = cfg.download_since_days;
    let scope = "all";
    if (types.length === 0) scope = "upload_only";
    else if (since) scope = "days";
    else if (types.length === 1 && types[0] === "image") scope = "images";
    $("scope-all").checked = scope === "all";
    $("scope-images").checked = scope === "images";
    $("scope-days").checked = scope === "days";
    $("scope-upload").checked = scope === "upload_only";
    if (since) $("days-hint").textContent = "当前：" + since + " 天";
  }
  renderResult(d);
}

function renderResult(d) {
  const r = d.last_result;
  if (d.last_error) {
    $("result-box").textContent = "上次出错：\n" + d.last_error;
    return;
  }
  if (!r) { $("result-box").textContent = "（还没有运行过）"; return; }
  const lines = [];
  if (r.stopped) {
    lines.push("自动同步已停止。");
  } else if ("remote_downloads" in r) {
    lines.push("预览结果（未传输任何文件）：");
    lines.push("  下载 " + r.remote_downloads + " 个，约 " + fmtBytes(r.remote_download_bytes));
    lines.push("  上传 " + r.local_uploads + " 个，约 " + fmtBytes(r.local_upload_bytes));
    lines.push("  本地已有 " + r.already_local + "，云端已有 " + r.already_remote);
    if (r.filtered_out) lines.push("  被范围筛选跳过 " + r.filtered_out + " 个");
    if (r.available_bytes !== null && r.available_bytes !== undefined) {
      lines.push("  目录剩余 " + fmtBytes(r.available_bytes) + (r.space_ok ? "" : "（空间不足！）"));
    }
  } else {
    lines.push("同步结果：");
    lines.push("  下载 " + r.downloaded + "，上传 " + r.uploaded + "，去重 " + r.matched);
    lines.push("  云端变化 " + r.remote_changed + "，删除 " + r.remote_deleted);
    lines.push("  本地新文件 " + r.new_local + "，变化 " + r.changed_local);
    lines.push("  待确认 " + r.upload_pending + "，暂缓下载 " + r.deferred_downloads + "，错误 " + r.errors);
  }
  $("result-box").textContent = lines.join("\n");
}

async function refresh() {
  try {
    const d = await call("/api/status");
    renderStatus(d);
    await refreshLogs();
    if (d.stage === "2fa") {
      $("login-section").hidden = false;
      $("twofa-section").hidden = false;
      $("twofa-notice").textContent = d.notice || "";
    } else if (d.stage === "2sa") {
      $("login-section").hidden = false;
      $("twosa-section").hidden = false;
      const sel = $("twosa-device");
      sel.textContent = "";
      (d.devices || []).forEach((name, index) => {
        const opt = document.createElement("option");
        opt.value = String(index);
        opt.textContent = name;
        sel.appendChild(opt);
      });
      if (d.code_sent) $("twosa-form").hidden = false;
    }
  } catch (e) {
    $("headline").textContent = "无法连接本地服务：" + e.message;
  }
}

async function refreshLogs() {
  try {
    const d = await call("/api/logs?after=" + logCursor);
    if (d.lines && d.lines.length) {
      const box = $("log-box");
      const atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
      for (const item of d.lines) {
        box.textContent += item.text + "\n";
      }
      logCursor = d.next;
      if (box.textContent.split("\n").length > 500) {
        box.textContent = box.textContent.split("\n").slice(-300).join("\n");
      }
      if (atEnd) box.scrollTop = box.scrollHeight;
    }
  } catch (e) { /* ignore log fetch errors */ }
}

$("btn-save").addEventListener("click", async () => {
  const scope = document.querySelector('input[name="scope"]:checked');
  const types = scope && scope.value === "upload_only" ? []
    : (scope && scope.value === "images" ? ["image"] : ["image", "video"]);
  const since = scope && scope.value === "days" ? Number($("cfg-days").value || 0) : 0;
  if (scope && scope.value === "days" && (!since || since <= 0)) {
    msg("请填写最近天数。", "error");
    return;
  }
  const freeMb = Number($("cfg-free").value || 0);
  msg("正在保存…");
  try {
    const d = await call("/api/config", {
      mirror_dir: $("cfg-mirror").value.trim(),
      upload_dirs: $("cfg-uploads").value,
      download_media_types: types,
      download_since_days: since || null,
      min_free_bytes: freeMb > 0 ? Math.round(freeMb * 1048576) : 0,
      auto_sync: $("cfg-auto").checked,
    });
    renderStatus(d);
    msg("设置已保存。", "ok");
  } catch (e) { msg(e.message, "error"); }
});

$("btn-plan").addEventListener("click", async () => {
  msg("正在预览（只读，不传输）…");
  try { await call("/api/plan", {}); msg("预览已开始，稍后看「上次结果」。", "ok"); }
  catch (e) { msg(e.message, "error"); }
  refresh();
});

$("btn-sync").addEventListener("click", async () => {
  msg("同步已开始…");
  try { await call("/api/sync", {}); msg("同步进行中，看「上次结果」和日志。", "ok"); }
  catch (e) { msg(e.message, "error"); }
  refresh();
});

$("btn-auto").addEventListener("click", async () => {
  try {
    if (statusData && statusData.mode === "auto") {
      await call("/api/auto/stop", {});
      msg("正在停止自动同步…", "ok");
    } else {
      await call("/api/auto/start", {});
      msg("自动同步已开始。", "ok");
    }
    refresh();
  } catch (e) { msg(e.message, "error"); }
});

$("btn-logout").addEventListener("click", async () => {
  if (!confirm("退出登录会删除本机保存的 Apple 会话 Cookie，需要重新登录。继续？")) return;
  try {
    const d = await call("/api/logout", {});
    msg("已退出登录（删除 " + d.removed + " 个会话文件）。", "ok");
    refresh();
  } catch (e) { msg(e.message, "error"); }
});

$("btn-login").addEventListener("click", () => {
  const sec = $("login-section");
  sec.hidden = !sec.hidden;
  if (!sec.hidden) $("email").focus();
});

$("login-button").addEventListener("click", async () => {
  const email = $("email").value.trim();
  const password = $("password").value;
  if (!email || !password) { msg("请填写 Apple ID 和密码。", "error"); return; }
  msg("正在登录 Apple，请稍候…");
  $("login-button").disabled = true;
  try {
    const data = await call("/api/login", {
      email, password, region: $("region").value,
    });
    $("password").value = "";
    if (data.ok) {
      $("twofa-section").hidden = true;
      $("twosa-section").hidden = true;
      msg(data.warning || "登录成功。", data.warning ? "" : "ok");
    } else if (data.stage === "2fa") {
      $("twofa-section").hidden = false;
      $("twofa-notice").textContent = data.notice || "";
      msg("请输入受信任设备上显示的验证码。");
    } else if (data.stage === "2sa") {
      $("twosa-section").hidden = false;
      const sel = $("twosa-device");
      sel.textContent = "";
      (data.devices || []).forEach((name, index) => {
        const opt = document.createElement("option");
        opt.value = String(index);
        opt.textContent = name;
        sel.appendChild(opt);
      });
      msg("请选择设备并发送验证码。");
    }
    refresh();
  } catch (e) { msg(e.message, "error"); }
  finally { $("login-button").disabled = false; }
});

$("twofa-submit").addEventListener("click", async () => {
  msg("正在验证…");
  try {
    const data = await call("/api/2fa", {code: $("twofa-code").value});
    if (data.ok) {
      $("twofa-section").hidden = true;
      msg(data.warning || "登录成功。", data.warning ? "" : "ok");
    }
    refresh();
  } catch (e) { msg(e.message, "error"); }
});
$("twofa-resend").addEventListener("click", async () => {
  try {
    const data = await call("/api/resend-2fa", {});
    $("twofa-notice").textContent = data.notice || "";
    msg("验证码已重新发送。", "ok");
  } catch (e) { msg(e.message, "error"); }
});
$("twofa-cancel").addEventListener("click", async () => {
  try {
    await call("/api/cancel", {});
    $("twofa-section").hidden = true;
    msg("已取消这次登录。");
  } catch (e) { msg(e.message, "error"); }
});
$("twosa-send").addEventListener("click", async () => {
  try {
    await call("/api/2sa/send", {index: Number($("twosa-device").value)});
    $("twosa-form").hidden = false;
    msg("验证码已发送，请查收。", "ok");
  } catch (e) { msg(e.message, "error"); }
});
$("twosa-submit").addEventListener("click", async () => {
  try {
    const data = await call("/api/2sa/verify", {code: $("twosa-code").value});
    if (data.ok) {
      $("twosa-section").hidden = true;
      msg(data.warning || "登录成功。", data.warning ? "" : "ok");
    }
    refresh();
  } catch (e) { msg(e.message, "error"); }
});
$("twosa-cancel").addEventListener("click", async () => {
  try {
    await call("/api/cancel", {});
    $("twosa-section").hidden = true;
    $("twosa-form").hidden = true;
    msg("已取消这次登录。");
  } catch (e) { msg(e.message, "error"); }
});

$("btn-clearlog").addEventListener("click", () => {
  $("log-box").textContent = "";
});

refresh();
setInterval(refresh, 3000);
</script>
</body>
</html>
"""

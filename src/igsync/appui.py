"""Full local dashboard: config, login, preview, sync control, status and logs.

This page backs both the Android app's WebView and `igsync web`. It binds to
127.0.0.1 only and is protected by a random one-time token, like the original
login page. The login/2FA flow is shared with :mod:`igsync.webui`.
"""

from __future__ import annotations

import hmac
import logging
import os
import shutil
import threading
from collections import deque
from dataclasses import asdict
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .cloud_thumbs import get_cloud_preview, get_cloud_thumb
from .config import Config, load_config, save_config
from .engine import Engine
from .errors import AuthRequiredError, SyncError
from .lock import ProcessLock
from .media_scan import MediaScanner
from .progress import ProgressReporter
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

#: 判定「这条错误真的意味着会话失效」的关键词，避免误清号。
_SESSION_ERROR_HINTS = (
    "会话", "password", "登录", "token", "credential",
    "401", "unauthorized", "auth", "认证", "凭证", "cookie",
)


def _looks_like_session_error(message: str) -> bool:
    lowered = (message or "").lower()
    return any(hint.lower() in lowered for hint in _SESSION_ERROR_HINTS)


class SyncController:
    """Runs preview/sync/auto-sync jobs in a background thread."""

    def __init__(
        self,
        config_path: str,
        *,
        backend_factory=None,
        media_scanner_factory=None,
        on_auth_error=None,
        gallery_refresh=None,
    ) -> None:
        self.config_path = config_path
        self._on_auth_error = on_auth_error
        self._gallery_refresh = gallery_refresh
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
        self._progress = ProgressReporter()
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
        handler.setLevel(logging.DEBUG)
        logging.getLogger("igsync").addHandler(handler)
        # 让 pyicloud 的会话/认证诊断也进到「日志」页
        logging.getLogger("pyicloud").addHandler(handler)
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
                "stopping": bool(self._mode != "idle" and self._stop.is_set()),
                "progress": self._progress.snapshot(),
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
            self._progress.reset()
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
        """停止当前任务（自动同步、一次性同步与预览都支持中途停止）。"""

        with self._lock:
            if self._mode == "idle":
                return {"ok": True, "stopping": False}
            self._stop.set()
            logger.info("%s job stop requested by user", self._mode)
            return {"ok": True, "stopping": True, "mode": self._mode}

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
        # 先放行日志级别再打日志：否则 job started 发在 setLevel 之前，
        # 会按 root 的 WARNING 被吞掉（真机「一条日志都没有」的直接原因）。
        logging.getLogger("igsync").setLevel(logging.INFO)
        logging.getLogger("igsync.appui").setLevel(logging.INFO)
        logger.info("%s job started", kind)
        try:
            config = load_config(self.config_path)
            level = getattr(logging, config.log_level.upper(), logging.INFO)
            logging.getLogger("igsync").setLevel(level)
            # 会话复用失败的原因只在 pyicloud 的 debug 里，接进日志便于定位
            logging.getLogger("pyicloud").setLevel(logging.DEBUG)
            with ProcessLock(Path(config.state_dir) / "sync.lock"):
                state = State(config.state_db_path)
                backend = self._backend_factory(config)
                logger.info(
                    "%s job: 正在连接 iCloud…（复用登录会话=%s）",
                    kind,
                    getattr(backend, "_api", None) is not None,
                )
                connect = getattr(backend, "connect", None)
                if callable(connect):
                    connect()
                logger.info("%s job: 连接完成，开始执行", kind)
                engine = Engine(
                    config,
                    state,
                    backend,
                    media_scanner=self._media_scanner_factory(config),
                    log=logging.getLogger("igsync.engine"),
                    progress=self._progress,
                    stop_event=self._stop,
                    gallery_refresh=self._gallery_refresh,
                )
                if kind == "plan":
                    logger.info("%s job: 正在扫描照片库（只读，不传输）…", kind)
                    payload = asdict(engine.plan_once())
                    if self._stop.is_set():
                        payload["stopped"] = True
                        logger.info("%s job stopped by user", kind)
                    else:
                        logger.info("%s job ended ok", kind)
                elif kind == "sync":
                    payload = asdict(engine.sync_once())
                    if self._stop.is_set():
                        payload["stopped"] = True
                        logger.info("%s job stopped by user", kind)
                else:
                    engine.run_loop(stop_event=self._stop)
                    payload = {"stopped": True}
                with self._lock:
                    self._last_result = payload
        except Exception as exc:  # noqa: BLE001
            from .security import redact

            message = redact(str(exc))
            logger.info("job %s ended with error: %s", kind, message)
            # 421 时把关键诊断摘要一并写进「上次结果」，不用再翻日志
            if "421" in message or "访问受限" in message:
                message += "\n【诊断】" + self._diag_summary()
            with self._lock:
                self._last_error = message
            # 只有确属会话/凭证问题才清号；否则一次瞬时错误会把刚建好的
            # 会话删掉，用户刚登录就被退回重新登录。
            if (
                isinstance(exc, AuthRequiredError)
                and self._on_auth_error is not None
                and _looks_like_session_error(str(exc))
            ):
                try:
                    self._on_auth_error(str(exc))
                except Exception:  # noqa: BLE001 - 登出失败不能掩盖原错误
                    logger.info("session expiry cleanup failed: %s", exc)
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
            try:
                self._progress.report(phase="verify", done=True)
            except Exception:  # noqa: BLE001
                pass


def _user_agent_of(api) -> str:
    """当前请求用的 User-Agent（诊断用）。"""

    try:
        session = getattr(api, "session", None)
        headers = getattr(session, "headers", None) or {}
        return str(headers.get("User-Agent", ""))[:80]
    except Exception:  # noqa: BLE001
        return ""


def _terms_pending(api) -> bool:
    """是否因未接受新条款而受限（需去浏览器登录 icloud.com 处理）。"""

    try:
        data = getattr(api, "data", None) or {}
        return bool(data.get("termsUpdateNeeded"))
    except Exception:  # noqa: BLE001
        return False


class AppWebApp(LoginWebApp):
    """LoginWebApp plus config editing, job control and live status."""

    def __init__(
        self,
        config: Config,
        config_path: str,
        *,
        media_scanner_factory=None,
        on_auto_schedule=None,
        on_auto_cancel=None,
        gallery_refresh=None,
    ) -> None:
        super().__init__(config, config_path)
        self._gallery_refresh = gallery_refresh
        self.session_notice: str | None = None
        # WorkManager 调度钩子（Android 侧注入）；桌面/测试留空即不调度
        self._on_auto_schedule = on_auto_schedule
        self._on_auto_cancel = on_auto_cancel
        self.controller = SyncController(
            config_path,
            backend_factory=lambda cfg: PyiCloudBackend(
                cfg, api=self.authenticated_api
            ),
            media_scanner_factory=media_scanner_factory,
            on_auth_error=self._expire_session,
            gallery_refresh=gallery_refresh,
        )

    def _sync_auto_schedule(self) -> None:
        """按当前子开关注册/更新 WorkManager 周期任务。"""

        hook = self._on_auto_schedule
        if hook is None:
            return
        try:
            if self.config.auto_sync:
                try:
                    hook(
                        self.config.auto_interval_hours,
                        self.config.auto_wifi_only,
                        self.config.auto_charging_only,
                    )
                except TypeError:
                    # 兼容只接受 (interval_hours, wifi_only) 的旧回调
                    hook(self.config.auto_interval_hours, self.config.auto_wifi_only)
            elif self._on_auto_cancel is not None:
                self._on_auto_cancel()
        except Exception as error:  # noqa: BLE001
            logger.info("auto schedule sync failed: %s", error)

    @staticmethod
    def _cookie_jar_report_safe(api) -> dict:
        """CookieJar 的域列表与键名（不打印值）。"""

        try:
            from .pyicloud_backend import cookie_jar_report

            return cookie_jar_report(api) if api is not None else {}
        except Exception:  # noqa: BLE001
            return {}

    def _diag_summary(self) -> str:
        """一行关键诊断：分区/端点/票据/区域，421 时直接可见。"""

        try:
            api = getattr(self, "authenticated_api", None)
            endpoint = str(getattr(api, "_setup_endpoint", "") or "-")
            partition = str(getattr(api, "_igsync_partition", "") or "-")
            tickets = self._cookie_presence_safe(api)
            got = ",".join(k.split("-")[-1] for k, v in tickets.items() if v) or "无"
            region = str(getattr(self.config, "region", "auto") or "auto")
            extra = ""
            if _terms_pending(api):
                extra = " 且检测到未接受新条款：请先在浏览器登录 icloud.com 检查并接受最新条款"
            return (
                f"setup={endpoint} partition={partition} "
                f"region={region} 已获票据={got}{extra}"
            )
        except Exception:  # noqa: BLE001
            return "诊断不可用"

    @staticmethod
    def _cookie_presence_safe(api) -> dict:
        """关键 webauth 票是否存在（只布尔/键名）。"""

        try:
            from .pyicloud_backend import _cookie_presence

            return _cookie_presence(api) if api is not None else {}
        except Exception:  # noqa: BLE001
            return {}

    def _cookie_report(self, config) -> dict:
        """只输出布尔与键名/域，绝不输出 cookie 值。

        用于确认「重启 / 覆盖安装后关键会话 cookie 是否还在磁盘上」。
        """

        required = (
            "X-APPLE-WEBAUTH-TOKEN",
            "X-APPLE-WEBAUTH-USER",
            "X-APPLE-ID-SESSION-TOKEN",
        )
        names: set = set()
        domains: set = set()
        try:
            from http.cookiejar import LWPCookieJar

            directory = Path(config.cookie_dir)
            if directory.is_dir():
                for path in directory.glob("*.cookiejar"):
                    jar = LWPCookieJar(str(path))
                    try:
                        jar.load(ignore_discard=True, ignore_expires=True)
                    except Exception:  # noqa: BLE001
                        continue
                    for cookie in jar:
                        names.add(cookie.name)
                        if cookie.domain:
                            domains.add(cookie.domain)
        except Exception:  # noqa: BLE001
            pass
        return {
            "required": {k: (k in names) for k in required},
            "cookie_count": len(names),
            "domains": sorted(domains),
            "region": getattr(config, "region", ""),
        }

    def _expire_session(self, reason: str) -> None:
        """会话失效：清掉 Cookie 与绑定账号，直接退回重新登录。"""

        logger.info("session expired, clearing it: %s", reason)
        try:
            self.logout()
        except Exception:  # noqa: BLE001
            pass
        try:
            fresh = load_config(self.config_path)
            fresh.apple_id = ""
            save_config(fresh, self.config_path)
            self.config = fresh
        except Exception:  # noqa: BLE001
            pass
        self.session_notice = "会话已过期，请重新登录"
        self.last_success = None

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
            "gallery_only": bool(config.gallery_only),
            "dedupe_mode": config.dedupe_mode,
            "download_media_types": list(config.download_media_types),
            "download_since_days": config.download_since_days,
            "recent_days": config.recent_days,
            "min_free_bytes": config.min_free_bytes,
            "auto_sync": config.auto_sync,
            "auto_wifi_only": config.auto_wifi_only,
            "auto_charging_only": config.auto_charging_only,
            "auto_interval_hours": config.auto_interval_hours,
        }
        data.update(self.controller.status())
        from . import __version__ as _version

        data["version"] = _version
        last_error = str(data.get("last_error") or "")
        data["library_restricted"] = "照片库访问受限" in last_error
        # 缺信任票据与 421 不同：会话文件还在（界面显示已登录），
        # 但 Apple 没发 web 票；必须重新走密码+验证码，不能只重试。
        needs_relogin = (
            "信任票据" in last_error
            or "X-APPLE-WEBAUTH-TOKEN" in last_error
            or "会话已过期" in last_error
        )
        data["needs_relogin"] = needs_relogin
        data["adp_suspected"] = data["library_restricted"]
        data["cookies"] = self._cookie_report(config)
        # 覆盖安装/重启后旧文件权限可能被还原，读状态时顺手收紧
        try:
            from .security import harden_tree

            harden_tree(config.cookie_dir)
            harden_tree(config.state_dir)
        except Exception:  # noqa: BLE001
            pass
        # 二.4：当前 setup 端点 + 是否做过分区切换，421 时一眼看出分区问题
        api = getattr(self, "authenticated_api", None)
        data["setup_endpoint"] = str(getattr(api, "_setup_endpoint", "") or "")
        data["endpoint_switched"] = bool(
            getattr(api, "_igsync_original_endpoint", "")
        )
        data["requires_2sa"] = bool(
            getattr(api, "requires_2sa", False)
        ) if api is not None else False
        # P0-6 诊断：web 会话状态序列、分片探测记录（只含主机名/状态码/序号）
        data["web_home"] = str(getattr(api, "_igsync_web_home", "") or "")
        data["web_session_codes"] = list(
            getattr(api, "_igsync_web_codes", []) or []
        )
        data["shard_tried"] = list(getattr(api, "_igsync_shard_tried", []) or [])
        data["shard_redirected"] = bool(
            getattr(api, "_igsync_shard_redirected", False)
        )
        data["trusted_session"] = bool(
            getattr(api, "is_trusted_session", False)
        ) if api is not None else False
        # 分区：x-apple-user-partition 实际值 + 当前 setup 端点，定位 421 路由
        data["partition"] = str(getattr(api, "_igsync_partition", "") or "")
        data["web_tickets"] = self._cookie_presence_safe(api)
        data["region"] = str(getattr(config, "region", "") or "")
        data["cookie_jar"] = self._cookie_jar_report_safe(api)
        data["user_agent"] = _user_agent_of(api)
        data["terms_pending"] = _terms_pending(api)
        if needs_relogin:
            if not self.session_notice:
                self.session_notice = (
                    "会话缺少 iCloud 信任票据，请重新登录并在验证码步骤完成验证"
                )
        elif data.get("session_exists"):
            self.session_notice = None
        data["session_notice"] = self.session_notice
        try:
            usage = shutil.disk_usage(config.mirror_dir or str(Path.home()))
            data["space"] = {"free": usage.free, "total": usage.total}
        except OSError:
            data["space"] = None
        last_sync = None
        remote_index = {
            "initialized": False,
            "listed_at": None,
            "checked_at": None,
        }
        try:
            if Path(config.state_db_path).exists():
                state = State(config.state_db_path, readonly=True)
                try:
                    last_sync = state.meta_get("last_sync_at")
                    remote_index = {
                        "initialized": state.meta_get("remote_initialized") == "1",
                        "listed_at": state.meta_get("remote_listed_at"),
                        "checked_at": state.meta_get("remote_checked_at"),
                    }
                finally:
                    state.close()
        except Exception:  # noqa: BLE001
            pass
        data["last_sync_at"] = last_sync
        data["remote_index"] = remote_index
        # 上传来源透明化：让「待上传 N」能对应到明确的相册清单或目录数
        manifest = Path(config.state_dir) / "gallery_media.txt"
        try:
            gallery_count = (
                sum(1 for line in manifest.read_text(encoding="utf-8").splitlines() if line.strip())
                if manifest.is_file() else 0
            )
        except OSError:
            gallery_count = 0
        data["upload_source"] = {
            "gallery_only": bool(config.gallery_only),
            "gallery_manifest_count": gallery_count,
            "upload_dir_count": len(config.upload_dirs),
        }
        data["selfcheck"] = self.self_check()
        return data

    def self_check(self) -> dict[str, Any]:
        """环境自检；由安卓桥提供，桌面端给出可读的降级说明。"""

        try:
            from igsync_app import self_check as _check  # type: ignore[import-not-found]
        except Exception:  # noqa: BLE001 - desktop / tests have no bridge
            return {
                "java_load": "不适用",
                "java_detail": "桌面环境无安卓桥",
                "native_lib_dir": "",
                "libffi_file": "不适用",
                "symbol": "不适用",
                "ctypes_import": "不适用",
            }
        try:
            return _check()
        except Exception as error:  # noqa: BLE001
            return {"java_load": "自检失败", "java_detail": str(error)}

    def logs(self, after: int = 0) -> dict[str, Any]:
        return self.controller.logs(after)

    # ---- directory helpers ---------------------------------------------
    def dir_check(self, path: str) -> dict[str, Any]:
        """Report whether a mirror directory exists and is usable.

        Purely local: no network, no side effects. The UI uses this to offer
        creating a missing directory instead of failing at sync time.
        """

        raw = (path or "").strip()
        if not raw:
            return {"path": "", "exists": False, "error": "路径为空"}
        if not os.path.isabs(raw):
            return {"path": raw, "exists": False, "error": "需绝对路径"}
        target = Path(raw)
        exists = target.exists()
        if exists and not target.is_dir():
            return {
                "path": raw, "exists": True, "is_dir": False,
                "writable": False, "error": "该路径是文件，不是目录",
            }
        parent = target.parent
        return {
            "path": raw,
            "exists": exists,
            "is_dir": exists,
            "writable": os.access(target, os.W_OK) if exists else False,
            "parent_writable": os.access(parent, os.W_OK) if parent.exists() else False,
            "error": None,
        }

    def dir_mkdir(self, path: str) -> dict[str, Any]:
        raw = (path or "").strip()
        if not os.path.isabs(raw):
            raise WebError("需绝对路径。")
        try:
            Path(raw).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise WebError(f"创建目录失败：{exc}") from exc
        return self.dir_check(raw)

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
        if "gallery_only" in data:
            config.gallery_only = bool(data["gallery_only"])
        if "dedupe_mode" in data:
            mode = str(data["dedupe_mode"]).strip().lower()
            if mode not in {"balanced", "strict"}:
                raise WebError("去重策略只能是 balanced 或 strict。")
            config.dedupe_mode = mode
        if "download_media_types" in data:
            raw = data["download_media_types"]
            if not isinstance(raw, list):
                raise WebError("媒体类型格式无效。")
            items = [str(item).lower() for item in raw]
            if any(item not in {"image", "video"} for item in items):
                raise WebError("媒体类型只能是 image / video。")
            config.download_media_types = items
        if "recent_days" in data:
            raw = data["recent_days"]
            try:
                value = float(raw)
            except (TypeError, ValueError) as exc:
                raise WebError("最近天数无效。") from exc
            if not 1 <= value <= 3650:
                raise WebError("最近天数需在 1 到 3650 天之间。")
            config.recent_days = value
        if "download_since_days" in data:
            raw = data["download_since_days"]
            if raw in (None, "", 0, "0"):
                config.download_since_days = None
            else:
                try:
                    value = float(raw)
                except (TypeError, ValueError) as exc:
                    raise WebError("天数无效。") from exc
                if not 1 <= value <= 3650:
                    raise WebError("最近天数需在 1 到 3650 天之间。")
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
        if "auto_wifi_only" in data:
            config.auto_wifi_only = bool(data["auto_wifi_only"])
        if "auto_charging_only" in data:
            config.auto_charging_only = bool(data["auto_charging_only"])
        if "auto_interval_hours" in data:
            from igsync.scheduler import normalize_interval_hours

            config.auto_interval_hours = normalize_interval_hours(
                data["auto_interval_hours"]
            )
        try:
            save_config(config, self.config_path)
        except SyncError as exc:
            raise WebError(str(exc)) from exc
        self.config = load_config(self.config_path)
        self._sync_auto_schedule()
        return self.status()

    # ---- jobs ---------------------------------------------------------
    def start_job(self, kind: str) -> dict[str, Any]:
        return self.controller.start(kind)

    def stop_job(self) -> dict[str, Any]:
        return self.controller.stop()

    def cloud_list(
        self,
        *,
        offset: int = 0,
        limit: int = 40,
        media_type: str = "all",
        query: str = "",
    ) -> dict[str, Any]:
        """应用内「云端」页：分页浏览 iCloud 照片图库索引（只读本地状态库）。"""

        config = load_config(self.config_path)
        kind = (media_type or "all").strip().lower()
        if kind not in {"all", "image", "video"}:
            kind = "all"
        try:
            offset = max(0, int(offset))
        except (TypeError, ValueError):
            offset = 0
        try:
            limit = max(1, min(100, int(limit)))
        except (TypeError, ValueError):
            limit = 40
        if not Path(config.state_db_path).is_file():
            return {
                "items": [], "total": 0, "offset": offset, "limit": limit,
                "media_type": kind, "query": query,
            }
        try:
            state = State(config.state_db_path, readonly=True)
        except Exception as exc:  # noqa: BLE001
            raise WebError(f"无法读取云端索引：{exc}") from exc
        try:
            total, items = state.list_remote_assets_page(
                offset=offset,
                limit=limit,
                media_type=None if kind == "all" else kind,
                query=query,
            )
        except Exception as exc:  # noqa: BLE001
            raise WebError(f"无法读取云端索引：{exc}") from exc
        finally:
            state.close()
        for item in items:
            relation = item.pop("relation", None)
            local_path = item.pop("local_path", None)
            if relation == "downloaded":
                status_text = "已下载"
            elif relation in {"matched", "uploaded", "recovered"}:
                status_text = "已上传" if relation == "uploaded" else "本地已有"
            else:
                status_text = "仅云端"
            item["status"] = status_text
            item["relation"] = relation
            item["local_path"] = local_path
        return {
            "items": items,
            "total": total,
            "offset": offset,
            "limit": limit,
            "media_type": kind,
            "query": query,
        }

    def cloud_thumb(self, asset_id: str) -> tuple[bytes, str] | None:
        """云端条目的缩略图：本地文件 / 缓存优先，否则按需拉取 iCloud 小图。"""

        if not asset_id or len(asset_id) > 128:
            return None
        try:
            return get_cloud_thumb(self.config, self.authenticated_api, asset_id)
        except Exception as exc:  # noqa: BLE001 - 单张失败不影响清单浏览
            logger.info("cloud thumb failed for %s: %s", asset_id, exc)
            return None

    def cloud_preview(self, asset_id: str) -> tuple[bytes, str, str] | None:
        """点击条目后的大图/原视频：本地文件优先，否则按需拉取 iCloud 原图。"""

        if not asset_id or len(asset_id) > 128:
            return None
        try:
            return get_cloud_preview(self.config, self.authenticated_api, asset_id)
        except Exception as exc:  # noqa: BLE001 - 单张失败不影响浏览
            logger.info("cloud preview failed for %s: %s", asset_id, exc)
            return None

    def _clear_last_error(self) -> None:
        """登录/验证码成功后清掉旧的缺票错误，避免状态页继续弹重新登录。"""

        try:
            with self.controller._lock:  # noqa: SLF001 - 同模块协作
                self.controller._last_error = None
        except Exception:  # noqa: BLE001
            pass

    def login(self, email: str, password: str, region: str) -> dict[str, Any]:
        result = super().login(email, password, region)
        if result.get("ok"):
            self._clear_last_error()
        return result

    def verify_2fa(self, code: str) -> dict[str, Any]:
        result = super().verify_2fa(code)
        if result.get("ok"):
            self._clear_last_error()
        return result

    def verify_2sa(self, code: str) -> dict[str, Any]:
        result = super().verify_2sa(code)
        if result.get("ok"):
            self._clear_last_error()
        return result

    def logout(self) -> dict[str, Any]:
        # 注销登录要一并注销周期任务，否则下次 tick 还会拉起同步
        if self._on_auto_cancel is not None:
            try:
                self._on_auto_cancel()
            except Exception as error:  # noqa: BLE001
                logger.info("auto cancel on logout failed: %s", error)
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
        if not self._host_allowed():
            self._send(403, b"<h1>403</h1>", "text/html; charset=utf-8")
            return
        parsed = urlsplit(self.path)
        if parsed.path in {"/", "/index.html"}:
            token = parse_qs(parsed.query).get("t", [None])[0]
            if token is not None and hmac.compare_digest(str(token), self.app.token):
                self._send(
                    302,
                    b"",
                    "text/plain; charset=utf-8",
                    extra={"Location": "/", **self._cookie_headers()},
                )
                return
            # 首跳用地址栏 fragment 携带令牌（浏览器不会发给服务器），
            # 由前端 POST /api/session 换取 HttpOnly Cookie。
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
        if parsed.path == "/api/dir/check":
            if not self._authorized():
                self._forbidden()
                return
            raw_path = parse_qs(parsed.query).get("path", [""])[0]
            self._json(200, self.app.dir_check(raw_path))
            return
        if parsed.path == "/api/cloud":
            if not self._authorized():
                self._forbidden()
                return
            qs = parse_qs(parsed.query)
            raw_offset = qs.get("offset", ["0"])[0]
            raw_limit = qs.get("limit", ["40"])[0]
            try:
                offset = int(raw_offset)
                limit = int(raw_limit)
            except ValueError:
                self._json(400, {"error": "分页参数无效"})
                return
            try:
                self._json(
                    200,
                    self.app.cloud_list(
                        offset=offset,
                        limit=limit,
                        media_type=qs.get("type", ["all"])[0],
                        query=qs.get("q", [""])[0],
                    ),
                )
            except WebError as error:
                self._json(400, {"error": str(error)})
            except Exception as error:  # noqa: BLE001 - 必须回 JSON，否则页面会一直「加载中」
                logger.exception("cloud list failed")
                self._json(500, {"error": "读取云端清单失败：" + str(error)})
            return
        if parsed.path == "/api/cloud/thumb":
            if not self._authorized():
                self._forbidden()
                return
            asset_id = parse_qs(parsed.query).get("asset_id", [""])[0].strip()
            result = self.app.cloud_thumb(asset_id)
            if result is None:
                self._send(204, b"", "image/jpeg")
                return
            data, ctype = result
            self._send(
                200, data, ctype, extra={"Cache-Control": "private, max-age=604800"}
            )
            return
        if parsed.path == "/api/cloud/preview":
            if not self._authorized():
                self._forbidden()
                return
            asset_id = parse_qs(parsed.query).get("asset_id", [""])[0].strip()
            result = self.app.cloud_preview(asset_id)
            if result is None:
                self._send(204, b"", "application/octet-stream")
                return
            data, ctype, ext = result
            headers = {
                "Cache-Control": "private, max-age=604800",
                "X-Content-Type-Options": "nosniff",
            }
            # 视频支持 Range，Webview/浏览器 <video> 才能拖动进度。
            range_header = self.headers.get("Range", "")
            if str(ctype).startswith("video/") and range_header.startswith("bytes="):
                try:
                    spec = range_header.split("=", 1)[1].split("-", 1)
                    start = int(spec[0]) if spec[0] else 0
                    end = int(spec[1]) if spec[1] else len(data) - 1
                    start = max(0, min(start, len(data) - 1))
                    end = max(start, min(end, len(data) - 1))
                    chunk = data[start : end + 1]
                    headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
                    headers["Accept-Ranges"] = "bytes"
                    self._send(206, chunk, ctype, extra=headers)
                    return
                except (ValueError, IndexError):
                    pass
            headers["Accept-Ranges"] = "bytes"
            self._send(200, data, ctype, extra=headers)
            return
        super().do_GET()

    def do_POST(self) -> None:  # noqa: N802
        if not self._host_allowed():
            self._json(403, {"error": "Host 不在允许列表"})
            return
        if not self._origin_allowed():
            self._json(403, {"error": "跨站请求被拒绝"})
            return
        path = urlsplit(self.path).path
        mine = {
            "/api/config",
            "/api/plan",
            "/api/sync",
            "/api/auto/start",
            "/api/auto/stop",
            "/api/stop",
            "/api/logout",
            "/api/dir/mkdir",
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
            elif path in {"/api/auto/stop", "/api/stop"}:
                self._json(200, self.app.stop_job())
            elif path == "/api/logout":
                self._json(200, self.app.logout())
            elif path == "/api/dir/mkdir":
                self._json(200, self.app.dir_mkdir(str(data.get("path", ""))))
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
        on_auto_schedule=None,
        on_auto_cancel=None,
        gallery_refresh=None,
    ) -> None:
        self.config = config
        self.config_path = config_path
        self.port = port
        self.app = AppWebApp(
            config,
            config_path,
            media_scanner_factory=media_scanner_factory,
            on_auto_schedule=on_auto_schedule,
            on_auto_cancel=on_auto_cancel,
            gallery_refresh=gallery_refresh,
        )
        self.httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/#t={self.app.token}"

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
<script>
try {
  var t = localStorage.getItem("igsync-theme") || "system";
  if (t !== "system") document.documentElement.dataset.theme = t;
} catch (e) { /* 无 localStorage 时跟随系统 */ }
</script>
<style>
/* 4 级字号：metric / title / body / cap —— 全页不再有第五级 */
:root { --fs-metric:20px; --fs-title:16px; --fs-body:14px; --fs-cap:12px;
        --bg:#f6f6f7; --card:#fff; --text:#141416; --muted:#75757c;
        --line:#e6e6e9; --hair:rgba(0,0,0,.09);
        --primary:#2563eb; --ok:#16a34a; --warn:#f59e0b; --danger:#dc2626;
        --r-card:16px; --r-ctl:12px; --s1:8px; --s2:12px; --s3:16px; --s4:24px;
        --shadow:0 1px 2px rgba(0,0,0,.04);
        /* 动效语言：快反馈 / 视图过渡，遵循 Material 强调减速曲线 */
        --ease-std:cubic-bezier(.2,0,0,1); --dur-fast:140ms; --dur-med:220ms; }
/* 深色用蓝灰而非纯黑：纯黑高对比对畏光/暗光不友好（低对比模式研究）。
   深度用「色调叠加」表示而非阴影 —— 阴影在深色里几乎不可见，是渲染假象。 */
:root[data-theme="dark"] { --bg:#131418; --card:#1c1d23; --card2:#232430;
  --text:#e9eaee; --muted:#9a9aa4; --line:#2c2d35; --hair:rgba(255,255,255,.11);
  --primary:#7cb0f6; --ok:#5fd695; --warn:#f2c14e; --danger:#f27979;
  --shadow:0 1px 2px rgba(0,0,0,.28); }
:root[data-theme="dark"] .card, :root[data-theme="dark"] section.card {
  box-shadow:none; border-color:var(--line); }
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) { --bg:#131418; --card:#1c1d23;
    --card2:#232430; --text:#e9eaee; --muted:#9a9aa4; --line:#2c2d35;
    --hair:rgba(255,255,255,.11); --primary:#7cb0f6; --ok:#5fd695;
    --warn:#f2c14e; --danger:#f27979; --shadow:0 1px 2px rgba(0,0,0,.28); }
}
* { box-sizing:border-box; }
html { -webkit-text-size-adjust:100%; }
body { margin:0; background:var(--bg); color:var(--text);
       font:var(--fs-body)/1.55 system-ui,-apple-system,"PingFang SC","Noto Sans SC",sans-serif; }
/* 底部留出固定导航栏 + 手势区高度，避免设置页末尾说明被遮住 */
main { max-width:560px; margin:0 auto;
       padding:0 var(--s3) calc(78px + env(safe-area-inset-bottom)); }
[hidden] { display:none !important; }

/* ---- 顶部 ---- */
header { position:sticky; top:0; z-index:30; max-width:560px; margin:0 auto;
         display:flex; align-items:center; gap:10px; padding:14px var(--s3) 10px;
         background:color-mix(in srgb, var(--bg) 92%, transparent);
         backdrop-filter:blur(10px); }
header h1 { margin:0; font-size:var(--fs-title); font-weight:650; letter-spacing:.2px; }
header .sub { font-size:var(--fs-cap); color:var(--muted); margin-top:1px; }
#headline { max-width:560px; margin:0 auto; padding:0 var(--s3) 4px;
            font-size:var(--fs-cap); color:var(--muted); }

/* 账号胶囊 */
.avatar { display:inline-flex; align-items:center; justify-content:center;
  width:19px; height:19px; border-radius:50%; flex:0 0 auto;
  background:var(--line); color:var(--text); font-size:11px; font-weight:700;
  border:1px solid var(--hair); }
.acct { position:relative; margin-left:auto; }
.pill { display:inline-flex; align-items:center; gap:7px; min-height:34px;
        padding:0 13px; border-radius:99px; border:1px solid var(--line);
        background:var(--card); color:var(--muted); font:inherit;
        font-size:var(--fs-cap); font-weight:600; cursor:pointer; }
.pill::after { content:"▾"; font-size:9px; opacity:.55; }
.pill.on { color:var(--text); border-color:var(--hair); }
.pill.wait { color:var(--warn); border-color:color-mix(in srgb, var(--warn) 40%, transparent); }
.pill .dot { width:7px; height:7px; border-radius:50%; background:var(--ok); }
.acct-menu { position:absolute; right:0; top:calc(100% + 8px); z-index:40;
             min-width:200px; padding:5px; background:var(--card);
             border:1px solid var(--line); border-radius:var(--r-ctl);
             box-shadow:0 10px 30px rgba(0,0,0,.14); }
.acct-head { padding:8px 10px; font-size:var(--fs-cap); color:var(--muted);
             border-bottom:1px solid var(--line); margin-bottom:4px; }
.acct-item { display:block; width:100%; min-height:40px; padding:0 10px; margin:0;
             text-align:left; font:inherit; font-size:var(--fs-body);
             background:transparent; color:var(--text); border:0;
             border-radius:8px; cursor:pointer; }
.acct-item:hover { background:var(--bg); }
.acct-item.danger { color:var(--danger); }

/* ---- 卡片 ---- */
section.card { background:var(--card); border:1px solid var(--line);
               border-radius:var(--r-card); box-shadow:var(--shadow);
               padding:var(--s3); margin-top:var(--s3);
               transition:box-shadow .18s ease, border-color .18s ease; }
@media (hover:hover) {
  section.card:hover { border-color:color-mix(in srgb, var(--primary) 22%, var(--line)); }
}
h2.sec { margin:0 0 var(--s2); font-size:var(--fs-title); font-weight:650;
         display:flex; align-items:center; gap:8px; }
h3.sub { margin:var(--s3) 0 var(--s1); font-size:var(--fs-cap); font-weight:600;
         color:var(--muted); letter-spacing:.4px; text-transform:none; }
p { margin:6px 0; }
.muted { color:var(--muted); font-size:var(--fs-cap); }
.hint { color:var(--muted); font-size:var(--fs-cap); line-height:1.6; }

/* ---- 状态：2×2 + 0.5px 分隔线，不套灰卡 ---- */
.stat-grid { display:grid; grid-template-columns:1fr 1fr; }
.stat-cell { padding:13px 4px; border-top:.5px solid var(--hair);
             border-left:.5px solid var(--hair); min-width:0; }
.stat-cell:nth-child(odd) { border-left:0; padding-left:0; }
.stat-cell:nth-child(-n+2) { border-top:0; padding-top:2px; }
.stat-cell .k { font-size:var(--fs-cap); color:var(--muted); }
.stat-cell .v { font-size:var(--fs-metric); font-weight:640; margin-top:3px;
                font-variant-numeric:tabular-nums; white-space:nowrap;
                letter-spacing:-.2px; }
.stat-cell .v.tight { font-size:16px; letter-spacing:-.2px; }
.stat-cell .breakdown { margin-top:4px; color:var(--muted); font-weight:400;
  font-size:var(--fs-cap); line-height:1.45; overflow-wrap:anywhere; }
.stat-line { display:flex; flex-wrap:wrap; gap:4px 14px; margin-top:var(--s2);
             padding-top:11px; border-top:.5px solid var(--hair);
             font-size:var(--fs-cap); color:var(--muted);
             font-variant-numeric:tabular-nums; }
.stat-line b { color:var(--text); font-weight:600; }

/* 徽章 */
.badge { display:inline-block; padding:2px 9px; border-radius:99px;
         font-size:var(--fs-cap); font-weight:600; background:var(--line);
         color:var(--muted); white-space:nowrap; }
.badge.run { background:color-mix(in srgb, var(--primary) 14%, transparent); color:var(--primary); }
.badge.err { background:color-mix(in srgb, var(--danger) 12%, transparent); color:var(--danger); }
.badge.ok { background:color-mix(in srgb, var(--ok) 14%, transparent); color:var(--ok); }
.badge.wait { background:color-mix(in srgb, var(--warn) 16%, transparent); color:var(--warn); }

/* ---- 进度 ---- */
#progress { margin-top:var(--s3); }
#progress .track { height:5px; border-radius:99px; background:var(--line); overflow:hidden; }
#progress .bar { height:100%; width:0; border-radius:99px; background:var(--primary);
                 transition:width .4s ease; }
#progress.busy .bar { width:38%; animation:slide 1.6s ease-in-out infinite; }
@keyframes slide { 0% { margin-left:-38%; } 100% { margin-left:100%; } }
#progress .p-head, #progress .p-foot { display:flex; justify-content:space-between;
  gap:10px; font-size:var(--fs-cap); color:var(--muted);
  font-variant-numeric:tabular-nums; }
#progress .p-head { margin-bottom:6px; }
#progress .p-head span:first-child { color:var(--text); font-weight:650;
  font-size:var(--fs-body); }
#progress .p-file { margin-top:6px; font-size:var(--fs-cap); color:var(--muted);
  font-family:ui-monospace,Menlo,Consolas,monospace; overflow:hidden;
  text-overflow:ellipsis; white-space:nowrap; }
#progress .p-foot { margin-top:4px; }
#progress .p-foot .warn { color:var(--warn); font-weight:600; }

/* ---- 表单 ---- */
label { display:block; margin-top:var(--s2); font-size:var(--fs-cap);
        color:var(--muted); }
input, select, textarea { width:100%; margin-top:6px; padding:11px 12px;
  font:inherit; font-size:var(--fs-body); color:var(--text); background:var(--card);
  border:1px solid var(--line); border-radius:var(--r-ctl); }
textarea { min-height:76px; resize:vertical; font-family:ui-monospace,Menlo,Consolas,monospace;
           font-size:var(--fs-cap); line-height:1.7; }
input:focus, select:focus, textarea:focus { outline:none; border-color:var(--primary);
  box-shadow:0 0 0 3px color-mix(in srgb, var(--primary) 18%, transparent); }
/* 键盘可达：焦点环用 primary 描边，不靠阴影（深色里阴影不可见） */
:where(button, a, input, select, textarea, [tabindex]):focus-visible {
  outline:2px solid var(--primary); outline-offset:2px; border-radius:var(--r-ctl); }
:where(button, .pill, .chipbtn):focus:not(:focus-visible) { outline:none; }
/* 触摸状态层（M3）：按压轻微收拢，松开回弹 */
button:active:not(:disabled), .chipbtn:active { transform:scale(.975); }
button, .chipbtn { transition:transform .12s ease, background .15s ease,
  border-color .15s ease, color .15s ease; }
input:disabled, select:disabled, textarea:disabled { opacity:.5; background:var(--bg); }
input.bad { border-color:var(--danger); }
input[type=number] { font-variant-numeric:tabular-nums; }
.field-note { font-size:var(--fs-cap); color:var(--muted); margin-top:5px; min-height:1em; }
.field-note.bad { color:var(--danger); }
.field-note.warn { color:var(--warn); }

/* ---- 按钮：每屏至多 1 个实心主按钮 ---- */
.actions { display:flex; flex-wrap:wrap; gap:var(--s1); margin-top:var(--s3); }
.linkbtn { display:inline-block; margin-top:8px; padding:4px 0; background:none;
           border:0; color:var(--primary); font-weight:600; min-height:32px; }
.cloud-list { margin-top:8px; }
.cloud-item { display:flex; gap:10px; align-items:flex-start; padding:9px 0;
              border-bottom:1px solid var(--line); }
.cloud-ico { flex:0 0 auto; position:relative; overflow:hidden; width:44px;
             height:44px; border-radius:8px; background:var(--line);
             display:flex; align-items:center; justify-content:center;
             font-size:17px; color:var(--muted); }
.cloud-thumb { position:absolute; inset:0; width:100%; height:100%;
               object-fit:cover; display:block; opacity:0;
               transition:opacity var(--dur-med) ease; }
.cloud-thumb.ready { opacity:1; }
/* 缩略图未到位时的柔和骨架微光，加载完成或失败后立即撤掉 */
.cloud-ico.loading::before { content:""; position:absolute; inset:0;
  background:linear-gradient(100deg, transparent 18%,
    color-mix(in srgb, var(--text) 9%, transparent) 50%, transparent 82%);
  background-size:220% 100%; animation:shimmer 1.4s linear infinite; }
@keyframes shimmer { from { background-position:220% 0; } to { background-position:-220% 0; } }
.cloud-main { min-width:0; flex:1 1 auto; }
.cloud-name { font-weight:600; word-break:break-all; }
.cloud-sub { color:var(--muted); font-size:var(--fs-cap); margin-top:2px; }
.cloud-empty { color:var(--muted); padding:18px 0; text-align:center; }
.cloud-item { cursor:pointer; }
.cloud-item:active { background:color-mix(in srgb, var(--primary) 8%, transparent); }
/* 全屏查看器：点击云端条目后显示大图/视频 */
.viewer { position:fixed; inset:0; z-index:80; display:flex; flex-direction:column;
  background:rgba(0,0,0,.94); color:#fff; }
.viewer[hidden] { display:none; }
.viewer-bar { display:flex; align-items:center; gap:10px; padding:10px 14px;
  padding-top:calc(10px + env(safe-area-inset-top)); flex:0 0 auto; }
.viewer-title { flex:1; min-width:0; font-size:14px; white-space:nowrap;
  overflow:hidden; text-overflow:ellipsis; }
.viewer-btn { min-height:40px; min-width:44px; padding:0 12px; color:#fff;
  border:1px solid rgba(255,255,255,.35); background:rgba(255,255,255,.08); }
.viewer-stage { flex:1; min-height:0; display:flex; align-items:center;
  justify-content:center; position:relative; padding:0 8px 8px; }
.viewer-stage img, .viewer-stage video { max-width:100%; max-height:100%;
  object-fit:contain; border-radius:6px; }
.viewer-hint { color:rgba(255,255,255,.7); font-size:14px; text-align:center; padding:24px; }
.viewer-nav { position:absolute; top:50%; transform:translateY(-50%);
  min-width:48px; min-height:48px; font-size:22px;
  background:rgba(0,0,0,.45); border:1px solid rgba(255,255,255,.3); color:#fff; border-radius:50%; }
.viewer-prev { left:10px; }
.viewer-next { right:10px; }
button { display:inline-flex; align-items:center; justify-content:center;
  min-height:44px; padding:0 18px; font:inherit; font-size:var(--fs-body);
  font-weight:600; border-radius:var(--r-ctl); cursor:pointer;
  background:transparent; color:var(--text); border:1px solid var(--line); }
button.primary { background:var(--primary); border-color:var(--primary); color:#fff; }
button.danger { color:var(--danger); border-color:color-mix(in srgb, var(--danger) 40%, transparent); }
button:disabled { opacity:.4; cursor:not-allowed; }
button.busy { background:var(--line); border-color:var(--line); color:var(--muted); }
button.block { width:100%; }
.grow { flex:1; }

/* 范围选项：说明缩成一行 */
.radio-item { padding:11px 0; border-bottom:.5px solid var(--hair); }
.radio-item:last-of-type { border-bottom:0; }
.radio-top { display:flex; align-items:center; gap:9px; }
.radio-top input { width:auto; margin:0; accent-color:var(--primary); }
.radio-top label { margin:0; font-size:var(--fs-body); font-weight:600;
                   color:var(--text); cursor:pointer; }
.radio-desc { margin:3px 0 0 26px; font-size:var(--fs-cap); color:var(--muted);
              white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }

/* 开关 */
.switch { display:flex; align-items:center; justify-content:space-between; gap:10px;
          margin-top:var(--s3); padding:12px 0; border-top:.5px solid var(--hair); }
.switch .txt { font-size:var(--fs-body); font-weight:600; }
.switch .sub { font-size:var(--fs-cap); color:var(--muted); font-weight:400; margin-top:2px; }
.switch input { position:absolute; opacity:0; width:0; height:0; }
.switch .track { position:relative; flex:0 0 auto; width:44px; height:26px;
  border-radius:99px; background:var(--line); transition:background .18s; cursor:pointer; }
.switch .track::after { content:""; position:absolute; top:3px; left:3px; width:20px;
  height:20px; border-radius:50%; background:#fff; transition:transform .18s;
  box-shadow:0 1px 3px rgba(0,0,0,.3); }
.switch input:checked + .track { background:var(--primary); }
.switch input:checked + .track::after { transform:translateX(18px); }

/* 快捷路径：灰描边，不用蓝色芯片 */
.chips { display:flex; flex-wrap:wrap; gap:6px; margin-top:8px; }
.chipbtn { min-height:32px; padding:0 11px; font-size:var(--fs-cap); font-weight:600;
  border-radius:99px; background:transparent; color:var(--muted);
  border:1px solid var(--line); cursor:pointer; }
.chipbtn.on { background:var(--text); color:var(--card); border-color:var(--text); }

/* ---- 日志 ---- */
#log-box { display:block; margin:0; padding:10px; width:100%;
  box-sizing:border-box; max-height:56vh; overflow-y:auto; overflow-x:hidden;
  background:#101012; border:1px solid var(--line); border-radius:var(--r-ctl);
  color:#c9c9cf;
  font:11px/1.55 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  /* 块级纵向 + 允许长路径换行，但每条日志占独立整行，绝不竖排/多列 */
  white-space:pre-wrap; overflow-wrap:anywhere; word-break:normal;
  text-align:left; }
/* 每条日志独立成块：inline span 会让多条日志混流，长路径一断行就挤成竖排 */
#log-box > span, #log-box > div { display:block; min-width:0;
  max-width:100%; white-space:pre-wrap; overflow-wrap:anywhere; }
#log-box .INFO { color:#9a9aa2; }
#log-box .WARN { color:#fbbf24; }
#log-box .ERROR { color:#f87171; font-weight:600; }
#log-box .DEBUG { color:#6f6f77; }
#log-box.empty-log { display:flex; align-items:center; justify-content:center;
  min-height:120px; color:var(--muted); font-family:inherit;
  background:var(--card); }
/* 一旦有内容就回到块级纵向流，绝不让子项并排 */
#log-box:not(.empty-log) { display:block; }
#log-box:not(.empty-log) > * { display:block; min-width:0; max-width:100%; }
/* 浏览器自动填充会给输入框铺浅蓝底，统一掉 */
input:-webkit-autofill, input:-webkit-autofill:hover, input:-webkit-autofill:focus {
  -webkit-text-fill-color: var(--text);
  -webkit-box-shadow: 0 0 0 1000px var(--card) inset;
  box-shadow: 0 0 0 1000px var(--card) inset;
  border-color: var(--line);
  transition: background-color 9999s ease-in-out 0s;
}
.err-detail { margin-top:8px; font-size:var(--fs-cap); color:var(--muted); }
.err-detail summary { cursor:pointer; color:var(--muted); }
.err-detail pre { margin:6px 0 0; padding:9px 10px; background:var(--bg);
  border:1px solid var(--line); border-radius:8px; white-space:pre-wrap;
  word-break:break-all; font:11px/1.6 ui-monospace,Menlo,Consolas,monospace;
  max-height:160px; overflow:auto; }
.logbar { display:flex; flex-wrap:wrap; gap:var(--s1); margin-top:10px; }
.logbar button { flex:1 1 auto; min-height:38px; padding:0 10px; font-size:var(--fs-cap); }

#result-box { margin:0; padding:12px; background:var(--card);
  border:1px solid var(--line); border-radius:var(--r-ctl);
  font:var(--fs-cap)/1.8 ui-monospace,Menlo,Consolas,monospace;
  white-space:pre-wrap; word-break:break-word; }
#result-box.empty { font-family:inherit; color:var(--muted); text-align:center;
  padding:26px 12px; }
#result-box .k { color:var(--muted); }
#selfcheck-box { margin:10px 0 0; padding:11px; max-height:240px;
  overflow-y:auto; overflow-x:auto; background:var(--card);
  border:1px solid var(--line); border-radius:var(--r-ctl); white-space:pre-wrap;
  word-break:break-all; font:var(--fs-cap)/1.8 ui-monospace,Menlo,Consolas,monospace; }

/* 会话过期必须主动告知，不能只躺在日志里 */
.notice { max-width:560px; margin:0 auto 4px; padding:9px 12px;
  display:flex; align-items:center; gap:10px;
  font-size:var(--fs-cap); font-weight:600; line-height:1.5;
  background:color-mix(in srgb, var(--warn) 12%, var(--card));
  border:1px solid color-mix(in srgb, var(--warn) 45%, transparent);
  border-radius:var(--r-ctl); }
/* 421/过期提示较长，必须完整换行显示，不能被单行省略号裁掉 */
.notice span { flex:1; min-width:0; overflow-wrap:anywhere; white-space:normal; }
.notice.warn { background:color-mix(in srgb, var(--warn) 12%, var(--card));
  border-color:color-mix(in srgb, var(--warn) 45%, transparent); }
.notice button { flex:0 0 auto; min-height:36px; padding:0 14px; font-size:var(--fs-cap);
  background:var(--warn); border-color:var(--warn); color:#fff; }
/* 设置页两栏（最近天数/保留空间、下载目录/选择按钮）并排对齐 */
.row { display:flex; align-items:flex-end; gap:var(--s2); }
.row > div, .row > input { flex:1; min-width:0; }
.set-row { display:flex; align-items:center; justify-content:space-between;
  gap:10px; padding:11px 0; border-bottom:.5px solid var(--hair);
  font-size:var(--fs-body); }
.set-row:last-of-type { border-bottom:0; }
.set-row span { color:var(--muted); font-size:var(--fs-cap); }
.set-row b { font-weight:600; font-variant-numeric:tabular-nums;
  text-align:right; min-width:0; overflow:hidden; text-overflow:ellipsis; }
.optlist { display:flex; flex-direction:column; }
.opt { display:flex; align-items:center; gap:9px; padding:11px 0;
  border-bottom:.5px solid var(--hair); font-size:var(--fs-body);
  color:var(--text); cursor:pointer; margin:0; }
.opt:last-child { border-bottom:0; }
.opt input { width:auto; margin:0; accent-color:var(--primary); }
#message { min-height:1.2em; margin:var(--s2) 0 0; font-size:var(--fs-cap);
  white-space:pre-wrap; }
#message.error { color:var(--danger); }
#message.ok { color:var(--ok); }
/* 浮层里的提示必须醒目，否则用户看不到登录进行到哪一步 */
#login-msg { margin:0 0 var(--s3); padding:11px 13px; min-height:1.2em;
  font-size:var(--fs-body); font-weight:600; white-space:pre-wrap;
  background:var(--bg); border:1px solid var(--line);
  border-left:3px solid var(--muted); border-radius:var(--r-ctl); }
#login-msg:empty { display:none; }
#login-msg.error { color:var(--danger); border-left-color:var(--danger);
  background:color-mix(in srgb, var(--danger) 8%, var(--card)); }
#login-msg.ok { color:var(--ok); border-left-color:var(--ok);
  background:color-mix(in srgb, var(--ok) 8%, var(--card)); }

/* ---- 底部导航 ---- */
.tabbar { position:fixed; left:0; right:0; bottom:0; z-index:30; max-width:560px;
  margin:0 auto; display:flex; background:var(--card);
  border-top:1px solid var(--line); padding-bottom:env(safe-area-inset-bottom); }
.tab { flex:1; min-height:56px; display:flex; flex-direction:column;
  align-items:center; justify-content:center; gap:3px; border:0; background:transparent;
  color:var(--muted); font-size:var(--fs-cap); font-weight:600; cursor:pointer;
  border-radius:0; }
.tab .ico { font-size:16px; line-height:1; }
.tab.on { color:var(--text); }
.tab.on .ico { color:var(--primary); }

/* ---- 登录浮层（底部弹层） ---- */
.sheet { position:fixed; inset:0; z-index:60; display:flex; align-items:flex-end;
  justify-content:center; background:rgba(0,0,0,.42); }
.sheet-panel { width:100%; max-width:560px; max-height:92vh; overflow:auto;
  background:var(--card); border-radius:20px 20px 0 0; padding:var(--s3) var(--s3)
  calc(var(--s4) + env(safe-area-inset-bottom)); box-shadow:0 -8px 40px rgba(0,0,0,.2);
  animation:rise .22s ease-out; }
@keyframes rise { from { transform:translateY(24px); opacity:.6; } to { transform:none; opacity:1; } }
.sheet-head { display:flex; align-items:center; gap:10px; margin-bottom:var(--s2); }
.sheet-head h2 { margin:0; font-size:var(--fs-title); font-weight:650; flex:1; }
.sheet-close { min-height:34px; padding:0 12px; font-size:var(--fs-cap);
  border-radius:99px; }
.divider { height:1px; background:var(--line); margin:var(--s3) 0 var(--s1); border:0; }

/* 视图切换与空态：短暂淡入上浮，给切换一个明确但不喧宾夺主的反馈 */
.view-enter, .cloud-empty { animation:viewIn var(--dur-med) var(--ease-std) both; }
@keyframes viewIn { from { opacity:0; transform:translateY(8px); } to { opacity:1; transform:none; } }

/* 无障碍：尊重系统「减少动态效果」；不确定进度条改为静态可见状态 */
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    animation-duration:.01ms !important; animation-iteration-count:1 !important;
    transition-duration:.01ms !important; scroll-behavior:auto !important; }
  #progress.busy .bar { animation:none !important; width:100%; margin-left:0; opacity:.45; }
}

@media (max-width:400px) { .stat-cell .v { font-size:18px; } }
</style>
</head>
<body>
<header>
  <div>
    <h1>相镜</h1>
    <div class="sub">iCloud Gallery Sync</div>
  </div>
  <span class="acct">
    <button type="button" class="pill" id="acct-pill" aria-haspopup="menu"
            aria-expanded="false">未登录</button>
    <div class="acct-menu" id="acct-menu" role="menu" hidden>
      <div class="acct-head" id="acct-head">账号会话：未登录</div>
      <button type="button" class="acct-item" id="acct-switch"
              role="menuitem">＋ 添加账号</button>
      <button type="button" class="acct-item danger" id="acct-logout"
              role="menuitem">退出登录</button>
    </div>
  </span>
</header>
<p id="headline">正在读取状态…</p>

<main>
  <!-- ================= 概览 ================= -->
  <section class="card view" id="view-overview">
    <div id="session-notice" class="notice compact" hidden>
      <span id="session-notice-text"></span>
      <button type="button" id="session-relogin">重新登录</button>
    </div>
    <div id="restricted-notice" class="notice warn compact" hidden>
      <span>照片库访问受限（421）：可能原因 — Web 会话未完整建立、
        账号分区不匹配、或 iCloud 网页访问开关未开启。
        请点「重试」，并查看日志中的 cookie 诊断。</span>
      <button type="button" id="restricted-retry">重试</button>
    </div>
    <h2 class="sec">状态 <span class="badge" id="mode-badge">…</span></h2>

    <div class="stat-grid">
      <div class="stat-cell"><div class="k">所有项目</div>
        <div class="v" id="s-remote">—</div>
        <div class="k breakdown" id="s-breakdown">照片 — · 视频 —</div></div>
      <div class="stat-cell"><div class="k">本地文件</div>
        <div class="v" id="s-local">—</div></div>
      <div class="stat-cell"><div class="k">已去重关联</div>
        <div class="v" id="s-links">—</div></div>
      <div class="stat-cell"><div class="k">剩余空间</div>
        <div class="v tight" id="s-space">—</div></div>
    </div>
    <div class="stat-line">
      <span>上次同步 <b id="s-lastsync">从未</b></span>
      <span>当前任务 <b id="s-mode">空闲</b></span>
    </div>
    <div class="stat-line" id="upload-source-line" hidden>
      <span>上传来源 <b id="s-upload-source">—</b></span>
    </div>

    <div id="progress" hidden>
      <div class="p-head"><span id="progress-text">准备中…</span>
        <span id="progress-count"></span></div>
      <div class="track"><div class="bar" id="progress-bar"></div></div>
      <div class="p-file" id="progress-file"></div>
      <div class="p-foot"><span id="progress-rate"></span>
        <span id="progress-retry"></span></div>
    </div>

    <div class="actions">
      <button type="button" class="primary grow" id="btn-sync">同步一次</button>
      <button type="button" id="btn-plan">预览（不传输）</button>
    </div>
    <button type="button" class="danger" id="btn-stop" hidden
            style="width:100%; margin-top:8px">停止同步</button>
    <button type="button" class="linkbtn" id="open-cloud">查看 iCloud 里的内容 ›</button>
    <p class="muted" id="gate-hint" hidden>请先登录 Apple 账号</p>
    <p id="message" role="status"></p>

    <h3 class="sub">上次结果</h3>
    <pre id="result-box" class="empty">尚无同步记录<br>登录后点击「同步一次」开始</pre>
  </section>

  <!-- ================= iCloud 内容 ================= -->
  <section class="card view" id="view-cloud" hidden>
    <h2 class="sec">iCloud 内容 <span class="badge" id="cloud-total">—</span></h2>
    <div class="row" style="align-items:center; gap:8px">
      <input id="cloud-search" placeholder="搜索文件名" style="margin-top:0">
      <div style="flex:0 0 auto">
        <button type="button" id="cloud-refresh" style="min-height:44px">刷新</button>
      </div>
    </div>
    <div class="chips" id="cloud-filters">
      <button type="button" class="chipbtn on" data-type="all">全部</button>
      <button type="button" class="chipbtn" data-type="image">照片</button>
      <button type="button" class="chipbtn" data-type="video">视频</button>
    </div>
    <div class="field-note">这里显示 iCloud 照片图库的清单（来自最近一次同步索引）；缩略图优先用本地文件、否则按需加载并缓存。点任意条目可全屏查看大图（按需加载，不改动原文件）。</div>
    <p id="cloud-error" class="notice warn compact" hidden></p>
    <div id="cloud-list" class="cloud-list"></div>
    <div class="actions">
      <button type="button" class="grow" id="cloud-more" hidden>加载更多</button>
    </div>
  </section>

  <!-- ================= 同步设置 ================= -->
  <section class="card view" id="view-settings" hidden>
    <h2 class="sec">同步设置</h2>

    <div class="radio-item">
      <div class="radio-top">
        <input type="radio" name="scope" id="scope-all" value="all">
        <label for="scope-all">全部照片和视频</label>
      </div>
      <p class="radio-desc">双向同步，请确认剩余空间充足</p>
    </div>
    <div class="radio-item">
      <div class="radio-top">
        <input type="radio" name="scope" id="scope-images" value="images">
        <label for="scope-images">只下载图片</label>
      </div>
      <p class="radio-desc">跳过视频文件，节省空间</p>
    </div>
    <div class="radio-item">
      <div class="radio-top">
        <input type="radio" name="scope" id="scope-days" value="days">
        <label for="scope-days" id="scope-days-label">只下载最近 30 天</label>
      </div>
      <p class="radio-desc">天数可在下方自定义（1–3650 天，默认 30 天），适合首次快速同步</p>
    </div>
    <div class="radio-item">
      <div class="radio-top">
        <input type="radio" name="scope" id="scope-upload" value="upload_only">
        <label for="scope-upload">只上传本机照片</label>
      </div>
      <p class="radio-desc">仅备份手机相册，不拉取云端</p>
    </div>
    <p id="scope-warn" class="field-note bad" hidden></p>

    <label>去重策略
      <select id="cfg-dedupe">
        <option value="balanced">均衡（同名同大小自动判为已有）</option>
        <option value="strict">严格（无法确认内容一致时仍上传）</option>
      </select>
    </label>
    <div class="field-note" id="dedupe-note">均衡模式用「文件名 + 字节数」兜底不透明指纹；严格模式只在指纹/哈希一致时判重，预览会列出疑似重复数量。</div>

    <div class="row" style="margin-top:4px">
      <div>
        <label>最近天数（可自定义）
          <input id="cfg-days" type="number" min="1" max="3650" step="1"
                 inputmode="numeric" placeholder="30"></label>
        <div class="field-note" id="days-note">1–3650 天，默认 30 天</div>
      </div>
      <div>
        <label>保留空间 (MiB)
          <input id="cfg-free" type="number" min="0" step="64" inputmode="numeric"
                 placeholder="2048"></label>
        <div class="field-note" id="free-note">不得低于 2048</div>
      </div>
    </div>

    <div class="switch">
      <div>
        <div class="txt">打开应用后自动同步</div>
        <div class="sub">启动前台服务后按此开关执行</div>
      </div>
      <input type="checkbox" id="cfg-auto"><label class="track" for="cfg-auto"></label>
    </div>

    <h3 class="sub">自动同步条件</h3>
    <div class="switch">
      <div>
        <div class="txt">仅 Wi-Fi 下自动同步</div>
        <div class="sub">避免烧流量；手动「同步一次」同样遵守</div>
      </div>
      <input type="checkbox" id="cfg-wifi-only"><label class="track" for="cfg-wifi-only"></label>
    </div>
    <div class="switch">
      <div>
        <div class="txt">仅充电时自动同步</div>
        <div class="sub">省电；手动「同步一次」不受此限制</div>
      </div>
      <input type="checkbox" id="cfg-charging-only"><label class="track" for="cfg-charging-only"></label>
    </div>
    <label>自动同步间隔
      <select id="cfg-interval">
        <option value="6">每 6 小时</option>
        <option value="12">每 12 小时</option>
        <option value="24">每 24 小时</option>
      </select>
    </label>
    <div class="field-note">由系统 WorkManager 周期调度，Doze 下可能延后</div>

    <h3 class="sub">下载目录</h3>
    <div class="row" style="align-items:center">
      <input id="cfg-mirror" placeholder="/sdcard/Pictures/iCloud" style="margin-top:0">
      <div style="flex:0 0 auto">
        <button type="button" id="btn-pickdir" style="min-height:44px">选择</button>
      </div>
    </div>
    <div class="field-note" id="mirror-note">下载的云端文件存放位置</div>
    <div class="actions" id="mkdir-actions" hidden>
      <button type="button" id="btn-mkdir">创建该目录</button>
    </div>

    <h3 class="sub">上传来源</h3>
    <div class="switch">
      <div>
        <div class="txt">仅上传系统相册内容</div>
        <div class="sub">只同步手机相册里的照片和视频，忽略 Pictures 等目录里的缓存图、表情、应用素材</div>
      </div>
      <input type="checkbox" id="cfg-gallery"><label class="track" for="cfg-gallery"></label>
    </div>
    <p class="field-note" id="gallery-note" hidden>已开启系统相册模式：上传来源由手机相册决定，下面的上传目录暂不使用</p>
    <h3 class="sub">上传目录</h3>
    <textarea id="cfg-uploads" placeholder="/sdcard/DCIM/Camera"></textarea>
    <div class="field-note" id="uploads-note">每行一个路径</div>
    <div class="chips">
      <button type="button" class="chipbtn" data-dir="/sdcard/DCIM/Camera">相机</button>
      <button type="button" class="chipbtn" data-dir="/sdcard/DCIM/Screenshots">截屏</button>
      <button type="button" class="chipbtn" data-dir="/sdcard/Pictures/Screenshots">图片截屏</button>
      <button type="button" class="chipbtn" data-dir="/sdcard/DCIM/WeChat">微信</button>
      <button type="button" class="chipbtn" data-dir="/sdcard/Pictures/WeiXin">微信图片</button>
      <button type="button" class="chipbtn" data-dir="/sdcard/Download">下载</button>
    </div>

    <div class="field-note" id="autosave-note">修改任意设置会自动保存，更新应用后保持不变（并备份到 Download/相镜设置备份.json）</div>
    <div class="actions">
      <button type="button" class="primary grow" id="btn-save">保存设置</button>
      <button type="button" id="btn-auto">开始自动同步</button>
    </div>
  </section>

  <!-- ================= 设置 ================= -->
  <section class="card view" id="view-app" hidden>
    <h2 class="sec">设置</h2>
    <h3 class="sub">账号</h3>
    <div class="set-row"><span>当前账号</span><b id="set-account">未登录</b></div>
    <div class="actions">
      <button type="button" id="set-add">＋ 添加账号</button>
      <button type="button" class="danger" id="set-logout">退出登录</button>
    </div>
    <h3 class="sub">外观</h3>
    <div class="optlist">
      <label class="opt"><input type="radio" name="theme" value="system"><span>跟随系统</span></label>
      <label class="opt"><input type="radio" name="theme" value="light"><span>浅色</span></label>
      <label class="opt"><input type="radio" name="theme" value="dark"><span>深色</span></label>
    </div>
    <h3 class="sub">关于</h3>
    <div class="set-row"><span>版本</span><b id="set-version">—</b></div>
    <div class="set-row"><span>开源</span><b>Aaaa5458/icloud-gallery-sync</b></div>
    <div class="set-row"><span>许可</span><b>MIT</b></div>
    <p class="hint" style="margin-top:12px">密码只发送到本机 127.0.0.1，不写入配置、
      状态库或日志；数据只在本机与 Apple 之间流转，无遥测、无上报。</p>
  </section>

  <!-- ================= 日志 ================= -->
  <section class="card view" id="view-logs" hidden>
    <h2 class="sec">日志</h2>
    <pre id="log-box" class="empty-log">暂无日志</pre>
    <div class="logbar">
      <button type="button" id="btn-clearlog" title="仅清空页面显示，不影响日志文件">清空显示</button>
      <button type="button" id="btn-copylog">复制脱敏日志</button>
      <button type="button" id="btn-selfcheck">环境自检</button>
      <button type="button" id="btn-diag">复制诊断信息</button>
    </div>
    <pre id="selfcheck-box" hidden></pre>
  </section>
</main>

<!-- ================= 底部导航 ================= -->
<nav class="tabbar">
  <button type="button" class="tab on" data-view="view-overview">
    <span class="ico">◎</span><span>概览</span></button>
  <button type="button" class="tab" data-view="view-cloud">
    <span class="ico">☁</span><span>云端</span></button>
  <button type="button" class="tab" data-view="view-settings">
    <span class="ico">⇅</span><span>同步设置</span></button>
  <button type="button" class="tab" data-view="view-logs">
    <span class="ico">≡</span><span>日志</span></button>
  <button type="button" class="tab" data-view="view-app">
    <span class="ico">⚙</span><span>设置</span></button>
</nav>

<!-- ================= 登录浮层 ================= -->
<div id="login-section" class="sheet" hidden>
  <div class="sheet-panel">
    <div class="sheet-head">
      <h2 id="login-title">登录 Apple 账号</h2>
      <button type="button" class="sheet-close" id="login-close">关闭</button>
    </div>
    <p id="login-msg" role="status"></p>
    <details id="login-err-detail" class="err-detail" hidden>
      <summary>查看详情</summary>
      <pre id="login-err-raw"></pre>
    </details>

    <div id="login-creds">
    <label>Apple ID
      <input id="email" type="email" autocomplete="username" inputmode="email"
             placeholder="you@example.com"></label>
    <label>密码
      <input id="password" type="password" autocomplete="current-password"></label>
    <label>账号区域
      <select id="region">
        <option value="auto">自动（默认）</option>
        <option value="cn">中国大陆（iCloud.com.cn）</option>
        <option value="global">其他地区</option>
      </select>
      <span class="field-note" id="region-note">国区账号请显式选「中国大陆」，否则会话无法复用</span>
    </label>

    <div class="actions">
      <button type="button" class="primary block" id="login-button">登录</button>
    </div>

    <p class="hint" style="margin-top:12px">密码只发送到本机 127.0.0.1 的这个页面，
      仅用于本次 Apple 登录，不会写入配置文件、状态库或日志。
      登录成功后只保存会话 Cookie。</p>

    </div>

    <div id="twofa-section" hidden>
      <hr class="divider">
      <div class="sheet-head">
        <h2 style="font-size:var(--fs-body)">输入验证码</h2>
        <span class="badge wait">等待验证码</span>
      </div>
      <p id="twofa-notice" class="muted"></p>
      <label>6 位验证码
        <input id="twofa-code" inputmode="numeric" autocomplete="one-time-code"
               maxlength="10" placeholder="123456"></label>
      <div class="actions" style="flex-direction:column;align-items:stretch">
        <button type="button" class="primary" id="twofa-submit"
                style="width:100%">验证并登录</button>
        <!-- 倒计时在「重新发送」正上方，按钮下方文字由 JS 负责 -->
        <div id="twofa-countdown" class="field-note" hidden
             style="margin:2px 0 0;text-align:center">60s 后可重发</div>
        <div style="display:flex;gap:8px">
          <button type="button" id="twofa-resend" style="flex:1">重新发送</button>
          <button type="button" id="twofa-cancel" style="flex:1">取消</button>
        </div>
      </div>
    </div>

    <div id="twosa-section" hidden>
      <hr class="divider">
      <div class="sheet-head">
        <h2 style="font-size:var(--fs-body)">两步验证</h2>
        <span class="badge wait">等待验证码</span>
      </div>
      <p class="muted">选择接收验证码的受信任设备。</p>
      <label>受信任设备
        <select id="twosa-device"></select></label>
      <div class="actions">
        <button type="button" id="twosa-send">发送验证码</button>
      </div>
      <div id="twosa-form" hidden>
        <label>验证码 <input id="twosa-code" inputmode="numeric" placeholder="123456"></label>
        <div class="actions">
          <button type="button" class="primary grow" id="twosa-submit">验证并登录</button>
          <button type="button" id="twosa-cancel">取消</button>
        </div>
      </div>
    </div>
  </div>
</div>
<!-- 云端条目全屏查看器 -->
<div id="cloud-viewer" class="viewer" hidden>
  <div class="viewer-bar">
    <span class="viewer-title" id="viewer-title"></span>
    <button type="button" class="viewer-btn" id="viewer-close">关闭</button>
  </div>
  <div class="viewer-stage" id="viewer-stage">
    <button type="button" class="viewer-nav viewer-prev" id="viewer-prev" title="上一张">‹</button>
    <button type="button" class="viewer-nav viewer-next" id="viewer-next" title="下一张">›</button>
  </div>
</div>
<script>
const $ = (id) => document.getElementById(id);
const msg = (text, kind) => {
  // 浮层是全屏遮罩，会盖住概览里的 #message，所以登录期间消息写进浮层内
  const sheet = $("login-section");
  const inSheet = sheet && !sheet.hidden;
  const el = inSheet ? $("login-msg") : $("message");
  const other = inSheet ? $("message") : $("login-msg");
  other.textContent = "";
  other.className = "";
  // 红框直接显示完整错误：以前按第一个「：」截断会把「登录失败：Apple 拒绝了…」
  // 只剩「登录失败：」，真正可照做的原因全被藏进「查看详情」里。
  const detail = $("login-err-detail");
  if (inSheet && kind === "error" && text) {
    el.textContent = text;
    el.className = kind || "";
    detail.hidden = true;
    return;
  }
  detail.hidden = true;
  el.textContent = text || "";
  el.className = kind || "";
};
function fmtSpace(s) {
  if (!s) return "—";
  const a = fmtBytes(s.free), b = fmtBytes(s.total);
  const ua = a.split(" ")[1] || "", ub = b.split(" ")[1] || "";
  // 同单位时只写一次，避免 "14.2 GiB / 222.5 GiB" 被省略号截断
  return ua && ua === ub
    ? a.split(" ")[0] + " / " + b
    : a + " / " + b;
}

function fmtBytes(v) {
  if (!v && v !== 0) return "—";
  let n = Number(v), units = ["B","KiB","MiB","GiB","TiB"], i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return (i === 0 ? n.toFixed(0) : n.toFixed(1)) + " " + units[i];
}
async function bootstrapAccessToken() {
  const match = /(?:^#|&)t=([^&]+)/.exec(location.hash || "");
  if (!match) return false;
  const token = decodeURIComponent(match[1]);
  try { history.replaceState(null, "", location.pathname + location.search); } catch (e) {}
  try {
    const res = await fetch("/api/session", {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-Token": token},
      body: JSON.stringify({token}),
      credentials: "same-origin",
    });
    return res.ok;
  } catch (e) { return false; }
}
async function call(path, body, method, timeoutMs) {
  const m = method || (body === undefined ? "GET" : "POST");
  const limit = timeoutMs || 20000;
  const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
  const timer = ctrl ? setTimeout(() => ctrl.abort(), limit) : null;
  try {
    const res = await fetch(path, {
      method: m,
      headers: body === undefined ? {} : {"Content-Type": "application/json"},
      body: body === undefined ? undefined : JSON.stringify(body),
      credentials: "same-origin",
      signal: ctrl ? ctrl.signal : undefined,
    });
    let data = {};
    try { data = await res.json(); } catch (e) { /* empty */ }
    if (!res.ok) throw new Error(data.error || ("请求失败（" + res.status + "）"));
    return data;
  } catch (e) {
    if (e && e.name === "AbortError") throw new Error("请求超时（" + Math.round(limit / 1000) + " 秒），请重试");
    throw e;
  } finally {
    if (timer) clearTimeout(timer);
  }
}

let logCursor = 0;
let statusData = null;

const MIN_FREE_MB = 2048;
const MIN_DAYS = 1;
const MAX_DAYS = 3650;
const DEFAULT_DAYS = 30;

function maskEmail(v) {
  if (!v) return "未绑定账号";
  const at = v.indexOf("@");
  if (at < 1) return v;
  return v[0] + "***" + v.slice(at);
}

function currentScope() {
  const el = document.querySelector('input[name="scope"]:checked');
  return el ? el.value : "all";
}

function daysInputValue() {
  const raw = $("cfg-days").value.trim();
  if (raw === "") return DEFAULT_DAYS;
  const v = Number(raw);
  return Number.isFinite(v) && v > 0 ? v : DEFAULT_DAYS;
}

function updateDaysLabel() {
  const label = $("scope-days-label");
  if (label) label.textContent = "只下载最近 " + daysInputValue() + " 天";
}

function validateDays() {
  const el = $("cfg-days"), note = $("days-note");
  const raw = el.value.trim();
  const v = Number(raw);
  let err = "";
  if (raw === "") err = "请填写天数（1–3650，默认 30）";
  else if (!Number.isInteger(v) || v < MIN_DAYS || v > MAX_DAYS) {
    err = "天数需为 1–3650 的整数";
  }
  el.classList.toggle("bad", !!err);
  note.classList.toggle("bad", !!err);
  note.textContent = err || ("当前为 " + v + " 天，可随时修改");
  return !err;
}

// 单选范围 → 输入框联动
function applyScopeLinkage() {
  const scope = currentScope();
  if (scope === "days" && !$("cfg-days").value.trim()) {
    $("cfg-days").value = String(DEFAULT_DAYS);
  }
  $("cfg-days").disabled = scope !== "days";
  updateDaysLabel();
  if (scope === "days") {
    validateDays();
  } else {
    $("cfg-days").classList.remove("bad");
    const note = $("days-note");
    note.classList.remove("bad");
    note.textContent = "仅「最近 N 天」模式生效（已记住 " + daysInputValue() + " 天）";
  }
  $("cfg-mirror").disabled = scope === "upload_only";
  $("mirror-note").textContent = scope === "upload_only"
    ? "只上传模式不下载，此目录暂不使用" : "下载的云端文件存放位置";
  return scope;
}

// 系统相册模式：上传来源由 MediaStore 清单决定，目录输入暂不参与
function applyGalleryLinkage() {
  const on = !!($("cfg-gallery") && $("cfg-gallery").checked);
  if ($("gallery-note")) $("gallery-note").hidden = !on;
  const box = $("cfg-uploads");
  if (box) box.disabled = on;
  document.querySelectorAll(".chipbtn").forEach(btn => {
    if (btn.dataset.dir) btn.disabled = on;
  });
}

// 保留空间校验：非负整数、≥2048 MiB、≤ 当前可用
function validateFree() {
  const el = $("cfg-free"), note = $("free-note");
  const raw = el.value.trim();
  const v = Number(raw);
  const availMb = (statusData && statusData.space)
    ? Math.floor(statusData.space.free / 1048576) : null;
  // 硬错误只有格式问题；2048 下限与超出可用空间是警告，允许保存，
  // 否则小空间设备会被卡死无法保存任何设置。
  let hard = "", soft = "";
  if (raw === "") hard = "请填写保留空间";
  else if (!Number.isInteger(v) || v < 0) hard = "请输入非负整数";
  else if (v < MIN_FREE_MB) soft = "低于建议值 " + MIN_FREE_MB + " MiB（小空间设备可保存）";
  else if (availMb !== null && v > availMb) {
    soft = "超过当前可用 " + availMb + " MiB，下载会被跳过";
  }
  el.classList.toggle("bad", !!hard);
  note.classList.toggle("bad", !!hard);
  note.classList.toggle("warn", !hard && !!soft);
  note.textContent = hard || soft || (availMb !== null
    ? "可用 " + availMb + " MiB" : "建议不低于 " + MIN_FREE_MB + " MiB");
  return !hard;
}

// 上传目录逐行校验
function validateDirs() {
  const box = $("cfg-uploads"), note = $("uploads-note");
  if ($("cfg-gallery") && $("cfg-gallery").checked) {
    box.classList.remove("bad");
    note.classList.remove("bad");
    note.textContent = "系统相册模式：此目录暂不使用";
    return true;
  }
  const lines = box.value.split("\n").map(s => s.trim()).filter(Boolean);
  const seen = new Set(), bad = [], dup = [];
  for (const p of lines) {
    if (seen.has(p)) { dup.push(p); continue; }
    seen.add(p);
    if (!p.startsWith("/")) bad.push(p + "（需绝对路径）");
  }
  note.classList.toggle("bad", bad.length + dup.length > 0);
  note.textContent = bad.length ? "路径不合法：" + bad.join("、")
    : dup.length ? "重复路径：" + dup.join("、")
    : lines.length + " 个目录，每行一个";
  return bad.length + dup.length === 0;
}


const PHASE_NAMES = {scan:"扫描中", upload:"上传中", download:"下载中", verify:"校验中"};

function fmtRate(bps) {
  if (!bps || bps <= 0) return "";
  return fmtBytes(bps) + "/s";
}

function renderProgress(d) {
  const pr = d.progress || {};
  // 预览不传输任何文件，标题必须明确「只读」，避免误以为在下载/上传
  $("progress-text").textContent = d.mode === "plan"
    ? "预览中（只读，不传输）"
    : (PHASE_NAMES[pr.phase] || (modeNamesOf(d) || "运行中"));

  // 计数优先，其次按字节
  let ratio = null;
  if (pr.total) {
    $("progress-count").textContent = (pr.current || 0) + " / " + pr.total;
    ratio = (pr.current || 0) / pr.total;
  } else if (pr.bytes_total) {
    $("progress-count").textContent =
      fmtBytes(pr.bytes_done || 0) + " / " + fmtBytes(pr.bytes_total);
    ratio = (pr.bytes_done || 0) / pr.bytes_total;
  } else {
    $("progress-count").textContent = "";
  }
  const bar = $("progress-bar");
  if (ratio === null) { bar.style.width = "38%"; }
  else { bar.style.width = Math.max(2, Math.min(100, ratio * 100)).toFixed(1) + "%"; }

  const stageHint = d.mode === "plan" && !pr.filename ? "正在扫描本地与 iCloud 索引…" : "";
  $("progress-file").textContent = pr.filename || stageHint;
  $("progress-rate").textContent = fmtRate(pr.speed_bps);

  const retry = $("progress-retry");
  const parts = [];
  if (pr.retry_count) parts.push("重试 " + pr.retry_count + " 次");
  if (pr.backoff_sec) parts.push("退避 " + Math.ceil(pr.backoff_sec) + "s");
  retry.textContent = parts.join(" · ");
  retry.className = parts.length ? "warn" : "";
}

function modeNamesOf(d) {
  return {idle:"空闲", plan:"扫描中", sync:"同步中", auto:"自动同步运行中"}[d.mode] || "";
}

function renderStatus(d) {
  statusData = d;
  const c = d.counts || {}, cfg = d.config || {};
  const logged = !!d.session_exists;

  const pill = $("acct-pill");
  const masked = maskEmail(cfg.apple_id);
  if (d.stage !== "2fa" && d.stage !== "2sa") twoFactorActive = false;
  if (d.stage === "2fa" || d.stage === "2sa") {
    pill.textContent = "等待验证码";
    pill.className = "pill wait";
    pill.setAttribute("aria-expanded", "false");
  } else if (logged) {
    pill.textContent = "";
    const dot = document.createElement("span");
    dot.className = "dot";
    const face = document.createElement("span");
    face.className = "avatar";
    face.textContent = (cfg.apple_id || "?").trim().charAt(0);
    pill.append(dot, face, document.createTextNode(masked));
    pill.className = "pill on";
  } else {
    pill.textContent = "未登录";
    pill.className = "pill";
    $("acct-menu").hidden = true;
    pill.setAttribute("aria-expanded", "false");
  }
  $("acct-head").textContent = logged
    ? "账号会话：已保存 · " + (cfg.apple_id || "") : "账号会话：未登录";

  // 会话过期要显式告知，不能只留在日志里
  const notice = $("session-notice");
  notice.hidden = !d.session_notice;
  if (d.session_notice) {
    $("session-notice-text").textContent = d.session_notice;
    // 会话失效要主动把登录层推到用户面前，而不是等他自己去点右上角
    if (d.session_notice !== lastSessionNotice) {
      lastSessionNotice = d.session_notice;
      if (!loginDismissed) {
        setLoginStep("credentials");
        $("email").value = cfg.apple_id || "";
        $("password").value = "";
        $("region").value = cfg.region || "auto";
        openLoginSheet();
        if ($("email").value) $("password").focus();
        else $("email").focus();
      }
    }
  } else {
    lastSessionNotice = null;
  }

  $("set-account").textContent = logged ? (cfg.apple_id || "已绑定") : "未登录";
  $("set-version").textContent = d.version || "—";
  $("set-logout").disabled = !logged;

  $("s-remote").textContent = (c.remote_present === undefined) ? "—" : c.remote_present;
  const idx = d.remote_index || {};
  const indexPending = c.remote_present === 0 && logged && !d.busy
    && !d.last_error && idx.initialized === false;
  $("s-breakdown").textContent = c.remote_present === undefined
    ? "照片 — · 视频 —"
    : "照片 " + (c.remote_photos ?? "—") + " · 视频 " + (c.remote_videos ?? "—")
      + (indexPending ? "（未读到云端清单，请点预览重试）" : "");
  $("s-local").textContent = (c.local_present === undefined) ? "—" : c.local_present;
  $("s-links").textContent = (c.links === undefined) ? "—" : c.links;
  $("s-space").textContent = d.space ? fmtSpace(d.space) : "—";
  $("s-lastsync").textContent = d.last_sync_at
    ? d.last_sync_at.slice(0, 16).replace("T", " ") : "从未";

  const modeNames = {idle:"空闲", plan:"扫描中", sync:"同步中", auto:"自动同步运行中"};
  $("s-mode").textContent = modeNames[d.mode] || d.mode;
  const us = d.upload_source;
  if (us) {
    $("upload-source-line").hidden = false;
    $("s-upload-source").textContent = us.gallery_only
      ? ("仅系统相册（清单 " + us.gallery_manifest_count + " 项）")
      : ("上传目录（" + us.upload_dir_count + " 个目录，可能含非相册缓存图）");
  } else {
    $("upload-source-line").hidden = true;
  }

  const badge = $("mode-badge");
  if (d.last_error) { badge.textContent = "出错"; badge.className = "badge err"; }
  else if (d.stage === "2fa" || d.stage === "2sa") {
    badge.textContent = "等待验证码"; badge.className = "badge wait";
  } else if (d.busy) {
    badge.textContent = modeNames[d.mode] || "运行中"; badge.className = "badge run";
  } else if (d.last_result) { badge.textContent = "已完成"; badge.className = "badge ok"; }
  else { badge.textContent = "空闲"; badge.className = "badge"; }

  // 只有需要下载的方向才受下载空间限制；纯上传模式不受影响。
  const scopeNow = (document.querySelector('input[name="scope"]:checked') || {}).value || "all";
  const wantsDownload = scopeNow !== "upload_only";
  const insufficient = wantsDownload
    && !!(d.last_result && d.last_result.space_ok === false);
  // 421 库访问受限：保留登录态，但禁止继续跑，避免反复撞墙
  const restricted = !!d.library_restricted;
  // 缺信任票据：必须重新登录+验证码，重试只会继续失败
  const needsRelogin = !!d.needs_relogin;
  const blocked = restricted || needsRelogin;
  $("restricted-notice").hidden = !restricted;

  // 失败后不能再留着「预览已开始」这种绿提示
  if (d.last_error && $("message").classList.contains("ok")) {
    $("message").textContent = "";
    $("message").className = "";
  }
  $("progress").hidden = !d.busy;
  $("progress").classList.toggle("busy", !!d.busy);
  if (d.busy) renderProgress(d);

  $("gate-hint").hidden = logged || insufficient || blocked;
  if (!logged) $("gate-hint").textContent = "请先登录 Apple 账号";
  else if (needsRelogin) $("gate-hint").textContent = "会话缺少信任票据，请点上方「重新登录」";
  else if (restricted) $("gate-hint").textContent = "照片库访问受限，已暂停同步与预览";
  else if (insufficient) $("gate-hint").textContent = "剩余空间不足，请先释放空间或改用「只下载最近 N 天」";
  $("btn-plan").disabled = d.busy || !logged || blocked;
  // 只有真的在传输时才叫「同步中」，预览时不能让人以为在下载
  const transferring = d.mode === "sync" || d.mode === "auto";
  $("btn-sync").textContent = transferring ? "同步中…" : "同步一次";
  $("btn-sync").classList.toggle("busy", transferring);
  $("btn-plan").textContent = d.mode === "plan" ? "预览中…" : "预览（不传输）";
  $("btn-sync").disabled = d.busy || !logged || insufficient || blocked;
  $("btn-auto").textContent = d.mode === "auto" ? "停止自动同步" : "开始自动同步";
  $("btn-auto").disabled = (d.busy && d.mode !== "auto")
    || !logged || insufficient || blocked;
  $("btn-stop").hidden = !d.busy;
  $("btn-stop").disabled = !!d.stopping;
  $("btn-stop").textContent = d.stopping ? "正在停止…" : "停止同步";
  $("acct-switch").disabled = !logged;
  $("acct-logout").disabled = !logged;

  if (d.stage === "2fa" || d.stage === "2sa") {
    $("headline").textContent = "等待验证码，输入后即可完成登录。";
  } else if (!logged) {
    $("headline").textContent = "先登录 Apple 账号，再设置同步范围。";
  } else if (needsRelogin) {
    $("headline").textContent = "会话缺少信任票据，请重新登录并在验证码步骤完成验证。";
  } else if (restricted) {
    $("headline").textContent = "已登录，但照片库访问受限，同步与预览已暂停。";
  } else if (d.busy) {
    $("headline").textContent = "正在运行：" + (modeNames[d.mode] || d.mode) + "…";
  } else {
    $("headline").textContent = "已登录。可以预览、同步一次，或开始自动同步。";
  }

  if (!document.activeElement || !document.activeElement.matches("input,textarea,select")) {
    $("cfg-mirror").value = cfg.mirror_dir || "";
    $("cfg-uploads").value = (cfg.upload_dirs || []).join("\n");
    $("cfg-free").value = cfg.min_free_bytes ? Math.round(cfg.min_free_bytes / 1048576) : "";
    const rememberedDays = cfg.recent_days || cfg.download_since_days || DEFAULT_DAYS;
    $("cfg-days").value = rememberedDays;
    $("cfg-auto").checked = !!cfg.auto_sync;
    $("cfg-gallery").checked = !!cfg.gallery_only;
    $("cfg-wifi-only").checked = !!cfg.auto_wifi_only;
    $("cfg-charging-only").checked = !!cfg.auto_charging_only;
    $("cfg-interval").value = String(cfg.auto_interval_hours || 24);
    $("cfg-dedupe").value = cfg.dedupe_mode || "balanced";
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
    // 快捷芯片要跟已配置的目录对齐，否则加载后看着没选中、点一下却取消了
    const configured = new Set(cfg.upload_dirs || []);
    document.querySelectorAll(".chipbtn").forEach((btn) => {
      btn.classList.toggle("on", configured.has(btn.dataset.dir));
    });
  }
  applyScopeLinkage();
  applyGalleryLinkage();
  validateFree();
  validateDirs();
  checkMirror(false);
  renderResult(d);
}

function setResult(html) {
  const box = $("result-box");
  box.innerHTML = html;
  box.classList.toggle("empty", !html);
}

function renderResult(d) {
  const r = d.last_result;
  // 未登录时不留白，也不展示残留的「会话已失效」，
  // 至少给出「尚无同步记录 · 请先登录」。
  if (!d.session_exists) {
    setResult('<span class="k">尚无同步记录</span><br>请先登录后查看上次结果');
    return;
  }
  if (d.last_error) {
    const hint = d.needs_relogin
      ? '\n\n<span class="k">需要重新验证：</span>请点上方「重新登录」，输入密码并在验证码步骤完成验证。'
      : '';
    setResult('<span class="k">上次出错：</span>\n' +
      String(d.last_error).replace(/[<>&]/g, ch =>
        ({"<":"&lt;",">":"&gt;","&":"&amp;"}[ch])) + hint);
    return;
  }
  if (!r) {
    setResult("尚无同步记录<br>登录后点击「同步一次」开始");
    return;
  }
  const row = (k, v) => '<span class="k">' + k + '</span> ' + v;
  const lines = [];
  if (r.stopped) {
    lines.push(row("状态", "已手动停止（未完成的任务下次继续）"));
  } else if ("remote_downloads" in r) {
    lines.push('<span class="k">预览结果（未传输任何文件）</span>');
    lines.push(row("待下载", r.remote_downloads + " 个 · 约 " + fmtBytes(r.remote_download_bytes)));
    lines.push(row("待上传", r.local_uploads + " 个 · 约 " + fmtBytes(r.local_upload_bytes)));
    lines.push(row("本地已有", r.already_local) + " · 云端已有 " + r.already_remote);
    if (r.matched_by_name_size) {
      lines.push(row("同名同大小去重", r.matched_by_name_size) + "（按文件名+字节数判定，可能误判）");
    }
    if (r.suspected_duplicates) {
      lines.push(row("严格去重疑似重复", r.suspected_duplicates) + "（未自动跳过，确认后会重新上传）");
    }
    if (r.upload_pending) lines.push(row("待确认上传", r.upload_pending));
    if (r.filtered_out) lines.push(row("范围筛选跳过", r.filtered_out));
    if (r.available_bytes !== null && r.available_bytes !== undefined) {
      lines.push(row("目录剩余", fmtBytes(r.available_bytes) +
        (r.space_ok ? "" : "（空间不足）")));
    }
    const src = d.upload_source;
    if (src) lines.push(row("上传来源", src.gallery_only
      ? ("仅系统相册清单 " + src.gallery_manifest_count + " 项")
      : ("上传目录 " + src.upload_dir_count + " 个")));
    if (!r.space_ok) lines.push('<span class="k">空间不足，已跳过下载</span>');
  } else {
    lines.push('<span class="k">同步完成</span>');
    lines.push(row("下载", r.downloaded) + " · 上传 " + r.uploaded + " · 去重 " + r.matched);
    lines.push(row("云端变化", r.remote_changed) + " · 删除 " + r.remote_deleted);
    lines.push(row("本地新文件", r.new_local) + " · 变化 " + r.changed_local);
    lines.push(row("待确认", r.upload_pending) + " · 暂缓下载 " + r.deferred_downloads);
    if (r.matched_by_name_size) {
      lines.push(row("同名同大小去重", r.matched_by_name_size) + "（按文件名+字节数判定，可能误判）");
    }
    if (r.suspected_duplicates) {
      lines.push(row("严格模式疑似重复", r.suspected_duplicates) + "（已继续上传）");
    }
    lines.push(row("失败", r.errors) + (r.errors ? "（可展开日志查看）" : ""));
    if (r.elapsed !== undefined && r.elapsed !== null) {
      lines.push(row("耗时", r.elapsed) + (r.finished_at ? " · " + r.finished_at : ""));
    }
  }
  setResult(lines.join("\n"));

  const warn = $("scope-warn");
  const est = ("remote_download_bytes" in r) ? r.remote_download_bytes : null;
  if (d.space && est !== null && r.space_ok === false) {
    warn.hidden = false;
    warn.textContent = "预计需 " + fmtBytes(est) + "，当前剩余 " + fmtBytes(d.space.free) +
      "，可能空间不足，建议改用「只下载最近 " + daysInputValue() + " 天」";
  } else if (!d.space && d.last_error) {
    warn.hidden = true;
  } else if (d.last_result && d.last_result.space_ok === false && d.space) {
    warn.hidden = false;
    warn.textContent = "剩余空间不足，已暂停下载，已完成文件已保留";
  } else {
    warn.hidden = true;
  }
}

async function refresh() {
  try {
    const d = await call("/api/status");
    renderStatus(d);
    await refreshLogs();
    if (d.stage === "2fa") {
      showTwoFactor(d, false);
    } else if (d.stage === "2sa") {
      if (!loginDismissed) $("login-section").hidden = false;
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

const LOG_KEEP = 400;
let logRaw = [];

function appendLogs(items) {
  const box = $("log-box");
  if (box.dataset.init !== "1") {
    box.textContent = "";
    box.dataset.init = "1";
    // 关键：empty-log 让 log-box 变 flex 居中，不摘掉的话每条日志会成
    // flex item 并排，日志被挤成竖列（真机竖排的真正根因）。
    box.classList.remove("empty-log");
  }
  const atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  for (const item of items) {
    const text = item.text;
    const m = /\b(INFO|WARN|WARNING|ERROR|DEBUG|CRITICAL|NOTICE)\b/.exec(text);
    const span = document.createElement("span");
    if (m) span.className = (m[1] === "WARNING" || m[1] === "NOTICE") ? "WARN" : m[1];
    // display:block 保证每条日志占整行，长路径断行也不与相邻条目串列
    span.style.display = "block";
    span.textContent = text;
    box.appendChild(span);
    logRaw.push(text);
  }
  while (logRaw.length > LOG_KEEP && box.firstChild) {
    logRaw.shift();
    box.removeChild(box.firstChild);
  }
  if (atEnd) box.scrollTop = box.scrollHeight;
}

// 直接把日志滚到最新一行。页面在隐藏标签页时追加日志，scrollTop 赋值会被
// 浏览器忽略，所以切到「日志」页时还要补滚一次（下一帧 + 稍后各一次）。
function scrollLogsToLatest() {
  const box = $("log-box");
  if (!box || box.classList.contains("empty-log")) return;
  box.scrollTop = box.scrollHeight;
  requestAnimationFrame(() => { box.scrollTop = box.scrollHeight; });
}

// 脱敏：邮箱、密码/令牌/Cookie、用户名、IP
function redactLine(s) {
  return String(s)
    .replace(/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/g, "[邮箱已隐藏]")
    .replace(/\b(password|passwd|pwd|token|cookie|session|secret|authorization|api[_-]?key)\b["']?\s*[:=]\s*["']?[^\s,;"']*/gi,
      (m, k) => k + "=[已隐藏]")
    .replace(/\bBearer\s+[A-Za-z0-9._~+/=-]+/g, "Bearer [已隐藏]")
    .replace(/\/home\/[^/\s]+/g, "/home/[用户]")
    .replace(/\/root(?=\/)/g, "/[用户]")
    .replace(/\b\d{1,3}(?:\.\d{1,3}){3}\b/g, "[IP]");
}

async function refreshLogs() {
  try {
    const d = await call("/api/logs?after=" + logCursor);
    if (d.lines && d.lines.length) {
      appendLogs(d.lines);
      logCursor = d.next;
    }
  } catch (e) { /* ignore log fetch errors */ }
}

function collectConfigPayload() {
  const scope = currentScope();
  const rawDays = $("cfg-days").value.trim();
  const recentDays = rawDays === "" ? DEFAULT_DAYS : Number(rawDays);
  const types = scope === "upload_only" ? []
    : (scope === "images" ? ["image"] : ["image", "video"]);
  const since = scope === "days" ? recentDays : null;
  const freeMb = Number($("cfg-free").value || 0);
  return {
    mirror_dir: $("cfg-mirror").value.trim(),
    upload_dirs: $("cfg-uploads").value,
    gallery_only: $("cfg-gallery").checked,
    dedupe_mode: $("cfg-dedupe").value || "balanced",
    download_media_types: types,
    recent_days: recentDays,
    download_since_days: since,
    min_free_bytes: freeMb > 0 ? Math.round(freeMb * 1048576) : 0,
    auto_sync: $("cfg-auto").checked,
    auto_wifi_only: $("cfg-wifi-only").checked,
    auto_charging_only: $("cfg-charging-only").checked,
    auto_interval_hours: Number($("cfg-interval").value || 24),
  };
}

async function saveConfig(auto) {
  const scope = currentScope();
  if (scope === "days" && !validateDays()) {
    if (!auto) { msg("请填写 1–3650 的最近天数。", "error"); $("cfg-days").focus(); }
    return false;
  }
  if (!validateFree()) {
    if (!auto) { msg("保留空间不合法，请看红色提示。", "error"); $("cfg-free").focus(); }
    return false;
  }
  if (!validateDirs()) {
    if (!auto) { msg("上传目录有无效路径，请看红色提示。", "error"); $("cfg-uploads").focus(); }
    return false;
  }
  if (!auto) msg("正在保存…");
  try {
    const d = await call("/api/config", collectConfigPayload());
    renderStatus(d);
    const note = $("autosave-note");
    if (note) {
      note.textContent = "设置已自动保存 " + new Date().toLocaleTimeString() +
        "，更新应用后仍保留";
    }
    if (!auto) msg("设置已保存。", "ok");
    return true;
  } catch (e) {
    if (!auto) msg(e.message, "error");
    return false;
  }
}

let autoSaveTimer = null;
let autoSaveBusy = false;
let autoSavePending = false;

async function flushAutoSave() {
  if (autoSaveBusy) { autoSavePending = true; return; }
  autoSaveBusy = true;
  try {
    await saveConfig(true);
  } finally {
    autoSaveBusy = false;
    if (autoSavePending) {
      autoSavePending = false;
      scheduleAutoSave();
    }
  }
}

function scheduleAutoSave() {
  clearTimeout(autoSaveTimer);
  autoSaveTimer = setTimeout(flushAutoSave, 600);
}

$("btn-save").addEventListener("click", async () => {
  clearTimeout(autoSaveTimer);
  await saveConfig(false);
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

$("btn-stop").addEventListener("click", async () => {
  msg("正在停止同步…");
  try {
    await call("/api/stop", {});
  } catch (e) { msg(e.message, "error"); }
  refresh();
});

$("cfg-gallery").addEventListener("change", () => {
  applyGalleryLinkage();
  validateDirs();
  scheduleAutoSave();
});

$("acct-logout").addEventListener("click", async () => {
  $("acct-menu").hidden = true;
  if (!confirm("退出登录会删除本机保存的 Apple 会话 Cookie，需要重新登录。继续？")) return;
  try {
    const d = await call("/api/logout", {});
    msg("已退出登录（删除 " + d.removed + " 个会话文件）。", "ok");
    refresh();
  } catch (e) { msg(e.message, "error"); }
});

// ---- 环境自检 / 复制诊断信息 ------------------------------------
function selfcheckLines() {
  const s = (statusData && statusData.selfcheck) || {};
  return [
    "Java 预加载 libffi：" + (s.java_load || "未知"),
    "详情：" + (s.java_detail || "—"),
    "nativeLibraryDir：" + (s.native_lib_dir || "—"),
    "libffi.so：" + (s.libffi_file || "—"),
    "ctypes 导入：" + (s.ctypes_import || "—"),
    "符号 ffi_type_sint8：" + (s.symbol || "—"),
  ];
}

$("btn-selfcheck").addEventListener("click", async () => {
  const box = $("selfcheck-box");
  box.hidden = false;
  box.textContent = "自检中…";
  try {
    const d = await call("/api/status");
    statusData = d;
    box.textContent = selfcheckLines().join("\n");
    msg("自检完成。", "ok");
  } catch (e) {
    box.textContent = "自检失败：" + e.message;
    msg(e.message, "error");
  }
});

$("btn-diag").addEventListener("click", async () => {
  const lines = [
    "=== 相镜诊断信息 ===",
    "版本：" + ((statusData && statusData.config) ? "见包内 versionName" : "—"),
    "时间：" + new Date().toISOString(),
    "",
    "=== 环境自检 ===",
    ...selfcheckLines(),
    "",
    "=== 脱敏日志（最近）===",
    ...logRaw.slice(-120).map(redactLine),
  ];
  const text = lines.join("\n");
  try {
    await navigator.clipboard.writeText(text);
    msg("已复制诊断信息（日志已脱敏）。", "ok");
  } catch (e) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch (e2) { ok = false; }
    ta.remove();
    msg(ok ? "已复制诊断信息（日志已脱敏）。" : "复制失败，请手动选择。",
        ok ? "ok" : "error");
  }
});

// ---- 登录浮层（独立弹层，不再页内展开） -------------------------
let loginDismissed = false;
let lastSessionNotice = null;

// 登录与验证码分两步：进验证码时收起账号表单，让输入框顶到最上面
function setLoginStep(step) {
  const creds = $("login-creds");
  const title = $("login-title");
  if (step === "code") {
    creds.hidden = true;
    title.textContent = "输入验证码";
  } else {
    creds.hidden = false;
    title.textContent = "登录 Apple 账号";
  }
}

function openLoginSheet() {
  $("login-section").hidden = false;
  loginDismissed = false;
}

function closeLoginSheet() {
  $("login-section").hidden = true;
  loginDismissed = true;
}

$("login-close").addEventListener("click", closeLoginSheet);
// 点遮罩关闭
$("login-section").addEventListener("click", (event) => {
  if (event.target === $("login-section")) closeLoginSheet();
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !$("login-section").hidden) closeLoginSheet();
});

// ---- 底部导航：多视图切换 ---------------------------------------
let currentView = "view-overview";
function reduceMotion() {
  return !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
}
function showView(wanted) {
  currentView = wanted;
  document.querySelectorAll(".tab").forEach((item) => {
    item.classList.toggle("on", item.dataset.view === wanted);
  });
  document.querySelectorAll(".view").forEach((view) => {
    const on = view.id === wanted;
    view.hidden = !on;
    if (on && !reduceMotion()) {
      view.classList.remove("view-enter");
      void view.offsetWidth; // 强制重排，让连续切换也能重新播入场动效
      view.classList.add("view-enter");
    }
  });
  window.scrollTo({top: 0});
  if (wanted === "view-logs") {
    requestAnimationFrame(scrollLogsToLatest);
    setTimeout(scrollLogsToLatest, 80);
  }
  if (wanted === "view-cloud") loadCloud(true);
}

document.querySelectorAll(".tab").forEach((tab) => {
  tab.addEventListener("click", () => showView(tab.dataset.view));
});

// 安卓物理返回键：先关登录弹层、再退回概览页，已在概览页才退出应用
function androidBack() {
  if (!$("login-section").hidden) { closeLoginSheet(); return; }
  if (!$("cloud-viewer").hidden) { closeViewer(); return; }
  if (currentView !== "view-overview") { showView("view-overview"); return; }
  if (typeof AndroidBridge !== "undefined" && AndroidBridge.appFinish) {
    AndroidBridge.appFinish();
  }
}

// ---- iCloud 内容清单（只读状态库 + 按需缩略图） --------------------
const CLOUD_PAGE = 40;
let cloudItems = [], cloudTotal = 0, cloudType = "all", cloudQuery = "";
let cloudLoading = false, cloudError = "";

// 缩略图串行队列：最多 2 个在途，避免一屏 40 个并发把本机服务和 iCloud 会话打满
let thumbQueue = [], thumbActive = 0;
function pumpThumbs() {
  while (thumbActive < 2 && thumbQueue.length) {
    const { img, ico, url } = thumbQueue.shift();
    if (!img.isConnected) { if (ico) ico.classList.remove("loading"); continue; }
    thumbActive++;
    let done = false;
    const finish = (remove) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      if (ico) ico.classList.remove("loading");
      if (remove) img.remove();
      else img.classList.add("ready");
      thumbActive--;
      pumpThumbs();
    };
    // 单张缩略图超时也要释放槽位，否则一次卡住会拖死整页预览
    const timer = setTimeout(() => finish(true), 15000);
    img.onload = () => finish(false);
    img.onerror = () => finish(true);
    img.src = url;
  }
}

function cloudDate(v) {
  if (!v) return "";
  const d = new Date(v);
  if (isNaN(d.getTime())) return String(v).slice(0, 10);
  const p = n => String(n).padStart(2, "0");
  return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate());
}

function renderCloud() {
  const list = $("cloud-list");
  list.textContent = "";
  const errBox = $("cloud-error");
  errBox.hidden = !cloudError;
  errBox.textContent = cloudError ? ("读取云端清单失败：" + cloudError + "（点「刷新」重试）") : "";
  $("cloud-total").textContent = cloudTotal
    ? (cloudItems.length + " / " + cloudTotal) : (cloudLoading ? "…" : "0");
  if (!cloudItems.length) {
    const empty = document.createElement("div");
    empty.className = "cloud-empty";
    const ready = statusData && statusData.remote_index && statusData.remote_index.initialized;
    empty.textContent = cloudLoading ? "正在读取云端清单…"
      : cloudError ? "暂时没有可显示的云端内容，请点「刷新」重试"
      : (ready ? "没有符合条件的 iCloud 内容" : "还没有 iCloud 清单，请先登录并同步一次");
    list.appendChild(empty);
  }
  for (let index = 0; index < cloudItems.length; index++) {
    const item = cloudItems[index];
    const row = document.createElement("div"); row.className = "cloud-item";
    if (item.asset_id) {
      row.title = "点击查看大图";
      row.addEventListener("click", () => openViewer(index));
    }
    const ico = document.createElement("div"); ico.className = "cloud-ico";
    const mark = document.createElement("span");
    mark.textContent = item.media_type === "video" ? "▶" : "▧";
    ico.appendChild(mark);
    if (item.asset_id) {
      const img = document.createElement("img");
      img.className = "cloud-thumb";
      img.alt = "";
      img.decoding = "async";
      ico.classList.add("loading");
      thumbQueue.push({ img, ico, url: "/api/cloud/thumb?asset_id=" + encodeURIComponent(item.asset_id) });
      ico.appendChild(img);
    }
    const main = document.createElement("div"); main.className = "cloud-main";
    const name = document.createElement("div"); name.className = "cloud-name";
    name.textContent = item.filename || item.asset_id || "(未命名)";
    const sub = document.createElement("div"); sub.className = "cloud-sub";
    const bits = [item.media_type === "video" ? "视频" : "照片"];
    if (item.is_live) bits.push("实况");
    if (item.size) bits.push(fmtBytes(item.size));
    if (item.asset_date) bits.push(cloudDate(item.asset_date));
    bits.push(item.status || "仅云端");
    sub.textContent = bits.join(" · ");
    main.append(name, sub);
    row.append(ico, main);
    list.appendChild(row);
  }
  $("cloud-more").hidden = cloudItems.length >= cloudTotal || !cloudItems.length;
  pumpThumbs();
}

async function loadCloud(reset) {
  if (cloudLoading) return;
  cloudLoading = true;
  cloudError = "";
  thumbQueue = [];
  if (reset) { cloudItems = []; cloudTotal = 0; }
  renderCloud();
  try {
    const offset = reset ? 0 : cloudItems.length;
    const params = "offset=" + offset + "&limit=" + CLOUD_PAGE
      + "&type=" + encodeURIComponent(cloudType)
      + "&q=" + encodeURIComponent((cloudQuery || "").trim());
    const d = await call("/api/cloud?" + params, undefined, "GET", 20000);
    cloudTotal = d.total || 0;
    if (reset) cloudItems = d.items || [];
    else cloudItems = cloudItems.concat(d.items || []);
  } catch (e) {
    cloudError = e.message;
    msg("读取 iCloud 内容失败：" + e.message, "error");
  } finally {
    cloudLoading = false;
    renderCloud();
  }
}

// ---- 云端条目全屏查看器 -----------------------------------------------
let viewerIndex = -1;
let viewerTimer = null;
function viewerItem() {
  return viewerIndex >= 0 && viewerIndex < cloudItems.length ? cloudItems[viewerIndex] : null;
}
function renderViewer() {
  const stage = $("viewer-stage");
  const item = viewerItem();
  if (!item) { closeViewer(); return; }
  if (viewerTimer) { clearTimeout(viewerTimer); viewerTimer = null; }
  $("viewer-title").textContent = item.filename || item.asset_id || "";
  // 清掉上一条的媒体元素与提示，保留左右导航按钮
  Array.from(stage.querySelectorAll("img, video, .viewer-hint")).forEach((el) => el.remove());
  if (!item.asset_id) return;
  const url = "/api/cloud/preview?asset_id=" + encodeURIComponent(item.asset_id);
  const clearHint = () => {
    const old = stage.querySelector(".viewer-hint");
    if (old) old.remove();
  };
  showViewerHint("正在加载云端内容…");
  let timedOut = false;
  viewerTimer = setTimeout(() => {
    timedOut = true;
    showViewerHint("云端读取超时，请点「同步一次」下载到本地后用系统相册查看");
  }, 25000);
  if (item.media_type === "video") {
    const video = document.createElement("video");
    video.controls = true;
    video.autoplay = false;
    video.preload = "metadata";
    video.onloadedmetadata = () => { if (viewerTimer) { clearTimeout(viewerTimer); viewerTimer = null; } clearHint(); };
    video.onerror = () => {
      if (timedOut) return;
      if (viewerTimer) { clearTimeout(viewerTimer); viewerTimer = null; }
      showViewerHint("视频无法在线播放，请点「同步一次」下载到本地后用系统相册查看");
    };
    video.src = url;
    stage.insertBefore(video, $("viewer-prev"));
  } else {
    const img = document.createElement("img");
    img.alt = "";
    img.decoding = "async";
    img.onload = () => { if (viewerTimer) { clearTimeout(viewerTimer); viewerTimer = null; } clearHint(); };
    img.onerror = () => {
      if (timedOut) return;
      if (viewerTimer) { clearTimeout(viewerTimer); viewerTimer = null; }
      showViewerHint("这张图片暂时无法加载，请稍后重试，或点「同步一次」下载到本地后查看");
    };
    img.src = url;
    stage.insertBefore(img, $("viewer-prev"));
  }
}
function showViewerHint(text) {
  const stage = $("viewer-stage");
  Array.from(stage.querySelectorAll("img, video, .viewer-hint")).forEach((el) => el.remove());
  const hint = document.createElement("div");
  hint.className = "viewer-hint";
  hint.textContent = text;
  stage.insertBefore(hint, $("viewer-prev"));
}
function openViewer(index) {
  viewerIndex = index;
  $("cloud-viewer").hidden = false;
  renderViewer();
}
function closeViewer() {
  if (viewerTimer) { clearTimeout(viewerTimer); viewerTimer = null; }
  $("cloud-viewer").hidden = true;
  const stage = $("viewer-stage");
  const playing = stage.querySelector("video");
  if (playing) { try { playing.pause(); } catch (e) { /* noop */ } }
  Array.from(stage.querySelectorAll("img, video, .viewer-hint")).forEach((el) => el.remove());
  viewerIndex = -1;
}
function viewerStep(delta) {
  if (viewerIndex < 0) return;
  const next = viewerIndex + delta;
  if (next < 0 || next >= cloudItems.length) return;
  viewerIndex = next;
  renderViewer();
}
$("viewer-close").addEventListener("click", closeViewer);
$("viewer-prev").addEventListener("click", () => viewerStep(-1));
$("viewer-next").addEventListener("click", () => viewerStep(1));
document.addEventListener("keydown", (e) => {
  if ($("cloud-viewer").hidden) return;
  if (e.key === "Escape") closeViewer();
  else if (e.key === "ArrowLeft") viewerStep(-1);
  else if (e.key === "ArrowRight") viewerStep(1);
});
$("viewer-stage").addEventListener("click", (e) => {
  if (e.target === $("viewer-stage")) closeViewer();
});

$("open-cloud").addEventListener("click", () => showView("view-cloud"));
$("cloud-refresh").addEventListener("click", () => loadCloud(true));
$("cloud-more").addEventListener("click", () => loadCloud(false));
let cloudSearchTimer = null;
$("cloud-search").addEventListener("input", () => {
  cloudQuery = $("cloud-search").value;
  clearTimeout(cloudSearchTimer);
  cloudSearchTimer = setTimeout(() => loadCloud(true), 350);
});
document.querySelectorAll("#cloud-filters .chipbtn").forEach((btn) => {
  btn.addEventListener("click", () => {
    cloudType = btn.dataset.type || "all";
    document.querySelectorAll("#cloud-filters .chipbtn").forEach((other) => {
      other.classList.toggle("on", other === btn);
    });
    loadCloud(true);
  });
});

// 会话过期：主动提示并一键重新登录
$("restricted-retry").addEventListener("click", () => {
  msg("正在重新检查照片库访问…");
  call("/api/plan", {})
    .then(() => msg("已重新检查。", "ok"))
    .catch((e) => msg(e.message, "error"));
  refresh();
});

$("session-relogin").addEventListener("click", () => {
  const cfg = (statusData && statusData.config) || {};
  loginDismissed = false;
  $("email").value = cfg.apple_id || "";
  $("password").value = "";
  $("region").value = cfg.region || "auto";
  setLoginStep("credentials");
  msg("旧会话缺少信任票据：请重新输入密码，并在验证码步骤完成验证。", "");
  openLoginSheet();
  if ($("email").value) $("password").focus();
  else $("email").focus();
});

// 设置页：账号
$("set-add").addEventListener("click", () => {
  const cfg = (statusData && statusData.config) || {};
  loginDismissed = false;
  $("email").value = "";
  $("password").value = "";
  $("region").value = cfg.region || "auto";
  setLoginStep("credentials");
  openLoginSheet();
  $("email").focus();
});
$("set-logout").addEventListener("click", () => $("acct-logout").click());

// 设置页：外观
const THEME_KEY = "igsync-theme";
const readTheme = () => {
  try { return localStorage.getItem(THEME_KEY) || "system"; }
  catch (e) { return "system"; }
};
const writeTheme = (value) => {
  try { localStorage.setItem(THEME_KEY, value); } catch (e) { /* 忽略 */ }
  if (value === "system") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = value;
};
document.querySelectorAll('input[name="theme"]').forEach((radio) => {
  radio.checked = radio.value === readTheme();
  radio.addEventListener("change", () => {
    if (radio.checked) writeTheme(radio.value);
  });
});

// 右上角账号入口：未登录打开登录浮层；等待验证码聚焦验证码；已登录弹账号菜单
$("acct-pill").addEventListener("click", (event) => {
  event.stopPropagation();
  const data = statusData || {};
  if (data.stage === "2fa" || data.stage === "2sa") {
    const target = data.stage === "2fa" ? $("twofa-code") : $("twosa-device");
    loginDismissed = false;
    openLoginSheet();
    if (target) target.focus();
    return;
  }
  if (data.session_exists) {
    const menu = $("acct-menu");
    menu.hidden = !menu.hidden;
    $("acct-pill").setAttribute("aria-expanded", String(!menu.hidden));
    return;
  }
  loginDismissed = false;
  setLoginStep("credentials");
  openLoginSheet();
  $("email").focus();
});

$("acct-menu").addEventListener("click", (event) => event.stopPropagation());
document.addEventListener("click", () => {
  $("acct-menu").hidden = true;
  $("acct-pill").setAttribute("aria-expanded", "false");
});

$("acct-switch").addEventListener("click", () => {
  $("acct-menu").hidden = true;
  loginDismissed = false;
  $("email").value = "";
  $("password").value = "";
  openLoginSheet();
  $("email").focus();
});

// 单选范围联动 + 自动保存
document.querySelectorAll('input[name="scope"]').forEach(el => {
  el.addEventListener("change", () => {
    applyScopeLinkage();
    validateFree();
    scheduleAutoSave();
  });
});
$("cfg-days").addEventListener("input", () => {
  updateDaysLabel();
  if (currentScope() === "days") validateDays();
  scheduleAutoSave();
});
$("cfg-free").addEventListener("input", () => { validateFree(); scheduleAutoSave(); });
$("cfg-uploads").addEventListener("input", () => { validateDirs(); scheduleAutoSave(); });
$("cfg-mirror").addEventListener("input", () => {
  checkMirror(true);
  applyScopeLinkage();
  scheduleAutoSave();
});
["cfg-auto", "cfg-wifi-only", "cfg-charging-only", "cfg-interval", "cfg-dedupe"].forEach(id => {
  $(id).addEventListener("change", () => scheduleAutoSave());
});

// 常用目录快捷芯片
document.querySelectorAll(".chipbtn").forEach(btn => {
  btn.addEventListener("click", () => {
    const dir = btn.dataset.dir;
    const box = $("cfg-uploads");
    const list = box.value.split("\n").map(s => s.trim()).filter(Boolean);
    const i = list.indexOf(dir);
    if (i >= 0) list.splice(i, 1); else list.push(dir);
    box.value = list.join("\n");
    btn.classList.toggle("on", list.includes(dir));
    validateDirs();
    scheduleAutoSave();
  });
});

// ---- 下载目录：SAF 选择 + 校验 + 按需创建 --------------------------
let lastMirrorChecked = null;

function setMirrorNote(text, kind) {
  const note = $("mirror-note");
  note.textContent = text;
  note.className = "field-note" + (kind ? " " + kind : "");
}

async function checkMirror(force) {
  const path = $("cfg-mirror").value.trim();
  if (!force && path === lastMirrorChecked) return;
  lastMirrorChecked = path;
  const mkdirBox = $("mkdir-actions");
  mkdirBox.hidden = true;
  if (!path) { setMirrorNote("下载的云端文件存放位置"); return; }
  if (!path.startsWith("/")) { setMirrorNote("需绝对路径", "bad"); return; }
  try {
    const r = await call("/api/dir/check?path=" + encodeURIComponent(path));
    if (r.error) { setMirrorNote(r.error, "bad"); return; }
    if (r.exists && r.is_dir && r.writable) {
      setMirrorNote("目录存在且可写");
    } else if (r.exists && !r.is_dir) {
      setMirrorNote("该路径是文件，不是目录", "bad");
    } else if (r.exists && !r.writable) {
      setMirrorNote("目录存在但没有写入权限", "bad");
    } else if (r.parent_writable) {
      setMirrorNote("目录不存在，是否创建？", "warn");
      mkdirBox.hidden = false;
    } else {
      setMirrorNote("目录不存在，且上级目录不可写", "bad");
    }
  } catch (e) {
    setMirrorNote("无法检查目录：" + e.message, "bad");
  }
}

// SAF 目录选择器结果（由 MainActivity 回调）
window.onDirPicked = function (res) {
  if (!res) return;
  if (res.error) { msg(res.error, "error"); return; }
  if (!res.path) return;
  $("cfg-mirror").value = res.path;
  checkMirror(true);
  applyScopeLinkage();
  scheduleAutoSave();
  msg("已选择目录：" + res.path, "ok");
};

$("btn-pickdir").addEventListener("click", () => {
  if (typeof AndroidBridge !== "undefined" && AndroidBridge.pickDirectory) {
    AndroidBridge.pickDirectory("onDirPicked");
  } else {
    msg("当前环境不支持目录选择，请手动输入路径。", "error");
  }
});

$("btn-mkdir").addEventListener("click", async () => {
  const path = $("cfg-mirror").value.trim();
  if (!confirm("创建目录 " + path + " ？")) return;
  try {
    await call("/api/dir/mkdir", {path});
    await checkMirror(true);
    msg("目录已创建。", "ok");
  } catch (e) { msg(e.message, "error"); }
});

// 复制脱敏日志
$("btn-copylog").addEventListener("click", async () => {
  if (!logRaw.length) { msg("暂无日志可复制。", "error"); return; }
  const text = logRaw.map(redactLine).join("\n");
  try {
    await navigator.clipboard.writeText(text);
    msg("已复制脱敏日志（" + logRaw.length + " 行）。", "ok");
  } catch (e) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch (e2) { ok = false; }
    ta.remove();
    msg(ok ? "已复制脱敏日志（" + logRaw.length + " 行）。" : "复制失败，请手动选择日志文本。",
        ok ? "ok" : "error");
  }
});

$("login-button").addEventListener("click", async () => {
  const email = $("email").value.trim();
  const password = $("password").value;
  if (!email || !password) { msg("请填写 Apple ID 和密码。", "error"); return; }
  msg("正在登录 Apple，请稍候…");
  $("login-button").disabled = true;
  // 计时：让用户知道还在跑，而不是怀疑页面卡死
  const startedAt = Date.now();
  const ticker = setInterval(() => {
    const seconds = Math.round((Date.now() - startedAt) / 1000);
    $("login-button").textContent = "登录中… " + seconds + "s";
    // Apple 的 SRP 往返可能要几十秒；超过 15 秒就说清楚，
    // 并告诉需要验证码的账号登录完成后会自动跳到验证码输入。
    if (seconds === 15) {
      msg("正在验证账号（Apple 服务器较慢时可能要 30 秒以上）…"
        + "若此账号需要验证码，登录完成后会自动跳到输入验证码。", "");
    } else if (seconds === 75) {
      msg("仍在等待 Apple 响应，网络较慢；若长时间无响应可取消后重试。", "error");
    }
  }, 1000);
  try {
    const data = await call("/api/login", {
      email, password, region: $("region").value,
    });
    $("password").value = "";
    if (data.ok) {
      $("twofa-section").hidden = true;
      $("twosa-section").hidden = true;
      $("login-section").hidden = true;
      $("acct-menu").hidden = true;
      msg(data.warning || "登录成功，正在建立云端索引…", data.warning ? "" : "ok");
      // 索引建好后计数才有值；plan 只读不传输
      call("/api/plan", {}).catch(() => {});
    } else if (data.stage === "2fa") {
      showTwoFactor(data, true);
      msg(data.notice || "验证码已发送至受信任设备。", "ok");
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
  finally {
    clearInterval(ticker);
    $("login-button").textContent = "登录";
    $("login-button").disabled = false;
  }
});

const TWO_FACTOR_HINT = {
  device: "验证码已发送至受信任设备。",
  device_push: "验证码已发送至受信任设备。",
  sms: "验证码已发送至你的手机号。",
  phone: "验证码已发送至你的手机号。",
  security_key: "此账号要求安全密钥，网页端无法完成；请改用 iCloud 客户端，"
    + "或在受信任设备上确认后重试。",
};

// 登录接口返回 2FA 时切换到验证码步骤。
// 只有刚进入等待态才清空并抢焦点：否则 3 秒一次的状态轮询会把用户
// 正在输入的验证码反复抹掉（真机反馈「输慢了验证码就没了」）。
let twoFactorActive = false;

function showTwoFactor(data, fresh) {
  const entering = !twoFactorActive;
  twoFactorActive = true;
  $("login-section").hidden = false;
  loginDismissed = false;
  $("twofa-section").hidden = false;
  $("twosa-section").hidden = true;
  setLoginStep("code");
  const rbtn = $("twofa-resend");
  clearInterval(resendCooldownTimer);
  rbtn.disabled = false;
  rbtn.textContent = "重新发送";
  const rcd = $("twofa-countdown");
  if (rcd) { rcd.hidden = true; rcd.textContent = ""; }
  const method = data && data.method;
  $("twofa-notice").textContent =
    (data && data.notice) || TWO_FACTOR_HINT[method] || TWO_FACTOR_HINT.device;
  if (fresh || entering) {
    const input = $("twofa-code");
    input.value = "";
    input.focus();
  }
}

$("twofa-submit").addEventListener("click", async () => {
  msg("正在验证…");
  $("twofa-submit").disabled = true;
  const startedAt = Date.now();
  const ticker = setInterval(() => {
    $("twofa-submit").textContent =
      "验证中… " + Math.round((Date.now() - startedAt) / 1000) + "s";
  }, 1000);
  try {
    const data = await call("/api/2fa", {code: $("twofa-code").value});
    if (data.ok) {
      $("twofa-section").hidden = true;
      $("login-section").hidden = true;
      $("acct-menu").hidden = true;
      msg(data.warning || "登录成功，正在建立云端索引…", data.warning ? "" : "ok");
      // 索引建好后计数才有值；plan 只读不传输
      msg(data.warning || "登录成功。", data.warning ? "" : "ok");
    }
    refresh();
  } catch (e) { msg(e.message, "error"); }
  finally {
    clearInterval(ticker);
    $("twofa-submit").textContent = "验证并登录";
    $("twofa-submit").disabled = false;
  }
});
let resendCooldownTimer = null;
function startResendCooldown(seconds) {
  const btn = $("twofa-resend");
  const cd = $("twofa-countdown");
  let left = Math.max(1, Math.min(60, Number(seconds) || 60));
  // 倒计时只出现在「重新发送」正上方；按钮本身保持禁用但文字不变
  btn.disabled = true;
  cd.hidden = false;
  cd.textContent = left + "s 后可重发";
  clearInterval(resendCooldownTimer);
  resendCooldownTimer = setInterval(() => {
    left -= 1;
    if (left <= 0) {
      clearInterval(resendCooldownTimer);
      btn.disabled = false;
      btn.textContent = "重新发送";
      cd.hidden = true;   // 结束后倒计时文本消失
      cd.textContent = "";
      return;
    }
    cd.textContent = left + "s 后可重发";
  }, 1000);
}
$("twofa-resend").addEventListener("click", async () => {
  const btn = $("twofa-resend");
  if (btn.disabled) return;
  btn.disabled = true;
  btn.textContent = "发送中…";
  try {
    const data = await call("/api/resend-2fa", {});
    $("twofa-notice").textContent = data.notice || "";
    startResendCooldown(data.cooldown || 60);
    msg("验证码已重新发送，60 秒后可再次重发。", "ok");
  } catch (e) {
    btn.disabled = false;
    btn.textContent = "重新发送";
    msg(e.message || String(e), "error");
  }
});
$("twofa-cancel").addEventListener("click", async () => {
  try {
    await call("/api/cancel", {});
    $("twofa-section").hidden = true;
    setLoginStep("credentials");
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
      $("login-section").hidden = true;
      $("acct-menu").hidden = true;
      msg(data.warning || "登录成功，正在建立云端索引…", data.warning ? "" : "ok");
      // 索引建好后计数才有值；plan 只读不传输
      call("/api/plan", {}).catch(() => {});
    }
    refresh();
  } catch (e) { msg(e.message, "error"); }
});
$("twosa-cancel").addEventListener("click", async () => {
  try {
    await call("/api/cancel", {});
    $("twosa-section").hidden = true;
    $("twosa-form").hidden = true;
    setLoginStep("credentials");
    msg("已取消这次登录。");
  } catch (e) { msg(e.message, "error"); }
});

$("btn-clearlog").addEventListener("click", () => {
  const box = $("log-box");
  box.textContent = "暂无日志";
  box.classList.add("empty-log");
  box.dataset.init = "";
  logRaw = [];
});

(async () => {
  await bootstrapAccessToken();
  refresh();
  setInterval(refresh, 3000);
})();
</script>
</body>
</html>
"""

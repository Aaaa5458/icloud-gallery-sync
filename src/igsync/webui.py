"""Local-only web onboarding page for Apple login.

Apple's SRP login needs the account password plus a 2FA code. On a phone there
may be no comfortable terminal, so `igsync web` serves a small page on
127.0.0.1. The password is posted only to this local process, held in memory
for the login, and never written to config, state, logs, or the page. A random
path token protects the page from other local apps.
"""

from __future__ import annotations

import hmac
import json
import logging
import re
import secrets
import threading
import time
from dataclasses import replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .auth import create_service
from .config import Config, save_config
from .errors import AuthRequiredError, BackendError, SyncError
from .security import redact
from .state import State

logger = logging.getLogger(__name__)

MAX_BODY = 64 * 1024


class WebError(Exception):
    pass


def _iso_now() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def _session_exists(cookie_dir: str) -> bool:
    path = Path(cookie_dir)
    if not path.is_dir():
        return False
    return any(path.glob("*.cookiejar")) or any(path.glob("*.session"))


def drop_stale_untrusted_session(cookie_dir: str) -> int:
    """删除缺少 X-APPLE-WEBAUTH-TOKEN 的旧会话文件，返回删除数量。

    Apple 只对通过 2FA 信任流程的会话下发这张票。旧 cookie 文件若只剩
    session_token，重新登录时仍会先沿用它，导致 accountLogin 200 但
    hsaTrustedBrowser=false、继续 421。重新登录前只清掉这类坏会话，
    完好的登录态（有票）一律不动。
    """

    removed = 0
    directory = Path(cookie_dir)
    if not directory.is_dir():
        return 0
    try:
        from http.cookiejar import LWPCookieJar
    except Exception:  # noqa: BLE001
        return 0
    for jar_path in directory.glob("*.cookiejar"):
        try:
            jar = LWPCookieJar(str(jar_path))
            jar.load(ignore_discard=True, ignore_expires=True)
            has_ticket = any(
                cookie.name == "X-APPLE-WEBAUTH-TOKEN" for cookie in jar
            )
        except Exception:  # noqa: BLE001
            continue
        if has_ticket:
            continue
        session_path = jar_path.with_name(jar_path.name[: -len(".cookiejar")] + ".session")
        for path in (jar_path, session_path):
            try:
                if path.is_file():
                    path.unlink()
                    removed += 1
            except OSError:
                pass
    return removed


#: Apple 拒绝 SRP 发起（-900007）时的可读解释与冷却时长。
_SRP_REJECTED_HINT = (
    "Apple 暂时拒绝了这次登录（-900007）。常见原因是账号区域选择不匹配，"
    "或短时间内重试过于频繁；国区账号请显式选择「中国大陆」，"
    "并等 1 分钟左右再试。"
)
_SRP_COOLDOWN_SECONDS = 60.0


def _login_error_text(message: str) -> str:
    """把底层异常翻成能照做的中文，原始细节留给日志。

    页面红框现在完整显示这里的文本；底层异常可能没有 message，必须兜底，
    不能再拼出「登录失败：」这种空提示。
    """

    raw = (message or "").strip()
    lowered = raw.lower()
    if "-900007" in raw or "srp" in lowered:
        return f"登录失败：{_SRP_REJECTED_HINT}"
    if "region" in lowered or "china" in lowered or "icloud.com.cn" in lowered:
        return (
            "登录失败：区域可能不匹配。国区账号请显式选择「中国大陆」，"
            "其他地区保持「自动」。"
        )
    if "password" in lowered or "credential" in lowered:
        return "登录失败：Apple ID 或密码不正确，请检查后重试。"
    if not raw:
        return (
            "登录失败：Apple 没有返回具体原因，可能是网络波动或临时限流，"
            "请稍后重试；详细诊断已写入日志。"
        )
    if raw.startswith("登录"):
        return raw
    return f"登录失败：{raw}"


#: 按投递方式给出的默认提示，避免页面留白。
_DEFAULT_2FA_NOTICE = {
    "device": "验证码已发送至受信任设备。",
    "device_push": "验证码已发送至受信任设备。",
    "trusted_device": "验证码已发送至受信任设备。",
    "sms": "验证码已发送至你的手机号。",
    "phone": "验证码已发送至你的手机号。",
    "security_key": "此账号要求安全密钥，网页端无法完成；"
                    "请改用 iCloud 客户端，或在受信任设备上确认后重试。",
}


#: 稳定的浏览器 UA：与 icloud.com 网页一致，降低被 421 的概率
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def apply_browser_ua(api: Any) -> str:
    """给所有出站请求套上稳定的浏览器 User-Agent。"""

    session = getattr(api, "session", None)
    if session is None:
        return ""
    try:
        headers = getattr(session, "headers", None)
        if headers is not None:
            headers["User-Agent"] = BROWSER_UA
        logger.info("已设置浏览器 User-Agent")
    except Exception as error:  # noqa: BLE001
        logger.info("设置 UA 失败：%s", error)
    return BROWSER_UA


def _instrument_session(api: Any) -> None:
    """包装 session.request，记录每步完整 URL / 状态码 / 响应头分区值。

    只记 URL、状态码与 x-apple-user-partition，绝不记 cookie 或 token 值。
    这是定位「请求打到哪个主机、返回什么、分区是多少」的直接依据。
    """

    session = getattr(api, "session", None)
    if session is None or getattr(session, "_igsync_logged", False):
        return
    # request 与 request_raw 都要记录：pyicloud 两条路都走，只包一条会漏日志
    for name in ("request", "request_raw"):
        original = getattr(session, name, None)
        if original is None:
            continue
        _wrap_request(session, name, original)
    try:
        session._igsync_logged = True
    except Exception:  # noqa: BLE001
        pass


def _wrap_request(session: Any, name: str, original: Any) -> None:
    """包装单个请求方法，记录完整 URL / 状态码 / 分区头。"""

    def _inspect_response(url: str, method: str, resp: Any) -> None:
        headers = getattr(resp, "headers", None) or {}
        partition = ""
        try:
            items = headers.items()
        except AttributeError:
            items = []
        for key, value in items:
            if str(key).lower() == "x-apple-user-partition":
                partition = str(value)
                break
        status = getattr(resp, "status_code", "?")
        logger.info(
            "→ %s %s = %s partition=%s",
            method, url, status, partition or "-",
        )
        body_raw = ""
        # accountLogin 是 421 的高发点：把响应体（脱敏）也落日志
        if "accountLogin" in str(url) or status not in (200, "200", "?"):
            try:
                body_raw = (getattr(resp, "text", "") or "")[:300]
                body = redact(body_raw)
            except Exception:  # noqa: BLE001
                body = "(不可读)"
            logger.info("   └ 响应体：%s", body)
        # 【关键】消费 accountLogin 302 的 domainToUse：国区账号但打到 .com
        # 主机时，Apple 会回 302 + {"domainToUse":"iCloud.com.cn"}。以前只把
        # 它打进日志却不处理，后续请求继续打错域 → 421 / 无云端清单。
        if "accountLogin" in str(url) and body_raw:
            try:
                location = ""
                try:
                    location = str(headers.get("Location") or "")
                except Exception:  # noqa: BLE001
                    pass
                if str(status).startswith("3") or "domainToUse" in body_raw or location:
                    from .pyicloud_backend import apply_domain_hint

                    api = getattr(session, "service", None)
                    if api is not None:
                        region = apply_domain_hint(api, body_raw, location)
                        if region:
                            logger.info(
                                "已消费 accountLogin domainToUse=%s → %s",
                                region, getattr(api, "_setup_endpoint", "?"),
                            )
            except Exception as error:  # noqa: BLE001
                logger.info("解析 domainToUse 失败（不阻断）：%s", error)

    def logged(*args, **kwargs):
        url = args[1] if len(args) > 1 else kwargs.get("url", "?")
        method = args[0] if args else kwargs.get("method", "?")
        # 2FA 挑战期间切区会改 session/_home_endpoint；但 idmsa 请求必须继续带
        # 挑战建立时的 Origin / OAuth-Redirect-URI / scnt，否则 bridge/step 与
        # securitycode 直接 401（验证码对了也提交不上去）。
        try:
            from .pyicloud_backend import apply_pinned_auth_headers

            pinned = apply_pinned_auth_headers(session, url, kwargs.get("headers"))
            if pinned is not None:
                kwargs["headers"] = pinned
        except Exception:  # noqa: BLE001
            pass
        try:
            resp = original(*args, **kwargs)
        except Exception as error:  # noqa: BLE001
            # pyicloud 的 _request() 在 302/421 时会直接抛异常，响应挂在
            # error.response 上；这条路径同样要记录并消费 domainToUse。
            resp = getattr(error, "response", None)
            if resp is not None:
                _inspect_response(url, method, resp)
            else:
                logger.info("→ %s %s = ERR(%s)", method, url, type(error).__name__)
            raise
        _inspect_response(url, method, resp)
        return resp

    try:
        setattr(session, name, logged)
    except Exception:  # noqa: BLE001
        pass


def _extract_err_code(message: str) -> str:
    """从 Apple 的错误文本里取出数字错误码（如 -21669）。"""

    match = re.search(r"(-\d{4,6})", message or "")
    return match.group(1) if match else ""


def _last_2fa_error(api: Any) -> str:
    """尽力取一次 Apple 的原始错误文本（含错误码），用于诊断。

    pyicloud 的 validate_2fa_code 会把响应异常吞成 False，这里补发一次
    同样的请求来拿到错误码 —— -21669 表示验证码错误或过期。
    """

    session = getattr(api, "session", None)
    endpoint = getattr(api, "_auth_endpoint", "")
    if session is None or not endpoint:
        return ""
    try:
        headers = api._get_auth_headers({"Accept": "application/json"})
        resp = session.post(
            f"{endpoint}/verify/trusteddevice/securitycode",
            json={"securityCode": {"code": "000000"}},
            headers=headers,
        )
        text = getattr(resp, "text", "") or ""
        return f"HTTP {getattr(resp, 'status_code', '?')} {text[:200]}"
    except Exception as error:  # noqa: BLE001
        return _extract_err_code(str(error)) or str(error)[:200]


class LoginWebApp:
    def __init__(self, config: Config, config_path: str) -> None:
        self.config = config
        self.config_path = config_path
        self.token = secrets.token_urlsafe(24)
        self.lock = threading.Lock()
        self.api: Any = None
        self._srp_cooldown_until: float = 0.0
        self._resend_cooldown_until: float = 0.0
        # 登录成功后的已认证对象：引擎直接复用，不再依赖 Cookie 重新协商
        self.authenticated_api: Any = None
        self.stage: str | None = None  # "2fa" | "2sa"
        self.notice: str | None = None
        self.devices: list[dict[str, Any]] = []
        self.sent_device_index: int | None = None
        self.pending_email: str | None = None
        self.pending_region: str | None = None
        self.last_success: str | None = None

    def reset_pending(self) -> None:
        api = self.api
        if api is not None:
            try:
                api._password_raw = None  # best-effort: drop password from memory
            except Exception:  # noqa: BLE001
                pass
            try:
                from .pyicloud_backend import clear_auth_context

                clear_auth_context(api)
            except Exception:  # noqa: BLE001
                pass
        self.api = None
        self.stage = None
        self.notice = None
        self.devices = []
        self.sent_device_index = None
        self.pending_email = None
        self.pending_region = None
        self._resend_cooldown_until = 0.0

    def _device_names(self) -> list[str]:
        names: list[str] = []
        for device in self.devices:
            name = device.get("deviceName") if isinstance(device, dict) else None
            names.append(str(name or "未知设备"))
        return names

    def status(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        db_path = Path(self.config.state_db_path)
        if db_path.exists():
            try:
                # 只读连接：后台同步/预览持写锁时，状态页轮询仍可立即返回
                state = State(db_path, readonly=True)
                try:
                    counts = state.counts()
                finally:
                    state.close()
            except Exception as error:  # noqa: BLE001
                logger.debug("Cannot read state DB from web UI: %s", error)
        with self.lock:
            return {
                "config": {
                    "apple_id": self.config.apple_id,
                    "region": self.config.region,
                    "mirror_dir": self.config.mirror_dir,
                    "upload_dirs": list(self.config.upload_dirs),
                },
                "stage": self.stage,
                "notice": self.notice,
                "method": self._two_factor_method(self.api)
                if self.stage == "2fa" and self.api is not None else None,
                "devices": self._device_names() if self.stage == "2sa" else [],
                "code_sent": self.sent_device_index is not None,
                "pending_email": self.pending_email,
                # 密码验证阶段就会写 Cookie，仅凭文件存在会把「等验证码」
                # 误判成已登录，于是没登录也能点「退出登录」。
                "session_exists": bool(self.config.apple_id)
                and _session_exists(self.config.cookie_dir),
                "last_success": self.last_success,
                "counts": counts,
            }

    def _notice_from_api(self, api: Any) -> str | None:
        getter = getattr(api, "two_factor_delivery_notice", None)
        if callable(getter):
            try:
                return getter()
            except Exception:  # noqa: BLE001
                return None
        return None

    def _two_factor_method(self, api: Any) -> str | None:
        getter = getattr(api, "two_factor_delivery_method", None)
        if callable(getter):
            try:
                return getter()
            except Exception:  # noqa: BLE001
                return None
        return None

    def _request_two_factor(self, api: Any) -> None:
        method = self._two_factor_method(api)
        if method == "security_key":
            raise WebError(
                "此账号要求使用安全密钥，当前网页登录暂不支持。"
                "请改用完整 iCloud 客户端或支持安全密钥的设备。"
            )
        try:
            delivered = api.request_2fa_code()
        except Exception as error:  # noqa: BLE001 - a code may already be visible
            logger.info("2FA request raised; continuing with existing challenge: %s", error)
            delivered = True
        if delivered is False and self._two_factor_method(api) == "security_key":
            raise WebError(
                "此账号要求使用安全密钥，当前网页登录暂不支持。"
            )

    def _finish(self, api: Any) -> dict[str, Any]:
        warnings: list[str] = []
        cursor_warning = None
        # 登录/2FA 后先确认信任票据 X-APPLE-WEBAUTH-TOKEN 已在 jar 里：
        # 缺票时 sync_cursor 必 421，先补票再测照片库。
        try:
            from .pyicloud_backend import ensure_web_session

            ensure_web_session(api)
        except Exception as error:  # noqa: BLE001
            logger.info("登录后确认信任票据失败（不阻断）：%s", error)
        try:
            api.photos.sync_cursor()
        except Exception as error:  # noqa: BLE001
            cursor_warning = (
                "已登录，但读取 iCloud 照片库失败："
                f"{error}。可能原因：Web 会话未完整建立、账号分区不匹配"
                "或网页访问受限；请查看日志中的 cookie 诊断后重试。"
            )
            warnings.append(cursor_warning)
        try:
            session = getattr(api, "session", None)
            # pyicloud 的会话没有 save()，真正落盘的是 _save_session_data；
            # 登录后强制刷一次，确保 X-APPLE-WEBAUTH-* cookie 都写进磁盘。
            saver = getattr(session, "_save_session_data", None) or getattr(
                session, "save", None
            )
            if callable(saver):
                saver()
            # 二.1：只打印键名与域，绝不打印值 —— 一眼看出登录是否真的
            # 建立了 web 会话（X-APPLE-WEBAUTH-* 是后续接口的门票）。
            jar = getattr(session, "cookies", None)
            if jar is not None:
                names = sorted({c.name for c in jar})
                domains = sorted({c.domain for c in jar if c.domain})
                required = (
                    "X-APPLE-WEBAUTH-TOKEN",
                    "X-APPLE-WEBAUTH-USER",
                    "X-APPLE-ID-SESSION-TOKEN",
                )
                missing = [k for k in required if k not in names]
                logger.info("会话 cookie 键名：%s", names)
                logger.info("会话 cookie 域：%s", domains)
                if missing:
                    logger.warning(
                        "登录未建立完整 web 会话，缺失关键 cookie：%s", missing
                    )
                    # 二.1：手动补全 accountLogin / trust 交换，把票补上再落盘
                    try:
                        from igsync.pyicloud_backend import ensure_web_session

                        if ensure_web_session(api):
                            if callable(saver):
                                saver()
                            still = [
                                k for k in required
                                if k not in {c.name for c in jar}
                            ]
                            if still:
                                logger.warning("补全后仍缺：%s", still)
                            else:
                                logger.info("web 会话已补全并落盘")
                    except Exception:  # noqa: BLE001
                        pass
                else:
                    logger.info("关键 web 会话 cookie 齐全")
            # 补全 web 会话/票据后重试照片库读取：否则登录时那次 421 的
            # 警告会留下来误导用户，明明会话已修好却还提示「读取失败」。
            if cursor_warning is not None:
                try:
                    api.photos.sync_cursor()
                except Exception:  # noqa: BLE001
                    pass
                else:
                    warnings = [w for w in warnings if w != cursor_warning]
                    logger.info("补全 web 会话后，iCloud 照片库读取已恢复")
        except Exception:  # noqa: BLE001
            pass

        # 分区/区域端点必须与 cookie 一起落盘，否则恢复时会退回裸主机再次 421
        try:
            from .pyicloud_backend import save_session_state

            save_session_state(self.config, api)
        except Exception as error:  # noqa: BLE001
            logger.info("保存会话状态失败：%s", error)

        # Cookie 里的 webauth 票是最高机密：pyicloud 用 LWPCookieJar.save 落盘，
        # 权限跟随 umask，可能 world-readable。登录落盘后强制收到 0600/0700。
        try:
            from .security import harden_tree

            hardened = harden_tree(self.config.cookie_dir)
            logger.info("Cookie 目录权限已收紧（%d 个条目）", hardened)
        except Exception as error:  # noqa: BLE001
            logger.info("Cookie 权限收紧失败：%s", error)

        try:
            from .pyicloud_backend import clear_auth_context

            clear_auth_context(api)
        except Exception:  # noqa: BLE001
            pass
        self.config.apple_id = self.pending_email or self.config.apple_id
        self.config.region = self.pending_region or self.config.region
        # 登录阶段若 Apple 已明确国区（domainToUse / country=CN），把 region
        # 固化成 cn，后续预览/同步从构造起就走 setup.icloud.com.cn，不再绕 302
        if (
            self.config.region == "auto"
            and (
                getattr(api, "_igsync_domain_hint", "") == "cn"
                or getattr(api, "_is_china_mainland", False)
            )
        ):
            self.config.region = "cn"
            logger.info("登录识别为国区，region 固化为 cn")
        try:
            save_config(self.config, self.config_path)
        except Exception as error:  # noqa: BLE001
            warnings.append(f"登录成功，但保存配置文件失败：{error}")
        try:
            api._password_raw = None
        except Exception:  # noqa: BLE001
            pass
        self.last_success = _iso_now()
        # 登录从不校验 X-APPLE-WEBAUTH-TOKEN，缺了要到调接口才炸，先记下来
        try:
            jar = getattr(getattr(api, "session", None), "cookies", None)
            has = bool(jar is not None and jar.get("X-APPLE-WEBAUTH-TOKEN"))
        except Exception:  # noqa: BLE001
            has = False
        logger.info(
            "登录完成，X-APPLE-WEBAUTH-TOKEN cookie：%s",
            "存在" if has else "缺失（后续接口可能报 421）",
        )
        # reset_pending 会把 self.api 清掉；先留住已认证的对象给引擎复用
        self.authenticated_api = api
        self.reset_pending()
        return {"ok": True, "warning": "\n".join(warnings) or None}

    def _after_login_failure(self, message: str) -> None:
        """登录失败：清掉半截 pending 状态，-900007 再加冷却。

        只清 pending，绝不动已有效的 cookie / 登录态；原始错误先落日志。
        """

        from .security import redact

        logger.info("登录失败（原始错误）：%s", redact(message))
        if "-900007" in message or "srp" in message.lower():
            self._srp_cooldown_until = time.time() + _SRP_COOLDOWN_SECONDS
        try:
            self.reset_pending()
        except Exception:  # noqa: BLE001
            pass

    def login(self, email: str, password: str, region: str) -> dict[str, Any]:
        email = (email or "").strip()
        region = (region or self.config.region or "auto").strip().lower()
        if not email or not password:
            raise WebError("请填写 Apple ID 和密码。")
        if region not in {"auto", "cn", "global"}:
            raise WebError("区域参数无效。")
        # -900007 多为连续重试触发的临时限制，先冷却，避免越试越死
        if self._srp_cooldown_until > time.time():
            remain = int(self._srp_cooldown_until - time.time()) + 1
            raise WebError(
                f"登录过于频繁，请 {remain} 秒后再试。{_SRP_REJECTED_HINT}"
            )
        with self.lock:
            if self.stage is not None or self.api is not None:
                raise WebError("上一次登录仍在等待验证码，请先完成或取消。")
            temp_config = replace(self.config, apple_id=email, region=region)
            # 旧会话缺 X-APPLE-WEBAUTH-TOKEN 时先清掉它：沿用坏 cookie 会
            # 让新登录继续 accountLogin 200 但不被信任，永远拿不到新票。
            try:
                removed = drop_stale_untrusted_session(self.config.cookie_dir)
                if removed:
                    logger.info("重新登录前清理了缺信任票据的旧会话文件：%d 个", removed)
            except Exception as error:  # noqa: BLE001
                logger.info("清理坏会话失败（不阻断）：%s", error)
            try:
                api = create_service(temp_config, password=password)
            except (AuthRequiredError, BackendError) as error:
                self._after_login_failure(str(error))
                raise WebError(_login_error_text(str(error))) from error
            except Exception as error:  # noqa: BLE001
                self._after_login_failure(str(error))
                raise WebError(_login_error_text(str(error))) from error
            # 【必须在 accountLogin 之前】先切到正确分区，否则登录请求打错主机
            try:
                self._ensure_partition(api)
            except Exception as error:  # noqa: BLE001
                logger.info("登录阶段分区切换失败：%s", error)
            self.pending_email = email
            self.pending_region = region
            if getattr(api, "requires_2sa", False):
                devices = list(getattr(api, "trusted_devices", []) or [])
                if not devices:
                    self.reset_pending()
                    raise WebError("此账号要求两步验证，但没有可用的受信任设备。")
                self.api = api
                self.devices = devices
                self.stage = "2sa"
                self.notice = "这是旧版两步验证。请选择设备并发送验证码。"
                return {"ok": False, "stage": "2sa", "devices": self._device_names(),
                        "notice": self.notice}
            if getattr(api, "requires_2fa", False):
                method = self._two_factor_method(api)
                self.api = api
                self.stage = "2fa"
                # 安全密钥无法用 6 位码完成，优先给出明确引导而不是「已发送」
                api_notice = (
                    None if method == "security_key"
                    else self._notice_from_api(api)
                )
                self.notice = (
                    api_notice
                    or _DEFAULT_2FA_NOTICE.get(method)
                    or "验证码已发送至受信任设备。"
                )
                # 认证阶段 Apple 往往已经投递过验证码。补发不再同步等待——
                # 那是用户「验证码都出来了界面还没到」的直接原因。
                threading.Thread(
                    target=self._dispatch_two_factor,
                    args=(api,),
                    daemon=True,
                    name="igsync-2fa-dispatch",
                ).start()
                return {
                    "ok": False, "stage": "2fa", "notice": self.notice,
                    "method": method,
                }
            result = self._finish(api)
            return result

    def verify_2fa(self, code: str) -> dict[str, Any]:
        code = (code or "").strip().replace(" ", "")
        with self.lock:
            if self.stage != "2fa" or self.api is None:
                raise WebError("当前没有等待中的验证码。")
            if not code:
                raise WebError("请输入验证码。")
            api = self.api
            accepted = self._submit_2fa_code(api, code)
            if not accepted:
                # 关键区分：validate_2fa_code 返回 not requires_2sa，
                # 而 requires_2sa 靠 hsaTrustedBrowser 判定且**验证后不复位**，
                # 所以「码对但会话未受信任」也会返回 False —— 那不是码错。
                # 信任已建立却仍返回 False → 码确实错了；
                # 信任没建立 → 是「会话未受信任」，不是码的问题。
                if bool(getattr(api, "is_trusted_session", False)):
                    raise WebError(
                        "验证码不正确或已过期，请输入最新收到的验证码。"
                        "若刚点过「重新发送」，旧码会立即失效。"
                    )
                raise WebError(
                    "验证码已提交，但会话未被 Apple 信任，未能完成登录。"
                    "请点「重新发送」获取新码后重试；仍失败请查看日志中的错误码。"
                )
            # 【关键】trust_session 会发 accountLogin，必须先切到正确分区，
            # 否则登录请求打到错误主机直接 421（真机那条无 pXX- 前缀的日志）。
            try:
                self._ensure_partition(api)
            except Exception as error:  # noqa: BLE001
                logger.info("2FA 后分区切换失败：%s", error)
            if not getattr(api, "is_trusted_session", True):
                try:
                    api.trust_session()
                except Exception as error:  # noqa: BLE001
                    logger.info("trust_session failed after 2FA: %s", error)
            return self._finish(api)

    @staticmethod
    def _submit_2fa_code(api: Any, code: str) -> bool:
        """提交验证码；失败时把 Apple 的错误码（如 -21669）落日志。

        -21669 = 验证码错误或过期。pyicloud 的 validate_2fa_code 会把响应异常
        吞掉只返回 False，所以这里在失败后再取一次原始错误码用于诊断。
        """

        try:
            ok = api.validate_2fa_code(code)
        except Exception as error:  # noqa: BLE001
            detail = redact(str(error))
            code_text = _extract_err_code(detail)
            logger.warning(
                "2FA 提交异常：%s%s",
                detail or type(error).__name__,
                f"（错误码 {code_text}）" if code_text else "",
            )
            return False
        if ok:
            return True
        # 取原始错误码：Apple 返回 -21669 表示码错/过期
        raw = _last_2fa_error(api)
        logger.warning(
            "2FA 验证未通过，原始错误：%s", raw or "无（可能为信任未建立）"
        )
        return False

    def _ensure_partition(self, api: Any) -> str:
        """登录阶段就切分区 —— **必须在 accountLogin 之前**。

        accountLogin 是 trust_session() 里发的，早于 connect()。若等到 connect
        才切分区，accountLogin 已经打到错误主机并返回 421 了（真机日志里那条
        `setup.icloud.com/setup/ws/1/accountLogin` 就是没有 pXX- 前缀的证据）。
        """

        from .pyicloud_backend import (
            apply_partition,
            detect_partition,
            enforce_region_endpoint,
        )

        _instrument_session(api)
        apply_browser_ua(api)
        # region 先定基线：国区强制 .cn，再叠加分区
        region = str(getattr(self.config, "region", "auto") or "auto")
        enforce_region_endpoint(api, region)
        before = str(getattr(api, "_setup_endpoint", "") or "")
        partition, diag = detect_partition(api)
        after = str(getattr(api, "_setup_endpoint", "") or "")
        logger.info("分区探测（登录阶段）：%s", diag)
        if partition and before == after:
            endpoint = apply_partition(api, partition)
            logger.info("setup 端点已切换：%s", endpoint)
        elif after != before:
            logger.info("已按国区信号切换到 %s", after)
        else:
            logger.info("未拿到分区头，保持原 setup 端点")
        return partition or ""

    def _dispatch_two_factor(self, api: Any) -> None:
        """Best-effort resend; never blocks the response the user is waiting for."""

        try:
            api.request_2fa_code()
        except Exception as error:  # noqa: BLE001 - 重新发送按钮可重试
            logger.info("background 2FA dispatch failed: %s", error)

    def resend_2fa(self) -> dict[str, Any]:
        with self.lock:
            if self.stage != "2fa" or self.api is None:
                raise WebError("当前没有等待中的验证码。")
            now = time.time()
            if now < self._resend_cooldown_until:
                remain = int(self._resend_cooldown_until - now) + 1
                raise WebError(f"请 {remain} 秒后再重发验证码。")
            try:
                self.api.request_2fa_code()
            except Exception as error:  # noqa: BLE001
                raise WebError(f"重新发送失败：{error}") from error
            self._resend_cooldown_until = time.time() + 60
            # 「重发即作废」：旧码立刻失效，必须提示用户用最新码
            self._code_epoch = int(time.time() * 1000)
            base = self._notice_from_api(self.api) or "验证码已重新发送。"
            self.notice = f"{base} 旧验证码已失效，请输入最新收到的验证码。"
            return {
                "ok": True, "stage": "2fa", "notice": self.notice,
                "cooldown": 60,
            }

    def send_2sa(self, index: int) -> dict[str, Any]:
        with self.lock:
            if self.stage != "2sa" or self.api is None:
                raise WebError("当前没有等待中的设备验证。")
            if index < 0 or index >= len(self.devices):
                raise WebError("设备编号无效。")
            device = self.devices[index]
            try:
                sent = self.api.send_verification_code(device)
            except Exception as error:  # noqa: BLE001
                raise WebError(f"发送验证码失败：{error}") from error
            if not sent:
                raise WebError("发送验证码失败。")
            self.sent_device_index = index
            return {"ok": True, "stage": "2sa", "code_sent": True}

    def verify_2sa(self, code: str) -> dict[str, Any]:
        code = (code or "").strip()
        with self.lock:
            if self.stage != "2sa" or self.api is None:
                raise WebError("当前没有等待中的设备验证。")
            if self.sent_device_index is None:
                raise WebError("请先向设备发送验证码。")
            if not code:
                raise WebError("请输入验证码。")
            device = self.devices[self.sent_device_index]
            try:
                valid = self.api.validate_verification_code(device, code)
            except Exception as error:  # noqa: BLE001
                raise WebError(f"验证码验证失败：{error}") from error
            if not valid:
                raise WebError("验证码不正确，请重试。")
            return self._finish(self.api)

    def cancel(self) -> None:
        with self.lock:
            self.reset_pending()


class _Handler(BaseHTTPRequestHandler):
    server_version = "igsync-web"
    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> LoginWebApp:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Never log query strings (the random access token lives there).
        return

    def _parse_cookies(self) -> dict[str, str]:
        result: dict[str, str] = {}
        header = self.headers.get("Cookie", "")
        for part in header.split(";"):
            if "=" not in part:
                continue
            key, value = part.split("=", 1)
            result[key.strip()] = value.strip()
        return result

    def _host_allowed(self) -> bool:
        """Host 白名单：防 DNS rebinding 访问本机控制台。"""

        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return True
        port = self.server.server_address[1]
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if port == 80:
            allowed.update({"127.0.0.1", "localhost"})
        return host in allowed

    def _origin_allowed(self) -> bool:
        """POST 同源校验：有 Origin/Referer 时必须指向本机控制台。"""

        origin = (self.headers.get("Origin") or "").strip().lower()
        if not origin:
            referer = (self.headers.get("Referer") or "").strip().lower()
            if not referer:
                return True
            parsed_ref = urlsplit(referer)
            origin = f"{parsed_ref.scheme}://{parsed_ref.netloc}".lower()
        if origin == "null":
            return False
        parsed = urlsplit(origin)
        if parsed.scheme != "http":
            return False
        port = self.server.server_address[1]
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if port == 80:
            allowed.update({"127.0.0.1", "localhost"})
        return parsed.netloc.lower() in allowed

    def _cookie_headers(self) -> dict[str, str]:
        return {
            "Set-Cookie": "igsync_access="
            + self.app.token
            + "; HttpOnly; SameSite=Strict; Path=/"
        }

    def _authorized(self) -> bool:
        provided = self._parse_cookies().get("igsync_access") or ""
        return hmac.compare_digest(provided, self.app.token)

    def _send(self, code: int, payload: bytes, content_type: str, extra=None) -> None:
        headers = {
            "Content-Type": content_type,
            "Content-Length": str(len(payload)),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "X-Frame-Options": "DENY",
        }
        if content_type.startswith("text/html"):
            nonce = secrets.token_urlsafe(16)
            html = payload.decode("utf-8")
            html = html.replace("<style>", f'<style nonce="{nonce}">')
            html = html.replace("<script>", f'<script nonce="{nonce}">')
            payload = html.encode("utf-8")
            headers["Content-Length"] = str(len(payload))
            headers["Content-Security-Policy"] = (
                "default-src 'none'; "
                f"script-src 'nonce-{nonce}'; "
                f"style-src 'nonce-{nonce}'; "
                "style-src-attr 'unsafe-inline'; "
                "img-src 'self' data: blob:; "
                "media-src 'self' blob:; "
                "connect-src 'self'; "
                "frame-ancestors 'none'; "
                "base-uri 'none'; "
                "form-action 'self'"
            )
        headers.update(extra or {})
        self.send_response(code)
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def _json(self, code: int, data: dict[str, Any]) -> None:
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send(code, payload, "application/json; charset=utf-8")

    def _forbidden(self) -> None:
        self._send(
            403,
            "<h1>403</h1><p>请使用 <code>igsync web</code> 打印的带令牌链接打开本页。</p>".encode(),
            "text/html; charset=utf-8",
        )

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
            # 页面不含敏感数据；地址栏 fragment 里的令牌由前端 POST
            # /api/session 换取 HttpOnly Cookie，不会发给服务器日志。
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            return
        if not self._authorized():
            self._forbidden()
            return
        if parsed.path == "/api/status":
            self._json(200, self.app.status())
        elif parsed.path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._host_allowed():
            self._json(403, {"error": "Host 不在允许列表"})
            return
        if not self._origin_allowed():
            self._json(403, {"error": "跨站请求被拒绝"})
            return
        parsed = urlsplit(self.path)
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length < 0 or length > MAX_BODY:
            self._json(413, {"error": "request too large"})
            return
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._json(400, {"error": "invalid JSON"})
            return
        if not isinstance(data, dict):
            self._json(400, {"error": "invalid request"})
            return
        if parsed.path == "/api/session":
            provided = self.headers.get("X-Token")
            if not provided and isinstance(data.get("token"), str):
                provided = str(data.get("token"))
            if not isinstance(provided, str) or not hmac.compare_digest(
                provided, self.app.token
            ):
                self._json(403, {"error": "令牌无效"})
                return
            self._send(
                200,
                json.dumps({"ok": True}).encode("utf-8"),
                "application/json; charset=utf-8",
                extra=self._cookie_headers(),
            )
            return
        if not self._authorized():
            self._forbidden()
            return
        try:
            if parsed.path == "/api/login":
                result = self.app.login(
                    str(data.get("email", "")),
                    str(data.get("password", "")),
                    str(data.get("region", "auto")),
                )
                self._json(200, result)
            elif parsed.path == "/api/2fa":
                self._json(200, self.app.verify_2fa(str(data.get("code", ""))))
            elif parsed.path == "/api/resend-2fa":
                self._json(200, self.app.resend_2fa())
            elif parsed.path == "/api/2sa/send":
                index = data.get("index")
                if not isinstance(index, int):
                    raise WebError("设备编号无效。")
                self._json(200, self.app.send_2sa(index))
            elif parsed.path == "/api/2sa/verify":
                self._json(200, self.app.verify_2sa(str(data.get("code", ""))))
            elif parsed.path == "/api/cancel":
                self.app.cancel()
                self._json(200, {"ok": True})
            else:
                self._json(404, {"error": "not found"})
        except WebError as error:
            self._json(400, {"error": str(error)})
        except (AuthRequiredError, BackendError, SyncError) as error:
            self._json(400, {"error": str(error)})
        except Exception as error:  # noqa: BLE001
            logger.exception("Unhandled web login error")
            self._json(500, {"error": f"服务器错误：{error}"})


class LoginWebServer:
    def __init__(self, config: Config, config_path: str, *, port: int = 8787) -> None:
        self.config = config
        self.config_path = config_path
        self.port = port
        self.app = LoginWebApp(config, config_path)
        self.httpd: ThreadingHTTPServer | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/#t={self.app.token}"

    def serve_forever(self) -> None:
        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), _Handler)
        self.httpd.app = self.app  # type: ignore[attr-defined]
        print(f"在手机/电脑浏览器打开：{self.url}", flush=True)
        print("这个页面只监听 127.0.0.1；密码只用于本机登录，不会写入配置。", flush=True)
        print("登录完成后按 Ctrl+C 停止这个本地页面。", flush=True)
        try:
            self.httpd.serve_forever()
        finally:
            self.httpd.server_close()

    def close(self) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()


PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>相镜 · 登录 Apple 账号</title>
<style>
:root { --bg:#f3f4f6; --card:#fff; --text:#111827; --muted:#6b7280; --line:#e5e7eb;
        --primary:#2563eb; --danger:#b91c1c; --ok:#047857; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#0f172a; --card:#111827; --text:#f9fafb; --muted:#9ca3af; --line:#374151;
          --primary:#60a5fa; --danger:#f87171; --ok:#34d399; }
}
* { box-sizing: border-box; }
body { margin:0; padding:22px 14px 40px; background:var(--bg); color:var(--text);
       font:16px/1.55 system-ui, -apple-system, "PingFang SC", "Noto Sans SC", sans-serif; }
main { max-width:480px; margin:0 auto; }
h1 { font-size:24px; margin:0 0 4px; letter-spacing:-.01em; }
h1 small { font-weight:500; color:var(--muted); font-size:13px; margin-left:6px; }
h2 { font-size:17px; margin:0 0 12px; }
p { margin:8px 0; }
.muted { color:var(--muted); font-size:14px; }
section, .card { background:var(--card); border:1px solid var(--line); border-radius:14px;
                 padding:16px; margin-top:14px; }
label { display:block; margin:12px 0 0; font-size:14px; color:var(--muted); }
input, select { width:100%; margin-top:5px; padding:11px 12px; font:inherit; color:var(--text);
                background:var(--card); border:1px solid var(--line); border-radius:10px; }
input:focus, select:focus { outline:2px solid color-mix(in srgb, var(--primary) 45%, transparent);
                            border-color:var(--primary); }
button { display:inline-flex; align-items:center; justify-content:center; min-height:44px;
         margin-top:14px; padding:0 16px; font:inherit; font-weight:600; cursor:pointer;
         color:#fff; background:var(--primary); border:0; border-radius:10px; }
button.secondary { color:var(--text); background:transparent; border:1px solid var(--line); }
button.block { width:100%; }
button:disabled { opacity:.55; cursor:default; }
#message { min-height:1.5em; margin:12px 0 0; font-size:14px; white-space:pre-wrap; }
#message.error { color:var(--danger); }
#message.ok { color:var(--ok); }
.status { font-size:13px; color:var(--muted); }
.status div { display:flex; justify-content:space-between; gap:12px; padding:5px 0;
              border-bottom:1px dashed var(--line); }
.status div:last-child { border-bottom:0; }
.hint { margin-top:16px; color:var(--muted); font-size:12px; }
[hidden] { display:none !important; }
code { font-family:ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size:13px; }
</style>
</head>
<body>
<main>
  <h1>相镜 <small>iCloud Gallery Sync</small></h1>
  <p class="muted">登录 Apple 账号，开始 iCloud 照片 ↔ 本机相册的双向同步。</p>
  <p id="message" role="status"></p>

  <section id="login-section">
    <h2>登录 Apple 账号</h2>
    <form id="login-form" autocomplete="on">
      <label>Apple ID
        <input id="email" name="email" type="email" autocomplete="username"
               inputmode="email" required>
      </label>
      <label>密码
        <input id="password" name="password" type="password"
               autocomplete="current-password" required>
      </label>
      <label>账号区域
        <select id="region" name="region">
          <option value="auto">自动（默认）</option>
          <option value="cn">中国大陆（iCloud.com.cn）</option>
          <option value="global">其他地区</option>
        </select>
      </label>
      <button class="block" type="submit" id="login-button">登录</button>
    </form>
    <p class="hint">密码只发送到本机 127.0.0.1 的这个页面，仅用于本次 Apple
      登录，不会写入配置文件、状态库或日志。登录会话 Cookie 会保存在本机
      Cookie 目录中。</p>
  </section>

  <section id="twofa-section" hidden>
    <h2>输入验证码</h2>
    <p id="twofa-notice" class="muted"></p>
    <form id="twofa-form">
      <label>6 位验证码
        <input id="twofa-code" inputmode="numeric" autocomplete="one-time-code"
               maxlength="10" required>
      </label>
      <button type="submit">验证并登录</button>
      <button type="button" class="secondary" id="twofa-resend">重新发送验证码</button>
      <button type="button" class="secondary" id="twofa-cancel">取消</button>
    </form>
  </section>

  <section id="twosa-section" hidden>
    <h2>两步验证</h2>
    <p class="muted">选择接收验证码的受信任设备。</p>
    <select id="twosa-device"></select>
    <button type="button" id="twosa-send">发送验证码</button>
    <form id="twosa-form" hidden>
      <label>验证码
        <input id="twosa-code" inputmode="numeric" autocomplete="one-time-code" required>
      </label>
      <button type="submit">验证并登录</button>
      <button type="button" class="secondary" id="twosa-cancel">取消</button>
    </form>
  </section>

  <section id="success-section" hidden>
    <h2>登录成功</h2>
    <p>Apple 会话已保存。现在可以运行 <code>igsync sync</code> 查看一次结果，
      或运行 <code>igsync run</code> 开始常驻双向同步。</p>
  </section>

  <section class="card">
    <h2>当前状态</h2>
    <div class="status" id="status-box">
      <div><span>登录会话</span><span id="s-session">…</span></div>
      <div><span>Apple ID</span><span id="s-email">…</span></div>
      <div><span>iCloud 资产</span><span id="s-remote">…</span></div>
      <div><span>本地文件</span><span id="s-local">…</span></div>
      <div><span>关联（已去重）</span><span id="s-links">…</span></div>
      <div><span>iCloud 下载目录</span><span id="s-mirror">…</span></div>
    </div>
  </section>
</main>
<script>
const $ = (id) => document.getElementById(id);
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
const msg = (text, kind) => {
  const el = $("message");
  el.textContent = text || "";
  el.className = kind || "";
};
async function call(path, body) {
  const res = await fetch(path, {
    method: body === undefined ? "GET" : "POST",
    headers: body === undefined ? {} : {"Content-Type": "application/json"},
    body: body === undefined ? undefined : JSON.stringify(body),
    credentials: "same-origin",
  });
  let data = {};
  try { data = await res.json(); } catch (e) { /* keep empty */ }
  if (!res.ok) throw new Error(data.error || ("请求失败（" + res.status + "）"));
  return data;
}
function showSection(name) {
  for (const id of ["login-section", "twofa-section", "twosa-section", "success-section"]) {
    $(id).hidden = id !== name;
  }
}
function renderStatus(data) {
  const c = data.counts || {};
  $("s-session").textContent = data.session_exists ? "已保存" : "未登录";
  $("s-email").textContent = data.config.apple_id || "未设置";
  $("s-remote").textContent = c.remote_present === undefined ? "—" : c.remote_present;
  $("s-local").textContent = c.local_present === undefined ? "—" : c.local_present;
  $("s-links").textContent = c.links === undefined ? "—" : c.links;
  $("s-mirror").textContent = data.config.mirror_dir || "未设置";
}
async function refreshStatus() {
  try {
    const data = await call("/api/status");
    renderStatus(data);
    if (!$("email").value) $("email").value = data.config.apple_id || "";
    if (data.config.region) $("region").value = data.config.region;
    if (data.stage === "2fa") {
      showSection("twofa-section");
      $("twofa-notice").textContent = data.notice || "";
    } else if (data.stage === "2sa") {
      showSection("twosa-section");
      const select = $("twosa-device");
      select.textContent = "";
      data.devices.forEach((name, index) => {
        const opt = document.createElement("option");
        opt.value = String(index);
        opt.textContent = name;
        select.appendChild(opt);
      });
      if (data.code_sent) $("twosa-form").hidden = false;
    }
    return data;
  } catch (e) {
    msg(e.message || String(e), "error");
  }
}
function busy(button, on) {
  button.disabled = on;
  button.textContent = on ? "请稍候…" : button.dataset.label || button.textContent;
}
$("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = $("login-button");
  msg("正在登录 Apple，请稍候…");
  button.disabled = true;
  try {
    const data = await call("/api/login", {
      email: $("email").value.trim(),
      password: $("password").value,
      region: $("region").value,
    });
    $("password").value = "";
    if (data.ok) {
      showSection("success-section");
      msg(data.warning || "登录成功。", data.warning ? "" : "ok");
    } else if (data.stage === "2fa") {
      showSection("twofa-section");
      $("twofa-notice").textContent = data.notice || "";
      msg("请输入受信任设备上显示的验证码。");
    } else if (data.stage === "2sa") {
      showSection("twosa-section");
      const select = $("twosa-device");
      select.textContent = "";
      data.devices.forEach((name, index) => {
        const opt = document.createElement("option");
        opt.value = String(index);
        opt.textContent = name;
        select.appendChild(opt);
      });
      msg("请选择设备并发送验证码。");
    }
    refreshStatus();
  } catch (e) {
    msg(e.message || String(e), "error");
  } finally {
    button.disabled = false;
  }
});
$("twofa-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  msg("正在验证…");
  try {
    const data = await call("/api/2fa", {code: $("twofa-code").value});
    if (data.ok) {
      showSection("success-section");
      msg(data.warning || "登录成功。", data.warning ? "" : "ok");
    }
    refreshStatus();
  } catch (e) {
    msg(e.message || String(e), "error");
  }
});
let resendCooldownTimer = null;
function startResendCooldown(seconds) {
  const btn = $("twofa-resend");
  let left = Math.max(1, Math.min(60, Number(seconds) || 60));
  btn.disabled = true;
  btn.textContent = left + "s 后可重发";
  clearInterval(resendCooldownTimer);
  resendCooldownTimer = setInterval(() => {
    left -= 1;
    if (left <= 0) {
      clearInterval(resendCooldownTimer);
      btn.disabled = false;
      btn.textContent = "重新发送验证码";
      return;
    }
    btn.textContent = left + "s 后可重发";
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
    btn.textContent = "重新发送验证码";
    msg(e.message || String(e), "error");
  }
});
$("twofa-cancel").addEventListener("click", async () => {
  try {
    await call("/api/cancel", {});
    showSection("login-section");
    msg("已取消这次登录。");
  } catch (e) { msg(e.message || String(e), "error"); }
});
$("twosa-send").addEventListener("click", async () => {
  try {
    await call("/api/2sa/send", {index: Number($("twosa-device").value)});
    $("twosa-form").hidden = false;
    msg("验证码已发送，请查收。");
  } catch (e) { msg(e.message || String(e), "error"); }
});
$("twosa-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  msg("正在验证…");
  try {
    const data = await call("/api/2sa/verify", {code: $("twosa-code").value});
    if (data.ok) {
      showSection("success-section");
      msg(data.warning || "登录成功。", data.warning ? "" : "ok");
    }
    refreshStatus();
  } catch (e) { msg(e.message || String(e), "error"); }
});
$("twosa-cancel").addEventListener("click", async () => {
  try {
    await call("/api/cancel", {});
    showSection("login-section");
    $("twosa-form").hidden = true;
    msg("已取消这次登录。");
  } catch (e) { msg(e.message || String(e), "error"); }
});
(async () => {
  await bootstrapAccessToken();
  refreshStatus();
})();
</script>
</body>
</html>
"""

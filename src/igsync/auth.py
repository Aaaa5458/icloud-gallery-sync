"""Interactive Apple Account login.

The password is read from the terminal only, and is never written to our
config or state. The Apple web session cookies are persisted by pyicloud in
the configured cookie directory (mode 0700). Optionally pyicloud can store the
password in the OS keyring so the daemon can re-authenticate unattended.
"""

from __future__ import annotations

import getpass
import logging
import sys
import time
from collections.abc import Callable
from typing import Any, TextIO

from .config import Config
from .errors import AuthRequiredError, BackendError


def _auth_exceptions():
    import pyicloud.exceptions as exc

    return exc


#: 每个 Apple 请求的 (连接, 读取) 超时秒数。
#:
#: pyicloud 把 timeout 默认成 None，也就是无限等待。任何一个 Apple 端点
#: 卡住，`/api/login` 就永远不会返回，前端会一直停在「正在登录」，
#: 验证码输入框也就永远出不来。这里给所有出站请求兜一个上限。
REQUEST_TIMEOUT = (10.0, 40.0)


def apply_request_timeout(service: Any, timeout: tuple[float, float] = REQUEST_TIMEOUT) -> None:
    """Give every request a deadline so a stalled endpoint cannot hang the UI."""

    session = getattr(service, "session", None)
    if session is None:
        return
    for name in ("request", "request_raw"):
        original = getattr(session, name, None)
        if original is None or getattr(original, "_igsync_timeout", False):
            continue

        def wrap(fn):
            def call(*args, **kwargs):
                kwargs.setdefault("timeout", timeout)
                return fn(*args, **kwargs)

            call._igsync_timeout = True  # type: ignore[attr-defined]
            return call

        setattr(session, name, wrap(original))


logger = logging.getLogger("igsync.auth")


def _is_transient_srp_error(error: Exception) -> bool:
    """Apple 的 SRP 发起失败是瞬时的；密码错误不会长这样。"""

    text = str(error).lower()
    return "srp" in text or "-900007" in text


def service_kwargs(config: Config) -> dict:
    china_mainland = None if config.region == "auto" else config.region == "cn"
    return {
        "apple_id": config.apple_id,
        "cookie_directory": config.cookie_dir,
        "china_mainland": china_mainland,
        "accept_terms": True,
    }


def create_service(config: Config, password: str | None = None):
    """Create a PyiCloudService, translating likely auth/network failures."""

    from pyicloud import PyiCloudService

    exc = _auth_exceptions()
    auth_names = (
        "PyiCloudFailedLoginException",
        "PyiCloudAuthRequiredException",
        "PyiCloud2FARequiredException",
        "PyiCloud2SARequiredException",
        "PyiCloudNoStoredPasswordAvailableException",
        "PyiCloudAccountLockedException",
        "PyiCloudPasswordException",
    )
    connection_names = (
        "PyiCloudConnectionException",
        "PyiCloudServiceUnavailable",
        "PyiCloudPCSTimeoutException",
    )
    auth_errors = tuple(
        cls for name in auth_names if (cls := getattr(exc, name, None)) is not None
    )
    connection_errors = tuple(
        cls for name in connection_names if (cls := getattr(exc, name, None)) is not None
    )
    kwargs = service_kwargs(config)
    if kwargs.get("china_mainland") is None:
        # auto：之前会话已确认国区时，登录也从 .cn 起步，避免 accountLogin 302
        try:
            from .pyicloud_backend import load_session_state

            saved = load_session_state(config)
            if saved and saved.get("domain_hint") == "cn":
                kwargs["china_mainland"] = True
        except Exception as error:  # noqa: BLE001
            logger.info("读取区域提示失败（不阻断）：%s", error)
    if password is not None:
        # Apple 偶发在 SRP 发起阶段直接回 400（-900007），第二次就好。
        # 只对这种明确的瞬时错误重试一次，避免把密码错误也重试成锁号。
        for attempt in (1, 2):
            try:
                service = PyiCloudService(password=password, **kwargs)
                break
            except auth_errors as error:
                if attempt == 1 and _is_transient_srp_error(error):
                    logger.info("SRP initiation failed, retrying once: %s", error)
                    time.sleep(2.0)
                    continue
                raise AuthRequiredError(str(error)) from error
            except connection_errors as error:
                raise BackendError(str(error)) from error
        apply_request_timeout(service)
        _prepare_service_session(service, config)
        return service
    # 引擎/预览路径：我们按设计不保存密码。PyiCloudService 会在读取
    # 密码失败时直接抛错，压根走不到「复用已保存会话」那一步，
    # 于是预览和同步都会报 No password set。先建服务再手动 authenticate，
    # 让它优先复用 cookie 目录里的会话。
    kwargs["authenticate"] = False
    try:
        service = PyiCloudService(password=password, **kwargs)
    except auth_errors as error:
        raise AuthRequiredError(str(error)) from error
    except connection_errors as error:
        raise BackendError(str(error)) from error
    apply_request_timeout(service)
    _prepare_service_session(service, config)
    # 旧 cookie 文件可能只剩 session_token 而缺 X-APPLE-WEBAUTH-TOKEN（Apple
    # 只对通过 2FA 的会话发这张票）。缺票时 authenticate() 的复用检查会直接
    # 失败、误走 2FA 并报 No password set。先尽力把票补回来再认证。
    try:
        from .pyicloud_backend import (
            _webauth_cookie_usable,
            recover_webauth_session,
            session_diagnostics,
        )

        if not _webauth_cookie_usable(service):
            logger.info(
                "缺少可用的 X-APPLE-WEBAUTH-TOKEN，先尝试从已有会话恢复信任票据：%s",
                session_diagnostics(service),
            )
            recover_webauth_session(service)
    except Exception as error:  # noqa: BLE001
        logger.info("恢复信任票据失败（不阻断）：%s", error)
    # password is None：引擎/预览路径，按设计不保存密码，优先复用 cookie 会话。
    # 刚登录完立刻跑预览时，会话文件可能还没写稳；先重试一次再判定过期，
    # 否则一次瞬时失败就会让用户刚登录就被退回重新登录。
    last_error = _authenticate_with_domain_retry(service, connection_errors)
    if last_error is not None:
        message = str(last_error)
        lowered = message.lower()
        # 「No password set」= 缺信任票据导致复用失败，不是密码错；「Missing
        # X-APPLE-WEBAUTH-TOKEN」同理。两者都不能清 cookie（抛 AuthRequiredError
        # 会被过期处理器当成死会话清登录态，刚登录一点预览就掉登录）。
        if (
            "no password set" in lowered
            or "we bauth" in lowered.replace("-", "")
            or "missing x-apple" in lowered
        ):
            try:
                from .pyicloud_backend import session_diagnostics

                logger.warning("信任票据缺失诊断：%s", session_diagnostics(service))
            except Exception:  # noqa: BLE001
                pass
            raise BackendError(
                "会话缺少 iCloud 信任票据（X-APPLE-WEBAUTH-TOKEN），无法读取照片库。"
                "请点上方「重新登录」，输入密码并在验证码步骤完成验证，"
                "即可重新获取信任票据。"
            ) from last_error
        if "421" in message:
            raise BackendError(
                "照片库访问受限（421），可能原因：缺少 iCloud 信任票据、"
                "账号分区不匹配或网页访问受限。"
                "请重试并查看日志中的 cookie 诊断。"
            ) from last_error
        raise AuthRequiredError(
            f"会话已过期或不可用，请重新登录：{last_error}"
        ) from last_error
    # 登录成功后仍缺信任票据时再补一次（trust / accountLogin / www 访问），
    # 并把已纠正的国区域端点落盘，避免下次预览又从裸 setup.icloud.com 起步。
    try:
        from .pyicloud_backend import (
            _webauth_cookie_usable,
            recover_webauth_session,
            save_session_state,
        )

        if not _webauth_cookie_usable(service):
            recover_webauth_session(service)
        save_session_state(config, service)
    except Exception as error:  # noqa: BLE001
        logger.info("补全 web 会话 / 落盘区域状态失败（不阻断）：%s", error)
    return service


def _prepare_service_session(service: Any, config: Config) -> None:
    """在 accountLogin 之前装好请求日志、区域端点与分区状态。

    accountLogin 在 authenticate() 里发出；必须在它之前把日志包装与区域/
    分区端点定好，才能捕获并消费 Apple 的 302 domainToUse 或 validate 421
    响应体里的 country=CN，否则登录请求打到裸 setup.icloud.com 直接 421
    （真机日志实证）。
    """

    # 2FA 挑战刚建立（密码步已完成，Apple 已下发 session_id/scnt 与推送）：
    # 先固定挑战期的 idmsa 认证头，再做区域/分区切换，避免 Origin 与
    # X-Apple-OAuth-Redirect-URI 被改成 .com.cn 后验证码提交返回 401。
    try:
        from .pyicloud_backend import auth_challenge_pending, capture_auth_context

        if auth_challenge_pending(service):
            pinned = capture_auth_context(service)
            if pinned:
                logger.info(
                    "已固定 2FA 挑战的 idmsa 认证头（%d 项），切区不改认证绑定",
                    len(pinned),
                )
    except Exception as error:  # noqa: BLE001
        logger.info("固定 2FA 认证头失败（不阻断）：%s", error)
    try:
        from .pyicloud_backend import (
            apply_partition,
            detect_partition,
            enforce_region_endpoint,
            switch_region_domain,
        )
        from .webui import _instrument_session, apply_browser_ua

        _instrument_session(service)
        apply_browser_ua(service)
        region = str(getattr(config, "region", "auto") or "auto")
        enforce_region_endpoint(service, region)
        # 优先复用落盘的分区/端点/domainToUse，避免退回裸 setup.icloud.com
        saved: dict = {}
        try:
            from .pyicloud_backend import load_session_state, restore_session_state

            saved = load_session_state(config)
            if saved:
                restore_session_state(service, saved)
                # 已确认国区但配置仍是 auto 时，直接沿用 .cn，不再绕 302
                if region == "auto" and saved.get("domain_hint") == "cn":
                    switch_region_domain(service, "cn")
        except Exception as error:  # noqa: BLE001
            logger.info("恢复会话状态失败：%s", error)
        _before = str(getattr(service, "_setup_endpoint", "") or "")
        _partition, _pdiag = detect_partition(service)
        _after = str(getattr(service, "_setup_endpoint", "") or "")
        # 切域后 Apple 响应头的 partition 属于旧域，不要套到新域主机上
        if _partition and _before == _after:
            apply_partition(service, _partition)
        logger.info("登录前分区处理：%s → %s", _pdiag,
                    getattr(service, "_setup_endpoint", "?"))
    except Exception as error:  # noqa: BLE001
        logger.warning("登录前分区处理失败（不阻断）：%s", error)


def _authenticate_with_domain_retry(
    service: Any, connection_errors: tuple[type[Exception], ...]
) -> Exception | None:
    """执行 authenticate()；若 accountLogin 回 302 domainToUse 则切域重放一次。

    Apple 对国区账号但打到 .com 主机的 accountLogin 会回 302 +
    ``{"domainToUse":"iCloud.com.cn"}``，pyicloud 会把它当成失败。请求包装
    器已据此修正端点与请求头，这里只需重放一次认证即可在正确域上成功。
    返回 None 表示成功，否则返回最后一个异常（由调用方决定如何映射）。
    """

    session = getattr(service, "session", None)
    if session is not None:
        try:
            session._igsync_domain_redirect = False
        except Exception:  # noqa: BLE001
            pass
    last_error: Exception | None = None
    for attempt in (1, 2):
        try:
            service.authenticate()
            return None
        except connection_errors as error:
            raise BackendError(str(error)) from error
        except Exception as error:  # noqa: BLE001 - 含 auth_errors
            last_error = error
            redirected = bool(getattr(session, "_igsync_domain_redirect", False))
            if attempt == 1 and redirected:
                logger.info(
                    "accountLogin 返回 domainToUse，已切换到 %s，重试 authenticate",
                    getattr(service, "_setup_endpoint", "?"),
                )
                try:
                    session._igsync_domain_redirect = False
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(0.5)
                continue
            if attempt == 1:
                # 缺信任票据导致的 2FA/No password set：先尝试补回票再重放一次
                try:
                    from .pyicloud_backend import (
                        _webauth_cookie_usable,
                        recover_webauth_session,
                    )

                    if (
                        not _webauth_cookie_usable(service)
                        and recover_webauth_session(service)
                    ):
                        logger.info(
                            "已补回 X-APPLE-WEBAUTH-TOKEN，重试 authenticate"
                        )
                        time.sleep(0.5)
                        continue
                except Exception as recover_error:  # noqa: BLE001
                    logger.info("重试前恢复信任票据失败：%s", recover_error)
            break
    return last_error


def _print_2fa_hint(api) -> None:
    method_getter = getattr(api, "two_factor_delivery_method", None)
    method = method_getter() if callable(method_getter) else None
    if method == "security_key":
        raise AuthRequiredError(
            "此账号要求使用安全密钥，当前命令行/网页方式暂不支持，请改用完整 iCloud 客户端。"
        )
    try:
        delivered = api.request_2fa_code()
    except Exception as error:  # noqa: BLE001 - a code may already be visible
        print(f"请求验证码时出错（{error}），如果设备上已经显示验证码，可直接输入。")
        delivered = True
    if delivered is False:
        method_getter = getattr(api, "two_factor_delivery_method", None)
        method = method_getter() if callable(method_getter) else None
        if method == "security_key":
            raise AuthRequiredError(
                "此账号要求使用安全密钥，当前命令行/网页方式暂不支持。"
            )
    notice = None
    getter = getattr(api, "two_factor_delivery_notice", None)
    if callable(getter):
        try:
            notice = getter()
        except Exception:  # noqa: BLE001
            notice = None
    if notice:
        print(notice)
    print("Apple 要求在受信任设备上确认登录，并输入显示的 6 位验证码。")


def complete_two_factor(api, *, input_fn: Callable[[str], str] = input) -> None:
    """Finish the 2FA/2SA challenge after the password step."""

    if getattr(api, "requires_2fa", False):
        _print_2fa_hint(api)
        validated = False
        for _ in range(3):
            code = input_fn("验证码（6 位数字）: ").strip().replace(" ", "")
            if not code:
                continue
            if api.validate_2fa_code(code):
                validated = True
                break
            print("验证码不正确，请重试。")
        if not validated:
            raise AuthRequiredError("二次验证失败或已取消。")
        if not getattr(api, "is_trusted_session", True):
            try:
                api.trust_session()
            except Exception as error:  # noqa: BLE001 - session still works untrusted
                print(f"提示：信任此次会话失败（{error}），但当前登录仍可继续。")

    elif getattr(api, "requires_2sa", False):
        devices = list(getattr(api, "trusted_devices", []) or [])
        if not devices:
            raise AuthRequiredError("此账号要求两步验证，但没有可用的受信任设备。")
        print("此账号使用旧版两步验证，请选择接收验证码的设备：")
        for index, device in enumerate(devices, start=1):
            print(f"  {index}. {device.get('deviceName') or '未知设备'}")
        choice = input_fn("设备编号: ").strip()
        try:
            device = devices[int(choice) - 1]
        except (ValueError, IndexError) as error:
            raise AuthRequiredError("设备选择无效。") from error
        if not api.send_verification_code(device):
            raise AuthRequiredError("发送验证码失败。")
        for _ in range(3):
            code = input_fn("验证码: ").strip()
            if code and api.validate_verification_code(device, code):
                return
            print("验证码不正确，请重试。")
        raise AuthRequiredError("两步验证失败或已取消。")


def interactive_login(
    config: Config,
    *,
    password: str | None = None,
    input_fn: Callable[[str], str] = input,
    stream: TextIO | None = None,
    remember_password: bool = False,
) -> object:
    """Log in with password + 2FA and persist the Apple session cookies."""

    out = stream or sys.stdout
    apple_id = config.apple_id
    if not apple_id:
        apple_id = input_fn("Apple ID（邮箱）: ").strip()
        if not apple_id:
            raise AuthRequiredError("未提供 Apple ID。")
        config.apple_id = apple_id
    if password is None:
        password = getpass.getpass("Apple ID 密码（不会保存到本项目）: ")
    if not password:
        raise AuthRequiredError("未提供密码。")

    print("正在登录 Apple…", file=out, flush=True)
    api = create_service(config, password=password)
    complete_two_factor(api, input_fn=input_fn)

    # Reaching the photo library is a useful check for the common "Advanced
    # Data Protection blocks web access" failure. It is not fatal here; the
    # first sync will surface the same error with its own context.
    try:
        api.photos.sync_cursor()
    except Exception as error:  # noqa: BLE001
        print(f"提示：已登录，但读取 iCloud 照片库失败：{error}", file=out)
        print(
            "如果开启了「高级数据保护」，请在 iPhone 设置中打开「在网页上访问 iCloud 数据」。",
            file=out,
        )

    if remember_password:
        try:
            import keyring
            from pyicloud.utils import KEYRING_SYSTEM

            keyring.set_password(KEYRING_SYSTEM, apple_id, password)
            print("密码已保存到系统密钥环。", file=out)
        except Exception as error:  # noqa: BLE001 - optional convenience
            print(
                f"无法写入系统密钥环（{error}）。会话仍会保留，但过期后需要重新登录。",
                file=out,
            )

    print(f"登录成功。会话保存在：{config.cookie_dir}", file=out)
    return api

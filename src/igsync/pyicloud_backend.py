"""Adapter around the pyicloud web API client."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .auth import create_service
from .config import Config
from .errors import AuthRequiredError, BackendError
from .models import ChangeBatch, RemoteAsset, RemoteResource, UploadResult

logger = logging.getLogger(__name__)

_ROLE_KEYS = {
    "primary": ("original", "medium", "thumb"),
    "video": ("original_video", "medium_video", "thumb_video"),
}

_PHOTO_CACHE_SIZE = 256

# 缩略图/大图预览用的全库资源索引：一次遍历「所有照片」把每张的下载 URL
# 缓存在内存，避免每张缩略图都发一次 CloudKit /records/query 按 ID 查询
# （40 张一屏 = 40+ 次往返，极易触发 iCloud 限流与本地服务 20 秒超时）。
# 只保留轻量 dict（url/size），不持有整棵 PhotoAsset 对象树，控制内存。
_PHOTO_INDEX_TTL = 10 * 60
_PHOTO_INDEX_BUILD_COOLDOWN = 30.0
_PHOTO_INDEX_KEYS = frozenset(
    {
        "thumb_image", "thumb", "medium_image", "medium", "original",
        "original_video", "medium_video", "thumb_video",
    }
)
_DOWNLOAD_CONNECT_TIMEOUT = 8
_DOWNLOAD_READ_TIMEOUT = 45

#: 资源扩展名 / UTI 分类：覆盖 pyicloud 白名单外的 GIF 动图、DNG(ProRAW)、
#: AVIF、WebP、TIFF 等，避免它们被 pyicloud 的 item_type 回落判成视频。
_IMAGE_EXTENSIONS = (
    ".heic", ".heif", ".hif", ".jpg", ".jpeg", ".png", ".gif", ".tif", ".tiff",
    ".webp", ".bmp", ".avif", ".dng", ".raw", ".cr2", ".cr3", ".crw", ".nef",
    ".nrw", ".orf", ".pef", ".raf", ".rw2", ".arw", ".sr2", ".srf",
)
_VIDEO_EXTENSIONS = (
    ".mov", ".mp4", ".m4v", ".avi", ".mkv", ".webm", ".3gp", ".3g2", ".mts", ".m2ts",
)
_IMAGE_UTI_TOKENS = (
    "image", "jpeg", "jpg", "png", "gif", "heic", "heif", "tiff", "webp",
    "bmp", "avif", "raw", "dng",
)
_VIDEO_UTI_TOKENS = (
    "movie", "video", "quicktime", "mpeg", "mp4", "m4v", "webm", "3gpp",
    "msvideo",
)


def _kind_from_extension(name: Any) -> str | None:
    lowered = str(name or "").strip().lower()
    if lowered.endswith(_VIDEO_EXTENSIONS):
        return "video"
    if lowered.endswith(_IMAGE_EXTENSIONS):
        return "image"
    return None


def _kind_from_uti(uti: Any) -> str | None:
    text = str(uti or "").strip().lower()
    if not text:
        return None
    if any(token in text for token in _VIDEO_UTI_TOKENS):
        return "video"
    if any(token in text for token in _IMAGE_UTI_TOKENS):
        return "image"
    return None


def _auth_and_connection_errors():
    import pyicloud.exceptions as exc

    auth_errors = tuple(
        cls
        for cls in (
            getattr(exc, "PyiCloudFailedLoginException", None),
            getattr(exc, "PyiCloudAuthRequiredException", None),
            getattr(exc, "PyiCloud2FARequiredException", None),
            getattr(exc, "PyiCloud2SARequiredException", None),
            getattr(exc, "PyiCloudNoStoredPasswordAvailableException", None),
            getattr(exc, "PyiCloudAccountLockedException", None),
            getattr(exc, "PyiCloudPasswordException", None),
            getattr(exc, "PyiCloudSecurityKeyException", None),
            getattr(exc, "PyiCloudTrustedDevicePromptException", None),
            getattr(exc, "PyiCloudTrustedDeviceVerificationException", None),
        )
        if cls is not None
    )
    connection_errors = tuple(
        cls
        for cls in (
            getattr(exc, "PyiCloudConnectionException", None),
            getattr(exc, "PyiCloudServiceUnavailable", None),
            getattr(exc, "PyiCloudPCSTimeoutException", None),
        )
        if cls is not None
    )
    return auth_errors, connection_errors


@contextmanager
def _api_errors() -> Iterator[None]:
    auth_errors, connection_errors = _auth_and_connection_errors()
    try:
        yield
    except AuthRequiredError:
        raise
    except auth_errors as error:
        raise AuthRequiredError(
            "iCloud 会话已失效或需要二次验证，请重新运行 `igsync login`。"
        ) from error
    except connection_errors as error:
        raise BackendError(f"iCloud 网络错误：{error}") from error


#: 会话不可用时给前端的统一状态，前端据此点亮黄色提示条并引导重新登录。
RELOGIN_REQUIRED = "会话已失效，请重新登录。"

#: 421 的中性提示：不预设结论，给出可能原因与下一步。
_LIBRARY_RESTRICTED = (
    "照片库访问受限（421），可能原因：缺少 iCloud 信任票据（X-APPLE-WEBAUTH-TOKEN）、"
    "账号分区不匹配、或 iCloud 网页访问开关未开启。"
    "请点重试并查看日志中的 cookie 诊断；若反复失败，请退出登录后重新登录并在验证码步骤完成验证。"
)

#: 只有命中这些特征才归因为高级数据保护（否则就是误导）。
_ADP_MARKERS = (
    "private db",
    "private_db",
    "advanced data protection",
    "pcs access",
    "webaccessdisabled",
)

_ADP_RESTRICTED = (
    "照片库访问受限：可能开启了高级数据保护。"
    "请在 iPhone「设置 → Apple 账号 → iCloud → 高级数据保护」里"
    "打开「在网页上访问 iCloud 数据」，然后点「预览」重试。"
)


def _friendly_auth_error(error: Exception) -> Exception:
    """把 Apple 的英文鉴权错误翻成能照做的中文提示。"""

    text = str(error)
    # 二.3：把 421/401 的原始错误先落日志，再映射；排查时不再靠猜。
    # 脱敏后再落：异常 repr 里可能带请求头/URL 的 token 与 cookie 值。
    from .security import redact

    logging.getLogger("igsync").warning("原始鉴权错误：%s", redact(repr(error)))
    lowered_all = (text or "").lower()
    if "WEBAUTH" in text or "421" in text or "Authentication required" in text:
        # 421 不等于会话失效。默认给中性提示，只有命中 ADP 特征才归因
        # 到高级数据保护——把 421 一律说成 ADP 是误导（用户可能根本没开）。
        if any(marker in lowered_all for marker in _ADP_MARKERS):
            return BackendError(_ADP_RESTRICTED)
        return BackendError(_LIBRARY_RESTRICTED)
    if "二次验证" in text or "requires_2fa" in text:
        return AuthRequiredError("iCloud 会话需要二次验证，请重新登录完成。")
    lowered = text.lower()
    if (
        "401" in text
        or "invalid authentication token" in lowered
        or "unauthorized" in lowered
        or "session_token" in lowered
    ):
        # 只有真正会话失效才允许清登录态
        return AuthRequiredError(RELOGIN_REQUIRED)
    return error



def _web_home_url(api: Any) -> str:
    """确定 web 会话域名（国区必须走 .cn）。"""

    home = str(getattr(api, "_home_endpoint", "") or "")
    if "icloud.com" in home:
        return home.rstrip("/")
    if getattr(api, "_igsync_domain_hint", "") == "cn" or getattr(
        api, "_is_china_mainland", False
    ):
        return "https://www.icloud.com.cn"
    setup = str(getattr(api, "_setup_endpoint", "") or "")
    if "icloud.com.cn" in setup:
        return "https://www.icloud.com.cn"
    return "https://www.icloud.com"


#: 有限的分片候选：盲试整段代价过高，只试常见序号并限制数量。
_SHARD_CANDIDATES = (0, 1, 24, 25, 26)

#: Apple 用这个响应头告诉客户端该账号落在哪个分区
_PARTITION_HEADER = "x-apple-user-partition"


def _region_from_421_body(body: str) -> str | None:
    """从 421/validate 响应体里识别国区信号（domainToUse 或 requestInfo.country=CN）。"""

    region = parse_domain_to_use(body)
    if region:
        return region
    if re.search(r'"country"\s*:\s*"CN"', body, re.IGNORECASE):
        return "cn"
    return None


#: 与 Apple ID（idmsa）认证挑战绑定的请求头。切区域端点时不能改这些值：
#: 登录挑战建立后，Apple 会校验 Origin / X-Apple-OAuth-Redirect-URI / scnt 等
#: 是否与会话一致；中途改成 .com.cn 会让 bridge/step、securitycode 等验证接口
#: 直接回 401（空响应体），验证码永远提交不上去。
_AUTH_PIN_HEADERS = (
    "Origin",
    "X-Apple-OAuth-Redirect-URI",
    "User-Agent",
    "scnt",
    "X-Apple-ID-Session-Id",
    "X-Apple-Auth-Attributes",
)
_IDMSA_HOST = "idmsa.apple.com"


def auth_challenge_pending(api: Any) -> bool:
    """当前是否处于 Apple ID 的 2FA/2SA 挑战等待阶段。"""

    if getattr(api, "_requires_mfa", False):
        return True
    if getattr(api, "_trusted_device_bridge_state", None) is not None:
        return True
    auth_data = getattr(api, "_auth_data", None)
    return isinstance(auth_data, dict) and bool(auth_data)


def capture_auth_context(api: Any) -> dict[str, str]:
    """固定本次登录挑战的 idmsa 认证头快照（返回值只由调用方记键数）。"""

    session = getattr(api, "session", None)
    if session is None:
        return {}
    existing = getattr(session, "_igsync_auth_pin", None)
    if isinstance(existing, dict) and existing:
        return existing
    pin: dict[str, str] = {}
    headers = getattr(session, "headers", None)
    home = str(getattr(api, "_home_endpoint", "") or "")
    origin = ""
    ua = ""
    try:
        if headers is not None:
            origin = str(headers.get("Origin") or "")
            ua = str(headers.get("User-Agent") or "")
    except Exception:  # noqa: BLE001
        origin, ua = "", ""
    if origin or home:
        pin["Origin"] = origin or home
    if home:
        pin["X-Apple-OAuth-Redirect-URI"] = home
    if ua:
        pin["User-Agent"] = ua
    data = getattr(session, "data", None)
    if isinstance(data, dict):
        for key, header in (
            ("scnt", "scnt"),
            ("session_id", "X-Apple-ID-Session-Id"),
            ("auth_attributes", "X-Apple-Auth-Attributes"),
        ):
            value = data.get(key)
            if value:
                pin[header] = str(value)
    try:
        session._igsync_auth_pin = pin
    except Exception:  # noqa: BLE001
        pass
    return pin


def clear_auth_context(api: Any) -> None:
    """登录挑战结束后清掉固定的认证头，后续新挑战重新采样。"""

    session = getattr(api, "session", None)
    if session is None:
        return
    try:
        session._igsync_auth_pin = None
    except Exception:  # noqa: BLE001
        pass


def apply_pinned_auth_headers(
    session: Any, url: Any, headers: Any
) -> dict[str, Any] | None:
    """对 idmsa.apple.com 请求套用固定的认证头；不是 idmsa 或未固定时返回 None。"""

    if _IDMSA_HOST not in str(url):
        return None
    pin = getattr(session, "_igsync_auth_pin", None)
    if not isinstance(pin, dict) or not pin:
        return None
    if isinstance(headers, dict):
        merged = dict(headers)
    else:
        try:
            merged = dict(headers or {})
        except Exception:  # noqa: BLE001
            merged = {}
    for key in _AUTH_PIN_HEADERS:
        value = pin.get(key)
        if value:
            merged[key] = value
    return merged


def detect_partition(api: Any) -> tuple[str | None, str]:
    """向 setup 端点发 validate，读 x-apple-user-partition 响应头。

    账号分区决定后续请求该路由到哪个 p{N}-setup 主机，是 421 的常见根因。
    **即使响应体是 421，响应头仍会带这个值**，所以不用等认证成功。
    pyicloud 在 421 时会把响应包成异常抛出，响应挂在 ``error.response``，
    这里一并读取，避免分区与国区信号被异常吞掉。
    返回 (partition 值, 诊断串) —— 只含状态码与分区值，不含任何 cookie。
    """

    log = logging.getLogger("igsync")
    session = getattr(api, "session", None)
    setup = str(getattr(api, "_setup_endpoint", "") or "")
    if session is None or not setup:
        return None, "无 session/setup 端点"
    resp = None
    code: Any = "?"
    try:
        resp = session.post(f"{setup}/validate", data="null", timeout=25)
        code = getattr(resp, "status_code", "?")
    except Exception as error:  # noqa: BLE001
        resp = getattr(error, "response", None)
        code = getattr(resp, "status_code", f"ERR({type(error).__name__})") if resp is not None else f"ERR({type(error).__name__})"
    if resp is None:
        log.info("分区探测请求失败：无响应（%s）", code)
        return None, f"validate={code}"
    headers = getattr(resp, "headers", None) or {}
    try:
        items = headers.items()
    except AttributeError:
        items = []
    partition = None
    for key, value in items:
        if str(key).lower() == _PARTITION_HEADER:
            partition = str(value).strip()
            break
    try:
        body = (getattr(resp, "text", "") or "")[:2000]
    except Exception:  # noqa: BLE001
        body = ""
    region = apply_domain_hint(api, body, str(headers.get("Location") or ""))
    if region is None:
        region = _region_from_421_body(body)
        if region:
            switch_region_domain(api, region)
    log.info(
        "分区探测：validate=%s, %s=%s, region=%s",
        code, _PARTITION_HEADER, partition, region or "-",
    )
    return partition, f"validate={code},{_PARTITION_HEADER}={partition},region={region or '-'}"


SESSION_STATE_NAME = "session_state.json"


def save_session_state(config: Any, api: Any) -> None:
    """把 partition / region / endpoint 与 cookie 一起落盘。

    覆盖安装、重启、预览恢复时必须复用，不能重置成默认 setup.icloud.com
    —— 否则分区信息一丢，accountLogin 又打回裸主机再次 421。
    """

    try:
        from .security import atomic_write_text

        state = {
            "setup_endpoint": str(getattr(api, "_setup_endpoint", "") or ""),
            "home_endpoint": str(getattr(api, "_home_endpoint", "") or ""),
            "partition": str(getattr(api, "_igsync_partition", "") or ""),
            "region": str(getattr(config, "region", "auto") or "auto"),
            "domain_hint": str(getattr(api, "_igsync_domain_hint", "") or ""),
            "china_mainland": bool(getattr(api, "_is_china_mainland", False)),
            "original_endpoint": str(
                getattr(api, "_igsync_original_endpoint", "") or ""
            ),
        }
        path = Path(config.cookie_dir) / SESSION_STATE_NAME
        atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=2))
        logging.getLogger("igsync").info("会话状态已落盘：%s", state)
    except Exception as error:  # noqa: BLE001
        logging.getLogger("igsync").info("会话状态落盘失败：%s", error)


def load_session_state(config: Any) -> dict:
    """读回落盘的会话状态；缺失则返回空 dict。"""

    try:
        path = Path(config.cookie_dir) / SESSION_STATE_NAME
        if not path.is_file():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def restore_session_state(api: Any, state: dict) -> str:
    """把落盘的 endpoint/partition/区域信息重新应用到 api，返回最终 endpoint。"""

    if not state:
        return str(getattr(api, "_setup_endpoint", "") or "")
    endpoint = str(state.get("setup_endpoint") or "")
    partition = str(state.get("partition") or "")
    domain_hint = str(state.get("domain_hint") or "")
    try:
        if endpoint:
            api._setup_endpoint = endpoint
        if partition:
            api._igsync_partition = partition
        if state.get("original_endpoint"):
            api._igsync_original_endpoint = state["original_endpoint"]
        if domain_hint in {"cn", "global"}:
            api._igsync_domain_hint = domain_hint
            api._is_china_mainland = domain_hint == "cn"
        elif "china_mainland" in state:
            api._is_china_mainland = bool(state["china_mainland"])
    except Exception:  # noqa: BLE001
        pass
    # 同步 home 端点与 Origin/Referer：只恢复 setup 端点会导致域不匹配再次 302
    home = str(state.get("home_endpoint") or "")
    region = domain_hint or ("cn" if "icloud.com.cn" in endpoint else "")
    if home:
        try:
            api._home_endpoint = home
        except Exception:  # noqa: BLE001
            pass
    elif region in {"cn", "global"}:
        try:
            api._home_endpoint = (
                "https://www.icloud.com.cn" if region == "cn"
                else "https://www.icloud.com"
            )
        except Exception:  # noqa: BLE001
            pass
    session = getattr(api, "session", None)
    headers = getattr(session, "headers", None)
    effective_home = str(getattr(api, "_home_endpoint", "") or "")
    if headers is not None and effective_home:
        try:
            headers["Origin"] = effective_home
            headers["Referer"] = f"{effective_home}/"
        except Exception:  # noqa: BLE001
            pass
    logging.getLogger("igsync").info(
        "已恢复会话状态：endpoint=%s partition=%s domain_hint=%s",
        endpoint or "-", partition or "-", domain_hint or "-",
    )
    return endpoint


def _region_of_domain(domain: str) -> str | None:
    """把 Apple 的 domainToUse / 主机名归一成 cn / global。"""

    text = (domain or "").strip().lower()
    if not text:
        return None
    if "icloud.com.cn" in text or text.endswith(".cn"):
        return "cn"
    if "icloud.com" in text:
        return "global"
    return None


def parse_domain_to_use(body: Any, location: str = "") -> str | None:
    """从 accountLogin 的 302 响应体 / Location 里提取 domainToUse。

    Apple 对国区账号但打到 .com 主机的 accountLogin 会回 302，响应体为
    ``{"domainToUse":"iCloud.com.cn"}``（有时也放在 Location 重定向里）。
    返回 "cn" / "global"，没有信号时返回 None。
    """

    text = body if isinstance(body, str) else ""
    if not text and body is not None:
        try:
            text = json.dumps(body)
        except Exception:  # noqa: BLE001
            text = str(body)
    region = None
    if text:
        match = re.search(
            r'domainToUse["\']?\s*[:=]\s*["\']?([A-Za-z0-9.\-]+)',
            text,
            re.IGNORECASE,
        )
        if match:
            region = _region_of_domain(match.group(1))
    if region is None and location:
        region = _region_of_domain(location)
    return region


def _sync_region_headers(api: Any, region: str) -> None:
    """让 session 的 Origin / Referer 与新区域主机保持一致。

    accountLogin 会校验这两个头是否与目标域匹配；只改 _setup_endpoint 而不
    改它们，Apple 仍会回 302 domainToUse 或 421。
    """

    home = "https://www.icloud.com.cn" if region == "cn" else "https://www.icloud.com"
    try:
        api._home_endpoint = home
    except Exception:  # noqa: BLE001
        pass
    session = getattr(api, "session", None)
    headers = getattr(session, "headers", None)
    if headers is not None:
        try:
            headers["Origin"] = home
            headers["Referer"] = f"{home}/"
        except Exception:  # noqa: BLE001
            pass


def switch_region_domain(api: Any, region: str) -> str:
    """按 Apple 给出的区域信号切换 setup / home 端点与请求头。

    保留已有的 p{N}- 分区前缀，只替换 icloud.com(.cn) 主域；同时同步
    ``_is_china_mainland`` 与 session 头，避免下次 accountLogin 又回 302。
    """

    current = str(getattr(api, "_setup_endpoint", "") or "")
    if region not in {"cn", "global"} or not current:
        return current
    cn = "icloud.com.cn" in current
    target = current
    if region == "cn" and not cn:
        target = current.replace("setup.icloud.com", "setup.icloud.com.cn")
    elif region == "global" and cn:
        target = current.replace("setup.icloud.com.cn", "setup.icloud.com")
    try:
        if target != current:
            api._setup_endpoint = target
        api._is_china_mainland = region == "cn"
        api._igsync_region = region
        api._igsync_domain_hint = region
    except Exception:  # noqa: BLE001
        pass
    _sync_region_headers(api, region)
    if target != current or region == "cn":
        logging.getLogger("igsync").info(
            "按 domainToUse=%s 切换区域端点：%s → %s",
            region, current, target,
        )
    return target


def apply_domain_hint(api: Any, body: Any, location: str = "") -> str | None:
    """消费 accountLogin 302 响应里的 domainToUse，返回区域或 None。"""

    region = parse_domain_to_use(body, location)
    if region is None:
        return None
    switch_region_domain(api, region)
    session = getattr(api, "session", None)
    if session is not None:
        try:
            session._igsync_domain_redirect = True
        except Exception:  # noqa: BLE001
            pass
    return region


def enforce_region_endpoint(api: Any, region: str) -> str:
    """按 region 强制 .cn / .com 端点（连同 home 端点与 Origin/Referer）。

    用户显式选「中国大陆」时必须用 setup.icloud.com.cn，否则账号在国区却
    打到 .com 主机，必然 421。非国区（auto/global）保持自动分区。
    """

    current = str(getattr(api, "_setup_endpoint", "") or "")
    if not current:
        return current
    target = current
    if region in {"cn", "global"}:
        target = switch_region_domain(api, region)
        try:
            api._igsync_region_enforced = True
        except Exception:  # noqa: BLE001
            pass
        logging.getLogger("igsync").info(
            "按 region=%s 强制端点：%s → %s", region, current, target
        )
    return target


def cookie_jar_report(api: Any) -> dict:
    """CookieJar 的域列表与键名（不打印值），确认票能否发到目标主机。"""

    jar = getattr(getattr(api, "session", None), "cookies", None)
    if jar is None:
        return {"names": [], "domains": []}
    names: set = set()
    domains: set = set()
    try:
        for cookie in jar:
            names.add(str(getattr(cookie, "name", "")))
            domain = str(getattr(cookie, "domain", "") or "")
            if domain:
                domains.add(domain)
    except Exception:  # noqa: BLE001
        pass
    return {"names": sorted(n for n in names if n),
            "domains": sorted(domains)}


def apply_partition(api: Any, partition: str | None) -> str:
    """把 setup 端点修正到 p{N}-setup 主机。返回修正后的端点。"""

    current = str(getattr(api, "_setup_endpoint", "") or "")
    if not partition or not current:
        return current
    match = re.match(r"^(https://)(setup\.icloud\.com(?:\.cn)?)(/.*)$", current)
    if match is None:
        return current
    prefix, host, rest = match.groups()
    new_host = host.replace("setup.icloud.com", f"p{partition}-setup.icloud.com")
    if new_host == host:
        return current
    new_endpoint = f"{prefix}{new_host}{rest}"
    try:
        api._setup_endpoint = new_endpoint
        api._igsync_original_endpoint = current
        api._igsync_partition = str(partition)
    except Exception:  # noqa: BLE001
        pass
    logging.getLogger("igsync").info(
        "分区端点已修正：%s → %s (partition=%s)", current, new_endpoint, partition
    )
    return new_endpoint


def probe_shard_endpoint(api: Any) -> tuple[bool, list[str]]:
    """421 时探测 p{N}-setup 分片主机，找到可用的就切换过去。

    账号分区/分片不匹配是 421 的常见根因之一：默认 setup 端点可能不是这个
    账号所在的分片。这里按 p0/p1/p24.. 有限候选逐个试，每次先看 webauth
    票是否出现；一旦出现就保留该端点并停止。绝不抛异常，返回
    (是否切换成功, 尝试记录) —— 记录只含主机名与状态码，不含任何值。
    """

    log = logging.getLogger("igsync")
    session = getattr(api, "session", None)
    if session is None:
        return False, []
    current = str(getattr(api, "_setup_endpoint", "") or "")
    if not current:
        return False, []
    match = re.match(r"^(https://)(setup\.icloud\.com(?:\.cn)?)(/.*)$", current)
    if match is None:
        return False, []
    prefix, host, rest = match.groups()
    tried: list[str] = []
    # 已知分区优先：detect_partition 读到的值直接用，不用盲试
    known = str(getattr(api, "_igsync_partition", "") or "")
    if known:
        new_host = host.replace("setup.icloud.com", f"p{known}-setup.icloud.com")
        if new_host != host:
            candidate = f"{prefix}{new_host}{rest}"
            try:
                api._setup_endpoint = candidate
                api._igsync_original_endpoint = current
                ok, codes = establish_web_session(api)
                tried.append(f"p{known}:{'ok' if ok else '/'.join(codes) or 'none'}")
                if ok:
                    log.info("已知分区已切换：%s → %s", current, candidate)
                    _record_shard_diag(api, tried)
                    return True, tried
            except Exception as error:  # noqa: BLE001
                tried.append(f"p{known}:ERR")
                log.info("已知分区 %s 失败：%s", candidate, error)
    for index in _SHARD_CANDIDATES:
        new_host = host.replace("setup.icloud.com", f"p{index}-setup.icloud.com")
        if new_host == host:
            continue
        candidate = f"{prefix}{new_host}{rest}"
        try:
            api._setup_endpoint = candidate
            api._igsync_original_endpoint = current
            ok, codes = establish_web_session(api)
            tried.append(f"p{index}:{'ok' if ok else '/'.join(codes) or 'none'}")
            if ok:
                log.info("分片端点已切换：%s → %s", current, candidate)
                _record_shard_diag(api, tried)
                return True, tried
        except Exception as error:  # noqa: BLE001
            tried.append(f"p{index}:ERR")
            log.info("分片探测 %s 失败：%s", candidate, error)
    # 全部失败：回滚原端点，别把会话留在一个坏主机上
    try:
        api._setup_endpoint = current
    except Exception:  # noqa: BLE001
        pass
    _record_shard_diag(api, tried)
    return False, tried


def _record_shard_diag(api: Any, tried: list[str]) -> None:
    """把分片探测记录挂到 api 上（只含 p序号与状态）。"""

    try:
        api._igsync_shard_tried = list(tried)
        api._igsync_shard_redirected = bool(
            getattr(api, "_igsync_original_endpoint", "")
        )
    except Exception:  # noqa: BLE001
        pass


#: 三个关键 webauth 票
_WEB_TICKETS = (
    "X-APPLE-WEBAUTH-TOKEN",
    "X-APPLE-WEBAUTH-USER",
    "X-APPLE-ID-SESSION-TOKEN",
)


def _cookie_presence(api: Any) -> dict:
    """关键 cookie 键名是否存在（只布尔/键名，绝不打印值）。"""

    jar = getattr(getattr(api, "session", None), "cookies", None)
    present: dict[str, bool] = {}
    if jar is None:
        return {k: False for k in _WEB_TICKETS}
    try:
        names = {str(c.name) for c in jar}
    except Exception:  # noqa: BLE001
        names = set()
    for key in _WEB_TICKETS:
        present[key] = key in names
    return present


def _webauth_cookie_usable(api: Any) -> bool:
    """webauth 票据不仅要存在，还必须能发送到当前 setup 域。

    cookie jar 里可能残留旧区域（如 .icloud.com）的 X-APPLE-WEBAUTH-TOKEN，
    jar.get() 不看域会误判为「有票」；但请求 setup.icloud.com.cn 时 requests
    不会带上它，仍会被 Apple 判 421。这里按 setup 主机校验域匹配。
    """

    session = getattr(api, "session", None)
    jar = getattr(session, "cookies", None)
    if jar is None:
        return False
    try:
        if not jar.get("X-APPLE-WEBAUTH-TOKEN"):
            return False
    except Exception:  # noqa: BLE001
        return False
    setup = str(getattr(api, "_setup_endpoint", "") or "")
    host = (urlsplit(setup).hostname or "").lower() if setup else ""
    if not host:
        return True
    try:
        cookies = list(jar)
    except Exception:  # noqa: BLE001
        # 测试替身/非标准 jar：退回仅按值判断
        return True
    matched = False
    for cookie in cookies:
        if getattr(cookie, "name", "") != "X-APPLE-WEBAUTH-TOKEN":
            continue
        matched = True
        domain = str(getattr(cookie, "domain", "") or "").lower().lstrip(".")
        if not domain or host == domain or host.endswith("." + domain):
            return True
    # jar 里有同名票据但域不匹配（例如旧区域的 .icloud.com）：不可用
    return not matched


def session_diagnostics(api: Any) -> dict:
    """会话诊断（只布尔/键名，绝不含任何值），用于定位缺票根因。"""

    session = getattr(api, "session", None)
    data = getattr(session, "data", None)
    if not isinstance(data, dict):
        data = {}
    try:
        trusted = bool(getattr(api, "is_trusted_session", False))
    except Exception:  # noqa: BLE001
        trusted = False
    return {
        "cookies": _cookie_presence(api),
        "trusted": trusted,
        "data_keys": {
            key: bool(data.get(key))
            for key in ("session_token", "trust_token", "session_id", "scnt",
                        "auth_attributes")
        },
    }


def verify_web_cookies(api: Any) -> dict:
    """确认关键 cookie 已写入 jar 并落盘（不打印任何值）。"""

    presence = _cookie_presence(api)
    session = getattr(api, "session", None)
    persisted = False
    try:
        saver = getattr(session, "_save_session_data", None)
        if callable(saver):
            saver()  # 强制落盘一次
            persisted = True
    except Exception:  # noqa: BLE001
        pass
    return {"cookies": presence, "persisted": persisted,
            "all_present": all(presence.values())}


def _record_web_diag(api: Any, home: str, codes: list[str]) -> None:
    """把 web 会话诊断挂到 api 上，供 /api/status 读取（只含主机与状态码）。"""

    try:
        api._igsync_web_home = home
        api._igsync_web_codes = list(codes)
    except Exception:  # noqa: BLE001
        pass


def establish_web_session(api: Any) -> tuple[bool, list[str]]:
    """访问 www.icloud.com 建立 web 会话，让 Apple 下发 webauth 门票。

    这是 421 Missing X-APPLE-WEBAUTH-TOKEN 的真正缺口：pyicloud 的登录只走
    idmsa 的 SRP+2FA 与 setup 的 accountLogin，**从不访问 www.icloud.com**
    （`_home_endpoint` 仅用作 header 的 Origin/Referer，从不发请求），而
    X-APPLE-WEBAUTH-TOKEN / -USER / ID-SESSION-TOKEN 恰恰是 icloud.com web
    会话的门票。主动 GET 一次 web 首页，Apple 会 Set-Cookie，由 session 的
    `_save_session_data()` 自动落盘。

    返回 (是否拿到门票, HTTP 状态序列) —— 状态序列用于诊断，不含任何值。
    """

    log = logging.getLogger("igsync")
    session = getattr(api, "session", None)
    if session is None:
        return False, []
    home = _web_home_url(api)
    codes: list[str] = []
    # 完整 web 会话序列：首页 → /home → /photos，全程跟随重定向，
    # 让 Apple 把 X-APPLE-WEBAUTH-* 逐站下发并由 _save_session_data 落盘。
    for path in ("/", "/home", "/photos"):
        url = home + path
        try:
            resp = session.get(url, allow_redirects=True, timeout=25)
            codes.append(f"{path}:{getattr(resp, 'status_code', '?')}")
        except Exception as error:  # noqa: BLE001
            codes.append(f"{path}:ERR")
            log.info("web 会话建立失败 %s：%s", url, error)
        got = _cookie_presence(api)
        log.info("web 访问 %s 后 cookie：%s", path, got)
        if _webauth_cookie_usable(api):
            log.info("web 会话已建立（%s）状态 %s", url, ",".join(codes))
            _record_web_diag(api, home, codes)
            return True, codes
    _record_web_diag(api, home, codes)
    log.warning("web 会话仍未建立，cookie：%s", _cookie_presence(api))
    return _webauth_cookie_usable(api), codes


def _complete_session_init(api: Any) -> bool:
    """缺票时补 validate 与 webservices 初始化，逼出剩余的会话交换。"""

    log = logging.getLogger("igsync")
    session = getattr(api, "session", None)
    setup = str(getattr(api, "_setup_endpoint", "") or "")
    if session is None or not setup:
        return False
    try:
        resp = session.post(f"{setup}/validate", data="null", timeout=25)
        log.info("补 validate → HTTP %s", getattr(resp, "status_code", "?"))
    except Exception as error:  # noqa: BLE001
        log.info("补 validate 失败：%s", error)
    if _webauth_cookie_usable(api):
        return True
    # webservices 初始化：pyicloud 的 _update_state 会据此派生各服务端点
    try:
        fn = getattr(api, "_update_state", None)
        if callable(fn):
            fn()
            log.info("已补 webservices 初始化")
    except Exception as error:  # noqa: BLE001
        log.info("补 webservices 失败：%s", error)
    return _webauth_cookie_usable(api)


def recover_webauth_session(api: Any) -> bool:
    """缺 X-APPLE-WEBAUTH-TOKEN 时，按「正规入口优先」把票补回来。

    Apple 只对通过 2FA/信任流程的会话下发这张票（pyicloud 注释实证：跳过
    2FA 的会话 Apple 不发 X-APPLE-WEBAUTH-TOKEN，validate 直接 421）。
    覆盖安装沿用的旧 cookie 文件可能只剩 session_token 而缺票，于是
    authenticate() 的复用检查立刻失败、误走 2FA 并报 No password set。

    顺序（全程 try，绝不抛异常，缺票不等于会话失效，绝不能清登录态）：
      1. ``trust_session()``：GET ``/2sv/trust`` 是 Apple 重发 webauth 票的
         正规入口（2FA 验证成功时 pyicloud 内部也走这一步）；
      2. ``_authenticate_with_token(require_trust=False)``：用持久化的
         session_token / trust_token 刷新 dsInfo 与 webservices；
      3. 访问 www.icloud.com(.cn) 兜底。

    返回是否最终在 cookie jar 里拿到了 X-APPLE-WEBAUTH-TOKEN。
    """

    log = logging.getLogger("igsync")
    if _webauth_cookie_usable(api):
        return True
    session = getattr(api, "session", None)
    if session is None:
        return False
    log.info("恢复票据前诊断：%s", session_diagnostics(api))
    trust = getattr(api, "trust_session", None)
    if callable(trust):
        try:
            trust()
        except Exception as error:  # noqa: BLE001
            log.info("trust_session 恢复票据失败：%s", error)
        if _webauth_cookie_usable(api):
            log.info("已通过 trust_session 恢复 X-APPLE-WEBAUTH-TOKEN")
            return True
        log.info("trust_session 后诊断：%s", session_diagnostics(api))
    refresh = getattr(api, "_authenticate_with_token", None)
    if callable(refresh):
        try:
            try:
                refresh(require_trust=False)
            except TypeError:
                # 兼容不接受该关键字参数的旧签名
                refresh()
        except Exception as error:  # noqa: BLE001
            log.info("_authenticate_with_token 恢复失败：%s", error)
        if _webauth_cookie_usable(api):
            log.info("已通过 accountLogin 恢复 X-APPLE-WEBAUTH-TOKEN")
            return True
        log.info("accountLogin 后诊断：%s", session_diagnostics(api))
    try:
        ok, codes = establish_web_session(api)
        if not ok:
            _complete_session_init(api)
    except Exception as error:  # noqa: BLE001
        log.info("访问 www.icloud.com 恢复票据失败：%s", error)
    got = _webauth_cookie_usable(api)
    if got:
        log.info("已通过 www 访问恢复 X-APPLE-WEBAUTH-TOKEN")
    else:
        log.info("票据恢复未成功，最终诊断：%s", session_diagnostics(api))
    return got


def ensure_web_session(api: Any) -> bool:
    """缺 X-APPLE-WEBAUTH-TOKEN 时，手动补全 web 会话。

    交给 :func:`recover_webauth_session`：先 ``trust_session`` 重发信任票，
    再 accountLogin 刷新，最后 www 访问兜底。绝不抛异常，只返回补全后
    cookie 是否存在 —— 缺票不等于会话失效，绝不能借此清登录态。
    """

    log = logging.getLogger("igsync")
    if _webauth_cookie_usable(api):
        return True
    if recover_webauth_session(api):
        return True
    log.warning("web 会话补全失败：%s", session_diagnostics(api))
    return False


class PyiCloudBackend:
    def __init__(self, config: Config, api: Any = None) -> None:
        self.config = config
        # 登录流程刚建好的对象直接拿来用：Cookie 重新协商一旦不满足
        # （token / 信任状态），就会报 No password set 并把会话清掉。
        self._api = api
        self._photos = None
        self._album = None
        self._photo_cache: OrderedDict[str, Any] = OrderedDict()
        # asset_id -> {"filename": str, "resources": {key: {"url": str, "size": int|None}}}
        self._photo_index: dict[str, dict[str, Any]] = {}
        self._photo_index_built_at: float = 0.0
        self._photo_index_failed_at: float = 0.0
        self._photo_index_lock = threading.Lock()

    def _alternate_setup_endpoint(self, api: Any) -> None:
        """421 时在 .com / .cn 两个 setup 主机之间切换一次。

        账号分区不匹配（auto 选了 .com 而账号在中国区，或反之）会直接
        导致 setup/ws/1/validate 返回 421，且症状与「缺 cookie」相同。
        已通过 domainToUse / country=CN 确认的区域不再来回切换，否则会把
        刚纠正好的 .cn 又打回 .com 造成 302/421 循环。
        """

        if str(getattr(api, "_igsync_domain_hint", "") or "") in {"cn", "global"}:
            logging.getLogger("igsync").info(
                "区域已由 Apple 明确为 %s，跳过 .com/.cn 来回切换",
                api._igsync_domain_hint,
            )
            return
        current = str(getattr(api, "_setup_endpoint", "") or "")
        if not current:
            return
        if "setup.icloud.com.cn" in current:
            alternate = current.replace("setup.icloud.com.cn", "setup.icloud.com")
        elif "setup.icloud.com" in current:
            alternate = current.replace("setup.icloud.com", "setup.icloud.com.cn")
        else:
            return
        if alternate == current:
            return
        logging.getLogger("igsync").info(
            "421：切换 setup 端点 %s → %s", current, alternate
        )
        try:
            api._setup_endpoint = alternate
            api._igsync_original_endpoint = current
        except Exception as error:  # noqa: BLE001
            logging.getLogger("igsync").info("切换 setup 端点失败：%s", error)

    @staticmethod
    def _webauth_cookie(api: Any) -> bool:
        """Apple 的接口要这个 cookie；登录流程不会主动校验它，容易漏。"""

        try:
            jar = getattr(getattr(api, "session", None), "cookies", None)
            return bool(jar is not None and jar.get("X-APPLE-WEBAUTH-TOKEN"))
        except Exception:  # noqa: BLE001
            return False

    def connect(self) -> None:
        if self._api is not None and self._photos is not None:
            return
        api = self._api
        # 登录流程交出来的对象已经通过了 2FA，但 pyicloud 的 requires_2fa
        # 标志不会因验证通过而复位（_auth_data 非空就一直为真）。
        # 对它再判一次会把可用会话误判成「需要二次验证」，于是刚登录就掉。
        provided = api is not None
        if api is None:
            # 未复用登录会话才新建；正常已登录时不应走到这里，
            # 否则 authenticate() 会重新 accountLogin 并可能 421。
            logging.getLogger("igsync").warning(
                "未复用登录会话，正在新建 service（可能重新 accountLogin）"
            )
            api = create_service(self.config, password=None)
        else:
            logging.getLogger("igsync").info(
                "复用登录会话，跳过 accountLogin"
            )
        # 【最高优先级】账号分区/区域：从 validate 响应头读 x-apple-user-partition，
        # 并从 421 响应体消费国区信号（domainToUse / country=CN）。路由错服务器就是
        # 421 的头号原因，必须在任何补全/盲试之前先纠对路由。
        _before = str(getattr(api, "_setup_endpoint", "") or "")
        _partition, _pdiag = detect_partition(api)
        _after = str(getattr(api, "_setup_endpoint", "") or "")
        # 只有端点未被 detect_partition 切过域时才叠加分区前缀：
        # 切域后 Apple 响应头里的 partition 属于旧域，套上去反而指错分片。
        if _partition and _before == _after:
            apply_partition(api, _partition)
        logging.getLogger("igsync").info("分区诊断：%s", _pdiag)
        if not _webauth_cookie_usable(api):
            # 登录从不校验这个 cookie，缺了要到调接口时才炸；先试着补一次
            logging.getLogger("igsync").warning(
                "缺少可用的 X-APPLE-WEBAUTH-TOKEN cookie，尝试重新建立会话"
            )
            ensure_web_session(api)
        if not provided and (
            getattr(api, "requires_2fa", False)
            or getattr(api, "requires_2sa", False)
        ):
            raise AuthRequiredError(
                "iCloud 会话需要二次验证，请运行 `igsync login` 完成登录。"
            )
        # 前置检查：api.photos 是懒属性，不发请求，"能取到"不代表会话可用。
        # 这里真调一次，把 421 / 凭证缺失挡在预览开始之前，
        # 并统一成「需要重新登录」，让前端点亮已有的黄色提示条。
        if not _webauth_cookie_usable(api):
            # 分区不匹配是 421 的常见根因：auto 选了 .com，国区账号却在 .cn。
            # 先切到另一个区域的 setup 主机，再手动补全一次 web 会话；
            # 只换端点不重发 accountLogin/trust，cookie 不会出现。
            self._alternate_setup_endpoint(api)
            ensure_web_session(api)
            if not _webauth_cookie_usable(api):
                # 分区/分片不匹配：再试 p{N}-setup 分片主机
                ok, tried = probe_shard_endpoint(api)
                logging.getLogger("igsync").info(
                    "分片探测结果：%s", ", ".join(tried) or "无"
                )
            if not _webauth_cookie_usable(api):
                # 缺 webauth token ≠ 会话失效：必须保留登录态，
                # 否则刚登录一点预览就被自己退掉（v0.2.16 的回归）。
                logging.getLogger("igsync").warning(
                    "照片库访问被拒：%s", session_diagnostics(api)
                )
                raise BackendError(_LIBRARY_RESTRICTED)
        if not provided and getattr(api, "requires_2sa", False):
            # 只对「从 cookie 新建」的会话要求二次验证。登录流程交出来的
            # 对象刚完成 2FA，而 pyicloud 的 requires_2sa 在验证通过后并不复位
            # （_is_mfa_required 含 not is_trusted_session，未信任会话一直为真），
            # 在这里再判一次会把刚登录的用户清掉 —— 反复掉登录的根因。
            raise AuthRequiredError(RELOGIN_REQUIRED)
        try:
            with _api_errors():
                api.photos.sync_cursor()
        except Exception as error:  # noqa: BLE001
            friendly = _friendly_auth_error(error)
            if isinstance(friendly, AuthRequiredError):
                raise AuthRequiredError(RELOGIN_REQUIRED) from error
            raise friendly from error
        try:
            with _api_errors():
                photos = api.photos
        except Exception as error:  # noqa: BLE001
            raise _friendly_auth_error(error) from error
        self._api = api
        self._photos = photos

    @property
    def api(self):
        self.connect()
        return self._api

    @property
    def photos(self):
        self.connect()
        return self._photos

    def _album_obj(self):
        if self._album is None:
            self._album = self.photos.all
        return self._album

    # ---- conversion ------------------------------------------------------
    def _remember_photo(self, asset_id: str, photo: Any) -> None:
        self._photo_cache[asset_id] = photo
        self._photo_cache.move_to_end(asset_id)
        while len(self._photo_cache) > _PHOTO_CACHE_SIZE:
            self._photo_cache.popitem(last=False)

    def _get_photo(self, asset_id: str):
        photo = self._photo_cache.get(asset_id)
        if photo is not None:
            self._photo_cache.move_to_end(asset_id)
            return photo
        with _api_errors():
            photo = self._album_obj().get(asset_id)
        if photo is not None:
            self._remember_photo(asset_id, photo)
        return photo

    def _build_photo_index(self) -> dict[str, dict[str, Any]]:
        """一次遍历「所有照片」，缓存每张的可下载资源 URL。

        只保留 url/size 这类轻量信息，不持有整棵 PhotoAsset 对象树；
        同步引擎本来就要遍历全库，这里把结果复用给缩略图/大图浏览。
        """

        index: dict[str, dict[str, Any]] = {}
        with _api_errors():
            for photo in self._album_obj():
                aid = str(getattr(photo, "id", "") or "")
                if not aid:
                    continue
                resources = getattr(photo, "resources", {}) or {}
                entries: dict[str, dict[str, Any]] = {}
                for key in _PHOTO_INDEX_KEYS:
                    res = resources.get(key)
                    url = getattr(res, "url", None) if res is not None else None
                    if not url:
                        continue
                    size = getattr(res, "size", None)
                    entries[key] = {
                        "url": str(url),
                        "size": size if isinstance(size, int) else None,
                    }
                if entries:
                    index[aid] = {
                        "filename": str(getattr(photo, "filename", "") or aid),
                        "resources": entries,
                    }
        return index

    def _ensure_photo_index(self, *, force: bool = False) -> dict[str, dict[str, Any]]:
        # 持锁构建：全库遍历只发生一次（首次或 10 分钟 TTL 到期），
        # 并发缩略图请求等待同一份索引，而不是各自打一次全库 /records/query。
        # 状态接口不拿这把锁，不受影响。
        with self._photo_index_lock:
            now = time.monotonic()
            if (
                not force
                and self._photo_index
                and now - self._photo_index_built_at < _PHOTO_INDEX_TTL
            ):
                return self._photo_index
            if (
                not force
                and self._photo_index_failed_at
                and now - self._photo_index_failed_at < _PHOTO_INDEX_BUILD_COOLDOWN
            ):
                return {}
            try:
                index = self._build_photo_index()
            except Exception as error:  # noqa: BLE001 - 索引失败回退单条查询
                logger.info("全库缩略图索引构建失败：%s", error)
                self._photo_index_failed_at = time.monotonic()
                return {}
            if index:
                self._photo_index = index
                self._photo_index_built_at = time.monotonic()
                self._photo_index_failed_at = 0.0
            else:
                self._photo_index_failed_at = time.monotonic()
            return index

    def photo_resources(
        self, asset_id: str
    ) -> tuple[str, dict[str, dict[str, Any]]] | None:
        """返回 ``(文件名, {资源键: url/size})``；命中全库索引时零按 ID query。"""

        index = self._ensure_photo_index()
        if index:
            entry = index.get(asset_id)
            return (entry["filename"], entry["resources"]) if entry else None
        photo = self._get_photo(asset_id)
        if photo is None:
            return None
        resources: dict[str, dict[str, Any]] = {}
        raw = getattr(photo, "resources", {}) or {}
        for key in _PHOTO_INDEX_KEYS:
            res = raw.get(key)
            url = getattr(res, "url", None) if res is not None else None
            if not url:
                continue
            size = getattr(res, "size", None)
            resources[key] = {
                "url": str(url),
                "size": size if isinstance(size, int) else None,
            }
        return str(getattr(photo, "filename", "") or asset_id), resources

    def download_url(
        self, url: str, destination: Path, max_bytes: int | None = None
    ) -> int:
        """按资源 URL 流式下载（带超时，不走 CloudKit 查询）。"""

        api = self.api
        session = getattr(api, "session", None)
        if session is None:
            raise BackendError("iCloud 会话不可用")
        destination.parent.mkdir(parents=True, exist_ok=True)
        written = 0
        with _api_errors():
            response = session.get(
                url,
                stream=True,
                timeout=(_DOWNLOAD_CONNECT_TIMEOUT, _DOWNLOAD_READ_TIMEOUT),
            )
            try:
                response.raise_for_status()
                with open(destination, "wb") as handle:
                    for chunk in response.iter_content(chunk_size=64 * 1024):
                        if not chunk:
                            continue
                        written += len(chunk)
                        if max_bytes is not None and written > max_bytes:
                            raise BackendError("资源超过允许大小")
                        handle.write(chunk)
            finally:
                close = getattr(response, "close", None)
                if callable(close):
                    close()
        if written <= 0:
            raise BackendError("iCloud 返回空文件")
        return written

    @staticmethod
    def _pick(resources: dict[str, Any], keys: tuple[str, ...]):
        for key in keys:
            resource = resources.get(key)
            if resource is None:
                continue
            if getattr(resource, "url", None):
                return key, resource
        return None

    @staticmethod
    def _media_type_of(photo: Any) -> str:
        """判定资产是照片还是视频，优先看原始资源的真实 UTI / 文件名。

        状态库的「照片 N · 视频 N」统计完全依赖这里的 media_type。
        pyicloud 的 ``PhotoAsset.item_type`` 只认一张固定 UTI 白名单，认不出
        的（GIF / 动图 ``com.compuserve.gif``、DNG/ProRAW、AVIF、TIFF 等）
        会一律回落成 ``movie``，之前照单全收就把动图算成了视频。这里改为：
        先看 ``original`` 资源的文件类型与扩展名，再参考 item_type。
        """

        item_type = str(getattr(photo, "item_type", "") or "").strip().lower()
        if item_type in {"image", "photo"}:
            return "image"

        resources = getattr(photo, "resources", None) or {}
        original = resources.get("original") if hasattr(resources, "get") else None
        if original is not None:
            kind = _kind_from_uti(getattr(original, "type", None))
            if kind is None:
                kind = _kind_from_extension(getattr(original, "filename", ""))
            if kind:
                return kind

        kind = _kind_from_extension(getattr(photo, "filename", ""))
        if kind:
            return kind
        if item_type in {"movie", "video"}:
            return "video"
        raw_record = str(getattr(photo, "_master_record", "") or "").lower()
        if "quicktime" in raw_record or "mpeg-4" in raw_record or "m4v" in raw_record:
            return "video"
        return "image"

    def _convert_photo(self, photo: Any) -> RemoteAsset:
        media_type = self._media_type_of(photo)
        resources = dict(getattr(photo, "resources", {}) or {})
        selected: dict[str, RemoteResource] = {}

        primary = self._pick(resources, _ROLE_KEYS["primary"])
        if primary is not None:
            key, raw = primary
            selected["primary"] = RemoteResource(
                role="primary",
                key=getattr(raw, "key", None) or key,
                filename=getattr(raw, "filename", None) or getattr(photo, "filename", ""),
                size=getattr(raw, "size", None),
                fingerprint=getattr(raw, "checksum", None),
                media_type=media_type,
            )

        is_live = bool(getattr(photo, "is_live_photo", False))
        if media_type == "image" and is_live:
            video = self._pick(resources, _ROLE_KEYS["video"])
            if video is not None:
                key, raw = video
                selected["video"] = RemoteResource(
                    role="video",
                    key=getattr(raw, "key", None) or key,
                    filename=getattr(raw, "filename", None) or getattr(photo, "filename", ""),
                    size=getattr(raw, "size", None),
                    fingerprint=getattr(raw, "checksum", None),
                    media_type="video",
                )

        if not selected:
            logger.warning("iCloud asset %s has no downloadable resource", getattr(photo, "id", "?"))
        primary_resource = selected.get("primary")
        filename = (
            getattr(photo, "filename", None)
            or (primary_resource.filename if primary_resource else None)
            or str(getattr(photo, "id", "asset"))
        )
        asset = RemoteAsset(
            asset_id=str(photo.id),
            master_id=getattr(photo, "master_id", None),
            filename=filename,
            media_type=media_type,
            is_live_photo=is_live,
            size=getattr(photo, "size", None)
            or (primary_resource.size if primary_resource else None),
            asset_date=getattr(photo, "asset_date", None),
            added_date=getattr(photo, "added_date", None),
            fingerprint=primary_resource.fingerprint if primary_resource else None,
            resources=selected,
        )
        self._remember_photo(asset.asset_id, photo)
        return asset

    # ---- CloudBackend interface -----------------------------------------
    def current_cursor(self) -> str | None:
        with _api_errors():
            return self.photos.sync_cursor()

    def list_assets(self):
        """列出全库资产。

        pyicloud 迭代「所有照片」前会先查云端 Hyperion 计数端点拿总数，再以
        ``offset = len(album) - 1`` 分页。该计数端点在部分账号/分区下会返回 0
        （解析失败被 pyicloud 吞成 0），于是整个全库列表静默为空、没有任何异常，
        表现就是「预览动画跑完，照片/视频统计仍是 0」。

        因此当「所有照片」为 0 项时，改用不依赖计数端点的「最近添加」索引
        （startRank 窗口分页）回退遍历一次，避免把云端有照片的账号误判成空库。
        """

        yielded = 0
        with _api_errors():
            album = self._album_obj()
            for photo in album:
                yield self._convert_photo(photo)
                yielded += 1
        if yielded:
            return
        logger.warning(
            "iCloud「所有照片」列出 0 项，改用「最近添加」索引回退读取全库清单…"
        )
        try:
            fallback = 0
            for asset in self.list_recent():
                yield asset
                fallback += 1
            logger.info("回退索引读取到 %s 个 iCloud 资产", fallback)
        except Exception as error:  # noqa: BLE001 - 回退失败不掩盖首轮结果
            logger.warning("「最近添加」回退读取失败：%s", error)

    def _recent_album(self):
        """取「最近添加」虚拟相册（不依赖云端计数端点）。"""

        with _api_errors():
            album = self._album_obj()
            library = getattr(album, "_library", None)
            if library is None or not hasattr(library, "recently_added"):
                raise BackendError("pyicloud does not expose a recently-added PhotoLibrary")
            return library.recently_added()

    def list_recent(self, limit: int | None = None):
        """Yield the newest assets first using the Recently Added index.

        Iterating the whole "All Photos" smart album for one change is slow and
        querying a single new upload by ID can fall back to a full-library
        scan. The recently-added index is both fast and sufficient for
        incremental refreshes.
        """

        with _api_errors():
            recent_album = self._recent_album()
            count = 0
            for photo in recent_album:
                yield self._convert_photo(photo)
                count += 1
                if limit is not None and count >= limit:
                    break

    def get_asset(self, asset_id: str) -> RemoteAsset | None:
        with _api_errors():
            photo = self._album_obj().get(asset_id)
        if photo is None:
            return None
        self._remember_photo(asset_id, photo)
        return self._convert_photo(photo)

    def changes(self, cursor: str | None) -> ChangeBatch:
        changed: list[str] = []
        deleted: list[str] = []
        masters: list[str] = []
        with _api_errors():
            for event in self.photos.iter_changes(since=cursor):
                record_name = getattr(event, "record_name", None) or ""
                deleted_flag = bool(getattr(event, "deleted", False))
                kind = getattr(event, "kind", "")
                record_type = getattr(event, "record_type", None)
                if kind == "deleted" or deleted_flag:
                    if record_name:
                        deleted.append(record_name)
                elif record_type == "CPLAsset":
                    if record_name:
                        changed.append(record_name)
                elif record_type == "CPLMaster":
                    if record_name:
                        masters.append(record_name)
            new_cursor = self.photos.sync_cursor() or cursor
        return ChangeBatch(
            changed_assets=changed,
            deleted_records=deleted,
            master_changes=masters,
            cursor=new_cursor,
        )

    def download(self, asset_id: str, resource_key: str, destination: Path) -> None:
        photo = self._get_photo(asset_id)
        if photo is None:
            raise BackendError(f"iCloud asset {asset_id} is not available")
        resources = dict(getattr(photo, "resources", {}) or {})
        resource = resources.get(resource_key)
        url = getattr(resource, "url", None) if resource is not None else None
        if not url:
            raise BackendError(f"iCloud asset {asset_id} has no {resource_key} resource")
        destination.parent.mkdir(parents=True, exist_ok=True)

        # Prefer the streaming client when pyicloud provides it. Large videos
        # should not have to fit in memory.
        client = getattr(self.photos, "private_client", None)
        streamer = getattr(client, "download_asset_stream", None) if client else None
        if callable(streamer):
            try:
                with _api_errors():
                    with open(destination, "wb") as handle:
                        for chunk in streamer(url, chunk_size=256 * 1024):
                            if chunk:
                                handle.write(chunk)
                if destination.is_file() and destination.stat().st_size > 0:
                    return
            except AuthRequiredError:
                raise
            except Exception as error:  # noqa: BLE001 - fall back to pyicloud's API
                logger.debug("stream download failed for %s: %s", asset_id, error)

        with _api_errors():
            data = photo.download(version=resource_key)
        if data is None:
            raise BackendError(f"iCloud returned no bytes for {asset_id}/{resource_key}")
        destination.write_bytes(data)
        if destination.stat().st_size == 0:
            raise BackendError(f"iCloud returned an empty file for {asset_id}/{resource_key}")

    def upload(self, path: str) -> UploadResult:
        uploader = getattr(self.photos, "upload", None)
        if uploader is None:
            uploader = getattr(self.photos, "upload_file", None)
        if uploader is None:
            raise BackendError("this pyicloud version has no Photos upload method")
        with _api_errors():
            photo = uploader(path)
        if photo is None:
            return UploadResult(asset_id=None)
        self._remember_photo(str(photo.id), photo)
        return UploadResult(
            asset_id=str(photo.id),
            master_id=getattr(photo, "master_id", None),
            asset=self._convert_photo(photo),
        )

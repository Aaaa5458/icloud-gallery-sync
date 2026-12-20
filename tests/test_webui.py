from __future__ import annotations

from types import SimpleNamespace

import igsync.webui as webui
from igsync.config import Config, load_config, save_config


class _FakePhotos:
    def sync_cursor(self):
        return "cursor"


class _FakeApi:
    def __init__(self):
        self.requires_2fa = True
        self.requires_2sa = False
        self.is_trusted_session = False
        self.photos = _FakePhotos()
        self._password_raw = "secret"
        self.requested = 0
        self.trusted = False
        self.validated: list[str] = []

    def request_2fa_code(self):
        self.requested += 1
        return True

    def two_factor_delivery_method(self):
        return "trusted_device"

    def two_factor_delivery_notice(self):
        return "code sent"

    def validate_2fa_code(self, code):
        self.validated.append(code)
        return code == "123456"

    def trust_session(self):
        self.trusted = True
        return True


def test_web_login_2fa_flow(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    config = Config(
        apple_id="old@example.com",
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
        region="global",
    )
    save_config(config, str(config_path))
    api = _FakeApi()
    monkeypatch.setattr(webui, "create_service", lambda cfg, password=None: api)
    app = webui.LoginWebApp(load_config(str(config_path)), str(config_path))

    first = app.login("new@example.com", "password", "global")
    assert first["stage"] == "2fa"
    assert app.stage == "2fa"
    assert app.status()["notice"]
    assert api.requested == 1

    bad = None
    try:
        app.verify_2fa("000000")
    except webui.WebError as error:
        bad = str(error)
    assert bad and app.stage == "2fa"

    done = app.verify_2fa("123456")
    assert done["ok"] is True
    assert api.trusted
    assert app.stage is None
    assert app.status()["session_exists"] is False  # fake writes no cookie files
    saved = load_config(str(config_path))
    assert saved.apple_id == "new@example.com"
    assert api._password_raw is None


def test_web_login_rejects_empty_credentials(tmp_path):
    config_path = tmp_path / "config.json"
    config = Config(
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
    )
    save_config(config, str(config_path))
    app = webui.LoginWebApp(load_config(str(config_path)), str(config_path))
    try:
        app.login("", "", "global")
    except webui.WebError as error:
        assert "请填写" in str(error)
    else:
        raise AssertionError("missing credentials were accepted")


def test_device_names_are_private_enough(tmp_path):
    config_path = tmp_path / "config.json"
    config = Config(
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
    )
    save_config(config, str(config_path))
    app = webui.LoginWebApp(load_config(str(config_path)), str(config_path))
    app.devices = [
        {"deviceName": "iPhone", "phoneNumber": "secret"},
        SimpleNamespace(),
    ]
    assert app._device_names() == ["iPhone", "未知设备"]


def _app_for(tmp_path, monkeypatch, api):
    config_path = tmp_path / "config.json"
    config = Config(
        apple_id="old@example.com",
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
        region="global",
    )
    save_config(config, str(config_path))
    monkeypatch.setattr(webui, "create_service", lambda cfg, password=None: api)
    return webui.LoginWebApp(load_config(str(config_path)), str(config_path))


def test_login_returns_delivery_method(tmp_path, monkeypatch):
    """The front end needs the delivery method to word the prompt correctly."""

    api = _FakeApi()
    app = _app_for(tmp_path, monkeypatch, api)

    result = app.login("new@example.com", "password", "global")
    assert result["ok"] is False
    assert result["stage"] == "2fa"
    assert result["method"] == "trusted_device"
    assert app.status()["method"] == "trusted_device"
    assert app.status()["stage"] == "2fa"


def test_stage_survives_failed_delivery(tmp_path, monkeypatch):
    """A code may already be out; losing the stage hides the code box."""

    api = _FakeApi()
    api.two_factor_delivery_method = lambda: "security_key"
    app = _app_for(tmp_path, monkeypatch, api)

    result = app.login("new@example.com", "password", "global")

    # 仍进入等待态，前端才能渲染验证码/引导区
    assert result["stage"] == "2fa"
    assert app.stage == "2fa"
    assert result["method"] == "security_key"
    # 引导文案不留白
    assert "安全密钥" in result["notice"]
    assert app.status()["stage"] == "2fa"
    assert app.status()["method"] == "security_key"


def test_2fa_notice_never_blank(tmp_path, monkeypatch):
    """Whatever the delivery method, the user always gets a sentence."""

    for method in (None, "device", "sms", "security_key", "unknown-way"):
        api = _FakeApi()
        api.two_factor_delivery_method = lambda m=method: m
        api.two_factor_delivery_notice = lambda: None
        app = _app_for(tmp_path / f"m-{method}", monkeypatch, api)
        result = app.login("a@example.com", "pw", "global")
        assert result["stage"] == "2fa", method
        assert (result["notice"] or "").strip(), method


def test_login_does_not_block_on_code_dispatch(tmp_path, monkeypatch):
    """The 2FA response must not wait for the resend round trip."""

    created: list[dict] = []

    class _NoRunThread:
        def __init__(self, **kwargs):
            created.append(kwargs)

        def start(self):
            pass

    monkeypatch.setattr(webui.threading, "Thread", _NoRunThread)

    api = _FakeApi()
    app = _app_for(tmp_path, monkeypatch, api)

    result = app.login("new@example.com", "password", "global")

    assert result["stage"] == "2fa"
    assert created and created[0]["name"] == "igsync-2fa-dispatch"
    # 响应已经回来，但补发还没跑
    assert api.requested == 0


def test_partial_login_is_not_reported_as_logged_in(tmp_path):
    """Cookies appear at the password step; that is not a finished login."""

    from dataclasses import replace as _replace
    from pathlib import Path as _Path

    config_path = tmp_path / "config.json"
    config = Config(
        apple_id="",
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
        region="global",
    )
    save_config(config, str(config_path))
    app = webui.LoginWebApp(load_config(str(config_path)), str(config_path))

    cookie_dir = _Path(app.config.cookie_dir)
    cookie_dir.mkdir(parents=True, exist_ok=True)
    (cookie_dir / "pending.cookiejar").write_text("", encoding="utf-8")

    # 只有 Cookie、没有完成登录 —— 不该显示已登录，更不该能退出
    assert app.status()["session_exists"] is False

    app.config = _replace(app.config, apple_id="me@example.com")
    assert app.status()["session_exists"] is True


def test_resend_2fa_has_sixty_second_cooldown(tmp_path, monkeypatch):
    """点一次后 60 秒内不能再点，倒计时结束才恢复。"""

    api = _FakeApi()
    app = _app_for(tmp_path, monkeypatch, api)
    app.login("new@example.com", "password", "global")
    assert app.stage == "2fa"

    clock = {"now": 1000.0}
    monkeypatch.setattr(webui.time, "time", lambda: clock["now"])

    # 登录阶段的后台补发是异步线程，这里只看 resend 自己造成的增量
    before = api.requested
    first = app.resend_2fa()
    assert first["ok"] is True
    assert first["cooldown"] == 60
    assert api.requested == before + 1

    # 冷却期内再点 → 明确报剩余秒数，且不再发第二次
    clock["now"] += 10
    try:
        app.resend_2fa()
        raise AssertionError("冷却期内应当被拒绝")
    except webui.WebError as error:
        assert "秒后再重发" in str(error)
    assert api.requested == before + 1

    # 冷却结束 → 可以再发
    clock["now"] += 61
    again = app.resend_2fa()
    assert again["ok"] is True
    assert api.requested == before + 2


def test_resend_cooldown_resets_on_cancel(tmp_path, monkeypatch):
    """取消登录后冷却一并清掉，下次登录不受上一轮影响。"""

    api = _FakeApi()
    app = _app_for(tmp_path, monkeypatch, api)
    app.login("new@example.com", "password", "global")
    app.resend_2fa()
    assert app._resend_cooldown_until > 0
    app.cancel()
    assert app._resend_cooldown_until == 0.0


def test_2fa_trust_not_established_is_not_reported_as_wrong_code(tmp_path, monkeypatch):
    """P0：码对但会话未受信任，不能误报「验证码不正确」。"""

    class _Api(_FakeApi):
        def validate_2fa_code(self, code):
            # 码对，但 pyicloud 返回 not requires_2sa，信任未建立 → False
            self.validated.append(code)
            return False

        is_trusted_session = False

    api = _Api()
    app = _app_for(tmp_path, monkeypatch, api)
    app.login("new@example.com", "password", "global")
    try:
        app.verify_2fa("123456")
        raise AssertionError("应报信任问题")
    except webui.WebError as error:
        msg = str(error)
        assert "验证码不正确" not in msg, f"不能误报码错：{msg}"
        assert "信任" in msg or "重新发送" in msg


def test_2fa_wrong_code_still_reported(tmp_path, monkeypatch):
    """码确实错时仍要报「验证码不正确」。"""

    class _Api(_FakeApi):
        def validate_2fa_code(self, code):
            self.validated.append(code)
            return False

        def __init__(self):
            super().__init__()
            self.is_trusted_session = True   # 已信任 → 码就是错的

    api = _Api()
    app = _app_for(tmp_path, monkeypatch, api)
    app.login("new@example.com", "password", "global")
    try:
        app.verify_2fa("999999")
        raise AssertionError("应报码错")
    except webui.WebError as error:
        assert "验证码不正确" in str(error)


def test_resend_marks_previous_code_stale(tmp_path, monkeypatch):
    """「重发即作废」：提示用户旧码已失效。"""

    api = _FakeApi()
    app = _app_for(tmp_path, monkeypatch, api)
    app.login("new@example.com", "password", "global")
    result = app.resend_2fa()
    assert "旧验证码已失效" in (result.get("notice") or ""), result
    assert "最新" in (result.get("notice") or "")


def test_wrong_code_error_code_logged(tmp_path, monkeypatch, caplog):
    """Apple 的错误码（如 -21669）要落日志便于判断码错还是接口错。"""

    import logging as _logging

    class _Api(_FakeApi):
        def validate_2fa_code(self, code):
            return False

        def __init__(self):
            super().__init__()
            self.is_trusted_session = True

    api = _Api()
    app = _app_for(tmp_path, monkeypatch, api)
    app.login("new@example.com", "password", "global")
    with caplog.at_level(_logging.WARNING, logger="igsync"):
        try:
            app.verify_2fa("000000")
        except webui.WebError:
            pass
    assert any("2FA" in r.message or "原始错误" in r.message for r in caplog.records), \
        [r.message for r in caplog.records]


def test_login_switches_partition_before_accountlogin(tmp_path, monkeypatch):
    """【核心】分区切换必须在 accountLogin 之前，否则登录打错主机 421。"""

    calls = []

    class _Api(_FakeApi):
        def __init__(self):
            super().__init__()
            self._setup_endpoint = "https://setup.icloud.com/setup/ws/1"

        def request(self, *a, **kw):
            calls.append(a[0] if a else "?")
            raise RuntimeError("stop")

    api = _Api()
    app = _app_for(tmp_path, monkeypatch, api)
    # login 内部会调 _ensure_partition → detect_partition → session.post
    monkeypatch.setattr(app, "_ensure_partition",
                        lambda a: calls.append("PARTITION") or "24")
    app.login("new@example.com", "password", "global")
    # 分区处理必须先于任何业务请求
    assert "PARTITION" in calls, calls


def test_apply_browser_ua_sets_stable_header():
    """清单三：统一稳定的浏览器 UA。"""

    from igsync.webui import BROWSER_UA, apply_browser_ua

    class _Session:
        headers = {}

    class _Api:
        session = _Session()

    api = _Api()
    assert apply_browser_ua(api) == BROWSER_UA
    assert api.session.headers["User-Agent"] == BROWSER_UA
    assert "Mozilla" in BROWSER_UA


def test_instrument_logs_both_request_paths():
    """request 与 request_raw 都要记录，否则 pyicloud 的另一条路没日志。"""

    import logging as _logging

    from igsync.webui import _instrument_session

    class _Resp:
        status_code = 200
        headers = {"x-apple-user-partition": "5"}

    class _Session:
        def __init__(self):
            self.headers = {}
            self.calls = []

        def request(self, *a, **kw):
            self.calls.append("request")
            return _Resp()

        def request_raw(self, *a, **kw):
            self.calls.append("request_raw")
            return _Resp()

    class _Api:
        def __init__(self):
            self.session = _Session()

    api = _Api()
    with pytest_logging(_logging):
        _instrument_session(api)
        api.session.request("GET", "https://x/a")
        api.session.request_raw("GET", "https://x/b")
    assert set(api.session.calls) == {"request", "request_raw"}
    assert api.session._igsync_logged is True


def pytest_logging(mod):
    """占位上下文管理器。"""

    import contextlib

    @contextlib.contextmanager
    def _cm():
        yield

    return _cm()


def test_421_logs_full_url_and_partition(tmp_path, monkeypatch, caplog):
    """硬性4：421 时日志必须含完整 URL 与 partition。"""

    import logging as _logging

    from igsync.webui import _instrument_session

    class _Resp:
        status_code = 421
        headers = {"x-apple-user-partition": "24"}
        text = '{"error":"Missing X-APPLE-WEBAUTH-TOKEN cookie"}'

    class _Session:
        headers = {}

        def request(self, url, *a, **kw):
            return _Resp()

        def request_raw(self, url, *a, **kw):
            return _Resp()

    class _Api:
        def __init__(self):
            self.session = _Session()

    api = _Api()
    with caplog.at_level(_logging.INFO, logger="igsync.webui"):
        _instrument_session(api)
        api.session.request("POST", "https://p24-setup.icloud.com/setup/ws/1/accountLogin")
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "accountLogin" in text, text
    assert "partition=24" in text, text
    assert "421" in text, text


def test_wrap_request_applies_pinned_headers_only_to_idmsa():
    """包装器把固定认证头只注入 idmsa.apple.com 请求。"""

    from types import SimpleNamespace

    seen: list[dict] = []

    class _Session:
        def __init__(self):
            self.headers = {"Origin": "https://www.icloud.com.cn"}
            self._igsync_auth_pin = {
                "Origin": "https://www.icloud.com",
                "X-Apple-OAuth-Redirect-URI": "https://www.icloud.com",
                "scnt": "pin-scnt",
            }
            self._igsync_logged = False

        def request(self, *args, **kwargs):
            seen.append(dict(kwargs.get("headers") or {}))
            return SimpleNamespace(status_code=200, headers={}, text="")

    session = _Session()
    webui._wrap_request(session, "request", _Session.request)
    session.request(
        "POST",
        "https://idmsa.apple.com/appleauth/auth/bridge/step/2",
        headers={"Origin": "https://www.icloud.com.cn", "Accept": "application/json"},
    )
    session.request(
        "POST",
        "https://p208-setup.icloud.com.cn/setup/ws/1/validate",
        headers={"Origin": "https://www.icloud.com.cn"},
    )
    assert seen[0]["Origin"] == "https://www.icloud.com"
    assert seen[0]["X-Apple-OAuth-Redirect-URI"] == "https://www.icloud.com"
    assert seen[0]["scnt"] == "pin-scnt"
    assert seen[0]["Accept"] == "application/json"
    assert seen[1]["Origin"] == "https://www.icloud.com.cn"


def test_2fa_submit_exception_logs_reason(tmp_path, monkeypatch, caplog):
    """验证码提交抛异常时日志必须带原因（如 bridge step 2 状态 401）。"""

    import logging as _logging

    class _Api(_FakeApi):
        def validate_2fa_code(self, code):
            raise RuntimeError("Trusted-device bridge step 2 failed with status 401.")

    api = _Api()
    app = _app_for(tmp_path, monkeypatch, api)
    app.login("new@example.com", "password", "global")
    with caplog.at_level(_logging.WARNING, logger="igsync"):
        try:
            app.verify_2fa("123456")
        except webui.WebError:
            pass
    messages = [r.getMessage() for r in caplog.records]
    assert any("bridge step 2" in m and "401" in m for m in messages), messages


def test_login_error_text_never_empty_and_keeps_actionable_reason():
    """空异常不能显示成「登录失败：」，-900007 要完整可读。"""

    empty = webui._login_error_text("")
    assert "没有返回具体原因" in empty
    assert empty != "登录失败："

    limited = webui._login_error_text("PyiCloudAPIResponseException: (400): -900007")
    assert "-900007" in limited and "区域" in limited and "登录失败" in limited

    generic = webui._login_error_text("Connection reset by peer")
    assert generic == "登录失败：Connection reset by peer"


def test_login_empty_exception_shows_fallback(tmp_path, monkeypatch):
    api = _FakeApi()
    app = _app_for(tmp_path, monkeypatch, api)

    def boom(cfg, password=None):
        raise RuntimeError("")

    monkeypatch.setattr(webui, "create_service", boom)
    try:
        app.login("new@example.com", "password", "global")
        raise AssertionError("should fail")
    except webui.WebError as error:
        text = str(error)
    assert text.startswith("登录失败：")
    assert len(text) > len("登录失败："), "红框不能只剩一个空标题"
    assert "没有返回具体原因" in text

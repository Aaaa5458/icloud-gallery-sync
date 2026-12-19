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

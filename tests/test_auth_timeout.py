"""pyicloud defaults to timeout=None, which hangs the login endpoint."""

from __future__ import annotations

from igsync import auth


class _Session:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def request(self, method, url, **kwargs):  # noqa: ANN001, ANN003
        self.calls.append(kwargs)
        return kwargs.get("timeout")


class _Service:
    def __init__(self) -> None:
        self.session = _Session()


class _NoSession:
    pass


def test_default_timeout_is_injected() -> None:
    service = _Service()
    auth.apply_request_timeout(service)

    assert service.session.request("GET", "https://example.com") == auth.REQUEST_TIMEOUT


def test_explicit_timeout_is_not_overridden() -> None:
    service = _Service()
    auth.apply_request_timeout(service)

    assert service.session.request("GET", "https://example.com", timeout=5) == 5


def test_application_is_idempotent() -> None:
    service = _Service()
    auth.apply_request_timeout(service)
    auth.apply_request_timeout(service)
    auth.apply_request_timeout(service)

    # 重复应用不应层层包裹，否则延迟会累加
    assert service.session.request("GET", "https://example.com") == auth.REQUEST_TIMEOUT
    assert len(service.session.calls) == 1


def test_missing_session_is_tolerated() -> None:
    auth.apply_request_timeout(_NoSession())
    auth.apply_request_timeout(object())


def test_service_without_password_reuses_session(tmp_path, monkeypatch):
    """The engine never stores a password; it must lean on the saved session."""

    from igsync import auth as _auth

    seen: dict = {}

    class _Service:
        def __init__(self, **kwargs):
            seen.update(kwargs)
            self.authenticated = False

        def authenticate(self):
            self.authenticated = True

        session = _Session()

    # create_service 是函数内延迟导入，所以要 patch 模块属性本身
    import pyicloud as _pyicloud

    monkeypatch.setattr(
        _pyicloud, "PyiCloudService", lambda **kwargs: _Service(**kwargs)
    )

    config = _auth.Config(
        apple_id="me@example.com",
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
        region="global",
    )

    service = _auth.create_service(config, password=None)

    # 不读密码，而是交给 authenticate 去复用 cookie
    assert seen["authenticate"] is False
    assert service.authenticated is True
    # 仍然套上了请求超时
    assert service.session.request("GET", "https://example.com") == _auth.REQUEST_TIMEOUT


def test_service_with_password_authenticates_inline(tmp_path, monkeypatch):
    from igsync import auth as _auth

    seen: dict = {}

    class _Service:
        def __init__(self, **kwargs):
            seen.update(kwargs)
            self.authenticated = False

        def authenticate(self):
            self.authenticated = True

        session = _Session()

    # create_service 是函数内延迟导入，所以要 patch 模块属性本身
    import pyicloud as _pyicloud

    monkeypatch.setattr(
        _pyicloud, "PyiCloudService", lambda **kwargs: _Service(**kwargs)
    )

    config = _auth.Config(
        apple_id="me@example.com",
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
        region="global",
    )

    service = _auth.create_service(config, password="secret")

    # 登录路径仍是一次性带密码建服务
    assert seen.get("authenticate") is not False
    assert service.authenticated is False


def test_transient_srp_error_is_detected():
    from igsync import auth as _auth

    assert _auth._is_transient_srp_error(
        Exception("Failed to initiate srp authentication.")
    )
    assert _auth._is_transient_srp_error(
        Exception("PyiCloudAPIResponseException: (400): -900007")
    )
    # 密码错误不能被当成瞬时错误重试，否则会加速锁号
    assert not _auth._is_transient_srp_error(Exception("Invalid password"))
    assert not _auth._is_transient_srp_error(Exception("2FA required"))


def test_srp_failure_retries_once_then_succeeds(tmp_path, monkeypatch):
    import pyicloud as _pyicloud

    from igsync import auth as _auth

    calls = {"n": 0}

    class _Service:
        session = _Session()

        def authenticate(self):
            pass

    def fake(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _pyicloud.exceptions.PyiCloudFailedLoginException(
                "Failed to initiate srp authentication."
            )
        return _Service()

    monkeypatch.setattr(_pyicloud, "PyiCloudService", fake)
    monkeypatch.setattr(_auth.time, "sleep", lambda _s: None)

    config = _auth.Config(
        apple_id="me@example.com",
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
        region="global",
    )

    service = _auth.create_service(config, password="secret")
    assert calls["n"] == 2
    assert service is not None


def test_srp_failure_gives_up_after_one_retry(tmp_path, monkeypatch):
    import pyicloud as _pyicloud

    from igsync import auth as _auth

    calls = {"n": 0}

    def fake(**kwargs):
        calls["n"] += 1
        raise _pyicloud.exceptions.PyiCloudFailedLoginException(
            "Failed to initiate srp authentication."
        )

    monkeypatch.setattr(_pyicloud, "PyiCloudService", fake)
    monkeypatch.setattr(_auth.time, "sleep", lambda _s: None)

    config = _auth.Config(
        apple_id="me@example.com",
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
        region="global",
    )

    try:
        _auth.create_service(config, password="secret")
        raise AssertionError("应当抛出 AuthRequiredError")
    except _auth.AuthRequiredError:
        pass
    # 只重试一次，不会无限重试
    assert calls["n"] == 2


def test_reuse_failure_missing_webauth_is_not_relogin(tmp_path, monkeypatch):
    """复用时报缺 X-APPLE-WEBAUTH-TOKEN 是「没建好」，不是「会话死了」。"""

    import pyicloud as _pyicloud

    from igsync import auth as _auth
    from igsync.errors import AuthRequiredError, BackendError

    class _Service:
        def __init__(self, **kwargs):
            pass

        def authenticate(self):
            raise RuntimeError("Missing X-APPLE-WEBAUTH-TOKEN cookie")

        session = object()

    monkeypatch.setattr(_pyicloud, "PyiCloudService", lambda **kwargs: _Service())
    monkeypatch.setattr(_auth.time, "sleep", lambda _s: None)

    config = _auth.Config(
        apple_id="me@example.com",
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
        region="global",
    )
    try:
        _auth.create_service(config, password=None)
        raise AssertionError("应当抛出")
    except BackendError as error:
        assert not isinstance(error, AuthRequiredError)
        assert "信任票据" in str(error)
    except AuthRequiredError:
        raise AssertionError("缺 token 不能清登录态") from None


def test_reuse_failure_real_token_expiry_is_relogin(tmp_path, monkeypatch):
    """真 401 / token 失效才允许抛 AuthRequiredError（才允许清号）。"""

    import pyicloud as _pyicloud

    from igsync import auth as _auth
    from igsync.errors import AuthRequiredError

    class _Service:
        def __init__(self, **kwargs):
            pass

        def authenticate(self):
            raise RuntimeError("401 Invalid authentication token")

        session = object()

    monkeypatch.setattr(_pyicloud, "PyiCloudService", lambda **kwargs: _Service())
    monkeypatch.setattr(_auth.time, "sleep", lambda _s: None)

    config = _auth.Config(
        apple_id="me@example.com",
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
        region="global",
    )
    try:
        _auth.create_service(config, password=None)
        raise AssertionError("应当要求重新登录")
    except AuthRequiredError as error:
        assert "重新登录" in str(error)


def test_wrap_request_consumes_domain_to_use_302():
    """accountLogin 302 + domainToUse 必须切到国区域并留下重放标记。"""

    from igsync import webui

    class _Response:
        status_code = 302
        headers = {}
        text = '{"domainToUse":"iCloud.com.cn"}'

    class _Session:
        headers = {
            "Origin": "https://www.icloud.com",
            "Referer": "https://www.icloud.com/",
        }

        def __init__(self, api):
            self.service = api

    class _Api:
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"
        _home_endpoint = "https://www.icloud.com"

        def __init__(self):
            self.session = _Session(self)

    api = _Api()
    webui._wrap_request(api.session, "request", lambda *a, **kw: _Response())
    resp = api.session.request(
        "POST", "https://setup.icloud.com/setup/ws/1/accountLogin"
    )
    assert resp.status_code == 302
    assert api._setup_endpoint == "https://setup.icloud.com.cn/setup/ws/1"
    assert api._home_endpoint == "https://www.icloud.com.cn"
    assert api.session.headers["Origin"] == "https://www.icloud.com.cn"
    assert api.session._igsync_domain_redirect is True


def test_wrap_request_consumes_domain_to_use_when_pyiCloud_raises():
    """pyicloud 把 302 包成异常抛出时，也要从 error.response 消费 domainToUse。"""

    from igsync import webui

    class _Response:
        status_code = 302
        headers = {}
        text = '{"domainToUse":"iCloud.com.cn"}'

    class _Session:
        headers = {"Origin": "https://www.icloud.com", "Referer": "https://www.icloud.com/"}

        def __init__(self, api):
            self.service = api

    class _Api:
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"
        _home_endpoint = "https://www.icloud.com"

        def __init__(self):
            self.session = _Session(self)

    class _WithResponse(Exception):
        response = _Response()

    api = _Api()

    def boom(*a, **kw):
        raise _WithResponse("302")

    webui._wrap_request(api.session, "request", boom)
    try:
        api.session.request("POST", "https://setup.icloud.com/setup/ws/1/accountLogin")
    except _WithResponse:
        pass
    assert "icloud.com.cn" in api._setup_endpoint
    assert api.session._igsync_domain_redirect is True


def test_authenticate_replays_after_domain_to_use_302(monkeypatch):
    """国区 302 切域后，authenticate 要能重放一次并成功。"""

    from igsync import auth as _auth

    attempts = []

    class _Session:
        _igsync_domain_redirect = False

    class _Service:
        def __init__(self):
            self.session = _Session()
            self._setup_endpoint = "https://setup.icloud.com/setup/ws/1"

        def authenticate(self):
            attempts.append(self._setup_endpoint)
            if len(attempts) == 1:
                # 模拟请求包装器捕获 302 并切域
                from igsync.pyicloud_backend import apply_domain_hint

                apply_domain_hint(self, '{"domainToUse":"iCloud.com.cn"}')
                raise RuntimeError("Invalid authentication token (302)")
            return None

    service = _Service()
    monkeypatch.setattr(_auth.time, "sleep", lambda _s: None)
    assert _auth._authenticate_with_domain_retry(service, ()) is None
    assert len(attempts) == 2
    assert "icloud.com.cn" in attempts[1]


def test_create_service_recovers_webauth_before_authenticate(tmp_path, monkeypatch):
    """旧 cookie 缺 X-APPLE-WEBAUTH-TOKEN 时，必须先补票再 authenticate。"""

    import pyicloud as _pyicloud

    from igsync import auth as _auth

    order: list[str] = []

    class _Jar:
        def __init__(self):
            self.has = False

        def get(self, name):
            return "token" if (self.has and name == "X-APPLE-WEBAUTH-TOKEN") else None

    class _Session:
        def __init__(self):
            self.cookies = _Jar()
            self.headers = {}
            self.data = {"session_token": "st"}

    class _Service:
        def __init__(self, **kwargs):
            self.session = _Session()

        def trust_session(self):
            order.append("trust")
            self.session.cookies.has = True
            return True

        def _authenticate_with_token(self, require_trust=True):
            raise AssertionError("trust_session 已补回票据，不应再 accountLogin")

        def authenticate(self):
            order.append("authenticate")
            assert self.session.cookies.has, "authenticate 前必须先补回信任票据"

    monkeypatch.setattr(_pyicloud, "PyiCloudService", lambda **kwargs: _Service(**kwargs))
    monkeypatch.setattr(_auth.time, "sleep", lambda _s: None)

    config = _auth.Config(
        apple_id="me@example.com",
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
        region="global",
    )

    service = _auth.create_service(config, password=None)
    assert service is not None
    assert order == ["trust", "authenticate"]

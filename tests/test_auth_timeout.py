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

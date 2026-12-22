"""云端缩略图：缓存、按需拉取小图与 HTTP 路由。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

import igsync.cloud_thumbs as thumbs
from igsync.appui import AppWebApp, AppWebServer
from igsync.cloud_thumbs import _cache_path, get_cloud_thumb
from igsync.config import Config, load_config, save_config
from igsync.models import RemoteAsset, RemoteResource
from igsync.state import State

_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"\x00" * 32
_VIDEO = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32


@pytest.fixture(autouse=True)
def _reset_thumb_backoff():
    """每个测试独立重置失败退避与全局熔断，避免测试间相互影响。"""

    with thumbs._failed_guard:
        thumbs._failed_at.clear()
        thumbs._consecutive_failures = 0
        thumbs._circuit_open_until = 0.0
    yield


def _setup(tmp_path: Path) -> tuple[Config, str, AppWebApp]:
    config = Config(
        apple_id="app@example.com",
        region="global",
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[str(tmp_path / "uploads")],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
        poll_local_seconds=0.5,
        poll_remote_seconds=0.5,
        settle_seconds=0.0,
        folder_structure="none",
        download_media_types=["image", "video"],
    )
    config.validate()
    path = str(tmp_path / "config.json")
    save_config(config, path)
    now = datetime.now(timezone.utc).isoformat()
    state = State(config.state_db_path)
    try:
        for asset_id, filename in (("a1", "cat.JPG"), ("a2", "clip.mov")):
            state.upsert_remote(
                RemoteAsset(
                    asset_id=asset_id,
                    filename=filename,
                    media_type="image" if asset_id == "a1" else "video",
                    size=100,
                    asset_date=now,
                    added_date=now,
                    resources={
                        "primary": RemoteResource(
                            role="primary",
                            key="original",
                            filename=filename,
                            size=100,
                            media_type="image" if asset_id == "a1" else "video",
                        )
                    },
                ),
                now,
            )
    finally:
        state.close()
    return load_config(path), path, AppWebApp(load_config(path), path)


def test_cloud_thumb_unknown_asset_returns_none(tmp_path):
    _, _, app = _setup(tmp_path)
    app.authenticated_api = object()
    assert app.cloud_thumb("missing") is None
    assert app.cloud_thumb("") is None


def test_cloud_thumb_uses_cache_without_network(tmp_path):
    config, _, app = _setup(tmp_path)
    cache = _cache_path(config, "a1")
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(_JPEG)
    app.authenticated_api = object()  # 无网络能力也应直接命中缓存
    assert app.cloud_thumb("a1") == (_JPEG, "image/jpeg")
    assert get_cloud_thumb(config, None, "a1") == (_JPEG, "image/jpeg")


def test_cloud_thumb_restores_session_when_no_login_api(tmp_path, monkeypatch):
    """重启 App 后 authenticated_api 为空：应走 cookie 恢复路径而不是直接放弃。"""

    import igsync.cloud_thumbs as thumbs

    config, _, app = _setup(tmp_path)
    app.authenticated_api = None
    seen = []

    class _Resource:
        size = 1024

    class _Photo:
        resources = {"thumb": _Resource()}

    class _Backend:
        def __init__(self, cfg, api=None):
            seen.append(api)

        def _get_photo(self, asset_id):
            return _Photo()

        def download(self, asset_id, key, destination):
            destination.write_bytes(_JPEG)

    monkeypatch.setattr(thumbs, "_backend_for", lambda cfg, api: _Backend(cfg, api))
    assert app.cloud_thumb("a1") == (_JPEG, "image/jpeg")
    assert seen == [None]


def test_cloud_thumb_downloads_small_image_and_skips_video_bytes(tmp_path, monkeypatch):
    import igsync.cloud_thumbs as thumbs

    config, _, app = _setup(tmp_path)
    app.authenticated_api = object()

    class _Resource:
        def __init__(self, key: str):
            self.key = key
            self.size = 1024

    class _Photo:
        resources = {
            "thumb_image": _Resource("thumb_image"),
            "thumb": _Resource("thumb"),
        }

    class _Backend:
        def __init__(self, cfg, api=None):
            self.calls = []

        def _get_photo(self, asset_id):
            return _Photo()

        def download(self, asset_id, key, destination):
            self.calls.append(key)
            # 视频的 thumb 是 mp4，必须跳过；thumb_image 是 JPEG 封面
            destination.write_bytes(_VIDEO if key == "thumb_image" else _JPEG)

    monkeypatch.setattr(thumbs, "_backend_for", lambda cfg, api: _Backend(cfg, api))
    assert app.cloud_thumb("a1") == (_JPEG, "image/jpeg")
    assert _cache_path(config, "a1").read_bytes() == _JPEG
    # 再次请求命中缓存，不产生下载
    assert app.cloud_thumb("a1") == (_JPEG, "image/jpeg")


def test_cloud_thumb_route_serves_jpeg_and_204(tmp_path):
    import urllib.request

    config, path, app = _setup(tmp_path)
    cache = _cache_path(config, "a1")
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(_JPEG)
    app.authenticated_api = object()

    server = AppWebServer(load_config(path), path, port=0)
    server.app = app
    server.start_background()
    try:
        port = server.httpd.server_address[1]
        cookie = f"igsync_access={app.token}"
        with urllib.request.urlopen(
            urllib.request.Request(
                f"http://127.0.0.1:{port}/api/cloud/thumb?asset_id=a1",
                headers={"Cookie": cookie},
            )
        ) as resp:
            assert resp.status == 200
            assert resp.headers["Content-Type"] == "image/jpeg"
            assert "max-age=" in resp.headers["Cache-Control"]
            assert resp.read() == _JPEG
        with urllib.request.urlopen(
            urllib.request.Request(
                f"http://127.0.0.1:{port}/api/cloud/thumb?asset_id=nope",
                headers={"Cookie": cookie},
            )
        ) as resp:
            assert resp.status == 204
    finally:
        server.close()


def test_cloud_page_renders_thumbnails():
    from igsync.appui import APP_PAGE

    assert "/api/cloud/thumb?asset_id=" in APP_PAGE
    assert "cloud-thumb" in APP_PAGE
    # 缩略图走 2 并发队列并带超时，避免 40 张并发打满本机服务和 iCloud 会话
    assert "thumbQueue.push" in APP_PAGE
    assert "thumbActive < 2" in APP_PAGE
    assert "setTimeout(() => finish(true), 15000)" in APP_PAGE
    assert 'call("/api/cloud?" + params, undefined, "GET", 20000)' in APP_PAGE
    assert 'id="cloud-error"' in APP_PAGE
    # 点击条目可全屏查看大图/视频
    assert "id=\"cloud-viewer\"" in APP_PAGE
    assert "/api/cloud/preview?asset_id=" in APP_PAGE
    assert "function openViewer(index)" in APP_PAGE
    assert "row.addEventListener(\"click\", () => openViewer(index))" in APP_PAGE


def _link_local_file(config, asset_id, source: Path, relation="uploaded"):
    """在状态库里把 asset 关联到 mirror_dir 下的本地文件。"""
    mirror = Path(config.mirror_dir)
    mirror.mkdir(parents=True, exist_ok=True)
    dest = mirror / source.name
    dest.write_bytes(source.read_bytes())
    from igsync.hashing import hash_file

    state = State(config.state_db_path)
    try:
        local_id = state.insert_local(
            path=str(dest),
            size=dest.stat().st_size,
            mtime_ns=dest.stat().st_mtime_ns,
            hashes=hash_file(dest),
            media_type="image",
            origin="upload",
            now="2026-01-01T00:00:00+00:00",
        )
        state.add_link(
            local_id, asset_id, "primary", relation, None, "2026-01-01T00:00:00+00:00"
        )
    finally:
        state.close()
    return dest


def test_thumb_prefers_linked_local_file(tmp_path, monkeypatch):
    """已上传条目：本地有原图时应直接用本地文件，不发起 iCloud 拉取。"""
    import igsync.cloud_thumbs as thumbs

    config, _, app = _setup(tmp_path)
    app.authenticated_api = object()
    src = tmp_path / "local.jpg"
    src.write_bytes(_JPEG)
    _link_local_file(config, "a1", src)

    class _Backend:
        def __init__(self, cfg, api=None):
            raise AssertionError("本地已有文件，不应初始化 iCloud backend")

    monkeypatch.setattr(thumbs, "_backend_for", lambda cfg, api: _Backend(cfg, api))
    assert app.cloud_thumb("a1") == (_JPEG, "image/jpeg")


def test_local_path_outside_config_is_rejected(tmp_path):
    """状态库里的路径若指向配置目录之外，必须拒绝（防越权读文件）。"""
    from igsync.cloud_thumbs import _safe_local_path

    config, _, _ = _setup(tmp_path)
    outsider = tmp_path / "secret.txt"
    outsider.write_text("secret")
    assert _safe_local_path(config, str(outsider)) is None
    inside = Path(config.mirror_dir) / "ok.jpg"
    inside.parent.mkdir(parents=True, exist_ok=True)
    inside.write_bytes(_JPEG)
    assert _safe_local_path(config, str(inside)) == inside.resolve()


def test_preview_prefers_linked_local_file(tmp_path, monkeypatch):
    """点击查看大图：本地原图直接返回，扩展名与类型正确。"""
    import igsync.cloud_thumbs as thumbs

    config, _, app = _setup(tmp_path)
    app.authenticated_api = object()
    src = tmp_path / "photo.jpg"
    src.write_bytes(_JPEG)
    _link_local_file(config, "a1", src)

    class _Backend:
        def __init__(self, cfg, api=None):
            raise AssertionError("本地已有文件，不应初始化 iCloud backend")

    monkeypatch.setattr(thumbs, "_backend_for", lambda cfg, api: _Backend(cfg, api))
    assert app.cloud_preview("a1") == (_JPEG, "image/jpeg", "jpg")


def test_preview_video_range_request(tmp_path):
    """视频预览支持 HTTP Range，<video> 才能拖动进度。"""
    import urllib.request

    config, path, app = _setup(tmp_path)
    src = tmp_path / "clip.mp4"
    video_bytes = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 200
    src.write_bytes(video_bytes)
    _link_local_file(config, "a2", src, relation="downloaded")

    server = AppWebServer(load_config(path), path, port=0)
    server.app = app
    server.start_background()
    try:
        port = server.httpd.server_address[1]
        cookie = f"igsync_access={app.token}"
        with urllib.request.urlopen(
            urllib.request.Request(
                f"http://127.0.0.1:{port}/api/cloud/preview?asset_id=a2",
                headers={"Cookie": cookie, "Range": "bytes=0-9"},
            )
        ) as resp:
            assert resp.status == 206
            assert resp.headers["Content-Range"] == f"bytes 0-9/{len(video_bytes)}"
            assert resp.headers["Accept-Ranges"] == "bytes"
            assert str(resp.headers["Content-Type"]).startswith("video/")
            assert resp.read() == video_bytes[:10]
        with urllib.request.urlopen(
            urllib.request.Request(
                f"http://127.0.0.1:{port}/api/cloud/preview?asset_id=nope",
                headers={"Cookie": cookie},
            )
        ) as resp:
            assert resp.status == 204
    finally:
        server.close()


def test_thumbnails_use_single_library_index_without_per_asset_query(tmp_path, monkeypatch):
    """一屏 40 张缩略图只做一次全库索引遍历，不再逐张发 CloudKit 按 ID 查询。"""

    import igsync.cloud_thumbs as thumbs
    from igsync.pyicloud_backend import PyiCloudBackend

    config, _, app = _setup(tmp_path)
    app.authenticated_api = object()

    class _Resource:
        def __init__(self, url: str, size: int = 100):
            self.url = url
            self.size = size

    class _Photo:
        def __init__(self, aid: str):
            self.id = aid
            self.filename = f"{aid}.jpg"
            self.resources = {"thumb": _Resource(f"https://cdn.example/{aid}")}

    class _Album:
        def __iter__(self):
            for idx in range(40):
                yield _Photo(f"a{idx}")

    class _Backend(PyiCloudBackend):
        """继承真后端索引逻辑，只替换全库迭代与下载，禁止按 ID 查询。"""

        def __init__(self, cfg, api=None):
            super().__init__(cfg, api=api)
            self.index_builds = 0

        def _album_obj(self):
            self.index_builds += 1
            return _Album()

        def _get_photo(self, asset_id):
            raise AssertionError("缩略图不应逐张调用 _get_photo（会发 CloudKit 按 ID 查询）")

        @property
        def api(self):
            return object()

        def download_url(self, url, destination, max_bytes=None):
            destination.write_bytes(_JPEG)

    backend = _Backend(config)
    monkeypatch.setattr(thumbs, "_backend_for", lambda cfg, api: backend)
    # 让状态库里登记 a0..a39
    from igsync.models import RemoteAsset
    state = State(config.state_db_path)
    try:
        for idx in range(40):
            state.upsert_remote(
                RemoteAsset(asset_id=f"a{idx}", filename=f"a{idx}.jpg", media_type="image"),
                "2026-01-01T00:00:00+00:00",
            )
    finally:
        state.close()
    for idx in range(40):
        assert app.cloud_thumb(f"a{idx}") == (_JPEG, "image/jpeg")
    assert backend.index_builds == 1
    # 第二次请求仍命中 10 分钟 TTL，不再遍历
    assert app.cloud_thumb("a0") == (_JPEG, "image/jpeg")
    assert backend.index_builds == 1


def test_download_url_passes_timeout_and_enforces_max_bytes(tmp_path):
    """按 URL 下载必须带连接/读取超时，且超过上限报错。"""

    from igsync.pyicloud_backend import PyiCloudBackend

    config, _, _ = _setup(tmp_path)
    backend = PyiCloudBackend(config, api=object())
    seen = {}

    class _Response:
        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size):
            yield b"A" * 20
            yield b"B" * 20

        def close(self):
            seen["closed"] = True

    class _Session:
        def get(self, url, **kwargs):
            seen["timeout"] = kwargs.get("timeout")
            seen["stream"] = kwargs.get("stream")
            return _Response()

    backend._api = type("_Api", (), {"session": _Session()})()
    backend._photos = object()  # 让 connect() 早退，不触发真实网络握手
    dest = tmp_path / "out.bin"
    assert backend.download_url("https://cdn.example/x", dest, max_bytes=50) == 40
    assert dest.read_bytes() == b"A" * 20 + b"B" * 20
    assert seen["stream"] is True
    assert seen["timeout"] and seen["timeout"][0] > 0 and seen["timeout"][1] > 0
    assert seen["closed"] is True
    try:
        backend.download_url("https://cdn.example/x", dest, max_bytes=10)
    except Exception as exc:  # noqa: BLE001
        assert "超过允许大小" in str(exc)
    else:
        raise AssertionError("超过上限应报错")


def test_thumb_failure_backoff_prevents_retry_storm(tmp_path, monkeypatch):
    """单张失败后短时间内不再打 iCloud，避免限流时反复重试拖垮本地服务。"""

    import igsync.cloud_thumbs as thumbs

    config, _, app = _setup(tmp_path)
    app.authenticated_api = object()
    calls = []

    class _Backend:
        def __init__(self, cfg, api=None):
            pass

        def photo_resources(self, asset_id):
            return "a1.jpg", {"thumb": {"url": "https://cdn.example/a1", "size": 100}}

        @property
        def api(self):
            return object()

        def download_url(self, url, destination, max_bytes=None):
            calls.append(url)
            raise RuntimeError("iCloud 限流")

    monkeypatch.setattr(thumbs, "_backend_for", lambda cfg, api: _Backend(cfg, api))
    assert app.cloud_thumb("a1") is None
    assert app.cloud_thumb("a1") is None
    assert len(calls) == 1


def test_console_viewer_shows_loading_and_timeout_hints():
    from igsync.appui import APP_PAGE

    assert "正在加载云端内容…" in APP_PAGE
    assert "云端读取超时" in APP_PAGE
    assert "viewerTimer" in APP_PAGE

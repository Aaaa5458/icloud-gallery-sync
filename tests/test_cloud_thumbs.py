"""云端缩略图：缓存、按需拉取小图与 HTTP 路由。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from igsync.appui import AppWebApp, AppWebServer
from igsync.cloud_thumbs import _cache_path, get_cloud_thumb
from igsync.config import Config, load_config, save_config
from igsync.models import RemoteAsset, RemoteResource
from igsync.state import State

_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"\x00" * 32
_VIDEO = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32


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

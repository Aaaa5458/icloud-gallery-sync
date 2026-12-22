from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest
from conftest import write_file
from fake_backend import FakeBackend

from igsync.appui import AppWebApp, AppWebServer, SyncController
from igsync.config import Config, load_config, save_config
from igsync.webui import WebError


def _make_config(tmp_path) -> tuple[Config, str]:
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
    return config, path


def _controller(path: str, backend: FakeBackend) -> SyncController:
    return SyncController(
        path,
        backend_factory=lambda cfg: backend,
        media_scanner_factory=lambda cfg: None,
    )


def test_controller_plan_and_sync_jobs(tmp_path):
    _, path = _make_config(tmp_path)
    backend = FakeBackend()
    backend.add_remote(b"cloud", "cloud.JPG")
    controller = _controller(path, backend)

    assert controller.start("plan")["mode"] == "plan"
    assert controller.wait_idle(30)
    status = controller.status()
    assert status["last_error"] is None
    assert status["last_result"]["remote_downloads"] == 1

    write_file(tmp_path / "uploads" / "local.JPG", b"local-bytes")
    assert controller.start("sync")["mode"] == "sync"
    assert controller.wait_idle(30)
    status = controller.status()
    assert status["last_error"] is None
    assert status["last_result"]["uploaded"] == 1
    assert status["last_result"]["downloaded"] == 1
    assert controller.logs(0)["lines"]


def test_controller_auto_mode_stops(tmp_path):
    _, path = _make_config(tmp_path)
    backend = FakeBackend()
    controller = _controller(path, backend)
    assert controller.start("auto")["mode"] == "auto"
    assert controller.status()["busy"] is True
    stop = controller.stop()
    assert stop["ok"] is True
    assert controller.wait_idle(30)
    status = controller.status()
    assert status["mode"] == "idle"
    assert status["last_result"]["stopped"] is True


def test_controller_rejects_parallel_jobs(tmp_path):
    _, path = _make_config(tmp_path)
    controller = _controller(path, FakeBackend())
    controller.start("auto")
    try:
        with pytest.raises(WebError):
            controller.start("sync")
    finally:
        controller.stop()
        controller.wait_idle(30)


def test_app_config_update_scope(tmp_path):
    _, path = _make_config(tmp_path)
    app = AppWebApp(load_config(path), path)

    status = app.update_config(
        {
            "mirror_dir": str(tmp_path / "mirror2"),
            "upload_dirs": f"{tmp_path / 'up1'}\n{tmp_path / 'up2'}",
            "download_media_types": [],
            "min_free_bytes": 1024,
            "auto_sync": True,
        }
    )
    assert status["config"]["mirror_dir"] == str(tmp_path / "mirror2")
    assert status["config"]["upload_dirs"] == [str(tmp_path / "up1"), str(tmp_path / "up2")]
    assert status["config"]["download_media_types"] == []
    assert status["config"]["min_free_bytes"] == 1024
    assert status["config"]["auto_sync"] is True

    status = app.update_config(
        {"download_media_types": ["image"], "download_since_days": 30}
    )
    assert status["config"]["download_media_types"] == ["image"]
    assert status["config"]["download_since_days"] == 30.0

    status = app.update_config({"gallery_only": True})
    assert status["config"]["gallery_only"] is True
    assert load_config(path).gallery_only is True
    status = app.update_config({"gallery_only": False})
    assert status["config"]["gallery_only"] is False

    with pytest.raises(WebError):
        app.update_config({"region": "mars"})
    with pytest.raises(WebError):
        app.update_config({"download_since_days": -1})


def test_app_http_dashboard_endpoints(tmp_path):
    _, path = _make_config(tmp_path)
    config = load_config(path)
    server = AppWebServer(config, path, port=0)
    server.app.controller = _controller(path, FakeBackend())
    server.start_background()
    try:
        base = f"http://127.0.0.1:{server.httpd.server_address[1]}"
        token = server.app.token

        # Without the token: forbidden.
        req = urllib.request.Request(base + "/api/status")
        try:
            urllib.request.urlopen(req, timeout=5)
            raise AssertionError("expected 403")
        except urllib.error.HTTPError as error:
            assert error.code == 403

        opener = urllib.request.build_opener()
        opener.addheaders = [("Cookie", f"igsync_access={token}")]

        page = opener.open(base + "/", timeout=5).read().decode("utf-8")
        assert "相镜" in page and "同步范围" in page

        status = json.loads(opener.open(base + "/api/status", timeout=5).read())
        assert status["config"]["apple_id"] == "app@example.com"
        assert status["mode"] == "idle"

        request = urllib.request.Request(
            base + "/api/config",
            data=json.dumps({"min_free_bytes": 4096}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        updated = json.loads(opener.open(request, timeout=5).read())
        assert updated["config"]["min_free_bytes"] == 4096

        request = urllib.request.Request(
            base + "/api/plan",
            data=json.dumps({}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        started = json.loads(opener.open(request, timeout=5).read())
        assert started["mode"] == "plan"
    finally:
        server.app.controller.wait_idle(30)
        server.close()


def test_dir_check_and_mkdir(tmp_path):
    _, path = _make_config(tmp_path)
    app = AppWebApp(load_config(path), path)

    missing = str(tmp_path / "mirror-new")
    result = app.dir_check(missing)
    assert result["exists"] is False
    assert result["error"] is None
    assert result["parent_writable"] is True

    created = app.dir_mkdir(missing)
    assert created["exists"] is True
    assert created["is_dir"] is True
    assert created["writable"] is True

    # 再检查已存在目录
    again = app.dir_check(missing)
    assert again["exists"] and again["writable"]


def test_dir_check_rejects_bad_paths(tmp_path):
    _, path = _make_config(tmp_path)
    app = AppWebApp(load_config(path), path)

    assert app.dir_check("")["error"] == "路径为空"
    assert app.dir_check("relative/path")["error"] == "需绝对路径"

    target = tmp_path / "a.txt"
    target.write_text("x", encoding="utf-8")
    assert app.dir_check(str(target))["error"] == "该路径是文件，不是目录"


def test_dir_mkdir_rejects_relative(tmp_path):
    _, path = _make_config(tmp_path)
    app = AppWebApp(load_config(path), path)

    with pytest.raises(WebError):
        app.dir_mkdir("relative/path")


def test_session_error_gate_distinguishes_real_expiry():
    """Only genuine session failures may clear the bound account."""

    from igsync.appui import _looks_like_session_error

    # 真正的会话问题：应该清号
    for message in (
        "会话已过期或不可用，请重新登录：No password set",
        "Invalid authentication token",
        "401 Unauthorized",
        "登录凭证无效",
    ):
        assert _looks_like_session_error(message), message

    # 与会话无关的瞬时错误：不该清号，否则刚登录就被退回
    for message in (
        "无法读取本地图片索引：Expecting value: line 1 column 1 (char 0)",
        "磁盘空间不足",
        "下载超时",
        "",
    ):
        assert not _looks_like_session_error(message), message


def test_status_reports_remote_index_state(tmp_path):
    """状态接口须区分「还没读到云端清单」与「云端确实为空」。"""

    from igsync.state import State

    config, path = _make_config(tmp_path)
    app = AppWebApp(config, path)
    assert app.status()["remote_index"] == {
        "initialized": False,
        "listed_at": None,
        "checked_at": None,
    }

    state = State(config.state_db_path)
    try:
        state.meta_set("remote_initialized", "1")
        state.meta_set("remote_listed_at", "2026-12-20T00:00:00+00:00")
    finally:
        state.close()
    index = app.status()["remote_index"]
    assert index["initialized"] is True
    assert index["listed_at"] == "2026-12-20T00:00:00+00:00"



def test_drop_stale_untrusted_session_only_removes_ticketless(tmp_path):
    """重新登录前只清缺少信任票据的坏会话，完好登录态必须保留。"""

    from http.cookiejar import Cookie, LWPCookieJar

    from igsync.webui import drop_stale_untrusted_session

    cookies = tmp_path / "cookies"
    cookies.mkdir()
    bad = cookies / "bad.cookiejar"
    good = cookies / "good.cookiejar"
    LWPCookieJar(str(bad)).save()
    jar_good = LWPCookieJar(str(good))
    jar_good.set_cookie(
        Cookie(
            version=0, name="X-APPLE-WEBAUTH-TOKEN", value="tok",
            port=None, port_specified=False, domain=".icloud.com.cn",
            domain_specified=True, domain_initial_dot=True, path="/",
            path_specified=True, secure=True, expires=None, discard=True,
            comment=None, comment_url=None, rest={}, rfc2109=False,
        )
    )
    jar_good.save(ignore_discard=True)
    (cookies / "bad.session").write_text("{}", encoding="utf-8")
    (cookies / "good.session").write_text("{}", encoding="utf-8")

    removed = drop_stale_untrusted_session(str(cookies))
    assert removed == 2
    assert not bad.exists()
    assert not (cookies / "bad.session").exists()
    assert good.exists()
    assert (cookies / "good.session").exists()


def test_status_marks_missing_trust_ticket_for_relogin(tmp_path):
    config, path = _make_config(tmp_path)
    cookies = tmp_path / "cookies"
    cookies.mkdir()
    (cookies / "app@example.com.session").write_text("{}", encoding="utf-8")
    app = AppWebApp(config, path)
    assert app.status()["session_exists"] is True
    assert app.status()["needs_relogin"] is False

    with app.controller._lock:
        app.controller._last_error = (
            "会话缺少 iCloud 信任票据（X-APPLE-WEBAUTH-TOKEN），无法读取照片库。"
        )
    status = app.status()
    assert status["needs_relogin"] is True
    assert "信任票据" in status["session_notice"]

    with app.controller._lock:
        app.controller._last_error = None
    status = app.status()
    assert status["needs_relogin"] is False
    assert status["session_notice"] is None


def test_update_config_persists_recent_days_across_scope_switch(tmp_path):
    _, path = _make_config(tmp_path)
    app = AppWebApp(load_config(path), path)

    # 切到按天模式：7 天
    status = app.update_config(
        {
            "download_media_types": ["image", "video"],
            "download_since_days": 7,
            "recent_days": 7,
        }
    )
    assert status["config"]["download_since_days"] == 7.0
    assert status["config"]["recent_days"] == 7.0

    # 切回全部照片和视频：过滤解除，但界面记住的 7 天不丢
    status = app.update_config(
        {
            "download_media_types": ["image", "video"],
            "download_since_days": None,
            "recent_days": 7,
        }
    )
    assert status["config"]["download_since_days"] is None
    assert status["config"]["recent_days"] == 7.0
    assert load_config(path).recent_days == 7.0

    # 再切回按天：用户不用重填，仍是 7
    status = app.update_config(
        {"download_since_days": 7, "recent_days": 7}
    )
    assert status["config"]["download_since_days"] == 7.0


def test_update_config_rejects_invalid_recent_days(tmp_path):
    _, path = _make_config(tmp_path)
    app = AppWebApp(load_config(path), path)
    for bad in (0, -3, 3651, "abc"):
        with pytest.raises(WebError):
            app.update_config({"recent_days": bad})
    for bad in (-3, 3651, "abc"):
        with pytest.raises(WebError):
            app.update_config({"download_since_days": bad})
    # 0/null 在 download_since_days 里仍是「取消时间筛选」的既有语义
    assert app.update_config({"download_since_days": 0})["config"]["download_since_days"] is None


def test_settings_page_has_custom_days_and_autosave():
    from igsync.appui import APP_PAGE

    page = APP_PAGE
    assert "最近天数（可自定义）" in page
    assert "只下载最近 30 天" in page
    assert "只下载最近 \" + daysInputValue() + \" 天" in page
    assert "修改任意设置会自动保存" in page
    assert "recent_days: recentDays" in page
    assert "scheduleAutoSave" in page


def test_login_error_red_box_shows_full_message():
    """登录错误红框不能再按第一个冒号截断，把真正原因藏进详情。"""

    from igsync.appui import APP_PAGE

    page = APP_PAGE
    assert 'const cut = text.indexOf("：")' not in page
    assert "红框直接显示完整错误" in page
    assert "el.textContent = text;" in page
    assert "detail.hidden = true;" in page


def test_log_panel_scrolls_to_latest_when_opened():
    """切到「日志」页自动滚到最新，哪怕日志是在隐藏标签页时追加的。"""

    from igsync.appui import APP_PAGE

    page = APP_PAGE
    assert "function scrollLogsToLatest()" in page
    assert 'if (wanted === "view-logs")' in page
    assert "scrollLogsToLatest" in page
    assert "requestAnimationFrame(scrollLogsToLatest)" in page


def test_android_service_updates_notification_progress():
    """前台服务承载真实进度通知、传输期唤醒锁，并声明不随任务划掉退出。"""

    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    java_dir = root / "android/app/src/main/java/com/aaaa5458/icloudgallery"
    service = (java_dir / "SyncService.java").read_text(encoding="utf-8")
    bridge = (java_dir / "PyBridge.java").read_text(encoding="utf-8")
    manifest = (root / "android/app/src/main/AndroidManifest.xml").read_text(encoding="utf-8")
    strings = (root / "android/app/src/main/res/values/strings.xml").read_text(encoding="utf-8")

    assert "notification_state" in bridge and "PyBridge.notificationState" in service
    assert "setProgress" in service
    assert "PARTIAL_WAKE_LOCK" in service
    assert "FOREGROUND_SERVICE_IMMEDIATE" in service
    assert "notify_upload_title" in service and "notify_download_title" in service
    assert "notify_upload_title" in strings and "notify_download_title" in strings
    assert 'android:stopWithTask="false"' in manifest


def test_controller_stop_interrupts_running_sync(tmp_path):
    import threading

    class BlockingBackend(FakeBackend):
        def __init__(self):
            super().__init__()
            self.started = threading.Event()
            self.release = threading.Event()
            self.first = True

        def upload(self, path):
            if self.first:
                self.first = False
                self.started.set()
                self.release.wait(5)
            return super().upload(path)

    _, path = _make_config(tmp_path)
    backend = BlockingBackend()
    controller = _controller(path, backend)
    write_file(tmp_path / "uploads" / "A.JPG", b"first")
    write_file(tmp_path / "uploads" / "B.JPG", b"second")
    assert controller.start("sync")["mode"] == "sync"
    assert backend.started.wait(10)
    result = controller.stop()
    assert result["ok"] is True and result["stopping"] is True
    assert controller.status()["stopping"] is True
    backend.release.set()
    assert controller.wait_idle(30)
    status = controller.status()
    assert status["last_result"]["stopped"] is True
    assert len(backend.upload_calls) == 1


def test_cloud_list_filters_paginates_and_marks_status(tmp_path):
    from datetime import datetime, timezone

    from igsync.models import RemoteAsset, RemoteResource
    from igsync.state import State

    config, path = _make_config(tmp_path)
    state = State(config.state_db_path)
    now = datetime.now(timezone.utc).isoformat()
    try:
        for asset_id, filename, media_type in (
            ("a1", "cat_001.JPG", "image"),
            ("a2", "dog.mp4", "video"),
            ("a3", "cat_002.JPG", "image"),
        ):
            state.upsert_remote(
                RemoteAsset(
                    asset_id=asset_id,
                    filename=filename,
                    media_type=media_type,
                    size=100,
                    asset_date=now,
                    added_date=now,
                    resources={
                        "primary": RemoteResource(
                            role="primary",
                            key="original",
                            filename=filename,
                            size=100,
                            media_type=media_type,
                        )
                    },
                ),
                now,
            )
    finally:
        state.close()
    app = AppWebApp(load_config(path), path)
    page = app.cloud_list(offset=0, limit=1, media_type="image", query="cat")
    assert page["total"] == 2
    assert len(page["items"]) == 1
    assert page["items"][0]["filename"].startswith("cat_")
    assert page["items"][0]["status"] == "仅云端"
    videos = app.cloud_list(media_type="video")
    assert videos["total"] == 1
    assert videos["items"][0]["filename"] == "dog.mp4"


def test_dashboard_has_stop_gallery_and_cloud_entry():
    from igsync.appui import APP_PAGE

    page = APP_PAGE
    assert 'id="btn-stop"' in page and "停止同步" in page
    assert '/api/stop' in page
    assert "仅上传系统相册内容" in page
    assert "cfg-gallery" in page and "gallery_only" in page
    assert 'id="view-cloud"' in page and 'id="open-cloud"' in page
    assert "/api/cloud?" in page
    assert "showView" in page


def test_android_gallery_manifest_bridge_wired():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    java = (root / "android/app/src/main/java/com/aaaa5458/icloudgallery/GalleryMedia.java").read_text(encoding="utf-8")
    bridge = (root / "android/app/src/main/python/igsync_app.py").read_text(encoding="utf-8")
    assert "MediaStore" in java and "listPaths" in java
    assert "refresh_gallery_manifest" in bridge
    assert "gallery_refresh=refresh_gallery_manifest" in bridge


def test_readonly_state_reads_during_write_transaction(tmp_path):
    """同步事务持锁时，云端清单/状态轮询用只读连接仍可读到已提交数据。"""


    from igsync.state import State

    config, _ = _make_config(tmp_path)
    writer = State(config.state_db_path)
    try:
        writer.meta_set("last_sync_at", "2026-12-21T10:00:00+00:00")
        # 模拟后台同步任务开启一个长时间写事务
        writer.conn.execute("BEGIN IMMEDIATE")
        writer.conn.execute("UPDATE meta SET value = '1' WHERE key = 'k'")
        reader = State(config.state_db_path, readonly=True)
        try:
            assert reader.meta_get("last_sync_at") == "2026-12-21T10:00:00+00:00"
            total, _ = reader.list_remote_assets_page()
            assert total == 0
        finally:
            reader.close()
    finally:
        writer.conn.rollback()
        writer.close()


def test_cloud_list_uses_readonly_state(tmp_path, monkeypatch):
    from igsync import appui
    from igsync.state import State

    config, path = _make_config(tmp_path)
    State(config.state_db_path).close()  # 确保状态库存在
    app = AppWebApp(load_config(path), path)
    seen = []
    original = appui.State

    def spy(*args, **kwargs):
        seen.append(kwargs.get("readonly", False))
        return original(*args, **kwargs)

    monkeypatch.setattr(appui, "State", spy)
    assert app.cloud_list()["total"] == 0
    assert seen == [True]


def test_rotation_keeps_webview_and_preview_label():
    from pathlib import Path

    from igsync.appui import APP_PAGE

    root = Path(__file__).resolve().parents[1]
    manifest = (root / "android/app/src/main/AndroidManifest.xml").read_text(encoding="utf-8")
    java = (root / "android/app/src/main/java/com/aaaa5458/icloudgallery/MainActivity.java").read_text(encoding="utf-8")
    assert 'configChanges="orientation|screenSize' in manifest
    assert "onConfigurationChanged" in java
    assert "预览中（只读，不传输）" in APP_PAGE


def test_status_reports_upload_source(tmp_path):
    """待上传 N 的来源（系统相册清单项数 / 上传目录数）要在界面可见。"""

    from igsync.appui import APP_PAGE

    config, path = _make_config(tmp_path)
    app = AppWebApp(load_config(path), path)
    manifest = tmp_path / "state" / "gallery_media.txt"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("/sdcard/DCIM/Camera/1.jpg\n/sdcard/DCIM/Camera/2.jpg\n", encoding="utf-8")

    src = app.status()["upload_source"]
    assert src == {
        "gallery_only": False,
        "gallery_manifest_count": 2,
        "upload_dir_count": 1,
    }
    updated = app.update_config({"gallery_only": True})
    assert updated["upload_source"]["gallery_only"] is True
    assert "上传来源" in APP_PAGE and "s-upload-source" in APP_PAGE


def test_cloud_route_returns_json_error_instead_of_hanging(tmp_path, monkeypatch):
    """/api/cloud 异常必须回传 JSON，否则前端 fetch 会一直停在加载中。"""

    config, path = _make_config(tmp_path)
    app = AppWebApp(load_config(path), path)

    def boom(**kwargs):
        raise RuntimeError("索引文件损坏")

    monkeypatch.setattr(app, "cloud_list", boom)
    server = AppWebServer(load_config(path), path, port=0)
    server.app = app
    server.start_background()
    try:
        port = server.httpd.server_address[1]
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/cloud?offset=0&limit=40",
            headers={"Cookie": f"igsync_access={app.token}"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req, timeout=5)
        assert exc.value.code == 500
        body = json.loads(exc.value.read().decode("utf-8"))
        assert "读取云端清单失败" in body["error"]
    finally:
        server.close()


def test_webui_status_uses_readonly_state(tmp_path, monkeypatch):
    from igsync import webui
    from igsync.state import State

    config, path = _make_config(tmp_path)
    State(config.state_db_path).close()
    seen = []
    original = webui.State

    def spy(*args, **kwargs):
        seen.append(kwargs.get("readonly", False))
        return original(*args, **kwargs)

    monkeypatch.setattr(webui, "State", spy)
    webui.LoginWebApp(load_config(path), path).status()
    assert seen and all(seen)


def test_gallery_java_excludes_trashed_pending_and_cache():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    java = (root / "android/app/src/main/java/com/aaaa5458/icloudgallery/GalleryMedia.java").read_text(encoding="utf-8")
    assert "IS_TRASHED" in java and "IS_PENDING" in java
    assert "/android/data/" in java and "/.thumbnails/" in java
    assert "seen.add(path)" in java


def test_android_foreground_service_complies_with_api35_timeout():
    """Android 15 dataSync FGS 超时必须优雅收尾，BOOT_COMPLETED 不直接起 FGS。"""

    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    java_dir = root / "android/app/src/main/java/com/aaaa5458/icloudgallery"
    service = (java_dir / "SyncService.java").read_text(encoding="utf-8")
    boot = (java_dir / "BootReceiver.java").read_text(encoding="utf-8")
    scheduler = (java_dir / "SyncScheduler.java").read_text(encoding="utf-8")
    worker = (java_dir / "SyncWorker.java").read_text(encoding="utf-8")

    assert "public void onTimeout(int startId, int reason)" in service
    assert "stopForeground(STOP_FOREGROUND_REMOVE)" in service
    assert "stopSelf(startId)" in service
    assert "FOREGROUND_SERVICE_TYPE_DATA_SYNC" in service
    assert "Notification.Action.Builder" in service and "ACTION_STOP" in service
    assert "RECEIVER_NOT_EXPORTED" in service

    assert "SyncScheduler.scheduleOnBoot(context)" in boot
    assert "startForegroundService" not in boot
    assert "setRequiresCharging(chargingOnly)" in scheduler
    assert "ExistingPeriodicWorkPolicy.KEEP" in scheduler
    assert "NET_CAPABILITY_VALIDATED" in worker


def test_android_webview_security_and_network_config():
    """WebView 限制可信来源、JS 桥切回主线程、明文流量仅限本机 Dashboard。"""

    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    main_dir = root / "android/app/src/main"
    activity = (main_dir / "java/com/aaaa5458/icloudgallery/MainActivity.java").read_text(encoding="utf-8")
    manifest = (main_dir / "AndroidManifest.xml").read_text(encoding="utf-8")
    net_cfg = (main_dir / "res/xml/network_security_config.xml").read_text(encoding="utf-8")
    from igsync.appui import APP_PAGE

    assert "shouldOverrideUrlLoading" in activity and "isLocalDashboard" in activity
    assert "runOnUiThread" in activity and "webView.destroy()" in activity
    assert "appFinish()" in activity and "isIgnoringBatteryOptimizations" in activity
    assert "READ_MEDIA_IMAGES" in manifest and "READ_MEDIA_VIDEO" in manifest
    assert 'android:networkSecurityConfig="@xml/network_security_config"' in manifest
    assert "usesCleartextTraffic" not in manifest
    assert '<domain includeSubdomains="false">127.0.0.1</domain>' in net_cfg
    assert 'cleartextTrafficPermitted="false"' in net_cfg
    assert "function androidBack()" in APP_PAGE


def test_android_bridge_stop_transfers_and_auto_schedule(tmp_path, monkeypatch):
    """FGS 超时只停传输不注销调度；引擎启动时按配置对齐调度。"""

    import importlib.util
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location(
        "igsync_app", root / "android/app/src/main/python/igsync_app.py"
    )
    igsync_app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(igsync_app)

    class Controller:
        def __init__(self):
            self.stopped = 0

        def stop(self):
            self.stopped += 1

    old_server, old_ctx = igsync_app._server, igsync_app._context
    try:
        ctrl = Controller()
        igsync_app._server = type("S", (), {"app": type("A", (), {"controller": ctrl})()})()
        assert igsync_app.stop_transfers_only() is True
        assert ctrl.stopped == 1
    finally:
        igsync_app._server, igsync_app._context = old_server, old_ctx

    import igsync.config as cfg_mod

    config, path = _make_config(tmp_path)
    config.auto_sync = True
    config.auto_charging_only = True
    save_config(config, path)
    seen = []
    monkeypatch.setattr(cfg_mod, "ensure_config_file", lambda: path)
    monkeypatch.setattr(igsync_app, "schedule_auto_sync", lambda *a: seen.append(a) or True)
    assert igsync_app.ensure_auto_schedule() is True
    assert seen == [(24, False, True)]


def test_android_py_bridge_encapsulates_engine_calls():
    """Java 侧 Chaquopy 调用收敛到 PyBridge，Activity/Service/Worker 只面向语义 API。"""

    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    java_dir = root / "android/app/src/main/java/com/aaaa5458/icloudgallery"
    bridge = (java_dir / "PyBridge.java").read_text(encoding="utf-8")

    for method in (
        "ensureStarted(",
        "startEngine(",
        "maybeAutoStart(",
        "stopSync(",
        "stopTransfersOnly(",
        "notificationState(",
        "autoSyncAllowed(",
        "callString(",
        "callBool(",
    ):
        assert method in bridge, method
    assert "Python.start(new AndroidPlatform(" in bridge
    assert "mod.callAttr(name, args)" in bridge
    assert "MainActivity.libffiStatus" in bridge  # 自检诊断字段不丢

    for name in ("MainActivity.java", "SyncService.java", "SyncWorker.java"):
        src = (java_dir / name).read_text(encoding="utf-8")
        assert "Python.getInstance()" not in src, name
        assert 'getModule("igsync_app")' not in src, name
        assert "PyBridge." in src, name


def test_android_ui_effects_and_adaptive_theme():
    """原生动效尊重系统动画偏好，主题随浅/深色自适应并复用统一动画资源。"""

    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    main = root / "android/app/src/main"
    java_dir = main / "java/com/aaaa5458/icloudgallery"
    effects = (java_dir / "UiEffects.java").read_text(encoding="utf-8")
    activity = (java_dir / "MainActivity.java").read_text(encoding="utf-8")
    themes = (main / "res/values/themes.xml").read_text(encoding="utf-8")
    night_themes = (main / "res/values-night/themes.xml").read_text(encoding="utf-8")
    colors = (main / "res/values/colors.xml").read_text(encoding="utf-8")
    anim_dir = main / "res/anim"

    assert "Settings.Global.ANIMATOR_DURATION_SCALE" in effects
    assert ".animate()" in effects and "DecelerateInterpolator" in effects
    assert "withEndAction(" in effects and "HapticFeedbackConstants.CONFIRM" in effects
    assert "HapticFeedbackConstants.VIRTUAL_KEY" in effects
    assert "UiEffects.fadeIn(" in activity and "UiEffects.fadeSwap(" in activity
    assert "UiEffects.haptic(" in activity
    assert "@style/IgsyncWindowAnim" in themes and "@anim/slide_in_up" in themes
    assert "android:Theme.Material.NoActionBar" in night_themes
    assert '<color name="brand_primary">' in colors and '<color name="window_bg">' in colors
    assert len(list(anim_dir.glob("*.xml"))) >= 4


def test_dashboard_motion_and_reduced_motion():
    """Dashboard 视图切换/缩略图淡入具备统一动效语言并遵循减少动效偏好。"""

    from igsync.appui import APP_PAGE

    assert "--ease-std:cubic-bezier(.2,0,0,1)" in APP_PAGE
    assert "@media (prefers-reduced-motion: reduce)" in APP_PAGE
    assert ".view-enter" in APP_PAGE and "@keyframes viewIn" in APP_PAGE
    assert "function reduceMotion()" in APP_PAGE and "view.offsetWidth" in APP_PAGE
    assert ".cloud-thumb.ready" in APP_PAGE and "ico.classList.add(\"loading\")" in APP_PAGE
    assert "img.classList.add(\"ready\")" in APP_PAGE and "@keyframes shimmer" in APP_PAGE
    assert "#progress.busy .bar { animation:none !important" in APP_PAGE


def test_fade_swap_always_shows_target_view():
    """权限页仍可见时也必须把目标视图设为 VISIBLE，否则 GONE 的 WebView 会白屏。"""

    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    effects = (
        root
        / "android/app/src/main/java/com/aaaa5458/icloudgallery/UiEffects.java"
    ).read_text(encoding="utf-8")
    match = re.search(r"public static void fadeSwap\((.*?)\n    \}", effects, re.S)
    assert match, "fadeSwap not found"
    body = match.group(1)
    assert "show.setVisibility(View.VISIBLE);" in body
    # 不能只写在 else 分支里：权限页可见时 else 不会执行，WebView 会一直 GONE
    assert "} else {\n            show.setVisibility(View.VISIBLE);" not in body
    assert body.index("show.setVisibility(View.VISIBLE);") < body.index(
        "fadeIn(show, DEFAULT_DURATION_MS)"
    )


def test_update_config_dedupe_mode(tmp_path):
    _, path = _make_config(tmp_path)
    app = AppWebApp(load_config(path), path)
    status = app.update_config({"dedupe_mode": "strict"})
    assert status["config"]["dedupe_mode"] == "strict"
    assert load_config(path).dedupe_mode == "strict"
    with pytest.raises(WebError):
        app.update_config({"dedupe_mode": "loose"})


def test_cli_reports_dedupe_and_deferred_hints(capsys):
    from igsync.cli import _print_stats
    from igsync.engine import SyncStats

    stats = SyncStats(
        matched=2,
        matched_by_name_size=1,
        upload_pending=3,
        deferred_downloads=1,
        suspected_duplicates=2,
    )
    _print_stats(stats)
    out = capsys.readouterr().out
    assert "同名同大小" in out
    assert "严格去重" in out
    assert "暂缓下载" in out


def test_console_csp_host_origin_and_fragment_token_exchange(tmp_path):
    """控制台首跳用 fragment 换 Cookie，带 CSP/Host/Origin 防护且页面可用。"""

    import http.client
    import re

    from igsync.appui import APP_PAGE
    from igsync.webui import LoginWebServer

    config, path = _make_config(tmp_path)
    server = AppWebServer(load_config(path), path, port=0)
    server.app.controller = _controller(path, FakeBackend())
    server.start_background()
    try:
        port = server.httpd.server_address[1]
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(base + "/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            csp = resp.headers.get("Content-Security-Policy", "")
            assert resp.headers.get("X-Frame-Options") == "DENY"
        assert "bootstrapAccessToken" in html
        assert "default-src 'none'" in csp
        assert "script-src 'nonce-" in csp and "style-src 'nonce-" in csp
        assert "img-src 'self'" in csp and "media-src 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        nonce = re.search(r'<script nonce="([^"]+)">', html)
        assert nonce is not None and f"'nonce-{nonce.group(1)}'" in csp

        with pytest.raises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(base + "/api/status", timeout=5)
        assert denied.value.code == 403

        token = server.app.token
        request = urllib.request.Request(
            base + "/api/session",
            data=json.dumps({"token": token}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Token": token},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as resp:
            assert json.loads(resp.read())["ok"] is True
            cookie = resp.headers.get("Set-Cookie", "")
        assert "igsync_access=" in cookie and "HttpOnly" in cookie

        cookie_header = {"Cookie": f"igsync_access={token}"}
        request = urllib.request.Request(
            base + "/api/status", headers=cookie_header
        )
        with urllib.request.urlopen(request, timeout=5) as resp:
            assert json.loads(resp.read())["config"]["apple_id"] == "app@example.com"

        request = urllib.request.Request(
            base + "/api/config",
            data=json.dumps({"min_free_bytes": 4096}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Origin": "http://evil.example",
                **cookie_header,
            },
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as cross:
            urllib.request.urlopen(request, timeout=5)
        assert cross.value.code == 403

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(
            "GET", "/api/status", headers={"Host": "evil.example", **cookie_header}
        )
        host_resp = conn.getresponse()
        host_resp.read()
        assert host_resp.status == 403
        conn.close()
    finally:
        server.app.controller.wait_idle(30)
        server.close()

    login = LoginWebServer(load_config(path), path, port=8787)
    assert login.url.startswith("http://127.0.0.1:8787/#t=")
    app_server = AppWebServer(load_config(path), path, port=8787)
    assert app_server.url.startswith("http://127.0.0.1:8787/#t=")
    assert "bootstrapAccessToken" in APP_PAGE
    assert "cfg-dedupe" in APP_PAGE and "dedupe_mode" in APP_PAGE
    assert "matched_by_name_size" in APP_PAGE and "suspected_duplicates" in APP_PAGE

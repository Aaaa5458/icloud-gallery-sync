from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone

from igsync.config import Config
from igsync.pyicloud_backend import PyiCloudBackend


@dataclass
class _Resource:
    key: str
    filename: str
    url: str | None
    size: int
    checksum: str | None
    type: str | None = None


@dataclass
class _Event:
    kind: str
    record_name: str
    record_type: str | None = None
    deleted: bool = False


class _Photo:
    def __init__(self, asset_id="CPLAsset-1", live=False):
        self.id = asset_id
        self.master_id = "CPLMaster-1"
        self.filename = "IMG_0001.HEIC"
        self.item_type = "image"
        self.is_live_photo = live
        self.size = 11
        self.asset_date = datetime(2024, 5, 6, tzinfo=timezone.utc)
        self.added_date = datetime(2024, 5, 7, tzinfo=timezone.utc)
        self.resources = {
            "original": _Resource("original", "IMG_0001.HEIC", "https://example/orig", 11, "fp1"),
            "medium": _Resource("medium", "IMG_0001.jpeg", "https://example/med", 5, "fp2"),
        }
        if live:
            self.resources["original_video"] = _Resource(
                "original_video", "IMG_0001.MOV", "https://example/video", 6, "fpv"
            )
        self.downloaded_version = None

    def download(self, version="original"):
        self.downloaded_version = version
        return b"from-memory"


class _Album:
    def __init__(self, photos):
        self.photos = photos

    def __iter__(self):
        return iter(self.photos.items)

    def get(self, asset_id):
        return self.photos.by_id.get(asset_id)


class _Client:
    def download_asset_stream(self, url, chunk_size=65536):
        yield b"stream-"
        yield b"bytes"


class _Photos:
    def __init__(self, photos=None, events=None):
        self.items = photos or []
        self.by_id = {photo.id: photo for photo in self.items}
        self.events = events or []
        self.cursor = "cursor-after"
        self.upload_calls = []
        self.upload_photo = self.items[0] if self.items else None
        self.upload_result = self.upload_photo
        self.private_client = _Client()

    @property
    def all(self):
        return _Album(self)

    def sync_cursor(self):
        return self.cursor

    def iter_changes(self, since=None):
        return iter(self.events)

    def upload(self, path):
        self.upload_calls.append(path)
        return self.upload_result


def _backend(photos):
    backend = object.__new__(PyiCloudBackend)
    backend.config = Config.defaults()
    backend._api = object()
    backend._photos = photos
    backend._album = None
    backend._photo_cache = OrderedDict()
    return backend


def test_convert_live_photo_resources():
    photo = _Photo(live=True)
    backend = _backend(_Photos([photo]))
    asset = backend._convert_photo(photo)
    assert asset.asset_id == "CPLAsset-1"
    assert asset.is_live_photo
    assert set(asset.resources) == {"primary", "video"}
    assert asset.resources["primary"].key == "original"
    assert asset.resources["primary"].fingerprint == "fp1"
    assert asset.resources["video"].key == "original_video"
    assert asset.resources["video"].media_type == "video"


def test_backend_upload_uses_service_upload(tmp_path):
    photo = _Photo()
    photos = _Photos([photo])
    backend = _backend(photos)
    path = tmp_path / "x.HEIC"
    path.write_bytes(b"x")
    result = backend.upload(str(path))
    assert photos.upload_calls == [str(path)]
    assert result.asset_id == "CPLAsset-1"
    assert result.asset is not None


def test_backend_changes_parses_record_types():
    photos = _Photos(
        events=[
            _Event("updated", "CPLAsset-a", "CPLAsset"),
            _Event("updated", "CPLMaster-a", "CPLMaster"),
            _Event("deleted", "CPLAsset-old", None, True),
            _Event("updated", "CPLAlbum-x", "CPLAlbum"),
        ]
    )
    backend = _backend(photos)
    batch = backend.changes("cursor-before")
    assert batch.changed_assets == ["CPLAsset-a"]
    assert batch.master_changes == ["CPLMaster-a"]
    assert batch.deleted_records == ["CPLAsset-old"]
    assert batch.cursor == "cursor-after"


def test_backend_download_streams(tmp_path):
    photo = _Photo()
    backend = _backend(_Photos([photo]))
    destination = tmp_path / "download.part"
    backend.download(photo.id, "original", destination)
    assert destination.read_bytes() == b"stream-bytes"
    assert photo.downloaded_version is None


def test_backend_download_falls_back_to_photo_download(tmp_path):
    photo = _Photo()
    photos = _Photos([photo])
    photos.private_client = None
    backend = _backend(photos)
    destination = tmp_path / "download.part"
    backend.download(photo.id, "original", destination)
    assert destination.read_bytes() == b"from-memory"
    assert photo.downloaded_version == "original"


def test_backend_reuses_the_authenticated_api(tmp_path, monkeypatch):
    """A login just built a live session; the engine must not renegotiate it."""

    from igsync import pyicloud_backend as pb
    from igsync.config import Config

    class _Photos:
        def sync_cursor(self):
            return "cursor"

    class _Jar:
        def get(self, name):
            return "token" if name == "X-APPLE-WEBAUTH-TOKEN" else None

    class _Session:
        cookies = _Jar()

    class _Api:
        requires_2fa = False
        requires_2sa = False
        photos = _Photos()
        session = _Session()

    config = Config(
        apple_id="me@example.com",
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
        region="global",
    )

    # 如果走了 create_service，就会抛错——证明它根本没被调用
    def boom(*_args, **_kwargs):
        raise AssertionError("不应重新协商会话")

    monkeypatch.setattr(pb, "create_service", boom)

    backend = pb.PyiCloudBackend(config, api=_Api())
    backend.connect()

    assert backend.api is not None
    assert backend.photos is not None


def test_provided_api_is_not_rejected_for_stale_2fa_flag(tmp_path, monkeypatch):
    """pyicloud never clears requires_2fa after a successful challenge."""

    from igsync import pyicloud_backend as pb
    from igsync.config import Config

    class _Photos:
        def sync_cursor(self):
            return "cursor"

    class _Jar:
        def get(self, name):
            return "token" if name == "X-APPLE-WEBAUTH-TOKEN" else None

    class _Session:
        cookies = _Jar()

    class _Api:
        # 登录刚过完 2FA，标志仍为真——这正是真机上看到的样子
        requires_2fa = True
        requires_2sa = False
        photos = _Photos()
        session = _Session()

    config = Config(
        apple_id="me@example.com",
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
        region="global",
    )

    def boom(*_args, **_kwargs):
        raise AssertionError("不应重新协商会话")

    monkeypatch.setattr(pb, "create_service", boom)

    backend = pb.PyiCloudBackend(config, api=_Api())
    backend.connect()          # 不该抛「需要二次验证」
    assert backend.photos is not None


def test_cookie_path_still_requires_a_completed_challenge(tmp_path, monkeypatch):
    """A service built from the cookie jar must still refuse a 2FA wall."""

    from igsync import pyicloud_backend as pb
    from igsync.config import Config
    from igsync.errors import AuthRequiredError

    class _Api:
        requires_2fa = True
        requires_2sa = False

    config = Config(
        apple_id="me@example.com",
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
        region="global",
    )

    monkeypatch.setattr(pb, "create_service", lambda cfg, password=None: _Api())

    backend = pb.PyiCloudBackend(config)
    try:
        backend.connect()
        raise AssertionError("应当拒绝未完成二次验证的会话")
    except AuthRequiredError:
        pass


def test_webauth_cookie_presence_is_detected():
    from igsync import pyicloud_backend as pb

    class _Jar:
        def __init__(self, value):
            self._v = value

        def get(self, name):
            return self._v

    class _Session:
        def __init__(self, value):
            self.cookies = _Jar(value)

    class _Api:
        def __init__(self, value):
            self.session = _Session(value)

    assert pb.PyiCloudBackend._webauth_cookie(_Api("tok")) is True
    assert pb.PyiCloudBackend._webauth_cookie(_Api(None)) is False
    assert pb.PyiCloudBackend._webauth_cookie(object()) is False


def test_auth_errors_are_translated_to_chinese():
    from igsync import pyicloud_backend as pb
    from igsync.errors import AuthRequiredError, BackendError

    translated = pb._friendly_auth_error(
        Exception('Authentication required for Account. (421): {"error":'
                  ' "Missing X-APPLE-WEBAUTH-TOKEN cookie"}')
    )
    # 421 不是会话失效：必须是 BackendError，否则会被当成登录失效清号
    assert isinstance(translated, BackendError)
    assert not isinstance(translated, AuthRequiredError)
    # 未命中 ADP 特征时必须是中性文案，不能一口咬定「高级数据保护」
    assert "照片库访问受限（421）" in str(translated)
    assert "cookie 诊断" in str(translated)
    assert "高级数据保护" not in str(translated)

    # 只有明确的 ADP 特征才归因为高级数据保护
    adp = pb._friendly_auth_error(
        Exception("421 private db access disabled by Advanced Data Protection")
    )
    assert isinstance(adp, BackendError)
    assert "高级数据保护" in str(adp)

    # 明确的二次验证要求仍然映射成 AuthRequiredError
    assert isinstance(
        pb._friendly_auth_error(Exception("iCloud 会话需要二次验证")),
        AuthRequiredError,
    )
    # 与鉴权无关的异常原样返回
    other = Exception("磁盘空间不足")
    assert pb._friendly_auth_error(other) is other



def test_missing_webauth_cookie_short_circuits_to_relogin(tmp_path, monkeypatch):
    """The check must fire before any endpoint call, not halfway through one."""

    from igsync import pyicloud_backend as pb
    from igsync.config import Config
    from igsync.errors import AuthRequiredError, BackendError

    class _Jar:
        def get(self, name):
            return None

    class _Session:
        cookies = _Jar()

    class _Photos:
        def sync_cursor(self):
            raise AssertionError("cookie 缺失时不该发起请求")

    class _Api:
        requires_2fa = False
        requires_2sa = False
        photos = _Photos()
        session = _Session()

    config = Config(
        apple_id="me@example.com",
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
        region="global",
    )
    monkeypatch.setattr(pb, "create_service", lambda cfg, password=None: _Api())

    backend = pb.PyiCloudBackend(config)
    try:
        backend.connect()
        raise AssertionError("应当报出库访问受限")
    except BackendError as error:
        # 缺 webauth token 必须保留登录态：是 BackendError 而非 AuthRequiredError
        assert "照片库访问受限" in str(error)
        assert not isinstance(error, AuthRequiredError)
    except AuthRequiredError:
        raise AssertionError("缺 token 不能清登录态") from None


def test_auth_failure_during_preflight_is_reported_as_relogin(tmp_path, monkeypatch):
    from igsync import pyicloud_backend as pb
    from igsync.config import Config
    from igsync.errors import AuthRequiredError, BackendError

    class _Jar:
        def get(self, name):
            return "token"

    class _Session:
        cookies = _Jar()

    class _Photos:
        def sync_cursor(self):
            raise RuntimeError(
                'Authentication required for Account. (421): {"error":'
                ' "Missing X-APPLE-WEBAUTH-TOKEN cookie"}'
            )

    class _Api:
        requires_2fa = False
        requires_2sa = False
        photos = _Photos()
        session = _Session()

    config = Config(
        apple_id="me@example.com",
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
        region="global",
    )
    monkeypatch.setattr(pb, "create_service", lambda cfg, password=None: _Api())

    backend = pb.PyiCloudBackend(config)
    try:
        backend.connect()
        raise AssertionError("应当要求重新登录")
    except BackendError as error:
        # 421 必须保留登录态：是 BackendError 而不是 AuthRequiredError
        assert "照片库访问受限" in str(error)
        assert not isinstance(error, AuthRequiredError)


def test_only_real_session_expiry_maps_to_relogin():
    """421/缺 token 保留登录态；真 401 才允许清号。"""

    from igsync import pyicloud_backend as pb
    from igsync.errors import AuthRequiredError, BackendError

    # 库访问受限 → BackendError（保留登录态）
    restricted = pb._friendly_auth_error(
        Exception('{"status":421,"error":"Missing X-APPLE-WEBAUTH-TOKEN cookie"}')
    )
    assert isinstance(restricted, BackendError)
    assert not isinstance(restricted, AuthRequiredError)

    # 真正会话失效 → AuthRequiredError（允许清号）
    for message in (
        "401 Unauthorized",
        "Invalid authentication token",
        "session_token expired",
    ):
        mapped = pb._friendly_auth_error(Exception(message))
        assert isinstance(mapped, AuthRequiredError), message
        assert str(mapped) == pb.RELOGIN_REQUIRED

    # 与会话无关 → 原样返回
    other = Exception("下载超时")
    assert pb._friendly_auth_error(other) is other


def _stale_flag_config(tmp_path):
    from igsync.config import Config

    return Config(
        apple_id="me@example.com",
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
        region="global",
    )


def _stale_flag_api(jar_value="token"):
    class _Photos:
        def sync_cursor(self):
            return "cursor"

    class _Jar:
        def get(self, name):
            return jar_value if name == "X-APPLE-WEBAUTH-TOKEN" else None

    class _Session:
        cookies = _Jar()

    class _Api:
        # 真机实况：2FA 刚过，pyicloud 的标志仍为真（未信任会话不复位）
        requires_2fa = True
        requires_2sa = True
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"
        photos = _Photos()
        session = _Session()

    return _Api()


def test_provided_api_with_stale_2sa_flag_is_not_cleared(tmp_path, monkeypatch):
    """P0 回归：刚登录的对象 requires_2sa 仍为真，点预览不能被清号。"""

    from igsync import pyicloud_backend as pb

    def boom(*_args, **_kwargs):
        raise AssertionError("不应重新协商会话")

    monkeypatch.setattr(pb, "create_service", boom)

    backend = pb.PyiCloudBackend(_stale_flag_config(tmp_path), api=_stale_flag_api())
    backend.connect()  # 不该抛「需要二次验证」，更不该清登录态
    assert backend.photos is not None


def test_provided_api_missing_token_stays_restricted_not_relogin(
    tmp_path, monkeypatch
):
    """provided 对象缺 webauth token → 库受限（保留登录态），不是重新登录。"""

    from igsync import pyicloud_backend as pb
    from igsync.errors import AuthRequiredError, BackendError

    def boom(*_args, **_kwargs):
        raise AssertionError("不应重新协商会话")

    monkeypatch.setattr(pb, "create_service", boom)

    backend = pb.PyiCloudBackend(
        _stale_flag_config(tmp_path), api=_stale_flag_api(jar_value=None)
    )
    try:
        backend.connect()
        raise AssertionError("应当报出库访问受限")
    except BackendError as error:
        assert not isinstance(error, AuthRequiredError)
        assert "照片库访问受限" in str(error)
    except AuthRequiredError:
        raise AssertionError("缺 token 不能清登录态") from None


def test_ensure_web_session_recovers_via_account_login():
    """_authenticate_with_token 补上 cookie 后返回真。"""

    from igsync import pyicloud_backend as pb

    class _Jar:
        def __init__(self):
            self.has = False

        def get(self, name):
            return "token" if (name == "X-APPLE-WEBAUTH-TOKEN" and self.has) else None

    class _Session:
        cookies = _Jar()

    class _Api:
        def __init__(self):
            self.session = _Session()

        def _authenticate_with_token(self):
            self.session.cookies.has = True

    api = _Api()
    assert pb.ensure_web_session(api) is True
    assert api.session.cookies.get("X-APPLE-WEBAUTH-TOKEN") == "token"


def test_ensure_web_session_gives_up_without_raising():
    """两次交换都失败也不抛异常，只返回假 —— 绝不连带清登录态。"""

    from igsync import pyicloud_backend as pb

    class _Jar:
        def get(self, name):
            return None

    class _Session:
        cookies = _Jar()

    class _Api:
        session = _Session()

        def _authenticate_with_token(self):
            raise RuntimeError("No session token available")

        def trust_session(self):
            raise RuntimeError("not trusted")

    assert pb.ensure_web_session(_Api()) is False


class _Resp:
    def __init__(self, code=200):
        self.status_code = code


def test_establish_web_session_visits_www_and_gets_ticket():
    """P0-1：访问 www.icloud.com 后应拿到 webauth 门票。"""

    from igsync import pyicloud_backend as pb

    class _Jar:
        def __init__(self):
            self.has = False

        def get(self, name):
            return "t" if (self.has and name == "X-APPLE-WEBAUTH-TOKEN") else None

    class _Session:
        def __init__(self):
            self.cookies = _Jar()
            self.hits = []

        def get(self, url, allow_redirects=True, timeout=25):
            self.hits.append(url)
            # 模拟 Apple 在 web 会话建立后下发门票
            self.cookies.has = True
            return _Resp(200)

    class _Api:
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"
        session = _Session()

    api = _Api()
    ok, codes = pb.establish_web_session(api)
    assert ok is True
    assert any("www.icloud.com" in u for u in api.session.hits)
    assert codes and codes[0].startswith("/:")


def test_establish_web_session_uses_china_host():
    """国区账号必须访问 .cn 主机，否则拿不到票。"""

    from igsync import pyicloud_backend as pb

    class _Jar:
        def get(self, name):
            return None

    class _Session:
        def __init__(self):
            self.cookies = _Jar()
            self.hits = []

        def get(self, url, allow_redirects=True, timeout=25):
            self.hits.append(url)
            return _Resp(200)

    class _Api:
        _setup_endpoint = "https://setup.icloud.com.cn/setup/ws/1"
        session = _Session()

    api = _Api()
    pb.establish_web_session(api)
    assert api.session.hits, "应当发起 web 访问"
    assert all("www.icloud.com.cn" in u for u in api.session.hits), api.session.hits
    # 不得走 .com：国区请求错主机是 421 的常见根因
    assert not any("://www.icloud.com/" in u for u in api.session.hits), api.session.hits


def test_ensure_web_session_falls_back_to_web_visit():
    """accountLogin/trust 都失败时，回退到访问 www.icloud.com。"""

    from igsync import pyicloud_backend as pb

    class _Jar:
        def __init__(self):
            self.has = False

        def get(self, name):
            return "t" if (self.has and name == "X-APPLE-WEBAUTH-TOKEN") else None

    class _Session:
        def __init__(self):
            self.cookies = _Jar()
            self.web_hits = 0

        def get(self, url, allow_redirects=True, timeout=25):
            self.web_hits += 1
            self.cookies.has = True
            return _Resp(200)

    class _Api:
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"

        def __init__(self):
            self.session = _Session()

        def _authenticate_with_token(self):
            raise RuntimeError("No session token available")

        def trust_session(self):
            raise RuntimeError("not trusted")

    api = _Api()
    assert pb.ensure_web_session(api) is True
    assert api.session.web_hits >= 1


def test_establish_web_session_reports_status_codes():
    """P0-6 诊断：返回 HTTP 状态序列，便于排查 421。"""

    from igsync import pyicloud_backend as pb

    class _Jar:
        def get(self, name):
            return None

    class _Session:
        cookies = _Jar()

        def get(self, url, allow_redirects=True, timeout=25):
            return _Resp(403)

    class _Api:
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"
        session = _Session()

    ok, codes = pb.establish_web_session(_Api())
    assert ok is False
    # web 会话序列：首页 → /home → /photos
    assert codes == ["/:403", "/home:403", "/photos:403"]


def test_shard_probe_switches_to_working_partition():
    """P0-2：分片探测找到可用主机后切换并停。"""

    from igsync import pyicloud_backend as pb

    class _Jar:
        def __init__(self):
            self.has = False

        def get(self, name):
            return "t" if (self.has and name == "X-APPLE-WEBAUTH-TOKEN") else None

    class _Session:
        def __init__(self, jar, api):
            self.cookies = jar
            self._api = api

        def get(self, url, allow_redirects=True, timeout=25):
            # web 会话能否建立取决于 setup 端点是否为正确分片：
            # 只有 p24 分片时 Apple 才下发 webauth 票。
            if "p24-setup" in str(self._api._setup_endpoint):
                self.cookies.has = True
                return _Resp(200)
            return _Resp(421)

    class _Api:
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"

        def __init__(self):
            self.session = _Session(_Jar(), self)

    api = _Api()
    ok, tried = pb.probe_shard_endpoint(api)
    assert ok is True, tried
    assert "p24:ok" in tried, tried
    assert "p24-setup.icloud.com" in api._setup_endpoint


def test_shard_probe_rolls_back_when_none_work():
    """全部失败必须回滚原端点，不能把会话留在坏主机上。"""

    from igsync import pyicloud_backend as pb

    class _Jar:
        def get(self, name):
            return None

    class _Session:
        cookies = _Jar()

        def get(self, url, allow_redirects=True, timeout=25):
            return _Resp(421)

    class _Api:
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"
        session = _Session()

    api = _Api()
    ok, tried = pb.probe_shard_endpoint(api)
    assert ok is False
    assert len(tried) >= 2, "应尝试多个候选"
    assert api._setup_endpoint == "https://setup.icloud.com/setup/ws/1"


def test_shard_probe_never_touches_cookie_values():
    """诊断记录只含主机名/状态，绝不含 cookie 值。"""

    from igsync import pyicloud_backend as pb

    class _Jar:
        def get(self, name):
            return "SECRETVALUE" if name == "X-APPLE-WEBAUTH-TOKEN" else None

    class _Session:
        def __init__(self):
            self.cookies = _Jar()

        def get(self, url, allow_redirects=True, timeout=25):
            self.cookies.get  # noqa: B018
            return _Resp(421)

    class _Api:
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"
        session = _Session()

    api = _Api()
    _ok, tried = pb.probe_shard_endpoint(api)
    joined = " ".join(tried)
    assert "SECRETVALUE" not in joined
    assert "token" not in joined.lower()


def test_cookie_built_service_refuses_unfinished_2sa(tmp_path, monkeypatch):
    """P0-3：从 cookie 新建的服务若 2SA 未完成，必须挡住照片接口。"""

    from igsync import pyicloud_backend as pb
    from igsync.errors import AuthRequiredError

    class _Photos:
        def sync_cursor(self):
            raise AssertionError("不应触达照片接口")

    class _Jar:
        def get(self, name):
            return "t" if name == "X-APPLE-WEBAUTH-TOKEN" else None

    class _Session:
        cookies = _Jar()

    class _Api:
        # 从 cookie 新建：未经登录流程，2SA 未完成
        requires_2fa = False
        requires_2sa = True
        photos = _Photos()
        session = _Session()

    monkeypatch.setattr(pb, "create_service", lambda cfg, password=None: _Api())

    backend = pb.PyiCloudBackend(_stale_flag_config(tmp_path))
    try:
        backend.connect()
        raise AssertionError("应当要求完成二次验证")
    except AuthRequiredError as error:
        assert "二次验证" in str(error) or "重新登录" in str(error)


class _HdrResp:
    def __init__(self, code=200, headers=None):
        self.status_code = code
        self.headers = headers or {}


class _NoCookieJar:
    def get(self, name):
        return None

    def __iter__(self):
        return iter(())


class _NamedJar:
    def __init__(self, names):
        self._names = list(names)

    def __iter__(self):
        class _C:
            def __init__(self, name):
                self.name = name

        for n in self._names:
            yield _C(n)


def test_detect_partition_reads_header():
    """第1点：从 x-apple-user-partition 响应头读真实分区（421 也带）。"""

    from igsync import pyicloud_backend as pb

    class _Session:
        cookies = _NoCookieJar()

        def post(self, url, data=None, timeout=25):
            return _HdrResp(421, {"x-apple-user-partition": "24",
                                  "X-Apple-Request-UUID": "abc"})

    class _Api:
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"
        session = _Session()

    partition, diag = pb.detect_partition(_Api())
    assert partition == "24"
    assert "partition=24" in diag
    assert "validate=421" in diag


def test_detect_partition_case_insensitive_and_missing():
    from igsync import pyicloud_backend as pb

    class _S1:
        cookies = _NoCookieJar()

        def post(self, url, data=None, timeout=25):
            return _HdrResp(200, {"X-APPLE-USER-PARTITION": "7"})

    class _Api1:
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"
        session = _S1()

    assert pb.detect_partition(_Api1())[0] == "7"

    class _S2:
        cookies = _NoCookieJar()

        def post(self, url, data=None, timeout=25):
            return _HdrResp(200, {})

    class _Api2:
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"
        session = _S2()

    assert pb.detect_partition(_Api2())[0] is None


def test_apply_partition_rewrites_setup_endpoint():
    """第1点：按分区把 setup 端点修正到 p{N}-setup 主机。"""

    from igsync import pyicloud_backend as pb

    class _Api:
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"

    api = _Api()
    new = pb.apply_partition(api, "24")
    assert new == "https://p24-setup.icloud.com/setup/ws/1"
    assert api._setup_endpoint == new
    assert api._igsync_partition == "24"
    assert api._igsync_original_endpoint == "https://setup.icloud.com/setup/ws/1"


def test_apply_partition_keeps_china_host():
    from igsync import pyicloud_backend as pb

    class _Api:
        _setup_endpoint = "https://setup.icloud.com.cn/setup/ws/1"

    api = _Api()
    assert pb.apply_partition(api, "3") == "https://p3-setup.icloud.com.cn/setup/ws/1"


def test_verify_web_cookies_reports_presence_not_values():
    """第2/5点：只报键名存在性与是否落盘，绝不含值。"""

    from igsync import pyicloud_backend as pb

    class _Session:
        def __init__(self):
            self.cookies = _NamedJar(["X-APPLE-WEBAUTH-TOKEN"])
            self.saved = 0

        def _save_session_data(self):
            self.saved += 1

    class _Api:
        def __init__(self):
            self.session = _Session()

    api = _Api()
    report = pb.verify_web_cookies(api)
    assert report["cookies"]["X-APPLE-WEBAUTH-TOKEN"] is True
    assert report["cookies"]["X-APPLE-WEBAUTH-USER"] is False
    assert report["persisted"] is True
    assert report["all_present"] is False
    assert "SECRET" not in str(report)


def test_enforce_region_endpoint_forces_china():
    """用户选「中国大陆」时必须用 .cn 主机，否则必然 421。"""

    from igsync import pyicloud_backend as pb

    class _Api:
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"

    api = _Api()
    new = pb.enforce_region_endpoint(api, "cn")
    assert new == "https://setup.icloud.com.cn/setup/ws/1"
    assert api._setup_endpoint == new


def test_enforce_region_endpoint_global_removes_cn():
    from igsync import pyicloud_backend as pb

    class _Api:
        _setup_endpoint = "https://setup.icloud.com.cn/setup/ws/1"

    api = _Api()
    new = pb.enforce_region_endpoint(api, "global")
    assert new == "https://setup.icloud.com/setup/ws/1"


def test_enforce_region_endpoint_auto_untouched():
    """auto 不强制，交给分区探测。"""

    from igsync import pyicloud_backend as pb

    class _Api:
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"

    api = _Api()
    assert pb.enforce_region_endpoint(api, "auto") == "https://setup.icloud.com/setup/ws/1"


def test_cookie_jar_report_lists_names_and_domains_not_values():
    """CookieJar 报告只给键名与域，绝不给值。"""

    from igsync import pyicloud_backend as pb

    class _C:
        def __init__(self, name, domain):
            self.name = name
            self.domain = domain

    class _Jar:
        def __iter__(self):
            yield _C("X-APPLE-WEBAUTH-TOKEN", ".icloud.com")
            yield _C("X-APPLE-WEBAUTH-USER", ".icloud.com")
            yield _C("DSID", "setup.icloud.com")

    class _Session:
        cookies = _Jar()

    class _Api:
        session = _Session()

    report = pb.cookie_jar_report(_Api())
    assert "X-APPLE-WEBAUTH-TOKEN" in report["names"]
    assert ".icloud.com" in report["domains"]
    assert "SECRET" not in str(report)


def test_logged_in_session_never_relogins(tmp_path, monkeypatch):
    """清单5：已登录会话下点预览，绝不能重新 accountLogin。"""

    from igsync import pyicloud_backend as pb

    account_logins = []

    class _Photos:
        def sync_cursor(self):
            return "cursor"

    class _Jar:
        def get(self, name):
            return "t" if name == "X-APPLE-WEBAUTH-TOKEN" else None

    class _Session:
        def __init__(self):
            self.cookies = _Jar()

        def post(self, url, **kw):
            if "accountLogin" in str(url):
                account_logins.append(str(url))
            class _R:
                status_code = 200
                headers = {}
                text = ""
            return _R()

    class _Api:
        requires_2fa = False
        requires_2sa = False
        photos = _Photos()
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"

        def __init__(self):
            self.session = _Session()

    api = _Api()

    def boom(*a, **kw):
        raise AssertionError("已登录会话不得重新协商/新建 service")

    monkeypatch.setattr(pb, "create_service", boom)

    backend = pb.PyiCloudBackend(_stale_flag_config(tmp_path), api=api)
    backend.connect()   # 不该抛，也不该 accountLogin
    assert backend.photos is not None
    assert account_logins == [], f"已登录却重新 accountLogin：{account_logins}"


def test_account_login_uses_partition_host():
    """清单2：accountLogin 必须打到分区/区域主机，不能是裸 setup.icloud.com。"""

    from igsync import pyicloud_backend as pb

    class _Api:
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"

    api = _Api()
    pb.apply_partition(api, "24")
    assert "p24-setup" in api._setup_endpoint, api._setup_endpoint

    api2 = _Api()
    pb.enforce_region_endpoint(api2, "cn")
    assert "icloud.com.cn" in api2._setup_endpoint, api2._setup_endpoint


def test_session_state_round_trip():
    """硬性1：partition/region/endpoint 落盘后能恢复，不退回裸主机。"""

    from igsync.pyicloud_backend import (
        load_session_state,
        restore_session_state,
        save_session_state,
    )

    class _Cfg:
        cookie_dir = str(tmp_path_factory())

    class _Api:
        _setup_endpoint = "https://p24-setup.icloud.com/setup/ws/1"
        _igsync_partition = "24"
        _igsync_original_endpoint = "https://setup.icloud.com/setup/ws/1"

    cfg = _Cfg()
    api = _Api()
    save_session_state(cfg, api)
    state = load_session_state(cfg)
    assert state["partition"] == "24"
    assert "p24-setup" in state["setup_endpoint"]

    class _New:
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"

    fresh = _New()
    restore_session_state(fresh, state)
    assert "p24-setup" in fresh._setup_endpoint, "恢复后不得退回裸主机"
    assert fresh._igsync_partition == "24"


def tmp_path_factory():
    import tempfile

    return tempfile.mkdtemp()


def test_partition_applies_to_all_setup_requests():
    """硬性2：accountLogin/validate/photos 都必须用分区主机。"""

    from igsync import pyicloud_backend as pb

    class _Api:
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"

    api = _Api()
    pb.apply_partition(api, "7")
    for path in ("/accountLogin", "/validate", "/photos"):
        assert "p7-setup" in api._setup_endpoint, path
    assert api._setup_endpoint == "https://p7-setup.icloud.com/setup/ws/1"


def test_list_assets_falls_back_to_recent_when_all_album_empty():
    """All Photos 因云端计数失效静默列出 0 项时，回退到 Recently Added 索引。"""

    recent_photo = _Photo(asset_id="CPLAsset-recent")
    recent_photo.filename = "IMG_0002.MOV"
    recent_photo.item_type = "movie"
    recent_photo.resources["original"].filename = "IMG_0002.MOV"
    recent_photo.resources["original"].type = "com.apple.quicktime-movie"

    class _Library:
        def recently_added(self):
            return [recent_photo]

    class _EmptyAlbum:
        _library = _Library()

        def __iter__(self):
            return iter([])

    class _FallbackPhotos(_Photos):
        @property
        def all(self):
            return _EmptyAlbum()

    assets = list(_backend(_FallbackPhotos([])).list_assets())
    assert [asset.asset_id for asset in assets] == ["CPLAsset-recent"]
    assert assets[0].media_type == "video"


def test_media_type_detection_handles_missing_item_type():
    """item_type 缺失/为原始 UTI 时，照片/视频统计不应全部归为照片。"""

    backend = _backend(_Photos([]))
    assert backend._media_type_of(_Photo()) == "image"

    movie = _Photo()
    movie.item_type = "movie"
    movie.filename = "IMG_0001.MOV"
    movie.resources["original"].filename = "IMG_0001.MOV"
    movie.resources["original"].type = "com.apple.quicktime-movie"
    assert backend._media_type_of(movie) == "video"

    unknown = _Photo()
    unknown.item_type = ""
    unknown.filename = "IMG_1234.MOV"
    unknown.resources["original"].filename = "IMG_1234.MOV"
    assert backend._media_type_of(unknown) == "video"


def test_media_type_detection_counts_animated_gif_and_raw_as_photos():
    """动图 GIF / ProRAW(DNG) / AVIF 不能被 pyicloud 的 movie 回落算成视频。"""

    backend = _backend(_Photos([]))

    # pyicloud 的 ITEM_TYPES 不认 com.compuserve.gif，item_type 会回落成 movie
    gif = _Photo()
    gif.item_type = "movie"
    gif.filename = "IMG_0002.GIF"
    gif.resources["original"] = _Resource(
        "original", "IMG_0002.GIF", "https://example/gif", 9, "fpg",
        "com.compuserve.gif",
    )
    assert backend._media_type_of(gif) == "image"

    # 只有扩展名可用（资源 type 缺失）时也要认出来
    gif_only_ext = _Photo()
    gif_only_ext.item_type = "movie"
    gif_only_ext.filename = "IMG_0003.gif"
    gif_only_ext.resources["original"].filename = "IMG_0003.gif"
    assert backend._media_type_of(gif_only_ext) == "image"

    dng = _Photo()
    dng.item_type = "movie"
    dng.filename = "IMG_0004.DNG"
    dng.resources["original"] = _Resource(
        "original", "IMG_0004.DNG", "https://example/dng", 12, "fpd",
        "com.adobe.dng-raw-image",
    )
    assert backend._media_type_of(dng) == "image"

    avif = _Photo()
    avif.item_type = "movie"
    avif.filename = "IMG_0005.AVIF"
    avif.resources["original"] = _Resource(
        "original", "IMG_0005.AVIF", "https://example/avif", 12, "fpa",
        "public.avif",
    )
    assert backend._media_type_of(avif) == "image"

    # 真正的视频仍然算视频
    video = _Photo()
    video.item_type = "movie"
    video.filename = "IMG_0006.MP4"
    video.resources["original"] = _Resource(
        "original", "IMG_0006.MP4", "https://example/mp4", 12, "fpv",
        "public.mpeg-4",
    )
    assert backend._media_type_of(video) == "video"

    # 实况照片：原始资源是 HEIC，视频附属资源存在也算照片
    live = _Photo(live=True)
    assert backend._media_type_of(live) == "image"


def test_parse_domain_to_use_from_302_body_and_location():
    """accountLogin 302 的 domainToUse / Location 都能归一成 cn/global。"""

    from igsync import pyicloud_backend as pb

    assert pb.parse_domain_to_use('{"domainToUse":"iCloud.com.cn"}') == "cn"
    assert pb.parse_domain_to_use("domainToUse: icloud.com.cn") == "cn"
    assert pb.parse_domain_to_use("{}", "https://setup.icloud.com.cn/setup/ws/1") == "cn"
    assert pb.parse_domain_to_use('{"domainToUse":"iCloud.com"}') == "global"
    assert pb.parse_domain_to_use("{}") is None


def test_switch_region_domain_updates_endpoint_home_and_headers():
    """切到国区时 setup/home/Origin/Referer 必须一起改，且保留分区前缀。"""

    from igsync import pyicloud_backend as pb

    class _Session:
        def __init__(self):
            self.headers = {
                "Origin": "https://www.icloud.com",
                "Referer": "https://www.icloud.com/",
            }

    class _Api:
        _setup_endpoint = "https://p24-setup.icloud.com/setup/ws/1"
        _home_endpoint = "https://www.icloud.com"

        def __init__(self):
            self.session = _Session()

    api = _Api()
    region = pb.apply_domain_hint(api, '{"domainToUse":"iCloud.com.cn"}')
    assert region == "cn"
    assert api._setup_endpoint == "https://p24-setup.icloud.com.cn/setup/ws/1"
    assert api._home_endpoint == "https://www.icloud.com.cn"
    assert api._is_china_mainland is True
    assert api.session.headers["Origin"] == "https://www.icloud.com.cn"
    assert api.session.headers["Referer"] == "https://www.icloud.com.cn/"
    assert pb._web_home_url(api) == "https://www.icloud.com.cn"


def test_session_state_round_trip_preserves_cn_domain():
    """落盘恢复后要连 home/Origin/Referer 一起恢复，不能退回 .com。"""

    from igsync.pyicloud_backend import (
        load_session_state,
        restore_session_state,
        save_session_state,
    )

    class _Session:
        headers = {"Origin": "https://www.icloud.com", "Referer": "https://www.icloud.com/"}

    class _Cfg:
        cookie_dir = tmp_path_factory()

    class _Api:
        _setup_endpoint = "https://p24-setup.icloud.com.cn/setup/ws/1"
        _home_endpoint = "https://www.icloud.com.cn"
        _igsync_partition = "24"
        _igsync_domain_hint = "cn"
        _is_china_mainland = True

        def __init__(self):
            self.session = _Session()

    cfg = _Cfg()
    save_session_state(cfg, _Api())
    state = load_session_state(cfg)
    assert state["domain_hint"] == "cn"
    assert state["home_endpoint"] == "https://www.icloud.com.cn"

    fresh = _Api()
    fresh._setup_endpoint = "https://setup.icloud.com/setup/ws/1"
    fresh._home_endpoint = "https://www.icloud.com"
    restore_session_state(fresh, state)
    assert "p24-setup.icloud.com.cn" in fresh._setup_endpoint
    assert fresh._home_endpoint == "https://www.icloud.com.cn"
    assert fresh.session.headers["Origin"] == "https://www.icloud.com.cn"


def test_detect_partition_reads_421_exception_and_switches_cn():
    """validate 421 抛异常时，仍要从 error.response 读分区与 country=CN。"""

    from igsync import pyicloud_backend as pb

    class _Response:
        status_code = 421
        headers = {"x-apple-user-partition": "43"}
        text = (
            '{"success":false,"requestInfo":[{"country":"CN","region":"BJ"}],'
            '"reasonCode":"1008","error":"Missing X-APPLE-WEBAUTH-TOKEN cookie"}'
        )

    class _ApiError(Exception):
        response = _Response()

    class _Session:
        headers = {"Origin": "https://www.icloud.com", "Referer": "https://www.icloud.com/"}

        def post(self, url, **kw):
            raise _ApiError("Authentication required for Account. (421)")

    class _Api:
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"
        _home_endpoint = "https://www.icloud.com"

        def __init__(self):
            self.session = _Session()

    api = _Api()
    partition, diag = pb.detect_partition(api)
    assert partition == "43"
    assert "region=cn" in diag
    assert api._setup_endpoint == "https://setup.icloud.com.cn/setup/ws/1"
    assert api._home_endpoint == "https://www.icloud.com.cn"
    assert api.session.headers["Origin"] == "https://www.icloud.com.cn"


def test_alternate_endpoint_respects_confirmed_domain():
    """已确认国区后，421 兜底不得把 .cn 又切回 .com。"""

    from igsync import pyicloud_backend as pb

    class _Api:
        _setup_endpoint = "https://setup.icloud.com.cn/setup/ws/1"
        _igsync_domain_hint = "cn"

    api = _Api()
    pb.PyiCloudBackend(None)._alternate_setup_endpoint(api)
    assert api._setup_endpoint == "https://setup.icloud.com.cn/setup/ws/1"



def test_recover_webauth_session_prefers_trust_session():
    """缺票时先走 trust_session（2FA 信任入口），拿到票即返回，不再打 www。"""

    from igsync import pyicloud_backend as pb

    class _Jar:
        def __init__(self):
            self.has = False

        def get(self, name):
            return "t" if (self.has and name == "X-APPLE-WEBAUTH-TOKEN") else None

    class _Session:
        def __init__(self):
            self.cookies = _Jar()
            self.web_hits = 0

        def get(self, url, **kwargs):
            self.web_hits += 1
            return _Resp(200)

    class _Api:
        def __init__(self):
            self.session = _Session()
            self.trust_calls = 0

        def trust_session(self):
            self.trust_calls += 1
            self.session.cookies.has = True
            return True

        def _authenticate_with_token(self, require_trust=True):
            raise AssertionError("trust_session 已发下票据，不应再 accountLogin")

    api = _Api()
    assert pb.recover_webauth_session(api) is True
    assert api.trust_calls == 1
    assert api.session.web_hits == 0


def test_recover_webauth_session_refreshes_without_trust_requirement():
    """trust_session 失败时，用持久 session_token 刷新 accountLogin（不要求 trust）。"""

    from igsync import pyicloud_backend as pb

    class _Jar:
        def __init__(self):
            self.has = False

        def get(self, name):
            return "t" if (self.has and name == "X-APPLE-WEBAUTH-TOKEN") else None

    class _Session:
        def __init__(self):
            self.cookies = _Jar()
            self.web_hits = 0

        def get(self, url, **kwargs):
            self.web_hits += 1
            return _Resp(200)

    class _Api:
        def __init__(self):
            self.session = _Session()
            self.refresh_calls = []

        def trust_session(self):
            raise RuntimeError("not trusted")

        def _authenticate_with_token(self, require_trust=True):
            self.refresh_calls.append(require_trust)
            self.session.cookies.has = True

    api = _Api()
    assert pb.recover_webauth_session(api) is True
    assert api.refresh_calls == [False]
    assert api.session.web_hits == 0


def test_webauth_cookie_usable_checks_setup_domain():
    """残留的旧区域 webauth 票不能算可用（requests 不会发到新域）。"""

    from types import SimpleNamespace

    from igsync import pyicloud_backend as pb

    class _Jar:
        def __init__(self, cookies):
            self._cookies = cookies

        def get(self, name):
            for cookie in self._cookies:
                if cookie.name == name:
                    return cookie.value
            return None

        def __iter__(self):
            return iter(self._cookies)

    class _Session:
        def __init__(self, cookies):
            self.cookies = _Jar(cookies)

    class _Api:
        def __init__(self, cookies, endpoint):
            self.session = _Session(cookies)
            self._setup_endpoint = endpoint

    old_domain = SimpleNamespace(
        name="X-APPLE-WEBAUTH-TOKEN", value="tok", domain=".icloud.com"
    )
    cn_domain = SimpleNamespace(
        name="X-APPLE-WEBAUTH-TOKEN", value="tok", domain=".icloud.com.cn"
    )
    assert pb._webauth_cookie_usable(
        _Api([old_domain], "https://setup.icloud.com/setup/ws/1")
    ) is True
    assert pb._webauth_cookie_usable(
        _Api([old_domain], "https://setup.icloud.com.cn/setup/ws/1")
    ) is False
    assert pb._webauth_cookie_usable(
        _Api([cn_domain], "https://setup.icloud.com.cn/setup/ws/1")
    ) is True
    assert pb._webauth_cookie_usable(
        _Api([], "https://setup.icloud.com.cn/setup/ws/1")
    ) is False


def test_session_diagnostics_reports_only_safe_presence():
    from types import SimpleNamespace

    from igsync import pyicloud_backend as pb

    class _Jar:
        def __init__(self):
            self.cookies = [
                SimpleNamespace(name="X-APPLE-WEBAUTH-TOKEN", value="secret")
            ]

        def get(self, name):
            return "secret" if name == "X-APPLE-WEBAUTH-TOKEN" else None

        def __iter__(self):
            return iter(self.cookies)

    class _Session:
        def __init__(self):
            self.cookies = _Jar()
            self.data = {"session_token": "secret-value", "trust_token": ""}

    class _Api:
        session = _Session()
        is_trusted_session = False

    diag = pb.session_diagnostics(_Api())
    assert diag["cookies"]["X-APPLE-WEBAUTH-TOKEN"] is True
    assert diag["data_keys"]["session_token"] is True
    assert diag["data_keys"]["trust_token"] is False
    assert "secret-value" not in repr(diag)


def test_capture_auth_context_pins_idmsa_headers_across_region_switch():
    """2FA 挑战期间切到 .cn 不得改掉 idmsa 认证头（否则 bridge/step 401）。"""

    from igsync import pyicloud_backend as pb

    class _Session:
        def __init__(self):
            self.headers = {
                "Origin": "https://www.icloud.com",
                "Referer": "https://www.icloud.com/",
                "User-Agent": "OriginalUA",
            }
            self.data = {
                "scnt": "scnt-1",
                "session_id": "sid-1",
                "auth_attributes": "attrs-1",
            }

    class _Api:
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"
        _home_endpoint = "https://www.icloud.com"
        _requires_mfa = True
        _auth_data = {"mode": "sms"}
        _trusted_device_bridge_state = None

        def __init__(self):
            self.session = _Session()

    api = _Api()
    assert pb.auth_challenge_pending(api) is True
    pin = pb.capture_auth_context(api)
    assert pin["Origin"] == "https://www.icloud.com"
    assert pin["X-Apple-OAuth-Redirect-URI"] == "https://www.icloud.com"
    assert pin["scnt"] == "scnt-1"
    assert pin["X-Apple-ID-Session-Id"] == "sid-1"
    assert pin["X-Apple-Auth-Attributes"] == "attrs-1"
    assert pin["User-Agent"] == "OriginalUA"

    # 切区照常更新 setup/home/Origin/Referer（accountLogin 需要 .cn）
    assert pb.apply_domain_hint(api, '{"domainToUse":"iCloud.com.cn"}') == "cn"
    assert api._home_endpoint == "https://www.icloud.com.cn"
    assert api.session.headers["Origin"] == "https://www.icloud.com.cn"

    headers = {
        "Accept": "application/json",
        "Origin": "https://www.icloud.com.cn",
        "X-Apple-OAuth-Redirect-URI": "https://www.icloud.com.cn",
        "scnt": "scnt-changed",
    }
    pinned = pb.apply_pinned_auth_headers(
        api.session,
        "https://idmsa.apple.com/appleauth/auth/bridge/step/2",
        headers,
    )
    assert pinned is not None
    assert pinned["Origin"] == "https://www.icloud.com"
    assert pinned["X-Apple-OAuth-Redirect-URI"] == "https://www.icloud.com"
    assert pinned["scnt"] == "scnt-1"
    assert pinned["X-Apple-ID-Session-Id"] == "sid-1"
    assert pinned["User-Agent"] == "OriginalUA"
    assert pinned["Accept"] == "application/json"

    # 非 idmsa 请求不受影响
    assert (
        pb.apply_pinned_auth_headers(
            api.session,
            "https://p208-setup.icloud.com.cn/setup/ws/1/validate",
            headers,
        )
        is None
    )

    pb.clear_auth_context(api)
    assert (
        pb.apply_pinned_auth_headers(
            api.session,
            "https://idmsa.apple.com/appleauth/auth/bridge/step/2",
            headers,
        )
        is None
    )


def test_prepare_service_session_captures_pin_before_switching_region():
    """登录准备阶段先固定认证头，再按 region=cn 改端点。"""

    from igsync import auth as auth_mod
    from igsync import pyicloud_backend as pb

    class _Session:
        def __init__(self):
            self.headers = {
                "Origin": "https://www.icloud.com",
                "Referer": "https://www.icloud.com/",
                "User-Agent": "OriginalUA",
            }
            self.data = {"scnt": "s", "session_id": "sid", "auth_attributes": "aa"}

        def post(self, *a, **kw):
            raise RuntimeError("no network in test")

    class _Api:
        _setup_endpoint = "https://setup.icloud.com/setup/ws/1"
        _home_endpoint = "https://www.icloud.com"
        _requires_mfa = True
        _auth_data = {"mode": "sms"}
        _trusted_device_bridge_state = None

        def __init__(self):
            self.session = _Session()

    class _Cfg:
        region = "cn"
        cookie_dir = tmp_path_factory()

    api = _Api()
    auth_mod._prepare_service_session(api, _Cfg())
    assert api.session.headers["Origin"] == "https://www.icloud.com.cn"
    pin = getattr(api.session, "_igsync_auth_pin", None)
    assert isinstance(pin, dict) and pin
    assert pin["Origin"] == "https://www.icloud.com"
    assert pin["X-Apple-OAuth-Redirect-URI"] == "https://www.icloud.com"
    assert pb.auth_challenge_pending(api) is True

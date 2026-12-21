"""Command line interface for igsync."""

from __future__ import annotations

import argparse
import logging
import os
import platform
import shutil
import sys
from importlib import metadata
from pathlib import Path

from . import __version__
from .appui import AppWebServer
from .auth import interactive_login
from .config import (
    Config,
    ConfigError,
    default_config_path,
    default_upload_dirs,
    is_android_like,
    load_config,
    save_config,
)
from .engine import Engine, SyncStats
from .errors import AuthRequiredError, BackendError, LockError, SyncError
from .lock import ProcessLock
from .media_scan import MediaScanner
from .pyicloud_backend import PyiCloudBackend
from .state import State

logger = logging.getLogger("igsync")


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="配置文件路径（默认 ~/.config/igsync/config.json）",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", default=argparse.SUPPRESS,
        help="打印调试日志",
    )


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    _add_common(common)
    parser = argparse.ArgumentParser(
        prog="igsync",
        description="iCloud 相册 <-> 本地/Android 相册 双向自动同步（按内容去重）",
    )
    parser.add_argument("--version", action="version", version=f"igsync {__version__}")
    _add_common(parser)
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", parents=[common], help="初始化或修改配置")
    init.add_argument("--apple-id", help="Apple ID 邮箱")
    init.add_argument("--region", choices=["auto", "cn", "global"], help="Apple ID 区域")
    init.add_argument("--mirror-dir", help="iCloud 照片下载到的本地目录")
    init.add_argument(
        "--upload-dir",
        action="append",
        dest="upload_dirs",
        help="要自动上传到 iCloud 的本地目录（可重复指定；指定后会替换默认列表）",
    )
    init.add_argument(
        "--download-since-days",
        type=float,
        help="只下载最近 N 天加入 iCloud 的照片/视频；0 表示取消时间筛选",
    )
    media_group = init.add_mutually_exclusive_group()
    media_group.add_argument(
        "--skip-videos",
        action="store_true",
        help="只下载图片（跳过视频和 Live Photo 的动态部分）",
    )
    media_group.add_argument(
        "--all-media",
        action="store_true",
        help="下载照片和视频（默认）",
    )
    media_group.add_argument(
        "--upload-only",
        action="store_true",
        help="不下载 iCloud 媒体，只上传本机文件",
    )
    init.add_argument(
        "--min-free-mb",
        type=int,
        help="下载时至少保留的磁盘空间（MiB，默认 512）",
    )

    login = sub.add_parser("login", parents=[common], help="登录 Apple 账号并保存会话")
    login.add_argument("--email", help="覆盖配置里的 Apple ID")
    login.add_argument(
        "--remember-password",
        action="store_true",
        help="尝试把密码存入系统密钥环（默认只保存会话 Cookie）",
    )

    sub.add_parser("sync", parents=[common], help="执行一次完整扫描并同步后退出")
    sub.add_parser("plan", parents=[common], help="只估算要上传/下载什么，不实际传输")
    sub.add_parser("run", parents=[common], help="常驻运行，持续双向同步")
    sub.add_parser("status", parents=[common], help="显示配置与同步状态")
    sub.add_parser("doctor", parents=[common], help="检查环境、目录权限与登录会话")
    sub.add_parser("reset-remote", parents=[common], help="下次运行时重新拉取 iCloud 全量索引")
    web = sub.add_parser("web", parents=[common], help="在本机浏览器里打开同步控制台")
    web.add_argument("--port", type=int, default=8787, help="本地页面端口（默认 8787）")
    return parser


def _config_path(args: argparse.Namespace) -> str:
    return getattr(args, "config", None) or default_config_path()


def _setup_logging(config: Config | None, verbose: bool) -> None:
    level_name = "DEBUG" if verbose else (config.log_level if config else "INFO")
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )


def _print_config(config: Config, path: str) -> None:
    print(f"配置文件: {path}")
    print(f"Apple ID: {config.apple_id or '（未设置）'}")
    print(f"区域: {config.region}")
    print(f"iCloud 下载目录: {config.mirror_dir}")
    if config.upload_dirs:
        print("本地上传目录:")
        for directory in config.upload_dirs:
            print(f"  - {directory}")
    else:
        print("本地上传目录: （无，仅下载 iCloud 照片）")
    print(f"状态目录: {config.state_dir}")
    print(f"Cookie 目录: {config.cookie_dir}")
    media_label = " + ".join(config.download_media_types) or "不下载媒体"
    time_label = (
        f"最近 {config.download_since_days:g} 天"
        if config.download_since_days is not None
        else "全部时间"
    )
    print(f"下载筛选: {media_label}，{time_label}")
    print(
        f"轮询: 本地 {config.poll_local_seconds:g}s / iCloud {config.poll_remote_seconds:g}s"
    )


def _cmd_init(args: argparse.Namespace) -> int:
    path = _config_path(args)
    existed = Path(path).exists()
    if existed:
        config = load_config(path)
    else:
        config = Config.defaults()

    if args.apple_id:
        config.apple_id = args.apple_id.strip()
    if args.region:
        config.region = args.region
    if args.mirror_dir:
        config.mirror_dir = args.mirror_dir
    if args.upload_dirs is not None:
        config.upload_dirs = args.upload_dirs
    if args.download_since_days is not None:
        config.download_since_days = (
            args.download_since_days if args.download_since_days > 0 else None
        )
    if args.skip_videos:
        config.download_media_types = ["image"]
    elif args.all_media:
        config.download_media_types = ["image", "video"]
    elif args.upload_only:
        config.download_media_types = []
    if args.min_free_mb is not None:
        if args.min_free_mb < 0:
            raise ConfigError("min-free-mb 不能为负数")
        config.min_free_bytes = args.min_free_mb * 1024 * 1024
    if not config.mirror_dir:
        config.mirror_dir = Config.defaults().mirror_dir
    if not config.state_dir:
        config.state_dir = Config.defaults().state_dir
    if not config.cookie_dir:
        config.cookie_dir = Config.defaults().cookie_dir
    if not existed and not config.upload_dirs:
        config.upload_dirs = default_upload_dirs()

    saved = save_config(config, path)
    _setup_logging(config, getattr(args, "verbose", False))
    print(("已更新" if existed else "已初始化") + "配置。")
    _print_config(load_config(str(saved)), str(saved))
    if not config.apple_id:
        print("\n下一步: 运行 `igsync login`，按提示输入 Apple ID。")
    else:
        print("\n下一步: 运行 `igsync login` 完成 Apple 二次验证。")
    print("登录成功后先运行 `igsync sync` 看一次结果，再运行 `igsync run` 常驻同步。")
    if config.region == "auto":
        print("提示: 中国大陆 Apple ID 如遇到错误，可运行 `igsync init --region cn`。")
    if is_android_like():
        print("检测到 Android 环境，已按 Android 目录布局配置。")
    return 0


def _cmd_login(args: argparse.Namespace) -> int:
    path = _config_path(args)
    config = load_config(path)
    if args.email:
        config.apple_id = args.email.strip()
    if not config.apple_id:
        config.apple_id = input("Apple ID（邮箱）: ").strip()
    if not config.apple_id:
        raise ConfigError("未提供 Apple ID")
    save_config(config, path)
    _setup_logging(config, getattr(args, "verbose", False))
    try:
        interactive_login(
            config,
            remember_password=args.remember_password,
        )
    except KeyboardInterrupt as error:
        print("\n登录已取消。", file=sys.stderr)
        raise SystemExit(130) from error
    save_config(config, path)
    return 0


def _build_runtime(config: Config) -> tuple[State, Engine]:
    if not config.apple_id:
        raise ConfigError("尚未设置 Apple ID，请先运行 `igsync init --apple-id ...`")
    if not config.mirror_dir:
        raise ConfigError("尚未设置 iCloud 下载目录，请先运行 `igsync init`")
    state = State(config.state_db_path)
    backend = PyiCloudBackend(config)
    backend.connect()  # fail early with a clear auth message
    scanner = MediaScanner(config, log=logging.getLogger("igsync.media_scan"))
    engine = Engine(
        config,
        state,
        backend,
        media_scanner=scanner,
        log=logging.getLogger("igsync.engine"),
    )
    return state, engine


def _print_stats(stats: SyncStats) -> None:
    extra = ""
    if stats.matched_by_name_size:
        extra += f"（其中按同名同大小判定 {stats.matched_by_name_size}，可能误判）"
    print(
        "完成: "
        f"下载 {stats.downloaded}，上传 {stats.uploaded}，"
        f"已存在/去重 {stats.matched}{extra}，"
        f"iCloud 列出 {stats.remote_listed}，iCloud 变化 {stats.remote_changed}，"
        f"iCloud 删除 {stats.remote_deleted}，"
        f"本地新文件 {stats.new_local}，本地变化 {stats.changed_local}，"
        f"待确认上传 {stats.upload_pending}，"
        f"暂缓下载 {stats.deferred_downloads}，错误 {stats.errors}"
    )
    if stats.suspected_duplicates:
        print(
            f"严格去重模式：{stats.suspected_duplicates} 个文件与云端同名同大小但"
            "无法确认内容一致，已继续上传（如确认重复可切回 balanced）"
        )
    if stats.deferred_downloads:
        print(
            f"提示: 有 {stats.deferred_downloads} 个 iCloud 文件因保留空间不足或"
            "单文件过大暂缓下载；释放空间或缩小下载范围后重新运行即可继续。"
        )


def _cmd_sync(args: argparse.Namespace) -> int:
    path = _config_path(args)
    config = load_config(path)
    _setup_logging(config, getattr(args, "verbose", False))
    state = None
    try:
        with ProcessLock(Path(config.state_dir) / "sync.lock"):
            state, engine = _build_runtime(config)
            stats = engine.sync_once()
            _print_stats(stats)
    finally:
        if state is not None:
            state.close()
    return 0


def _human_bytes(value: int) -> str:
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{value} B"


def _cmd_plan(args: argparse.Namespace) -> int:
    path = _config_path(args)
    config = load_config(path)
    _setup_logging(config, getattr(args, "verbose", False))
    state = None
    try:
        with ProcessLock(Path(config.state_dir) / "sync.lock"):
            state, engine = _build_runtime(config)
            plan = engine.plan_once()
            print("同步预览（尚未下载或上传任何文件）:")
            print(
                f"  从 iCloud 下载: {plan.remote_downloads} 个文件，"
                f"约 {_human_bytes(plan.remote_download_bytes)}"
            )
            print(
                f"  上传到 iCloud: {plan.local_uploads} 个文件，"
                f"约 {_human_bytes(plan.local_upload_bytes)}"
            )
            print(
                f"  已确认本地已有: {plan.already_local} 个 iCloud 资源；"
                f"已确认 iCloud 已有: {plan.already_remote} 个本地文件"
            )
            if plan.matched_by_name_size:
                print(
                    f"  其中按同名同大小判定: {plan.matched_by_name_size} 个"
                    "（指纹不透明时的兜底，可能误判）"
                )
            if plan.suspected_duplicates:
                print(
                    f"  严格去重模式疑似重复: {plan.suspected_duplicates} 个"
                    "（无法确认内容一致，将按待上传处理）"
                )
            if plan.upload_pending:
                print(f"  待云端确认的上传: {plan.upload_pending} 个")
            if plan.filtered_out:
                print(f"  被下载筛选跳过: {plan.filtered_out} 个 iCloud 资源")
            if plan.available_bytes is not None:
                if plan.remote_downloads and not plan.space_ok:
                    print(
                        "  注意: 下载目录剩余 "
                        f"{_human_bytes(plan.available_bytes)}，不足以容纳待下载的 "
                        f"{_human_bytes(plan.remote_download_bytes)}。"
                    )
                    print(
                        "  真正同步时会跳过下载（仍会处理上传）。请调小下载范围，"
                        "例如 `igsync init --download-since-days 30` 或 --skip-videos。"
                    )
                else:
                    print(
                        f"  下载目录剩余空间: {_human_bytes(plan.available_bytes)}"
                    )
            print()
            print("确认无误后运行 `igsync sync` 执行一次，或 `igsync run` 常驻同步。")
            print(
                "提示: 指纹格式不同时，预览可能高估下载量；真正的去重以下载后的"
                "字节哈希为准，不会留下重复文件。"
            )
    finally:
        if state is not None:
            state.close()
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    path = _config_path(args)
    config = load_config(path)
    _setup_logging(config, getattr(args, "verbose", False))
    state = None
    try:
        with ProcessLock(Path(config.state_dir) / "sync.lock"):
            state, engine = _build_runtime(config)
            print(
                "开始常驻同步。按 Ctrl+C 停止。"
                f"（本地每 {config.poll_local_seconds:g}s 扫描，"
                f"iCloud 每 {config.poll_remote_seconds:g}s 拉取变更）"
            )
            engine.run_loop()
    except KeyboardInterrupt:
        print("\n已停止同步。")
    finally:
        if state is not None:
            state.close()
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    path = _config_path(args)
    config = load_config(path)
    _print_config(config, path)
    db_path = Path(config.state_db_path)
    if not db_path.exists():
        print("\n状态库尚未创建。运行一次 `igsync sync` 后这里会显示统计。")
        return 0
    state = State(db_path)
    try:
        counts = state.counts()
        meta = {
            key: state.meta_get(key)
            for key in (
                "remote_initialized",
                "remote_listed_at",
                "remote_checked_at",
                "last_sync_at",
            )
        }
    finally:
        state.close()
    print("\n同步状态:")
    print(f"  本地文件: {counts['local_present']}（已同步 {counts['local_synced']}，"
          f"待上传 {counts['local_pending_upload']}，缺失 {counts['local_missing']}）")
    print(f"  iCloud 资源: {counts['remote_present']} 个资产 / {counts['remote_resources']} 个文件"
          f"（已删除标记 {counts['remote_missing']}）")
    print(f"  本地↔iCloud 关联: {counts['links']}")
    if meta.get("remote_initialized") == "1":
        print(f"  iCloud 索引时间: {meta.get('remote_listed_at') or '未知'}")
        print(f"  最近检查 iCloud: {meta.get('remote_checked_at') or '尚未检查'}")
    else:
        print("  iCloud 全量索引: 尚未完成")
    print(f"  最近完整同步: {meta.get('last_sync_at') or '尚未同步'}")
    return 0


def _session_summary(cookie_dir: str) -> str:
    path = Path(cookie_dir)
    if not path.is_dir():
        return "未找到会话目录"
    files = list(path.glob("*.cookiejar")) + list(path.glob("*.session"))
    if not files:
        return "未找到已保存的 Apple 会话；请运行 `igsync login`"
    newest = max(files, key=lambda file: file.stat().st_mtime)
    when = __import__("datetime").datetime.fromtimestamp(newest.stat().st_mtime).astimezone()
    return f"发现 {len(files)} 个会话文件，最近更新 {when.isoformat(timespec='seconds')}"


def _dir_status(path: str) -> str:
    target = Path(path)
    if target.is_dir():
        return "存在" + ("，可写" if os.access(target, os.W_OK) else "，不可写")
    parent = target.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    writable = os.access(parent, os.W_OK) if parent.exists() else False
    return "不存在（创建时" + ("需要可写：" + str(parent) if writable else "无法写入：" + str(parent)) + "）"


def _cmd_doctor(args: argparse.Namespace) -> int:
    path = _config_path(args)
    try:
        config = load_config(path)
    except ConfigError as error:
        print(f"配置: {error}")
        config = None
    try:
        pyicloud_version = metadata.version("pyicloud")
    except metadata.PackageNotFoundError:
        pyicloud_version = "未安装"
    print(f"Python: {sys.version.split()[0]}")
    print(f"平台: {platform.platform()} ({platform.machine()})")
    print(f"pyicloud: {pyicloud_version}")
    print(f"配置文件: {path} ({'存在' if Path(path).exists() else '不存在'})")
    if config is not None:
        _print_config(config, path)
        print("\n目录:")
        print(f"  iCloud 下载目录: {_dir_status(config.mirror_dir)}")
        for directory in config.upload_dirs:
            print(f"  上传目录 {directory}: {_dir_status(directory)}")
        print(f"  状态目录: {_dir_status(config.state_dir)}")
        print(f"  Cookie 目录: {_dir_status(config.cookie_dir)}")
        print(f"\n登录: {_session_summary(config.cookie_dir)}")
        db_path = Path(config.state_db_path)
        if db_path.exists():
            state = State(db_path)
            try:
                counts = state.counts()
            finally:
                state.close()
            print(
                f"状态库: {counts['local_present']} 本地文件 / "
                f"{counts['remote_present']} iCloud 资产"
            )
        else:
            print("状态库: 尚未创建")
    print("\nAndroid 工具:")
    print(f"  /sdcard: {'存在' if Path('/sdcard').is_dir() else '不存在'}")
    print(f"  termux-media-scan: {shutil.which('termux-media-scan') or '未找到'}")
    am_path = shutil.which("am") or ("/system/bin/am" if Path("/system/bin/am").exists() else None)
    print(f"  am (媒体扫描广播): {am_path or '未找到'}")
    return 0 if config is not None else 1


def _cmd_reset_remote(args: argparse.Namespace) -> int:
    path = _config_path(args)
    config = load_config(path)
    db_path = Path(config.state_db_path)
    if not db_path.exists():
        print("状态库不存在，无需重置；下次 sync 会进行全量索引。")
        return 0
    state = State(db_path)
    try:
        state.meta_unset("remote_initialized")
        state.meta_unset("remote_cursor")
    finally:
        state.close()
    print("已重置 iCloud 增量游标。下次 `igsync sync` 会重新列出全部 iCloud 照片。")
    print("本地文件、关联关系和下载记录会保留。")
    return 0


def _cmd_web(args: argparse.Namespace) -> int:
    path = _config_path(args)
    config = load_config(path)
    _setup_logging(config, getattr(args, "verbose", False))
    if args.port < 1 or args.port > 65535:
        raise ConfigError("端口必须在 1-65535 之间")
    server = AppWebServer(config, path, port=args.port)
    try:
        server.serve_forever()
    except OSError as error:
        raise SyncError(f"无法监听 127.0.0.1:{args.port}：{error}") from error
    except KeyboardInterrupt:
        print("\n本地控制台已停止。")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            return _cmd_init(args)
        if args.command == "login":
            return _cmd_login(args)
        if args.command == "sync":
            return _cmd_sync(args)
        if args.command == "plan":
            return _cmd_plan(args)
        if args.command == "run":
            return _cmd_run(args)
        if args.command == "status":
            return _cmd_status(args)
        if args.command == "doctor":
            return _cmd_doctor(args)
        if args.command == "reset-remote":
            return _cmd_reset_remote(args)
        if args.command == "web":
            return _cmd_web(args)
        parser.error("未知命令")
    except AuthRequiredError as error:
        print(f"需要登录 Apple 账号: {error}", file=sys.stderr)
        print("请运行 `igsync login` 并按提示完成二次验证。", file=sys.stderr)
        return 2
    except LockError as error:
        print(f"{error}", file=sys.stderr)
        return 3
    except (ConfigError, BackendError, SyncError) as error:
        print(f"错误: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已取消。", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

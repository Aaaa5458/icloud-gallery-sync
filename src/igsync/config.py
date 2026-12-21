"""Configuration loading and Android-friendly defaults."""

from __future__ import annotations

import json
import os
import shlex
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from .errors import SyncError
from .security import atomic_write_text


class ConfigError(SyncError):
    """The configuration file is missing required or valid values."""


CONFIG_VERSION = 1


def _xdg(env_name: str, fallback: str) -> str:
    value = os.environ.get(env_name)
    if value:
        return value
    return os.path.join(os.path.expanduser("~"), fallback)


def default_config_path() -> str:
    override = os.environ.get("IGSYNC_CONFIG")
    if override:
        return os.path.abspath(os.path.expanduser(override))
    return os.path.join(_xdg("XDG_CONFIG_HOME", ".config"), "igsync", "config.json")


def default_state_dir() -> str:
    override = os.environ.get("IGSYNC_STATE_DIR")
    if override:
        return os.path.abspath(os.path.expanduser(override))
    return os.path.join(_xdg("XDG_STATE_HOME", os.path.join(".local", "state")), "igsync")


def default_cookie_dir() -> str:
    override = os.environ.get("IGSYNC_COOKIE_DIR")
    if override:
        return os.path.abspath(os.path.expanduser(override))
    return os.path.join(os.path.dirname(default_config_path()), "cookies")


def is_android_like() -> bool:
    """True when the script runs inside a Linux environment on Android."""

    return Path("/sdcard").is_dir() and Path("/system").is_dir()


def default_mirror_dir() -> str:
    if is_android_like():
        return "/sdcard/Pictures/iCloud"
    return os.path.join(os.path.expanduser("~"), "Pictures", "iCloud")


def default_upload_dirs() -> list[str]:
    if not is_android_like():
        return []
    candidates = [
        "/sdcard/DCIM/Camera",
        "/sdcard/DCIM/Screenshots",
        "/sdcard/Pictures/Screenshots",
    ]
    return [candidate for candidate in candidates if Path(candidate).is_dir()]


def _expand_path(value: str) -> str:
    return os.path.abspath(os.path.expanduser(os.path.expandvars(value)))


@dataclass
class Config:
    config_version: int = CONFIG_VERSION
    apple_id: str = ""
    region: str = "auto"  # auto | cn | global
    mirror_dir: str = ""
    upload_dirs: list[str] = field(default_factory=list)
    # Android 系统相册模式：只上传 MediaStore 相册清单里的照片/视频，
    # 避免把 Pictures 等目录里的缓存图、表情、应用素材也传上去。
    gallery_only: bool = False
    cookie_dir: str = ""
    state_dir: str = ""
    poll_local_seconds: float = 10.0
    poll_remote_seconds: float = 15.0
    settle_seconds: float = 10.0
    folder_structure: str = "year_month"  # none | year_month
    download_media_types: list[str] = field(default_factory=lambda: ["image", "video"])
    download_since_days: float | None = None
    # 界面「只下载最近 N 天」的天数偏好：即使切到其他同步范围也保留，
    # 下次切回或升级后仍可沿用用户自定义的 N（默认 30 天）。
    recent_days: float = 30.0
    min_free_bytes: int = 512 * 1024 * 1024
    android_media_scan: bool = True
    media_scan_command: list[str] | None = None
    max_upload_attempts: int = 5
    # 崩溃恢复保守策略：上传结果未知且无法从云端确认时，默认重传；
    # 开启后改为跳过并提示人工确认，宁可漏传也不产生重复资产。
    strict_upload_recovery: bool = False
    # 同名同大小兜底去重策略：balanced 自动判为已有（默认）；
    # strict 仅按内容指纹/哈希判重，疑似重复继续上传并在结果里计数。
    dedupe_mode: str = "balanced"
    auto_sync: bool = False
    # 自动同步子开关（#3）：约束越严越省电，手动「同步一次」可无视仅充电
    auto_wifi_only: bool = False
    auto_charging_only: bool = False
    auto_interval_hours: int = 24  # 6 | 12 | 24
    log_level: str = "INFO"

    @classmethod
    def defaults(cls) -> Config:
        return cls(
            mirror_dir=default_mirror_dir(),
            upload_dirs=default_upload_dirs(),
            cookie_dir=default_cookie_dir(),
            state_dir=default_state_dir(),
        )

    def validate(self) -> None:
        if self.region not in {"auto", "cn", "global"}:
            raise ConfigError("region must be auto, cn, or global")
        if self.folder_structure not in {"none", "year_month"}:
            raise ConfigError("folder_structure must be none or year_month")
        if not isinstance(self.download_media_types, list) or any(
            item not in {"image", "video"} for item in self.download_media_types
        ):
            raise ConfigError("download_media_types must contain only image and/or video")
        if self.download_since_days is not None:
            if not isinstance(self.download_since_days, (int, float)) or self.download_since_days <= 0:
                raise ConfigError("download_since_days must be a positive number or null")
        if (
            not isinstance(self.recent_days, (int, float))
            or isinstance(self.recent_days, bool)
            or not 1 <= self.recent_days <= 3650
        ):
            raise ConfigError("recent_days must be a number between 1 and 3650")
        if not isinstance(self.min_free_bytes, int) or self.min_free_bytes < 0:
            raise ConfigError("min_free_bytes must be a non-negative integer")
        for name in ("poll_local_seconds", "poll_remote_seconds"):
            value = getattr(self, name)
            if not isinstance(value, (int, float)) or value <= 0:
                raise ConfigError(f"{name} must be a positive number")
            if value < 0.5:
                raise ConfigError(f"{name} must be at least 0.5 seconds")
        if not isinstance(self.settle_seconds, (int, float)) or self.settle_seconds < 0:
            raise ConfigError("settle_seconds must be zero or more")
        if not isinstance(self.max_upload_attempts, int) or self.max_upload_attempts < 1:
            raise ConfigError("max_upload_attempts must be at least 1")
        if not isinstance(self.gallery_only, bool):
            raise ConfigError("gallery_only must be true or false")
        if not isinstance(self.strict_upload_recovery, bool):
            raise ConfigError("strict_upload_recovery must be true or false")
        if self.dedupe_mode not in {"balanced", "strict"}:
            raise ConfigError("dedupe_mode must be balanced or strict")
        if not isinstance(self.auto_sync, bool):
            raise ConfigError("auto_sync must be true or false")
        if not isinstance(self.auto_wifi_only, bool):
            raise ConfigError("auto_wifi_only must be true or false")
        if not isinstance(self.auto_charging_only, bool):
            raise ConfigError("auto_charging_only must be true or false")
        if self.auto_interval_hours not in {6, 12, 24}:
            raise ConfigError("auto_interval_hours must be 6, 12 or 24")
        if self.log_level.upper() not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
            raise ConfigError("log_level must be DEBUG, INFO, WARNING, or ERROR")

    def normalized(self) -> Config:
        """Return a copy with paths expanded and list values de-duplicated."""

        result = Config(**asdict(self))
        result.apple_id = (result.apple_id or "").strip()
        result.region = result.region.strip().lower()
        result.dedupe_mode = str(result.dedupe_mode).strip().lower()
        result.mirror_dir = _expand_path(result.mirror_dir) if result.mirror_dir else ""
        result.upload_dirs = _dedupe_paths(result.upload_dirs)
        result.cookie_dir = _expand_path(result.cookie_dir) if result.cookie_dir else ""
        result.state_dir = _expand_path(result.state_dir) if result.state_dir else ""
        result.download_media_types = list(
            dict.fromkeys(str(item).lower() for item in result.download_media_types)
        )
        if isinstance(result.download_since_days, int):
            result.download_since_days = float(result.download_since_days)
        if isinstance(result.recent_days, int):
            result.recent_days = float(result.recent_days)
        if isinstance(result.media_scan_command, str):
            result.media_scan_command = shlex.split(result.media_scan_command)
        if result.media_scan_command is not None:
            result.media_scan_command = [str(part) for part in result.media_scan_command]
        if result.media_scan_command == []:
            result.media_scan_command = None
        result.log_level = result.log_level.upper()
        result.validate()
        return result

    @property
    def state_db_path(self) -> str:
        return os.path.join(self.state_dir, "state.sqlite3")

    def to_json_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["config_version"] = CONFIG_VERSION
        return data


def _dedupe_paths(values: list[str] | None) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in values or []:
        if not str(raw).strip():
            continue
        expanded = _expand_path(str(raw))
        if expanded not in seen:
            seen.add(expanded)
            result.append(expanded)
    return result


def load_config(path: str | None = None) -> Config:
    config_path = Path(path or default_config_path())
    try:
        raw = config_path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ConfigError(
            f"Config file not found: {config_path}. Run `igsync init` first."
        ) from exc
    except OSError as exc:
        raise ConfigError(f"Cannot read config {config_path}: {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in {config_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError("Config root must be a JSON object")

    defaults = Config.defaults()
    known = {item.name for item in fields(Config)}
    values: dict[str, Any] = {}
    for name in known:
        if name in data:
            values[name] = data[name]
        else:
            values[name] = getattr(defaults, name)
    # A missing key should take the platform default, but an explicit empty
    # mirror/upload list from the user must be preserved.
    for name in ("mirror_dir", "cookie_dir", "state_dir"):
        if name in data and not data[name]:
            values[name] = getattr(defaults, name)
    # 旧配置只有 download_since_days：把它迁成最近天数偏好，避免升级后
    # 界面回到默认 30 天、用户以为设置被重置。
    if "recent_days" not in data and data.get("download_since_days") is not None:
        try:
            legacy_days = float(data["download_since_days"])
        except (TypeError, ValueError):
            legacy_days = 0
        if 1 <= legacy_days <= 3650:
            values["recent_days"] = legacy_days
    try:
        config = Config(**values)
    except TypeError as exc:
        raise ConfigError(f"Unknown or invalid config field: {exc}") from exc
    return config.normalized()


def default_config_backup_path() -> str:
    """设置备份位置：共享 Download 目录，卸载重装后仍可用于恢复设置。"""

    override = os.environ.get("IGSYNC_CONFIG_BACKUP")
    if override:
        return os.path.abspath(os.path.expanduser(override))
    if is_android_like():
        return "/sdcard/Download/相镜设置备份.json"
    return os.path.join(os.path.dirname(default_config_path()), "config.backup.json")


def _config_backup_enabled() -> bool:
    return bool(os.environ.get("IGSYNC_CONFIG_BACKUP")) or is_android_like()


def backup_config(config: Config, path: str | None = None) -> Path | None:
    """把设置写到共享存储的备份文件（失败不抛异常，不阻断保存）。"""

    if path is None and not _config_backup_enabled():
        return None
    target = Path(path or default_config_backup_path())
    payload = json.dumps(config.normalized().to_json_dict(), ensure_ascii=False, indent=2) + "\n"
    try:
        atomic_write_text(target, payload)
    except Exception:  # noqa: BLE001 - 备份是尽力而为，不能影响主配置保存
        return None
    return target


def restore_config_backup(
    config_path: str | None = None, backup_path: str | None = None
) -> bool:
    """主配置缺失时从备份恢复；备份损坏则返回 False，由调用方写默认配置。"""

    backup = Path(backup_path or default_config_backup_path())
    if not backup.is_file():
        return False
    try:
        config = load_config(str(backup))
    except Exception:  # noqa: BLE001
        return False
    try:
        save_config(config, config_path or default_config_path())
    except Exception:  # noqa: BLE001
        return False
    return True


def ensure_config_file(
    config_path: str | None = None, backup_path: str | None = None
) -> str:
    """返回可用配置路径：缺失时先尝试恢复备份，再退回默认配置。"""

    path = Path(config_path or default_config_path())
    if not path.exists():
        if not restore_config_backup(str(path), backup_path):
            config = Config.defaults()
            config.validate()
            save_config(config, str(path))
    return str(path)


def save_config(config: Config, path: str | None = None) -> Path:
    config_path = Path(path or default_config_path())
    config = config.normalized()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(config.to_json_dict(), ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(config_path, payload)
    backup_config(config)
    return config_path

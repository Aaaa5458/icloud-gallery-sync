import json

import pytest

from igsync.config import Config, ConfigError, load_config, save_config


def test_save_and_load_config(tmp_path):
    path = tmp_path / "cfg.json"
    config = Config(
        apple_id="a@example.com",
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[str(tmp_path / "up1"), str(tmp_path / "up1"), str(tmp_path / "up2")],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
    )
    save_config(config, str(path))
    loaded = load_config(str(path))
    assert loaded.mirror_dir == str(tmp_path / "mirror")
    assert loaded.upload_dirs == [str(tmp_path / "up1"), str(tmp_path / "up2")]
    assert json.loads(path.read_text())["apple_id"] == "a@example.com"


def test_missing_config_gives_helpful_error(tmp_path):
    with pytest.raises(ConfigError):
        load_config(str(tmp_path / "missing.json"))


def test_invalid_region_rejected(tmp_path):
    path = tmp_path / "cfg.json"
    path.write_text(
        json.dumps(
            {
                "mirror_dir": str(tmp_path / "mirror"),
                "region": "mars",
                "state_dir": str(tmp_path / "state"),
                "cookie_dir": str(tmp_path / "cookies"),
            }
        )
    )
    with pytest.raises(ConfigError):
        load_config(str(path))


def test_atomic_write_text_sets_0600_and_replaces(tmp_path):
    """原子写入：写完后是 0600，且旧内容被完整替换。"""

    import stat

    from igsync.security import atomic_write_text

    target = tmp_path / "secret.txt"
    atomic_write_text(target, "first")
    assert target.read_text(encoding="utf-8") == "first"
    mode = stat.S_IMODE(target.stat().st_mode)
    assert mode == 0o600, oct(mode)

    atomic_write_text(target, "second-longer")
    assert target.read_text(encoding="utf-8") == "second-longer"
    # 不留 .tmp 残渣
    assert not (tmp_path / "secret.txt.tmp").exists()


def test_atomic_write_failure_keeps_old_content(tmp_path):
    """写失败时旧文件必须完好，不能半截。"""

    from igsync.security import atomic_write_text

    target = tmp_path / "secret.txt"
    atomic_write_text(target, "original")

    class Boom(str):
        pass

    # 用不可编码内容触发写失败
    with __import__("pytest").raises(TypeError):
        atomic_write_text(target, None)  # type: ignore[arg-type]

    assert target.read_text(encoding="utf-8") == "original"


def test_harden_tree_tightens_files_and_dirs(tmp_path):
    """目录 0700、文件 0600，缺路径不报错。"""

    import os
    import stat

    from igsync.security import harden_tree

    root = tmp_path / "cookies"
    (root / "sub").mkdir(parents=True)
    os.chmod(root, 0o755)
    os.chmod(root / "sub", 0o755)
    f = root / "sub" / "session.cookiejar"
    f.write_text("token")
    os.chmod(f, 0o644)

    count = harden_tree(root)
    assert count >= 3
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "sub").stat().st_mode) == 0o700
    assert stat.S_IMODE(f.stat().st_mode) == 0o600

    # 缺路径是 no-op
    assert harden_tree(tmp_path / "nope") == 0


def test_recent_days_round_trip_even_when_filter_disabled(tmp_path):
    """「最近 N 天」偏好要持久化；即使同步范围不是按天，也要保留 N。"""

    path = tmp_path / "cfg.json"
    config = Config(
        apple_id="a@example.com",
        mirror_dir=str(tmp_path / "mirror"),
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
        download_since_days=None,
        recent_days=7,
    )
    save_config(config, str(path))
    loaded = load_config(str(path))
    assert loaded.recent_days == 7.0
    assert loaded.download_since_days is None


def test_legacy_download_since_days_migrates_to_recent_days(tmp_path):
    """旧配置没有 recent_days 时，从 download_since_days 迁移，升级不丢设置。"""

    path = tmp_path / "cfg.json"
    path.write_text(
        json.dumps(
            {
                "apple_id": "a@example.com",
                "mirror_dir": str(tmp_path / "mirror"),
                "cookie_dir": str(tmp_path / "cookies"),
                "state_dir": str(tmp_path / "state"),
                "download_since_days": 14,
            }
        ),
        encoding="utf-8",
    )
    loaded = load_config(str(path))
    assert loaded.recent_days == 14.0
    assert loaded.download_since_days == 14.0


def test_recent_days_rejects_out_of_range(tmp_path):
    for value in (0, -1, 3651, "abc"):
        config = Config(recent_days=value)  # type: ignore[arg-type]
        with pytest.raises(ConfigError):
            config.validate()


def test_settings_backup_and_restore_after_upgrade(tmp_path, monkeypatch):
    """设置自动备份；配置缺失（如重装）时从备份恢复，所有设置不变。"""

    from igsync.config import ensure_config_file

    backup = tmp_path / "backup" / "settings.json"
    monkeypatch.setenv("IGSYNC_CONFIG_BACKUP", str(backup))
    path = tmp_path / "cfg.json"
    config = Config(
        apple_id="a@example.com",
        region="cn",
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[str(tmp_path / "up1")],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
        download_media_types=["image"],
        download_since_days=None,
        recent_days=7,
        min_free_bytes=1024 * 1024 * 1024,
        auto_sync=True,
        auto_wifi_only=True,
        auto_interval_hours=12,
    )
    save_config(config, str(path))
    assert backup.is_file()

    # 模拟更新/重装后应用配置缺失
    path.unlink()
    restored_path = ensure_config_file(str(path), str(backup))
    assert restored_path == str(path)
    restored = load_config(str(path))
    assert restored.apple_id == "a@example.com"
    assert restored.region == "cn"
    assert restored.recent_days == 7.0
    assert restored.download_media_types == ["image"]
    assert restored.min_free_bytes == 1024 * 1024 * 1024
    assert restored.auto_sync is True
    assert restored.auto_wifi_only is True
    assert restored.auto_interval_hours == 12


def test_dedupe_mode_defaults_validates_and_persists(tmp_path):
    from igsync.config import Config, ConfigError

    cfg = Config(
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
    )
    assert cfg.dedupe_mode == "balanced"
    cfg.dedupe_mode = "strict"
    save_config(cfg, str(tmp_path / "config.json"))
    assert load_config(str(tmp_path / "config.json")).dedupe_mode == "strict"

    bad = Config(
        mirror_dir=str(tmp_path / "mirror"),
        upload_dirs=[],
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
        dedupe_mode="loose",
    )
    with pytest.raises(ConfigError):
        bad.normalized()

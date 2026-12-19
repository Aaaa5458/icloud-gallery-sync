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

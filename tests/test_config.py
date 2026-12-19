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

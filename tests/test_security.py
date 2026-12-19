"""安全模块测试：权限收紧、原子写入、日志脱敏。"""

from __future__ import annotations

import os
import stat

import pytest

from igsync.security import (
    atomic_write_text,
    harden_tree,
    redact,
)


class TestRedact:
    def test_email_masked_like_ui(self):
        assert redact("登录 zhoufuzhong5@gmail.com 成功") == "登录 z***@gmail.com 成功"

    def test_email_short_local_part(self):
        assert redact("ab@example.com") == "a***@example.com"

    def test_key_value_pairs_keep_key(self):
        for pair in ("token=abc123def456ghi", "password: hunter2secret",
                     "dsWebAuthToken: xyz789abc", "trust_token=abcdefghijklmnop"):
            out = redact(pair)
            assert "***" in out, pair
            assert "abc123def456ghi" not in out
            assert "hunter2secret" not in out

    def test_long_hex_masked(self):
        assert redact("hash a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4") == "hash ***"

    def test_ordinary_message_untouched(self):
        # 421 文案里的「cookie」是词，不是值，不能被遮掉
        msg = "421 Missing X-APPLE-WEBAUTH-TOKEN cookie"
        assert redact(msg) == msg
        assert redact("Invalid authentication token") == "Invalid authentication token"

    def test_empty_safe(self):
        assert redact("") == ""
        assert redact(None) == ""


class TestAtomicWrite:
    def test_mode_0600_and_replace(self, tmp_path):
        target = tmp_path / "secret.txt"
        atomic_write_text(target, "first")
        assert target.read_text(encoding="utf-8") == "first"
        assert stat.S_IMODE(target.stat().st_mode) == 0o600

        atomic_write_text(target, "second-longer")
        assert target.read_text(encoding="utf-8") == "second-longer"
        assert not (tmp_path / "secret.txt.tmp").exists()

    def test_failure_keeps_old_content(self, tmp_path):
        target = tmp_path / "secret.txt"
        atomic_write_text(target, "original")
        with pytest.raises(TypeError):
            atomic_write_text(target, None)  # type: ignore[arg-type]
        assert target.read_text(encoding="utf-8") == "original"


class TestHarden:
    def test_tree_modes(self, tmp_path):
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

    def test_missing_path_noop(self, tmp_path):
        assert harden_tree(tmp_path / "nope") == 0

"""File-permission and atomic-write helpers for secret-bearing files.

Three kinds of secret live on disk and all three must stay owner-only:

* the config file (Apple ID, upload dirs) — written by ``config.save_config``;
* the SQLite state store (asset inventory, local file hashes);
* the pyicloud cookie jar (``X-APPLE-WEBAUTH-*`` session tickets).

pyicloud persists the cookie jar through ``LWPCookieJar.save`` with whatever
umask happens to be in effect, so the file can end up world-readable. This
module tightens every one of those files to 0600 and the directories holding
them to 0700, and offers an atomic write for the text files so a crash mid-
write cannot leave a truncated config behind.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

#: Owner read/write only — the mode every secret file must end up with.
SECRET_FILE_MODE = 0o600

#: Owner only — for directories that hold secrets.
SECRET_DIR_MODE = 0o700


# --- 脱敏 ------------------------------------------------------------------
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_TOKEN_RE = re.compile(
    r"((?:token|cookie|password|secret|authorization|session_token|"
    r"dsWebAuthToken|trustToken)[ \t]*[=:][ \t]*[\"']?)([^\s\"',;)]{6,})",
    re.I,
)
_LONG_HEX_RE = re.compile(r"\b[A-Fa-f0-9]{24,}\b")


def _mask_email(addr: str) -> str:
    at = addr.find("@")
    if at <= 0:
        return "***"
    return addr[0] + "***" + addr[at:]


def redact(text: str) -> str:
    """遮蔽邮箱、token/cookie/密码值、长十六进制串。

    用于日志、诊断导出与错误消息：只保留结构，不保留值。邮箱按界面同款
    ``z***@gmail.com`` 形式遮蔽，键值对只留键名。
    """

    if not text:
        return ""
    out = _EMAIL_RE.sub(lambda m: _mask_email(m.group(0)), str(text))
    out = _TOKEN_RE.sub(lambda m: m.group(1) + "***", out)
    out = _LONG_HEX_RE.sub("***", out)
    return out


def harden_file(path: str | os.PathLike[str]) -> bool:
    """Force a single file to 0600. Returns False when it cannot be set."""

    try:
        os.chmod(path, SECRET_FILE_MODE)
        return True
    except OSError:
        return False


def harden_directory(path: str | os.PathLike[str]) -> bool:
    """Force a directory to 0700. Returns False when it cannot be set."""

    try:
        os.chmod(path, SECRET_DIR_MODE)
        return True
    except OSError:
        return False


def harden_tree(root: str | os.PathLike[str]) -> int:
    """Tighten a directory tree (cookie jar, state dir). Returns count.

    Missing paths are a no-op so callers can run this unconditionally; a
    permission failure on one entry never aborts the rest.
    """

    base = Path(root)
    try:
        exists = base.exists()
    except OSError:
        return 0
    if not exists:
        return 0
    count = 0
    if base.is_file():
        return 1 if harden_file(base) else 0
    if harden_directory(base):
        count += 1
    try:
        entries = list(base.rglob("*"))
    except OSError:
        return count
    for entry in entries:
        try:
            if entry.is_file():
                if harden_file(entry):
                    count += 1
            elif entry.is_dir():
                if harden_directory(entry):
                    count += 1
        except OSError:
            continue
    return count


def atomic_write_text(
    path: str | os.PathLike[str],
    text: str,
    mode: int = SECRET_FILE_MODE,
) -> None:
    """Write ``text`` atomically: temp file + fsync + rename, mode applied.

    A crash mid-write leaves the previous file intact instead of a truncated
    one, because the rename is the only point at which the content changes.
    """

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    os.chmod(str(tmp), mode)
    os.replace(str(tmp), str(target))

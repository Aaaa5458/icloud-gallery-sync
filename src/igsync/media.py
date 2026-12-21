"""Media file naming rules.

The upload whitelist intentionally follows the still/video formats Apple Photos
accepts. Formats that are merely supported by the local gallery (for example
WebP or AVI) are left untouched instead of being uploaded as broken assets.
"""

from __future__ import annotations

import os
from pathlib import PurePath

IMAGE_EXTENSIONS = frozenset(
    {
        "jpg",
        "jpeg",
        "png",
        "gif",
        "heic",
        "heif",
        "tif",
        "tiff",
        "dng",
        "cr2",
        "cr3",
        "crw",
        "nef",
        "nrw",
        "arw",
        "srw",
        "raf",
        "rw2",
        "orf",
        "pef",
    }
)

VIDEO_EXTENSIONS = frozenset({"mov", "mp4", "m4v", "3gp"})

UPLOAD_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS

TEMP_SUFFIXES = (".tmp", ".part", ".partial", ".crdownload", ".download", ".igsync-part")

#: Windows 保留设备名：即使带扩展名也不能作为文件名。
_WINDOWS_RESERVED = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{index}" for index in range(1, 10)),
        *(f"LPT{index}" for index in range(1, 10)),
    }
)


def extension_of(path: str | os.PathLike[str]) -> str:
    return PurePath(os.fspath(path)).suffix.lower().lstrip(".")


def default_upload_media_type(path: str | os.PathLike[str]) -> str | None:
    ext = extension_of(path)
    if ext in IMAGE_EXTENSIONS:
        return "image"
    if ext in VIDEO_EXTENSIONS:
        return "video"
    return None


def upload_media_type(path: str | os.PathLike[str], extra_extensions: set[str] | None = None) -> str | None:
    """Return the media type for a file that is eligible for upload."""

    ext = extension_of(path)
    if extra_extensions is not None:
        if ext in extra_extensions:
            return "video" if ext in VIDEO_EXTENSIONS else "image"
        return None
    return default_upload_media_type(path)


def is_ignored_file(name: str) -> bool:
    """Hidden and in-progress files are never uploaded."""

    if name.startswith(".") or name.startswith("~"):
        return True
    lower = name.lower()
    return lower.endswith(TEMP_SUFFIXES) or lower in {
        "thumbs.db",
        "desktop.ini",
        ".nomedia",
    }


def sanitize_filename(name: str, fallback: str = "photo") -> str:
    """Make an iCloud filename safe for a local filesystem."""

    name = (name or "").replace("\\", "/").split("/")[-1]
    name = "".join(ch for ch in name if ch >= " " and ch not in '<>:"/\\|?*')
    name = name.strip().strip(".")
    if not name:
        name = fallback
    # Windows 保留名（CON/NUL/COM1…）加前缀，避免跨平台解压/同步失败。
    stem = name.split(".", 1)[0].rstrip(" ").upper()
    if stem in _WINDOWS_RESERVED:
        name = "_" + name
    # Keep enough room for the extension; Android FUSE paths are not unlimited.
    if len(name) > 180:
        stem, dot, ext = name.rpartition(".")
        if dot and len(ext) <= 12:
            name = stem[: 180 - len(ext) - 1] + "." + ext
        else:
            name = name[:180]
    return name


def split_name(path: str | os.PathLike[str]) -> tuple[str, str]:
    p = PurePath(os.fspath(path))
    return p.stem, p.suffix

"""Content hashing and iCloud fingerprint matching.

Apple's Photos records expose a fingerprint, but the exact encoding has varied
between endpoints. We compute the common choices (SHA-256, SHA-1 and MD5 in
hex/base64 form) and treat any equal representation as the same content. The
engine still verifies bytes after a download, so an unknown fingerprint format
only costs bandwidth; it can never create a lasting duplicate.
"""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
from pathlib import Path

CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True)
class FileHashes:
    sha256: str
    md5: str
    sha1: str

    def as_dict(self) -> dict[str, str]:
        return {"sha256": self.sha256, "md5": self.md5, "sha1": self.sha1}


class _HashingWriter:
    def __init__(self) -> None:
        self.sha256 = hashlib.sha256()
        self.md5 = hashlib.md5()  # noqa: S324 - used only for Apple fingerprint matching
        self.sha1 = hashlib.sha1()  # noqa: S324 - used only for Apple fingerprint matching

    def update(self, chunk: bytes) -> None:
        self.sha256.update(chunk)
        self.md5.update(chunk)
        self.sha1.update(chunk)

    def finish(self) -> FileHashes:
        return FileHashes(
            sha256=self.sha256.hexdigest(),
            md5=self.md5.hexdigest(),
            sha1=self.sha1.hexdigest(),
        )


def hash_file(path: str | Path, chunk_size: int = CHUNK_SIZE) -> FileHashes:
    writer = _HashingWriter()
    with open(path, "rb") as handle:
        while chunk := handle.read(chunk_size):
            writer.update(chunk)
    return writer.finish()


def hash_bytes(data: bytes) -> FileHashes:
    writer = _HashingWriter()
    writer.update(data)
    return writer.finish()


def normalize_fingerprint(value: str | None) -> str:
    """Strip wrapping and a known algorithm prefix from a remote fingerprint."""

    if value is None:
        return ""
    text = str(value).strip().strip("\"'")
    lowered = text.lower()
    for prefix in (
        "sha256:",
        "sha-256:",
        "sha256=",
        "md5:",
        "sha1:",
        "sha-1:",
        "fingerprint:",
    ):
        if lowered.startswith(prefix):
            return text[len(prefix) :].strip()
    return text


def sha256_variants(sha256: str) -> set[str]:
    """已知 sha256 十六进制串的常见表示（大小写 hex / base64）。"""

    text = str(sha256).strip().lower()
    if len(text) != 64 or any(char not in "0123456789abcdef" for char in text):
        return set()
    raw = bytes.fromhex(text)
    variants = {text, text.upper()}
    for encoder in (base64.b64encode, base64.urlsafe_b64encode):
        encoded = encoder(raw).decode("ascii")
        variants.add(encoded)
        variants.add(encoded.rstrip("="))
    return variants


def fingerprint_variants(hashes: FileHashes) -> set[str]:
    """All common string encodings of the content hashes."""

    variants: set[str] = set()
    for hex_value in (hashes.sha256, hashes.md5, hashes.sha1):
        raw = bytes.fromhex(hex_value)
        variants.add(hex_value)
        variants.add(hex_value.upper())
        for encoder in (base64.b64encode, base64.urlsafe_b64encode):
            encoded = encoder(raw).decode("ascii")
            variants.add(encoded)
            variants.add(encoded.rstrip("="))
    return variants


_HEX_FINGERPRINT_LENGTHS = frozenset({32, 40, 64})


def fingerprint_is_specific_hash(value: str | None) -> bool:
    """指纹是否是一个可解析的常见内容哈希（十六进制 md5/sha1/sha256）。

    真实 iCloud 的 ``resOriginalFingerprint`` 多为不透明串，无法换算成
    本地内容哈希。只有明确的十六进制哈希才有资格用来判定「内容不同」，
    其余指纹只能作为未知值，交给文件名+大小等保守规则兜底。
    """

    normalized = normalize_fingerprint(value)
    return (
        len(normalized) in _HEX_FINGERPRINT_LENGTHS
        and all(char in "0123456789abcdefABCDEF" for char in normalized)
    )


def fingerprint_matches(hashes: FileHashes, fingerprint: str | None) -> bool:
    normalized = normalize_fingerprint(fingerprint)
    if not normalized:
        return False
    return normalized in fingerprint_variants(hashes)

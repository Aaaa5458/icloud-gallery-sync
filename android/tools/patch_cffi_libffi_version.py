#!/usr/bin/env python3
"""Align cffi's libffi symbol-version requirements with the bundled libffi.

Why this exists
--------------
``_cffi_backend.so`` (the cffi wheel we vendor) was linked against a libffi
that exports the version tags ``LIBFFI_BASE_7.0`` / ``LIBFFI_CLOSURE_7.0``,
while the arm64 ``libffi.so`` we ship in ``jniLibs`` (Termux build) exports
``LIBFFI_BASE_8.0`` / ``LIBFFI_CLOSURE_8.0``.

The symbols themselves are identical, but the dynamic linker matches *symbol
versions* by name **and** hash. Because the required tag does not exist in the
provider, the loader reports::

    dlopen failed: cannot locate symbol "ffi_type_sint8" referenced by ...

even though ``ffi_type_sint8`` is present and globally visible.

Fix
---
Rewrite the two requirement strings in ``.dynstr`` in place (they are the same
length, so no offsets move) and recompute the matching ``vna_hash`` fields in
``.gnu.version_r`` using the standard ELF hash. Nothing else in the binary is
touched, and the versioning scheme stays intact.

Run this before every build; it is idempotent:

    python3 android/tools/patch_cffi_libffi_version.py
"""

from __future__ import annotations

import struct
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
WHEEL = (
    REPO
    / "android"
    / "app"
    / "wheels"
    / "cffi-2.1.1-1-cp312-cp312-android_24_arm64_v8a.whl"
)
TARGET = "_cffi_backend.so"

# (required tag, provided tag)
REMAP = {
    b"LIBFFI_BASE_7.0": b"LIBFFI_BASE_8.0",
    b"LIBFFI_CLOSURE_7.0": b"LIBFFI_CLOSURE_8.0",
}


def elf_hash(name: bytes) -> int:
    """Standard SysV ELF hash, as used by Verneed/Verdef entries."""

    value = 0
    for byte in name:
        value = ((value << 4) + byte) & 0xFFFFFFFF
        high = value & 0xF0000000
        if high:
            value ^= high >> 24
        value &= ~high & 0xFFFFFFFF
    return value


def _sections(blob: bytes) -> list[dict]:
    sh_off = struct.unpack_from("<Q", blob, 0x28)[0]
    sh_ent = struct.unpack_from("<H", blob, 0x3A)[0]
    sh_num = struct.unpack_from("<H", blob, 0x3C)[0]
    sh_str = struct.unpack_from("<H", blob, 0x3E)[0]

    def read(index: int) -> dict:
        at = sh_off + index * sh_ent
        return {
            "name": struct.unpack_from("<I", blob, at)[0],
            "off": struct.unpack_from("<Q", blob, at + 0x18)[0],
            "size": struct.unpack_from("<Q", blob, at + 0x20)[0],
        }

    sections = [read(i) for i in range(sh_num)]
    strtab = sections[sh_str]
    for section in sections:
        start = strtab["off"] + section["name"]
        section["nm"] = blob[start : blob.index(b"\x00", start)].decode(
            errors="replace"
        )
    return sections


def patch(blob: bytes) -> tuple[bytes, list[str]]:
    """Rewrite the libffi version requirements; returns (new, changed)."""

    sections = _sections(blob)
    version_r = next(s for s in sections if s["nm"] == ".gnu.version_r")
    dynstr = next(s for s in sections if s["nm"] == ".dynstr")

    data = bytearray(blob)
    changed: list[str] = []
    offset = version_r["off"]
    end = offset + version_r["size"]

    while offset + 16 <= end:
        count = struct.unpack_from("<H", blob, offset + 4)[0]
        aux = struct.unpack_from("<I", blob, offset + 8)[0]
        nxt = struct.unpack_from("<I", blob, offset + 12)[0]

        entry = offset + aux
        for _ in range(count):
            if entry + 16 > end:
                break
            name_off = struct.unpack_from("<I", blob, entry + 8)[0]
            start = dynstr["off"] + name_off
            stop = blob.index(b"\x00", start)
            current = bytes(blob[start:stop])
            replacement = REMAP.get(current)
            if replacement is not None:
                if len(replacement) != len(current):
                    raise SystemExit(
                        f"length mismatch: {current!r} -> {replacement!r}"
                    )
                # Same length, so only the bytes and the hash change.
                data[start : start + len(current)] = replacement
                struct.pack_into(
                    "<I", data, entry, elf_hash(replacement)
                )
                changed.append(
                    f"{current.decode()} -> {replacement.decode()} "
                    f"(hash {elf_hash(current):#010x} -> {elf_hash(replacement):#010x})"
                )
            nxt_entry = struct.unpack_from("<I", blob, entry + 12)[0]
            if not nxt_entry:
                break
            entry += nxt_entry

        if not nxt:
            break
        offset += nxt

    return bytes(data), changed


def requirements() -> list[str]:
    """Names this build still requires but the bundled libffi does not offer."""

    apk_root = REPO / "android" / "app" / "build" / "outputs" / "apk" / "release"
    apk = next(apk_root.glob("*.apk"), None)
    if apk is None:
        return []
    with zipfile.ZipFile(apk) as handle:
        try:
            provider = handle.read("lib/arm64-v8a/libffi.so")
        except KeyError:
            return []
    sections = _sections(provider)
    version_d = next(s for s in sections if s["nm"] == ".gnu.version_d")
    dynstr = next(s for s in sections if s["nm"] == ".dynstr")
    offered = set()
    offset = version_d["off"]
    end = offset + version_d["size"]
    while offset + 20 <= end:
        aux = struct.unpack_from("<I", provider, offset + 12)[0]
        nxt = struct.unpack_from("<I", provider, offset + 16)[0]
        start = dynstr["off"] + struct.unpack_from(
            "<I", provider, offset + aux
        )[0]
        offered.add(provider[start : provider.index(b"\x00", start)].decode())
        if not nxt:
            break
        offset += nxt
    return sorted(
        name for name in offered if name.startswith("LIBFFI")
    )


def main() -> int:
    if not WHEEL.exists():
        print(f"wheel not found: {WHEEL}", file=sys.stderr)
        return 1

    with zipfile.ZipFile(WHEEL) as handle:
        infos = handle.infolist()
        members = {info.filename: handle.read(info.filename) for info in infos}

    blob = members.get(TARGET)
    if blob is None:
        print(f"{TARGET} not in wheel", file=sys.stderr)
        return 1

    patched, changed = patch(blob)
    if not changed:
        print("already aligned; nothing to do")
        return 0

    members[TARGET] = patched
    with zipfile.ZipFile(WHEEL, "w", zipfile.ZIP_DEFLATED) as handle:
        for info in infos:
            handle.writestr(info, members[info.filename])

    print(f"patched {WHEEL.name}:")
    for line in changed:
        print(f"  {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

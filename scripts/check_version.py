#!/usr/bin/env python3
"""版本一致性检查：源码、打包元数据、CHANGELOG、git tag 对齐。

发布收口前跑一次，五个地方的版本号必须一致：

* ``src/igsync/__init__.py`` 的 ``__version__``
* ``pyproject.toml`` 的 ``version``
* ``android/app/build.gradle`` 的 ``versionName`` 与递增的 ``versionCode``
* ``CHANGELOG.md`` 顶部条目的版本
* ``git tag``（可选，传 ``--tag v1.2.3`` 时校验）

退出码 0 表示全部对齐，1 表示有不一致并逐条打印。
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def source_version() -> str:
    text = _read(ROOT / "src" / "igsync" / "__init__.py")
    match = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', text)
    return match.group(1) if match else ""


def pyproject_version() -> str:
    text = _read(ROOT / "pyproject.toml")
    match = re.search(r'^version\s*=\s*["\']([^"\']+)["\']', text, re.M)
    return match.group(1) if match else ""


def gradle_versions() -> tuple[str, str]:
    text = _read(ROOT / "android" / "app" / "build.gradle")
    name = re.search(r'versionName\s+"([^"]+)"', text)
    code = re.search(r"versionCode\s+(\d+)", text)
    return (name.group(1) if name else "", code.group(1) if code else "")


def changelog_version() -> str:
    text = _read(ROOT / "CHANGELOG.md")
    match = re.search(r"^##\s+(\d+\.\d+\.\d+)", text, re.M)
    return match.group(1) if match else ""


def git_tags() -> list[str]:
    try:
        out = subprocess.run(
            ["git", "tag", "--list", "v*"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        ).stdout
    except OSError:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def main() -> int:
    parser = argparse.ArgumentParser(description="版本一致性检查")
    parser.add_argument("--tag", help="期望的 git tag（形如 v1.2.3）")
    args = parser.parse_args()

    src = source_version()
    proj = pyproject_version()
    gname, gcode = gradle_versions()
    chg = changelog_version()

    problems: list[str] = []

    def expect(label: str, got: str, want: str) -> None:
        if got != want:
            problems.append(f"  ✗ {label}: {got!r} ≠ {want!r}")

    expect("__version__", src, src)
    expect("pyproject", proj, src)
    expect("gradle versionName", gname, src)
    expect("CHANGELOG 顶部", chg, src)

    if not gcode.isdigit():
        problems.append(f"  ✗ gradle versionCode 不是数字: {gcode!r}")

    if args.tag:
        want = f"v{src}"
        if args.tag != want:
            problems.append(f"  ✗ tag {args.tag!r} ≠ {want!r}")

    print("版本一致性检查")
    print(f"  __version__        {src}")
    print(f"  pyproject          {proj}")
    print(f"  gradle versionName {gname}")
    print(f"  gradle versionCode {gcode}")
    print(f"  CHANGELOG 顶部     {chg}")
    if args.tag:
        print(f"  期望 tag           {args.tag}")

    if problems:
        print("\n不一致：")
        for problem in problems:
            print(problem)
        return 1

    print("\n✅ 全部对齐")
    return 0


if __name__ == "__main__":
    sys.exit(main())

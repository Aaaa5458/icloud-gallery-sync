"""Best-effort Android gallery refresh after files land in shared storage.

Files written from Termux do not always trigger Android's media scanner.
On Termux the official ``termux-media-scan`` helper works; on a plain Android
shell the legacy broadcast still works on many devices. In the Android app
this is replaced by the system MediaScannerConnection. Failures here are
non-fatal: the files are already on disk and a gallery app refresh may pick
them up later.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

from .config import Config

logger = logging.getLogger(__name__)


class MediaScanner:
    def __init__(self, config: Config, *, log: logging.Logger | None = None) -> None:
        self.config = config
        self.log = log or logger
        self._warned = False

    def __call__(self, paths: list[Path]) -> None:
        self.scan(paths)

    def scan(self, paths: list[Path]) -> None:
        if not self.config.android_media_scan or not paths:
            return
        files = [str(path) for path in paths]
        if self.config.media_scan_command:
            self._custom_scan(self.config.media_scan_command, files)
            return
        if sys.platform.startswith("linux"):
            termux = shutil.which("termux-media-scan")
            if termux:
                for filename in files:
                    self._run([termux, "-v", filename], description="termux-media-scan")
                return
            am = shutil.which("am") or ("/system/bin/am" if Path("/system/bin/am").exists() else None)
            if am:
                for filename in files:
                    uri = "file://" + quote(filename)
                    self._run(
                        [
                            am,
                            "broadcast",
                            "-a",
                            "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
                            "-d",
                            uri,
                        ],
                        description="Android media scan",
                    )
                return
        self.log.debug("No Android media scanner available; leaving gallery refresh to the OS")

    def _custom_scan(self, command: list[str], files: list[str]) -> None:
        if "{file}" in command:
            for filename in files:
                argv = [part.replace("{file}", filename) for part in command]
                self._run(argv, description="custom media scan")
            return
        argv: list[str] = []
        replaced = False
        for part in command:
            if part == "{files}":
                argv.extend(files)
                replaced = True
            else:
                argv.append(part)
        if not replaced:
            argv.extend(files)
        self._run(argv, description="custom media scan")

    def _run(self, argv: list[str], *, description: str) -> None:
        try:
            completed = subprocess.run(
                argv,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=120,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            if not self._warned:
                self.log.warning("%s could not run: %s", description, error)
                self._warned = True
            return
        if completed.returncode != 0 and not self._warned:
            self.log.warning(
                "%s exited with %s: %s",
                description,
                completed.returncode,
                (completed.stderr or "").strip()[:300],
            )
            self._warned = True

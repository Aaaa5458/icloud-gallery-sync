from __future__ import annotations

import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from igsync.config import Config
from igsync.engine import Engine
from igsync.state import State


class MutableClock:
    def __init__(self, value: float | None = None) -> None:
        self.value = time.time() if value is None else value

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


@contextmanager
def make_harness(
    tmp_path: Path,
    backend,
    *,
    clock=None,
    settle_seconds: float = 0.0,
    folder_structure: str = "none",
    max_upload_attempts: int = 5,
    download_media_types: list[str] | None = None,
    download_since_days: float | None = None,
    min_free_bytes: int = 512 * 1024 * 1024,
    media_scanner=None,
    progress=None,
    gallery_only: bool = False,
    strict_upload_recovery: bool = False,
    dedupe_mode: str = "balanced",
):
    upload = tmp_path / "uploads"
    upload.mkdir(parents=True, exist_ok=True)
    mirror = tmp_path / "mirror"
    config = Config(
        apple_id="test@example.com",
        region="global",
        mirror_dir=str(mirror),
        upload_dirs=[str(upload)],
        gallery_only=gallery_only,
        cookie_dir=str(tmp_path / "cookies"),
        state_dir=str(tmp_path / "state"),
        poll_local_seconds=1.0,
        poll_remote_seconds=1.0,
        settle_seconds=settle_seconds,
        folder_structure=folder_structure,
        max_upload_attempts=max_upload_attempts,
        strict_upload_recovery=strict_upload_recovery,
        dedupe_mode=dedupe_mode,
        download_media_types=download_media_types or ["image", "video"],
        download_since_days=download_since_days,
        min_free_bytes=min_free_bytes,
    )
    config.validate()
    state = State(config.state_db_path)
    engine = Engine(
        config,
        state,
        backend,
        clock=clock or time.time,
        media_scanner=media_scanner,
        progress=progress,
    )
    try:
        yield SimpleNamespace(
            config=config,
            state=state,
            engine=engine,
            backend=backend,
            upload=upload,
            mirror=mirror,
        )
    finally:
        state.close()


def write_file(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path

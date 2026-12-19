from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from igsync.errors import BackendError
from igsync.media import default_upload_media_type
from igsync.models import ChangeBatch, RemoteAsset, RemoteResource, UploadResult


@dataclass
class _Event:
    rev: int
    changed: list[str]
    deleted: list[str]
    masters: list[str]


class FakeBackend:
    """In-memory iCloud Photos fake with content-addressed upload dedupe."""

    def __init__(self, now_fn=None):
        self.assets: dict[str, RemoteAsset] = {}
        self.contents: dict[tuple[str, str], bytes] = {}
        self.present: set[str] = set()
        self.events: list[_Event] = []
        self.rev = 0
        self.next_id = 1
        self.download_calls: list[tuple[str, str]] = []
        self.upload_calls: list[str] = []
        self.fail_uploads = 0
        self.upload_creates_then_fails = 0
        self.fail_downloads: set[tuple[str, str]] = set()
        self.upload_fingerprint_mode = "sha256"
        self.get_asset_calls = 0
        self.recent_calls = 0
        self.now_fn = now_fn or (lambda: datetime.now(timezone.utc))

    def _fingerprint(self, data: bytes, mode: str) -> str | None:
        digest = hashlib.sha256(data).hexdigest()
        if mode == "sha256":
            return digest
        if mode == "sha256-base64":
            return base64.b64encode(bytes.fromhex(digest)).decode("ascii")
        if mode == "opaque":
            return f"opaque-{digest[:16]}"
        if mode == "none":
            return None
        raise ValueError(mode)

    def _new_asset(self, data: bytes, filename: str, *, live_video: bytes | None, mode: str) -> RemoteAsset:
        number = self.next_id
        self.next_id += 1
        asset_id = f"CPLAsset-fake-{number}"
        master_id = f"CPLMaster-fake-{number}"
        media_type = default_upload_media_type(filename) or "image"
        resources = {
            "primary": RemoteResource(
                role="primary",
                key="original",
                filename=filename,
                size=len(data),
                fingerprint=self._fingerprint(data, mode),
                media_type=media_type,
            )
        }
        self.contents[(asset_id, "original")] = data
        if live_video is not None:
            stem = Path(filename).stem
            resources["video"] = RemoteResource(
                role="video",
                key="original_video",
                filename=f"{stem}.MOV",
                size=len(live_video),
                fingerprint=self._fingerprint(live_video, mode),
                media_type="video",
            )
            self.contents[(asset_id, "original_video")] = live_video
        now = self.now_fn()
        asset = RemoteAsset(
            asset_id=asset_id,
            master_id=master_id,
            filename=filename,
            media_type=media_type,
            is_live_photo=live_video is not None,
            size=len(data),
            asset_date=now,
            added_date=now,
            fingerprint=resources["primary"].fingerprint,
            resources=resources,
        )
        self.assets[asset_id] = asset
        self.present.add(asset_id)
        return asset

    def _emit_changed(self, asset: RemoteAsset) -> None:
        self.rev += 1
        self.events.append(
            _Event(
                rev=self.rev,
                changed=[asset.asset_id],
                deleted=[],
                masters=[asset.master_id or ""],
            )
        )

    def add_remote(
        self,
        data: bytes,
        filename: str = "IMG_0001.JPG",
        *,
        live_video: bytes | None = None,
        fingerprint_mode: str = "sha256",
        asset_date: datetime | None = None,
        added_date: datetime | None = None,
    ) -> RemoteAsset:
        asset = self._new_asset(
            data, filename, live_video=live_video, mode=fingerprint_mode
        )
        if asset_date is not None:
            asset.asset_date = asset_date
        if added_date is not None:
            asset.added_date = added_date
        self._emit_changed(asset)
        return asset

    def delete_remote(self, asset_id: str) -> None:
        if asset_id not in self.assets:
            raise KeyError(asset_id)
        self.present.discard(asset_id)
        asset = self.assets[asset_id]
        self.rev += 1
        self.events.append(
            _Event(
                rev=self.rev,
                changed=[],
                deleted=[asset.asset_id, asset.master_id or ""],
                masters=[],
            )
        )

    # ---- CloudBackend interface -----------------------------------------
    def current_cursor(self) -> str | None:
        return str(self.rev)

    def list_assets(self):
        for asset_id in sorted(self.present):
            yield self.assets[asset_id]

    def list_recent(self, limit: int | None = None):
        self.recent_calls += 1
        def when(asset):
            value = asset.added_date or asset.asset_date
            return value.timestamp() if value is not None else 0.0

        ordered = sorted((self.assets[aid] for aid in self.present), key=when, reverse=True)
        yield from ordered[:limit] if limit is not None else ordered

    def get_asset(self, asset_id: str) -> RemoteAsset | None:
        self.get_asset_calls += 1
        if asset_id not in self.present:
            return None
        return self.assets[asset_id]

    def changes(self, cursor: str | None) -> ChangeBatch:
        since = int(cursor or 0)
        changed: list[str] = []
        deleted: list[str] = []
        masters: list[str] = []
        for event in self.events:
            if event.rev <= since:
                continue
            changed.extend(event.changed)
            deleted.extend(event.deleted)
            masters.extend(event.masters)
        return ChangeBatch(
            changed_assets=changed,
            deleted_records=[name for name in deleted if name],
            master_changes=[name for name in masters if name],
            cursor=str(self.rev),
        )

    def download(self, asset_id: str, resource_key: str, destination: Path) -> None:
        self.download_calls.append((asset_id, resource_key))
        if (asset_id, resource_key) in self.fail_downloads:
            raise BackendError("simulated download failure")
        if asset_id not in self.present:
            raise BackendError("asset is gone")
        data = self.contents.get((asset_id, resource_key))
        if data is None:
            raise BackendError("no such resource")
        destination.write_bytes(data)

    def upload(self, path: str) -> UploadResult:
        if self.fail_uploads:
            self.fail_uploads -= 1
            raise BackendError("simulated upload failure")
        self.upload_calls.append(path)
        data = Path(path).read_bytes()
        for asset_id in sorted(self.present):
            if self.contents.get((asset_id, "original")) == data:
                asset = self.assets[asset_id]
                return UploadResult(
                    asset_id=asset_id,
                    master_id=asset.master_id,
                    is_duplicate=True,
                    asset=asset,
                )
        asset = self._new_asset(
            data,
            Path(path).name,
            live_video=None,
            mode=self.upload_fingerprint_mode,
        )
        self._emit_changed(asset)
        if self.upload_creates_then_fails:
            self.upload_creates_then_fails -= 1
            raise BackendError("simulated server accepted upload then failed")
        return UploadResult(
            asset_id=asset.asset_id,
            master_id=asset.master_id,
            asset=asset,
        )

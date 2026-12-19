"""Small, backend-independent data models."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class RemoteResource:
    """One file that makes up a remote asset.

    ``role`` is stable across iCloud API changes and is what the sync state
    links to: ``primary`` for the still/video and ``video`` for the motion part
    of a Live Photo. ``key`` is the backend resource key (``original``,
    ``medium``, ``original_video``, ...).
    """

    role: str
    key: str
    filename: str
    size: int | None = None
    fingerprint: str | None = None
    media_type: str = "image"


@dataclass
class RemoteAsset:
    asset_id: str
    master_id: str | None = None
    filename: str = ""
    media_type: str = "image"
    is_live_photo: bool = False
    size: int | None = None
    asset_date: datetime | None = None
    added_date: datetime | None = None
    fingerprint: str | None = None
    resources: dict[str, RemoteResource] = field(default_factory=dict)
    present: bool = True


@dataclass
class UploadResult:
    """Result of uploading one local file."""

    asset_id: str | None
    master_id: str | None = None
    is_duplicate: bool = False
    asset: RemoteAsset | None = None


@dataclass
class ChangeBatch:
    """Changes returned by the backend since a CloudKit sync token."""

    changed_assets: list[str] = field(default_factory=list)
    deleted_records: list[str] = field(default_factory=list)
    master_changes: list[str] = field(default_factory=list)
    cursor: str | None = None

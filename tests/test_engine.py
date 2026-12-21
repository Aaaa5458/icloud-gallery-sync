from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from conftest import MutableClock, make_harness, write_file
from fake_backend import FakeBackend


def test_remote_download_is_idempotent(tmp_path):
    backend = FakeBackend()
    backend.add_remote(b"first-photo", "IMG_0001.JPG")
    with make_harness(tmp_path, backend) as h:
        first = h.engine.sync_once()
        assert first.downloaded == 1
        assert (h.mirror / "IMG_0001.JPG").read_bytes() == b"first-photo"
        assert h.state.counts()["remote_present"] == 1
        assert h.state.counts()["local_synced"] == 1
        assert h.state.counts()["links"] == 1

        second = h.engine.sync_once()
        assert second.downloaded == 0
        assert second.uploaded == 0
        assert len(backend.download_calls) == 1
        assert backend.upload_calls == []


def test_local_upload_and_echo_do_not_duplicate(tmp_path):
    backend = FakeBackend()
    with make_harness(tmp_path, backend) as h:
        write_file(h.upload / "A.JPG", b"local-photo")
        first = h.engine.sync_once()
        assert first.uploaded == 1
        assert len(backend.present) == 1
        assert len(h.state.links_for_asset(next(iter(backend.present)))) == 1

        second = h.engine.sync_once()
        assert second.uploaded == 0
        assert second.downloaded == 0
        assert backend.download_calls == []
        assert not list(h.mirror.glob("*.JPG"))

        third = h.engine.sync_once()
        assert third.uploaded == 0
        assert third.downloaded == 0
        assert len(backend.upload_calls) == 1


@pytest.mark.parametrize("mode", ["sha256", "sha256-base64", "opaque"])
def test_existing_content_on_both_sides_is_not_duplicated(tmp_path, mode):
    backend = FakeBackend()
    data = b"same-photo-bytes"
    backend.add_remote(data, "IMG_0002.JPG", fingerprint_mode=mode)
    with make_harness(tmp_path, backend) as h:
        local = write_file(h.upload / "Same.JPG", data)
        stats = h.engine.sync_once()
        assert stats.uploaded == 0
        assert stats.downloaded == 0
        assert backend.upload_calls == []
        assert not (h.mirror / "IMG_0002.JPG").exists()
        assert local.exists()
        assert h.state.counts()["local_synced"] == 1
        assert h.state.counts()["links"] == 1
        if mode == "opaque":
            # We had to fetch the bytes to learn they were already present.
            assert backend.download_calls
        else:
            assert backend.download_calls == []


def test_live_photo_downloads_both_resources(tmp_path):
    backend = FakeBackend()
    backend.add_remote(b"still", "IMG_0003.HEIC", live_video=b"motion")
    with make_harness(tmp_path, backend) as h:
        stats = h.engine.sync_once()
        assert stats.downloaded == 2
        assert (h.mirror / "IMG_0003.HEIC").read_bytes() == b"still"
        assert (h.mirror / "IMG_0003.MOV").read_bytes() == b"motion"
        assert h.state.counts()["remote_resources"] == 2
        assert h.state.counts()["links"] == 2
        second = h.engine.sync_once()
        assert second.downloaded == 0
        assert len(backend.download_calls) == 2


def test_remote_delete_does_not_delete_local_or_resurrect(tmp_path):
    backend = FakeBackend()
    asset = backend.add_remote(b"to-delete", "IMG_0004.JPG")
    with make_harness(tmp_path, backend) as h:
        h.engine.sync_once()
        local_copy = h.mirror / "IMG_0004.JPG"
        assert local_copy.exists()
        backend.delete_remote(asset.asset_id)
        stats = h.engine.sync_once()
        assert stats.remote_deleted >= 1
        assert local_copy.exists()
        assert h.state.counts()["remote_missing"] == 1
        third = h.engine.sync_once()
        assert third.uploaded == 0
        assert len(backend.upload_calls) == 0
        assert local_copy.exists()


def test_local_delete_after_upload_does_not_redownload(tmp_path):
    backend = FakeBackend()
    with make_harness(tmp_path, backend) as h:
        local = write_file(h.upload / "B.JPG", b"camera-roll")
        h.engine.sync_once()
        local.unlink()
        h.engine.sync_once()
        assert not local.exists()
        assert not (h.mirror / "B.JPG").exists()
        assert h.state.counts()["local_missing"] == 1
        h.engine.sync_once()
        assert not list(h.mirror.glob("*.JPG"))
        assert len(backend.upload_calls) == 1


def test_changed_local_file_uploads_new_version(tmp_path):
    backend = FakeBackend()
    with make_harness(tmp_path, backend) as h:
        local = write_file(h.upload / "C.JPG", b"version-one")
        h.engine.sync_once()
        write_file(local, b"version-two-longer")
        now_ns = time.time_ns()
        os.utime(local, ns=(now_ns, now_ns))
        h.engine.sync_once()
        h.engine.sync_once()
        assert len(backend.present) == 2
        assert backend.download_calls == []
        assert h.state.counts()["local_synced"] == 1


def test_filename_collision_creates_unique_file(tmp_path):
    backend = FakeBackend()
    backend.add_remote(b"one", "SAME.JPG")
    backend.add_remote(b"two", "SAME.JPG")
    with make_harness(tmp_path, backend) as h:
        stats = h.engine.sync_once()
        assert stats.downloaded == 2
        names = sorted(path.name for path in h.mirror.glob("SAME*.JPG"))
        assert names == ["SAME (2).JPG", "SAME.JPG"]
        assert {path.read_bytes() for path in h.mirror.glob("SAME*.JPG")} == {b"one", b"two"}


def test_two_identical_local_files_upload_once(tmp_path):
    backend = FakeBackend()
    with make_harness(tmp_path, backend) as h:
        write_file(h.upload / "one.JPG", b"identical")
        write_file(h.upload / "two.JPG", b"identical")
        stats = h.engine.sync_once()
        assert stats.uploaded == 1
        assert stats.matched == 1
        assert len(backend.present) == 1
        assert len(backend.upload_calls) == 1
        assert h.state.counts()["local_synced"] == 2


def test_upload_failure_is_retried_after_backoff(tmp_path):
    backend = FakeBackend()
    backend.fail_uploads = 1
    clock = MutableClock()
    with make_harness(tmp_path, backend, clock=clock, max_upload_attempts=3) as h:
        write_file(h.upload / "D.JPG", b"retry-me")
        clock.advance(1)
        first = h.engine.sync_once()
        assert first.errors == 1
        assert first.uploaded == 0
        assert not backend.present
        assert h.state.list_present_local()[0].upload_attempts == 1
        clock.advance(31)
        second = h.engine.sync_once()
        assert second.uploaded == 1
        assert len(backend.present) == 1


def test_download_failure_is_retried(tmp_path):
    backend = FakeBackend()
    asset = backend.add_remote(b"later", "E.JPG")
    backend.fail_downloads.add((asset.asset_id, "original"))
    with make_harness(tmp_path, backend) as h:
        first = h.engine.sync_once()
        assert first.errors == 1
        assert not (h.mirror / "E.JPG").exists()
        backend.fail_downloads.clear()
        second = h.engine.sync_once()
        assert second.downloaded == 1
        assert (h.mirror / "E.JPG").read_bytes() == b"later"


def test_year_month_folder_and_media_scanner(tmp_path):
    backend = FakeBackend()
    backend.add_remote(
        b"dated",
        "F.JPG",
        asset_date=datetime(2024, 5, 6, tzinfo=timezone.utc),
    )
    scanned: list[Path] = []
    with make_harness(
        tmp_path,
        backend,
        folder_structure="year_month",
        media_scanner=lambda paths: scanned.extend(paths),
    ) as h:
        stats = h.engine.sync_once()
        target = h.mirror / "2024" / "05" / "F.JPG"
        assert stats.downloaded == 1
        assert target.read_bytes() == b"dated"
        assert scanned == [target]


def test_scan_skips_hidden_tmp_and_unsupported_files(tmp_path):
    backend = FakeBackend()
    with make_harness(tmp_path, backend) as h:
        write_file(h.upload / ".hidden.jpg", b"x")
        write_file(h.upload / "photo.tmp", b"x")
        write_file(h.upload / "notes.txt", b"x")
        write_file(h.upload / "image.webp", b"x")
        write_file(h.upload / "ok.jpg", b"ok")
        stats = h.engine.sync_once()
        assert stats.uploaded == 1
        assert stats.scanned_local == 1
        assert [path.name for path in h.upload.iterdir() if path.is_file()] != []


def test_settle_seconds_delays_new_file(tmp_path):
    backend = FakeBackend()
    clock = MutableClock()
    with make_harness(tmp_path, backend, clock=clock, settle_seconds=60) as h:
        local = write_file(h.upload / "new.jpg", b"new")
        now_ns = int(clock.value * 1_000_000_000)
        os.utime(local, ns=(now_ns, now_ns))
        first = h.engine.sync_once()
        assert first.uploaded == 0
        clock.advance(61)
        second = h.engine.sync_once()
        assert second.uploaded == 1
        assert len(backend.present) == 1


def test_plan_reports_pending_work_without_transfer(tmp_path):
    backend = FakeBackend()
    backend.add_remote(b"shared-bytes", "shared.JPG")
    backend.add_remote(b"remote-only", "remote.JPG")
    with make_harness(tmp_path, backend) as h:
        write_file(h.upload / "local-shared.JPG", b"shared-bytes")
        write_file(h.upload / "local-only.JPG", b"local-only")
        plan = h.engine.plan_once()
        assert plan.remote_downloads == 1
        assert plan.local_uploads == 1
        assert plan.already_local == 1
        assert plan.already_remote == 1
        assert backend.download_calls == []
        assert backend.upload_calls == []
        assert not any(h.mirror.rglob("*"))
        assert h.state.counts()["links"] == 0

        stats = h.engine.sync_once()
        assert stats.uploaded == 1
        assert stats.downloaded == 1
        assert (h.mirror / "remote.JPG").read_bytes() == b"remote-only"
        assert len(backend.present) == 3


def test_download_filters_by_media_type_and_age(tmp_path):
    backend = FakeBackend()
    now = datetime.now(timezone.utc)
    backend.add_remote(
        b"recent-image", "recent.JPG", added_date=now, asset_date=now
    )
    backend.add_remote(
        b"recent-video", "recent.MP4", added_date=now, asset_date=now
    )
    backend.add_remote(
        b"old-image", "old.JPG",
        added_date=now.replace(year=2020),
        asset_date=now.replace(year=2020),
    )
    backend.add_remote(
        b"old-video", "old.MP4",
        added_date=now.replace(year=2020),
        asset_date=now.replace(year=2020),
    )
    with make_harness(
        tmp_path,
        backend,
        download_media_types=["image"],
        download_since_days=30,
    ) as h:
        stats = h.engine.sync_once()
        assert stats.downloaded == 1
        assert (h.mirror / "recent.JPG").read_bytes() == b"recent-image"
        assert not list(h.mirror.glob("*.MP4"))
        assert not (h.mirror / "old.JPG").exists()


def test_capacity_guard_skips_downloads_but_still_uploads(tmp_path):
    backend = FakeBackend()
    backend.add_remote(b"cloud-only", "cloud.JPG")
    with make_harness(tmp_path, backend, min_free_bytes=10**30) as h:
        write_file(h.upload / "local.JPG", b"local-only")
        stats = h.engine.sync_once()
        assert stats.downloaded == 0
        assert stats.deferred_downloads >= 1
        assert stats.uploaded == 1
        assert not (h.mirror / "cloud.JPG").exists()
        assert len(backend.present) == 2


def test_plan_reports_download_filters(tmp_path):
    backend = FakeBackend()
    now = datetime.now(timezone.utc)
    backend.add_remote(b"kept", "kept.JPG", added_date=now, asset_date=now)
    backend.add_remote(
        b"dropped", "dropped.MP4", added_date=now, asset_date=now
    )
    with make_harness(
        tmp_path, backend, download_media_types=["image"], download_since_days=30
    ) as h:
        plan = h.engine.plan_once()
        assert plan.remote_downloads == 1
        assert plan.filtered_out == 1


def test_incremental_refresh_uses_recent_listing(tmp_path):
    backend = FakeBackend()
    with make_harness(tmp_path, backend) as h:
        h.engine.sync_once()
        backend.add_remote(b"new-photo", "new.JPG")
        before = backend.get_asset_calls
        stats = h.engine.sync_once()
        assert stats.downloaded == 1
        assert backend.recent_calls >= 1
        assert backend.get_asset_calls == before


def test_ambiguous_upload_is_recovered_without_reupload(tmp_path):
    backend = FakeBackend()
    backend.upload_creates_then_fails = 1
    backend.upload_fingerprint_mode = "opaque"
    with make_harness(tmp_path, backend, download_media_types=[]) as h:
        local = write_file(h.upload / "amb.JPG", b"ambiguous-bytes")
        first = h.engine.sync_once()
        assert first.errors == 1
        assert len(backend.present) == 1
        assert backend.upload_calls == [str(local)]
        assert h.state.counts()["links"] == 0

        second = h.engine.sync_once()
        assert second.uploaded == 0
        assert backend.upload_calls == [str(local)]
        assert len(backend.present) == 1
        assert h.state.counts()["links"] == 1
        assert h.state.counts()["local_synced"] == 1


def test_upload_skips_photo_already_in_icloud_by_name_and_size(tmp_path):
    backend = FakeBackend()
    old = datetime.now(timezone.utc) - timedelta(days=30)
    data = b"existing-photo-bytes"
    backend.add_remote(
        data,
        "IMG_9001.JPG",
        fingerprint_mode="opaque",
        asset_date=old,
        added_date=old,
    )
    with make_harness(tmp_path, backend, download_since_days=1) as h:
        local = write_file(h.upload / "IMG_9001.JPG", data)
        stats = h.engine.sync_once()
        assert stats.uploaded == 0
        assert stats.matched == 1
        assert backend.upload_calls == []
        assert backend.download_calls == []
        assert len(backend.present) == 1
        assert h.state.counts()["local_synced"] == 1
        assert h.state.counts()["links"] == 1
        row = h.state.get_local_by_path(str(local))
        assert row is not None
        link = h.state.links_for_local(row.id)[0]
        assert link.relation == "matched"


def test_upload_not_skipped_when_hash_fingerprint_differs(tmp_path):
    backend = FakeBackend()
    old = datetime.now(timezone.utc) - timedelta(days=30)
    backend.add_remote(
        b"AAAA",
        "IMG_9002.JPG",
        fingerprint_mode="sha256",
        asset_date=old,
        added_date=old,
    )
    with make_harness(tmp_path, backend, download_since_days=1) as h:
        write_file(h.upload / "IMG_9002.JPG", b"BBBB")
        stats = h.engine.sync_once()
        assert stats.uploaded == 1
        assert backend.upload_calls
        assert len(backend.present) == 2


def test_upload_matches_name_and_size_case_insensitively_for_live_video(tmp_path):
    backend = FakeBackend()
    old = datetime.now(timezone.utc) - timedelta(days=30)
    backend.add_remote(
        b"still-bytes",
        "IMG_9003.HEIC",
        live_video=b"motion-bytes",
        fingerprint_mode="opaque",
        asset_date=old,
        added_date=old,
    )
    with make_harness(tmp_path, backend, download_since_days=1) as h:
        write_file(h.upload / "img_9003.mov", b"motion-bytes")
        plan = h.engine.plan_once()
        assert plan.local_uploads == 0
        assert plan.already_remote == 1
        stats = h.engine.sync_once()
        assert stats.uploaded == 0
        assert stats.matched == 1
        assert backend.upload_calls == []
        assert h.state.counts()["links"] == 1


def test_upload_skips_name_size_match_when_linked_content_differs(tmp_path):
    backend = FakeBackend()
    backend.upload_fingerprint_mode = "opaque"
    with make_harness(tmp_path, backend) as h:
        write_file(h.upload / "IMG_7000.JPG", b"AAAA")
        first = h.engine.sync_once()
        assert first.uploaded == 1
        assert len(backend.present) == 1

        # Same name and size as the uploaded asset, but different content.
        write_file(h.upload / "sub" / "IMG_7000.JPG", b"BBBB")
        second = h.engine.sync_once()
        assert second.uploaded == 1
        assert len(backend.upload_calls) == 2
        assert len(backend.present) == 2


def test_gallery_only_uploads_only_media_in_gallery_manifest(tmp_path):
    backend = FakeBackend()
    with make_harness(tmp_path, backend, gallery_only=True) as h:
        good = write_file(h.upload / "Camera" / "IMG_1.JPG", b"gallery-photo")
        junk = write_file(h.upload / "Pictures" / "cache" / "icon.png", b"junk-asset")
        manifest = tmp_path / "state" / "gallery_media.txt"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(str(good) + "\n", encoding="utf-8")

        stats = h.engine.sync_once()
        assert stats.uploaded == 1
        assert backend.upload_calls == [str(good)]
        assert h.state.get_local_by_path(str(junk)) is None

        # 相册清单变空后，之前扫进来的文件不再属于上传来源
        manifest.write_text("", encoding="utf-8")
        again = h.engine.sync_once()
        assert again.uploaded == 0
        row = h.state.get_local_by_path(str(good))
        assert row is not None and row.state == "missing"


def test_gallery_only_calls_refresh_hook_before_scan(tmp_path):
    backend = FakeBackend()
    calls = []
    manifest = tmp_path / "state" / "gallery_media.txt"

    def refresh():
        calls.append(1)
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("", encoding="utf-8")

    with make_harness(tmp_path, backend, gallery_only=True) as h:
        h.engine._gallery_refresh = refresh
        h.engine.scan_local()
    assert calls == [1]


def test_gallery_only_without_manifest_skips_upload_scan(tmp_path):
    backend = FakeBackend()
    with make_harness(tmp_path, backend, gallery_only=True) as h:
        write_file(h.upload / "IMG_1.JPG", b"photo")
        stats = h.engine.sync_once()
        assert stats.uploaded == 0
        assert backend.upload_calls == []


def test_plan_once_gallery_only_ignores_stale_local_rows(tmp_path):
    """清单缺失/变窄时，旧版全目录扫描残留不能混进「待上传」统计。"""

    from igsync.hashing import hash_file

    backend = FakeBackend()
    with make_harness(tmp_path, backend, gallery_only=True) as h:
        good = write_file(h.upload / "Camera" / "IMG_1.JPG", b"in-gallery")
        stale = write_file(h.upload / "Pictures" / "cache" / "icon.png", b"old-cache")
        hashes = hash_file(stale)
        h.state.insert_local(
            path=str(stale),
            size=stale.stat().st_size,
            mtime_ns=stale.stat().st_mtime_ns,
            hashes=hashes,
            media_type="image",
            origin="discovered",
            now="2026-12-21T00:00:00+00:00",
        )
        manifest = tmp_path / "state" / "gallery_media.txt"

        # 清单还没刷新出来时，绝不把历史残留算成待上传
        plan = h.engine.plan_once()
        assert plan.local_uploads == 0
        row = h.state.get_local_by_path(str(stale))
        assert row is not None and row.state == "missing"

        # 清单恢复后，只统计清单内的系统相册文件
        manifest.write_text(str(good) + "\n", encoding="utf-8")
        plan = h.engine.plan_once()
        assert plan.local_uploads == 1


def test_rename_local_file_does_not_reupload_with_opaque_fingerprint(tmp_path):
    backend = FakeBackend()
    backend.upload_fingerprint_mode = "opaque"
    with make_harness(tmp_path, backend) as h:
        old = write_file(h.upload / "OLD.JPG", b"rename-me")
        first = h.engine.sync_once()
        assert first.uploaded == 1
        row = h.state.get_local_by_path(str(old))
        assert row is not None and row.dev is not None and row.ino is not None

        new = old.rename(h.upload / "NEW.JPG")
        stats = h.engine.sync_once()
        assert stats.uploaded == 0
        assert backend.upload_calls == [str(old)]
        assert len(backend.present) == 1
        assert h.state.counts()["links"] == 1
        assert h.state.counts()["local_present"] == 1
        rows = h.state.list_present_local()
        assert [r.path for r in rows] == [str(new)]
        assert rows[0].id == row.id


def test_rename_with_changed_content_uploads_new_version(tmp_path):
    backend = FakeBackend()
    backend.upload_fingerprint_mode = "opaque"
    with make_harness(tmp_path, backend) as h:
        old = write_file(h.upload / "A.JPG", b"first-version")
        h.engine.sync_once()
        new = old.rename(h.upload / "B.JPG")
        new.write_bytes(b"second-version-longer")
        stats = h.engine.sync_once()
        assert stats.uploaded == 1
        assert len(backend.present) == 2
        try:
            assert not old.exists()
            assert h.state.get_local_by_path(str(old)) is None
            row = h.state.get_local_by_path(str(new))
            assert row is not None and row.sha256 == row.synced_sha256
        finally:
            # nothing to clean: harness owns tmp_path
            pass


def test_copy_then_delete_original_reuses_existing_links(tmp_path):
    backend = FakeBackend()
    backend.upload_fingerprint_mode = "opaque"
    with make_harness(tmp_path, backend) as h:
        old = write_file(h.upload / "OLD.JPG", b"move-by-copy")
        h.engine.sync_once()
        row = h.state.get_local_by_path(str(old))
        assert row is not None
        new = h.upload / "NEW.JPG"
        new.write_bytes(old.read_bytes())
        old.unlink()
        stats = h.engine.sync_once()
        assert stats.uploaded == 0
        assert backend.upload_calls == [str(old)]
        assert len(backend.present) == 1
        assert h.state.counts()["links"] == 1
        present = h.state.list_present_local()
        assert [r.path for r in present] == [str(new)]
        assert present[0].id == row.id
        assert h.state.counts()["local_missing"] == 0


def test_upload_intent_survives_crash_and_relinks_without_reupload(tmp_path):
    backend = FakeBackend()
    backend.upload_fingerprint_mode = "opaque"
    with make_harness(tmp_path, backend) as h:
        local = write_file(h.upload / "CRASH.JPG", b"crash-window")
        h.engine.scan_local()
        row = h.state.get_local_by_path(str(local))
        assert row is not None
        h.state.mark_upload_started(
            row.id, row.sha256, datetime.now(timezone.utc).isoformat()
        )
        # iCloud 已创建资产，但进程在写 links 之前被杀
        result = backend.upload(str(local))
        assert result.asset_id
        assert len(backend.present) == 1

        stats = h.engine.sync_once()
        assert stats.uploaded == 0
        assert stats.matched == 1
        assert backend.upload_calls == [str(local)]
        assert len(backend.present) == 1
        assert h.state.counts()["links"] == 1
        refreshed = h.state.get_local_by_path(str(local))
        assert refreshed is not None
        assert refreshed.upload_state is None
        assert refreshed.sha256 == refreshed.synced_sha256


def test_stale_upload_intent_recovers_via_reconcile_local(tmp_path):
    clock = MutableClock()
    backend = FakeBackend(
        now_fn=lambda: datetime.fromtimestamp(clock(), tz=timezone.utc)
    )
    backend.upload_fingerprint_mode = "opaque"
    with make_harness(tmp_path, backend, clock=clock) as h:
        local = write_file(h.upload / "STALE.JPG", b"stale-intent")
        os.utime(local, (clock() - 1, clock() - 1))
        h.engine.scan_local()
        row = h.state.get_local_by_path(str(local))
        assert row is not None
        started = datetime.fromtimestamp(clock(), tz=timezone.utc)
        h.state.mark_upload_started(row.id, row.sha256, started.isoformat())
        result = backend.upload(str(local))
        assert result.asset is not None
        h.state.upsert_remote(result.asset, started.isoformat())

        clock.advance(16 * 60)
        stats = h.engine.reconcile_local()
        assert stats.uploaded == 0
        assert stats.matched == 1
        assert backend.upload_calls == [str(local)]
        assert h.state.counts()["links"] == 1


def test_fresh_upload_intent_is_skipped_until_stale(tmp_path):
    clock = MutableClock()
    backend = FakeBackend(
        now_fn=lambda: datetime.fromtimestamp(clock(), tz=timezone.utc)
    )
    with make_harness(tmp_path, backend, clock=clock) as h:
        local = write_file(h.upload / "FRESH.JPG", b"fresh-intent")
        os.utime(local, (clock() - 1, clock() - 1))
        h.engine.scan_local()
        row = h.state.get_local_by_path(str(local))
        assert row is not None
        started = datetime.fromtimestamp(clock(), tz=timezone.utc)
        h.state.mark_upload_started(row.id, row.sha256, started.isoformat())

        stats = h.engine.reconcile_local()
        assert stats.uploaded == 0
        assert stats.skipped == 1
        assert backend.upload_calls == []

        clock.advance(16 * 60)
        stats = h.engine.reconcile_local()
        assert stats.uploaded == 1
        assert backend.upload_calls == [str(local)]


def test_strict_upload_recovery_skips_unconfirmed_upload(tmp_path):
    clock = MutableClock()
    backend = FakeBackend(
        now_fn=lambda: datetime.fromtimestamp(clock(), tz=timezone.utc)
    )
    with make_harness(
        tmp_path, backend, clock=clock, strict_upload_recovery=True
    ) as h:
        local = write_file(h.upload / "STRICT.JPG", b"strict-recovery")
        os.utime(local, (clock() - 1, clock() - 1))
        h.engine.scan_local()
        row = h.state.get_local_by_path(str(local))
        assert row is not None
        started = datetime.fromtimestamp(clock(), tz=timezone.utc)
        h.state.mark_upload_started(row.id, row.sha256, started.isoformat())

        clock.advance(16 * 60)
        stats = h.engine.reconcile_local()
        assert stats.uploaded == 0
        assert stats.skipped == 1
        assert backend.upload_calls == []
        current = h.state.get_local_by_path(str(local))
        assert current is not None and current.upload_state == "uploading"


def test_claim_and_recovery_reject_specific_fingerprint_mismatch(tmp_path):
    """同名同大小但远端明确哈希不同：既不能认领意图，也不能模糊恢复。"""

    backend = FakeBackend()
    with make_harness(tmp_path, backend) as h:
        local = write_file(h.upload / "CLASH.JPG", b"A" * 13)
        h.engine.scan_local()
        row = h.state.get_local_by_path(str(local))
        assert row is not None
        now = datetime.now(timezone.utc)
        h.state.mark_upload_started(row.id, row.sha256, now.isoformat())
        backend.add_remote(b"B" * 13, "CLASH.JPG", fingerprint_mode="sha256")
        h.engine.refresh_remote()
        row = h.state.get_local_by_path(str(local))
        assert row is not None
        assert h.engine._find_ambiguous_upload(row, reference=now) is None

        stats = h.engine.reconcile_remote()
        assert stats.matched == 0
        assert not any(
            link.relation == "recovered" for link in h.state.links_for_local(row.id)
        )


def test_uploaded_pending_expires_and_retries_after_24h(tmp_path):
    """uploaded_pending 超过 24 小时仍未认领：清掉 synced 标记并回退重传。"""

    clock = MutableClock()
    backend = FakeBackend(
        now_fn=lambda: datetime.fromtimestamp(clock(), tz=timezone.utc)
    )
    with make_harness(tmp_path, backend, clock=clock) as h:
        local = write_file(h.upload / "PEND.JPG", b"pending-upload")
        os.utime(local, (clock() - 1, clock() - 1))
        h.engine.scan_local()
        row = h.state.get_local_by_path(str(local))
        assert row is not None
        now_dt = datetime.fromtimestamp(clock(), tz=timezone.utc)
        h.state.mark_upload_pending(row.id, row.sha256, now_dt.isoformat())

        first = h.engine.reconcile_local()
        assert first.uploaded == 0
        assert first.upload_pending == 1
        assert h.state.count_upload_pending() == 1
        assert backend.upload_calls == []

        clock.advance(25 * 3600)
        second = h.engine.reconcile_local()
        assert second.uploaded == 1
        assert second.upload_pending == 0
        assert backend.upload_calls == [str(local)]
        assert h.state.count_upload_pending() == 0


def test_balanced_dedupe_reports_name_size_match(tmp_path):
    """默认 balanced 模式仍按同名同大小兜底，并在预览/结果里计数。"""

    backend = FakeBackend()
    old = datetime.now(timezone.utc) - timedelta(days=30)
    backend.add_remote(
        b"remote-data",
        "SAME.JPG",
        fingerprint_mode="opaque",
        asset_date=old,
        added_date=old,
    )
    with make_harness(tmp_path, backend, download_since_days=1) as h:
        write_file(h.upload / "SAME.JPG", b"local--data")
        plan = h.engine.plan_once()
        assert plan.matched_by_name_size == 1
        assert plan.already_remote == 1
        assert plan.local_uploads == 0

        stats = h.engine.sync_once()
        assert stats.uploaded == 0
        assert stats.matched == 1
        assert stats.matched_by_name_size == 1
        assert backend.upload_calls == []


def test_strict_dedupe_uploads_and_flags_suspected(tmp_path):
    """strict 模式不按同名同大小自动判同，继续上传并计数疑似重复。"""

    backend = FakeBackend()
    old = datetime.now(timezone.utc) - timedelta(days=30)
    backend.add_remote(
        b"remote-data",
        "SAME.JPG",
        fingerprint_mode="opaque",
        asset_date=old,
        added_date=old,
    )
    with make_harness(tmp_path, backend, dedupe_mode="strict", download_since_days=1) as h:
        local = write_file(h.upload / "SAME.JPG", b"local--data")
        plan = h.engine.plan_once()
        assert plan.matched_by_name_size == 0
        assert plan.suspected_duplicates == 1
        assert plan.local_uploads == 1

        stats = h.engine.sync_once()
        assert stats.uploaded == 1
        assert stats.matched_by_name_size == 0
        assert stats.suspected_duplicates == 1
        assert backend.upload_calls == [str(local)]
        assert len(backend.present) == 2


def test_linked_sha256_participates_in_remote_matching(tmp_path):
    """已链接资产的 linked_sha256 参与远端匹配，避免已知内容再次上传。"""

    from igsync.hashing import hash_file

    backend = FakeBackend()
    remote = backend.add_remote(
        b"linked-content", "LINK.JPG", fingerprint_mode="opaque"
    )
    with make_harness(tmp_path, backend) as h:
        first = write_file(h.upload / "FIRST.JPG", b"linked-content")
        h.engine.scan_local()
        h.engine.refresh_remote()
        row1 = h.state.get_local_by_path(str(first))
        assert row1 is not None
        now = datetime.now(timezone.utc).isoformat()
        h.state.add_link(
            row1.id, remote.asset_id, "primary", "uploaded", row1.sha256, now
        )
        h.state.set_local_synced(row1.id, row1.sha256, now)
        h.state.mark_local_missing(row1.id, now)

        second = write_file(h.upload / "SECOND.JPG", b"linked-content")
        stat = second.stat()
        h.state.insert_local(
            path=str(second),
            size=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
            hashes=hash_file(second),
            media_type="image",
            origin="discovered",
            now=now,
        )
        row2 = h.state.get_local_by_path(str(second))
        assert row2 is not None
        stats = h.engine.reconcile_local()
        assert stats.matched == 1
        assert stats.uploaded == 0
        assert backend.upload_calls == []
        assert any(
            link.asset_id == remote.asset_id
            for link in h.state.links_for_local(row2.id)
        )


def test_download_ignores_time_cutoff_when_asset_has_no_timestamp(tmp_path):
    """无时间戳资产不能因「只下载最近 N 天」被静默过滤。"""

    backend = FakeBackend()
    asset = backend.add_remote(b"no-date", "NODATE.JPG")
    asset.asset_date = None
    asset.added_date = None
    with make_harness(tmp_path, backend, download_since_days=30) as h:
        stats = h.engine.sync_once()
        assert stats.downloaded == 1
        assert stats.skipped == 0
        assert (h.mirror / "NODATE.JPG").read_bytes() == b"no-date"


def test_download_space_budget_is_per_item(tmp_path):
    """空间保护逐项判断：放不下的跳过，其余能放下的继续下载。"""

    clock = MutableClock()
    backend = FakeBackend(
        now_fn=lambda: datetime.fromtimestamp(clock(), tz=timezone.utc)
    )
    with make_harness(tmp_path, backend, clock=clock, min_free_bytes=1000) as h:
        now = datetime.fromtimestamp(clock(), tz=timezone.utc)
        backend.add_remote(b"a" * 1500, "BIG.JPG", added_date=now)
        backend.add_remote(
            b"b" * 3500, "HUGE.JPG", added_date=now + timedelta(seconds=1)
        )
        h.engine._available_download_bytes = lambda: 5000
        stats = h.engine.sync_once()
        assert stats.downloaded == 1
        assert stats.deferred_downloads == 1


def test_sanitize_windows_reserved_names():
    from igsync.media import sanitize_filename

    assert sanitize_filename("CON.jpg") == "_CON.jpg"
    assert sanitize_filename("nul") == "_nul"
    assert sanitize_filename("COM1.txt") == "_COM1.txt"
    assert sanitize_filename("LPT9.JPG") == "_LPT9.JPG"
    assert sanitize_filename("CONSOLE.jpg") == "CONSOLE.jpg"

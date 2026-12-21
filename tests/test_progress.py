"""Progress reporting must be throttled, thread-safe and never raise."""

from __future__ import annotations

import threading

from igsync.progress import PHASES, ProgressReporter, SpeedMeter


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_throttles_within_interval() -> None:
    clock = FakeClock()
    reporter = ProgressReporter(interval=0.3, clock=clock)

    first = reporter.report(phase="download", current=1, total=10)
    clock.now = 0.1
    second = reporter.report(phase="download", current=2, total=10)

    assert first is not None
    assert second is None  # inside the 300ms window
    assert reporter.snapshot()["current"] == 2  # latest is still visible


def test_phase_change_flushes_immediately() -> None:
    clock = FakeClock()
    reporter = ProgressReporter(interval=10.0, clock=clock)

    reporter.report(phase="scan", current=1)
    clock.now = 0.01
    event = reporter.report(phase="download", current=1, filename="a.jpg")

    assert event is not None
    assert event["phase"] == "download"
    assert event["filename"] == "a.jpg"


def test_phase_change_clears_stale_fields() -> None:
    reporter = ProgressReporter(interval=0.0)
    reporter.report(phase="download", current=5, filename="old.jpg")
    event = reporter.report(phase="upload", current=1)

    # Absent keys mean "not known yet" — a stale filename must not leak.
    assert "filename" not in event
    assert event["current"] == 1


def test_done_always_flushes() -> None:
    clock = FakeClock()
    reporter = ProgressReporter(interval=10.0, clock=clock)

    reporter.report(phase="download", current=1)
    clock.now = 0.01
    event = reporter.report(phase="download", done=True)

    assert event is not None
    assert event["done"] is True


def test_reset_forgets_previous_run() -> None:
    reporter = ProgressReporter(interval=0.0)
    reporter.report(phase="download", current=9, filename="x.jpg")
    reporter.reset()

    snap = reporter.snapshot()
    assert snap["phase"] == "scan"
    assert "current" not in snap
    assert "filename" not in snap


def test_snapshot_is_a_copy() -> None:
    reporter = ProgressReporter(interval=0.0)
    reporter.report(phase="scan", current=1)
    snap = reporter.snapshot()
    snap["current"] = 999

    assert reporter.snapshot()["current"] == 1


def test_on_emit_failure_is_swallowed() -> None:
    def boom(_event: dict) -> None:
        raise RuntimeError("callback exploded")

    reporter = ProgressReporter(on_emit=boom, interval=0.0)
    # Must not propagate: progress is advisory and never breaks a sync.
    assert reporter.report(phase="scan") is not None


def test_phase_names_are_canonical() -> None:
    assert set(PHASES) == {"scan", "upload", "download", "verify"}


def test_concurrent_report_and_snapshot() -> None:
    reporter = ProgressReporter(interval=0.0)
    errors: list[BaseException] = []
    stop = threading.Event()

    def writer() -> None:
        try:
            for i in range(400):
                reporter.report(phase="download", current=i, total=400)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            stop.set()

    def reader() -> None:
        try:
            while not stop.is_set():
                snap = reporter.snapshot()
                assert isinstance(snap, dict)
                assert "phase" in snap
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer), threading.Thread(target=reader)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not errors, errors
    assert reporter.snapshot()["current"] == 399


def test_speed_meter_never_divides_by_zero() -> None:
    clock = FakeClock()
    meter = SpeedMeter(clock=clock)

    assert meter.bps(100) is None  # zero elapsed time
    clock.now = 1.0
    assert meter.bps(0) is None  # no bytes yet
    assert meter.bps(200) == 200.0

    meter.reset(base_bytes=100)
    clock.now = 2.0
    assert meter.bps(300) == 200.0  # (300 - 100) / 1s


# ---- engine integration ----------------------------------------------------
class Collector:
    """ProgressReporter that keeps every emitted event for assertions."""

    def __init__(self) -> None:
        self.events: list[dict] = []
        self.reporter = ProgressReporter(on_emit=self.events.append, interval=0.0)


def test_plan_emits_scan_progress(tmp_path) -> None:
    """Preview must surface scan progress, not sit silent until it finishes."""

    from conftest import make_harness
    from fake_backend import FakeBackend

    collector = Collector()
    with make_harness(tmp_path, FakeBackend(), progress=collector.reporter) as h:
        h.engine.plan_once()

    phases = [event["phase"] for event in collector.events]
    assert "scan" in phases
    assert collector.reporter.snapshot()["done"] is True


def test_sync_emits_upload_progress(tmp_path) -> None:
    from conftest import make_harness, write_file
    from fake_backend import FakeBackend

    collector = Collector()
    with make_harness(tmp_path, FakeBackend(), progress=collector.reporter) as h:
        write_file(h.upload / "a.jpg", b"local-bytes")
        h.engine.sync_once()

    phases = {event["phase"] for event in collector.events}
    assert "scan" in phases
    assert "upload" in phases
    upload = [e for e in collector.events if e["phase"] == "upload"]
    assert upload[0]["total"] >= 1
    assert collector.reporter.snapshot()["done"] is True


def test_progress_never_raises_from_engine(tmp_path) -> None:
    """A broken reporter must not fail the sync itself."""

    from conftest import make_harness
    from fake_backend import FakeBackend

    class Exploding(ProgressReporter):
        def report(self, **kwargs):  # noqa: ANN003
            raise RuntimeError("reporter broken")

    with make_harness(tmp_path, FakeBackend(), progress=Exploding()) as h:
        h.engine.plan_once()  # must not raise


def test_download_marks_done_and_keeps_download_phase_until_bytes_arrive(tmp_path) -> None:
    """下载中保持 download 阶段，拿到文件后才 verify，结束时 done=True。"""

    from conftest import make_harness
    from fake_backend import FakeBackend

    backend = FakeBackend()
    backend.add_remote(b"remote-photo-bytes", "IMG_1000.JPG")
    collector = Collector()
    with make_harness(tmp_path, backend, progress=collector.reporter) as h:
        h.engine.sync_once()

    events = collector.events
    download_events = [e for e in events if e["phase"] == "download"]
    assert download_events and download_events[0].get("total") == 1
    assert not download_events[0].get("done")
    verify_events = [e for e in events if e["phase"] == "verify" and not e.get("done")]
    assert verify_events, "下载完成后应有校验阶段"
    assert any(e["phase"] == "download" and e.get("done") for e in events)


def test_upload_reports_done_when_finished(tmp_path) -> None:
    from conftest import make_harness, write_file
    from fake_backend import FakeBackend

    collector = Collector()
    with make_harness(tmp_path, FakeBackend(), progress=collector.reporter) as h:
        write_file(h.upload / "done.jpg", b"upload-bytes")
        h.engine.sync_once()

    upload_events = [e for e in collector.events if e["phase"] == "upload"]
    assert upload_events
    assert any(e.get("done") for e in upload_events)
    assert any(e.get("current") == e.get("total") for e in upload_events if e.get("total"))


def test_notification_state_is_compact_json(tmp_path, monkeypatch) -> None:
    """安卓通知栏轮询的紧凑状态字段齐全，且无服务时返回 {}。"""

    import importlib.util
    import json
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "android/app/src/main/python/igsync_app.py"
    )
    spec = importlib.util.spec_from_file_location("igsync_app_notify", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class _App:
        def status(self):
            return {
                "busy": True,
                "mode": "auto",
                "last_error": None,
                "progress": {
                    "phase": "upload",
                    "done": False,
                    "current": 7,
                    "total": 234,
                    "filename": "IMG_0001.JPG",
                    "bytes_done": 0,
                    "bytes_total": 0,
                    "speed_bps": 0,
                },
            }

    class _Server:
        app = _App()

    monkeypatch.setattr(mod, "_server", _Server())
    data = json.loads(mod.notification_state())
    assert data["busy"] is True
    assert data["mode"] == "auto"
    assert data["phase"] == "upload"
    assert data["current"] == 7 and data["total"] == 234
    assert data["filename"] == "IMG_0001.JPG"
    assert data["done"] is False

    monkeypatch.setattr(mod, "_server", None)
    assert mod.notification_state() == "{}"

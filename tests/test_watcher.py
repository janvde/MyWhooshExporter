"""Tests for watcher and macOS LaunchAgent helpers."""

import plistlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

from fit_tool.fit_file_builder import FitFileBuilder
from fit_tool.profile.messages.file_id_message import FileIdMessage
from fit_tool.profile.messages.record_message import RecordMessage
from fit_tool.profile.profile_type import FileType, Manufacturer

from mywhoosh_exporter.config import AppConfig, UploadHistory
from mywhoosh_exporter.daemon import (
    LAUNCHD_LABEL,
    install_launch_agent,
    uninstall_launch_agent,
)
from mywhoosh_exporter.garmin_client import GarminUploadResult
from mywhoosh_exporter.mywhoosh_client import MyWhooshActivity
from mywhoosh_exporter.watcher import (
    filter_recent_unsynced_activities,
    sync_recent_on_exit,
    watch_loop,
)


def _make_config(tmp_path: Path) -> AppConfig:
    return AppConfig(
        config_dir=tmp_path / "cfg",
        mywhoosh_email=None,
        mywhoosh_password=None,
        garmin_email=None,
        garmin_password=None,
        garmin_is_cn=False,
        default_device="edge_840",
    )


def _make_activity(
    activity_id: str,
    started_at: datetime,
    duration_seconds: float,
) -> MyWhooshActivity:
    return MyWhooshActivity(
        activity_id=activity_id,
        activity_file_id=f"file-{activity_id}",
        title=f"Ride {activity_id}",
        started_at=started_at.isoformat(),
        duration_seconds=duration_seconds,
        distance_meters=25000.0,
        avg_watts=220.0,
        avg_hr=148.0,
        fit_url=None,
        raw={},
    )


def _write_sample_fit(path: Path) -> None:
    fid = FileIdMessage()
    fid.type = FileType.ACTIVITY
    fid.manufacturer = Manufacturer.DEVELOPMENT.value
    fid.product = 999
    fid.time_created = 1700000000000

    rec = RecordMessage()
    rec.timestamp = 1700000001000
    rec.power = 210
    rec.heart_rate = 145
    rec.cadence = 88

    b = FitFileBuilder(auto_define=True)
    b.add(fid)
    b.add(rec)
    path.write_bytes(b.build().to_bytes())


def test_filter_recent_unsynced_uses_completion_time_and_session_window(tmp_path: Path) -> None:
    now = datetime(2026, 12, 14, 19, 30, tzinfo=timezone.utc)
    history = UploadHistory(tmp_path / "uploaded.json")
    history.record_upload(file_hash="abc", activity_id="already-synced")

    # Started 90m ago, lasted 85m -> finished 5m ago (should match)
    just_finished = _make_activity("new-ride", now - timedelta(minutes=90), 85 * 60)
    # Already synced
    synced = _make_activity("already-synced", now - timedelta(minutes=30), 25 * 60)
    # Finished 3h ago -> outside 60m window
    too_old = _make_activity("old-ride", now - timedelta(minutes=240), 60 * 60)
    # Finished 40m ago, before session_started_at (20m ago -> cutoff 30m ago)
    before_launch = _make_activity("before-launch", now - timedelta(minutes=70), 30 * 60)

    selected = filter_recent_unsynced_activities(
        [just_finished, synced, too_old, before_launch],
        history,
        now=now,
        max_age_minutes=60,
        session_started_at=now - timedelta(minutes=20),
    )
    assert [a.activity_id for a in selected] == ["new-ride"]


def test_sync_recent_on_exit_retries_once_then_uploads(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    now = datetime(2026, 12, 14, 19, 30, tzinfo=timezone.utc)
    raw_fit = tmp_path / "ride.fit"
    _write_sample_fit(raw_fit)

    new_act = _make_activity("mw-new", now - timedelta(minutes=45), 40 * 60)
    fake_mw = MagicMock()
    # First check returns empty (cloud still finalizing), retry returns the new activity.
    fake_mw.list_activities.side_effect = [[], [new_act]]
    fake_mw.download_fit_file.return_value = raw_fit

    fake_garmin = MagicMock()
    fake_garmin.upload_fit.return_value = GarminUploadResult(status="uploaded", upload_id=555)

    sleeps: list[float] = []
    count = sync_recent_on_exit(
        config=cfg,
        session_started_at=now - timedelta(minutes=50),
        max_age_minutes=60,
        notify=False,
        now_fn=lambda: now,
        mw_factory=lambda _: fake_mw,
        garmin_factory=lambda _: fake_garmin,
        retry_delay_seconds=15.0,
        sleep_fn=sleeps.append,
    )

    assert count == 1
    assert sleeps == [15.0]
    assert fake_garmin.upload_fit.call_count == 1
    assert UploadHistory(cfg.history_file).is_activity_uploaded("mw-new")


def test_watch_loop_triggers_only_on_exit_transition() -> None:
    # Initial check: False -> loop checks: True (launch), True (still running), False (exit!), False (still closed)
    states = iter([False, True, True, False, False])
    sync_calls: list[dict] = []

    watch_loop(
        poll_interval=1.0,
        settle_seconds=2.0,
        retry_delay_seconds=0.0,
        is_running_fn=lambda _: next(states),
        sleep_fn=lambda _: None,
        sync_fn=lambda **kw: sync_calls.append(kw) or 0,
        max_iterations=4,
    )

    assert len(sync_calls) == 1
    assert sync_calls[0]["session_started_at"] is not None


def test_launch_agent_install_and_uninstall_writes_plist(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    plist_path = tmp_path / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"

    written = install_launch_agent(
        config=cfg,
        plist_path=plist_path,
        max_age_minutes=90,
        device="edge_1040",
        notify=False,
        run_launchctl=False,
    )
    assert written == plist_path
    assert plist_path.exists()

    data = plistlib.loads(plist_path.read_bytes())
    assert data["Label"] == LAUNCHD_LABEL
    assert data["RunAtLoad"] is True
    assert data["KeepAlive"] is True
    assert "watch" in data["ProgramArguments"]
    assert "--max-age-minutes" in data["ProgramArguments"]
    assert "90" in data["ProgramArguments"]
    assert "--no-notify" in data["ProgramArguments"]
    assert data["EnvironmentVariables"]["MYWHOOSH_EXPORTER_HOME"] == str(cfg.config_dir)

    assert uninstall_launch_agent(plist_path=plist_path, run_launchctl=False) is True
    assert not plist_path.exists()

"""CLI integration tests."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fit_tool.fit_file_builder import FitFileBuilder
from fit_tool.profile.messages.file_id_message import FileIdMessage
from fit_tool.profile.messages.record_message import RecordMessage
from fit_tool.profile.profile_type import FileType, Manufacturer

from mywhoosh_exporter import cli
from mywhoosh_exporter.garmin_client import GarminUploadResult
from mywhoosh_exporter.mywhoosh_client import MyWhooshActivity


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


def test_cli_patch_and_import_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MYWHOOSH_EXPORTER_HOME", str(tmp_path / "cfg"))
    in_fit = tmp_path / "ride.fit"
    out_fit = tmp_path / "patched.fit"
    _write_sample_fit(in_fit)

    assert cli.main(["patch", str(in_fit), "-o", str(out_fit), "--device", "edge_530"]) == 0
    assert out_fit.exists()

    assert cli.main(["import", str(in_fit), "--dry-run"]) == 0


def test_cli_import_skips_duplicate_unless_forced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYWHOOSH_EXPORTER_HOME", str(tmp_path / "cfg"))
    in_fit = tmp_path / "ride.fit"
    _write_sample_fit(in_fit)

    fake_garmin = MagicMock()
    fake_garmin.upload_fit.return_value = GarminUploadResult(status="uploaded", upload_id=777)
    monkeypatch.setattr(cli, "_ensure_garmin", lambda config, force_fresh=False: fake_garmin)

    assert cli.main(["import", str(in_fit)]) == 0
    assert fake_garmin.upload_fit.call_count == 1

    # Second run skips because file hash is recorded
    assert cli.main(["import", str(in_fit)]) == 0
    assert fake_garmin.upload_fit.call_count == 1

    # --force overrides local history
    assert cli.main(["import", str(in_fit), "--force"]) == 0
    assert fake_garmin.upload_fit.call_count == 2


def test_cli_sync_latest_activity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MYWHOOSH_EXPORTER_HOME", str(tmp_path / "cfg"))
    raw_fit = tmp_path / "dl.fit"
    _write_sample_fit(raw_fit)

    act = MyWhooshActivity(
        activity_id="mw-99",
        title="Watopia? No, Dubai!",
        started_at="2026-12-14T18:00:00Z",
        duration_seconds=3600,
        distance_meters=38000,
        avg_watts=240,
        avg_hr=152,
        fit_url=None,
        raw={},
    )

    fake_mw = MagicMock()
    fake_mw.list_activities.return_value = [act]
    fake_mw.download_fit_file.side_effect = lambda a, d: raw_fit

    fake_garmin = MagicMock()
    fake_garmin.upload_fit.return_value = GarminUploadResult(status="uploaded", upload_id=888)

    monkeypatch.setattr(cli, "_ensure_mywhoosh", lambda config, force_fresh=False: fake_mw)
    monkeypatch.setattr(cli, "_ensure_garmin", lambda config, force_fresh=False: fake_garmin)

    assert cli.main(["sync"]) == 0
    assert fake_garmin.upload_fit.call_count == 1

    # Second sync finds nothing unsynced
    assert cli.main(["sync"]) == 0
    assert fake_garmin.upload_fit.call_count == 1

    assert cli.main(["status"]) == 0

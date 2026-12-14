"""Tests for FIT file patching and MyWhoosh cleanup."""

from pathlib import Path

import pytest
from fit_tool.definition_message import DefinitionMessage
from fit_tool.fit_file import FitFile
from fit_tool.fit_file_builder import FitFileBuilder
from fit_tool.profile.messages.device_info_message import DeviceInfoMessage
from fit_tool.profile.messages.file_id_message import FileIdMessage
from fit_tool.profile.messages.lap_message import LapMessage
from fit_tool.profile.messages.record_message import RecordMessage
from fit_tool.profile.messages.session_message import SessionMessage
from fit_tool.profile.profile_type import FileType, GarminProduct, Manufacturer, Sport, SubSport

from mywhoosh_exporter.fit_patcher import FitPatchError, is_valid_fit_bytes, patch_fit_bytes, patch_fit_file


def _build_mywhoosh_fit(
    *,
    include_device_info: bool = True,
    include_session_metrics: bool = False,
) -> bytes:
    base_ts = 1700000000000
    builder = FitFileBuilder(auto_define=True)

    fid = FileIdMessage()
    fid.type = FileType.ACTIVITY
    fid.manufacturer = Manufacturer.DEVELOPMENT.value
    fid.product = 999
    fid.product_name = "MyWhoosh"
    fid.time_created = base_ts
    builder.add(fid)

    if include_device_info:
        di = DeviceInfoMessage()
        di.device_index = 0
        di.manufacturer = Manufacturer.DEVELOPMENT.value
        di.product = 999
        di.product_name = "MyWhoosh"
        di.timestamp = base_ts
        builder.add(di)

    samples = [
        (200, 140, 88, 20),
        (240, 150, 92, 20),
        (220, 145, 90, 20),
    ]
    for idx, (watts, hr, cad, temp) in enumerate(samples, start=1):
        rec = RecordMessage()
        rec.timestamp = base_ts + idx * 1000
        rec.power = watts
        rec.heart_rate = hr
        rec.cadence = cad
        rec.temperature = temp
        builder.add(rec)

    lap = LapMessage()
    lap.start_time = base_ts
    lap.timestamp = base_ts + 4000
    lap.total_elapsed_time = 4.0
    lap.total_timer_time = 4.0
    builder.add(lap)

    sess = SessionMessage()
    sess.start_time = base_ts
    sess.timestamp = base_ts + 4000
    sess.sport = Sport.CYCLING
    sess.sub_sport = SubSport.VIRTUAL_ACTIVITY
    sess.total_elapsed_time = 4.0
    sess.total_timer_time = 4.0
    if include_session_metrics:
        sess.avg_power = 999
    builder.add(sess)

    return builder.build().to_bytes()


def test_patch_fit_bytes_rewrites_device_strips_temp_and_fills_metrics() -> None:
    raw = _build_mywhoosh_fit(include_device_info=True, include_session_metrics=False)
    patched, summary = patch_fit_bytes(raw, device="edge_840")

    assert is_valid_fit_bytes(patched)
    assert summary.original_manufacturer == Manufacturer.DEVELOPMENT.value
    assert summary.original_product == 999
    assert summary.original_product_name == "MyWhoosh"
    assert summary.target_product_id == GarminProduct.EDGE_840.value
    assert summary.record_count == 3
    assert summary.stripped_temperature_records == 3
    assert summary.inserted_device_info is False
    assert "session.avg_power" in summary.filled_fields
    assert "lap.avg_power" in summary.filled_fields

    parsed = FitFile.from_bytes(patched)
    msgs = [r.message for r in parsed.records if not isinstance(r.message, DefinitionMessage)]

    file_ids = [m for m in msgs if isinstance(m, FileIdMessage)]
    assert len(file_ids) == 1
    assert file_ids[0].manufacturer == Manufacturer.GARMIN.value
    assert file_ids[0].product == GarminProduct.EDGE_840.value
    assert file_ids[0].product_name is None

    device_infos = [m for m in msgs if isinstance(m, DeviceInfoMessage)]
    assert len(device_infos) == 1
    assert device_infos[0].manufacturer == Manufacturer.GARMIN.value
    assert device_infos[0].product == GarminProduct.EDGE_840.value
    assert device_infos[0].product_name is None

    records = [m for m in msgs if isinstance(m, RecordMessage)]
    assert all(m.temperature is None for m in records)

    sessions = [m for m in msgs if isinstance(m, SessionMessage)]
    assert sessions[0].avg_power == 220
    assert sessions[0].max_power == 240
    assert sessions[0].avg_heart_rate == 145
    assert sessions[0].max_heart_rate == 150
    assert sessions[0].avg_cadence == 90
    assert sessions[0].max_cadence == 92


def test_patch_fit_inserts_device_info_and_respects_flags(tmp_path: Path) -> None:
    raw = _build_mywhoosh_fit(include_device_info=False, include_session_metrics=True)
    in_path = tmp_path / "ride.fit"
    out_path = tmp_path / "ride-fixed.fit"
    in_path.write_bytes(raw)

    summary = patch_fit_file(
        in_path,
        out_path,
        device="fr965",
        strip_temperature=False,
        fill_missing_summary=True,
    )

    assert out_path.exists()
    assert summary.inserted_device_info is True
    assert summary.stripped_temperature_records == 0
    assert "session.avg_power" not in summary.filled_fields

    parsed = FitFile.from_bytes(out_path.read_bytes())
    msgs = [r.message for r in parsed.records if not isinstance(r.message, DefinitionMessage)]
    device_infos = [m for m in msgs if isinstance(m, DeviceInfoMessage)]
    assert len(device_infos) == 1
    assert device_infos[0].product == GarminProduct.FR965.value

    records = [m for m in msgs if isinstance(m, RecordMessage)]
    assert all(m.temperature == 20 for m in records)

    sessions = [m for m in msgs if isinstance(m, SessionMessage)]
    assert sessions[0].avg_power == 999  # existing non-zero value preserved


def test_patch_fit_rejects_invalid_bytes() -> None:
    with pytest.raises(FitPatchError, match="not a valid FIT file"):
        patch_fit_bytes(b"not-a-fit-file")

"""FIT file inspection, metadata patching, and MyWhoosh cleanup for Garmin Connect."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from fit_tool.data_message import DataMessage
from fit_tool.definition_message import DefinitionMessage
from fit_tool.fit_file import FitFile
from fit_tool.fit_file_builder import FitFileBuilder
from fit_tool.profile.messages.device_info_message import DeviceInfoMessage
from fit_tool.profile.messages.file_id_message import FileIdMessage
from fit_tool.profile.messages.lap_message import LapMessage
from fit_tool.profile.messages.record_message import RecordMessage
from fit_tool.profile.messages.session_message import SessionMessage
from fit_tool.profile.profile_type import Manufacturer

from .config import GarminDeviceProfile, resolve_device_profile


class FitPatchError(ValueError):
    """Raised when a FIT file cannot be parsed or patched."""


@dataclass
class PatchSummary:
    """Summary of changes made to a FIT file."""

    input_path: Path
    output_path: Path
    original_manufacturer: int | None
    original_product: int | None
    original_product_name: str | None
    target_device: str
    target_product_id: int
    record_count: int
    stripped_temperature_records: int = 0
    inserted_device_info: bool = False
    filled_fields: list[str] = field(default_factory=list)


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_valid_fit_bytes(data: bytes) -> bool:
    """Check whether raw bytes start with a valid FIT header signature."""
    return len(data) >= 14 and data[8:12] == b".FIT"


def _clear_field(msg: DataMessage, field_name: str) -> bool:
    """Clear an existing valid field from a DataMessage, returning True if cleared."""
    fld = msg.get_field_by_name(field_name)
    if fld is not None and fld.is_valid():
        msg.clear_field_by_id(fld.field_id)
        msg.definition_message = None
        return True
    return False


def _set_field(msg: DataMessage, field_name: str, value: object) -> None:
    """Set a field on a decoded or newly created DataMessage, allowing field growth."""
    fld = msg.get_field_by_name(field_name)
    if fld is not None:
        fld.growable = True
    msg.definition_message = None
    setattr(msg, field_name, value)


def _compute_record_stats(records: Iterable[RecordMessage]) -> dict[str, int]:
    """Compute integer avg/max power, heart rate, and cadence from RecordMessages."""
    powers: list[int] = []
    hrs: list[int] = []
    cadences: list[int] = []

    for rec in records:
        power = getattr(rec, "power", None)
        if isinstance(power, (int, float)) and power >= 0:
            powers.append(int(round(power)))

        hr = getattr(rec, "heart_rate", None)
        if isinstance(hr, (int, float)) and hr > 0:
            hrs.append(int(round(hr)))

        cadence = getattr(rec, "cadence", None)
        if isinstance(cadence, (int, float)) and cadence > 0:
            cadences.append(int(round(cadence)))

    stats: dict[str, int] = {}
    if powers:
        stats["avg_power"] = int(round(sum(powers) / len(powers)))
        stats["max_power"] = max(powers)
    if hrs:
        stats["avg_heart_rate"] = int(round(sum(hrs) / len(hrs)))
        stats["max_heart_rate"] = max(hrs)
    if cadences:
        stats["avg_cadence"] = int(round(sum(cadences) / len(cadences)))
        stats["max_cadence"] = max(cadences)
    return stats


def _fill_missing_metrics(msg: DataMessage, stats: dict[str, int], prefix: str) -> list[str]:
    """Populate missing or zero summary metrics on SessionMessage or LapMessage."""
    filled: list[str] = []
    for attr in (
        "avg_power",
        "max_power",
        "avg_heart_rate",
        "max_heart_rate",
        "avg_cadence",
        "max_cadence",
    ):
        if attr not in stats or stats[attr] <= 0:
            continue
        current = getattr(msg, attr, None)
        if current is None or current == 0:
            _set_field(msg, attr, stats[attr])
            filled.append(f"{prefix}.{attr}")
    return filled


def _records_for_lap(lap: LapMessage, all_records: list[RecordMessage]) -> list[RecordMessage]:
    """Filter record messages falling within a lap's [start_time, timestamp] window."""
    start = getattr(lap, "start_time", None)
    end = getattr(lap, "timestamp", None)
    if start is None or end is None:
        return all_records
    matched = [
        rec
        for rec in all_records
        if getattr(rec, "timestamp", None) is not None and start <= rec.timestamp <= end
    ]
    return matched or all_records


def _patch_device_identity(
    msg: FileIdMessage | DeviceInfoMessage,
    profile: GarminDeviceProfile,
    serial_number: int,
) -> None:
    _set_field(msg, "manufacturer", Manufacturer.GARMIN.value)
    _set_field(msg, "product", profile.product_id)
    _set_field(msg, "serial_number", serial_number)
    _clear_field(msg, "product_name")


def patch_fit_bytes(
    raw_bytes: bytes,
    *,
    device: str | GarminDeviceProfile | None = None,
    serial_number: int | None = None,
    strip_temperature: bool = True,
    fill_missing_summary: bool = True,
) -> tuple[bytes, PatchSummary]:
    """Patch FIT bytes so Garmin Connect treats the ride as recorded on a Garmin device."""
    if not is_valid_fit_bytes(raw_bytes):
        raise FitPatchError("Input data is not a valid FIT file (missing .FIT header).")

    profile = device if isinstance(device, GarminDeviceProfile) else resolve_device_profile(device)
    target_serial = serial_number if serial_number is not None else profile.serial_number

    try:
        fit_file = FitFile.from_bytes(raw_bytes)
    except Exception as exc:
        raise FitPatchError(f"Failed to parse FIT file: {exc}") from exc

    data_messages: list[DataMessage] = [
        rec.message
        for rec in fit_file.records
        if not isinstance(rec.message, DefinitionMessage) and isinstance(rec.message, DataMessage)
    ]

    orig_manufacturer: int | None = None
    orig_product: int | None = None
    orig_product_name: str | None = None
    has_primary_device_info = False
    file_id_time_created: int | None = None
    record_messages: list[RecordMessage] = []
    stripped_temp_count = 0

    for msg in data_messages:
        if isinstance(msg, FileIdMessage):
            orig_manufacturer = getattr(msg, "manufacturer", None)
            orig_product = getattr(msg, "product", None)
            pname = getattr(msg, "product_name", None)
            orig_product_name = str(pname) if pname else None
            file_id_time_created = getattr(msg, "time_created", None)
            _patch_device_identity(msg, profile, target_serial)

        elif isinstance(msg, DeviceInfoMessage):
            idx = getattr(msg, "device_index", None)
            if idx == 0 or idx is None:
                has_primary_device_info = True
                _patch_device_identity(msg, profile, target_serial)

        elif isinstance(msg, RecordMessage):
            record_messages.append(msg)
            if strip_temperature and _clear_field(msg, "temperature"):
                stripped_temp_count += 1

    filled_fields: list[str] = []
    if fill_missing_summary and record_messages:
        ride_stats = _compute_record_stats(record_messages)
        for msg in data_messages:
            if isinstance(msg, SessionMessage):
                filled_fields.extend(_fill_missing_metrics(msg, ride_stats, "session"))
            elif isinstance(msg, LapMessage):
                lap_records = _records_for_lap(msg, record_messages)
                lap_stats = _compute_record_stats(lap_records)
                filled_fields.extend(_fill_missing_metrics(msg, lap_stats, "lap"))

    builder = FitFileBuilder(auto_define=True)
    inserted_device_info = False
    for msg in data_messages:
        builder.add(msg)
        if isinstance(msg, FileIdMessage) and not has_primary_device_info:
            primary_info = DeviceInfoMessage()
            primary_info.device_index = 0
            if file_id_time_created is not None:
                primary_info.timestamp = file_id_time_created
            _patch_device_identity(primary_info, profile, target_serial)
            builder.add(primary_info)
            inserted_device_info = True

    patched_bytes = builder.build().to_bytes()

    summary = PatchSummary(
        input_path=Path("<memory>"),
        output_path=Path("<memory>"),
        original_manufacturer=orig_manufacturer,
        original_product=orig_product,
        original_product_name=orig_product_name,
        target_device=profile.display_name,
        target_product_id=profile.product_id,
        record_count=len(record_messages),
        stripped_temperature_records=stripped_temp_count,
        inserted_device_info=inserted_device_info,
        filled_fields=filled_fields,
    )
    return patched_bytes, summary


def patch_fit_file(
    input_path: Path,
    output_path: Path | None = None,
    *,
    device: str | GarminDeviceProfile | None = None,
    serial_number: int | None = None,
    strip_temperature: bool = True,
    fill_missing_summary: bool = True,
) -> PatchSummary:
    """Read a FIT file from disk, patch its metadata, and write the result."""
    if not input_path.exists() or not input_path.is_file():
        raise FitPatchError(f"FIT file not found: {input_path}")

    target_path = output_path or input_path.with_name(f"{input_path.stem}-garmin.fit")
    raw_bytes = input_path.read_bytes()
    patched_bytes, summary = patch_fit_bytes(
        raw_bytes,
        device=device,
        serial_number=serial_number,
        strip_temperature=strip_temperature,
        fill_missing_summary=fill_missing_summary,
    )
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_bytes(patched_bytes)
    summary.input_path = input_path
    summary.output_path = target_path
    return summary

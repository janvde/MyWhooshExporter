"""Configuration and local state storage for MyWhooshExporter."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fit_tool.profile.profile_type import GarminProduct

DEFAULT_GARMIN_DEVICE = "edge_840"
DEFAULT_SERIAL_NUMBER = 3440123456


@dataclass(frozen=True)
class GarminDeviceProfile:
    """Target Garmin device identity written into patched FIT files."""

    key: str
    display_name: str
    product_id: int
    serial_number: int = DEFAULT_SERIAL_NUMBER


GARMIN_DEVICE_PROFILES: dict[str, GarminDeviceProfile] = {
    "edge_840": GarminDeviceProfile("edge_840", "Garmin Edge 840", GarminProduct.EDGE_840.value),
    "edge_540": GarminDeviceProfile("edge_540", "Garmin Edge 540", GarminProduct.EDGE_540.value),
    "edge_1040": GarminDeviceProfile("edge_1040", "Garmin Edge 1040", GarminProduct.EDGE_1040.value),
    "edge_1050": GarminDeviceProfile("edge_1050", "Garmin Edge 1050", GarminProduct.EDGE_1050.value),
    "edge_830": GarminDeviceProfile("edge_830", "Garmin Edge 830", GarminProduct.EDGE_830.value),
    "edge_530": GarminDeviceProfile("edge_530", "Garmin Edge 530", GarminProduct.EDGE_530.value),
    "fr965": GarminDeviceProfile("fr965", "Garmin Forerunner 965", GarminProduct.FR965.value),
    "fr955": GarminDeviceProfile("fr955", "Garmin Forerunner 955", GarminProduct.FR955.value),
}


def resolve_device_profile(name: str | None) -> GarminDeviceProfile:
    """Return a GarminDeviceProfile by key, raising ValueError for unknown keys."""
    key = (name or DEFAULT_GARMIN_DEVICE).strip().lower()
    if key not in GARMIN_DEVICE_PROFILES:
        valid = ", ".join(GARMIN_DEVICE_PROFILES)
        raise ValueError(f"Unknown Garmin device profile '{name}'. Choose from: {valid}")
    return GARMIN_DEVICE_PROFILES[key]


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class AppConfig:
    """Runtime configuration resolved from environment variables and local defaults."""

    config_dir: Path
    mywhoosh_email: str | None
    mywhoosh_password: str | None
    garmin_email: str | None
    garmin_password: str | None
    garmin_is_cn: bool
    default_device: str

    @property
    def garmin_tokenstore(self) -> Path:
        return self.config_dir / "garmin_tokens"

    @property
    def mywhoosh_session_file(self) -> Path:
        return self.config_dir / "mywhoosh_session.json"

    @property
    def history_file(self) -> Path:
        return self.config_dir / "uploaded.json"

    @property
    def downloads_dir(self) -> Path:
        return self.config_dir / "downloads"

    def ensure_dirs(self) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.downloads_dir.mkdir(parents=True, exist_ok=True)


def load_config(env_file: Path | None = None) -> AppConfig:
    """Load configuration from .env (if present) and process environment."""
    if env_file is not None:
        load_dotenv(env_file, override=False)
    else:
        load_dotenv(override=False)

    home_override = os.getenv("MYWHOOSH_EXPORTER_HOME")
    config_dir = (
        Path(home_override).expanduser()
        if home_override
        else Path.home() / ".config" / "mywhoosh-exporter"
    )

    device = os.getenv("DEFAULT_GARMIN_DEVICE", DEFAULT_GARMIN_DEVICE).strip().lower()
    if device not in GARMIN_DEVICE_PROFILES:
        device = DEFAULT_GARMIN_DEVICE

    return AppConfig(
        config_dir=config_dir,
        mywhoosh_email=os.getenv("MYWHOOSH_EMAIL") or None,
        mywhoosh_password=os.getenv("MYWHOOSH_PASSWORD") or None,
        garmin_email=os.getenv("GARMIN_EMAIL") or None,
        garmin_password=os.getenv("GARMIN_PASSWORD") or None,
        garmin_is_cn=_parse_bool(os.getenv("GARMIN_IS_CN"), default=False),
        default_device=device,
    )


class UploadHistory:
    """Tracks previously uploaded MyWhoosh activity IDs and local FIT SHA-256 digests."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._data: dict[str, dict[str, Any]] = {"activities": {}, "hashes": {}}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._data["activities"] = dict(raw.get("activities", {}))
                self._data["hashes"] = dict(raw.get("hashes", {}))
        except (OSError, json.JSONDecodeError):
            self._data = {"activities": {}, "hashes": {}}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._data, indent=2, sort_keys=True), encoding="utf-8")

    def is_activity_uploaded(self, activity_id: str) -> bool:
        return activity_id in self._data["activities"]

    def is_hash_uploaded(self, file_hash: str) -> bool:
        return file_hash in self._data["hashes"]

    def record_upload(
        self,
        *,
        file_hash: str,
        activity_id: str | None = None,
        title: str | None = None,
        garmin_upload_id: str | int | None = None,
        uploaded_at: str | None = None,
    ) -> None:
        entry = {
            "activity_id": activity_id,
            "title": title,
            "garmin_upload_id": garmin_upload_id,
            "uploaded_at": uploaded_at,
            "file_hash": file_hash,
        }
        self._data["hashes"][file_hash] = entry
        if activity_id:
            self._data["activities"][activity_id] = entry
        self.save()

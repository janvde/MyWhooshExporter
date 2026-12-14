"""MyWhoosh unofficial API client for listing and downloading ride FIT files."""

from __future__ import annotations

import base64
import io
import json
import os
import time
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from .fit_patcher import is_valid_fit_bytes

DEFAULT_SERVICES_BASE_URL = "https://services.mywhoosh.com"
DEFAULT_ACTIVITY_BASE_URL = "https://service14.mywhoosh.com/v2"
REQUEST_TIMEOUT_SECONDS = 30


class MyWhooshClientError(RuntimeError):
    """Raised when MyWhoosh authentication or activity retrieval fails."""


@dataclass
class MyWhooshSession:
    """Cached MyWhoosh authentication session."""

    access_token: str
    whoosh_id: str | None = None
    email: str | None = None
    saved_at: float = 0.0

    def is_jwt_expired(self, leeway_seconds: int = 60) -> bool:
        """Check JWT `exp` claim if the token is a JWT; returns False if opaque."""
        parts = self.access_token.split(".")
        if len(parts) != 3:
            return False
        try:
            payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
            payload = json.loads(base64.urlsafe_b64decode(payload_b64))
            exp = payload.get("exp")
            if isinstance(exp, (int, float)):
                return time.time() >= (exp - leeway_seconds)
        except Exception:
            return False
        return False


@dataclass
class MyWhooshActivity:
    """Normalized summary of a MyWhoosh activity."""

    activity_id: str
    title: str
    started_at: str | None
    duration_seconds: float | None
    distance_meters: float | None
    avg_watts: float | None
    avg_hr: float | None
    fit_url: str | None
    raw: dict[str, Any]
    activity_file_id: str | None = None


def _pick(d: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in d and d[key] is not None:
            return d[key]
    return None


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _parse_duration_seconds(val: Any) -> float | None:
    """Parse numeric seconds or HH:MM:SS(.fff) duration strings."""
    num = _to_float(val)
    if num is not None:
        return num
    if not isinstance(val, str) or ":" not in val:
        return None
    core = val.strip().split(".")[0]
    parts = core.split(":")
    try:
        if len(parts) == 3:
            h, m, s = int(parts[0]), int(parts[1]), int(parts[2])
            return float(h * 3600 + m * 60 + s)
        if len(parts) == 2:
            m, s = int(parts[0]), int(parts[1])
            return float(m * 60 + s)
    except ValueError:
        return None
    return None


def _format_started_at(item: dict[str, Any]) -> str | None:
    raw_str = _pick(
        item,
        "startDatetime",
        "StartDatetime",
        "StartTime",
        "startTime",
        "StartedAt",
        "startedAt",
        "CreatedAt",
        "createdAt",
    )
    if raw_str is not None:
        if isinstance(raw_str, (int, float)):
            ts = float(raw_str)
            if ts > 10_000_000_000:
                ts /= 1000.0
            return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
        return str(raw_str)

    raw_date = _pick(item, "date", "Date", "timestamp")
    if raw_date is None:
        return None
    if isinstance(raw_date, (int, float)):
        ts = float(raw_date)
        if ts > 10_000_000_000:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    return str(raw_date)


def _extract_fit_from_payload(content: bytes) -> bytes:
    """Validate raw FIT bytes or extract the first .fit file from a ZIP archive."""
    if is_valid_fit_bytes(content):
        return content

    if content[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as zf:
                for name in zf.namelist():
                    if name.lower().endswith(".fit"):
                        extracted = zf.read(name)
                        if is_valid_fit_bytes(extracted):
                            return extracted
        except zipfile.BadZipFile as exc:
            raise MyWhooshClientError(f"Downloaded ZIP archive is corrupt: {exc}") from exc

    raise MyWhooshClientError(
        "Downloaded payload is not a valid .FIT file. "
        "You can download the .fit file manually from https://event.mywhoosh.com/user/activities "
        "and run `mywhoosh-exporter import <file.fit>`."
    )


def normalize_activity(item: dict[str, Any]) -> MyWhooshActivity:
    """Normalize MyWhoosh v2/v1 activity JSON fields."""
    activity_file_id = _pick(item, "activityFileId", "ActivityFileId", "fileId", "FileId")
    activity_id = _pick(item, "id", "_id", "Id", "ActivityId", "activityId", "activity_id") or activity_file_id
    if activity_id is None:
        raise MyWhooshClientError(f"Activity record is missing an ID: {item}")

    title = _pick(item, "title", "Title", "name", "Name", "ActivityName", "activityName")
    started_at = _format_started_at(item)

    duration = _parse_duration_seconds(
        _pick(item, "rideDuration", "DurationSeconds", "durationSeconds", "Duration", "duration")
    )

    distance_meters = _to_float(_pick(item, "DistanceMeters", "distanceMeters"))
    if distance_meters is None:
        # MyWhoosh v2 `distance` is already in km.
        dist_km = _to_float(_pick(item, "distance", "Distance"))
        if dist_km is not None:
            distance_meters = dist_km * 1000.0

    avg_watts = _to_float(_pick(item, "watt", "AverageWatts", "averageWatts", "AvgPower", "avgPower"))
    avg_hr = _to_float(_pick(item, "heartrate", "AverageHeartRate", "averageHeartRate", "AvgHr", "avgHr"))
    fit_url = _pick(
        item,
        "FitFileUrl",
        "fitFileUrl",
        "ActivityFileUrl",
        "activityFileUrl",
        "FitUrl",
        "fitUrl",
        "FileUrl",
        "fileUrl",
    )

    return MyWhooshActivity(
        activity_id=str(activity_id),
        activity_file_id=str(activity_file_id) if activity_file_id is not None else str(activity_id),
        title=str(title or f"MyWhoosh Ride {activity_id}"),
        started_at=started_at,
        duration_seconds=duration,
        distance_meters=distance_meters,
        avg_watts=avg_watts,
        avg_hr=avg_hr,
        fit_url=str(fit_url) if fit_url else None,
        raw=item,
    )


def _extract_activity_list(payload: Any) -> tuple[list[dict[str, Any]], int | None]:
    """Extract activity items and optional totalPages from MyWhoosh JSON envelopes."""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)], None
    if not isinstance(payload, dict):
        return [], None

    for container_key in ("data", "Data", "Result", "result"):
        inner = payload.get(container_key)
        if isinstance(inner, list):
            return [x for x in inner if isinstance(x, dict)], None
        if isinstance(inner, dict):
            total_pages = inner.get("totalPages") or inner.get("TotalPages")
            total_pages_int = int(total_pages) if isinstance(total_pages, int) else None
            for list_key in ("results", "Results", "activities", "Activities", "items", "Items"):
                items = inner.get(list_key)
                if isinstance(items, list):
                    return [x for x in items if isinstance(x, dict)], total_pages_int

    for list_key in ("results", "Results", "activities", "Activities", "items", "Items"):
        items = payload.get(list_key)
        if isinstance(items, list):
            return [x for x in items if isinstance(x, dict)], None

    return [], None


class MyWhooshClient:
    """Client for authenticating against MyWhoosh and downloading ride FIT files."""

    def __init__(
        self,
        *,
        session_file: Path | None = None,
        services_base_url: str = DEFAULT_SERVICES_BASE_URL,
        activity_base_url: str = DEFAULT_ACTIVITY_BASE_URL,
        http_session: requests.Session | None = None,
    ) -> None:
        self.session_file = session_file
        self.services_base_url = services_base_url.rstrip("/")
        self.activity_base_url = activity_base_url.rstrip("/")
        self.http = http_session or requests.Session()
        self.session: MyWhooshSession | None = None

    def load_cached_session(self) -> MyWhooshSession | None:
        """Load cached session from disk if present and unexpired."""
        if not self.session_file or not self.session_file.exists():
            return None
        try:
            data = json.loads(self.session_file.read_text(encoding="utf-8"))
            token = data.get("access_token")
            if not token:
                return None
            sess = MyWhooshSession(
                access_token=token,
                whoosh_id=data.get("whoosh_id"),
                email=data.get("email"),
                saved_at=float(data.get("saved_at", 0.0)),
            )
            if sess.is_jwt_expired():
                return None
            self.session = sess
            return sess
        except (OSError, ValueError, TypeError):
            return None

    def _save_session(self, sess: MyWhooshSession) -> None:
        if not self.session_file:
            return
        self.session_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "access_token": sess.access_token,
            "whoosh_id": sess.whoosh_id,
            "email": sess.email,
            "saved_at": sess.saved_at,
        }
        self.session_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        try:
            os.chmod(self.session_file, 0o600)
        except OSError:
            pass

    def login(self, email: str, password: str, *, force: bool = False) -> MyWhooshSession:
        """Authenticate with MyWhoosh or reuse cached session."""
        if not force:
            cached = self.load_cached_session()
            if cached and (not cached.email or cached.email.lower() == email.lower()):
                return cached

        url = f"{self.services_base_url}/http-service/api/login"
        payload = {
            "Username": email,
            "Password": password,
            "Platform": "Android",
            "Action": 1001,
            "CorrelationId": str(uuid.uuid4()),
            "DeviceId": str(uuid.uuid4()),
            "Authorization": "",
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        try:
            resp = self.http.post(
                url, json=payload, headers=headers, timeout=REQUEST_TIMEOUT_SECONDS
            )
        except requests.RequestException as exc:
            raise MyWhooshClientError(f"Failed to connect to MyWhoosh login service: {exc}") from exc

        if resp.status_code != 200:
            raise MyWhooshClientError(
                f"MyWhoosh login failed with HTTP {resp.status_code}: {resp.text[:300]}"
            )

        try:
            body = resp.json()
        except ValueError as exc:
            raise MyWhooshClientError("MyWhoosh login returned invalid JSON.") from exc

        data_block = body.get("Data") or body.get("data") or body
        success = _pick(body, "Success", "success")
        token = _pick(data_block, "AccessToken", "accessToken", "access_token", "Token", "token")
        if success is False or not token:
            msg = _pick(body, "Message", "message", "Error", "error") or "Unknown login error"
            raise MyWhooshClientError(f"MyWhoosh login rejected: {msg}")

        whoosh_id = _pick(data_block, "WhooshId", "whooshId", "UserId", "userId")
        sess = MyWhooshSession(
            access_token=str(token),
            whoosh_id=str(whoosh_id) if whoosh_id is not None else None,
            email=email,
            saved_at=time.time(),
        )
        self.session = sess
        self._save_session(sess)
        return sess

    def ensure_session(
        self, email: str | None = None, password: str | None = None
    ) -> MyWhooshSession:
        """Return an active session from memory, disk cache, or credentials."""
        if self.session and not self.session.is_jwt_expired():
            return self.session
        cached = self.load_cached_session()
        if cached:
            return cached
        if email and password:
            return self.login(email, password)
        raise MyWhooshClientError(
            "Not authenticated with MyWhoosh. Run `mywhoosh-exporter auth mywhoosh` "
            "or provide MYWHOOSH_EMAIL and MYWHOOSH_PASSWORD."
        )

    def _auth_headers(self) -> dict[str, str]:
        if not self.session:
            raise MyWhooshClientError("MyWhoosh session is not initialized.")
        return {
            "Authorization": f"Bearer {self.session.access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def list_activities(self, *, limit: int = 10, page: int = 1) -> list[MyWhooshActivity]:
        """List recent activities from MyWhoosh (newest first)."""
        if not self.session:
            self.ensure_session()

        v2_url = f"{self.activity_base_url}/rider/profile/activities"
        activities: list[MyWhooshActivity] = []
        current_page = page
        last_error: str | None = None

        while True:
            try:
                resp = self.http.post(
                    v2_url,
                    json={"sortDate": "DESC", "page": current_page},
                    headers=self._auth_headers(),
                    timeout=REQUEST_TIMEOUT_SECONDS,
                )
            except requests.RequestException as exc:
                last_error = f"{v2_url}: {exc}"
                break

            if resp.status_code == 401:
                raise MyWhooshClientError(
                    "MyWhoosh session expired or unauthorized (HTTP 401). "
                    "Re-authenticate with `mywhoosh-exporter auth mywhoosh`."
                )

            if resp.status_code != 200:
                last_error = f"{v2_url} returned HTTP {resp.status_code}"
                break

            try:
                payload = resp.json()
            except ValueError:
                last_error = f"{v2_url} returned invalid JSON"
                break

            raw_items, total_pages = _extract_activity_list(payload)
            if not raw_items and current_page == 1:
                return []

            activities.extend(normalize_activity(item) for item in raw_items)
            if limit > 0 and len(activities) >= limit:
                return activities[:limit]
            if total_pages is None or current_page >= total_pages or not raw_items:
                return activities
            current_page += 1

        if activities:
            return activities[:limit] if limit > 0 else activities

        raise MyWhooshClientError(
            "Could not retrieve activities from MyWhoosh API"
            + (f" ({last_error}). " if last_error else ". ")
            + "If MyWhoosh changed its private web API, download the .fit file manually from "
            "https://event.mywhoosh.com/user/activities and run `mywhoosh-exporter import <file.fit>`."
        )

    def download_fit_bytes(self, activity: MyWhooshActivity) -> bytes:
        """Download raw .fit bytes for a MyWhoosh activity."""
        if not self.session:
            self.ensure_session()

        if activity.fit_url:
            try:
                # Pre-signed S3 URLs fail if an extra Bearer Authorization header is sent.
                resp = self.http.get(activity.fit_url, timeout=REQUEST_TIMEOUT_SECONDS)
                if resp.status_code == 200:
                    return _extract_fit_from_payload(resp.content)
            except requests.RequestException as exc:
                raise MyWhooshClientError(
                    f"Failed downloading FIT file from {activity.fit_url}: {exc}"
                ) from exc

        file_id = activity.activity_file_id or activity.activity_id
        download_url = f"{self.activity_base_url}/rider/profile/download-activity-file"

        try:
            resp = self.http.post(
                download_url,
                json={"fileId": file_id},
                headers=self._auth_headers(),
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            raise MyWhooshClientError(
                f"Failed requesting FIT download URL from {download_url}: {exc}"
            ) from exc

        if resp.status_code == 401:
            raise MyWhooshClientError(
                "MyWhoosh session expired or unauthorized (HTTP 401). "
                "Re-authenticate with `mywhoosh-exporter auth mywhoosh`."
            )

        if resp.status_code != 200:
            raise MyWhooshClientError(
                f"Could not download FIT file for activity {activity.activity_id} "
                f"({download_url} returned HTTP {resp.status_code}). "
                "Download it from https://event.mywhoosh.com/user/activities and run "
                "`mywhoosh-exporter import <file.fit>`."
            )

        content_type = resp.headers.get("Content-Type", "").lower()
        if "application/json" in content_type or resp.content.lstrip().startswith(b"{"):
            try:
                body = resp.json()
            except ValueError as exc:
                raise MyWhooshClientError("MyWhoosh download endpoint returned invalid JSON.") from exc

            signed_url = body.get("data") if isinstance(body.get("data"), str) else None
            if not signed_url:
                inner = body.get("data") or body.get("Data") or body
                if isinstance(inner, dict):
                    signed_url = _pick(
                        inner, "url", "Url", "fitFileUrl", "FitFileUrl", "downloadUrl", "DownloadUrl"
                    )
            if not signed_url:
                raise MyWhooshClientError(
                    f"MyWhoosh download response did not include a file URL for {file_id}."
                )

            try:
                # Do not send Bearer Authorization to the pre-signed S3 URL.
                file_resp = self.http.get(str(signed_url), timeout=REQUEST_TIMEOUT_SECONDS)
            except requests.RequestException as exc:
                raise MyWhooshClientError(f"Failed fetching FIT file from S3: {exc}") from exc

            if file_resp.status_code != 200:
                raise MyWhooshClientError(
                    f"FIT download from S3 failed with HTTP {file_resp.status_code}."
                )
            return _extract_fit_from_payload(file_resp.content)

        return _extract_fit_from_payload(resp.content)

    def download_fit_file(self, activity: MyWhooshActivity, dest_dir: Path) -> Path:
        """Download an activity FIT file to `dest_dir` and return its path."""
        fit_bytes = self.download_fit_bytes(activity)
        dest_dir.mkdir(parents=True, exist_ok=True)
        safe_id = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in activity.activity_id)
        out_path = dest_dir / f"mywhoosh_{safe_id}.fit"
        out_path.write_bytes(fit_bytes)
        return out_path

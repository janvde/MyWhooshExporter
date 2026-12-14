"""Tests for MyWhooshClient."""

import base64
import io
import json
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest

from mywhoosh_exporter.mywhoosh_client import (
    MyWhooshActivity,
    MyWhooshClient,
    MyWhooshClientError,
    MyWhooshSession,
)


class _FakeResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        json_data: Any = None,
        content: bytes = b"",
        headers: dict[str, str] | None = None,
        text: str = "",
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self.content = content
        self.headers = headers or {}
        self.text = text

    def json(self) -> Any:
        if self._json_data is None:
            raise ValueError("No JSON")
        return self._json_data


class _FakeSession:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.routes: list[tuple[str, _FakeResponse]] = []

    def add_route(self, substring: str, resp: _FakeResponse) -> None:
        self.routes.append((substring, resp))

    def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append(("POST", url, kwargs))
        for sub, resp in self.routes:
            if sub in url:
                return resp
        return _FakeResponse(status_code=404, text="Not found")

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append(("GET", url, kwargs))
        for sub, resp in self.routes:
            if sub in url:
                return resp
        return _FakeResponse(status_code=404, text="Not found")


def _make_jwt(exp_offset: int) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"HS256"}').rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(
        json.dumps({"exp": int(time.time()) + exp_offset}).encode()
    ).rstrip(b"=").decode()
    return f"{header}.{payload}.sig"


def test_login_caches_session_and_reuses_unexpired_jwt(tmp_path: Path) -> None:
    session_file = tmp_path / "mw_session.json"
    http = _FakeSession()
    jwt = _make_jwt(3600)
    http.add_route(
        "/http-service/api/login",
        _FakeResponse(
            status_code=200,
            json_data={"Success": True, "AccessToken": jwt, "WhooshId": "W42"},
        ),
    )

    client = MyWhooshClient(session_file=session_file, http_session=http)  # type: ignore[arg-type]
    sess = client.login("rider@example.com", "secret")
    assert sess.access_token == jwt
    assert sess.whoosh_id == "W42"
    assert session_file.exists()

    # Second client should load from disk without posting again
    http2 = _FakeSession()
    client2 = MyWhooshClient(session_file=session_file, http_session=http2)  # type: ignore[arg-type]
    sess2 = client2.login("rider@example.com", "secret")
    assert sess2.access_token == jwt
    assert len(http2.calls) == 0


def test_v2_list_and_download_presigned_s3_fit(tmp_path: Path) -> None:
    http = _FakeSession()
    fake_fit = b"\x0e\x10\x00\x00\x00\x00\x00\x00.FIT\x00\x00" + b"\x00" * 10
    http.add_route(
        "/v2/rider/profile/activities",
        _FakeResponse(
            status_code=200,
            json_data={
                "data": {
                    "totalPages": 1,
                    "results": [
                        {
                            "id": "act-123",
                            "activityFileId": "file-999",
                            "title": "AlUla Tempo",
                            "startDatetime": "2026-12-14T10:00:00.000Z",
                            "rideDuration": "00:30:05.000",
                            "distance": 20.5,
                            "watt": 235,
                            "heartrate": 155,
                        }
                    ],
                },
            },
        ),
    )
    http.add_route(
        "/v2/rider/profile/download-activity-file",
        _FakeResponse(
            status_code=200,
            json_data={"data": "https://s3.example.com/act-123.fit?sig=xyz"},
            headers={"Content-Type": "application/json"},
        ),
    )
    http.add_route(
        "https://s3.example.com/act-123.fit",
        _FakeResponse(status_code=200, content=fake_fit),
    )

    client = MyWhooshClient(http_session=http)  # type: ignore[arg-type]
    client.session = MyWhooshSession(access_token="tok-1")

    activities = client.list_activities(limit=5)
    assert len(activities) == 1
    assert activities[0].activity_id == "act-123"
    assert activities[0].activity_file_id == "file-999"
    assert activities[0].title == "AlUla Tempo"
    assert activities[0].duration_seconds == 1805.0
    assert activities[0].distance_meters == 20500.0

    out_file = client.download_fit_file(activities[0], tmp_path)
    assert out_file.read_bytes() == fake_fit

    # Verify download endpoint received activityFileId in POST JSON body
    dl_call = [c for c in http.calls if "download-activity-file" in c[1]][0]
    assert dl_call[0] == "POST"
    assert dl_call[2]["json"] == {"fileId": "file-999"}

    # Verify S3 request did not include Bearer Authorization header
    s3_call = [c for c in http.calls if "s3.example.com" in c[1]][0]
    assert "headers" not in s3_call[2]


def test_download_extracts_fit_from_zip(tmp_path: Path) -> None:
    http = _FakeSession()
    fake_fit = b"\x0e\x10\x00\x00\x00\x00\x00\x00.FIT\x00\x00" + b"\x00" * 10
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("ride.fit", fake_fit)

    http.add_route(
        "/v2/rider/profile/download-activity-file",
        _FakeResponse(
            status_code=200,
            content=buf.getvalue(),
            headers={"Content-Type": "application/zip"},
        ),
    )

    client = MyWhooshClient(http_session=http)  # type: ignore[arg-type]
    client.session = MyWhooshSession(access_token="tok-1")
    act = MyWhooshActivity(
        activity_id="act-zip",
        activity_file_id="file-zip",
        title="Zip Ride",
        started_at=None,
        duration_seconds=None,
        distance_meters=None,
        avg_watts=None,
        avg_hr=None,
        fit_url=None,
        raw={},
    )
    out = client.download_fit_file(act, tmp_path)
    assert out.read_bytes() == fake_fit


def test_login_failure_raises() -> None:
    http = _FakeSession()
    http.add_route(
        "/http-service/api/login",
        _FakeResponse(status_code=200, json_data={"Success": False, "Message": "Bad credentials"}),
    )
    client = MyWhooshClient(http_session=http)  # type: ignore[arg-type]
    with pytest.raises(MyWhooshClientError, match="Bad credentials"):
        client.login("a@b.com", "wrong")

"""Tests for GarminConnectClient."""

from pathlib import Path
from typing import Any

import pytest

from mywhoosh_exporter.garmin_client import GarminConnectClient, GarminUploadError


class _FakeGarminAPI:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.display_name = "TestCyclist"
        self.login_calls: list[str | None] = []
        self.upload_response: Any = {
            "detailedImportResult": {
                "uploadId": 987654,
                "failures": [],
                "successes": [{"internalId": 111}],
            }
        }
        self.upload_exc: Exception | None = None

        class _FakeClient:
            def __init__(self) -> None:
                self.dumped_to: str | None = None

            def dump(self, path: str) -> None:
                self.dumped_to = path

        self.client = _FakeClient()

    def login(self, tokenstore: str | None = None) -> tuple[None, None]:
        self.login_calls.append(tokenstore)
        return None, None

    def upload_activity(self, activity_path: str) -> Any:
        if self.upload_exc:
            raise self.upload_exc
        return self.upload_response


def test_garmin_upload_success(tmp_path: Path) -> None:
    fit_path = tmp_path / "ride.fit"
    fit_path.write_bytes(b"fit-data")
    fake_api = _FakeGarminAPI()

    client = GarminConnectClient(
        tokenstore=tmp_path / "tokens",
        email="user@example.com",
        password="pw",
        api_factory=lambda **kw: fake_api,  # type: ignore[arg-type]
    )
    result = client.upload_fit(fit_path)
    assert result.status == "uploaded"
    assert result.upload_id == 987654
    assert fake_api.login_calls == [str(tmp_path / "tokens")]


def test_garmin_duplicate_failure_payload(tmp_path: Path) -> None:
    fit_path = tmp_path / "ride.fit"
    fit_path.write_bytes(b"fit-data")
    fake_api = _FakeGarminAPI()
    fake_api.upload_response = {
        "detailedImportResult": {
            "uploadId": 123,
            "failures": [{"messages": [{"content": "Duplicate Activity"}]}],
            "successes": [],
        }
    }

    client = GarminConnectClient(
        tokenstore=tmp_path / "tokens",
        api_factory=lambda **kw: fake_api,  # type: ignore[arg-type]
    )
    result = client.upload_fit(fit_path)
    assert result.status == "duplicate"
    assert "Duplicate" in result.message


def test_garmin_409_exception_treated_as_duplicate(tmp_path: Path) -> None:
    fit_path = tmp_path / "ride.fit"
    fit_path.write_bytes(b"fit-data")
    fake_api = _FakeGarminAPI()
    fake_api.upload_exc = RuntimeError("409 Client Error: Conflict")

    client = GarminConnectClient(
        tokenstore=tmp_path / "tokens",
        api_factory=lambda **kw: fake_api,  # type: ignore[arg-type]
    )
    result = client.upload_fit(fit_path)
    assert result.status == "duplicate"


def test_garmin_rejection_raises_error(tmp_path: Path) -> None:
    fit_path = tmp_path / "ride.fit"
    fit_path.write_bytes(b"fit-data")
    fake_api = _FakeGarminAPI()
    fake_api.upload_response = {
        "detailedImportResult": {
            "uploadId": 123,
            "failures": [{"messages": [{"content": "Corrupt FIT stream"}]}],
            "successes": [],
        }
    }

    client = GarminConnectClient(
        tokenstore=tmp_path / "tokens",
        api_factory=lambda **kw: fake_api,  # type: ignore[arg-type]
    )
    with pytest.raises(GarminUploadError, match="Corrupt FIT stream"):
        client.upload_fit(fit_path)

"""Garmin Connect authentication and activity upload client."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConsentRequiredError,
    GarminConnectInvalidFileFormatError,
    GarminConnectTooManyRequestsError,
)


class GarminUploadError(RuntimeError):
    """Raised when Garmin Connect login or FIT upload fails."""


@dataclass
class GarminUploadResult:
    """Result of uploading a FIT file to Garmin Connect."""

    status: str  # "uploaded" | "duplicate"
    upload_id: str | int | None = None
    message: str = ""
    raw: Any = None


def _default_mfa_prompt() -> str:
    return input("Enter Garmin MFA code: ").strip()


def _parse_upload_response(response: Any) -> GarminUploadResult:
    """Interpret Garmin Connect upload API JSON response."""
    if not isinstance(response, dict):
        return GarminUploadResult(status="uploaded", message="Upload accepted", raw=response)

    detail = response.get("detailedImportResult")
    if isinstance(detail, dict):
        upload_id = detail.get("uploadId")
        failures = detail.get("failures") or []
        successes = detail.get("successes") or []

        if failures and not successes:
            messages: list[str] = []
            for failure in failures:
                if isinstance(failure, dict):
                    for msg_obj in failure.get("messages") or []:
                        if isinstance(msg_obj, dict) and msg_obj.get("content"):
                            messages.append(str(msg_obj["content"]))
            combined = "; ".join(messages) or "Upload failed"
            if "duplicate" in combined.lower():
                return GarminUploadResult(
                    status="duplicate",
                    upload_id=upload_id,
                    message=combined,
                    raw=response,
                )
            raise GarminUploadError(f"Garmin rejected the FIT file: {combined}")

        return GarminUploadResult(
            status="uploaded",
            upload_id=upload_id,
            message="Uploaded successfully",
            raw=response,
        )

    return GarminUploadResult(
        status="uploaded",
        upload_id=response.get("uploadId"),
        message="Upload accepted",
        raw=response,
    )


class GarminConnectClient:
    """Thin wrapper around `garminconnect.Garmin` with token caching and upload handling."""

    def __init__(
        self,
        *,
        tokenstore: Path,
        email: str | None = None,
        password: str | None = None,
        is_cn: bool = False,
        prompt_mfa: Callable[[], str] | None = None,
        api_factory: Callable[..., Garmin] = Garmin,
    ) -> None:
        self.tokenstore = tokenstore
        self.email = email
        self.password = password
        self.is_cn = is_cn
        self.prompt_mfa = prompt_mfa or _default_mfa_prompt
        self._api_factory = api_factory
        self._api: Garmin | None = None

    def login(self, *, force_fresh: bool = False) -> Garmin:
        """Authenticate using cached tokens or credentials (with MFA prompt support)."""
        api = self._api_factory(
            email=self.email,
            password=self.password,
            is_cn=self.is_cn,
            prompt_mfa=self.prompt_mfa,
        )

        token_arg: str | None = None
        if not force_fresh:
            self.tokenstore.mkdir(parents=True, exist_ok=True)
            token_arg = str(self.tokenstore)
        elif not self.email or not self.password:
            raise GarminUploadError(
                "Garmin email and password are required for a fresh login."
            )

        try:
            api.login(token_arg)
            if force_fresh:
                self.tokenstore.mkdir(parents=True, exist_ok=True)
                api.client.dump(str(self.tokenstore))
        except GarminConnectAuthenticationError as exc:
            raise GarminUploadError(
                f"Garmin authentication failed: {exc}. "
                "Run `mywhoosh-exporter auth garmin` or check GARMIN_EMAIL / GARMIN_PASSWORD."
            ) from exc
        except GarminConnectTooManyRequestsError as exc:
            raise GarminUploadError(
                f"Garmin rate-limited login attempts: {exc}. Wait a few minutes before retrying."
            ) from exc
        except Exception as exc:
            raise GarminUploadError(f"Garmin login failed: {exc}") from exc

        self._api = api
        return api

    @property
    def display_name(self) -> str | None:
        return self._api.display_name if self._api else None

    def upload_fit(self, fit_path: Path) -> GarminUploadResult:
        """Upload a .fit file to Garmin Connect."""
        if not fit_path.exists() or not fit_path.is_file():
            raise GarminUploadError(f"FIT file not found: {fit_path}")

        api = self._api or self.login()
        try:
            response = api.upload_activity(str(fit_path))
            return _parse_upload_response(response)
        except GarminConnectInvalidFileFormatError as exc:
            raise GarminUploadError(f"Invalid activity file format: {exc}") from exc
        except GarminConnectConsentRequiredError as exc:
            raise GarminUploadError(
                f"Garmin Connect account requires consent acceptance in the web app: {exc}"
            ) from exc
        except Exception as exc:
            msg = str(exc)
            if "409" in msg or "duplicate" in msg.lower():
                return GarminUploadResult(
                    status="duplicate",
                    message=msg,
                )
            raise GarminUploadError(f"Failed uploading {fit_path.name} to Garmin Connect: {exc}") from exc

"""Background watcher that syncs recent MyWhoosh rides when the app closes."""

from __future__ import annotations

import logging
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from .config import AppConfig, UploadHistory, load_config
from .fit_patcher import sha256_file
from .garmin_client import GarminConnectClient, GarminUploadError
from .mywhoosh_client import MyWhooshActivity, MyWhooshClient, MyWhooshClientError

DEFAULT_PROCESS_NAME = "MyWhoosh Indoor Cycling App"
DEFAULT_POLL_INTERVAL_SECONDS = 3.0
DEFAULT_SETTLE_SECONDS = 5.0
DEFAULT_RETRY_DELAY_SECONDS = 15.0
DEFAULT_MAX_AGE_MINUTES = 60

logger = logging.getLogger(__name__)


def is_process_running(process_name: str = DEFAULT_PROCESS_NAME) -> bool:
    """Return True if a macOS process with exact name `process_name` is running."""
    try:
        res = subprocess.run(
            ["pgrep", "-x", process_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=5,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def send_macos_notification(title: str, message: str) -> None:
    """Best-effort macOS desktop notification via osascript."""
    safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
    safe_msg = message.replace("\\", "\\\\").replace('"', '\\"')
    script = f'display notification "{safe_msg}" with title "{safe_title}"'
    try:
        subprocess.run(
            ["osascript", "-e", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def parse_activity_timestamp(raw: str | None) -> datetime | None:
    """Parse an activity timestamp string into a UTC-aware datetime."""
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def activity_completion_time(activity: MyWhooshActivity) -> datetime | None:
    """Estimate when an activity ended (started_at + duration_seconds, or started_at)."""
    start_dt = parse_activity_timestamp(activity.started_at)
    if start_dt is None:
        return None
    if activity.duration_seconds and activity.duration_seconds > 0:
        return start_dt + timedelta(seconds=activity.duration_seconds)
    return start_dt


def filter_recent_unsynced_activities(
    activities: list[MyWhooshActivity],
    history: UploadHistory,
    *,
    now: datetime,
    max_age_minutes: int = DEFAULT_MAX_AGE_MINUTES,
    session_started_at: datetime | None = None,
) -> list[MyWhooshActivity]:
    """Select unsynced activities completed recently (within `max_age_minutes` of `now`)."""
    if max_age_minutes <= 0:
        return [a for a in activities if not history.is_activity_uploaded(a.activity_id)]

    cutoff = now - timedelta(minutes=max_age_minutes)
    if session_started_at is not None:
        # Allow a 10-minute buffer before app launch detection, while still honoring max_age_minutes.
        session_cutoff = session_started_at - timedelta(minutes=10)
        if session_cutoff > cutoff:
            cutoff = session_cutoff

    selected: list[MyWhooshActivity] = []
    for act in activities:
        if history.is_activity_uploaded(act.activity_id):
            continue
        end_dt = activity_completion_time(act)
        if end_dt is None:
            continue
        if end_dt >= cutoff and end_dt <= now + timedelta(minutes=5):
            selected.append(act)
    return selected


def sync_recent_on_exit(
    *,
    config: AppConfig,
    session_started_at: datetime | None = None,
    max_age_minutes: int = DEFAULT_MAX_AGE_MINUTES,
    device: str | None = None,
    no_patch: bool = False,
    keep_temperature: bool = False,
    no_fill_stats: bool = False,
    notify: bool = True,
    now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    mw_factory: Callable[[AppConfig], MyWhooshClient] | None = None,
    garmin_factory: Callable[[AppConfig], GarminConnectClient] | None = None,
    retry_delay_seconds: float = DEFAULT_RETRY_DELAY_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    """Check MyWhoosh for newly finished activities and upload them to Garmin Connect."""
    from .fit_patcher import patch_fit_file
    import tempfile

    config.ensure_dirs()
    history = UploadHistory(config.history_file)

    def _default_mw(cfg: AppConfig) -> MyWhooshClient:
        client = MyWhooshClient(session_file=cfg.mywhoosh_session_file)
        client.ensure_session(cfg.mywhoosh_email, cfg.mywhoosh_password)
        return client

    def _default_garmin(cfg: AppConfig) -> GarminConnectClient:
        client = GarminConnectClient(
            tokenstore=cfg.garmin_tokenstore,
            email=cfg.garmin_email,
            password=cfg.garmin_password,
            is_cn=cfg.garmin_is_cn,
        )
        client.login()
        return client

    mw = (mw_factory or _default_mw)(config)
    activities = mw.list_activities(limit=10)
    recent = filter_recent_unsynced_activities(
        activities,
        history,
        now=now_fn(),
        max_age_minutes=max_age_minutes,
        session_started_at=session_started_at,
    )

    if not recent and retry_delay_seconds > 0:
        logger.info(
            "No recent unsynced activity found yet; retrying in %.0fs...",
            retry_delay_seconds,
        )
        sleep_fn(retry_delay_seconds)
        activities = mw.list_activities(limit=10)
        recent = filter_recent_unsynced_activities(
            activities,
            history,
            now=now_fn(),
            max_age_minutes=max_age_minutes,
            session_started_at=session_started_at,
        )

    if not recent:
        logger.info("No new recent MyWhoosh activities to sync.")
        return 0

    garmin = (garmin_factory or _default_garmin)(config)
    synced_count = 0

    for act in recent:
        logger.info("Syncing activity %s (%s)...", act.title, act.activity_id)
        fit_path = mw.download_fit_file(act, config.downloads_dir)
        raw_hash = sha256_file(fit_path)
        if history.is_hash_uploaded(raw_hash):
            logger.info("Skipping %s (file hash already recorded).", act.activity_id)
            continue

        with tempfile.TemporaryDirectory() as tmpdir:
            upload_path = fit_path
            if not no_patch:
                out_path = Path(tmpdir) / f"{fit_path.stem}-garmin.fit"
                patch_fit_file(
                    fit_path,
                    out_path,
                    device=device or config.default_device,
                    strip_temperature=not keep_temperature,
                    fill_missing_summary=not no_fill_stats,
                )
                upload_path = out_path
            result = garmin.upload_fit(upload_path)

        history.record_upload(
            file_hash=raw_hash,
            activity_id=act.activity_id,
            title=act.title,
            garmin_upload_id=result.upload_id,
            uploaded_at=now_fn().isoformat(),
        )
        synced_count += 1
        logger.info("Synced %s -> Garmin (%s)", act.title, result.status)
        if notify:
            send_macos_notification(
                "MyWhooshExporter",
                f"Synced '{act.title}' to Garmin Connect ({result.status}).",
            )

    return synced_count


def watch_loop(
    *,
    env_file: Path | None = None,
    process_name: str = DEFAULT_PROCESS_NAME,
    poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    settle_seconds: float = DEFAULT_SETTLE_SECONDS,
    retry_delay_seconds: float = DEFAULT_RETRY_DELAY_SECONDS,
    max_age_minutes: int = DEFAULT_MAX_AGE_MINUTES,
    device: str | None = None,
    no_patch: bool = False,
    keep_temperature: bool = False,
    no_fill_stats: bool = False,
    notify: bool = True,
    is_running_fn: Callable[[str], bool] = is_process_running,
    sleep_fn: Callable[[float], None] = time.sleep,
    sync_fn: Callable[..., int] = sync_recent_on_exit,
    max_iterations: int | None = None,
) -> None:
    """Monitor `process_name` and trigger a sync whenever it exits."""
    was_running = is_running_fn(process_name)
    session_started_at: datetime | None = (
        datetime.now(timezone.utc) if was_running else None
    )
    logger.info(
        "Watching '%s' (currently %s, poll=%.1fs, max_age=%dm)",
        process_name,
        "running" if was_running else "not running",
        poll_interval,
        max_age_minutes,
    )

    iterations = 0
    while max_iterations is None or iterations < max_iterations:
        sleep_fn(poll_interval)
        iterations += 1

        running = is_running_fn(process_name)
        if running and not was_running:
            session_started_at = datetime.now(timezone.utc)
            logger.info("Detected '%s' launch.", process_name)
        elif not running and was_running:
            logger.info(
                "Detected '%s' exit; waiting %.1fs before checking activities...",
                process_name,
                settle_seconds,
            )
            if settle_seconds > 0:
                sleep_fn(settle_seconds)
            try:
                config = load_config(env_file)
                sync_fn(
                    config=config,
                    session_started_at=session_started_at,
                    max_age_minutes=max_age_minutes,
                    device=device,
                    no_patch=no_patch,
                    keep_temperature=keep_temperature,
                    no_fill_stats=no_fill_stats,
                    notify=notify,
                    retry_delay_seconds=retry_delay_seconds,
                    sleep_fn=sleep_fn,
                )
            except (MyWhooshClientError, GarminUploadError, Exception) as exc:
                logger.error("Auto-sync after MyWhoosh exit failed: %s", exc)
                if notify:
                    send_macos_notification("MyWhooshExporter Error", str(exc)[:180])
            session_started_at = None

        was_running = running

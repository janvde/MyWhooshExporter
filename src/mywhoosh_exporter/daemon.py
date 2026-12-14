"""macOS LaunchAgent management for running `mywhoosh-exporter watch` at login."""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path

from .config import AppConfig
from .watcher import DEFAULT_MAX_AGE_MINUTES, DEFAULT_POLL_INTERVAL_SECONDS, DEFAULT_SETTLE_SECONDS

LAUNCHD_LABEL = "com.mywhoosh-exporter.watch"


def default_plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"


def build_launchd_plist(
    *,
    config: AppConfig,
    python_executable: str | None = None,
    env_file: Path | None = None,
    max_age_minutes: int = DEFAULT_MAX_AGE_MINUTES,
    poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    settle_seconds: float = DEFAULT_SETTLE_SECONDS,
    device: str | None = None,
    no_patch: bool = False,
    notify: bool = True,
) -> dict[str, object]:
    """Build the launchd property list dictionary for the background watcher."""
    py_exe = python_executable or sys.executable
    args = [py_exe, "-m", "mywhoosh_exporter"]
    if env_file is not None:
        args.extend(["--env-file", str(env_file.expanduser().resolve())])
    args.extend(
        [
            "watch",
            "--max-age-minutes",
            str(max_age_minutes),
            "--poll-interval",
            str(poll_interval),
            "--settle-seconds",
            str(settle_seconds),
        ]
    )
    if device:
        args.extend(["--device", device])
    if no_patch:
        args.append("--no-patch")
    if not notify:
        args.append("--no-notify")

    log_path = str(config.config_dir / "watch.log")
    env_vars: dict[str, str] = {
        "MYWHOOSH_EXPORTER_HOME": str(config.config_dir),
        "PYTHONUNBUFFERED": "1",
    }

    return {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": args,
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": log_path,
        "StandardErrorPath": log_path,
        "EnvironmentVariables": env_vars,
    }


def install_launch_agent(
    *,
    config: AppConfig,
    plist_path: Path | None = None,
    env_file: Path | None = None,
    max_age_minutes: int = DEFAULT_MAX_AGE_MINUTES,
    poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    settle_seconds: float = DEFAULT_SETTLE_SECONDS,
    device: str | None = None,
    no_patch: bool = False,
    notify: bool = True,
    run_launchctl: bool = True,
) -> Path:
    """Write the LaunchAgent plist and bootstrap it with launchctl."""
    config.ensure_dirs()
    target = plist_path or default_plist_path()
    target.parent.mkdir(parents=True, exist_ok=True)

    plist_dict = build_launchd_plist(
        config=config,
        env_file=env_file,
        max_age_minutes=max_age_minutes,
        poll_interval=poll_interval,
        settle_seconds=settle_seconds,
        device=device,
        no_patch=no_patch,
        notify=notify,
    )
    with target.open("wb") as fh:
        plistlib.dump(plist_dict, fh)

    if run_launchctl:
        domain = f"gui/{os.getuid()}"
        service_target = f"{domain}/{LAUNCHD_LABEL}"
        bootout = subprocess.run(
            ["launchctl", "bootout", service_target],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if bootout.returncode == 0:
            # Wait briefly for launchd to finish tearing down the previous service.
            for _ in range(20):
                probe = subprocess.run(
                    ["launchctl", "print", service_target],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                if probe.returncode != 0:
                    break
                time.sleep(0.1)

        res = subprocess.run(
            ["launchctl", "bootstrap", domain, str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            time.sleep(0.5)
            res = subprocess.run(
                ["launchctl", "bootstrap", domain, str(target)],
                capture_output=True,
                text=True,
                check=False,
            )
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()
            raise RuntimeError(f"launchctl bootstrap failed: {detail}")

    return target


def uninstall_launch_agent(
    *,
    plist_path: Path | None = None,
    run_launchctl: bool = True,
) -> bool:
    """Unload and remove the LaunchAgent plist. Returns True if plist existed."""
    target = plist_path or default_plist_path()
    if run_launchctl:
        domain = f"gui/{os.getuid()}"
        subprocess.run(
            ["launchctl", "bootout", f"{domain}/{LAUNCHD_LABEL}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    if target.exists():
        target.unlink()
        return True
    return False


def launch_agent_status(plist_path: Path | None = None) -> tuple[bool, bool]:
    """Return (plist_installed, is_loaded_in_launchctl)."""
    target = plist_path or default_plist_path()
    installed = target.exists()
    domain = f"gui/{os.getuid()}"
    res = subprocess.run(
        ["launchctl", "print", f"{domain}/{LAUNCHD_LABEL}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return installed, res.returncode == 0

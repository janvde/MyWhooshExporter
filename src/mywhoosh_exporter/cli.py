"""Command-line interface for MyWhooshExporter."""

from __future__ import annotations

import argparse
import getpass
import logging
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from . import __version__
from .config import (
    GARMIN_DEVICE_PROFILES,
    AppConfig,
    UploadHistory,
    load_config,
)
from .daemon import (
    default_plist_path,
    install_launch_agent,
    launch_agent_status,
    uninstall_launch_agent,
)
from .fit_patcher import FitPatchError, PatchSummary, patch_fit_file, sha256_file
from .garmin_client import GarminConnectClient, GarminUploadError, GarminUploadResult
from .mywhoosh_client import MyWhooshActivity, MyWhooshClient, MyWhooshClientError
from .watcher import (
    DEFAULT_MAX_AGE_MINUTES,
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_PROCESS_NAME,
    DEFAULT_RETRY_DELAY_SECONDS,
    DEFAULT_SETTLE_SECONDS,
    watch_loop,
)

console = Console()
err_console = Console(stderr=True)


def _format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:d}:{s:02d}"


def _format_distance_km(meters: float | None) -> str:
    if meters is None:
        return "-"
    return f"{meters / 1000:.2f} km"


def _prompt_credentials(
    service: str,
    existing_email: str | None,
    existing_password: str | None,
) -> tuple[str, str]:
    email = existing_email or console.input(f"[bold]{service} email:[/bold] ").strip()
    password = existing_password or getpass.getpass(f"{service} password: ")
    if not email or not password:
        raise ValueError(f"{service} email and password are required.")
    return email, password


def _print_patch_summary(summary: PatchSummary) -> None:
    lines = [
        f"Output: [cyan]{summary.output_path}[/cyan]",
        f"Device: {summary.original_manufacturer or '?'} / {summary.original_product_name or summary.original_product or '?'} "
        f"-> [green]{summary.target_device}[/green] (product {summary.target_product_id})",
        f"Records: {summary.record_count}",
    ]
    if summary.stripped_temperature_records:
        lines.append(f"Stripped temperature from {summary.stripped_temperature_records} records")
    if summary.inserted_device_info:
        lines.append("Inserted primary DeviceInfo message (device_index=0)")
    if summary.filled_fields:
        lines.append(f"Filled missing summary metrics: {', '.join(summary.filled_fields)}")
    console.print(Panel("\n".join(lines), title="FIT Patch Summary", border_style="cyan"))


def _print_activities_table(
    activities: list[MyWhooshActivity],
    history: UploadHistory,
) -> None:
    table = Table(title="MyWhoosh Activities")
    table.add_column("#", justify="right", style="bold")
    table.add_column("ID", style="dim")
    table.add_column("Date")
    table.add_column("Title")
    table.add_column("Duration", justify="right")
    table.add_column("Distance", justify="right")
    table.add_column("Avg W", justify="right")
    table.add_column("Avg HR", justify="right")
    table.add_column("Synced", justify="center")

    for idx, act in enumerate(activities, start=1):
        synced = "[green]yes[/green]" if history.is_activity_uploaded(act.activity_id) else "no"
        table.add_row(
            str(idx),
            act.activity_id,
            (act.started_at or "-")[:19].replace("T", " "),
            act.title,
            _format_duration(act.duration_seconds),
            _format_distance_km(act.distance_meters),
            f"{int(round(act.avg_watts))}" if act.avg_watts is not None else "-",
            f"{int(round(act.avg_hr))}" if act.avg_hr is not None else "-",
            synced,
        )
    console.print(table)


def _ensure_mywhoosh(config: AppConfig, *, force_fresh: bool = False) -> MyWhooshClient:
    client = MyWhooshClient(session_file=config.mywhoosh_session_file)
    if not force_fresh and client.load_cached_session():
        return client
    email, password = _prompt_credentials(
        "MyWhoosh", config.mywhoosh_email, config.mywhoosh_password
    )
    client.login(email, password, force=force_fresh)
    return client


def _ensure_garmin(config: AppConfig, *, force_fresh: bool = False) -> GarminConnectClient:
    def prompt_mfa() -> str:
        return console.input("[bold yellow]Garmin MFA code:[/bold yellow] ").strip()

    has_tokens = config.garmin_tokenstore.exists() and any(config.garmin_tokenstore.iterdir())
    email = config.garmin_email
    password = config.garmin_password

    if force_fresh or not has_tokens:
        if not email or not password:
            email, password = _prompt_credentials("Garmin Connect", email, password)

    client = GarminConnectClient(
        tokenstore=config.garmin_tokenstore,
        email=email,
        password=password,
        is_cn=config.garmin_is_cn,
        prompt_mfa=prompt_mfa,
    )
    client.login(force_fresh=force_fresh)
    return client


def _process_and_upload(
    *,
    fit_path: Path,
    config: AppConfig,
    history: UploadHistory,
    garmin: GarminConnectClient | None,
    activity_id: str | None = None,
    title: str | None = None,
    no_patch: bool = False,
    device: str | None = None,
    keep_temperature: bool = False,
    no_fill_stats: bool = False,
    output_path: Path | None = None,
    dry_run: bool = False,
    force: bool = False,
) -> bool:
    """Patch (optional) and upload a FIT file. Returns True if uploaded or dry-run succeeded."""
    raw_hash = sha256_file(fit_path)

    if not force and not dry_run:
        if activity_id and history.is_activity_uploaded(activity_id):
            console.print(f"[yellow]Skipping activity {activity_id} (already uploaded). Use --force to re-upload.[/yellow]")
            return False
        if history.is_hash_uploaded(raw_hash):
            console.print(f"[yellow]Skipping {fit_path.name} (file already uploaded). Use --force to re-upload.[/yellow]")
            return False

    with tempfile.TemporaryDirectory() as tmpdir:
        upload_path = fit_path
        if not no_patch:
            target_out = output_path or (Path(tmpdir) / f"{fit_path.stem}-garmin.fit")
            summary = patch_fit_file(
                fit_path,
                target_out,
                device=device or config.default_device,
                strip_temperature=not keep_temperature,
                fill_missing_summary=not no_fill_stats,
            )
            _print_patch_summary(summary)
            upload_path = summary.output_path
        elif output_path:
            output_path.write_bytes(fit_path.read_bytes())
            upload_path = output_path

        if dry_run:
            console.print(f"[cyan]Dry run:[/cyan] would upload [bold]{upload_path.name}[/bold] to Garmin Connect.")
            return True

        assert garmin is not None
        result: GarminUploadResult = garmin.upload_fit(upload_path)

    if result.status == "duplicate":
        console.print(f"[yellow]Garmin reported duplicate activity:[/yellow] {result.message}")
    else:
        console.print(
            f"[bold green]Uploaded to Garmin Connect![/bold green] "
            + (f"(uploadId={result.upload_id})" if result.upload_id else "")
        )

    history.record_upload(
        file_hash=raw_hash,
        activity_id=activity_id,
        title=title or fit_path.stem,
        garmin_upload_id=result.upload_id,
        uploaded_at=datetime.now(timezone.utc).isoformat(),
    )
    return True


def _cmd_patch(args: argparse.Namespace, config: AppConfig) -> int:
    summary = patch_fit_file(
        Path(args.file).expanduser(),
        Path(args.output).expanduser() if args.output else None,
        device=args.device or config.default_device,
        strip_temperature=not args.keep_temperature,
        fill_missing_summary=not args.no_fill_stats,
    )
    _print_patch_summary(summary)
    return 0


def _cmd_import(args: argparse.Namespace, config: AppConfig) -> int:
    fit_path = Path(args.file).expanduser()
    if not fit_path.exists():
        raise FitPatchError(f"File not found: {fit_path}")

    config.ensure_dirs()
    history = UploadHistory(config.history_file)
    garmin = None if args.dry_run else _ensure_garmin(config)

    _process_and_upload(
        fit_path=fit_path,
        config=config,
        history=history,
        garmin=garmin,
        title=fit_path.stem,
        no_patch=args.no_patch,
        device=args.device,
        keep_temperature=args.keep_temperature,
        no_fill_stats=args.no_fill_stats,
        output_path=Path(args.output).expanduser() if args.output else None,
        dry_run=args.dry_run,
        force=args.force,
    )
    return 0


def _cmd_list(args: argparse.Namespace, config: AppConfig) -> int:
    config.ensure_dirs()
    history = UploadHistory(config.history_file)
    mw = _ensure_mywhoosh(config)
    activities = mw.list_activities(limit=args.limit)
    if not activities:
        console.print("[yellow]No MyWhoosh activities found.[/yellow]")
        return 0
    _print_activities_table(activities, history)
    return 0


def _select_activities(
    activities: list[MyWhooshActivity],
    history: UploadHistory,
    args: argparse.Namespace,
) -> list[MyWhooshActivity]:
    if args.activity_id:
        for act in activities:
            if act.activity_id == args.activity_id or act.activity_file_id == args.activity_id:
                return [act]
        return [
            MyWhooshActivity(
                activity_id=args.activity_id,
                activity_file_id=args.activity_id,
                title=f"MyWhoosh Ride {args.activity_id}",
                started_at=None,
                duration_seconds=None,
                distance_meters=None,
                avg_watts=None,
                avg_hr=None,
                fit_url=None,
                raw={},
            )
        ]

    if args.interactive:
        _print_activities_table(activities, history)
        raw_choice = console.input(
            "[bold]Enter activity # to import (e.g. 1 or 1,2):[/bold] "
        ).strip()
        selected: list[MyWhooshActivity] = []
        for token in raw_choice.split(","):
            token = token.strip()
            if not token:
                continue
            idx = int(token) - 1
            if idx < 0 or idx >= len(activities):
                raise ValueError(f"Invalid selection index: {token}")
            selected.append(activities[idx])
        return selected

    if args.all_recent:
        candidates = (
            activities
            if args.force
            else [a for a in activities if not history.is_activity_uploaded(a.activity_id)]
        )
        return candidates

    # Default: pick latest `count` rides (skipping already-uploaded unless --force)
    if args.force:
        return activities[: args.count]
    pending = [a for a in activities if not history.is_activity_uploaded(a.activity_id)]
    return pending[: args.count]


def _cmd_sync(args: argparse.Namespace, config: AppConfig) -> int:
    config.ensure_dirs()
    history = UploadHistory(config.history_file)
    mw = _ensure_mywhoosh(config)

    activities = mw.list_activities(limit=args.limit)
    selected = _select_activities(activities, history, args)
    if not selected:
        console.print("[green]All recent MyWhoosh activities are already synced.[/green]")
        return 0

    garmin = None if args.dry_run else _ensure_garmin(config)
    for act in selected:
        console.print(f"\n[bold]Downloading:[/bold] {act.title} ({act.activity_id})")
        fit_path = mw.download_fit_file(act, config.downloads_dir)
        _process_and_upload(
            fit_path=fit_path,
            config=config,
            history=history,
            garmin=garmin,
            activity_id=act.activity_id,
            title=act.title,
            no_patch=args.no_patch,
            device=args.device,
            keep_temperature=args.keep_temperature,
            no_fill_stats=args.no_fill_stats,
            dry_run=args.dry_run,
            force=args.force,
        )
    return 0


def _cmd_auth(args: argparse.Namespace, config: AppConfig) -> int:
    config.ensure_dirs()
    if args.provider == "garmin":
        client = _ensure_garmin(config, force_fresh=args.fresh)
        console.print(
            f"[bold green]Garmin Connect authenticated[/bold green]"
            + (f" as {client.display_name}" if client.display_name else "")
            + f" (tokens cached in {config.garmin_tokenstore})"
        )
        return 0

    if args.provider == "mywhoosh":
        mw = _ensure_mywhoosh(config, force_fresh=args.fresh)
        whoosh_id = mw.session.whoosh_id if mw.session else None
        console.print(
            f"[bold green]MyWhoosh authenticated[/bold green]"
            + (f" (WhooshId={whoosh_id})" if whoosh_id else "")
            + f" (session cached in {config.mywhoosh_session_file})"
        )
        return 0

    raise ValueError(f"Unknown provider: {args.provider}")


def _cmd_watch(args: argparse.Namespace, config: AppConfig) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )
    watch_loop(
        env_file=args.env_file,
        process_name=args.process_name,
        poll_interval=args.poll_interval,
        settle_seconds=args.settle_seconds,
        retry_delay_seconds=args.retry_delay,
        max_age_minutes=args.max_age_minutes,
        device=args.device,
        no_patch=args.no_patch,
        keep_temperature=args.keep_temperature,
        no_fill_stats=args.no_fill_stats,
        notify=not args.no_notify,
    )
    return 0


def _cmd_daemon(args: argparse.Namespace, config: AppConfig) -> int:
    if args.daemon_action == "install":
        plist_path = install_launch_agent(
            config=config,
            env_file=args.env_file,
            max_age_minutes=args.max_age_minutes,
            poll_interval=args.poll_interval,
            settle_seconds=args.settle_seconds,
            device=args.device,
            no_patch=args.no_patch,
            notify=not args.no_notify,
        )
        console.print(
            f"[bold green]LaunchAgent installed and started:[/bold green] {plist_path}\n"
            f"Logs: [cyan]{config.config_dir / 'watch.log'}[/cyan]"
        )
        return 0

    if args.daemon_action == "uninstall":
        removed = uninstall_launch_agent()
        if removed:
            console.print("[green]LaunchAgent stopped and removed.[/green]")
        else:
            console.print("[yellow]LaunchAgent was not installed.[/yellow]")
        return 0

    if args.daemon_action == "status":
        plist_path = default_plist_path()
        installed, loaded = launch_agent_status(plist_path)
        table = Table(title="Background Watcher Status")
        table.add_column("Property", style="bold")
        table.add_column("Value")
        table.add_row("Plist path", str(plist_path))
        table.add_row("Installed", "[green]yes[/green]" if installed else "no")
        table.add_row("Running (launchctl)", "[green]yes[/green]" if loaded else "no")
        table.add_row("Log file", str(config.config_dir / "watch.log"))
        console.print(table)
        return 0

    raise ValueError(f"Unknown daemon action: {args.daemon_action}")


def _cmd_status(config: AppConfig) -> int:
    history = UploadHistory(config.history_file)
    has_garmin = config.garmin_tokenstore.exists() and any(config.garmin_tokenstore.iterdir())
    has_mw = config.mywhoosh_session_file.exists()

    table = Table(title="MyWhooshExporter Status")
    table.add_column("Setting", style="bold")
    table.add_column("Value")
    table.add_row("Version", __version__)
    table.add_row("Config dir", str(config.config_dir))
    table.add_row("Default Garmin device", config.default_device)
    table.add_row("Garmin region", "China (garmin.cn)" if config.garmin_is_cn else "Global (garmin.com)")
    table.add_row("Garmin session cached", "[green]yes[/green]" if has_garmin else "no")
    table.add_row("MyWhoosh session cached", "[green]yes[/green]" if has_mw else "no")
    table.add_row("Tracked uploads", str(len(history._data["hashes"])))
    console.print(table)
    return 0


def _add_patch_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--device",
        choices=sorted(GARMIN_DEVICE_PROFILES),
        help="Garmin device profile to write into FIT metadata (default from config: edge_840).",
    )
    parser.add_argument(
        "--keep-temperature",
        action="store_true",
        help="Keep original temperature values instead of stripping bogus MyWhoosh temperatures.",
    )
    parser.add_argument(
        "--no-fill-stats",
        action="store_true",
        help="Do not backfill missing Session/Lap average/max power, HR, or cadence.",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mywhoosh-exporter",
        description="Import MyWhoosh cycling activities into Garmin Connect.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--env-file", type=Path, help="Optional path to a .env file.")

    sub = parser.add_subparsers(dest="command", required=True)

    p_import = sub.add_parser("import", help="Patch (optional) and upload a local .fit file to Garmin Connect.")
    p_import.add_argument("file", help="Path to local .fit file downloaded from MyWhoosh.")
    p_import.add_argument("--no-patch", action="store_true", help="Upload raw .fit without rewriting device metadata.")
    p_import.add_argument("-o", "--output", help="Also save the patched .fit file to this path.")
    p_import.add_argument("--dry-run", action="store_true", help="Patch and inspect without uploading.")
    p_import.add_argument("--force", action="store_true", help="Upload even if file hash is already in local history.")
    _add_patch_options(p_import)

    p_patch = sub.add_parser("patch", help="Patch a local .fit file for Garmin without uploading.")
    p_patch.add_argument("file", help="Input .fit file.")
    p_patch.add_argument("-o", "--output", help="Output .fit file (default: <name>-garmin.fit).")
    _add_patch_options(p_patch)

    p_list = sub.add_parser("list", help="List recent activities from your MyWhoosh account.")
    p_list.add_argument("--limit", type=int, default=10, help="Number of recent activities to fetch (default: 10).")

    p_sync = sub.add_parser("sync", help="Download activity .fit file(s) from MyWhoosh and upload to Garmin Connect.")
    p_sync.add_argument("--limit", type=int, default=10, help="Number of recent activities to fetch (default: 10).")
    p_sync.add_argument("--count", type=int, default=1, help="Number of latest unsynced activities to import (default: 1).")
    p_sync.add_argument("--all-recent", action="store_true", help="Sync all unsynced activities up to --limit.")
    p_sync.add_argument("--activity-id", help="Import a specific MyWhoosh activity ID.")
    p_sync.add_argument("-i", "--interactive", action="store_true", help="Interactively pick activities from a list.")
    p_sync.add_argument("--no-patch", action="store_true", help="Upload raw .fit without rewriting device metadata.")
    p_sync.add_argument("--dry-run", action="store_true", help="Download and patch without uploading to Garmin.")
    p_sync.add_argument("--force", action="store_true", help="Re-upload even if already tracked locally.")
    _add_patch_options(p_sync)

    p_auth = sub.add_parser("auth", help="Authenticate and cache tokens for Garmin Connect or MyWhoosh.")
    p_auth.add_argument("provider", choices=["garmin", "mywhoosh"], help="Service to authenticate.")
    p_auth.add_argument("--fresh", action="store_true", help="Ignore cached tokens and force a fresh login.")

    sub.add_parser("status", help="Show configuration paths and cached session status.")

    p_watch = sub.add_parser(
        "watch",
        help="Watch for MyWhoosh app exit and sync any newly finished activity.",
    )
    p_watch.add_argument(
        "--process-name",
        default=DEFAULT_PROCESS_NAME,
        help=f"macOS process name to monitor (default: '{DEFAULT_PROCESS_NAME}').",
    )
    p_watch.add_argument(
        "--poll-interval",
        type=float,
        default=DEFAULT_POLL_INTERVAL_SECONDS,
        help=f"Seconds between process checks (default: {DEFAULT_POLL_INTERVAL_SECONDS}).",
    )
    p_watch.add_argument(
        "--settle-seconds",
        type=float,
        default=DEFAULT_SETTLE_SECONDS,
        help=f"Seconds to wait after MyWhoosh quits before checking API (default: {DEFAULT_SETTLE_SECONDS}).",
    )
    p_watch.add_argument(
        "--retry-delay",
        type=float,
        default=DEFAULT_RETRY_DELAY_SECONDS,
        help=f"Retry delay in seconds if no new activity appears on first check (default: {DEFAULT_RETRY_DELAY_SECONDS}).",
    )
    p_watch.add_argument(
        "--max-age-minutes",
        type=int,
        default=DEFAULT_MAX_AGE_MINUTES,
        help=f"Only sync unsynced rides finished within this many minutes (default: {DEFAULT_MAX_AGE_MINUTES}, 0=any).",
    )
    p_watch.add_argument("--no-patch", action="store_true", help="Upload raw .fit without rewriting device metadata.")
    p_watch.add_argument("--no-notify", action="store_true", help="Disable macOS desktop notifications.")
    _add_patch_options(p_watch)

    p_daemon = sub.add_parser(
        "daemon",
        help="Install, uninstall, or check the macOS LaunchAgent background watcher.",
    )
    daemon_sub = p_daemon.add_subparsers(dest="daemon_action", required=True)
    p_d_install = daemon_sub.add_parser("install", help="Install and start the background LaunchAgent.")
    p_d_install.add_argument(
        "--max-age-minutes",
        type=int,
        default=DEFAULT_MAX_AGE_MINUTES,
        help=f"Only sync unsynced rides finished within this many minutes (default: {DEFAULT_MAX_AGE_MINUTES}).",
    )
    p_d_install.add_argument(
        "--poll-interval",
        type=float,
        default=DEFAULT_POLL_INTERVAL_SECONDS,
        help=f"Seconds between process checks (default: {DEFAULT_POLL_INTERVAL_SECONDS}).",
    )
    p_d_install.add_argument(
        "--settle-seconds",
        type=float,
        default=DEFAULT_SETTLE_SECONDS,
        help=f"Seconds to wait after quit before checking API (default: {DEFAULT_SETTLE_SECONDS}).",
    )
    p_d_install.add_argument("--no-patch", action="store_true", help="Upload raw .fit without rewriting device metadata.")
    p_d_install.add_argument("--no-notify", action="store_true", help="Disable macOS desktop notifications.")
    p_d_install.add_argument(
        "--device",
        choices=sorted(GARMIN_DEVICE_PROFILES),
        help="Garmin device profile to write into FIT metadata.",
    )
    daemon_sub.add_parser("uninstall", help="Stop and remove the background LaunchAgent.")
    daemon_sub.add_parser("status", help="Check whether the background LaunchAgent is running.")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config = load_config(args.env_file)

    try:
        if args.command == "patch":
            return _cmd_patch(args, config)
        if args.command == "import":
            return _cmd_import(args, config)
        if args.command == "list":
            return _cmd_list(args, config)
        if args.command == "sync":
            return _cmd_sync(args, config)
        if args.command == "auth":
            return _cmd_auth(args, config)
        if args.command == "status":
            return _cmd_status(config)
        if args.command == "watch":
            return _cmd_watch(args, config)
        if args.command == "daemon":
            return _cmd_daemon(args, config)
    except (FitPatchError, MyWhooshClientError, GarminUploadError, RuntimeError, ValueError) as exc:
        err_console.print(f"[bold red]Error:[/bold red] {exc}")
        return 1
    except KeyboardInterrupt:
        err_console.print("\n[yellow]Cancelled.[/yellow]")
        return 130

    return 0


if __name__ == "__main__":
    sys.exit(main())

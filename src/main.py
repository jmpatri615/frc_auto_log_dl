from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

from rich.console import Console

from .config import AppConfig, load_config, parse_args
from .download_tracker import DownloadTracker
from .nt_monitor import RobotState, RobotStateMonitor
from .sftp_downloader import LogDownloader

console = Console()


def format_size(size_bytes: int) -> str:
    """Format byte count as human-readable string."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    else:
        return f"{size_bytes / (1024 * 1024):.1f} MB"


def do_download(config: AppConfig, tracker: DownloadTracker, *, ignore_tracker: bool = False) -> None:
    """Connect via SFTP and download new log files."""
    downloader = LogDownloader(
        roborio=config.roborio,
        remote_paths=config.download.remote_paths,
        file_extensions=config.download.file_extensions,
        local_dir=config.download.local_dir,
        tracker=tracker,
    )

    if not downloader.connect_with_retry():
        console.print("[red]Failed to connect via SFTP after retries[/red]")
        return

    try:
        if ignore_tracker:
            files = downloader.list_remote_files()
        else:
            files = downloader.list_new_files()

        if not files:
            console.print("[dim]No new log files found[/dim]")
            return

        console.print(f"Downloading {len(files)} log file(s)...")
        downloaded = downloader.download_files(files, ignore_tracker=ignore_tracker)

        total_size = sum(f.size for f in files)
        console.print(
            f"Downloaded {len(downloaded)} file(s) "
            f"({format_size(total_size)}) \u2192 {config.download.local_dir}/"
        )
    finally:
        downloader.disconnect()


def do_list(config: AppConfig) -> None:
    """List available log files on the roboRIO."""
    tracker = DownloadTracker(Path(config.download.tracker_file))
    downloader = LogDownloader(
        roborio=config.roborio,
        remote_paths=config.download.remote_paths,
        file_extensions=config.download.file_extensions,
        local_dir=config.download.local_dir,
        tracker=tracker,
    )

    if not downloader.connect_with_retry():
        console.print("[red]Failed to connect via SFTP[/red]")
        return

    try:
        files = downloader.list_remote_files()
        if not files:
            console.print("[dim]No log files found on roboRIO[/dim]")
            return

        console.print(f"\n[bold]Log files on roboRIO ({len(files)}):[/bold]")
        for f in files:
            status = (
                "[green]\u2713[/green]"
                if tracker.is_downloaded(f.remote_path, f.filename, f.size)
                else "[dim]\u00b7[/dim]"
            )
            console.print(f"  {status} {f.full_path}  [dim]({format_size(f.size)})[/dim]")
    finally:
        downloader.disconnect()


def run_monitor(config: AppConfig, tracker: DownloadTracker) -> None:
    """Main monitoring loop — watch for enabled->disabled and download logs."""
    download_event = threading.Event()

    monitor = RobotStateMonitor(
        team_number=config.team_number,
        roborio_address=config.roborio.address,
        enabled_key=config.networktables.enabled_key,
    )

    def on_disabled() -> None:
        download_event.set()

    def on_state_change(state: RobotState) -> None:
        timestamp = time.strftime("%H:%M:%S")
        if state == RobotState.DISCONNECTED:
            console.print(f"[{timestamp}] [yellow]Disconnected from roboRIO[/yellow]")
        elif state == RobotState.CONNECTED_DISABLED:
            console.print(f"[{timestamp}] Robot state: [blue]Disabled[/blue]")
        elif state == RobotState.CONNECTED_ENABLED:
            console.print(f"[{timestamp}] Robot state: [green]Enabled[/green]")

    monitor.on_disabled(on_disabled)
    monitor.on_state_change(on_state_change)

    timestamp = time.strftime("%H:%M:%S")
    console.print(f"[{timestamp}] Connecting to roboRIO...")
    monitor.start()

    try:
        while True:
            # Wait for a disable event or periodic check
            triggered = download_event.wait(timeout=1.0)
            if not triggered:
                continue

            download_event.clear()

            # Debounce: wait for the configured delay
            delay = config.networktables.download_delay
            timestamp = time.strftime("%H:%M:%S")
            console.print(f"[{timestamp}] Waiting {delay:.0f}s for logs to flush...")
            time.sleep(delay)

            # If the robot got re-enabled during the delay, skip
            if monitor.is_robot_enabled():
                continue

            timestamp = time.strftime("%H:%M:%S")
            console.print(f"[{timestamp}] Downloading logs...")
            try:
                do_download(config, tracker)
            except Exception as e:
                console.print(f"[red]Download failed: {e}[/red]")

            timestamp = time.strftime("%H:%M:%S")
            console.print(f"[{timestamp}] Monitoring for next enable/disable cycle...")
    except KeyboardInterrupt:
        console.print("\n[dim]Shutting down...[/dim]")
    finally:
        monitor.stop()


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    config = load_config(args.config)

    console.print(
        f"[bold]\\[logDownloader][/bold] Team {config.team_number} | "
        f"roboRIO: {config.roborio.address}"
    )

    tracker = DownloadTracker(Path(config.download.tracker_file))

    if args.list:
        do_list(config)
        return

    if args.once or args.download_all:
        do_download(config, tracker, ignore_tracker=args.download_all)
        return

    # Default: continuous monitoring mode
    run_monitor(config, tracker)


if __name__ == "__main__":
    main()

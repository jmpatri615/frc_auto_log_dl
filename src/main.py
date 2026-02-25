from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

from rich.console import Console

from .config import AppConfig, CameraConfig, load_config, parse_args
from .download_tracker import DownloadTracker
from .local_downloader import LocalDownloader
from .nt_monitor import RobotState, RobotStateMonitor
from .sftp_downloader import FileChange, LogDownloader
from .wpilog_splitter import WpilogSplitter

console = Console()


def _is_idle_file(filename: str, idle_suffix: str) -> bool:
    """Return True if the filename stem ends with the idle suffix.

    Handles WPILib multi-part log files (e.g. ``name-disabled.3.wpilog``)
    by stripping the numeric part suffix before checking.
    """
    if not idle_suffix:
        return False
    stem = Path(filename).stem
    # Strip WPILib multi-part suffix (.2, .3, etc.)
    base, _, part = stem.rpartition(".")
    if base and part.isdigit():
        stem = base
    return stem.endswith(idle_suffix)


def format_size(size_bytes: int) -> str:
    """Format byte count as human-readable string."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    else:
        return f"{size_bytes / (1024 * 1024):.1f} MB"


# ── Post-download splitting ──────────────────────────────────────────────────

def _split_downloaded(
    downloaded: list[Path], splitter: WpilogSplitter,
) -> None:
    """Split any multi-session wpilog files among the just-downloaded files."""
    for path in downloaded:
        if path.suffix != ".wpilog":
            continue
        if splitter.is_session_file(path.name):
            continue
        console.print(f"Splitting [bold]{path.name}[/bold] into sessions...")
        splitter.process_wpilog(path)


# ── Download orchestration ───────────────────────────────────────────────────

def do_download(
    config: AppConfig,
    tracker: DownloadTracker,
    splitter: WpilogSplitter,
    *,
    ignore_tracker: bool = False,
) -> None:
    """Download new log files via SFTP or local copy depending on config mode."""
    if config.download.mode == "local":
        _do_download_local(config, tracker, splitter, ignore_tracker=ignore_tracker)
    else:
        _do_download_sftp(config, tracker, splitter, ignore_tracker=ignore_tracker)


def _do_download_local(
    config: AppConfig,
    tracker: DownloadTracker,
    splitter: WpilogSplitter,
    *,
    ignore_tracker: bool = False,
) -> None:
    """Copy new log files from a local source directory."""
    if config.download.local_source_dir is None:
        console.print("[red]download.local_source_dir must be set in local mode[/red]")
        return

    downloader = LocalDownloader(
        source_dir=config.download.local_source_dir,
        file_extensions=config.download.file_extensions,
        local_dir=config.download.local_dir,
        tracker=tracker,
        processed_sizes=splitter.processed_sizes,
    )

    if ignore_tracker:
        files = downloader.list_source_files()
    else:
        files = downloader.list_new_files()

    # Skip idle-period log files
    idle_suffix = config.download.idle_suffix
    idle = [f for f in files if _is_idle_file(f.filename, idle_suffix)]
    files = [f for f in files if not _is_idle_file(f.filename, idle_suffix)]
    if idle:
        console.print(f"[dim]Skipping {len(idle)} idle log file(s)[/dim]")

    if not files:
        console.print("[dim]No new log files found[/dim]")
        return

    console.print(f"Copying {len(files)} log file(s)...")
    downloaded = downloader.download_files(files, ignore_tracker=ignore_tracker)

    total_size = sum(f.size for f in files)
    console.print(
        f"Copied {len(downloaded)} file(s) "
        f"({format_size(total_size)}) \u2192 {config.download.local_dir}/"
    )

    _split_downloaded(downloaded, splitter)


def _do_download_sftp(
    config: AppConfig,
    tracker: DownloadTracker,
    splitter: WpilogSplitter,
    *,
    ignore_tracker: bool = False,
) -> None:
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
        # Wait for file sizes to stabilise (ensures WPILib has flushed to disk)
        idle_suffix = config.download.idle_suffix
        stable = downloader.wait_for_stable_sizes(
            poll_interval=config.download.stable_wait_interval,
            timeout=config.download.stable_wait_timeout,
            ignore_suffixes=[idle_suffix] if idle_suffix else None,
        )
        if not stable:
            console.print(
                "[yellow]Warning: file sizes did not stabilise within "
                f"{config.download.stable_wait_timeout:.0f}s — downloading anyway[/yellow]"
            )

        if ignore_tracker:
            files = downloader.list_remote_files()
        else:
            files = downloader.list_new_files()

        # Skip 0-byte files (log not yet flushed or empty enable/disable cycle)
        empty = [f for f in files if f.size == 0]
        files = [f for f in files if f.size > 0]
        for f in empty:
            console.print(
                f"[yellow]Skipping 0-byte file: {f.filename}[/yellow]"
            )

        # Skip idle-period log files and delete them from the roboRIO
        idle_suffix = config.download.idle_suffix
        idle = [f for f in files if _is_idle_file(f.filename, idle_suffix)]
        files = [f for f in files if not _is_idle_file(f.filename, idle_suffix)]
        if idle:
            console.print(
                f"[dim]Skipping {len(idle)} idle log file(s), "
                f"deleting from roboRIO[/dim]"
            )
            downloader.delete_files(idle)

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

        _split_downloaded(downloaded, splitter)
    finally:
        downloader.disconnect()


# ── Debug monitoring download ────────────────────────────────────────────────

def _format_change(change: FileChange) -> str:
    """Format a FileChange into a human-readable debug line."""
    ts = time.strftime("%H:%M:%S")
    ms = f"{time.time() % 1:.3f}"[1:]  # .xxx
    prefix = f"[{ts}{ms}] DEBUG  {change.event:<8s} {change.filename}"

    if change.event == "NEW":
        return f"{prefix}  {format_size(change.new_size or 0)}"
    elif change.event in ("GREW", "SHRUNK"):
        old = format_size(change.old_size or 0)
        new = format_size(change.new_size or 0)
        mtime_str = ""
        if change.mtime is not None:
            mtime_str = f"  (mtime {time.strftime('%H:%M:%S', time.localtime(change.mtime))})"
        return f"{prefix}  {old} → {new}{mtime_str}"
    elif change.event == "DELETED":
        return f"{prefix}  {format_size(change.old_size or 0)} → deleted"
    return prefix


def _do_debug_download(
    config: AppConfig,
    tracker: DownloadTracker,
    splitter: WpilogSplitter,
) -> None:
    """Debug mode: monitor remote files for 10s then download, skipping stability wait."""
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
        # Monitor remote files for 10 seconds
        for change in downloader.monitor_changes(duration=10.0, poll_interval=0.5):
            console.print(_format_change(change))

        ts = time.strftime("%H:%M:%S")
        ms = f"{time.time() % 1:.3f}"[1:]
        console.print(f"[{ts}{ms}] DEBUG  --- 10s monitoring complete ---")

        # Download (skip wait_for_stable_sizes — we already watched)
        files = downloader.list_new_files()
        empty = [f for f in files if f.size == 0]
        files = [f for f in files if f.size > 0]
        for f in empty:
            console.print(f"[yellow]Skipping 0-byte file: {f.filename}[/yellow]")

        # Skip idle-period log files and delete them from the roboRIO
        idle_suffix = config.download.idle_suffix
        idle = [f for f in files if _is_idle_file(f.filename, idle_suffix)]
        files = [f for f in files if not _is_idle_file(f.filename, idle_suffix)]
        if idle:
            console.print(
                f"[dim]Skipping {len(idle)} idle log file(s), "
                f"deleting from roboRIO[/dim]"
            )
            downloader.delete_files(idle)

        if not files:
            console.print("[dim]No new log files found[/dim]")
            return

        console.print(f"Downloading {len(files)} log file(s)...")
        downloaded = downloader.download_files(files)

        total_size = sum(f.size for f in files)
        console.print(
            f"Downloaded {len(downloaded)} file(s) "
            f"({format_size(total_size)}) → {config.download.local_dir}/"
        )

        _split_downloaded(downloaded, splitter)
    finally:
        downloader.disconnect()


# ── Watch mode ───────────────────────────────────────────────────────────────

def do_watch(config: AppConfig) -> None:
    """Continuously watch remote log files for changes (no downloading)."""
    if config.download.mode == "local":
        _do_watch_local(config)
    else:
        _do_watch_sftp(config)


def _do_watch_sftp(config: AppConfig) -> None:
    """Watch roboRIO log files via SFTP."""
    downloader = LogDownloader(
        roborio=config.roborio,
        remote_paths=config.download.remote_paths,
        file_extensions=config.download.file_extensions,
        local_dir=config.download.local_dir,
        tracker=DownloadTracker(Path(config.download.tracker_file)),
    )

    if not downloader.connect_with_retry():
        console.print("[red]Failed to connect via SFTP[/red]")
        return

    console.print("[bold]Watching roboRIO log files (Ctrl+C to stop)...[/bold]\n")
    try:
        for change in downloader.monitor_changes(duration=float("inf"), poll_interval=0.5):
            console.print(_format_change(change))
    except KeyboardInterrupt:
        console.print("\n[dim]Stopped watching[/dim]")
    finally:
        downloader.disconnect()


def _do_watch_local(config: AppConfig) -> None:
    """Watch local source directory for log file changes."""
    if config.download.local_source_dir is None:
        console.print("[red]download.local_source_dir must be set in local mode[/red]")
        return

    watcher = LocalDownloader(
        source_dir=config.download.local_source_dir,
        file_extensions=config.download.file_extensions,
        local_dir=config.download.local_dir,
        tracker=DownloadTracker(Path(config.download.tracker_file)),
    )

    console.print(
        f"[bold]Watching {config.download.local_source_dir} "
        f"(Ctrl+C to stop)...[/bold]\n"
    )
    try:
        for change in watcher.monitor_changes(duration=float("inf"), poll_interval=0.5):
            console.print(_format_change(change))
    except KeyboardInterrupt:
        console.print("\n[dim]Stopped watching[/dim]")


# ── Clear roboRIO logs ───────────────────────────────────────────────────────

def do_clear_rio(config: AppConfig) -> None:
    """Delete all log files from the roboRIO."""
    downloader = LogDownloader(
        roborio=config.roborio,
        remote_paths=config.download.remote_paths,
        file_extensions=config.download.file_extensions,
        local_dir=config.download.local_dir,
        tracker=DownloadTracker(Path(config.download.tracker_file)),
    )

    if not downloader.connect_with_retry():
        console.print("[red]Failed to connect via SFTP[/red]")
        return

    try:
        files = downloader.list_remote_files()
        if not files:
            console.print("[dim]No log files found on roboRIO[/dim]")
            return

        console.print(f"\n[bold]Files to delete ({len(files)}):[/bold]")
        total_size = 0
        for f in files:
            total_size += f.size
            console.print(f"  {f.full_path}  [dim]({format_size(f.size)})[/dim]")

        answer = console.input(
            f"\n[bold yellow]Delete {len(files)} file(s) "
            f"({format_size(total_size)}) from roboRIO? [y/N] [/bold yellow]"
        )
        if answer.strip().lower() not in ("y", "yes"):
            console.print("[dim]Aborted[/dim]")
            return

        deleted = downloader.clear_remote_files()
        console.print(
            f"[green]Deleted {len(deleted)} file(s) "
            f"({format_size(total_size)}) from roboRIO[/green]"
        )
    finally:
        downloader.disconnect()


# ── List command ─────────────────────────────────────────────────────────────

def do_list(config: AppConfig) -> None:
    """List available log files on the roboRIO or in the local source directory."""
    tracker = DownloadTracker(Path(config.download.tracker_file))

    if config.download.mode == "local":
        _do_list_local(config, tracker)
    else:
        _do_list_sftp(config, tracker)


def _do_list_local(config: AppConfig, tracker: DownloadTracker) -> None:
    """List available log files in the local source directory."""
    if config.download.local_source_dir is None:
        console.print("[red]download.local_source_dir must be set in local mode[/red]")
        return

    downloader = LocalDownloader(
        source_dir=config.download.local_source_dir,
        file_extensions=config.download.file_extensions,
        local_dir=config.download.local_dir,
        tracker=tracker,
    )

    files = downloader.list_source_files()
    if not files:
        console.print("[dim]No log files found in source directory[/dim]")
        return

    idle_suffix = config.download.idle_suffix
    console.print(f"\n[bold]Log files in {config.download.local_source_dir} ({len(files)}):[/bold]")
    for f in files:
        if _is_idle_file(f.filename, idle_suffix):
            console.print(f"  [dim]~ {f.full_path}  ({format_size(f.size)}) idle[/dim]")
        else:
            status = (
                "[green]\u2713[/green]"
                if tracker.is_downloaded(f.source_dir, f.filename, f.size)
                else "[dim]\u00b7[/dim]"
            )
            console.print(f"  {status} {f.full_path}  [dim]({format_size(f.size)})[/dim]")


def _do_list_sftp(config: AppConfig, tracker: DownloadTracker) -> None:
    """List available log files on the roboRIO."""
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

        idle_suffix = config.download.idle_suffix
        console.print(f"\n[bold]Log files on roboRIO ({len(files)}):[/bold]")
        for f in files:
            if _is_idle_file(f.filename, idle_suffix):
                console.print(f"  [dim]~ {f.full_path}  ({format_size(f.size)}) idle[/dim]")
            else:
                status = (
                    "[green]\u2713[/green]"
                    if tracker.is_downloaded(f.remote_path, f.filename, f.size)
                    else "[dim]\u00b7[/dim]"
                )
                console.print(f"  {status} {f.full_path}  [dim]({format_size(f.size)})[/dim]")
    finally:
        downloader.disconnect()


# ── Monitor loop ─────────────────────────────────────────────────────────────

def run_monitor(
    config: AppConfig,
    tracker: DownloadTracker,
    splitter: WpilogSplitter,
    *,
    debug: bool = False,
) -> None:
    """Main monitoring loop — watch for enabled->disabled and download logs.

    Also starts hub services (NT4 proxy, file server, camera recorder)
    if configured.
    """
    download_event = threading.Event()

    monitor = RobotStateMonitor(
        team_number=config.team_number,
        roborio_address=config.roborio.address,
        enabled_key=config.networktables.enabled_key,
    )

    # ---- Hub services ----
    proxy = None
    file_server = None
    camera_recorder = None

    # NT4 Proxy
    if config.hub.enable_proxy:
        try:
            from .nt4_proxy import NT4Proxy
            proxy = NT4Proxy(
                robot_address=config.roborio.address,
                server_port=config.hub.proxy_port,
            )
            console.print(
                f"[bold green]NT4 Proxy[/bold green] started on port {config.hub.proxy_port}"
            )
        except Exception as e:
            console.print(f"[red]Failed to start NT4 proxy: {e}[/red]")

    # HTTP File Server
    if config.hub.enable_file_server:
        try:
            from .file_server import LogFileServer
            file_server = LogFileServer(
                directory=config.download.local_dir,
                port=config.hub.file_server_port,
            )
            file_server.start()
            console.print(
                f"[bold green]File Server[/bold green] serving {config.download.local_dir} "
                f"on port {config.hub.file_server_port}"
            )
        except Exception as e:
            console.print(f"[red]Failed to start file server: {e}[/red]")

    # Camera Recorder
    if config.cameras:
        try:
            from .camera_recorder import CameraRecorder
            from .camera_recorder import CameraConfig as CamCfg
            cam_configs = [
                CamCfg(
                    name=cam.name,
                    source=cam.source,
                    resolution=cam.resolution,
                    fps=cam.fps,
                )
                for cam in config.cameras
            ]
            camera_recorder = CameraRecorder(
                cameras=cam_configs,
                output_dir=config.download.local_dir,
            )
            console.print(
                f"[bold green]Camera Recorder[/bold green] configured: "
                f"{', '.join(cam.name for cam in config.cameras)}"
            )
        except ImportError:
            console.print(
                "[yellow]Camera recording unavailable (opencv-python not installed)[/yellow]"
            )
        except Exception as e:
            console.print(f"[red]Failed to initialize camera recorder: {e}[/red]")

    # ---- Callbacks ----
    def on_disabled() -> None:
        download_event.set()
        # Stop camera recording (after a short delay to capture final frames)
        if camera_recorder is not None and camera_recorder.is_recording:
            camera_recorder.stop_recording()

    def on_state_change(state: RobotState) -> None:
        timestamp = time.strftime("%H:%M:%S")
        if state == RobotState.DISCONNECTED:
            console.print(f"[{timestamp}] [yellow]Disconnected from roboRIO[/yellow]")
        elif state == RobotState.CONNECTED_DISABLED:
            console.print(f"[{timestamp}] Robot state: [blue]Disabled[/blue]")
        elif state == RobotState.CONNECTED_ENABLED:
            console.print(f"[{timestamp}] Robot state: [green]Enabled[/green]")
            # Start camera recording
            if camera_recorder is not None and not camera_recorder.is_recording:
                # Get robot timestamp for sync (use monitor's NT instance server time)
                robot_ts = int(time.time() * 1_000_000)  # fallback: wall clock
                camera_recorder.start_recording(robot_ts)

    monitor.on_disabled(on_disabled)
    monitor.on_state_change(on_state_change)

    timestamp = time.strftime("%H:%M:%S")
    if config.download.mode == "local":
        console.print(f"[{timestamp}] Connecting to simulator at {config.roborio.address}...")
    else:
        console.print(f"[{timestamp}] Connecting to roboRIO...")
    monitor.start()

    try:
        while True:
            # Poll proxy if active
            if proxy is not None:
                try:
                    proxy.poll()
                except Exception:
                    pass

            # Wait for a disable event or periodic check
            triggered = download_event.wait(timeout=0.02)  # 20ms for proxy polling
            if not triggered:
                continue

            download_event.clear()

            if debug:
                # Debug mode: monitor remote files immediately, then download
                timestamp = time.strftime("%H:%M:%S")
                console.print(f"[{timestamp}] DEBUG: monitoring remote files...")
                try:
                    _do_debug_download(config, tracker, splitter)
                except Exception as e:
                    console.print(f"[red]Debug download failed: {e}[/red]")
            else:
                # Normal mode: debounce then download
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
                    do_download(config, tracker, splitter)
                except Exception as e:
                    console.print(f"[red]Download failed: {e}[/red]")

            timestamp = time.strftime("%H:%M:%S")
            console.print(f"[{timestamp}] Monitoring for next enable/disable cycle...")
    except KeyboardInterrupt:
        console.print("\n[dim]Shutting down...[/dim]")
    finally:
        monitor.stop()
        if proxy is not None:
            proxy.stop()
        if file_server is not None:
            file_server.stop()
        if camera_recorder is not None and camera_recorder.is_recording:
            camera_recorder.stop_recording()


# ── Entry point ──────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    config = load_config(args.config)

    if config.download.mode == "local":
        console.print(
            f"[bold]\\[logDownloader][/bold] Team {config.team_number} | "
            f"mode: local | source: {config.download.local_source_dir}"
        )
    else:
        console.print(
            f"[bold]\\[logDownloader][/bold] Team {config.team_number} | "
            f"mode: sftp | roboRIO: {config.roborio.address}"
        )

    tracker = DownloadTracker(Path(config.download.tracker_file))
    splitter = WpilogSplitter(config.download.local_dir)

    if args.clear_rio:
        do_clear_rio(config)
        return

    if args.list:
        do_list(config)
        return

    if args.watch:
        do_watch(config)
        return

    # Startup: split any existing multi-session files in the logs directory
    splitter.process_directory()

    if args.once or args.download_all:
        do_download(config, tracker, splitter, ignore_tracker=args.download_all)
        return

    # Default: continuous monitoring mode
    run_monitor(config, tracker, splitter, debug=args.debug)


if __name__ == "__main__":
    main()

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass
class RoborioConfig:
    address: str
    username: str = "lvuser"
    password: str = ""


@dataclass
class NetworkTablesConfig:
    enabled_key: str = "/Robot/Enabled"
    download_delay: float = 3.0


@dataclass
class DownloadConfig:
    mode: str = "sftp"  # "sftp" or "local"
    local_dir: Path = field(default_factory=lambda: Path("./logs"))
    remote_paths: list[str] = field(
        default_factory=lambda: ["/home/lvuser/logs", "/U/logs"]
    )
    local_source_dir: Path | None = None  # Source directory for local mode (e.g. simulator output)
    file_extensions: list[str] = field(default_factory=lambda: [".wpilog"])
    tracker_file: str = ".downloaded_logs.json"
    idle_suffix: str = "-disabled"        # files whose stem ends with this suffix are skipped as idle
    stable_wait_interval: float = 1.0   # seconds between size-stability polls
    stable_wait_timeout: float = 15.0   # max seconds to wait for sizes to stabilize


@dataclass
class HubConfig:
    proxy_port: int = 5811
    file_server_port: int = 5812
    enable_proxy: bool = True
    enable_file_server: bool = True


@dataclass
class CameraConfig:
    name: str = "Camera"
    source: int | str = 0
    resolution: tuple[int, int] = (1920, 1080)
    fps: int = 30


@dataclass
class AppConfig:
    team_number: int
    roborio: RoborioConfig
    networktables: NetworkTablesConfig = field(default_factory=NetworkTablesConfig)
    download: DownloadConfig = field(default_factory=DownloadConfig)
    hub: HubConfig = field(default_factory=HubConfig)
    cameras: list[CameraConfig] = field(default_factory=list)


def team_number_to_ip(team_number: int) -> str:
    """Derive roboRIO IP from team number: 10.{team//100}.{team%100}.2"""
    return f"10.{team_number // 100}.{team_number % 100}.2"


def load_config(path: Path) -> AppConfig:
    """Load and validate configuration from a YAML file."""
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    with open(path) as f:
        raw = yaml.safe_load(f)

    if not isinstance(raw, dict):
        raise ValueError("Config file must contain a YAML mapping")

    team_number = raw.get("team_number")
    if team_number is None:
        raise ValueError("team_number is required in config.yaml")
    team_number = int(team_number)
    if team_number < 1 or team_number > 99999:
        raise ValueError(f"team_number must be between 1 and 99999, got {team_number}")

    # Extract download mode early (needed for address defaulting)
    dl_raw = raw.get("download", {}) or {}
    mode = dl_raw.get("mode", "sftp")
    if mode not in ("sftp", "local"):
        raise ValueError(f"download.mode must be 'sftp' or 'local', got '{mode}'")

    # Build RoborioConfig
    roborio_raw = raw.get("roborio", {}) or {}
    explicit_address = roborio_raw.get("address")
    if explicit_address:
        address = explicit_address
    elif mode == "local":
        address = "localhost"  # Simulator runs on localhost
    else:
        address = team_number_to_ip(team_number)
    roborio = RoborioConfig(
        address=address,
        username=roborio_raw.get("username", "lvuser"),
        password=roborio_raw.get("password", ""),
    )

    # Build NetworkTablesConfig
    nt_raw = raw.get("networktables", {}) or {}
    download_delay = float(nt_raw.get("download_delay", 3.0))
    if download_delay < 0:
        raise ValueError(f"networktables.download_delay must be non-negative, got {download_delay}")
    networktables = NetworkTablesConfig(
        enabled_key=nt_raw.get("enabled_key", "/Robot/Enabled"),
        download_delay=download_delay,
    )

    # Build DownloadConfig (dl_raw and mode already extracted above)
    local_source_raw = dl_raw.get("local_source_dir")
    download = DownloadConfig(
        mode=mode,
        local_dir=Path(dl_raw.get("local_dir", "./logs")),
        remote_paths=dl_raw.get("remote_paths", ["/home/lvuser/logs", "/U/logs"]),
        local_source_dir=Path(local_source_raw) if local_source_raw else None,
        file_extensions=dl_raw.get("file_extensions", [".wpilog"]),
        idle_suffix=dl_raw.get("idle_suffix", "-disabled") or "",
        tracker_file=dl_raw.get("tracker_file", ".downloaded_logs.json"),
        stable_wait_interval=max(0.1, float(dl_raw.get("stable_wait_interval", 1.0))),
        stable_wait_timeout=max(0.0, float(dl_raw.get("stable_wait_timeout", 15.0))),
    )

    # Build HubConfig
    hub_raw = raw.get("hub", {}) or {}
    proxy_port = int(hub_raw.get("proxy_port", 5811))
    file_server_port = int(hub_raw.get("file_server_port", 5812))
    for name, port in [("proxy_port", proxy_port), ("file_server_port", file_server_port)]:
        if port < 1 or port > 65535:
            raise ValueError(f"hub.{name} must be between 1 and 65535, got {port}")
    hub = HubConfig(
        proxy_port=proxy_port,
        file_server_port=file_server_port,
        enable_proxy=bool(hub_raw.get("enable_proxy", True)),
        enable_file_server=bool(hub_raw.get("enable_file_server", True)),
    )

    # Build CameraConfig list
    cameras_raw = raw.get("cameras", []) or []
    cameras = []
    for cam_raw in cameras_raw:
        if not isinstance(cam_raw, dict):
            continue
        resolution = cam_raw.get("resolution", [1920, 1080])
        if isinstance(resolution, list) and len(resolution) == 2:
            resolution = (int(resolution[0]), int(resolution[1]))
        else:
            resolution = (1920, 1080)
        fps = int(cam_raw.get("fps", 30))
        if fps <= 0:
            raise ValueError(f"cameras[].fps must be positive, got {fps}")
        cameras.append(CameraConfig(
            name=cam_raw.get("name", "Camera"),
            source=cam_raw.get("source", 0),
            resolution=resolution,
            fps=fps,
        ))

    return AppConfig(
        team_number=team_number,
        roborio=roborio,
        networktables=networktables,
        download=download,
        hub=hub,
        cameras=cameras,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        prog="logDownloader",
        description="FRC Robot Log Downloader — automatically download logs from roboRIO",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("./config.yaml"),
        help="Path to config.yaml (default: ./config.yaml)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Download logs once and exit (don't monitor)",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List available log files on roboRIO without downloading",
    )
    parser.add_argument(
        "--download-all",
        action="store_true",
        help="Download all logs regardless of tracker state",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Monitor remote log file changes for 10s after disable (debug 0-byte files)",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Continuously watch remote log files for changes (no downloading)",
    )
    parser.add_argument(
        "--clear-rio",
        action="store_true",
        help="Delete all log files from the roboRIO and exit",
    )
    return parser.parse_args(argv)

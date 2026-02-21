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
    local_dir: Path = field(default_factory=lambda: Path("./logs"))
    remote_paths: list[str] = field(
        default_factory=lambda: ["/home/lvuser/logs", "/U/logs"]
    )
    file_extensions: list[str] = field(default_factory=lambda: [".wpilog"])
    tracker_file: str = ".downloaded_logs.json"


@dataclass
class AppConfig:
    team_number: int
    roborio: RoborioConfig
    networktables: NetworkTablesConfig = field(default_factory=NetworkTablesConfig)
    download: DownloadConfig = field(default_factory=DownloadConfig)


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

    # Build RoborioConfig
    roborio_raw = raw.get("roborio", {}) or {}
    address = roborio_raw.get("address") or team_number_to_ip(team_number)
    roborio = RoborioConfig(
        address=address,
        username=roborio_raw.get("username", "lvuser"),
        password=roborio_raw.get("password", ""),
    )

    # Build NetworkTablesConfig
    nt_raw = raw.get("networktables", {}) or {}
    networktables = NetworkTablesConfig(
        enabled_key=nt_raw.get("enabled_key", "/Robot/Enabled"),
        download_delay=float(nt_raw.get("download_delay", 3.0)),
    )

    # Build DownloadConfig
    dl_raw = raw.get("download", {}) or {}
    download = DownloadConfig(
        local_dir=Path(dl_raw.get("local_dir", "./logs")),
        remote_paths=dl_raw.get("remote_paths", ["/home/lvuser/logs", "/U/logs"]),
        file_extensions=dl_raw.get("file_extensions", [".wpilog"]),
        tracker_file=dl_raw.get("tracker_file", ".downloaded_logs.json"),
    )

    return AppConfig(
        team_number=team_number,
        roborio=roborio,
        networktables=networktables,
        download=download,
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
    return parser.parse_args(argv)

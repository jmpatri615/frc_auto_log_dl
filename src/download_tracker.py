from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path


class DownloadTracker:
    """Tracks which log files have already been downloaded to avoid duplicates.

    Files are keyed by (remote_path, filename, size) and persisted to a JSON file.
    """

    def __init__(self, tracker_file: Path) -> None:
        self._path = tracker_file
        self._entries: list[dict] = []
        self._load()

    def _load(self) -> None:
        if self._path.exists():
            with open(self._path) as f:
                data = json.load(f)
            self._entries = data if isinstance(data, list) else []
        else:
            self._entries = []

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._path, "w") as f:
            json.dump(self._entries, f, indent=2)

    @staticmethod
    def _key(remote_path: str, filename: str, size: int) -> tuple[str, str, int]:
        return (remote_path, filename, size)

    def is_downloaded(self, remote_path: str, filename: str, size: int) -> bool:
        """Check if a file has already been downloaded."""
        for entry in self._entries:
            if (
                entry["remote_path"] == remote_path
                and entry["filename"] == filename
                and entry["size"] == size
            ):
                return True
        return False

    def mark_downloaded(self, remote_path: str, filename: str, size: int) -> None:
        """Record that a file has been downloaded."""
        if self.is_downloaded(remote_path, filename, size):
            return
        self._entries.append(
            {
                "remote_path": remote_path,
                "filename": filename,
                "size": size,
                "downloaded_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        self._save()

    def clear(self) -> None:
        """Clear all tracked downloads."""
        self._entries = []
        self._save()

    def __len__(self) -> int:
        return len(self._entries)

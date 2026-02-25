from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path


class DownloadTracker:
    """Tracks which log files have already been downloaded to avoid duplicates.

    Files are keyed by (remote_path, filename, size) and persisted to a JSON file.
    All public methods are thread-safe.
    """

    def __init__(self, tracker_file: Path) -> None:
        self._path = tracker_file
        self._lock = threading.Lock()
        self._entries: list[dict[str, object]] = []
        self._keys: set[tuple[str, str, int]] = set()
        self._load()

    def _load(self) -> None:
        if self._path.exists():
            try:
                with open(self._path) as f:
                    data = json.load(f)
            except (json.JSONDecodeError, OSError):
                data = []
            self._entries = data if isinstance(data, list) else []
        else:
            self._entries = []
        self._rebuild_keys()

    def _rebuild_keys(self) -> None:
        self._keys = set()
        for entry in self._entries:
            try:
                self._keys.add(
                    (str(entry["remote_path"]), str(entry["filename"]), int(entry["size"]))
                )
            except (KeyError, TypeError, ValueError):
                continue

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._path, "w") as f:
            json.dump(self._entries, f, indent=2)

    def is_downloaded(self, remote_path: str, filename: str, size: int) -> bool:
        """Check if a file has already been downloaded."""
        with self._lock:
            return (remote_path, filename, size) in self._keys

    def mark_downloaded(self, remote_path: str, filename: str, size: int) -> None:
        """Record that a file has been downloaded."""
        with self._lock:
            key = (remote_path, filename, size)
            if key in self._keys:
                return
            self._keys.add(key)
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
        with self._lock:
            self._entries = []
            self._keys.clear()
            self._save()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

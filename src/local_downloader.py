from __future__ import annotations

import tempfile
import time
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path

from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TextColumn,
    TransferSpeedColumn,
)

from .download_tracker import DownloadTracker
from .sftp_downloader import FileChange


@dataclass
class LocalFile:
    source_dir: str
    filename: str
    size: int

    @property
    def full_path(self) -> str:
        return str(Path(self.source_dir) / self.filename)

    # Alias properties so DownloadTracker can use the same interface as RemoteFile
    @property
    def remote_path(self) -> str:
        return self.source_dir


class LocalDownloader:
    """Copies log files from a local source directory (e.g. simulator output)
    to the download directory, using the same tracking as SFTP downloads."""

    def __init__(
        self,
        source_dir: Path,
        file_extensions: list[str],
        local_dir: Path,
        tracker: DownloadTracker,
        processed_sizes: dict[str, int] | None = None,
    ) -> None:
        self._source_dir = source_dir
        self._file_extensions = file_extensions
        self._local_dir = local_dir
        self._tracker = tracker
        self._processed_sizes = processed_sizes or {}

    def list_source_files(self) -> list[LocalFile]:
        """Scan the source directory for matching log files."""
        if not self._source_dir.is_dir():
            return []

        files: list[LocalFile] = []
        for entry in self._source_dir.iterdir():
            if not entry.is_file():
                continue
            if self._file_extensions:
                if not any(entry.name.endswith(ext) for ext in self._file_extensions):
                    continue
            files.append(
                LocalFile(
                    source_dir=str(self._source_dir),
                    filename=entry.name,
                    size=entry.stat().st_size,
                )
            )
        return files

    def list_new_files(self) -> list[LocalFile]:
        """Return only files that are new or have grown since last copy.

        A source file is considered "already handled" if either:
        1. The destination file exists with the same size (unsplit copy), OR
        2. The splitter has already processed this stem at this exact size
           (sessions were extracted and the monolithic copy removed).
        """
        new_files: list[LocalFile] = []
        for f in self.list_source_files():
            stem = Path(f.filename).stem

            # Check 1: unsplit copy still present with matching size
            dest = self._local_dir / f.filename
            if dest.exists() and dest.stat().st_size == f.size:
                continue

            # Check 2: splitter already processed at this size
            if self._processed_sizes.get(stem) == f.size:
                continue

            new_files.append(f)
        return new_files

    def download_files(
        self, files: list[LocalFile], *, ignore_tracker: bool = False
    ) -> list[Path]:
        """Copy files from source to local_dir with progress display.

        Returns the list of local paths for successfully copied files.
        """
        self._local_dir.mkdir(parents=True, exist_ok=True)
        downloaded: list[Path] = []

        progress = Progress(
            TextColumn("  [bold blue]{task.fields[tree_prefix]}"),
            TextColumn("{task.fields[filename]}", style="white"),
            BarColumn(),
            DownloadColumn(),
            TransferSpeedColumn(),
        )

        with progress:
            for i, local_file in enumerate(files):
                is_last = i == len(files) - 1
                tree_prefix = "\u2514\u2500" if is_last else "\u251c\u2500"
                src_path = Path(local_file.full_path)
                dst_path = self._local_dir / local_file.filename
                task_id = progress.add_task(
                    local_file.filename,
                    total=local_file.size,
                    filename=local_file.filename,
                    tree_prefix=tree_prefix,
                )

                tmp_path: Path | None = None
                try:
                    # Atomic copy: write to temp file then rename
                    copied = 0
                    chunk_size = 256 * 1024  # 256 KB
                    fd, tmp_name = tempfile.mkstemp(
                        dir=self._local_dir, suffix=".tmp"
                    )
                    tmp_path = Path(tmp_name)
                    with open(src_path, "rb") as src, open(fd, "wb") as dst:
                        while True:
                            chunk = src.read(chunk_size)
                            if not chunk:
                                break
                            dst.write(chunk)
                            copied += len(chunk)
                            progress.update(task_id, completed=copied)

                    progress.update(task_id, completed=local_file.size)
                    tmp_path.replace(dst_path)
                    tmp_path = None  # rename succeeded; nothing to clean up
                    if not ignore_tracker:
                        self._tracker.mark_downloaded(
                            local_file.source_dir,
                            local_file.filename,
                            local_file.size,
                        )
                    downloaded.append(dst_path)
                except Exception:
                    # Clean up temp file on failure
                    if tmp_path is not None and tmp_path.exists():
                        tmp_path.unlink()
                    raise

        return downloaded

    def monitor_changes(
        self,
        duration: float = float("inf"),
        poll_interval: float = 0.5,
    ) -> Generator[FileChange, None, None]:
        """Poll the source directory and yield file change events.

        Watches for new, growing, shrinking, and deleted files.
        Runs until duration elapses (default: indefinitely).
        """
        Snapshot = dict[str, tuple[int, float | None]]

        def _take_snapshot() -> Snapshot:
            snap: Snapshot = {}
            if not self._source_dir.is_dir():
                return snap
            for entry in self._source_dir.iterdir():
                if not entry.is_file():
                    continue
                if self._file_extensions:
                    if not any(entry.name.endswith(ext) for ext in self._file_extensions):
                        continue
                st = entry.stat()
                snap[entry.name] = (st.st_size, st.st_mtime)
            return snap

        previous = _take_snapshot()
        for filename, (size, mtime) in previous.items():
            mtime_int = int(mtime) if mtime is not None else None
            yield FileChange("NEW", filename, None, size, mtime_int)

        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            time.sleep(poll_interval)
            current = _take_snapshot()

            for filename, (size, mtime) in current.items():
                mtime_int = int(mtime) if mtime is not None else None
                if filename not in previous:
                    yield FileChange("NEW", filename, None, size, mtime_int)
                else:
                    old_size = previous[filename][0]
                    if size > old_size:
                        yield FileChange("GREW", filename, old_size, size, mtime_int)
                    elif size < old_size:
                        yield FileChange("SHRUNK", filename, old_size, size, mtime_int)

            for filename in previous:
                if filename not in current:
                    old_size = previous[filename][0]
                    yield FileChange("DELETED", filename, old_size, None, None)

            previous = current

from __future__ import annotations

import stat
import time
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path

import paramiko
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TextColumn,
    TransferSpeedColumn,
)

from .config import RoborioConfig
from .download_tracker import DownloadTracker


@dataclass
class FileChange:
    """A single change event detected by monitor_changes()."""
    event: str  # NEW, GREW, SHRUNK, DELETED
    filename: str
    old_size: int | None
    new_size: int | None
    mtime: int | None  # Unix timestamp from the remote stat


@dataclass
class RemoteFile:
    remote_path: str
    filename: str
    size: int

    @property
    def full_path(self) -> str:
        return f"{self.remote_path}/{self.filename}"


class LogDownloader:
    """SFTP client for downloading log files from the roboRIO."""

    MAX_RETRIES = 5
    RETRY_DELAY = 1.0  # initial delay; doubles each retry (exponential backoff)

    def __init__(
        self,
        roborio: RoborioConfig,
        remote_paths: list[str],
        file_extensions: list[str],
        local_dir: Path,
        tracker: DownloadTracker,
    ) -> None:
        self._roborio = roborio
        self._remote_paths = remote_paths
        self._file_extensions = file_extensions
        self._local_dir = local_dir
        self._tracker = tracker
        self._client: paramiko.SSHClient | None = None
        self._sftp: paramiko.SFTPClient | None = None

    def connect(self) -> None:
        """Establish SFTP connection to the roboRIO."""
        self._client = paramiko.SSHClient()
        self._client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self._client.connect(
            hostname=self._roborio.address,
            username=self._roborio.username,
            password=self._roborio.password,
            look_for_keys=False,
            allow_agent=False,
            timeout=5.0,
        )
        self._sftp = self._client.open_sftp()
        # Set a channel timeout so individual SFTP operations don't hang forever
        channel = self._sftp.get_channel()
        if channel is not None:
            channel.settimeout(30.0)

    def disconnect(self) -> None:
        """Close the SFTP session."""
        if self._sftp:
            self._sftp.close()
            self._sftp = None
        if self._client:
            self._client.close()
            self._client = None

    def list_remote_files(self) -> list[RemoteFile]:
        """Scan all configured remote paths for matching log files."""
        if self._sftp is None:
            raise RuntimeError("Not connected — call connect() first")

        files: list[RemoteFile] = []
        for remote_path in self._remote_paths:
            try:
                entries = self._sftp.listdir_attr(remote_path)
            except FileNotFoundError:
                continue
            except OSError:
                continue

            for entry in entries:
                if not stat.S_ISREG(entry.st_mode or 0):
                    continue
                if self._file_extensions:
                    if not any(entry.filename.endswith(ext) for ext in self._file_extensions):
                        continue
                files.append(
                    RemoteFile(
                        remote_path=remote_path,
                        filename=entry.filename,
                        size=entry.st_size or 0,
                    )
                )
        return files

    def list_new_files(self) -> list[RemoteFile]:
        """Return only files that haven't been downloaded yet."""
        return [
            f
            for f in self.list_remote_files()
            if not self._tracker.is_downloaded(f.remote_path, f.filename, f.size)
        ]

    def wait_for_stable_sizes(
        self,
        poll_interval: float = 1.0,
        timeout: float = 15.0,
        ignore_suffixes: list[str] | None = None,
    ) -> bool:
        """Poll remote file sizes until they stop changing.

        Returns True if sizes stabilised, False if the timeout was reached.
        Files whose stem ends with any of *ignore_suffixes* are excluded from
        the check (e.g. "-disabled" logs that won't be downloaded).
        """

        def _should_track(f: RemoteFile) -> bool:
            if not ignore_suffixes:
                return True
            stem = Path(f.filename).stem
            # Strip WPILib multi-part suffix (.2, .3, etc.)
            base, _, part = stem.rpartition(".")
            if base and part.isdigit():
                stem = base
            return not any(stem.endswith(s) for s in ignore_suffixes)

        previous = {
            f.full_path: f.size
            for f in self.list_remote_files()
            if _should_track(f)
        }
        if not previous:
            return True

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(poll_interval)
            current = {
                f.full_path: f.size
                for f in self.list_remote_files()
                if _should_track(f)
            }
            if current == previous:
                return True
            previous = current

        return False

    def monitor_changes(
        self,
        duration: float = 10.0,
        poll_interval: float = 0.5,
    ) -> Generator[FileChange, None, None]:
        """Poll remote directories and yield file change events.

        Watches all configured remote_paths for the given duration,
        yielding FileChange events whenever a file appears, grows,
        shrinks, or disappears.
        """
        if self._sftp is None:
            raise RuntimeError("Not connected — call connect() first")

        # snapshot: {filename: (size, mtime)}
        Snapshot = dict[str, tuple[int, int | None]]

        def _take_snapshot() -> Snapshot:
            snap: Snapshot = {}
            for remote_path in self._remote_paths:
                try:
                    entries = self._sftp.listdir_attr(remote_path)  # type: ignore[union-attr]
                except (FileNotFoundError, OSError):
                    continue
                for entry in entries:
                    if not stat.S_ISREG(entry.st_mode or 0):
                        continue
                    if self._file_extensions:
                        if not any(entry.filename.endswith(ext) for ext in self._file_extensions):
                            continue
                    snap[entry.filename] = (entry.st_size or 0, entry.st_mtime)
            return snap

        previous = _take_snapshot()
        # Yield NEW events for files already present at start
        for filename, (size, mtime) in previous.items():
            yield FileChange("NEW", filename, None, size, mtime)

        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            time.sleep(poll_interval)
            current = _take_snapshot()

            # Detect new and changed files
            for filename, (size, mtime) in current.items():
                if filename not in previous:
                    yield FileChange("NEW", filename, None, size, mtime)
                else:
                    old_size = previous[filename][0]
                    if size > old_size:
                        yield FileChange("GREW", filename, old_size, size, mtime)
                    elif size < old_size:
                        yield FileChange("SHRUNK", filename, old_size, size, mtime)

            # Detect deleted files
            for filename in previous:
                if filename not in current:
                    old_size = previous[filename][0]
                    yield FileChange("DELETED", filename, old_size, None, None)

            previous = current

    def download_files(
        self, files: list[RemoteFile], *, ignore_tracker: bool = False
    ) -> list[Path]:
        """Download files from the roboRIO, showing a progress bar.

        Returns the list of local paths for successfully downloaded files.
        """
        if self._sftp is None:
            raise RuntimeError("Not connected — call connect() first")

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
            for i, remote_file in enumerate(files):
                is_last = i == len(files) - 1
                tree_prefix = "\u2514\u2500" if is_last else "\u251c\u2500"
                local_path = self._local_dir / remote_file.filename
                task_id = progress.add_task(
                    remote_file.filename,
                    total=remote_file.size,
                    filename=remote_file.filename,
                    tree_prefix=tree_prefix,
                )

                try:
                    self._sftp.get(
                        remote_file.full_path,
                        str(local_path),
                        callback=lambda transferred, total, _tid=task_id: progress.update(
                            _tid, completed=transferred
                        ),
                    )
                    progress.update(task_id, completed=remote_file.size)

                    # Verify the local file matches the expected size
                    local_size = local_path.stat().st_size
                    if local_size != remote_file.size:
                        local_path.unlink()
                        raise IOError(
                            f"Size mismatch for {remote_file.filename}: "
                            f"expected {remote_file.size}, got {local_size}"
                        )

                    # Remove from roboRIO first — if this fails, we still have
                    # the local copy and can re-download next time.
                    self._sftp.remove(remote_file.full_path)

                    # Only mark as downloaded after both download and deletion
                    # succeeded so a crash won't leave orphaned tracker entries.
                    if not ignore_tracker:
                        self._tracker.mark_downloaded(
                            remote_file.remote_path,
                            remote_file.filename,
                            remote_file.size,
                        )
                    downloaded.append(local_path)
                except Exception:
                    # Clean up partial download
                    if local_path.exists():
                        local_path.unlink()
                    raise

        return downloaded

    def delete_files(self, files: list[RemoteFile]) -> None:
        """Delete specific remote files without downloading them."""
        if self._sftp is None:
            raise RuntimeError("Not connected — call connect() first")
        for f in files:
            self._sftp.remove(f.full_path)

    def clear_remote_files(self) -> list[RemoteFile]:
        """Delete all matching log files from the roboRIO.

        Returns the list of files that were successfully deleted.
        """
        if self._sftp is None:
            raise RuntimeError("Not connected — call connect() first")
        files = self.list_remote_files()
        deleted: list[RemoteFile] = []
        for f in files:
            self._sftp.remove(f.full_path)
            deleted.append(f)
        return deleted

    def connect_with_retry(self) -> bool:
        """Attempt to connect with exponential backoff. Returns True on success."""
        delay = self.RETRY_DELAY
        for attempt in range(1, self.MAX_RETRIES + 1):
            try:
                self.connect()
                return True
            except Exception:
                if attempt < self.MAX_RETRIES:
                    time.sleep(delay)
                    delay = min(delay * 2, 30.0)
        return False

    def __enter__(self) -> LogDownloader:
        self.connect()
        return self

    def __exit__(self, *args: object) -> None:
        self.disconnect()

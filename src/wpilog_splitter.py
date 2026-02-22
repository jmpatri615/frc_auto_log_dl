"""Parse .wpilog files and split them into per-session files.

WPILib's DataLogManager creates one log file per program startup. In simulation
(and practice without FMS), a single file contains all enable/disable cycles.
This module splits that monolithic file into individual session files so each
enable/disable cycle gets its own .wpilog file.

Session identity is deterministic: session N is always the Nth completed
enable/disable cycle in the source file.  New sessions only appear at the end
(the file grows by appending), so existing session indices never change.

Existing session files are never overwritten.  The sole check for "already
extracted" is whether the output file exists — no external state is needed
for session identity.  A small tracker (`.split_tracker.json`) records the
last-processed source-file size so the local-mode downloader can avoid
re-copying an unchanged source.

The heavy lifting (parsing the binary format, detecting sessions, writing
session files) is delegated to the ``wpilog-split`` Rust binary when
available.  A pure-Python fallback is used otherwise.

The binary format is documented at:
  https://github.com/wpilibsuite/allwpilib/blob/main/wpiutil/doc/datalog.adoc
"""

from __future__ import annotations

import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from rich.console import Console

# ── wpilog header ────────────────────────────────────────────────────────────
HEADER_MAGIC = b"WPILOG"
HEADER_VERSION = 0x0100

# ── Control record constants ─────────────────────────────────────────────────
CONTROL_ENTRY = 0  # entry ID used by all control records
CONTROL_START = 0
CONTROL_FINISH = 1
CONTROL_SET_METADATA = 2

# ── Enabled-field names (mirrors AdvantageScope LogUtil.ts ENABLED_KEYS) ─────
ENABLED_FIELD_NAMES = [
    "DS:enabled",
    "/DriverStation/Enabled",
    "NT:/AdvantageKit/DriverStation/Enabled",
    "/Robot/Enabled",
]

# Fields where True means *disabled* (inverted logic)
INVERTED_ENABLED_FIELDS = {
    "/DSLog/Status/DSDisabled",
}

# Pattern for files already produced by the splitter: {stem}_session{N}.wpilog
SESSION_FILE_RE = re.compile(r"^(.+)_session(\d+)\.wpilog$")

console = Console()


# ── Rust binary discovery ───────────────────────────────────────────────────

def _find_rust_binary() -> Path | None:
    """Locate the ``wpilog-split`` Rust binary.

    Search order:
      1. ``WPILOG_SPLIT_BIN`` environment variable
      2. ``wpilog-split`` on ``PATH``
      3. ``wpilog-split/target/release/wpilog-split`` relative to repo root
    """
    env_path = os.environ.get("WPILOG_SPLIT_BIN")
    if env_path:
        p = Path(env_path)
        if p.is_file():
            return p

    which = shutil.which("wpilog-split")
    if which:
        return Path(which)

    repo_root = Path(__file__).resolve().parent.parent
    for build_type in ("release", "debug"):
        candidate = repo_root / "wpilog-split" / "target" / build_type / "wpilog-split"
        if candidate.is_file():
            return candidate

    return None


# ── Dataclasses ──────────────────────────────────────────────────────────────

@dataclass
class StartRecord:
    """A decoded START control record."""
    entry_id: int
    name: str
    type_str: str
    metadata: str


@dataclass
class Record:
    """A raw wpilog record."""
    entry: int
    timestamp: int  # microseconds
    data: bytes
    file_offset: int  # byte offset where this record starts in the file
    total_size: int  # header + payload bytes consumed


@dataclass
class Session:
    """A single completed enable→disable session."""
    enable_timestamp: int   # microseconds
    disable_timestamp: int  # microseconds
    records: list[Record] = field(default_factory=list)


# ── Low-level binary helpers ─────────────────────────────────────────────────

def _read_variable_int(data: bytes, offset: int, length: int) -> int:
    """Read a variable-length little-endian signed integer (up to 8 bytes)."""
    value = 0
    for i in range(min(8, length)):
        if offset + i >= len(data):
            return value
        byte = data[offset + i]
        if i == 7:
            if byte & 0x80:
                value -= 1 << 63
            byte &= 0x7F
        value |= byte << (i * 8)
    return value


def _encode_variable_int(value: int) -> bytes:
    """Encode an integer using the fewest necessary bytes (LE)."""
    raw = struct.pack("<q", value)
    for i in range(7, 0, -1):
        if raw[i] != 0:
            return raw[: i + 1]
    return raw[:1]


def _encode_record(entry: int, timestamp: int, payload: bytes) -> bytes:
    """Encode a single wpilog record (header + payload)."""
    entry_data = _encode_variable_int(entry)
    size_data = _encode_variable_int(len(payload))
    ts_data = _encode_variable_int(timestamp)

    bitfield = 0
    bitfield |= (len(entry_data) - 1) & 0x3
    bitfield |= ((len(size_data) - 1) & 0x3) << 2
    bitfield |= ((len(ts_data) - 1) & 0x7) << 4

    return bytes([bitfield]) + entry_data + size_data + ts_data + payload


def _encode_header(extra_header: str = "") -> bytes:
    """Encode a wpilog file header."""
    extra = extra_header.encode("utf-8")
    buf = bytearray()
    buf.extend(HEADER_MAGIC)
    buf.extend(struct.pack("<H", HEADER_VERSION))
    buf.extend(struct.pack("<I", len(extra)))
    buf.extend(extra)
    return bytes(buf)


def _get_extra_header(data: bytes) -> str:
    """Extract the extra-header string from raw file bytes."""
    extra_size = struct.unpack_from("<I", data, 8)[0]
    if extra_size == 0:
        return ""
    return data[12: 12 + extra_size].decode("utf-8")


def _build_start_payload(sr: StartRecord) -> bytes:
    """Build the raw payload for a START control record."""
    buf = bytearray()
    buf.append(CONTROL_START)
    buf.extend(struct.pack("<I", sr.entry_id))
    for text in (sr.name, sr.type_str, sr.metadata):
        encoded = text.encode("utf-8")
        buf.extend(struct.pack("<I", len(encoded)))
        buf.extend(encoded)
    return bytes(buf)


# ── Record helpers ───────────────────────────────────────────────────────────

def _is_start_record(rec: Record) -> bool:
    return (
        rec.entry == CONTROL_ENTRY
        and len(rec.data) >= 17
        and rec.data[0] == CONTROL_START
    )


def _is_finish_record(rec: Record) -> bool:
    return (
        rec.entry == CONTROL_ENTRY
        and len(rec.data) == 5
        and rec.data[0] == CONTROL_FINISH
    )


def _decode_start_data(payload: bytes) -> StartRecord:
    """Decode a START control record payload."""
    if len(payload) < 17 or payload[0] != CONTROL_START:
        raise ValueError("Not a valid START control record")

    entry_id = struct.unpack_from("<I", payload, 1)[0]
    pos = 5
    parts: list[str] = []
    for _ in range(3):  # name, type, metadata
        length = struct.unpack_from("<I", payload, pos)[0]
        parts.append(payload[pos + 4: pos + 4 + length].decode("utf-8"))
        pos += 4 + length

    return StartRecord(
        entry_id=entry_id,
        name=parts[0],
        type_str=parts[1],
        metadata=parts[2],
    )


# ── Parsing ──────────────────────────────────────────────────────────────────

def parse_records(data: bytes) -> list[Record]:
    """Parse all records from raw wpilog bytes.  Validates the header."""
    if len(data) < 12:
        raise ValueError("File too small to be a valid wpilog")
    if data[:6] != HEADER_MAGIC:
        raise ValueError("Invalid wpilog magic bytes")
    version = struct.unpack_from("<H", data, 6)[0]
    if version != HEADER_VERSION:
        raise ValueError(f"Unsupported wpilog version: 0x{version:04x}")

    extra_size = struct.unpack_from("<I", data, 8)[0]
    pos = 12 + extra_size

    records: list[Record] = []
    while pos < len(data):
        if pos + 4 > len(data):
            break

        record_start = pos
        bitfield = data[pos]
        entry_len = (bitfield & 0x3) + 1
        size_len = ((bitfield >> 2) & 0x3) + 1
        ts_len = ((bitfield >> 4) & 0x7) + 1
        header_len = 1 + entry_len + size_len + ts_len

        if pos + header_len > len(data):
            break

        entry = _read_variable_int(data, pos + 1, entry_len)
        payload_size = _read_variable_int(data, pos + 1 + entry_len, size_len)
        timestamp = _read_variable_int(data, pos + 1 + entry_len + size_len, ts_len)

        if entry < 0 or payload_size < 0:
            break
        if pos + header_len + payload_size > len(data):
            break

        payload = data[pos + header_len: pos + header_len + payload_size]
        total = header_len + payload_size

        records.append(Record(
            entry=entry,
            timestamp=timestamp,
            data=payload,
            file_offset=record_start,
            total_size=total,
        ))
        pos += total

    return records


# ── Session detection ────────────────────────────────────────────────────────

def find_sessions(records: list[Record]) -> list[Session]:
    """Find **completed** enable→disable sessions.

    Only sessions with a real disable transition are returned.  If the robot
    is still enabled at EOF the incomplete session is dropped — it will be
    picked up next time the file is processed after the robot disables.
    """
    # Build the entry table from START records
    entry_table: dict[int, StartRecord] = {}
    enabled_entry_id: int | None = None
    inverted = False

    for rec in records:
        if _is_start_record(rec):
            sr = _decode_start_data(rec.data)
            entry_table[sr.entry_id] = sr

            if sr.name in ENABLED_FIELD_NAMES:
                enabled_entry_id = sr.entry_id
                inverted = False
            elif sr.name in INVERTED_ENABLED_FIELDS:
                enabled_entry_id = sr.entry_id
                inverted = True

    if enabled_entry_id is None:
        return []

    # Collect transitions
    transitions: list[tuple[int, bool]] = []
    for rec in records:
        if rec.entry == enabled_entry_id and len(rec.data) == 1:
            val = rec.data[0] != 0
            if inverted:
                val = not val
            transitions.append((rec.timestamp, val))

    if not transitions:
        return []

    # Build completed sessions (enable→disable pairs only)
    sessions: list[Session] = []
    current_enable_ts: int | None = None

    for ts, enabled in transitions:
        if enabled and current_enable_ts is None:
            current_enable_ts = ts
        elif not enabled and current_enable_ts is not None:
            sessions.append(Session(
                enable_timestamp=current_enable_ts,
                disable_timestamp=ts,
            ))
            current_enable_ts = None
    # If still enabled at EOF → drop the incomplete session

    if not sessions:
        return []

    # ── Assign records to sessions ───────────────────────────────────────
    for session in sessions:
        et = session.enable_timestamp
        dt = session.disable_timestamp
        for rec in records:
            if _is_start_record(rec):
                # Include START records defined at-or-before the session
                if rec.timestamp <= et:
                    session.records.append(rec)
            elif rec.entry != CONTROL_ENTRY:
                # Include data records inside the session window
                if et <= rec.timestamp <= dt:
                    session.records.append(rec)

    # Ensure every data entry has a corresponding START record
    for session in sessions:
        used_entries = {r.entry for r in session.records if r.entry != CONTROL_ENTRY}
        start_entries: set[int] = set()
        for r in session.records:
            if _is_start_record(r):
                sr = _decode_start_data(r.data)
                start_entries.add(sr.entry_id)

        for eid in used_entries:
            if eid not in start_entries and eid in entry_table:
                session.records.insert(0, Record(
                    entry=CONTROL_ENTRY,
                    timestamp=session.enable_timestamp,
                    data=_build_start_payload(entry_table[eid]),
                    file_offset=-1,
                    total_size=0,
                ))

    # Include schema/initialization data records in every session.
    #
    # Struct schema definitions (type "structschema") and protobuf descriptors
    # are published once at robot boot with early timestamps that fall outside
    # any session's time range.  Without these records, AdvantageScope cannot
    # decode struct/proto fields.
    schema_entry_ids: set[int] = set()
    for eid, sr in entry_table.items():
        if (
            sr.type_str == "structschema"
            or "/.schema/" in sr.name
            or sr.type_str.startswith("proto:")
            or sr.type_str.startswith("protobuf:")
        ):
            schema_entry_ids.add(eid)

    if schema_entry_ids:
        # Collect schema data records not already assigned to sessions
        assigned_in_any = set()
        for session in sessions:
            for r in session.records:
                if r.entry != CONTROL_ENTRY:
                    assigned_in_any.add((r.entry, r.timestamp))

        schema_data: list[Record] = []
        for rec in records:
            if (
                rec.entry in schema_entry_ids
                and rec.entry != CONTROL_ENTRY
                and (rec.entry, rec.timestamp) not in assigned_in_any
            ):
                schema_data.append(rec)

        # Add schema data to every session, timestamped at enable so the
        # timeline range stays reasonable.
        for session in sessions:
            for schema_rec in schema_data:
                session.records.append(Record(
                    entry=schema_rec.entry,
                    timestamp=session.enable_timestamp,
                    data=schema_rec.data,
                    file_offset=-1,
                    total_size=0,
                ))

    return sessions


# ── Atomic file writing ──────────────────────────────────────────────────────

def _write_session_file_atomic(
    session: Session, output_path: Path, extra_header: str,
) -> None:
    """Write a session to a wpilog file atomically (temp + rename)."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path_str = tempfile.mkstemp(
        dir=str(output_path.parent), suffix=".wpilog.tmp",
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(_encode_header(extra_header))
            starts = [r for r in session.records if _is_start_record(r)]
            data_recs = [r for r in session.records if not _is_start_record(r)]
            data_recs.sort(key=lambda r: r.timestamp)
            for rec in starts + data_recs:
                f.write(_encode_record(rec.entry, rec.timestamp, rec.data))
        os.replace(tmp_path_str, str(output_path))
    except BaseException:
        try:
            os.unlink(tmp_path_str)
        except OSError:
            pass
        raise


# ── Main splitter class ──────────────────────────────────────────────────────

class WpilogSplitter:
    """Splits wpilog files containing multiple sessions into per-session files.

    Session files are named ``{original_stem}_session{N}.wpilog`` (1-indexed).

    **Rigorous new-vs-old detection:**

    * Session N within a source file is stable: the file only grows by
      appending, so existing session indices never shift.
    * A session file is "already extracted" if and only if the corresponding
      output file exists.  No external counter or hash is required.
    * Incomplete sessions (robot still enabled at EOF) are never extracted.
      They will be picked up on the next processing pass after the robot
      disables and the source file is re-downloaded.
    * Session files are written atomically (temp + rename) so a crash can
      never leave a half-written file that blocks future extraction.

    A lightweight tracker (``.split_tracker.json``) records the source file
    size at which each stem was last processed.  This is **only** used as an
    optimisation so that ``LocalDownloader.list_new_files()`` can skip
    re-copying an unchanged source.  It plays no role in session identity.

    When the ``wpilog-split`` Rust binary is available, it handles all
    heavy lifting (parsing, session detection, file writing) for ~80x
    faster performance.  Falls back to pure Python otherwise.
    """

    def __init__(self, output_dir: Path) -> None:
        self._output_dir = output_dir
        self._tracker_path = output_dir / ".split_tracker.json"
        self._tracker: dict[str, int] = {}
        self._load_tracker()
        self._rust_bin = _find_rust_binary()
        if self._rust_bin is not None:
            console.print(
                f"[dim]wpilog-split: using Rust backend ({self._rust_bin})[/dim]"
            )

    # ── Tracker persistence ──────────────────────────────────────────────

    def _load_tracker(self) -> None:
        if self._tracker_path.exists():
            try:
                with open(self._tracker_path) as f:
                    self._tracker = json.load(f)
            except (json.JSONDecodeError, OSError):
                self._tracker = {}

    def _save_tracker(self) -> None:
        self._output_dir.mkdir(parents=True, exist_ok=True)
        with open(self._tracker_path, "w") as f:
            json.dump(self._tracker, f, indent=2)

    @property
    def processed_sizes(self) -> dict[str, int]:
        """Snapshot of {source_stem: last_processed_size}.

        Passed to ``LocalDownloader`` so it can skip re-copying a source
        that was already fully processed at this size.
        """
        return dict(self._tracker)

    def is_already_processed(self, source_stem: str, source_size: int) -> bool:
        """True if *source_stem* was last processed at exactly *source_size*."""
        return self._tracker.get(source_stem) == source_size

    # ── Public API ───────────────────────────────────────────────────────

    @staticmethod
    def is_session_file(filename: str) -> bool:
        """True if *filename* matches the ``_session{N}.wpilog`` pattern."""
        return SESSION_FILE_RE.match(filename) is not None

    def process_wpilog(self, wpilog_path: Path) -> list[Path]:
        """Process a single wpilog file.

        * 0–1 completed sessions → leave the file as-is, return ``[path]``.
        * 2+ completed sessions → write per-session files, remove the
          multi-session source, return the list of session file paths.

        Session files that already exist are **never** overwritten.

        Uses the Rust ``wpilog-split`` binary when available, falling back
        to pure Python otherwise.
        """
        if self._rust_bin is not None:
            result = self._process_rust(wpilog_path)
            if result is not None:
                return result
            # Rust binary failed — fall through to Python
        return self._process_python(wpilog_path)

    def process_directory(self) -> None:
        """Scan *output_dir* for unsplit multi-session files and split them.

        Called at startup to clean up files already in the logs directory.
        Files matching the ``_session{N}`` pattern are skipped (they are
        already the output of a previous split).  Files that were already
        processed at their current size are also skipped.
        """
        if not self._output_dir.is_dir():
            return

        for path in sorted(self._output_dir.glob("*.wpilog")):
            if self.is_session_file(path.name):
                continue
            # Skip files already processed at this exact size
            if self.is_already_processed(path.stem, path.stat().st_size):
                continue
            console.print(f"Checking [bold]{path.name}[/bold] for sessions...")
            self.process_wpilog(path)

    # ── Rust backend ─────────────────────────────────────────────────────

    def _process_rust(self, wpilog_path: Path) -> list[Path] | None:
        """Delegate splitting to the Rust ``wpilog-split`` binary.

        Returns the list of result paths on success, or ``None`` if the
        Rust binary failed (so the caller can fall back to Python).
        """
        if not wpilog_path.exists():
            return []

        file_size = wpilog_path.stat().st_size
        stem = wpilog_path.stem

        try:
            result = subprocess.run(
                [
                    str(self._rust_bin),
                    "process",
                    str(wpilog_path),
                    "--output-dir",
                    str(self._output_dir),
                ],
                capture_output=True,
                text=True,
                timeout=600,  # 10 minute timeout for very large files
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            console.print(f"[yellow]wpilog-split failed ({exc}), falling back to Python[/yellow]")
            return None

        if result.returncode != 0:
            console.print(
                f"[yellow]wpilog-split exited {result.returncode}: "
                f"{result.stderr.strip()}, falling back to Python[/yellow]"
            )
            return None

        try:
            output = json.loads(result.stdout)
        except json.JSONDecodeError:
            console.print("[yellow]wpilog-split produced invalid JSON, falling back to Python[/yellow]")
            return None

        sessions_found = output.get("sessions_found", 0)

        if sessions_found <= 1:
            # Nothing to split — update tracker and leave file alone
            self._tracker[stem] = file_size
            self._save_tracker()
            return [wpilog_path]

        # 2+ sessions → collect results
        result_paths: list[Path] = []
        new_count = 0

        for sr in output.get("results", []):
            session_path = self._output_dir / sr["filename"]
            result_paths.append(session_path)

            if sr["status"] == "written":
                new_count += 1
                console.print(
                    f"  [green]+[/green] {sr['filename']} "
                    f"({sr['data_records']} records, {sr['duration_secs']:.1f}s)"
                )

        # Always update tracker after successful processing
        self._tracker[stem] = file_size
        self._save_tracker()

        # Remove the multi-session source from the output directory
        wpilog_path.unlink()
        if new_count > 0:
            console.print(
                f"  Extracted {new_count} new session(s), "
                f"removed {wpilog_path.name}"
            )
        else:
            console.print(
                f"  All {sessions_found} sessions already extracted, "
                f"removed {wpilog_path.name}"
            )

        return result_paths

    # ── Pure-Python fallback ─────────────────────────────────────────────

    def _process_python(self, wpilog_path: Path) -> list[Path]:
        """Pure-Python splitting fallback (slow for large files)."""
        if not wpilog_path.exists():
            return []

        file_size = wpilog_path.stat().st_size
        data = wpilog_path.read_bytes()
        try:
            records = parse_records(data)
        except ValueError:
            return [wpilog_path]  # unparseable → leave as-is

        sessions = find_sessions(records)
        stem = wpilog_path.stem

        if len(sessions) <= 1:
            # Nothing to split — update tracker and leave file alone
            self._tracker[stem] = file_size
            self._save_tracker()
            return [wpilog_path]

        # ── 2+ sessions → split ─────────────────────────────────────────
        extra_header = _get_extra_header(data)
        self._output_dir.mkdir(parents=True, exist_ok=True)

        result_paths: list[Path] = []
        new_count = 0

        for i, session in enumerate(sessions, start=1):
            session_path = self._output_dir / f"{stem}_session{i}.wpilog"

            if session_path.exists():
                result_paths.append(session_path)
                continue

            _write_session_file_atomic(session, session_path, extra_header)
            result_paths.append(session_path)
            new_count += 1

            duration = (session.disable_timestamp - session.enable_timestamp) / 1_000_000
            data_count = sum(1 for r in session.records if r.entry != CONTROL_ENTRY)
            console.print(
                f"  [green]+[/green] {session_path.name} "
                f"({data_count} records, {duration:.1f}s)"
            )

        # Always update the tracker after successfully processing a file.
        self._tracker[stem] = file_size
        self._save_tracker()

        # Remove the multi-session source from the output directory
        wpilog_path.unlink()
        if new_count > 0:
            console.print(
                f"  Extracted {new_count} new session(s), "
                f"removed {wpilog_path.name}"
            )
        else:
            console.print(
                f"  All {len(sessions)} sessions already extracted, "
                f"removed {wpilog_path.name}"
            )

        return result_paths

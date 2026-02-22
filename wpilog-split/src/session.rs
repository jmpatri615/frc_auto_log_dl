//! Session detection, record assignment, and file writing.
//!
//! A "session" is a completed enable→disable cycle.  This module finds those
//! boundaries, assigns records to sessions, and writes per-session wpilog
//! files using zero-copy raw byte transfers from the memory-mapped source.

use std::collections::HashSet;
use std::fs;
use std::io::{self, BufWriter, Write};
use std::path::Path;

use crate::wpilog::{
    build_start_payload, encode_header, encode_record, is_start_record, start_record_entry_id,
    FileIndex, StartInfo, CONTROL_ENTRY, ENABLED_FIELD_NAMES, INVERTED_ENABLED_FIELDS,
};

// ── Schema detection ───────────────────────────────────────────────────────

/// Entry types whose data records contain schema/initialization data that must
/// be included in every session file (they're published once at robot boot and
/// are needed to decode struct/proto fields throughout the log).
fn is_schema_entry(info: &StartInfo) -> bool {
    info.type_str == "structschema"
        || info.name.contains("/.schema/")
        || info.type_str.starts_with("proto:")
        || info.type_str.starts_with("protobuf:")
}

// ── Types ───────────────────────────────────────────────────────────────────

/// A completed enable→disable session.
pub struct Session {
    /// 1-based session index within the source file.
    pub index: usize,
    /// Timestamp (microseconds) of the enable transition.
    pub enable_ts: i64,
    /// Timestamp (microseconds) of the disable transition.
    pub disable_ts: i64,
}

/// A session with its assigned record indices, ready for writing.
pub struct SessionRecords {
    pub session: Session,
    /// Indices into `FileIndex.records` for START records to include.
    pub start_indices: Vec<usize>,
    /// Indices into `FileIndex.records` for data records to include.
    pub data_indices: Vec<usize>,
    /// START records that must be synthesized (entry defined after session start
    /// but referenced by data records within the session).
    pub synthetic_starts: Vec<StartInfo>,
    /// Indices into `FileIndex.records` for schema/initialization data records
    /// that must be included in every session (e.g. struct schema definitions).
    /// These are re-encoded with the session's enable timestamp to keep the
    /// timeline range reasonable.
    pub schema_data_indices: Vec<usize>,
}

// ── Session detection ───────────────────────────────────────────────────────

/// Find all **completed** enable→disable sessions in the file.
///
/// If the robot is still enabled at EOF, the incomplete session is dropped.
/// It will be picked up on the next processing pass after the robot disables.
pub fn find_sessions(index: &FileIndex, data: &[u8]) -> Vec<Session> {
    // Find the enabled field's entry ID from START records
    let mut enabled_entry_id: Option<u32> = None;
    let mut inverted = false;

    for info in index.starts.values() {
        if ENABLED_FIELD_NAMES.contains(&info.name.as_str()) {
            enabled_entry_id = Some(info.entry_id);
            inverted = false;
            break;
        }
        if INVERTED_ENABLED_FIELDS.contains(&info.name.as_str()) {
            enabled_entry_id = Some(info.entry_id);
            inverted = true;
            break;
        }
    }

    let enabled_entry_id = match enabled_entry_id {
        Some(id) => id,
        None => return Vec::new(),
    };

    // Collect enable/disable transitions
    let mut transitions: Vec<(i64, bool)> = Vec::new();
    for rec in &index.records {
        if rec.entry_id == enabled_entry_id && rec.payload_size == 1 {
            let val = data[rec.payload_offset] != 0;
            let enabled = if inverted { !val } else { val };
            transitions.push((rec.timestamp, enabled));
        }
    }

    if transitions.is_empty() {
        return Vec::new();
    }

    // Build completed enable→disable pairs only
    let mut sessions = Vec::new();
    let mut current_enable_ts: Option<i64> = None;
    let mut session_index = 1usize;

    for (ts, enabled) in &transitions {
        if *enabled && current_enable_ts.is_none() {
            current_enable_ts = Some(*ts);
        } else if !*enabled && current_enable_ts.is_some() {
            sessions.push(Session {
                index: session_index,
                enable_ts: current_enable_ts.unwrap(),
                disable_ts: *ts,
            });
            current_enable_ts = None;
            session_index += 1;
        }
    }
    // Incomplete session at EOF is intentionally dropped

    sessions
}

// ── Record assignment ───────────────────────────────────────────────────────

/// Assign records to sessions and identify any START records that need
/// to be synthesized.
///
/// Uses a single linear pass through the record index.  This matches the
/// Python implementation's semantics exactly (no binary search assumption
/// about timestamp ordering — wpilog files can have slight out-of-order
/// timestamps when multiple threads write concurrently).
pub fn assign_records(
    sessions: &[Session],
    index: &FileIndex,
    data: &[u8],
) -> Vec<SessionRecords> {
    if sessions.is_empty() {
        return Vec::new();
    }

    let mut results: Vec<SessionRecords> = sessions
        .iter()
        .map(|s| SessionRecords {
            session: Session {
                index: s.index,
                enable_ts: s.enable_ts,
                disable_ts: s.disable_ts,
            },
            start_indices: Vec::new(),
            data_indices: Vec::new(),
            synthetic_starts: Vec::new(),
            schema_data_indices: Vec::new(),
        })
        .collect();

    // Single pass: assign each record to the appropriate session(s)
    for (i, rec) in index.records.iter().enumerate() {
        if is_start_record(data, rec) {
            // Include in all sessions where this START predates the enable
            for sr in results.iter_mut() {
                if rec.timestamp <= sr.session.enable_ts {
                    sr.start_indices.push(i);
                }
            }
        } else if rec.entry_id != CONTROL_ENTRY {
            // Data record — assign to the session containing this timestamp
            for sr in results.iter_mut() {
                if sr.session.enable_ts <= rec.timestamp
                    && rec.timestamp <= sr.session.disable_ts
                {
                    sr.data_indices.push(i);
                    break; // sessions don't overlap
                }
            }
        }
    }

    // Ensure every referenced entry has a corresponding START record
    for sr in results.iter_mut() {
        let used_entries: HashSet<u32> = sr
            .data_indices
            .iter()
            .map(|&di| index.records[di].entry_id)
            .collect();

        let mut included_start_entries: HashSet<u32> = HashSet::new();
        for &si in &sr.start_indices {
            if let Some(eid) = start_record_entry_id(data, &index.records[si]) {
                included_start_entries.insert(eid);
            }
        }

        for eid in &used_entries {
            if !included_start_entries.contains(eid) {
                if let Some(info) = index.starts.get(eid) {
                    sr.synthetic_starts.push(info.clone());
                }
            }
        }
    }

    // Include schema/initialization data records in every session.
    //
    // Struct schema definitions (type "structschema") and protobuf descriptors
    // are published once at robot boot with early timestamps that fall outside
    // any session's time range.  Without these records, AdvantageScope cannot
    // decode struct/proto fields.  We identify unassigned data records for
    // schema entries and add them to every session.
    let schema_entry_ids: HashSet<u32> = index
        .starts
        .values()
        .filter(|info| is_schema_entry(info))
        .map(|info| info.entry_id)
        .collect();

    if !schema_entry_ids.is_empty() {
        // Collect indices of all data records already assigned to some session
        let assigned_indices: HashSet<usize> = results
            .iter()
            .flat_map(|sr| sr.data_indices.iter().copied())
            .collect();

        // Find unassigned schema data records
        let schema_indices: Vec<usize> = index
            .records
            .iter()
            .enumerate()
            .filter(|(i, rec)| {
                rec.entry_id != CONTROL_ENTRY
                    && schema_entry_ids.contains(&rec.entry_id)
                    && !assigned_indices.contains(i)
            })
            .map(|(i, _)| i)
            .collect();

        // Add to every session
        for sr in results.iter_mut() {
            sr.schema_data_indices = schema_indices.clone();
        }
    }

    results
}

// ── File writing ────────────────────────────────────────────────────────────

/// Write a session to a wpilog file atomically (temp + rename).
///
/// START and data records are copied as **raw bytes** from the memory-mapped
/// source — no decode/re-encode.  Only synthetic START records (for entries
/// declared after the session started) are freshly encoded.
///
/// Returns the number of bytes written.
pub fn write_session_file(
    sr: &SessionRecords,
    file_index: &FileIndex,
    source_data: &[u8],
    output_path: &Path,
) -> io::Result<u64> {
    let parent = output_path.parent().unwrap_or(Path::new("."));
    let temp_name = format!(
        ".{}.tmp",
        output_path
            .file_name()
            .unwrap_or_default()
            .to_string_lossy()
    );
    let temp_path = parent.join(&temp_name);

    let write_result = (|| -> io::Result<()> {
        let file = fs::File::create(&temp_path)?;
        let mut w = BufWriter::with_capacity(256 * 1024, file);

        // Header
        w.write_all(&encode_header(&file_index.extra_header))?;

        // Synthetic START records (entries declared after session start)
        for info in &sr.synthetic_starts {
            let payload = build_start_payload(info);
            let encoded = encode_record(CONTROL_ENTRY, sr.session.enable_ts, &payload);
            w.write_all(&encoded)?;
        }

        // Included START records — raw byte copy from source
        for &si in &sr.start_indices {
            let rec = &file_index.records[si];
            w.write_all(&source_data[rec.file_offset..rec.file_offset + rec.total_size])?;
        }

        // Schema/initialization data records — re-encoded with session
        // timestamp so the timeline range stays reasonable (schemas are
        // published at boot with timestamps near 0, but sessions may start
        // much later).
        for &di in &sr.schema_data_indices {
            let rec = &file_index.records[di];
            let payload =
                &source_data[rec.payload_offset..rec.payload_offset + rec.payload_size];
            let encoded = encode_record(rec.entry_id, sr.session.enable_ts, payload);
            w.write_all(&encoded)?;
        }

        // Data records — raw byte copy from source (the big win)
        for &di in &sr.data_indices {
            let rec = &file_index.records[di];
            w.write_all(&source_data[rec.file_offset..rec.file_offset + rec.total_size])?;
        }

        w.flush()?;
        Ok(())
    })();

    if let Err(e) = write_result {
        let _ = fs::remove_file(&temp_path);
        return Err(e);
    }

    // Atomic rename
    fs::rename(&temp_path, output_path)?;
    let size = fs::metadata(output_path)?.len();
    Ok(size)
}

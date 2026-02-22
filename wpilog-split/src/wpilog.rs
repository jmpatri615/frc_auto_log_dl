//! wpilog binary format: header parsing, record indexing, and encoding.
//!
//! The format is documented at:
//!   https://github.com/wpilibsuite/allwpilib/blob/main/wpiutil/doc/datalog.adoc
//!
//! This module builds a lightweight **index** over the file without copying
//! any record payloads.  Each `RecordRef` stores the byte offset and size
//! so the caller can copy raw bytes from the memory-mapped source when
//! writing session files — zero decode/re-encode for data records.

use std::collections::HashMap;

// ── Format constants ────────────────────────────────────────────────────────

pub const HEADER_MAGIC: &[u8; 6] = b"WPILOG";
pub const HEADER_VERSION: u16 = 0x0100;

pub const CONTROL_ENTRY: u32 = 0;
pub const CONTROL_START: u8 = 0;
#[allow(dead_code)]
pub const CONTROL_FINISH: u8 = 1;

/// Field names whose boolean value indicates "robot enabled".
pub const ENABLED_FIELD_NAMES: &[&str] = &[
    "DS:enabled",
    "/DriverStation/Enabled",
    "NT:/AdvantageKit/DriverStation/Enabled",
    "/Robot/Enabled",
];

/// Field names where `true` means *disabled* (inverted logic).
pub const INVERTED_ENABLED_FIELDS: &[&str] = &["/DSLog/Status/DSDisabled"];

// ── Public types ────────────────────────────────────────────────────────────

/// Lightweight index entry for one record — no payload copy.
#[derive(Clone)]
pub struct RecordRef {
    /// Byte offset where this record starts in the source file.
    pub file_offset: usize,
    /// Total bytes consumed (header + payload).
    pub total_size: usize,
    /// Decoded entry ID (0 = control record).
    pub entry_id: u32,
    /// Decoded timestamp in microseconds.
    pub timestamp: i64,
    /// Byte offset of the payload within the source file.
    pub payload_offset: usize,
    /// Length of the payload in bytes.
    pub payload_size: usize,
}

/// Decoded START control record metadata.
#[derive(Clone)]
pub struct StartInfo {
    pub entry_id: u32,
    pub name: String,
    pub type_str: String,
    pub metadata: String,
}

/// Complete index of a wpilog file.
pub struct FileIndex {
    pub extra_header: String,
    pub records: Vec<RecordRef>,
    /// Maps declared entry IDs to their START record info.
    pub starts: HashMap<u32, StartInfo>,
}

// ── Variable-length integer codec ───────────────────────────────────────────

/// Read a variable-length little-endian integer (up to 8 bytes).
///
/// Sign extension only applies when `length >= 8` and the high bit of the
/// 8th byte is set (matching the WPILib spec and the Python implementation).
fn read_variable_int(data: &[u8], offset: usize, length: usize) -> i64 {
    let mut value: i64 = 0;
    let n = length.min(8);
    for i in 0..n {
        if offset + i >= data.len() {
            return value;
        }
        let mut byte = data[offset + i] as i64;
        if i == 7 {
            if byte & 0x80 != 0 {
                value -= 1i64 << 63;
            }
            byte &= 0x7F;
        }
        value |= byte << (i * 8);
    }
    value
}

/// Encode an integer using the fewest necessary bytes (LE).
pub fn encode_variable_int(value: i64) -> Vec<u8> {
    let raw = value.to_le_bytes();
    for i in (1..8).rev() {
        if raw[i] != 0 {
            return raw[..=i].to_vec();
        }
    }
    vec![raw[0]]
}

// ── Encoding helpers ────────────────────────────────────────────────────────

/// Encode a wpilog file header.
pub fn encode_header(extra_header: &str) -> Vec<u8> {
    let extra = extra_header.as_bytes();
    let mut buf = Vec::with_capacity(12 + extra.len());
    buf.extend_from_slice(HEADER_MAGIC);
    buf.extend_from_slice(&HEADER_VERSION.to_le_bytes());
    buf.extend_from_slice(&(extra.len() as u32).to_le_bytes());
    buf.extend_from_slice(extra);
    buf
}

/// Encode a single wpilog record (header + payload).
pub fn encode_record(entry: u32, timestamp: i64, payload: &[u8]) -> Vec<u8> {
    let entry_data = encode_variable_int(entry as i64);
    let size_data = encode_variable_int(payload.len() as i64);
    let ts_data = encode_variable_int(timestamp);

    let bitfield: u8 = ((entry_data.len() - 1) as u8 & 0x3)
        | (((size_data.len() - 1) as u8 & 0x3) << 2)
        | (((ts_data.len() - 1) as u8 & 0x7) << 4);

    let total = 1 + entry_data.len() + size_data.len() + ts_data.len() + payload.len();
    let mut buf = Vec::with_capacity(total);
    buf.push(bitfield);
    buf.extend_from_slice(&entry_data);
    buf.extend_from_slice(&size_data);
    buf.extend_from_slice(&ts_data);
    buf.extend_from_slice(payload);
    buf
}

/// Build the raw payload bytes for a START control record.
pub fn build_start_payload(info: &StartInfo) -> Vec<u8> {
    let mut buf = Vec::new();
    buf.push(CONTROL_START);
    buf.extend_from_slice(&info.entry_id.to_le_bytes());
    for text in [&info.name, &info.type_str, &info.metadata] {
        let encoded = text.as_bytes();
        buf.extend_from_slice(&(encoded.len() as u32).to_le_bytes());
        buf.extend_from_slice(encoded);
    }
    buf
}

// ── START record decoding ───────────────────────────────────────────────────

/// Decode a START control record payload into a `StartInfo`.
fn decode_start_payload(payload: &[u8]) -> Option<StartInfo> {
    if payload.len() < 17 || payload[0] != CONTROL_START {
        return None;
    }
    let entry_id = u32::from_le_bytes(payload[1..5].try_into().ok()?);
    let mut pos = 5;
    let mut parts = Vec::with_capacity(3);
    for _ in 0..3 {
        if pos + 4 > payload.len() {
            return None;
        }
        let len = u32::from_le_bytes(payload[pos..pos + 4].try_into().ok()?) as usize;
        pos += 4;
        if pos + len > payload.len() {
            return None;
        }
        parts.push(String::from_utf8_lossy(&payload[pos..pos + len]).into_owned());
        pos += len;
    }
    Some(StartInfo {
        entry_id,
        name: parts.remove(0),
        type_str: parts.remove(0),
        metadata: parts.remove(0),
    })
}

/// Extract just the declared entry ID from a START control record's raw data.
///
/// Cheaper than `decode_start_payload` when you only need the entry ID
/// (used during session record assignment to check coverage).
pub fn start_record_entry_id(data: &[u8], rec: &RecordRef) -> Option<u32> {
    if rec.entry_id != CONTROL_ENTRY || rec.payload_size < 5 {
        return None;
    }
    let p = rec.payload_offset;
    if data[p] != CONTROL_START {
        return None;
    }
    Some(u32::from_le_bytes(data[p + 1..p + 5].try_into().ok()?))
}

/// True if this record is a START control record.
pub fn is_start_record(data: &[u8], rec: &RecordRef) -> bool {
    rec.entry_id == CONTROL_ENTRY
        && rec.payload_size >= 17
        && data[rec.payload_offset] == CONTROL_START
}

// ── File indexing ───────────────────────────────────────────────────────────

/// Build a complete index of the wpilog file.
///
/// Validates the header, scans all records, and decodes START control records
/// to build the entry table.  Record payloads are **not** copied — each
/// `RecordRef` stores the byte offset and size for zero-copy access later.
pub fn index_file(data: &[u8]) -> Result<FileIndex, String> {
    if data.len() < 12 {
        return Err("File too small to be a valid wpilog".into());
    }
    if &data[..6] != HEADER_MAGIC {
        return Err("Invalid wpilog magic bytes".into());
    }
    let version = u16::from_le_bytes(data[6..8].try_into().unwrap());
    if version != HEADER_VERSION {
        return Err(format!("Unsupported wpilog version: 0x{version:04x}"));
    }

    let extra_size = u32::from_le_bytes(data[8..12].try_into().unwrap()) as usize;
    let extra_header = if extra_size > 0 && 12 + extra_size <= data.len() {
        String::from_utf8_lossy(&data[12..12 + extra_size]).into_owned()
    } else {
        String::new()
    };

    let mut pos = 12 + extra_size;
    let mut records = Vec::new();
    let mut starts = HashMap::new();

    while pos < data.len() {
        if pos + 1 > data.len() {
            break;
        }

        let record_start = pos;
        let bitfield = data[pos];
        let entry_len = ((bitfield & 0x3) + 1) as usize;
        let size_len = (((bitfield >> 2) & 0x3) + 1) as usize;
        let ts_len = (((bitfield >> 4) & 0x7) + 1) as usize;
        let header_len = 1 + entry_len + size_len + ts_len;

        if pos + header_len > data.len() {
            break;
        }

        let entry_raw = read_variable_int(data, pos + 1, entry_len);
        let payload_size_raw = read_variable_int(data, pos + 1 + entry_len, size_len);
        let timestamp = read_variable_int(data, pos + 1 + entry_len + size_len, ts_len);

        if entry_raw < 0 || payload_size_raw < 0 {
            break;
        }

        let entry_id = entry_raw as u32;
        let payload_size = payload_size_raw as usize;

        if pos + header_len + payload_size > data.len() {
            break;
        }

        let payload_offset = pos + header_len;

        // Decode START control records into the entry table
        if entry_id == CONTROL_ENTRY && payload_size >= 17 && data[payload_offset] == CONTROL_START
        {
            if let Some(info) =
                decode_start_payload(&data[payload_offset..payload_offset + payload_size])
            {
                starts.insert(info.entry_id, info);
            }
        }

        records.push(RecordRef {
            file_offset: record_start,
            total_size: header_len + payload_size,
            entry_id,
            timestamp,
            payload_offset,
            payload_size,
        });

        pos += header_len + payload_size;
    }

    Ok(FileIndex {
        extra_header,
        records,
        starts,
    })
}

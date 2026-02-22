//! CLI for splitting multi-session wpilog files into per-session files.
//!
//! Usage:
//!   wpilog-split process <input.wpilog> --output-dir <dir>
//!   wpilog-split info <input.wpilog>
//!
//! Output is JSON to stdout for machine consumption by the Python wrapper.

mod session;
mod wpilog;

use std::path::PathBuf;

use clap::{Parser, Subcommand};
use memmap2::Mmap;
use serde::Serialize;

// ── CLI ─────────────────────────────────────────────────────────────────────

#[derive(Parser)]
#[command(name = "wpilog-split")]
#[command(about = "Fast wpilog multi-session file splitter")]
struct Cli {
    #[command(subcommand)]
    command: Commands,
}

#[derive(Subcommand)]
enum Commands {
    /// Split a wpilog file into per-session files
    Process {
        /// Input wpilog file
        input: PathBuf,
        /// Output directory for session files
        #[arg(short, long)]
        output_dir: PathBuf,
    },
    /// Show session count and file info without writing anything
    Info {
        /// Input wpilog file
        input: PathBuf,
    },
}

// ── JSON output types ───────────────────────────────────────────────────────

#[derive(Serialize)]
struct ProcessOutput {
    sessions_found: usize,
    results: Vec<SessionResult>,
}

#[derive(Serialize)]
struct SessionResult {
    index: usize,
    filename: String,
    /// "written" or "skipped_exists"
    status: String,
    data_records: usize,
    duration_secs: f64,
    bytes_written: u64,
}

#[derive(Serialize)]
struct InfoOutput {
    sessions_found: usize,
    total_records: usize,
    file_size: u64,
}

// ── Commands ────────────────────────────────────────────────────────────────

fn cmd_process(input: &PathBuf, output_dir: &PathBuf) -> Result<(), String> {
    let file = std::fs::File::open(input)
        .map_err(|e| format!("Failed to open {}: {e}", input.display()))?;
    let mmap = unsafe { Mmap::map(&file) }
        .map_err(|e| format!("Failed to mmap {}: {e}", input.display()))?;

    let file_index = wpilog::index_file(&mmap)?;
    let sessions = session::find_sessions(&file_index, &mmap);

    // 0-1 sessions: nothing to split
    if sessions.len() <= 1 {
        let output = ProcessOutput {
            sessions_found: sessions.len(),
            results: Vec::new(),
        };
        println!("{}", serde_json::to_string(&output).unwrap());
        return Ok(());
    }

    // 2+ sessions: assign records and write session files
    let session_records = session::assign_records(&sessions, &file_index, &mmap);
    let stem = input
        .file_stem()
        .unwrap_or_default()
        .to_string_lossy();

    std::fs::create_dir_all(output_dir)
        .map_err(|e| format!("Failed to create output dir: {e}"))?;

    let mut results = Vec::new();

    for sr in &session_records {
        let filename = format!("{stem}_session{}.wpilog", sr.session.index);
        let output_path = output_dir.join(&filename);

        let duration_secs =
            (sr.session.disable_ts - sr.session.enable_ts) as f64 / 1_000_000.0;

        if output_path.exists() {
            results.push(SessionResult {
                index: sr.session.index,
                filename,
                status: "skipped_exists".into(),
                data_records: sr.data_indices.len(),
                duration_secs,
                bytes_written: 0,
            });
            continue;
        }

        let bytes_written =
            session::write_session_file(sr, &file_index, &mmap, &output_path)
                .map_err(|e| format!("Failed to write {}: {e}", output_path.display()))?;

        results.push(SessionResult {
            index: sr.session.index,
            filename,
            status: "written".into(),
            data_records: sr.data_indices.len(),
            duration_secs,
            bytes_written,
        });
    }

    let output = ProcessOutput {
        sessions_found: sessions.len(),
        results,
    };
    println!("{}", serde_json::to_string(&output).unwrap());
    Ok(())
}

fn cmd_info(input: &PathBuf) -> Result<(), String> {
    let file = std::fs::File::open(input)
        .map_err(|e| format!("Failed to open {}: {e}", input.display()))?;
    let file_size = file
        .metadata()
        .map_err(|e| format!("Failed to stat {}: {e}", input.display()))?
        .len();
    let mmap = unsafe { Mmap::map(&file) }
        .map_err(|e| format!("Failed to mmap {}: {e}", input.display()))?;

    let file_index = wpilog::index_file(&mmap)?;
    let sessions = session::find_sessions(&file_index, &mmap);

    let output = InfoOutput {
        sessions_found: sessions.len(),
        total_records: file_index.records.len(),
        file_size,
    };
    println!("{}", serde_json::to_string(&output).unwrap());
    Ok(())
}

// ── Entry point ─────────────────────────────────────────────────────────────

fn main() {
    let cli = Cli::parse();

    let result = match cli.command {
        Commands::Process { input, output_dir } => cmd_process(&input, &output_dir),
        Commands::Info { input } => cmd_info(&input),
    };

    if let Err(e) = result {
        eprintln!("Error: {e}");
        std::process::exit(1);
    }
}

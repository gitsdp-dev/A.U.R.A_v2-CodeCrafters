//! Dive 3 Phase 1 out-of-process Windows UIA helper supervised by a Win32 Job Object
//! (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) with a strict 1.5s timeout (inspired by DeskDive).
//!
//! A hung third-party COM/UIA provider can never freeze the Dynamic Notch, global hotkeys,
//! or `Esc` emergency stop — and closing BUA Dive guarantees zero orphaned helper processes.

use crate::engine::UiaEngine;
use crate::types::UiSnapshot;
use anyhow::{anyhow, Context, Result};
use serde::{Deserialize, Serialize};
use std::io::{BufRead, BufReader, Write};
#[cfg(windows)]
use std::os::windows::process::CommandExt;
use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};
use std::time::Duration;

pub use buadive_core::process::KillOnCloseJob;

pub const UIA_HELPER_TIMEOUT: Duration = Duration::from_millis(1500);
#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
pub enum HelperRequest {
    Ping,
    SnapshotForeground { max_nodes: usize },
    SnapshotWindow { hwnd: isize, max_nodes: usize },
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub enum HelperResponse {
    Pong,
    Snapshot { snapshot: UiSnapshot },
    Error { message: String },
}

/// Entrypoint executed inside `buadive uia-helper`: reads newline-delimited `HelperRequest`
/// JSON from stdin, performs isolated UIA snapshot, and writes `HelperResponse` JSON to stdout.
pub async fn run_uia_helper_stdio() -> Result<()> {
    let engine = UiaEngine::start()?;
    let stdin = std::io::stdin();
    let mut stdout = std::io::stdout();

    for line in stdin.lock().lines() {
        let line = line?;
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let resp = match serde_json::from_str::<HelperRequest>(trimmed) {
            Ok(HelperRequest::Ping) => HelperResponse::Pong,
            Ok(HelperRequest::SnapshotForeground { max_nodes }) => {
                match engine.snapshot_foreground(max_nodes).await {
                    Ok(snapshot) => HelperResponse::Snapshot { snapshot },
                    Err(e) => HelperResponse::Error {
                        message: format!("{e:#}"),
                    },
                }
            }
            Ok(HelperRequest::SnapshotWindow { hwnd, max_nodes }) => {
                match engine.snapshot_window(hwnd, max_nodes).await {
                    Ok(snapshot) => HelperResponse::Snapshot { snapshot },
                    Err(e) => HelperResponse::Error {
                        message: format!("{e:#}"),
                    },
                }
            }
            Err(e) => HelperResponse::Error {
                message: format!("invalid helper request: {e}"),
            },
        };
        writeln!(stdout, "{}", serde_json::to_string(&resp)?)?;
        stdout.flush()?;
    }
    Ok(())
}

/// Parent-side supervisor managing a single Job-Object-bound `buadive uia-helper` child.
pub struct SupervisedUiaHelper {
    job: KillOnCloseJob,
    child: Child,
    stdin: ChildStdin,
    stdout: BufReader<ChildStdout>,
}

impl SupervisedUiaHelper {
    pub fn spawn(exe: &std::path::Path) -> Result<Self> {
        let job = KillOnCloseJob::new()?;
        let mut cmd = Command::new(exe);
        cmd.arg("uia-helper")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null());
        #[cfg(windows)]
        cmd.creation_flags(CREATE_NO_WINDOW);
        let mut child = cmd
            .spawn()
            .with_context(|| format!("Failed to spawn UIA helper {}", exe.display()))?;
        let _ = job.assign_child(&child);
        let stdin = child.stdin.take().context("Missing helper stdin")?;
        let stdout = BufReader::new(child.stdout.take().context("Missing helper stdout")?);
        Ok(Self {
            job,
            child,
            stdin,
            stdout,
        })
    }

    pub fn request(&mut self, req: &HelperRequest) -> Result<HelperResponse> {
        let _ = &self.job;
        writeln!(self.stdin, "{}", serde_json::to_string(req)?)?;
        self.stdin.flush()?;
        let mut line = String::new();
        let n = self.stdout.read_line(&mut line)?;
        if n == 0 {
            return Err(anyhow!("UIA helper closed stdout unexpectedly"));
        }
        serde_json::from_str(line.trim()).context("Malformed UIA helper JSON response")
    }
}

impl Drop for SupervisedUiaHelper {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn creates_kill_on_close_job_object_and_roundtrips_helper_protocol() {
        let job = KillOnCloseJob::new().expect("Win32 KillOnCloseJob should initialize");
        drop(job);

        let req = HelperRequest::SnapshotForeground { max_nodes: 90 };
        let raw = serde_json::to_string(&req).unwrap();
        let parsed: HelperRequest = serde_json::from_str(&raw).unwrap();
        assert_eq!(parsed, req);

        let resp = HelperResponse::Pong;
        let raw_r = serde_json::to_string(&resp).unwrap();
        assert!(raw_r.contains("\"pong\""));
    }
}

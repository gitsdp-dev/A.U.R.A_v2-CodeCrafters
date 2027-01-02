use crate::harness::AgentHarness;
use anyhow::{anyhow, Result};
use buadive_core::AppConfig;
use serde::{Deserialize, Serialize};
use std::path::PathBuf;
use std::process::{Child, Command};
use std::time::{Duration, Instant};

#[cfg(windows)]
#[path = "windows.rs"]
mod platform;
#[cfg(target_os = "macos")]
#[path = "macos.rs"]
mod platform;
#[cfg(target_os = "linux")]
#[path = "linux.rs"]
mod platform;

pub use platform::run_sandbox_window_process;

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct SandboxState {
    #[serde(default)]
    pub hwnd: isize,
    pub query_text: String,
    pub submitted_text: String,
    pub turbo_enabled: bool,
    pub counter: i32,
    pub status_label: String,
}

impl SandboxState {
    fn describe(&self) -> String {
        format!(
            "Status: {} | Count: {} | Turbo: {}",
            if self.submitted_text.is_empty() {
                "Ready".to_string()
            } else {
                format!("Submitted {}", self.submitted_text)
            },
            self.counter,
            if self.turbo_enabled { "ON" } else { "OFF" }
        )
    }
}

/// Cross-process handle to the native Sandbox Target window (`buadive sandbox-window`).
/// Running out-of-process ensures authentic cross-process accessibility testing.
pub struct SandboxHandle {
    pub hwnd: isize,
    child: Child,
    state_file: PathBuf,
}

impl SandboxHandle {
    pub fn spawn() -> Result<Self> {
        let exe = std::env::current_exe()?;
        let state_file = std::env::temp_dir().join(format!(
            "buadive-sandbox-{}.json",
            uuid::Uuid::new_v4()
        ));

        let mut child = Command::new(exe)
            .arg("sandbox-window")
            .arg("--state-file")
            .arg(&state_file)
            .spawn()?;

        let deadline = Instant::now() + Duration::from_secs(5);
        let mut hwnd_found = 0isize;
        while Instant::now() < deadline {
            if let Ok(raw) = std::fs::read_to_string(&state_file) {
                if let Ok(st) = serde_json::from_str::<SandboxState>(&raw) {
                    if st.hwnd != 0 {
                        hwnd_found = st.hwnd;
                        break;
                    }
                }
            }
            std::thread::sleep(Duration::from_millis(30));
        }

        if hwnd_found == 0 {
            let _ = child.kill();
            let _ = child.wait();
            return Err(anyhow!("sandbox-window did not appear within 5s"));
        }

        Ok(Self {
            hwnd: hwnd_found,
            child,
            state_file,
        })
    }

    pub fn state(&self) -> SandboxState {
        if let Ok(raw) = std::fs::read_to_string(&self.state_file) {
            if let Ok(st) = serde_json::from_str::<SandboxState>(&raw) {
                return st;
            }
        }
        SandboxState::default()
    }

    pub fn close(mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = std::fs::remove_file(&self.state_file);
    }
}

impl Drop for SandboxHandle {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = std::fs::remove_file(&self.state_file);
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum TestMode {
    Sandbox,
    Live,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TestCaseResult {
    pub name: String,
    pub mode: TestMode,
    pub passed: bool,
    pub steps: usize,
    pub duration_ms: u64,
    pub details: String,
    pub run_id: Option<String>,
}

/// Runs deterministic UIA + executor tests directly against the out-of-process Sandbox Window.
pub async fn run_sandbox_deterministic_tests(
    harness: &AgentHarness,
    cfg: &AppConfig,
) -> Vec<TestCaseResult> {
    let mut results = Vec::new();
    let started = Instant::now();
    let sandbox = match SandboxHandle::spawn() {
        Ok(s) => s,
        Err(e) => {
            results.push(TestCaseResult {
                name: "Sandbox Window Spawn".into(),
                mode: TestMode::Sandbox,
                passed: false,
                steps: 0,
                duration_ms: 0,
                details: format!("{e:#}"),
                run_id: None,
            });
            return results;
        }
    };

    let _ = harness.executor.focus_hwnd(sandbox.hwnd);
    tokio::time::sleep(Duration::from_millis(120)).await;
    let snap = harness.executor.uia.snapshot_window(sandbox.hwnd, 40).await;
    let Ok(snap) = snap else {
        sandbox.close();
        results.push(TestCaseResult {
            name: "Sandbox UIA Snapshot".into(),
            mode: TestMode::Sandbox,
            passed: false,
            steps: 0,
            duration_ms: started.elapsed().as_millis() as u64,
            details: "Failed to capture UIA snapshot of sandbox window".into(),
            run_id: None,
        });
        return results;
    };

    let has_submit = snap.find_node(None, Some("Submit Query")).is_some();
    let has_turbo = snap.find_node(None, Some("Enable Turbo")).is_some();
    let has_counter = snap.find_node(None, Some("Increment Counter")).is_some();
    let edit_id = snap
        .nodes
        .iter()
        .find(|n| n.role == "edit")
        .map(|n| n.id.clone());

    results.push(TestCaseResult {
        name: "Sandbox UIA Tree Discovery".into(),
        mode: TestMode::Sandbox,
        passed: has_submit && has_turbo && has_counter && edit_id.is_some(),
        steps: 1,
        duration_ms: snap.captured_ms,
        details: format!(
            "Found {} nodes (submit={}, turbo={}, counter={}, edit={:?})",
            snap.nodes.len(),
            has_submit,
            has_turbo,
            has_counter,
            edit_id
        ),
        run_id: None,
    });

    // Test direct UIA typing, clicking, toggling, and incrementing
    let t2 = Instant::now();
    #[cfg(target_os = "linux")]
    let independent = AppConfig { pointer_independent_mode: true, ..cfg.clone() };
    #[cfg(target_os = "linux")]
    let cfg = &independent;
    let mut current_snap = snap;
    if let Some(eid) = edit_id {
        if let Ok(r) = harness
            .executor
            .execute(
                "type_text",
                &serde_json::json!({ "id": eid, "text": "BUADive Fast", "clear": true }),
                Some(&current_snap),
                cfg,
            )
            .await
        {
            if let Some(ns) = r.new_snapshot {
                current_snap = ns;
            }
        }
    }
    let _ = harness
        .executor
        .execute(
            "click",
            &serde_json::json!({ "name": "Submit Query" }),
            Some(&current_snap),
            cfg,
        )
        .await;
    let _ = harness
        .executor
        .execute(
            "toggle",
            &serde_json::json!({ "name": "Enable Turbo" }),
            Some(&current_snap),
            cfg,
        )
        .await;
    let _increment = harness
        .executor
        .execute(
            "click",
            &serde_json::json!({ "name": "Increment Counter" }),
            Some(&current_snap),
            cfg,
        )
        .await;

    #[cfg(target_os = "linux")]
    {
        // GTK may complete accessibility activation after the button animation.
        // Wait for the state change, without ever issuing a second click.
        let deadline = Instant::now() + Duration::from_secs(1);
        while sandbox.state().counter == 0 && Instant::now() < deadline {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    }
    #[cfg(not(target_os = "linux"))]
    tokio::time::sleep(Duration::from_millis(120)).await;
    let st = sandbox.state();
    #[cfg(target_os = "linux")]
    let passed = st.submitted_text == "BUADive Fast" && st.turbo_enabled && st.counter == 1;
    #[cfg(not(target_os = "linux"))]
    let passed = st.submitted_text == "BUADive Fast" && st.turbo_enabled && st.counter >= 1;
    results.push(TestCaseResult {
        name: "Sandbox Native UIA Execution (Type + Submit + Toggle + Click)".into(),
        mode: TestMode::Sandbox,
        passed,
        steps: 4,
        duration_ms: t2.elapsed().as_millis() as u64,
        #[cfg(not(target_os = "linux"))]
        details: st.status_label,
        #[cfg(target_os = "linux")]
        details: match _increment {
            Ok(action) => format!("{} | {}", st.status_label, action.output),
            Err(error) => format!("{} | Increment failed: {error:#}", st.status_label),
        },
        run_id: None,
    });

    // Exercise a coordinate click without supplying a UIA ID. The Linux
    // independent path must resolve the control without pointer injection.
    let pointer = buadive_cursor::cursor_pos;
    let begin = Instant::now();
    let before = pointer();
    #[cfg(target_os = "linux")]
    let pressed = if let Some(n) = current_snap.find_node(None, Some("Increment Counter")) {
        let (x, y) = n.center();

        harness.executor.execute("click", &serde_json::json!({"x": x, "y": y}),
            Some(&current_snap), cfg).await.is_ok()
    } else { false };
    #[cfg(not(target_os = "linux"))]
    let pressed = current_snap.find_node(None, Some("Increment Counter")).is_some_and(|n| {
        let (x,y) = n.center();
        buadive_cursor::mouse_click(sandbox.hwnd, x, y, false, false).is_ok()
    });
    while pressed && begin.elapsed() < Duration::from_millis(350) && sandbox.state().counter <= st.counter {
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
    let after = pointer();
    let clicked = sandbox.state().counter == st.counter + 1;
    let stationary = before.is_some() && before == after;
    results.push(TestCaseResult {
        name: "Targeted click that leaves the pointer in place".into(),
        mode: TestMode::Sandbox, passed: pressed && clicked && stationary, steps: 1,
        duration_ms: begin.elapsed().as_millis() as u64,
        details: format!("Counter advanced: {clicked}. Pointer unchanged: {stationary}."),
        run_id: None,
    });
    sandbox.close();
    results
}

/// Runs an end-to-end LLM-driven test case in either Sandbox or Live Desktop mode.
pub async fn run_test_case(
    harness: &AgentHarness,
    cfg: &AppConfig,
    name: impl Into<String>,
    goal: impl Into<String>,
    mode: TestMode,
) -> TestCaseResult {
    let name = name.into();
    let goal = goal.into();
    let started = Instant::now();

    let sandbox = if mode == TestMode::Sandbox {
        SandboxHandle::spawn().ok()
    } else {
        None
    };
    if mode == TestMode::Sandbox && sandbox.is_none() {
        return TestCaseResult {
            name, mode, passed: false, steps: 0,
            duration_ms: started.elapsed().as_millis() as u64,
            details: "Could not open the sandbox. Desktop left untouched.".into(),
            run_id: None,
        };
    }
    let pinned = sandbox.as_ref().map(|s| s.hwnd);

    let outcome = harness.run_task(&goal, cfg.clone(), pinned).await;

    let mut passed = false;
    let details;
    let mut steps = 0;
    let mut run_id = None;

    match outcome {
        Ok(out) => {
            steps = out.steps_taken;
            run_id = Some(out.run_id);
            if let Some(ref sb) = sandbox {
                let st = sb.state();
                passed = out.success
                    && (!st.submitted_text.is_empty() || st.counter > 0 || st.turbo_enabled);
                details = format!("Agent: {} | Sandbox: {}", out.summary, st.status_label);
            } else {
                passed = out.success;
                details = out.summary;
            }
        }
        Err(e) => {
            details = format!("Error: {e:#}");
        }
    }

    if let Some(sb) = sandbox {
        sb.close();
    }

    TestCaseResult {
        name,
        mode,
        passed,
        steps,
        duration_ms: started.elapsed().as_millis() as u64,
        details,
        run_id,
    }
}

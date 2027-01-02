//! Start Menu, Store app and `ShellExecute` launching.
use super::{is_self_app_name, AppCatalog, InstalledApp};
use anyhow::{anyhow, Context, Result};
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::process::Command;
use windows::core::PCWSTR;
use windows::Win32::UI::Shell::ShellExecuteW;
use windows::Win32::UI::WindowsAndMessaging::SW_SHOWNORMAL;

/// Instant apps and aliases.
pub(super) const BUILTINS: &[(&str, &str)] = &[
    ("Calculator", "calc.exe"),
    ("Notepad", "notepad.exe"),
    ("File Explorer", "explorer.exe"),
    ("Windows Settings", "ms-settings:"),
    ("Command Prompt", "cmd.exe"),
    ("PowerShell", "powershell.exe"),
    ("Windows Terminal", "wt.exe"),
    ("Task Manager", "taskmgr.exe"),
    ("Paint", "mspaint.exe"),
    ("Snipping Tool", "ms-screenclip:"),
    ("Control Panel", "control.exe"),
    ("Microsoft Edge", "msedge.exe"),
    ("Google Chrome", "chrome.exe"),
];

pub(super) fn scan_installed(map: &mut HashMap<String, InstalledApp>) {
    // 2. Start Menu .lnk shortcuts (instant recursive walk, <25ms)
    let mut start_dirs = Vec::new();
    if let Ok(appdata) = std::env::var("APPDATA") {
        start_dirs.push(PathBuf::from(appdata).join(r"Microsoft\Windows\Start Menu\Programs"));
    }
    if let Ok(progdata) = std::env::var("ProgramData") {
        start_dirs.push(PathBuf::from(progdata).join(r"Microsoft\Windows\Start Menu\Programs"));
    }
    for dir in start_dirs {
        scan_start_menu_dir(&dir, 0, map);
    }
}

pub(super) fn index_store_apps(catalog: &AppCatalog) {
    // Also populate UWP / Microsoft Store AUMIDs in a non-blocking background thread
    let bg = catalog.clone();
    std::thread::Builder::new()
        .name("buadive-uwp-index".into())
        .spawn(move || {
            index_start_apps_uwp(&bg);
        })
        .ok();
}

fn index_start_apps_uwp(catalog: &AppCatalog) {
    let output = Command::new("powershell")
        .args([
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "Get-StartApps | ForEach-Object { \"$($_.Name)|$($_.AppID)\" }",
        ])
        .output();
    let Ok(out) = output else { return };
    if !out.status.success() {
        return;
    }
    let text = String::from_utf8_lossy(&out.stdout);
    let mut guard = catalog.apps.write();
    let mut existing: HashMap<String, usize> = guard
        .iter()
        .enumerate()
        .map(|(i, a)| (a.name.to_ascii_lowercase(), i))
        .collect();

    for line in text.lines() {
        let Some((name, app_id)) = line.split_once('|') else {
            continue;
        };
        let name = name.trim();
        let app_id = app_id.trim();
        if name.is_empty() || app_id.is_empty() {
            continue;
        }
        let key = name.to_ascii_lowercase();
        if is_self_app_name(&key) {
            continue;
        }
        let target = format!(r"shell:appsFolder\{}", app_id);
        if !existing.contains_key(&key) {
            existing.insert(key, guard.len());
            guard.push(InstalledApp {
                name: name.to_string(),
                launch_target: target,
                source: "start-apps".to_string(),
            });
        }
    }
    guard.sort_by(|a, b| a.name.to_ascii_lowercase().cmp(&b.name.to_ascii_lowercase()));
}

pub(super) fn alias(query: &str) -> Option<&'static str> {
    match query {
        "calc" | "calculator" => Some("calc.exe"),
        "notepad" => Some("notepad.exe"),
        "explorer" | "file explorer" | "files" => Some("explorer.exe"),
        "chrome" | "google chrome" => Some("chrome.exe"),
        "edge" | "microsoft edge" => Some("msedge.exe"),
        "settings" | "windows settings" => Some("ms-settings:"),
        "terminal" | "windows terminal" | "wt" => Some("wt.exe"),
        "cmd" | "command prompt" => Some("cmd.exe"),
        "powershell" => Some("powershell.exe"),
        "paint" => Some("mspaint.exe"),
        "vscode" | "vs code" | "visual studio code" => Some("code"),
        _ => None,
    }
}

pub(super) fn open_private(normalized: &str) -> Result<Option<&'static str>> {
    anyhow::ensure!(
        (normalized.starts_with("https://") || normalized.starts_with("http://"))
            && !normalized.chars().any(|c| c.is_control() || c.is_whitespace()),
        "Expected safe http/https URL"
    );
    let candidates: &[(&str, &[&str], &str)] = &[
        (
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            &["--incognito", "--new-window"],
            "Chrome Incognito",
        ),
        (
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            &["--incognito", "--new-window"],
            "Chrome Incognito",
        ),
        (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            &["--inprivate", "--new-window"],
            "Edge InPrivate",
        ),
        (
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            &["--inprivate", "--new-window"],
            "Edge InPrivate",
        ),
        (
            r"C:\Program Files\Mozilla Firefox\firefox.exe",
            &["-private-window"],
            "Firefox Private",
        ),
    ];
    for (exe, flags, label) in candidates {
        if Path::new(exe).exists() {
            let mut cmd = Command::new(exe);
            cmd.args(*flags).arg(normalized);
            cmd.spawn()
                .with_context(|| format!("failed to launch {} for {}", label, normalized))?;
            return Ok(Some(label));
        }
    }
    // Fallback: try `chrome.exe` or `msedge.exe` on PATH
    for (exe, flag, label) in [
        ("chrome.exe", "--incognito", "Chrome Incognito"),
        ("msedge.exe", "--inprivate", "Edge InPrivate"),
    ] {
        if Command::new(exe).args([flag, normalized]).spawn().is_ok() {
            return Ok(Some(label));
        }
    }
    Ok(None)
}

fn scan_start_menu_dir(dir: &Path, depth: usize, out: &mut HashMap<String, InstalledApp>) {
    if depth > 3 {
        return;
    }
    let Ok(rd) = std::fs::read_dir(dir) else {
        return;
    };
    for entry in rd.flatten() {
        let path = entry.path();
        if path.is_dir() {
            scan_start_menu_dir(&path, depth + 1, out);
        } else if path
            .extension()
            .and_then(|e| e.to_str())
            .is_some_and(|e| e.eq_ignore_ascii_case("lnk"))
        {
            if let Some(stem) = path.file_stem().and_then(|s| s.to_str()) {
                let lower = stem.to_ascii_lowercase();
                if lower.contains("uninstall")
                    || lower.contains("readme")
                    || lower.contains("help")
                    || is_self_app_name(&lower)
                {
                    continue;
                }
                out.entry(lower).or_insert_with(|| InstalledApp {
                    name: stem.to_string(),
                    launch_target: path.to_string_lossy().to_string(),
                    source: "start-menu".to_string(),
                });
            }
        }
    }
}

pub(super) fn shell_execute(target: &str, args: Option<&str>) -> Result<()> {
    let op: Vec<u16> = "open\0".encode_utf16().collect();
    let file: Vec<u16> = target.encode_utf16().chain(std::iter::once(0)).collect();
    let params_vec: Option<Vec<u16>> = args
        .filter(|a| !a.trim().is_empty())
        .map(|a| a.encode_utf16().chain(std::iter::once(0)).collect());
    let params_ptr = params_vec
        .as_ref()
        .map(|v| PCWSTR(v.as_ptr()))
        .unwrap_or(PCWSTR::null());

    let res = unsafe {
        ShellExecuteW(
            None,
            PCWSTR(op.as_ptr()),
            PCWSTR(file.as_ptr()),
            params_ptr,
            PCWSTR::null(),
            SW_SHOWNORMAL,
        )
    };
    if (res.0 as isize) <= 32 {
        return Err(anyhow!(
            "ShellExecuteW failed for '{}' (code {})",
            target,
            res.0 as isize
        ));
    }
    Ok(())
}

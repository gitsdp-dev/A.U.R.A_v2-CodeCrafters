//! Pure local CLI discovery for Coding Agent providers (`agy`, `claude`, `codex`).
//! Zero HTTP requests (`reqwest` not used).

pub mod cli_version;
pub mod readiness;

use buadive_core::ProviderKind;
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::time::Duration;
use tokio::process::Command;

pub fn clean_provider_env() -> HashMap<String, String> {
    let mut env: HashMap<String, String> = std::env::vars()
        .filter(|(k, _)| {
            let u = k.to_ascii_uppercase();
            !(u == "GEMINI_HOME"
                || u.starts_with("AGY_ACP_")
                || u.starts_with("AGY_CLI_FORCE")
                || u.starts_with("ANTIGRAVITY_")
                || u == "SSH_CONNECTION"
                || u == "BROWSER"
                || u == "ELECTRON_RUN_AS_NODE")
        })
        .collect();
    env.insert("NO_COLOR".into(), "1".into());
    env.insert("AGY_CLI_DISABLE_AUTO_UPDATE".into(), "true".into());
    env.remove("OPENCODE_CONFIG_CONTENT");
    env
}

pub fn account_env(kind: &ProviderKind, id: Option<uuid::Uuid>) -> anyhow::Result<HashMap<String, String>> {
    let mut env = clean_provider_env();
    // Never leak A.U.R.A.'s Gemini API keys into Coding Agent CLI subprocesses.
    for key in ["GOOGLE_API_KEY", "GEMINI_API_KEY"] {
        env.retain(|name, _| !name.eq_ignore_ascii_case(key));
    }
    let Some(id) = id else { return Ok(env) };
    let var = match kind {
        ProviderKind::Codex => "CODEX_HOME",
        ProviderKind::Claude => "CLAUDE_CONFIG_DIR",
        ProviderKind::Antigravity => "GEMINI_HOME",
        _ => anyhow::bail!("This CLI does not support separate account directories"),
    };
    let dir = buadive_core::AppConfig::config_path()
        .with_file_name("accounts")
        .join(kind.id())
        .join(id.to_string());
    std::fs::create_dir_all(&dir)?;
    env.retain(|name, _| {
        ![
            var,
            "OPENAI_API_KEY",
            "CODEX_API_KEY",
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "CLAUDE_CODE_OAUTH_TOKEN",
        ]
        .iter()
        .any(|key| name.eq_ignore_ascii_case(key))
    });
    env.insert(var.into(), dir.to_string_lossy().into_owned());
    if matches!(kind, ProviderKind::Antigravity) {
        env.insert("AGY_ACP_FORCE_FILE_STORAGE".into(), "1".into());
        env.insert("AGY_CLI_FORCE_FILE_TOKEN_STORAGE".into(), "1".into());
    }
    Ok(env)
}

pub fn command_for_provider(kind: &ProviderKind) -> &'static str {
    match kind {
        ProviderKind::Antigravity => "agy",
        ProviderKind::Codex => "codex",
        ProviderKind::Claude => "claude",
        ProviderKind::Cursor => "cursor-agent",
        ProviderKind::OpenCode => "opencode",
        ProviderKind::Grok => "grok",
        ProviderKind::Kiro => "kiro-cli",
        ProviderKind::Pi => "pi",
        _ => "http",
    }
}

pub fn login_command_for_provider(kind: &ProviderKind) -> &'static str {
    match kind {
        ProviderKind::Antigravity => "agy login",
        ProviderKind::Codex => "codex login",
        ProviderKind::Claude => "claude auth login",
        _ => "Configure in Screen Agent settings",
    }
}

fn search_dirs() -> Vec<PathBuf> {
    let mut dirs: Vec<PathBuf> = std::env::var_os("PATH")
        .map(|path| std::env::split_paths(&path).collect())
        .unwrap_or_default();
    for dir in install_dirs() {
        if !dirs.contains(&dir) {
            dirs.push(dir);
        }
    }
    dirs
}

#[cfg(windows)]
fn install_dirs() -> Vec<PathBuf> {
    let local_app = std::env::var("LOCALAPPDATA").unwrap_or_default();
    let appdata = std::env::var("APPDATA").unwrap_or_default();
    let userprofile = std::env::var("USERPROFILE").unwrap_or_default();
    vec![
        PathBuf::from(&local_app).join(r"Microsoft\WinGet\Links"),
        PathBuf::from(&local_app).join(r"Microsoft\WindowsApps"),
        PathBuf::from(std::env::var_os("ProgramFiles").unwrap_or_default()).join(r"WinGet\Links"),
        PathBuf::from(&local_app).join("agy").join("bin"),
        PathBuf::from(&local_app).join("Programs").join("agy").join("bin"),
        PathBuf::from(&userprofile).join(".gemini").join("bin"),
        PathBuf::from(&appdata).join("npm"),
        PathBuf::from(&userprofile).join(".grok").join("bin"),
        PathBuf::from(&userprofile).join(".local").join("bin"),
    ]
}

#[cfg(not(windows))]
fn install_dirs() -> Vec<PathBuf> {
    let mut dirs: Vec<PathBuf> = vec!["/opt/homebrew/bin".into(), "/usr/local/bin".into()];
    if let Some(home) = buadive_core::paths::home_dir() {
        dirs.extend(
            [".gemini/bin", ".local/bin", ".opencode/bin", ".bun/bin", ".npm-global/bin"]
                .map(|dir| home.join(dir)),
        );
    }
    dirs
}

pub fn resolve_executable(command: &str) -> Option<PathBuf> {
    if command == "http" || command.trim().is_empty() {
        return None;
    }
    #[cfg(windows)]
    let exts = [".exe", ".EXE", ".cmd", ".CMD", ".bat", ".BAT", ""];
    #[cfg(not(windows))]
    let exts = [""];

    for dir in search_dirs() {
        for ext in exts {
            let candidate = dir.join(format!("{command}{ext}"));
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    None
}

pub fn spawn_cli_command(exe: &Path, args: &[&str]) -> Command {
    let ext = exe
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    let mut cmd = if ext == "cmd" || ext == "bat" {
        let mut cmd = Command::new("cmd.exe");
        cmd.arg("/D").arg("/C").arg(exe);
        cmd
    } else {
        Command::new(exe)
    };
    cmd.args(args);
    cmd
}

/// Non-blocking local CLI sign-in status check (returns None on timeout or unknown).
pub async fn login_info(kind: &ProviderKind, path: &Path, id: Option<uuid::Uuid>) -> Option<(bool, Option<String>)> {
    let args: &[&str] = match kind {
        ProviderKind::Antigravity => &["login", "--status"],
        ProviderKind::Codex => &["login", "status"],
        ProviderKind::Claude => &["auth", "status"],
        _ => return None,
    };
    let mut cmd = spawn_cli_command(path, args);
    cmd.current_dir(std::env::temp_dir())
        .env_clear()
        .envs(account_env(kind, id).ok()?)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true);
    #[cfg(windows)]
    cmd.creation_flags(0x0800_0000);
    let out = tokio::time::timeout(Duration::from_secs(8), cmd.output()).await.ok()?.ok()?;
    match out.status.code() {
        Some(0) => {
            let email = if *kind == ProviderKind::Antigravity {
                [&out.stdout, &out.stderr].into_iter().find_map(|bytes| {
                    let text = String::from_utf8_lossy(bytes);
                    let e = text.lines().find_map(|l| l.trim().strip_prefix("Signed in as "))?.split_whitespace().next()?;
                    (e.contains('@') && e.len() <= 254 && !e.chars().any(char::is_control)).then(|| e.to_owned())
                })
            } else {
                None
            };
            Some((true, email))
        }
        Some(1) => Some((false, None)),
        _ => None,
    }
}

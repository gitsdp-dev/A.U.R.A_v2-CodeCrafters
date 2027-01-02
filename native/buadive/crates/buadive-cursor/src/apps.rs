use anyhow::{anyhow, Context, Result};
use parking_lot::RwLock;
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::Arc;

#[cfg(windows)]
#[path = "apps/windows.rs"]
mod platform;
#[cfg(target_os = "macos")]
#[path = "apps/macos.rs"]
mod platform;
#[cfg(target_os = "linux")]
#[path = "apps/linux.rs"]
mod platform;

use platform::shell_execute;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct InstalledApp {
    pub name: String,
    pub launch_target: String,
    pub source: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FileEntry {
    pub name: String,
    pub path: String,
    pub is_dir: bool,
    pub size_bytes: u64,
    #[serde(default)]
    pub modified_secs: u64,
}

/// Fast in-memory catalog of installed apps.
#[derive(Clone, Default)]
pub struct AppCatalog {
    apps: Arc<RwLock<Vec<InstalledApp>>>,
}

impl AppCatalog {
    pub fn from_apps(mut apps: Vec<InstalledApp>) -> Self {
        apps.sort_by(|a, b| a.name.to_ascii_lowercase().cmp(&b.name.to_ascii_lowercase()));
        Self {
            apps: Arc::new(RwLock::new(apps)),
        }
    }

    pub fn new_indexed() -> Self {
        let catalog = Self::default();
        catalog.refresh_fast();
        #[cfg(windows)]
        platform::index_store_apps(&catalog);
        catalog
    }

    pub fn refresh_fast(&self) {
        let mut map: HashMap<String, InstalledApp> = HashMap::new();

        // 1. Built-in instant Windows apps & aliases
        for &(name, target) in platform::BUILTINS {
            map.insert(
                name.to_ascii_lowercase(),
                InstalledApp {
                    name: name.to_string(),
                    launch_target: target.to_string(),
                    source: "builtin".to_string(),
                },
            );
        }

        // 2. Installed apps
        platform::scan_installed(&mut map);

        let mut list: Vec<InstalledApp> = map.into_values().collect();
        list.sort_by(|a, b| a.name.to_ascii_lowercase().cmp(&b.name.to_ascii_lowercase()));
        *self.apps.write() = list;
    }

    pub fn search(&self, query: Option<&str>, limit: usize) -> Vec<InstalledApp> {
        self.search_with_total(query, limit).0
    }

    pub fn search_with_total(
        &self,
        query: Option<&str>,
        limit: usize,
    ) -> (Vec<InstalledApp>, usize) {
        let guard = self.apps.read();
        let Some(q) = query
            .map(|s| s.trim().to_ascii_lowercase())
            .filter(|s| !s.is_empty())
        else {
            let total = guard.len();
            return (guard.iter().take(limit).cloned().collect(), total);
        };
        let mut scored: Vec<(i32, &InstalledApp)> = guard
            .iter()
            .filter_map(|app| {
                let name_l = app.name.to_ascii_lowercase();
                let target_l = app.launch_target.to_ascii_lowercase();
                let score = if name_l == q {
                    100
                } else if name_l.starts_with(&q) {
                    80
                } else if name_l.contains(&q) {
                    60
                } else if target_l.contains(&q) {
                    40
                } else {
                    return None;
                };
                Some((score, app))
            })
            .collect();
        let total = scored.len();
        scored.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| a.1.name.cmp(&b.1.name)));
        let shown = scored
            .into_iter()
            .take(limit)
            .map(|(_, a)| a.clone())
            .collect();
        (shown, total)
    }

    /// The alias and the best catalog match that `launch_app` would try, without starting anything.
    pub fn launch_targets(&self, app_query: &str) -> Vec<String> {
        let q = app_query.trim();
        if q.is_empty() {
            return Vec::new();
        }
        let alias = platform::alias(&q.to_ascii_lowercase()).map(str::to_string);
        let best = self.search(Some(q), 1).into_iter().next().map(|app| app.launch_target);
        alias.into_iter().chain(best).collect()
    }

    /// Resolves a user-friendly app name ("spotify", "vs code", "calc", "chrome") and launches it instantly.
    pub fn launch_app(&self, app_query: &str, args: Option<&str>) -> Result<String> {
        let q = app_query.trim();
        if q.is_empty() {
            return Err(anyhow!("app name is empty"));
        }
        if is_self_app_name(q) {
            return Err(anyhow!(
                "BUA Dive is already running as your overlay agent; do not launch or focus BUA Dive's own window"
            ));
        }

        // Direct macOS System Settings deep link (validated strictly like `open_url`)
        if is_macos_settings_uri(app_query) {
            let normalized = normalize_url(app_query)?;
            shell_execute(&normalized, None)?;
            return Ok(format!("Launched '{}'", normalized));
        }

        // Direct path or exe/uri?
        if Path::new(q).exists() || is_direct_launch_uri(q) {
            shell_execute(q, args)?;
            return Ok(format!("Launched '{}'", q));
        }

        // Friendly aliases
        let alias = platform::alias(&q.to_ascii_lowercase());
        if let Some(target) = alias {
            if shell_execute(target, args).is_ok() {
                return Ok(format!("Launched '{}' via {}", q, target));
            }
        }

        // Fuzzy lookup in indexed installed apps catalog
        if let Some(best) = self.search(Some(q), 1).into_iter().next() {
            shell_execute(&best.launch_target, args)?;
            return Ok(format!("Launched '{}' ({})", best.name, best.launch_target));
        }

        // Final fallback: let Windows ShellExecute resolve via App Paths / PATH
        shell_execute(q, args)?;
        Ok(format!("Launched '{}'", q))
    }

    pub fn open_url(url: &str) -> Result<String> {
        let normalized = normalize_url(url)?;
        shell_execute(&normalized, None)?;
        Ok(format!("Opened URL {}", normalized))
    }

    /// Opens Trace Engine for Connect Trace in Settings. Its link stays out of the `open_url`
    /// allowlist, so the agent's tools cannot use it.
    pub fn open_trace_engine() -> Result<()> {
        shell_execute("traceengine://connect", None)
    }

    /// Launches a fresh incognito / private browser window directly to `url` (Chrome `--incognito`,
    /// Edge `--inprivate`, or Firefox `-private-window`) — ideal for clean sessions or daily web
    /// games already completed in the user's primary browser.
    pub fn open_url_incognito(url: &str) -> Result<String> {
        let normalized = normalize_incognito_url(url)?;
        if let Some(label) = platform::open_private(&normalized)? {
            return Ok(format!("Opened {} in {}", normalized, label));
        }
        Self::open_url(&normalized)
    }

    pub fn resolve_known_path(raw: &str) -> PathBuf {
        let trimmed = raw.trim().trim_matches('"');
        let userprofile = home();
        let lower = trimmed.to_ascii_lowercase();
        match lower.as_str() {
            "" | "~" | "home" | "user" => return userprofile.clone(),
            "desktop" => return userprofile.clone().join("Desktop"),
            "downloads" => return userprofile.clone().join("Downloads"),
            "documents" | "docs" => return userprofile.clone().join("Documents"),
            "pictures" | "photos" => return userprofile.clone().join("Pictures"),
            "videos" => return userprofile.clone().join("Videos"),
            "music" => return userprofile.clone().join("Music"),
            _ => {}
        }
        if let Some(rest) = trimmed.strip_prefix("~/").or_else(|| trimmed.strip_prefix(r"~\")) {
            return userprofile.clone().join(rest);
        }
        // Expand %USERPROFILE% / %APPDATA% / %LOCALAPPDATA%
        let expanded = trimmed
            .replace("%USERPROFILE%", &userprofile.to_string_lossy())
            .replace(
                "%APPDATA%",
                &std::env::var("APPDATA").unwrap_or_default(),
            )
            .replace(
                "%LOCALAPPDATA%",
                &std::env::var("LOCALAPPDATA").unwrap_or_default(),
            );
        PathBuf::from(expanded)
    }

    pub fn open_path(raw_path: &str) -> Result<String> {
        let resolved = Self::resolve_known_path(raw_path);
        if !resolved.exists() {
            return Err(anyhow!("path does not exist: {}", resolved.display()));
        }
        let s = resolved.to_string_lossy().to_string();
        shell_execute(&s, None)?;
        Ok(format!("Opened path {}", s))
    }

    pub fn list_files(
        raw_path: Option<&str>,
        query: Option<&str>,
        max_results: usize,
    ) -> Result<(PathBuf, Vec<FileEntry>)> {
        let default_newest = raw_path
            .is_some_and(|p| p.trim().eq_ignore_ascii_case("downloads"));
        Self::list_files_sorted(raw_path, query, max_results, default_newest)
    }

    pub fn list_files_sorted(
        raw_path: Option<&str>,
        query: Option<&str>,
        max_results: usize,
        sort_newest: bool,
    ) -> Result<(PathBuf, Vec<FileEntry>)> {
        let root = Self::resolve_known_path(raw_path.unwrap_or("Desktop"));
        if !root.exists() {
            return Err(anyhow!("directory not found: {}", root.display()));
        }
        let q = query.map(|s| s.trim().to_ascii_lowercase()).filter(|s| !s.is_empty());
        let mut entries = Vec::new();
        let max_depth = if q.is_some() { 3 } else { 1 };
        // Scan up to 240 candidates before sorting by modified_secs so the newest file is NEVER missed!
        let scan_cap = if sort_newest {
            max_results.clamp(1, 80).max(240)
        } else {
            max_results.clamp(1, 80)
        };
        collect_files(&root, 0, max_depth, q.as_deref(), scan_cap, &mut entries);
        if sort_newest {
            entries.sort_by(|a, b| {
                b.modified_secs
                    .cmp(&a.modified_secs)
                    .then_with(|| a.name.to_ascii_lowercase().cmp(&b.name.to_ascii_lowercase()))
            });
        } else {
            entries.sort_by(|a, b| {
                b.is_dir
                    .cmp(&a.is_dir)
                    .then_with(|| a.name.to_ascii_lowercase().cmp(&b.name.to_ascii_lowercase()))
            });
        }
        entries.truncate(max_results.clamp(1, 80));
        Ok((root, entries))
    }

    pub fn read_file_preview(raw_path: &str, max_chars: usize) -> Result<String> {
        let resolved = Self::resolve_known_path(raw_path);
        let bytes = std::fs::read(&resolved)
            .with_context(|| format!("failed to read {}", resolved.display()))?;
        let text = String::from_utf8_lossy(&bytes);
        let limit = max_chars.clamp(100, 4000);
        if text.chars().count() <= limit {
            Ok(text.into_owned())
        } else {
            let truncated: String = text.chars().take(limit).collect();
            Ok(format!("{}\n... [truncated]", truncated))
        }
    }
}

pub(crate) fn home() -> PathBuf {
    buadive_core::paths::home_dir().unwrap_or_else(|| {
        if cfg!(windows) { r"C:\Users\Public".into() } else { std::env::temp_dir() }
    })
}

const MACOS_SETTINGS_SCHEME: &str = "x-apple.systempreferences:";

fn strip_prefix_ignore_ascii_case<'a>(s: &'a str, prefix: &str) -> Option<&'a str> {
    s.get(..prefix.len())
        .filter(|head| head.eq_ignore_ascii_case(prefix))
        .and_then(|_| s.get(prefix.len()..))
}

fn is_safe_settings_uri_body(rest: &str) -> bool {
    rest.chars().all(|c| {
        c.is_ascii_alphanumeric()
            || matches!(
                c,
                '.' | '-' | '_' | '?' | '=' | '&' | '/' | '%' | ':' | '+' | '#' | '~' | ','
            )
    })
}

fn validate_http_rest(rest: &str, original: &str) -> Result<()> {
    if rest.chars().any(char::is_whitespace) {
        return Err(anyhow!(
            "Blocked URL containing whitespace in '{}'",
            original
        ));
    }
    let authority = rest.split(['/', '?', '#']).next().unwrap_or("");
    if authority.is_empty()
        || authority.starts_with('-')
        || authority.starts_with('.')
        || authority.contains('\\')
    {
        return Err(anyhow!("Invalid URL host in '{}'", original));
    }
    Ok(())
}

fn is_macos_settings_uri(raw: &str) -> bool {
    raw.trim()
        .to_ascii_lowercase()
        .starts_with(MACOS_SETTINGS_SCHEME)
}

fn is_direct_launch_uri(raw: &str) -> bool {
    let low = raw.trim().to_ascii_lowercase();
    low.contains("://")
        || low.starts_with("ms-")
        || low.starts_with("shell:")
        || low.starts_with(MACOS_SETTINGS_SCHEME)
}

/// Validates and normalizes a URL for `AppCatalog::open_url`.
///
/// Enforces a strict scheme allowlist (#62): only `https://`, `http://`, `mailto:`,
/// `ms-settings:`, and `x-apple.systempreferences:` (or bare web hostnames normalized
/// to `https://`) are permitted. Control characters and unsafe URI schemes (`file://`,
/// `javascript:`, `data:`, `ms-msdt:`, `search-ms:`, `cmd:`, `chrome://`, `about:`, etc.)
/// are rejected.
fn normalize_url(url: &str) -> Result<String> {
    if url.chars().any(char::is_control) {
        return Err(anyhow!("Blocked URL containing control characters"));
    }
    let trimmed = url.trim();
    if trimmed.is_empty() {
        return Err(anyhow!("URL is empty"));
    }
    if trimmed.starts_with('/') || trimmed.starts_with('\\') {
        return Err(anyhow!("Blocked non-URL path in '{}'", trimmed));
    }

    if trimmed.contains("://") || trimmed.contains(':') {
        if let Some(rest) = strip_prefix_ignore_ascii_case(trimmed, "https://") {
            validate_http_rest(rest, trimmed)?;
            return Ok(format!("https://{rest}"));
        }
        if let Some(rest) = strip_prefix_ignore_ascii_case(trimmed, "http://") {
            validate_http_rest(rest, trimmed)?;
            return Ok(format!("http://{rest}"));
        }
        if let Some(rest) = strip_prefix_ignore_ascii_case(trimmed, "mailto:") {
            if rest.is_empty() || rest.chars().any(char::is_whitespace) {
                return Err(anyhow!("Invalid mailto URL '{}'", trimmed));
            }
            return Ok(format!("mailto:{rest}"));
        }
        if let Some(rest) = strip_prefix_ignore_ascii_case(trimmed, "ms-settings:") {
            if !is_safe_settings_uri_body(rest) {
                return Err(anyhow!("Invalid ms-settings URL '{}'", trimmed));
            }
            return Ok(format!("ms-settings:{rest}"));
        }
        if let Some(rest) = strip_prefix_ignore_ascii_case(trimmed, MACOS_SETTINGS_SCHEME) {
            if !is_safe_settings_uri_body(rest) {
                return Err(anyhow!(
                    "Invalid x-apple.systempreferences URL '{}'",
                    trimmed
                ));
            }
            return Ok(format!("{MACOS_SETTINGS_SCHEME}{rest}"));
        }
        return Err(anyhow!(
            "Blocked unsafe URL scheme in '{}' (only http/https/mailto/ms-settings/x-apple.systempreferences allowed)",
            trimmed
        ));
    }

    validate_http_rest(trimmed, trimmed)?;
    Ok(format!("https://{trimmed}"))
}

/// Validates and normalizes a web URL for `AppCatalog::open_url_incognito`.
///
/// Strictly permits only `http://` and `https://` (or bare web hostnames normalized
/// to `https://`). Rejects all non-web schemes (`file://`, `javascript:`, `data:`,
/// `mailto:`, `ms-settings:`, `x-apple.systempreferences:`, `chrome://`, `about:`,
/// `ms-msdt:`, `search-ms:`, `cmd:`, etc.) and control characters before invoking
/// any private browser launcher.
fn normalize_incognito_url(url: &str) -> Result<String> {
    if url.chars().any(char::is_control) {
        return Err(anyhow!("Blocked URL containing control characters"));
    }
    let trimmed = url.trim();
    if trimmed.is_empty() {
        return Err(anyhow!("URL is empty"));
    }
    if trimmed.starts_with('/') || trimmed.starts_with('\\') {
        return Err(anyhow!("Blocked non-URL path in '{}'", trimmed));
    }

    if trimmed.contains("://") || trimmed.contains(':') {
        if let Some(rest) = strip_prefix_ignore_ascii_case(trimmed, "https://") {
            validate_http_rest(rest, trimmed)?;
            return Ok(format!("https://{rest}"));
        }
        if let Some(rest) = strip_prefix_ignore_ascii_case(trimmed, "http://") {
            validate_http_rest(rest, trimmed)?;
            return Ok(format!("http://{rest}"));
        }
        return Err(anyhow!(
            "Blocked unsafe incognito URL scheme in '{}' (only http/https allowed)",
            trimmed
        ));
    }

    validate_http_rest(trimmed, trimmed)?;
    Ok(format!("https://{trimmed}"))
}

fn is_self_app_name(name: &str) -> bool {
    let low = name.trim().to_ascii_lowercase();
    let compact: String = low.chars().filter(|c| c.is_ascii_alphanumeric()).collect();
    compact == "buadive" || compact == "buadiveexe" || compact == "buadivecomputer"
}

fn collect_files(
    dir: &Path,
    depth: usize,
    max_depth: usize,
    query: Option<&str>,
    limit: usize,
    out: &mut Vec<FileEntry>,
) {
    if depth >= max_depth || out.len() >= limit {
        return;
    }
    let Ok(rd) = std::fs::read_dir(dir) else {
        return;
    };
    for entry in rd.flatten() {
        if out.len() >= limit {
            break;
        }
        let path = entry.path();
        let name = entry.file_name().to_string_lossy().to_string();
        if name.starts_with('.') || name.eq_ignore_ascii_case("node_modules") || name.eq_ignore_ascii_case("target") {
            continue;
        }
        let meta = entry.metadata().ok();
        let is_dir = meta.as_ref().is_some_and(|m| m.is_dir());
        let size_bytes = meta.as_ref().map(|m| m.len()).unwrap_or(0);
        let modified_secs = meta
            .as_ref()
            .and_then(|m| m.modified().ok())
            .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
            .map(|d| d.as_secs())
            .unwrap_or(0);

        let matches = match query {
            Some(q) => name.to_ascii_lowercase().contains(q),
            None => true,
        };
        if matches {
            out.push(FileEntry {
                name,
                path: path.to_string_lossy().to_string(),
                is_dir,
                size_bytes,
                modified_secs,
            });
        }
        if is_dir && depth + 1 < max_depth {
            collect_files(&path, depth + 1, max_depth, query, limit, out);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fast_catalog_indexes_builtins_and_resolves_known_folders() {
        let cat = AppCatalog::default();
        cat.refresh_fast();
        #[cfg(target_os = "linux")]
        let (query, name) = ("File Manager", "File Manager");
        #[cfg(not(target_os = "linux"))]
        let (query, name) = ("calc", "Calculator");
        let calc = cat.search(Some(query), 3);
        assert!(!calc.is_empty());
        assert_eq!(calc[0].name, name);
        #[cfg(windows)]
        assert!(cat.launch_targets("comman").contains(&"cmd.exe".to_string()));

        let desktop = AppCatalog::resolve_known_path("Desktop");
        assert!(desktop.ends_with("Desktop"));
        assert!(is_self_app_name("BUA Dive"));
        assert!(is_self_app_name("buadive.exe"));
        assert!(cat.launch_app("BUA Dive", None).is_err());
        // Unsafe URI schemes MUST be rejected by open_url (#62)
        for bad in [
            "file:///C:/Windows/win.ini",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "ms-msdt:/id",
            "search-ms:query=pass",
            "cmd:/c calc",
            "chrome://settings",
            "about:blank",
            "traceengine://connect",
            "x-apple.other:foo",
            "x-apple.systempreferences-evil:foo",
        ] {
            assert!(AppCatalog::open_url(bad).is_err(), "expected open_url to reject {bad}");
        }
    }

    #[test]
    fn normalize_url_allows_safe_web_mailto_and_settings_schemes() {
        let cases = [
            ("https://example.com", "https://example.com"),
            ("  https://example.com/Path?a=1  ", "https://example.com/Path?a=1"),
            ("HTTPS://Example.COM/CasePath", "https://Example.COM/CasePath"),
            ("http://localhost:3000/api", "http://localhost:3000/api"),
            ("HTTP://127.0.0.1:8080/health", "http://127.0.0.1:8080/health"),
            ("http://[::1]:8080/test", "http://[::1]:8080/test"),
            ("example.com", "https://example.com"),
            ("docs.new", "https://docs.new"),
            ("https://linear.app", "https://linear.app"),
            ("mailto:alice@example.com", "mailto:alice@example.com"),
            ("MAILTO:Alice@Example.com", "mailto:Alice@Example.com"),
            ("ms-settings:", "ms-settings:"),
            ("ms-settings:privacy-webcam", "ms-settings:privacy-webcam"),
            ("MS-SETTINGS:Display", "ms-settings:Display"),
            ("x-apple.systempreferences:", "x-apple.systempreferences:"),
            (
                "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
                "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
            ),
            (
                "X-APPLE.SYSTEMPREFERENCES:com.apple.preference.security?Privacy_ScreenCapture",
                "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
            ),
            (
                "x-apple.systempreferences:com.apple.preference.notifications?id=com.buadive.app",
                "x-apple.systempreferences:com.apple.preference.notifications?id=com.buadive.app",
            ),
            (
                "x-apple.systempreferences:com.apple.WiFi-Settings.extension",
                "x-apple.systempreferences:com.apple.WiFi-Settings.extension",
            ),
        ];
        for (input, expected) in cases {
            let got = normalize_url(input)
                .unwrap_or_else(|err| panic!("expected normalize_url to allow '{input}': {err}"));
            assert_eq!(got, expected, "unexpected normalization for '{input}'");
        }
    }

    #[test]
    fn normalize_url_and_open_url_block_unsafe_schemes_and_malformed_inputs() {
        let blocked = [
            "",
            "   ",
            "/etc/passwd",
            "//evil.com",
            r"\\server\share",
            "C:\\Windows\\System32\\calc.exe",
            "https://",
            "http://",
            "https:///etc/passwd",
            "https://-bad.example",
            "--incognito",
            "file:///etc/passwd",
            "file:///C:/Windows/win.ini",
            "FILE:///etc/passwd",
            "javascript:alert(1)",
            "JAVASCRIPT:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "DATA:text/plain,hello",
            "ms-msdt:/id",
            "search-ms:query=pass",
            "cmd:/c calc",
            "vbscript:msgbox(1)",
            "chrome://settings",
            "edge://settings",
            "about:blank",
            "ftp://example.com",
            "shell:appsFolder\\Microsoft.WindowsCalculator",
            "traceengine://connect",
            "mailto:",
            "mailto:alice@example.com bad",
            "ms-settings:privacy foo",
            "ms-settings:privacy\nfoo",
            "x-apple.other:com.apple.preference.security",
            "x-apple.systempreferences-evil:foo",
            "x-apple.systempreferences:com.apple.preference.security bad",
            "x-apple.systempreferences:com.apple.preference.security\tbad",
            "x-apple.systempreferences:com.apple.preference.security\nbad",
            "x-apple.systempreferences:com.apple.preference.security\0",
            "x-apple.systempreferences:com.apple.preference.security;id",
            "https://example.com --evil-flag",
            "https://example.com\n--evil-flag",
            "https://example.com\r\n",
            "https://example.com\tfoo",
            "https://example.com\0",
            "\x1bhttps://example.com",
            "http:example.com",
            "https:example.com",
        ];
        for bad in blocked {
            assert!(
                normalize_url(bad).is_err(),
                "expected normalize_url to reject {bad:?}"
            );
            assert!(
                AppCatalog::open_url(bad).is_err(),
                "expected open_url to reject {bad:?}"
            );
        }
    }

    #[test]
    fn normalize_incognito_url_allows_only_http_and_https() {
        let allowed = [
            ("https://example.com", "https://example.com"),
            ("  https://example.com/Path?a=1  ", "https://example.com/Path?a=1"),
            ("HTTPS://Example.COM/CasePath", "https://Example.COM/CasePath"),
            ("http://localhost:3000/api", "http://localhost:3000/api"),
            ("HTTP://127.0.0.1:8080", "http://127.0.0.1:8080"),
            ("http://[::1]:8080/test", "http://[::1]:8080/test"),
            ("example.com", "https://example.com"),
            ("docs.new", "https://docs.new"),
        ];
        for (input, expected) in allowed {
            let got = normalize_incognito_url(input).unwrap_or_else(|err| {
                panic!("expected normalize_incognito_url to allow '{input}': {err}")
            });
            assert_eq!(got, expected, "unexpected incognito normalization for '{input}'");
        }
    }

    #[test]
    fn open_url_incognito_blocks_all_non_http_schemes_and_control_chars_before_launch() {
        let blocked = [
            "",
            "   ",
            "/etc/passwd",
            "//evil.com",
            "https://",
            "http://",
            "https:///etc/passwd",
            "--incognito",
            "file:///etc/passwd",
            "file:///C:/Windows/win.ini",
            "FILE:///C:/Windows/System32/calc.exe",
            "javascript:alert(1)",
            "JAVASCRIPT:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "ms-msdt:/id",
            "search-ms:query=pass",
            "cmd:/c calc",
            "mailto:alice@example.com",
            "MAILTO:alice@example.com",
            "ms-settings:",
            "ms-settings:privacy",
            "x-apple.systempreferences:",
            "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
            "chrome://settings",
            "edge://settings",
            "about:blank",
            "ftp://example.com/file",
            "traceengine://connect",
            "https://example.com --user-data-dir=/tmp",
            "https://example.com\n--evil",
            "https://example.com\r\n",
            "https://example.com\tfoo",
            "https://example.com\0",
            "\x1bhttps://example.com",
        ];
        for bad in blocked {
            assert!(
                normalize_incognito_url(bad).is_err(),
                "expected normalize_incognito_url to reject {bad:?}"
            );
            assert!(
                AppCatalog::open_url_incognito(bad).is_err(),
                "expected open_url_incognito to reject {bad:?} before launching any browser"
            );
        }
    }

    #[test]
    fn macos_settings_deep_link_recognized_and_validated_for_launch_app() {
        let cat = AppCatalog::default();
        assert!(is_macos_settings_uri(
            "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
        ));
        assert!(is_macos_settings_uri(
            "X-APPLE.SYSTEMPREFERENCES:com.apple.preference.security?Privacy_Microphone"
        ));
        assert!(is_direct_launch_uri(
            "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
        ));
        assert!(!is_macos_settings_uri("x-apple.other:foo"));
        assert!(!is_direct_launch_uri("x-apple.other:foo"));

        // Invalid x-apple.systempreferences: URIs must be rejected by launch_app before shell_execute
        for bad in [
            "x-apple.systempreferences:com.apple.preference.security bad",
            "x-apple.systempreferences:com.apple.preference.security\nfoo",
            "x-apple.systempreferences:com.apple.preference.security\0",
            "x-apple.systempreferences:com.apple.preference.security;id",
        ] {
            assert!(
                cat.launch_app(bad, None).is_err(),
                "expected launch_app to reject malformed settings URI {bad:?}"
            );
        }
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn macos_shell_execute_builds_open_command_without_app_flag_for_urls_and_settings() {
        let url_targets = [
            "x-apple.systempreferences:",
            "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
            "X-APPLE.SYSTEMPREFERENCES:com.apple.preference.security?Privacy_ScreenCapture",
            "x-apple.systempreferences:com.apple.preference.notifications?id=com.buadive.app",
            "https://example.com",
            "https://linear.app",
            "mailto:alice@example.com",
            "traceengine://connect",
        ];
        for target in url_targets {
            assert!(
                platform::is_url_target(target),
                "expected macOS shell_execute to recognize URL target {target:?}"
            );
            let cmd = platform::build_open_command(target, None);
            let args: Vec<&str> = cmd
                .get_args()
                .map(|a| a.to_str().expect("utf8 arg"))
                .collect();
            assert_eq!(cmd.get_program(), "/usr/bin/open");
            assert_eq!(
                args,
                vec![target],
                "expected /usr/bin/open without -a for URL target {target:?}"
            );
        }

        // Unrelated x-apple.* prefixes must NOT be treated as allowed URL targets
        assert!(!platform::is_url_target("x-apple.other:foo"));

        // App names and .app bundles still use `open -a`
        let calc_cmd = platform::build_open_command("Calculator", None);
        let calc_args: Vec<&str> = calc_cmd
            .get_args()
            .map(|a| a.to_str().expect("utf8 arg"))
            .collect();
        assert_eq!(calc_args, vec!["-a", "Calculator"]);

        let finder_cmd =
            platform::build_open_command("/System/Library/CoreServices/Finder.app", None);
        let finder_args: Vec<&str> = finder_cmd
            .get_args()
            .map(|a| a.to_str().expect("utf8 arg"))
            .collect();
        assert_eq!(
            finder_args,
            vec!["-a", "/System/Library/CoreServices/Finder.app"]
        );
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn macos_open_private_enforces_http_https_defense_in_depth() {
        for bad in [
            "file:///etc/passwd",
            "javascript:alert(1)",
            "data:text/html,hi",
            "mailto:alice@example.com",
            "ms-settings:privacy",
            "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
            "https://example.com\n--evil",
            "https://example.com --evil",
        ] {
            assert!(
                platform::open_private(bad).is_err(),
                "expected macOS open_private to reject {bad:?}"
            );
        }
    }

    #[test]
    fn search_with_total_reports_truncation_and_full_counts() {
        let apps: Vec<InstalledApp> = (1..=30)
            .map(|i| InstalledApp {
                name: format!("Tool {:02}", i),
                launch_target: format!("/opt/tool-{:02}", i),
                source: "app".to_string(),
            })
            .chain([InstalledApp {
                name: "Zoom".to_string(),
                launch_target: "/Applications/Zoom.app".to_string(),
                source: "app".to_string(),
            }])
            .collect();
        let cat = AppCatalog::from_apps(apps);

        // Unfiltered truncation: 24 shown out of 31 total
        let (shown, total) = cat.search_with_total(None, 24);
        assert_eq!(shown.len(), 24);
        assert_eq!(total, 31);
        assert_eq!(shown[0].name, "Tool 01");
        assert_eq!(shown[23].name, "Tool 24");
        assert_eq!(cat.search(None, 24).len(), 24);

        // Blank query behaves like unfiltered
        let (blank_shown, blank_total) = cat.search_with_total(Some("   "), 24);
        assert_eq!(blank_shown.len(), 24);
        assert_eq!(blank_total, 31);

        // Unfiltered without truncation
        let (all_shown, all_total) = cat.search_with_total(None, 50);
        assert_eq!(all_shown.len(), 31);
        assert_eq!(all_total, 31);

        // Filtered with truncation (matches only the 30 Tool entries, not Zoom)
        let (filtered_trunc, filtered_total) = cat.search_with_total(Some("tool"), 10);
        assert_eq!(filtered_trunc.len(), 10);
        assert_eq!(filtered_total, 30);

        // Filtered without truncation
        let (zoom_shown, zoom_total) = cat.search_with_total(Some("zoom"), 24);
        assert_eq!(zoom_shown.len(), 1);
        assert_eq!(zoom_total, 1);
        assert_eq!(zoom_shown[0].name, "Zoom");

        // No matches
        let (empty, empty_total) = cat.search_with_total(Some("nonexistent"), 24);
        assert!(empty.is_empty());
        assert_eq!(empty_total, 0);
    }
}

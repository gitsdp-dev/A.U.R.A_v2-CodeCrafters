//! Application folders and the `open` command.
use super::{home, is_self_app_name, AppCatalog, InstalledApp};
use anyhow::{bail, Context, Result};
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::process::Command;

/// Finder lives outside the application folders.
pub(super) const BUILTINS: &[(&str, &str)] = &[("Finder", "/System/Library/CoreServices/Finder.app")];

fn app_folders() -> [PathBuf; 3] {
    ["/Applications".into(), "/System/Applications".into(), home().join("Applications")]
}

pub(super) fn scan_installed(map: &mut HashMap<String, InstalledApp>) {
    fn scan(dir: &Path, depth: usize, map: &mut HashMap<String, InstalledApp>) {
        for path in std::fs::read_dir(dir).into_iter().flatten().flatten().map(|e| e.path()) {
            if path.extension().is_some_and(|e| e.eq_ignore_ascii_case("app")) {
                let Some(name) = path.file_stem().and_then(|s| s.to_str()) else { continue };
                if is_self_app_name(name) || name.to_ascii_lowercase().contains("uninstall") {
                    continue;
                }
                map.entry(name.to_ascii_lowercase()).or_insert_with(|| InstalledApp {
                    name: name.to_string(),
                    launch_target: path.to_string_lossy().into_owned(),
                    source: "applications".to_string(),
                });
            } else if depth < 2 && path.is_dir() {
                scan(&path, depth + 1, map);
            }
        }
    }
    for folder in app_folders() {
        scan(&folder, 0, map);
    }
}

/// Includes the Windows names people may still use.
pub(super) fn alias(query: &str) -> Option<&'static str> {
    app_alias(query, false)
}

fn app_alias(query: &str, open_app: bool) -> Option<&'static str> {
    Some(match query {
        "calc" => "Calculator",
        "explorer" | "file explorer" | "files" => "Finder",
        "notepad" => "TextEdit",
        "chrome" => "Google Chrome",
        "edge" => "Microsoft Edge",
        "settings" | "windows settings" | "system preferences" | "control panel" => "System Settings",
        "cmd" | "command prompt" | "powershell" => "Terminal",
        "task manager" => "Activity Monitor",
        "vscode" | "vs code" => "Visual Studio Code",
        "wt" if open_app => "Terminal",
        "msedge" if open_app => "Microsoft Edge",
        "brave" if open_app => "Brave Browser",
        "teams" if open_app => "Microsoft Teams",
        "obs" if open_app => "OBS Studio",
        _ => return None,
    })
}

/// Resolve once. A bare local name can reuse a running app, but a direct launch
/// must never trigger app-name polling or focus.
pub struct MacOpenApp<'a> {
    target: String,
    reuse_names: Option<(&'a str, &'a str)>,
    direct: bool,
}

impl<'a> MacOpenApp<'a> {
    pub fn reuse_names(&self) -> Option<(&'a str, &'a str)> {
        self.reuse_names
    }

    pub fn names(&self) -> Option<(&'a str, &'a str)> {
        if self.direct { None } else { self.reuse_names }
    }

    pub fn launch(&self, args: Option<&str>) -> Result<String> {
        if !self.direct {
            run(&mut build_application_command(&self.target, args))?;
        } else {
            shell_execute(&self.target, args)?;
        }
        Ok(format!("Launched '{}'", self.target))
    }
}

impl AppCatalog {
    pub fn macos_open_app<'a>(&self, query: &'a str) -> Result<MacOpenApp<'a>> {
        let q = query.trim();
        if super::is_macos_settings_uri(query) {
            return Ok(MacOpenApp { target: super::normalize_url(query)?, reuse_names: None, direct: true });
        }
        let path = Path::new(q);
        // A URL host can end in .app. Only local targets can name our own bundle.
        let non_file_url = q.split_once("://").is_some_and(|(scheme, _)| {
            !scheme.contains('/') && !scheme.eq_ignore_ascii_case("file")
        });
        let bundle = !non_file_url && path.extension().is_some_and(|ext| ext.eq_ignore_ascii_case("app"));
        let stem = path.file_stem().and_then(|s| s.to_str()).unwrap_or(q);
        if q.is_empty() || is_self_app_name(q) || (bundle && is_self_app_name(stem)) {
            bail!("Invalid open_app target");
        }
        if q.contains(['/', ':']) || q.starts_with("ms-") || q.starts_with("x-apple.") {
            return Ok(MacOpenApp { target: q.into(), reuse_names: None, direct: true });
        }
        // An explicit Files.app is literal, while the friendly alias files means Finder.
        let (name, full) = if bundle {
            (stem, stem)
        } else {
            let key = q.to_ascii_lowercase();
            let name = alias(&key).unwrap_or(q);
            (name, app_alias(&key, true).unwrap_or(name))
        };
        if path.exists() {
            let reuse_names = path.extension().is_none().then_some((name, full));
            return Ok(MacOpenApp { target: q.into(), reuse_names, direct: true });
        }
        // A fuzzy match such as Obsidian for Dia must never become a launch target.
        let apps = self.apps.read();
        let installed = [name, full].into_iter().find_map(|key| {
            apps.iter().find(|a| a.name.eq_ignore_ascii_case(key))
        });
        let fallback = if bundle { q } else { full };
        let target = installed.map_or(fallback, |app| &app.launch_target);
        Ok(MacOpenApp { target: target.into(), reuse_names: Some((name, full)), direct: false })
    }
}

#[test]
fn open_app_mac_exact_catalog() {
    let apps = AppCatalog::default();
    let add = |name: &str| apps.apps.write().push(InstalledApp {
        name: name.into(), launch_target: format!("/Applications/{name}.app"),
        source: "applications".into(),
    });
    add("Obsidian");
    let target = |q| apps.macos_open_app(q).unwrap().target;
    assert_eq!(target("Dia"), "Dia");
    assert_eq!(target("Chrome"), "Google Chrome");
    assert_eq!(target("Chrome.APP"), "Chrome.APP");
    assert_eq!(target("Brave"), "Brave Browser");
    add("Dia");
    assert_eq!(target("Dia"), "/Applications/Dia.app");
    assert_eq!(target(" dia.APP "), "/Applications/Dia.app");
    add("Files");
    assert_eq!(target("Files.app"), "/Applications/Files.app");
    assert_eq!(target("files"), "Finder");
}

#[test]
fn open_app_explicit_targets() {
    let apps = AppCatalog::default();
    // Cargo runs unit tests in the package directory, so this bare file exists.
    let bare = apps.macos_open_app("src").unwrap();
    assert_eq!(bare.reuse_names(), Some(("src", "src")));
    assert_eq!(bare.names(), None);
    let collision = build_application_command("src", Some("--new-window"));
    assert!(collision.get_args().eq(["-a", "src", "--args", "--new-window"]));
    let settings = apps.macos_open_app("X-APPLE.SYSTEMPREFERENCES:com.apple.settings.app").unwrap();
    assert_eq!(settings.target, "x-apple.systempreferences:com.apple.settings.app");
    assert_eq!(settings.reuse_names(), None);
    let command = build_open_command(&settings.target, Some("--new-window"));
    assert!(command.get_args().eq([settings.target.as_str()]));
    assert!(apps.macos_open_app("X-APPLE.SYSTEMPREFERENCES:bad;id").is_err());
    assert!(apps.macos_open_app("x-apple.systempreferences:privacy\n").is_err());
    for q in [
        "./src", "Cargo.toml", "./BUADive.pdf", "https://example.org/buadive.pdf", "/Applications/Dia.app",
        "https://buadive.app/", "https://example.org/BUADive.app/",
    ] {
        let request = apps.macos_open_app(q).unwrap();
        assert_eq!(request.target, q);
        assert_eq!(request.names(), None);
        assert_eq!(request.reuse_names(), None);
    }
    for q in ["BUA Dive", "BUA Dive.app", "/Applications/BUA Dive.app", "file:///Applications/BUADive.app"] {
        assert!(apps.macos_open_app(q).is_err());
    }
}

const PRIVATE_BROWSERS: &[(&str, &[&str], &str)] = &[
    ("Google Chrome", &["--incognito", "--new-window"], "Chrome Incognito"),
    ("Microsoft Edge", &["--inprivate", "--new-window"], "Edge InPrivate"),
    ("Brave Browser", &["--incognito", "--new-window"], "Brave Private"),
    ("Firefox", &["-private-window"], "Firefox Private"),
];

pub(super) fn open_private(url: &str) -> Result<Option<&'static str>> {
    anyhow::ensure!(
        (url.starts_with("https://") || url.starts_with("http://"))
            && !url.chars().any(|c| c.is_control() || c.is_whitespace()),
        "Expected safe http/https URL"
    );
    for (app, flags, label) in PRIVATE_BROWSERS {
        if let Some(path) = app_folders().iter().map(|f| f.join(format!("{app}.app"))).find(|p| p.exists()) {
            // A new instance hands the flags to the browser that is already running.
            run(Command::new("/usr/bin/open").arg("-na").arg(path).arg("--args").args(*flags).arg(url))?;
            return Ok(Some(label));
        }
    }
    Ok(None)
}

pub(super) fn is_url_target(target: &str) -> bool {
    let low = target.to_ascii_lowercase();
    low.contains("://")
        || low.starts_with("mailto:")
        || low.starts_with("x-apple.systempreferences:")
}

pub(super) fn build_open_command(target: &str, args: Option<&str>) -> Command {
    let is_url = is_url_target(target);
    let is_app = !is_url && (target.ends_with(".app") || !Path::new(target).exists());
    if !is_app {
        let mut open = Command::new("/usr/bin/open");
        open.arg(target);
        return open;
    }
    build_application_command(target, args)
}

// Always use -a for a resolved name, even if a local document has the same name.
fn build_application_command(target: &str, args: Option<&str>) -> Command {
    let mut open = Command::new("/usr/bin/open");
    open.arg("-a").arg(target);
    if let Some(args) = args.map(str::trim).filter(|a| !a.is_empty()) {
        let path = AppCatalog::resolve_known_path(args);
        if path.exists() {
            open.arg(path);
        } else if args.contains("://") && !args.contains(' ') {
            open.arg(args);
        } else {
            open.arg("--args").args(args.split_whitespace());
        }
    }
    open
}

pub(super) fn shell_execute(target: &str, args: Option<&str>) -> Result<()> {
    let mut open = build_open_command(target, args);
    run(&mut open)
}

fn run(command: &mut Command) -> Result<()> {
    let out = command.output().context("failed to run the macOS open command")?;
    if !out.status.success() {
        bail!("{}", String::from_utf8_lossy(&out.stderr).trim());
    }
    Ok(())
}

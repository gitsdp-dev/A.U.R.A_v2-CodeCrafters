use super::*;
use std::process::Command;

pub(super) const BUILTINS: &[(&str, &str)] = &[("File Manager", "home:")];

pub(super) fn scan_installed(map: &mut HashMap<String, InstalledApp>) {
    let Ok(out)=buadive_core::linux::python(r#"
from gi.repository import Gio
import json
print(json.dumps([(a.get_display_name(), a.get_id()) for a in Gio.AppInfo.get_all() if a.should_show() and a.get_id()]))
"#).output() else{return};
    if let Ok(entries) = serde_json::from_slice::<Vec<(String, String)>>(&out.stdout) {
        for (name, id) in entries {
            map.insert(
                name.to_lowercase(),
                InstalledApp {
                    name,
                    launch_target: format!("desktop:{id}"),
                    source: "XDG".into(),
                },
            );
        }
    }
}
pub(super) fn alias(q: &str) -> Option<&'static str> {
    let options: &[&str] = match q {
        "explorer" | "file explorer" | "files" => return Some("home:"),
        "calculator" | "calc" => &["gnome-calculator", "kcalc", "galculator", "qalculate-gtk"],
        "notepad" | "text editor" => &[
            "gnome-text-editor",
            "kate",
            "gedit",
            "mousepad",
            "xed",
            "kwrite",
        ],
        "paint" | "mspaint" => &["kolourpaint", "drawing", "pinta", "gimp"],
        "terminal" | "cmd" | "powershell" => &[
            "xdg-terminal-exec",
            "konsole",
            "kgx",
            "gnome-terminal",
            "kitty",
            "foot",
            "alacritty",
            "xterm",
        ],
        "chrome" => &["google-chrome", "chromium", "google-chrome-stable"],
        "settings" => &[
            "gnome-control-center",
            "systemsettings",
            "xfce4-settings-manager",
        ],
        _ => return None,
    };
    options.iter().copied().find(|c| {
        std::env::split_paths(&std::env::var_os("PATH").unwrap_or_default())
            .any(|p| p.join(c).is_file())
    })
}
pub(super) fn shell_execute(target: &str, args: Option<&str>) -> Result<()> {
    let mut cmd = if let Some(id) = target.strip_prefix("desktop:") {
        anyhow::ensure!(
            !id.starts_with('-') && !id.contains('/') && id.ends_with(".desktop"),
            "Invalid desktop ID"
        );
        let mut c = Command::new("gtk-launch");
        c.arg(id);
        c
    } else if target == "home:" || target.contains(':') || Path::new(target).exists() {
        let mut c = Command::new("xdg-open");
        if target == "home:" {
            c.arg(home());
        } else if Path::new(target).exists() {
            c.arg(std::fs::canonicalize(target)?);
        } else {
            anyhow::ensure!(!target.starts_with('-'), "Invalid URL");
            c.arg(target);
        }
        c
    } else {
        anyhow::ensure!(
            alias_targets().contains(&target),
            "No installed desktop entry for {target}"
        );
        Command::new(target)
    };
    if let Some(arg) = args.filter(|a| !a.is_empty()) {
        cmd.arg(arg);
    }
    cmd.spawn()
        .with_context(|| format!("Cannot launch {target}"))?;
    Ok(())
}
fn alias_targets() -> Vec<&'static str> {
    [
        "calculator",
        "terminal",
        "paint",
        "notepad",
        "chrome",
        "settings",
    ]
    .into_iter()
    .filter_map(alias)
    .collect()
}
pub(super) fn open_private(url: &str) -> Result<Option<&'static str>> {
    anyhow::ensure!(
        (url.starts_with("https://") || url.starts_with("http://"))
            && !url.chars().any(|c| c.is_control() || c.is_whitespace()),
        "Expected safe http/https URL"
    );
    for (app, flag) in [
        ("firefox", "--private-window"),
        ("google-chrome", "--incognito"),
        ("chromium", "--incognito"),
        ("brave", "--incognito"),
        ("microsoft-edge", "--inprivate"),
    ] {
        if Command::new(app).args([flag, url]).spawn().is_ok() {
            return Ok(Some(app));
        }
    }
    anyhow::bail!("No supported private browser installed")
}

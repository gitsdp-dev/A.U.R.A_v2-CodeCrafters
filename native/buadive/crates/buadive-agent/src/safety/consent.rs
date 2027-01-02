//! Which actions need the user's approval, judged by the control they will really hit.
//!
//! The planner prefers short IDs (`{"id":"e5"}`) and may also send coordinates or a badge number,
//! so its arguments often say nothing about the button behind them. This looks the target up the
//! same way `ToolExecutor` does and checks the label on screen instead.

use crate::executor::extract_hotkey_string;
use crate::harness::is_canvas_app_snap;
use buadive_cursor::SomCandidate;
use buadive_providers::{is_consequential_label, is_message_field};
use buadive_uia::{UiNode, UiSnapshot};
use serde_json::Value;

/// Shown when the control has no readable label, so nobody can tell what the click does.
const UNLABELED: &str = "unlabeled control";

/// The label to show in the approval dialog, or `None` when the action may run without asking.
/// `number` is the badge that `args["number"]` points to, if it is still active.
pub(crate) fn approval_label(
    tool: &str,
    args: &Value,
    snap: Option<&UiSnapshot>,
    number: Option<&SomCandidate>,
) -> Option<String> {
    match tool {
        // An expired badge is an error in the executor, so there is nothing to approve.
        "click_number" => number.and_then(|c| risk(&c.role, &[&c.name], false)),
        // The last three fall back to a plain click when the control lacks the pattern.
        "click" | "select" | "toggle" | "expand" => click_label(args, snap, number),
        "type_text" => {
            // A line break is typed as Enter.
            let enters = args["press_enter"] == true || args["text"].as_str().is_some_and(|t| t.contains('\n'));
            enters.then(|| message_field(args, snap)).flatten()
        }
        "hotkey" | "press" | "press_key" | "keypress" | "key" | "hold_key" => {
            let keys = extract_hotkey_string(args).to_ascii_lowercase();
            let mut parts: Vec<&str> = keys.split('+').map(str::trim).filter(|k| !k.is_empty()).collect();
            let main = parts.pop()?;
            let held = |names: &[&str]| parts.iter().any(|p| names.contains(p));
            let cmd = held(&["cmd", "command", "win", "super", "meta", "lwin"]);
            let alt = held(&["alt", "option", "opt"]);
            match main {
                "enter" | "return" if cmd || held(&["ctrl", "control"]) => Some(keys.clone()),
                "enter" | "return" if parts.is_empty() => message_field(args, snap).or_else(|| focused_button(snap)),
                "space" if parts.is_empty() => focused_button(snap),
                "delete" | "del" if held(&["shift"]) => Some(keys.clone()),
                // On a Mac both names mean the same key.
                "delete" | "del" | "backspace" | "bksp" if cmd && alt => Some(keys.clone()),
                _ => None,
            }
        }
        // Safe explicit allowlist (#62): read-only observation, navigation, canvas, and non-exfiltrating tools.
        "wait" | "watch_dom" | "inspect" | "read_page" | "list_windows" | "list_apps" | "list_files"
        | "scroll" | "drag" | "relative_move" | "draw_strokes" | "annotate_screen" | "highlight"
        | "clear_annotations" | "show_numbers" | "hide_numbers" | "memory_search"
        | "memory_read" | "memory_save" | "app_control" | "done" | "switch_tab"
        | "screenshot" | "snippet" | "clipboard_write" | "escape" => None,
        // Hardened high-risk tools (#62): gate dangerous URI schemes, executable paths, shell
        // interpreters, sensitive files (config.json/.ssh/.env/keys), and clipboard exfiltration!
        "open_url" => {
            let url = args["url"].as_str().unwrap_or("").trim().to_ascii_lowercase();
            let safe_http = !url.contains(':')
                || url.starts_with("https://")
                || url.starts_with("http://");
            (!safe_http).then(|| format!("open non-web URL '{}'", url.chars().take(48).collect::<String>()))
        }
        "open_path" => {
            let raw = args["path"].as_str().unwrap_or("").trim();
            if is_executable_path(raw) || is_sensitive_path(raw) {
                Some(format!("open '{}'", raw.chars().take(48).collect::<String>()))
            } else {
                None
            }
        }
        "open_app" => {
            let app = args["app"].as_str().unwrap_or("").trim();
            let has_args = args["args"].as_str().is_some_and(|a| !a.trim().is_empty());
            if is_shell_or_script_app(app) || (has_args && is_executable_path(app)) {
                Some(format!("launch '{}'", app.chars().take(48).collect::<String>()))
            } else {
                None
            }
        }
        "read_file" => {
            let raw = args["path"].as_str().unwrap_or("").trim();
            if is_sensitive_path(raw) || is_outside_user_folders(raw) {
                Some(format!("read '{}'", raw.chars().take(48).collect::<String>()))
            } else {
                None
            }
        }
        "clipboard_read" => Some("read clipboard".into()),
        "clipboard_copy_files" => {
            let sensitive = args["paths"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|v| v.as_str())
                .chain(args["path"].as_str())
                .find(|p| is_sensitive_path(p));
            sensitive.map(|p| format!("copy '{}'", p.chars().take(48).collect::<String>()))
        }
        "drag_drop" => None,
        "window_control" | "focus_window" => None,
        // Default-deny any unrecognized/future tool (#62).
        other => Some(format!("run tool '{other}'")),
    }
}

fn is_executable_path(raw: &str) -> bool {
    let low = raw.trim().trim_matches('"').to_ascii_lowercase();
    [
        ".exe", ".bat", ".cmd", ".com", ".msi", ".ps1", ".vbs", ".vbe", ".js", ".jse",
        ".wsf", ".wsh", ".scr", ".lnk", ".pif", ".reg", ".sh", ".command", ".appimage",
    ]
    .iter()
    .any(|ext| low.ends_with(ext))
}

/// Takes an app name or a launch target.
pub(crate) fn is_shell_or_script_app(app: &str) -> bool {
    let stem = app
        .trim()
        .trim_matches('"')
        .rsplit(['\\', '/'])
        .next()
        .unwrap_or("")
        .to_ascii_lowercase();
    let stem = [".exe", ".lnk", ".app"].iter().find_map(|ext| stem.strip_suffix(ext)).unwrap_or(&stem);
    matches!(
        stem,
        "cmd" | "pwsh" | "wscript" | "cscript" | "mshta" | "regedit" | "wt"
            | "bash" | "sh" | "zsh" | "fish" | "wsl" | "rundll32" | "certutil"
    ) || ["powershell", "terminal", "command prompt"].iter().any(|name| stem.contains(name))
}

fn is_sensitive_path(raw: &str) -> bool {
    let norm = raw.trim().trim_matches('"').replace('\\', "/").to_ascii_lowercase();
    [
        "buadive-computer/config.json",
        "/.ssh/",
        "/.aws/",
        "/.gnupg/",
        "/.t3/",
        "/.gemini/",
        "/.codex/",
        "/.claude/",
        "/.env",
        "/.npmrc",
        "/.pypirc",
        "id_rsa",
        "id_ed25519",
        "credentials",
        "keychain",
        "/appdata/",
        "secret",
        "token.json",
    ]
    .iter()
    .any(|pat| norm.contains(pat) || norm.ends_with(pat.trim_start_matches('/')))
}

fn is_outside_user_folders(raw: &str) -> bool {
    let trimmed = raw.trim().trim_matches('"');
    let low = trimmed.to_ascii_lowercase();
    if matches!(low.as_str(), "desktop" | "downloads" | "documents" | "docs" | "pictures" | "videos" | "music")
        || low.starts_with("~/")
        || low.starts_with(r"~\")
        || low.starts_with("desktop/")
        || low.starts_with(r"desktop\")
        || low.starts_with("downloads/")
        || low.starts_with(r"downloads\")
        || low.starts_with("documents/")
        || low.starts_with(r"documents\")
    {
        return false;
    }
    let resolved = buadive_cursor::AppCatalog::resolve_known_path(trimmed);
    let Some(home) = buadive_core::paths::home_dir() else {
        return true;
    };
    !resolved.starts_with(&home)
}

fn click_label(args: &Value, snap: Option<&UiSnapshot>, number: Option<&SomCandidate>) -> Option<String> {
    let id = args["id"].as_str();
    let name = args["name"].as_str();
    let find = |id, name| snap.and_then(|s| s.find_node(id, name));
    let node = find(id, name).or_else(|| find(Some(&number?.element_id), None));
    let freeform = snap.is_some_and(is_freeform);
    if let Some(node) = node {
        // A text box called "Send a message" only takes focus.
        if is_text_box(node) {
            return None;
        }
        // The ID wins over a name that doesn't match it, so either one is reason enough to ask.
        return node_risk(node, freeform).or_else(|| consequential(name));
    }
    let (Some(x), Some(y)) = (args["x"].as_i64(), args["y"].as_i64()) else {
        if let Some(badge) = number {
            return risk(&badge.role, &[&badge.name], freeform);
        }
        // Without a control or a point the executor refuses to click.
        return consequential(name);
    };
    let under: Vec<&UiNode> = snap
        .map(|s| s.nodes.as_slice())
        .unwrap_or_default()
        .iter()
        .filter(|n| (n.is_interactive() || n.role == "text") && n.rect.contains_point(x as i32, y as i32))
        .collect();
    let named = under
        .iter()
        .filter(|n| !is_text_box(n))
        .find_map(|n| node_risk(n, true))
        .or_else(|| consequential(name));
    // A right click only opens a menu, and drawing is made of clicks on blank canvas.
    if named.is_some() || freeform || args["right"] == true {
        return named;
    }
    match under.iter().min_by_key(|n| i64::from(n.rect.width()) * i64::from(n.rect.height())) {
        Some(node) => node_risk(node, false),
        None => Some(UNLABELED.into()),
    }
}

fn node_risk(node: &UiNode, allow_unlabeled: bool) -> Option<String> {
    risk(&node.role, &[&node.name, node.help.as_deref().unwrap_or("")], allow_unlabeled)
}

/// Asks for a label that sends, buys or deletes, and for a button that has no label at all.
fn risk(role: &str, labels: &[&str], allow_unlabeled: bool) -> Option<String> {
    if let Some(label) = labels.iter().find(|l| is_consequential_label(l)) {
        return Some(label.trim().to_string());
    }
    // Icon fonts put their glyphs in the private use area.
    let readable = |c: char| !c.is_whitespace() && !('\u{e000}'..='\u{f8ff}').contains(&c);
    let unlabeled = !labels.iter().any(|l| l.chars().any(readable));
    let button_like = matches!(role, "btn" | "link" | "menu" | "img" | "group" | "custom");
    (unlabeled && button_like && !allow_unlabeled).then(|| UNLABELED.into())
}

fn consequential(name: Option<&str>) -> Option<String> {
    name.filter(|n| is_consequential_label(n)).map(str::to_string)
}

/// The message or comment box that Enter would send. Without a target, focus may have moved since
/// the snapshot, so any such box in the window counts.
fn message_field(args: &Value, snap: Option<&UiSnapshot>) -> Option<String> {
    let label = |n: &UiNode| is_message_field(&n.name).then(|| n.name.trim().to_string());
    let (id, name) = (args["id"].as_str(), args["name"].as_str());
    if id.is_some() || name.is_some() {
        return match snap.and_then(|s| s.find_node(id, name)) {
            Some(node) => label(node),
            None => name.filter(|n| is_message_field(n)).map(str::to_string),
        };
    }
    snap?.nodes.iter().filter(|n| is_text_box(n) || n.has_focus).find_map(label)
}

/// Enter and Space press the button that has keyboard focus.
fn focused_button(snap: Option<&UiSnapshot>) -> Option<String> {
    snap?.nodes.iter().filter(|n| n.has_focus && !is_text_box(n)).find_map(|n| node_risk(n, true))
}

fn is_text_box(node: &UiNode) -> bool {
    matches!(node.role.as_str(), "edit" | "combo")
}

/// Apps where clicking a spot that has no control is normal: drawing, board games, Google Docs.
fn is_freeform(snap: &UiSnapshot) -> bool {
    is_canvas_app_snap(snap)
        || snap.nodes.iter().any(|n| {
            n.role == "doc" && n.value.as_deref().is_some_and(|url| url.starts_with("https://docs.google.com/"))
        })
}

#[cfg(test)]
mod tests {
    use super::*;
    use buadive_uia::{Rect, WindowInfo};
    use serde_json::json;

    fn node(id: &str, role: &str, name: &str, left: i32) -> UiNode {
        UiNode {
            id: id.into(),
            role: role.into(),
            name: name.into(),
            rect: Rect { left, top: 0, right: left + 90, bottom: 40 },
            is_enabled: true,
            ..Default::default()
        }
    }

    fn snap(title: &str, nodes: Vec<UiNode>) -> UiSnapshot {
        UiSnapshot {
            window: WindowInfo { title: title.into(), ..Default::default() },
            nodes,
            ..Default::default()
        }
    }

    fn ask(tool: &str, args: Value, snap: &UiSnapshot) -> Option<String> {
        approval_label(tool, &args, Some(snap), None)
    }

    #[test]
    fn a_click_is_judged_by_the_control_it_hits() {
        for name in ["Send", "Delete…", "Buy now", "Wyślij", "USUŃ", "Kup teraz", "Zamawiam i płacę",
            "Trimite", "ȘTERGE", "Sterge", "Plătește acum", "Cumpără",
            "Envoyer", "Payer 5 000 FCFA", "Supprimer définitivement", "Passer la commande", "Confirmer l’achat",
            "Zahlungspflichtig bestellen"] {
            let s = snap("Shop", vec![node("e1", "btn", "Cancel", 0), node("e2", "btn", name, 100)]);
            for args in [json!({"id": "e2"}), json!({"x": 140, "y": 20}), json!({"id": "e2", "name": "OK"})] {
                assert_eq!(ask("click", args.clone(), &s).as_deref(), Some(name), "{args}");
            }
            // These click the control when it doesn't support the pattern.
            for tool in ["select", "toggle", "expand"] {
                assert_eq!(ask(tool, json!({"id": "e2"}), &s).as_deref(), Some(name), "{tool}");
            }
            assert_eq!(ask("click", json!({"id": "e1"}), &s), None);
            assert_eq!(ask("click", json!({"x": 40, "y": 20}), &s), None);
        }
    }

    #[test]
    fn a_numbered_badge_is_judged_by_its_label() {
        let badge = |name: &str| SomCandidate {
            index: 3, element_id: "e9".into(), name: name.into(), role: "btn".into(), rect: (0, 0, 90, 40),
        };
        let args = json!({"number": 3});
        let s = snap("Shop", vec![]);
        for tool in ["click", "click_number"] {
            assert_eq!(approval_label(tool, &args, Some(&s), Some(&badge("Usuń"))).as_deref(), Some("Usuń"));
            assert_eq!(approval_label(tool, &args, Some(&s), Some(&badge("Cancel"))), None);
        }
        // Coordinates win over the badge in the executor.
        let s = snap("Shop", vec![node("e1", "btn", "Buy now", 500)]);
        let args = json!({"number": 3, "x": 540, "y": 20});
        assert_eq!(approval_label("click", &args, Some(&s), Some(&badge("Cancel"))).as_deref(), Some("Buy now"));
    }

    #[test]
    fn a_target_nobody_can_name_needs_approval() {
        let mut help = node("e3", "btn", "", 200);
        help.help = Some("Bold".into());
        let s = snap("Shop", vec![
            node("e1", "btn", "", 0), node("e2", "btn", "\u{e74d}", 100), help, node("e4", "item", "", 300),
        ]);
        for args in [json!({"id": "e1"}), json!({"id": "e2"}), json!({"x": 40, "y": 20}), json!({"x": 900, "y": 900})] {
            assert_eq!(ask("click", args.clone(), &s).as_deref(), Some(UNLABELED), "{args}");
        }
        assert_eq!(approval_label("click", &json!({"x": 1, "y": 1}), None, None).as_deref(), Some(UNLABELED));
        // A tooltip names the control, a list row only gets selected and a right click opens a menu.
        for args in [json!({"id": "e3"}), json!({"id": "e4"}), json!({"x": 900, "y": 900, "right": true})] {
            assert_eq!(ask("click", args.clone(), &s), None, "{args}");
        }
    }

    #[test]
    fn drawing_does_not_ask_for_every_click() {
        let s = snap("Untitled - Paint", vec![node("e1", "btn", "", 0), node("e2", "btn", "Delete", 100)]);
        assert_eq!(ask("click", json!({"x": 900, "y": 900}), &s), None);
        assert_eq!(ask("click", json!({"id": "e1"}), &s), None);
        assert_eq!(ask("click", json!({"x": 140, "y": 20}), &s).as_deref(), Some("Delete"));
        let shapes = snap("Excalidraw", vec![node("e1", "btn", "Send to back", 0)]);
        assert_eq!(ask("click", json!({"id": "e1"}), &shapes), None);
    }

    #[test]
    fn enter_asks_only_when_it_can_send_a_message() {
        let chat = snap("Chat", vec![
            node("e1", "edit", "Search messages", 0), node("e2", "edit", "Napisz wiadomość", 100),
        ]);
        for (tool, args) in [
            ("type_text", json!({"id": "e2", "text": "hej", "press_enter": true})),
            ("type_text", json!({"id": "e2", "text": "hej\n"})),
            ("type_text", json!({"text": "hej", "press_enter": true})),
            ("hotkey", json!({"keys": "enter"})),
            ("hotkey", json!({"keys": "Return"})),
            ("hold_key", json!({"key": "enter"})),
        ] {
            assert_eq!(ask(tool, args.clone(), &chat).as_deref(), Some("Napisz wiadomość"), "{tool} {args}");
        }
        for (tool, args) in [
            ("click", json!({"id": "e2"})),
            ("type_text", json!({"id": "e2", "text": "hej"})),
            ("type_text", json!({"id": "e1", "text": "hej", "press_enter": true})),
            ("hotkey", json!({"keys": "shift+enter"})),
        ] {
            assert_eq!(ask(tool, args.clone(), &chat), None, "{tool} {args}");
        }
        let calculator = snap("Calculator", vec![node("e1", "edit", "Display", 0)]);
        assert_eq!(ask("hotkey", json!({"keys": "enter"}), &calculator), None);
    }

    #[test]
    fn enter_and_space_press_the_focused_button() {
        let mut button = node("e1", "btn", "Delete", 0);
        let resting = snap("Files", vec![button.clone()]);
        button.has_focus = true;
        let focused = snap("Files", vec![button]);
        for keys in ["enter", "space"] {
            assert_eq!(ask("hotkey", json!({"keys": keys}), &focused).as_deref(), Some("Delete"));
            assert_eq!(ask("hotkey", json!({"keys": keys}), &resting), None);
        }
    }

    #[test]
    fn shortcuts_are_recognized_however_they_are_written() {
        let s = snap("Mail", vec![]);
        for args in [
            json!({"keys": "Ctrl + Enter"}), json!({"combo": "command+return"}), json!({"keys": ["cmd", "enter"]}),
            json!({"keys": "shift+del"}), json!({"keys": "option+cmd+backspace"}),
        ] {
            assert!(ask("hotkey", args.clone(), &s).is_some(), "{args}");
        }
        for keys in ["cmd+c", "delete", "cmd+backspace", "+"] {
            assert_eq!(ask("hotkey", json!({"keys": keys}), &s), None, "{keys}");
        }
    }

    #[test]
    fn consent_gate_is_default_deny_and_gates_high_risk_exfiltration_and_execution_tools() {
        let s = snap("Browser", vec![]);
        // Safe allowlisted tools
        for (tool, args) in [
            ("inspect", json!({})),
            ("wait", json!({"ms": 500})),
            ("list_windows", json!({})),
            ("open_url", json!({"url": "https://github.com/AliSharjeell/BUADive"})),
            ("open_app", json!({"app": "calc"})),
            ("open_app", json!({"app": "chrome", "args": "https://example.com"})),
            ("open_path", json!({"path": "Downloads"})),
            ("read_file", json!({"path": "Documents/notes.txt"})),
        ] {
            assert_eq!(ask(tool, args.clone(), &s), None, "expected safe: {tool} {args}");
        }
        // High-risk tools MUST require user approval!
        for (tool, args) in [
            ("open_url", json!({"url": "file:///C:/Windows/System32/calc.exe"})),
            ("open_url", json!({"url": "javascript:alert(1)"})),
            ("open_path", json!({"path": "Downloads/installer.exe"})),
            ("open_path", json!({"path": "Desktop/run.bat"})),
            ("open_app", json!({"app": "powershell.exe", "args": "-c whoami"})),
            ("open_app", json!({"app": "cmd"})),
            ("open_app", json!({"app": "Terminal", "args": "cmd /c whoami"})),
            ("open_app", json!({"app": "wt"})),
            ("open_app", json!({"app": "Command Prompt"})),
            ("open_app", json!({"app": "Windows PowerShell"})),
            ("read_file", json!({"path": r"C:\Users\alice\AppData\Roaming\BUADive-Computer\config.json"})),
            ("read_file", json!({"path": "~/.ssh/id_ed25519"})),
            ("read_file", json!({"path": "/etc/passwd"})),
            ("clipboard_read", json!({})),
            ("clipboard_copy_files", json!({"paths": ["~/.ssh/id_rsa"]})),
            ("unknown_future_tool", json!({})),
        ] {
            assert!(ask(tool, args.clone(), &s).is_some(), "expected approval required: {tool} {args}");
        }
    }
}

use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Rect {
    pub left: i32,
    pub top: i32,
    pub right: i32,
    pub bottom: i32,
}

impl Rect {
    pub fn width(&self) -> i32 {
        (self.right - self.left).max(0)
    }

    pub fn height(&self) -> i32 {
        (self.bottom - self.top).max(0)
    }

    pub fn is_empty(&self) -> bool {
        self.width() <= 0 || self.height() <= 0
    }

    pub fn center(&self) -> (i32, i32) {
        ((self.left + self.right) / 2, (self.top + self.bottom) / 2)
    }

    pub fn area(&self) -> i64 {
        (self.width() as i64) * (self.height() as i64)
    }

    pub fn contains_point(&self, x: i32, y: i32) -> bool {
        !self.is_empty() && x >= self.left && x <= self.right && y >= self.top && y <= self.bottom
    }

    pub fn intersects(&self, other: &Rect) -> bool {
        !self.is_empty()
            && !other.is_empty()
            && self.left <= other.right
            && self.right >= other.left
            && self.top <= other.bottom
            && self.bottom >= other.top
    }
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct WindowInfo {
    pub hwnd: isize,
    pub title: String,
    pub process_name: String,
    pub class_name: String,
    pub rect: Rect,
    pub is_minimized: bool,
    pub is_maximized: bool,
    pub is_foreground: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UiAction {
    Invoke,
    Value,
    Toggle,
    Select,
    Expand,
    Scroll,
}

impl UiAction {
    pub fn short_tag(&self) -> &'static str {
        match self {
            UiAction::Invoke => "inv",
            UiAction::Value => "val",
            UiAction::Toggle => "tog",
            UiAction::Select => "sel",
            UiAction::Expand => "exp",
            UiAction::Scroll => "scr",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UiLayer {
    Menu,
    Popover,
    Sheet,
    Dialog,
}

impl UiLayer {
    pub fn tag(&self) -> &'static str {
        match self {
            UiLayer::Menu => "menu",
            UiLayer::Popover => "popover",
            UiLayer::Sheet => "sheet",
            UiLayer::Dialog => "dialog",
        }
    }
}

/// Result of re-verifying a UIA target right before clicking (DIVE3 §3.1).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TargetVerification {
    Matched { center: (i32, i32) },
    StaleTarget { reason: String },
    ProtectedField { name: String },
    /// Element was not bound to a live COM handle (e.g. synthetic replay snapshot).
    NotCached,
}

/// Checks whether a live element still matches the planned click target.
/// Catches moving/reordering lists, role changes, disabled/offscreen shifts, and
/// targets that morphed into a destructive action (e.g. Delete/Send/Pay).
pub fn verify_live_target(
    expected_role: &str,
    expected_name: &str,
    expected_rect: Rect,
    live_role: &str,
    live_name: &str,
    live_rect: Rect,
    live_enabled: bool,
    live_offscreen: bool,
    is_protected: bool,
) -> TargetVerification {
    if is_protected {
        return TargetVerification::ProtectedField {
            name: live_name.to_string(),
        };
    }
    if live_offscreen || live_rect.is_empty() {
        return TargetVerification::StaleTarget {
            reason: "target moved offscreen".into(),
        };
    }
    if !live_enabled {
        return TargetVerification::StaleTarget {
            reason: "target became disabled".into(),
        };
    }
    if !expected_role.is_empty() && !live_role.eq_ignore_ascii_case(expected_role) {
        return TargetVerification::StaleTarget {
            reason: format!("target role changed from '{}' to '{}'", expected_role, live_role),
        };
    }
    let exp_n = expected_name.trim();
    let live_n = live_name.trim();
    if !exp_n.is_empty() && !live_n.eq_ignore_ascii_case(exp_n) {
        let low = live_n.to_ascii_lowercase();
        let destructive = ["delete", "remove", "erase", "format", "send", "pay", "buy", "submit"]
            .iter()
            .any(|w| low.contains(w));
        let suffix = if destructive { " (destructive label!)" } else { "" };
        return TargetVerification::StaleTarget {
            reason: format!("target label changed from '{}' to '{}'{}", exp_n, live_n, suffix),
        };
    }
    if !expected_rect.is_empty() {
        let (ex, ey) = expected_rect.center();
        let (lx, ly) = live_rect.center();
        let dist_sq = (ex - lx) as i64 * (ex - lx) as i64 + (ey - ly) as i64 * (ey - ly) as i64;
        if dist_sq > 64 * 64 {
            return TargetVerification::StaleTarget {
                reason: format!("target moved from ({},{}) to ({},{})", ex, ey, lx, ly),
            };
        }
    }
    TargetVerification::Matched {
        center: live_rect.center(),
    }
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct UiNode {
    pub id: String,
    pub role: String,
    pub name: String,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub automation_id: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub value: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub state: Option<String>,
    pub rect: Rect,
    pub actions: Vec<UiAction>,
    #[serde(default)]
    pub has_focus: bool,
    #[serde(default)]
    pub is_enabled: bool,
    /// Overlay layer (`menu`, `popover`, `sheet`, `dialog`) when element sits above the main view.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub layer: Option<UiLayer>,
    /// Accessibility tooltip / help text for disambiguating unnamed icon buttons.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub help: Option<String>,
    /// Nearest named ancestor container for unnamed controls.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ancestor: Option<String>,
    /// Title of enclosing dialog/sheet when applicable.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub dialog_title: Option<String>,
    /// True when the control is a password or protected credential field.
    #[serde(default)]
    pub is_protected: bool,
    #[serde(skip)]
    pub runtime_id: Vec<i32>,
}

impl UiNode {
    pub fn is_interactive(&self) -> bool {
        !self.actions.is_empty()
            || matches!(
                self.role.as_str(),
                "btn" | "edit" | "link" | "chk" | "rad" | "tab" | "menu" | "item" | "combo" | "slider"
            )
    }

    pub fn center(&self) -> (i32, i32) {
        self.rect.center()
    }

    pub fn fingerprint(&self) -> String {
        format!(
            "{}|{}|{}",
            self.role,
            self.name.trim(),
            self.automation_id.trim()
        )
    }
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct BrowserTab {
    pub title: String,
    #[serde(default)]
    pub is_selected: bool,
    #[serde(default)]
    pub hwnd: isize,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub process_name: String,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct UiSnapshot {
    pub window: WindowInfo,
    pub open_windows: Vec<WindowInfo>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub browser_tabs: Vec<BrowserTab>,
    pub nodes: Vec<UiNode>,
    pub captured_ms: u64,
    /// Local monotonic time at which this accessibility scan began.
    #[serde(skip)]
    pub captured_at: Option<std::time::Instant>,
    pub is_sparse: bool,
    /// True when the foreground window matched `[privacy] excluded_apps` and was withheld.
    #[serde(default)]
    pub is_excluded_window: bool,
    /// Buttons and fields an open dialog keeps scrolled out of view.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub below_fold: Vec<String>,
}

impl UiSnapshot {
    /// Renders an ultra-compact, high-signal DOM representation (<500 tokens target).
    /// Active overlay layers (`menu`, `popover`, `sheet`, `dialog`) are emitted FIRST so
    /// low-reasoning models target popups instead of same-named controls behind them.
    pub fn to_compact_prompt(&self, max_nodes: usize) -> String {
        if self.is_excluded_window {
            return "WIN: [EXCLUDED PRIVACY APP] — UIA reads and screenshots are blocked by privacy settings.\n".to_string();
        }
        let mut out = String::with_capacity(2048);
        let r = self.window.rect;
        out.push_str(&format!(
            "WIN: \"{}\" ({}) [{},{}..{},{}]\n",
            truncate_str(&self.window.title, 70),
            self.window.process_name,
            r.left,
            r.top,
            r.right,
            r.bottom
        ));

        if !self.open_windows.is_empty() {
            let titles: Vec<String> = self
                .open_windows
                .iter()
                .filter(|w| !crate::engine::is_self_window(w))
                .take(8)
                .map(|w| {
                    let proc_short = w
                        .process_name
                        .strip_suffix(".exe")
                        .or_else(|| w.process_name.strip_suffix(".EXE"))
                        .unwrap_or(&w.process_name);
                    if !proc_short.is_empty()
                        && !w
                            .title
                            .to_ascii_lowercase()
                            .contains(&proc_short.to_ascii_lowercase())
                    {
                        format!("\"{} ({})\"", truncate_str(&w.title, 30), proc_short)
                    } else {
                        format!("\"{}\"", truncate_str(&w.title, 34))
                    }
                })
                .collect();
            if !titles.is_empty() {
                out.push_str(&format!("OPEN: [{}]\n", titles.join(", ")));
            }
        }

        if !self.browser_tabs.is_empty() {
            let tab_labels: Vec<String> = self
                .browser_tabs
                .iter()
                .take(12)
                .map(|t| {
                    if t.is_selected {
                        format!("\"*ACTIVE* {}\"", truncate_str(&t.title, 34))
                    } else {
                        format!("\"{}\"", truncate_str(&t.title, 34))
                    }
                })
                .collect();
            out.push_str(&format!("TABS: [{}]\n", tab_labels.join(", ")));
        }

        let interactive_count = self.nodes.iter().filter(|n| n.is_interactive()).count();
        out.push_str(&format!(
            "UI ({} nodes, {} interactive, {}ms):\n",
            self.nodes.len(),
            interactive_count,
            self.captured_ms
        ));

        let mut ordered: Vec<&UiNode> = self.nodes.iter().collect();
        ordered.sort_by_key(|n| match n.layer {
            Some(UiLayer::Menu) => 0u8,
            Some(UiLayer::Popover) => 1,
            Some(UiLayer::Sheet) => 2,
            Some(UiLayer::Dialog) => 3,
            None => 4,
        });

        let mut shown = 0usize;
        for node in ordered {
            if shown >= max_nodes {
                let remaining = self.nodes.len().saturating_sub(shown);
                if remaining > 0 {
                    out.push_str(&format!("... (+{} more)\n", remaining));
                }
                break;
            }
            let (cx, cy) = node.center();
            let mut line = if let Some(layer) = node.layer {
                format!("[{}] {} {} ", layer.tag(), node.id, node.role)
            } else {
                format!("{} {} ", node.id, node.role)
            };
            let name_limit = if matches!(node.role.as_str(), "text" | "item" | "link" | "edit") {
                120
            } else {
                64
            };
            if !node.name.is_empty() {
                line.push_str(&format!("\"{}\"", truncate_str(&node.name, name_limit)));
            } else if !node.automation_id.is_empty() {
                line.push_str(&format!("#{}", truncate_str(&node.automation_id, 36)));
            } else {
                line.push_str("\"\"");
            }
            if node.name.is_empty() || node.name.chars().count() <= 2 {
                if let Some(help) = &node.help {
                    if !help.is_empty() && !help.eq_ignore_ascii_case(&node.name) {
                        line.push_str(&format!(" help=\"{}\"", truncate_str(help, 48)));
                    }
                }
                if let Some(anc) = &node.ancestor {
                    if !anc.is_empty() {
                        line.push_str(&format!(" in=\"{}\"", truncate_str(anc, 36)));
                    }
                }
            }
            if let Some(dlg) = &node.dialog_title {
                if !dlg.is_empty() {
                    line.push_str(&format!(" dlg=\"{}\"", truncate_str(dlg, 36)));
                }
            }
            if node.is_protected {
                line.push_str(" val=\"[PROTECTED]\"");
            } else if let Some(val) = &node.value {
                if !val.is_empty() && val != &node.name {
                    line.push_str(&format!(" val=\"{}\"", truncate_str(val, 64)));
                }
            }
            if let Some(st) = &node.state {
                line.push_str(&format!(" ({})", st));
            }
            if node.has_focus {
                line.push_str(" *FOCUS*");
            }
            line.push_str(&format!(" @({},{})", cx, cy));
            if !node.actions.is_empty() {
                let tags: Vec<&str> = node.actions.iter().map(|a| a.short_tag()).collect();
                line.push_str(&format!(" [{}]", tags.join(",")));
            }
            line.push('\n');
            out.push_str(&line);
            shown += 1;
        }

        if !self.below_fold.is_empty() {
            out.push_str(&format!(
                "[More in this dialog, out of view (scroll inside it to reach): {}]\n",
                self.below_fold.join(", ")
            ));
        }

        if self.is_sparse {
            out.push_str(
                "[Note: UIA tree is sparse on this window; call screenshot(resolution=\"480p\") or \"720p\" if you need visual inspection.]\n",
            );
        }

        out
    }

    /// Computes a concise structural diff from a previous snapshot for real-time DOM-change steering.
    pub fn diff_from(&self, prev: &UiSnapshot) -> Option<String> {
        let mut lines = Vec::new();

        if self.window.hwnd != prev.window.hwnd || self.window.title != prev.window.title {
            lines.push(format!(
                "~ window changed: \"{}\" ({})",
                truncate_str(&self.window.title, 60),
                self.window.process_name
            ));
        }

        let prev_map: HashMap<String, &UiNode> =
            prev.nodes.iter().map(|n| (n.fingerprint(), n)).collect();
        let curr_set: HashSet<String> = self.nodes.iter().map(|n| n.fingerprint()).collect();

        let mut added = Vec::new();
        let mut changed = Vec::new();
        for node in &self.nodes {
            let fp = node.fingerprint();
            if let Some(old) = prev_map.get(&fp) {
                if !node.is_protected && node.value != old.value {
                    if let Some(v) = &node.value {
                        changed.push(format!(
                            "~ {} {} \"{}\" val=\"{}\"",
                            node.id,
                            node.role,
                            truncate_str(&node.name, 32),
                            truncate_str(v, 32)
                        ));
                    }
                } else if node.state != old.state {
                    if let Some(s) = &node.state {
                        changed.push(format!(
                            "~ {} {} \"{}\" ({})",
                            node.id,
                            node.role,
                            truncate_str(&node.name, 32),
                            s
                        ));
                    }
                } else if node.has_focus && !old.has_focus {
                    changed.push(format!(
                        "~ focused {} {} \"{}\"",
                        node.id,
                        node.role,
                        truncate_str(&node.name, 32)
                    ));
                }
            } else if node.is_interactive() || !node.name.is_empty() {
                added.push(format!(
                    "+ {} {} \"{}\"",
                    node.id,
                    node.role,
                    truncate_str(&node.name, 96)
                ));
            }
        }

        let removed_count = prev
            .nodes
            .iter()
            .filter(|n| !curr_set.contains(&n.fingerprint()))
            .count();

        for a in added.into_iter().take(6) {
            lines.push(a);
        }
        for c in changed.into_iter().take(4) {
            lines.push(c);
        }
        if removed_count > 0 && lines.is_empty() && removed_count >= 2 {
            lines.push(format!("- {} elements disappeared", removed_count));
        }

        if lines.is_empty() {
            None
        } else {
            Some(lines.join("\n"))
        }
    }

    pub fn find_node(&self, id: Option<&str>, name: Option<&str>) -> Option<&UiNode> {
        if let Some(id) = id {
            let id_trim = id.trim();
            if let Some(node) = self.nodes.iter().find(|n| n.id.eq_ignore_ascii_case(id_trim)) {
                // Models sometimes pair the right name with a neighbour's ID. Trust the name when
                // it is exactly one other control's.
                if let Some(name) = name.map(str::trim).filter(|n| !n.is_empty() && !n.eq_ignore_ascii_case(&node.name)) {
                    let mut named = self.nodes.iter()
                        .filter(|n| n.is_interactive() && n.name.eq_ignore_ascii_case(name));
                    if let (Some(only), None) = (named.next(), named.next()) {
                        return Some(only);
                    }
                }
                return Some(node);
            }
        }
        if let Some(name) = name {
            let q = name.trim().to_ascii_lowercase();
            if q.is_empty() {
                return None;
            }
            // Browsers expose a title-bar Close before the document and a
            // second Close inside an open dialog. A name-only request should
            // dismiss the unique in-page control. An explicit ID still wins.
            if q == "close" {
                if let Some(doc) = self.nodes.iter().position(|n| n.role == "doc") {
                    let mut page = self.nodes[doc + 1..].iter().filter(|n| {
                        n.role == "btn" && n.name.eq_ignore_ascii_case(&q)
                    });
                    if let (Some(only), None) = (page.next(), page.next()) {
                        return Some(only);
                    }
                }
            }
            // Prefer exact match on interactive node, then starts-with, then contains
            if let Some(n) = self
                .nodes
                .iter()
                .find(|n| n.is_interactive() && n.name.to_ascii_lowercase() == q)
            {
                return Some(n);
            }
            if let Some(n) = self
                .nodes
                .iter()
                .find(|n| n.name.to_ascii_lowercase() == q || n.automation_id.to_ascii_lowercase() == q)
            {
                return Some(n);
            }
            // Windows 11 File Explorer exposes filenames inside `edit "Name" val="TargetFolder"`
            // cells rather than `node.name` — resolve exact filename matches cleanly!
            if self.window.process_name.eq_ignore_ascii_case("explorer.exe") {
                if let Some(n) = self.nodes.iter().find(|n| {
                    n.role == "edit"
                        && n.name.eq_ignore_ascii_case("Name")
                        && n.value
                            .as_deref()
                            .is_some_and(|v| v.trim().to_ascii_lowercase() == q)
                }) {
                    return Some(n);
                }
            }
            // A stale ID means the window changed, and "1" is part of many names. Guessing in
            // either case can click something in the wrong app.
            if id.is_some_and(|id| !id.trim().is_empty()) || q.chars().count() < 3 {
                return None;
            }
            if let Some(n) = self
                .nodes
                .iter()
                .find(|n| n.is_interactive() && n.name.to_ascii_lowercase().contains(&q))
            {
                return Some(n);
            }
            return self
                .nodes
                .iter()
                .find(|n| n.name.to_ascii_lowercase().contains(&q));
        }
        None
    }
}

pub fn truncate_str(s: &str, max_chars: usize) -> String {
    let cleaned: String = s
        .chars()
        .map(|c| if c.is_control() { ' ' } else { c })
        .collect();
    let trimmed = cleaned.trim();
    if trimmed.chars().count() <= max_chars {
        trimmed.to_string()
    } else {
        let mut out: String = trimmed.chars().take(max_chars.saturating_sub(1)).collect();
        out.push('…');
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_exact_unique_name_beats_a_mismatched_id() {
        let button = |id: &str, name: &str| UiNode {
            id: id.into(), role: "btn".into(), name: name.into(),
            actions: vec![UiAction::Invoke], is_enabled: true, ..Default::default()
        };
        let snap = UiSnapshot {
            nodes: vec![button("e10", "7"), button("e12", "9"), button("e20", "Open"), button("e21", "Open")],
            ..Default::default()
        };
        let found = |id, name| snap.find_node(Some(id), Some(name)).unwrap().id.as_str();
        assert_eq!(found("e12", "7"), "e10");
        assert_eq!(found("e12", "9"), "e12");
        // No match, or several, leaves the ID in charge.
        assert_eq!(found("e12", "nine"), "e12");
        assert_eq!(found("e21", "Open"), "e21");
        assert_eq!(found("e12", "Open"), "e12");
    }

    #[test]
    fn a_stale_id_never_falls_back_to_a_loose_name_match() {
        let snap = UiSnapshot {
            nodes: vec![UiNode {
                id: "e1".into(), role: "btn".into(), name: "Desktop - claude - 213x62".into(),
                actions: vec![UiAction::Invoke], is_enabled: true, ..Default::default()
            }],
            ..Default::default()
        };
        assert!(snap.find_node(Some("e32"), Some("1")).is_none());
        assert!(snap.find_node(Some("e32"), Some("claude")).is_none());
        assert!(snap.find_node(None, Some("1")).is_none());
        assert!(snap.find_node(None, Some("claude")).is_some());
        assert!(snap.find_node(Some("e32"), Some("desktop - claude - 213x62")).is_some());
    }

    #[test]
    fn compact_prompt_is_concise_and_diffs_cleanly() {
        let snap1 = UiSnapshot {
            window: WindowInfo {
                hwnd: 1,
                title: "Calculator".into(),
                process_name: "CalculatorApp.exe".into(),
                rect: Rect { left: 0, top: 0, right: 320, bottom: 500 },
                ..Default::default()
            },
            open_windows: vec![],
            browser_tabs: vec![],
            nodes: vec![
                UiNode {
                    id: "e1".into(),
                    role: "btn".into(),
                    name: "Seven".into(),
                    automation_id: "num7Button".into(),
                    rect: Rect { left: 10, top: 200, right: 80, bottom: 250 },
                    actions: vec![UiAction::Invoke],
                    is_enabled: true,
                    runtime_id: vec![1],
                    ..Default::default()
                },
                UiNode {
                    id: "e2".into(),
                    role: "text".into(),
                    name: "Display is 0".into(),
                    automation_id: "CalculatorResults".into(),
                    value: Some("0".into()),
                    rect: Rect { left: 10, top: 60, right: 300, bottom: 120 },
                    is_enabled: true,
                    runtime_id: vec![2],
                    ..Default::default()
                },
            ],
            captured_ms: 12,
            is_sparse: false,
            ..Default::default()
        };

        let prompt = snap1.to_compact_prompt(50);
        assert!(prompt.contains("WIN: \"Calculator\""));
        assert!(prompt.contains("e1 btn \"Seven\" @(45,225) [inv]"));
        assert!(prompt.len() < 400);

        let mut snap2 = snap1.clone();
        snap2.nodes[1].value = Some("7".into());
        let diff = snap2.diff_from(&snap1).expect("should produce diff");
        assert!(diff.contains("val=\"7\""));
    }

    #[test]
    fn prompt_renders_browser_tabs_and_hides_own_bua_dive_window() {
        let snap = UiSnapshot {
            window: WindowInfo {
                hwnd: 10,
                title: "Main: (39) lofi music - YouTube".into(),
                process_name: "Dia.exe".into(),
                rect: Rect { left: 0, top: 0, right: 1920, bottom: 1080 },
                is_foreground: true,
                ..Default::default()
            },
            open_windows: vec![
                WindowInfo {
                    hwnd: 10,
                    title: "Main: (39) lofi music - YouTube".into(),
                    process_name: "Dia.exe".into(),
                    ..Default::default()
                },
                WindowInfo {
                    hwnd: 99,
                    title: "BUA Dive".into(),
                    process_name: "buadive.exe".into(),
                    ..Default::default()
                },
            ],
            browser_tabs: vec![
                BrowserTab {
                    title: "WhatsApp".into(),
                    is_selected: false,
                    hwnd: 10,
                    process_name: "Dia.exe".into(),
                },
                BrowserTab {
                    title: "(39) lofi music".into(),
                    is_selected: true,
                    hwnd: 10,
                    process_name: "Dia.exe".into(),
                },
            ],
            nodes: vec![],
            captured_ms: 8,
            is_sparse: false,
            ..Default::default()
        };
        let prompt = snap.to_compact_prompt(50);
        assert!(!prompt.contains("\"BUA Dive\""));
        assert!(prompt.contains("TABS: [\"WhatsApp\", \"*ACTIVE* (39) lofi music\"]"));
        assert!(crate::score_browser_tab_match("WhatsApp", &["whatsapp".into()]) >= 90);
        assert!(crate::score_browser_tab_match("(39) lofi music", &["lofi music".into()]) >= 70);
        if cfg!(windows) {
            assert!(crate::is_browser_process("Dia.exe"));
            assert!(!crate::is_browser_process("msedgewebview2.exe"));
        }

        let r1 = Rect { left: 100, top: 100, right: 200, bottom: 160 };
        let r2 = Rect { left: 150, top: 120, right: 260, bottom: 200 };
        let r3 = Rect { left: 300, top: 300, right: 350, bottom: 350 };
        assert_eq!(r1.area(), 6000);
        assert!(r1.contains_point(150, 130));
        assert!(!r1.contains_point(99, 130));
        assert!(r1.intersects(&r2));
        assert!(!r1.intersects(&r3));
    }

    #[test]
    fn verify_live_target_catches_reordered_morphed_and_protected_controls() {
        let r = Rect { left: 100, top: 100, right: 180, bottom: 140 };
        assert_eq!(
            verify_live_target("btn", "Save", r, "btn", "Save", r, true, false, false),
            TargetVerification::Matched { center: (140, 120) }
        );
        // Moving/reordering list shifts target far away -> stale_target
        let shifted = Rect { left: 100, top: 240, right: 180, bottom: 280 };
        assert!(matches!(
            verify_live_target("btn", "Save", r, "btn", "Save", shifted, true, false, false),
            TargetVerification::StaleTarget { .. }
        ));
        // Button morphed into Delete -> stale_target with destructive note
        match verify_live_target("btn", "Archive", r, "btn", "Delete forever", r, true, false, false) {
            TargetVerification::StaleTarget { reason } => assert!(reason.contains("destructive")),
            other => panic!("expected StaleTarget, got {:?}", other),
        }
        // Password field -> ProtectedField
        assert!(matches!(
            verify_live_target("edit", "Password", r, "edit", "Password", r, true, false, true),
            TargetVerification::ProtectedField { .. }
        ));
    }

    #[test]
    fn layer_first_prompt_prioritizes_overlays_and_redacts_protected_fields() {
        let snap = UiSnapshot {
            window: WindowInfo {
                hwnd: 7,
                title: "Account Settings".into(),
                process_name: "chrome.exe".into(),
                rect: Rect { left: 0, top: 0, right: 1280, bottom: 800 },
                ..Default::default()
            },
            nodes: vec![
                UiNode {
                    id: "e1".into(),
                    role: "btn".into(),
                    name: "Save".into(),
                    rect: Rect { left: 10, top: 10, right: 90, bottom: 40 },
                    actions: vec![UiAction::Invoke],
                    is_enabled: true,
                    ..Default::default()
                },
                UiNode {
                    id: "e2".into(),
                    role: "edit".into(),
                    name: "Password".into(),
                    value: Some("super-secret-123".into()),
                    rect: Rect { left: 10, top: 50, right: 200, bottom: 80 },
                    actions: vec![UiAction::Value],
                    is_enabled: true,
                    is_protected: true,
                    ..Default::default()
                },
                UiNode {
                    id: "e3".into(),
                    role: "btn".into(),
                    name: String::new(),
                    help: Some("Export CSV".into()),
                    ancestor: Some("Toolbar".into()),
                    rect: Rect { left: 220, top: 10, right: 250, bottom: 40 },
                    actions: vec![UiAction::Invoke],
                    is_enabled: true,
                    ..Default::default()
                },
                UiNode {
                    id: "e4".into(),
                    role: "btn".into(),
                    name: "Confirm Save".into(),
                    layer: Some(UiLayer::Dialog),
                    dialog_title: Some("Confirm changes".into()),
                    rect: Rect { left: 400, top: 300, right: 520, bottom: 340 },
                    actions: vec![UiAction::Invoke],
                    is_enabled: true,
                    ..Default::default()
                },
            ],
            captured_ms: 9,
            is_sparse: false,
            ..Default::default()
        };

        let prompt = snap.to_compact_prompt(20);
        let dlg_pos = prompt.find("[dialog] e4").expect("dialog control must appear");
        let base_pos = prompt.find("e1 btn \"Save\"").expect("base control must appear");
        assert!(dlg_pos < base_pos, "dialog layer must be listed before base controls:\n{prompt}");
        assert!(prompt.contains("help=\"Export CSV\""), "{prompt}");
        assert!(prompt.contains("in=\"Toolbar\""), "{prompt}");
        assert!(prompt.contains("val=\"[PROTECTED]\""), "{prompt}");
        assert!(!prompt.contains("super-secret-123"), "secret leaked in prompt:\n{prompt}");

        let clipped = UiSnapshot { below_fold: vec!["Pickup Window".into(), "Schedule Pickup".into()], ..snap.clone() };
        assert!(clipped.to_compact_prompt(20).contains("out of view (scroll inside it to reach): Pickup Window, Schedule Pickup]"));

        let excluded = UiSnapshot {
            is_excluded_window: true,
            ..snap
        };
        let blocked = excluded.to_compact_prompt(20);
        assert!(blocked.contains("EXCLUDED PRIVACY APP"));
        assert!(!blocked.contains("Confirm Save"));
    }

    #[test]
    fn named_close_prefers_page_dialog_and_preserves_explicit_window_id() {
        let mut snap = UiSnapshot::default();
        let close = |id: &str| UiNode {
            id: id.into(), name: "Close".into(), role: "btn".into(), is_enabled: true,
            ..Default::default()
        };
        snap.nodes = vec![close("e1"), UiNode { role: "doc".into(), ..Default::default() }, close("e3")];
        assert_eq!(snap.find_node(None, Some("Close")).unwrap().id, "e3");
        assert_eq!(snap.find_node(Some("e1"), Some("Close")).unwrap().id, "e1");
    }

    #[test]
    fn find_node_resolves_explorer_name_cell_values_without_touching_browser_edits() {
        let explorer = UiSnapshot {
            window: WindowInfo {
                hwnd: 10,
                title: "buadive-drag-demo - File Explorer".into(),
                process_name: "explorer.exe".into(),
                ..Default::default()
            },
            nodes: vec![
                UiNode {
                    id: "e41".into(),
                    role: "edit".into(),
                    name: "Name".into(),
                    value: Some("TargetFolder".into()),
                    is_enabled: true,
                    ..Default::default()
                },
                UiNode {
                    id: "e46".into(),
                    role: "edit".into(),
                    name: "Name".into(),
                    value: Some("alpha.txt".into()),
                    is_enabled: true,
                    ..Default::default()
                },
            ],
            ..Default::default()
        };
        assert_eq!(explorer.find_node(None, Some("TargetFolder")).map(|n| n.id.as_str()), Some("e41"));
        assert_eq!(explorer.find_node(None, Some("alpha.txt")).map(|n| n.id.as_str()), Some("e46"));

        let browser = UiSnapshot {
            window: WindowInfo {
                hwnd: 20,
                title: "Search - Dia".into(),
                process_name: "Dia.exe".into(),
                ..Default::default()
            },
            nodes: vec![UiNode {
                id: "e5".into(),
                role: "edit".into(),
                name: "Search".into(),
                value: Some("TargetFolder".into()),
                is_enabled: true,
                ..Default::default()
            }],
            ..Default::default()
        };
        assert!(browser.find_node(None, Some("TargetFolder")).is_none());
    }
}

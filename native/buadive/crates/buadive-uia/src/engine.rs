use crate::types::{BrowserTab, Rect, TargetVerification, UiNode, UiSnapshot, WindowInfo};
use anyhow::{anyhow, Result};
use std::collections::HashMap;
use std::sync::mpsc;
use std::time::Duration;
use tokio::sync::oneshot;

#[cfg(windows)]
#[path = "engine/windows.rs"]
mod platform;
#[cfg(target_os = "macos")]
#[path = "engine/macos.rs"]
mod platform;
#[cfg(target_os = "linux")]
#[path = "engine/linux.rs"]
mod platform;
#[cfg(target_os = "linux")]
pub(crate) mod x11;

use platform::Backend;
pub use platform::enumerate_visible_windows;
#[cfg(windows)]
pub use platform::{foreground_window, window_info_from_hwnd};
#[cfg(target_os = "macos")]
pub use platform::{
    foreground_window, is_system_hud_at, is_system_hud_owner, is_verified_system_hud_owner,
    window_at, window_element, window_hit_at, window_info, window_pid, WindowHit,
};

#[derive(Debug, Clone)]
pub struct UiaActionResult {
    pub used_pattern: bool,
    pub message: String,
    pub center: Option<(i32, i32)>,
}

enum UiaCommand {
    ReadTextRows {
        element_id: String,
        reply: oneshot::Sender<Result<Vec<String>>>,
    },
    ReadPage {
        hwnd: isize,
        max_chars: usize,
        reply: oneshot::Sender<Result<String>>,
    },
    QueryFocused {
        reply: oneshot::Sender<Result<Option<UiNode>>>,
    },
    QueryControls {
        hwnd: isize,
        roles: Vec<String>,
        name_hint: Option<String>,
        limit: usize,
        reply: oneshot::Sender<Result<Vec<UiNode>>>,
    },
    QueryRegion {
        hwnd: isize,
        region: Rect,
        limit: usize,
        reply: oneshot::Sender<Result<Vec<UiNode>>>,
    },
    ExpandSubtree {
        element_id: String,
        limit: usize,
        reply: oneshot::Sender<Result<Vec<UiNode>>>,
    },
    SnapshotForeground {
        observe_only: bool,
        max_nodes: usize,
        reply: oneshot::Sender<Result<UiSnapshot>>,
    },
    SnapshotWindow {
        hwnd: isize,
        max_nodes: usize,
        reply: oneshot::Sender<Result<UiSnapshot>>,
    },
    ListWindows {
        reply: oneshot::Sender<Result<Vec<WindowInfo>>>,
    },
    ListBrowserTabs {
        hwnd: isize,
        reply: oneshot::Sender<Result<Vec<BrowserTab>>>,
    },
    ActivateBrowserTab {
        hwnd: isize,
        queries: Vec<String>,
        reply: oneshot::Sender<Result<Option<BrowserTab>>>,
    },
    Invoke {
        element_id: String,
        reply: oneshot::Sender<Result<UiaActionResult>>,
    },
    SetValue {
        element_id: String,
        value: String,
        reply: oneshot::Sender<Result<UiaActionResult>>,
    },
    Toggle {
        element_id: String,
        reply: oneshot::Sender<Result<UiaActionResult>>,
    },
    Select {
        element_id: String,
        reply: oneshot::Sender<Result<UiaActionResult>>,
    },
    Expand {
        element_id: String,
        expand: bool,
        reply: oneshot::Sender<Result<UiaActionResult>>,
    },
    Focus {
        element_id: String,
        reply: oneshot::Sender<Result<UiaActionResult>>,
    },
    Scroll {
        element_id: String,
        direction: String,
        reply: oneshot::Sender<Result<UiaActionResult>>,
    },
    VerifyTarget {
        element_id: String,
        expected_role: String,
        expected_name: String,
        expected_rect: Rect,
        reply: oneshot::Sender<Result<TargetVerification>>,
    },
    ForegroundWindow {
        reply: oneshot::Sender<Result<WindowInfo>>,
    },
}

/// Thread-safe handle to a dedicated accessibility worker (UI Automation or the macOS Accessibility API).
#[derive(Clone)]
pub struct UiaEngine {
    tx: mpsc::Sender<UiaCommand>,
}

impl UiaEngine {
    pub fn start() -> Result<Self> {
        let (tx, rx) = mpsc::channel::<UiaCommand>();
        let (ready_tx, ready_rx) = mpsc::channel::<Result<()>>();

        std::thread::Builder::new()
            .name("buadive-uia-worker".into())
            .spawn(move || {
                let mut backend = match Backend::new() {
                    Ok(backend) => {
                        let _ = ready_tx.send(Ok(()));
                        backend
                    }
                    Err(e) => {
                        let _ = ready_tx.send(Err(e));
                        return;
                    }
                };
                while let Ok(cmd) = rx.recv() {
                    match cmd {
                        UiaCommand::ReadTextRows { element_id, reply } => {
                            let _ = reply.send(backend.read_text_rows(&element_id));
                        }
                        UiaCommand::ReadPage { hwnd, max_chars, reply } => {
                            let _ = reply.send(backend.read_page(hwnd, max_chars));
                        }
                        UiaCommand::QueryFocused { reply } => {
                            let _ = reply.send(backend.query_focused());
                        }
                        UiaCommand::QueryControls { hwnd, roles, name_hint, limit, reply } => {
                            let _ = reply.send(backend.query_controls(hwnd, &roles, name_hint.as_deref(), limit));
                        }
                        UiaCommand::QueryRegion { hwnd, region, limit, reply } => {
                            let _ = reply.send(backend.query_region(hwnd, region, limit));
                        }
                        UiaCommand::ExpandSubtree { element_id, limit, reply } => {
                            let _ = reply.send(backend.expand_subtree(&element_id, limit));
                        }
                        UiaCommand::SnapshotForeground { observe_only, max_nodes, reply } => {
                            let captured_at = std::time::Instant::now();
                            let snapshot = backend.snapshot(None, max_nodes, observe_only).map(|mut snapshot| {
                                snapshot.captured_at = Some(captured_at);
                                snapshot
                            });
                            let _ = reply.send(snapshot);
                        }
                        UiaCommand::SnapshotWindow { hwnd, max_nodes, reply } => {
                            let captured_at = std::time::Instant::now();
                            let snapshot = backend.snapshot(Some(hwnd), max_nodes, false).map(|mut snapshot| {
                                snapshot.captured_at = Some(captured_at);
                                snapshot
                            });
                            let _ = reply.send(snapshot);
                        }
                        UiaCommand::ListWindows { reply } => {
                            let _ = reply.send(Ok(enumerate_visible_windows()));
                        }
                        UiaCommand::ListBrowserTabs { hwnd, reply } => {
                            let _ = reply.send(backend.list_browser_tabs(hwnd));
                        }
                        UiaCommand::ActivateBrowserTab { hwnd, queries, reply } => {
                            let _ = reply.send(backend.activate_browser_tab(hwnd, &queries));
                        }
                        UiaCommand::Invoke { element_id, reply } => {
                            let _ = reply.send(backend.invoke(&element_id));
                        }
                        UiaCommand::SetValue { element_id, value, reply } => {
                            let _ = reply.send(backend.set_value(&element_id, &value));
                        }
                        UiaCommand::Toggle { element_id, reply } => {
                            let _ = reply.send(backend.toggle(&element_id));
                        }
                        UiaCommand::Select { element_id, reply } => {
                            let _ = reply.send(backend.select(&element_id));
                        }
                        UiaCommand::Expand { element_id, expand, reply } => {
                            let _ = reply.send(backend.expand(&element_id, expand));
                        }
                        UiaCommand::Focus { element_id, reply } => {
                            let _ = reply.send(backend.focus(&element_id));
                        }
                        UiaCommand::Scroll { element_id, direction, reply } => {
                            let _ = reply.send(backend.scroll(&element_id, &direction));
                        }
                        UiaCommand::VerifyTarget {
                            element_id,
                            expected_role,
                            expected_name,
                            expected_rect,
                            reply,
                        } => {
                            let _ = reply.send(backend.verify_target(
                                &element_id,
                                &expected_role,
                                &expected_name,
                                expected_rect,
                            ));
                        }
                        UiaCommand::ForegroundWindow { reply } => {
                            let _ = reply.send(backend.foreground_window_info());
                        }
                    }
                }
            })?;

        ready_rx
            .recv()
            .map_err(|_| anyhow!("UIA worker failed during startup"))??;

        Ok(Self { tx })
    }

    async fn await_reply<T>(
        rx: oneshot::Receiver<Result<T>>,
        op: &str,
        limit: Duration,
    ) -> Result<T> {
        match tokio::time::timeout(limit, rx).await {
            Ok(Ok(res)) => res,
            Ok(Err(_)) => Err(anyhow!("UIA {op} cancelled")),
            Err(_) => Err(anyhow!("UIA {op} timed out after {}ms", limit.as_millis())),
        }
    }

    /// Read short text rows including scrolled history without exposing offscreen click targets.
    pub async fn read_text_rows(&self, element_id: String) -> Result<Vec<String>> {
        let (reply, rx) = oneshot::channel();
        self.tx.send(UiaCommand::ReadTextRows { element_id, reply })
            .map_err(|_| anyhow!("UIA worker disconnected"))?;
        Self::await_reply(rx, "read_text_rows", Duration::from_millis(2500)).await
    }

    /// The whole text of window `hwnd` (`0` = foreground), including what is scrolled out of view.
    pub async fn read_page(&self, hwnd: isize, max_chars: usize) -> Result<String> {
        let (reply, rx) = oneshot::channel();
        self.tx.send(UiaCommand::ReadPage { hwnd, max_chars, reply })
            .map_err(|_| anyhow!("UIA worker disconnected"))?;
        Self::await_reply(rx, "read_page", Duration::from_millis(4000)).await
    }

    /// Instant O(1) query for the currently keyboard-focused control across Windows.
    pub async fn query_focused(&self) -> Result<Option<UiNode>> {
        let (reply, rx) = oneshot::channel();
        self.tx
            .send(UiaCommand::QueryFocused { reply })
            .map_err(|_| anyhow!("UIA worker disconnected"))?;
        Self::await_reply(rx, "query_focused", Duration::from_millis(1200)).await
    }

    /// Targeted native C++ UIA role query (e.g. `["edit", "combo", "btn"]` + optional name hint).
    /// Finds message composers, dialogs, and primary buttons even when a huge list sidebar
    /// exceeds the default snapshot budget.
    pub async fn query_controls(
        &self,
        hwnd: isize,
        roles: Vec<String>,
        name_hint: Option<String>,
        limit: usize,
    ) -> Result<Vec<UiNode>> {
        let (reply, rx) = oneshot::channel();
        self.tx
            .send(UiaCommand::QueryControls {
                hwnd,
                roles,
                name_hint,
                limit,
                reply,
            })
            .map_err(|_| anyhow!("UIA worker disconnected"))?;
        Self::await_reply(rx, "query_controls", Duration::from_millis(2500)).await
    }

    /// Spatial UIA query returning visible controls intersecting `region`, sorted smallest-area
    /// first so Dive Lens resolves the exact button/control under a user's circle or point.
    pub async fn query_region(
        &self,
        hwnd: isize,
        region: Rect,
        limit: usize,
    ) -> Result<Vec<UiNode>> {
        let (reply, rx) = oneshot::channel();
        self.tx
            .send(UiaCommand::QueryRegion {
                hwnd,
                region,
                limit,
                reply,
            })
            .map_err(|_| anyhow!("UIA worker disconnected"))?;
        Self::await_reply(rx, "query_region", Duration::from_millis(2500)).await
    }

    /// Expands direct/descendant controls under an ambiguous element before falling back to a screenshot.
    pub async fn expand_subtree(&self, element_id: &str, limit: usize) -> Result<Vec<UiNode>> {
        let (reply, rx) = oneshot::channel();
        self.tx
            .send(UiaCommand::ExpandSubtree {
                element_id: element_id.to_string(),
                limit,
                reply,
            })
            .map_err(|_| anyhow!("UIA worker disconnected"))?;
        Self::await_reply(rx, "expand_subtree", Duration::from_millis(2000)).await
    }

    pub async fn snapshot_foreground(&self, max_nodes: usize) -> Result<UiSnapshot> {
        self.capture_foreground(max_nodes, false).await
    }

    /// Read-only foreground snapshot for background observation rings (never overwrites live `eN` element bindings).
    pub async fn observe_foreground(&self, max_nodes: usize) -> Result<UiSnapshot> {
        self.capture_foreground(max_nodes, true).await
    }

    // Watcher snapshots must never replace the agent's ID -> element bindings.
    pub(crate) async fn capture_foreground(&self, max_nodes: usize, observe_only: bool) -> Result<UiSnapshot> {
        let (tx, rx) = oneshot::channel();
        self.tx
            .send(UiaCommand::SnapshotForeground {
                observe_only,
                max_nodes,
                reply: tx,
            })
            .map_err(|_| anyhow!("UIA worker disconnected"))?;
        Self::await_reply(rx, "snapshot_foreground", Duration::from_millis(4500)).await
    }

    pub async fn snapshot_window(&self, hwnd: isize, max_nodes: usize) -> Result<UiSnapshot> {
        let (tx, rx) = oneshot::channel();
        self.tx
            .send(UiaCommand::SnapshotWindow {
                hwnd,
                max_nodes,
                reply: tx,
            })
            .map_err(|_| anyhow!("UIA worker disconnected"))?;
        Self::await_reply(rx, "snapshot_window", Duration::from_millis(4500)).await
    }

    pub async fn list_windows(&self) -> Result<Vec<WindowInfo>> {
        let (tx, rx) = oneshot::channel();
        self.tx
            .send(UiaCommand::ListWindows { reply: tx })
            .map_err(|_| anyhow!("UIA worker disconnected"))?;
        Self::await_reply(rx, "list_windows", Duration::from_millis(3000)).await
    }

    pub async fn list_browser_tabs(&self, hwnd: isize) -> Result<Vec<BrowserTab>> {
        let (tx, rx) = oneshot::channel();
        self.tx
            .send(UiaCommand::ListBrowserTabs { hwnd, reply: tx })
            .map_err(|_| anyhow!("UIA worker disconnected"))?;
        Self::await_reply(rx, "list_browser_tabs", Duration::from_millis(2500)).await
    }

    pub async fn activate_browser_tab(
        &self,
        hwnd: isize,
        queries: Vec<String>,
    ) -> Result<Option<BrowserTab>> {
        let (tx, rx) = oneshot::channel();
        self.tx
            .send(UiaCommand::ActivateBrowserTab {
                hwnd,
                queries,
                reply: tx,
            })
            .map_err(|_| anyhow!("UIA worker disconnected"))?;
        Self::await_reply(rx, "activate_browser_tab", Duration::from_millis(2500)).await
    }

    pub async fn invoke(&self, element_id: &str) -> Result<UiaActionResult> {
        let (tx, rx) = oneshot::channel();
        self.tx
            .send(UiaCommand::Invoke {
                element_id: element_id.to_string(),
                reply: tx,
            })
            .map_err(|_| anyhow!("UIA worker disconnected"))?;
        Self::await_reply(rx, "invoke", Duration::from_millis(2500)).await
    }

    pub async fn set_value(&self, element_id: &str, value: &str) -> Result<UiaActionResult> {
        let (tx, rx) = oneshot::channel();
        self.tx
            .send(UiaCommand::SetValue {
                element_id: element_id.to_string(),
                value: value.to_string(),
                reply: tx,
            })
            .map_err(|_| anyhow!("UIA worker disconnected"))?;
        Self::await_reply(rx, "set_value", Duration::from_millis(2500)).await
    }

    pub async fn toggle(&self, element_id: &str) -> Result<UiaActionResult> {
        let (tx, rx) = oneshot::channel();
        self.tx
            .send(UiaCommand::Toggle {
                element_id: element_id.to_string(),
                reply: tx,
            })
            .map_err(|_| anyhow!("UIA worker disconnected"))?;
        Self::await_reply(rx, "toggle", Duration::from_millis(2500)).await
    }

    pub async fn select(&self, element_id: &str) -> Result<UiaActionResult> {
        let (tx, rx) = oneshot::channel();
        self.tx
            .send(UiaCommand::Select {
                element_id: element_id.to_string(),
                reply: tx,
            })
            .map_err(|_| anyhow!("UIA worker disconnected"))?;
        Self::await_reply(rx, "select", Duration::from_millis(2500)).await
    }

    pub async fn expand(&self, element_id: &str, expand: bool) -> Result<UiaActionResult> {
        let (tx, rx) = oneshot::channel();
        self.tx
            .send(UiaCommand::Expand {
                element_id: element_id.to_string(),
                expand,
                reply: tx,
            })
            .map_err(|_| anyhow!("UIA worker disconnected"))?;
        Self::await_reply(rx, "expand", Duration::from_millis(2500)).await
    }

    pub async fn focus(&self, element_id: &str) -> Result<UiaActionResult> {
        let (tx, rx) = oneshot::channel();
        self.tx
            .send(UiaCommand::Focus {
                element_id: element_id.to_string(),
                reply: tx,
            })
            .map_err(|_| anyhow!("UIA worker disconnected"))?;
        Self::await_reply(rx, "focus", Duration::from_millis(2500)).await
    }

    pub async fn scroll(&self, element_id: &str, direction: &str) -> Result<UiaActionResult> {
        let (tx, rx) = oneshot::channel();
        self.tx
            .send(UiaCommand::Scroll {
                element_id: element_id.to_string(),
                direction: direction.to_string(),
                reply: tx,
            })
            .map_err(|_| anyhow!("UIA worker disconnected"))?;
        Self::await_reply(rx, "scroll", Duration::from_millis(2500)).await
    }

    /// Re-reads the live accessibility properties of `element_id` immediately before clicking so
    /// moving lists, role swaps, or morphed destructive labels abort with `StaleTarget`.
    pub async fn verify_target(
        &self,
        element_id: &str,
        expected_role: &str,
        expected_name: &str,
        expected_rect: Rect,
    ) -> Result<TargetVerification> {
        let (reply, rx) = oneshot::channel();
        self.tx
            .send(UiaCommand::VerifyTarget {
                element_id: element_id.to_string(),
                expected_role: expected_role.to_string(),
                expected_name: expected_name.to_string(),
                expected_rect,
                reply,
            })
            .map_err(|_| anyhow!("UIA worker disconnected"))?;
        Self::await_reply(rx, "verify_target", Duration::from_millis(1200)).await
    }

    /// Lightweight `<1ms` foreground window identity check (for privacy exclusions & focus guards).
    pub async fn foreground_window_info(&self) -> Result<WindowInfo> {
        let (reply, rx) = oneshot::channel();
        self.tx
            .send(UiaCommand::ForegroundWindow { reply })
            .map_err(|_| anyhow!("UIA worker disconnected"))?;
        Self::await_reply(rx, "foreground_window_info", Duration::from_millis(1000)).await
    }
}

/// Shares the node budget fairly, so long sidebars never crowd out the controls that matter.
struct NodeFilter {
    max_list_items: usize,
    general_cap: usize,
    control_cap: usize,
    item_count: usize,
    repeated_btn_names: HashMap<String, usize>,
    repeated_text_names: HashMap<(String, (i32, i32)), usize>,
}

impl NodeFilter {
    fn new(max_nodes: usize) -> Self {
        let reserve_for_compose = (max_nodes / 6).clamp(10, 16);
        let reserve_for_controls = (max_nodes / 5).min(20);
        Self {
            max_list_items: (max_nodes / 4).max(16),
            general_cap: max_nodes.saturating_sub(reserve_for_controls + reserve_for_compose),
            control_cap: max_nodes.saturating_sub(reserve_for_compose),
            item_count: 0,
            repeated_btn_names: HashMap::new(),
            repeated_text_names: HashMap::new(),
        }
    }

    fn admit(&mut self, node: &UiNode, nodes: &[UiNode]) -> bool {
        let is_doc_or_dl = is_document_or_download_node(node);
        let is_compose_or_primary = node.has_focus
            || is_doc_or_dl
            || matches!(node.role.as_str(), "edit" | "combo" | "doc")
            || (node.role == "btn" && is_primary_action_name(&node.name));
        let is_high_priority = is_compose_or_primary
            || matches!(
                node.role.as_str(),
                "btn" | "link" | "tab" | "menu" | "chk" | "rad" | "slider"
            );

        // Reserve the final slots for focused/compose/download/primary controls so browser
        // chrome NEVER crowds out downloadable document links, Download buttons, or composers!
        if nodes.len() >= self.control_cap && !is_compose_or_primary {
            return false;
        }
        if nodes.len() >= self.general_cap && !is_high_priority {
            return false;
        }

        // Drop completely unnamed non-focused chrome buttons (e.g. YouTube `btn ""`) unless
        // they carry an automation_id or value!
        if node.role == "btn"
            && !node.has_focus
            && node.name.is_empty()
            && node.automation_id.is_empty()
            && node.value.is_none()
        {
            return false;
        }

        // Deduplicate co-located duplicate web links/buttons/tabs at the exact same pixel
        // (e.g. YouTube renders every sidebar link twice at the identical `(x, y)`!).
        if matches!(node.role.as_str(), "link" | "btn" | "tab" | "menu")
            && !node.has_focus
            && !node.name.is_empty()
        {
            let (cx, cy) = node.rect.center();
            let is_colocated_dup = nodes.iter().rev().take(8).any(|prev| {
                prev.role == node.role
                    && prev.name == node.name
                    && (prev.rect.center().0 - cx).abs() <= 8
                    && (prev.rect.center().1 - cy).abs() <= 8
            });
            if is_colocated_dup {
                return false;
            }
        }

        // Cap repetitive identical chrome noise buttons ("Snooze thread" x 7, "Action menu" x 8),
        // while NEVER truncating legitimate multi-row Download / Save / Export / Open buttons!
        if node.role == "btn" && !node.has_focus && !node.name.is_empty() {
            let max_repeat = if is_primary_action_name(&node.name) || is_doc_or_dl {
                12
            } else {
                2
            };
            let count = self.repeated_btn_names.entry(node.name.clone()).or_insert(0);
            *count += 1;
            if *count > max_repeat {
                return false;
            }
        }

        // Cap repetitive list/grid `item` rows so sidebars leave room for the active conversation/page
        if node.role == "item" && !node.has_focus {
            if node.name.is_empty() || self.item_count >= self.max_list_items {
                return false;
            }
            // Deduplicate WhatsApp/Web stacked duplicate items sharing the same name within 28px
            let (cx, cy) = node.rect.center();
            let is_dup_item = nodes.iter().rev().take(6).any(|prev| {
                let (px, py) = prev.center();
                prev.role == "item"
                    && (prev.name == node.name || prev.name.starts_with(&node.name))
                    && (cx - px).abs() < 80
                    && (cy - py).abs() < 32
            });
            if is_dup_item {
                return false;
            }
            self.item_count += 1;
        }

        // Cap repetitive identical static `text` nodes (e.g. Chess.com's 45 stacked SVG
        // "1.00" nodes at the same coordinate) so they never starve the UIA node budget!
        if node.role == "text" && !node.name.is_empty() && !node.has_focus {
            let count = self.repeated_text_names.entry((node.name.clone(), node.rect.center())).or_insert(0);
            *count += 1;
            if *count > 2 {
                return false;
            }
            if let Some(prev) = nodes.last() {
                if prev.is_interactive() && prev.name == node.name {
                    return false;
                }
            }
        }
        true
    }
}

/// Prunes unnamed wrappers that would only cost the model tokens.
fn is_worth_showing(node: &UiNode) -> bool {
    let UiNode { name, value, actions, has_focus, rect, automation_id, .. } = node;
    let (role, has_focus) = (node.role.as_str(), *has_focus);
    // Aggressively prune noisy React/Chromium wrapper divs (`group "" [inv]`, `pane ""`, etc.)
    // that have no human-readable name/value — even if they advertise InvokePattern!
    let is_container = matches!(role, "pane" | "group" | "win" | "toolbar" | "custom");
    if is_container && name.is_empty() && value.is_none() && !has_focus {
        return false;
    }
    if is_container && actions.is_empty() && value.is_none() && !has_focus && name.len() < 4 {
        return false;
    }
    if role == "link" && name.is_empty() && !has_focus {
        return false;
    }
    if role == "text" && name.is_empty() && value.is_none() {
        return false;
    }
    // Keep large unnamed canvas/board `img` containers (e.g. Chess.com 8x8 board `arrows` SVG)
    // so dynamic grid/canvas calculators can read their exact screen bounding box!
    if role == "img"
        && name.is_empty()
        && actions.is_empty()
        && (rect.width() < 260 || rect.height() < 260)
    {
        return false;
    }
    if name.is_empty() && automation_id.is_empty() && value.is_none() && actions.is_empty() {
        return false;
    }
    true
}

fn is_primary_action_name(name: &str) -> bool {
    let low = name.trim().to_ascii_lowercase();
    if low.is_empty() {
        return false;
    }
    [
        "send", "submit", "post", "reply", "comment", "compose", "search", "message", "save",
        "apply", "confirm", "continue", "play", "pause", "like", "share", "new ",
        "download", "export", "open", "view", "attachment", "file",
    ]
    .iter()
    .any(|kw| low.contains(kw))
}

/// Identifies visible links, buttons, or list items representing downloadable files or documents
/// so heavy browser chrome never crowds them out of the accessibility snapshot.
pub(crate) fn is_document_or_download_node(node: &UiNode) -> bool {
    if !matches!(node.role.as_str(), "link" | "btn" | "item" | "menu") {
        return false;
    }
    let name_low = node.name.trim().to_ascii_lowercase();
    let val_low = node
        .value
        .as_deref()
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    if name_low.is_empty() && val_low.is_empty() {
        return false;
    }
    const EXTS: &[&str] = &[
        ".pdf", ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt", ".csv", ".zip", ".tar", ".gz",
        ".7z", ".rar", ".txt", ".rtf", ".odt", ".epub",
    ];
    if EXTS
        .iter()
        .any(|ext| name_low.contains(ext) || val_low.contains(ext))
    {
        return true;
    }
    const DOC_KEYWORDS: &[&str] = &[
        "download", "export", "attachment", "document", "report", "invoice", "syllabus", "slides",
        "worksheet", "handbook", "manual", "paper", "chapter",
    ];
    DOC_KEYWORDS.iter().any(|kw| name_low.contains(kw))
}

fn rect_intersects_viewport(rect: &Rect, win: &Rect) -> bool {
    if win.is_empty() {
        return true;
    }
    let margin = 24;
    rect.right >= win.left - margin
        && rect.left <= win.right + margin
        && rect.bottom >= win.top - margin
        && rect.top <= win.bottom + margin
}

/// Returns true for OpenGL/Vulkan/DirectX 3D viewport apps that do not expose a UIA tree
/// and would otherwise block `FindAllBuildCache` for seconds during rendering.
pub fn is_zero_uia_gpu_process(process_name: &str) -> bool {
    let p = process_name.trim().to_ascii_lowercase();
    let names = if cfg!(windows) {
        ["blender.exe", "unity.exe", "godot", "unrealeditor"]
    } else {
        ["blender", "unity", "godot", "unrealeditor"]
    };
    names
        .iter()
        .any(|k| p.contains(k))
}

/// Returns true for desktop web browsers whose open tabs can be enumerated and switched via UIA.
pub fn is_browser_process(process_name: &str) -> bool {
    let p = process_name.trim().to_ascii_lowercase();
    if p.is_empty() || p.contains("webview") {
        return false;
    }
    if cfg!(target_os = "macos") {
        // Names are whole app names here, so match exactly: "Obsidian" contains "dia".
        return [
            "dia", "google chrome", "google chrome canary", "chromium", "microsoft edge", "arc",
            "brave browser", "firefox", "opera", "vivaldi", "zen", "safari", "orion",
            "yandex", "Яндекс Браузер",
        ]
        .contains(&p.as_str());
    }
    if cfg!(target_os = "linux") {
        return matches!(p.trim_end_matches(".exe"),
            "dia" | "chrome" | "google chrome" | "google-chrome" | "google-chrome-stable"
            | "com.google.chrome" | "chromium" | "chromium-browser" | "org.chromium.chromium"
            | "msedge" | "microsoft-edge" | "microsoft-edge-stable" | "arc"
            | "brave" | "brave-browser" | "brave-browser-stable" | "com.brave.browser"
            | "firefox" | "firefox-bin" | "firefox-esr" | "org.mozilla.firefox"
            | "opera" | "vivaldi" | "vivaldi-bin" | "vivaldi-stable"
            | "zen" | "zen-bin" | "zen-browser" | "app.zen_browser.zen");
    }
    ["dia", "chrome", "msedge", "arc", "brave", "firefox", "opera", "vivaldi", "zen"]
        .iter()
        .any(|k| p.contains(k))
}

#[cfg(all(test, target_os = "macos"))]
#[test]
fn mac_browser_app_names() {
    for name in ["Yandex", "Яндекс Браузер", "Google Chrome", "Safari"] {
        assert!(is_browser_process(name), "{name}");
    }
    for name in ["Yandex Disk", "Obsidian"] {
        assert!(!is_browser_process(name), "{name}");
    }
}

#[cfg(all(test, target_os = "linux"))]
#[test]
fn desktop_browser_executable_and_app_ids() {
    for name in ["chromium-browser", "org.chromium.Chromium", "Zen", "app.zen_browser.zen", "google-chrome"] {
        assert!(is_browser_process(name), "{name}");
    }
    for name in ["Obsidian", "Archive Manager", "Chromium WebView", "frozen"] {
        assert!(!is_browser_process(name), "{name}");
    }
}

pub fn score_browser_tab_match(tab_title: &str, queries: &[String]) -> usize {
    let title_low = tab_title.trim().to_ascii_lowercase();
    if title_low.is_empty() {
        return 0;
    }
    let mut best = 0usize;
    for raw_q in queries {
        let q = raw_q.trim().to_ascii_lowercase();
        if q.len() < 2 {
            continue;
        }
        let score = if title_low == q {
            100
        } else if title_low.starts_with(&q) || title_low.ends_with(&q) {
            88
        } else if title_low.contains(&q) {
            74
        } else {
            let words: Vec<&str> = q
                .split(|c: char| !c.is_alphanumeric())
                .filter(|w| w.len() >= 2)
                .collect();
            if !words.is_empty() && words.iter().all(|w| title_low.contains(w)) {
                60
            } else {
                0
            }
        };
        if score > best {
            best = score;
        }
    }
    best
}

pub fn is_self_process(process_name: &str) -> bool {
    matches!(process_name.trim().to_ascii_lowercase().as_str(), "buadive.exe" | "buadive" | "bua dive")
}

/// Returns true for any window belonging to BUA Dive itself (`buadive.exe`, companion window,
/// Dynamic Notch, ghost cursor, or annotation overlay) so the agent NEVER targets or focuses itself.
pub fn is_self_window(info: &WindowInfo) -> bool {
    if is_self_process(&info.process_name) {
        return true;
    }
    let title_low = info.title.trim().to_ascii_lowercase();
    matches!(
        title_low.as_str(),
        "bua dive"
            | "buadive"
            | "buadive cursor"
            | "buadive dynamic notch"
            | "buadive annotations"
            | "buadive screen annotations"
            | "buadive dive lens"
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn document_links_and_multiple_download_buttons_are_never_dropped_by_budget_rules() {
        let make_node = |role: &str, name: &str, val: Option<&str>| UiNode {
            id: "e1".into(),
            role: role.into(),
            name: name.into(),
            value: val.map(|s| s.to_string()),
            is_enabled: true,
            ..Default::default()
        };

        assert!(is_primary_action_name("Download"));
        assert!(is_primary_action_name("Download PDF"));
        assert!(is_primary_action_name("Export as DOCX"));
        assert!(is_document_or_download_node(&make_node(
            "link",
            "Q4 Financial Report.pdf",
            Some("https://example.com/files/q4-report.pdf"),
        )));
        assert!(is_document_or_download_node(&make_node(
            "link",
            "Lecture 3 Notes",
            Some("https://portal.edu/dl/lecture3.docx"),
        )));
        assert!(is_document_or_download_node(&make_node("btn", "Download", None)));
        assert!(!is_document_or_download_node(&make_node("btn", "Snooze thread", None)));
    }

    #[test]
    fn node_filter_preserves_tabs_and_menus_past_general_cap() {
        let mut filter = NodeFilter::new(90);
        let mut nodes: Vec<UiNode> = (0..58)
            .map(|i| UiNode {
                id: format!("e{}", i + 1),
                role: "text".into(),
                name: format!("Label {i}"),
                is_enabled: true,
                rect: Rect { left: 10, top: (i as i32) * 20, right: 120, bottom: (i as i32) * 20 + 18 },
                ..Default::default()
            })
            .collect();
        let popular_tab = UiNode {
            id: "e59".into(),
            role: "tab".into(),
            name: "Popular".into(),
            is_enabled: true,
            rect: Rect { left: 200, top: 200, right: 280, bottom: 230 },
            ..Default::default()
        };
        assert!(filter.admit(&popular_tab, &nodes), "tab 'Popular' must survive past general_cap!");
        nodes.push(popular_tab);
        let menu_item = UiNode {
            id: "e60".into(),
            role: "menu".into(),
            name: "Sort".into(),
            is_enabled: true,
            rect: Rect { left: 300, top: 200, right: 360, bottom: 230 },
            ..Default::default()
        };
        assert!(filter.admit(&menu_item, &nodes), "menu item must survive past general_cap!");
    }
}

#[cfg(target_os = "linux")]
pub(crate) use platform::SCRIPT;
#[cfg(target_os = "linux")]
pub use platform::{desktop_action, foreground_window, manage_window, window_at, window_info};

use super::*;
use crate::types::verify_live_target;
use buadive_core::linux::Worker;
use serde_json::json;

static WINDOWS: Worker = Worker::new(SCRIPT, 3);

/// Merged window inventory: accessibility windows from AT-SPI plus EWMH-managed
/// X11 windows of apps that never register on the accessibility bus (e.g. Firefox).
pub fn enumerate_visible_windows() -> Vec<WindowInfo> {
    let mut windows: Vec<WindowInfo> = WINDOWS.call(json!(["windows"])).unwrap_or_default();
    let x11_windows = super::x11::list_windows();
    let active = x11_windows
        .iter()
        .find(|window| window.info.is_foreground)
        .map(|window| (window.pid, &window.info));
    for window in &x11_windows {
        let exposed_by_atspi = window.pid.is_some_and(|pid| {
            windows
                .iter()
                .any(|existing| (existing.hwnd >> 16) as u32 == pid)
        });
        if exposed_by_atspi {
            continue;
        }
        windows.push(window.info.clone());
    }
    // `_NET_ACTIVE_WINDOW` is authoritative: AT-SPI active flags can be stale and
    // more than one AT-SPI window can claim to be active at once.
    if let Some((pid, active)) = active {
        let index = match_active_window(&windows, pid, active).unwrap_or_else(|| {
            windows.push(active.clone());
            windows.len() - 1
        });
        for (position, window) in windows.iter_mut().enumerate() {
            window.is_foreground = position == index;
        }
    }
    windows
}

/// Finds the derived window list entry that corresponds to the EWMH active
/// window, matching an X11 window id directly or its AT-SPI twin by owner,
/// title, or geometry.
fn match_active_window(windows: &[WindowInfo], pid: Option<u32>, active: &WindowInfo) -> Option<usize> {
    if let Some(index) = windows.iter().position(|window| window.hwnd == active.hwnd) {
        return Some(index);
    }
    let pid = pid?;
    let app_windows = |windows: &[WindowInfo]| -> Vec<usize> {
        windows
            .iter()
            .enumerate()
            .filter(|(_, window)| (window.hwnd >> 16) as u32 == pid)
            .map(|(index, _)| index)
            .collect()
    };
    let candidates = app_windows(windows);
    let title = active.title.trim().to_ascii_lowercase();
    if !title.is_empty() {
        if let Some(&index) = candidates.iter().find(|&&index| {
            let other = windows[index].title.trim().to_ascii_lowercase();
            !other.is_empty() && (other == title || other.contains(&title) || title.contains(&other))
        }) {
            return Some(index);
        }
    }
    if let Some(&index) = candidates.iter().find(|&&index| {
        let (candidate, reference) = (windows[index].rect, active.rect);
        (candidate.left - reference.left).abs() <= 4
            && (candidate.top - reference.top).abs() <= 4
            && (candidate.right - reference.right).abs() <= 4
            && (candidate.bottom - reference.bottom).abs() <= 4
    }) {
        return Some(index);
    }
    match candidates.as_slice() {
        [only] => Some(*only),
        _ => None,
    }
}

// On X11 only the active client's windows can match its accessibility twin.
// Keep the full compositor merge for Wayland and the full scan for uncertain focus.
fn x11_foreground() -> Option<WindowInfo> {
    if [
        "WAYLAND_DISPLAY",
        "HYPRLAND_INSTANCE_SIGNATURE",
        "NIRI_SOCKET",
    ]
    .iter()
    .any(|key| std::env::var_os(key).is_some())
    {
        return None;
    }
    let before = super::x11::active_window()?;
    let pid = before.pid?;
    let windows: Vec<WindowInfo> = WINDOWS.call(json!(["windows", pid])).ok()?;
    let after = super::x11::active_window()?;
    resolve_foreground(before.info.hwnd, pid, &windows, after)
}

fn resolve_foreground(
    xid: isize,
    pid: u32,
    windows: &[WindowInfo],
    after: super::x11::X11Window,
) -> Option<WindowInfo> {
    // Focus can change while AT-SPI is answering, even within one process.
    if after.pid != Some(pid) || after.info.hwnd != xid {
        return None;
    }
    let Some(index) = match_active_window(windows, Some(pid), &after.info) else {
        return Some(after.info);
    };
    let mut foreground = windows[index].clone();
    // A failed AT-SPI extent query must not expand a window capture to the screen.
    if foreground.rect.is_empty() {
        foreground.rect = after.info.rect;
    }
    foreground.is_foreground = true;
    Some(foreground)
}

pub fn foreground_window() -> Option<WindowInfo> {
    if let Some(window) = x11_foreground() {
        return Some(window);
    }
    enumerate_visible_windows()
        .into_iter()
        .find(|w| w.is_foreground)
}
pub fn window_info(id: isize) -> Option<WindowInfo> {
    enumerate_visible_windows()
        .into_iter()
        .find(|w| w.hwnd == id)
}
pub fn window_at(x: i32, y: i32) -> Option<(isize, i32)> {
    enumerate_visible_windows()
        .into_iter()
        .filter(|w| !w.is_minimized && w.rect.contains_point(x, y))
        .max_by_key(|w| w.is_foreground)
        .map(|w| (w.hwnd, (w.hwnd >> 16) as i32))
}
pub fn manage_window(hwnd: isize, action: &str) -> Result<Option<String>> {
    match WINDOWS.call(json!(["manage", hwnd, action])) {
        Ok(keys) => Ok(keys),
        Err(atspi_error) => {
            // AT-SPI windows need `wmctrl` on X11, and EWMH-only windows are not
            // in the accessibility tree at all. Drive them directly instead.
            let title = window_info(hwnd).map(|window| window.title);
            super::x11::manage_window(hwnd, title.as_deref(), action)
                .map_err(|x11_error| anyhow!("{atspi_error}; X11 fallback: {x11_error:#}"))?;
            Ok(None)
        }
    }
}

// Each engine owns its element cache. Watchers use scratch snapshots.
pub(super) struct Backend(Worker);
impl Backend {
    pub fn new() -> Result<Self> {
        Ok(Self(Worker::new(SCRIPT, 4)))
    }
    pub fn snapshot(&self, hwnd: Option<isize>, limit: usize, observe: bool) -> Result<UiSnapshot> {
        let start = std::time::Instant::now();
        let open_windows = enumerate_visible_windows();
        let target = hwnd.or_else(|| {
            open_windows
                .iter()
                .find(|w| w.is_foreground)
                .map(|w| w.hwnd)
        });
        // The AT-SPI worker only knows accessible windows; EWMH-only handles come
        // back with no nodes while their window info still comes from the merge.
        let (_, mut nodes): (Vec<WindowInfo>, Vec<UiNode>) =
            self.0.call(json!(["snapshot", target, limit, observe]))?;
        let window = open_windows
            .iter()
            .find(|w| target.map_or(w.is_foreground, |h| w.hwnd == h))
            .cloned()
            .unwrap_or_default();
        if window.hwnd == 0 || is_self_window(&window) {
            nodes.clear();
        }
        let browser_tabs = if is_browser_process(&window.process_name) {
            tabs(&window, &nodes)
        } else {
            vec![]
        };
        Ok(UiSnapshot {
            window,
            open_windows,
            browser_tabs,
            is_sparse: nodes.iter().filter(|n| n.is_interactive()).count() < 3,
            nodes,
            captured_ms: start.elapsed().as_millis() as u64,
            ..Default::default()
        })
    }
    pub fn foreground_window_info(&self) -> Result<WindowInfo> {
        Ok(foreground_window().unwrap_or_default())
    }
    pub fn query_focused(&self) -> Result<Option<UiNode>> {
        let nodes: Vec<UiNode> = self.0.call(json!(["nodes", 0, 1, "focus", null]))?;
        Ok(nodes.into_iter().next())
    }
    pub fn query_controls(
        &self,
        h: isize,
        roles: &[String],
        hint: Option<&str>,
        limit: usize,
    ) -> Result<Vec<UiNode>> {
        self.0
            .call(json!(["nodes", h, limit, "controls", [roles, hint]]))
    }
    pub fn query_region(&self, h: isize, r: Rect, limit: usize) -> Result<Vec<UiNode>> {
        let mut nodes: Vec<UiNode> = self.0.call(json!(["nodes", h, 1000, "region", r]))?;
        nodes.sort_by_key(|n| n.rect.area());
        nodes.truncate(limit);
        Ok(nodes)
    }
    pub fn expand_subtree(&self, id: &str, limit: usize) -> Result<Vec<UiNode>> {
        self.0.call(json!(["nodes", 0, limit, "subtree", id]))
    }
    pub fn read_text_rows(&self, id: &str) -> Result<Vec<String>> {
        self.0.call(json!(["rows", id]))
    }
    pub fn read_page(&self, _hwnd: isize, _max_chars: usize) -> Result<String> {
        Err(anyhow!("read_page is only available on Windows; scroll to read the page"))
    }
    fn tab_nodes(&self, h: isize) -> Result<Vec<(BrowserTab, String)>> {
        let w = window_info(h).ok_or_else(|| anyhow!("Window closed"))?;
        let nodes = self.query_controls(h, &["tab".into()], None, 100)?;
        Ok(tabs(&w, &nodes)
            .into_iter()
            .zip(nodes.into_iter().map(|n| n.id))
            .collect())
    }
    pub fn list_browser_tabs(&self, h: isize) -> Result<Vec<BrowserTab>> {
        Ok(self.tab_nodes(h)?.into_iter().map(|p| p.0).collect())
    }
    pub fn activate_browser_tab(&self, h: isize, q: &[String]) -> Result<Option<BrowserTab>> {
        let best = self
            .tab_nodes(h)?
            .into_iter()
            .filter_map(|(tab, id)| {
                let score = score_browser_tab_match(&tab.title, q);
                (score > 0).then_some((score, tab, id))
            })
            .max_by_key(|p| p.0);
        if let Some((_, tab, id)) = best {
            if !tab.is_selected {
                self.select(&id)?;
            }
            return Ok(Some(tab));
        }
        Ok(None)
    }
    fn act(&self, id: &str, action: &str, value: &str) -> Result<UiaActionResult> {
        let node: UiNode = self.0.call(json!(["act", id, action, value]))?;
        Ok(UiaActionResult {
            used_pattern: true,
            center: Some(node.center()),
            message: format!("AT-SPI {action} {id}"),
        })
    }
    pub fn invoke(&self, id: &str) -> Result<UiaActionResult> {
        self.act(id, "invoke", "")
    }
    pub fn toggle(&self, id: &str) -> Result<UiaActionResult> {
        self.act(id, "toggle", "")
    }
    pub fn select(&self, id: &str) -> Result<UiaActionResult> {
        self.act(id, "select", "")
    }
    pub fn focus(&self, id: &str) -> Result<UiaActionResult> {
        self.act(id, "focus", "")
    }
    pub fn expand(&self, id: &str, expand: bool) -> Result<UiaActionResult> {
        self.act(id, if expand { "expand" } else { "collapse" }, "")
    }
    pub fn scroll(&self, id: &str, d: &str) -> Result<UiaActionResult> {
        self.act(id, "scroll", d)
    }
    pub fn set_value(&self, id: &str, v: &str) -> Result<UiaActionResult> {
        self.act(id, "value", v)
    }
    pub fn verify_target(
        &self,
        id: &str,
        role: &str,
        name: &str,
        r: Rect,
    ) -> Result<TargetVerification> {
        let n: UiNode = self.0.call(json!(["live", id]))?;
        Ok(verify_live_target(
            role,
            name,
            r,
            &n.role,
            &n.name,
            n.rect,
            n.is_enabled,
            n.rect.is_empty(),
            n.is_protected,
        ))
    }
}
fn tabs(w: &WindowInfo, nodes: &[UiNode]) -> Vec<BrowserTab> {
    nodes
        .iter()
        .filter(|n| n.role == "tab")
        .map(|n| BrowserTab {
            hwnd: w.hwnd,
            title: n.name.clone(),
            process_name: w.process_name.clone(),
            is_selected: n.state.as_deref() == Some("selected"),
        })
        .collect()
}

pub(crate) const SCRIPT: &str = concat!(
    include_str!("navigation.py"),
    "\n",
    include_str!("atspi.py")
);
pub fn desktop_action(args: &serde_json::Value) -> Result<Option<String>> {
    // Compositor commands don't need to load PyGObject or wait behind a
    // window enumeration if a client is slow to answer AT-SPI requests.
    static DESKTOP: Worker = Worker::new(
        concat!(include_str!("navigation.py"), "\ndispatch = desktop_action"),
        4,
    );
    DESKTOP.call(json!([args]))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn foreground_requires_stable_x11_identity_and_preserves_accessibility_handle() {
        let rect = Rect {
            left: 10,
            top: 20,
            right: 600,
            bottom: 500,
        };
        let active = || crate::engine::x11::X11Window {
            pid: Some(42),
            info: WindowInfo {
                hwnd: 7,
                title: "Beta".into(),
                rect,
                is_foreground: true,
                ..Default::default()
            },
        };
        let windows = [(1, "Alpha"), (2, "Beta")].map(|(slot, title)| WindowInfo {
            hwnd: (42 << 16) | slot,
            title: title.into(),
            ..Default::default()
        });
        let current = resolve_foreground(7, 42, &windows, active()).unwrap();
        assert_eq!(current.hwnd, windows[1].hwnd);
        assert!(current.is_foreground);
        assert_eq!(current.rect, rect);
        assert_eq!(resolve_foreground(7, 42, &[], active()).unwrap().hwnd, 7);
        assert!(resolve_foreground(8, 42, &windows, active()).is_none());
        assert!(resolve_foreground(7, 43, &windows, active()).is_none());
    }
}

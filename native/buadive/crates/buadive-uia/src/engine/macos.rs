//! macOS Accessibility backend. Lives on the engine's worker thread.
//! `hwnd` is a CGWindowID and every coordinate is a global point with a top-left origin.
use super::{
    is_browser_process, is_worth_showing, is_zero_uia_gpu_process, rect_intersects_viewport,
    score_browser_tab_match, NodeFilter, UiaActionResult,
};
use crate::ax::{self, Element};
use crate::types::{
    verify_live_target, BrowserTab, Rect, TargetVerification, UiAction, UiLayer, UiNode,
    UiSnapshot, WindowInfo,
};
use anyhow::{anyhow, bail, Result};
use objc2_application_services::{AXError, AXUIElement};
use objc2_core_foundation::{
    CFArray, CFBoolean, CFDictionary, CFNumber, CFRetained, CFString, CFType,
};
use objc2_core_graphics::{CGWindowListCopyWindowInfo, CGWindowListOption};
use std::collections::{HashMap, HashSet};
use std::time::{Duration, Instant};

/// Leaves room under the engine's 4.5 second reply limit.
const WALK_BUDGET: Duration = Duration::from_millis(1800);
const MAX_VISITED: usize = 2400;

struct ScreenWindow {
    id: isize,
    pid: i32,
    layer: i32,
    owner: String,
    title: String,
    rect: Rect,
}

impl ScreenWindow {
    fn info(self, is_foreground: bool) -> WindowInfo {
        WindowInfo {
            hwnd: self.id,
            // Window titles need Screen Recording access. The app name is the best substitute.
            title: if self.title.is_empty() { self.owner.clone() } else { self.title },
            process_name: self.owner,
            class_name: String::new(),
            rect: self.rect,
            is_minimized: false,
            is_maximized: false,
            is_foreground,
        }
    }
}

/// Front to back.
fn screen_windows(option: CGWindowListOption, relative_to: u32) -> Vec<ScreenWindow> {
    let Some(list) = CGWindowListCopyWindowInfo(option, relative_to) else { return Vec::new() };
    let list = unsafe { CFRetained::cast_unchecked::<CFArray<CFDictionary<CFString, CFType>>>(list) };
    list.iter().filter_map(|w| parse_window(&w)).collect()
}

fn parse_window(w: &CFDictionary<CFString, CFType>) -> Option<ScreenWindow> {
    let get = |key: &'static str| w.get(&CFString::from_static_str(key));
    let int = |key| get(key)?.downcast_ref::<CFNumber>()?.as_i64();
    let string = |key| get(key).and_then(|v| ax::as_text(&v)).unwrap_or_default();
    if get("kCGWindowAlpha")
        .and_then(|v| v.downcast_ref::<CFNumber>()?.as_f64())
        .is_some_and(|alpha| alpha <= 0.01)
    {
        return None;
    }
    let bounds = get("kCGWindowBounds")?.downcast::<CFDictionary>().ok()?;
    let bounds = unsafe { CFRetained::cast_unchecked::<CFDictionary<CFString, CFNumber>>(bounds) };
    let side = |key| Some(bounds.get(&CFString::from_static_str(key))?.as_f64()?.round() as i32);
    let (x, y) = (side("X")?, side("Y")?);
    Some(ScreenWindow {
        id: int("kCGWindowNumber")? as isize,
        pid: int("kCGWindowOwnerPID")? as i32,
        layer: int("kCGWindowLayer").unwrap_or(0) as i32,
        owner: string("kCGWindowOwnerName"),
        title: string("kCGWindowName"),
        rect: Rect { left: x, top: y, right: x + side("Width")?, bottom: y + side("Height")? },
    })
}

fn on_screen() -> Vec<ScreenWindow> {
    screen_windows(
        CGWindowListOption::OptionOnScreenOnly | CGWindowListOption::ExcludeDesktopElements,
        0,
    )
}

fn find_window(id: isize) -> Option<ScreenWindow> {
    let id = u32::try_from(id).ok().filter(|id| *id != 0)?;
    screen_windows(CGWindowListOption::OptionIncludingWindow, id)
        .into_iter()
        .find(|w| w.id == id as isize)
}

/// Normal, floating and modal windows. Excludes the Dock, menu bar and other system layers.
fn is_app_layer(layer: i32) -> bool {
    (0..=8).contains(&layer)
}

/// The window that receives keyboard input. `None` when the front app has no window.
pub fn foreground_window() -> Option<WindowInfo> {
    foreground().map(|(w, _)| w.info(true))
}

fn foreground() -> Option<(ScreenWindow, Option<Element>)> {
    let mut windows: Vec<_> = on_screen().into_iter().filter(|w| is_app_layer(w.layer)).collect();
    let pid = ax::focused_app_pid()
        .or_else(|| windows.iter().find(|w| w.layer == 0).map(|w| w.pid))?;
    let app = ax::app(pid);
    let focused = ax::element(&app, "AXFocusedWindow").or_else(|| ax::element(&app, "AXMainWindow"));
    let id = focused.as_deref().and_then(ax::window_id);
    let at = id
        .and_then(|id| windows.iter().position(|w| w.id == id))
        .or_else(|| windows.iter().position(|w| w.pid == pid && w.rect.width() > 40))?;
    let mut win = windows.swap_remove(at);
    let focused = focused.filter(|_| id == Some(win.id));
    if let Some(title) = focused.as_deref().and_then(|el| ax::text(el, "AXTitle")) {
        win.title = title;
    }
    Some((win, focused))
}

/// `None` is the foreground window.
fn target(hwnd: Option<isize>) -> Option<(ScreenWindow, Option<Element>)> {
    let Some(id) = hwnd else { return foreground() };
    let win = find_window(id)?;
    let el = element_of(&win);
    Some((win, el))
}

/// Accessibility element of a window, for focus, move and close actions.
pub fn window_element(hwnd: isize) -> Option<Element> {
    element_of(&find_window(hwnd)?)
}

fn element_of(win: &ScreenWindow) -> Option<Element> {
    let app = ax::app(win.pid);
    ax::elements(&app, "AXWindows").into_iter().find(|w| ax::window_id(w) == Some(win.id))
}

pub fn window_info(hwnd: isize) -> Option<WindowInfo> {
    find_window(hwnd).map(|w| w.info(false))
}

pub fn window_pid(hwnd: isize) -> Option<i32> {
    find_window(hwnd).map(|w| w.pid)
}

const PROC_PIDPATHINFO_MAXSIZE: usize = 4096;

unsafe extern "C" {
    fn proc_pidpath(pid: i32, buffer: *mut std::ffi::c_void, buffersize: u32) -> i32;
}

/// Strict allowlist of macOS system UI HUD processes that legitimately appear over the
/// observed app window (Screenshot/Record toolbar, Control Center, Menu Bar Extras,
/// Notification Center, Spotlight).
pub const SYSTEM_HUD_OWNERS: [&str; 5] = [
    "screencaptureui",
    "ControlCenter",
    "SystemUIServer",
    "NotificationCenter",
    "Spotlight",
];

/// Returns `true` only for exact allowlisted macOS system UI HUD owner names.
pub fn is_system_hud_owner(owner: &str) -> bool {
    SYSTEM_HUD_OWNERS.contains(&owner)
}

/// Verifies a macOS system HUD owner using its SIP-protected executable path when available.
///
/// On non-English macOS locales, `kCGWindowOwnerName` is localized (e.g. `"控制中心"` for
/// `ControlCenter`), so checking `exec_path` under `/System/Library/` (on the read-only Signed
/// System Volume, excluding `/System/Volumes/Data/`) both works across all locales and prevents
/// third-party apps from spoofing `kCGWindowOwnerName`.
pub fn is_verified_system_hud_owner(owner: &str, exec_path: Option<&str>) -> bool {
    if let Some(path) = exec_path.map(str::trim).filter(|p| !p.is_empty()) {
        let p = std::path::Path::new(path);
        let under_system_library = path.starts_with("/System/Library/")
            && !p.components().any(|c| matches!(c, std::path::Component::ParentDir));
        return under_system_library
            && p.file_name()
                .and_then(|name| name.to_str())
                .is_some_and(is_system_hud_owner);
    }
    is_system_hud_owner(owner)
}

fn process_exec_path(pid: i32) -> Option<String> {
    if pid <= 0 {
        return None;
    }
    let mut buf = [0u8; PROC_PIDPATHINFO_MAXSIZE];
    let len = unsafe { proc_pidpath(pid, buf.as_mut_ptr().cast(), buf.len() as u32) };
    if len <= 0 {
        return None;
    }
    let end = (len as usize).min(buf.len());
    let raw = &buf[..end];
    let raw = raw.split(|&b| b == 0).next().unwrap_or(raw);
    std::str::from_utf8(raw)
        .ok()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToOwned::to_owned)
}

/// Topmost on-screen window hit at a global macOS screen coordinate.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WindowHit {
    pub id: isize,
    pub pid: i32,
    pub layer: i32,
    pub owner: String,
    pub exec_path: Option<String>,
}

impl WindowHit {
    /// Returns `true` when this window belongs to a verified allowlisted macOS system HUD
    /// overlay on a non-desktop layer (`layer >= 0`).
    pub fn is_system_hud(&self) -> bool {
        self.layer >= 0 && is_verified_system_hud_owner(&self.owner, self.exec_path.as_deref())
    }
}

const POPUP_MENU_LAYER: i32 = 101;

fn select_window_hit(
    windows: &[ScreenWindow],
    own_pid: i32,
    x: i32,
    y: i32,
    resolve_exec: impl Fn(i32) -> Option<String>,
) -> Option<WindowHit> {
    for w in windows {
        if w.pid == own_pid
            || w.layer < 0
            || !(w.rect.left..w.rect.right).contains(&x)
            || !(w.rect.top..w.rect.bottom).contains(&y)
        {
            continue;
        }
        let app_or_popup = is_app_layer(w.layer) || w.layer == POPUP_MENU_LAYER;
        let hit = WindowHit {
            id: w.id,
            pid: w.pid,
            layer: w.layer,
            owner: w.owner.clone(),
            exec_path: resolve_exec(w.pid),
        };
        if app_or_popup || hit.is_system_hud() {
            return Some(hit);
        }
    }
    None
}

/// Topmost app window, open popup menu, or verified macOS system HUD overlay at `(x, y)`,
/// ignoring our own overlays and negative-layer desktop surfaces.
pub fn window_hit_at(x: i32, y: i32) -> Option<WindowHit> {
    let windows = on_screen();
    select_window_hit(&windows, std::process::id() as i32, x, y, process_exec_path)
}

/// Returns `true` if `(x, y)` hits a verified allowlisted macOS system HUD overlay.
pub fn is_system_hud_at(x: i32, y: i32) -> bool {
    window_hit_at(x, y).is_some_and(|hit| hit.is_system_hud())
}

/// `(window, pid)` of the topmost app window or open menu at a point, ignoring our own overlays.
pub fn window_at(x: i32, y: i32) -> Option<(isize, i32)> {
    let own = std::process::id() as i32;
    on_screen()
        .into_iter()
        .find(|w| {
            w.pid != own
                && (is_app_layer(w.layer) || w.layer == POPUP_MENU_LAYER)
                && (w.rect.left..w.rect.right).contains(&x)
                && (w.rect.top..w.rect.bottom).contains(&y)
        })
        .map(|w| (w.id, w.pid))
}

/// On-screen windows, front to back. Minimized windows are absent: launching their app restores them.
pub fn enumerate_visible_windows() -> Vec<WindowInfo> {
    let front = foreground().map(|(w, _)| w.id);
    let mut seen = HashSet::new();
    on_screen()
        .into_iter()
        .filter(|w| {
            w.pid != std::process::id() as i32
                && is_app_layer(w.layer)
                && w.rect.width() >= 60
                && w.rect.height() >= 40
                // Apps keep untitled helper windows. Show only the first window without a title.
                && (seen.insert(w.pid) || !w.title.is_empty())
        })
        .map(|w| {
            let is_front = front == Some(w.id);
            w.info(is_front)
        })
        .filter(|w| !super::is_self_window(w))
        .collect()
}

pub(super) struct Backend {
    elements: HashMap<String, (Element, Rect)>,
    woken: HashSet<i32>,
    attributes: CFRetained<CFArray>,
}

/// Order must match `Raw::read`.
const ATTRIBUTES: [&str; 12] = [
    "AXRole", "AXSubrole", "AXTitle", "AXDescription", "AXValue", "AXPosition", "AXSize",
    "AXEnabled", "AXFocused", "AXIdentifier", "AXSelected", "AXExpanded",
];

#[derive(Default)]
struct Raw {
    role: String,
    subrole: String,
    title: String,
    description: String,
    value: Option<CFRetained<CFType>>,
    rect: Option<Rect>,
    enabled: bool,
    focused: bool,
    identifier: String,
    selected: Option<bool>,
    expanded: Option<bool>,
}

impl Raw {
    fn read(el: &AXUIElement, attributes: &CFArray) -> Option<Self> {
        let v = ax::get_many(el, attributes);
        if v.len() != ATTRIBUTES.len() {
            return None;
        }
        let string = |i: usize| ax::as_text(&v[i]).unwrap_or_default();
        let boolean = |i: usize| v[i].downcast_ref::<CFBoolean>().map(CFBoolean::as_bool);
        Some(Self {
            role: string(0),
            subrole: string(1),
            title: string(2),
            description: string(3),
            rect: ax::as_point(&v[5]).zip(ax::as_size(&v[6])).map(|(p, s)| ax::rect(p, s)),
            enabled: boolean(7).unwrap_or(true),
            focused: boolean(8).unwrap_or(false),
            identifier: Some(string(9)).filter(|s| !s.starts_with("_NS:")).unwrap_or_default(),
            selected: boolean(10),
            expanded: boolean(11),
            value: Some(v[4].clone()),
        })
    }

    fn number(&self) -> Option<f64> {
        let v = self.value.as_ref()?;
        v.downcast_ref::<CFNumber>()
            .and_then(|n| n.as_f64())
            .or_else(|| v.downcast_ref::<CFBoolean>().map(|b| b.as_bool() as u8 as f64))
    }
}

fn short_role(role: &str, subrole: &str) -> &'static str {
    match (role, subrole) {
        (_, "AXTabButton") => "tab",
        (_, "AXSwitch" | "AXToggle") => "chk",
        ("AXButton" | "AXMenuButton" | "AXDisclosureTriangle" | "AXColorWell", _) => "btn",
        ("AXTextField" | "AXTextArea" | "AXSearchField", _) => "edit",
        ("AXComboBox" | "AXPopUpButton", _) => "combo",
        ("AXLink", _) => "link",
        ("AXCheckBox", _) => "chk",
        ("AXRadioButton", _) => "rad",
        ("AXTabGroup", _) => "tab",
        ("AXMenuBar" | "AXMenuBarItem" | "AXMenu" | "AXMenuItem", _) => "menu",
        ("AXList" | "AXTable" | "AXGrid", _) => "list",
        ("AXOutline", _) => "tree",
        ("AXRow" | "AXCell", _) => "item",
        ("AXStaticText" | "AXHeading", _) => "text",
        ("AXImage", _) => "img",
        ("AXWebArea", _) => "doc",
        ("AXSlider" | "AXIncrementor" | "AXScrollBar", _) => "slider",
        ("AXWindow" | "AXSheet" | "AXDrawer", _) => "win",
        ("AXScrollArea" | "AXSplitGroup" | "AXLayoutArea", _) => "pane",
        ("AXGroup" | "AXRadioGroup", _) => "group",
        ("AXToolbar", _) => "toolbar",
        _ => "custom",
    }
}

/// Short role for the names a targeted query may use.
fn query_role(role: &str) -> Option<&'static str> {
    Some(match role.trim().to_ascii_lowercase().as_str() {
        "btn" | "button" => "btn",
        "edit" | "input" | "composer" => "edit",
        "combo" | "combobox" => "combo",
        "link" | "hyperlink" => "link",
        "chk" | "checkbox" => "chk",
        "rad" | "radio" => "rad",
        "tab" | "tabitem" => "tab",
        "menu" | "menuitem" => "menu",
        "item" | "listitem" => "item",
        "doc" | "document" => "doc",
        "text" => "text",
        "slider" => "slider",
        _ => return None,
    })
}

fn intersect(a: Rect, b: Rect) -> Rect {
    Rect {
        left: a.left.max(b.left),
        top: a.top.max(b.top),
        right: a.right.min(b.right),
        bottom: a.bottom.min(b.bottom),
    }
}

fn clean_number(n: f64) -> String {
    if n.fract() == 0.0 { format!("{n:.0}") } else { format!("{n:.2}") }
}

/// Label of a row, link or button that only its text children carry.
fn first_text(el: &AXUIElement, depth: usize) -> Option<String> {
    for child in ax::elements_capped(el, "AXChildren", 8) {
        let own = match ax::text(&child, "AXRole").as_deref() {
            Some("AXStaticText" | "AXTextField") => ax::text(&child, "AXValue"),
            Some("AXImage" | "AXHeading") => {
                ax::text(&child, "AXTitle").or_else(|| ax::text(&child, "AXDescription"))
            }
            _ => None,
        };
        if let Some(found) = own.or_else(|| (depth > 0).then(|| first_text(&child, depth - 1)).flatten()) {
            return Some(found);
        }
    }
    None
}

fn describe(el: &AXUIElement, raw: &Raw, id: usize) -> (UiNode, bool) {
    let role = short_role(&raw.role, &raw.subrole);
    let secure = raw.subrole == "AXSecureTextField";
    let text_value = (!secure).then(|| raw.value.as_deref().and_then(ax::as_text)).flatten();
    let mut name = if raw.title.is_empty() { raw.description.clone() } else { raw.title.clone() };
    let mut value = text_value;
    if name.is_empty() {
        name = match role {
            "text" => value.take(),
            "btn" | "link" | "item" | "menu" | "tab" | "chk" | "rad" => first_text(el, 2),
            "edit" | "combo" => ax::text(el, "AXPlaceholderValue").or_else(|| {
                ax::element(el, "AXTitleUIElement").and_then(|label| ax::text(&label, "AXValue"))
            }),
            _ => None,
        }
        .unwrap_or_default();
    }
    if role == "slider" {
        value = raw.number().map(clean_number);
    }

    let mut actions = match role {
        "btn" | "link" | "menu" | "combo" => vec![UiAction::Invoke],
        "chk" => vec![UiAction::Invoke, UiAction::Toggle],
        "rad" | "tab" if raw.role != "AXTabGroup" => vec![UiAction::Invoke, UiAction::Select],
        "item" => vec![UiAction::Select],
        "edit" => vec![UiAction::Value],
        // Web pages put click handlers on named groups, images and text.
        "group" | "img" | "custom" if !name.is_empty() && has_press(el) => vec![UiAction::Invoke],
        _ => Vec::new(),
    };
    if role == "combo" && raw.role == "AXComboBox" {
        actions.push(UiAction::Value);
    }
    if raw.expanded.is_some() || raw.role == "AXDisclosureTriangle" {
        actions.push(UiAction::Expand);
    }

    let mut states = Vec::new();
    if !raw.enabled {
        states.push("disabled");
    }
    if role == "chk" {
        states.push(if raw.number().is_some_and(|n| n >= 1.0) { "checked" } else { "unchecked" });
    }
    let is_on = matches!(role, "rad" | "tab") && raw.number().is_some_and(|n| n >= 1.0);
    if raw.selected == Some(true) || is_on {
        states.push("selected");
    }
    if let Some(open) = raw.expanded {
        states.push(if open { "expanded" } else { "collapsed" });
    }

    let layer = if matches!(raw.role.as_str(), "AXMenu" | "AXMenuItem") {
        Some(UiLayer::Menu)
    } else if raw.role == "AXSheet" {
        Some(UiLayer::Dialog)
    } else {
        None
    };

    let node = UiNode {
        id: format!("e{id}"),
        role: role.to_string(),
        name,
        automation_id: raw.identifier.clone(),
        value,
        state: (!states.is_empty()).then(|| states.join(",")),
        rect: raw.rect.unwrap_or_default(),
        actions,
        has_focus: raw.focused,
        is_enabled: raw.enabled,
        layer,
        help: None,
        is_protected: secure,
        runtime_id: Vec::new(),
        ..Default::default()
    };
    let named = !node.name.is_empty();
    (node, named)
}

fn has_press(el: &AXUIElement) -> bool {
    let mut out: *const CFArray = std::ptr::null();
    if unsafe { el.copy_action_names((&mut out).into()) } != AXError::Success {
        return false;
    }
    let Some(names) = std::ptr::NonNull::new(out.cast_mut()) else { return false };
    let names = unsafe { CFRetained::cast_unchecked::<CFArray<CFString>>(CFRetained::from_raw(names)) };
    names.iter().any(|n| n.to_string() == "AXPress")
}

struct Walk<'a> {
    attributes: &'a CFArray,
    elements: &'a mut HashMap<String, (Element, Rect)>,
    nodes: Vec<UiNode>,
    /// `None` keeps every node worth showing.
    filter: Option<NodeFilter>,
    max_nodes: usize,
    visited: usize,
    deadline: Instant,
}

impl Walk<'_> {
    fn exhausted(&self) -> bool {
        self.nodes.len() >= self.max_nodes
            || self.visited >= MAX_VISITED
            || Instant::now() >= self.deadline
    }

    fn admit(&mut self, node: &UiNode) -> bool {
        self.filter.as_mut().is_none_or(|f| f.admit(node, &self.nodes))
    }

    fn visit(&mut self, el: Element, clip: Rect, in_web: bool, depth: usize) {
        if depth > 60 || self.exhausted() {
            return;
        }
        self.visited += 1;
        let Some(raw) = Raw::read(&el, self.attributes) else { return };
        let mut clip = clip;
        if raw.role == "AXMenu" {
            clip = Rect::default(); // Open menus may extend past their window.
        }
        let visible = raw.rect.filter(|r| r.width() >= 2 && r.height() >= 2);
        if visible.is_some_and(|r| !rect_intersects_viewport(&r, &clip)) {
            return;
        }

        let mut leaf = matches!(
            raw.role.as_str(),
            "AXStaticText" | "AXImage" | "AXSlider" | "AXScrollBar" | "AXValueIndicator"
        );
        if let Some(rect) = visible {
            let (node, named) = describe(&el, &raw, self.nodes.len() + 1);
            // Children of a labelled control only repeat its label. Web rows hold real controls.
            leaf |= named
                && match node.role.as_str() {
                    "btn" | "link" | "chk" | "rad" | "tab" => true,
                    "item" => !in_web,
                    _ => false,
                };
            leaf |= node.role == "edit";
            if is_worth_showing(&node) && self.admit(&node) {
                self.elements.insert(node.id.clone(), (el.clone(), rect));
                self.nodes.push(node);
            }
            if matches!(raw.role.as_str(), "AXScrollArea" | "AXWebArea") && !clip.is_empty() {
                clip = intersect(clip, rect);
            }
        }
        if leaf {
            return;
        }
        let in_web = in_web || raw.role == "AXWebArea";
        for child in children(&el, &raw.role) {
            self.visit(child, clip, in_web, depth + 1);
        }
    }

    fn visit_menu_bar(&mut self, app: &AXUIElement, open_only: bool) {
        let Some(bar) = ax::element(app, "AXMenuBar") else { return };
        // The first entry is the system-wide Apple menu.
        for item in ax::elements_capped(&bar, "AXChildren", 24).into_iter().skip(1) {
            let open = ax::flag(&item, "AXSelected") == Some(true);
            if open_only == open {
                if open {
                    self.visit(item, Rect::default(), false, 0);
                } else {
                    self.push_closed_menu(item);
                }
            }
        }
    }

    /// Lists a closed menu by title only. Its items exist but are not on screen.
    fn push_closed_menu(&mut self, item: Element) {
        if self.exhausted() {
            return;
        }
        let Some(raw) = Raw::read(&item, self.attributes) else { return };
        let Some(rect) = raw.rect.filter(|r| !r.is_empty()) else { return };
        let (node, _) = describe(&item, &raw, self.nodes.len() + 1);
        if !node.name.is_empty() && self.admit(&node) {
            self.elements.insert(node.id.clone(), (item, rect));
            self.nodes.push(node);
        }
    }
}

fn children(el: &AXUIElement, role: &str) -> Vec<Element> {
    let visible = match role {
        "AXTable" | "AXOutline" => ax::elements(el, "AXVisibleRows"),
        "AXList" | "AXGrid" => ax::elements(el, "AXVisibleChildren"),
        _ => Vec::new(),
    };
    if visible.is_empty() { ax::elements_capped(el, "AXChildren", 400) } else { visible }
}

impl Backend {
    pub fn new() -> Result<Self> {
        let names = ATTRIBUTES.map(CFString::from_static_str);
        let names = CFArray::<CFString>::from_retained_objects(&names);
        Ok(Self {
            elements: HashMap::new(),
            woken: HashSet::new(),
            attributes: unsafe { CFRetained::cast_unchecked(names) },
        })
    }

    /// Chromium and Electron build their accessibility tree only after a client asks for it.
    fn wake(&mut self, app: &AXUIElement, pid: i32, process_name: &str) {
        if self.woken.len() > 64 {
            self.woken.clear();
        }
        if !self.woken.insert(pid) {
            return;
        }
        let electron = ax::set_flag(app, "AXManualAccessibility", true);
        let chromium = is_browser_process(process_name)
            && !matches!(process_name, "Safari" | "Firefox" | "Orion" | "Zen")
            && ax::set_flag(app, "AXEnhancedUserInterface", true);
        if electron || chromium {
            std::thread::sleep(Duration::from_millis(250));
        }
    }

    /// `None` captures the foreground window. `observe_only` leaves the ID bindings untouched.
    pub fn snapshot(&mut self, hwnd: Option<isize>, max_nodes: usize, observe_only: bool) -> Result<UiSnapshot> {
        let start = Instant::now();
        if !ax::trusted() {
            bail!(ax::ACCESS_HELP);
        }
        let open_windows = enumerate_visible_windows();
        let target = target(hwnd);
        let done = |window, browser_tabs, nodes: Vec<UiNode>| UiSnapshot {
            window,
            open_windows,
            browser_tabs,
            is_sparse: nodes.iter().filter(|n| n.is_interactive()).count() < 3,
            nodes,
            captured_ms: start.elapsed().as_millis() as u64,
            ..Default::default()
        };
        let Some((mut win, element)) = target else {
            return Ok(done(WindowInfo::default(), Vec::new(), Vec::new()));
        };
        if is_zero_uia_gpu_process(&win.owner) {
            return Ok(done(win.info(true), Vec::new(), Vec::new()));
        }

        let app = ax::app(win.pid);
        self.wake(&app, win.pid, &win.owner);
        if let Some(title) = element.as_deref().and_then(|el| ax::text(el, "AXTitle")) {
            win.title = title;
        }

        let mut scratch = HashMap::new();
        let elements = if observe_only { &mut scratch } else { &mut self.elements };
        elements.clear();
        let mut walk = Walk {
            attributes: &self.attributes,
            elements,
            nodes: Vec::new(),
            filter: Some(NodeFilter::new(max_nodes)),
            max_nodes,
            visited: 0,
            deadline: Instant::now() + WALK_BUDGET,
        };
        walk.visit_menu_bar(&app, true);
        if let Some(el) = &element {
            for child in children(el, "AXWindow") {
                walk.visit(child, win.rect, false, 0);
            }
        }
        walk.visit_menu_bar(&app, false);
        let nodes = walk.nodes;

        let tabs = match &element {
            Some(el) if is_browser_process(&win.owner) => {
                browser_tabs(el, win.id, &win.owner).into_iter().map(|(tab, _)| tab).collect()
            }
            _ => Vec::new(),
        };
        Ok(done(win.info(true), tabs, nodes))
    }

    pub fn query_focused(&mut self) -> Result<Option<UiNode>> {
        if !ax::trusted() {
            bail!(ax::ACCESS_HELP);
        }
        let focused = ax::focused_app_pid().and_then(|pid| ax::element(&ax::app(pid), "AXFocusedUIElement"));
        let Some(el) = focused else { return Ok(None) };
        let Some(raw) = Raw::read(&el, &self.attributes) else { return Ok(None) };
        let (mut node, _) = describe(&el, &raw, 0);
        if node.rect.is_empty() {
            return Ok(None);
        }
        node.id = "qf0".into();
        self.elements.insert(node.id.clone(), (el, node.rect));
        Ok(Some(node))
    }

    /// Visible controls of a window (`0` is the foreground one), without the snapshot's node budget.
    fn controls_of(&self, hwnd: isize) -> Result<Vec<(UiNode, Element)>> {
        if !ax::trusted() {
            bail!(ax::ACCESS_HELP);
        }
        Ok(match target(Some(hwnd).filter(|id| *id != 0)) {
            Some((win, Some(el))) if !is_zero_uia_gpu_process(&win.owner) => {
                self.collect(children(&el, "AXWindow"), win.rect)
            }
            _ => Vec::new(),
        })
    }

    fn collect(&self, roots: Vec<Element>, clip: Rect) -> Vec<(UiNode, Element)> {
        let mut elements = HashMap::new();
        let mut walk = Walk {
            attributes: &self.attributes,
            elements: &mut elements,
            nodes: Vec::new(),
            filter: None,
            max_nodes: MAX_VISITED,
            visited: 0,
            deadline: Instant::now() + WALK_BUDGET,
        };
        for root in roots {
            walk.visit(root, clip, false, 0);
        }
        let nodes = walk.nodes;
        nodes
            .into_iter()
            .filter_map(|node| {
                let (el, _) = elements.remove(&node.id)?;
                Some((node, el))
            })
            .collect()
    }

    /// Gives query results their own IDs, so they never replace the snapshot's.
    fn bind(&mut self, prefix: &str, found: Vec<(UiNode, Element)>, limit: usize) -> Vec<UiNode> {
        let mut out = Vec::new();
        for (mut node, el) in found.into_iter().take(limit.max(1)) {
            node.id = format!("{prefix}{}", out.len() + 1);
            self.elements.insert(node.id.clone(), (el, node.rect));
            out.push(node);
        }
        out
    }

    pub fn query_controls(&mut self, hwnd: isize, roles: &[String], name_hint: Option<&str>, limit: usize) -> Result<Vec<UiNode>> {
        let roles: Vec<_> = roles.iter().filter_map(|r| query_role(r)).collect();
        let hint = name_hint.map(|h| h.trim().to_lowercase()).filter(|h| !h.is_empty());
        let mut found = self.controls_of(hwnd)?;
        found.retain(|(node, _)| {
            (roles.is_empty() || roles.contains(&node.role.as_str()))
                && hint.as_ref().is_none_or(|hint| {
                    node.has_focus
                        || [Some(&node.name), Some(&node.automation_id), node.value.as_ref()]
                            .into_iter()
                            .flatten()
                            .any(|text| text.to_lowercase().contains(hint))
                })
        });
        Ok(self.bind("q", found, limit))
    }

    pub fn query_region(&mut self, hwnd: isize, region: Rect, limit: usize) -> Result<Vec<UiNode>> {
        if region.is_empty() {
            return Ok(Vec::new());
        }
        let mut found = self.controls_of(hwnd)?;
        found.retain(|(node, _)| node.rect.intersects(&region));
        // The innermost control under the point comes first.
        found.sort_by_key(|(node, _)| (!node.is_interactive(), node.rect.area()));
        Ok(self.bind("l", found, limit))
    }

    pub fn expand_subtree(&mut self, id: &str, limit: usize) -> Result<Vec<UiNode>> {
        let (el, _) = self.elements.get(id).ok_or_else(|| anyhow!("element '{id}' not in latest UI snapshot"))?;
        let role = ax::text(el, "AXRole").unwrap_or_default();
        let found = self.collect(children(el, &role), Rect::default());
        Ok(self.bind("s", found, limit))
    }

    fn cached(&self, id: &str) -> Result<(&Element, (i32, i32))> {
        self.elements
            .get(id)
            .map(|(el, rect)| (el, rect.center()))
            .ok_or_else(|| anyhow!("element '{id}' not in latest UI snapshot"))
    }

    pub fn read_text_rows(&self, id: &str) -> Result<Vec<String>> {
        let (root, _) = self.elements.get(id)
            .ok_or_else(|| anyhow!("Text container is no longer available"))?;
        let deadline = Instant::now() + WALK_BUDGET;
        let mut rows = Vec::new();
        let mut stack = vec![root.clone()];
        while let Some(el) = stack.pop() {
            if rows.len() >= 640 || Instant::now() >= deadline {
                break;
            }
            if ax::text(&el, "AXRole").as_deref() == Some("AXStaticText") {
                rows.extend(ax::text(&el, "AXValue").filter(|t| t.len() <= 96));
            } else {
                stack.extend(ax::elements_capped(&el, "AXChildren", 640).into_iter().rev());
            }
        }
        Ok(rows)
    }

    pub fn read_page(&self, _hwnd: isize, _max_chars: usize) -> Result<String> {
        bail!("read_page is only available on Windows; scroll to read the page")
    }

    pub fn list_browser_tabs(&self, hwnd: isize) -> Result<Vec<BrowserTab>> {
        Ok(self.tabs_of(hwnd)?.into_iter().map(|(tab, _)| tab).collect())
    }

    fn tabs_of(&self, hwnd: isize) -> Result<Vec<(BrowserTab, Element)>> {
        if !ax::trusted() {
            bail!(ax::ACCESS_HELP);
        }
        let Some(win) = find_window(hwnd) else { return Ok(Vec::new()) };
        Ok(element_of(&win).map(|el| browser_tabs(&el, hwnd, &win.owner)).unwrap_or_default())
    }

    pub fn activate_browser_tab(&self, hwnd: isize, queries: &[String]) -> Result<Option<BrowserTab>> {
        let mut best: Option<(usize, BrowserTab, Element)> = None;
        for (tab, el) in self.tabs_of(hwnd)? {
            let score = score_browser_tab_match(&tab.title, queries);
            if score > best.as_ref().map_or(0, |b| b.0) {
                best = Some((score, tab, el));
            }
        }
        let Some((_, tab, el)) = best else { return Ok(None) };
        if tab.is_selected || pressed(&el) {
            return Ok(Some(tab));
        }
        Err(anyhow!("Matched browser tab '{}' but could not activate it", tab.title))
    }

    pub fn invoke(&self, id: &str) -> Result<UiaActionResult> {
        let (el, center) = self.cached(id)?;
        Ok(match ax::perform(el, "AXPress") {
            AXError::Success => done(true, format!("Invoked {id} via AXPress"), center),
            // A press that opens a modal dialog does not return before the call times out.
            AXError::CannotComplete => done(true, format!("Dispatched {id} via AXPress (dialog/async)"), center),
            _ if ax::set_flag(el, "AXSelected", true) => done(true, format!("Selected {id}"), center),
            _ => done(false, format!("Element {id} has no press action; use coordinate click"), center),
        })
    }

    pub fn set_value(&self, id: &str, value: &str) -> Result<UiaActionResult> {
        let (el, center) = self.cached(id)?;
        ax::set_flag(el, "AXFocused", true);
        // Some fields accept the call and ignore it, so read the value back.
        let set = ax::set(el, "AXValue", &CFString::from_str(value))
            && ax::text(el, "AXValue").unwrap_or_default() == value.trim();
        Ok(if set {
            done(true, format!("Set value on {id} via AXValue"), center)
        } else {
            done(false, format!("Focused {id} (AXValue unavailable; use keyboard typing)"), center)
        })
    }

    pub fn toggle(&self, id: &str) -> Result<UiaActionResult> {
        let (el, center) = self.cached(id)?;
        Ok(match pressed(el) {
            true => done(true, format!("Toggled {id}"), center),
            false => done(false, format!("Toggle unavailable on {id}"), center),
        })
    }

    pub fn select(&self, id: &str) -> Result<UiaActionResult> {
        let (el, center) = self.cached(id)?;
        Ok(match ax::set_flag(el, "AXSelected", true) || pressed(el) {
            true => done(true, format!("Selected {id}"), center),
            false => done(false, format!("Selection unavailable on {id}"), center),
        })
    }

    pub fn expand(&self, id: &str, expand: bool) -> Result<UiaActionResult> {
        let (el, center) = self.cached(id)?;
        let open = ax::flag(el, "AXExpanded").or_else(|| {
            let value = ax::get(el, "AXValue")?;
            Some(value.downcast_ref::<CFNumber>()?.as_i64()? != 0)
        });
        let ok = open == Some(expand) || ax::set_flag(el, "AXExpanded", expand) || pressed(el);
        let verb = if expand { "Expanded" } else { "Collapsed" };
        Ok(match ok {
            true => done(true, format!("{verb} {id}"), center),
            false => done(false, format!("Expand unavailable on {id}"), center),
        })
    }

    pub fn focus(&self, id: &str) -> Result<UiaActionResult> {
        let (el, center) = self.cached(id)?;
        if !ax::set_flag(el, "AXFocused", true) {
            bail!("Could not focus typing target");
        }
        Ok(done(true, format!("Focused {id}"), center))
    }

    /// Accessibility has no page scroll. The caller falls back to the wheel.
    pub fn scroll(&self, id: &str, _direction: &str) -> Result<UiaActionResult> {
        let (_, center) = self.cached(id)?;
        Ok(done(false, format!("Direct scroll unavailable on {id}"), center))
    }

    pub fn verify_target(
        &self,
        id: &str,
        expected_role: &str,
        expected_name: &str,
        expected_rect: Rect,
    ) -> Result<TargetVerification> {
        let Some((el, _)) = self.elements.get(id) else {
            return Ok(TargetVerification::NotCached);
        };
        let Some(raw) = Raw::read(el, &self.attributes) else {
            return Ok(TargetVerification::StaleTarget {
                reason: format!("element '{id}' is no longer alive in Accessibility"),
            });
        };
        let live_role = short_role(&raw.role, &raw.subrole);
        let live_name = if raw.title.is_empty() {
            raw.description.trim()
        } else {
            raw.title.trim()
        };
        let live_rect = raw.rect.unwrap_or_default();
        let is_protected = raw.subrole == "AXSecureTextField"
            || (live_role == "edit" && live_name.to_ascii_lowercase().contains("password"));
        Ok(verify_live_target(
            expected_role,
            expected_name,
            expected_rect,
            live_role,
            live_name,
            live_rect,
            raw.enabled,
            live_rect.is_empty(),
            is_protected,
        ))
    }

    pub fn foreground_window_info(&self) -> Result<WindowInfo> {
        Ok(foreground_window().unwrap_or_default())
    }
}

fn done(used_pattern: bool, message: String, center: (i32, i32)) -> UiaActionResult {
    UiaActionResult { used_pattern, message, center: Some(center) }
}

fn pressed(el: &AXUIElement) -> bool {
    matches!(ax::perform(el, "AXPress"), AXError::Success | AXError::CannotComplete)
}

/// Tab strip only: page content is skipped, so this stays fast on large pages.
fn browser_tabs(window: &AXUIElement, hwnd: isize, process_name: &str) -> Vec<(BrowserTab, Element)> {
    fn walk(el: &AXUIElement, depth: usize, visited: &mut usize, out: &mut Vec<Element>) {
        if depth > 10 || *visited > 220 || out.len() >= 48 {
            return;
        }
        *visited += 1;
        for child in ax::elements_capped(el, "AXChildren", 80) {
            let role = ax::text(&child, "AXRole").unwrap_or_default();
            if ax::text(&child, "AXSubrole").as_deref() == Some("AXTabButton") {
                out.push(child);
            } else if matches!(
                role.as_str(),
                "AXGroup" | "AXTabGroup" | "AXToolbar" | "AXSplitGroup" | "AXScrollArea" | "AXList" | "AXOutline"
            ) {
                walk(&child, depth + 1, visited, out);
            }
        }
    }
    let mut found = Vec::new();
    walk(window, 0, &mut 0, &mut found);
    found
        .into_iter()
        .filter_map(|el| {
            let title = ax::text(&el, "AXTitle").or_else(|| ax::text(&el, "AXDescription"))?;
            if title.eq_ignore_ascii_case("New Tab") {
                return None;
            }
            let on = ax::get(&el, "AXValue").is_some_and(|v| {
                v.downcast_ref::<CFNumber>().and_then(|n| n.as_i64()) == Some(1)
                    || v.downcast_ref::<CFBoolean>().is_some_and(CFBoolean::as_bool)
            });
            let is_selected = on || ax::flag(&el, "AXSelected") == Some(true);
            Some((BrowserTab { title, is_selected, hwnd, process_name: process_name.to_string() }, el))
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn roles_map_to_the_names_the_agent_already_knows() {
        for (role, subrole, short) in [
            ("AXButton", "", "btn"),
            ("AXCheckBox", "AXSwitch", "chk"),
            ("AXRadioButton", "AXTabButton", "tab"),
            ("AXTextField", "AXSecureTextField", "edit"),
            ("AXPopUpButton", "", "combo"),
            ("AXWebArea", "", "doc"),
            ("AXSomethingNew", "", "custom"),
        ] {
            assert_eq!(short_role(role, subrole), short, "{role}/{subrole}");
        }
    }

    #[test]
    fn clipping_keeps_negative_coordinates_from_a_display_on_the_left() {
        let window = Rect { left: -1440, top: -200, right: -40, bottom: 700 };
        let scroll = Rect { left: -1300, top: 0, right: 100, bottom: 5000 };
        let clip = intersect(window, scroll);
        assert_eq!(clip, Rect { left: -1300, top: 0, right: -40, bottom: 700 });
        assert!(!rect_intersects_viewport(&Rect { left: 200, top: 10, right: 260, bottom: 40 }, &clip));
    }

    #[test]
    fn exact_browser_names_only() {
        assert!(is_browser_process("Google Chrome") && is_browser_process("Safari"));
        assert!(!is_browser_process("Obsidian") && !is_browser_process("Finder"));
    }

    #[test]
    fn missing_permission_is_an_error_not_an_empty_screen() {
        if !ax::trusted() {
            let err = Backend::new().unwrap().snapshot(None, 50, false).unwrap_err();
            assert!(err.to_string().contains("Accessibility"));
        }
    }

    #[test]
    fn system_hud_allowlist_is_exact_and_locale_safe() {
        for owner in [
            "screencaptureui",
            "ControlCenter",
            "SystemUIServer",
            "NotificationCenter",
            "Spotlight",
        ] {
            assert!(is_system_hud_owner(owner), "expected allowlisted owner: {owner}");
            assert!(is_verified_system_hud_owner(owner, None), "owner-only fallback: {owner}");
        }
        for rejected in [
            "",
            "Google Chrome",
            "Slack",
            "Terminal",
            "Finder",
            "Dock",
            "WindowManager",
            "Window Server",
            "controlcenter",
            "screencaptureui ",
        ] {
            assert!(!is_system_hud_owner(rejected), "must reject: {rejected}");
            assert!(!is_verified_system_hud_owner(rejected, None), "must reject: {rejected}");
        }

        // Localized kCGWindowOwnerName (e.g. Simplified Chinese macOS) resolves via /System/ path.
        assert!(is_verified_system_hud_owner(
            "控制中心",
            Some("/System/Library/CoreServices/ControlCenter.app/Contents/MacOS/ControlCenter"),
        ));
        assert!(is_verified_system_hud_owner(
            "通知中心",
            Some("/System/Library/CoreServices/NotificationCenter.app/Contents/MacOS/NotificationCenter"),
        ));
        assert!(is_verified_system_hud_owner(
            "聚焦",
            Some("/System/Library/CoreServices/Spotlight.app/Contents/MacOS/Spotlight"),
        ));

        // Spoofed third-party binaries, APFS Data-volume paths, or simulator runtimes outside
        // `/System/Library/` must be rejected even if `kCGWindowOwnerName` matches a system HUD.
        assert!(!is_verified_system_hud_owner(
            "Spotlight",
            Some("/Applications/Spotlight.app/Contents/MacOS/Spotlight"),
        ));
        assert!(!is_verified_system_hud_owner(
            "Spotlight",
            Some("/System/Volumes/Data/Applications/Evil.app/Contents/MacOS/Spotlight"),
        ));
        assert!(!is_verified_system_hud_owner(
            "Spotlight",
            Some("/System/Volumes/Data/private/tmp/Spotlight"),
        ));
        assert!(!is_verified_system_hud_owner(
            "Spotlight",
            Some("/Library/Developer/CoreSimulator/Volumes/iOS/Spotlight.app/Spotlight"),
        ));
        assert!(!is_verified_system_hud_owner(
            "screencaptureui",
            Some("/System/Library/../Volumes/Data/private/tmp/screencaptureui"),
        ));
        assert!(!is_verified_system_hud_owner(
            "Dock",
            Some("/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock"),
        ));
    }

    #[test]
    fn select_window_hit_handles_hud_layers_skips_dock_and_widgets_and_keeps_third_party_blocks() {
        let mk = |id, pid, layer, owner: &str, rect| ScreenWindow {
            id,
            pid,
            layer,
            owner: owner.into(),
            title: String::new(),
            rect,
        };
        let full = Rect { left: 0, top: 0, right: 1512, bottom: 982 };
        let app_rect = Rect { left: 186, top: 77, right: 1326, bottom: 797 };
        let hud_rect = Rect { left: 600, top: 500, right: 1000, bottom: 560 };
        let menu_bar_cc = Rect { left: 1313, top: 0, right: 1355, bottom: 33 };
        let slack_rect = Rect { left: 400, top: 200, right: 800, bottom: 600 };

        let exec_of = |pid: i32| match pid {
            629 => Some("/System/Library/CoreServices/ControlCenter.app/Contents/MacOS/ControlCenter".into()),
            626 => Some("/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock".into()),
            728 => Some("/System/Library/CoreServices/NotificationCenter.app/Contents/MacOS/NotificationCenter".into()),
            800 => Some("/System/Library/CoreServices/screencaptureui.app/Contents/MacOS/screencaptureui".into()),
            900 => Some("/Applications/Slack.app/Contents/MacOS/Slack".into()),
            901 => Some("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome".into()),
            902 => Some("/Applications/Typeless.app/Contents/MacOS/Typeless".into()),
            _ => None,
        };

        // 1. High-layer screencaptureui HUD over the observed app window is matched as SystemHud.
        let stack = vec![
            mk(1, 999, 1005, "BUA Dive", full),
            mk(2, 800, 1003, "screencaptureui", hud_rect),
            mk(3, 626, 20, "程序坞", full),
            mk(4, 901, 0, "Google Chrome", app_rect),
        ];
        let hit = select_window_hit(&stack, 999, 910, 532, exec_of).unwrap();
        assert_eq!(hit.id, 2);
        assert!(hit.is_system_hud());

        // 2. Outside the HUD, Dock (layer 20 full-screen) is skipped and Chrome underneath is hit.
        let hit_app = select_window_hit(&stack, 999, 300, 300, exec_of).unwrap();
        assert_eq!(hit_app.id, 4);
        assert!(!hit_app.is_system_hud());

        // 3. Localized ControlCenter at layer 25 is recognized as SystemHud.
        let cc_stack = vec![
            mk(10, 629, 25, "控制中心", menu_bar_cc),
            mk(11, 626, 20, "程序坞", full),
        ];
        let hit_cc = select_window_hit(&cc_stack, 999, 1320, 16, exec_of).unwrap();
        assert_eq!(hit_cc.id, 10);
        assert!(hit_cc.is_system_hud());

        // 4. Third-party overlapping app (Slack) is hit as NON-HUD, while 1x1 high-layer helper is skipped.
        let third_party_stack = vec![
            mk(20, 902, 1001, "Typeless", full),
            mk(21, 900, 0, "Slack", slack_rect),
            mk(22, 901, 0, "Google Chrome", app_rect),
        ];
        let hit_slack = select_window_hit(&third_party_stack, 999, 500, 400, exec_of).unwrap();
        assert_eq!(hit_slack.id, 21);
        assert!(!hit_slack.is_system_hud());

        // 5. Negative-layer NotificationCenter desktop widget is excluded (not a foreground HUD).
        let widget_stack = vec![mk(30, 728, -2147483601, "通知中心", full)];
        assert!(select_window_hit(&widget_stack, 999, 100, 100, exec_of).is_none());
    }

    #[test]
    fn process_exec_path_resolves_current_binary_and_rejects_invalid_pids() {
        let current = process_exec_path(std::process::id() as i32)
            .expect("proc_pidpath should resolve current test executable");
        assert!(current.starts_with('/'), "expected absolute path, got {current}");
        assert!(!is_verified_system_hud_owner("Spotlight", Some(&current)));
        assert_eq!(process_exec_path(0), None);
        assert_eq!(process_exec_path(-1), None);
    }
}

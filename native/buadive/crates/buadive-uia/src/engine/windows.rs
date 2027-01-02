//! Windows UI Automation backend. Lives on the engine's worker thread.
use super::{
    is_browser_process, is_document_or_download_node, is_self_window, is_worth_showing,
    is_zero_uia_gpu_process, rect_intersects_viewport, score_browser_tab_match, NodeFilter,
    UiaActionResult,
};
use crate::chromium::wake_chromium_accessibility;
use crate::types::{
    verify_live_target, BrowserTab, Rect, TargetVerification, UiAction, UiLayer, UiNode,
    UiSnapshot, WindowInfo,
};
use anyhow::{anyhow, Context, Result};
use std::collections::{HashMap, HashSet};
use std::time::Instant;
use windows::core::{BSTR, Interface, PWSTR};
use windows::Win32::Foundation::{BOOL, HWND, LPARAM, RECT, WPARAM};
use windows::Win32::System::Com::{
    CoCreateInstance, CoInitializeEx, CoUninitialize, CLSCTX_INPROC_SERVER,
    COINIT_MULTITHREADED,
};
use windows::Win32::System::Threading::{
    GetCurrentProcessId, OpenProcess, QueryFullProcessImageNameW, PROCESS_NAME_WIN32,
    PROCESS_QUERY_LIMITED_INFORMATION,
};
use windows::Win32::UI::Accessibility::{
    CUIAutomation, ExpandCollapseState_Collapsed, ExpandCollapseState_Expanded, IUIAutomation,
    IUIAutomationCacheRequest, IUIAutomationElement, IUIAutomationExpandCollapsePattern,
    IUIAutomationInvokePattern, IUIAutomationLegacyIAccessiblePattern, IUIAutomationScrollPattern,
    IUIAutomationSelectionItemPattern, IUIAutomationTextPattern, IUIAutomationTogglePattern,
    IUIAutomationValuePattern,
    ScrollAmount_LargeDecrement, ScrollAmount_LargeIncrement, ScrollAmount_NoAmount,
    ToggleState_Off, ToggleState_On, TreeScope_Children, TreeScope_Element, TreeScope_Subtree,
    UIA_AutomationIdPropertyId,
    UIA_BoundingRectanglePropertyId, UIA_ButtonControlTypeId, UIA_CheckBoxControlTypeId,
    UIA_ComboBoxControlTypeId, UIA_ControlTypePropertyId, UIA_DataItemControlTypeId,
    UIA_DocumentControlTypeId, UIA_EditControlTypeId,
    UIA_ExpandCollapseExpandCollapseStatePropertyId, UIA_ExpandCollapsePatternId,
    UIA_GroupControlTypeId, UIA_HasKeyboardFocusPropertyId, UIA_HelpTextPropertyId,
    UIA_HyperlinkControlTypeId, UIA_ImageControlTypeId, UIA_InvokePatternId,
    UIA_IsEnabledPropertyId, UIA_IsExpandCollapsePatternAvailablePropertyId,
    UIA_IsInvokePatternAvailablePropertyId, UIA_IsOffscreenPropertyId, UIA_IsPasswordPropertyId,
    UIA_IsScrollPatternAvailablePropertyId,
    UIA_IsSelectionItemPatternAvailablePropertyId, UIA_IsTogglePatternAvailablePropertyId,
    UIA_IsValuePatternAvailablePropertyId, UIA_LegacyIAccessiblePatternId, UIA_ListControlTypeId,
    UIA_ListItemControlTypeId, UIA_MenuBarControlTypeId, UIA_MenuControlTypeId,
    UIA_MenuItemControlTypeId, UIA_NamePropertyId, UIA_PaneControlTypeId,
    UIA_RadioButtonControlTypeId, UIA_ScrollPatternId, UIA_SelectionItemIsSelectedPropertyId,
    UIA_SelectionItemPatternId, UIA_SliderControlTypeId, UIA_SplitButtonControlTypeId,
    UIA_TabControlTypeId, UIA_TabItemControlTypeId, UIA_TextControlTypeId, UIA_TextPatternId,
    UIA_TogglePatternId,
    UIA_ToggleToggleStatePropertyId, UIA_ToolBarControlTypeId, UIA_TreeControlTypeId,
    UIA_TreeItemControlTypeId, UIA_ValuePatternId, UIA_ValueValuePropertyId,
    UIA_WindowControlTypeId,
};
use windows::Win32::UI::WindowsAndMessaging::{
    EnumWindows, GetClassNameW, GetForegroundWindow, GetWindowRect, GetWindowThreadProcessId,
    IsIconic, IsWindowVisible, IsZoomed, SendMessageTimeoutW, SMTO_ABORTIFHUNG, WM_GETTEXT,
};

/// Balances `CoInitializeEx`. Declared last in `Backend` so COM outlives every interface.
struct ComGuard;

impl Drop for ComGuard {
    fn drop(&mut self) {
        unsafe { CoUninitialize() };
    }
}

pub(super) struct Backend {
    element_cache: HashMap<String, (IUIAutomationElement, Rect)>,
    woken_hwnds: HashSet<isize>,
    cache_req: IUIAutomationCacheRequest,
    automation: IUIAutomation,
    _com: ComGuard,
}

fn as_hwnd(hwnd: isize) -> HWND {
    HWND(hwnd as *mut core::ffi::c_void)
}

fn or_foreground(hwnd: isize) -> HWND {
    if hwnd == 0 { unsafe { GetForegroundWindow() } } else { as_hwnd(hwnd) }
}

impl Backend {
    pub fn new() -> Result<Self> {
        let hr = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) };
        if hr.is_err() {
            return Err(anyhow!("CoInitializeEx failed: {:?}", hr));
        }
        let com = ComGuard;
        let automation: IUIAutomation = unsafe {
            CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER)
                .context("CoCreateInstance(CUIAutomation) failed")?
        };
        let cache_req = build_cache_request(&automation)?;
        Ok(Self {
            element_cache: HashMap::new(),
            woken_hwnds: HashSet::new(),
            cache_req,
            automation,
            _com: com,
        })
    }

    pub fn read_text_rows(&self, element_id: &str) -> Result<Vec<String>> {
        let (root, _) = self.element_cache.get(element_id)
            .ok_or_else(|| anyhow!("Text container is no longer available"))?;
        unsafe {
            let cond = self.automation.CreatePropertyCondition(
                UIA_ControlTypePropertyId,
                &windows::core::VARIANT::from(UIA_TextControlTypeId.0),
            )?;
            let rows = root.FindAllBuildCache(TreeScope_Subtree, &cond, &self.cache_req)?;
            let mut names = Vec::new();
            for i in 0..rows.Length()?.min(640) {
                let name = rows.GetElement(i)?.CachedName()?.to_string();
                if !name.is_empty() && name.len() <= 96 {
                    names.push(name);
                }
            }
            Ok(names)
        }
    }

    /// The whole text of a window's page or document, including what is scrolled out of view,
    /// which snapshots leave out. Uses the document's text range, or the names of the window's
    /// text controls when it has none.
    pub fn read_page(&mut self, hwnd: isize, max_chars: usize) -> Result<String> {
        let h = or_foreground(hwnd);
        if h.0.is_null() {
            return Err(anyhow!("No foreground window to read"));
        }
        let info = window_info_from_hwnd(h, true);
        if is_self_window(&info) || is_zero_uia_gpu_process(&info.process_name) {
            return Err(anyhow!("This window has no readable page text"));
        }
        if self.woken_hwnds.insert(h.0 as isize) {
            wake_chromium_accessibility(h, &info.class_name, &info.process_name);
        }
        let limit = max_chars.min(i32::MAX as usize) as i32;
        unsafe {
            let root = self.automation.ElementFromHandle(h).context("ElementFromHandle failed")?;
            let is_document = self.automation.CreatePropertyCondition(
                UIA_ControlTypePropertyId,
                &windows::core::VARIANT::from(UIA_DocumentControlTypeId.0),
            )?;
            let document = root
                .FindFirst(TreeScope_Subtree, &is_document)
                .and_then(|doc| doc.GetCurrentPatternAs::<IUIAutomationTextPattern>(UIA_TextPatternId))
                .and_then(|pattern| pattern.DocumentRange())
                .and_then(|range| range.GetText(limit))
                .map(|text| text.to_string())
                .unwrap_or_default();
            if !document.trim().is_empty() {
                return Ok(document);
            }
            let is_text = self.automation.CreatePropertyCondition(
                UIA_ControlTypePropertyId,
                &windows::core::VARIANT::from(UIA_TextControlTypeId.0),
            )?;
            let rows = root.FindAllBuildCache(TreeScope_Subtree, &is_text, &self.cache_req)?;
            let mut text = String::new();
            for i in 0..rows.Length()? {
                if text.len() >= max_chars {
                    break;
                }
                let name = rows.GetElement(i)?.CachedName()?.to_string();
                if !name.is_empty() {
                    text.push_str(&name);
                    text.push('\n');
                }
            }
            Ok(text)
        }
    }

    /// `None` captures the foreground window. `observe_only` leaves the ID bindings untouched.
    pub fn snapshot(&mut self, hwnd: Option<isize>, max_nodes: usize, observe_only: bool) -> Result<UiSnapshot> {
        let hwnd = hwnd.map_or_else(|| unsafe { GetForegroundWindow() }, as_hwnd);
        let mut scratch = HashMap::new();
        capture_window_snapshot(
            &self.automation,
            &self.cache_req,
            hwnd,
            max_nodes,
            if observe_only { &mut scratch } else { &mut self.element_cache },
            &mut self.woken_hwnds,
        )
    }

    pub fn query_focused(&mut self) -> Result<Option<UiNode>> {
        query_focused_element(&self.automation, &self.cache_req, &mut self.element_cache)
    }

    /// `0` queries the foreground window.
    pub fn query_controls(&mut self, hwnd: isize, roles: &[String], name_hint: Option<&str>, limit: usize) -> Result<Vec<UiNode>> {
        let h = or_foreground(hwnd);
        query_controls_targeted(&self.automation, &self.cache_req, h, roles, name_hint, limit, &mut self.element_cache)
    }

    pub fn query_region(&mut self, hwnd: isize, region: Rect, limit: usize) -> Result<Vec<UiNode>> {
        let h = or_foreground(hwnd);
        query_region_elements(&self.automation, &self.cache_req, h, region, limit, &mut self.element_cache)
    }

    pub fn expand_subtree(&mut self, id: &str, limit: usize) -> Result<Vec<UiNode>> {
        expand_element_subtree(&self.automation, &self.cache_req, id, limit, &mut self.element_cache)
    }

    pub fn list_browser_tabs(&self, hwnd: isize) -> Result<Vec<BrowserTab>> {
        let h = as_hwnd(hwnd);
        let win = window_info_from_hwnd(h, false);
        collect_browser_tab_elements(&self.automation, &self.cache_req, h, &win.process_name)
            .map(|items| items.into_iter().map(|(tab, _, _)| tab).collect())
    }

    pub fn activate_browser_tab(&self, hwnd: isize, queries: &[String]) -> Result<Option<BrowserTab>> {
        let h = as_hwnd(hwnd);
        let win = window_info_from_hwnd(h, false);
        activate_browser_tab_for_hwnd(&self.automation, &self.cache_req, h, &win.process_name, queries)
    }

    pub fn invoke(&self, id: &str) -> Result<UiaActionResult> {
        exec_invoke(&self.element_cache, id)
    }
    pub fn set_value(&self, id: &str, value: &str) -> Result<UiaActionResult> {
        exec_set_value(&self.element_cache, id, value)
    }
    pub fn toggle(&self, id: &str) -> Result<UiaActionResult> {
        exec_toggle(&self.element_cache, id)
    }
    pub fn select(&self, id: &str) -> Result<UiaActionResult> {
        exec_select(&self.element_cache, id)
    }
    pub fn expand(&self, id: &str, expand: bool) -> Result<UiaActionResult> {
        exec_expand(&self.element_cache, id, expand)
    }
    pub fn focus(&self, id: &str) -> Result<UiaActionResult> {
        exec_focus(&self.element_cache, id)
    }
    pub fn scroll(&self, id: &str, direction: &str) -> Result<UiaActionResult> {
        exec_scroll(&self.element_cache, id, direction)
    }
    pub fn verify_target(
        &self,
        id: &str,
        expected_role: &str,
        expected_name: &str,
        expected_rect: Rect,
    ) -> Result<TargetVerification> {
        exec_verify_target(&self.element_cache, id, expected_role, expected_name, expected_rect)
    }
    pub fn foreground_window_info(&self) -> Result<WindowInfo> {
        Ok(foreground_window().unwrap_or_default())
    }
}

pub fn foreground_window() -> Option<WindowInfo> {
    let hwnd = unsafe { GetForegroundWindow() };
    (!hwnd.0.is_null()).then(|| window_info_from_hwnd(hwnd, true))
}

fn build_cache_request(automation: &IUIAutomation) -> Result<IUIAutomationCacheRequest> {
    unsafe {
        let req = automation.CreateCacheRequest()?;
        req.SetTreeScope(TreeScope_Element)?;
        for prop in [
            UIA_NamePropertyId,
            UIA_ControlTypePropertyId,
            UIA_AutomationIdPropertyId,
            UIA_BoundingRectanglePropertyId,
            UIA_IsEnabledPropertyId,
            UIA_IsOffscreenPropertyId,
            UIA_IsPasswordPropertyId,
            UIA_HelpTextPropertyId,
            UIA_HasKeyboardFocusPropertyId,
            UIA_ValueValuePropertyId,
            UIA_ToggleToggleStatePropertyId,
            UIA_SelectionItemIsSelectedPropertyId,
            UIA_ExpandCollapseExpandCollapseStatePropertyId,
            UIA_IsInvokePatternAvailablePropertyId,
            UIA_IsValuePatternAvailablePropertyId,
            UIA_IsTogglePatternAvailablePropertyId,
            UIA_IsSelectionItemPatternAvailablePropertyId,
            UIA_IsExpandCollapsePatternAvailablePropertyId,
            UIA_IsScrollPatternAvailablePropertyId,
        ] {
            let _ = req.AddProperty(prop);
        }
        Ok(req)
    }
}

fn capture_window_snapshot(
    automation: &IUIAutomation,
    cache_req: &IUIAutomationCacheRequest,
    hwnd: HWND,
    max_nodes: usize,
    element_cache: &mut HashMap<String, (IUIAutomationElement, Rect)>,
    woken_hwnds: &mut HashSet<isize>,
) -> Result<UiSnapshot> {
    let start = Instant::now();
    let open_windows = enumerate_visible_windows();
    let win_info = window_info_from_hwnd(hwnd, true);

    if hwnd.0.is_null() {
        return Ok(UiSnapshot {
            window: win_info,
            open_windows,
            browser_tabs: Vec::new(),
            nodes: Vec::new(),
            captured_ms: start.elapsed().as_millis() as u64,
            is_sparse: true,
            ..Default::default()
        });
    }

    // 0-UIA OpenGL/Vulkan/DirectX 3D viewport apps (Blender, Unity, Godot, Unreal) have no useful
    // UIA subtree and can block `FindAllBuildCache` for 4500ms+ while rendering — return instantly (~2ms)!
    if is_zero_uia_gpu_process(&win_info.process_name) {
        return Ok(UiSnapshot {
            window: win_info,
            open_windows,
            browser_tabs: Vec::new(),
            nodes: Vec::new(),
            captured_ms: start.elapsed().as_millis() as u64,
            is_sparse: true,
            ..Default::default()
        });
    }

    // Wake Chromium / Electron / WebView2 renderer accessibility ONCE per HWND (saves round-trips!)
    let hwnd_key = hwnd.0 as isize;
    if woken_hwnds.insert(hwnd_key) {
        wake_chromium_accessibility(hwnd, &win_info.class_name, &win_info.process_name);
        if woken_hwnds.len() > 64 {
            woken_hwnds.clear();
            woken_hwnds.insert(hwnd_key);
        }
    }

    let root = unsafe {
        automation
            .ElementFromHandleBuildCache(hwnd, cache_req)
            .or_else(|_| automation.ElementFromHandle(hwnd))
            .context("ElementFromHandle failed")?
    };

    // Filter out offscreen elements in native C++ UIA BEFORE marshaling properties across COM!
    let cond = unsafe {
        automation
            .CreatePropertyCondition(
                UIA_IsOffscreenPropertyId,
                &windows::core::VARIANT::from(false),
            )
            .or_else(|_| automation.CreateTrueCondition())?
    };
    let all_elements = unsafe { root.FindAllBuildCache(TreeScope_Subtree, &cond, cache_req) };

    let mut nodes: Vec<UiNode> = Vec::new();
    element_cache.clear();

    let mut idx = 1usize;
    let mut hit_scan_cap = false;

    if let Ok(arr) = all_elements {
        let raw_len = unsafe { arr.Length().unwrap_or(0) };
        hit_scan_cap = raw_len >= 2400;
        let len = raw_len.min(2400);
        let mut filter = NodeFilter::new(max_nodes);

        for i in 0..len {
            if nodes.len() >= max_nodes {
                break;
            }
            let Ok(elem) = (unsafe { arr.GetElement(i) }) else {
                continue;
            };
            if let Some((node, rect)) = extract_node(&elem, idx, &win_info.rect) {
                if !filter.admit(&node, &nodes) {
                    continue;
                }
                element_cache.insert(node.id.clone(), (elem, rect));
                nodes.push(node);
                idx += 1;
            }
        }
    }

    // DIVE2 §Desktop: Guarantee focused control AND composer/editor inputs are NEVER starved out
    // by a giant chat sidebar or list hitting the 2400-element scan cap (e.g. WhatsApp Web!).
    if !nodes.iter().any(|n| n.has_focus) {
        if let Ok(focused) = unsafe { automation.GetFocusedElementBuildCache(cache_req) } {
            if let Some((fnode, frect)) = extract_node(&focused, idx, &win_info.rect) {
                let already = nodes
                    .iter()
                    .any(|n| n.role == fnode.role && n.rect == fnode.rect && n.name == fnode.name);
                if !already {
                    element_cache.insert(fnode.id.clone(), (focused, frect));
                    nodes.push(fnode);
                    idx += 1;
                }
            }
        }
    }
    let missing_composer =
        !nodes.iter().any(|n| matches!(n.role.as_str(), "edit" | "combo"));
    if hit_scan_cap || (missing_composer && is_browser_process(&win_info.process_name)) {
        if let Ok(cond) = build_roles_condition(automation, &["edit", "combo"]) {
            if let Ok(editors) = unsafe { root.FindAllBuildCache(TreeScope_Subtree, &cond, cache_req) } {
                let elen = unsafe { editors.Length().unwrap_or(0) }.min(32);
                for i in 0..elen {
                    let Ok(elem) = (unsafe { editors.GetElement(i) }) else {
                        continue;
                    };
                    if let Some((node, rect)) = extract_node(&elem, idx, &win_info.rect) {
                        let dup = nodes.iter().any(|n| {
                            n.role == node.role && n.rect == node.rect && n.name == node.name
                        });
                        if !dup {
                            element_cache.insert(node.id.clone(), (elem, rect));
                            nodes.push(node);
                            idx += 1;
                        }
                    }
                }
            }
        }
    }

    // Guarantee visible document links & Download buttons on heavy web portals survive the 2400-element scan cap!
    if hit_scan_cap && is_browser_process(&win_info.process_name) {
        if let Ok(cond) = build_roles_condition(automation, &["link", "btn"]) {
            if let Ok(cands) = unsafe { root.FindAllBuildCache(TreeScope_Subtree, &cond, cache_req) } {
                let clen = unsafe { cands.Length().unwrap_or(0) }.min(400);
                let mut rescued = 0usize;
                for i in 0..clen {
                    if rescued >= 20 {
                        break;
                    }
                    let Ok(elem) = (unsafe { cands.GetElement(i) }) else {
                        continue;
                    };
                    if let Some((node, rect)) = extract_node(&elem, idx, &win_info.rect) {
                        if !is_document_or_download_node(&node) {
                            continue;
                        }
                        let dup = nodes.iter().any(|n| {
                            n.role == node.role && n.rect == node.rect && n.name == node.name
                        });
                        if !dup {
                            element_cache.insert(node.id.clone(), (elem, rect));
                            nodes.push(node);
                            idx += 1;
                            rescued += 1;
                        }
                    }
                }
            }
        }
    }

    // A dialog's lower fields are pruned as off-screen, so the planner would not know
    // they exist. Name them; it can scroll to them.
    let below_fold = nodes
        .iter()
        .rev()
        .find(|n| n.role == "win" && n.rect.width() < win_info.rect.width())
        .and_then(|dialog| element_cache.get(&dialog.id))
        .map(|(dialog, _)| hidden_control_names(automation, cache_req, dialog))
        .unwrap_or_default();

    let browser_tabs = if is_browser_process(&win_info.process_name) {
        collect_browser_tab_elements_from_root(
            automation,
            cache_req,
            &root,
            hwnd.0 as isize,
            &win_info.process_name,
        )
        .map(|items| items.into_iter().map(|(tab, _, _)| tab).collect())
        .unwrap_or_default()
    } else {
        Vec::new()
    };

    let interactive_count = nodes.iter().filter(|n| n.is_interactive()).count();
    Ok(UiSnapshot {
        window: win_info,
        open_windows,
        browser_tabs,
        nodes,
        captured_ms: start.elapsed().as_millis() as u64,
        is_sparse: interactive_count < 3,
        below_fold,
        ..Default::default()
    })
}

/// Names of up to eight buttons and fields that `dialog` keeps out of view.
fn hidden_control_names(
    automation: &IUIAutomation,
    cache_req: &IUIAutomationCacheRequest,
    dialog: &IUIAutomationElement,
) -> Vec<String> {
    let mut names: Vec<String> = Vec::new();
    unsafe {
        let Ok(offscreen) = automation.CreatePropertyCondition(
            UIA_IsOffscreenPropertyId,
            &windows::core::VARIANT::from(true),
        ) else {
            return names;
        };
        let Ok(found) = dialog.FindAllBuildCache(TreeScope_Subtree, &offscreen, cache_req) else {
            return names;
        };
        for i in 0..found.Length().unwrap_or(0).min(160) {
            let Ok(elem) = found.GetElement(i) else { continue };
            let role = elem.CachedControlType().map_or("custom", |t| control_type_to_short_role(t.0));
            if !matches!(role, "btn" | "combo" | "edit" | "chk" | "rad") {
                continue;
            }
            let name = elem.CachedName().map(|n| n.to_string()).unwrap_or_default();
            let name: String = name.trim().chars().take(40).collect();
            if !name.is_empty() && !names.contains(&name) {
                names.push(name);
                if names.len() == 8 {
                    break;
                }
            }
        }
    }
    names
}

fn extract_node(elem: &IUIAutomationElement, idx: usize, win_rect: &Rect) -> Option<(UiNode, Rect)> {
    unsafe {
        let is_offscreen = elem.CachedIsOffscreen().map(|b| b.as_bool()).unwrap_or(false);
        if is_offscreen {
            return None;
        }

        let rect_raw = elem.CachedBoundingRectangle().ok()?;
        let rect = Rect {
            left: rect_raw.left,
            top: rect_raw.top,
            right: rect_raw.right,
            bottom: rect_raw.bottom,
        };
        if rect.is_empty() || rect.width() < 2 || rect.height() < 2 {
            return None;
        }
        // Clip strictly to the visible window viewport (kills scrolled off-screen React DOM nodes!)
        if !rect_intersects_viewport(&rect, win_rect) {
            return None;
        }

        let ctrl_type = elem.CachedControlType().ok()?;
        let role = control_type_to_short_role(ctrl_type.0);
        let name = elem
            .CachedName()
            .map(|b| b.to_string())
            .unwrap_or_default()
            .trim()
            .to_string();
        let automation_id = elem
            .CachedAutomationId()
            .map(|b| b.to_string())
            .unwrap_or_default()
            .trim()
            .to_string();
        let is_enabled = elem.CachedIsEnabled().map(|b| b.as_bool()).unwrap_or(true);
        let has_focus = elem
            .CachedHasKeyboardFocus()
            .map(|b| b.as_bool())
            .unwrap_or(false);

        let mut actions = Vec::new();
        if get_cached_bool(elem, UIA_IsInvokePatternAvailablePropertyId) {
            actions.push(UiAction::Invoke);
        }
        if get_cached_bool(elem, UIA_IsValuePatternAvailablePropertyId) {
            actions.push(UiAction::Value);
        }
        if get_cached_bool(elem, UIA_IsTogglePatternAvailablePropertyId) {
            actions.push(UiAction::Toggle);
        }
        if get_cached_bool(elem, UIA_IsSelectionItemPatternAvailablePropertyId) {
            actions.push(UiAction::Select);
        }
        if get_cached_bool(elem, UIA_IsExpandCollapsePatternAvailablePropertyId) {
            actions.push(UiAction::Expand);
        }
        if get_cached_bool(elem, UIA_IsScrollPatternAvailablePropertyId) && matches!(role, "list" | "tree" | "doc" | "pane") {
            actions.push(UiAction::Scroll);
        }

        let is_protected = get_cached_bool(elem, UIA_IsPasswordPropertyId)
            || (role == "edit"
                && (name.to_ascii_lowercase().contains("password")
                    || automation_id.to_ascii_lowercase().contains("password")));
        let help = get_cached_string(elem, UIA_HelpTextPropertyId).filter(|s| !s.is_empty());
        let is_nested_modal_window = ctrl_type == UIA_WindowControlTypeId
            && !name.is_empty()
            && rect.height() > 64
            && !win_rect.is_empty()
            && (rect.width() < win_rect.width().saturating_sub(48)
                || rect.height() < win_rect.height().saturating_sub(80));
        let layer = if ctrl_type == UIA_MenuControlTypeId || ctrl_type == UIA_MenuItemControlTypeId {
            Some(UiLayer::Menu)
        } else if is_nested_modal_window {
            Some(UiLayer::Dialog)
        } else {
            None
        };
        let value = if is_protected {
            None
        } else {
            get_cached_string(elem, UIA_ValueValuePropertyId).filter(|s| !s.is_empty())
        };

        let mut states = Vec::new();
        if !is_enabled {
            states.push("disabled");
        }
        if actions.contains(&UiAction::Toggle) {
            if let Some(t) = get_cached_i32(elem, UIA_ToggleToggleStatePropertyId) {
                states.push(toggle_label(t));
            }
        }
        if actions.contains(&UiAction::Select)
            && get_cached_bool(elem, UIA_SelectionItemIsSelectedPropertyId)
        {
            states.push("selected");
        }
        if actions.contains(&UiAction::Expand) {
            if let Some(e) = get_cached_i32(elem, UIA_ExpandCollapseExpandCollapseStatePropertyId) {
                if e == ExpandCollapseState_Expanded.0 {
                    states.push("expanded");
                } else if e == ExpandCollapseState_Collapsed.0 {
                    states.push("collapsed");
                }
            }
        }
        let state = if states.is_empty() {
            None
        } else {
            Some(states.join(","))
        };

        let node = UiNode {
            id: format!("e{}", idx),
            role: role.to_string(),
            name,
            automation_id,
            value,
            state,
            rect,
            actions,
            has_focus,
            is_enabled,
            layer,
            help,
            is_protected,
            runtime_id: Vec::new(),
            ..Default::default()
        };
        is_worth_showing(&node).then_some((node, rect))
    }
}

fn exec_verify_target(
    cache: &HashMap<String, (IUIAutomationElement, Rect)>,
    id: &str,
    expected_role: &str,
    expected_name: &str,
    expected_rect: Rect,
) -> Result<TargetVerification> {
    let Some((elem, _)) = cache.get(id) else {
        return Ok(TargetVerification::NotCached);
    };
    unsafe {
        let Ok(ct) = elem.CurrentControlType() else {
            return Ok(TargetVerification::StaleTarget {
                reason: format!("element '{}' is no longer alive in UIA", id),
            });
        };
        let live_role = control_type_to_short_role(ct.0);
        let live_name = elem
            .CurrentName()
            .map(|b| b.to_string())
            .unwrap_or_default()
            .trim()
            .to_string();
        let live_enabled = elem.CurrentIsEnabled().map(|b| b.as_bool()).unwrap_or(true);
        let live_offscreen = elem.CurrentIsOffscreen().map(|b| b.as_bool()).unwrap_or(false);
        let live_rect = elem
            .CurrentBoundingRectangle()
            .map(|r| Rect {
                left: r.left,
                top: r.top,
                right: r.right,
                bottom: r.bottom,
            })
            .unwrap_or_default();
        let is_protected = elem
            .GetCurrentPropertyValue(UIA_IsPasswordPropertyId)
            .ok()
            .and_then(|v| bool::try_from(&v).ok())
            .unwrap_or(false)
            || (live_role == "edit" && live_name.to_ascii_lowercase().contains("password"));

        Ok(verify_live_target(
            expected_role,
            expected_name,
            expected_rect,
            live_role,
            &live_name,
            live_rect,
            live_enabled,
            live_offscreen,
            is_protected,
        ))
    }
}

fn get_cached_bool(elem: &IUIAutomationElement, prop: windows::Win32::UI::Accessibility::UIA_PROPERTY_ID) -> bool {
    unsafe {
        elem.GetCachedPropertyValue(prop)
            .ok()
            .and_then(|v| bool::try_from(&v).ok())
            .unwrap_or(false)
    }
}

fn get_cached_i32(elem: &IUIAutomationElement, prop: windows::Win32::UI::Accessibility::UIA_PROPERTY_ID) -> Option<i32> {
    unsafe {
        elem.GetCachedPropertyValue(prop)
            .ok()
            .and_then(|v| i32::try_from(&v).ok())
    }
}

fn get_cached_string(elem: &IUIAutomationElement, prop: windows::Win32::UI::Accessibility::UIA_PROPERTY_ID) -> Option<String> {
    unsafe {
        elem.GetCachedPropertyValue(prop)
            .ok()
            .and_then(|v| BSTR::try_from(&v).ok())
            .map(|b| b.to_string().trim().to_string())
    }
}

fn control_type_to_short_role(ct: i32) -> &'static str {
    if ct == UIA_ButtonControlTypeId.0 || ct == UIA_SplitButtonControlTypeId.0 {
        "btn"
    } else if ct == UIA_EditControlTypeId.0 {
        "edit"
    } else if ct == UIA_HyperlinkControlTypeId.0 {
        "link"
    } else if ct == UIA_CheckBoxControlTypeId.0 {
        "chk"
    } else if ct == UIA_RadioButtonControlTypeId.0 {
        "rad"
    } else if ct == UIA_TabControlTypeId.0 || ct == UIA_TabItemControlTypeId.0 {
        "tab"
    } else if ct == UIA_MenuControlTypeId.0
        || ct == UIA_MenuBarControlTypeId.0
        || ct == UIA_MenuItemControlTypeId.0
    {
        "menu"
    } else if ct == UIA_ComboBoxControlTypeId.0 {
        "combo"
    } else if ct == UIA_ListControlTypeId.0 {
        "list"
    } else if ct == UIA_ListItemControlTypeId.0 || ct == UIA_DataItemControlTypeId.0 {
        "item"
    } else if ct == UIA_TreeControlTypeId.0 {
        "tree"
    } else if ct == UIA_TreeItemControlTypeId.0 {
        "item"
    } else if ct == UIA_TextControlTypeId.0 {
        "text"
    } else if ct == UIA_ImageControlTypeId.0 {
        "img"
    } else if ct == UIA_DocumentControlTypeId.0 {
        "doc"
    } else if ct == UIA_SliderControlTypeId.0 {
        "slider"
    } else if ct == UIA_WindowControlTypeId.0 {
        "win"
    } else if ct == UIA_PaneControlTypeId.0 {
        "pane"
    } else if ct == UIA_GroupControlTypeId.0 {
        "group"
    } else if ct == UIA_ToolBarControlTypeId.0 {
        "toolbar"
    } else {
        "custom"
    }
}

fn exec_invoke(
    cache: &HashMap<String, (IUIAutomationElement, Rect)>,
    id: &str,
) -> Result<UiaActionResult> {
    let (elem, rect) = cache
        .get(id)
        .ok_or_else(|| anyhow!("element '{}' not in latest UIA snapshot", id))?;
    unsafe {
        if let Ok(unk) = elem.GetCurrentPattern(UIA_InvokePatternId) {
            if let Ok(pat) = unk.cast::<IUIAutomationInvokePattern>() {
                // Bounded modal-safe invoke (inspired by vercel-labs/agent-desktop):
                // if a button opens a blocking modal dialog, return cleanly after 450ms!
                struct SendInvoke(IUIAutomationInvokePattern);
                unsafe impl Send for SendInvoke {}
                let wrapped = SendInvoke(pat);
                let (tx, rx) = std::sync::mpsc::sync_channel(1);
                let _ = std::thread::Builder::new()
                    .name("buadive-uia-invoke".into())
                    .spawn(move || {
                        let w = wrapped;
                        let _ = tx.send(w.0.Invoke());
                    });
                match rx.recv_timeout(std::time::Duration::from_millis(450)) {
                    Ok(Ok(())) => {
                        return Ok(UiaActionResult {
                            used_pattern: true,
                            message: format!("Invoked {} via UIA InvokePattern", id),
                            center: Some(rect.center()),
                        });
                    }
                    Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {
                        return Ok(UiaActionResult {
                            used_pattern: true,
                            message: format!("Dispatched {} via UIA InvokePattern (dialog/async)", id),
                            center: Some(rect.center()),
                        });
                    }
                    _ => {}
                }
            }
        }
        if let Ok(unk) = elem.GetCurrentPattern(UIA_SelectionItemPatternId) {
            if let Ok(pat) = unk.cast::<IUIAutomationSelectionItemPattern>() {
                if pat.Select().is_ok() {
                    return Ok(UiaActionResult {
                        used_pattern: true,
                        message: format!("Selected {} via UIA SelectionItemPattern", id),
                        center: Some(rect.center()),
                    });
                }
            }
        }
        if let Ok(unk) = elem.GetCurrentPattern(UIA_TogglePatternId) {
            if let Ok(pat) = unk.cast::<IUIAutomationTogglePattern>() {
                if pat.Toggle().is_ok() {
                    return Ok(UiaActionResult {
                        used_pattern: true,
                        message: format!("Toggled {} via UIA TogglePattern", id),
                        center: Some(rect.center()),
                    });
                }
            }
        }
        if let Ok(unk) = elem.GetCurrentPattern(UIA_LegacyIAccessiblePatternId) {
            if let Ok(pat) = unk.cast::<IUIAutomationLegacyIAccessiblePattern>() {
                if pat.DoDefaultAction().is_ok() {
                    return Ok(UiaActionResult {
                        used_pattern: true,
                        message: format!("Activated {} via LegacyIAccessible.DoDefaultAction", id),
                        center: Some(rect.center()),
                    });
                }
            }
        }
    }
    Ok(UiaActionResult {
        used_pattern: false,
        message: format!("Element {} has no direct invoke pattern; use coordinate click", id),
        center: Some(rect.center()),
    })
}

fn exec_set_value(
    cache: &HashMap<String, (IUIAutomationElement, Rect)>,
    id: &str,
    value: &str,
) -> Result<UiaActionResult> {
    let (elem, rect) = cache
        .get(id)
        .ok_or_else(|| anyhow!("element '{}' not in latest UIA snapshot", id))?;
    unsafe {
        let _ = elem.SetFocus();
        if let Ok(unk) = elem.GetCurrentPattern(UIA_ValuePatternId) {
            if let Ok(pat) = unk.cast::<IUIAutomationValuePattern>() {
                let bstr = BSTR::from(value);
                if pat.SetValue(&bstr).is_ok() {
                    return Ok(UiaActionResult {
                        used_pattern: true,
                        message: format!("Set value on {} via UIA ValuePattern", id),
                        center: Some(rect.center()),
                    });
                }
            }
        }
    }
    Ok(UiaActionResult {
        used_pattern: false,
        message: format!("Focused {} (ValuePattern unavailable; use keyboard typing)", id),
        center: Some(rect.center()),
    })
}

fn toggle_label(state: i32) -> &'static str {
    if state == ToggleState_On.0 {
        "checked"
    } else if state == ToggleState_Off.0 {
        "unchecked"
    } else {
        "indeterminate"
    }
}

#[test]
fn mixed_state_is_not_an_unchecked_box() {
    assert_eq!(toggle_label(ToggleState_Off.0), "unchecked");
    assert_eq!(toggle_label(ToggleState_On.0), "checked");
    assert_eq!(toggle_label(2), "indeterminate");
}

fn exec_toggle(
    cache: &HashMap<String, (IUIAutomationElement, Rect)>,
    id: &str,
) -> Result<UiaActionResult> {
    let (elem, rect) = cache
        .get(id)
        .ok_or_else(|| anyhow!("element '{}' not in latest UIA snapshot", id))?;
    unsafe {
        if let Ok(unk) = elem.GetCurrentPattern(UIA_TogglePatternId) {
            if let Ok(pat) = unk.cast::<IUIAutomationTogglePattern>() {
                let before = pat.CurrentToggleState().context("Read checkbox before toggle")?;
                pat.Toggle()?;
                // Chromium can acknowledge Toggle before the updated accessibility
                // state arrives. Poll the same element without dispatching again.
                let mut after = pat.CurrentToggleState().ok();
                for delay in [16, 32, 64, 96] {
                    if after.is_some_and(|state| state != before) {
                        break;
                    }
                    std::thread::sleep(std::time::Duration::from_millis(delay));
                    after = pat.CurrentToggleState().ok();
                }
                let message = match after {
                    Some(state) if state != before => {
                        format!("Toggled {id}: {} -> {}", toggle_label(before.0), toggle_label(state.0))
                    }
                    Some(_) => return Err(anyhow!(
                        "Toggle {id} sent but no state change verified (was {}). Inspect the exact option before saving or retrying.",
                        toggle_label(before.0)
                    )),
                    // Pages often rebuild a control when it changes, which drops the old element.
                    None => format!(
                        "Toggle {id} sent (was {}). The control was rebuilt, so confirm its state in the current DOM.",
                        toggle_label(before.0)
                    ),
                };
                return Ok(UiaActionResult {
                    used_pattern: true,
                    message,
                    center: Some(rect.center()),
                });
            }
        }
    }
    Ok(UiaActionResult {
        used_pattern: false,
        message: format!("TogglePattern unavailable on {}", id),
        center: Some(rect.center()),
    })
}

fn exec_select(
    cache: &HashMap<String, (IUIAutomationElement, Rect)>,
    id: &str,
) -> Result<UiaActionResult> {
    let (elem, rect) = cache
        .get(id)
        .ok_or_else(|| anyhow!("element '{}' not in latest UIA snapshot", id))?;
    unsafe {
        if let Ok(unk) = elem.GetCurrentPattern(UIA_SelectionItemPatternId) {
            if let Ok(pat) = unk.cast::<IUIAutomationSelectionItemPattern>() {
                pat.Select()?;
                return Ok(UiaActionResult {
                    used_pattern: true,
                    message: format!("Selected {}", id),
                    center: Some(rect.center()),
                });
            }
        }
    }
    Ok(UiaActionResult {
        used_pattern: false,
        message: format!("SelectionItemPattern unavailable on {}", id),
        center: Some(rect.center()),
    })
}

fn exec_expand(
    cache: &HashMap<String, (IUIAutomationElement, Rect)>,
    id: &str,
    expand: bool,
) -> Result<UiaActionResult> {
    let (elem, rect) = cache
        .get(id)
        .ok_or_else(|| anyhow!("element '{}' not in latest UIA snapshot", id))?;
    unsafe {
        if let Ok(unk) = elem.GetCurrentPattern(UIA_ExpandCollapsePatternId) {
            if let Ok(pat) = unk.cast::<IUIAutomationExpandCollapsePattern>() {
                if expand {
                    pat.Expand()?;
                } else {
                    pat.Collapse()?;
                }
                return Ok(UiaActionResult {
                    used_pattern: true,
                    message: format!("{} {}", if expand { "Expanded" } else { "Collapsed" }, id),
                    center: Some(rect.center()),
                });
            }
        }
    }
    Ok(UiaActionResult {
        used_pattern: false,
        message: format!("ExpandCollapsePattern unavailable on {}", id),
        center: Some(rect.center()),
    })
}

fn exec_focus(
    cache: &HashMap<String, (IUIAutomationElement, Rect)>,
    id: &str,
) -> Result<UiaActionResult> {
    let (elem, rect) = cache
        .get(id)
        .ok_or_else(|| anyhow!("element '{}' not in latest UIA snapshot", id))?;
    unsafe {
        elem.SetFocus().context("Could not focus typing target")?;
    }
    Ok(UiaActionResult {
        used_pattern: true,
        message: format!("Focused {}", id),
        center: Some(rect.center()),
    })
}

fn exec_scroll(
    cache: &HashMap<String, (IUIAutomationElement, Rect)>,
    id: &str,
    direction: &str,
) -> Result<UiaActionResult> {
    let (elem, rect) = cache
        .get(id)
        .ok_or_else(|| anyhow!("element '{}' not in latest UIA snapshot", id))?;
    let (h, v) = match direction.to_ascii_lowercase().as_str() {
        "up" => (ScrollAmount_NoAmount, ScrollAmount_LargeDecrement),
        "down" => (ScrollAmount_NoAmount, ScrollAmount_LargeIncrement),
        "left" => (ScrollAmount_LargeDecrement, ScrollAmount_NoAmount),
        "right" => (ScrollAmount_LargeIncrement, ScrollAmount_NoAmount),
        _ => (ScrollAmount_NoAmount, ScrollAmount_LargeIncrement),
    };
    unsafe {
        if let Ok(unk) = elem.GetCurrentPattern(UIA_ScrollPatternId) {
            if let Ok(pat) = unk.cast::<IUIAutomationScrollPattern>() {
                pat.Scroll(h, v)?;
                return Ok(UiaActionResult {
                    used_pattern: true,
                    message: format!("Scrolled {} {}", id, direction),
                    center: Some(rect.center()),
                });
            }
        }
    }
    Ok(UiaActionResult {
        used_pattern: false,
        message: format!("ScrollPattern unavailable on {}", id),
        center: Some(rect.center()),
    })
}

pub fn window_info_from_hwnd(hwnd: HWND, is_foreground: bool) -> WindowInfo {
    if hwnd.0.is_null() {
        return WindowInfo::default();
    }
    unsafe {
        // Non-blocking SMTO_ABORTIFHUNG WM_GETTEXT so a busy/hung window can NEVER hang BUADive!
        let mut title_buf = [0u16; 256];
        let mut copied: usize = 0;
        let ok = SendMessageTimeoutW(
            hwnd,
            WM_GETTEXT,
            WPARAM(title_buf.len()),
            LPARAM(title_buf.as_mut_ptr() as isize),
            SMTO_ABORTIFHUNG,
            30,
            Some(&mut copied),
        );
        let title = if ok.0 != 0 && copied > 0 {
            let n = copied.min(title_buf.len() - 1);
            String::from_utf16_lossy(&title_buf[..n])
        } else {
            String::new()
        };

        let mut class_buf = [0u16; 128];
        let class_len = GetClassNameW(hwnd, &mut class_buf) as usize;
        let class_name = String::from_utf16_lossy(&class_buf[..class_len]);

        let mut rect_raw = RECT::default();
        let _ = GetWindowRect(hwnd, &mut rect_raw);
        let rect = Rect {
            left: rect_raw.left,
            top: rect_raw.top,
            right: rect_raw.right,
            bottom: rect_raw.bottom,
        };

        let mut pid = 0u32;
        GetWindowThreadProcessId(hwnd, Some(&mut pid));
        let process_name = process_name_from_pid(pid);

        WindowInfo {
            hwnd: hwnd.0 as isize,
            title,
            process_name,
            class_name,
            rect,
            is_minimized: IsIconic(hwnd).as_bool(),
            is_maximized: IsZoomed(hwnd).as_bool(),
            is_foreground,
        }
    }
}

fn process_name_from_pid(pid: u32) -> String {
    if pid == 0 {
        return String::new();
    }
    unsafe {
        let Ok(handle) = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid) else {
            return String::new();
        };
        let mut buf = [0u16; 512];
        let mut size = buf.len() as u32;
        let ok = QueryFullProcessImageNameW(
            handle,
            PROCESS_NAME_WIN32,
            PWSTR(buf.as_mut_ptr()),
            &mut size,
        )
        .is_ok();
        let _ = windows::Win32::Foundation::CloseHandle(handle);
        if !ok || size == 0 {
            return String::new();
        }
        let full = String::from_utf16_lossy(&buf[..size as usize]);
        std::path::Path::new(&full)
            .file_name()
            .and_then(|f| f.to_str())
            .unwrap_or("")
            .to_string()
    }
}

fn collect_browser_tab_elements(
    automation: &IUIAutomation,
    cache_req: &IUIAutomationCacheRequest,
    hwnd: HWND,
    process_name: &str,
) -> Result<Vec<(BrowserTab, bool, IUIAutomationElement)>> {
    if hwnd.0.is_null() {
        return Ok(Vec::new());
    }
    let root = unsafe {
        automation
            .ElementFromHandleBuildCache(hwnd, cache_req)
            .or_else(|_| automation.ElementFromHandle(hwnd))
            .context("ElementFromHandle failed for browser tab scan")?
    };
    collect_browser_tab_elements_from_root(
        automation,
        cache_req,
        &root,
        hwnd.0 as isize,
        process_name,
    )
}

/// Fast shallow child walk (max depth 6, skipping web `Document` / `ArcWebContents` subtrees)
/// that reads open browser tabs from Dia/Arc (`TabListScrollViewer` -> `ListItem`) and
/// Chrome/Edge/Brave/Firefox (`TabItem`) even while the browser window is minimized or in the background.
fn collect_browser_tab_elements_from_root(
    automation: &IUIAutomation,
    cache_req: &IUIAutomationCacheRequest,
    root: &IUIAutomationElement,
    hwnd: isize,
    process_name: &str,
) -> Result<Vec<(BrowserTab, bool, IUIAutomationElement)>> {
    let true_cond = unsafe { automation.CreateTrueCondition()? };
    let mut out: Vec<(BrowserTab, bool, IUIAutomationElement)> = Vec::new();
    let mut visited = 0usize;

    fn walk(
        elem: &IUIAutomationElement,
        true_cond: &windows::Win32::UI::Accessibility::IUIAutomationCondition,
        cache_req: &IUIAutomationCacheRequest,
        hwnd: isize,
        process_name: &str,
        depth: usize,
        visited: &mut usize,
        out: &mut Vec<(BrowserTab, bool, IUIAutomationElement)>,
    ) {
        if depth > 6 || *visited > 96 || out.len() >= 48 {
            return;
        }
        *visited += 1;

        let Ok(children) = (unsafe { elem.FindAllBuildCache(TreeScope_Children, true_cond, cache_req) }) else {
            return;
        };
        let len = unsafe { children.Length().unwrap_or(0) }.min(80);
        for i in 0..len {
            let Ok(child) = (unsafe { children.GetElement(i) }) else {
                continue;
            };
            let ct = unsafe { child.CachedControlType().map(|c| c.0).unwrap_or(0) };
            if ct == UIA_DocumentControlTypeId.0
                || ct == UIA_MenuBarControlTypeId.0
                || ct == UIA_TextControlTypeId.0
                || ct == UIA_ImageControlTypeId.0
                || ct == UIA_EditControlTypeId.0
                || ct == UIA_HyperlinkControlTypeId.0
            {
                continue;
            }
            let name = unsafe { child.CachedName().map(|b| b.to_string()).unwrap_or_default() };
            let trimmed_name = name.trim();
            if trimmed_name == "ArcWebContents" {
                continue;
            }
            let aid = unsafe {
                child
                    .CachedAutomationId()
                    .map(|b| b.to_string())
                    .unwrap_or_default()
            };

            // Dia / Arc sidebar tab container: direct ListItem children are the browser's open tabs!
            if aid == "TabListScrollViewer" {
                if let Ok(tab_children) =
                    unsafe { child.FindAllBuildCache(TreeScope_Children, true_cond, cache_req) }
                {
                    let tlen = unsafe { tab_children.Length().unwrap_or(0) }.min(48);
                    for j in 0..tlen {
                        let Ok(item) = (unsafe { tab_children.GetElement(j) }) else {
                            continue;
                        };
                        let ict = unsafe { item.CachedControlType().map(|c| c.0).unwrap_or(0) };
                        if ict != UIA_ListItemControlTypeId.0 {
                            continue;
                        }
                        let tname = unsafe {
                            item.CachedName()
                                .map(|b| b.to_string())
                                .unwrap_or_default()
                                .trim()
                                .to_string()
                        };
                        if tname.is_empty() || tname.eq_ignore_ascii_case("New Tab") {
                            continue;
                        }
                        let is_selected =
                            get_cached_bool(&item, UIA_SelectionItemIsSelectedPropertyId);
                        let has_finite_rect = unsafe {
                            item.CachedBoundingRectangle()
                                .map(|r| r.right > r.left && r.bottom > r.top)
                                .unwrap_or(false)
                        };
                        out.push((
                            BrowserTab {
                                title: tname,
                                is_selected,
                                hwnd,
                                process_name: process_name.to_string(),
                            },
                            has_finite_rect,
                            item,
                        ));
                    }
                }
                continue;
            }

            // Chrome / Edge / Brave / Firefox / Opera / Vivaldi TabItem controls
            if ct == UIA_TabItemControlTypeId.0 {
                if !trimmed_name.is_empty() && !trimmed_name.eq_ignore_ascii_case("New Tab") {
                    let is_selected =
                        get_cached_bool(&child, UIA_SelectionItemIsSelectedPropertyId);
                    let has_finite_rect = unsafe {
                        child
                            .CachedBoundingRectangle()
                            .map(|r| r.right > r.left && r.bottom > r.top)
                            .unwrap_or(false)
                    };
                    out.push((
                        BrowserTab {
                            title: trimmed_name.to_string(),
                            is_selected,
                            hwnd,
                            process_name: process_name.to_string(),
                        },
                        has_finite_rect,
                        child,
                    ));
                }
                continue;
            }

            if ct == UIA_ButtonControlTypeId.0 || ct == UIA_SplitButtonControlTypeId.0 {
                continue;
            }

            walk(
                &child,
                true_cond,
                cache_req,
                hwnd,
                process_name,
                depth + 1,
                visited,
                out,
            );
        }
    }

    walk(
        root,
        &true_cond,
        cache_req,
        hwnd,
        process_name,
        0,
        &mut visited,
        &mut out,
    );

    // Prefer tabs from the currently active space/strip (finite rect) before background spaces
    out.sort_by_key(|(_, has_rect, _)| !*has_rect);
    Ok(out)
}

fn activate_browser_tab_for_hwnd(
    automation: &IUIAutomation,
    cache_req: &IUIAutomationCacheRequest,
    hwnd: HWND,
    process_name: &str,
    queries: &[String],
) -> Result<Option<BrowserTab>> {
    let tabs = collect_browser_tab_elements(automation, cache_req, hwnd, process_name)?;
    let mut best_match: Option<(usize, bool, BrowserTab, IUIAutomationElement)> = None;
    for (tab, has_rect, elem) in tabs {
        let score = score_browser_tab_match(&tab.title, queries);
        if score == 0 {
            continue;
        }
        let better = match &best_match {
            None => true,
            Some((best_score, best_rect, _, _)) => {
                score > *best_score || (score == *best_score && has_rect && !*best_rect)
            }
        };
        if better {
            best_match = Some((score, has_rect, tab, elem));
        }
    }

    let Some((_, _, tab, elem)) = best_match else {
        return Ok(None);
    };
    if tab.is_selected {
        return Ok(Some(tab));
    }

    unsafe {
        if let Ok(unk) = elem.GetCurrentPattern(UIA_SelectionItemPatternId) {
            if let Ok(pat) = unk.cast::<IUIAutomationSelectionItemPattern>() {
                if pat.Select().is_ok() {
                    return Ok(Some(tab));
                }
            }
        }
        if let Ok(unk) = elem.GetCurrentPattern(UIA_InvokePatternId) {
            if let Ok(pat) = unk.cast::<IUIAutomationInvokePattern>() {
                if pat.Invoke().is_ok() {
                    return Ok(Some(tab));
                }
            }
        }
        if let Ok(unk) = elem.GetCurrentPattern(UIA_LegacyIAccessiblePatternId) {
            if let Ok(pat) = unk.cast::<IUIAutomationLegacyIAccessiblePattern>() {
                if pat.DoDefaultAction().is_ok() {
                    return Ok(Some(tab));
                }
            }
        }
    }
    Err(anyhow!(
        "Matched browser tab '{}' but none of SelectionItem/Invoke/LegacyIAccessible succeeded",
        tab.title
    ))
}

fn role_to_control_type_id(role: &str) -> Option<i32> {
    match role.trim().to_ascii_lowercase().as_str() {
        "btn" | "button" => Some(UIA_ButtonControlTypeId.0),
        "edit" | "input" | "composer" => Some(UIA_EditControlTypeId.0),
        "combo" | "combobox" => Some(UIA_ComboBoxControlTypeId.0),
        "link" | "hyperlink" => Some(UIA_HyperlinkControlTypeId.0),
        "chk" | "checkbox" => Some(UIA_CheckBoxControlTypeId.0),
        "rad" | "radio" => Some(UIA_RadioButtonControlTypeId.0),
        "tab" | "tabitem" => Some(UIA_TabItemControlTypeId.0),
        "menu" | "menuitem" => Some(UIA_MenuItemControlTypeId.0),
        "item" | "listitem" => Some(UIA_ListItemControlTypeId.0),
        "doc" | "document" => Some(UIA_DocumentControlTypeId.0),
        "text" => Some(UIA_TextControlTypeId.0),
        "group" => Some(UIA_GroupControlTypeId.0),
        "slider" => Some(UIA_SliderControlTypeId.0),
        _ => None,
    }
}

fn build_roles_condition(
    automation: &IUIAutomation,
    roles: &[&str],
) -> Result<windows::Win32::UI::Accessibility::IUIAutomationCondition> {
    let ids: Vec<i32> = roles
        .iter()
        .filter_map(|r| role_to_control_type_id(r))
        .collect();
    if ids.is_empty() {
        return Ok(unsafe { automation.CreateTrueCondition()? });
    }
    unsafe {
        let mut cond = automation.CreatePropertyCondition(
            UIA_ControlTypePropertyId,
            &windows::core::VARIANT::from(ids[0]),
        )?;
        for &ct in &ids[1..] {
            let next = automation.CreatePropertyCondition(
                UIA_ControlTypePropertyId,
                &windows::core::VARIANT::from(ct),
            )?;
            cond = automation.CreateOrCondition(&cond, &next)?;
        }
        Ok(cond)
    }
}

fn query_focused_element(
    automation: &IUIAutomation,
    cache_req: &IUIAutomationCacheRequest,
    element_cache: &mut HashMap<String, (IUIAutomationElement, Rect)>,
) -> Result<Option<UiNode>> {
    let Ok(elem) = (unsafe { automation.GetFocusedElementBuildCache(cache_req) }) else {
        return Ok(None);
    };
    let fg = unsafe { GetForegroundWindow() };
    let win_rect = window_info_from_hwnd(fg, true).rect;
    let Some((mut node, rect)) = extract_node(&elem, 0, &win_rect) else {
        return Ok(None);
    };
    node.id = "qf0".to_string();
    element_cache.insert(node.id.clone(), (elem, rect));
    Ok(Some(node))
}

fn query_controls_targeted(
    automation: &IUIAutomation,
    cache_req: &IUIAutomationCacheRequest,
    hwnd: HWND,
    roles: &[String],
    name_hint: Option<&str>,
    limit: usize,
    element_cache: &mut HashMap<String, (IUIAutomationElement, Rect)>,
) -> Result<Vec<UiNode>> {
    if hwnd.0.is_null() {
        return Ok(Vec::new());
    }
    let win_info = window_info_from_hwnd(hwnd, true);
    if is_zero_uia_gpu_process(&win_info.process_name) {
        return Ok(Vec::new());
    }
    let root = unsafe {
        automation
            .ElementFromHandleBuildCache(hwnd, cache_req)
            .or_else(|_| automation.ElementFromHandle(hwnd))
            .context("ElementFromHandle failed for targeted query")?
    };
    let role_refs: Vec<&str> = roles.iter().map(String::as_str).collect();
    let role_cond = build_roles_condition(automation, &role_refs)?;
    let visible_cond = unsafe {
        automation
            .CreatePropertyCondition(
                UIA_IsOffscreenPropertyId,
                &windows::core::VARIANT::from(false),
            )
            .ok()
    };
    let cond = match visible_cond {
        Some(vc) => unsafe { automation.CreateAndCondition(&role_cond, &vc)? },
        None => role_cond,
    };
    let arr = unsafe { root.FindAllBuildCache(TreeScope_Subtree, &cond, cache_req)? };
    let len = unsafe { arr.Length().unwrap_or(0) }.min(400);
    let hint_low = name_hint
        .map(|h| h.trim().to_ascii_lowercase())
        .filter(|h| !h.is_empty());

    let mut out = Vec::new();
    let mut seq = 1usize;
    for i in 0..len {
        let Ok(elem) = (unsafe { arr.GetElement(i) }) else {
            continue;
        };
        let Some((mut node, rect)) = extract_node(&elem, seq, &win_info.rect) else {
            continue;
        };
        if let Some(ref hint) = hint_low {
            let matches_hint = node.name.to_ascii_lowercase().contains(hint)
                || node.automation_id.to_ascii_lowercase().contains(hint)
                || node
                    .value
                    .as_deref()
                    .is_some_and(|v| v.to_ascii_lowercase().contains(hint));
            if !matches_hint && !node.has_focus {
                continue;
            }
        }
        node.id = format!("q{seq}");
        element_cache.insert(node.id.clone(), (elem, rect));
        out.push(node);
        seq += 1;
        if out.len() >= limit.max(1) {
            break;
        }
    }
    Ok(out)
}

fn query_region_elements(
    automation: &IUIAutomation,
    cache_req: &IUIAutomationCacheRequest,
    hwnd: HWND,
    region: Rect,
    limit: usize,
    element_cache: &mut HashMap<String, (IUIAutomationElement, Rect)>,
) -> Result<Vec<UiNode>> {
    if hwnd.0.is_null() || region.is_empty() {
        return Ok(Vec::new());
    }
    let win_info = window_info_from_hwnd(hwnd, true);
    if is_zero_uia_gpu_process(&win_info.process_name) {
        return Ok(Vec::new());
    }
    let root = unsafe {
        automation
            .ElementFromHandleBuildCache(hwnd, cache_req)
            .or_else(|_| automation.ElementFromHandle(hwnd))
            .context("ElementFromHandle failed for region query")?
    };
    let cond = unsafe {
        automation
            .CreatePropertyCondition(
                UIA_IsOffscreenPropertyId,
                &windows::core::VARIANT::from(false),
            )
            .or_else(|_| automation.CreateTrueCondition())?
    };
    let arr = unsafe { root.FindAllBuildCache(TreeScope_Subtree, &cond, cache_req)? };
    let len = unsafe { arr.Length().unwrap_or(0) }.min(2400);

    let mut matched: Vec<(i64, UiNode, IUIAutomationElement, Rect)> = Vec::new();
    for i in 0..len {
        let Ok(elem) = (unsafe { arr.GetElement(i) }) else {
            continue;
        };
        let Some((node, rect)) = extract_node(&elem, (i + 1) as usize, &win_info.rect) else {
            continue;
        };
        if !rect.intersects(&region) {
            continue;
        }
        matched.push((rect.area(), node, elem, rect));
    }

    // Smallest area first so the innermost specific control under a Dive Lens circle/point wins!
    matched.sort_by_key(|(area, node, _, _)| (!node.is_interactive(), *area));
    let mut out = Vec::new();
    for (idx, (_, mut node, elem, rect)) in matched.into_iter().take(limit.max(1)).enumerate() {
        node.id = format!("l{}", idx + 1);
        element_cache.insert(node.id.clone(), (elem, rect));
        out.push(node);
    }
    Ok(out)
}

fn expand_element_subtree(
    automation: &IUIAutomation,
    cache_req: &IUIAutomationCacheRequest,
    element_id: &str,
    limit: usize,
    element_cache: &mut HashMap<String, (IUIAutomationElement, Rect)>,
) -> Result<Vec<UiNode>> {
    let (root, win_rect) = element_cache
        .get(element_id)
        .cloned()
        .ok_or_else(|| anyhow!("element '{}' not in latest UIA snapshot", element_id))?;
    let cond = unsafe { automation.CreateTrueCondition()? };
    let arr = unsafe { root.FindAllBuildCache(TreeScope_Subtree, &cond, cache_req)? };
    let len = unsafe { arr.Length().unwrap_or(0) }.min(128);
    let mut out = Vec::new();
    let mut seq = 1usize;
    for i in 0..len {
        let Ok(elem) = (unsafe { arr.GetElement(i) }) else {
            continue;
        };
        let Some((mut node, rect)) = extract_node(&elem, seq, &win_rect) else {
            continue;
        };
        node.id = format!("s{seq}");
        element_cache.insert(node.id.clone(), (elem, rect));
        out.push(node);
        seq += 1;
        if out.len() >= limit.max(1) {
            break;
        }
    }
    Ok(out)
}

pub fn enumerate_visible_windows() -> Vec<WindowInfo> {
    struct Ctx {
        fg: HWND,
        self_pid: u32,
        list: Vec<WindowInfo>,
    }

    unsafe extern "system" fn enum_proc(hwnd: HWND, lparam: LPARAM) -> BOOL {
        let ctx = unsafe { &mut *(lparam.0 as *mut Ctx) };
        if !unsafe { IsWindowVisible(hwnd) }.as_bool() {
            return BOOL(1);
        }
        let mut pid = 0u32;
        unsafe { GetWindowThreadProcessId(hwnd, Some(&mut pid)) };
        if pid == ctx.self_pid {
            return BOOL(1);
        }
        let info = window_info_from_hwnd(hwnd, hwnd == ctx.fg);
        if info.title.trim().is_empty() {
            return BOOL(1);
        }
        if info.class_name == "Progman"
            || info.class_name == "WorkerW"
            || is_self_window(&info)
        {
            return BOOL(1);
        }
        if info.rect.width() < 60 && !info.is_minimized {
            return BOOL(1);
        }
        ctx.list.push(info);
        BOOL(1)
    }

    let fg = unsafe { GetForegroundWindow() };
    let self_pid = unsafe { GetCurrentProcessId() };
    let mut ctx = Ctx {
        fg,
        self_pid,
        list: Vec::new(),
    };
    unsafe {
        let _ = EnumWindows(Some(enum_proc), LPARAM(&mut ctx as *mut Ctx as isize));
    }
    ctx.list
}

use anyhow::{anyhow, Result};
use parking_lot::Mutex;
use std::sync::atomic::{AtomicBool, AtomicIsize, AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

#[cfg(windows)]
#[path = "input/windows.rs"]
mod platform;
#[cfg(target_os = "macos")]
#[path = "input/macos.rs"]
mod platform;
#[cfg(target_os = "linux")]
#[path = "input/linux.rs"]
mod platform;

#[cfg(target_os = "linux")]
pub use platform::{independent_score_tap, independent_tap};

#[cfg(target_os = "macos")]
mod takeover;
#[cfg(target_os = "macos")]
pub use takeover::{request_takeover, request_takeover_access, start_takeover_listener};
#[cfg(target_os = "macos")]
pub use platform::type_unicode_text_interruptible;

pub use platform::{
    draw_paced, foreground_window_rect, hold_key, hover_point, manage_window_hwnd, mouse_click,
    mouse_drag_cancellable, mouse_drag_drop_tracked, mouse_multi_drag_drop_tracked, mouse_scroll,
    relative_move, send_hotkey, shell_covering, type_unicode_text, window_tap,
};

#[cfg(target_os = "macos")]
static POINTER_TAKEOVER: AtomicU64 = AtomicU64::new(0);

static SYNTHETIC_POINTER_ACTIVE: AtomicBool = AtomicBool::new(false);
static SYNTHETIC_ESCAPE_UNTIL_MS: AtomicU64 = AtomicU64::new(0);
static CONFIRM_DIALOG_HWND: AtomicIsize = AtomicIsize::new(0);
static BATCH_CURSOR_STATE: Mutex<Option<(usize, Option<(i32, i32)>)>> = Mutex::new(None);
/// Global registry of every key and mouse button currently held by BUA Dive so emergency Stop,
/// Esc, focus loss, timeout, or errors release ALL physical inputs in <1ms (DIVE2.md §Desktop).
static HELD_KEYS: Mutex<Vec<u16>> = Mutex::new(Vec::new());
static HELD_BUTTONS: Mutex<Vec<MouseButton>> = Mutex::new(Vec::new());

fn track_key_down(key: u16) {
    let mut g = HELD_KEYS.lock();
    if !g.contains(&key) {
        g.push(key);
    }
}

fn untrack_key(key: u16) {
    HELD_KEYS.lock().retain(|&k| k != key);
}

fn track_button_down(btn: MouseButton) {
    let mut g = HELD_BUTTONS.lock();
    if !g.contains(&btn) {
        g.push(btn);
    }
}

fn untrack_button(btn: MouseButton) {
    HELD_BUTTONS.lock().retain(|&b| b != btn);
}

/// Returns `(held_keys, held_mouse_buttons)` currently tracked as pressed by Dive.
pub fn held_inputs_count() -> (usize, usize) {
    (HELD_KEYS.lock().len(), HELD_BUTTONS.lock().len())
}

/// Registers or clears the active native Confirm dialog handle (DIVE3 §3.5).
/// While non-zero, synthetic mouse clicks, drags, scrolls, and keystrokes aimed at the
/// Confirm dialog (or while it holds foreground focus) are rejected so the agent can NEVER
/// click or press Enter on its own confirmation prompt.
pub fn set_confirm_dialog_hwnd(hwnd: isize) {
    CONFIRM_DIALOG_HWND.store(hwnd, Ordering::Release);
}

pub fn confirm_dialog_hwnd() -> isize {
    CONFIRM_DIALOG_HWND.load(Ordering::Acquire)
}

pub fn is_confirm_dialog_protected(hwnd: isize) -> bool {
    let active = CONFIRM_DIALOG_HWND.load(Ordering::Acquire);
    active != 0 && hwnd == active
}

pub fn ensure_not_confirm_dialog(target_hwnd: isize) -> Result<()> {
    let active = CONFIRM_DIALOG_HWND.load(Ordering::Acquire);
    if active == 0 {
        return Ok(());
    }
    if target_hwnd != 0 && target_hwnd == active {
        return Err(anyhow!(
            "Blocked: synthetic input cannot target BUA Dive's active Confirm dialog."
        ));
    }
    if crate::screenshot::foreground_hwnd() == Some(active) {
        return Err(anyhow!(
            "Blocked: synthetic input paused while BUA Dive's Confirm dialog is awaiting human approval."
        ));
    }
    Ok(())
}

/// Immediately releases EVERY key and mouse button Dive currently holds (<1 ms, never blocked
/// by cursor animation). Safe to call from Stop, Esc, focus-loss, timeout, or drop paths.
pub fn emergency_release_all_inputs() -> (usize, usize) {
    let keys: Vec<u16> = HELD_KEYS.lock().drain(..).collect();
    let buttons: Vec<MouseButton> = HELD_BUTTONS.lock().drain(..).collect();
    platform::release(&keys, &buttons);
    (keys.len(), buttons.len())
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum EaseCurve {
    #[default]
    Linear,
    EaseInOut,
}

impl EaseCurve {
    pub fn from_str_loose(s: &str) -> Self {
        match s.trim().to_ascii_lowercase().as_str() {
            "ease_in_out" | "ease-in-out" | "smooth" | "cubic" => Self::EaseInOut,
            _ => Self::Linear,
        }
    }

    pub fn eval(self, t: f64) -> f64 {
        let t = t.clamp(0.0, 1.0);
        match self {
            Self::Linear => t,
            Self::EaseInOut => {
                if t < 0.5 {
                    4.0 * t * t * t
                } else {
                    1.0 - (-2.0 * t + 2.0).powi(3) / 2.0
                }
            }
        }
    }
}

/// Enforces pointer-independent mode cleanly (DIVE2.md §Desktop): never silently moves the
/// user's physical OS mouse when `pointer_independent_mode` is enabled.
pub fn ensure_foreground_pointer_allowed(pointer_independent_mode: bool, action: &str) -> Result<()> {
    if pointer_independent_mode {
        return Err(anyhow!(
            "Pointer-independent mode is enabled: '{}' requires moving the real pointer. To allow it, turn off Keep my mouse free in Settings > Controls.",
            action
        ));
    }
    Ok(())
}

fn now_epoch_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

/// Physical pointer position on the desktop.
pub fn cursor_pos() -> Option<(i32, i32)> {
    platform::cursor_pos()
}

fn hold_synthetic_escape(ms: u64) {
    SYNTHETIC_ESCAPE_UNTIL_MS.store(now_epoch_ms().saturating_add(ms), Ordering::Release);
}

/// Returns `true` while BUADive itself is sending a synthetic `Escape` hotkey (plus a 180ms
/// settle window) so the Notch & Cursor emergency-cancel Escape pollers never self-cancel runs!
pub fn is_synthetic_escape_active() -> bool {
    now_epoch_ms() <= SYNTHETIC_ESCAPE_UNTIL_MS.load(Ordering::Acquire)
}

/// Returns `true` during synthetic save-restore pointer batches so the cursor overlay's
/// human-override detector never misinterprets our own synthetic click as user mouse motion.
pub fn is_synthetic_pointer_active() -> bool {
    SYNTHETIC_POINTER_ACTIVE.load(Ordering::Acquire)
}

/// Scoped cursor preservation across a multi-step batch (e.g. Blender `[click(viewport), hotkey("x"), hotkey("enter")]`).
/// Saves the user's physical OS cursor ONCE when entered, allows clicks inside the batch to keep
/// hover focus for subsequent hover-scoped hotkeys, and restores the user's exact physical cursor on drop!
pub struct BatchCursorScope {
    active: bool,
    #[cfg(target_os = "macos")]
    takeover: u64,
}

impl BatchCursorScope {
    pub fn enter() -> Self {
        let mut guard = BATCH_CURSOR_STATE.lock();
        match guard.as_mut() {
            Some((depth, _)) => {
                *depth += 1;
            }
            None => {
                let pt = platform::cursor_pos();
                SYNTHETIC_POINTER_ACTIVE.store(true, Ordering::Release);
                *guard = Some((1, pt));
            }
        }
        Self {
            active: true,
            #[cfg(target_os = "macos")]
            takeover: POINTER_TAKEOVER.load(Ordering::Acquire),
        }
    }
}

impl Drop for BatchCursorScope {
    fn drop(&mut self) {
        if !self.active {
            return;
        }
        let restore_pt = {
            let mut guard = BATCH_CURSOR_STATE.lock();
            if let Some((depth, pt)) = guard.as_mut() {
                if *depth > 1 {
                    *depth -= 1;
                    None
                } else {
                    let pt = *pt;
                    *guard = None;
                    SYNTHETIC_POINTER_ACTIVE.store(false, Ordering::Release);
                    pt
                }
            } else {
                None
            }
        };
        #[cfg(target_os = "macos")]
        if self.takeover != POINTER_TAKEOVER.load(Ordering::Acquire) {
            return;
        }
        if let Some((x, y)) = restore_pt {
            platform::set_cursor_pos(x, y);
        }
    }
}

struct SyntheticPointerGuard;

impl SyntheticPointerGuard {
    fn enter() -> Self {
        SYNTHETIC_POINTER_ACTIVE.store(true, Ordering::Release);
        Self
    }
}

impl Drop for SyntheticPointerGuard {
    fn drop(&mut self) {
        if BATCH_CURSOR_STATE.lock().is_none() {
            SYNTHETIC_POINTER_ACTIVE.store(false, Ordering::Release);
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WindowAction {
    Focus,
    Minimize,
    Maximize,
    Restore,
    Close,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MouseButton {
    Left,
    Middle,
    Right,
}

impl MouseButton {
    pub fn from_str_loose(s: &str) -> Self {
        match s.trim().to_ascii_lowercase().as_str() {
            "middle" | "mid" | "mmb" | "wheel" | "center" => Self::Middle,
            "right" | "rmb" => Self::Right,
            _ => Self::Left,
        }
    }

    pub fn label(&self) -> &'static str {
        match self {
            Self::Left => "left",
            Self::Middle => "middle",
            Self::Right => "right",
        }
    }
}

#[derive(Debug, Clone, Default)]
pub struct DragOptions<'a> {
    pub button: Option<MouseButton>,
    pub modifiers: Option<&'a str>,
    pub hold_ms: Option<u64>,
    pub step_ms: Option<u64>,
    pub steps: Option<i32>,
    /// Optional total timed duration (ms) for bounded eased drags (DIVE2.md §Desktop).
    pub duration_ms: Option<u64>,
    /// Easing curve for timed drags (`Linear` or `EaseInOut`).
    pub easing: EaseCurve,
    /// Use pure relative `MOUSEEVENTF_MOVE` deltas while button is held (essential for
    /// Blender/3D viewport Continuous Grab orbit, pan, zoom, and camera rotation).
    pub relative: bool,
}

/// Splits a total `(dx, dy)` drag into `steps` integer relative deltas whose exact sum equals `(dx, dy)`.
pub fn compute_relative_drag_steps(total_dx: i32, total_dy: i32, steps: i32) -> Vec<(i32, i32)> {
    compute_eased_relative_steps(total_dx, total_dy, steps, EaseCurve::Linear)
}

/// Splits `(total_dx, total_dy)` along `easing` while preserving the EXACT integer total sum.
pub fn compute_eased_relative_steps(
    total_dx: i32,
    total_dy: i32,
    steps: i32,
    easing: EaseCurve,
) -> Vec<(i32, i32)> {
    let n = steps.max(1);
    let mut out = Vec::with_capacity(n as usize);
    let mut acc_x = 0i32;
    let mut acc_y = 0i32;
    for i in 1..=n {
        let u = easing.eval(i as f64 / n as f64);
        let target_x = if i == n {
            total_dx
        } else {
            ((total_dx as f64) * u).round() as i32
        };
        let target_y = if i == n {
            total_dy
        } else {
            ((total_dy as f64) * u).round() as i32
        };
        out.push((target_x - acc_x, target_y - acc_y));
        acc_x = target_x;
        acc_y = target_y;
    }
    out
}

pub fn mouse_drag(window: isize, fx: i32, fy: i32, tx: i32, ty: i32) -> Result<()> {
    mouse_drag_ext(window, fx, fy, tx, ty, &DragOptions::default())
}

/// Full-featured Win32 hardware hold-and-drag supporting Left/Middle/Right buttons, modifier
/// keys (`shift`, `ctrl`, `alt`), frame-paced holds, and Continuous-Grab-safe relative motion
/// (critical for Blender 3D Viewport orbit/pan/zoom and gizmo manipulation).
pub fn mouse_drag_ext(
    window: isize,
    fx: i32,
    fy: i32,
    tx: i32,
    ty: i32,
    opts: &DragOptions<'_>,
) -> Result<()> {
    mouse_drag_ext_tracked(window, fx, fy, tx, ty, opts, None)
}

pub fn mouse_drag_ext_tracked(
    window: isize,
    fx: i32,
    fy: i32,
    tx: i32,
    ty: i32,
    opts: &DragOptions<'_>,
    cursor: Option<&crate::CursorAnimator>,
) -> Result<()> {
    mouse_drag_cancellable(window, fx, fy, tx, ty, opts, cursor, || false)
}

/// Full Windows OLE-compatible drag-and-drop across the same window OR two different windows
/// (e.g. grabbing a document from File Explorer and dropping it into Google Drive / Discord in
/// Chrome/Dia — even when both windows are overlapping/maximized!).
///
/// Raises `dst_hwnd` with `SWP_NOACTIVATE` *after* crossing Windows' `SM_CXDRAG` threshold so
/// Explorer keeps OLE `DoDragDrop` capture active while the destination window receives clean
/// `DragEnter`/`DragOver`/`Drop` events!
pub fn mouse_drag_drop(
    src_hwnd: isize,
    fx: i32,
    fy: i32,
    dst_hwnd: Option<isize>,
    tx: i32,
    ty: i32,
) -> Result<()> {
    mouse_drag_drop_tracked(src_hwnd, fx, fy, dst_hwnd, tx, ty, None)
}

/// Draws one or more multi-point freehand strokes or smooth Catmull-Rom curves on a canvas
/// (MS Paint, Excalidraw, Krita, Figma, etc.) inside a single atomic cursor-preserving batch.
pub fn mouse_draw_strokes(
    window: isize,
    strokes: &[Vec<(i32, i32)>],
    smooth: bool,
) -> Result<usize> {
    mouse_draw_strokes_tracked(window, strokes, smooth, None)
}

pub fn mouse_draw_strokes_tracked(
    window: isize,
    strokes: &[Vec<(i32, i32)>],
    smooth: bool,
    cursor: Option<&crate::CursorAnimator>,
) -> Result<usize> {
    draw_paced(window, strokes, smooth, cursor, false, || false)
}

/// Subdivides a polyline so consecutive points are spaced at most `max_step_px` apart.
pub fn subdivide_polyline(pts: &[(i32, i32)], max_step_px: f64) -> Vec<(i32, i32)> {
    if pts.len() < 2 {
        return pts.to_vec();
    }
    let step_px = max_step_px.max(4.0);
    let mut out = Vec::with_capacity(pts.len() * 2);
    out.push(pts[0]);
    for win in pts.windows(2) {
        let (x0, y0) = win[0];
        let (x1, y1) = win[1];
        let dist = ((x1 - x0) as f64).hypot((y1 - y0) as f64);
        let n = ((dist / step_px).ceil() as usize).clamp(1, 80);
        for i in 1..=n {
            let t = i as f64 / n as f64;
            let ix = (x0 as f64 + (x1 - x0) as f64 * t).round() as i32;
            let iy = (y0 as f64 + (y1 - y0) as f64 * t).round() as i32;
            if out.last().copied() != Some((ix, iy)) {
                out.push((ix, iy));
            }
        }
    }
    out
}

/// Smooth centripetal Catmull-Rom spline resampling for organic Paint/canvas strokes (clouds,
/// birds, hills, trees, waves, handwriting).
pub fn catmull_rom_resample(pts: &[(i32, i32)], spacing_px: f64) -> Vec<(i32, i32)> {
    if pts.len() < 3 {
        return subdivide_polyline(pts, spacing_px);
    }
    let step_px = spacing_px.max(4.0);
    let mut out = Vec::with_capacity(pts.len() * 6);
    out.push(pts[0]);
    let n = pts.len();
    for i in 0..(n - 1) {
        let p0 = if i == 0 { pts[0] } else { pts[i - 1] };
        let p1 = pts[i];
        let p2 = pts[i + 1];
        let p3 = if i + 2 >= n { pts[n - 1] } else { pts[i + 2] };
        let chord = ((p2.0 - p1.0) as f64).hypot((p2.1 - p1.1) as f64);
        let segs = ((chord / step_px).ceil() as usize).clamp(4, 32);
        for s in 1..=segs {
            let t = s as f64 / segs as f64;
            let t2 = t * t;
            let t3 = t2 * t;
            let eval = |a: i32, b: i32, c: i32, d: i32| -> i32 {
                let v = 0.5
                    * ((2.0 * b as f64)
                        + (-a as f64 + c as f64) * t
                        + (2.0 * a as f64 - 5.0 * b as f64 + 4.0 * c as f64 - d as f64) * t2
                        + (-a as f64 + 3.0 * b as f64 - 3.0 * c as f64 + d as f64) * t3);
                v.round() as i32
            };
            let pt = (eval(p0.0, p1.0, p2.0, p3.0), eval(p0.1, p1.1, p2.1, p3.1));
            if out.last().copied() != Some(pt) {
                out.push(pt);
            }
        }
    }
    out
}

/// Generates a closed smooth circle/ellipse polyline around `(cx, cy)`.
pub fn generate_ellipse_points(cx: i32, cy: i32, rx: i32, ry: i32, segments: usize) -> Vec<(i32, i32)> {
    let segs = segments.clamp(12, 96);
    (0..=segs)
        .map(|i| {
            let theta = 2.0 * std::f64::consts::PI * (i as f64) / (segs as f64);
            (
                (cx as f64 + (rx as f64) * theta.cos()).round() as i32,
                (cy as f64 + (ry as f64) * theta.sin()).round() as i32,
            )
        })
        .collect()
}

/// Generates an arc polyline from `start_deg` to `end_deg` (0° = right, 90° = down, -90° = up).
pub fn generate_arc_points(
    cx: i32,
    cy: i32,
    rx: i32,
    ry: i32,
    start_deg: f64,
    end_deg: f64,
    segments: usize,
) -> Vec<(i32, i32)> {
    let segs = segments.clamp(6, 72);
    let a0 = start_deg.to_radians();
    let a1 = end_deg.to_radians();
    (0..=segs)
        .map(|i| {
            let theta = a0 + (a1 - a0) * (i as f64) / (segs as f64);
            (
                (cx as f64 + (rx as f64) * theta.cos()).round() as i32,
                (cy as f64 + (ry as f64) * theta.sin()).round() as i32,
            )
        })
        .collect()
}

/// Generates a closed N-pointed star polyline around `(cx, cy)`.
pub fn generate_star_points(cx: i32, cy: i32, r_outer: i32, r_inner: i32, tips: usize) -> Vec<(i32, i32)> {
    let n = tips.clamp(3, 16);
    let total = n * 2;
    let mut pts = Vec::with_capacity(total + 1);
    for i in 0..=total {
        let r = if i % 2 == 0 { r_outer as f64 } else { r_inner as f64 };
        let theta = -std::f64::consts::FRAC_PI_2 + std::f64::consts::PI * (i as f64) / (n as f64);
        pts.push((
            (cx as f64 + r * theta.cos()).round() as i32,
            (cy as f64 + r * theta.sin()).round() as i32,
        ));
    }
    pts
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn parses_mouse_buttons_and_exact_relative_drag_deltas() {
        assert_eq!(MouseButton::from_str_loose("middle"), MouseButton::Middle);
        assert_eq!(MouseButton::from_str_loose("MMB"), MouseButton::Middle);
        assert_eq!(MouseButton::from_str_loose("wheel"), MouseButton::Middle);
        assert_eq!(MouseButton::from_str_loose("right"), MouseButton::Right);
        assert_eq!(MouseButton::from_str_loose("left"), MouseButton::Left);

        let steps = compute_relative_drag_steps(247, -113, 30);
        assert_eq!(steps.len(), 30);
        let sum_x: i32 = steps.iter().map(|p| p.0).sum();
        let sum_y: i32 = steps.iter().map(|p| p.1).sum();
        assert_eq!((sum_x, sum_y), (247, -113));
    }

    #[test]
    fn generates_smooth_curves_ellipses_and_stars_for_paint() {
        let curve = catmull_rom_resample(&[(100, 100), (150, 60), (200, 100), (250, 60)], 10.0);
        assert!(curve.len() >= 15);
        assert_eq!(curve.first().copied(), Some((100, 100)));
        assert_eq!(curve.last().copied(), Some((250, 60)));

        let oval = generate_ellipse_points(500, 500, 80, 60, 24);
        assert_eq!(oval.len(), 25);
        assert_eq!(oval.first(), oval.last());

        let star = generate_star_points(500, 500, 60, 25, 5);
        assert_eq!(star.len(), 11);
        assert_eq!(star.first(), star.last());
    }

    #[test]
    fn eased_relative_steps_preserve_exact_total_and_pointer_guard_blocks_independent_mode() {
        let steps = compute_eased_relative_steps(317, -149, 28, EaseCurve::EaseInOut);
        assert_eq!(steps.len(), 28);
        assert_eq!(steps.iter().map(|p| p.0).sum::<i32>(), 317);
        assert_eq!(steps.iter().map(|p| p.1).sum::<i32>(), -149);
        assert_eq!(EaseCurve::from_str_loose("ease_in_out"), EaseCurve::EaseInOut);

        assert!(ensure_foreground_pointer_allowed(true, "drag").is_err());
        assert!(ensure_foreground_pointer_allowed(false, "drag").is_ok());

        // Registry tracking + emergency release leaves zero held inputs
        let shift = if cfg!(windows) { 0x10 } else { 56 };
        track_key_down(shift);
        track_button_down(MouseButton::Middle);
        assert_eq!(held_inputs_count(), (1, 1));
        let released = emergency_release_all_inputs();
        assert_eq!(released, (1, 1));
        assert_eq!(held_inputs_count(), (0, 0));
    }
    #[test]
    fn split_combo_normalizes_w3c_arrow_and_navigation_aliases() {
        assert_eq!(split_combo("arrowleft").unwrap(), vec!["left"]);
        assert_eq!(split_combo("ArrowRight").unwrap(), vec!["right"]);
        assert_eq!(split_combo("ctrl+arrow_up").unwrap(), vec!["ctrl", "up"]);
        assert_eq!(split_combo("shift+arrowdown").unwrap(), vec!["shift", "down"]);
        assert_eq!(split_combo("spacebar").unwrap(), vec!["space"]);
        assert_eq!(split_combo("ctrl+page_down").unwrap(), vec!["ctrl", "pagedown"]);
    }
}

/// Normalizes common W3C/LLM key aliases (`arrowleft`, `arrow_up`, `spacebar`, `page_down`)
/// into the canonical short key names supported on Windows, macOS, and Linux.
fn normalize_key_alias(raw: &str) -> String {
    match raw {
        "arrowleft" | "arrow_left" | "leftarrow" => "left".to_string(),
        "arrowright" | "arrow_right" | "rightarrow" => "right".to_string(),
        "arrowup" | "arrow_up" | "uparrow" => "up".to_string(),
        "arrowdown" | "arrow_down" | "downarrow" => "down".to_string(),
        "spacebar" => "space".to_string(),
        "page_up" => "pageup".to_string(),
        "page_down" => "pagedown".to_string(),
        other => other.to_string(),
    }
}

/// Splits `"ctrl+shift+["` or `"ctrl++"` into normalized lowercase key names.
fn split_combo(combo: &str) -> Result<Vec<String>> {
    let trimmed = combo.trim();
    if trimmed.is_empty() {
        return Err(anyhow!("empty hotkey"));
    }
    let mut parts: Vec<String> = Vec::new();
    if trimmed == "+" {
        parts.push("+".to_string());
    } else if let Some(prefix) = trimmed.strip_suffix("++") {
        for p in prefix
            .split('+')
            .map(|s| s.trim().to_ascii_lowercase())
            .filter(|s| !s.is_empty())
        {
            parts.push(normalize_key_alias(&p));
        }
        parts.push("+".to_string());
    } else {
        for p in trimmed
            .split('+')
            .map(|s| s.trim().to_ascii_lowercase())
            .filter(|s| !s.is_empty())
        {
            parts.push(normalize_key_alias(&p));
        }
    }
    if parts.is_empty() {
        return Err(anyhow!("empty hotkey"));
    }
    Ok(parts)
}

pub fn focus_window_by_hwnd(hwnd_raw: isize) -> Result<()> {
    manage_window_hwnd(hwnd_raw, WindowAction::Focus)
}

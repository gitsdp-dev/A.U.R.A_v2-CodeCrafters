#[path = "wayland.rs"]
mod wayland;
use super::*;
use crate::screenshot::DESKTOP;
use anyhow::{bail, ensure};
use serde_json::json;
use std::time::{Duration, Instant};
use wayland::Event;

fn pause(ms: u64) {
    std::thread::sleep(Duration::from_millis(ms))
}
fn require_access() -> Result<()> {
    ensure!(confirm_dialog_hwnd() == 0, "Confirmation pending");
    Ok(())
}
fn parse_keys(combo: &str) -> Result<Vec<u16>> {
    DESKTOP.call(json!(["keys", split_combo(combo)?]))
}
pub(super) fn cursor_pos() -> Option<(i32, i32)> {
    DESKTOP.call(json!(["position"])).ok().flatten()
}
pub(super) fn set_cursor_pos(x: i32, y: i32) {
    let _ = move_to(x, y);
}
fn move_to(x: i32, y: i32) -> Result<()> {
    require_access()?;
    if wayland::send(Event::Absolute(x, y))? {
        return Ok(());
    }
    DESKTOP.call(json!(["move", x, y]))
}
fn key_event(key: u16, down: bool) -> Result<()> {
    if wayland::send(Event::Key(key, down))? {
        return Ok(());
    }
    DESKTOP.call(json!(["key", key, down]))
}
fn button_event(btn: MouseButton, down: bool) -> Result<()> {
    let code = match btn {
        MouseButton::Left => 1,
        MouseButton::Middle => 2,
        MouseButton::Right => 3,
    };
    if wayland::send(Event::Button([0, 272, 274, 273][code], down))? {
        return Ok(());
    }
    DESKTOP.call(json!(["button", code, down]))
}
pub(super) fn release(keys: &[u16], buttons: &[MouseButton]) {
    for &b in buttons.iter().rev() {
        let _ = button_event(b, false);
    }
    for &k in keys.iter().rev() {
        let _ = key_event(k, false);
    }
}
#[derive(Default)]
struct HeldKeys(Vec<u16>);
impl HeldKeys {
    fn press(keys: Vec<u16>) -> Result<Self> {
        let mut held = Self::default();
        for k in keys {
            require_access()?;
            if k == 1 {
                hold_synthetic_escape(450);
            }
            track_key_down(k);
            held.0.push(k);
            key_event(k, true)?;
            if matches!(k, 29 | 42 | 54 | 56 | 97 | 125 | 126) {
                pause(10);
            }
        }
        Ok(held)
    }
}
impl Drop for HeldKeys {
    fn drop(&mut self) {
        release(&self.0, &[]);
        for &k in &self.0 {
            untrack_key(k);
        }
    }
}
struct Held {
    button: MouseButton,
    _keys: HeldKeys,
}
impl Held {
    fn press(button: MouseButton, _x: i32, _y: i32, keys: Vec<u16>) -> Result<Self> {
        require_access()?;
        let held = Self {
            button,
            _keys: HeldKeys::press(keys)?,
        };
        track_button_down(button);
        button_event(button, true)?;
        Ok(held)
    }
    fn drag(&mut self, x: i32, y: i32) -> Result<()> {
        ensure!(
            HELD_BUTTONS.lock().contains(&self.button),
            "Gesture stopped"
        );
        move_to(x, y)
    }
}
impl Drop for Held {
    fn drop(&mut self) {
        release(&[], &[self.button]);
        untrack_button(self.button)
    }
}

fn check_target(expected: isize, x: i32, y: i32) -> Result<()> {
    require_access()?;
    if expected != 0 {
        let win =
            buadive_uia::window_info(expected).ok_or_else(|| anyhow!("Target window closed"))?;
        ensure!(
            !buadive_uia::is_self_window(&win)
                && (win.rect.is_empty() || win.rect.contains_point(x, y)),
            "Point outside target window"
        );
    }
    Ok(())
}
fn focus_if_given(window: isize) -> Result<()> {
    if window != 0 {
        focus_window_by_hwnd(window)?;
    }
    Ok(())
}
/// Panels are not clicked through by mistake here; see the Windows version.
pub fn shell_covering(_window: isize, _x: i32, _y: i32) -> Option<(i32, i32, i32, i32)> {
    None
}
pub fn mouse_click(window: isize, x: i32, y: i32, right: bool, double: bool) -> Result<()> {
    check_target(window, x, y)?;
    focus_if_given(window)?;
    let _restore = RestorePointer::new();
    move_to(x, y)?;
    for _ in 0..if double { 2 } else { 1 } {
        let _held = Held::press(
            if right {
                MouseButton::Right
            } else {
                MouseButton::Left
            },
            x,
            y,
            vec![],
        )?;
        pause(12);
    }
    Ok(())
}
pub fn mouse_scroll(window: isize, (x, y): (i32, i32), direction: &str, ticks: i32) -> Result<()> {
    let (axis, sign) = match direction {
        "up" => (0, -1),
        "down" => (0, 1),
        "left" => (1, -1),
        "right" => (1, 1),
        _ => bail!("Invalid scroll direction"),
    };
    check_target(window, x, y)?;
    focus_if_given(window)?;
    let _restore = RestorePointer::new();
    move_to(x, y)?;
    let count = ticks.clamp(1, 12);
    for i in 0..count {
        if !wayland::send(Event::Scroll(axis, sign))? {
            DESKTOP.call::<()>(json!(["scroll", axis, sign]))?;
        }
        if i + 1 < count {
            pause(8);
        }
    }
    Ok(())
}
pub fn send_hotkey(combo: &str) -> Result<()> {
    require_access()?;
    let _keys = HeldKeys::press(parse_keys(combo)?)?;
    pause(14);
    Ok(())
}
pub fn type_unicode_text(text: &str) -> Result<()> {
    require_access()?;
    crate::clipboard_write_text(text)?;
    send_hotkey("ctrl+v")
}
pub fn manage_window_hwnd(hwnd: isize, action: WindowAction) -> Result<()> {
    require_access()?;
    ensure!(hwnd != 0, "Invalid window handle");
    if let Some(keys) = buadive_uia::manage_window(hwnd, &format!("{action:?}"))? {
        ensure!(
            crate::screenshot::foreground_hwnd() == Some(hwnd),
            "Focus changed before window shortcut"
        );
        send_hotkey(&keys)?;
    }
    Ok(())
}
/// Stops a held gesture on cancel, or when another app comes to the front.
struct Watch<F> {
    app: Option<i32>,
    cancelled: F,
}

impl<F: Fn() -> bool> Watch<F> {
    fn new(window: isize, cancelled: F) -> Self {
        Self {
            app: (window != 0).then_some((window >> 16) as i32),
            cancelled,
        }
    }

    fn check(&self, action: &str) -> Result<()> {
        if (self.cancelled)() {
            bail!("{action} cancelled by user");
        }
        if self.app.is_some()
            && buadive_uia::foreground_window()
                .map(|w| (w.hwnd >> 16) as i32)
                .is_some_and(|front| Some(front) != self.app)
        {
            bail!("Target app lost focus during {action}; released held inputs");
        }
        Ok(())
    }
}

/// Puts the pointer back unless a surrounding batch will do it.
struct RestorePointer(
    Option<(i32, i32)>,
    #[allow(dead_code)] SyntheticPointerGuard,
);

impl RestorePointer {
    fn new() -> Self {
        let in_batch = BATCH_CURSOR_STATE.lock().is_some();
        Self(
            if in_batch { None } else { cursor_pos() },
            SyntheticPointerGuard::enter(),
        )
    }
}

impl Drop for RestorePointer {
    fn drop(&mut self) {
        if let Some((x, y)) = self.0 {
            std::thread::sleep(Duration::from_millis(20));
            set_cursor_pos(x, y);
        }
    }
}

static TOUCH: buadive_core::linux::Worker =
    buadive_core::linux::Worker::new(include_str!("touch.py"), 4);

/// A touch contact is independent of the Wayland mouse. Prepare may wait for
/// hotplug. If this future is cancelled during that wait no input is dispatched.
pub async fn independent_tap(
    window: &buadive_uia::WindowInfo, x: i32, y: i32, cancelled: impl Fn() -> bool,
) -> Result<()> {
    let r = window.rect;
    ensure!(window.hwnd != 0 && window.is_foreground && !buadive_uia::is_self_window(window)
        && r.contains_point(x, y), "Independent tap needs the active window");
    require_access()?;
    ensure!(!cancelled(), "Cancelled by user");
    let request = json!(["prepare", window.hwnd, window.title,
        [r.left, r.top, r.width(), r.height()], x, y]);
    let ticket = tokio::task::spawn_blocking(move || TOUCH.call::<u64>(request)).await??;
    require_access()?;
    ensure!(!cancelled(), "Cancelled by user");
    TOUCH.call(json!(["tap", ticket]))
}

/// One independent contact on a pinned, score-bearing game surface. No queued
/// inputs: dropping the future during hotplug/capture leaves only an expiring
/// ticket. The caller must verify the live score and the centered BGRA crop
/// (144x144) immediately before each commit, including the first contact.
pub async fn independent_score_tap(
    window: &buadive_uia::WindowInfo, x: i32, y: i32, address: &str,
    wait_for_change: Option<u64>,
    confirm: impl FnOnce(u64, &[u8]) -> Result<bool>,
) -> Result<(String, bool)> {
    let r = window.rect;
    let radius = 180.min(x - r.left).min(r.right - x).min(y - r.top).min(r.bottom - y);
    ensure!(window.hwnd != 0 && window.is_foreground && !buadive_uia::is_self_window(window)
        && radius >= 96, "Game target outside the active window");
    require_access()?;
    let request = json!(["prepare", window.hwnd, window.title,
        [r.left, r.top, r.width(), r.height()], x, y, address, wait_for_change]);
    let capture = move || crate::screenshot::capture_scaled_bgra(
        None, x - radius, y - radius, radius * 2, radius * 2, 144, 144,
    );
    for attempt in 0..2 {
        // Overlap compositor checks with the small visual crop during a burst.
        // On first use wait for hotplug, and on an idle score skip capture.
        let parallel = !address.is_empty() && wait_for_change.is_none() && attempt == 0;
        let start = Instant::now();
        let image = parallel.then(|| tokio::task::spawn_blocking(capture));
        let req = request.clone();
        let (ticket, pinned, score) = tokio::task::spawn_blocking(move ||
            TOUCH.call::<(u64, String, u64)>(req)).await??;
        if ticket == 0 {
            ensure!(!confirm(score, &[])?, "No contact authorized during score poll");
            return Ok((pinned, false));
        }
        let since = if parallel { start } else { Instant::now() };
        let pixels = image.unwrap_or_else(|| tokio::task::spawn_blocking(capture)).await??;
        // A slow frame must never queue a late tap. Revalidate once before
        // asking for permission. Never retry a commit, even if delivery fails.
        if since.elapsed() >= Duration::from_millis(105) {
            continue;
        }
        require_access()?;
        let commit = confirm(score, &pixels)?;
        if commit {
            TOUCH.call::<()>(json!(["tap", ticket]))?;
        }
        return Ok((pinned, commit));
    }
    bail!("Game frames were too slow to confirm a fresh target")
}

pub fn window_tap(window: isize, x: i32, y: i32) -> Result<()> {
    if window == 0 || crate::screenshot::foreground_hwnd() != Some(window) {
        bail!("Target window changed before tap.");
    }
    mouse_click(window, x, y, false, false)
}

pub fn hover_point(window: isize, x: i32, y: i32) -> Result<()> {
    check_target(window, x, y)?;
    focus_if_given(window)?;
    move_to(x, y)?;
    pause(5);
    Ok(())
}

/// Bounded, focus-monitored, cancellable drag gesture with tracked input cleanup.
pub fn mouse_drag_cancellable<F: Fn() -> bool>(
    window: isize,
    fx: i32,
    fy: i32,
    tx: i32,
    ty: i32,
    opts: &DragOptions<'_>,
    cursor: Option<&crate::CursorAnimator>,
    cancelled: F,
) -> Result<()> {
    let button = opts.button.unwrap_or(MouseButton::Left);
    let relative = opts.relative || button == MouseButton::Middle;
    check_target(window, fx, fy)?;
    if !relative && button == MouseButton::Left {
        check_target(window, tx, ty)?;
    }
    let keys = match opts.modifiers.map(str::trim).filter(|s| !s.is_empty()) {
        Some(m) => parse_keys(m)?,
        None => Vec::new(),
    };
    focus_if_given(window)?;

    let slow = relative || button != MouseButton::Left || !keys.is_empty();
    let hold_ms = opts
        .hold_ms
        .unwrap_or(if slow { 36 } else { 14 })
        .clamp(6, 500);
    let distance = ((tx - fx) as f64).hypot((ty - fy) as f64);
    let steps = opts
        .steps
        .unwrap_or(((distance / 12.0).ceil() as i32).clamp(12, 48))
        .clamp(4, 120);
    let step_ms = match opts.duration_ms {
        Some(total) => (total.clamp(20, 4000) / steps as u64).clamp(2, 60),
        None => opts.step_ms.unwrap_or(8).clamp(1, 50),
    };
    let watch = Watch::new(window, cancelled);

    let _restore = RestorePointer::new();
    move_to(fx, fy)?;
    pause(18);
    let mut held = Held::press(button, fx, fy, keys)?;
    pause(hold_ms);
    let (mut x, mut y) = (fx, fy);
    for (dx, dy) in compute_eased_relative_steps(tx - fx, ty - fy, steps, opts.easing) {
        watch.check("drag")?;
        (x, y) = (x + dx, y + dy);
        if relative {
            motion(dx, dy)?;
        } else {
            held.drag(x, y)?;
        }
        if let Some(c) = cursor {
            c.follow(x, y);
        }
        pause(step_ms);
    }
    pause(24);
    drop(held);
    pause(16);
    Ok(())
}

/// Holds a key combination for `duration_ms`, clamped to 20..=5000. Returns the time held.
pub fn hold_key<F: Fn() -> bool>(
    window: isize,
    combo: &str,
    duration_ms: u64,
    cancelled: F,
) -> Result<u64> {
    let keys = parse_keys(combo)?;
    require_access()?;
    focus_if_given(window)?;
    let watch = Watch::new(window, cancelled);
    let started = Instant::now();
    let target = Duration::from_millis(duration_ms.clamp(20, 5000));
    let _held = HeldKeys::press(keys)?;
    while started.elapsed() < target {
        watch.check("hold_key")?;
        std::thread::sleep(
            target
                .saturating_sub(started.elapsed())
                .min(Duration::from_millis(12)),
        );
    }
    Ok(started.elapsed().as_millis() as u64)
}

/// Moves the pointer by `(dx, dy)` without holding a button, for 3D look and hover.
pub fn relative_move<F: Fn() -> bool>(
    window: isize,
    dx: i32,
    dy: i32,
    duration_ms: u64,
    easing: EaseCurve,
    cancelled: F,
) -> Result<()> {
    if dx == 0 && dy == 0 {
        return Ok(());
    }
    require_access()?;
    focus_if_given(window)?;
    let watch = Watch::new(window, cancelled);
    let _guard = SyntheticPointerGuard::enter();
    let duration = duration_ms.clamp(16, 4000);
    let steps = ((duration / 8) as i32).clamp(4, 120);
    let step_ms = (duration / steps as u64).clamp(2, 40);
    for delta in compute_eased_relative_steps(dx, dy, steps, easing) {
        watch.check("relative_move")?;
        motion(delta.0, delta.1)?;
        pause(step_ms);
    }
    Ok(())
}

/// Drags an item within one window or into another one, which is raised once the drag has begun.
pub fn mouse_drag_drop_tracked(
    src_hwnd: isize,
    fx: i32,
    fy: i32,
    dst_hwnd: Option<isize>,
    tx: i32,
    ty: i32,
    cursor: Option<&crate::CursorAnimator>,
) -> Result<()> {
    check_target(src_hwnd, fx, fy)?;
    focus_if_given(src_hwnd)?;
    let _restore = RestorePointer::new();
    move_to(fx, fy)?;
    pause(18);
    let mut held = Held::press(MouseButton::Left, fx, fy, Vec::new())?;
    pause(120);

    let mut glide =
        |(ax, ay): (i32, i32), (bx, by): (i32, i32), steps: i32, ms: u64| -> Result<()> {
            for i in 1..=steps {
                let (x, y) = (ax + (bx - ax) * i / steps, ay + (by - ay) * i / steps);
                held.drag(x, y)?;
                if let Some(c) = cursor {
                    c.follow(x, y);
                }
                pause(ms);
            }
            Ok(())
        };
    let distance = ((tx - fx) as f64).hypot((ty - fy) as f64).max(1.0);
    let kick = (24.0 / distance).min(0.5);
    let start = (
        fx + ((tx - fx) as f64 * kick) as i32,
        fy + ((ty - fy) as f64 * kick) as i32,
    );
    glide((fx, fy), start, 6, 10)?;
    if let Some(window) = dst_hwnd.filter(|&h| h != 0 && h != src_hwnd) {
        focus_if_given(window)?;
        pause(80);
    }
    glide(
        start,
        (tx, ty),
        ((distance / 30.0).ceil() as i32).clamp(20, 44),
        8,
    )?;
    // Drop zones appear only after the item rests over them.
    pause(200);
    glide((tx, ty), (tx + 3, ty), 1, 40)?;
    drop(held);
    pause(45);
    Ok(())
}

/// Multi-item drag-and-drop without clipboard: Ctrl+clicks items 2..N, then drags the selection.
pub fn mouse_multi_drag_drop_tracked(
    src_hwnd: isize,
    points: &[(i32, i32)],
    dst_hwnd: Option<isize>,
    tx: i32,
    ty: i32,
    cursor: Option<&crate::CursorAnimator>,
) -> Result<()> {
    let Some(&(first_x, first_y)) = points.first() else {
        anyhow::bail!("drag_drop requires at least one source item");
    };
    if points.len() == 1 {
        return mouse_drag_drop_tracked(src_hwnd, first_x, first_y, dst_hwnd, tx, ty, cursor);
    }
    check_target(src_hwnd, first_x, first_y)?;
    focus_if_given(src_hwnd)?;
    let ctrl_keys = parse_keys("ctrl")?;
    mouse_click(src_hwnd, first_x, first_y, false, false)?;
    pause(40);
    for &(px, py) in &points[1..] {
        check_target(src_hwnd, px, py)?;
        move_to(px, py)?;
        pause(10);
        let held = Held::press(MouseButton::Left, px, py, ctrl_keys.clone())?;
        pause(20);
        drop(held);
        pause(35);
    }
    let &(drag_x, drag_y) = points.first().unwrap();
    mouse_drag_drop_tracked(src_hwnd, drag_x, drag_y, dst_hwnd, tx, ty, cursor)
}

pub fn draw_paced(
    window: isize,
    strokes: &[Vec<(i32, i32)>],
    smooth: bool,
    cursor: Option<&crate::CursorAnimator>,
    browser: bool,
    cancelled: impl Fn() -> bool,
) -> Result<usize> {
    if strokes.is_empty() {
        bail!("draw_strokes requires at least one stroke");
    }
    focus_if_given(window)?;
    let _batch = BatchCursorScope::enter();
    // Apps merge drag events that arrive within one frame, which would cut corners.
    let step_ms = if browser { 12 } else { 5 };
    let mut drawn = 0;
    for raw in strokes.iter().filter(|s| s.len() >= 2) {
        let dense = if smooth && raw.len() >= 3 {
            catmull_rom_resample(raw, 14.0)
        } else {
            subdivide_polyline(raw, 16.0)
        };
        let [first, rest @ ..] = dense.as_slice() else {
            continue;
        };
        if rest.is_empty() {
            continue;
        }
        check_target(window, first.0, first.1)?;
        move_to(first.0, first.1)?;
        pause(8);
        let mut held = Held::press(MouseButton::Left, first.0, first.1, Vec::new())?;
        pause(8);
        for &(x, y) in rest {
            if cancelled() {
                bail!("Drawing cancelled");
            }
            held.drag(x, y)?;
            if let Some(c) = cursor {
                c.follow(x, y);
            }
            pause(step_ms);
        }
        drop(held);
        pause(12);
        drawn += 1;
    }
    if drawn == 0 {
        bail!("no valid strokes (>= 2 points) to draw");
    }
    Ok(drawn)
}

pub fn foreground_window_rect() -> Option<(isize, i32, i32, i32, i32)> {
    let win = buadive_uia::foreground_window()?;
    let r = win.rect;
    (r.width() > 40 && r.height() > 40).then_some((win.hwnd, r.left, r.top, r.right, r.bottom))
}

fn motion(dx: i32, dy: i32) -> Result<()> {
    require_access()?;
    if wayland::send(Event::Relative(dx, dy))? {
        return Ok(());
    }
    DESKTOP.call(json!(["relative", dx, dy]))
}

#[test]
#[ignore = "only run in an isolated graphical session with the sandbox focused"]
fn isolated_desktop_input_and_capture() -> Result<()> {
    use crate::screenshot::*;
    use anyhow::Context;
    let win = buadive_uia::foreground_window().context("missing sandbox")?;
    ensure!(
        win.title == "BUADive Sandbox Target",
        "Refusing to send input outside sandbox"
    );
    let image = capture_raw_bgra_frame(ScreenResolution::P240, ScreenshotScope::Screen)?;
    ensure!(image.bgra.len() == image.width as usize * image.height as usize * 4);
    ensure!(image.bgra.chunks_exact(4).any(|p| p[1] > 20));
    send_hotkey("z")?;
    send_hotkey("ctrl+a")?;
    send_hotkey("x")?;
    pause(120);
    let data = std::fs::read(std::env::var("BUA_SANDBOX")?)?;
    let state: serde_json::Value = serde_json::from_slice(&data)?;
    ensure!(
        state["query_text"] == "x",
        "Keyboard input missed sandbox entry: {state}"
    );
    crate::clipboard_write_text("Linux clipboard ✓")?;
    pause(70);
    ensure!(
        matches!(crate::clipboard_read(100)?,crate::ClipboardContent::Text(t) if t=="Linux clipboard ✓")
    );
    Ok(())
}

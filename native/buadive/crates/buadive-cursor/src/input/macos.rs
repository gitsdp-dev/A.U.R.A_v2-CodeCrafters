//! CGEvent input and Accessibility window management. Coordinates are global points, top-left origin.
use super::*;
use anyhow::{anyhow, bail, Result};
use buadive_uia::ax;
use objc2_core_foundation::{CFRetained, CGPoint, CGSize};
use objc2_core_graphics::{
    CGEvent, CGEventField, CGEventFlags, CGEventSource, CGEventSourceStateID, CGEventTapLocation,
    CGEventType, CGMouseButton, CGScrollEventUnit, CGWarpMouseCursorPosition,
};
use std::ptr::NonNull;
use std::time::{Duration, Instant};

const RETURN: u16 = 36;
const TAB: u16 = 48;
const ESCAPE: u16 = 53;

/// Lets the target read the event before the pointer goes back to the user's position.
const SETTLE: Duration = Duration::from_millis(20);

fn pause(ms: u64) {
    std::thread::sleep(Duration::from_millis(ms));
}

/// Events posted without access vanish silently, so refuse up front.
fn require_access() -> Result<()> {
    if !ax::trusted() {
        bail!(ax::ACCESS_HELP);
    }
    Ok(())
}

pub(super) fn cursor_pos() -> Option<(i32, i32)> {
    let at = CGEvent::location(Some(&*CGEvent::new(None)?));
    Some((at.x.round() as i32, at.y.round() as i32))
}

pub(super) fn set_cursor_pos(x: i32, y: i32) {
    CGWarpMouseCursorPosition(point(x, y));
}

fn point(x: i32, y: i32) -> CGPoint {
    CGPoint { x: x as f64, y: y as f64 }
}

/// A private source keeps keys the user is holding out of our events.
fn source() -> Option<CFRetained<CGEventSource>> {
    CGEventSource::new(CGEventSourceStateID::Private)
}

fn post(event: Option<CFRetained<CGEvent>>, flags: CGEventFlags) -> Result<()> {
    let event = event.ok_or_else(|| anyhow!("macOS could not create an input event"))?;
    // Keep built-in flags such as the function flag on arrow keys.
    CGEvent::set_flags(Some(&event), CGEvent::flags(Some(&event)) | flags);
    post_dive_event(&event);
    Ok(())
}

pub(super) const DIVE_EVENT_TAG: i64 = 0x4255_4144_4956_4501;

fn post_dive_event(event: &CGEvent) {
    CGEvent::set_integer_value_field(Some(event), CGEventField::EventSourceUserData, DIVE_EVENT_TAG);
    CGEvent::post(CGEventTapLocation::HIDEventTap, Some(event));
}

impl MouseButton {
    /// `(button, down, up, dragged)`
    fn events(self) -> (CGMouseButton, CGEventType, CGEventType, CGEventType) {
        use CGEventType as T;
        match self {
            Self::Left => (CGMouseButton::Left, T::LeftMouseDown, T::LeftMouseUp, T::LeftMouseDragged),
            Self::Right => (CGMouseButton::Right, T::RightMouseDown, T::RightMouseUp, T::RightMouseDragged),
            Self::Middle => (CGMouseButton::Center, T::OtherMouseDown, T::OtherMouseUp, T::OtherMouseDragged),
        }
    }
}

fn mouse(kind: CGEventType, button: CGMouseButton, x: i32, y: i32, clicks: i64, flags: CGEventFlags) -> Result<()> {
    let event = CGEvent::new_mouse_event(source().as_deref(), kind, point(x, y), button);
    if clicks > 0 {
        CGEvent::set_integer_value_field(event.as_deref(), CGEventField::MouseEventClickState, clicks);
    }
    post(event, flags)
}

fn move_to(x: i32, y: i32) -> Result<()> {
    mouse(CGEventType::MouseMoved, CGMouseButton::Left, x, y, 0, CGEventFlags(0))
}

/// Holds keys and always releases them, even on an early return.
struct HeldKeys {
    keys: Vec<u16>,
    flags: CGEventFlags,
}

impl HeldKeys {
    fn press(keys: Vec<u16>) -> Result<Self> {
        let mut held = Self { keys: Vec::new(), flags: CGEventFlags(0) };
        for key in keys {
            held.flags |= modifier_flag(key).unwrap_or(CGEventFlags(0));
            held.keys.push(key);
            track_key_down(key);
            key_event(key, true, held.flags)?;
        }
        Ok(held)
    }
}

impl Drop for HeldKeys {
    fn drop(&mut self) {
        while let Some(key) = self.keys.pop() {
            self.flags &= !modifier_flag(key).unwrap_or(CGEventFlags(0));
            untrack_key(key);
            let _ = key_event(key, false, self.flags);
        }
    }
}

/// Holds a mouse button, plus modifiers that are released after it.
struct Held {
    button: MouseButton,
    at: (i32, i32),
    down: bool,
    keys: HeldKeys,
}

impl Held {
    fn press(button: MouseButton, x: i32, y: i32, keys: Vec<u16>) -> Result<Self> {
        let mut held = Self { button, at: (x, y), down: false, keys: HeldKeys::press(keys)? };
        if !held.keys.keys.is_empty() {
            pause(16);
        }
        let (cg, down, ..) = button.events();
        held.down = true;
        track_button_down(button);
        mouse(down, cg, x, y, 1, held.keys.flags)?;
        Ok(held)
    }

    fn drag(&mut self, x: i32, y: i32) -> Result<()> {
        let (cg, _, _, dragged) = self.button.events();
        let delta = (x - self.at.0, y - self.at.1);
        self.at = (x, y);
        motion(dragged, cg, (x, y), delta, self.keys.flags)
    }
}

/// 3D viewports read the deltas, not the position.
fn motion(kind: CGEventType, button: CGMouseButton, (x, y): (i32, i32), (dx, dy): (i32, i32), flags: CGEventFlags) -> Result<()> {
    let event = CGEvent::new_mouse_event(source().as_deref(), kind, point(x, y), button);
    for (field, delta) in [(CGEventField::MouseEventDeltaX, dx), (CGEventField::MouseEventDeltaY, dy)] {
        CGEvent::set_integer_value_field(event.as_deref(), field, delta as i64);
    }
    post(event, flags)
}

impl Drop for Held {
    fn drop(&mut self) {
        if self.down {
            let (cg, _, up, _) = self.button.events();
            untrack_button(self.button);
            let _ = mouse(up, cg, self.at.0, self.at.1, 1, self.keys.flags);
        }
    }
}

pub(super) fn release(keys: &[u16], buttons: &[MouseButton]) {
    let (x, y) = cursor_pos().unwrap_or_default();
    for button in buttons.iter().rev() {
        let (cg, _, up, _) = button.events();
        let _ = mouse(up, cg, x, y, 1, CGEventFlags(0));
    }
    for &key in keys.iter().rev() {
        let _ = key_event(key, false, CGEventFlags(0));
    }
}

/// Stops a held gesture on cancel, or when another app comes to the front.
struct Watch<F> {
    app: Option<i32>,
    cancelled: F,
}

impl<F: Fn() -> bool> Watch<F> {
    fn new(window: isize, cancelled: F) -> Self {
        Self { app: buadive_uia::window_pid(window), cancelled }
    }

    fn check(&self, action: &str) -> Result<()> {
        if (self.cancelled)() {
            bail!("{action} cancelled by user");
        }
        if self.app.is_some() && ax::focused_app_pid().is_some_and(|front| Some(front) != self.app) {
            bail!("Target app lost focus during {action}; released held inputs");
        }
        Ok(())
    }
}

/// Puts the pointer back unless a surrounding batch will do it.
struct RestorePointer(
    Option<(i32, i32)>,
    #[allow(dead_code)] SyntheticPointerGuard,
    u64,
);

impl RestorePointer {
    fn new() -> Self {
        let in_batch = BATCH_CURSOR_STATE.lock().is_some();
        Self(
            if in_batch { None } else { cursor_pos() },
            SyntheticPointerGuard::enter(),
            POINTER_TAKEOVER.load(Ordering::Acquire),
        )
    }
}

impl Drop for RestorePointer {
    fn drop(&mut self) {
        if let Some((x, y)) = self.0 {
            std::thread::sleep(SETTLE);
            if self.2 == POINTER_TAKEOVER.load(Ordering::Acquire) {
                set_cursor_pos(x, y);
            }
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum TargetHit {
    /// No expected window was specified (`expected == 0`).
    Unscoped,
    /// Point hit the expected window or another window/menu of the same process.
    ObservedApp,
    /// Point hit an allowlisted macOS system HUD overlay (`screencaptureui`, `ControlCenter`,
    /// `SystemUIServer`, `NotificationCenter`, `Spotlight`). Must NOT refocus the old app window
    /// or the transient HUD can dismiss before the synthetic event lands.
    SystemHud,
}

impl TargetHit {
    fn should_focus_expected(self) -> bool {
        matches!(self, Self::ObservedApp)
    }
}

fn classify_target_hit(
    expected: isize,
    expected_pid: Option<i32>,
    hit: Option<&buadive_uia::WindowHit>,
    x: i32,
    y: i32,
    bounds_hint: impl FnOnce() -> Option<String>,
) -> Result<TargetHit> {
    let hit = hit.ok_or_else(|| anyhow!("Point ({x},{y}) is outside any visible window."))?;
    if expected == 0 {
        return Ok(TargetHit::Unscoped);
    }
    if hit.id == expected || expected_pid == Some(hit.pid) {
        return Ok(TargetHit::ObservedApp);
    }
    if hit.is_system_hud() {
        return Ok(TargetHit::SystemHud);
    }
    let bounds = bounds_hint().unwrap_or_default();
    bail!("Point ({x},{y}) is outside the observed window{bounds} or obscured. Use coordinates strictly inside the window bounds or refresh the UI.");
}

/// The point must hit the observed app (including its popups and menus) or an allowlisted
/// macOS system HUD overlay (`screencaptureui`, `ControlCenter`, `SystemUIServer`,
/// `NotificationCenter`, `Spotlight`).
fn check_target(expected: isize, x: i32, y: i32) -> Result<TargetHit> {
    require_access()?;
    let hit = buadive_uia::window_hit_at(x, y);
    let expected_pid = match hit.as_ref() {
        Some(h) if expected != 0 && h.id != expected => buadive_uia::window_pid(expected),
        _ => None,
    };
    classify_target_hit(expected, expected_pid, hit.as_ref(), x, y, || {
        buadive_uia::window_info(expected)
            .map(|w| format!(" [{},{}..{},{}]", w.rect.left, w.rect.top, w.rect.right, w.rect.bottom))
    })
}

fn focus_if_given(window: isize) {
    if window != 0 {
        let _ = focus_window_by_hwnd(window);
    }
}

fn perform_click(x: i32, y: i32, right: bool, double: bool) -> Result<()> {
    let _restore = RestorePointer::new();
    let (cg, down, up, _) = if right { MouseButton::Right } else { MouseButton::Left }.events();
    move_to(x, y)?;
    for click in 1..=if double { 2 } else { 1 } {
        mouse(down, cg, x, y, click, CGEventFlags(0))?;
        pause(8);
        mouse(up, cg, x, y, click, CGEventFlags(0))?;
    }
    Ok(())
}

/// macOS has no public touch injection, so a tap is a click that puts the pointer back.
pub fn window_tap(window: isize, x: i32, y: i32) -> Result<()> {
    if window == 0 || crate::screenshot::foreground_hwnd() != Some(window) {
        bail!("Target window changed before tap.");
    }
    if check_target(window, x, y)? != TargetHit::ObservedApp {
        bail!("Target window changed before tap.");
    }
    focus_if_given(window);
    perform_click(x, y, false, false)
}

/// The Dock is not clicked through by mistake here; see the Windows version.
pub fn shell_covering(_window: isize, _x: i32, _y: i32) -> Option<(i32, i32, i32, i32)> {
    None
}

/// Clicks at `(x, y)`, then returns the pointer to where the user left it.
pub fn mouse_click(window: isize, x: i32, y: i32, right: bool, double: bool) -> Result<()> {
    let hit = check_target(window, x, y)?;
    if hit.should_focus_expected() {
        focus_if_given(window);
    }
    perform_click(x, y, right, double)
}

pub fn hover_point(window: isize, x: i32, y: i32) -> Result<()> {
    let hit = check_target(window, x, y)?;
    if hit.should_focus_expected() {
        focus_if_given(window);
    }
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
    let start_hit = check_target(window, fx, fy)?;
    let end_hit = if !relative && button == MouseButton::Left {
        Some(check_target(window, tx, ty)?)
    } else {
        None
    };
    let keys = match opts.modifiers.map(str::trim).filter(|s| !s.is_empty()) {
        Some(m) => parse_keys(m)?,
        None => Vec::new(),
    };
    let touches_hud = start_hit == TargetHit::SystemHud || end_hit == Some(TargetHit::SystemHud);
    if start_hit.should_focus_expected() && !touches_hud {
        focus_if_given(window);
    }

    let slow = relative || button != MouseButton::Left || !keys.is_empty();
    let hold_ms = opts.hold_ms.unwrap_or(if slow { 36 } else { 14 }).clamp(6, 500);
    let distance = ((tx - fx) as f64).hypot((ty - fy) as f64);
    let steps = opts.steps.unwrap_or(((distance / 12.0).ceil() as i32).clamp(12, 48)).clamp(4, 120);
    let step_ms = match opts.duration_ms {
        Some(total) => (total.clamp(20, 4000) / steps as u64).clamp(2, 60),
        None => opts.step_ms.unwrap_or(8).clamp(1, 50),
    };
    let watch = Watch::new(if touches_hud { 0 } else { window }, cancelled);

    let _restore = RestorePointer::new();
    move_to(fx, fy)?;
    pause(18);
    let mut held = Held::press(button, fx, fy, keys)?;
    pause(hold_ms);
    let (mut x, mut y) = (fx, fy);
    for (dx, dy) in compute_eased_relative_steps(tx - fx, ty - fy, steps, opts.easing) {
        watch.check("drag")?;
        (x, y) = (x + dx, y + dy);
        held.drag(x, y)?;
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
pub fn hold_key<F: Fn() -> bool>(window: isize, combo: &str, duration_ms: u64, cancelled: F) -> Result<u64> {
    let keys = parse_keys(combo)?;
    require_access()?;
    focus_if_given(window);
    let watch = Watch::new(window, cancelled);
    let started = Instant::now();
    let target = Duration::from_millis(duration_ms.clamp(20, 5000));
    let _held = HeldKeys::press(keys)?;
    while started.elapsed() < target {
        watch.check("hold_key")?;
        std::thread::sleep(target.saturating_sub(started.elapsed()).min(Duration::from_millis(12)));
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
    focus_if_given(window);
    let watch = Watch::new(window, cancelled);
    let _guard = SyntheticPointerGuard::enter();
    let duration = duration_ms.clamp(16, 4000);
    let steps = ((duration / 8) as i32).clamp(4, 120);
    let step_ms = (duration / steps as u64).clamp(2, 40);
    let (mut x, mut y) = cursor_pos().ok_or_else(|| anyhow!("macOS did not report the pointer position"))?;
    for delta in compute_eased_relative_steps(dx, dy, steps, easing) {
        watch.check("relative_move")?;
        (x, y) = (x + delta.0, y + delta.1);
        motion(CGEventType::MouseMoved, CGMouseButton::Left, (x, y), delta, CGEventFlags(0))?;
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
    let hit = check_target(src_hwnd, fx, fy)?;
    if hit.should_focus_expected() {
        focus_if_given(src_hwnd);
    }
    let _restore = RestorePointer::new();
    move_to(fx, fy)?;
    pause(18);
    let mut held = Held::press(MouseButton::Left, fx, fy, Vec::new())?;
    pause(120);

    let mut glide = |(ax, ay): (i32, i32), (bx, by): (i32, i32), steps: i32, ms: u64| -> Result<()> {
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
    let start = (fx + ((tx - fx) as f64 * kick) as i32, fy + ((ty - fy) as f64 * kick) as i32);
    glide((fx, fy), start, 6, 10)?;
    if let Some(window) = dst_hwnd.filter(|&h| h != 0 && h != src_hwnd) {
        if let Some(el) = buadive_uia::window_element(window) {
            ax::set_flag(&el, "AXMinimized", false);
            ax::perform(&el, "AXRaise");
        }
        pause(80);
    }
    glide(start, (tx, ty), ((distance / 30.0).ceil() as i32).clamp(20, 44), 8)?;
    // Drop zones appear only after the item rests over them.
    pause(200);
    glide((tx, ty), (tx + 3, ty), 1, 40)?;
    drop(held);
    pause(45);
    Ok(())
}

/// Multi-item drag-and-drop without clipboard: Cmd+clicks items 2..N, then drags the selection.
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
    let hit = check_target(src_hwnd, first_x, first_y)?;
    if hit.should_focus_expected() {
        focus_if_given(src_hwnd);
    }
    let cmd_keys = parse_keys("cmd")?;
    mouse_click(src_hwnd, first_x, first_y, false, false)?;
    pause(40);
    for &(px, py) in &points[1..] {
        check_target(src_hwnd, px, py)?;
        move_to(px, py)?;
        pause(10);
        let held = Held::press(MouseButton::Left, px, py, cmd_keys.clone())?;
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
    focus_if_given(window);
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
        let [first, rest @ ..] = dense.as_slice() else { continue };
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

pub fn mouse_scroll(window: isize, (x, y): (i32, i32), direction: &str, ticks: i32) -> Result<()> {
    // One Windows wheel tick scrolls three lines; step one tick at a time for smooth scrolling (#58).
    let count = ticks.clamp(1, 12);
    let (vertical, horizontal) = match direction {
        "up" => (3, 0),
        "down" => (-3, 0),
        "left" => (0, 3),
        "right" => (0, -3),
        _ => bail!("Invalid scroll direction"),
    };
    let hit = check_target(window, x, y)?;
    if hit.should_focus_expected() {
        focus_if_given(window);
    }
    let _restore = RestorePointer::new();
    move_to(x, y)?;
    pause(8);
    for i in 0..count {
        let event = CGEvent::new_scroll_wheel_event2(
            source().as_deref(), CGScrollEventUnit::Line, 2, vertical, horizontal, 0,
        );
        CGEvent::set_location(event.as_deref(), point(x, y));
        post(event, CGEventFlags(0))?;
        if i + 1 < count {
            pause(8);
        }
    }
    Ok(())
}

fn key_event(key: u16, down: bool, flags: CGEventFlags) -> Result<()> {
    post(CGEvent::new_keyboard_event(source().as_deref(), key, down), flags)
}

/// Types any Unicode text, whatever the keyboard layout.
pub fn type_unicode_text(text: &str) -> Result<()> {
    type_unicode_text_interruptible(text, || false)
}

pub fn type_unicode_text_interruptible(text: &str, interrupted: impl Fn() -> bool) -> Result<()> {
    require_access()?;
    type_key_pairs(text, interrupted, |ch, down| {
        let key = match ch {
            '\n' => RETURN,
            '\t' => TAB,
            _ => 0,
        };
        let event = CGEvent::new_keyboard_event(source().as_deref(), key, down);
        if key == 0 {
            let mut buffer = [0u16; 2];
            let units = ch.encode_utf16(&mut buffer);
            unsafe {
                CGEvent::keyboard_set_unicode_string(event.as_deref(), units.len() as _, units.as_ptr());
            }
        }
        post(event, CGEventFlags(0))?;
        if !down {
            pause(3);
        }
        Ok(())
    })
}

fn type_key_pairs(
    text: &str,
    interrupted: impl Fn() -> bool,
    mut send: impl FnMut(char, bool) -> Result<()>,
) -> Result<()> {
    for ch in text.chars().filter(|&ch| ch != '\r') {
        anyhow::ensure!(!interrupted(), "Typing interrupted");
        send(ch, true)?;
        send(ch, false)?;
    }
    Ok(())
}

#[test]
fn takeover_finishes_the_key_pair_but_does_not_emit_another_character() {
    let interrupted = AtomicBool::new(false);
    let mut events = Vec::new();
    let result = type_key_pairs("ab\n", || interrupted.load(Ordering::Acquire), |ch, down| {
        events.push((ch, down));
        if ch == 'a' && down {
            interrupted.store(true, Ordering::Release);
        }
        Ok(())
    });
    assert!(result.is_err());
    assert_eq!(events, [('a', true), ('a', false)]);
}

/// Volume and playback keys are system events with no virtual key code.
fn media_key(name: &str) -> Option<isize> {
    Some(match name {
        "volume_up" | "vol_up" => 0,
        "volume_down" | "vol_down" => 1,
        "volume_mute" | "mute" => 7,
        "media_play_pause" | "play_pause" | "playpause" => 16,
        "media_next" | "next_track" => 17,
        "media_prev" | "prev_track" | "previous_track" => 18,
        _ => return None,
    })
}

fn press_media_key(key: isize) -> Result<()> {
    use objc2_app_kit::{NSEvent, NSEventModifierFlags, NSEventType};
    const AUX_CONTROL_BUTTONS: i16 = 8;
    for state in [0xA, 0xB] {
        let event = NSEvent::otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2(
            NSEventType::SystemDefined,
            CGPoint::ZERO,
            NSEventModifierFlags(state << 8),
            0.0,
            0,
            None,
            AUX_CONTROL_BUTTONS,
            key << 16 | (state << 8) as isize,
            -1,
        );
        let event = event.and_then(|e| e.CGEvent()).ok_or_else(|| anyhow!("macOS could not create a media key event"))?;
        post_dive_event(&event);
    }
    Ok(())
}

pub fn send_hotkey(combo: &str) -> Result<()> {
    if let Some(key) = media_key(&combo.trim().to_ascii_lowercase()) {
        require_access()?;
        return press_media_key(key);
    }
    let keys = parse_keys(combo)?;
    require_access()?;
    let escape = keys.contains(&ESCAPE);
    if escape {
        hold_synthetic_escape(220);
    }
    let (main, modifiers) = keys.split_last().ok_or_else(|| anyhow!("empty hotkey"))?;
    let mut flags = CGEventFlags(0);
    let mut result = Ok(());
    for &key in modifiers {
        flags |= modifier_flag(key).unwrap_or(CGEventFlags(0));
        result = result.and(key_event(key, true, flags));
    }
    if !modifiers.is_empty() {
        pause(10);
    }
    result = result.and_then(|()| key_event(*main, true, flags));
    pause(10);
    result = result.and(key_event(*main, false, flags));
    for &key in modifiers.iter().rev() {
        flags &= !modifier_flag(key).unwrap_or(CGEventFlags(0));
        result = result.and(key_event(key, false, flags));
    }
    if escape {
        hold_synthetic_escape(180);
    }
    result
}

fn parse_keys(combo: &str) -> Result<Vec<u16>> {
    split_combo(combo)?
        .iter()
        .map(|part| key_code(part).ok_or_else(|| anyhow!("unknown key '{part}'")))
        .collect()
}

fn modifier_flag(key: u16) -> Option<CGEventFlags> {
    Some(match key {
        55 => CGEventFlags::MaskCommand,
        56 => CGEventFlags::MaskShift,
        58 => CGEventFlags::MaskAlternate,
        59 => CGEventFlags::MaskControl,
        63 => CGEventFlags::MaskSecondaryFn,
        _ => return None,
    })
}

/// Virtual key codes of a US keyboard.
// shortcut: assumes QWERTY positions, translate through UCKeyTranslate to support AZERTY or Dvorak
fn key_code(key: &str) -> Option<u16> {
    Some(match key {
        "cmd" | "command" | "win" | "super" | "meta" | "lwin" => 55,
        "shift" => 56,
        "alt" | "option" | "opt" | "menu" => 58,
        "ctrl" | "control" => 59,
        "fn" => 63,
        "enter" | "return" => RETURN,
        "tab" => TAB,
        "esc" | "escape" => ESCAPE,
        "space" => 49,
        // The Mac key labelled "delete" erases backwards.
        "backspace" | "bksp" | "delete" => 51,
        "del" | "forwarddelete" => 117,
        "ins" | "insert" | "help" => 114,
        "home" => 115,
        "end" => 119,
        "pageup" | "pgup" => 116,
        "pagedown" | "pgdn" => 121,
        "left" => 123,
        "right" => 124,
        "down" => 125,
        "up" => 126,
        "a" => 0, "s" => 1, "d" => 2, "f" => 3, "h" => 4, "g" => 5, "z" => 6, "x" => 7,
        "c" => 8, "v" => 9, "b" => 11, "q" => 12, "w" => 13, "e" => 14, "r" => 15, "y" => 16,
        "t" => 17, "o" => 31, "u" => 32, "i" => 34, "p" => 35, "l" => 37, "j" => 38, "k" => 40,
        "n" => 45, "m" => 46,
        "1" => 18, "2" => 19, "3" => 20, "4" => 21, "5" => 23, "6" => 22, "7" => 26, "8" => 28,
        "9" => 25, "0" => 29,
        "=" | "equal" | "equals" | "+" | "plus" => 24,
        "-" | "minus" | "hyphen" => 27,
        "]" | "rbracket" | "bracketright" | "closing square bracket" => 30,
        "[" | "lbracket" | "bracketleft" | "opening square bracket" => 33,
        "'" | "quote" | "apostrophe" => 39,
        ";" | "semicolon" => 41,
        "\\" | "backslash" => 42,
        "," | "comma" => 43,
        "/" | "slash" => 44,
        "." | "period" | "dot" | "full stop" => 47,
        "`" | "backtick" | "grave" | "~" | "tilde" => 50,
        "numpad." | "numpaddecimal" | "decimal" => 65,
        "numpad*" | "numpadmultiply" | "multiply" => 67,
        "numpad+" | "numpadadd" | "add" => 69,
        "numpad/" | "numpaddivide" | "divide" => 75,
        "numpad-" | "numpadsubtract" | "subtract" => 78,
        "numpad0" | "num0" => 82, "numpad1" | "num1" => 83, "numpad2" | "num2" => 84,
        "numpad3" | "num3" => 85, "numpad4" | "num4" => 86, "numpad5" | "num5" => 87,
        "numpad6" | "num6" => 88, "numpad7" | "num7" => 89, "numpad8" | "num8" => 91,
        "numpad9" | "num9" => 92,
        "f1" => 122, "f2" => 120, "f3" => 99, "f4" => 118, "f5" => 96, "f6" => 97, "f7" => 98,
        "f8" => 100, "f9" => 101, "f10" => 109, "f11" => 103, "f12" => 111,
        _ => return None,
    })
}

/// `(window, left, top, right, bottom)` of the foreground window.
pub fn foreground_window_rect() -> Option<(isize, i32, i32, i32, i32)> {
    let win = buadive_uia::foreground_window()?;
    let r = win.rect;
    (r.width() > 40 && r.height() > 40).then_some((win.hwnd, r.left, r.top, r.right, r.bottom))
}

pub fn manage_window_hwnd(hwnd: isize, action: WindowAction) -> Result<()> {
    if hwnd == 0 {
        bail!("invalid window handle");
    }
    require_access()?;
    if action == WindowAction::Focus && crate::screenshot::foreground_hwnd() == Some(hwnd) {
        return Ok(());
    }
    let window = buadive_uia::window_element(hwnd).ok_or_else(|| anyhow!("window is no longer open"))?;
    match action {
        WindowAction::Minimize => {
            ax::set_flag(&window, "AXMinimized", true);
            return Ok(());
        }
        WindowAction::Close => {
            let button = ax::element(&window, "AXCloseButton")
                .ok_or_else(|| anyhow!("window has no close button"))?;
            ax::perform(&button, "AXPress");
            return Ok(());
        }
        WindowAction::Maximize => {
            ax::set_flag(&window, "AXMinimized", false);
            // Fill the screen, not full-screen mode, which would move the window to its own Space.
            let rect = buadive_uia::window_info(hwnd).map(|w| w.rect).unwrap_or_default();
            let (x, y) = rect.center();
            let (left, top, right, bottom) = crate::screenshot::usable_screen_at(x, y);
            let mut origin = point(left, top);
            let mut size = CGSize { width: (right - left) as f64, height: (bottom - top) as f64 };
            set_geometry(&window, "AXPosition", AXValueType::CGPoint, NonNull::from(&mut origin).cast());
            set_geometry(&window, "AXSize", AXValueType::CGSize, NonNull::from(&mut size).cast());
        }
        WindowAction::Restore | WindowAction::Focus => {
            if ax::flag(&window, "AXMinimized") == Some(true) {
                ax::set_flag(&window, "AXMinimized", false);
            }
        }
    }
    ax::set_flag(&window, "AXMain", true);
    ax::perform(&window, "AXRaise");
    if let Some(pid) = buadive_uia::window_pid(hwnd) {
        ax::set_flag(&ax::app(pid), "AXFrontmost", true);
    }
    // Activation is asynchronous, and input sent too early lands in the previous app.
    let until = Instant::now() + Duration::from_millis(400);
    while crate::screenshot::foreground_hwnd() != Some(hwnd) && Instant::now() < until {
        pause(10);
    }
    Ok(())
}

use objc2_application_services::{AXUIElement, AXValue, AXValueType};

fn set_geometry(window: &AXUIElement, name: &str, kind: AXValueType, value: NonNull<std::ffi::c_void>) {
    if let Some(value) = unsafe { AXValue::new(kind, value) } {
        ax::set(window, name, &value);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_mac_shortcuts() {
        assert_eq!(parse_keys("cmd+shift+[").unwrap(), vec![55, 56, 33]);
        assert_eq!(parse_keys("Command+C").unwrap(), vec![55, 8]);
        assert_eq!(parse_keys("cmd++").unwrap(), vec![55, 24]);
        assert_eq!(parse_keys("ctrl+option+delete").unwrap(), vec![59, 58, 51]);
        assert!(parse_keys("cmd+nope").is_err() && parse_keys("").is_err());
        let mut codes: Vec<_> = ('a'..='z').chain('0'..='9').map(|c| key_code(&c.to_string()).unwrap()).collect();
        codes.sort();
        codes.dedup();
        assert_eq!(codes.len(), 36);
        for name in ["volume_up", "volume_down", "mute", "play_pause", "media_next", "media_prev"] {
            assert!(media_key(name).is_some(), "{name}");
        }
    }

    #[test]
    fn classify_target_hit_allows_observed_app_and_focuses_it() {
        let same_win = buadive_uia::WindowHit {
            id: 100,
            pid: 500,
            layer: 0,
            owner: "Google Chrome".into(),
            exec_path: Some("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome".into()),
        };
        let res = classify_target_hit(100, Some(500), Some(&same_win), 400, 300, || None).unwrap();
        assert_eq!(res, TargetHit::ObservedApp);
        assert!(res.should_focus_expected());

        // Same-PID popup/menu window belongs to the observed app.
        let same_pid_menu = buadive_uia::WindowHit {
            id: 101,
            pid: 500,
            layer: 101,
            owner: "Google Chrome".into(),
            exec_path: Some("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome".into()),
        };
        let res =
            classify_target_hit(100, Some(500), Some(&same_pid_menu), 420, 320, || None).unwrap();
        assert_eq!(res, TargetHit::ObservedApp);
        assert!(res.should_focus_expected());
    }

    #[test]
    fn classify_target_hit_allows_system_huds_without_focusing_old_window() {
        for (owner, layer, exec_path) in [
            (
                "screencaptureui",
                1003,
                Some("/System/Library/CoreServices/screencaptureui.app/Contents/MacOS/screencaptureui"),
            ),
            (
                "ControlCenter",
                25,
                Some("/System/Library/CoreServices/ControlCenter.app/Contents/MacOS/ControlCenter"),
            ),
            (
                "控制中心",
                25,
                Some("/System/Library/CoreServices/ControlCenter.app/Contents/MacOS/ControlCenter"),
            ),
            (
                "SystemUIServer",
                25,
                Some("/System/Library/CoreServices/SystemUIServer.app/Contents/MacOS/SystemUIServer"),
            ),
            (
                "NotificationCenter",
                27,
                Some("/System/Library/CoreServices/NotificationCenter.app/Contents/MacOS/NotificationCenter"),
            ),
            (
                "Spotlight",
                23,
                Some("/System/Library/CoreServices/Spotlight.app/Contents/MacOS/Spotlight"),
            ),
            ("screencaptureui", 8, None),
            ("ControlCenter", 25, None),
            ("SystemUIServer", 101, None),
            ("NotificationCenter", 25, None),
            ("Spotlight", 23, None),
        ] {
            let hud = buadive_uia::WindowHit {
                id: 900,
                pid: 8000,
                layer,
                owner: owner.into(),
                exec_path: exec_path.map(ToOwned::to_owned),
            };
            let res = classify_target_hit(100, Some(500), Some(&hud), 910, 532, || {
                Some(" [186,77..1326,797]".into())
            })
            .unwrap();
            assert_eq!(res, TargetHit::SystemHud, "owner={owner} exec={exec_path:?}");
            assert!(!res.should_focus_expected(), "must not refocus old window for {owner}");
        }
    }

    #[test]
    fn classify_target_hit_rejects_third_party_windows_and_spoofs_with_exact_error() {
        for (owner, layer, exec_path) in [
            ("Google Chrome", 0, Some("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")),
            ("Slack", 0, Some("/Applications/Slack.app/Contents/MacOS/Slack")),
            ("Terminal", 0, Some("/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal")),
            ("", 0, None),
            ("Dock", 20, Some("/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock")),
            ("WindowManager", 0, None),
            // Third-party app trying to spoof kCGWindowOwnerName = "Spotlight" (including via APFS Data volume)
            ("Spotlight", 8, Some("/Applications/Evil.app/Contents/MacOS/Spotlight")),
            ("Spotlight", 8, Some("/System/Volumes/Data/Applications/Evil.app/Contents/MacOS/Spotlight")),
            ("Spotlight", 8, Some("/System/Volumes/Data/private/tmp/Spotlight")),
            // Desktop widget layer (< 0) from NotificationCenter
            (
                "NotificationCenter",
                -2147483601,
                Some("/System/Library/CoreServices/NotificationCenter.app/Contents/MacOS/NotificationCenter"),
            ),
        ] {
            let other = buadive_uia::WindowHit {
                id: 200,
                pid: 600,
                layer,
                owner: owner.into(),
                exec_path: exec_path.map(ToOwned::to_owned),
            };
            let err = classify_target_hit(100, Some(500), Some(&other), 910, 532, || {
                Some(" [186,77..1326,797]".into())
            })
            .unwrap_err();
            assert_eq!(
                err.to_string(),
                "Point (910,532) is outside the observed window [186,77..1326,797] or obscured. Use coordinates strictly inside the window bounds or refresh the UI.",
                "owner={owner} layer={layer} exec={exec_path:?}",
            );
        }

        let none_err = classify_target_hit(100, Some(500), None, 910, 532, || None).unwrap_err();
        assert_eq!(none_err.to_string(), "Point (910,532) is outside any visible window.");
    }

    #[test]
    fn classify_target_hit_allows_unscoped_expected_zero_without_focusing() {
        let any_win = buadive_uia::WindowHit {
            id: 200,
            pid: 600,
            layer: 0,
            owner: "Slack".into(),
            exec_path: Some("/Applications/Slack.app/Contents/MacOS/Slack".into()),
        };
        let res = classify_target_hit(0, None, Some(&any_win), 250, 250, || None).unwrap();
        assert_eq!(res, TargetHit::Unscoped);
        assert!(!res.should_focus_expected());
    }
}

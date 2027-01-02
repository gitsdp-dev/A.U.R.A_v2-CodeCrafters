//! ScreenCaptureKit capture. Bounds are global points, output is whatever pixel size is asked for.
use anyhow::{anyhow, bail, Result};
use block2::RcBlock;
use objc2::rc::Retained;
use objc2::AnyThread;
use objc2_core_foundation::{CFRetained, CGPoint, CGRect, CGSize};
use objc2_core_graphics::{
    CGBitmapContextCreate, CGColorSpace, CGContext, CGDisplayBounds, CGGetActiveDisplayList,
    CGImage, CGMainDisplayID, CGPreflightScreenCaptureAccess, CGRequestScreenCaptureAccess,
};
use objc2_foundation::{NSArray, NSError};
use objc2_screen_capture_kit::{
    SCContentFilter, SCScreenshotManager, SCShareableContent, SCStreamConfiguration,
};
use parking_lot::Mutex;
use std::ptr::NonNull;
use std::sync::mpsc;
use std::time::Duration;

const RECORDING_HELP: &str = "Screen Recording permission is off. Open System Settings > Privacy & Security > Screen & System Audio Recording, enable the app running BUA Dive (your terminal when started from one), then restart it. If it is already on, it may belong to an older build: press Reset in BUA Dive under Settings > Permissions, or run `tccutil reset ScreenCapture com.buadive.app` in Terminal, then reopen BUA Dive and allow access again.";
const CAPTURE_TIMEOUT: Duration = Duration::from_secs(4);

pub fn can_record_screen() -> bool {
    CGPreflightScreenCaptureAccess()
}

/// Shows the system permission prompt when access is missing.
pub fn request_screen_recording() -> bool {
    CGRequestScreenCaptureAccess()
}

type Bounds = (i32, i32, i32, i32);

/// `(left, top, right, bottom)`, main display first.
fn displays() -> Vec<(u32, Bounds)> {
    let mut ids = [0u32; 16];
    let mut count = 0;
    unsafe { CGGetActiveDisplayList(ids.len() as u32, ids.as_mut_ptr(), &mut count) };
    ids[..count as usize]
        .iter()
        .map(|&id| {
            let r = CGDisplayBounds(id);
            let (l, t) = (r.origin.x as i32, r.origin.y as i32);
            (id, (l, t, l + r.size.width as i32, t + r.size.height as i32))
        })
        .collect()
}

fn distance(b: Bounds, x: i32, y: i32) -> i64 {
    let dx = (b.0 - x).max(x - (b.2 - 1)).max(0) as i64;
    let dy = (b.1 - y).max(y - (b.3 - 1)).max(0) as i64;
    dx * dx + dy * dy
}

/// `(left, top, right, bottom)` of the display nearest to a point.
pub(crate) fn display_at(x: i32, y: i32) -> Option<Bounds> {
    display_with_id_at(x, y).map(|(_, b)| b)
}

pub(crate) fn display_with_id_at(x: i32, y: i32) -> Option<(u32, Bounds)> {
    displays().into_iter().min_by_key(|(_, b)| distance(*b, x, y))
}

/// The display area left over by the menu bar and Dock.
pub(crate) fn usable_screen_at(x: i32, y: i32) -> Bounds {
    use objc2::MainThreadMarker;
    let full = display_at(x, y).unwrap_or((0, 0, 1440, 900));
    let main_height = CGDisplayBounds(CGMainDisplayID()).size.height;
    // Only reads geometry. Waiting for the main thread here could deadlock a blocked caller.
    let mtm = unsafe { MainThreadMarker::new_unchecked() };
    for screen in objc2_app_kit::NSScreen::screens(mtm) {
        if screen.frame().origin.x as i32 == full.0
            && (main_height - screen.frame().origin.y - screen.frame().size.height) as i32 == full.1
        {
            let v = screen.visibleFrame();
            let top = (main_height - v.origin.y - v.size.height) as i32;
            let left = v.origin.x as i32;
            return (left, top, left + v.size.width as i32, top + v.size.height as i32);
        }
    }
    full
}

pub(crate) fn foreground_hwnd() -> Option<isize> {
    buadive_uia::foreground_window().map(|w| w.hwnd)
}

/// `(left, top, width, height)`, or `None` for a window too small to be useful.
pub(crate) fn window_rect(hwnd: isize) -> Option<Bounds> {
    let r = buadive_uia::window_info(hwnd)?.rect;
    (r.width() > 40 && r.height() > 40).then_some((r.left, r.top, r.width(), r.height()))
}

pub(crate) fn primary_screen() -> Bounds {
    let r = CGDisplayBounds(CGMainDisplayID());
    (0, 0, r.size.width as i32, r.size.height as i32)
}

pub(super) fn screen_of(hwnd: isize) -> Option<Bounds> {
    let (l, t, w, h) = window_rect(hwnd)?;
    let (left, top, right, bottom) = display_at(l + w / 2, t + h / 2)?;
    Some((left, top, right - left, bottom - top))
}

/// Capture objects are immutable once built, so other threads may use them.
struct Sendable<T>(T);
unsafe impl<T> Send for Sendable<T> {}

/// Listing displays takes far longer than a capture, so keep one filter per display.
static FILTERS: Mutex<Vec<(u32, Bounds, Option<&'static str>, Sendable<Retained<SCContentFilter>>)>> = Mutex::new(Vec::new());

/// `without` leaves out this app's windows with that title.
fn filter_for(display: u32, bounds: Bounds, without: Option<&'static str>) -> Result<Retained<SCContentFilter>> {
    let mut filters = FILTERS.lock();
    if let Some((.., filter)) = filters.iter().find(|(id, b, w, _)| (*id, *b, *w) == (display, bounds, without)) {
        return Ok(filter.0.clone());
    }
    let (tx, rx) = mpsc::channel();
    let done = RcBlock::new(move |content: *mut SCShareableContent, error: *mut NSError| {
        let content = unsafe { Retained::retain(content) };
        let _ = tx.send(Sendable(content.ok_or_else(|| describe(error))));
    });
    unsafe { SCShareableContent::getShareableContentWithCompletionHandler(&done) };
    let content = rx
        .recv_timeout(CAPTURE_TIMEOUT)
        .map_err(|_| anyhow!("macOS did not list the displays in time"))?
        .0
        .map_err(|e| anyhow!("Screen capture failed: {e}"))?;
    let shared = unsafe { content.displays() }
        .iter()
        .find(|d| unsafe { d.displayID() } == display)
        .ok_or_else(|| anyhow!("The display is no longer connected"))?;
    let excluded: Vec<_> = unsafe { content.windows() }
        .iter()
        .filter(|w| unsafe {
            without.is_some_and(|title| w.title().is_some_and(|t| t.to_string() == title))
                && w.owningApplication().is_some_and(|app| app.processID() == std::process::id() as i32)
        })
        .collect();
    let filter = unsafe {
        SCContentFilter::initWithDisplay_excludingWindows(
            SCContentFilter::alloc(), &shared, &NSArray::from_retained_slice(&excluded),
        )
    };
    // The window may not exist yet, so look for it again next time.
    if without.is_none() || !excluded.is_empty() {
        filters.retain(|(id, _, w, _)| (*id, *w) != (display, without));
        filters.push((display, bounds, without, Sendable(filter.clone())));
    }
    Ok(filter)
}

fn describe(error: *mut NSError) -> String {
    unsafe { error.as_ref() }
        .map_or_else(|| "unknown error".into(), |e| e.localizedDescription().to_string())
}

/// `(source rect inside the display, target rect inside the output)`. `None` when they never meet.
fn visible_part(region: Bounds, display: Bounds, out: (i32, i32)) -> Option<(Bounds, Bounds)> {
    let (left, top, width, height) = region;
    let (l, t) = (left.max(display.0), top.max(display.1));
    let (r, b) = ((left + width).min(display.2), (top + height).min(display.3));
    if r <= l || b <= t {
        return None;
    }
    let scale = |v: i32, from: i32, to: i32| (v as f64 * to as f64 / from as f64).round() as i32;
    let (x, y) = (scale(l - left, width, out.0), scale(t - top, height, out.1));
    let (w, h) = (scale(r - left, width, out.0) - x, scale(b - top, height, out.1) - y);
    Some(((l - display.0, t - display.1, r - l, b - t), (x, y, w.max(1), h.max(1))))
}

/// Returns tightly packed top-down BGRA. Anything outside the display stays black.
// shortcut: a region across two displays shows only the larger part, composite both when that matters
pub(crate) fn capture_scaled_bgra(
    _target_hwnd: Option<isize>,
    left: i32,
    top: i32,
    width: i32,
    height: i32,
    out_w: i32,
    out_h: i32,
) -> Result<Vec<u8>> {
    capture_without(None, (left, top, width, height), out_w, out_h)
}

/// Like `capture_scaled_bgra`, leaving out this app's windows with the given title.
pub(crate) fn capture_without(
    title: Option<&'static str>, region: Bounds, out_w: i32, out_h: i32,
) -> Result<Vec<u8>> {
    if !can_record_screen() {
        bail!(RECORDING_HELP);
    }
    let (display, bounds, (source, target)) = displays()
        .into_iter()
        .filter_map(|(id, b)| Some((id, b, visible_part(region, b, (out_w, out_h))?)))
        .max_by_key(|(_, _, (s, _))| s.2 as i64 * s.3 as i64)
        .ok_or_else(|| anyhow!("Capture area is outside every display"))?;

    let filter = filter_for(display, bounds, title)?;
    let image = capture(&filter, source, target.2, target.3).inspect_err(|_| FILTERS.lock().clear())?;

    let mut pixels = vec![0u8; (out_w * out_h * 4) as usize];
    let space = unsafe { CGColorSpace::with_name(Some(objc2_core_graphics::kCGColorSpaceSRGB)) };
    const BGRA_PREMULTIPLIED: u32 = 2 | (2 << 12);
    let context = unsafe {
        CGBitmapContextCreate(
            pixels.as_mut_ptr().cast(), out_w as usize, out_h as usize, 8, out_w as usize * 4,
            space.as_deref(), BGRA_PREMULTIPLIED,
        )
    }
    .ok_or_else(|| anyhow!("macOS could not allocate the screenshot"))?;
    let at = CGPoint { x: target.0 as f64, y: (out_h - target.1 - target.3) as f64 };
    let size = CGSize { width: target.2 as f64, height: target.3 as f64 };
    CGContext::draw_image(Some(&context), CGRect { origin: at, size }, Some(&image));
    drop(context);
    Ok(pixels)
}

fn capture(filter: &SCContentFilter, source: Bounds, w: i32, h: i32) -> Result<CFRetained<CGImage>> {
    let config = unsafe { SCStreamConfiguration::new() };
    unsafe {
        config.setSourceRect(CGRect {
            origin: CGPoint { x: source.0 as f64, y: source.1 as f64 },
            size: CGSize { width: source.2 as f64, height: source.3 as f64 },
        });
        config.setWidth(w as usize);
        config.setHeight(h as usize);
        config.setScalesToFit(true);
        config.setShowsCursor(false);
    }
    let (tx, rx) = mpsc::channel();
    let done = RcBlock::new(move |image: *mut CGImage, error: *mut NSError| {
        let image = NonNull::new(image).map(|p| unsafe { CFRetained::retain(p) });
        let _ = tx.send(Sendable(image.ok_or_else(|| describe(error))));
    });
    unsafe {
        SCScreenshotManager::captureImageWithFilter_configuration_completionHandler(filter, &config, Some(&done));
    }
    rx.recv_timeout(CAPTURE_TIMEOUT)
        .map_err(|_| anyhow!("macOS did not return a screenshot in time"))?
        .0
        .map_err(|e| anyhow!("Screen capture failed: {e}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn crops_a_window_hanging_off_a_display_to_the_left() {
        let display = (-1000, 0, 0, 800);
        // Half of the window is past the left edge of that display.
        let (source, target) = visible_part((-1100, 100, 200, 100), display, (100, 50)).unwrap();
        assert_eq!((source, target), ((0, 100, 100, 100), (50, 0, 50, 50)));
        assert!(visible_part((10, 10, 50, 50), display, (50, 50)).is_none());
    }

    #[test]
    fn nearest_display_owns_points_outside_every_screen() {
        assert_eq!(distance((0, 0, 100, 100), 50, 50), 0);
        assert!(distance((0, 0, 100, 100), 130, 50) < distance((-100, 0, 0, 100), 130, 50));
    }
}

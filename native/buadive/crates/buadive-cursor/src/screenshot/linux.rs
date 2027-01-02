use anyhow::{Result, ensure};
use buadive_core::linux::Worker;
use rustix::time::{ClockId, clock_gettime};
use serde_json::json;
use std::sync::OnceLock;
use std::time::{Duration, Instant};

type Bounds = (i32, i32, i32, i32);
pub(crate) static DESKTOP: Worker = Worker::new(include_str!("desktop.py"), 65);

pub(crate) fn foreground_hwnd() -> Option<isize> {
    buadive_uia::foreground_window().map(|w| w.hwnd)
}
pub(crate) fn window_rect(hwnd: isize) -> Option<Bounds> {
    let r = buadive_uia::window_info(hwnd)?.rect;
    (!r.is_empty()).then_some((r.left, r.top, r.width(), r.height()))
}
pub(crate) fn display_at(x: i32, y: i32) -> Option<Bounds> {
    DESKTOP.call(json!(["monitor", x, y])).ok()
}
pub(crate) fn primary_screen() -> Bounds {
    DESKTOP.call(json!(["monitor"])).unwrap_or_default()
}
pub(super) fn screen_of(hwnd: isize) -> Option<Bounds> {
    let (x, y, w, h) = window_rect(hwnd)?;
    display_at(x + w / 2, y + h / 2)
}
pub(crate) fn capture_scaled_bgra(
    _hwnd: Option<isize>,
    x: i32,
    y: i32,
    w: i32,
    h: i32,
    ow: i32,
    oh: i32,
) -> Result<Vec<u8>> {
    Ok(capture_scaled_bgra_timed(_hwnd, x, y, w, h, ow, oh)?.0)
}

pub(super) fn capture_scaled_bgra_timed(
    _hwnd: Option<isize>,
    x: i32,
    y: i32,
    w: i32,
    h: i32,
    ow: i32,
    oh: i32,
) -> Result<(Vec<u8>, Option<Instant>)> {
    ensure!(
        w > 0 && h > 0 && ow > 0 && oh > 0 && i64::from(ow) * i64::from(oh) <= 64_000_000,
        "Invalid screenshot size"
    );
    let mut rgba = vec![0; (ow * oh * 4) as usize];
    let captured_ns: Option<u64> =
        DESKTOP.exchange(json!(["capture", x, y, w, h, ow, oh]), &mut rgba)?;
    for p in rgba.chunks_exact_mut(4) {
        p.swap(0, 2)
    }
    Ok((rgba, captured_ns.and_then(stream_capture_instant)))
}

fn stream_capture_instant(captured_ns: u64) -> Option<Instant> {
    // Both processes use CLOCK_MONOTONIC. Use one anchor so the same stream
    // timestamp maps to the same Instant whenever the worker reuses a frame.
    static ANCHOR: OnceLock<(Instant, u64)> = OnceLock::new();
    let &(instant, nanos) = ANCHOR.get_or_init(|| {
        let instant = Instant::now();
        let clock = clock_gettime(ClockId::Monotonic);
        let nanos = Duration::new(clock.tv_sec as u64, clock.tv_nsec as u32).as_nanos() as u64;
        (instant, nanos)
    });
    if captured_ns >= nanos {
        instant.checked_add(Duration::from_nanos(captured_ns - nanos))
    } else {
        instant.checked_sub(Duration::from_nanos(nanos - captured_ns))
    }
}

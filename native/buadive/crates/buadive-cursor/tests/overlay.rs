//! Manual smoke test for the native overlay. Does not inject any mouse or keyboard input.
#![cfg(windows)]

use buadive_core::SteeringHub;
use buadive_cursor::CursorAnimator;
use std::time::{Duration, Instant};
use windows::Win32::Foundation::{BOOL, HWND, LPARAM, RECT};
use windows::Win32::UI::WindowsAndMessaging::{
    EnumWindows, GetClassNameW, GetWindowRect, GetWindowThreadProcessId, IsWindowVisible,
};

unsafe extern "system" fn find_overlay(hwnd: HWND, data: LPARAM) -> BOOL {
    let mut pid = 0;
    unsafe { GetWindowThreadProcessId(hwnd, Some(&mut pid)) };
    if pid == std::process::id() {
        let mut name = [0u16; 64];
        let len = unsafe { GetClassNameW(hwnd, &mut name) } as usize;
        if String::from_utf16_lossy(&name[..len]) == "BUADiveCursorOverlayClass" {
            // EnumWindows runs synchronously while the caller owns this slot.
            unsafe { *(data.0 as *mut HWND) = hwnd };
            return BOOL(0);
        }
    }
    BOOL(1)
}

fn until(ms: u64, mut ready: impl FnMut() -> bool) {
    let start = Instant::now();
    while !ready() {
        assert!(
            start.elapsed() < Duration::from_millis(ms),
            "overlay timed out after {ms} ms"
        );
        std::thread::sleep(Duration::from_millis(10));
    }
}

#[test]
#[ignore = "Displays a click-through cursor briefly on an interactive Windows desktop"]
fn overlay_glides_tracks_and_fades() {
    let cursor = CursorAnimator::start(SteeringHub::new(), false).unwrap();
    let mut hwnd = HWND::default();
    until(6000, || {
        let slot = LPARAM(std::ptr::addr_of_mut!(hwnd) as isize);
        let _ = unsafe { EnumWindows(Some(find_overlay), slot) };
        !hwnd.0.is_null()
    });
    let visible = || unsafe { IsWindowVisible(hwnd).as_bool() };
    let x = || {
        let mut rect = RECT::default();
        unsafe { GetWindowRect(hwnd, &mut rect) }.unwrap();
        rect.left
    };
    assert!(cursor.glide_to(180, 220, 180, "Opening app", false));
    until(1000, visible);
    let first = x();
    assert!(cursor.glide_to(440, 300, 330, "Selecting", true));
    until(1000, || x() > first + 20 && x() < 395);
    until(1000, || x() >= 399);
    for step in 1..=20 {
        cursor.follow(440 - step * 10, 300);
        std::thread::sleep(Duration::from_millis(10));
    }
    until(1000, || x() <= 201);
    until(2000, || !visible());
    cursor.shutdown();
}

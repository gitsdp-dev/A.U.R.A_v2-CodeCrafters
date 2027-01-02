//! Monitor, DPI and window lookups through Win32.
use super::MonitorBinding;
use windows::Win32::Foundation::{HWND, POINT, RECT};
use windows::Win32::Graphics::Gdi::{
    GetMonitorInfoW, MonitorFromPoint, MONITORINFO, MONITOR_DEFAULTTONEAREST,
};
use windows::Win32::UI::HiDpi::{GetDpiForMonitor, MDT_EFFECTIVE_DPI};
use windows::Win32::UI::WindowsAndMessaging::{GetAncestor, GetWindowRect, WindowFromPoint, GA_ROOT};

pub(super) fn monitor_at(x: i32, y: i32) -> MonitorBinding {
    unsafe {
        let hmon = MonitorFromPoint(POINT { x, y }, MONITOR_DEFAULTTONEAREST);
        let mut info = MONITORINFO {
            cbSize: std::mem::size_of::<MONITORINFO>() as u32,
            ..Default::default()
        };
        let rect = if GetMonitorInfoW(hmon, &mut info).as_bool() {
            let r = info.rcMonitor;
            (r.left, r.top, r.right, r.bottom)
        } else {
            (0, 0, 1920, 1080)
        };
        let mut dpi_x = 96u32;
        let mut dpi_y = 96u32;
        let _ = GetDpiForMonitor(hmon, MDT_EFFECTIVE_DPI, &mut dpi_x, &mut dpi_y);
        let scale = (dpi_x.max(96) as f32) / 96.0;
        MonitorBinding {
            monitor_id: hmon.0 as isize,
            dpi_x: dpi_x.max(96),
            dpi_y: dpi_y.max(96),
            scale,
            monitor_rect: rect,
        }
    }
}

pub(super) fn resolve_root_hwnd_at(x: i32, y: i32) -> Option<isize> {
    unsafe {
        let hwnd = WindowFromPoint(POINT { x, y });
        if hwnd.0.is_null() {
            return None;
        }
        let root = GetAncestor(hwnd, GA_ROOT);
        let chosen = if !root.0.is_null() { root } else { hwnd };
        Some(chosen.0 as isize)
    }
}

pub(super) fn window_rect_of(hwnd_raw: isize) -> Option<(i32, i32, i32, i32)> {
    if hwnd_raw == 0 {
        return None;
    }
    unsafe {
        let mut r = RECT::default();
        GetWindowRect(HWND(hwnd_raw as *mut _), &mut r).ok()?;
        Some((r.left, r.top, r.right, r.bottom))
    }
}

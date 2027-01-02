use super::MonitorBinding;
use crate::screenshot;
pub(super) use screenshot::window_rect as window_rect_of;
pub(super) fn monitor_at(x: i32, y: i32) -> MonitorBinding {
    let (l, t, w, h) = screenshot::display_at(x, y).unwrap_or_else(screenshot::primary_screen);
    MonitorBinding {
        monitor_id: ((l as isize) << 16) ^ t as isize,
        dpi_x: 96,
        dpi_y: 96,
        scale: 1.0,
        monitor_rect: (l, t, l + w, t + h),
    }
}
pub(super) fn resolve_root_hwnd_at(x: i32, y: i32) -> Option<isize> {
    buadive_uia::window_at(x, y).map(|p| p.0)
}

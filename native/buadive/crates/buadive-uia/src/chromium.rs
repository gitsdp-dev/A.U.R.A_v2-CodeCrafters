use windows::Win32::Foundation::{BOOL, HWND, LPARAM, LRESULT, WPARAM};
use windows::Win32::UI::WindowsAndMessaging::{
    EnumChildWindows, GetClassNameW, SendMessageTimeoutW, OBJID_CLIENT, SMTO_ABORTIFHUNG,
    WM_GETOBJECT,
};

/// Chromium's internal screen-reader honeypot object ID (1).
/// Querying WM_GETOBJECT with LPARAM(1) wakes up full renderer accessibility in Chrome, Edge,
/// Brave, Electron, and WebView2 without requiring a browser restart.
const CHROMIUM_SCREEN_READER_HONEYPOT: isize = 1;

unsafe extern "system" fn enum_child_wake_proc(hwnd: HWND, _lparam: LPARAM) -> BOOL {
    let mut class_buf = [0u16; 128];
    let len = unsafe { GetClassNameW(hwnd, &mut class_buf) } as usize;
    if len > 0 {
        let class_name = String::from_utf16_lossy(&class_buf[..len]);
        if class_name.contains("Chrome_RenderWidgetHostHWND")
            || class_name.contains("Intermediate D3D Window")
            || class_name.contains("WebView")
        {
            ping_accessibility(hwnd);
        }
    }
    BOOL(1)
}

fn ping_accessibility(hwnd: HWND) {
    if hwnd.0.is_null() {
        return;
    }
    let mut out = LRESULT(0);
    unsafe {
        let _ = SendMessageTimeoutW(
            hwnd,
            WM_GETOBJECT,
            WPARAM(0),
            LPARAM(CHROMIUM_SCREEN_READER_HONEYPOT),
            SMTO_ABORTIFHUNG,
            40,
            Some(&mut out as *mut LRESULT as *mut usize),
        );
        let _ = SendMessageTimeoutW(
            hwnd,
            WM_GETOBJECT,
            WPARAM(0),
            LPARAM(OBJID_CLIENT.0 as isize),
            SMTO_ABORTIFHUNG,
            40,
            Some(&mut out as *mut LRESULT as *mut usize),
        );
    }
}

/// Wakes up Chromium/Electron/WebView2 accessibility if `hwnd` belongs to a Chromium-based window.
pub fn wake_chromium_accessibility(hwnd: HWND, class_name: &str, process_name: &str) {
    let proc_lower = process_name.to_ascii_lowercase();
    let is_chromium_like = class_name.contains("Chrome_WidgetWin")
        || proc_lower.contains("chrome")
        || proc_lower.contains("msedge")
        || proc_lower.contains("brave")
        || proc_lower.contains("electron")
        || proc_lower.contains("code.exe")
        || proc_lower.contains("discord")
        || proc_lower.contains("slack")
        || proc_lower.contains("spotify")
        || proc_lower.contains("notion")
        || proc_lower.contains("obsidian");

    if !is_chromium_like {
        return;
    }

    ping_accessibility(hwnd);
    unsafe {
        let _ = EnumChildWindows(hwnd, Some(enum_child_wake_proc), LPARAM(0));
    }
}

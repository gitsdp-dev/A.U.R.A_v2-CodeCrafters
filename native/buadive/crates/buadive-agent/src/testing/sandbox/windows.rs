use super::SandboxState;
use anyhow::Result;
use parking_lot::Mutex;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use windows::core::w;
use windows::Win32::Foundation::{HWND, LPARAM, LRESULT, WPARAM};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::UI::WindowsAndMessaging::{
    CreateWindowExW, DefWindowProcW, DispatchMessageW, GetMessageW, GetWindowTextW,
    PostQuitMessage, RegisterClassW, SendMessageW, SetWindowTextW, ShowWindow, TranslateMessage,
    BM_GETCHECK, CS_HREDRAW, CS_VREDRAW, HMENU, MSG, SW_SHOWNORMAL, WM_COMMAND, WM_DESTROY,
    WNDCLASSW, WS_BORDER, WS_CAPTION, WS_CHILD, WS_OVERLAPPED, WS_SYSMENU, WS_TABSTOP, WS_VISIBLE,
};

const ID_EDIT_QUERY: usize = 101;
const ID_BTN_SUBMIT: usize = 102;
const ID_CHK_TURBO: usize = 103;
const ID_BTN_COUNTER: usize = 104;
const ID_LBL_STATUS: usize = 105;

const BS_AUTOCHECKBOX_U32: u32 = 0x0003;
const ES_AUTOHSCROLL_U32: u32 = 0x0080;

static SANDBOX_STATE: std::sync::OnceLock<Arc<Mutex<SandboxState>>> = std::sync::OnceLock::new();
static SANDBOX_CTRLS: std::sync::OnceLock<Arc<Mutex<(isize, isize, isize)>>> =
    std::sync::OnceLock::new();
static SANDBOX_STATE_FILE: std::sync::OnceLock<Arc<Mutex<Option<PathBuf>>>> =
    std::sync::OnceLock::new();

fn shared_state() -> &'static Arc<Mutex<SandboxState>> {
    SANDBOX_STATE.get_or_init(|| Arc::new(Mutex::new(SandboxState::default())))
}

fn shared_ctrls() -> &'static Arc<Mutex<(isize, isize, isize)>> {
    SANDBOX_CTRLS.get_or_init(|| Arc::new(Mutex::new((0, 0, 0))))
}

fn shared_state_file() -> &'static Arc<Mutex<Option<PathBuf>>> {
    SANDBOX_STATE_FILE.get_or_init(|| Arc::new(Mutex::new(None)))
}

/// Entry point invoked by `buadive sandbox-window --state-file <path>`.
pub fn run_sandbox_window_process(state_file: &Path) -> Result<()> {
    *shared_state_file().lock() = Some(state_file.to_path_buf());
    let hwnd = create_sandbox_window()?;
    {
        let mut st = shared_state().lock();
        *st = SandboxState {
            hwnd: hwnd.0 as isize,
            query_text: String::new(),
            submitted_text: String::new(),
            turbo_enabled: false,
            counter: 0,
            status_label: "Status: Ready | Count: 0 | Turbo: OFF".into(),
        };
        persist_sandbox_state(&st);
    }

    let mut msg = MSG::default();
    unsafe {
        while GetMessageW(&mut msg, None, 0, 0).as_bool() {
            let _ = TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
    }
    Ok(())
}

fn persist_sandbox_state(st: &SandboxState) {
    if let Some(ref path) = *shared_state_file().lock() {
        if let Ok(json) = serde_json::to_string(st) {
            let _ = std::fs::write(path, json);
        }
    }
}

unsafe extern "system" fn sandbox_wnd_proc(
    hwnd: HWND,
    msg: u32,
    wparam: WPARAM,
    lparam: LPARAM,
) -> LRESULT {
    match msg {
        WM_COMMAND => {
            let ctrl_id = (wparam.0 & 0xFFFF) as usize;
            let (edit_h, chk_h, lbl_h) = *shared_ctrls().lock();
            let edit_hwnd = HWND(edit_h as *mut core::ffi::c_void);
            let chk_hwnd = HWND(chk_h as *mut core::ffi::c_void);
            let lbl_hwnd = HWND(lbl_h as *mut core::ffi::c_void);

            let mut updated = false;
            {
                let mut st = shared_state().lock();
                if ctrl_id == ID_BTN_SUBMIT {
                    let mut buf = [0u16; 256];
                    let len = unsafe { GetWindowTextW(edit_hwnd, &mut buf) } as usize;
                    st.query_text = String::from_utf16_lossy(&buf[..len]);
                    st.submitted_text = st.query_text.clone();
                    updated = true;
                } else if ctrl_id == ID_CHK_TURBO {
                    let checked = unsafe { SendMessageW(chk_hwnd, BM_GETCHECK, WPARAM(0), LPARAM(0)) };
                    st.turbo_enabled = checked.0 != 0;
                    updated = true;
                } else if ctrl_id == ID_BTN_COUNTER {
                    st.counter += 1;
                    updated = true;
                }
                if updated {
                    st.status_label = st.describe();
                    persist_sandbox_state(&st);
                    let wide: Vec<u16> = st
                        .status_label
                        .encode_utf16()
                        .chain(std::iter::once(0))
                        .collect();
                    unsafe {
                        let _ = SetWindowTextW(lbl_hwnd, windows::core::PCWSTR(wide.as_ptr()));
                    }
                }
            }
            LRESULT(0)
        }
        WM_DESTROY => {
            unsafe { PostQuitMessage(0) };
            LRESULT(0)
        }
        _ => unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) },
    }
}

fn create_sandbox_window() -> Result<HWND> {
    unsafe {
        let hinstance = GetModuleHandleW(None)?;
        let class_name = w!("BUADiveSandboxWindowClass");
        let wc = WNDCLASSW {
            style: CS_HREDRAW | CS_VREDRAW,
            lpfnWndProc: Some(sandbox_wnd_proc),
            hInstance: hinstance.into(),
            lpszClassName: class_name,
            ..Default::default()
        };
        let _ = RegisterClassW(&wc);

        let hwnd = CreateWindowExW(
            Default::default(),
            class_name,
            w!("BUADive Sandbox Target"),
            WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU | WS_VISIBLE,
            180,
            180,
            460,
            260,
            None,
            None,
            hinstance,
            None,
        )?;

        let edit = CreateWindowExW(
            Default::default(),
            w!("EDIT"),
            w!(""),
            WS_CHILD
                | WS_VISIBLE
                | WS_BORDER
                | WS_TABSTOP
                | windows::Win32::UI::WindowsAndMessaging::WINDOW_STYLE(ES_AUTOHSCROLL_U32),
            20,
            24,
            280,
            30,
            hwnd,
            HMENU(ID_EDIT_QUERY as *mut core::ffi::c_void),
            hinstance,
            None,
        )?;

        let _submit = CreateWindowExW(
            Default::default(),
            w!("BUTTON"),
            w!("Submit Query"),
            WS_CHILD | WS_VISIBLE | WS_TABSTOP,
            312,
            24,
            116,
            30,
            hwnd,
            HMENU(ID_BTN_SUBMIT as *mut core::ffi::c_void),
            hinstance,
            None,
        )?;

        let chk = CreateWindowExW(
            Default::default(),
            w!("BUTTON"),
            w!("Enable Turbo"),
            WS_CHILD
                | WS_VISIBLE
                | WS_TABSTOP
                | windows::Win32::UI::WindowsAndMessaging::WINDOW_STYLE(BS_AUTOCHECKBOX_U32),
            20,
            74,
            160,
            28,
            hwnd,
            HMENU(ID_CHK_TURBO as *mut core::ffi::c_void),
            hinstance,
            None,
        )?;

        let _counter = CreateWindowExW(
            Default::default(),
            w!("BUTTON"),
            w!("Increment Counter"),
            WS_CHILD | WS_VISIBLE | WS_TABSTOP,
            200,
            72,
            160,
            32,
            hwnd,
            HMENU(ID_BTN_COUNTER as *mut core::ffi::c_void),
            hinstance,
            None,
        )?;

        let lbl = CreateWindowExW(
            Default::default(),
            w!("STATIC"),
            w!("Status: Ready | Count: 0 | Turbo: OFF"),
            WS_CHILD | WS_VISIBLE,
            20,
            132,
            410,
            44,
            hwnd,
            HMENU(ID_LBL_STATUS as *mut core::ffi::c_void),
            hinstance,
            None,
        )?;

        *shared_ctrls().lock() = (edit.0 as isize, chk.0 as isize, lbl.0 as isize);

        let _ = ShowWindow(hwnd, SW_SHOWNORMAL);
        Ok(hwnd)
    }
}

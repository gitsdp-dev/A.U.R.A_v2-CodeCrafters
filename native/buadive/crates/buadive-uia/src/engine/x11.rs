//! X11/EWMH window inventory and management.
//!
//! Apps such as Firefox never register on the accessibility bus, and minimal
//! X11 desktops often ship without `wmctrl`/`xdotool`. EWMH root window
//! properties are the ground truth for managed windows, geometry and the
//! active window, so those windows are listed and driven directly here.

use crate::types::{Rect, WindowInfo};
use anyhow::{anyhow, Result};
use x11rb::connection::Connection;
use x11rb::protocol::xproto::{
    Atom, AtomEnum, ClientMessageEvent, ConfigureWindowAux, ConnectionExt, EventMask, StackMode,
    Window,
};
use x11rb::rust_connection::RustConnection;

/// An EWMH-managed window with the owning pid when the client published one.
pub struct X11Window {
    pub pid: Option<u32>,
    pub info: WindowInfo,
}

struct Atoms {
    client_list: Atom,
    client_list_stacking: Atom,
    active_window: Atom,
    wm_name: Atom,
    wm_pid: Atom,
    wm_state: Atom,
    wm_state_hidden: Atom,
    wm_state_maximized_vert: Atom,
    wm_state_maximized_horz: Atom,
    wm_window_type: Atom,
    wm_window_type_desktop: Atom,
    wm_window_type_dock: Atom,
    close_window: Atom,
    wm_change_state: Atom,
}

impl Atoms {
    fn new(conn: &RustConnection) -> Result<Self> {
        let intern = |name: &[u8]| -> Result<Atom> {
            Ok(conn.intern_atom(false, name)?.reply()?.atom)
        };
        Ok(Self {
            client_list: intern(b"_NET_CLIENT_LIST")?,
            client_list_stacking: intern(b"_NET_CLIENT_LIST_STACKING")?,
            active_window: intern(b"_NET_ACTIVE_WINDOW")?,
            wm_name: intern(b"_NET_WM_NAME")?,
            wm_pid: intern(b"_NET_WM_PID")?,
            wm_state: intern(b"_NET_WM_STATE")?,
            wm_state_hidden: intern(b"_NET_WM_STATE_HIDDEN")?,
            wm_state_maximized_vert: intern(b"_NET_WM_STATE_MAXIMIZED_VERT")?,
            wm_state_maximized_horz: intern(b"_NET_WM_STATE_MAXIMIZED_HORZ")?,
            wm_window_type: intern(b"_NET_WM_WINDOW_TYPE")?,
            wm_window_type_desktop: intern(b"_NET_WM_WINDOW_TYPE_DESKTOP")?,
            wm_window_type_dock: intern(b"_NET_WM_WINDOW_TYPE_DOCK")?,
            close_window: intern(b"_NET_CLOSE_WINDOW")?,
            wm_change_state: intern(b"WM_CHANGE_STATE")?,
        })
    }
}

fn connect() -> Result<(RustConnection, Window, Atoms)> {
    let (conn, screen_num) = RustConnection::connect(None)?;
    let root = conn.setup().roots[screen_num].root;
    let atoms = Atoms::new(&conn)?;
    Ok((conn, root, atoms))
}

/// EWMH-managed windows in stacking order (bottom to top).
pub fn list_windows() -> Vec<X11Window> {
    let Ok((conn, root, atoms)) = connect() else {
        return Vec::new();
    };
    list_with(&conn, root, &atoms).unwrap_or_default()
}

// Use the same managed-window and self/overlay filters as the full inventory.
pub(super) fn active_window() -> Option<X11Window> {
    let (conn, root, atoms) = connect().ok()?;
    let (clients, active) = managed_windows(&conn, root, &atoms);
    let xid = active.filter(|xid| clients.contains(xid))?;
    describe(&conn, root, xid, true, &atoms)
}

fn managed_windows(
    conn: &RustConnection,
    root: Window,
    atoms: &Atoms,
) -> (Vec<Window>, Option<Window>) {
    let stacking = property32(conn, root, atoms.client_list_stacking).unwrap_or_default();
    let client_list = property32(conn, root, atoms.client_list).unwrap_or_default();
    let active = property32(conn, root, atoms.active_window)
        .and_then(|v| v.first().copied())
        .filter(|id| *id != 0);
    (
        if stacking.is_empty() {
            client_list
        } else {
            stacking
        },
        active,
    )
}

fn list_with(conn: &RustConnection, root: Window, atoms: &Atoms) -> Result<Vec<X11Window>> {
    let (clients, active) = managed_windows(conn, root, atoms);
    let mut out = Vec::with_capacity(clients.len());
    for xid in clients {
        if let Some(window) = describe(conn, root, xid, active == Some(xid), atoms) {
            out.push(window);
        }
    }
    Ok(out)
}

fn property32(conn: &RustConnection, win: Window, prop: Atom) -> Option<Vec<u32>> {
    let reply = conn
        .get_property(false, win, prop, AtomEnum::ANY, 0, 4096)
        .ok()?
        .reply()
        .ok()?;
    if reply.format != 32 {
        return None;
    }
    Some(reply.value32().map(|it| it.collect()).unwrap_or_default())
}

fn text_property(conn: &RustConnection, win: Window, prop: Atom) -> Option<String> {
    let reply = conn
        .get_property(false, win, prop, AtomEnum::ANY, 0, 1024)
        .ok()?
        .reply()
        .ok()?;
    if reply.format != 8 || reply.value.is_empty() {
        return None;
    }
    let text = String::from_utf8_lossy(&reply.value);
    let text = text.trim_end_matches('\0').trim();
    (!text.is_empty()).then(|| text.to_string())
}

fn wm_class(conn: &RustConnection, win: Window) -> Option<(String, String)> {
    let reply = conn
        .get_property(false, win, AtomEnum::WM_CLASS, AtomEnum::STRING, 0, 256)
        .ok()?
        .reply()
        .ok()?;
    if reply.format != 8 || reply.value.is_empty() {
        return None;
    }
    let mut parts = reply
        .value
        .split(|byte| *byte == 0)
        .filter(|part| !part.is_empty())
        .map(|part| String::from_utf8_lossy(part).into_owned());
    let instance = parts.next().unwrap_or_default();
    let class = parts.next().unwrap_or_else(|| instance.clone());
    Some((instance, class))
}

fn process_name(pid: u32) -> Option<String> {
    let exe = std::fs::read_link(format!("/proc/{pid}/exe"))
        .ok()
        .and_then(|path| path.file_name().map(|name| name.to_string_lossy().into_owned()))
        .filter(|name| !name.is_empty());
    if exe.is_some() {
        return exe;
    }
    let comm = std::fs::read_to_string(format!("/proc/{pid}/comm")).ok()?;
    let comm = comm.trim();
    (!comm.is_empty()).then(|| comm.to_string())
}

fn describe(
    conn: &RustConnection,
    root: Window,
    xid: Window,
    is_foreground: bool,
    atoms: &Atoms,
) -> Option<X11Window> {
    let types = property32(conn, xid, atoms.wm_window_type).unwrap_or_default();
    if types
        .iter()
        .any(|kind| *kind == atoms.wm_window_type_desktop || *kind == atoms.wm_window_type_dock)
    {
        return None;
    }
    let pid = property32(conn, xid, atoms.wm_pid)
        .and_then(|v| v.first().copied())
        .filter(|pid| *pid > 0);
    if pid == Some(std::process::id()) {
        return None;
    }
    let process_name = pid
        .and_then(process_name)
        .or_else(|| wm_class(conn, xid).map(|(_, class)| class.to_ascii_lowercase()))
        .unwrap_or_default();
    if crate::engine::is_self_process(&process_name) {
        return None;
    }
    let title = text_property(conn, xid, atoms.wm_name)
        .or_else(|| text_property(conn, xid, AtomEnum::WM_NAME.into()))
        .unwrap_or_default();
    let geometry = conn.get_geometry(xid).ok()?.reply().ok()?;
    let origin = conn
        .translate_coordinates(xid, root, 0, 0)
        .ok()?
        .reply()
        .ok()?;
    let states = property32(conn, xid, atoms.wm_state).unwrap_or_default();
    let left = origin.dst_x as i32;
    let top = origin.dst_y as i32;
    Some(X11Window {
        pid,
        info: WindowInfo {
            hwnd: xid as isize,
            title,
            process_name,
            class_name: wm_class(conn, xid).map(|(_, class)| class).unwrap_or_default(),
            rect: Rect {
                left,
                top,
                right: left + geometry.width as i32,
                bottom: top + geometry.height as i32,
            },
            is_minimized: states.contains(&atoms.wm_state_hidden),
            is_maximized: states.contains(&atoms.wm_state_maximized_vert)
                && states.contains(&atoms.wm_state_maximized_horz),
            is_foreground,
        },
    })
}

/// Applies `action` (`Focus`, `Minimize`, `Maximize`, `Restore`, `Close`) to the
/// X11 window behind a desktop handle. `hwnd` may itself be an X11 window id or
/// an accessibility handle whose high bits hold the owning pid.
pub fn manage_window(hwnd: isize, title: Option<&str>, action: &str) -> Result<()> {
    let (conn, root, atoms) = connect()?;
    let windows = list_with(&conn, root, &atoms)?;
    let xid = resolve_xid(&windows, hwnd, title)?;
    match action {
        "Focus" => activate(&conn, root, &atoms, xid)?,
        "Minimize" => {
            // ICCCM 4.1.4: WM_CHANGE_STATE(IconicState) asks the WM to iconify.
            send_root_message(&conn, root, xid, atoms.wm_change_state, [3, 0, 0, 0, 0])?;
        }
        "Maximize" => set_state(
            &conn,
            root,
            &atoms,
            xid,
            1,
            atoms.wm_state_maximized_vert,
            atoms.wm_state_maximized_horz,
        )?,
        "Restore" => {
            set_state(
                &conn,
                root,
                &atoms,
                xid,
                0,
                atoms.wm_state_maximized_vert,
                atoms.wm_state_maximized_horz,
            )?;
            if windows
                .iter()
                .any(|w| w.info.hwnd == xid as isize && w.info.is_minimized)
            {
                activate(&conn, root, &atoms, xid)?;
            }
        }
        "Close" => {
            send_root_message(&conn, root, xid, atoms.close_window, [0, 2, 0, 0, 0])?;
        }
        other => return Err(anyhow!("Unsupported window action '{other}'")),
    }
    conn.flush()?;
    Ok(())
}

fn resolve_xid(windows: &[X11Window], hwnd: isize, title: Option<&str>) -> Result<Window> {
    if hwnd > 0 && windows.iter().any(|w| w.info.hwnd == hwnd) {
        return Ok(hwnd as Window);
    }
    // Accessibility handles pack the owning pid in the high bits (`pid << 16 | slot`).
    let pid = u32::try_from(hwnd >> 16)
        .ok()
        .filter(|pid| *pid > 0)
        .ok_or_else(|| anyhow!("Unknown desktop window handle {hwnd}"))?;
    let candidates: Vec<&X11Window> = windows.iter().filter(|w| w.pid == Some(pid)).collect();
    let exact = title
        .map(str::trim)
        .filter(|title| !title.is_empty())
        .and_then(|title| {
            candidates
                .iter()
                .rev()
                .find(|w| w.info.title.trim() == title)
                .copied()
        });
    exact
        .or_else(|| candidates.last().copied())
        .map(|w| w.info.hwnd as Window)
        .ok_or_else(|| anyhow!("No X11 window matches handle {hwnd}"))
}

fn activate(
    conn: &RustConnection,
    root: Window,
    atoms: &Atoms,
    xid: Window,
) -> Result<()> {
    // Source indication 2 (pager) bypasses focus-stealing prevention and
    // de-iconifies minimized windows, matching what `wmctrl -a` does.
    send_root_message(conn, root, xid, atoms.active_window, [2, 0, 0, 0, 0])?;
    let _ = conn.configure_window(xid, &ConfigureWindowAux::new().stack_mode(StackMode::ABOVE));
    Ok(())
}

fn set_state(
    conn: &RustConnection,
    root: Window,
    atoms: &Atoms,
    xid: Window,
    op: u32,
    first: Atom,
    second: Atom,
) -> Result<()> {
    // _NET_WM_STATE client message: 0 = remove, 1 = add, 2 = pager source.
    send_root_message(conn, root, xid, atoms.wm_state, [op, first, second, 2, 0])
}

fn send_root_message(
    conn: &RustConnection,
    root: Window,
    target: Window,
    kind: Atom,
    data: [u32; 5],
) -> Result<()> {
    let event = ClientMessageEvent::new(32, target, kind, data);
    conn.send_event(
        false,
        root,
        EventMask::SUBSTRUCTURE_REDIRECT | EventMask::SUBSTRUCTURE_NOTIFY,
        event,
    )?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn window(hwnd: isize, pid: Option<u32>, title: &str) -> X11Window {
        X11Window {
            pid,
            info: WindowInfo {
                hwnd,
                title: title.into(),
                ..Default::default()
            },
        }
    }

    #[test]
    fn resolves_x11_windows_and_accessibility_handles() {
        let windows = vec![
            window(0x4400017, Some(363341), "Dashboard | Zero-Bot.net — Mozilla Firefox"),
            window(0x4400238, Some(363341), "Mozilla Firefox"),
            window(0x7e00004, Some(28746), "Brave"),
        ];
        // An X11 window id is used as-is.
        assert_eq!(resolve_xid(&windows, 0x4400017, None).unwrap(), 0x4400017);
        // An AT-SPI handle (`pid << 16 | slot`) resolves by pid and title.
        let handle = (363341 << 16) | 4;
        assert_eq!(
            resolve_xid(&windows, handle, Some("Dashboard | Zero-Bot.net — Mozilla Firefox")).unwrap(),
            0x4400017
        );
        assert_eq!(
            resolve_xid(&windows, handle, Some("Mozilla Firefox")).unwrap(),
            0x4400238
        );
        // Without a title the topmost window of that pid is used.
        assert_eq!(resolve_xid(&windows, handle, None).unwrap(), 0x4400238);
        assert!(resolve_xid(&windows, (999 << 16) | 1, None).is_err());
        assert!(resolve_xid(&windows, 0, None).is_err());
    }
}


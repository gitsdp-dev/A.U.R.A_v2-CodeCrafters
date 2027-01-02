//! WinEvent hooks, installed only while a task runs.
use super::RawWinSignal;
use anyhow::Result;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc, OnceLock};
use std::time::Duration;
use windows::Win32::Foundation::HWND;
use windows::Win32::UI::Accessibility::{SetWinEventHook, UnhookWinEvent, HWINEVENTHOOK};
use windows::Win32::UI::WindowsAndMessaging::{
    DispatchMessageW, PeekMessageW, TranslateMessage, EVENT_OBJECT_FOCUS,
    EVENT_SYSTEM_FOREGROUND, MSG, PM_REMOVE, WINEVENT_OUTOFCONTEXT, WINEVENT_SKIPOWNPROCESS,
};

static HOOK_TX: OnceLock<parking_lot::Mutex<Option<mpsc::Sender<RawWinSignal>>>> = OnceLock::new();
static HOOK_ACTIVE: AtomicBool = AtomicBool::new(false);

fn hook_tx_slot() -> &'static parking_lot::Mutex<Option<mpsc::Sender<RawWinSignal>>> {
    HOOK_TX.get_or_init(|| parking_lot::Mutex::new(None))
}

/// Asynchronous out-of-context WinEvent callback (`WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS`).
/// Never blocks other Windows processes, never injects DLLs, never hooks our own GUI process,
/// and never makes synchronous COM/UIA calls inside the callback!
unsafe extern "system" fn win_event_proc(
    _hook: HWINEVENTHOOK,
    event: u32,
    _hwnd: HWND,
    _id_object: i32,
    _id_child: i32,
    _id_event_thread: u32,
    _event_time: u32,
) {
    if !HOOK_ACTIVE.load(Ordering::Relaxed) {
        return;
    }
    let sig = if event == EVENT_SYSTEM_FOREGROUND {
        RawWinSignal::ForegroundChanged
    } else if event == EVENT_OBJECT_FOCUS {
        RawWinSignal::FocusChanged
    } else {
        return;
    };
    if let Some(guard) = hook_tx_slot().try_lock() {
        if let Some(ref tx) = *guard {
            let _ = tx.send(sig);
        }
    }
}

pub(super) fn disarm() {
    HOOK_ACTIVE.store(false, Ordering::SeqCst);
}

pub(super) fn spawn(
    active_hook: Arc<AtomicBool>,
    shutdown_hook: Arc<AtomicBool>,
    sig_tx: mpsc::Sender<RawWinSignal>,
) -> Result<()> {
    *hook_tx_slot().lock() = Some(sig_tx);

    // Lightweight WinEvent hook thread. Installs out-of-context hooks ONLY when
    // `active_task` is true, pumps its own message queue, and immediately unhooks on idle!
    std::thread::Builder::new()
        .name("buadive-winevent-watcher".into())
        .spawn(move || unsafe {
            let mut hooks: Vec<HWINEVENTHOOK> = Vec::new();
            let flags = WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS;

            while !shutdown_hook.load(Ordering::Relaxed) {
                let want_active = active_hook.load(Ordering::Relaxed);
                HOOK_ACTIVE.store(want_active, Ordering::Relaxed);

                if want_active && hooks.is_empty() {
                    // Watch real window/focus transitions only — never hook EVENT_OBJECT_VALUECHANGE
                    // (countdown timers & our own typing fire it 10x/s and saturate Chromium's UIA thread!).
                    for &(min_ev, max_ev) in &[
                        (EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND),
                        (EVENT_OBJECT_FOCUS, EVENT_OBJECT_FOCUS),
                    ] {
                        let h = SetWinEventHook(
                            min_ev,
                            max_ev,
                            None,
                            Some(win_event_proc),
                            0,
                            0,
                            flags,
                        );
                        if !h.is_invalid() {
                            hooks.push(h);
                        }
                    }
                } else if !want_active && !hooks.is_empty() {
                    for h in hooks.drain(..) {
                        let _ = UnhookWinEvent(h);
                    }
                }

                if !hooks.is_empty() {
                    let mut msg = MSG::default();
                    while PeekMessageW(&mut msg, None, 0, 0, PM_REMOVE).as_bool() {
                        let _ = TranslateMessage(&msg);
                        DispatchMessageW(&msg);
                    }
                    std::thread::sleep(Duration::from_millis(20));
                } else {
                    // Completely idle: zero hooks registered, minimal sleep
                    std::thread::sleep(Duration::from_millis(100));
                }
            }

            HOOK_ACTIVE.store(false, Ordering::Relaxed);
            for h in hooks.drain(..) {
                let _ = UnhookWinEvent(h);
            }
        })?;
    Ok(())
}

use crate::engine::{is_self_process, UiaEngine};
use crate::types::UiSnapshot;
use anyhow::Result;
use buadive_core::{SteerEvent, SteeringHub};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{mpsc, Arc};
use std::time::{Duration, Instant};
use tokio::sync::watch;

#[cfg(windows)]
#[path = "watcher/windows.rs"]
mod platform;
#[cfg(target_os = "macos")]
#[path = "watcher/macos.rs"]
mod platform;
#[cfg(target_os = "linux")]
#[path = "watcher/linux.rs"]
mod platform;

/// Cloneable subscribe-before-dispatch UIA screen-revision signal (DIVE2.md §Desktop).
/// Callers subscribe before dispatching an action, inspect once after dispatch, and wake on
/// the exact revision bump when Windows reports a relevant foreground/focus/DOM transition.
#[derive(Clone)]
pub struct UiaChangeSignal {
    revision: Arc<AtomicU64>,
    tx: watch::Sender<u64>,
}

impl Default for UiaChangeSignal {
    fn default() -> Self {
        Self::new()
    }
}

impl UiaChangeSignal {
    pub fn new() -> Self {
        let (tx, _rx) = watch::channel(0u64);
        Self {
            revision: Arc::new(AtomicU64::new(0)),
            tx,
        }
    }

    pub fn current(&self) -> u64 {
        self.revision.load(Ordering::Acquire)
    }

    pub fn subscribe(&self) -> watch::Receiver<u64> {
        self.tx.subscribe()
    }

    pub fn notify_change(&self) -> u64 {
        let next = self.revision.fetch_add(1, Ordering::AcqRel) + 1;
        let _ = self.tx.send(next);
        next
    }
}

#[derive(Debug, Clone)]
enum RawWinSignal {
    ForegroundChanged,
    FocusChanged,
}

/// Safe, zero-hang real-time Windows DOM-change watcher.
///
/// Uses `SetWinEventHook(WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS)` ONLY while an agent
/// task is actively running (hooks are unhooked when idle for 0% CPU and zero shell interference).
pub struct UiaEventWatcher {
    active_task: Arc<AtomicBool>,
    shutdown: Arc<AtomicBool>,
    signal: UiaChangeSignal,
}

impl UiaEventWatcher {
    pub fn start(
        uia: UiaEngine,
        hub: SteeringHub,
        debounce_ms: u64,
        runtime: tokio::runtime::Handle,
    ) -> Result<Self> {
        let active_task = Arc::new(AtomicBool::new(false));
        let shutdown = Arc::new(AtomicBool::new(false));
        let signal = UiaChangeSignal::new();

        let (sig_tx, sig_rx) = mpsc::channel::<RawWinSignal>();
        // Thread 1: platform focus and foreground signals.
        platform::spawn(Arc::clone(&active_task), Arc::clone(&shutdown), sig_tx)?;

        // Thread 2: Smart debouncer + structural UIA diff emitter (runs ONLY during active tasks)
        let active_deb = Arc::clone(&active_task);
        let shutdown_deb = Arc::clone(&shutdown);
        let signal_deb = signal.clone();
        std::thread::Builder::new()
            .name("buadive-uia-debouncer".into())
            .spawn(move || {
                let mut last_snap: Option<UiSnapshot> = None;
                let debounce = Duration::from_millis(debounce_ms.clamp(80, 350));

                while !shutdown_deb.load(Ordering::Relaxed) {
                    let _first = match sig_rx.recv_timeout(Duration::from_millis(150)) {
                        Ok(s) => s,
                        Err(mpsc::RecvTimeoutError::Timeout) => continue,
                        Err(mpsc::RecvTimeoutError::Disconnected) => break,
                    };

                    // Notify subscribe-before-dispatch waiters immediately on real WinEvent!
                    signal_deb.notify_change();

                    if !active_deb.load(Ordering::Relaxed) {
                        while sig_rx.try_recv().is_ok() {}
                        last_snap = None;
                        continue;
                    }

                    // Coalesce burst of WinEvents over debounce window
                    let deadline = Instant::now() + debounce;
                    while Instant::now() < deadline {
                        if shutdown_deb.load(Ordering::Relaxed) {
                            break;
                        }
                        let rem = deadline.saturating_duration_since(Instant::now());
                        if sig_rx.recv_timeout(rem).is_err() {
                            break;
                        }
                    }

                    if shutdown_deb.load(Ordering::Relaxed) || !active_deb.load(Ordering::Relaxed) {
                        continue;
                    }

                    // Take a bounded foreground UIA snapshot and emit only meaningful structural diffs
                    // (ignore our own Companion UI updates so we never self-steer!).
                    let captured = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                        runtime.block_on(uia.capture_foreground(55, true))
                    }));
                    let Ok(snap_res) = captured else {
                        break;
                    };
                    if let Ok(curr) = snap_res {
                        if is_self_process(&curr.window.process_name) {
                            continue;
                        }
                        let diff = last_snap.as_ref().and_then(|prev| curr.diff_from(prev));
                        last_snap = Some(curr);
                        if let Some(d) = diff {
                            signal_deb.notify_change();
                            hub.send(SteerEvent::dom_change(d));
                        }
                    }
                }
            })?;

        Ok(Self {
            active_task,
            shutdown,
            signal,
        })
    }

    /// Enable or disable live DOM-change steering hooks (unhooks completely when idle!).
    pub fn set_task_active(&self, active: bool) {
        self.active_task.store(active, Ordering::SeqCst);
    }

    pub fn active_flag(&self) -> Arc<AtomicBool> {
        Arc::clone(&self.active_task)
    }

    pub fn change_signal(&self) -> UiaChangeSignal {
        self.signal.clone()
    }
}

impl Drop for UiaEventWatcher {
    fn drop(&mut self) {
        self.active_task.store(false, Ordering::SeqCst);
        self.shutdown.store(true, Ordering::SeqCst);
        platform::disarm();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn subscribe_before_dispatch_wakes_immediately_on_change() {
        let signal = UiaChangeSignal::new();
        let mut rx = signal.subscribe();
        assert_eq!(signal.current(), 0);
        let bumped = signal.notify_change();
        assert_eq!(bumped, 1);
        rx.changed().await.unwrap();
        assert_eq!(*rx.borrow(), 1);
    }
}

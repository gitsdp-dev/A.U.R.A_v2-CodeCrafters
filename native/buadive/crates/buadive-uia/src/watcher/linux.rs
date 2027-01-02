use super::*;
pub(super) fn disarm() {}
pub(super) fn spawn(
    active: Arc<AtomicBool>,
    shutdown: Arc<AtomicBool>,
    tx: mpsc::Sender<RawWinSignal>,
) -> Result<()> {
    std::thread::Builder::new()
        .name("buadive-atspi-watch".into())
        .spawn(move || {
            let mut last = None;
            let worker = buadive_core::linux::Worker::new(crate::engine::SCRIPT, 2);
            while !shutdown.load(Ordering::Relaxed) {
                std::thread::sleep(Duration::from_millis(240));
                if !active.load(Ordering::Relaxed) {
                    last = None;
                    continue;
                }
                let Ok((current, focused)) = worker
                    .call::<(Option<isize>, Option<crate::UiNode>)>(serde_json::json!(["watch"]))
                else {
                    continue;
                };
                let next = (current, focused.map(|n| n.fingerprint()));
                if let Some(prev) = last.replace(next.clone()) {
                    if prev != next
                        && tx
                            .send(if prev.0 != current {
                                RawWinSignal::ForegroundChanged
                            } else {
                                RawWinSignal::FocusChanged
                            })
                            .is_err()
                    {
                        break;
                    }
                }
            }
        })?;
    Ok(())
}

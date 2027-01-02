//! Concurrent session preparation (DIVE2.md §1 / Skydive-Neo).
//!
//! Overlaps foreground UIA snapshot capture, scoped provider readiness verification, and
//! lightweight network health checking the moment activation or filler speech begins —
//! skipping work that is already fresh and cancelling cleanly on Stop.

use crate::observer::ObservationTicket;
use buadive_core::{AppConfig, NetworkSnapshot, SteeringHub};
use buadive_providers::ProviderEngine;
use buadive_uia::{UiSnapshot, UiaEngine};
use parking_lot::Mutex;
use std::sync::Arc;
use std::time::{Duration, Instant};

const SNAPSHOT_FRESH_MS: u64 = 350;

#[derive(Debug, Clone)]
pub struct PreparedContext {
    pub snapshot: Option<UiSnapshot>,
    pub readiness: Result<(u64, bool), String>,
    pub network: NetworkSnapshot,
    pub prepared_ms: u64,
}

#[derive(Clone, Default)]
pub struct SessionPreparer {
    cached_snapshot: Arc<Mutex<Option<(ObservationTicket, UiSnapshot)>>>,
}

impl SessionPreparer {
    pub fn new() -> Self {
        Self::default()
    }

    /// Reuses a prepared snapshot only if it still belongs to the live foreground.
    pub(crate) fn fresh_snapshot(
        &self,
        max_age: Duration,
        ticket: ObservationTicket,
    ) -> Option<UiSnapshot> {
        self.fresh_snapshot_for(max_age, ticket, buadive_uia::foreground_window)
    }

    fn fresh_snapshot_for(
        &self,
        max_age: Duration,
        ticket: ObservationTicket,
        foreground: impl FnOnce() -> Option<buadive_uia::WindowInfo>,
    ) -> Option<UiSnapshot> {
        let (cached_ticket, snap) = self.cached_snapshot.lock().clone()?;
        let captured_at = snap.captured_at?;
        if cached_ticket != ticket || snap.window.hwnd == 0 || captured_at.elapsed() > max_age {
            return None;
        }
        let window = foreground()?;
        (window.hwnd == snap.window.hwnd
            && window.process_name == snap.window.process_name
            && captured_at.elapsed() <= max_age)
            .then_some(snap)
    }

    fn store_snapshot(&self, snap: UiSnapshot, ticket: ObservationTicket) {
        let Some(captured_at) = snap.captured_at else {
            return;
        };
        let mut cache = self.cached_snapshot.lock();
        if cache
            .as_ref()
            .and_then(|(_, old)| old.captured_at)
            .is_none_or(|at| at < captured_at)
        {
            *cache = Some((ticket, snap));
        }
    }

    pub fn invalidate_snapshot(&self) {
        *self.cached_snapshot.lock() = None;
    }

    /// Runs foreground UIA capture, coalesced provider readiness check, and network probe
    /// concurrently, cancelling immediately if `hub` fires Stop.
    pub(crate) async fn prepare_concurrent<F>(
        &self,
        uia: &UiaEngine,
        providers: &ProviderEngine,
        cfg: &AppConfig,
        hub: &SteeringHub,
        ticket: ObservationTicket,
        validate_reply: F,
    ) -> PreparedContext
    where
        F: Fn(&str) -> bool + Send + Sync,
    {
        let started = Instant::now();
        let intent = hub.intent_generation();
        let ttl = cfg.readiness_ttl();
        let snap_fut = async {
            if let Some(cached) =
                self.fresh_snapshot(Duration::from_millis(SNAPSHOT_FRESH_MS), ticket)
            {
                return Some(cached);
            }
            let snap = uia
                .snapshot_foreground(crate::executor::VIEW_NODES)
                .await
                .ok();
            if hub.is_cancelled() || intent != hub.intent_generation() {
                return None;
            }
            
            if let Some(ref s) = snap {
                self.store_snapshot(s.clone(), ticket);
            }
            snap
        };

        let ready_fut = async {
            if cfg.saves_model_requests() {
                return Ok((0, false));
            }
            providers
                .ensure_ready(
                    &cfg.provider,
                    cfg.api(),
                    &cfg.model,
                    cfg.reasoning_effort,
                    cfg.codex_fast_enabled(),
                    ttl,
                    validate_reply,
                )
                .await
        };

        let net_fut = async {
            if cfg.network_health_monitoring {
                providers.network_monitor().probe(false).await
            } else {
                providers.network_monitor().snapshot()
            }
        };

        tokio::select! {
            biased;
            _ = hub.cancelled() => PreparedContext {
                snapshot: None,
                readiness: Err("Cancelled by user.".into()),
                network: providers.network_monitor().snapshot(),
                prepared_ms: started.elapsed().as_millis() as u64,
            },
            (snapshot, readiness, network) = async {
                tokio::join!(snap_fut, ready_fut, net_fut)
            } => PreparedContext {
                snapshot,
                readiness,
                network,
                prepared_ms: started.elapsed().as_millis() as u64,
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::observer::ObservationRing;
    use buadive_uia::WindowInfo;

    fn snapshot(hwnd: isize, captured_at: Instant) -> UiSnapshot {
        UiSnapshot {
            window: WindowInfo {
                hwnd,
                title: format!("Window {hwnd}"),
                ..Default::default()
            },
            captured_at: Some(captured_at),
            ..Default::default()
        }
    }

    #[test]
    fn reuses_fresh_snapshot_only_for_the_same_live_window_and_intent() {
        let prep = SessionPreparer::new();
        let ring = ObservationRing::new(SteeringHub::new());
        let ticket = ring.ticket();
        let max_age = Duration::from_secs(5);
        let snap = snapshot(12, Instant::now());
        let same = || Some(snap.window.clone());
        let other = || Some(snapshot(13, Instant::now()).window);
        assert!(prep.fresh_snapshot_for(max_age, ticket, same).is_none());
        prep.store_snapshot(snap.clone(), ticket);
        assert!(prep.fresh_snapshot_for(max_age, ticket, same).is_some());
        assert!(prep.fresh_snapshot_for(max_age, ticket, other).is_none());
        ring.set_active(false);
        assert!(
            prep.fresh_snapshot_for(max_age, ring.ticket(), same)
                .is_none()
        );
        prep.invalidate_snapshot();
        assert!(prep.fresh_snapshot_for(max_age, ticket, same).is_none());
    }

    #[test]
    fn preparation_never_renews_or_overwrites_an_older_capture() {
        let prep = SessionPreparer::new();
        let ring = ObservationRing::new(SteeringHub::new());
        let ticket = ring.ticket();
        let max_age = Duration::from_secs(5);
        let now = Instant::now();
        let stale = snapshot(12, now - Duration::from_secs(10));
        let fresh = snapshot(13, now);
        prep.store_snapshot(stale.clone(), ticket);
        assert!(
            prep.fresh_snapshot_for(max_age, ticket, || Some(stale.window.clone()))
                .is_none()
        );
        prep.store_snapshot(fresh.clone(), ticket);
        prep.store_snapshot(stale, ticket);
        let reused = prep
            .fresh_snapshot_for(max_age, ticket, || Some(fresh.window))
            .unwrap();
        assert_eq!(reused.captured_at, Some(now));
    }
}

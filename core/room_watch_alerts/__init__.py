"""Opt-in Telegram intruder alerts and remote lock for A.U.R.A v2 Room Watch."""

from core.room_watch_alerts.client import RelayClient, RelayError
from core.room_watch_alerts.detector import (
    AlertDecision,
    AlertDecisionEngine,
    HogPersonDetector,
    RoomWatchDetector,
)
from core.room_watch_alerts.locker import lock_workstation
from core.room_watch_alerts.secrets import (
    KeyringUnavailableError,
    RoomWatchSecretStore,
)
from core.room_watch_alerts.service import RoomWatchAlertService

__all__ = [
    "AlertDecision",
    "AlertDecisionEngine",
    "HogPersonDetector",
    "KeyringUnavailableError",
    "RelayClient",
    "RelayError",
    "RoomWatchAlertService",
    "RoomWatchDetector",
    "RoomWatchSecretStore",
    "lock_workstation",
]

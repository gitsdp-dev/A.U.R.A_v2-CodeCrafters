"""HTTP client for the A.U.R.A Room Watch Cloudflare Worker relay.

Security invariants:
- Rejects non-HTTPS relay URLs except loopback (localhost / 127.0.0.1 / ::1)
  for local Wrangler testing.
- Sends alert JPEG bytes directly from memory (never writes files to disk).
- Never logs device secrets or bot tokens.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

import requests


class RelayError(RuntimeError):
    """Structured error raised for relay transport, quota, or auth failures."""

    def __init__(
        self,
        message: str,
        *,
        status: int = 0,
        retry_after: int = 0,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def normalize_relay_url(raw: str) -> str:
    """Validate and normalize a relay base URL (HTTPS required except loopback)."""
    url = (raw or "").strip().rstrip("/")
    if not url:
        return ""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and host:
        return url
    if parsed.scheme == "http" and host in {"127.0.0.1", "localhost", "::1"}:
        return url
    raise RelayError("Relay URL must use https:// (http:// is allowed only for localhost).")


def build_pairing_link(bot_username: str, pair_code: str) -> str:
    """Build the Telegram deep link ``https://t.me/<bot>?start=<code>``."""
    clean_bot = (bot_username or "").strip().lstrip("@")
    clean_code = (pair_code or "").strip()
    if not clean_bot or not clean_code:
        return ""
    return f"https://t.me/{clean_bot}?start={clean_code}"


class RelayClient:
    """Stateless-friendly HTTP client for the Worker relay API."""

    def __init__(
        self,
        relay_url: str,
        device_id: str = "",
        device_secret: str = "",
        *,
        timeout: float = 10.0,
        session: Any = None,
    ) -> None:
        self.relay_url = normalize_relay_url(relay_url)
        self.device_id = (device_id or "").strip()
        self._device_secret = (device_secret or "").strip()
        self.timeout = float(timeout)
        self._session = session if session is not None else requests.Session()

    def _auth_headers(self) -> dict[str, str]:
        if not self.device_id or not self._device_secret:
            raise RelayError("Device is not registered with the relay.", status=401)
        return {
            "X-Device-Id": self.device_id,
            "X-Device-Secret": self._device_secret,
        }

    def _require_url(self) -> str:
        if not self.relay_url:
            raise RelayError("Relay URL is not configured yet.")
        return self.relay_url

    def _request(
        self,
        method: str,
        path: str,
        *,
        auth: bool = False,
        json_body: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        base = self._require_url()
        headers = self._auth_headers() if auth else {}
        try:
            resp = self._session.request(
                method,
                f"{base}{path}",
                headers=headers,
                json=json_body,
                files=files,
                data=data,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise RelayError(
                f"Could not reach alert relay ({type(exc).__name__})."
            ) from exc

        payload: dict[str, Any] = {}
        try:
            parsed = resp.json()
            if isinstance(parsed, dict):
                payload = parsed
        except Exception:
            payload = {}

        if resp.status_code >= 400:
            err_msg = str(payload.get("error") or f"Relay returned HTTP {resp.status_code}.")
            retry_after = 0
            try:
                retry_after = max(0, int(payload.get("retry_after") or 0))
            except (TypeError, ValueError):
                retry_after = 0
            raise RelayError(err_msg, status=resp.status_code, retry_after=retry_after)
        return payload

    def register(self) -> dict[str, Any]:
        """Register this PC and receive device_id, device_secret, pair_code, expires_at."""
        return self._request("POST", "/register", auth=False)

    def new_pair_code(self) -> dict[str, Any]:
        """Issue a fresh single-use 10-minute pairing code for this device."""
        return self._request("POST", "/pair-code", auth=True)

    def pair_status(self) -> dict[str, Any]:
        """Return ``{paired, telegram_username, paired_at}``."""
        return self._request("GET", "/pair-status", auth=True)

    def unlink(self) -> dict[str, Any]:
        """Disconnect the paired Telegram chat on the relay."""
        return self._request("POST", "/unlink", auth=True)

    def send_alert(
        self,
        jpeg_bytes: bytes,
        *,
        label: str,
        local_time: str,
    ) -> dict[str, Any]:
        """Forward an in-memory JPEG alert photo to Telegram via the relay."""
        if not jpeg_bytes:
            raise RelayError("Cannot send an empty alert photo.")
        return self._request(
            "POST",
            "/alert",
            auth=True,
            files={"photo": ("alert.jpg", jpeg_bytes, "image/jpeg")},
            data={"label": str(label), "local_time": str(local_time)},
        )

    def send_test_alert(
        self,
        *,
        local_time: str,
        jpeg_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        """Send a harmless test alert (no lock buttons)."""
        if jpeg_bytes:
            return self._request(
                "POST",
                "/alert",
                auth=True,
                files={"photo": ("test.jpg", jpeg_bytes, "image/jpeg")},
                data={
                    "label": "Test alert",
                    "local_time": str(local_time),
                    "is_test": "1",
                },
            )
        return self._request(
            "POST",
            "/test-alert",
            auth=True,
            json_body={"local_time": str(local_time)},
        )

    def poll_commands(self) -> list[dict[str, Any]]:
        """Fetch active unexpired remote lock commands."""
        data = self._request("GET", "/commands", auth=True)
        cmds = data.get("commands")
        return list(cmds) if isinstance(cmds, list) else []

    def ack_command(
        self,
        alert_id: str,
        *,
        locked: bool,
        error: str = "",
    ) -> dict[str, Any]:
        """Confirm lock success or failure so the relay can reply accurately."""
        body: dict[str, Any] = {
            "alert_id": str(alert_id),
            "status": "locked" if locked else "failed",
        }
        if not locked and error:
            body["error"] = str(error)[:200]
        return self._request("POST", "/ack", auth=True, json_body=body)

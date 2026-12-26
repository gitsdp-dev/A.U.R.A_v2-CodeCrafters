"""OS keyring-only secret storage for Room Watch alert device secrets.

Unlike calendar secret storage, there is deliberately NO plaintext file
fallback: if the OS credential store is unavailable, writes fail loudly so a
device secret is never written to plain text on disk. Secret values are never
logged.
"""

from __future__ import annotations

SERVICE_NAME = "AURA.RoomWatchAlerts"
_SECRET_KEY = "device_secret"


class KeyringUnavailableError(RuntimeError):
    """Raised when the OS credential store cannot be used securely."""


def _load_usable_keyring():
    try:
        import keyring
        from keyring.errors import NoKeyringError
    except ImportError as exc:
        raise KeyringUnavailableError(
            "The 'keyring' package is not installed. Run: pip install keyring"
        ) from exc

    backend = keyring.get_keyring()
    backend_name = type(backend).__name__.lower() if backend is not None else ""
    if backend is None or "fail" in backend_name or "null" in backend_name:
        raise KeyringUnavailableError(
            "No OS credential store is available on this system."
        )
    try:
        keyring.get_password(SERVICE_NAME, "__aura_probe__")
    except NoKeyringError as exc:
        raise KeyringUnavailableError(
            "No OS credential store is available on this system."
        ) from exc
    except Exception as exc:
        raise KeyringUnavailableError(
            f"OS credential store check failed ({type(exc).__name__})."
        ) from exc
    return keyring


class RoomWatchSecretStore:
    """Stores the Room Watch relay device secret exclusively in OS keyring."""

    def __init__(self, service_name: str = SERVICE_NAME) -> None:
        self._service_name = service_name

    @staticmethod
    def _account_for(device_id: str | None = None) -> str:
        clean = (device_id or "").strip()
        return f"{_SECRET_KEY}:{clean}" if clean else _SECRET_KEY

    def is_available(self) -> bool:
        """Return True if a real OS credential store backend is usable."""
        try:
            _load_usable_keyring()
            return True
        except KeyringUnavailableError:
            return False

    def set_device_secret(self, secret: str, device_id: str | None = None) -> None:
        if not secret or not secret.strip():
            raise ValueError("Device secret must be non-empty.")
        kr = _load_usable_keyring()
        try:
            kr.set_password(
                self._service_name,
                self._account_for(device_id),
                secret.strip(),
            )
        except Exception as exc:
            raise KeyringUnavailableError(
                f"Could not save device secret to OS credential store ({type(exc).__name__})."
            ) from exc

    def get_device_secret(self, device_id: str | None = None) -> str | None:
        try:
            kr = _load_usable_keyring()
        except KeyringUnavailableError:
            return None
        try:
            value = kr.get_password(self._service_name, self._account_for(device_id))
            return value.strip() if isinstance(value, str) and value.strip() else None
        except Exception:
            return None

    def delete_device_secret(self, device_id: str | None = None) -> None:
        try:
            kr = _load_usable_keyring()
        except KeyringUnavailableError:
            return
        try:
            kr.delete_password(self._service_name, self._account_for(device_id))
        except Exception:
            pass

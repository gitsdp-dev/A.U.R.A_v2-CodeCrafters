"""Screenshot lifecycle, cloud-vision gating, and redaction for A.U.R.A. Vision.

Privacy & Security Distinction
------------------------------
1. **RAM-only local handling:** During normal operation, captured desktop frames
   stay in in-memory Python objects (``PIL.Image`` / ``bytes`` / ``io.BytesIO``)
   and are never written to disk. References are cleared promptly when a frame
   leaves scope. Note that Python's ``del``, garbage collection, and
   ``BytesIO.close()`` do **not** guarantee secure physical erasure of RAM pages
   (and immutable ``bytes`` objects cannot be zeroed in place). Mutable
   ``bytearray`` staging buffers are overwritten with zeroes on release as a
   best-effort hygiene measure, without claiming forensic memory wiping.
2. **Cloud transmission:** When ``cloud_vision_enabled`` is ``True`` and the user
   uses their configured Gemini API key, processed screenshots leave the local
   machine and are sent to Google's Gemini API under Google's current terms and
   data-retention policies. RAM-only local storage does **not** mean the image
   remained offline. Users can disable cloud vision in Vision Permissions; when
   disabled, screenshots are never transmitted to Gemini.
3. **Diagnostic disk saving:** Disabled by default. Only allowed when explicitly
   opted in (both parameter and configuration flag), and always emits a clear
   warning.
"""

from __future__ import annotations

import io
import logging
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from memory.config_manager import get_vision_config

LOGGER = logging.getLogger(__name__)

# Reuse screen_agent's redaction rules when available; keep a compact fallback
# so privacy_manager works standalone in any test or runtime environment.
try:
    from screen_agent.safety import redact_confidential_text as _base_redact
except Exception:  # pragma: no cover - fallback when screen_agent unavailable
    _base_redact = None  # type: ignore[assignment]

_FALLBACK_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bsk-[0-9A-Za-z\-_]{16,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bgh[pousr]_[0-9A-Za-z]{20,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{16,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"(?i)\bbearer\s+[0-9A-Za-z\-._~+/]+=*"), "Bearer [REDACTED]"),
    (re.compile(r"\beyJ[0-9A-Za-z\-_]+\.[0-9A-Za-z\-_]+\.[0-9A-Za-z\-_]+\b"), "[REDACTED_JWT]"),
    (
        re.compile(r"(?i)\b(password|passcode|secret|token|api[_\s-]?key)\s*[:=]\s*\S+"),
        r"\1=[REDACTED]",
    ),
    (re.compile(r"\b(?:\d[ -]*?){13,19}\b"), "[REDACTED_CARD]"),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[REDACTED_SSN]"),
)

_SENSITIVE_ACTION_FIELDS = frozenset({"password", "secret", "token", "api_key", "pin", "otp", "cvv"})

# Windows whose screenshots MUST NEVER be transmitted to Gemini.
_SENSITIVE_WINDOW_RE = re.compile(
    r"(?:"
    r"\b(?:1password|bitwarden|lastpass|dashlane|keepass|nordpass|proton\s*pass|keeper|vault)\b"
    r"|\b(?:credential\s+manager|credentialuibroker|consent\.exe|user\s+account\s+control|windows\s+security)\b"
    r"|\b(?:online\s+banking|bank\s+account|internet\s+banking|paypal|venmo|stripe|checkout|payment\s+method|credit\s+card|debit\s+card|coinbase|metamask|crypto\s+wallet)\b"
    r"|(?:^|[\s/\\(\[])(?:\.env(?:\.\w+)?|api[_\s-]?keys\.json|secrets?\.(?:json|ya?ml|toml|env)|id_rsa|id_ed25519|[\w.-]+\.(?:pem|key)|keystore)\b"
    r"|\b(?:google\s+ai\s+studio\s*-\s*api\s*keys|personal\s+access\s+tokens?|api\s+tokens?)\b"
    r")",
    re.IGNORECASE,
)

# UI control labels whose on-screen bounding boxes should be blacked out before upload.
_SENSITIVE_FIELD_LABEL_RE = re.compile(
    r"\b(?:password|passcode|passphrase|pin\b|otp\b|2fa|mfa|verification\s+code|"
    r"security\s+code|api[_\s-]?key|secret[_\s-]?key|access[_\s-]?token|private[_\s-]?key|"
    r"client[_\s-]?secret|cvv|cvc|card\s+number|ssn|social\s+security|routing\s+number|"
    r"recovery\s+code|seed\s+phrase|bearer\s+)\b",
    re.IGNORECASE,
)

# Secret value regexes for optional OCR-based visual masking.
_SECRET_VALUE_RE = re.compile(
    r"(?:AIza[0-9A-Za-z\-_]{20,}|sk-[0-9A-Za-z\-_]{16,}|gh[pousr]_[0-9A-Za-z]{20,}|"
    r"xox[baprs]-[0-9A-Za-z\-]{16,}|eyJ[0-9A-Za-z\-_]+\.[0-9A-Za-z\-_]+\.[0-9A-Za-z\-_]+|"
    r"\b\d{3}-\d{2}-\d{4}\b|\b(?:\d[ -]?){13,19}\b)"
)

CLOUD_TRANSMISSION_DISCLOSURE = (
    "Screenshots are processed locally in RAM and are not saved to disk during normal "
    "operation. Sensitive windows (password managers, banking, UAC, .env/key files) are "
    "blocked from cloud upload, and detected password/secret input fields are masked "
    "before transmission as best-effort protection. When Cloud Vision is enabled, "
    "compressed screenshots are transmitted to Google's Gemini API using your configured "
    "API key and are subject to Google's current terms, quotas, and retention policies. "
    "RAM-only local handling does not mean images stay offline, and Python memory release "
    "does not guarantee physical RAM erasure."
)


class CloudVisionDisabledError(PermissionError):
    """Raised when a caller attempts to send a screenshot while cloud vision is off."""


class FrameBuffer:
    """Context-managed, RAM-only buffer for temporary screenshot payloads.

    Stores raw bytes in a mutable ``bytearray`` so release can overwrite it with
    zeroes as best-effort hygiene. Does **not** guarantee physical RAM erasure.
    """

    __slots__ = ("_buf", "_stream", "_released", "mime_type", "created_at")

    def __init__(self, data: bytes, mime_type: str = "image/jpeg") -> None:
        self._buf: bytearray | None = bytearray(data)
        self._stream: io.BytesIO | None = None
        self._released = False
        self.mime_type = mime_type
        self.created_at = time.monotonic()

    @property
    def released(self) -> bool:
        return self._released

    @property
    def size_bytes(self) -> int:
        if self._released or self._buf is None:
            return 0
        return len(self._buf)

    def as_bytes(self) -> bytes:
        if self._released or self._buf is None:
            raise RuntimeError("FrameBuffer has already been released.")
        return bytes(self._buf)

    def as_stream(self) -> io.BytesIO:
        if self._released or self._buf is None:
            raise RuntimeError("FrameBuffer has already been released.")
        if self._stream is not None:
            self._stream.close()
        self._stream = io.BytesIO(self._buf)
        return self._stream

    def release(self) -> None:
        """Close streams and overwrite mutable staging bytes (best-effort)."""
        if self._released:
            return
        self._released = True
        if self._stream is not None:
            try:
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        if self._buf is not None:
            # Best-effort zero-fill of mutable buffer only; immutable copies in
            # third-party libraries or Python's allocator are outside our control.
            for idx in range(len(self._buf)):
                self._buf[idx] = 0
            self._buf.clear()
            self._buf = None

    def __enter__(self) -> FrameBuffer:
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.release()


@dataclass
class PrivacyStats:
    """Counters only — never stores image bytes or screen text."""

    frames_captured: int = 0
    frames_released: int = 0
    cloud_uploads: int = 0
    cloud_bytes_sent: int = 0
    cloud_blocks: int = 0
    diagnostic_saves: int = 0
    active_buffers: int = 0


def is_sensitive_window(title: str, app_name: str = "") -> str | None:
    """Return a short reason if a window appears to contain credentials, keys, or banking data."""
    combined = f"{title or ''} {app_name or ''}".strip()
    if not combined:
        return None
    match = _SENSITIVE_WINDOW_RE.search(combined)
    if not match:
        return None
    return (
        f"Blocked screenshot capture of sensitive window ('{match.group(0).strip()}'). "
        "Private passwords, keys, and payment windows are not sent to Gemini."
    )


def find_sensitive_ui_regions(
    *,
    max_controls: int = 80,
) -> list[tuple[int, int, int, int]]:
    """Best-effort lookup of password/secret input boxes on the active Windows window.

    Uses ``pywinauto`` lazily only when installed on Windows. Never raises and
    never retains references to UI controls or their text values.
    Returns screen-space ``(left, top, right, bottom)`` tuples.
    """
    import platform as _platform

    if _platform.system() != "Windows":
        return []
    boxes: list[tuple[int, int, int, int]] = []
    try:
        import ctypes
        from pywinauto import Desktop

        hwnd = ctypes.windll.user32.GetForegroundWindow()
        if not hwnd:
            return []
        desktop = Desktop(backend="uia")
        win = desktop.window(handle=hwnd)
        # Inspect edit/document controls only for speed.
        descendants = win.descendants(control_type="Edit")
        for ctrl in descendants[:max_controls]:
            try:
                ei = getattr(ctrl, "element_info", None)
                elem = getattr(ei, "element", None)
                is_pw = False
                if elem is not None:
                    try:
                        is_pw = bool(elem.CurrentIsPassword)
                    except Exception:
                        is_pw = False
                name = str(getattr(ei, "name", "") or "")
                aid = str(getattr(ei, "automation_id", "") or "")
                if not (is_pw or _SENSITIVE_FIELD_LABEL_RE.search(f"{name} {aid}")):
                    continue
                rect = ctrl.rectangle()
                l, t, r, b = int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
                if r > l + 4 and b > t + 4:
                    boxes.append((l, t, r, b))
            except Exception:
                continue
    except Exception as exc:
        LOGGER.debug("Sensitive UI region scan skipped: %s", type(exc).__name__)
    return boxes


def redact_image_regions(
    pil_image: Any,
    screen_boxes: list[tuple[int, int, int, int]],
    *,
    origin_x: int = 0,
    origin_y: int = 0,
) -> int:
    """Paint solid opaque redaction bars over screen-space boxes on a PIL image in place.

    Returns the number of regions masked.
    """
    if not screen_boxes:
        return 0
    try:
        from PIL import ImageDraw
    except ImportError:
        return 0

    width, height = pil_image.size
    draw = ImageDraw.Draw(pil_image)
    masked = 0
    for sl, st, sr, sb in screen_boxes:
        x1 = max(0, min(width - 1, int(sl) - int(origin_x) - 2))
        y1 = max(0, min(height - 1, int(st) - int(origin_y) - 2))
        x2 = max(x1 + 1, min(width, int(sr) - int(origin_x) + 2))
        y2 = max(y1 + 1, min(height, int(sb) - int(origin_y) + 2))
        if x2 <= x1 or y2 <= y1:
            continue
        draw.rectangle([x1, y1, x2, y2], fill=(12, 12, 16), outline=(220, 70, 50), width=1)
        masked += 1
    return masked


def redact_text_secrets_in_image(pil_image: Any, *, ocr_engine: Any = None) -> int:
    """Optional best-effort OCR redaction for visible API keys/tokens/cards/SSNs.

    Only runs if an OCR engine instance is passed (or ``rapidocr_onnxruntime`` is
    already installed). Never downloads models and never raises.
    """
    if ocr_engine is None:
        try:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]
            ocr_engine = RapidOCR()
        except Exception:
            return 0
    try:
        import io as _io
        from PIL import ImageDraw

        buf = _io.BytesIO()
        try:
            pil_image.save(buf, format="JPEG", quality=75)
            raw = buf.getvalue()
        finally:
            buf.close()
        result, _ = ocr_engine(raw)
        if not result:
            return 0
        draw = ImageDraw.Draw(pil_image)
        width, height = pil_image.size
        masked = 0
        for item in result:
            if len(item) < 2:
                continue
            pts, text = item[0], str(item[1] or "")
            if not _SECRET_VALUE_RE.search(text):
                continue
            xs = [float(p[0]) for p in pts]
            ys = [float(p[1]) for p in pts]
            x1 = max(0, min(width - 1, int(min(xs)) - 3))
            y1 = max(0, min(height - 1, int(min(ys)) - 2))
            x2 = max(x1 + 1, min(width, int(max(xs)) + 3))
            y2 = max(y1 + 1, min(height, int(max(ys)) + 2))
            draw.rectangle([x1, y1, x2, y2], fill=(12, 12, 16), outline=(220, 70, 50), width=1)
            masked += 1
        return masked
    except Exception as exc:
        LOGGER.debug("OCR secret redaction skipped: %s", type(exc).__name__)
        return 0


def redact_sensitive_text(text: str, *, max_length: int = 400) -> str:
    """Scrub secrets/credentials/PII from text before logging or prompt storage."""
    raw = str(text or "")
    if not raw:
        return ""
    if _base_redact is not None:
        cleaned = _base_redact(raw)
    else:
        cleaned = raw
        for pattern, replacement in _FALLBACK_REDACTION_PATTERNS:
            cleaned = pattern.sub(replacement, cleaned)
    cleaned = " ".join(cleaned.split())
    if max_length > 0 and len(cleaned) > max_length:
        return cleaned[: max_length - 1].rstrip() + "…"
    return cleaned


def sanitize_action_for_log(action: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of an action dict safe for logs and temporary task memory."""
    if not isinstance(action, dict):
        return {}
    safe: dict[str, Any] = {}
    act_name = str(action.get("action") or "").lower().strip()
    for key, value in action.items():
        lk = str(key).lower()
        if lk in _SENSITIVE_ACTION_FIELDS:
            safe[key] = "[REDACTED]"
        elif lk == "text" and act_name == "type":
            val_str = str(value or "")
            if action.get("sensitive") or action.get("is_secret"):
                safe[key] = "[REDACTED_INPUT]"
            else:
                safe[key] = redact_sensitive_text(val_str, max_length=120)
        elif isinstance(value, str):
            safe[key] = redact_sensitive_text(value, max_length=180)
        elif isinstance(value, (int, float, bool)) or value is None:
            safe[key] = value
        else:
            safe[key] = str(value)[:80]
    return safe


class VisionPrivacyManager:
    """Coordinates RAM-only frame lifecycle, cloud gating, and diagnostic opt-in."""

    def __init__(
        self,
        config_loader: Callable[[], dict[str, Any]] = get_vision_config,
    ) -> None:
        self._config_loader = config_loader
        self._lock = threading.Lock()
        self._stats = PrivacyStats()

    def is_cloud_vision_enabled(self) -> bool:
        try:
            cfg = self._config_loader()
            return bool(cfg.get("cloud_vision_enabled", True))
        except Exception as exc:
            LOGGER.warning("Failed to read vision config (%s); denying cloud vision.", type(exc).__name__)
            return False

    def is_screen_capture_enabled(self) -> bool:
        try:
            cfg = self._config_loader()
            return bool(cfg.get("screen_enabled", True))
        except Exception:
            return False

    def is_diagnostic_save_allowed(self, explicit_opt_in: bool = False) -> bool:
        """Diagnostic disk saves require BOTH explicit opt-in and config flag."""
        if not explicit_opt_in:
            return False
        try:
            cfg = self._config_loader()
            return bool(cfg.get("save_diagnostic_screenshots", False))
        except Exception:
            return False

    def ensure_cloud_vision_allowed(self) -> None:
        """Raise CloudVisionDisabledError if cloud screenshot upload is disabled."""
        if not self.is_cloud_vision_enabled():
            with self._lock:
                self._stats.cloud_blocks += 1
            raise CloudVisionDisabledError(
                "Cloud vision is disabled in Vision Permissions. "
                "No screenshot was sent to Gemini."
            )

    def disclosure(self) -> str:
        return CLOUD_TRANSMISSION_DISCLOSURE

    def wrap_frame(self, data: bytes, mime_type: str = "image/jpeg") -> FrameBuffer:
        """Wrap raw image bytes in a tracked, RAM-only FrameBuffer."""
        buf = FrameBuffer(data, mime_type=mime_type)
        with self._lock:
            self._stats.frames_captured += 1
            self._stats.active_buffers += 1
        return buf

    def release_frame(self, buf: FrameBuffer | None) -> None:
        """Release a FrameBuffer and update counters idempotently."""
        if buf is None or buf.released:
            return
        buf.release()
        with self._lock:
            self._stats.frames_released += 1
            if self._stats.active_buffers > 0:
                self._stats.active_buffers -= 1

    def record_cloud_upload(self, byte_count: int) -> None:
        with self._lock:
            self._stats.cloud_uploads += 1
            self._stats.cloud_bytes_sent += max(0, int(byte_count))

    def save_diagnostic_screenshot(
        self,
        image: Any,
        destination: str | Path,
        *,
        explicit_opt_in: bool = False,
    ) -> tuple[bool, str]:
        """Save a diagnostic screenshot ONLY when explicitly opted in.

        Never called during normal autonomous operation.
        """
        if not self.is_diagnostic_save_allowed(explicit_opt_in=explicit_opt_in):
            return (
                False,
                "Diagnostic screenshot saving is disabled by default for privacy. "
                "Enable 'save_diagnostic_screenshots' in vision settings and pass "
                "explicit opt-in if you need a diagnostic file.",
            )
        target = Path(destination).expanduser().resolve()
        home = Path.home().resolve()
        if not target.is_relative_to(home):
            return (
                False,
                "Diagnostic screenshot path must be inside the user home directory.",
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        image.save(str(target), format="PNG")
        with self._lock:
            self._stats.diagnostic_saves += 1
        warning = (
            f"WARNING: Diagnostic screenshot saved to disk at {target}. "
            "Delete it when troubleshooting is complete."
        )
        LOGGER.warning(warning)
        return True, warning

    def stats(self) -> PrivacyStats:
        with self._lock:
            return PrivacyStats(
                frames_captured=self._stats.frames_captured,
                frames_released=self._stats.frames_released,
                cloud_uploads=self._stats.cloud_uploads,
                cloud_bytes_sent=self._stats.cloud_bytes_sent,
                cloud_blocks=self._stats.cloud_blocks,
                diagnostic_saves=self._stats.diagnostic_saves,
                active_buffers=self._stats.active_buffers,
            )


_default_privacy_manager: VisionPrivacyManager | None = None
_privacy_lock = threading.Lock()


def get_privacy_manager() -> VisionPrivacyManager:
    global _default_privacy_manager
    with _privacy_lock:
        if _default_privacy_manager is None:
            _default_privacy_manager = VisionPrivacyManager()
        return _default_privacy_manager

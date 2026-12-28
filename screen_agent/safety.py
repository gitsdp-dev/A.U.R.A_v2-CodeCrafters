"""App access, confidentiality redaction, and action confirmation policy for Screen Agent."""

from __future__ import annotations

import re
from typing import Any

_DENIED_APP_PATTERNS = (
    r"\b(?:1password|bitwarden|lastpass|dashlane|keepass|vault)\b",
    r"\b(?:password manager|credential manager|credentialuibroker|consent\.exe)\b",
    r"\b(?:user account control)\b",
    r"\b(?:bank|banking|paypal|venmo|cash app|stripe|payment|wallet|crypto|coinbase|purchase|checkout)\b",
)
_DESTRUCTIVE = re.compile(
    r"\b(?:delete|remove|erase|send|submit|pay|purchase|buy|checkout|transfer|"
    r"uninstall|format|reset|wipe|drop\s+table|admin|administrator|privilege|settings)\b",
    re.IGNORECASE,
)
_PASSWORD = re.compile(
    r"\b(?:password|passcode|passphrase|pin code|security code|one.time code|"
    r"verification code|credential|2fa|mfa|otp)\b",
    re.IGNORECASE,
)
_CONFIDENTIAL = re.compile(
    r"\b(?:api[_\s-]?key|secret[_\s-]?key|access[_\s-]?token|private[_\s-]?key|"
    r"ssh[_\s-]?key|recovery\s+code|seed\s+phrase|credit\s+card|debit\s+card|"
    r"card\s+number|cvv|cvc|ssn|social\s+security|bank\s+account|routing\s+number|"
    r"\.env|id_rsa|client_secret|bearer\s+)\b",
    re.IGNORECASE,
)
_TERMINAL_APPS = re.compile(
    r"\b(?:cmd|powershell|pwsh|windowsterminal|wt|terminal|bash|git-bash|wsl|conhost|run)\b",
    re.IGNORECASE,
)
_RISKY_COMMAND = re.compile(
    r"(?:"
    r"\brm\s+-[a-z]*[rf]"
    r"|\bdel\s+/[fsq]"
    r"|\berase\s+/[fsq]"
    r"|\brmdir\s+/[sq]"
    r"|\bremove-item\b"
    r"|\bformat\s+[a-z]:"
    r"|\bdiskpart\b"
    r"|\bshutdown\b"
    r"|\brestart-computer\b"
    r"|\breg\s+(?:delete|add|import)\b"
    r"|\bbcdedit\b"
    r"|\bcipher\s+/w"
    r"|\b(?:curl|wget|iwr|invoke-webrequest)\b[^|\n]*\|\s*(?:sh|bash|pwsh|powershell|iex)\b"
    r"|\b(?:iex|invoke-expression)\b"
    r"|\btaskkill\s+/f"
    r"|\bstop-process\b"
    r"|\bnet\s+user\b"
    r"|\btakeown\b"
    r"|\bicacls\b"
    r"|\bsudo\b"
    r"|\bmkfs\b"
    r"|\bdd\s+if="
    r"|\bchmod\s+777\b"
    r"|\bgit\s+push\s+.*--force"
    r"|\bgit\s+reset\s+--hard"
    r")",
    re.IGNORECASE,
)
_UNSAVED = re.compile(
    r"\b(?:unsaved|save changes|don't save|do not save|discard changes|"
    r"changes will be lost)\b",
    re.IGNORECASE,
)

# Redact secrets/PII before sending any accessibility text to a cloud model.
_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bsk-[0-9A-Za-z\-_]{16,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bgh[pousr]_[0-9A-Za-z]{20,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{16,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"(?i)\bbearer\s+[0-9A-Za-z\-._~+/]+=*"), "Bearer [REDACTED]"),
    (re.compile(r"\beyJ[0-9A-Za-z\-_]+\.[0-9A-Za-z\-_]+\.[0-9A-Za-z\-_]+\b"), "[REDACTED_JWT]"),
    (re.compile(r"(?i)\b(password|passcode|secret|token|api[_\s-]?key)\s*[:=]\s*\S+"), r"\1=[REDACTED]"),
    (re.compile(r"\b(?:\d[ -]*?){13,19}\b"), "[REDACTED_CARD]"),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[REDACTED_SSN]"),
)

RETRYABLE_ERROR_CODES = frozenset({
    "STALE_REF",
    "AMBIGUOUS_TARGET",
    "ELEMENT_NOT_FOUND",
    "WINDOW_NOT_FOCUSED",
    "CLIENT_TIMEOUT",
    "SNAPSHOT_FAILED",
})


def redact_confidential_text(text: str) -> str:
    """Scrub likely API keys, tokens, passwords, cards, and SSNs from UI text."""
    result = str(text or "")
    if not result:
        return result
    for pattern, replacement in _REDACTION_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def is_terminal_app(app: str, title: str = "") -> bool:
    """Return True when the target window appears to be a shell or Run dialog."""
    combined = f"{app} {title}".strip()
    return bool(combined and _TERMINAL_APPS.search(combined))


def is_risky_command(text: str) -> bool:
    """Return True when text contains a potentially destructive or elevated command."""
    return bool(text and _RISKY_COMMAND.search(text))


def is_confidential_context(text: str) -> bool:
    """Return True when text references secrets, credentials, or sensitive PII."""
    return bool(text and (_CONFIDENTIAL.search(text) or _PASSWORD.search(text)))


def is_retryable_error(code: str, retry: str = "unknown") -> bool:
    """Return True when an error is safe to retry after refreshing screen state."""
    return retry == "safe" or code in RETRYABLE_ERROR_CODES


def app_allowed(app: str, allow_apps: list[str], deny_apps: list[str]) -> tuple[bool, str]:
    """Refuse protected, explicitly denied, and non-allow-listed applications."""
    identity = app.strip()
    folded = identity.casefold()
    if not identity:
        return False, "The active application could not be identified safely."
    for pattern in _DENIED_APP_PATTERNS:
        if re.search(pattern, folded, re.IGNORECASE):
            return False, "This app category is blocked by Screen Agent's default deny policy."
    normalized = folded.removesuffix(".exe").strip()
    if any(
        normalized == value.casefold().removesuffix(".exe").strip()
        for value in deny_apps if value.strip()
    ):
        return False, "This application is on the Screen Agent deny list."
    if allow_apps and not any(
        normalized == value.casefold().removesuffix(".exe").strip()
        for value in allow_apps if value.strip()
    ):
        return False, "This application is not on the Screen Agent allow list."
    return True, ""


def app_context_allowed(
    app: str, context: str, allow_apps: list[str], deny_apps: list[str]
) -> tuple[bool, str]:
    """Apply deny patterns to the app and visible window title."""
    allowed, reason = app_allowed(app, [], deny_apps)
    if not allowed:
        return allowed, reason
    title = context.strip()
    if title:
        for pattern in _DENIED_APP_PATTERNS:
            if re.search(pattern, title, re.IGNORECASE):
                return False, "This app category is blocked by Screen Agent's default deny policy."
        if any(value.casefold() in title.casefold() for value in deny_apps if value.strip()):
            return False, "This application is on the Screen Agent deny list."
    return app_allowed(app, allow_apps, deny_apps)


def sensitive_target(element: Any) -> bool:
    """Return whether a target appears to be a password or credential field."""
    role = str(getattr(element, "role", "")).casefold()
    name = str(getattr(element, "name", ""))
    return role in {"password", "passwordbox", "securetext"} or bool(
        _PASSWORD.search(name) or _CONFIDENTIAL.search(name)
    )


def confirmation_reason(
    action: dict[str, Any],
    *,
    goal: str,
    element: Any = None,
    snapshot_text: str = "",
    app: str = "",
    window_title: str = "",
) -> str:
    """Return a short reason when an action must be confirmed, else an empty string."""
    action_name = str(action.get("a") or action.get("action") or "").casefold()
    typed_text = str(action.get("t") or "")
    target_text = " ".join((
        str(getattr(element, "name", "")),
        str(getattr(element, "role", "")),
        goal,
    ))
    if action_name == "type" and sensitive_target(element):
        return "Typing into a password-like field"
    if action_name == "type" and is_risky_command(typed_text):
        return "Executing a potentially risky system command"
    if action_name == "type" and is_terminal_app(app, window_title) and typed_text.strip():
        return "Running a command in a terminal or Run window"
    if action_name in {"click", "type"} and _CONFIDENTIAL.search(
        f"{getattr(element, 'name', '')} {typed_text}"
    ):
        return "Accessing or entering potentially confidential data"
    if _DESTRUCTIVE.search(target_text):
        return "A potentially destructive or irreversible action"
    if action_name in {"close", "close-app"} and _UNSAVED.search(snapshot_text):
        return "Closing an app that appears to contain unsaved changes"
    return ""


def risk_level_for_reason(reason: str) -> str:
    """Map a confirmation reason string to core.confirm's risk_level."""
    low = str(reason or "").casefold()
    if any(k in low for k in ("password", "confidential", "risky system command", "terminal")):
        return "high"
    if "destructive" in low or "irreversible" in low:
        return "high"
    return "medium"

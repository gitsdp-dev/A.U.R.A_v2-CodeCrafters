"""Strict schema validation and safety checks for model-generated GUI actions."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from core.vision.image_processor import CoordinateMapper

try:
    from screen_agent.safety import is_confidential_context, is_risky_command
except Exception:  # pragma: no cover
    def is_risky_command(_text: str) -> bool:
        return False

    def is_confidential_context(_text: str) -> bool:
        return False

SUPPORTED_ACTIONS: frozenset[str] = frozenset({
    "click",
    "double_click",
    "right_click",
    "move",
    "drag",
    "type",
    "keypress",
    "scroll",
    "wait",
    "screenshot",
    "batch",
    "finish",
    "ask_user",
})

_MAX_BATCH_STEPS = 12
_BATCH_DISALLOWED_ACTIONS: frozenset[str] = frozenset({"batch", "finish", "ask_user", "screenshot"})

ALLOWED_BUTTONS: frozenset[str] = frozenset({"left", "right", "middle"})
ALLOWED_SCROLL_DIRECTIONS: frozenset[str] = frozenset({"up", "down", "left", "right"})

# Allowable key names / chord components. Restricting this prevents arbitrary
# strings from reaching PyAutoGUI hotkey/press calls.
_ALLOWED_SINGLE_KEYS: frozenset[str] = frozenset({
    "enter", "return", "tab", "esc", "escape", "space", "backspace", "delete", "del",
    "insert", "home", "end", "pageup", "pagedown", "pgup", "pgdn",
    "up", "down", "left", "right",
    "ctrl", "control", "alt", "shift", "win", "winleft", "winright", "super", "command", "cmd",
    "capslock", "numlock", "scrolllock", "printscreen", "pause", "menu", "apps",
    "volumemute", "volumeup", "volumedown", "playpause", "nexttrack", "prevtrack",
    *[f"f{i}" for i in range(1, 25)],
    *[chr(c) for c in range(ord("a"), ord("z") + 1)],
    *[str(d) for d in range(10)],
    "-", "=", "[", "]", "\\", ";", "'", ",", ".", "/", "`",
})

_MAX_TYPE_LENGTH = 2000
_MAX_WAIT_SECONDS = 15.0
_MAX_SCROLL_AMOUNT = 30
_MAX_KEY_CHORD_LEN = 4

# Consequential/public/irreversible patterns that always require explicit user approval.
_CONSEQUENTIAL_RE = re.compile(
    r"\b(?:"
    # Destructive file / system actions
    r"delete|remove\s+(?:file|folder|directory|account|repo|repository|branch|video|post)|"
    r"erase|trash|empty\s+recycle|uninstall|format\s+(?:drive|disk|volume)|wipe|factory\s+reset|"
    # Source control & publishing / deployment
    r"git\s+(?:commit|push|reset\s+--hard|clean\s+-[fdx])|"
    r"commit\s+(?:changes|code|files|to\s+\w+)|push\s+(?:changes|commits?|to\s+(?:origin|main|master|github|remote))|"
    r"merge\s+(?:pull\s+request|pr|branch)|create\s+release|publish|deploy\s+to\s+production|force\s+push|drop\s+table|"
    # Public posting / social media / video uploads
    r"post\s+(?:a\s+|the\s+|this\s+)?(?:video|reel|short|story|photo|image|post|comment|tweet|thread|status|update)|"
    r"post\s+(?:to|on)\s+(?:youtube|instagram|tiktok|facebook|twitter|x\b|linkedin|reddit)|"
    r"upload\s+(?:and\s+publish\s+)?(?:to\s+)?(?:youtube|instagram|tiktok)|"
    r"go\s+live|send\s+tweet|"
    # Messaging / emails / forms
    r"send\s+(?:email|e-mail|message|mail|reply|dm|whatsapp|discord|telegram|slack)|"
    r"submit\s+(?:form|order|payment|application|post|review|report)|"
    # Financial / purchases
    r"place\s+order|buy\s+now|purchase|checkout|pay\s+now|complete\s+payment|transfer\s+money|wire\s+money|subscribe\s+now|"
    # Security / accounts / credentials
    r"(?:change|disable|turn\s+off|modify|update)\s+(?:security\s+settings|firewall|antivirus|windows\s+defender|protection|2fa|mfa|password)|"
    r"share\s+(?:password|ssn|card|credit|bank|private|api\s*key|token)|"
    r"delete\s+account"
    r")\b",
    re.IGNORECASE,
)

# Risky commands when typed directly into a terminal/command field.
_RISKY_TYPE_RE = re.compile(
    r"\b(?:git\s+(?:commit|push|reset\s+--hard|clean\s+-[fdx])|gh\s+pr\s+merge|npm\s+publish|twine\s+upload|docker\s+push)\b",
    re.IGNORECASE,
)

# Unmistakably generic/routine actions that should NEVER annoy the user with a popup
# even if a model conservatively sets requires_confirmation=true.
_ROUTINE_STEP_RE = re.compile(
    r"^(?:open|launch|start|switch\s+to|focus|maximize|restore|view|capture|screenshot|"
    r"observe|scroll|move|hover|read|inspect|search|find|navigate|go\s+to|back|forward|"
    r"refresh|reload|play|pause|resume|mute|unmute|click\s+search|select\s+tab|new\s+tab|"
    r"close\s+tab|open\s+settings|open\s+menu|type\s+search|type\s+query|focus\s+address)\b",
    re.IGNORECASE,
)

# Forbidden code-execution markers inside action payloads.
_CODE_EXEC_RE = re.compile(
    r"(?:^\s*(?:import|from)\s+\w+|__import__\s*\(|eval\s*\(|exec\s*\(|subprocess\.|os\.system\s*\()",
    re.IGNORECASE,
)


class ActionValidationError(ValueError):
    """Raised when a model-generated action is invalid, malformed, or unsafe."""


@dataclass(frozen=True)
class VisionAction:
    """Validated, strongly typed visual computer-use action."""

    action: str
    x: int | None = None
    y: int | None = None
    x2: int | None = None
    y2: int | None = None
    button: str = "left"
    text: str = ""
    keys: tuple[str, ...] = ()
    direction: str = "down"
    amount: int = 3
    seconds: float = 0.0
    clear_first: bool = False
    press_enter: bool = False
    confidence: float = 1.0
    step_label: str = ""
    reason: str = ""
    question: str = ""
    final_summary: str = ""
    say: str = ""
    requires_confirmation: bool = False
    confirmation_reason: str = ""
    coordinate_space: str = "screen"
    steps: tuple[VisionAction, ...] = ()
    raw_meta: dict[str, Any] = field(default_factory=dict)

    def target_signature(self) -> str:
        """Compact fingerprint for loop/repeated-action detection."""
        if self.action == "batch":
            inner = ";".join(s.target_signature() for s in self.steps[:4])
            return f"batch:{len(self.steps)}:{inner}"
        if self.action in {"click", "double_click", "right_click", "move"}:
            # Bucket coordinates slightly (12px) to catch near-identical retries.
            bx = (self.x // 12) * 12 if self.x is not None else -1
            by = (self.y // 12) * 12 if self.y is not None else -1
            return f"{self.action}:{self.button}:{bx},{by}"
        if self.action == "drag":
            return f"drag:{self.x},{self.y}->{self.x2},{self.y2}"
        if self.action == "type":
            return f"type:{self.text[:60]}:{int(self.press_enter)}"
        if self.action == "keypress":
            return f"keypress:{'+'.join(self.keys)}"
        if self.action == "scroll":
            return f"scroll:{self.direction}:{self.amount}"
        return self.action


def _to_finite_float(val: Any, field_name: str) -> float:
    if isinstance(val, bool):
        raise ActionValidationError(f"Field '{field_name}' must be numeric, not boolean.")
    try:
        num = float(val)
    except (TypeError, ValueError) as exc:
        raise ActionValidationError(f"Field '{field_name}' must be numeric.") from exc
    if not math.isfinite(num):
        raise ActionValidationError(f"Field '{field_name}' must be finite.")
    return num


def _normalize_key(raw: str) -> str:
    k = raw.strip().lower()
    aliases = {
        "return": "enter",
        "escape": "esc",
        "control": "ctrl",
        "ctrl_l": "ctrl",
        "ctrl_r": "ctrl",
        "super": "win",
        "windows": "win",
        "cmd": "command",
        "del": "delete",
        "pgup": "pageup",
        "pgdn": "pagedown",
        "bksp": "backspace",
    }
    k = aliases.get(k, k)
    if k not in _ALLOWED_SINGLE_KEYS:
        raise ActionValidationError(f"Unsupported key name: '{raw}'")
    return k


def _parse_keys(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str):
        parts = [p for p in raw.replace(" ", "").split("+") if p]
    elif isinstance(raw, (list, tuple)):
        parts = [str(p).strip() for p in raw if str(p).strip()]
    else:
        raise ActionValidationError("Field 'keys' must be a string (e.g. 'ctrl+l') or list of keys.")
    if not parts:
        raise ActionValidationError("Field 'keys' cannot be empty.")
    if len(parts) > _MAX_KEY_CHORD_LEN:
        raise ActionValidationError(f"Key chord exceeds maximum length of {_MAX_KEY_CHORD_LEN}.")
    return tuple(_normalize_key(p) for p in parts)


def _check_coordinate_bounds(
    x: int,
    y: int,
    screen_bounds: tuple[int, int, int, int],
    label: str = "coordinate",
) -> None:
    left, top, right, bottom = screen_bounds
    if not (left <= x <= right and top <= y <= bottom):
        raise ActionValidationError(
            f"Invalid {label} ({x}, {y}); outside screen bounds "
            f"[{left}..{right}, {top}..{bottom}]."
        )


def _resolve_point(
    raw_x: Any,
    raw_y: Any,
    *,
    coordinate_space: str,
    screen_bounds: tuple[int, int, int, int],
    mapper: CoordinateMapper | None,
    label: str,
) -> tuple[int, int]:
    fx = _to_finite_float(raw_x, f"{label}.x")
    fy = _to_finite_float(raw_y, f"{label}.y")

    if coordinate_space == "normalized":
        if not (0.0 <= fx <= 1000.0 and 0.0 <= fy <= 1000.0):
            raise ActionValidationError(
                f"Normalized {label} ({fx}, {fy}) must be within [0, 1000]."
            )
        if mapper is not None:
            sx, sy = mapper.normalized_to_screen(fx, fy, scale=1000.0, clamp=False)
        else:
            left, top, right, bottom = screen_bounds
            sx = int(round(left + (fx / 1000.0) * (right - left)))
            sy = int(round(top + (fy / 1000.0) * (bottom - top)))
    elif coordinate_space == "processed":
        if mapper is None:
            raise ActionValidationError(
                "Processed coordinate space requires a CoordinateMapper."
            )
        if not (0.0 <= fx <= mapper.processed_width and 0.0 <= fy <= mapper.processed_height):
            raise ActionValidationError(
                f"Processed {label} ({fx}, {fy}) outside image size "
                f"({mapper.processed_width}x{mapper.processed_height})."
            )
        sx, sy = mapper.to_screen(fx, fy, clamp=False)
    else:
        sx = int(round(fx))
        sy = int(round(fy))

    _check_coordinate_bounds(sx, sy, screen_bounds, label=label)
    return sx, sy


def detect_confirmation_requirement(
    *,
    action: str,
    text: str,
    step_label: str,
    reason: str,
    model_requested: bool,
    model_reason: str = "",
) -> str:
    """Return a non-empty explanation ONLY for genuinely consequential actions.

    Routine operations (capturing screen, opening apps/settings, typing normal
    text, searching, scrolling, navigating) proceed seamlessly with no popup.
    """
    if action in {"wait", "screenshot", "move", "scroll", "finish", "ask_user"}:
        return ""

    combined_meta = f"{step_label} {reason}".strip()

    # 1. Explicit consequential / public / irreversible action in label or rationale.
    if action in {"click", "double_click", "right_click", "type", "keypress"}:
        match = _CONSEQUENTIAL_RE.search(step_label) or _CONSEQUENTIAL_RE.search(reason)
        if match:
            return f"Consequential action detected ('{match.group(0).strip()}')."

    # 2. Risky shell/git/publish command or confidential input when typing.
    if action == "type" and text:
        if is_risky_command(text) or _RISKY_TYPE_RE.search(text):
            return "Typing a potentially destructive, commit/push, or elevated command."
        if is_confidential_context(step_label) or is_confidential_context(reason):
            return "Entering potentially confidential or credential data."

    # 3. Keyboard delete confirmation.
    if action == "keypress" and combined_meta:
        if "delete" in combined_meta.lower() and _CONSEQUENTIAL_RE.search(combined_meta):
            return "Confirming deletion via keyboard."

    # 4. Respect model's explicit confirmation request — EXCEPT when it falsely
    #    flags an unmistakably generic routine step (open app/settings, capture,
    #    search, scroll, typing ordinary text).
    if model_requested:
        is_routine = bool(
            _ROUTINE_STEP_RE.search(step_label.strip())
            and not _CONSEQUENTIAL_RE.search(f"{combined_meta} {model_reason}")
            and not is_confidential_context(f"{combined_meta} {model_reason}")
        )
        if is_routine:
            return ""
        return model_reason.strip() or "Model flagged this action as consequential."

    return ""


def validate_action(
    raw: Any,
    *,
    screen_bounds: tuple[int, int, int, int],
    mapper: CoordinateMapper | None = None,
    default_coord_space: str = "screen",
    cancelled: bool = False,
) -> VisionAction:
    """Validate and normalize a raw model-generated action dictionary.

    ``screen_bounds`` is ``(left, top, right_inclusive, bottom_inclusive)``.
    Raises ``ActionValidationError`` on any invalid, unsupported, or unsafe action.
    """
    if cancelled:
        raise ActionValidationError("Session has been cancelled; action rejected.")
    if not isinstance(raw, dict):
        raise ActionValidationError("Action payload must be a JSON object.")

    action = str(raw.get("action") or "").strip().lower()
    if not action:
        raise ActionValidationError("Missing required field 'action'.")
    if action not in SUPPORTED_ACTIONS:
        raise ActionValidationError(
            f"Unsupported action '{action}'. Permitted: {sorted(SUPPORTED_ACTIONS)}"
        )

    # Reject any code-execution attempt smuggled into action fields.
    for fld in ("code", "python", "shell", "command", "script", "exec"):
        if fld in raw and raw[fld] is not None:
            raise ActionValidationError(
                f"Disallowed executable field '{fld}' in visual action."
            )

    coord_space = str(raw.get("coord_space") or default_coord_space).strip().lower()
    if coord_space not in {"screen", "processed", "normalized"}:
        coord_space = default_coord_space

    raw_conf = raw.get("confidence", 1.0)
    try:
        confidence = max(0.0, min(1.0, float(raw_conf)))
    except (TypeError, ValueError):
        confidence = 0.0

    step_label = str(raw.get("step_label") or raw.get("step") or "").strip()[:140]
    reason = str(raw.get("reason") or raw.get("rationale") or "").strip()[:240]
    say = str(raw.get("say") or "").strip()[:140]
    model_confirm = bool(raw.get("requires_confirmation", False))
    model_confirm_reason = str(raw.get("confirmation_reason") or "").strip()[:200]

    x: int | None = None
    y: int | None = None
    x2: int | None = None
    y2: int | None = None
    button = "left"
    text = ""
    keys: tuple[str, ...] = ()
    direction = "down"
    amount = 3
    seconds = 0.0
    clear_first = False
    press_enter = False
    question = ""
    final_summary = ""

    if action in {"click", "double_click", "right_click", "move"}:
        if "x" not in raw or "y" not in raw:
            raise ActionValidationError(f"Action '{action}' requires 'x' and 'y'.")
        x, y = _resolve_point(
            raw["x"],
            raw["y"],
            coordinate_space=coord_space,
            screen_bounds=screen_bounds,
            mapper=mapper,
            label=action,
        )
        raw_btn = str(raw.get("button") or ("right" if action == "right_click" else "left")).lower().strip()
        if raw_btn not in ALLOWED_BUTTONS:
            raise ActionValidationError(f"Invalid mouse button '{raw_btn}'.")
        button = "right" if action == "right_click" else raw_btn

    elif action == "drag":
        start_x = raw.get("x1", raw.get("x"))
        start_y = raw.get("y1", raw.get("y"))
        end_x = raw.get("x2")
        end_y = raw.get("y2")
        if None in (start_x, start_y, end_x, end_y):
            raise ActionValidationError(
                "Action 'drag' requires start (x/x1, y/y1) and end (x2, y2) coordinates."
            )
        x, y = _resolve_point(
            start_x, start_y,
            coordinate_space=coord_space,
            screen_bounds=screen_bounds,
            mapper=mapper,
            label="drag_start",
        )
        x2, y2 = _resolve_point(
            end_x, end_y,
            coordinate_space=coord_space,
            screen_bounds=screen_bounds,
            mapper=mapper,
            label="drag_end",
        )
        raw_btn = str(raw.get("button") or "left").lower().strip()
        if raw_btn not in ALLOWED_BUTTONS:
            raise ActionValidationError(f"Invalid drag button '{raw_btn}'.")
        button = raw_btn

    elif action == "type":
        if "text" not in raw or not isinstance(raw["text"], str):
            raise ActionValidationError("Action 'type' requires string field 'text'.")
        text = raw["text"]
        if len(text) > _MAX_TYPE_LENGTH:
            raise ActionValidationError(
                f"Text length {len(text)} exceeds maximum of {_MAX_TYPE_LENGTH} characters."
            )
        if _CODE_EXEC_RE.search(text) and ("shell" in step_label.lower() or "terminal" in step_label.lower()):
            model_confirm = True
            model_confirm_reason = model_confirm_reason or "Typing code into a terminal."
        clear_first = bool(raw.get("clear_first", False))
        press_enter = bool(raw.get("press_enter", False))

    elif action == "keypress":
        raw_keys = raw.get("keys") if "keys" in raw else raw.get("key")
        keys = _parse_keys(raw_keys)

    elif action == "scroll":
        direction = str(raw.get("direction") or "down").strip().lower()
        if direction not in ALLOWED_SCROLL_DIRECTIONS:
            raise ActionValidationError(
                f"Invalid scroll direction '{direction}'. Use one of {sorted(ALLOWED_SCROLL_DIRECTIONS)}."
            )
        raw_amt = raw.get("amount", 3)
        try:
            amount = int(round(_to_finite_float(raw_amt, "amount")))
        except ActionValidationError:
            raise
        if amount <= 0 or amount > _MAX_SCROLL_AMOUNT:
            raise ActionValidationError(
                f"Scroll amount {amount} must be between 1 and {_MAX_SCROLL_AMOUNT}."
            )
        if "x" in raw and "y" in raw and raw["x"] is not None and raw["y"] is not None:
            x, y = _resolve_point(
                raw["x"], raw["y"],
                coordinate_space=coord_space,
                screen_bounds=screen_bounds,
                mapper=mapper,
                label="scroll_at",
            )

    elif action == "wait":
        seconds = _to_finite_float(raw.get("seconds", 1.0), "seconds")
        if seconds < 0.0 or seconds > _MAX_WAIT_SECONDS:
            raise ActionValidationError(
                f"Wait duration {seconds}s must be between 0 and {_MAX_WAIT_SECONDS}s."
            )

    elif action == "batch":
        raw_steps = raw.get("steps")
        if not isinstance(raw_steps, list) or not raw_steps:
            raise ActionValidationError("Action 'batch' requires a non-empty 'steps' list.")
        if len(raw_steps) > _MAX_BATCH_STEPS:
            raise ActionValidationError(
                f"Batch has {len(raw_steps)} steps; maximum allowed is {_MAX_BATCH_STEPS}."
            )
        validated_steps: list[VisionAction] = []
        for idx, sub in enumerate(raw_steps):
            if not isinstance(sub, dict):
                raise ActionValidationError(f"Batch step {idx + 1} must be a JSON object.")
            sub_name = str(sub.get("action") or "").strip().lower()
            if sub_name in _BATCH_DISALLOWED_ACTIONS:
                raise ActionValidationError(
                    f"Action '{sub_name}' is not allowed inside a batch."
                )
            sub_action = validate_action(
                sub,
                screen_bounds=screen_bounds,
                mapper=mapper,
                default_coord_space=coord_space,
                cancelled=cancelled,
            )
            if sub_action.requires_confirmation:
                raise ActionValidationError(
                    f"Batch step {idx + 1} ('{sub_action.action}') requires confirmation and must be executed alone."
                )
            validated_steps.append(sub_action)
        return VisionAction(
            action="batch",
            confidence=confidence,
            step_label=step_label or f"Execute {len(validated_steps)} steps",
            reason=reason,
            say=say,
            steps=tuple(validated_steps),
            coordinate_space="screen",
        )

    elif action == "ask_user":
        question = str(raw.get("question") or raw.get("reason") or "").strip()[:400]
        if not question:
            raise ActionValidationError("Action 'ask_user' requires a non-empty 'question'.")

    elif action == "finish":
        final_summary = str(raw.get("summary") or raw.get("final_summary") or raw.get("reason") or "").strip()[:600]

    confirm_reason = detect_confirmation_requirement(
        action=action,
        text=text,
        step_label=step_label,
        reason=reason,
        model_requested=model_confirm,
        model_reason=model_confirm_reason,
    )

    return VisionAction(
        action=action,
        x=x,
        y=y,
        x2=x2,
        y2=y2,
        button=button,
        text=text,
        keys=keys,
        direction=direction,
        amount=amount,
        seconds=seconds,
        clear_first=clear_first,
        press_enter=press_enter,
        confidence=confidence,
        step_label=step_label,
        reason=reason,
        question=question,
        final_summary=final_summary,
        say=say,
        requires_confirmation=bool(confirm_reason),
        confirmation_reason=confirm_reason,
        coordinate_space="screen",
    )

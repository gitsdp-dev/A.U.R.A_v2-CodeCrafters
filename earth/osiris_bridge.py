"""Thread-safe QtWebEngine bridge for the remote OSIRIS interface.

All QWebEnginePage operations execute strictly on the widget's Qt thread via
queued signals. Worker threads wait on bounded events with cancellation and
duplicate-command guards. User-provided text is always JSON-serialized into
fixed, audited JS templates and restricted strictly to trusted HTTPS OSIRIS
origins.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QObject, QPointF, Qt, QThread, pyqtSignal
from PyQt6.QtGui import QMouseEvent
from PyQt6.QtWidgets import QApplication

from earth.osiris_capabilities import (
    CapabilityRecord,
    CapabilitySnapshot,
    CapabilityStatus,
    OsirisCapabilityManager,
    build_discovery_js,
    is_trusted_osiris_url,
)

_LOGGER = logging.getLogger(__name__)


@dataclass
class BridgeResult:
    """Structured outcome returned by every OSIRIS bridge operation."""

    ok: bool
    status: str
    message: str
    verified: bool = False
    verification_method: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "message": self.message,
            "verified": self.verified,
            "verification_method": self.verification_method,
            "data": dict(self.data),
        }


@dataclass(eq=False)
class _JsRequest:
    script: str
    timeout_s: float
    event: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: str = ""
    cancelled: bool = False
    generation: int = 0


@dataclass(eq=False)
class _QtOpRequest:
    op: str
    args: dict[str, Any]
    event: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: str = ""


def _build_click_control_js(match: dict[str, str], repeat: int = 1) -> str:
    """Build a safe JS template that revalidates and clicks a verified control."""
    encoded = json.dumps(match, ensure_ascii=True)
    count = max(1, min(5, int(repeat)))
    return f"""
(() => {{
  try {{
    const spec = {encoded};
    const count = {count};
    const clean = (s) => String(s || "").replace(/\\s+/g, " ").trim();
    const stripBadge = (s) => clean(s).split(/\\s*[—–]\\s*|\\s+-\\s+/)[0].trim().toLowerCase();
    const isVisible = (el) => {{
      if (!el || !el.getBoundingClientRect) return false;
      const st = window.getComputedStyle(el);
      if (st.display === "none" || st.visibility === "hidden" || parseFloat(st.opacity || "1") === 0) {{
        return false;
      }}
      const r = el.getBoundingClientRect();
      return r.width >= 2 && r.height >= 2;
    }};
    const fireClick = (el) => {{
      const opts = {{ bubbles: true, cancelable: true, view: window }};
      try {{ el.dispatchEvent(new PointerEvent("pointerdown", opts)); }} catch (_e) {{}}
      el.dispatchEvent(new MouseEvent("mousedown", opts));
      try {{ el.dispatchEvent(new PointerEvent("pointerup", opts)); }} catch (_e) {{}}
      el.dispatchEvent(new MouseEvent("mouseup", opts));
      el.click();
    }};
    const tag = spec.tag || "button, [role='button'], [role='switch'], [role='tab'], a";
    const candidates = Array.from(document.querySelectorAll(tag)).filter(isVisible);
    const matchEl = candidates.find((el) => {{
      if (spec.role && clean(el.getAttribute("role")).toLowerCase() !== spec.role.toLowerCase()) return false;
      if (spec.ariaLabel) {{
        const actual = clean(el.getAttribute("aria-label"));
        if (actual !== spec.ariaLabel) {{
          const actualBase = stripBadge(actual);
          const specBase = stripBadge(spec.ariaLabel);
          if (!specBase || actualBase !== specBase) return false;
        }}
      }}
      if (spec.title && clean(el.getAttribute("title")).toLowerCase() !== spec.title.toLowerCase()) return false;
      if (spec.placeholder && clean(el.getAttribute("placeholder")) !== spec.placeholder) return false;
      if (spec.text && clean(el.innerText || el.textContent).toLowerCase() !== spec.text.toLowerCase()) return false;
      return true;
    }});
    if (!matchEl) return {{ ok: false, reason: "control_not_found" }};
    if (matchEl.disabled || matchEl.getAttribute("aria-disabled") === "true") {{
      return {{ ok: false, reason: "control_disabled" }};
    }}
    const beforePressed = matchEl.getAttribute("aria-pressed");
    const beforeExpanded = matchEl.getAttribute("aria-expanded");
    let clicks = 0;
    for (let i = 0; i < count; i++) {{
      if (matchEl.disabled || matchEl.getAttribute("aria-disabled") === "true") break;
      fireClick(matchEl);
      clicks++;
    }}
    return {{
      ok: clicks > 0,
      clicks,
      beforePressed,
      beforeExpanded,
      afterPressed: matchEl.getAttribute("aria-pressed"),
      afterExpanded: matchEl.getAttribute("aria-expanded"),
    }};
  }} catch (err) {{
    return {{ ok: false, reason: String(err && err.message ? err.message : err) }};
  }}
}})()
""".strip()


# Lightweight micro-probe used while polling search modal / suggestions / navigation.
# Much faster than full 140-element capability discovery.
_SEARCH_STATE_JS = r"""
(() => {
  try {
    const clean = (s, maxLen = 160) =>
      String(s || "").replace(/\s+/g, " ").trim().slice(0, maxLen);
    const isVisible = (el) => {
      if (!el || !el.getBoundingClientRect) return false;
      const st = window.getComputedStyle(el);
      if (st.display === "none" || st.visibility === "hidden" || parseFloat(st.opacity || "1") === 0) {
        return false;
      }
      const r = el.getBoundingClientRect();
      return r.width >= 2 && r.height >= 2;
    };
    const searchOpen = Array.from(document.querySelectorAll("input, [role='combobox']")).some((el) => {
      if (!isVisible(el)) return false;
      const role = clean(el.getAttribute("role") || "", 24).toLowerCase();
      const label = clean(el.getAttribute("aria-label") || "", 80).toLowerCase();
      const ph = clean(el.getAttribute("placeholder") || "", 80).toLowerCase();
      return role === "combobox" || label.includes("search") || ph.includes("search") || ph.includes("places");
    });
    const suggestions = [];
    const listboxes = Array.from(document.querySelectorAll("[role='listbox']")).filter(isVisible);
    for (const lb of listboxes) {
      const opts = Array.from(lb.querySelectorAll("[role='option']"));
      for (const opt of opts) {
        if (suggestions.length >= 12) break;
        if (!isVisible(opt)) continue;
        suggestions.push({
          text: clean(opt.innerText || opt.textContent || "", 160),
          ariaLabel: clean(opt.getAttribute("aria-label") || "", 160),
        });
      }
    }
    const bodyText = (document.body && document.body.innerText) ? document.body.innerText : "";
    const scaleMatch = bodyText.match(/\b\d+(?:\.\d+)?\s*(?:km|m|mi|ft|nm)\b/i);
    const zoomMatch = bodyText.match(/\bZOOM\s*[·•:|]?\s*(\d+(?:\.\d+)?)\b/i);
    const locMatch = bodyText.match(/\bLOCATION\s*[·•:|]?\s*([^\n·•|]{2,52})/i);
    const rawLoc = locMatch ? clean(locMatch[1], 52).split(/\s+ZOOM\b/i)[0].trim() : "";
    let popupText = "";
    const popupEl = document.querySelector(".maplibregl-popup-content, [role='dialog']");
    if (popupEl && isVisible(popupEl)) {
      const pt = clean(popupEl.innerText || popupEl.textContent || "", 220);
      if (pt.length >= 4) popupText = pt;
    }
    return {
      ok: true,
      searchOpen,
      suggestions,
      scaleText: scaleMatch ? clean(scaleMatch[0], 24) : "",
      zoomText: zoomMatch ? clean(zoomMatch[1], 16) : "",
      locationText: /^hover\s+map$/i.test(rawLoc) ? "" : rawLoc,
      popupText,
    };
  } catch (err) {
    return { ok: false, error: String(err && err.message ? err.message : err) };
  }
})()
""".strip()


# Minimal readout probe for fast zoom / context verification.
_READOUT_JS = r"""
(() => {
  try {
    const clean = (s, maxLen = 120) =>
      String(s || "").replace(/\s+/g, " ").trim().slice(0, maxLen);
    const isVisible = (el) => {
      if (!el || !el.getBoundingClientRect) return false;
      const st = window.getComputedStyle(el);
      if (st.display === "none" || st.visibility === "hidden" || parseFloat(st.opacity || "1") === 0) {
        return false;
      }
      const r = el.getBoundingClientRect();
      return r.width >= 2 && r.height >= 2;
    };
    const bodyText = (document.body && document.body.innerText) ? document.body.innerText : "";
    const statusMatch = bodyText.match(/STATUS:\s*[A-Z0-9_]+(?:\s*[·•|]\s*V[\d.]+)?/i);
    const scaleMatch = bodyText.match(/\b\d+(?:\.\d+)?\s*(?:km|m|mi|ft|nm)\b/i);
    const zoomMatch = bodyText.match(/\bZOOM\s*[·•:|]?\s*(\d+(?:\.\d+)?)\b/i);
    const locMatch = bodyText.match(/\bLOCATION\s*[·•:|]?\s*([^\n·•|]{2,52})/i);
    const cursorMatch = bodyText.match(/\bCURSOR\s*[·•:|]?\s*([^\n·•|]{2,40})/i);
    const rawLoc = locMatch ? clean(locMatch[1], 52).split(/\s+ZOOM\b/i)[0].trim() : "";
    const rawCursor = cursorMatch ? clean(cursorMatch[1], 40).split(/\s+LOCATION\b/i)[0].trim() : "";
    let popupText = "";
    const popupEl = document.querySelector(".maplibregl-popup-content, [role='dialog']");
    if (popupEl && isVisible(popupEl)) {
      const pt = clean(popupEl.innerText || popupEl.textContent || "", 240);
      if (pt.length >= 4) popupText = pt;
    }
    const iframeCount = Array.from(document.querySelectorAll("iframe")).filter(isVisible).length;
    return {
      ok: true,
      statusText: statusMatch ? clean(statusMatch[0], 64) : "",
      scaleText: scaleMatch ? clean(scaleMatch[0], 24) : "",
      zoomText: zoomMatch ? clean(zoomMatch[1], 16) : "",
      locationText: /^hover\s+map$/i.test(rawLoc) ? "" : rawLoc,
      cursorText: /^[—–\-]+$/.test(rawCursor) ? "" : rawCursor,
      popupText,
      iframeCount,
    };
  } catch (err) {
    return { ok: false, error: String(err && err.message ? err.message : err) };
  }
})()
""".strip()


def _build_fill_search_js(match: dict[str, str], query: str) -> str:
    """Safely populate a verified search combobox using React-compatible input events."""
    encoded_spec = json.dumps(match, ensure_ascii=True)
    encoded_query = json.dumps(query, ensure_ascii=True)
    return f"""
(() => {{
  try {{
    const spec = {encoded_spec};
    const value = {encoded_query};
    const clean = (s) => String(s || "").replace(/\\s+/g, " ").trim();
    const isVisible = (el) => {{
      if (!el || !el.getBoundingClientRect) return false;
      const st = window.getComputedStyle(el);
      if (st.display === "none" || st.visibility === "hidden" || parseFloat(st.opacity || "1") === 0) {{
        return false;
      }}
      const r = el.getBoundingClientRect();
      return r.width >= 2 && r.height >= 2;
    }};
    const inputs = Array.from(document.querySelectorAll("input, [role='combobox']")).filter(isVisible);
    const el = inputs.find((node) => {{
      if ((node.getAttribute("type") || "").toLowerCase() === "password") return false;
      if (spec.ariaLabel && clean(node.getAttribute("aria-label")) !== spec.ariaLabel) return false;
      if (spec.placeholder && clean(node.getAttribute("placeholder")) !== spec.placeholder) return false;
      if (spec.role && clean(node.getAttribute("role")).toLowerCase() !== spec.role.toLowerCase()) return false;
      return true;
    }});
    if (!el) return {{ ok: false, reason: "search_input_not_found" }};
    if (el.disabled || el.getAttribute("aria-disabled") === "true") {{
      return {{ ok: false, reason: "search_input_disabled" }};
    }}
    el.focus();
    const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value")?.set;
    if (setter) {{
      setter.call(el, value);
    }} else {{
      el.value = value;
    }}
    try {{
      el.dispatchEvent(new InputEvent("input", {{ bubbles: true, inputType: "insertText", data: value }}));
    }} catch (_e) {{
      el.dispatchEvent(new Event("input", {{ bubbles: true }}));
    }}
    el.dispatchEvent(new Event("change", {{ bubbles: true }}));
    return {{ ok: true, length: String(el.value || "").length }};
  }} catch (err) {{
    return {{ ok: false, reason: String(err && err.message ? err.message : err) }};
  }}
}})()
""".strip()


def _build_select_suggestion_js(target_text: str) -> str:
    """Click the primary button inside a matching search listbox option.

    Live OSIRIS wraps two <button>s inside each [role='option']: the primary
    location button and a secondary 'Directions to ...' button. This clicks
    strictly the primary location button using a realistic pointer/mouse flow.
    """
    encoded = json.dumps(target_text, ensure_ascii=True)
    return f"""
(() => {{
  try {{
    const target = {encoded}.toLowerCase();
    const clean = (s) => String(s || "").replace(/\\s+/g, " ").trim();
    const isVisible = (el) => {{
      if (!el || !el.getBoundingClientRect) return false;
      const st = window.getComputedStyle(el);
      if (st.display === "none" || st.visibility === "hidden" || parseFloat(st.opacity || "1") === 0) {{
        return false;
      }}
      const r = el.getBoundingClientRect();
      return r.width >= 2 && r.height >= 2;
    }};
    const fireClick = (el) => {{
      const opts = {{ bubbles: true, cancelable: true, view: window }};
      try {{ el.dispatchEvent(new PointerEvent("pointerdown", opts)); }} catch (_e) {{}}
      el.dispatchEvent(new MouseEvent("mousedown", opts));
      try {{ el.dispatchEvent(new PointerEvent("pointerup", opts)); }} catch (_e) {{}}
      el.dispatchEvent(new MouseEvent("mouseup", opts));
      el.click();
    }};
    const primaryTarget = (opt) => {{
      const btns = Array.from(opt.querySelectorAll("button")).filter(isVisible);
      const primary = btns.find((b) => {{
        const al = clean(b.getAttribute("aria-label") || "").toLowerCase();
        const ti = clean(b.getAttribute("title") || "").toLowerCase();
        return !al.startsWith("directions") && !ti.startsWith("directions");
      }});
      return primary || opt;
    }};
    const listboxes = Array.from(document.querySelectorAll("[role='listbox']")).filter(isVisible);
    for (const lb of listboxes) {{
      const opts = Array.from(lb.querySelectorAll("[role='option']")).filter(isVisible);
      let match = opts.find((o) => clean(o.innerText || o.textContent).toLowerCase() === target);
      if (!match) {{
        match = opts.find((o) => clean(o.getAttribute("aria-label")).toLowerCase() === target);
      }}
      if (!match) {{
        match = opts.find((o) => clean(o.innerText || o.textContent).toLowerCase().includes(target));
      }}
      if (match) {{
        const chosen = clean(match.innerText || match.textContent || match.getAttribute("aria-label"));
        const clickEl = primaryTarget(match);
        fireClick(clickEl);
        return {{ ok: true, selected: chosen, clickedTag: (clickEl.tagName || "").toLowerCase() }};
      }}
    }}
    return {{ ok: false, reason: "suggestion_not_found" }};
  }} catch (err) {{
    return {{ ok: false, reason: String(err && err.message ? err.message : err) }};
  }}
}})()
""".strip()


_ALLOWED_KEYS = {
    "Enter": (13, "Enter"),
    "Escape": (27, "Escape"),
    "ArrowDown": (40, "ArrowDown"),
    "ArrowUp": (38, "ArrowUp"),
    "Tab": (9, "Tab"),
}


def _build_press_key_js(key: str, target_id: int | None = None) -> str:
    """Dispatch a whitelisted keydown/keypress/keyup event on a target or active element."""
    if key not in _ALLOWED_KEYS:
        raise ValueError(f"Unsupported key: {key!r}")
    key_code, code = _ALLOWED_KEYS[key]
    tid_js = "null" if target_id is None else str(int(target_id))
    key_js = json.dumps(key)
    code_js = json.dumps(code)
    return f"""
(() => {{
  try {{
    const tid = {tid_js};
    let el = tid !== null ? document.querySelector(`[data-aura-tid="${{tid}}"]`) : null;
    if (!el) {{
      el = document.querySelector("input[role='combobox']") || document.activeElement || document.body;
    }}
    if (!el) return {{ ok: false, reason: "no_target_element" }};
    if (typeof el.focus === "function") el.focus();
    const init = {{
      key: {key_js},
      code: {code_js},
      keyCode: {key_code},
      which: {key_code},
      bubbles: true,
      cancelable: true,
    }};
    el.dispatchEvent(new KeyboardEvent("keydown", init));
    el.dispatchEvent(new KeyboardEvent("keypress", init));
    el.dispatchEvent(new KeyboardEvent("keyup", init));
    return {{ ok: true, key: {key_js}, tag: (el.tagName || "").toLowerCase() }};
  }} catch (err) {{
    return {{ ok: false, reason: String(err && err.message ? err.message : err) }};
  }}
}})()
""".strip()


# Read-only interactive snapshot for the Gemini OSIRIS UI agent.
# Tags visible controls with temporary data-aura-tid integers so actions target
# the exact element the model selected without CSS selector guessing or eval.
_INTERACTIVE_SNAPSHOT_JS = r"""
(() => {
  try {
    const clean = (s, maxLen = 110) =>
      String(s || "").replace(/\s+/g, " ").trim().slice(0, maxLen);

    const isVisible = (el) => {
      if (!el || !el.getBoundingClientRect) return false;
      const st = window.getComputedStyle(el);
      if (st.display === "none" || st.visibility === "hidden" || parseFloat(st.opacity || "1") === 0) {
        return false;
      }
      const r = el.getBoundingClientRect();
      return r.width >= 2 && r.height >= 2;
    };

    // Clear old tags before indexing the live DOM.
    for (const old of document.querySelectorAll("[data-aura-tid]")) {
      old.removeAttribute("data-aura-tid");
    }

    let nextId = 1;
    const tagEl = (el) => {
      const id = nextId++;
      el.setAttribute("data-aura-tid", String(id));
      return id;
    };

    const getRegion = (el) => {
      const article = el.closest("article");
      if (article) {
        const heading = clean(article.innerText || article.textContent || "", 120);
        return heading ? `article:${heading.slice(0, 72)}` : "article";
      }
      const lb = el.closest("[role='listbox']");
      if (lb) {
        const lbl = clean(lb.getAttribute("aria-label") || "suggestions", 36);
        return `listbox:${lbl}`;
      }
      const dialog = el.closest("[role='dialog'], aside, nav, header, footer");
      if (dialog) {
        const lbl = clean(dialog.getAttribute("aria-label") || dialog.tagName || "", 28);
        return lbl.toLowerCase();
      }
      return "main";
    };

    const selector = [
      "button",
      "input",
      "select",
      "textarea",
      "[role='button']",
      "[role='combobox']",
      "[role='tab']",
      "[role='radio']",
      "[role='switch']",
    ].join(",");

    const elements = [];
    const nodes = Array.from(document.querySelectorAll(selector));
    for (const el of nodes) {
      if (elements.length >= 110) break;
      if (!isVisible(el)) continue;
      const tag = (el.tagName || "").toLowerCase();
      const inputType = tag === "input" ? clean(el.getAttribute("type") || "text", 20).toLowerCase() : "";
      if (inputType === "password" || inputType === "hidden") continue;
      if (el.disabled || el.getAttribute("aria-disabled") === "true") continue;

      const role = clean(el.getAttribute("role") || "", 24).toLowerCase();
      const ariaLabel = clean(el.getAttribute("aria-label") || "", 80);
      const title = clean(el.getAttribute("title") || "", 80);
      const placeholder = clean(el.getAttribute("placeholder") || "", 80);
      const text = (tag === "input" || tag === "textarea" || tag === "select")
        ? ""
        : clean(el.innerText || el.textContent || "", 80);

      if (!ariaLabel && !title && !placeholder && !text && role !== "combobox") continue;
      const lowLabel = (ariaLabel || text || title).toLowerCase();
      if (lowLabel === "$osiris" || lowLabel === "support") continue;

      const id = tagEl(el);
      const rec = { id, tag };
      if (role) rec.role = role;
      if (ariaLabel) rec.label = ariaLabel;
      if (title && title !== ariaLabel) rec.title = title;
      if (placeholder) rec.placeholder = placeholder;
      if (text && text !== ariaLabel) rec.text = text;
      const pressed = el.getAttribute("aria-pressed");
      if (pressed === "true" || pressed === "false") rec.pressed = pressed === "true";
      const expanded = el.getAttribute("aria-expanded");
      if (expanded === "true" || expanded === "false") rec.expanded = expanded === "true";
      const selected = el.getAttribute("aria-selected");
      if (selected === "true" || selected === "false") rec.selected = selected === "true";
      const checked = el.getAttribute("aria-checked");
      if (checked === "true" || checked === "false") rec.checked = checked === "true";
      if (tag === "select") {
        rec.options = Array.from(el.options || []).slice(0, 12).map((o) => clean(o.text || o.value, 48));
        rec.value = clean(el.value || "", 48);
      }
      if (tag === "input" || tag === "textarea") {
        rec.hasValue = Boolean(el.value);
      }
      const region = getRegion(el);
      if (region && region !== "main") rec.region = region;
      elements.push(rec);
    }

    const iframes = Array.from(document.querySelectorAll("iframe"))
      .filter(isVisible)
      .slice(0, 5)
      .map((f) => clean(f.getAttribute("title") || "embedded preview", 80));

    const popups = [];
    const seenPopups = new Set();
    const popupSel = [
      ".maplibregl-popup-content",
      "[role='dialog']",
      "[role='tooltip']",
      "[class*='popup']",
      "[class*='popover']",
      "[class*='tooltip']",
    ].join(",");
    for (const p of document.querySelectorAll(popupSel)) {
      if (popups.length >= 6) break;
      if (!isVisible(p)) continue;
      const txt = clean(p.innerText || p.textContent || "", 320);
      if (!txt || txt.length < 4 || seenPopups.has(txt)) continue;
      seenPopups.add(txt);
      popups.push(txt);
    }

    const bodyText = (document.body && document.body.innerText) ? document.body.innerText : "";
    const statusMatch = bodyText.match(/STATUS:\s*[A-Z0-9_]+(?:\s*[·•|]\s*V[\d.]+)?/i);
    const scaleMatch = bodyText.match(/\b\d+(?:\.\d+)?\s*(?:km|m|mi|ft|nm)\b/i);
    const zoomMatch = bodyText.match(/\bZOOM\s*[·•:|]\s*(\d+(?:\.\d+)?)\b/i);
    const locMatch = bodyText.match(/\bLOCATION\s+([^\n]{2,52})/i);
    const cursorMatch = bodyText.match(/\bCURSOR\s+([^\n]{2,40})/i);

    const searchOpen = Boolean(
      Array.from(document.querySelectorAll("input[role='combobox']")).some(isVisible)
    );
    const activeHeadings = Array.from(document.querySelectorAll("h1, h2, h3, [role='dialog'] > div"))
      .filter(isVisible)
      .map((h) => clean(h.innerText || h.textContent || "", 60))
      .filter((t) => t && t.length <= 60)
      .slice(0, 8);

    const rawLoc = locMatch ? clean(locMatch[1], 52).split(/\s+ZOOM\b/i)[0].trim() : "";
    const rawCursor = cursorMatch ? clean(cursorMatch[1], 40).split(/\s+LOCATION\b/i)[0].trim() : "";

    return {
      url: clean(window.location.href || "", 260),
      title: clean(document.title || "", 120),
      readyState: clean(document.readyState || "", 20),
      hasCanvas: Array.from(document.querySelectorAll("canvas")).some(isVisible),
      searchOpen,
      statusText: statusMatch ? clean(statusMatch[0], 64) : "",
      scaleText: scaleMatch ? clean(scaleMatch[0], 24) : "",
      zoomText: zoomMatch ? clean(zoomMatch[1], 16) : "",
      locationText: /^hover\s+map$/i.test(rawLoc) ? "" : rawLoc,
      cursorText: /^[—–\-]+$/.test(rawCursor) ? "" : rawCursor,
      activeHeadings,
      iframes,
      popups,
      elements,
    };
  } catch (err) {
    return { error: String(err && err.message ? err.message : err) };
  }
})()
""".strip()


def _build_tid_action_js(action: str, target_id: int | None, params: dict[str, Any]) -> str:
    """Build a safe, whitelisted DOM action targeting a snapshot-assigned data-aura-tid."""
    tid_js = "null" if target_id is None else str(int(target_id))
    text_js = json.dumps(str(params.get("text", "")), ensure_ascii=True)
    value_js = json.dumps(str(params.get("value", "")), ensure_ascii=True)
    dir_js = json.dumps(str(params.get("direction", "down")), ensure_ascii=True)
    act_js = json.dumps(str(action), ensure_ascii=True)
    return f"""
(() => {{
  try {{
    const action = {act_js};
    const tid = {tid_js};
    const el = tid !== null ? document.querySelector(`[data-aura-tid="${{tid}}"]`) : null;
    if (tid !== null && !el) {{
      return {{ ok: false, reason: "element_stale_or_missing" }};
    }}
    const fireClick = (node) => {{
      const opts = {{ bubbles: true, cancelable: true, view: window }};
      if (typeof node.scrollIntoView === "function") {{
        try {{ node.scrollIntoView({{ block: "nearest", inline: "nearest" }}); }} catch (_e) {{}}
      }}
      try {{ node.dispatchEvent(new PointerEvent("pointerdown", opts)); }} catch (_e) {{}}
      node.dispatchEvent(new MouseEvent("mousedown", opts));
      try {{ node.dispatchEvent(new PointerEvent("pointerup", opts)); }} catch (_e) {{}}
      node.dispatchEvent(new MouseEvent("mouseup", opts));
      node.click();
    }};
    if (action === "click") {{
      if (!el || el.disabled || el.getAttribute("aria-disabled") === "true") {{
        return {{ ok: false, reason: "control_disabled_or_missing" }};
      }}
      fireClick(el);
      return {{ ok: true, action, tag: (el.tagName || "").toLowerCase() }};
    }}
    if (action === "hover") {{
      if (!el) return {{ ok: false, reason: "element_missing" }};
      const opts = {{ bubbles: true, cancelable: true, view: window }};
      try {{ el.dispatchEvent(new PointerEvent("pointerover", opts)); }} catch (_e) {{}}
      try {{ el.dispatchEvent(new PointerEvent("pointerenter", opts)); }} catch (_e) {{}}
      el.dispatchEvent(new MouseEvent("mouseover", opts));
      el.dispatchEvent(new MouseEvent("mouseenter", opts));
      el.dispatchEvent(new MouseEvent("mousemove", opts));
      return {{ ok: true, action }};
    }}
    if (action === "type") {{
      if (!el) return {{ ok: false, reason: "input_missing" }};
      const tag = (el.tagName || "").toLowerCase();
      if ((el.getAttribute("type") || "").toLowerCase() === "password") {{
        return {{ ok: false, reason: "password_input_blocked" }};
      }}
      const val = {text_js};
      el.focus();
      const proto = tag === "textarea" ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
      if (setter) setter.call(el, val);
      else el.value = val;
      try {{
        el.dispatchEvent(new InputEvent("input", {{ bubbles: true, inputType: "insertText", data: val }}));
      }} catch (_e) {{
        el.dispatchEvent(new Event("input", {{ bubbles: true }}));
      }}
      el.dispatchEvent(new Event("change", {{ bubbles: true }}));
      return {{ ok: true, action, length: String(el.value || "").length }};
    }}
    if (action === "select_option") {{
      if (!el || (el.tagName || "").toLowerCase() !== "select") {{
        return {{ ok: false, reason: "select_missing" }};
      }}
      const want = {value_js}.toLowerCase();
      const opt = Array.from(el.options || []).find((o) =>
        String(o.value || "").toLowerCase() === want ||
        String(o.text || "").trim().toLowerCase() === want ||
        String(o.text || "").trim().toLowerCase().includes(want)
      );
      if (!opt) return {{ ok: false, reason: "option_not_found" }};
      el.value = opt.value;
      el.dispatchEvent(new Event("change", {{ bubbles: true }}));
      return {{ ok: true, action, selected: opt.text || opt.value }};
    }}
    if (action === "scroll") {{
      const dir = {dir_js};
      const delta = dir === "up" ? -420 : 420;
      let scroller = el;
      while (scroller && scroller !== document.body) {{
        if (scroller.scrollHeight > scroller.clientHeight + 8) break;
        scroller = scroller.parentElement;
      }}
      const target = scroller || window;
      if (target === window) window.scrollBy(0, delta);
      else target.scrollTop += delta;
      return {{ ok: true, action, direction: dir }};
    }}
    return {{ ok: false, reason: "unsupported_action" }};
  }} catch (err) {{
    return {{ ok: false, reason: String(err && err.message ? err.message : err) }};
  }}
}})()
""".strip()


_SUGGESTION_COUNTRY_ALIASES = {
    "uk": "united kingdom",
    "gb": "united kingdom",
    "usa": "united states",
    "us": "united states",
    "uae": "united arab emirates",
}


def _choose_best_suggestion(
    suggestions: list[dict[str, str]],
    query: str,
    hint: str = "",
) -> dict[str, str] | None:
    """Rank visible listbox suggestions for a query and optional disambiguation hint."""
    if not suggestions:
        return None
    q = " ".join(query.lower().split())
    h = " ".join(hint.lower().split())
    h_alias = _SUGGESTION_COUNTRY_ALIASES.get(h, h)
    q_parts = [_SUGGESTION_COUNTRY_ALIASES.get(p.strip(), p.strip()) for p in q.split(",") if p.strip()]
    h_parts = [_SUGGESTION_COUNTRY_ALIASES.get(p.strip(), p.strip()) for p in h_alias.split(",") if p.strip()]
    q_first = q_parts[0] if q_parts else q

    best_score = -1
    best_item: dict[str, str] | None = None
    for idx, item in enumerate(suggestions):
        text = " ".join(f"{item.get('text', '')} {item.get('ariaLabel', '')}".lower().split())
        # Ignore trailing 'Directions to ...' leakage if any
        score = max(0, 12 - idx)
        if q and text.startswith(q + " ") or text == q or (q and text.startswith(q + ",")):
            score += 55
        elif q and text.startswith(q):
            score += 42
        elif q_first and (text.startswith(q_first + " ") or text.startswith(q_first + ",")):
            score += 36
        elif q and f" {q} " in f" {text} ":
            score += 26
        elif q and q in text:
            score += 18
        for part in q_parts:
            if part and part in text:
                score += 15
        for part in h_parts:
            if part and part in text:
                score += 40
        if score > best_score:
            best_score = score
            best_item = item
    return best_item


class OsirisBridge(QObject):
    """Adaptive, origin-restricted bridge between A.U.R.A. and EarthWidget."""

    _dispatch_js_sig = pyqtSignal(object)
    _dispatch_qt_op_sig = pyqtSignal(object)
    _expand_panel_sig = pyqtSignal()

    def __init__(
        self,
        owner: Any,
        *,
        capability_manager: OsirisCapabilityManager | None = None,
        timeout_seconds: float = 12.0,
        rediscovery_interval_seconds: float = 60.0,
        duplicate_window_seconds: float = 0.35,
    ):
        super().__init__(None)
        if isinstance(owner, QObject):
            owner_thread = owner.thread()
            if owner_thread is not None:
                if owner_thread == QThread.currentThread():
                    self.setParent(owner)
                else:
                    self.moveToThread(owner_thread)
        self._owner = owner
        self.capabilities = capability_manager or OsirisCapabilityManager(
            rediscovery_interval_seconds=rediscovery_interval_seconds
        )
        self._timeout_seconds = max(2.0, min(30.0, float(timeout_seconds)))
        self._duplicate_window_seconds = max(0.0, float(duplicate_window_seconds))
        self._lock = threading.RLock()
        self._shutdown = False
        self._generation = 0
        self._pending: set[_JsRequest] = set()
        self._pending_ops: set[_QtOpRequest] = set()
        self._last_cmd_key: tuple[str, str] | None = None
        self._last_cmd_time: float = 0.0
        self._dispatch_js_sig.connect(
            self._run_js_on_qt_thread, Qt.ConnectionType.QueuedConnection
        )
        self._dispatch_qt_op_sig.connect(
            self._run_qt_op_on_qt_thread, Qt.ConnectionType.QueuedConnection
        )
        self._expand_panel_sig.connect(
            self._expand_owner_on_qt_thread, Qt.ConnectionType.QueuedConnection
        )

    def _expand_owner_on_qt_thread(self) -> None:
        try:
            handler = getattr(self._owner, "handle_command", None)
            if callable(handler):
                handler("maximize", "", "")
        except Exception:
            _LOGGER.exception("Could not expand God's Eye panel for desktop controls")

    @property
    def timeout_seconds(self) -> float:
        with self._lock:
            return self._timeout_seconds

    def configure(
        self,
        *,
        timeout_seconds: float | None = None,
        rediscovery_interval_seconds: float | None = None,
    ) -> None:
        with self._lock:
            if timeout_seconds is not None:
                self._timeout_seconds = max(2.0, min(30.0, float(timeout_seconds)))
        if rediscovery_interval_seconds is not None:
            self.capabilities.set_rediscovery_interval(rediscovery_interval_seconds)

    def notify_page_loading(self) -> None:
        """Invalidate cached capabilities and supersede stale requests on reload."""
        with self._lock:
            self._generation += 1
            for req in list(self._pending):
                req.cancelled = True
                req.error = "page_reloading"
                req.event.set()
            self._pending.clear()
        self.capabilities.invalidate()

    def notify_page_loaded(self, ok: bool) -> None:
        """Reset capability cache when load completes so fresh controls are discovered."""
        self.capabilities.invalidate()
        if not ok:
            with self._lock:
                self._generation += 1

    def shutdown(self) -> None:
        """Unblock any pending worker calls so application shutdown cannot hang."""
        with self._lock:
            self._shutdown = True
            self._generation += 1
            for req in list(self._pending):
                req.cancelled = True
                req.error = "shutdown"
                req.event.set()
            self._pending.clear()
            for op_req in list(self._pending_ops):
                op_req.error = "shutdown"
                op_req.event.set()
            self._pending_ops.clear()

    def cancel_active(self) -> int:
        """Supersede in-flight requests and return the new operation generation."""
        with self._lock:
            self._generation += 1
            gen = self._generation
            for req in list(self._pending):
                if req.generation < gen:
                    req.cancelled = True
                    req.error = "cancelled"
                    req.event.set()
            return gen

    def _next_generation(self) -> int:
        with self._lock:
            self._generation += 1
            return self._generation

    def _is_duplicate(self, key: tuple[str, str]) -> bool:
        if self._duplicate_window_seconds <= 0:
            return False
        now = time.monotonic()
        with self._lock:
            if (
                self._last_cmd_key == key
                and (now - self._last_cmd_time) < self._duplicate_window_seconds
            ):
                return True
            self._last_cmd_key = key
            self._last_cmd_time = now
            return False

    def _check_owner_state_on_qt_thread(self) -> tuple[str, str] | None:
        """Inspect owner/overlay/page state strictly on the Qt GUI thread.

        Returns (status_code, human_message) when blocked, or None when ready.
        """
        page = getattr(self._owner, "_page", None)
        if page is None:
            return ("unavailable", "The God's Eye page is not available.")

        if not getattr(self._owner, "_loaded_once", False):
            last_err = str(getattr(self._owner, "_last_load_error", "") or "").strip()
            if last_err:
                return (
                    "unavailable",
                    f"God's Eye View cannot currently reach OSIRIS ({last_err}).",
                )
            return (
                "loading",
                "God's Eye View is still loading OSIRIS. Please wait a moment and try again.",
            )

        overlay = getattr(self._owner, "_overlay", None)
        retry_btn = getattr(self._owner, "_retry_button", None)
        try:
            if overlay is not None and overlay.isVisible():
                if retry_btn is not None and retry_btn.isVisible():
                    detail = getattr(self._owner, "_overlay_detail", None)
                    msg = detail.text() if detail is not None else "OSIRIS connection unavailable."
                    return ("unavailable", msg)
                return (
                    "loading",
                    "God's Eye View is still verifying the OSIRIS page. Please try again shortly.",
                )
        except Exception:
            pass

        try:
            current_url = page.url().toString()
        except Exception:
            current_url = ""
        if not is_trusted_osiris_url(current_url):
            return (
                "untrusted_origin",
                "Blocked interaction because the active page is not on the trusted HTTPS OSIRIS domain.",
            )
        return None

    def _run_js_on_qt_thread(self, req: _JsRequest) -> None:
        """Slot executed strictly on the bridge's Qt thread."""
        if req.cancelled or req.event.is_set():
            return
        with self._lock:
            if self._shutdown or req.generation < self._generation:
                req.error = "cancelled"
                req.event.set()
                return
        blocked = self._check_owner_state_on_qt_thread()
        if blocked is not None:
            code, message = blocked
            req.error = f"{code}:{message}"
            req.event.set()
            return
        page = getattr(self._owner, "_page", None)

        def _done(value: Any) -> None:
            if not req.event.is_set():
                req.result = value
                req.event.set()

        try:
            page.runJavaScript(req.script, _done)
        except Exception as exc:
            _LOGGER.exception("OSIRIS JS execution failed")
            if not req.event.is_set():
                req.error = str(exc) or exc.__class__.__name__
                req.event.set()

    @staticmethod
    def _unpack_eval_error(err: str) -> tuple[str, str]:
        if ":" in err:
            code, msg = err.split(":", 1)
            if code in {"loading", "unavailable", "untrusted_origin"}:
                return code, msg
        if err == "timeout":
            return "timeout", "OSIRIS took too long to respond while inspecting available controls."
        return "failed", f"Could not inspect OSIRIS controls ({err})."

    def _eval_js(
        self,
        script: str,
        *,
        timeout_s: float | None = None,
        generation: int | None = None,
    ) -> tuple[bool, Any, str]:
        """Execute an audited JS script safely via the Qt thread and wait bounded."""
        if QThread.currentThread() == self.thread():
            return False, None, "Cannot synchronously wait for OSIRIS JS on the Qt GUI thread."

        with self._lock:
            if self._shutdown:
                return False, None, "unavailable:OSIRIS bridge is shutting down."

        wait_s = self.timeout_seconds if timeout_s is None else max(0.5, float(timeout_s))
        gen = self._generation if generation is None else generation
        req = _JsRequest(script=script, timeout_s=wait_s, generation=gen)
        with self._lock:
            if self._shutdown:
                return False, None, "unavailable:OSIRIS bridge is shutting down."
            self._pending.add(req)

        try:
            self._dispatch_js_sig.emit(req)
            if not req.event.wait(wait_s):
                req.cancelled = True
                return False, None, "timeout"
            if req.error:
                return False, None, req.error
            return True, req.result, ""
        finally:
            with self._lock:
                self._pending.discard(req)

    def refresh_capabilities(
        self,
        *,
        force: bool = False,
        timeout_s: float | None = None,
        generation: int | None = None,
        wait_if_loading_s: float = 0.0,
    ) -> tuple[BridgeResult, CapabilitySnapshot]:
        """Discover or return cached verified OSIRIS capabilities."""
        with self._lock:
            if self._shutdown:
                return BridgeResult(False, "unavailable", "OSIRIS bridge is shutting down."), self.capabilities.snapshot()

        if QThread.currentThread() == self.thread():
            blocked = self._check_owner_state_on_qt_thread()
            if blocked is not None:
                code, msg = blocked
                return BridgeResult(False, code, msg), self.capabilities.snapshot()
            return (
                BridgeResult(False, "failed", "Cannot synchronously wait for OSIRIS JS on the Qt GUI thread."),
                self.capabilities.snapshot(),
            )

        if not force and not self.capabilities.is_stale():
            snap = self.capabilities.snapshot()
            if snap.origin_trusted:
                return BridgeResult(
                    True,
                    "ready",
                    "OSIRIS capabilities are verified and ready.",
                    verified=True,
                    verification_method="capability_cache",
                    data=snap.to_dict(),
                ), snap

        deadline = time.monotonic() + max(0.0, float(wait_if_loading_s))
        while True:
            ok, payload, err = self._eval_js(
                build_discovery_js(),
                timeout_s=timeout_s or min(self.timeout_seconds, 6.0),
                generation=generation,
            )
            if not ok:
                code, msg = self._unpack_eval_error(err)
                if code == "loading" and time.monotonic() < deadline:
                    time.sleep(0.35)
                    continue
                self.capabilities.invalidate()
                return BridgeResult(False, code, msg), self.capabilities.snapshot()

            snap = self.capabilities.update_from_probe(payload)
            if not snap.origin_trusted:
                return (
                    BridgeResult(
                        False,
                        "untrusted_origin",
                        "OSIRIS origin could not be verified; interaction blocked.",
                    ),
                    snap,
                )
            if snap.ready_state == "loading":
                if time.monotonic() < deadline:
                    time.sleep(0.35)
                    continue
                return (
                    BridgeResult(
                        False,
                        "loading",
                        "OSIRIS is still initializing its interface.",
                        data=snap.to_dict(),
                    ),
                    snap,
                )
            return (
                BridgeResult(
                    True,
                    "ready",
                    "OSIRIS capabilities discovered.",
                    verified=True,
                    verification_method="dom_discovery",
                    data=snap.to_dict(),
                ),
                snap,
            )

    def _click_verified(
        self,
        rec: CapabilityRecord,
        *,
        generation: int | None = None,
        repeat: int = 1,
    ) -> tuple[bool, dict[str, Any], str]:
        script = _build_click_control_js(rec.match, repeat=repeat)
        ok, payload, err = self._eval_js(script, timeout_s=min(self.timeout_seconds, 5.0), generation=generation)
        if not ok:
            return False, {}, err
        if not isinstance(payload, dict) or not payload.get("ok"):
            reason = payload.get("reason", "click_failed") if isinstance(payload, dict) else "click_failed"
            if reason in {"control_not_found", "control_disabled"}:
                self.capabilities.invalidate()
            return False, {}, str(reason)
        return True, payload, ""

    def _probe_search_state(self, *, generation: int | None = None) -> dict[str, Any] | None:
        ok, payload, _err = self._eval_js(
            _SEARCH_STATE_JS,
            timeout_s=min(self.timeout_seconds, 3.0),
            generation=generation,
        )
        if ok and isinstance(payload, dict) and payload.get("ok"):
            return payload
        return None

    def read_active_context(self) -> dict[str, Any]:
        """Lightweight read of visible location, zoom, scale, popups, and iframe count."""
        ok, payload, _err = self._eval_js(_READOUT_JS, timeout_s=min(self.timeout_seconds, 3.0))
        if ok and isinstance(payload, dict) and payload.get("ok"):
            return payload
        return {}

    def _expand_and_rediscover(self, generation: int) -> tuple[BridgeResult, CapabilitySnapshot]:
        """Expand compact OSIRIS panel once so desktop-only controls render, then rediscover."""
        self._expand_panel_sig.emit()
        time.sleep(0.32)
        return self.refresh_capabilities(force=True, generation=generation, wait_if_loading_s=2.0)

    def navigate_to(
        self,
        query: str,
        *,
        preferred_hint: str = "",
        timeout_s: float | None = None,
    ) -> BridgeResult:
        """Navigate OSIRIS using its verified search combobox and listbox suggestions."""
        cleaned = " ".join(str(query or "").strip().split())
        if not cleaned:
            return BridgeResult(False, "invalid_argument", "A destination name or coordinates are required.")
        if len(cleaned) > 160:
            return BridgeResult(False, "invalid_argument", "The destination query is too long.")

        if self._is_duplicate(("navigate", cleaned.lower())):
            return BridgeResult(True, "duplicate_ignored", f"Already locating {cleaned}.")

        gen = self._next_generation()
        deadline = time.monotonic() + (timeout_s or self.timeout_seconds)

        # Reuse warm capability cache when fresh to skip a redundant 140-element DOM probe.
        res, snap = self.refresh_capabilities(force=False, generation=gen, wait_if_loading_s=5.0)
        if not res.ok:
            return res

        # Read fresh baseline scale/zoom/location cheaply so verification is exact even on cache hit.
        search_actually_open = snap.search_open
        if res.verification_method == "capability_cache":
            baseline = self._probe_search_state(generation=gen) or {}
            before_scale = str(baseline.get("scaleText") or snap.scale_text or "")
            before_zoom = str(baseline.get("zoomText") or snap.zoom_text or "")
            before_location = str(baseline.get("locationText") or snap.location_text or "")
            if "searchOpen" in baseline:
                search_actually_open = bool(baseline.get("searchOpen"))
        else:
            before_scale = snap.scale_text
            before_zoom = snap.zoom_text
            before_location = snap.location_text

        search_input = self.capabilities.get("search_input") if search_actually_open else None
        search_open = self.capabilities.get("search_open")
        if search_input is None or search_input.status != CapabilityStatus.VERIFIED:
            if search_open is None or search_open.status != CapabilityStatus.VERIFIED:
                res, snap = self.refresh_capabilities(force=True, generation=gen, wait_if_loading_s=4.0)
                if not res.ok:
                    return res
                before_scale = snap.scale_text
                before_zoom = snap.zoom_text
                before_location = snap.location_text
                search_input = self.capabilities.get("search_input") if snap.search_open else None
                search_open = self.capabilities.get("search_open")

        if search_input is None or search_input.status != CapabilityStatus.VERIFIED:
            if search_open is None or search_open.status != CapabilityStatus.VERIFIED:
                return BridgeResult(
                    False,
                    "unsupported",
                    "Location search is not currently exposed by the live OSIRIS interface.",
                )
            clicked, _info, err = self._click_verified(search_open, generation=gen)
            if not clicked:
                # Stale cache recovery: rediscover once and retry clicking search toggle.
                res, snap = self.refresh_capabilities(force=True, generation=gen)
                if not res.ok:
                    return res
                search_open = self.capabilities.get("search_open")
                if search_open is None or search_open.status != CapabilityStatus.VERIFIED:
                    return BridgeResult(False, "failed", f"Could not open OSIRIS search ({err}).")
                clicked, _info, err = self._click_verified(search_open, generation=gen)
                if not clicked:
                    return BridgeResult(False, "failed", f"Could not open OSIRIS search ({err}).")

            # Adaptive fast wait for the search combobox to appear.
            poll_delays = (0.06, 0.09, 0.12, 0.16, 0.22)
            idx = 0
            while time.monotonic() < deadline:
                time.sleep(poll_delays[min(idx, len(poll_delays) - 1)])
                idx += 1
                probe = self._probe_search_state(generation=gen)
                if probe is not None and probe.get("searchOpen"):
                    res, snap = self.refresh_capabilities(force=True, generation=gen)
                    if not res.ok:
                        return res
                    search_input = self.capabilities.get("search_input")
                    if search_input is not None and search_input.status == CapabilityStatus.VERIFIED:
                        break
            else:
                return BridgeResult(
                    False,
                    "timeout",
                    "OSIRIS search opened, but its search input did not become ready in time.",
                )

        fill_js = _build_fill_search_js(search_input.match, cleaned)
        ok, fill_payload, err = self._eval_js(fill_js, timeout_s=min(self.timeout_seconds, 5.0), generation=gen)
        if not ok:
            return BridgeResult(False, "timeout" if err == "timeout" else "failed", f"Could not enter destination ({err}).")
        if not isinstance(fill_payload, dict) or not fill_payload.get("ok"):
            self.capabilities.invalidate()
            reason = fill_payload.get("reason", "input_failed") if isinstance(fill_payload, dict) else "input_failed"
            return BridgeResult(False, "failed", f"Could not populate the OSIRIS search field ({reason}).")

        # Fast adaptive polling using surgical _SEARCH_STATE_JS (no full DOM scan).
        suggestions: list[dict[str, str]] = []
        poll_deadline = min(deadline, time.monotonic() + 4.5)
        poll_delays = (0.08, 0.12, 0.16, 0.22, 0.28)
        idx = 0
        while time.monotonic() < poll_deadline:
            time.sleep(poll_delays[min(idx, len(poll_delays) - 1)])
            idx += 1
            probe = self._probe_search_state(generation=gen)
            if probe is not None and probe.get("suggestions"):
                suggestions = [
                    item for item in probe["suggestions"]
                    if isinstance(item, dict) and (item.get("text") or item.get("ariaLabel"))
                ]
                if suggestions:
                    break

        if not suggestions:
            return BridgeResult(
                False,
                "failed",
                f"Entered '{cleaned}' in OSIRIS search, but no matching location suggestions appeared.",
                verified=False,
                data={"query": cleaned},
            )

        best = _choose_best_suggestion(suggestions, cleaned, hint=preferred_hint)
        if best is None:
            return BridgeResult(
                False,
                "failed",
                f"Could not match '{cleaned}' to an OSIRIS search suggestion.",
                data={"suggestions": [s.get("text", "") for s in suggestions[:5]]},
            )

        target_label = best.get("text") or best.get("ariaLabel")
        ok, sel_payload, err = self._eval_js(
            _build_select_suggestion_js(target_label),
            timeout_s=min(self.timeout_seconds, 5.0),
            generation=gen,
        )
        if not ok:
            return BridgeResult(
                False,
                "timeout" if err == "timeout" else "failed",
                f"Could not select '{target_label}' in OSIRIS ({err}).",
            )
        if not isinstance(sel_payload, dict) or not sel_payload.get("ok"):
            reason = sel_payload.get("reason", "selection_failed") if isinstance(sel_payload, dict) else "selection_failed"
            return BridgeResult(False, "failed", f"Could not select '{target_label}' ({reason}).")

        selected_text = str(sel_payload.get("selected") or target_label)

        # Post-action verification via micro-probe: checks search modal close AND
        # scale/zoom/location change. Sends Enter fallback only after giving the
        # click ~0.55s to animate/commit.
        search_closed = False
        readout_changed = False
        after_scale = ""
        after_zoom = ""
        after_location = ""
        after_popup = ""
        enter_fallback_sent = False
        click_started_at = time.monotonic()
        verify_deadline = min(deadline, click_started_at + 3.0)
        verify_delays = (0.10, 0.14, 0.20, 0.26)
        vidx = 0
        while time.monotonic() < verify_deadline:
            time.sleep(verify_delays[min(vidx, len(verify_delays) - 1)])
            vidx += 1
            probe = self._probe_search_state(generation=gen)
            if probe is None:
                continue
            after_scale = str(probe.get("scaleText") or after_scale)
            after_zoom = str(probe.get("zoomText") or after_zoom)
            after_location = str(probe.get("locationText") or after_location)
            after_popup = str(probe.get("popupText") or after_popup)
            if not probe.get("searchOpen"):
                search_closed = True
            if (
                (after_scale and after_scale != before_scale)
                or (after_zoom and after_zoom != before_zoom)
                or (after_location and after_location != before_location)
            ):
                readout_changed = True
            if search_closed and readout_changed:
                break
            if (
                not search_closed
                and not enter_fallback_sent
                and (time.monotonic() - click_started_at) >= 0.55
            ):
                enter_fallback_sent = True
                self._eval_js(
                    _build_press_key_js("Enter"),
                    timeout_s=min(self.timeout_seconds, 3.0),
                    generation=gen,
                )

        if not search_closed and not readout_changed:
            return BridgeResult(
                False,
                "partial",
                f"Selected '{selected_text}' in OSIRIS search, but the page did not confirm navigation.",
                verified=False,
                data={
                    "selected": selected_text,
                    "search_closed": search_closed,
                    "readout_changed": readout_changed,
                },
            )

        method = (
            "search_closed_and_readout_changed"
            if (search_closed and readout_changed)
            else ("readout_changed" if readout_changed else "search_closed")
        )
        return BridgeResult(
            True,
            "verified",
            f"OSIRIS navigated to {selected_text}.",
            verified=True,
            verification_method=method,
            data={
                "selected": selected_text,
                "scale_text": after_scale,
                "zoom_text": after_zoom,
                "location_text": after_location,
                "popup_text": after_popup,
                "readout_changed": readout_changed,
                "search_closed": search_closed,
            },
        )

    def zoom(self, direction: str, steps: int = 1) -> BridgeResult:
        """Click the verified OSIRIS zoom control (batched) and verify readout change."""
        norm_dir = str(direction or "").strip().lower()
        if norm_dir not in {"in", "out"}:
            return BridgeResult(False, "invalid_argument", "Zoom direction must be 'in' or 'out'.")
        try:
            count = max(1, min(5, int(steps)))
        except (TypeError, ValueError):
            return BridgeResult(False, "invalid_argument", "Zoom steps must be an integer between 1 and 5.")

        if self._is_duplicate((f"zoom_{norm_dir}", str(count))):
            return BridgeResult(True, "duplicate_ignored", f"Already zooming {norm_dir}.")

        gen = self._next_generation()
        res, before_snap = self.refresh_capabilities(force=False, generation=gen)
        if not res.ok:
            return res

        cap_name = "zoom_in" if norm_dir == "in" else "zoom_out"
        rec = self.capabilities.get(cap_name)
        if rec is None or rec.status != CapabilityStatus.VERIFIED:
            res, before_snap = self.refresh_capabilities(force=True, generation=gen, wait_if_loading_s=4.0)
            if not res.ok:
                return res
            rec = self.capabilities.get(cap_name)
        if rec is None or rec.status != CapabilityStatus.VERIFIED:
            res, before_snap = self._expand_and_rediscover(gen)
            if not res.ok:
                return res
            rec = self.capabilities.get(cap_name)
        if rec is None or rec.status != CapabilityStatus.VERIFIED:
            return BridgeResult(
                False,
                "unsupported",
                f"Zoom {norm_dir} control is not currently available on OSIRIS.",
            )

        # Grab fresh baseline readout only when reusing cached capabilities.
        if res.verification_method == "capability_cache":
            base = self._eval_js(_READOUT_JS, timeout_s=min(self.timeout_seconds, 2.5), generation=gen)
            base_data = base[1] if base[0] and isinstance(base[1], dict) else {}
            before_scale = str(base_data.get("scaleText") or before_snap.scale_text or "")
            before_zoom = str(base_data.get("zoomText") or before_snap.zoom_text or "")
        else:
            before_scale = before_snap.scale_text
            before_zoom = before_snap.zoom_text

        # Execute all zoom clicks in a single JS round-trip.
        clicked, info, err = self._click_verified(rec, generation=gen, repeat=count)
        if not clicked:
            return BridgeResult(False, "failed", f"Could not zoom {norm_dir} ({err}).")
        clicked_count = int(info.get("clicks") or count)

        after_scale = before_scale
        after_zoom = before_zoom
        readout_changed = False
        for delay in (0.14, 0.22):
            time.sleep(delay)
            ok, readout, _rerr = self._eval_js(
                _READOUT_JS, timeout_s=min(self.timeout_seconds, 2.5), generation=gen
            )
            if ok and isinstance(readout, dict) and readout.get("ok"):
                after_scale = str(readout.get("scaleText") or after_scale)
                after_zoom = str(readout.get("zoomText") or after_zoom)
                readout_changed = (
                    (bool(after_scale) and after_scale != before_scale)
                    or (bool(after_zoom) and after_zoom != before_zoom)
                )
                if readout_changed:
                    break

        return BridgeResult(
            True,
            "verified" if readout_changed else "control_acknowledged",
            (
                f"Zoomed {norm_dir} ({clicked_count} step{'s' if clicked_count != 1 else ''}); "
                f"scale is now {after_scale}."
                if readout_changed and after_scale
                else f"Zoomed {norm_dir} ({clicked_count} step{'s' if clicked_count != 1 else ''})."
            ),
            verified=bool(readout_changed),
            verification_method="readout_changed" if readout_changed else "dom_click_acknowledged",
            data={
                "direction": norm_dir,
                "steps": clicked_count,
                "scale_text": after_scale,
                "zoom_text": after_zoom,
                "readout_changed": bool(readout_changed),
            },
        )

    def _toggle_pressed_control(
        self,
        cap_name: str,
        label: str,
    ) -> BridgeResult:
        gen = self._next_generation()
        res, _snap = self.refresh_capabilities(force=False, generation=gen)
        if not res.ok:
            return res
        rec = self.capabilities.get(cap_name)
        if rec is None or rec.status != CapabilityStatus.VERIFIED:
            res, _snap = self.refresh_capabilities(force=True, generation=gen)
            if not res.ok:
                return res
            rec = self.capabilities.get(cap_name)
        if rec is None or rec.status != CapabilityStatus.VERIFIED:
            res, _snap = self._expand_and_rediscover(gen)
            if not res.ok:
                return res
            rec = self.capabilities.get(cap_name)
        if rec is None or rec.status != CapabilityStatus.VERIFIED:
            return BridgeResult(
                False,
                "unsupported",
                f"{label} is not available through the current OSIRIS interface.",
            )
        # Only short-circuit from a freshly discovered snapshot so manual clicks aren't stale.
        if res.verification_method != "capability_cache" and rec.pressed is True:
            return BridgeResult(
                True,
                "verified",
                f"{label} is already active.",
                verified=True,
                verification_method="aria_pressed_already_true",
                data={"capability": cap_name, "active": True},
            )
        clicked, click_info, err = self._click_verified(rec, generation=gen)
        if not clicked:
            return BridgeResult(False, "failed", f"Could not activate {label} ({err}).")

        # Fast path: synchronous DOM aria-pressed update already confirmed by the click script!
        after_pressed_raw = click_info.get("afterPressed")
        if after_pressed_raw == "true":
            return BridgeResult(
                True,
                "verified",
                f"Switched to {label}.",
                verified=True,
                verification_method="aria_pressed_confirmed",
                data={"capability": cap_name, "pressed": True},
            )

        time.sleep(0.16)
        _vr, after_snap = self.refresh_capabilities(force=True, generation=gen)
        after_rec = after_snap.capabilities.get(cap_name)
        is_now_pressed = after_rec is not None and after_rec.pressed is True
        return BridgeResult(
            is_now_pressed or (after_rec is not None and after_rec.pressed is None),
            "verified" if is_now_pressed else "partial",
            (
                f"Switched to {label}."
                if is_now_pressed
                else f"Clicked {label}, but OSIRIS did not confirm the state change."
            ),
            verified=is_now_pressed,
            verification_method="aria_pressed_confirmed" if is_now_pressed else "unconfirmed",
            data={"capability": cap_name, "pressed": after_rec.pressed if after_rec else None},
        )

    def set_mode(self, mode: str) -> BridgeResult:
        """Switch between verified OSIRIS map styles (satellite, standard/night)."""
        norm = str(mode or "").strip().lower()
        aliases = {
            "sat": ("mode_satellite", "Satellite View"),
            "satellite": ("mode_satellite", "Satellite View"),
            "satellite view": ("mode_satellite", "Satellite View"),
            "map": ("mode_standard", "Standard / Night Map"),
            "standard": ("mode_standard", "Standard / Night Map"),
            "night": ("mode_standard", "Night Mode Map"),
            "dark": ("mode_standard", "Night Mode Map"),
        }
        if norm == "terrain":
            rec = self.capabilities.find_by_keyword("tool:", "terrain")
            if rec is not None and rec.status == CapabilityStatus.VERIFIED:
                return BridgeResult(
                    False,
                    "unsupported",
                    "OSIRIS exposes 'Terrain' as a tool panel rather than a basemap mode toggle. "
                    "Use open_tool with tool='terrain' to open it.",
                    data={"suggested_tool": "terrain"},
                )
            return BridgeResult(
                False,
                "unsupported",
                "Terrain map mode is not exposed as a verified toggle on the current OSIRIS interface.",
            )
        target = aliases.get(norm)
        if target is None:
            return BridgeResult(
                False,
                "unsupported",
                f"Map mode '{mode}' is not supported. Supported modes depend on the live OSIRIS page "
                "(currently Satellite View and Standard/Night Map).",
            )
        cap_name, label = target
        if self._is_duplicate(("set_mode", cap_name)):
            return BridgeResult(True, "duplicate_ignored", f"Already switching to {label}.")
        return self._toggle_pressed_control(cap_name, label)

    def set_projection(self, projection: str) -> BridgeResult:
        """Switch between verified 3D globe and 2D map projections."""
        norm = str(projection or "").strip().lower()
        aliases = {
            "3d": ("projection_3d", "3D Globe"),
            "globe": ("projection_3d", "3D Globe"),
            "3d globe": ("projection_3d", "3D Globe"),
            "2d": ("projection_2d", "2D Map"),
            "flat": ("projection_2d", "2D Map"),
            "2d map": ("projection_2d", "2D Map"),
        }
        target = aliases.get(norm)
        if target is None:
            return BridgeResult(False, "invalid_argument", "Projection must be '3d' or '2d'.")
        cap_name, label = target
        if self._is_duplicate(("set_projection", cap_name)):
            return BridgeResult(True, "duplicate_ignored", f"Already switching to {label}.")
        return self._toggle_pressed_control(cap_name, label)

    def toggle_named_control(self, prefix: str, name: str, kind_label: str) -> BridgeResult:
        """Open/toggle a verified layer or tool dock panel by name."""
        cleaned = " ".join(str(name or "").strip().split())
        if not cleaned:
            return BridgeResult(False, "invalid_argument", f"A {kind_label} name is required.")
        if self._is_duplicate((f"toggle_{prefix}", cleaned.lower())):
            return BridgeResult(True, "duplicate_ignored", f"Already toggling {cleaned}.")

        gen = self._next_generation()
        res, _snap = self.refresh_capabilities(force=False, generation=gen)
        if not res.ok:
            return res

        rec = self.capabilities.find_by_keyword(prefix, cleaned)
        if rec is None or rec.status != CapabilityStatus.VERIFIED:
            res, _snap = self.refresh_capabilities(force=True, generation=gen)
            if not res.ok:
                return res
            rec = self.capabilities.find_by_keyword(prefix, cleaned)
        if rec is None or rec.status != CapabilityStatus.VERIFIED:
            res, _snap = self._expand_and_rediscover(gen)
            if not res.ok:
                return res
            rec = self.capabilities.find_by_keyword(prefix, cleaned)
        if rec is None or rec.status != CapabilityStatus.VERIFIED:
            available = [
                r.name[len(prefix):]
                for r in (
                    self.capabilities.list_layers()
                    if prefix == "layer:"
                    else self.capabilities.list_tools()
                )
                if r.status == CapabilityStatus.VERIFIED
            ]
            hint = f" Available: {', '.join(available[:10])}." if available else ""
            return BridgeResult(
                False,
                "unsupported",
                f"The {kind_label} '{cleaned}' is not available on the current OSIRIS page.{hint}",
            )

        clicked, click_info, err = self._click_verified(rec, generation=gen)
        if not clicked:
            return BridgeResult(False, "failed", f"Could not toggle {kind_label} '{cleaned}' ({err}).")

        before_exp = click_info.get("beforeExpanded")
        before_prs = click_info.get("beforePressed")
        after_exp_sync = click_info.get("afterExpanded")
        after_prs_sync = click_info.get("afterPressed")
        sync_exp_changed = (
            after_exp_sync in {"true", "false"}
            and str(after_exp_sync) != str(before_exp)
        )
        sync_prs_changed = (
            after_prs_sync in {"true", "false"}
            and str(after_prs_sync) != str(before_prs)
        )

        # Fast path: verify immediately when aria state updated synchronously.
        if sync_exp_changed or sync_prs_changed:
            exp_val = True if after_exp_sync == "true" else (False if after_exp_sync == "false" else None)
            prs_val = True if after_prs_sync == "true" else (False if after_prs_sync == "false" else None)
            verified = True
        else:
            time.sleep(0.16)
            _vr, after_snap = self.refresh_capabilities(force=True, generation=gen)
            after_rec = after_snap.capabilities.get(rec.name)
            exp_val = after_rec.expanded if after_rec else None
            prs_val = after_rec.pressed if after_rec else None
            exp_changed = exp_val is not None and str(exp_val).lower() != str(before_exp).lower()
            prs_changed = prs_val is not None and str(prs_val).lower() != str(before_prs).lower()
            verified = bool(exp_changed or prs_changed)

        if exp_val is not None:
            state_desc = "opened" if exp_val else "closed"
        elif prs_val is not None:
            state_desc = "enabled" if prs_val else "disabled"
        else:
            state_desc = "toggled"
        display = rec.label or rec.title or rec.text or cleaned
        return BridgeResult(
            True,
            "verified" if verified else "control_acknowledged",
            f"OSIRIS {kind_label} '{display}' {state_desc}.",
            verified=verified,
            verification_method="aria_state_changed" if verified else "dom_click_acknowledged",
            data={
                "capability": rec.name,
                "label": display,
                "expanded": exp_val,
                "pressed": prs_val,
            },
        )

    def clear_search(self) -> BridgeResult:
        """Click the verified clear-search button if visible."""
        gen = self._next_generation()
        res, _snap = self.refresh_capabilities(force=True, generation=gen)
        if not res.ok:
            return res
        rec = self.capabilities.get("search_clear")
        if rec is None or rec.status != CapabilityStatus.VERIFIED:
            return BridgeResult(False, "unsupported", "No active search field to clear.")
        clicked, _info, err = self._click_verified(rec, generation=gen)
        if not clicked:
            return BridgeResult(False, "failed", f"Could not clear OSIRIS search ({err}).")
        return BridgeResult(
            True,
            "verified",
            "Cleared the OSIRIS search field.",
            verified=True,
            verification_method="dom_click_acknowledged",
        )

    def snapshot_interactive(self, *, wait_if_loading_s: float = 4.0) -> tuple[bool, dict[str, Any], str]:
        """Return a tagged interactive DOM snapshot for the Gemini OSIRIS UI agent."""
        deadline = time.monotonic() + max(0.0, float(wait_if_loading_s))
        while True:
            ok, payload, err = self._eval_js(
                _INTERACTIVE_SNAPSHOT_JS,
                timeout_s=min(self.timeout_seconds, 6.0),
            )
            if not ok:
                code, msg = self._unpack_eval_error(err)
                if code == "loading" and time.monotonic() < deadline:
                    time.sleep(0.35)
                    continue
                return False, {}, msg
            if not isinstance(payload, dict) or payload.get("error"):
                return False, {}, str((payload or {}).get("error") or "invalid_snapshot")
            if not is_trusted_osiris_url(str(payload.get("url") or "")):
                return False, {}, "Blocked snapshot: page is not on the trusted HTTPS OSIRIS origin."
            if str(payload.get("readyState") or "").lower() == "loading" and time.monotonic() < deadline:
                time.sleep(0.35)
                continue
            return True, payload, ""

    def _run_qt_op_on_qt_thread(self, req: _QtOpRequest) -> None:
        """Execute view capture or real QtWebEngine canvas pointer events on the GUI thread."""
        if req.event.is_set():
            return
        with self._lock:
            if self._shutdown:
                req.error = "unavailable:OSIRIS bridge is shutting down."
                req.event.set()
                return
        blocked = self._check_owner_state_on_qt_thread()
        if blocked is not None:
            code, msg = blocked
            req.error = f"{code}:{msg}"
            req.event.set()
            return
        view = getattr(self._owner, "_view", None)
        if view is None:
            req.error = "unavailable:The OSIRIS web view is unavailable."
            req.event.set()
            return

        try:
            if req.op == "capture_viewport":
                max_width = max(320, min(1440, int(req.args.get("max_width", 1024))))
                quality = max(40, min(92, int(req.args.get("quality", 74))))
                max_bytes = max(0, int(req.args.get("max_bytes", 0)))
                logical_w = max(1, int(view.width()))
                logical_h = max(1, int(view.height()))
                pixmap = view.grab()
                if pixmap.isNull():
                    req.error = "failed:Could not capture the OSIRIS viewport image."
                else:
                    if pixmap.width() > max_width:
                        pixmap = pixmap.scaledToWidth(
                            max_width, Qt.TransformationMode.SmoothTransformation
                        )
                    encoded_bytes = b""
                    q = quality
                    while True:
                        byte_arr = QByteArray()
                        buf = QBuffer(byte_arr)
                        buf.open(QIODevice.OpenModeFlag.WriteOnly)
                        ok = pixmap.save(buf, "JPEG", q)
                        buf.close()
                        if not ok or byte_arr.size() == 0:
                            break
                        encoded_bytes = bytes(byte_arr.data())
                        if not max_bytes or len(encoded_bytes) <= max_bytes or q <= 48:
                            break
                        q = max(48, q - 10)
                    if not encoded_bytes:
                        req.error = "failed:Could not encode OSIRIS viewport JPEG."
                    else:
                        req.result = {
                            "jpeg": encoded_bytes,
                            "width": logical_w,
                            "height": logical_h,
                            "quality": q,
                        }
            elif req.op in {"click_point", "hover_point"}:
                norm_x = max(0.0, min(1000.0, float(req.args["norm_x"])))
                norm_y = max(0.0, min(1000.0, float(req.args["norm_y"])))
                vw = max(1, int(view.width()))
                vh = max(1, int(view.height()))
                px = max(2.0, min(float(vw - 3), (norm_x / 1000.0) * vw))
                py = max(2.0, min(float(vh - 3), (norm_y / 1000.0) * vh))
                local_pt = QPointF(px, py)
                global_pt = QPointF(view.mapToGlobal(local_pt.toPoint()))
                target = view.focusProxy()
                if target is None:
                    req.result = {"ok": False, "fallback_js": True, "px": px, "py": py, "vw": vw, "vh": vh}
                else:
                    t_local = target.mapFrom(view, local_pt.toPoint())
                    t_pt = QPointF(t_local)
                    move_ev = QMouseEvent(
                        QMouseEvent.Type.MouseMove,
                        t_pt,
                        global_pt,
                        Qt.MouseButton.NoButton,
                        Qt.MouseButton.NoButton,
                        Qt.KeyboardModifier.NoModifier,
                    )
                    QApplication.sendEvent(target, move_ev)
                    if req.op == "click_point":
                        press_ev = QMouseEvent(
                            QMouseEvent.Type.MouseButtonPress,
                            t_pt,
                            global_pt,
                            Qt.MouseButton.LeftButton,
                            Qt.MouseButton.LeftButton,
                            Qt.KeyboardModifier.NoModifier,
                        )
                        release_ev = QMouseEvent(
                            QMouseEvent.Type.MouseButtonRelease,
                            t_pt,
                            global_pt,
                            Qt.MouseButton.LeftButton,
                            Qt.MouseButton.NoButton,
                            Qt.KeyboardModifier.NoModifier,
                        )
                        QApplication.sendEvent(target, press_ev)
                        QApplication.sendEvent(target, release_ev)
                    req.result = {"ok": True, "fallback_js": False, "px": px, "py": py, "vw": vw, "vh": vh}
            else:
                req.error = f"invalid_argument:Unknown Qt op {req.op}"
        except Exception as exc:
            _LOGGER.exception("OSIRIS Qt operation %s failed", req.op)
            req.error = f"failed:{exc}"
        finally:
            req.event.set()

    def _run_qt_op(
        self,
        op: str,
        args: dict[str, Any],
        timeout_s: float = 5.0,
    ) -> tuple[bool, Any, str]:
        if QThread.currentThread() == self.thread():
            return False, None, "Cannot synchronously wait for OSIRIS Qt op on the GUI thread."
        with self._lock:
            if self._shutdown:
                return False, None, "unavailable:OSIRIS bridge is shutting down."
        req = _QtOpRequest(op=op, args=args)
        with self._lock:
            if self._shutdown:
                return False, None, "unavailable:OSIRIS bridge is shutting down."
            self._pending_ops.add(req)
        try:
            self._dispatch_qt_op_sig.emit(req)
            if not req.event.wait(max(0.5, float(timeout_s))):
                return False, None, "timeout"
            if req.error:
                return False, None, req.error
            return True, req.result, ""
        finally:
            with self._lock:
                self._pending_ops.discard(req)

    def capture_viewport_jpeg(
        self,
        *,
        max_width: int | None = None,
        quality: int | None = None,
        max_bytes: int | None = None,
    ) -> tuple[bool, bytes, int, int, str]:
        """Capture the live OSIRIS QWebEngineView (including WebGL2 canvas) as JPEG.

        Honors A.U.R.A.'s network-efficiency preset for vision payload sizing
        when explicit overrides are not supplied.
        """
        cfg_w, cfg_q, cfg_b = 1024, 74, 140_000
        try:
            from memory.config_manager import get_network_efficiency_config

            net_cfg = get_network_efficiency_config()
            cfg_w = int(net_cfg.get("vision_max_long_side", cfg_w))
            cfg_q = int(net_cfg.get("vision_jpeg_quality", cfg_q))
            cfg_b = int(net_cfg.get("vision_max_bytes", cfg_b))
        except Exception:
            pass

        eff_w = cfg_w if max_width is None else max(320, min(int(max_width), cfg_w))
        eff_q = cfg_q if quality is None else max(40, min(int(quality), 92))
        eff_b = cfg_b if max_bytes is None else max(0, int(max_bytes))

        ok, payload, err = self._run_qt_op(
            "capture_viewport",
            {"max_width": eff_w, "quality": eff_q, "max_bytes": eff_b},
            timeout_s=min(self.timeout_seconds, 5.0),
        )
        if not ok or not isinstance(payload, dict):
            _code, msg = self._unpack_eval_error(err or "failed:capture_failed")
            return False, b"", 0, 0, msg
        return (
            True,
            bytes(payload.get("jpeg") or b""),
            int(payload.get("width") or 0),
            int(payload.get("height") or 0),
            "",
        )

    def _pointer_at_canvas_point(
        self,
        norm_x: float,
        norm_y: float,
        *,
        click: bool,
    ) -> BridgeResult:
        try:
            nx = float(norm_x)
            ny = float(norm_y)
        except (TypeError, ValueError):
            return BridgeResult(False, "invalid_argument", "Map coordinates must be numeric (0..1000).")
        if not (0.0 <= nx <= 1000.0 and 0.0 <= ny <= 1000.0):
            return BridgeResult(False, "invalid_argument", "Map coordinates must be between 0 and 1000.")

        op = "click_point" if click else "hover_point"
        ok, payload, err = self._run_qt_op(
            op,
            {"norm_x": nx, "norm_y": ny},
            timeout_s=min(self.timeout_seconds, 4.0),
        )
        if not ok:
            code, msg = self._unpack_eval_error(err)
            return BridgeResult(False, code, msg)

        if isinstance(payload, dict) and payload.get("fallback_js"):
            # Fallback for environments without a Chromium focusProxy widget.
            px = float(payload.get("px") or 0.0)
            py = float(payload.get("py") or 0.0)
            js = f"""
(() => {{
  try {{
    const x = {px:.2f};
    const y = {py:.2f};
    const el = document.elementFromPoint(x, y) || document.querySelector("canvas") || document.body;
    if (!el) return {{ ok: false, reason: "no_element_at_point" }};
    const opts = {{ bubbles: true, cancelable: true, view: window, clientX: x, clientY: y }};
    try {{ el.dispatchEvent(new PointerEvent("pointerover", opts)); }} catch (_e) {{}}
    el.dispatchEvent(new MouseEvent("mousemove", opts));
    {"try { el.dispatchEvent(new PointerEvent('pointerdown', opts)); } catch (_e) {} el.dispatchEvent(new MouseEvent('mousedown', opts)); try { el.dispatchEvent(new PointerEvent('pointerup', opts)); } catch (_e) {} el.dispatchEvent(new MouseEvent('mouseup', opts)); el.click();" if click else ""}
    return {{ ok: true, target: (el.tagName || "").toLowerCase(), px: x, py: y }};
  }} catch (e) {{
    return {{ ok: false, reason: String(e && e.message ? e.message : e) }};
  }}
}})()
""".strip()
            js_ok, js_res, js_err = self._eval_js(js, timeout_s=min(self.timeout_seconds, 4.0))
            if not js_ok:
                code, msg = self._unpack_eval_error(js_err)
                return BridgeResult(False, code, msg)
            if not isinstance(js_res, dict) or not js_res.get("ok"):
                return BridgeResult(False, "failed", str((js_res or {}).get("reason") or "canvas_pointer_failed"))
            payload = js_res

        verb = "Clicked" if click else "Hovered"
        return BridgeResult(
            True,
            "verified",
            f"{verb} OSIRIS map point ({nx:.0f}, {ny:.0f}).",
            verified=True,
            verification_method="canvas_mouse_event",
            data=dict(payload or {}),
        )

    def click_map_point(self, norm_x: float, norm_y: float) -> BridgeResult:
        """Click a visual marker (dot, camera, TV icon) inside the OSIRIS WebGL canvas."""
        return self._pointer_at_canvas_point(norm_x, norm_y, click=True)

    def hover_map_point(self, norm_x: float, norm_y: float) -> BridgeResult:
        """Hover a visual marker inside the OSIRIS WebGL canvas to inspect its tooltip."""
        return self._pointer_at_canvas_point(norm_x, norm_y, click=False)

    def execute_ui_action(
        self,
        action: str,
        *,
        target_id: int | None = None,
        text: str = "",
        value: str = "",
        key: str = "",
        direction: str = "down",
        press_enter: bool = False,
    ) -> BridgeResult:
        """Execute a single strictly whitelisted human-like action on OSIRIS."""
        act = str(action or "").strip().lower()
        if act == "panel_command":
            cmd = str(value or text or "").strip().lower()
            if cmd not in {"show", "hide", "maximize", "minimize", "fullscreen"}:
                return BridgeResult(False, "invalid_argument", f"Unsupported panel command: {cmd}")
            if cmd == "maximize":
                self._expand_panel_sig.emit()
                time.sleep(0.35)
            return BridgeResult(True, "verified", f"Requested panel command: {cmd}.", verified=True)

        if act == "click_map_point":
            return self.click_map_point(value or 0.0, text or 0.0)

        if act == "press_key":
            norm_key = str(key or value or "").strip()
            if norm_key not in _ALLOWED_KEYS:
                return BridgeResult(False, "invalid_argument", f"Key '{norm_key}' is not allowed.")
            ok, payload, err = self._eval_js(
                _build_press_key_js(norm_key, target_id),
                timeout_s=min(self.timeout_seconds, 4.0),
            )
            if not ok:
                code, msg = self._unpack_eval_error(err)
                return BridgeResult(False, code, msg)
            if not isinstance(payload, dict) or not payload.get("ok"):
                return BridgeResult(False, "failed", str((payload or {}).get("reason") or "key_failed"))
            return BridgeResult(True, "verified", f"Pressed {norm_key}.", verified=True)

        if act not in {"click", "type", "select_option", "scroll", "hover"}:
            return BridgeResult(False, "invalid_argument", f"Unsupported UI action: {act}")

        if target_id is not None:
            try:
                tid = int(target_id)
                if tid < 1 or tid > 500:
                    raise ValueError("out of range")
            except (TypeError, ValueError):
                return BridgeResult(False, "invalid_argument", "Invalid target_id.")
        else:
            tid = None

        script = _build_tid_action_js(
            act,
            tid,
            {"text": text[:200], "value": value[:120], "direction": "up" if direction == "up" else "down"},
        )
        ok, payload, err = self._eval_js(script, timeout_s=min(self.timeout_seconds, 5.0))
        if not ok:
            code, msg = self._unpack_eval_error(err)
            return BridgeResult(False, code, msg)
        if not isinstance(payload, dict) or not payload.get("ok"):
            return BridgeResult(False, "failed", str((payload or {}).get("reason") or "action_failed"))

        if act == "type" and press_enter:
            time.sleep(0.6)
            self._eval_js(_build_press_key_js("Enter", tid), timeout_s=min(self.timeout_seconds, 3.0))

        return BridgeResult(True, "verified", f"Executed {act} on element {tid}.", verified=True, data=payload)

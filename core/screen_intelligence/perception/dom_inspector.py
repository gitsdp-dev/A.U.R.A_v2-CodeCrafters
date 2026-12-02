"""Playwright/CDP DOM & Accessibility Tree inspector for web pages."""

from __future__ import annotations

import uuid
from typing import Any

from core.screen_intelligence.models import (
    Bounds,
    ResolutionSource,
    UIElement,
    UISnapshot,
)

_DOM_INTERACTIVE_JS = """
() => {
  const selectors = 'a[href], button, input, select, textarea, [role="button"], [role="link"], [role="textbox"], [role="checkbox"], [role="tab"], [role="menuitem"], [tabindex]';
  const nodes = Array.from(document.querySelectorAll(selectors));
  const out = [];
  for (let i = 0; i < nodes.length && out.length < 120; i++) {
    const el = nodes[i];
    const rect = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || rect.width <= 0 || rect.height <= 0) {
      continue;
    }
    const role = el.getAttribute('role') || el.tagName.toLowerCase();
    const name = (
      el.getAttribute('aria-label')
      || el.innerText
      || el.getAttribute('placeholder')
      || el.getAttribute('title')
      || el.getAttribute('name')
      || ''
    ).replace(/\\s+/g, ' ').trim();
    const states = [];
    if (el.disabled || el.getAttribute('aria-disabled') === 'true') states.push('disabled');
    if (document.activeElement === el) states.push('focused');
    if (el.checked || el.getAttribute('aria-checked') === 'true') states.push('checked');
    const idAttr = el.id ? '#' + CSS.escape(el.id) : '';
    const testId = el.getAttribute('data-testid');
    let selector = idAttr;
    if (!selector && testId) selector = `[data-testid="${testId.replace(/"/g, '\\"')}"]`;
    if (!selector) {
      el.setAttribute('data-aura-ref', String(out.length + 1));
      selector = `[data-aura-ref="${out.length + 1}"]`;
    }
    out.push({
      role,
      name: name.slice(0, 120),
      value: ('value' in el && el.type !== 'password') ? String(el.value || '').slice(0, 120) : '',
      states,
      selector,
      bounds: {
        x: Math.round(rect.left),
        y: Math.round(rect.top),
        width: Math.round(rect.width),
        height: Math.round(rect.height),
      },
    });
  }
  return {
    title: document.title || '',
    url: window.location.href || '',
    elements: out,
  };
}
"""


class DOMInspector:
    """Inspect a Playwright Page via DOM + Accessibility Tree without coordinates."""

    def inspect_page(self, page: Any, *, epoch: int, max_elements: int = 80) -> UISnapshot:
        """Return a UISnapshot from a live Playwright sync Page."""
        if page is None:
            return UISnapshot(
                snapshot_id=uuid.uuid4().hex[:12],
                epoch=epoch,
                source=ResolutionSource.DOM,
                metadata={"error": "No active browser page."},
            )

        elements: list[UIElement] = []
        title = ""
        url = ""
        try:
            payload = page.evaluate(_DOM_INTERACTIVE_JS)
            title = str(payload.get("title") or "")
            url = str(payload.get("url") or "")
            for idx, item in enumerate(payload.get("elements", [])[:max_elements], start=1):
                b = item.get("bounds") or {}
                bounds = Bounds(
                    int(b.get("x", 0)),
                    int(b.get("y", 0)),
                    int(b.get("width", 0)),
                    int(b.get("height", 0)),
                )
                role = str(item.get("role") or "element").casefold()
                if role == "a":
                    role = "link"
                elif role in ("input", "textarea"):
                    role = "textbox"
                elements.append(
                    UIElement(
                        ref_id=f"dom_{epoch}_{idx}",
                        role=role,
                        name=str(item.get("name") or role),
                        state=tuple(item.get("states") or ()),
                        bounds=bounds,
                        value=str(item.get("value") or ""),
                        source=ResolutionSource.DOM,
                        patterns=("DOM",),
                        selector=str(item.get("selector") or ""),
                        confidence=1.0,
                    )
                )
        except Exception as exc:
            return UISnapshot(
                snapshot_id=uuid.uuid4().hex[:12],
                epoch=epoch,
                source=ResolutionSource.DOM,
                app_name="browser",
                window_title=title,
                url=url,
                metadata={"error": str(exc)},
            )

        return UISnapshot(
            snapshot_id=uuid.uuid4().hex[:12],
            epoch=epoch,
            source=ResolutionSource.DOM,
            app_name="browser",
            window_title=title,
            url=url,
            elements=elements,
        )

"""Dedicated Playwright automation browser with its own persistent profile.

Never touches the user's active browser tabs unless explicitly requested.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from core.screen_intelligence.models import ActionResult, UIElement
from core.screen_intelligence.screen_settings import get_settings


class BrowserExecutor:
    """Thread-safe, isolated Playwright browser session for multi-step web tasks."""

    def __init__(self, *, headless: bool | None = None, profile_dir: str | None = None) -> None:
        settings = get_settings()
        self._headless = settings["browser_headless"] if headless is None else bool(headless)
        raw_profile = profile_dir if profile_dir is not None else settings["browser_profile_dir"]
        self._profile_dir = (
            Path(raw_profile).expanduser()
            if raw_profile
            else Path.home() / ".aura_screen_profile"
        )
        self._download_dir = Path.home() / "Downloads" / "AURA_Screen"
        self._lock = threading.RLock()
        self._pw: Any = None
        self._context: Any = None
        self._page: Any = None
        self._last_download: str = ""

    @property
    def is_open(self) -> bool:
        with self._lock:
            return self._page is not None and not self._page.is_closed()

    @property
    def current_page(self) -> Any:
        with self._lock:
            return self._page

    @property
    def last_download_path(self) -> str:
        with self._lock:
            return self._last_download

    def ensure_started(self) -> Any:
        """Launch or return the dedicated persistent Playwright browser page."""
        with self._lock:
            if self._page is not None and not self._page.is_closed():
                return self._page
            from playwright.sync_api import sync_playwright

            self._profile_dir.mkdir(parents=True, exist_ok=True)
            self._download_dir.mkdir(parents=True, exist_ok=True)
            self._pw = sync_playwright().start()
            self._context = self._pw.chromium.launch_persistent_context(
                user_data_dir=str(self._profile_dir),
                headless=self._headless,
                accept_downloads=True,
                downloads_path=str(self._download_dir),
            )
            pages = self._context.pages
            self._page = pages[0] if pages else self._context.new_page()
            self._page.set_default_timeout(15_000)
            self._page.on("download", self._on_download)
            return self._page

    def _on_download(self, download: Any) -> None:
        try:
            suggested = download.suggested_filename or "download.bin"
            target = self._download_dir / suggested
            download.save_as(str(target))
            self._last_download = str(target)
        except Exception:
            pass

    def navigate(self, url: str, *, timeout_ms: int = 15_000) -> ActionResult:
        with self._lock:
            try:
                page = self.ensure_started()
                target_url = url.strip()
                if "://" not in target_url and not target_url.startswith("about:"):
                    target_url = f"https://{target_url}"
                page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
                return ActionResult(
                    ok=True,
                    channel="playwright_dom",
                    detail=f"Navigated to {page.url}",
                    metadata={"url": page.url, "title": page.title()},
                )
            except Exception as exc:
                return ActionResult(ok=False, channel="playwright_dom", error=str(exc))

    def click_element(self, element: UIElement, *, timeout_ms: int = 10_000) -> ActionResult:
        with self._lock:
            if not element.selector:
                return ActionResult(
                    ok=False,
                    channel="playwright_dom",
                    error="Element has no DOM selector.",
                )
            try:
                page = self.ensure_started()
                locator = page.locator(element.selector).first
                locator.click(timeout=timeout_ms)
                return ActionResult(
                    ok=True,
                    channel="playwright_dom",
                    detail=f"Clicked '{element.name}' via selector {element.selector}",
                )
            except Exception as exc:
                return ActionResult(ok=False, channel="playwright_dom", error=str(exc))

    def type_into(
        self,
        element: UIElement,
        text: str,
        *,
        clear_first: bool = True,
        timeout_ms: int = 10_000,
    ) -> ActionResult:
        with self._lock:
            if not element.selector:
                return ActionResult(
                    ok=False,
                    channel="playwright_dom",
                    error="Element has no DOM selector.",
                )
            try:
                page = self.ensure_started()
                locator = page.locator(element.selector).first
                if clear_first:
                    locator.fill(text, timeout=timeout_ms)
                else:
                    locator.type(text, timeout=timeout_ms)
                return ActionResult(
                    ok=True,
                    channel="playwright_dom",
                    detail=f"Typed into '{element.name}'",
                )
            except Exception as exc:
                return ActionResult(ok=False, channel="playwright_dom", error=str(exc))

    def press_key(self, key: str) -> ActionResult:
        with self._lock:
            try:
                page = self.ensure_started()
                page.keyboard.press(key)
                return ActionResult(
                    ok=True,
                    channel="playwright_dom",
                    detail=f"Pressed key '{key}' in browser",
                )
            except Exception as exc:
                return ActionResult(ok=False, channel="playwright_dom", error=str(exc))

    def scroll(self, direction: str, amount: int = 3) -> ActionResult:
        with self._lock:
            try:
                page = self.ensure_started()
                px = max(1, int(amount)) * 220
                dx, dy = 0, 0
                d = direction.strip().lower()
                if d == "down":
                    dy = px
                elif d == "up":
                    dy = -px
                elif d == "right":
                    dx = px
                elif d == "left":
                    dx = -px
                else:
                    return ActionResult(
                        ok=False,
                        channel="playwright_dom",
                        error=f"Invalid scroll direction: {direction}",
                    )
                page.mouse.wheel(dx, dy)
                return ActionResult(
                    ok=True,
                    channel="playwright_dom",
                    detail=f"Scrolled {d} by {abs(dx or dy)}px",
                )
            except Exception as exc:
                return ActionResult(ok=False, channel="playwright_dom", error=str(exc))

    def close(self) -> None:
        with self._lock:
            try:
                if self._context is not None:
                    self._context.close()
            except Exception:
                pass
            try:
                if self._pw is not None:
                    self._pw.stop()
            except Exception:
                pass
            self._page = None
            self._context = None
            self._pw = None

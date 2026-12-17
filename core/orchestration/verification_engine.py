"""Independent verification engine for orchestrated task outcomes."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Callable

from .orchestration_settings import get_logger
from .task_state import Task, TaskResult
from .tool_registry import ToolMetadata

_LOG = get_logger("aura.orchestration.verification_engine")

_URL_RE = re.compile(r"https?://[^\s\)\]>\"']+", re.IGNORECASE)
_ERROR_TEXT_RE = re.compile(
    r"\b(failed|error|exception|traceback|not found|denied|unable to|crashed)\b",
    re.IGNORECASE,
)

try:
    import psutil  # type: ignore
except ImportError:
    psutil = None


class VerificationEngine:
    """Independently verifies tool outcomes rather than trusting success=True."""

    def __init__(
        self,
        *,
        extra_verifier: Callable[[Task, TaskResult], tuple[bool, str]] | None = None,
    ) -> None:
        self._extra_verifier = extra_verifier

    def verify(
        self,
        task: Task,
        result: TaskResult,
        meta: ToolMetadata | None = None,
    ) -> TaskResult:
        """Run deterministic checks matching the tool's verification_method."""
        if not result.success:
            result.verified = False
            result.verification_notes = "Task did not succeed."
            return result

        method = (meta.verification_method if meta else "none") or "none"
        output_text = str(result.output or "").strip()

        # Catch tools that return structured failure JSON or an error string
        if output_text.startswith("{"):
            try:
                parsed = json.loads(output_text)
                if isinstance(parsed, dict):
                    st = str(parsed.get("status") or "").strip().lower()
                    if parsed.get("success") is False or parsed.get("ok") is False or st in {"failed", "error", "denied", "unverified"}:
                        err_msg = str(parsed.get("error") or parsed.get("summary") or parsed.get("what") or output_text[:140])
                        result.success = False
                        result.verified = False
                        result.confidence = 0.1
                        result.errors.append(f"Verification detected structured failure: {err_msg[:140]}")
                        result.verification_notes = "Structured tool output indicates failure."
                        return result
            except json.JSONDecodeError:
                pass

        if "[CONFIRMATION_PENDING]" in output_text:
            result.verified = False
            result.confidence = 0.5
            result.verification_notes = "Awaiting user confirmation before execution."
            return result

        # Catch tools that return an error string while not raising an exception
        if (
            output_text
            and method != "research_evidence"
            and output_text.lower().startswith(("tool '", "action '", "plugin '", "sir, the '", "error:", "failed:"))
            and _ERROR_TEXT_RE.search(output_text[:120])
        ):
            result.success = False
            result.verified = False
            result.confidence = 0.1
            result.errors.append(f"Verification detected failure output: {output_text[:140]}")
            result.verification_notes = "Output text indicates failure."
            return result

        ok = True
        notes = "Basic output check passed."
        evidence = list(result.evidence)

        if method == "file_exists":
            ok, notes, ev = self._verify_file_exists(task, result)
            evidence.extend(ev)
        elif method == "download_sane":
            ok, notes, ev = self._verify_download(task, result)
            evidence.extend(ev)
        elif method == "browser_url":
            ok, notes, ev = self._verify_browser_url(task, result)
            evidence.extend(ev)
        elif method == "process_window":
            ok, notes, ev = self._verify_process(task, result)
            evidence.extend(ev)
        elif method == "code_diff_tests":
            ok, notes, ev = self._verify_code_change(task, result)
            evidence.extend(ev)
        elif method == "research_evidence":
            ok, notes, ev = self._verify_research(result)
            evidence.extend(ev)
        elif method == "screen_state":
            ok, notes, ev = self._verify_screen_state(result)
            evidence.extend(ev)
        else:
            if output_text:
                evidence.append(f"output_len={len(output_text)}")

        if ok and self._extra_verifier is not None and (
            meta is not None and meta.risk_level in {"medium", "high"}
        ):
            try:
                extra_ok, extra_note = self._extra_verifier(task, result)
                if not extra_ok:
                    ok = False
                    notes = f"Secondary verification failed: {extra_note}"
                elif extra_note:
                    notes = f"{notes} | {extra_note}"
            except Exception as exc:
                _LOG.warning("Extra verifier raised for %s: %s", task.task_id, exc)

        result.evidence = evidence
        result.verified = ok
        result.verification_notes = notes
        if not ok:
            result.success = False
            result.confidence = min(result.confidence, 0.25)
            result.errors.append(notes)
        else:
            result.confidence = max(result.confidence, 0.9 if method != "none" else 0.8)
        return result

    @staticmethod
    def _extract_path(task: Task, result: TaskResult) -> Path | None:
        for key in ("file_path", "path", "output_path", "destination", "target"):
            val = task.parameters.get(key) or (task.target if key == "target" else None)
            if isinstance(val, str) and val.strip():
                return Path(val.strip())
        if isinstance(result.output, dict):
            for key in ("file_path", "path"):
                val = result.output.get(key)
                if isinstance(val, str) and val.strip():
                    return Path(val.strip())
        return None

    def _verify_file_exists(
        self, task: Task, result: TaskResult
    ) -> tuple[bool, str, list[str]]:
        path = self._extract_path(task, result)
        if path is None:
            out = str(result.output or "").strip()
            return (bool(out), "No explicit file path; non-empty output.", [])
        if not path.exists():
            return False, f"Expected file does not exist: {path}", []
        if path.is_file():
            try:
                with path.open("rb") as fh:
                    fh.read(64)
                size = path.stat().st_size
                return True, f"Verified readable file ({size} bytes).", [str(path)]
            except OSError as exc:
                return False, f"File exists but is unreadable: {exc}", []
        return True, f"Verified directory exists: {path}", [str(path)]

    def _verify_download(
        self, task: Task, result: TaskResult
    ) -> tuple[bool, str, list[str]]:
        ok, notes, ev = self._verify_file_exists(task, result)
        if not ok:
            return ok, notes, ev
        path = self._extract_path(task, result)
        if path and path.is_file():
            size = path.stat().st_size
            if size == 0:
                return False, f"Downloaded file is empty: {path}", ev
            if path.suffix.lower() not in {".html", ".htm", ".txt"}:
                try:
                    head = path.read_bytes()[:128].lstrip().lower()
                    if head.startswith((b"<!doctype html", b"<html")):
                        return False, f"Downloaded file looks like an HTML error page: {path}", ev
                except OSError:
                    pass
        return True, "Download exists and passed sanity check.", ev

    @staticmethod
    def _verify_browser_url(
        task: Task, result: TaskResult
    ) -> tuple[bool, str, list[str]]:
        out = result.output
        urls: list[str] = []
        if isinstance(out, dict) and out.get("url"):
            urls.append(str(out["url"]))
        else:
            urls.extend(_URL_RE.findall(str(out or "")))
        expected_url = str(task.parameters.get("url") or "").strip()
        if urls:
            return True, f"Browser URL verified: {urls[0]}", urls[:3]
        if expected_url and expected_url.lower() in str(out or "").lower():
            return True, f"Browser output references {expected_url}", [expected_url]
        if str(out or "").strip():
            return True, "Browser action returned non-empty state.", []
        return False, "Browser action returned no URL or state.", []

    @staticmethod
    def _verify_process(
        task: Task, result: TaskResult
    ) -> tuple[bool, str, list[str]]:
        app = str(
            task.parameters.get("app_name")
            or task.parameters.get("name")
            or task.parameters.get("app")
            or task.target
            or ""
        ).strip().lower()
        if not app:
            return bool(str(result.output or "").strip()), "App launch returned output.", []
        if psutil is not None:
            try:
                for proc in psutil.process_iter(["name"]):
                    pname = (proc.info.get("name") or "").lower()
                    if app in pname or pname.replace(".exe", "") in app:
                        return True, f"Verified running process: {pname}", [f"pid={proc.pid}"]
            except Exception:
                pass
        elif os.name == "nt":
            try:
                out = subprocess.check_output(
                    ["tasklist", "/NH"], text=True, timeout=3, errors="ignore"
                ).lower()
                if app in out:
                    return True, f"Verified process '{app}' in tasklist.", [app]
            except Exception:
                pass
        # If process check couldn't confirm by name (e.g., UWP/alias), rely on non-error output
        text = str(result.output or "").strip()
        if text and not _ERROR_TEXT_RE.search(text):
            return True, "App launch reported completion without errors.", []
        return False, f"Could not verify process for '{app}'.", []

    @staticmethod
    def _verify_code_change(
        task: Task, result: TaskResult
    ) -> tuple[bool, str, list[str]]:
        out = result.output
        if isinstance(out, dict):
            has_diff = bool(out.get("diff") or out.get("changed_files"))
            tests_ok = out.get("tests_passed")
            if tests_ok is False:
                return False, "Relevant tests failed after code change.", []
            if has_diff or tests_ok is True:
                return True, "Code change verified with diff/test evidence.", [
                    k for k in ("diff", "tests_passed") if out.get(k)
                ]
        text = str(out or "").strip()
        if not text:
            return False, "Code task produced empty output.", []
        if "failed" in text.lower() and "0 failed" not in text.lower():
            return False, "Code task output mentions failures.", []
        return True, "Code task completed with output.", [f"output_len={len(text)}"]

    @staticmethod
    def _verify_research(result: TaskResult) -> tuple[bool, str, list[str]]:
        text = str(result.output or "").strip()
        if len(text) < 20 or text.lower().startswith(("no results", "search failed")):
            return False, "Research output is empty or returned no results.", []
        urls = _URL_RE.findall(text)
        evidence = urls[:5] if urls else [f"chars={len(text)}"]
        return True, f"Research evidence present ({len(urls)} URLs).", evidence

    @staticmethod
    def _verify_screen_state(result: TaskResult) -> tuple[bool, str, list[str]]:
        out = result.output
        if isinstance(out, dict):
            if out.get("ok") is False or out.get("success") is False:
                return False, str(out.get("error") or "Screen state verification failed."), []
            return True, "Screen state structured verification passed.", [str(k) for k in ("source", "element_id", "status") if out.get(k)]
        text = str(out or "").strip()
        if not text:
            return False, "Screen action returned empty state.", []
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    status = str(parsed.get("status") or "").lower()
                    if status in {"failed", "unverified", "ask"}:
                        return False, str(parsed.get("message") or parsed.get("reason") or f"Screen status={status}"), []
                    return True, f"Screen state verified ({status or 'ok'}).", [status or "ok"]
            except json.JSONDecodeError:
                pass
        if _ERROR_TEXT_RE.search(text[:120]) and text.lower().startswith(("failed", "error", "could not", "unable")):
            return False, text[:140], []
        return True, "Screen state output verified.", [f"chars={len(text)}"]

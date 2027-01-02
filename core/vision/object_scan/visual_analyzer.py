"""Gemini multimodal analyzer for A.U.R.A. Vision Scan.

Uses A.U.R.A.'s existing core.gemini / model_router infrastructure and the
user's configured Gemini API key. Never embeds keys or hardcodes deprecated
model names. Supports injectable ``llm_caller`` for zero-quota automated tests.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable

import numpy as np

from core.vision.object_scan.component_recognizer import (
    build_safety_notes,
    ensure_component_function,
    get_educational_internal_structure,
)
from core.vision.object_scan.frame_processor import crop_region, prepare_for_ai
from core.vision.object_scan.models import (
    BoundingBox,
    DetectedComponent,
    InternalLayer,
    InternalStructureGuide,
    ScanAnalysisResult,
    validate_analysis_payload,
)
from core.vision.object_scan.privacy_manager import ScanPrivacyManager
from core.vision.object_scan.specification_reader import SpecificationReader

LOGGER = logging.getLogger(__name__)

_SCAN_PROMPT = """You are a precision engineering visor analyzing a live webcam frame.
Focus strictly on the PRIMARY FOREGROUND OBJECT being held up or presented to the camera (ignore background rooms, walls, doors, shelves, furniture, or the person unless no object is being presented).

Return ONLY valid JSON matching this exact schema (no markdown fences, no commentary):
{
  "object": {
    "name": "Short exact object name (e.g. 'TV Remote Control', 'PCB', 'DC Motor')",
    "category": "Electronics | Mechanical | Power | Appliance | General",
    "confidence": 0.0,
    "box_2d": [ymin, xmin, ymax, xmax],
    "visible_internals": false
  },
  "components": [
    {
      "name": "Visible component/part name",
      "category": "Component category",
      "box_2d": [ymin, xmin, ymax, xmax],
      "function": "Concise 1-sentence role",
      "markings": ["Exact printed text/part-number if readable"],
      "color_bands": ["Only for through-hole resistors when bands are clearly visible"],
      "specifications": {
        "resistance": {"value": "1 kΩ", "status": "decoded_from_component_marking", "evidence": "bands brown/black/red/gold"},
        "voltage": {"value": "25 V", "status": "verified_from_visible_label", "evidence": "printed 25V"}
      },
      "confidence": 0.0
    }
  ],
  "overall_description": "1 concise factual sentence describing ONLY the target object and its visible parts.",
  "safety_notes": []
}

Strict localization & accuracy rules:
- Use tight Gemini-native box_2d [ymin, xmin, ymax, xmax] integers from 0 to 1000 relative to the full image.
- Every component box_2d MUST sit tightly around that exact visible part INSIDE the target object — do NOT return boxes over empty background walls, doors, faces, or full-frame areas.
- Limit components to the 3–6 clearest, most distinct visible parts.
- Only include specifications you have real evidence for. Valid status values:
  "verified_from_visible_label", "decoded_from_component_marking",
  "identified_from_documentation", "estimated_from_visual_appearance", "unknown_not_verified".
- Never claim a camera measured live electrical properties or saw inside opaque enclosures."""

_DETAIL_PROMPT_TEMPLATE = """You are performing a focused engineering inspection of a cropped region containing: {target_name}.
Inspect all visible markings, colour bands, polarity indicators, part numbers, labels, and construction details.

Return ONLY valid JSON matching the same schema:
{{
  "object": {{
    "name": "Specific component or assembly name",
    "category": "Category",
    "confidence": 0.0,
    "location": {{"x": 0.05, "y": 0.05, "width": 0.9, "height": 0.9, "coord_space": "normalized"}},
    "visible_internals": false
  }},
  "components": [
    {{
      "name": "Specific visible sub-part or marking area",
      "category": "Category",
      "location": {{"x": 0.0, "y": 0.0, "width": 0.0, "height": 0.0, "coord_space": "normalized"}},
      "function": "Concise function explanation",
      "markings": ["Exact visible markings"],
      "color_bands": [],
      "specifications": {{
        "spec_name": {{"value": "...", "status": "verified_from_visible_label|decoded_from_component_marking|identified_from_documentation|estimated_from_visual_appearance|unknown_not_verified", "evidence": "..."}}
      }},
      "confidence": 0.0
    }}
  ],
  "overall_description": "Concise technical summary based strictly on visible evidence.",
  "safety_notes": []
}}

Never fabricate unreadable markings or electrical ratings. Mark uncertain values explicitly as unknown_not_verified or estimated_from_visual_appearance."""

_INTERNAL_PROMPT_TEMPLATE = """Provide an educational overview of the TYPICAL internal architecture of a "{object_name}".
This is illustrative only — explicitly NOT claiming to see inside the user's device.

Return ONLY valid JSON:
{{
  "summary": "1-2 sentences describing how this class of device is typically constructed internally.",
  "layers": [
    {{
      "name": "Layer or subsystem name",
      "role": "Concise functional role",
      "typical_components": ["part 1", "part 2"],
      "connections": ["feeds next stage"]
    }}
  ]
}}
Keep to 4-6 clear layers. Never include instructions to open hazardous powered equipment."""


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    txt = (raw_text or "").strip()
    if not txt:
        return None
    if "{" in txt and "}" in txt:
        txt = txt[txt.find("{") : txt.rfind("}") + 1]
    try:
        parsed = json.loads(txt)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _classify_error(exc: Exception) -> tuple[str, str]:
    msg = str(exc or "")
    low = msg.lower()
    name = type(exc).__name__.lower()
    if "invalidapikey" in name or "api key" in low or "401" in low or "unauthenticated" in low:
        return "auth", "Gemini API key is missing or rejected. Check your key in API Settings."
    if "429" in low or "resource_exhausted" in low or "quota" in low or "rate" in low:
        return "quota", "Gemini API quota or rate limit reached. Local tracking continues; retry shortly."
    if "timeout" in low or "deadline" in low or "504" in low:
        return "timeout", "Gemini analysis timed out. Showing local tracking until the next scan pass."
    if "connection" in low or "network" in low or "dns" in low:
        return "network", "Network unavailable for Gemini analysis. Local tracking remains active."
    return "error", "Gemini could not complete this visual scan pass. Retry shortly."


class VisualAnalyzer:
    """Coordinates RAM-only image prep, Gemini structured analysis, and spec enrichment."""

    def __init__(
        self,
        *,
        privacy: ScanPrivacyManager | None = None,
        spec_reader: SpecificationReader | None = None,
        llm_caller: Callable[[bytes, str, str, float], tuple[str, str]] | None = None,
        timeout_s: float = 20.0,
    ) -> None:
        self.privacy = privacy or ScanPrivacyManager()
        self.spec_reader = spec_reader or SpecificationReader()
        # Optional injectable caller: (jpeg_bytes, mime_type, prompt, timeout_s) -> (raw_text, model_name)
        self._llm_caller = llm_caller
        self.timeout_s = max(10.0, float(timeout_s))
        self._cooldown_until: float = 0.0

    @property
    def in_cooldown(self) -> bool:
        return time.monotonic() < self._cooldown_until

    @property
    def cooldown_remaining_s(self) -> float:
        return max(0.0, self._cooldown_until - time.monotonic())

    def _invoke_gemini(
        self,
        jpeg_bytes: bytes,
        mime_type: str,
        prompt: str,
        timeout_s: float,
    ) -> tuple[str, str]:
        if self._llm_caller is not None:
            return self._llm_caller(jpeg_bytes, mime_type, prompt, timeout_s)

        from google.genai import types as gtypes
        import core.gemini as gemini

        if not gemini.api_key():
            raise RuntimeError("InvalidApiKeyError: Gemini API key is not configured")

        contents = [
            gtypes.Part.from_bytes(data=jpeg_bytes, mime_type=mime_type),
            prompt,
        ]
        # Route through A.U.R.A.'s existing model_router / core.gemini ladder
        try:
            import model_router

            resp, metadata = model_router.router.generate(
                "qa",
                contents,
                timeout_ms=int(max(10_000, timeout_s * 1000)),
                legacy_tier=gemini.SMART,
            )
            raw_text = (getattr(resp, "text", None) or "").strip()
            model_name = str(metadata.get("model", "gemini")) if isinstance(metadata, dict) else "gemini"
            return raw_text, model_name
        except Exception:
            # Fall back to direct core.gemini.call with raise_errors=True so quota/auth propagate cleanly
            resp = gemini.call(
                contents,
                tier=gemini.SMART,
                timeout_ms=int(max(10_000, timeout_s * 1000)),
                raise_errors=True,
            )
            if resp is None:
                raise RuntimeError("Gemini returned no response.")
            return (getattr(resp, "text", None) or "").strip(), "gemini"

    def analyze_frame(
        self,
        bgr_frame: np.ndarray,
        *,
        crop_box: BoundingBox | None = None,
        target_name: str = "",
        is_detail_pass: bool = False,
        max_long_side: int = 896,
        jpeg_quality: int = 80,
    ) -> ScanAnalysisResult:
        """Analyze one camera frame (or cropped ROI) and return validated structured data."""
        if bgr_frame is None or bgr_frame.size == 0:
            return ScanAnalysisResult(ok=False, error="No camera frame available.", error_kind="error")

        if not self.privacy.is_cloud_vision_enabled():
            return ScanAnalysisResult(
                ok=False,
                error="Cloud Vision is disabled in settings. Enable it to run AI object identification.",
                error_kind="privacy",
            )

        if self.in_cooldown:
            rem = int(round(self.cooldown_remaining_s))
            return ScanAnalysisResult(
                ok=False,
                error=f"Rate-limit cooldown active ({rem}s remaining). Local tracking continues.",
                error_kind="quota",
            )

        h, w = int(bgr_frame.shape[0]), int(bgr_frame.shape[1])
        buf = None
        try:
            vision_img = prepare_for_ai(
                bgr_frame,
                crop_box=crop_box,
                max_long_side=max_long_side,
                jpeg_quality=jpeg_quality,
                source_label="vision_scan_detail" if is_detail_pass else "vision_scan_frame",
            )
            buf = self.privacy.wrap_frame(vision_img.data, mime_type=vision_img.mime_type)
            prompt = (
                _DETAIL_PROMPT_TEMPLATE.format(target_name=target_name or "selected object")
                if is_detail_pass
                else _SCAN_PROMPT
            )

            raw_text, model_name = self._invoke_gemini(
                buf.as_bytes(),
                buf.mime_type,
                prompt,
                self.timeout_s,
            )
            self.privacy.record_cloud_upload(buf.size_bytes)
        except Exception as exc:
            kind, user_msg = _classify_error(exc)
            if kind == "quota":
                self._cooldown_until = time.monotonic() + 30.0
            LOGGER.warning("VisionScan Gemini call failed (%s)", kind)
            return ScanAnalysisResult(
                ok=False,
                error=user_msg,
                error_kind=kind,
                frame_width=w,
                frame_height=h,
            )
        finally:
            self.privacy.release_frame(buf)

        parsed = _extract_json_object(raw_text)
        if parsed is None:
            return ScanAnalysisResult(
                ok=False,
                error="AI response could not be parsed as structured JSON.",
                error_kind="invalid_json",
                model=model_name,
                backend="gemini",
                frame_width=w,
                frame_height=h,
            )

        result = validate_analysis_payload(
            parsed,
            frame_w=vision_img.width or w,
            frame_h=vision_img.height or h,
            model=model_name,
            backend="gemini",
            image_hash=vision_img.sha256,
            is_detail_pass=is_detail_pass,
        )
        if not result.ok:
            return result

        # Remap component boxes back into full-frame coordinates if this was a cropped ROI pass
        if crop_box is not None:
            cb = crop_box.clamped()
            for comp in result.components:
                if comp.box is not None and comp.box.is_valid:
                    comp.box = BoundingBox(
                        x=cb.x + comp.box.x * cb.width,
                        y=cb.y + comp.box.y * cb.height,
                        width=comp.box.width * cb.width,
                        height=comp.box.height * cb.height,
                    ).clamped()
            if result.detected_object is not None:
                result.detected_object.box = cb

        # Deterministically enrich each component with colour-band decoding, OCR, & datasheets
        raw_comps = parsed.get("components") if isinstance(parsed.get("components"), list) else []
        for idx, comp in enumerate(result.components):
            ensure_component_function(comp)
            bands: list[str] | None = None
            if idx < len(raw_comps) and isinstance(raw_comps[idx], dict):
                rb = raw_comps[idx].get("color_bands")
                if isinstance(rb, list):
                    bands = [str(b).strip() for b in rb if str(b).strip()]
            roi = None
            if comp.box is not None and comp.box.is_valid:
                roi = crop_region(bgr_frame, comp.box, padding_ratio=0.10)
            self.spec_reader.enrich_component(
                comp,
                roi_bgr=roi,
                color_bands=bands,
                run_ocr=is_detail_pass,
            )

        if result.detected_object is not None:
            result.safety_notes = build_safety_notes(
                result.detected_object.name,
                result.detected_object.category,
                result.safety_notes,
            )
            result.detected_object.safety_notes = list(result.safety_notes)

        return result

    def build_internal_structure(
        self,
        object_name: str,
        *,
        allow_gemini: bool = True,
    ) -> InternalStructureGuide:
        """Return Mode B educational internal structure guide (clearly illustrative)."""
        template = get_educational_internal_structure(object_name)
        if template is not None:
            return template

        if allow_gemini and self.privacy.is_cloud_vision_enabled() and not self.in_cooldown:
            try:
                import core.gemini as gemini

                if self._llm_caller is not None:
                    raw_text, _ = self._llm_caller(
                        b"",
                        "text/plain",
                        _INTERNAL_PROMPT_TEMPLATE.format(object_name=object_name),
                        self.timeout_s,
                    )
                else:
                    raw_text = gemini.text(
                        _INTERNAL_PROMPT_TEMPLATE.format(object_name=object_name),
                        tier=gemini.FAST,
                        timeout_ms=15_000,
                    )
                parsed = _extract_json_object(raw_text)
                if parsed and isinstance(parsed.get("layers"), list):
                    layers: list[InternalLayer] = []
                    for i, item in enumerate(parsed["layers"][:8]):
                        if not isinstance(item, dict):
                            continue
                        lname = str(item.get("name", "")).strip()
                        lrole = str(item.get("role", "")).strip()
                        if not lname:
                            continue
                        tcomps = item.get("typical_components") or []
                        conns = item.get("connections") or []
                        layers.append(
                            InternalLayer(
                                name=lname[:80],
                                role=lrole[:200],
                                layer_index=i,
                                typical_components=[str(x)[:60] for x in tcomps[:6]] if isinstance(tcomps, list) else [],
                                connections=[str(x)[:60] for x in conns[:4]] if isinstance(conns, list) else [],
                            )
                        )
                    if layers:
                        return InternalStructureGuide(
                            object_name=object_name or "Scanned Object",
                            summary=str(parsed.get("summary", "Typical internal architecture overview."))[:300],
                            layers=layers,
                            source="gemini_educational",
                        )
            except Exception as exc:
                LOGGER.debug("Educational internal diagram generation failed: %s", type(exc).__name__)

        return InternalStructureGuide(
            object_name=object_name or "Scanned Object",
            summary=(
                "No verified internal template is available for this object class. "
                "The actual internal construction cannot be viewed through an opaque casing."
            ),
            layers=[
                InternalLayer("Outer Enclosure / Body", "Protects internal elements and provides structural form.", 0, [], []),
                InternalLayer("Power / Energy Subsystem", "Supplies or manages energy if powered.", 1, [], []),
                InternalLayer("Control / Functional Core", "Performs the primary mechanical or electronic task.", 2, [], []),
                InternalLayer("Interfaces & Connectors", "Links the device to the user or external systems.", 3, [], []),
            ],
            source="template",
        )

"""Universal AI-powered Level 1 + Level 2 engineering analyzer for ANY gadget.

Implements the quota-aware phased workflow:
- Phase B (Initial Analysis): fast exterior recognition & recommended viewpoints
- Phase C (Full Engineering Reconstruction): multi-view images + OCR markings +
  optional user dimensions -> validated declarative EngineeringAssembly JSON
  (exterior primitives, cutouts, dynamic internal components, connection graph,
  explicit OBSERVED/IDENTIFIED/INFERRED/UNKNOWN evidence classification)
- Phase E (Refinement / Q&A): context-aware answers grounded in the actual
  generated assembly and connection graph

Never uses a fixed device catalogue. Works on unfamiliar gadgets and custom builds.
Includes bounded exponential backoff retries, HTTP 429 cooldowns, and a clean
offline fallback builder so local CAD remains usable when Gemini is unavailable.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable

from core.vision.object_scan.connection_graph import ConnectionGraph
from core.vision.object_scan.engineering_schema import (
    ConnectionEdge,
    ConnectionType,
    DimensionEstimate,
    EngineeringAssembly,
    EngineeringComponent,
    EvidenceClass,
    GeometrySpec,
    SUPPORTED_PRIMITIVES,
    validate_engineering_assembly,
)
from core.vision.object_scan.multiview_scanner import MultiViewSession
from core.vision.object_scan.privacy_manager import ScanPrivacyManager

LOGGER = logging.getLogger(__name__)

_PRIMITIVES_LIST = ", ".join(sorted(SUPPORTED_PRIMITIVES))

_PHASE_C_PROMPT = """You are a senior electronics & mechanical reverse-engineering CAD architect.
Analyze the provided camera image(s) of an electronic gadget (familiar OR completely unfamiliar).
Reconstruct a universal LEVEL 1 (exterior) + LEVEL 2 (educational internal) declarative 3D CAD assembly.

{context_block}

Return ONLY valid JSON (no markdown fences, no commentary, NO Python/code fields):
{{
  "object": {{
    "object_id": "short_slug",
    "name": "Specific object name",
    "category": "Electronics | Audio | Peripheral | Power | Appliance | Prototype | Mechanism | Unknown",
    "description": "1-2 concise sentences describing what is visibly present and its likely role.",
    "exterior_dimensions": {{
      "length_mm": null,
      "width_mm": null,
      "height_mm": null,
      "aspect_ratio": [1.0, 0.4, 0.7],
      "source": "unknown",
      "evidence": "INFERRED",
      "confidence": 0.45
    }},
    "evidence": "OBSERVED",
    "confidence": 0.85
  }},
  "components": [
    {{
      "id": "shell_main",
      "name": "Outer Enclosure",
      "category": "Enclosure",
      "description": "Approximate exterior shell geometry.",
      "function": "Protects and houses internal components.",
      "parent_assembly_id": "root",
      "is_exterior": true,
      "evidence": "OBSERVED",
      "confidence": 0.9,
      "position_mm": [0, 0, 0],
      "rotation_deg": [0, 0, 0],
      "explode_offset_mm": [0, 45, 0],
      "geometry": {{
        "primitive": "hollow_box",
        "size_mm": [100, 30, 70],
        "wall_thickness_mm": 2.5,
        "fillet_radius_mm": 3.0,
        "cutouts": [
          {{"kind": "slot", "position_mm": [50, 0, 0], "size_mm": [8, 6, 14], "axis": "x"}}
        ]
      }},
      "specifications": {{}}
    }}
  ],
  "connections": [
    {{
      "id": "e1",
      "source_id": "battery_1",
      "target_id": "main_pcb",
      "conn_type": "POWER",
      "description": "Supplies regulated/raw DC power to the logic board.",
      "evidence": "INFERRED",
      "confidence": 0.7
    }}
  ],
  "recommended_views": ["Show rear/bottom label area if not yet visible"],
  "notes": ["Key modeling assumptions and uncertainties"]
}}

STRICT RULES:
1. Allowed geometry.primitive values ONLY: {primitives}
2. Dynamically choose the exact number and types of components appropriate for THIS gadget (typically 5–12 meaningful components: exterior shell with cutouts for visible ports/screens/buttons, main PCB, power source/battery, processing IC/MCU, actuators/drivers/sensors/speakers/motors/connectors, structural mounts). Do NOT invent fake precision.
3. Coordinate convention: origin [0,0,0] is center of object; +X=length, +Y=height/thickness, +Z=width (mm). Every internal component MUST fit spatially INSIDE the exterior shell! Give meaningful non-zero explode_offset_mm so exploded view clearly separates outer shell, PCB, power, and sub-assemblies.
4. Evidence classification (mandatory on EVERY component, spec, and connection):
   - "OBSERVED": directly visible in camera image
   - "IDENTIFIED": supported by readable marking/label/OCR/part number
   - "INFERRED": plausible hidden internal architecture (educational only)
   - "UNKNOWN": insufficient evidence
5. Allowed conn_type values: POWER, SIGNAL, DATA, PHYSICAL, MECHANICAL, THERMAL, FUNCTIONAL.
6. Every connection source_id and target_id MUST match an exact id in components.
7. Never invent mm dimensions when no scale reference or user measurement is provided (leave length_mm/width_mm/height_mm null and give aspect_ratio!). If user dimensions ARE given in context, use them verbatim with source="user_supplied".
8. Never emit executable code, verified PCB trace layouts, pinouts, or repair instructions for live powered hardware."""


def _extract_json(raw: str) -> dict[str, Any] | None:
    txt = (raw or "").strip()
    if not txt:
        return None
    if "{" in txt and "}" in txt:
        txt = txt[txt.find("{") : txt.rfind("}") + 1]
    try:
        parsed = json.loads(txt)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _is_quota_error(exc: Exception) -> bool:
    s = f"{type(exc).__name__} {exc}".lower()
    return any(k in s for k in ("429", "resource_exhausted", "quota", "rate"))


def _is_transient_error(exc: Exception) -> bool:
    s = f"{type(exc).__name__} {exc}".lower()
    return any(k in s for k in ("503", "504", "500", "timeout", "deadline", "temporar", "unavailable"))


def build_offline_fallback_assembly(
    object_name: str = "Unidentified Electronic Device",
    dims: DimensionEstimate | None = None,
    *,
    reason: str = "AI analysis unavailable — displaying generic local CAD envelope.",
) -> EngineeringAssembly:
    """Construct a valid, honest Level 1+2 offline assembly when Gemini is unavailable."""
    est = dims or DimensionEstimate()
    lx, hy, wz = est.resolved_mm()
    # Generic exterior hollow shell + inferred placeholder PCB + inferred power cell
    shell = EngineeringComponent(
        id="shell_exterior",
        name="Exterior Enclosure (Envelope)",
        category="Enclosure",
        description="Approximate bounding shell generated locally without cloud AI.",
        function="Protects internal assemblies.",
        geometry=GeometrySpec(primitive="hollow_box", size_mm=(lx, hy, wz), wall_thickness_mm=max(1.5, min(lx, hy, wz) * 0.06)),
        position_mm=(0.0, 0.0, 0.0),
        explode_offset_mm=(0.0, hy * 0.9, 0.0),
        evidence=EvidenceClass.UNKNOWN if not est.has_dimensions else est.evidence,
        confidence=0.35,
        is_exterior=True,
    )
    pcb = EngineeringComponent(
        id="main_pcb_inferred",
        name="Main Circuit Board (Placeholder)",
        category="PCB",
        description="Typical internal circuit board location (unverified offline placeholder).",
        function="Houses primary control and interface electronics.",
        parent_assembly_id="shell_exterior",
        geometry=GeometrySpec(primitive="pcb_board", size_mm=(lx * 0.72, max(1.6, hy * 0.08), wz * 0.68)),
        position_mm=(0.0, -hy * 0.10, 0.0),
        explode_offset_mm=(0.0, 0.0, 0.0),
        evidence=EvidenceClass.INFERRED,
        confidence=0.25,
    )
    pwr = EngineeringComponent(
        id="power_block_inferred",
        name="Power Subsystem (Unknown)",
        category="Power",
        description="Unverified power input or battery bay placeholder.",
        function="Supplies operating DC power if device is active.",
        parent_assembly_id="shell_exterior",
        geometry=GeometrySpec(primitive="battery_pouch", size_mm=(lx * 0.36, max(4.0, hy * 0.25), wz * 0.42)),
        position_mm=(-lx * 0.18, hy * 0.12, 0.0),
        explode_offset_mm=(-lx * 0.45, 0.0, 0.0),
        evidence=EvidenceClass.UNKNOWN,
        confidence=0.20,
    )
    edges = [
        ConnectionEdge(
            id="e_pwr_pcb",
            source_id="power_block_inferred",
            target_id="main_pcb_inferred",
            conn_type=ConnectionType.POWER,
            description="Illustrative power link (unverified offline fallback).",
            evidence=EvidenceClass.INFERRED,
            confidence=0.20,
        )
    ]
    return EngineeringAssembly(
        object_id="local_cad_envelope",
        name=object_name or "Scanned Object",
        category="General Electronics",
        description=reason,
        exterior_dimensions=est,
        evidence=EvidenceClass.UNKNOWN,
        confidence=0.25,
        components=[shell, pcb, pwr],
        connections=edges,
        hierarchy={"root": ["shell_exterior"], "shell_exterior": ["main_pcb_inferred", "power_block_inferred"]},
        notes=[reason],
        safety_notes=["Educational placeholder only — reconnect Gemini API for full multi-view CAD analysis."],
        model_used="offline-fallback",
    )


class UniversalEngineeringAnalyzer:
    """Phased Gemini analyzer producing validated EngineeringAssembly models."""

    def __init__(
        self,
        *,
        privacy: ScanPrivacyManager | None = None,
        llm_caller: Callable[[list[tuple[bytes, str]], str, float], tuple[str, str]] | None = None,
        timeout_s: float = 28.0,
        max_retries: int = 2,
    ) -> None:
        self.privacy = privacy or ScanPrivacyManager()
        # Injectable caller: (images[(bytes, mime)], prompt, timeout_s) -> (raw_text, model_name)
        self._llm_caller = llm_caller
        self.timeout_s = max(12.0, float(timeout_s))
        self.max_retries = max(0, min(3, int(max_retries)))
        self._cooldown_until = 0.0
        self._session_cache: dict[str, EngineeringAssembly] = {}

    @property
    def in_cooldown(self) -> bool:
        return time.monotonic() < self._cooldown_until

    @property
    def cooldown_remaining_s(self) -> float:
        return max(0.0, self._cooldown_until - time.monotonic())

    def clear_cache(self) -> None:
        self._session_cache.clear()

    def _call_with_backoff(
        self,
        images: list[tuple[bytes, str]],
        prompt: str,
    ) -> tuple[str, str]:
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                if self._llm_caller is not None:
                    return self._llm_caller(images, prompt, self.timeout_s)

                from google.genai import types as gtypes
                import core.gemini as gemini

                if not gemini.api_key():
                    raise RuntimeError("InvalidApiKeyError: no Gemini API key configured.")
                contents: list[Any] = [
                    gtypes.Part.from_bytes(data=data, mime_type=mime) for data, mime in images
                ]
                contents.append(prompt)
                try:
                    import model_router
                    resp, meta = model_router.router.generate(
                        "qa",
                        contents,
                        timeout_ms=int(max(12_000, self.timeout_s * 1000)),
                        legacy_tier=gemini.SMART,
                    )
                    model_name = str(meta.get("model", "gemini")) if isinstance(meta, dict) else "gemini"
                    return (getattr(resp, "text", None) or "").strip(), model_name
                except Exception:
                    resp = gemini.call(
                        contents,
                        tier=gemini.SMART,
                        timeout_ms=int(max(12_000, self.timeout_s * 1000)),
                        raise_errors=True,
                    )
                    if resp is None:
                        raise RuntimeError("Empty Gemini response.")
                    return (getattr(resp, "text", None) or "").strip(), "gemini"
            except Exception as exc:
                last_exc = exc
                if _is_quota_error(exc):
                    self._cooldown_until = time.monotonic() + 30.0
                    raise
                if not _is_transient_error(exc) or attempt >= self.max_retries:
                    raise
                time.sleep(min(2.0, 0.5 * (2 ** attempt)))
        raise RuntimeError(f"Engineering analysis failed: {type(last_exc).__name__ if last_exc else 'unknown'}")

    def reconstruct_from_views(
        self,
        multiview: MultiViewSession,
        *,
        object_hint: str = "",
        extra_images: list[tuple[bytes, str]] | None = None,
        extra_ocr: str = "",
        use_cache: bool = True,
    ) -> tuple[EngineeringAssembly, list[str], bool]:
        """Run Phase C universal reconstruction.

        Returns ``(assembly, warnings, used_ai)``. Always returns a valid
        EngineeringAssembly (falling back cleanly offline if Gemini is unavailable).
        """
        views = multiview.select_informative_views(max_views=3)
        dims = multiview.estimate_dimensions()
        images: list[tuple[bytes, str]] = [(v.jpeg_bytes(), "image/jpeg") for v in views]
        if extra_images:
            images.extend(extra_images[:2])

        if not images:
            return build_offline_fallback_assembly(object_hint, dims, reason="No camera views captured yet."), ["no_views"], False

        ocr_combined = (multiview.combined_ocr_text() + "\n" + str(extra_ocr or "")).strip()
        cache_key = "|".join([object_hint.lower(), dims.label(), *(v.frame_hash for v in views)])
        if use_cache and cache_key in self._session_cache:
            return self._session_cache[cache_key], ["cached"], True

        if not self.privacy.is_cloud_vision_enabled():
            return (
                build_offline_fallback_assembly(object_hint, dims, reason="Cloud Vision disabled — local CAD envelope shown."),
                ["cloud_disabled"],
                False,
            )

        if self.in_cooldown:
            rem = int(round(self.cooldown_remaining_s))
            return (
                build_offline_fallback_assembly(object_hint, dims, reason=f"Gemini rate-limit cooldown ({rem}s) — local CAD envelope shown."),
                ["quota_cooldown"],
                False,
            )

        ctx_lines = [f"Captured viewpoints: {len(views)} ({', '.join(v.angle.value for v in views) or 'SINGLE'})."]
        if object_hint:
            ctx_lines.append(f"Initial exterior hint: {object_hint}")
        if dims.has_dimensions:
            ctx_lines.append(f"User-supplied dimensions (use verbatim): {dims.length_mm} x {dims.width_mm} x {dims.height_mm} mm (source='user_supplied').")
        else:
            ctx_lines.append(f"Estimated exterior aspect ratio from OpenCV contours (L:H:W): {dims.aspect_ratio}. No exact mm scale available.")
        if ocr_combined:
            ctx_lines.append(f"Readable OCR text markings:\n{ocr_combined[:1000]}")

        prompt = _PHASE_C_PROMPT.format(
            context_block="\n".join(ctx_lines),
            primitives=_PRIMITIVES_LIST,
        )

        try:
            raw_text, model_name = self._call_with_backoff(images, prompt)
            for data, _m in images:
                self.privacy.record_cloud_upload(len(data))
        except Exception as exc:
            kind = "quota" if _is_quota_error(exc) else "unavailable"
            msg = (
                "Gemini API quota reached — showing local CAD envelope until quota resets."
                if kind == "quota"
                else f"Gemini unavailable ({type(exc).__name__}) — showing local CAD envelope."
            )
            LOGGER.warning("UniversalEngineeringAnalyzer failed (%s)", kind)
            return build_offline_fallback_assembly(object_hint, dims, reason=msg), [kind], False

        parsed = _extract_json(raw_text)
        asm, warnings = validate_engineering_assembly(parsed, view_count=len(views), model_used=model_name)
        if asm is None or not asm.components:
            return (
                build_offline_fallback_assembly(object_hint, dims, reason="Model response did not match valid CAD schema."),
                warnings or ["invalid_schema"],
                False,
            )

        # Preserve explicit user-supplied measurements over anything the model echoed
        if dims.source == "user_supplied":
            asm.exterior_dimensions = dims

        self._session_cache[cache_key] = asm
        return asm, warnings, True

    def answer_assembly_question(
        self,
        question: str,
        assembly: EngineeringAssembly,
        graph: ConnectionGraph,
        *,
        selected_component_id: str = "",
    ) -> str:
        """Phase E contextual explanation strictly grounded in the generated assembly."""
        q = str(question or "").strip()
        ql = q.lower()

        # Fast deterministic answers (ZERO Gemini quota!) for graph queries
        if any(k in ql for k in ("power flow", "power path", "how is it powered")):
            return graph.summarize_power_flow()
        if any(k in ql for k in ("which", "what")) and "inferred" in ql:
            inf = graph.inferred_components()
            if not inf:
                return "No components are currently classified as INFERRED."
            return "Inferred (illustrative, not physically confirmed) components:\n" + "\n".join(
                f"- {c.name} ({c.category}, {int(round(c.confidence * 100))}%)" for c in inf
            )
        if "unknown" in ql:
            unk = graph.unknown_components()
            if not unk:
                return "No components are classified as UNKNOWN, though inferred internals remain unverified."
            return "Unknown / unverified components:\n" + "\n".join(f"- {c.name}: {c.description or 'insufficient evidence'}" for c in unk)
        if "connected to" in ql and selected_component_id:
            nbrs = graph.neighbors(selected_component_id)
            comp = graph.node(selected_component_id)
            cname = comp.name if comp else selected_component_id
            if not nbrs:
                return f"{cname} has no modeled connections in the current graph."
            return f"Connections for {cname}:\n" + "\n".join(
                f"- {n.name} ({e.conn_type.value}, {e.evidence.value}): {e.description}" for e, n in nbrs
            )
        if selected_component_id and any(k in ql for k in ("explain this", "what does this", "purpose", "how does this")):
            return graph.explain_component(selected_component_id)

        # General overview answer built strictly from actual assembly nodes
        obs_cnt = len(graph.observed_components())
        inf_cnt = len(graph.inferred_components())
        return (
            f"{assembly.name} ({assembly.category}): {assembly.description}\n"
            f"Assembly contains {len(assembly.components)} components "
            f"({obs_cnt} observed/identified, {inf_cnt} inferred) and {len(assembly.connections)} connections.\n"
            + graph.summarize_power_flow()
        )

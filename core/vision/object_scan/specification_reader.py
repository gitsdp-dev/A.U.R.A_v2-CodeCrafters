"""Electrical specification parser combining OCR, markings, colour bands, and datasheets.

Strict verification hierarchy (never overwrites stronger evidence with weaker):
  VERIFIED_FROM_LABEL (4) > DECODED_FROM_MARKING (3) > IDENTIFIED_FROM_DOCS (2)
  > ESTIMATED_FROM_APPEARANCE (1) > UNKNOWN (0)
"""

from __future__ import annotations

import re

import numpy as np

from core.vision.object_scan.datasheet_lookup import lookup_part
from core.vision.object_scan.models import (
    DetectedComponent,
    SpecificationEntry,
    VerificationStatus,
)
from core.vision.object_scan.ocr_engine import LocalOcrEngine
from core.vision.object_scan.resistor_decoder import (
    decode_color_bands,
    decode_smd_code,
    detect_and_decode_from_roi,
)

# Deterministic regexes for clearly printed electrical labels/nameplates
_RE_CAPACITANCE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*(uF|µF|μF|mF|nF|pF)\b",
    re.IGNORECASE,
)
_RE_VOLTAGE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*(kV|mV|V)(?:\s*(DC|AC|VDC|VAC))?\b",
    re.IGNORECASE,
)
_RE_CURRENT = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*(mAh|Ah|mA|A)\b",
    re.IGNORECASE,
)
_RE_RESISTANCE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*(Ω|ohm|ohms|kΩ|kohm|kohms|MΩ|Mohm|Mohms)\b",
    re.IGNORECASE,
)
_RE_POWER = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*(kW|mW|W)\b",
    re.IGNORECASE,
)
_RE_RPM = re.compile(
    r"\b(\d{2,6})\s*(RPM|r/min)\b",
    re.IGNORECASE,
)
_RE_CHEMISTRY = re.compile(
    r"\b(Li-?ion|LiPo|Li-?Po|LiFePO4|NiMH|Ni-?Cd|Alkaline|Lead[\s-]?Acid|AGM)\b",
    re.IGNORECASE,
)
_RE_TOLERANCE = re.compile(
    r"(±|\+/-)\s*(\d+(?:\.\d+)?)\s*%",
)
_RE_POLARITY = re.compile(r"(?:polarity\s*[:=]?\s*|marking\s*[:=]?\s*)([+\-]{1,2})", re.IGNORECASE)
_RE_PART_TOKEN = re.compile(r"\b([A-Z]{1,5}\d{2,5}[A-Z0-9.\-]{0,5}|\dN\d{4}[A-Z0-9.\-]{0,2})\b")

# 3-digit EIA capacitor code (e.g. "104" = 10 * 10^4 pF = 100 nF)
_RE_CAP_CODE_3 = re.compile(r"^\s*(\d{2})(\d)(?:[A-Z])?\s*$")


def decode_capacitor_code(code: str) -> SpecificationEntry | None:
    """Decode a 3-digit EIA capacitor code (pF-based, e.g. 104 -> 100 nF)."""
    m = _RE_CAP_CODE_3.match(str(code or ""))
    if not m:
        return None
    sig = int(m.group(1))
    exp = int(m.group(2))
    if exp > 6 or sig < 10:
        return None
    pf = sig * (10.0 ** exp)
    if pf >= 1_000_000.0:
        val = f"{pf / 1_000_000.0:g} µF"
    elif pf >= 1_000.0:
        val = f"{pf / 1_000.0:g} nF"
    else:
        val = f"{pf:g} pF"
    return SpecificationEntry(
        name="capacitance",
        value=val,
        status=VerificationStatus.DECODED_FROM_MARKING,
        evidence=f"3-digit EIA code '{code.strip()}'",
        confidence=0.88,
    )


def merge_spec(
    target: dict[str, SpecificationEntry],
    entry: SpecificationEntry,
) -> None:
    """Merge *entry* into *target*, preserving stronger verification status."""
    existing = target.get(entry.name)
    if existing is None:
        target[entry.name] = entry
        return
    if entry.status.rank > existing.status.rank:
        target[entry.name] = entry
    elif entry.status.rank == existing.status.rank and entry.confidence > existing.confidence:
        target[entry.name] = entry


def parse_specs_from_marking_text(
    text: str,
    *,
    component_hint: str = "",
) -> dict[str, SpecificationEntry]:
    """Extract deterministic electrical specifications from readable text/markings."""
    raw = str(text or "").strip()
    if not raw:
        return {}

    specs: dict[str, SpecificationEntry] = {}
    hint = str(component_hint or "").lower()

    m_cap = _RE_CAPACITANCE.search(raw)
    if m_cap:
        num, unit = m_cap.groups()
        norm_unit = unit.replace("uF", "µF").replace("uf", "µF").replace("μF", "µF")
        merge_spec(
            specs,
            SpecificationEntry(
                name="capacitance",
                value=f"{num} {norm_unit}",
                status=VerificationStatus.VERIFIED_FROM_LABEL,
                evidence=f"Visible marking: '{m_cap.group(0).strip()}'",
                confidence=0.95,
            ),
        )
    elif "capacitor" in hint or "cap" in hint:
        cap_decoded = decode_capacitor_code(raw)
        if cap_decoded is not None:
            merge_spec(specs, cap_decoded)

    m_res = _RE_RESISTANCE.search(raw)
    if m_res:
        num, unit = m_res.groups()
        ul = unit.lower()
        norm_unit = "MΩ" if ul.startswith("m") else ("kΩ" if ul.startswith("k") else "Ω")
        merge_spec(
            specs,
            SpecificationEntry(
                name="resistance",
                value=f"{num} {norm_unit}",
                status=VerificationStatus.VERIFIED_FROM_LABEL,
                evidence=f"Visible marking: '{m_res.group(0).strip()}'",
                confidence=0.95,
            ),
        )
    elif "resistor" in hint:
        for tok in raw.split():
            smd = decode_smd_code(tok)
            if smd is not None:
                for entry in smd.to_specification_entries().values():
                    merge_spec(specs, entry)
                break

    m_volt = _RE_VOLTAGE.search(raw)
    if m_volt:
        num, unit, cur_type = m_volt.groups()
        suffix = f" {cur_type.upper()}" if cur_type else ""
        merge_spec(
            specs,
            SpecificationEntry(
                name="voltage",
                value=f"{num} {unit}{suffix}",
                status=VerificationStatus.VERIFIED_FROM_LABEL,
                evidence=f"Visible marking: '{m_volt.group(0).strip()}'",
                confidence=0.95,
            ),
        )

    m_curr = _RE_CURRENT.search(raw)
    if m_curr:
        num, unit = m_curr.groups()
        key = "capacity" if unit.lower() in {"mah", "ah"} else "current"
        merge_spec(
            specs,
            SpecificationEntry(
                name=key,
                value=f"{num} {unit}",
                status=VerificationStatus.VERIFIED_FROM_LABEL,
                evidence=f"Visible marking: '{m_curr.group(0).strip()}'",
                confidence=0.94,
            ),
        )

    m_pow = _RE_POWER.search(raw)
    if m_pow:
        num, unit = m_pow.groups()
        merge_spec(
            specs,
            SpecificationEntry(
                name="power",
                value=f"{num} {unit}",
                status=VerificationStatus.VERIFIED_FROM_LABEL,
                evidence=f"Visible marking: '{m_pow.group(0).strip()}'",
                confidence=0.94,
            ),
        )

    m_rpm = _RE_RPM.search(raw)
    if m_rpm:
        merge_spec(
            specs,
            SpecificationEntry(
                name="rpm",
                value=f"{m_rpm.group(1)} RPM",
                status=VerificationStatus.VERIFIED_FROM_LABEL,
                evidence=f"Visible nameplate: '{m_rpm.group(0).strip()}'",
                confidence=0.94,
            ),
        )

    m_chem = _RE_CHEMISTRY.search(raw)
    if m_chem:
        merge_spec(
            specs,
            SpecificationEntry(
                name="chemistry",
                value=m_chem.group(1),
                status=VerificationStatus.VERIFIED_FROM_LABEL,
                evidence=f"Visible label: '{m_chem.group(1)}'",
                confidence=0.95,
            ),
        )

    m_tol = _RE_TOLERANCE.search(raw)
    if m_tol:
        merge_spec(
            specs,
            SpecificationEntry(
                name="tolerance",
                value=f"±{m_tol.group(2)}%",
                status=VerificationStatus.VERIFIED_FROM_LABEL,
                evidence=f"Visible marking: '{m_tol.group(0).strip()}'",
                confidence=0.94,
            ),
        )

    m_pol = _RE_POLARITY.search(raw)
    if m_pol:
        merge_spec(
            specs,
            SpecificationEntry(
                name="polarity",
                value=m_pol.group(1),
                status=VerificationStatus.VERIFIED_FROM_LABEL,
                evidence="Polarity marking visible",
                confidence=0.9,
            ),
        )

    # Check exact/normalized part numbers against offline datasheet table
    for tok in _RE_PART_TOKEN.findall(raw.upper()):
        found = lookup_part(tok)
        if found is not None:
            canon, ds_specs = found
            merge_spec(
                specs,
                SpecificationEntry(
                    name="part_number",
                    value=canon,
                    status=VerificationStatus.VERIFIED_FROM_LABEL,
                    evidence=f"Matched marking '{tok}'",
                    confidence=0.9,
                ),
            )
            for entry in ds_specs.values():
                merge_spec(specs, entry)
            break

    return specs


class SpecificationReader:
    """Enriches identified components using OCR, colour-band decoding, and datasheets."""

    def __init__(self, ocr_engine: LocalOcrEngine | None = None) -> None:
        self.ocr = ocr_engine or LocalOcrEngine()

    def enrich_component(
        self,
        component: DetectedComponent,
        *,
        roi_bgr: np.ndarray | None = None,
        color_bands: list[str] | None = None,
        run_ocr: bool = False,
    ) -> DetectedComponent:
        """Merge deterministic specification evidence onto *component*."""
        merged = dict(component.specifications)
        cname_low = component.name.lower()
        used_local = False

        # 1. Explicit colour bands (e.g. reported visually by Gemini) decoded deterministically
        if color_bands:
            decoded = decode_color_bands(color_bands)
            if decoded is not None:
                for entry in decoded.to_specification_entries().values():
                    merge_spec(merged, entry)
                used_local = True

        # 2. Parse existing markings text deterministically
        for mark in component.markings:
            parsed = parse_specs_from_marking_text(mark, component_hint=cname_low)
            for entry in parsed.values():
                merge_spec(merged, entry)
                used_local = True

        # 3. Also check if part number appears directly in component name
        parsed_name = parse_specs_from_marking_text(component.name, component_hint=cname_low)
        for entry in parsed_name.values():
            if entry.status.rank >= VerificationStatus.IDENTIFIED_FROM_DOCS.rank:
                merge_spec(merged, entry)
                used_local = True

        # 4. Optional local OCR on cropped ROI when available and requested
        if run_ocr and roi_bgr is not None and roi_bgr.size > 0 and self.ocr.available:
            ocr_res = self.ocr.read_text(roi_bgr)
            if ocr_res.ok and ocr_res.text:
                if ocr_res.text not in component.markings:
                    component.markings = list(component.markings) + [
                        ln for ln in ocr_res.lines[:3] if ln not in component.markings
                    ]
                parsed_ocr = parse_specs_from_marking_text(ocr_res.text, component_hint=cname_low)
                for entry in parsed_ocr.values():
                    merge_spec(merged, entry)
                    used_local = True

        # 5. For resistors without decoded resistance, attempt conservative ROI band detection
        if (
            "resistor" in cname_low
            and "resistance" not in merged
            and roi_bgr is not None
            and roi_bgr.size > 0
        ):
            auto_res = detect_and_decode_from_roi(roi_bgr)
            if auto_res is not None:
                for entry in auto_res.to_specification_entries().values():
                    merge_spec(merged, entry)
                used_local = True

        # Safety honesty: never imply operating voltage of a resistor from appearance
        if "resistor" in cname_low and "voltage" in merged:
            if merged["voltage"].status == VerificationStatus.ESTIMATED_FROM_APPEARANCE:
                merged["voltage"] = SpecificationEntry(
                    name="voltage",
                    value="Not determinable from visual appearance",
                    status=VerificationStatus.UNKNOWN,
                    evidence="Operating voltage cannot be measured by camera",
                    confidence=0.0,
                )

        component.specifications = merged
        if used_local and component.source == "ai":
            component.source = "hybrid"
        return component

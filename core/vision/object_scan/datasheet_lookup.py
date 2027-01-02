"""Offline datasheet reference lookup for common electronic part numbers.

Matches ONLY exact/normalized part numbers and always marks returned entries as
VerificationStatus.IDENTIFIED_FROM_DOCS. Never fabricates unknown part specs.
"""

from __future__ import annotations

import re

from core.vision.object_scan.models import SpecificationEntry, VerificationStatus

# Compact curated lookup of standard published specifications for widely used parts.
# Values represent typical manufacturer datasheet ratings, not live measurements.
_PARTS_DB: dict[str, dict[str, str]] = {
    # Linear & switching voltage regulators
    "LM7805": {
        "component_type": "Positive linear voltage regulator",
        "output_voltage": "5 V DC",
        "input_voltage": "7–35 V DC (typical)",
        "max_current": "1 A (with heatsink)",
    },
    "LM7809": {
        "component_type": "Positive linear voltage regulator",
        "output_voltage": "9 V DC",
        "input_voltage": "11.5–35 V DC (typical)",
        "max_current": "1 A (with heatsink)",
    },
    "LM7812": {
        "component_type": "Positive linear voltage regulator",
        "output_voltage": "12 V DC",
        "input_voltage": "14.5–35 V DC (typical)",
        "max_current": "1 A (with heatsink)",
    },
    "LM7905": {
        "component_type": "Negative linear voltage regulator",
        "output_voltage": "-5 V DC",
        "max_current": "1 A (with heatsink)",
    },
    "LM7912": {
        "component_type": "Negative linear voltage regulator",
        "output_voltage": "-12 V DC",
        "max_current": "1 A (with heatsink)",
    },
    "LM317": {
        "component_type": "Adjustable positive linear voltage regulator",
        "output_voltage": "1.25–37 V DC (adjustable)",
        "max_current": "1.5 A (with heatsink)",
    },
    "AMS1117-3.3": {
        "component_type": "Low-dropout linear voltage regulator (LDO)",
        "output_voltage": "3.3 V DC",
        "input_voltage": "Up to 15 V DC (max)",
        "max_current": "0.8–1 A (typical)",
    },
    "AMS1117-5.0": {
        "component_type": "Low-dropout linear voltage regulator (LDO)",
        "output_voltage": "5.0 V DC",
        "input_voltage": "Up to 15 V DC (max)",
        "max_current": "0.8–1 A (typical)",
    },
    "LD1117V33": {
        "component_type": "Low-dropout linear voltage regulator (LDO)",
        "output_voltage": "3.3 V DC",
        "input_voltage": "Up to 15 V DC",
        "max_current": "0.8 A",
    },
    "LM2596": {
        "component_type": "Step-down (buck) switching voltage regulator",
        "input_voltage": "4.5–40 V DC",
        "max_current": "3 A",
    },
    # Diodes
    "1N4001": {
        "component_type": "Rectifier diode",
        "reverse_voltage": "50 V max",
        "max_current": "1 A average",
    },
    "1N4004": {
        "component_type": "Rectifier diode",
        "reverse_voltage": "400 V max",
        "max_current": "1 A average",
    },
    "1N4007": {
        "component_type": "Rectifier diode",
        "reverse_voltage": "1000 V max",
        "max_current": "1 A average",
    },
    "1N4148": {
        "component_type": "Fast switching signal diode",
        "reverse_voltage": "100 V max",
        "max_current": "200–300 mA",
    },
    "1N5819": {
        "component_type": "Schottky barrier diode",
        "reverse_voltage": "40 V max",
        "max_current": "1 A average",
    },
    "1N5822": {
        "component_type": "Schottky barrier diode",
        "reverse_voltage": "40 V max",
        "max_current": "3 A average",
    },
    "SS14": {
        "component_type": "SMD Schottky barrier diode",
        "reverse_voltage": "40 V max",
        "max_current": "1 A",
    },
    # Transistors & MOSFETs
    "2N2222": {
        "component_type": "NPN bipolar junction transistor (BJT)",
        "voltage_rating": "30–40 V VCEO",
        "max_current": "0.6–0.8 A IC",
    },
    "2N3904": {
        "component_type": "NPN bipolar junction transistor (BJT)",
        "voltage_rating": "40 V VCEO",
        "max_current": "200 mA IC",
    },
    "2N3906": {
        "component_type": "PNP bipolar junction transistor (BJT)",
        "voltage_rating": "40 V VCEO",
        "max_current": "200 mA IC",
    },
    "BC547": {
        "component_type": "NPN general-purpose BJT",
        "voltage_rating": "45 V VCEO",
        "max_current": "100 mA IC",
    },
    "BC557": {
        "component_type": "PNP general-purpose BJT",
        "voltage_rating": "45 V VCEO",
        "max_current": "100 mA IC",
    },
    "TIP120": {
        "component_type": "NPN Darlington power transistor",
        "voltage_rating": "60 V VCEO",
        "max_current": "5 A continuous",
    },
    "IRF540N": {
        "component_type": "N-channel power MOSFET",
        "voltage_rating": "100 V VDSS",
        "max_current": "33 A ID (package/thermal limited)",
    },
    "IRFZ44N": {
        "component_type": "N-channel power MOSFET",
        "voltage_rating": "55 V VDSS",
        "max_current": "49 A ID (package/thermal limited)",
    },
    "IRLZ44N": {
        "component_type": "Logic-level N-channel power MOSFET",
        "voltage_rating": "55 V VDSS",
        "max_current": "47 A ID (package/thermal limited)",
    },
    "2N7000": {
        "component_type": "Small-signal N-channel MOSFET",
        "voltage_rating": "60 V VDSS",
        "max_current": "200 mA ID",
    },
    # Common ICs
    "NE555": {
        "component_type": "Timer IC (oscillator/pulse generator)",
        "supply_voltage": "4.5–16 V DC",
        "max_current": "200 mA output",
    },
    "LM358": {
        "component_type": "Dual operational amplifier",
        "supply_voltage": "3–32 V DC (single supply)",
    },
    "LM324": {
        "component_type": "Quad operational amplifier",
        "supply_voltage": "3–32 V DC (single supply)",
    },
    "LM393": {
        "component_type": "Dual voltage comparator",
        "supply_voltage": "2–36 V DC",
    },
    "LM741": {
        "component_type": "General-purpose operational amplifier",
        "supply_voltage": "±10–±22 V DC (typical)",
    },
    "L293D": {
        "component_type": "Quadruple half-H motor driver IC",
        "supply_voltage": "4.5–36 V motor supply",
        "max_current": "600 mA per channel",
    },
    "L298N": {
        "component_type": "Dual full-bridge motor driver IC",
        "supply_voltage": "Up to 46 V DC",
        "max_current": "2 A per channel (max)",
    },
    "ULN2003": {
        "component_type": "7-channel Darlington transistor array",
        "voltage_rating": "50 V output",
        "max_current": "500 mA per channel",
    },
    "ATMEGA328P": {
        "component_type": "8-bit AVR microcontroller",
        "supply_voltage": "1.8–5.5 V DC",
    },
    "CH340G": {
        "component_type": "USB-to-serial UART bridge IC",
        "supply_voltage": "3.3 V or 5 V DC",
    },
    "ESP32": {
        "component_type": "Wi-Fi & Bluetooth microcontroller SoC",
        "supply_voltage": "3.0–3.6 V DC (3.3 V nominal)",
    },
    "ESP8266": {
        "component_type": "Wi-Fi microcontroller SoC",
        "supply_voltage": "3.0–3.6 V DC (3.3 V nominal)",
    },
}

_PART_NORMALIZE_RE = re.compile(r"[^A-Z0-9.\-]+")


def _normalize_part(part: str) -> str:
    return _PART_NORMALIZE_RE.sub("", str(part or "").strip().upper())


def lookup_part(marking: str) -> tuple[str, dict[str, SpecificationEntry]] | None:
    """Look up a normalized marking string in the offline datasheet table.

    Returns ``(canonical_part_number, specs_dict)`` or None when unknown.
    """
    norm = _normalize_part(marking)
    if not norm or len(norm) < 4:
        return None

    # Exact match first
    matched_key = norm if norm in _PARTS_DB else ""
    if not matched_key:
        # Handle common suffix variants like "LM7805CT", "1N4007-T", "NE555P"
        for key in sorted(_PARTS_DB.keys(), key=len, reverse=True):
            if norm.startswith(key) and len(norm) <= len(key) + 3:
                matched_key = key
                break
    if not matched_key:
        return None

    info = _PARTS_DB[matched_key]
    entries: dict[str, SpecificationEntry] = {}
    for spec_name, spec_val in info.items():
        if spec_name == "component_type":
            continue
        entries[spec_name] = SpecificationEntry(
            name=spec_name,
            value=spec_val,
            status=VerificationStatus.IDENTIFIED_FROM_DOCS,
            evidence=f"Standard datasheet rating for {matched_key} (marking: {marking.strip()})",
            confidence=0.9,
        )
    return matched_key, entries


def list_supported_parts() -> list[str]:
    return sorted(_PARTS_DB.keys())

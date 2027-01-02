"""Comprehensive tests for Universal Level 1 + Level 2 Engineering CAD Engine.

Tests unfamiliar gadgets (no product templates!), multi-view scanning, ORB
metrics, user-supplied vs unknown dimensions, strict schema validation,
forbidden code stripping, hierarchy cycle breaking, dangling edge removal,
ConnectionGraph power-flow tracing, OpenCascade/build123d STEP + STL + GLB +
JSON exports & reload round-trip, mocked Gemini Phase C reconstruction, 429
quota fallback, offline CAD fallback, semantic voice intent classification, and
3D connection-edge rendering. Zero live Gemini quota spent.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import numpy as np
import pytest

from core.vision.object_scan import (
    ConnectionGraph,
    ConnectionType,
    EngineeringAssembly,
    EvidenceClass,
    MultiViewSession,
    ScanPrivacyManager,
    UniversalEngineeringAnalyzer,
    ViewAngle,
    build_offline_fallback_assembly,
    build_universal_cad_model,
    export_cad_package,
    load_engineering_assembly_dict,
    match_vision_scan_intent,
    style_for_edge,
    validate_engineering_assembly,
)


def _unfamiliar_gadget_payload() -> dict:
    """A completely novel custom device NOT in any template list: ultrasonic soil probe."""
    return {
        "code": "import os; os.system('evil')",  # MUST be stripped & never executed
        "object": {
            "object_id": "ultrasonic_soil_node",
            "name": "Solar Ultrasonic Soil Telemetry Node",
            "category": "Custom Prototype",
            "description": "Weatherproof field sensor combining solar harvester, LoRa radio, and soil probe.",
            "exterior_dimensions": {
                "length_mm": None,
                "width_mm": None,
                "height_mm": None,
                "aspect_ratio": [1.0, 0.5, 0.8],
                "source": "unknown",
                "evidence": "INFERRED",
                "confidence": 0.45,
            },
            "evidence": "OBSERVED",
            "confidence": 0.82,
        },
        "components": [
            {
                "id": "ip65_shell",
                "name": "Weatherproof Enclosure",
                "category": "Enclosure",
                "function": "Protects electronics from moisture and dust.",
                "parent_assembly_id": "root",
                "is_exterior": True,
                "evidence": "OBSERVED",
                "confidence": 0.90,
                "position_mm": [0, 0, 0],
                "explode_offset_mm": [0, 50, 0],
                "geometry": {
                    "primitive": "hollow_box",
                    "size_mm": [95, 36, 65],
                    "wall_thickness_mm": 3.0,
                    "fillet_radius_mm": 4.0,
                    "cutouts": [{"kind": "hole", "position_mm": [47, 0, 0], "size_mm": [8, 12, 8], "axis": "x"}],
                },
            },
            {
                "id": "solar_panel",
                "name": "Top Photovoltaic Array",
                "category": "Power",
                "function": "Harvests ambient sunlight into DC charging current.",
                "parent_assembly_id": "ip65_shell",
                "is_exterior": False,
                "evidence": "OBSERVED",
                "confidence": 0.88,
                "position_mm": [0, 19, 0],
                "explode_offset_mm": [0, 82, 0],
                "geometry": {"primitive": "display_panel", "size_mm": [82, 3, 52]},
            },
            {
                "id": "li_cell",
                "name": "18650 Li-ion Cell",
                "category": "Power",
                "function": "Stores energy for overnight telemetry transmission.",
                "parent_assembly_id": "ip65_shell",
                "evidence": "INFERRED",
                "confidence": 0.72,
                "position_mm": [-22, -4, 0],
                "rotation_deg": [0, 0, 90],
                "explode_offset_mm": [-45, -10, 0],
                "geometry": {"primitive": "battery_cyl", "size_mm": [18, 65, 18]},
                "specifications": {
                    "voltage": {"value": "3.7 V nominal", "evidence": "INFERRED", "confidence": 0.65}
                },
            },
            {
                "id": "main_pcb",
                "name": "Sensor Control PCB",
                "category": "PCB",
                "function": "Hosts charge controller, MCU, and LoRa RF frontend.",
                "parent_assembly_id": "ip65_shell",
                "evidence": "INFERRED",
                "confidence": 0.75,
                "position_mm": [14, -4, 0],
                "explode_offset_mm": [0, 0, 36],
                "geometry": {"primitive": "pcb_board", "size_mm": [48, 2, 42]},
            },
            {
                "id": "mcu_ic",
                "name": "Low-Power MCU",
                "category": "IC",
                "function": "Samples probes and schedules radio packets.",
                "parent_assembly_id": "main_pcb",
                "evidence": "UNKNOWN",
                "confidence": 0.35,
                "position_mm": [14, 0, 0],
                "explode_offset_mm": [0, 18, 46],
                "geometry": {"primitive": "ic_qfp", "size_mm": [12, 2, 12], "pins_count": 32},
            },
            {
                "id": "lora_ant",
                "name": "RF Antenna Trace",
                "category": "Antenna",
                "function": "Radiates sub-GHz telemetry packets.",
                "parent_assembly_id": "main_pcb",
                "evidence": "INFERRED",
                "confidence": 0.60,
                "position_mm": [30, 1, -12],
                "explode_offset_mm": [32, 0, 20],
                "geometry": {"primitive": "antenna_trace", "size_mm": [20, 1.5, 12]},
            },
        ],
        "connections": [
            {"id": "c1", "source_id": "solar_panel", "target_id": "li_cell", "conn_type": "POWER", "description": "Trickle charges cell via charger IC.", "evidence": "INFERRED", "confidence": 0.72},
            {"id": "c2", "source_id": "li_cell", "target_id": "main_pcb", "conn_type": "POWER", "description": "Supplies DC bus to PCB.", "evidence": "INFERRED", "confidence": 0.75},
            {"id": "c3", "source_id": "main_pcb", "target_id": "mcu_ic", "conn_type": "POWER", "description": "Regulated rail to microcontroller.", "evidence": "INFERRED", "confidence": 0.70},
            {"id": "c4", "source_id": "mcu_ic", "target_id": "lora_ant", "conn_type": "DATA", "description": "Sub-GHz telemetry RF feed.", "evidence": "INFERRED", "confidence": 0.62},
            {"id": "c_bad", "source_id": "ghost_part", "target_id": "mcu_ic", "conn_type": "SIGNAL", "description": "Dangling MUST be dropped.", "evidence": "UNKNOWN"},
            {"id": "c_self", "source_id": "mcu_ic", "target_id": "mcu_ic", "conn_type": "SIGNAL", "description": "Self-loop MUST be dropped.", "evidence": "UNKNOWN"},
        ],
        "notes": ["Interior components inferred because enclosure is sealed."],
    }


def _textured_frame(seed: int, shift_x: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    img = np.full((240, 320, 3), (30, 36, 44), dtype=np.uint8)
    x1 = max(5, min(200, 80 + shift_x))
    img[40:190, x1 : x1 + 110] = (180 + (seed * 7) % 40, 185, 170)
    # Add rich corner texture for ORB & sharpness
    for y in range(55, 175, 18):
        for x in range(x1 + 12, x1 + 98, 22):
            c = tuple(int(v) for v in rng.integers(20, 230, size=3))
            img[y : y + 10, x : x + 12] = c
    return img


# ── 1. Schema Validation & Connection Graph ──────────────────────────────────

def test_schema_validation_strips_code_and_dangling_edges():
    asm, warns = validate_engineering_assembly(_unfamiliar_gadget_payload(), view_count=3, model_used="mock")
    assert asm is not None
    assert len(asm.components) == 6
    assert any("forbidden code" in w.lower() for w in warns)
    assert any("dangling" in w.lower() for w in warns)
    # Dangling and self-loop edges MUST be dropped
    assert len(asm.connections) == 4
    assert all(e.source_id != e.target_id for e in asm.connections)
    # Hierarchy preserved
    assert "main_pcb" in asm.hierarchy
    assert "mcu_ic" in asm.hierarchy["main_pcb"]
    # Evidence strictly preserved
    ev_map = {c.id: c.evidence for c in asm.components}
    assert ev_map["ip65_shell"] == EvidenceClass.OBSERVED
    assert ev_map["li_cell"] == EvidenceClass.INFERRED
    assert ev_map["mcu_ic"] == EvidenceClass.UNKNOWN


def test_schema_breaks_hierarchy_cycles():
    payload = {
        "object": {"name": "Cycle Test Device"},
        "components": [
            {"id": "a", "name": "Part A", "parent_assembly_id": "b", "geometry": {"primitive": "box", "size_mm": [20, 20, 20]}},
            {"id": "b", "name": "Part B", "parent_assembly_id": "a", "geometry": {"primitive": "box", "size_mm": [20, 20, 20]}},
        ],
    }
    asm, warns = validate_engineering_assembly(payload)
    assert asm is not None
    assert any("cycle" in w.lower() for w in warns)


def test_connection_graph_power_flow_and_explanations():
    asm, _ = validate_engineering_assembly(_unfamiliar_gadget_payload())
    assert asm is not None
    graph = ConnectionGraph(asm)
    node_ids, flow_edges = graph.trace_power_flow()
    assert "solar_panel" in node_ids
    assert "li_cell" in node_ids
    assert "main_pcb" in node_ids
    assert len(flow_edges) >= 2
    assert all(e.conn_type == ConnectionType.POWER for e in flow_edges)

    assert len(graph.inferred_components()) == 3
    assert len(graph.observed_components()) == 2
    assert len(graph.unknown_components()) == 1

    st = style_for_edge(flow_edges[0])
    assert st.dash_style == "dash"  # INFERRED edges MUST be dashed!
    txt = graph.explain_component("mcu_ic")
    assert "UNKNOWN" in txt and "Low-Power MCU" in txt


# ── 2. Multi-View Scanner ────────────────────────────────────────────────────

def test_multiview_scanner_dedup_guidance_and_user_dims():
    mv = MultiViewSession(max_views=5, min_scene_change=0.10, min_sharpness=5.0)
    f1 = _textured_frame(1, shift_x=0)
    ok1, msg1, obs1 = mv.capture_view(f1)
    assert ok1 is True and obs1 is not None and obs1.angle == ViewAngle.FRONT
    assert "rear" in msg1.lower() or "back" in msg1.lower()

    # Exact duplicate rejected when force=False
    ok_dup, msg_dup, _ = mv.capture_view(f1, force=False)
    assert ok_dup is False and "duplicate" in msg_dup.lower()

    # Distinct new angle accepted
    f2 = _textured_frame(2, shift_x=90)
    ok2, _msg2, obs2 = mv.capture_view(f2, force=False)
    assert ok2 is True and obs2 is not None and obs2.angle == ViewAngle.BACK

    # Without user measurement, exact mm MUST stay unknown (never invented!)
    d_est = mv.estimate_dimensions()
    assert d_est.has_dimensions is False
    assert d_est.source == "unknown"

    # Explicit user-supplied measurement recorded accurately
    mv.set_user_dimensions(120, 75, 32)
    d_user = mv.estimate_dimensions()
    assert d_user.has_dimensions is True
    assert d_user.source == "user_supplied"
    assert d_user.length_mm == 120.0

    selected = mv.select_informative_views(max_views=2)
    assert len(selected) == 2
    mv.clear()
    assert mv.count == 0


# ── 3. Parametric CAD Engine & Real STEP / STL / GLB / JSON Exports ──────────

def test_parametric_cad_model_and_full_export_roundtrip():
    asm, _ = validate_engineering_assembly(_unfamiliar_gadget_payload())
    assert asm is not None
    model = build_universal_cad_model(asm)
    assert len(model.cad_assembly.parts) == 6
    assert model.world_anchor_normalized("mcu_ic", explode=1.0) != model.world_anchor_normalized("mcu_ic", explode=0.0)

    # Cached rebuild returns exact object
    assert build_universal_cad_model(asm) is model

    with tempfile.TemporaryDirectory() as tmp:
        exported = export_cad_package(asm, tmp, formats=("step", "stl", "glb", "json"))
        assert "json" in exported and exported["json"].stat().st_size > 200
        assert "stl" in exported and exported["stl"].stat().st_size > 200
        assert "glb" in exported and exported["glb"].stat().st_size > 200
        assert "step" in exported and exported["step"].stat().st_size > 200

        # Reload exported .aura_cad.json and verify full fidelity
        reloaded_data = json.loads(exported["json"].read_text(encoding="utf-8"))
        reloaded, _w = load_engineering_assembly_dict(reloaded_data)
        assert reloaded is not None
        assert reloaded.name == asm.name
        assert len(reloaded.components) == len(asm.components)
        assert len(reloaded.connections) == len(asm.connections)


# ── 4. Universal Analyzer (Mocked Gemini + Offline/Quota Fallback) ───────────

def test_universal_analyzer_phase_c_and_quota_fallback():
    mv = MultiViewSession(min_sharpness=5.0)
    mv.capture_view(_textured_frame(3), angle=ViewAngle.FRONT, force=True)
    mv.set_user_dimensions(95, 65, 36)

    class _Priv:
        def is_cloud_vision_enabled(self): return True
        def record_cloud_upload(self, _n): pass

    raw_json = json.dumps(_unfamiliar_gadget_payload())
    analyzer = UniversalEngineeringAnalyzer(
        privacy=_Priv(),  # type: ignore[arg-type]
        llm_caller=lambda _imgs, _p, _t: (raw_json, "mock-gemini"),
    )
    asm, warns, used_ai = analyzer.reconstruct_from_views(mv, object_hint="sensor node")
    assert used_ai is True
    assert asm.name == "Solar Ultrasonic Soil Telemetry Node"
    assert asm.exterior_dimensions.source == "user_supplied"
    assert asm.exterior_dimensions.length_mm == 95.0

    # Grounded Q&A uses actual graph without extra Gemini calls
    graph = ConnectionGraph(asm)
    pf = analyzer.answer_assembly_question("Show the power flow", asm, graph)
    assert "Photovoltaic" in pf and "18650" in pf
    inf = analyzer.answer_assembly_question("Which components are inferred?", asm, graph)
    assert "Sensor Control PCB" in inf
    conn = analyzer.answer_assembly_question("What is connected to this?", asm, graph, selected_component_id="mcu_ic")
    assert "RF Antenna Trace" in conn

    # 429 quota error degrades gracefully to offline fallback CAD envelope
    def _raise_429(_imgs, _p, _t):
        raise RuntimeError("429 RESOURCE_EXHAUSTED")

    q_analyzer = UniversalEngineeringAnalyzer(privacy=_Priv(), llm_caller=_raise_429)  # type: ignore[arg-type]
    fb_asm, fb_warns, fb_ai = q_analyzer.reconstruct_from_views(mv, object_hint="mystery gadget")
    assert fb_ai is False
    assert "quota" in fb_warns
    assert len(fb_asm.components) >= 3
    assert fb_asm.exterior_dimensions.source == "user_supplied"
    assert q_analyzer.in_cooldown is True


# ── 5. Semantic Voice Intents (including clarification & new CAD commands) ───

@pytest.mark.parametrize("phrase,expected_action,expected_name", [
    ("Can you scan this?", "start", "VISION_SCAN_ACTIVATE"),
    ("Take a look at this gadget", "start", "VISION_SCAN_ACTIVATE"),
    ("Tell me what I'm showing you", "start", "VISION_SCAN_ACTIVATE"),
    ("Examine this device", "start", "VISION_SCAN_ACTIVATE"),
    ("Generate the CAD design", "generate_cad", "VISION_SCAN_GENERATE_CAD"),
    ("Show the exploded view", "explode", "VISION_SCAN_EXPLODE"),
    ("Show its internal structure", "show_internal", "VISION_SCAN_SHOW_INTERNALS"),
    ("Highlight the main board", "highlight", "VISION_SCAN_HIGHLIGHT"),
    ("Show the power flow", "power_flow", "VISION_SCAN_POWER_FLOW"),
    ("Which components are inferred?", "inferred_list", "VISION_SCAN_INFERRED_LIST"),
    ("What is connected to this component?", "connected_to", "VISION_SCAN_CONNECTED_TO"),
    ("Close Vision Scan", "close", "VISION_SCAN_CLOSE"),
])
def test_semantic_voice_intents(phrase, expected_action, expected_name):
    intent = match_vision_scan_intent(phrase, scan_active=True if expected_action in {"connected_to", "explain"} else False)
    assert intent is not None, f"Failed: {phrase}"
    assert intent.action == expected_action
    assert intent.intent_name == expected_name


def test_ambiguous_intent_requests_clarification():
    intent = match_vision_scan_intent("look at this", scan_active=False)
    assert intent is not None
    assert intent.needs_clarification is True

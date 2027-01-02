"""Comprehensive automated tests for A.U.R.A. Vision Scan (zero Gemini quota)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest

from core.vision.object_scan import (
    BoundingBox,
    CameraManager,
    CandidateRegion,
    DetectedComponent,
    LocalObjectDetector,
    LocalOcrEngine,
    OBJECT_SCAN_PRIVACY_DISCLOSURE,
    ObjectTracker,
    ScanMode,
    ScanPrivacyManager,
    ScanState,
    SpecificationEntry,
    SpecificationReader,
    VerificationStatus,
    VisionScanSession,
    VisualAnalyzer,
    build_overlay_annotations,
    compute_brightness_score,
    compute_frame_hash,
    compute_frame_signature,
    compute_scene_change_score,
    compute_sharpness_score,
    crop_region,
    decode_capacitor_code,
    decode_color_bands,
    decode_smd_code,
    format_ohms,
    get_educational_internal_structure,
    hit_test_annotation,
    lookup_part,
    match_vision_scan_intent,
    parse_location_box,
    parse_specs_from_marking_text,
    prepare_for_ai,
    select_best_frame,
    validate_analysis_payload,
)


def _synthetic_pcb_frame(width: int = 320, height: int = 240) -> np.ndarray:
    """Create a synthetic high-contrast BGR frame simulating a PCB with parts."""
    img = np.full((height, width, 3), (25, 35, 30), dtype=np.uint8)
    # Main PCB rectangle
    img[30:210, 40:280] = (40, 110, 45)
    # IC chip rectangle
    img[70:120, 90:155] = (22, 22, 24)
    # Electrolytic capacitor block
    img[135:185, 195:245] = (145, 70, 25)
    # Resistor body
    img[80:98, 190:250] = (130, 180, 210)
    img[80:98, 200:206] = (25, 45, 120)
    img[80:98, 215:221] = (10, 10, 15)
    img[80:98, 228:234] = (20, 20, 220)
    return img


class _FakeCapture:
    """Deterministic OpenCV VideoCapture substitute."""

    def __init__(self, frames: list[tuple[bool, np.ndarray | None]]) -> None:
        self._frames = list(frames)
        self._idx = 0
        self.released = False

    def isOpened(self) -> bool:
        return not self.released

    def read(self):
        if self.released:
            return False, None
        if self._idx < len(self._frames):
            out = self._frames[self._idx]
            self._idx += 1
            return out
        return self._frames[-1] if self._frames else (False, None)

    def release(self) -> None:
        self.released = True


class _FakePrivacyBase:
    def __init__(self, cloud_enabled: bool = True, allow_diag: bool = False) -> None:
        self.cloud_enabled = cloud_enabled
        self.allow_diag = allow_diag
        self.uploads = 0
        self.released = 0
        self.active = 0

    def is_cloud_vision_enabled(self) -> bool:
        return self.cloud_enabled

    def is_diagnostic_save_allowed(self, explicit_opt_in: bool = False) -> bool:
        return bool(explicit_opt_in and self.allow_diag)

    def wrap_frame(self, data: bytes, mime_type: str = "image/jpeg"):
        from core.vision.privacy_manager import FrameBuffer
        self.active += 1
        return FrameBuffer(data, mime_type=mime_type)

    def release_frame(self, buf) -> None:
        if buf is not None and not buf.released:
            buf.release()
            self.released += 1
            self.active = max(0, self.active - 1)

    def record_cloud_upload(self, _byte_count: int) -> None:
        self.uploads += 1

    def stats(self):
        return type("S", (), {"active_buffers": self.active})()

    def save_diagnostic_screenshot(self, _img, dest, explicit_opt_in: bool = False):
        if not self.is_diagnostic_save_allowed(explicit_opt_in=explicit_opt_in):
            return False, "Diagnostic saving disabled."
        return True, f"Saved to {dest}"


# ── 1. Resistor Decoder & Datasheet Tests ────────────────────────────────────

def test_resistor_color_band_decoding():
    r1 = decode_color_bands(["brown", "black", "red", "gold"])
    assert r1 is not None
    assert r1.resistance_ohms == 1000.0
    assert r1.formatted == "1 kΩ"
    assert r1.tolerance_pct == 5.0
    specs = r1.to_specification_entries()
    assert specs["resistance"].status == VerificationStatus.DECODED_FROM_MARKING

    r2 = decode_color_bands(["yellow", "violet", "black", "brown", "brown"])
    assert r2 is not None
    assert r2.resistance_ohms == 4700.0
    assert r2.formatted == "4.7 kΩ"
    assert r2.tolerance_pct == 1.0

    r3 = decode_color_bands(["red", "red", "brown"])
    assert r3 is not None
    assert r3.formatted == "220 Ω"
    assert r3.tolerance_pct == 20.0

    assert decode_color_bands(["brown", "black"]) is None
    assert decode_color_bands(["turquoise", "pink", "red", "gold"]) is None
    assert format_ohms(2_200_000) == "2.2 MΩ"


def test_smd_resistor_and_capacitor_codes():
    smd1 = decode_smd_code("103")
    assert smd1 is not None and smd1.formatted == "10 kΩ"
    smd2 = decode_smd_code("4702")
    assert smd2 is not None and smd2.formatted == "47 kΩ"
    smd3 = decode_smd_code("4R7")
    assert smd3 is not None and smd3.formatted == "4.7 Ω"
    assert decode_smd_code("ZZZZ") is None

    cap = decode_capacitor_code("104")
    assert cap is not None
    assert cap.value == "100 nF"
    assert cap.status == VerificationStatus.DECODED_FROM_MARKING


def test_datasheet_lookup_and_spec_reader():
    found = lookup_part("LM7805CT")
    assert found is not None
    canon, specs = found
    assert canon == "LM7805"
    assert specs["output_voltage"].value == "5 V DC"
    assert specs["output_voltage"].status == VerificationStatus.IDENTIFIED_FROM_DOCS
    assert lookup_part("UNKNOWN99999") is None

    parsed_cap = parse_specs_from_marking_text("100uF 25V", component_hint="capacitor")
    assert parsed_cap["capacitance"].value == "100 µF"
    assert parsed_cap["capacitance"].status == VerificationStatus.VERIFIED_FROM_LABEL
    assert parsed_cap["voltage"].value == "25 V"

    parsed_bat = parse_specs_from_marking_text("3.7V 2000mAh Li-ion", component_hint="battery")
    assert parsed_bat["voltage"].value == "3.7 V"
    assert parsed_bat["capacity"].value == "2000 mAh"
    assert parsed_bat["chemistry"].value == "Li-ion"

    parsed_mot = parse_specs_from_marking_text("24V DC 120W 3000 RPM", component_hint="motor")
    assert parsed_mot["power"].value == "120 W"
    assert parsed_mot["rpm"].value == "3000 RPM"

    # Ensure deterministic decoded resistance is NOT overwritten by weaker visual estimate
    comp = DetectedComponent(
        id="c1",
        name="Resistor",
        specifications={
            "resistance": SpecificationEntry("resistance", "approx 1k", VerificationStatus.ESTIMATED_FROM_APPEARANCE, confidence=0.4),
            "voltage": SpecificationEntry("voltage", "5V?", VerificationStatus.ESTIMATED_FROM_APPEARANCE, confidence=0.2),
        },
    )
    reader = SpecificationReader(ocr_engine=LocalOcrEngine())
    reader.enrich_component(comp, color_bands=["brown", "black", "red", "gold"], run_ocr=False)
    assert comp.specifications["resistance"].value == "1 kΩ ±5%"
    assert comp.specifications["resistance"].status == VerificationStatus.DECODED_FROM_MARKING
    assert comp.specifications["voltage"].status == VerificationStatus.UNKNOWN


# ── 2. Frame Processing, Detection & Tracking Tests ──────────────────────────

def test_frame_processing_and_scene_change():
    frame1 = _synthetic_pcb_frame()
    frame2 = frame1.copy()
    frame3 = np.full_like(frame1, 200)

    sig1 = compute_frame_signature(frame1)
    sig2 = compute_frame_signature(frame2)
    sig3 = compute_frame_signature(frame3)

    assert compute_scene_change_score(sig1, sig2) < 0.01
    assert compute_scene_change_score(sig1, sig3) > 0.4
    assert compute_sharpness_score(frame1) > 0.0
    assert 0.0 <= compute_brightness_score(frame1) <= 255.0
    assert compute_frame_hash(frame1) == compute_frame_hash(frame2)

    best = select_best_frame([np.full((100, 100, 3), 2, dtype=np.uint8), frame1])
    assert best is frame1

    cropped = crop_region(frame1, BoundingBox(0.2, 0.2, 0.5, 0.5))
    assert cropped.shape[0] > 0 and cropped.shape[1] > 0

    vi = prepare_for_ai(frame1, max_long_side=256, jpeg_quality=75)
    assert vi.mime_type == "image/jpeg"
    assert len(vi.data) > 0
    assert max(vi.width, vi.height) <= 256


def test_local_detector_and_tracker_separate_tracking_from_ai():
    frame = _synthetic_pcb_frame()
    detector = LocalObjectDetector(min_area_ratio=0.01)
    dets = detector.detect(frame)
    assert len(dets) >= 1
    assert all(d.source == "local_track" for d in dets)
    assert all(d.label == "Candidate Region" for d in dets)

    tracker = ObjectTracker(iou_threshold=0.2, max_missed_frames=3)
    t1 = tracker.update([CandidateRegion(-1, BoundingBox(0.2, 0.2, 0.3, 0.3), 0.09, 0.8)])
    assert len(t1) == 1
    tid = t1[0].track_id
    assert t1[0].source == "local_track"

    # Slight movement keeps the same track ID and smooths box
    t2 = tracker.update([CandidateRegion(-1, BoundingBox(0.23, 0.21, 0.3, 0.3), 0.09, 0.8)])
    assert len(t2) == 1
    assert t2[0].track_id == tid
    assert 0.20 < t2[0].box.x < 0.23

    # Anchor AI component onto matching track
    comp = DetectedComponent(id="comp_1", name="Capacitor", box=BoundingBox(0.22, 0.20, 0.3, 0.3), confidence=0.91)
    tracker.anchor_ai_components([comp])
    assert comp.track_id == tid
    tr_after = tracker.tracks()[0]
    assert tr_after.source == "ai_identified"
    assert tr_after.label == "Capacitor"

    # A brand new object gets a fresh unidentified local_track (never copies old label)
    t3 = tracker.update([
        CandidateRegion(-1, BoundingBox(0.22, 0.20, 0.3, 0.3), 0.09, 0.8),
        CandidateRegion(-2, BoundingBox(0.70, 0.65, 0.2, 0.2), 0.04, 0.6),
    ])
    new_tracks = [t for t in t3 if t.track_id != tid]
    assert len(new_tracks) == 1
    assert new_tracks[0].source == "local_track"
    assert new_tracks[0].label == "Candidate Region"


# ── 3. JSON Validation & Annotation Coordinates ──────────────────────────────

def test_json_validation_and_coordinate_clamping():
    assert parse_location_box({"x": float("nan"), "y": 0.1, "width": 0.2, "height": 0.2}) is None
    assert parse_location_box({"x": 0.1, "y": 0.1, "width": -5, "height": 0.2}) is None
    box_norm1000 = parse_location_box([100, 200, 500, 700])
    assert box_norm1000 is not None
    assert abs(box_norm1000.x - 0.2) < 1e-4 and abs(box_norm1000.width - 0.5) < 1e-4

    box_px = parse_location_box({"x": 160, "y": 120, "width": 80, "height": 60}, frame_w=320, frame_h=240)
    assert box_px is not None
    assert abs(box_px.x - 0.5) < 1e-4 and abs(box_px.height - 0.25) < 1e-4

    payload = {
        "object": {"name": "Circuit Board", "category": "Electronics", "confidence": 0.94, "location": {"x": 0.1, "y": 0.1, "width": 0.8, "height": 0.8}},
        "components": [
            {
                "name": "Resistor",
                "location": {"x": 120, "y": 80, "width": 40, "height": 20},
                "function": "Limits current",
                "specifications": {
                    "resistance": {"value": "1 kΩ", "status": "decoded_from_component_marking"},
                    "unqualified": "5V",
                },
                "confidence": 1.5,  # should clamp to 1.0
            },
            {"name": "", "confidence": 0.5},  # dropped
        ],
        "overall_description": "Populated PCB.",
    }
    res = validate_analysis_payload(payload, frame_w=320, frame_h=240)
    assert res.ok is True
    assert res.detected_object.name == "Circuit Board"
    assert len(res.components) == 1
    assert res.components[0].confidence == 1.0
    assert res.components[0].specifications["resistance"].status == VerificationStatus.DECODED_FROM_MARKING
    # Plain string spec from LLM MUST default to UNKNOWN, never verified
    assert res.components[0].specifications["unqualified"].status == VerificationStatus.UNKNOWN

    bad = validate_analysis_payload({"components": []})
    assert bad.ok is False and bad.error_kind == "invalid_json"

    anns = build_overlay_annotations(viewport_w=640, viewport_h=480, analysis=res, selected_component_id="comp_1")
    assert len(anns) == 2
    for ann in anns:
        x, y, w, h = ann.box_px
        assert 0 <= x < 640 and 0 <= y < 480 and x + w <= 640 and y + h <= 480
    hit = hit_test_annotation(anns, anns[1].marker_px[0], anns[1].marker_px[1])
    assert hit is not None and hit.component_id == "comp_1"


# ── 4. Mocked Gemini Analyzer, Privacy & Mode B Tests ────────────────────────

def test_visual_analyzer_mocked_gemini_and_quota_cooldown():
    frame = _synthetic_pcb_frame()
    priv = ScanPrivacyManager(base=_FakePrivacyBase(cloud_enabled=True))
    response_json = json.dumps({
        "object": {"name": "DC Power Module", "category": "Electronics", "confidence": 0.92},
        "components": [
            {
                "name": "Voltage Regulator",
                "location": {"x": 0.25, "y": 0.25, "width": 0.2, "height": 0.2},
                "function": "Regulates DC rail",
                "markings": ["LM7805CT"],
                "color_bands": [],
                "specifications": {},
                "confidence": 0.89,
            }
        ],
        "overall_description": "Compact regulated DC board.",
    })
    analyzer = VisualAnalyzer(
        privacy=priv,
        llm_caller=lambda _b, _m, _p, _t: (response_json, "mock-gemini"),
    )
    res = analyzer.analyze_frame(frame)
    assert res.ok is True
    assert res.detected_object.name == "DC Power Module"
    assert res.components[0].specifications["output_voltage"].value == "5 V DC"
    assert res.components[0].specifications["output_voltage"].status == VerificationStatus.IDENTIFIED_FROM_DOCS
    assert priv.stats()["active_buffers"] == 0
    assert priv.stats()["recording_enabled"] is False
    assert "Google" in OBJECT_SCAN_PRIVACY_DISCLOSURE

    # Privacy-disabled block
    priv_off = ScanPrivacyManager(base=_FakePrivacyBase(cloud_enabled=False))
    off_analyzer = VisualAnalyzer(privacy=priv_off, llm_caller=lambda _b, _m, _p, _t: (response_json, "mock"))
    blocked = off_analyzer.analyze_frame(frame)
    assert blocked.ok is False and blocked.error_kind == "privacy"

    # Quota 429 triggers cooldown
    def _raise_429(_b, _m, _p, _t):
        raise RuntimeError("429 RESOURCE_EXHAUSTED")

    q_analyzer = VisualAnalyzer(privacy=priv, llm_caller=_raise_429)
    q_res = q_analyzer.analyze_frame(frame)
    assert q_res.ok is False and q_res.error_kind == "quota"
    assert q_analyzer.in_cooldown is True

    # Mode B template clearly labeled as illustrative
    guide = get_educational_internal_structure("Brushed DC Motor")
    assert guide is not None
    assert "NOT" in guide.disclaimer.upper()
    assert len(guide.layers) >= 4


def test_privacy_diagnostic_save_requires_opt_in():
    priv = ScanPrivacyManager(base=_FakePrivacyBase(cloud_enabled=True, allow_diag=False))
    ok, msg = priv.save_diagnostic_snapshot(object(), Path.home() / "test.png", explicit_opt_in=False)
    assert ok is False and "permission" in msg.lower()


# ── 5. Camera Resource Release & Session Lifecycle Tests ─────────────────────

def test_camera_release_and_disconnect_handling():
    frame = _synthetic_pcb_frame()
    created_caps: list[_FakeCapture] = []

    def _factory(_idx, _res):
        cap = _FakeCapture([(True, frame)] * 2 + [(False, None)] * 10)
        created_caps.append(cap)
        return cap

    cam = CameraManager(capture_factory=_factory, max_consecutive_failures=3)
    statuses: list[tuple[bool, str]] = []
    cam.set_callbacks(on_status=lambda ok, msg: statuses.append((ok, msg)))
    ok, _msg = cam.start()
    assert ok is True
    deadline = time.monotonic() + 2.0
    while cam.is_running and time.monotonic() < deadline:
        time.sleep(0.05)
    cam.stop()
    assert len(created_caps) == 1
    assert created_caps[0].released is True
    assert any(not s[0] and "disconnect" in s[1].lower() for s in statuses)


def test_session_full_lifecycle_and_voice_actions():
    frame = _synthetic_pcb_frame()
    fake_cap = _FakeCapture([(True, frame)])
    cam = CameraManager(capture_factory=lambda _i, _r: fake_cap)
    priv = ScanPrivacyManager(base=_FakePrivacyBase(cloud_enabled=True))
    payload = json.dumps({
        "object": {"name": "Arduino Board", "category": "Electronics", "confidence": 0.96},
        "components": [
            {
                "name": "Resistor",
                "location": {"x": 0.5, "y": 0.3, "width": 0.2, "height": 0.1},
                "function": "Limits LED current",
                "color_bands": ["brown", "black", "red", "gold"],
                "specifications": {},
                "confidence": 0.91,
            },
            {
                "name": "Electrolytic Capacitor",
                "location": {"x": 0.6, "y": 0.6, "width": 0.15, "height": 0.2},
                "function": "Smooths supply voltage",
                "markings": ["100uF 25V"],
                "specifications": {},
                "confidence": 0.88,
            },
        ],
        "overall_description": "Microcontroller development board.",
    })
    analyzer = VisualAnalyzer(
        privacy=priv,
        llm_caller=lambda _b, _m, _p, _t: (payload, "mock-gemini"),
    )
    session = VisionScanSession(camera=cam, analyzer=analyzer, privacy=priv, analysis_interval_s=10.0)
    ok, _ = session.start()
    assert ok is True
    time.sleep(0.35)
    snap = session.snapshot()
    assert snap.analysis is not None and snap.analysis.ok is True
    assert len(snap.analysis.components) == 2

    # Cycle, explain, specs, pause, resume, internal structure, stop
    msg_next = session.cycle_next_object()
    assert "Resistor" in msg_next
    assert "Limits LED current" in session.explain_selected()
    specs_txt = session.get_specifications_summary()
    assert "1 kΩ" in specs_txt
    assert "DECODED FROM COMPONENT MARKING" in specs_txt

    assert "paused" in session.pause().lower()
    assert session.state == ScanState.PAUSED
    assert "resumed" in session.resume().lower()
    assert session.state == ScanState.SCANNING

    guide = session.request_internal_structure()
    assert session.mode == ScanMode.EDUCATIONAL_INTERNAL
    assert "ILLUSTRATIVE" in guide.disclaimer

    session.stop()
    assert session.state == ScanState.STOPPED
    assert fake_cap.released is True


# ── 6. Voice Intent Routing & Exclusion Tests ────────────────────────────────

@pytest.mark.parametrize("phrase,expected", [
    ("Scan This", "start"),
    ("A.U.R.A., scan this.", "start"),
    ("Hey Aura scan this object", "start"),
    ("Scan this component", "start"),
    ("Scan what I'm showing you", "start"),
    ("Analyse this", "start"),
    ("Identify this object", "start"),
    ("What is this?", "start"),
    ("Analyse the components", "start"),
    ("Inspect this machine", "start"),
    ("Activate vision scan", "start"),
    ("Analyse this component", "detail"),
    ("Show internal structure", "show_internal"),
    ("Show me the internal components", "show_internal"),
    ("Scan another object", "next_object"),
    ("Pause scanning", "pause"),
    ("Resume scanning", "resume"),
    ("Stop scanning", "stop"),
    ("Close visor", "close"),
])
def test_voice_scan_intents_positive(phrase, expected):
    intent = match_vision_scan_intent(phrase, scan_active=False)
    assert intent is not None, f"Failed to match: {phrase!r}"
    assert intent.action == expected


def test_voice_scan_intent_refresh_and_in_scan_commands():
    assert match_vision_scan_intent("Scan This", scan_active=True).action == "refresh"
    assert match_vision_scan_intent("Explain this", scan_active=True).action == "explain"
    assert match_vision_scan_intent("Show specifications", scan_active=True).action == "show_specs"
    # Explain without active scan should NOT hijack ordinary conversation
    assert match_vision_scan_intent("Explain this", scan_active=False) is None


@pytest.mark.parametrize("unrelated", [
    "what time is it",
    "scan my PC for viruses",
    "scan this document",
    "analyze this chart",
    "explain this diagram",
    "what is this error in my code",
    "explain this function",
    "what's on my screen",
    "open Spotify and play music",
])
def test_voice_scan_intents_exclusions(unrelated):
    assert match_vision_scan_intent(unrelated, scan_active=False) is None


# ── 7. Action Discovery & Headless Qt Visor Smoke Test ───────────────────────

def test_action_loader_discovers_vision_scan():
    from core.action_loader import discover_actions

    reg = discover_actions(Path("actions"), logger=lambda _m: None)
    names = {rec.name for rec in reg._actions.values()}
    assert "vision_scan" in names
    assert "analyze_vision" in names


def test_target_follower_tracks_moving_object_and_catches_up():
    """Verify optical-flow tracks the moving object & retroactively catches up."""
    from core.vision.object_scan import TargetFollower

    def _frame_with_object_at(cx_px: int, cy_px: int) -> np.ndarray:
        img = np.full((240, 320, 3), (28, 34, 42), dtype=np.uint8)
        # Draw textured high-contrast "remote" rectangle so LK optical flow has strong corners
        x1, y1 = cx_px - 28, cy_px - 58
        x2, y2 = cx_px + 28, cy_px + 58
        img[y1:y2, x1:x2] = (205, 208, 200)
        # Buttons & battery compartment texture inside object
        img[y1 + 14 : y1 + 28, x1 + 12 : x2 - 12] = (40, 50, 60)
        img[y1 + 38 : y1 + 52, x1 + 10 : x1 + 24] = (30, 80, 180)
        img[y1 + 38 : y1 + 52, x2 - 24 : x2 - 10] = (30, 80, 180)
        img[y1 + 66 : y1 + 100, x1 + 12 : x2 - 12] = (140, 85, 35)
        img[y1 + 70 : y1 + 96, x1 + 16 : x1 + 24] = (30, 30, 35)
        img[y1 + 70 : y1 + 96, x2 - 24 : x2 - 16] = (30, 30, 35)
        return img

    follower = TargetFollower()
    # Frame 1: object on right (x=220). Gemini starts analyzing frame 1.
    f1 = _frame_with_object_at(220, 120)
    follower.record_frame(1, f1)

    # While Gemini is thinking, object moves smoothly LEFT from x=220 -> x=130!
    xs = [205, 190, 175, 160, 145, 130]
    for i, x in enumerate(xs, start=2):
        follower.record_frame(i, _frame_with_object_at(x, 120))

    # Now Gemini finally returns coordinates for Frame 1 (centered at 220/320 = 0.6875)
    init_obj = BoundingBox.from_pixels(220 - 30, 120 - 60, 60, 120, 320, 240)
    init_comp = DetectedComponent(
        id="batt",
        name="Battery Cell",
        box=BoundingBox.from_pixels(220 - 16, 120 + 8, 32, 34, 320, 240),
        confidence=0.95,
    )
    follower.lock_on(
        analyzed_frame_id=1,
        analyzed_bgr=f1,
        obj_box=init_obj,
        components=[init_comp],
    )

    live_obj, live_comps, quality = follower.current_boxes()
    assert live_obj is not None
    assert quality > 0.3
    # Retroactive catch-up MUST move BOTH the object box and battery component left near x=130/320 (0.406)!
    assert live_obj.center[0] < 0.50, f"Expected tracked box to move left, got cx={live_obj.center[0]:.3f}"
    assert abs(live_obj.center[0] - (130 / 320)) < 0.08
    assert "batt" in live_comps
    assert live_comps["batt"].center[0] < 0.50


def test_cad_assemblies_and_trimesh_conversion():
    from core.vision.object_scan import build_cad_assembly, compile_parametric_cad, mesh_to_cad_assembly
    import trimesh

    for name, min_parts in (
        ("Headphones", 5),
        ("TV Remote Control", 5),
        ("PCB Circuit Board", 5),
        ("DC Electric Motor", 4),
        ("18650 Battery", 3),
        ("SMPS Power Supply", 4),
        ("Smartphone", 4),
    ):
        cad = build_cad_assembly(name)
        assert len(cad.parts) >= min_parts
        for part in cad.parts:
            assert len(part.vertices) >= 4
            assert len(part.edges) >= 4
            assert np.all(np.abs(part.vertices) <= 1.05)

    # Parametric Gemini JSON compilation
    custom = compile_parametric_cad({
        "object_name": "Servo Actuator",
        "category": "Mechanical",
        "summary": "Custom servo",
        "parts": [
            {"name": "Housing", "role": "Outer shell", "layer": "shell", "primitive": "box", "pos": [0, 0, 0], "size": [0.6, 0.4, 0.4]},
            {"name": "Output Gear", "role": "Torque stage", "layer": "mechanical", "primitive": "cylinder", "pos": [0.2, 0.25, 0], "size": [0.25, 0.15, 0.25]},
        ],
    })
    assert custom is not None and len(custom.parts) == 2

    # External Trimesh -> wireframe CadAssembly conversion
    box_mesh = trimesh.creation.box(extents=(1.0, 0.5, 0.25))
    ext_cad = mesh_to_cad_assembly(box_mesh, "Test Enclosure", "OPEN CAD · test.stl")
    assert ext_cad is not None
    assert ext_cad.source == "fetched_cad"
    assert len(ext_cad.parts[0].edges) >= 8


def test_visor_widget_offscreen_render():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    from ui_vision_scan import VisionScanVisor

    app = QApplication.instance() or QApplication([])
    assert app is not None
    cam = CameraManager(capture_factory=lambda _i, _r: _FakeCapture([(True, _synthetic_pcb_frame())]))
    session = VisionScanSession(camera=cam)
    visor = VisionScanVisor(session=session)
    visor.resize(1100, 700)
    visor.show()
    app.processEvents()
    visor.close_visor()
    app.processEvents()
    assert not visor.isVisible()

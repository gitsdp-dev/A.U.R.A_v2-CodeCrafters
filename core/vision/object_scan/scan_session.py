"""Thread-safe VisionScanSession coordinating camera, tracking, AI, and UI state.

Ensures:
- Camera preview stays smooth on its own thread while Gemini runs on a worker.
- Intelligent sampling avoids spamming Gemini on unchanged or blurry frames.
- Camera resources are always released on stop or shutdown.
- Voice/UI commands work seamlessly whether starting fresh or refreshing an active scan.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import numpy as np

from core.vision.object_scan.cad_blueprint import CadAssembly, build_cad_assembly
from core.vision.object_scan.camera_manager import CameraFrame, CameraManager
from core.vision.object_scan.connection_graph import ConnectionGraph
from core.vision.object_scan.engineering_schema import EngineeringAssembly, EvidenceClass
from core.vision.object_scan.multiview_scanner import MultiViewSession, ViewAngle
from core.vision.object_scan.parametric_cad_engine import (
    UniversalCadModel,
    build_universal_cad_model,
    export_cad_package,
)
from core.vision.object_scan.universal_analyzer import UniversalEngineeringAnalyzer
from core.vision.object_scan.frame_processor import (
    compute_frame_hash,
    compute_frame_signature,
    compute_scene_change_score,
    compute_sharpness_score,
)
from core.vision.object_scan.models import (
    BoundingBox,
    CandidateRegion,
    DetectedComponent,
    InternalStructureGuide,
    ScanAnalysisResult,
    ScanMode,
    ScanState,
)
from core.vision.object_scan.object_detector import LocalObjectDetector
from core.vision.object_scan.object_tracker import ObjectTracker, TargetFollower
from core.vision.object_scan.privacy_manager import ScanPrivacyManager
from core.vision.object_scan.visual_analyzer import VisualAnalyzer

LOGGER = logging.getLogger(__name__)


@dataclass
class ScanSnapshot:
    """Immutable-ish snapshot pushed to the visor UI thread via Qt signal."""

    state: ScanState
    mode: ScanMode
    camera_connected: bool
    camera_status: str
    fps: float
    analyzing: bool
    analysis_progress: float  # 0.0..1.0 stage estimate for visual indicator
    status_message: str
    last_error: str
    error_kind: str
    analysis: ScanAnalysisResult | None
    tracks: list[CandidateRegion] = field(default_factory=list)
    selected_component_id: str = ""
    selected_track_id: int | None = None
    internal_guide: InternalStructureGuide | None = None
    scene_change: float = 0.0
    analysis_interval_s: float = 3.2
    privacy_stats: dict[str, Any] = field(default_factory=dict)
    tracked_object_box: BoundingBox | None = None
    tracked_component_boxes: dict[str, BoundingBox] = field(default_factory=dict)
    tracking_quality: float = 0.0
    cad_assembly: CadAssembly | None = None
    fetched_cad_assembly: CadAssembly | None = None
    engineering_assembly: EngineeringAssembly | None = None
    cad_model: UniversalCadModel | None = None
    view_count: int = 0
    view_rows: list[dict[str, Any]] = field(default_factory=list)
    next_view_guidance: str = ""
    dimensions_label: str = "Unknown"
    reconstructing_cad: bool = False
    highlighted_cad_part: str = ""
    show_connections: bool = True
    power_flow_active: bool = False
    hidden_component_ids: frozenset[str] = frozenset()


class VisionScanSession:
    """Stateful real-time object scanning session controller."""

    def __init__(
        self,
        *,
        camera: CameraManager | None = None,
        detector: LocalObjectDetector | None = None,
        tracker: ObjectTracker | None = None,
        analyzer: VisualAnalyzer | None = None,
        privacy: ScanPrivacyManager | None = None,
        analysis_interval_s: float = 3.2,
        scene_change_threshold: float = 0.075,
        ui: Any = None,
    ) -> None:
        self.privacy = privacy or ScanPrivacyManager()
        self.camera = camera or CameraManager(ui=ui)
        self.detector = detector or LocalObjectDetector()
        self.tracker = tracker or ObjectTracker()
        self.follower = TargetFollower()
        self.analyzer = analyzer or VisualAnalyzer(privacy=self.privacy)
        self.multiview = MultiViewSession()
        self.universal_analyzer = UniversalEngineeringAnalyzer(privacy=self.privacy)
        self.graph = ConnectionGraph()

        self._lock = threading.Lock()
        self._state = ScanState.IDLE
        self._mode = ScanMode.LIVE_VISIBLE
        self._camera_status = "DISCONNECTED"
        self._status_message = "Standby — ready to scan."
        self._last_error = ""
        self._error_kind = ""

        self._analysis_interval_s = max(1.5, min(30.0, float(analysis_interval_s)))
        self._scene_change_threshold = max(0.02, min(0.5, float(scene_change_threshold)))
        self._auto_analyze = True

        self._latest_analysis: ScanAnalysisResult | None = None
        self._latest_tracks: list[CandidateRegion] = []
        self._selected_component_id: str = ""
        self._selected_track_id: int | None = None
        self._internal_guide: InternalStructureGuide | None = None
        self._cad_assembly: CadAssembly | None = None
        self._fetched_cad_assembly: CadAssembly | None = None
        self._engineering_assembly: EngineeringAssembly | None = None
        self._cad_model: UniversalCadModel | None = None
        self._reconstructing_cad: bool = False
        self._highlighted_cad_part: str = ""
        self._show_connections: bool = True
        self._power_flow_active: bool = False
        self._hidden_comp_ids: set[str] = set()
        self._fetched_cad_cache: dict[str, CadAssembly] = {}
        self._cad_fetch_attempted: set[str] = set()
        self._enable_online_cad_fetch: bool = True

        self._analyzing = False
        self._analysis_progress = 0.0
        self._force_refresh = False
        self._last_ai_ts = 0.0
        self._last_ai_hash = ""
        self._last_ai_sig: np.ndarray | None = None
        self._last_scene_change = 0.0
        self._last_detect_ts = 0.0

        self._on_frame_ui: Callable[[CameraFrame], None] | None = None
        self._on_state_ui: Callable[[ScanSnapshot], None] | None = None
        self._analysis_thread: threading.Thread | None = None

        self.camera.set_callbacks(
            on_frame=self._handle_camera_frame,
            on_status=self._handle_camera_status,
        )

    def attach_ui(self, ui: Any) -> None:
        self.camera.attach_ui(ui)

    def set_listeners(
        self,
        *,
        on_frame: Callable[[CameraFrame], None] | None = None,
        on_state: Callable[[ScanSnapshot], None] | None = None,
    ) -> None:
        with self._lock:
            self._on_frame_ui = on_frame
            self._on_state_ui = on_state

    @property
    def state(self) -> ScanState:
        with self._lock:
            return self._state

    @property
    def mode(self) -> ScanMode:
        with self._lock:
            return self._mode

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._state in (ScanState.INITIALIZING, ScanState.SCANNING, ScanState.PAUSED)

    @property
    def analysis_interval_s(self) -> float:
        with self._lock:
            return self._analysis_interval_s

    def set_analysis_interval(self, seconds: float) -> float:
        val = max(1.5, min(30.0, float(seconds)))
        with self._lock:
            self._analysis_interval_s = val
        self._emit_snapshot()
        return val

    def set_auto_analyze(self, enabled: bool) -> None:
        with self._lock:
            self._auto_analyze = bool(enabled)
        self._emit_snapshot()

    def set_mode(self, mode: ScanMode) -> None:
        with self._lock:
            self._mode = mode
        self._emit_snapshot()

    def snapshot(self) -> ScanSnapshot:
        t_obj_box, t_comp_boxes, t_qual = self.follower.current_boxes()
        _next_ang, next_tip = self.multiview.next_view_guidance()
        dims = self.multiview.estimate_dimensions()
        with self._lock:
            return ScanSnapshot(
                state=self._state,
                mode=self._mode,
                camera_connected=self.camera.is_connected,
                camera_status=self._camera_status,
                fps=self.camera.measured_fps,
                analyzing=self._analyzing,
                analysis_progress=self._analysis_progress,
                status_message=self._status_message,
                last_error=self._last_error,
                error_kind=self._error_kind,
                analysis=self._latest_analysis,
                tracks=list(self._latest_tracks),
                selected_component_id=self._selected_component_id,
                selected_track_id=self._selected_track_id,
                internal_guide=self._internal_guide,
                scene_change=round(self._last_scene_change, 3),
                analysis_interval_s=self._analysis_interval_s,
                privacy_stats=self.privacy.stats(),
                tracked_object_box=t_obj_box,
                tracked_component_boxes=t_comp_boxes,
                tracking_quality=round(t_qual, 3),
                cad_assembly=self._cad_assembly,
                fetched_cad_assembly=self._fetched_cad_assembly,
                engineering_assembly=self._engineering_assembly,
                cad_model=self._cad_model,
                view_count=self.multiview.count,
                view_rows=self.multiview.summary_rows(),
                next_view_guidance=next_tip,
                dimensions_label=dims.label(),
                reconstructing_cad=self._reconstructing_cad,
                highlighted_cad_part=self._highlighted_cad_part,
                show_connections=self._show_connections,
                power_flow_active=self._power_flow_active,
                hidden_component_ids=frozenset(self._hidden_comp_ids),
            )

    def _emit_snapshot(self) -> None:
        with self._lock:
            cb = self._on_state_ui
        if cb is not None:
            try:
                cb(self.snapshot())
            except Exception as exc:
                LOGGER.debug("Snapshot callback error: %s", type(exc).__name__)

    def _handle_camera_status(self, connected: bool, message: str) -> None:
        with self._lock:
            self._camera_status = "CONNECTED" if connected else "DISCONNECTED"
            if connected:
                if self._state in (ScanState.INITIALIZING, ScanState.ERROR):
                    self._state = ScanState.SCANNING
                self._status_message = "Camera feed established. Scanning active."
                self._last_error = ""
                self._error_kind = ""
            else:
                if self._state not in (ScanState.STOPPED, ScanState.IDLE):
                    self._state = ScanState.ERROR
                self._last_error = message
                self._error_kind = self.camera.error_kind or "unavailable"
                self._status_message = message
        self._emit_snapshot()

    def _handle_camera_frame(self, cf: CameraFrame) -> None:
        self.privacy.record_local_frame()
        now = time.monotonic()

        with self._lock:
            state = self._state
            frame_cb = self._on_frame_ui
            run_detect = (now - self._last_detect_ts) >= 0.16  # ~6 Hz local detection keeps preview buttery 30 FPS
            if run_detect:
                self._last_detect_ts = now

        if state == ScanState.PAUSED:
            if frame_cb is not None:
                try:
                    frame_cb(cf)
                except Exception:
                    pass
            return

        # REAL-TIME OPTICAL FLOW: track the locked object & every component on EVERY frame (<1.5ms)
        self.follower.record_frame(cf.frame_id, cf.image)

        if run_detect:
            tracks = []
            # Skip heavy contour detection once optical flow is solidly locked onto the target
            if not (self.follower.is_active and self.follower.tracking_quality >= 0.35):
                dets = self.detector.detect(cf.image)
                tracks = self.tracker.update(dets)
            sig = compute_frame_signature(cf.image, thumb_size=32)
            with self._lock:
                if tracks:
                    self._latest_tracks = tracks
                elif self.follower.is_active:
                    self._latest_tracks = []
                self._last_scene_change = compute_scene_change_score(self._last_ai_sig, sig)
                should_trigger = self._should_schedule_ai_locked(now, cf.image)
                if should_trigger:
                    self._trigger_ai_pass_locked(
                        cf.image.copy(),
                        frame_id=cf.frame_id,
                        sig=sig,
                        is_detail=False,
                    )

        if frame_cb is not None:
            try:
                frame_cb(cf)
            except Exception as exc:
                LOGGER.debug("Frame UI callback error: %s", type(exc).__name__)

        if run_detect or self.follower.is_active:
            self._emit_snapshot()

    def _should_schedule_ai_locked(self, now: float, bgr_frame: np.ndarray) -> bool:
        if self._analyzing or self._state != ScanState.SCANNING:
            return False
        if not self.privacy.is_cloud_vision_enabled():
            return False
        if self.analyzer.in_cooldown:
            return False
        if self._force_refresh:
            self._force_refresh = False
            return True
        if not self._auto_analyze:
            return False
        elapsed = now - self._last_ai_ts
        if elapsed < self._analysis_interval_s:
            return False
        # Skip severely blurred frames unless we've waited a long time
        if elapsed < self._analysis_interval_s * 2.5 and compute_sharpness_score(bgr_frame) < 18.0:
            return False
        # If optical flow lost lock on the target, immediately refresh via Gemini!
        if self.follower.is_active and self.follower.tracking_quality < 0.25 and elapsed >= 1.2:
            return True
        # Avoid re-analyzing unchanged scenes unless initial pass hasn't run
        if self._last_ai_sig is not None and self._last_scene_change < self._scene_change_threshold:
            return False
        return True

    def _trigger_ai_pass_locked(
        self,
        frame_copy: np.ndarray,
        *,
        frame_id: int = 0,
        sig: np.ndarray | None = None,
        crop_box: BoundingBox | None = None,
        target_name: str = "",
        is_detail: bool = False,
    ) -> None:
        if self._analyzing:
            return
        self._analyzing = True
        self._analysis_progress = 0.25
        self._last_ai_ts = time.monotonic()
        self._status_message = (
            f"Detailed component analysis: {target_name or 'selected region'}…"
            if is_detail
            else "Analyzing visible object and components…"
        )

        def _worker() -> None:
            try:
                fhash = compute_frame_hash(frame_copy)
                with self._lock:
                    if not is_detail and crop_box is None and fhash == self._last_ai_hash and not self._force_refresh:
                        self._status_message = "Scene unchanged — tracking active object."
                        return
                    self._analysis_progress = 0.55
                result = self.analyzer.analyze_frame(
                    frame_copy,
                    crop_box=crop_box,
                    target_name=target_name,
                    is_detail_pass=is_detail,
                )
                with self._lock:
                    self._analysis_progress = 0.9
                    if result.ok:
                        self._last_error = ""
                        self._error_kind = ""
                        self._last_ai_hash = fhash
                        if sig is not None:
                            self._last_ai_sig = sig
                        if is_detail and self._latest_analysis and self._latest_analysis.ok:
                            self._merge_detail_result_locked(result)
                        else:
                            self._latest_analysis = result
                            self.tracker.anchor_ai_components(result.components)
                            # Lock optical-flow follower on the EXACT analyzed frame and
                            # retroactively replay forward to the CURRENT live frame!
                            obj_box = (
                                result.detected_object.box
                                if result.detected_object and result.detected_object.box and result.detected_object.box.is_valid
                                else None
                            )
                            if obj_box is None and result.components:
                                valid_boxes = [c.box for c in result.components if c.box is not None and c.box.is_valid]
                                if valid_boxes:
                                    x1 = min(b.x for b in valid_boxes)
                                    y1 = min(b.y for b in valid_boxes)
                                    x2 = max(b.x + b.width for b in valid_boxes)
                                    y2 = max(b.y + b.height for b in valid_boxes)
                                    obj_box = BoundingBox(x1, y1, x2 - x1, y2 - y1).clamped()
                                    if result.detected_object is not None:
                                        result.detected_object.box = obj_box
                            if obj_box is not None:
                                self.follower.lock_on(
                                    analyzed_frame_id=frame_id,
                                    analyzed_bgr=frame_copy,
                                    obj_box=obj_box,
                                    components=result.components,
                                )
                            if (
                                self._selected_component_id
                                and not any(c.id == self._selected_component_id for c in result.components)
                            ):
                                self._selected_component_id = ""
                        obj_name = result.detected_object.name if result.detected_object else "Object"
                        n_comp = len(result.components)
                        # Pre-populate instant engineering-grade 3D CAD blueprint & offline guide
                        try:
                            from core.vision.object_scan.component_recognizer import get_educational_internal_structure
                            guide = get_educational_internal_structure(obj_name)
                            if guide is not None:
                                self._internal_guide = guide
                        except Exception:
                            pass
                        norm_key = obj_name.strip().lower()
                        if norm_key in self._fetched_cad_cache:
                            self._fetched_cad_assembly = self._fetched_cad_cache[norm_key]
                        else:
                            self._fetched_cad_assembly = None
                        self._cad_assembly = build_cad_assembly(obj_name)
                        if self._enable_online_cad_fetch and norm_key and norm_key not in self._cad_fetch_attempted:
                            self._cad_fetch_attempted.add(norm_key)
                            self._spawn_background_cad_fetch(obj_name, norm_key)
                        self._status_message = f"Locked: {obj_name} ({n_comp} component{'s' if n_comp != 1 else ''})."
                    else:
                        self._last_error = result.error
                        self._error_kind = result.error_kind
                        self._status_message = result.error or "Analysis unavailable."
            except Exception as exc:
                LOGGER.warning("Scan AI worker error: %s", type(exc).__name__)
                with self._lock:
                    self._last_error = "Visual analysis worker encountered an error."
                    self._error_kind = "error"
                    self._status_message = self._last_error
            finally:
                # Clear frame copy reference promptly
                frame_ref = None  # noqa: F841
                with self._lock:
                    self._analyzing = False
                    self._analysis_progress = 1.0 if not self._last_error else 0.0
                self._emit_snapshot()

        th = threading.Thread(target=_worker, daemon=True, name="aura-vision-scan-ai")
        self._analysis_thread = th
        th.start()

    def _merge_detail_result_locked(self, detail: ScanAnalysisResult) -> None:
        """Merge a focused detail inspection back into the active component."""
        base = self._latest_analysis
        if base is None:
            self._latest_analysis = detail
            return
        sel = self._selected_component_id
        for comp in base.components:
            if comp.id == sel:
                if detail.detected_object:
                    comp.name = detail.detected_object.name or comp.name
                    comp.category = detail.detected_object.category or comp.category
                    comp.confidence = max(comp.confidence, detail.detected_object.confidence)
                if detail.components:
                    best = detail.components[0]
                    if best.function:
                        comp.function = best.function
                    comp.specifications.update(best.specifications)
                    for m in best.markings:
                        if m not in comp.markings:
                            comp.markings.append(m)
                if detail.overall_description:
                    comp.notes = detail.overall_description
                comp.source = "hybrid"
                return
        # No matching selected component — adopt detail result as main view
        self._latest_analysis = detail
        self.tracker.anchor_ai_components(detail.components)

    # ── Public lifecycle & voice/UI commands ─────────────────────────────────

    def start(
        self,
        *,
        camera_index: int | None = None,
        camera_name: str = "",
        resolution: tuple[int, int] | None = None,
    ) -> tuple[bool, str]:
        """Start camera + live scanning session. Safe to call when already running."""
        if camera_index is not None:
            self.camera.select_camera(camera_index, camera_name)
        if resolution is not None:
            self.camera.set_resolution(resolution[0], resolution[1])

        if self.camera.is_running:
            self.refresh_scan()
            return True, "Vision scan refreshed on active camera feed."

        with self._lock:
            self._state = ScanState.INITIALIZING
            self._mode = ScanMode.LIVE_VISIBLE
            self._status_message = "Initializing optical sensor…"
            self._last_error = ""
            self._error_kind = ""
            self._force_refresh = True
            self._last_ai_ts = 0.0
            self._last_ai_hash = ""
            self._last_ai_sig = None
        self.tracker.reset()
        self.follower.reset()
        self._emit_snapshot()

        ok, msg = self.camera.start()
        if not ok:
            with self._lock:
                self._state = ScanState.ERROR
                self._camera_status = "DISCONNECTED"
                self._last_error = msg
                self._error_kind = self.camera.error_kind or "unavailable"
                self._status_message = msg
            self._emit_snapshot()
            return False, msg

        with self._lock:
            self._state = ScanState.SCANNING
            self._camera_status = "CONNECTED"
            self._status_message = "Vision scan initiated. Analyzing the environment."
        self._emit_snapshot()
        return True, "Vision scan initiated. Camera feed established."

    def pause(self) -> str:
        with self._lock:
            if self._state != ScanState.SCANNING:
                return "Vision scan is not currently running."
            self._state = ScanState.PAUSED
            self._status_message = "Scanning paused."
        self.camera.pause()
        self._emit_snapshot()
        return "Vision scanning paused."

    def resume(self) -> str:
        with self._lock:
            if self._state != ScanState.PAUSED:
                return "Vision scan is not paused."
            self._state = ScanState.SCANNING
            self._status_message = "Scanning resumed."
        self.camera.resume()
        self._emit_snapshot()
        return "Vision scanning resumed."

    def stop(self) -> str:
        with self._lock:
            self._state = ScanState.STOPPED
            self._analyzing = False
            self._analysis_progress = 0.0
            self._force_refresh = False
            self._status_message = "Vision scanning deactivated."
            self._camera_status = "DISCONNECTED"
        self.camera.stop()
        self.tracker.reset()
        self.follower.reset()
        self.multiview.clear()
        with self._lock:
            self._latest_tracks = []
            self._reconstructing_cad = False
        self._emit_snapshot()
        return "Vision scanning deactivated."

    # ── Multi-View Capture & Universal Level 1 + 2 CAD Reconstruction ────────

    def capture_viewpoint(self, angle: ViewAngle | None = None, *, force: bool = True) -> tuple[bool, str]:
        """Capture the current live camera frame as an informative multi-view observation."""
        cf = self.camera.get_latest_frame()
        if cf is None:
            return False, "No active camera frame to capture. Start Vision Scan first."
        ocr_txt = ""
        try:
            ocr_res = self.analyzer.spec_reader.ocr.read_text(cf.image)
            if ocr_res.ok:
                ocr_txt = ocr_res.text
        except Exception:
            pass
        ok, msg, _obs = self.multiview.capture_view(cf.image, angle=angle, ocr_text=ocr_txt, force=force)
        with self._lock:
            self._status_message = msg
        self._emit_snapshot()
        return ok, msg

    def set_user_dimensions(self, length_mm: float, width_mm: float, height_mm: float) -> str:
        """Apply explicit user-supplied exterior dimensions (overrides visual estimates)."""
        est = self.multiview.set_user_dimensions(length_mm, width_mm, height_mm)
        with self._lock:
            if self._engineering_assembly is not None:
                self._engineering_assembly.exterior_dimensions = est
            self._status_message = f"Dimensions set: {est.label()}."
        self._emit_snapshot()
        return f"Recorded user-supplied exterior dimensions: {est.label()}."

    def generate_universal_cad(self, *, async_run: bool = True) -> str:
        """Trigger universal Phase C Level 1 + Level 2 CAD reconstruction from multi-view data."""
        with self._lock:
            if self._reconstructing_cad:
                return "3D CAD reconstruction is already running."
            # Auto-capture the current frame if no views have been captured yet
            need_auto_cap = self.multiview.count == 0
            hint = (
                self._latest_analysis.detected_object.name
                if self._latest_analysis and self._latest_analysis.detected_object
                else ""
            )
            self._reconstructing_cad = True
            self._mode = ScanMode.EDUCATIONAL_INTERNAL
            self._status_message = "Reconstructing universal 3D CAD assembly…"

        if need_auto_cap:
            cf = self.camera.get_latest_frame()
            if cf is not None:
                self.multiview.capture_view(cf.image, angle=ViewAngle.FRONT, force=True)

        self._emit_snapshot()

        def _worker() -> None:
            try:
                asm, warnings, used_ai = self.universal_analyzer.reconstruct_from_views(
                    self.multiview,
                    object_hint=hint,
                )
                model = build_universal_cad_model(asm)
                self.graph.load(asm)
                with self._lock:
                    self._engineering_assembly = asm
                    self._cad_model = model
                    self._cad_assembly = model.cad_assembly
                    self._hidden_comp_ids.clear()
                    self._power_flow_active = False
                    self._highlighted_cad_part = ""
                    tag = "AI CAD" if used_ai else "LOCAL CAD"
                    self._status_message = (
                        f"{tag}: {asm.name} — {len(asm.components)} parts, {len(asm.connections)} links."
                    )
                    if warnings and not used_ai:
                        self._last_error = asm.description
            except Exception as exc:
                LOGGER.warning("Universal CAD reconstruction error: %s", type(exc).__name__)
                with self._lock:
                    self._last_error = f"CAD reconstruction failed ({type(exc).__name__})."
                    self._status_message = self._last_error
            finally:
                with self._lock:
                    self._reconstructing_cad = False
                self._emit_snapshot()

        if async_run:
            threading.Thread(target=_worker, daemon=True, name="aura-universal-cad").start()
            return "Generating universal 3D CAD assembly in the background."
        _worker()
        return self._status_message

    def set_connections_visible(self, visible: bool) -> None:
        with self._lock:
            self._show_connections = bool(visible)
        self._emit_snapshot()

    def set_power_flow_active(self, active: bool) -> str:
        with self._lock:
            self._power_flow_active = bool(active)
            if active:
                self._show_connections = True
        self._emit_snapshot()
        return self.graph.summarize_power_flow() if active else "Power flow highlight cleared."

    def toggle_component_visibility(self, comp_id: str) -> None:
        with self._lock:
            if comp_id in self._hidden_comp_ids:
                self._hidden_comp_ids.remove(comp_id)
            else:
                self._hidden_comp_ids.add(comp_id)
        self._emit_snapshot()

    def highlight_component_by_name(self, query: str) -> str:
        q = str(query or "").strip().lower()
        if not q:
            return "Specify a component name to highlight."
        with self._lock:
            asm = self._engineering_assembly
            if asm is not None:
                for c in asm.components:
                    if q in c.name.lower() or q in c.category.lower() or q in c.id.lower():
                        self._highlighted_cad_part = c.name
                        self._selected_component_id = c.id
                        self._mode = ScanMode.EDUCATIONAL_INTERNAL
                        self._emit_snapshot_unlocked_safe = True
                        break
                else:
                    return f"No component matching '{query}' found in the current assembly."
                msg = f"Highlighted {self._highlighted_cad_part}."
            elif self._cad_assembly is not None:
                for pt in self._cad_assembly.parts:
                    if q in pt.name.lower():
                        self._highlighted_cad_part = pt.name
                        self._mode = ScanMode.EDUCATIONAL_INTERNAL
                        msg = f"Highlighted {pt.name}."
                        break
                else:
                    return f"No CAD part matching '{query}' found."
            else:
                return "No 3D CAD assembly generated yet."
        self._emit_snapshot()
        return msg

    def answer_engineering_question(self, question: str) -> str:
        with self._lock:
            asm = self._engineering_assembly
            sel = self._selected_component_id
        if asm is not None:
            return self.universal_analyzer.answer_assembly_question(
                question, asm, self.graph, selected_component_id=sel
            )
        return self.explain_selected()

    def list_inferred_components(self) -> str:
        if self._engineering_assembly is None:
            return "Generate a universal 3D CAD assembly first to inspect inferred components."
        inf = self.graph.inferred_components()
        if not inf:
            return "No components are currently classified as INFERRED."
        return "Inferred components (illustrative, not physically confirmed):\n" + "\n".join(
            f"- {c.name} ({c.category}, {int(round(c.confidence * 100))}%)" for c in inf
        )

    def export_current_cad(self, output_dir: str, formats: tuple[str, ...] = ("step", "stl", "glb", "json")) -> dict[str, Any]:
        with self._lock:
            asm = self._engineering_assembly
        if asm is None:
            return {}
        return export_cad_package(asm, output_dir, formats=formats)

    def focus_at(self, nx: float, ny: float) -> str:
        """Immediately re-lock optical-flow tracking onto the user-clicked region & analyze it."""
        cf = self.camera.get_latest_frame()
        if cf is None:
            return "Start Vision Scan first to focus on an object."
        bx = max(0.0, min(0.76, float(nx) - 0.12))
        by = max(0.0, min(0.68, float(ny) - 0.16))
        focus_box = BoundingBox(x=bx, y=by, width=0.24, height=0.32).clamped()
        self.follower.lock_on(
            analyzed_frame_id=cf.frame_id,
            analyzed_bgr=cf.image,
            obj_box=focus_box,
            components=[],
        )
        with self._lock:
            self._selected_component_id = ""
            self._selected_track_id = None
            self._last_ai_hash = ""
            self._force_refresh = True
            self._status_message = "Target locked — identifying focused object…"
            sig = compute_frame_signature(cf.image, thumb_size=32)
            self._trigger_ai_pass_locked(
                cf.image.copy(),
                frame_id=cf.frame_id,
                sig=sig,
                crop_box=focus_box,
                target_name="focused object",
                is_detail=False,
            )
        self._emit_snapshot()
        return "Focus locked onto selected region."

    def refresh_scan(self) -> str:
        """Trigger a fresh analysis of the current view (or selected object/track)."""
        if not self.camera.is_running:
            ok, msg = self.start()
            return msg
        cf = self.camera.get_latest_frame()
        if cf is None:
            with self._lock:
                self._force_refresh = True
                self._state = ScanState.SCANNING
            self.camera.resume()
            return "Refreshing scan as soon as the next frame arrives."

        crop_box: BoundingBox | None = None
        target_name = ""
        is_detail = False
        with self._lock:
            self._state = ScanState.SCANNING
            self._last_ai_hash = ""
            sel_comp = self._get_selected_component_locked()
            if sel_comp is not None and sel_comp.box is not None and sel_comp.box.is_valid:
                crop_box = sel_comp.box
                target_name = sel_comp.name
                is_detail = True
            elif self._selected_track_id is not None:
                for tr in self._latest_tracks:
                    if tr.track_id == self._selected_track_id:
                        crop_box = tr.box
                        target_name = tr.label
                        break
            sig = compute_frame_signature(cf.image, thumb_size=32)
            self._trigger_ai_pass_locked(
                cf.image.copy(),
                frame_id=cf.frame_id,
                sig=sig,
                crop_box=crop_box,
                target_name=target_name,
                is_detail=is_detail,
            )
        self.camera.resume()
        self._emit_snapshot()
        return (
            f"Re-analyzing {target_name}."
            if target_name
            else "Running a fresh analysis of the current camera view."
        )

    def analyze_selected(self, component_id: str = "") -> str:
        """Run a focused detailed analysis on the selected component or object."""
        if component_id:
            self.select_component(component_id)
        cf = self.camera.get_latest_frame()
        if cf is None:
            return "No active camera frame to inspect. Start Vision Scan first."
        with self._lock:
            comp = self._get_selected_component_locked()
            if comp is not None and comp.box is not None and comp.box.is_valid:
                box = comp.box
                name = comp.name
            elif self._latest_analysis and self._latest_analysis.components:
                first = self._latest_analysis.components[0]
                self._selected_component_id = first.id
                box = first.box
                name = first.name
            else:
                box = None
                name = (
                    self._latest_analysis.detected_object.name
                    if self._latest_analysis and self._latest_analysis.detected_object
                    else "visible object"
                )
            self._trigger_ai_pass_locked(
                cf.image.copy(),
                frame_id=cf.frame_id,
                crop_box=box,
                target_name=name,
                is_detail=True,
            )
        self._emit_snapshot()
        return f"Running detailed analysis on {name}."

    def select_component(self, component_id: str) -> DetectedComponent | None:
        with self._lock:
            self._selected_component_id = str(component_id or "")
            self._selected_track_id = None
            comp = self._get_selected_component_locked()
        self._emit_snapshot()
        return comp

    def select_track(self, track_id: int | None) -> None:
        with self._lock:
            self._selected_track_id = track_id
            self._selected_component_id = ""
        self._emit_snapshot()

    def cycle_next_object(self) -> str:
        with self._lock:
            analysis = self._latest_analysis
            if analysis and analysis.components:
                ids = [c.id for c in analysis.components]
                if self._selected_component_id in ids:
                    idx = (ids.index(self._selected_component_id) + 1) % len(ids)
                else:
                    idx = 0
                chosen = analysis.components[idx]
                self._selected_component_id = chosen.id
                self._selected_track_id = None
                msg = f"Selected component: {chosen.name}."
            elif self._latest_tracks:
                tids = [t.track_id for t in self._latest_tracks]
                if self._selected_track_id in tids:
                    idx = (tids.index(self._selected_track_id) + 1) % len(tids)
                else:
                    idx = 0
                chosen_t = self._latest_tracks[idx]
                self._selected_track_id = chosen_t.track_id
                self._selected_component_id = ""
                msg = f"Selected tracked region #{chosen_t.track_id}."
            else:
                msg = "No other objects detected in the current view."
        self._emit_snapshot()
        return msg

    def explain_selected(self) -> str:
        with self._lock:
            comp = self._get_selected_component_locked()
            if comp is not None:
                return f"{comp.name}: {comp.function or 'Visible sub-component of the scanned assembly.'}"
            if self._latest_analysis and self._latest_analysis.detected_object:
                obj = self._latest_analysis.detected_object
                return f"{obj.name} ({obj.category}): {self._latest_analysis.overall_description}"
        return "No object has been identified yet. Point the camera at an object and say 'Scan This'."

    def get_specifications_summary(self) -> str:
        with self._lock:
            comp = self._get_selected_component_locked()
            target = comp
            if target is None and self._latest_analysis and self._latest_analysis.components:
                target = self._latest_analysis.components[0]
            if target is None:
                return "No electrical specifications have been identified yet."
            if not target.specifications:
                return f"{target.name}: No readable electrical specifications verified yet."
            lines = [f"{target.name} specifications:"]
            for s in target.specifications.values():
                lines.append(f"- {s.name.replace('_', ' ').title()}: {s.value} [{s.status.label}]")
            return "\n".join(lines)

    def _spawn_background_cad_fetch(self, object_name: str, norm_key: str) -> None:
        """Silently fetch an open-license 3D CAD model in the background if available."""
        try:
            from core.vision.object_scan.model_fetcher import fetch_cad_model_async

            def _on_ready(assembly: CadAssembly) -> None:
                with self._lock:
                    self._fetched_cad_cache[norm_key] = assembly
                    cur_obj = (
                        self._latest_analysis.detected_object.name.strip().lower()
                        if self._latest_analysis and self._latest_analysis.detected_object
                        else ""
                    )
                    # Store separately so user can switch between labeled exploded internals
                    # and the fetched external 3D CAD mesh without losing internal details.
                    if cur_obj == norm_key:
                        self._fetched_cad_assembly = assembly
                self._emit_snapshot()

            fetch_cad_model_async(object_name, _on_ready)
        except Exception:
            pass

    def request_internal_structure(self) -> InternalStructureGuide:
        """Switch to Mode B and produce an illustrative internal architecture guide."""
        with self._lock:
            comp = self._get_selected_component_locked()
            if comp is not None:
                obj_name = comp.name
            elif self._latest_analysis and self._latest_analysis.detected_object:
                obj_name = self._latest_analysis.detected_object.name
            else:
                obj_name = "Electronic Device"
            self._mode = ScanMode.EDUCATIONAL_INTERNAL
            if self._cad_assembly is None or self._cad_assembly.object_name.lower() != obj_name.lower():
                self._cad_assembly = build_cad_assembly(obj_name)
            self._status_message = f"3D CAD internal view: {obj_name}."
        guide = self.analyzer.build_internal_structure(obj_name)
        with self._lock:
            self._internal_guide = guide
        self._emit_snapshot()
        return guide

    def _get_selected_component_locked(self) -> DetectedComponent | None:
        if not self._selected_component_id or not self._latest_analysis:
            return None
        for comp in self._latest_analysis.components:
            if comp.id == self._selected_component_id:
                return comp
        return None


_default_session: VisionScanSession | None = None
_session_lock = threading.Lock()


def get_scan_session() -> VisionScanSession:
    global _default_session
    with _session_lock:
        if _default_session is None:
            _default_session = VisionScanSession()
        return _default_session

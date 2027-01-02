"""Full-bleed JARVIS-inspired A.U.R.A. Vision Scan visor (PyQt6).

Design:
- Edge-to-edge LIVE camera feed with NO dedicated sidebar!
- Real-time optical-flow tracking keeps the glass circular targeting iris,
  component pointers, and holographic scan mesh locked tightly onto the moving
  object across camera angles.
- Detailed object anatomies, components, electrical specifications, and the
  illustrative internal cutaway float beside the live feed as sleek translucent,
  draggable holographic windows (toggleable with X / HOLO).
- Clicking any component selects it; clicking any object on the live video feed
  re-locks focus immediately onto that spot and triggers analysis.
- Thread-safe via Qt signals; never runs OpenCV or Gemini on the UI thread.
"""

from __future__ import annotations

import math
import queue
import threading
import time
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QPoint, QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QImage,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QRadialGradient,
)
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

import numpy as np

from core.vision.object_scan.annotation_engine import (
    OverlayAnnotation,
    build_overlay_annotations,
    hit_test_annotation,
)
from core.vision.object_scan.cad_blueprint import CadAssembly, build_cad_assembly
from core.vision.object_scan.connection_graph import ConnectionGraph, style_for_edge
from core.vision.object_scan.engineering_schema import EngineeringAssembly, EvidenceClass
from core.vision.object_scan.camera_manager import (
    CameraFrame,
    SUPPORTED_RESOLUTIONS,
    detect_available_cameras,
)
from core.vision.object_scan.models import (
    DetectedComponent,
    InternalStructureGuide,
    ScanMode,
    ScanState,
    VerificationStatus,
)
from core.vision.object_scan.privacy_manager import OBJECT_SCAN_PRIVACY_DISCLOSURE
from core.vision.object_scan.scan_session import (
    ScanSnapshot,
    VisionScanSession,
    get_scan_session,
)

# ── Visor Palette (A.U.R.A. default orange & black HUD theme) ───────────────
_BG_VOID = "#000000"
_PANEL = "#080604"
_PRI = "#ff9224"
_PRI_DIM = "#9a5416"
_PRI_GHO = "#2c1400"
_BORDER = "#5a341a"
_BORDER_A = "#8a4f22"
_ACC = "#ff6b00"
_AMBER = "#ffcc00"
_IRIS_RED = "#ff3355"
_EMERALD = "#00ff88"
_RED = "#ff3355"
_TEXT_HI = "#fff6ec"
_TEXT_MED = "#cf9a5c"
_TEXT_DIM = "#8a5a34"
_MONO = "Consolas"
_DISPLAY = "Segoe UI"

# Keep semantic aliases wired to the A.U.R.A. orange/gold palette
_CYAN = _PRI
_BLUE = _BORDER_A

_CAD_COLOR_MAP: dict[str, str] = {
    "#00e5ff": _PRI,
    "#38bdf8": _BORDER_A,
    "#7dd3fc": _TEXT_MED,
    "#0ea5e9": _PRI_DIM,
    "#ff9e2c": _AMBER,
    "#10b981": _EMERALD,
    "#ff4560": _RED,
    "#ff4d6d": _IRIS_RED,
}


def _theme_col(hex_col: str) -> QColor:
    """Map legacy cyan/blue CAD & graph colors to A.U.R.A.'s active HUD palette."""
    low = (hex_col or "").strip().lower()
    return QColor(_CAD_COLOR_MAP.get(low, hex_col or _PRI))


def _sync_palette_from_ui() -> None:
    """Sync module palette constants from `ui.C` if the main UI is loaded."""
    global _BG_VOID, _PRI, _PRI_DIM, _PRI_GHO, _BORDER, _BORDER_A, _ACC, _AMBER
    global _IRIS_RED, _EMERALD, _RED, _TEXT_HI, _TEXT_MED, _TEXT_DIM, _CYAN, _BLUE
    try:
        import sys
        ui_mod = sys.modules.get("ui")
        C = getattr(ui_mod, "C", None)
        if C is None:
            return
        _BG_VOID = getattr(C, "BG", _BG_VOID)
        _PRI = getattr(C, "PRI", _PRI)
        _PRI_DIM = getattr(C, "PRI_DIM", _PRI_DIM)
        _PRI_GHO = getattr(C, "PRI_GHO", _PRI_GHO)
        _BORDER = getattr(C, "BORDER", _BORDER)
        _BORDER_A = getattr(C, "BORDER_A", _BORDER_A)
        _ACC = getattr(C, "ACC", _ACC)
        _AMBER = getattr(C, "ACC2", _AMBER)
        _EMERALD = getattr(C, "GREEN", _EMERALD)
        _RED = getattr(C, "RED", _RED)
        _IRIS_RED = getattr(C, "RED", _IRIS_RED)
        _TEXT_HI = getattr(C, "WHITE", _TEXT_HI)
        _TEXT_MED = getattr(C, "TEXT_MED", _TEXT_MED)
        _TEXT_DIM = getattr(C, "TEXT_DIM", _TEXT_DIM)
        _CYAN = _PRI
        _BLUE = _BORDER_A
        _CAD_COLOR_MAP["#00e5ff"] = _PRI
        _CAD_COLOR_MAP["#38bdf8"] = _BORDER_A
        _CAD_COLOR_MAP["#7dd3fc"] = _TEXT_MED
        _CAD_COLOR_MAP["#0ea5e9"] = _PRI_DIM
        _CAD_COLOR_MAP["#ff9e2c"] = _AMBER
        _CAD_COLOR_MAP["#10b981"] = _EMERALD
        _CAD_COLOR_MAP["#ff4560"] = _RED
        _CAD_COLOR_MAP["#ff4d6d"] = _IRIS_RED
    except Exception:
        pass


_STATUS_COLORS: dict[VerificationStatus, str] = {
    VerificationStatus.VERIFIED_FROM_LABEL: _EMERALD,
    VerificationStatus.DECODED_FROM_MARKING: _PRI,
    VerificationStatus.IDENTIFIED_FROM_DOCS: _AMBER,
    VerificationStatus.ESTIMATED_FROM_APPEARANCE: _ACC,
    VerificationStatus.UNKNOWN: _TEXT_DIM,
}


def _pill_btn_style(accent: str = _PRI, *, filled: bool = False) -> str:
    c = QColor(accent)
    bg = f"rgba({c.red()},{c.green()},{c.blue()},46)" if filled else "#000000"
    bg_hover = f"rgba({c.red()},{c.green()},{c.blue()},68)"
    fg = _TEXT_HI if filled else accent
    return f"""
        QPushButton {{
            background: {bg};
            color: {fg};
            border: 1px solid rgba({c.red()},{c.green()},{c.blue()},165);
            border-radius: 0px;
            padding: 4px 10px;
            font-family: '{_MONO}', 'Courier New', monospace;
            font-size: 9px;
            font-weight: bold;
            letter-spacing: 1px;
        }}
        QPushButton:hover {{
            background: {bg_hover};
            color: {_TEXT_HI};
            border: 1px solid {accent};
        }}
        QPushButton:pressed {{
            background: rgba({c.red()},{c.green()},{c.blue()},110);
        }}
    """


class _FloatingHoloWindow(QFrame):
    """Translucent, draggable angular A.U.R.A. HUD telemetry panel."""

    def __init__(
        self,
        title: str,
        accent: str = _PRI,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._accent = accent
        self._drag_origin: QPoint | None = None
        self.user_moved = False
        c = QColor(accent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            _FloatingHoloWindow {{
                background: rgba(6, 4, 2, 226);
                border: 1px solid rgba({c.red()},{c.green()},{c.blue()},135);
                border-top: 2px solid {accent};
                border-radius: 0px;
            }}
        """)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(9, 6, 9, 8)
        outer.setSpacing(5)

        hdr = QHBoxLayout()
        hdr.setSpacing(6)
        self._dot = QLabel("◈")
        self._dot.setStyleSheet(f"color: {accent}; background: transparent; border: none; font-size: 9px;")
        self._title_lbl = QLabel(title)
        self._title_lbl.setFont(QFont(_MONO, 8, QFont.Weight.Bold))
        self._title_lbl.setStyleSheet(f"color: {accent}; background: transparent; border: none; letter-spacing: 1.5px;")
        self._drag_hint = QLabel("⋮⋮")
        self._drag_hint.setStyleSheet(f"color: {_TEXT_DIM}; background: transparent; border: none; font-size: 9px;")
        self._drag_hint.setCursor(Qt.CursorShape.OpenHandCursor)
        hdr.addWidget(self._dot)
        hdr.addWidget(self._title_lbl)
        hdr.addStretch(1)
        hdr.addWidget(self._drag_hint)
        outer.addLayout(hdr)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"background: rgba({c.red()},{c.green()},{c.blue()},90); max-height: 1px; border: none;")
        outer.addWidget(sep)

        self.body = QVBoxLayout()
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(4)
        outer.addLayout(self.body)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        p = QPainter(self)
        acc = QColor(self._accent)
        p.setPen(QPen(acc, 1.8))
        r = self.rect().adjusted(0, 0, -1, -1)
        p.drawLine(r.left(), r.top(), r.left() + 12, r.top())
        p.drawLine(r.right() - 12, r.bottom(), r.right(), r.bottom())
        p.drawLine(r.right(), r.bottom() - 12, r.right(), r.bottom())
        p.end()

    def mousePressEvent(self, event: QMouseEvent | None) -> None:
        if event is not None and event.button() == Qt.MouseButton.LeftButton and event.position().y() <= 26:
            self._drag_origin = event.globalPosition().toPoint() - self.pos()
            self.raise_()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent | None) -> None:
        if event is not None and self._drag_origin is not None and self.parentWidget() is not None:
            new_pos = event.globalPosition().toPoint() - self._drag_origin
            pw, ph = self.parentWidget().width(), self.parentWidget().height()
            nx = max(8, min(pw - self.width() - 8, new_pos.x()))
            ny = max(50, min(ph - self.height() - 56, new_pos.y()))
            self.move(nx, ny)
            self.user_moved = True
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent | None) -> None:
        self._drag_origin = None
        super().mouseReleaseEvent(event)


def _render_cad_assembly_3d(
    p: QPainter,
    rect: QRectF,
    assembly: CadAssembly,
    yaw: float,
    pitch: float,
    *,
    explode: float = 0.0,
    zoom: float = 1.0,
    pan_px: tuple[float, float] = (0.0, 0.0),
    highlighted_part: str = "",
    hidden_names: set[str] | None = None,
    hide_shells: bool = False,
) -> tuple[list[tuple[Any, QPointF]], dict[str, QPointF]]:
    """Fast vectorized 3D perspective renderer for holographic engineering CAD models.

    Returns ``([(CadPart, projected_2d_anchor), ...], {comp_id: projected_2d_anchor})``
    so both callout leader lines and 3D connection-graph edges lock onto the exact
    rotating physical 3D sub-assemblies!
    """
    p.save()
    p.setClipRect(rect)
    cx = rect.center().x() + pan_px[0]
    cy = rect.center().y() + pan_px[1]
    scale = min(rect.width(), rect.height()) * 0.44 * max(0.45, min(2.8, zoom))
    dist = 4.2
    focal = 3.2

    cyaw, syaw = math.cos(yaw), math.sin(yaw)
    cp, sp = math.cos(pitch), math.sin(pitch)
    Ry = np.array([[cyaw, 0.0, syaw], [0.0, 1.0, 0.0], [-syaw, 0.0, cyaw]], dtype=np.float32)
    Rx = np.array([[1.0, 0.0, 0.0], [0.0, cp, -sp], [0.0, sp, cp]], dtype=np.float32)
    R = Rx @ Ry

    projected_parts = []
    anchors_2d: list[tuple[Any, QPointF]] = []
    comp_anchors_2d: dict[str, QPointF] = {}
    exp = max(0.0, min(1.8, float(explode)))
    hidden = hidden_names or set()

    for part in assembly.parts:
        if len(part.vertices) == 0:
            continue
        is_hidden = part.name in hidden or (hide_shells and part.layer == "shell")
        offset = np.array(part.explode_dir, dtype=np.float32) * exp
        anc = (np.array(part.anchor, dtype=np.float32) + offset) @ R.T
        az = max(0.4, dist - float(anc[2]))
        ap = focal / az
        pt2d = QPointF(cx + float(anc[0]) * ap * scale, cy - float(anc[1]) * ap * scale)
        anchors_2d.append((part, pt2d))
        if part.components:
            comp_anchors_2d[part.components[0]] = pt2d

        if is_hidden:
            continue

        v_rot = (part.vertices + offset) @ R.T
        z_cam = np.maximum(0.4, dist - v_rot[:, 2])
        persp = focal / z_cam
        sx = cx + v_rot[:, 0] * persp * scale
        sy = cy - v_rot[:, 1] * persp * scale
        mean_z = float(np.mean(v_rot[:, 2]))
        projected_parts.append((mean_z, part, sx, sy, v_rot[:, 2]))

    projected_parts.sort(key=lambda item: item[0])

    for _mz, part, sx, sy, _zvals in projected_parts:
        base_col = _theme_col(part.color)
        is_hl = bool(highlighted_part and part.name == highlighted_part)
        is_dim = bool(highlighted_part and not is_hl)
        is_shell = part.layer == "shell"

        if part.faces is not None and len(part.faces) > 0:
            face_alpha = 52 if is_hl else (8 if is_dim else (14 if is_shell else 26))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(base_col.red(), base_col.green(), base_col.blue(), face_alpha))
            f_arr = part.faces if len(part.faces) <= 400 else part.faces[::2]
            for f0, f1, f2 in f_arr:
                poly = QPolygonF([
                    QPointF(float(sx[f0]), float(sy[f0])),
                    QPointF(float(sx[f1]), float(sy[f1])),
                    QPointF(float(sx[f2]), float(sy[f2])),
                ])
                p.drawPolygon(poly)

        p.setBrush(Qt.BrushStyle.NoBrush)
        edge_alpha = 250 if is_hl else (55 if is_dim else (130 if is_shell else 215))
        edge_col = QColor(_TEXT_HI) if is_hl else QColor(base_col.red(), base_col.green(), base_col.blue(), edge_alpha)
        lw = 1.9 if is_hl else (0.9 if is_shell else 1.25)
        p.setPen(QPen(edge_col, lw))
        for e0, e1 in part.edges:
            p.drawLine(QPointF(float(sx[e0]), float(sy[e0])), QPointF(float(sx[e1]), float(sy[e1])))

    p.restore()
    return anchors_2d, comp_anchors_2d


def _draw_wireframe_cutaway(
    p: QPainter,
    box: QRectF,
    object_name: str,
    phase: float,
    *,
    assembly: CadAssembly | None = None,
    is_3d: bool = False,
) -> None:
    """Render a real rotating 3D engineering CAD assembly inside any visor rect."""
    cad = assembly if assembly is not None else build_cad_assembly(object_name)
    yaw = phase * 0.65
    pitch = 0.34 + 0.08 * math.sin(phase * 0.4)
    explode = 0.25 if not is_3d else 0.55
    _render_cad_assembly_3d(p, box, cad, yaw=yaw, pitch=pitch, explode=explode, zoom=1.08)


class _VisorCanvas(QWidget):
    """Edge-to-edge live camera viewport with real-time optical-flow iris & cutaway."""

    annotation_clicked = pyqtSignal(str, object)  # (component_id, track_id or None)
    focus_point_clicked = pyqtSignal(float, float)  # normalized (nx, ny) to re-lock object!

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.CrossCursor)

        self._pixmap: QPixmap | None = None
        self._snapshot: ScanSnapshot | None = None
        self._annotations: list[OverlayAnnotation] = []
        self._image_rect: QRectF = QRectF()
        self._phase: float = 0.0
        self._scan_pos: float = 0.0
        self._show_hologram: bool = True
        self._last_bgr_ref = None

        # Fast-tracking iris interpolation state (glides tightly onto LIVE tracked boxes!)
        self._iris_nx: float = 0.5
        self._iris_ny: float = 0.5
        self._iris_nr: float = 0.14
        self._iris_active: bool = False

    def set_hologram_visible(self, visible: bool) -> None:
        self._show_hologram = bool(visible)
        self.update()

    def set_frame(self, cf: CameraFrame) -> None:
        bgr = cf.image
        if bgr is None or bgr.size == 0:
            return
        h, w = bgr.shape[:2]
        rgb = bgr[..., ::-1].copy()
        qimg = QImage(rgb.data, w, h, w * 3, QImage.Format.Format_RGB888)
        self._pixmap = QPixmap.fromImage(qimg)
        self._last_bgr_ref = bgr
        self.update()

    def clear_frame(self) -> None:
        self._pixmap = None
        self._last_bgr_ref = None
        self._annotations = []
        self.update()

    def set_snapshot(self, snap: ScanSnapshot) -> None:
        self._snapshot = snap
        self.update()

    def tick_animation(self, dt: float) -> None:
        self._phase = (self._phase + dt * 1.05) % (math.tau * 200.0)
        self._scan_pos = (self._scan_pos + dt * 0.48) % 1.0

        # Track the REAL-TIME optical-flow box immediately (zero stale lag!)
        tx, ty, tr = 0.5, 0.5, 0.13
        locked = False
        snap = self._snapshot
        if snap is not None:
            target_box = None
            if snap.selected_component_id:
                target_box = snap.tracked_component_boxes.get(snap.selected_component_id)
                if target_box is None and snap.analysis and snap.analysis.ok:
                    for c in snap.analysis.components:
                        if c.id == snap.selected_component_id and c.box is not None and c.box.is_valid:
                            target_box = c.box
                            break
            if target_box is None and snap.tracked_object_box is not None and snap.tracked_object_box.is_valid:
                target_box = snap.tracked_object_box
            elif target_box is None and snap.analysis and snap.analysis.ok and snap.analysis.detected_object:
                ob = snap.analysis.detected_object.box
                if ob is not None and ob.is_valid:
                    target_box = ob
            if target_box is not None:
                tx, ty = target_box.center
                tr = max(0.09, min(0.28, max(target_box.width, target_box.height) * 0.54))
                locked = True

        # Crisp responsive tracking lerp (snaps tightly as the remote moves!)
        lerp = min(1.0, dt * 18.0)
        self._iris_nx += (tx - self._iris_nx) * lerp
        self._iris_ny += (ty - self._iris_ny) * lerp
        self._iris_nr += (tr - self._iris_nr) * lerp
        self._iris_active = locked

        if self.isVisible():
            self.update()

    def latest_bgr(self):
        return self._last_bgr_ref

    def mousePressEvent(self, event: QMouseEvent | None) -> None:
        if event is None or event.button() != Qt.MouseButton.LeftButton:
            return
        if self._image_rect.isEmpty():
            return
        pos = event.position()
        rx = pos.x() - self._image_rect.x()
        ry = pos.y() - self._image_rect.y()
        if rx < 0 or ry < 0 or rx > self._image_rect.width() or ry > self._image_rect.height():
            return
        if self._annotations:
            hit = hit_test_annotation(self._annotations, int(rx), int(ry))
            if hit is not None and hit.component_id:
                self.annotation_clicked.emit(hit.component_id, hit.track_id)
                return
        # Click anywhere else on live feed to immediately FOCUS/LOCK optical flow there!
        nx = max(0.0, min(1.0, rx / max(1.0, self._image_rect.width())))
        ny = max(0.0, min(1.0, ry / max(1.0, self._image_rect.height())))
        self.focus_point_clicked.emit(nx, ny)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        rect = QRectF(self.rect())
        p.fillRect(rect, QColor(_BG_VOID))

        snap = self._snapshot
        is_live = snap is not None and snap.camera_connected and self._pixmap is not None

        if is_live and self._pixmap is not None:
            # Edge-to-edge live feed (cover-fit / crisp full bleed preserving aspect)
            pw, ph = self._pixmap.width(), self._pixmap.height()
            scale = min(rect.width() / max(1, pw), rect.height() / max(1, ph))
            dw, dh = pw * scale, ph * scale
            dx = rect.x() + (rect.width() - dw) * 0.5
            dy = rect.y() + (rect.height() - dh) * 0.5
            self._image_rect = QRectF(dx, dy, dw, dh)
            p.drawPixmap(self._image_rect.toRect(), self._pixmap)

            # Subtle dark glass edge vignette
            vig = QRadialGradient(self._image_rect.center(), max(dw, dh) * 0.65)
            vig.setColorAt(0.0, QColor(0, 0, 0, 0))
            vig.setColorAt(0.75, QColor(12, 6, 2, 24))
            vig.setColorAt(1.0, QColor(0, 0, 0, 165))
            p.fillRect(self._image_rect, vig)

            # Build real-time tracked annotations
            self._annotations = build_overlay_annotations(
                viewport_w=int(dw),
                viewport_h=int(dh),
                analysis=snap.analysis if snap else None,
                tracks=snap.tracks if snap else None,
                tracked_object_box=snap.tracked_object_box if snap else None,
                tracked_component_boxes=snap.tracked_component_boxes if snap else None,
                selected_component_id=snap.selected_component_id if snap else "",
                selected_track_id=snap.selected_track_id if snap else None,
                show_candidates=True,
            )

            # Subtle volumetric holographic mesh scan sweep inside the locked object box!
            self._draw_object_holo_mesh(p, self._image_rect, snap)

            # Global faint optical sweep beam while actively analyzing
            if snap and snap.analyzing:
                self._draw_scan_sweep(p, self._image_rect)

            # Hollow corner-bracket annotations tethered to real-time tracked coords
            self._draw_annotations(p, self._image_rect, self._annotations)

            # Signature glass circular targeting iris glued to the live tracked object
            iris_center = QPointF(dx + self._iris_nx * dw, dy + self._iris_ny * dh)
            iris_radius = self._iris_nr * min(dw, dh)
            self._draw_target_iris(p, iris_center, iris_radius, snap)

            # Floating holographic internal cutaway card beside the feed with leader line
            if self._show_hologram and snap and snap.analysis and snap.analysis.ok and snap.analysis.detected_object:
                self._draw_floating_hologram_card(p, self._image_rect, iris_center, iris_radius, snap)
        else:
            self._image_rect = rect
            self._annotations = []
            self._draw_grid(p, rect)
            self._draw_target_iris(p, rect.center(), min(rect.width(), rect.height()) * 0.13, snap)
            self._draw_standby_view(p, rect, snap)

        self._draw_visor_perimeter(p, rect.adjusted(4, 4, -4, -4))
        p.end()

    def _draw_grid(self, p: QPainter, rect: QRectF) -> None:
        p.save()
        pri = QColor(_PRI)
        pri.setAlpha(18)
        p.setPen(QPen(pri, 1))
        for x in range(0, int(rect.width()), 40):
            p.drawLine(x, 0, x, int(rect.height()))
        for y in range(0, int(rect.height()), 40):
            p.drawLine(0, y, int(rect.width()), y)
        p.restore()

    def _draw_object_holo_mesh(self, p: QPainter, area: QRectF, snap: ScanSnapshot | None) -> None:
        """Volumetric orange micro-grid & sweeping laser line inside the locked object."""
        if snap is None or snap.tracked_object_box is None or not snap.tracked_object_box.is_valid:
            return
        x, y, w, h = snap.tracked_object_box.to_pixels(int(area.width()), int(area.height()))
        r = QRectF(area.x() + x, area.y() + y, w, h)
        if r.width() < 20 or r.height() < 20:
            return

        pri = QColor(_PRI)
        hi = QColor(_TEXT_HI)
        p.save()
        p.setClipRect(r)
        # Fine holographic scan grid inside the target object only
        p.setPen(QPen(QColor(pri.red(), pri.green(), pri.blue(), 34 if snap.analyzing else 20), 1))
        step = 18
        gx = r.left()
        while gx < r.right():
            p.drawLine(QPointF(gx, r.top()), QPointF(gx, r.bottom()))
            gx += step
        gy = r.top()
        while gy < r.bottom():
            p.drawLine(QPointF(r.left(), gy), QPointF(r.right(), gy))
            gy += step

        # Animated horizontal volumetric laser plane sweeping up & down the object
        ly = r.top() + (0.5 + 0.5 * math.sin(self._phase * 2.6)) * r.height()
        grad = QLinearGradient(0, ly - 22, 0, ly + 2)
        grad.setColorAt(0.0, QColor(pri.red(), pri.green(), pri.blue(), 0))
        grad.setColorAt(0.85, QColor(pri.red(), pri.green(), pri.blue(), 48 if snap.analyzing else 28))
        grad.setColorAt(1.0, QColor(hi.red(), hi.green(), hi.blue(), 165 if snap.analyzing else 95))
        p.fillRect(QRectF(r.left(), ly - 22, r.width(), 24), grad)
        p.setPen(QPen(QColor(pri.red(), pri.green(), pri.blue(), 185 if snap.analyzing else 110), 1.2))
        p.drawLine(QPointF(r.left(), ly), QPointF(r.right(), ly))
        p.restore()

    def _draw_scan_sweep(self, p: QPainter, area: QRectF) -> None:
        pri = QColor(_PRI)
        hi = QColor(_TEXT_HI)
        p.save()
        sy = area.top() + self._scan_pos * area.height()
        grad = QLinearGradient(0, sy - 38, 0, sy + 2)
        grad.setColorAt(0.0, QColor(pri.red(), pri.green(), pri.blue(), 0))
        grad.setColorAt(0.88, QColor(pri.red(), pri.green(), pri.blue(), 34))
        grad.setColorAt(1.0, QColor(hi.red(), hi.green(), hi.blue(), 125))
        p.fillRect(QRectF(area.left(), sy - 38, area.width(), 40), grad)
        p.restore()

    def _draw_target_iris(
        self,
        p: QPainter,
        center: QPointF,
        radius: float,
        snap: ScanSnapshot | None,
    ) -> None:
        p.save()
        p.setBrush(Qt.BrushStyle.NoBrush)
        r = max(42.0, min(145.0, radius))
        analyzing = bool(snap and snap.analyzing)
        locked = self._iris_active
        pri = QColor(_PRI)
        hi = QColor(_TEXT_HI)
        ring_col = QColor(_AMBER if analyzing else (_IRIS_RED if locked else _PRI))

        halo = QRadialGradient(center, r * 1.15)
        halo.setColorAt(0.0, QColor(pri.red(), pri.green(), pri.blue(), 8))
        halo.setColorAt(0.70, QColor(ring_col.red(), ring_col.green(), ring_col.blue(), 16 if locked else 7))
        halo.setColorAt(0.92, QColor(ring_col.red(), ring_col.green(), ring_col.blue(), 48 if locked else 18))
        halo.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(halo))
        p.drawEllipse(center, r * 1.15, r * 1.15)
        p.setBrush(Qt.BrushStyle.NoBrush)

        outer_r = r * 1.12
        deg_rot = self._phase * 22.0
        p.setPen(QPen(QColor(ring_col.red(), ring_col.green(), ring_col.blue(), 135), 1.0))
        for i in range(36):
            ang = math.radians(deg_rot + i * 10.0)
            tl = 8.0 if i % 9 == 0 else (4.5 if i % 3 == 0 else 2.2)
            p.drawLine(
                QPointF(center.x() + math.cos(ang) * outer_r, center.y() + math.sin(ang) * outer_r),
                QPointF(center.x() + math.cos(ang) * (outer_r + tl), center.y() + math.sin(ang) * (outer_r + tl)),
            )

        shutter_rect = QRectF(center.x() - r * 0.94, center.y() - r * 0.94, r * 1.88, r * 1.88)
        p.setPen(QPen(QColor(ring_col.red(), ring_col.green(), ring_col.blue(), 165 if locked else 100), 3.6))
        for start in (0, 120, 240):
            p.drawArc(shutter_rect, int((deg_rot * 1.4 + start) * 16), 70 * 16)

        inner_r = r * 0.70
        p.setPen(QPen(QColor(pri.red(), pri.green(), pri.blue(), 205), 1.4))
        p.drawEllipse(center, inner_r, inner_r)

        mid_r = r * 0.82
        p.setPen(QPen(QColor(hi.red(), hi.green(), hi.blue(), 130), 1.0, Qt.PenStyle.DashLine))
        mid_rect = QRectF(center.x() - mid_r, center.y() - mid_r, mid_r * 2, mid_r * 2)
        p.drawArc(mid_rect, int((-deg_rot * 2.1) * 16), 125 * 16)
        p.drawArc(mid_rect, int((-deg_rot * 2.1 + 180) * 16), 125 * 16)

        gap = 6.0
        cl = inner_r * 0.50
        p.setPen(QPen(QColor(hi.red(), hi.green(), hi.blue(), 170), 1.0))
        p.drawLine(QPointF(center.x() - cl, center.y()), QPointF(center.x() - gap, center.y()))
        p.drawLine(QPointF(center.x() + gap, center.y()), QPointF(center.x() + cl, center.y()))
        p.drawLine(QPointF(center.x(), center.y() - cl), QPointF(center.x(), center.y() - gap))
        p.drawLine(QPointF(center.x(), center.y() + gap), QPointF(center.x(), center.y() + cl))
        p.restore()

    def _draw_annotations(
        self,
        p: QPainter,
        area: QRectF,
        annotations: list[OverlayAnnotation],
    ) -> None:
        ox, oy = area.x(), area.y()
        label_font = QFont(_MONO, 8, QFont.Weight.Bold)
        sub_font = QFont(_MONO, 7)

        # Track placed callout rects so sibling component pills NEVER overlap!
        placed_pills: list[QRectF] = []
        for ann in annotations:
            p.save()
            p.setBrush(Qt.BrushStyle.NoBrush)
            bx, by, bw, bh = ann.box_px
            rx, ry = ox + bx, oy + by
            if ann.accent_role == "selected":
                color = QColor(_PRI)
                lw = 2.0
            elif ann.accent_role == "verified":
                color = QColor(_EMERALD)
                lw = 1.6
            elif ann.accent_role == "primary":
                color = QColor(_AMBER)
                lw = 1.3
            elif ann.accent_role == "candidate":
                tm = QColor(_TEXT_MED)
                tm.setAlpha(135)
                color = tm
                lw = 1.0
            else:
                color = QColor(_ACC)
                lw = 1.5

            if ann.selected:
                ps = QColor(_PRI)
                ps.setAlpha(24)
                p.fillRect(QRectF(rx, ry, bw, bh), ps)

            p.setBrush(Qt.BrushStyle.NoBrush)
            if ann.accent_role == "candidate":
                p.setPen(QPen(color, 1.0, Qt.PenStyle.DotLine))
                p.drawRect(QRectF(rx, ry, bw, bh))
            elif ann.accent_role != "primary":
                soft = QColor(color)
                soft.setAlpha(75)
                p.setPen(QPen(soft, 0.9))
                p.drawRect(QRectF(rx, ry, bw, bh))

            clen = max(6.0, min(18.0, min(bw, bh) * 0.28))
            p.setPen(QPen(color, lw))
            p.drawLine(QPointF(rx, ry), QPointF(rx + clen, ry))
            p.drawLine(QPointF(rx, ry), QPointF(rx, ry + clen))
            p.drawLine(QPointF(rx + bw - clen, ry), QPointF(rx + bw, ry))
            p.drawLine(QPointF(rx + bw, ry), QPointF(rx + bw, ry + clen))
            p.drawLine(QPointF(rx, ry + bh - clen), QPointF(rx, ry + bh))
            p.drawLine(QPointF(rx, ry + bh), QPointF(rx + clen, ry + bh))
            p.drawLine(QPointF(rx + bw - clen, ry + bh), QPointF(rx + bw, ry + bh))
            p.drawLine(QPointF(rx + bw, ry + bh - clen), QPointF(rx + bw, ry + bh))

            if ann.accent_role == "primary":
                p.restore()
                continue

            mx, my = ox + ann.marker_px[0], oy + ann.marker_px[1]
            cx, cy = ox + ann.callout_anchor_px[0], oy + ann.callout_anchor_px[1]
            if ann.accent_role != "candidate":
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QBrush(color))
                p.drawEllipse(QPointF(mx, my), 2.8, 2.8)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(QColor(color.red(), color.green(), color.blue(), 190), 1.0))
                p.drawLine(QPointF(mx, my), QPointF(cx, cy))

            tag_title = ann.label.upper()[:24]
            tag_sub = ann.subtitle[:24]
            p.setFont(label_font)
            tw1 = p.fontMetrics().horizontalAdvance(tag_title)
            p.setFont(sub_font)
            tw2 = p.fontMetrics().horizontalAdvance(tag_sub)
            tag_w = max(tw1, tw2) + 16
            tag_h = 28 if tag_sub else 17

            tx = cx
            ty = cy - tag_h * 0.5
            if tx + tag_w > area.right() - 10:
                tx = max(area.left() + 10, rx - tag_w - 10)
            ty = max(area.top() + 56, min(area.bottom() - tag_h - 60, ty))

            tag_rect = QRectF(tx, ty, tag_w, tag_h)
            for _ in range(5):
                if not any(tag_rect.intersects(prev) for prev in placed_pills):
                    break
                next_y = tag_rect.top() + tag_h + 6
                if next_y + tag_h > area.bottom() - 60:
                    next_y = max(area.top() + 56, tag_rect.top() - tag_h - 6)
                tag_rect.moveTop(next_y)
            placed_pills.append(tag_rect)
            tx, ty = tag_rect.left(), tag_rect.top()
            p.fillRect(tag_rect, QColor(6, 4, 2, 218))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(color.red(), color.green(), color.blue(), 175), 1.0))
            p.drawRect(tag_rect)
            p.fillRect(QRectF(tx, ty, 3, tag_h), color)

            p.setFont(label_font)
            p.setPen(QColor(_TEXT_HI))
            p.drawText(QRectF(tx + 7, ty + 2, tag_w - 10, 13), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, tag_title)
            if tag_sub:
                p.setFont(sub_font)
                p.setPen(color)
                p.drawText(QRectF(tx + 7, ty + 14, tag_w - 10, 12), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, tag_sub)
            p.restore()

    def _draw_floating_hologram_card(
        self,
        p: QPainter,
        area: QRectF,
        iris_center: QPointF,
        iris_radius: float,
        snap: ScanSnapshot,
    ) -> None:
        obj = snap.analysis.detected_object if snap.analysis else None
        if obj is None:
            return
        card_w = min(230.0, max(180.0, area.width() * 0.19))
        card_h = min(236.0, max(188.0, area.height() * 0.34))

        # Always dock cutaway cleanly on the LEFT edge beside the live feed — keeping
        # the center tracking zone and component callout labels 100% unobstructed!
        tx = area.left() + 18.0
        ty = max(62.0, area.bottom() - card_h - 76.0)
        card = QRectF(tx, ty, card_w, card_h)

        p.save()
        # Crisp diagonal leader line from tracked iris directly to floating cutaway card
        card_on_left = card.center().x() < iris_center.x()
        edge_x = card.right() if card_on_left else card.left()
        elbow_x = edge_x + 26.0 if card_on_left else edge_x - 26.0
        angle = math.atan2(card.top() + 30.0 - iris_center.y(), edge_x - iris_center.x())
        start_pt = QPointF(
            iris_center.x() + math.cos(angle) * (iris_radius * 1.12),
            iris_center.y() + math.sin(angle) * (iris_radius * 1.12),
        )
        path = QPainterPath(start_pt)
        path.lineTo(QPointF(elbow_x, card.top() + 30.0))
        path.lineTo(QPointF(edge_x, card.top() + 30.0))
        pri = QColor(_PRI)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(pri.red(), pri.green(), pri.blue(), 200), 1.2))
        p.drawPath(path)

        p.fillRect(card, QColor(6, 4, 2, 212))
        p.setPen(QPen(QColor(pri.red(), pri.green(), pri.blue(), 135), 1.0))
        p.drawRect(card)
        p.setPen(QPen(pri, 2.0))
        p.drawLine(QPointF(card.left(), card.top()), QPointF(card.left() + 14, card.top()))
        p.drawLine(QPointF(card.left(), card.top()), QPointF(card.left(), card.top() + 14))
        p.drawLine(QPointF(card.right() - 14, card.bottom()), QPointF(card.right(), card.bottom()))
        p.drawLine(QPointF(card.right(), card.bottom() - 14), QPointF(card.right(), card.bottom()))

        p.setFont(QFont(_MONO, 8, QFont.Weight.Bold))
        p.setPen(pri)
        p.drawText(QRectF(card.left() + 10, card.top() + 6, card.width() - 20, 15), Qt.AlignmentFlag.AlignLeft, "INTERNAL ANATOMY")
        p.setFont(QFont(_MONO, 6))
        p.setPen(QColor(_AMBER))
        p.drawText(QRectF(card.left() + 10, card.top() + 20, card.width() - 20, 12), Qt.AlignmentFlag.AlignLeft, "ILLUSTRATIVE · NOT LIVE X-RAY")
        p.setPen(QPen(QColor(pri.red(), pri.green(), pri.blue(), 70), 1))
        p.drawLine(QPointF(card.left() + 8, card.top() + 34), QPointF(card.right() - 8, card.top() + 34))

        schem_rect = QRectF(card.left() + 8, card.top() + 36, card.width() - 16, card.height() - 74)
        _draw_wireframe_cutaway(p, schem_rect, obj.name, self._phase, assembly=snap.cad_assembly, is_3d=False)

        cad = snap.cad_assembly
        p.setPen(QPen(QColor(pri.red(), pri.green(), pri.blue(), 60), 1))
        p.drawLine(QPointF(card.left() + 8, card.bottom() - 34), QPointF(card.right() - 8, card.bottom() - 34))
        p.setFont(QFont(_DISPLAY, 7))
        p.setPen(QColor(_TEXT_MED))
        if cad is not None and cad.parts:
            names = " · ".join(pt.name.split()[0] for pt in cad.parts[:4])
            footer_txt = f"{cad.source_label}: {names}"
        else:
            footer_txt = "Click 3D INTERNALS to orbit & explode."
        p.drawText(
            QRectF(card.left() + 10, card.bottom() - 32, card.width() - 20, 28),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap,
            footer_txt,
        )
        p.restore()

    def _draw_standby_view(self, p: QPainter, rect: QRectF, snap: ScanSnapshot | None) -> None:
        p.save()
        title = "OPTICAL SENSOR STANDBY"
        detail = "Click SCAN or say \"Scan This\" to activate the live camera feed."
        col = QColor(_CYAN)
        if snap is not None:
            if snap.state == ScanState.INITIALIZING:
                title = "INITIALIZING OPTICAL SENSOR…"
                detail = "Negotiating camera feed and real-time tracking pipeline."
                col = QColor(_BLUE)
            elif snap.state == ScanState.ERROR:
                title = "CAMERA UNAVAILABLE"
                detail = snap.last_error or "Check camera connection and Vision Settings."
                col = QColor(_RED)
            elif snap.state == ScanState.STOPPED:
                title = "SCANNER DEACTIVATED"
                detail = "Camera resources released. Press SCAN to reactivate."
                col = QColor(_TEXT_MED)
        c = rect.center()
        p.setFont(QFont(_MONO, 12, QFont.Weight.Bold))
        p.setPen(col)
        p.drawText(QRectF(rect.left() + 24, c.y() + 86, rect.width() - 48, 26), Qt.AlignmentFlag.AlignCenter, title)
        p.setFont(QFont(_DISPLAY, 10))
        p.setPen(QColor(_TEXT_MED))
        p.drawText(QRectF(rect.left() + 40, c.y() + 114, rect.width() - 80, 42), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, detail)
        p.restore()

    def _draw_visor_perimeter(self, p: QPainter, rect: QRectF) -> None:
        pri = QColor(_PRI)
        p.save()
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(pri.red(), pri.green(), pri.blue(), 155), 1.6))
        L = 22.0
        p.drawLine(QPointF(rect.left(), rect.top()), QPointF(rect.left() + L, rect.top()))
        p.drawLine(QPointF(rect.left(), rect.top()), QPointF(rect.left(), rect.top() + L))
        p.drawLine(QPointF(rect.right() - L, rect.top()), QPointF(rect.right(), rect.top()))
        p.drawLine(QPointF(rect.right(), rect.top()), QPointF(rect.right(), rect.top() + L))
        p.drawLine(QPointF(rect.left(), rect.bottom() - L), QPointF(rect.left(), rect.bottom()))
        p.drawLine(QPointF(rect.left(), rect.bottom()), QPointF(rect.left() + L, rect.bottom()))
        p.drawLine(QPointF(rect.right() - L, rect.bottom()), QPointF(rect.right(), rect.bottom()))
        p.drawLine(QPointF(rect.right(), rect.bottom() - L), QPointF(rect.right(), rect.bottom()))
        p.restore()


class _InternalStructureWidget(QWidget):
    """Mode B — Interactive 3D Engineering CAD Hologram with connection graph, orbit/pan/zoom, explode & visibility."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._guide: InternalStructureGuide | None = None
        self._cad: CadAssembly | None = None
        self._fetched_cad: CadAssembly | None = None
        self._engineering: EngineeringAssembly | None = None
        self._graph = ConnectionGraph()
        self._use_fetched = False
        self._phase: float = 0.0
        self._yaw: float = 0.55
        self._pitch: float = 0.36
        self._zoom: float = 1.05
        self._pan_x: float = 0.0
        self._pan_y: float = 0.0
        self._explode: float = 0.45
        self._auto_orbit: bool = True
        self._drag_pos: QPoint | None = None
        self._pan_mode: bool = False
        self._highlighted_part: str = ""
        self._hide_shells: bool = False
        self._show_connections: bool = True
        self._show_labels: bool = True
        self._power_flow: bool = False
        self._hidden_comp_ids: frozenset[str] = frozenset()
        self._side_card_rects: list[tuple[str, QRectF]] = []
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.OpenHandCursor)

    def set_guide(self, guide: InternalStructureGuide | None) -> None:
        self._guide = guide
        self.update()

    def set_cad(
        self,
        cad: CadAssembly | None,
        fetched: CadAssembly | None = None,
        engineering: EngineeringAssembly | None = None,
        *,
        highlighted: str = "",
        show_connections: bool = True,
        power_flow: bool = False,
        hidden_ids: frozenset[str] = frozenset(),
    ) -> None:
        self._cad = cad
        self._fetched_cad = fetched
        if engineering is not None and engineering is not self._engineering:
            self._engineering = engineering
            self._graph.load(engineering)
        if highlighted:
            self._highlighted_part = highlighted
        self._show_connections = show_connections
        self._power_flow = power_flow
        self._hidden_comp_ids = hidden_ids
        if fetched is None:
            self._use_fetched = False
        self.update()

    def reset_camera(self) -> None:
        self._yaw = 0.55
        self._pitch = 0.36
        self._zoom = 1.05
        self._pan_x = 0.0
        self._pan_y = 0.0
        self._auto_orbit = True
        self.update()

    def toggle_explode(self) -> None:
        self._explode = 0.0 if self._explode > 0.5 else 0.90
        self.update()

    def set_explode(self, val: float) -> None:
        self._explode = max(0.0, min(1.5, float(val)))
        self.update()

    def toggle_shells(self) -> None:
        self._hide_shells = not self._hide_shells
        self.update()

    def toggle_labels(self) -> None:
        self._show_labels = not self._show_labels
        self.update()

    def toggle_source(self) -> None:
        if self._fetched_cad is not None:
            self._use_fetched = not self._use_fetched
            self.update()

    def active_assembly(self) -> CadAssembly | None:
        if self._use_fetched and self._fetched_cad is not None:
            return self._fetched_cad
        if self._cad is not None:
            return self._cad
        if self._guide is not None:
            return build_cad_assembly(self._guide.object_name)
        return None

    def tick_animation(self, dt: float) -> None:
        self._phase = (self._phase + dt * 0.85) % (math.tau * 200.0)
        if self._auto_orbit and self._drag_pos is None:
            self._yaw = (self._yaw + dt * 0.40) % math.tau
        if self.isVisible():
            self.update()

    def mousePressEvent(self, event: QMouseEvent | None) -> None:
        if event is None:
            return
        pt = event.position()
        for pname, cr in self._side_card_rects:
            if cr.contains(pt):
                self._highlighted_part = "" if self._highlighted_part == pname else pname
                self.update()
                return
        if event.button() == Qt.MouseButton.RightButton or (
            event.button() == Qt.MouseButton.LeftButton and (event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        ):
            self._drag_pos = event.globalPosition().toPoint()
            self._pan_mode = True
            self.setCursor(Qt.CursorShape.SizeAllCursor)
        elif event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint()
            self._pan_mode = False
            self._auto_orbit = False
            self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouseMoveEvent(self, event: QMouseEvent | None) -> None:
        if event is None:
            return
        if self._drag_pos is not None:
            cur = event.globalPosition().toPoint()
            dx = cur.x() - self._drag_pos.x()
            dy = cur.y() - self._drag_pos.y()
            self._drag_pos = cur
            if self._pan_mode:
                self._pan_x = max(-360.0, min(360.0, self._pan_x + dx))
                self._pan_y = max(-240.0, min(240.0, self._pan_y + dy))
            else:
                self._yaw += dx * 0.012
                self._pitch = max(-1.25, min(1.25, self._pitch + dy * 0.010))
            self.update()
            return
        pt = event.position()
        hovered = ""
        for pname, cr in self._side_card_rects:
            if cr.contains(pt):
                hovered = pname
                break
        if hovered != self._highlighted_part:
            self._highlighted_part = hovered
            self.update()

    def mouseReleaseEvent(self, _event) -> None:
        self._drag_pos = None
        self._pan_mode = False
        self.setCursor(Qt.CursorShape.OpenHandCursor)

    def wheelEvent(self, event) -> None:
        delta = event.angleDelta().y()
        self._zoom = max(0.45, min(2.6, self._zoom * (1.1 if delta > 0 else 0.91)))
        self.update()

    def mouseDoubleClickEvent(self, _event) -> None:
        self._auto_orbit = True
        self._explode = 0.0 if self._explode > 0.5 else 0.90
        self.update()

    def _draw_connection_edges(self, p: QPainter, comp_anchors: dict[str, QPointF]) -> None:
        if not self._show_connections or not self._engineering or not self._graph.edges:
            return
        p.save()
        flow_ids: set[str] = set()
        if self._power_flow:
            _nids, flow_edges = self._graph.trace_power_flow()
            flow_ids = {e.id for e in flow_edges}
        for edge in self._graph.edges:
            a = comp_anchors.get(edge.source_id)
            b = comp_anchors.get(edge.target_id)
            if a is None or b is None:
                continue
            if edge.source_id in self._hidden_comp_ids or edge.target_id in self._hidden_comp_ids:
                continue
            st = style_for_edge(edge)
            col = _theme_col(st.color)
            if self._power_flow:
                if edge.id in flow_ids:
                    col.setAlpha(245)
                    lw = 2.6
                else:
                    col.setAlpha(38)
                    lw = 0.8
            else:
                col.setAlpha(180 if st.dash_style == "solid" else 135)
                lw = st.width
            pen_style = Qt.PenStyle.SolidLine if st.dash_style == "solid" else (Qt.PenStyle.DashLine if st.dash_style == "dash" else Qt.PenStyle.DotLine)
            p.setPen(QPen(col, lw, pen_style))
            p.drawLine(a, b)
            # Small directional dot near midpoint
            mid = QPointF(a.x() * 0.35 + b.x() * 0.65, a.y() * 0.35 + b.y() * 0.65)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(col))
            p.drawEllipse(mid, 2.4, 2.4)
            p.setBrush(Qt.BrushStyle.NoBrush)
        p.restore()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        rect = QRectF(self.rect())
        p.fillRect(rect, QColor(_BG_VOID))

        pri = QColor(_PRI)
        acc = QColor(_ACC)
        bloom = QRadialGradient(QPointF(rect.center().x(), rect.center().y() * 0.94), rect.width() * 0.48)
        bloom.setColorAt(0.0, QColor(pri.red(), pri.green(), pri.blue(), 34))
        bloom.setColorAt(0.55, QColor(acc.red(), acc.green(), acc.blue(), 10))
        bloom.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.fillRect(rect, bloom)

        p.setPen(QPen(QColor(pri.red(), pri.green(), pri.blue(), 16), 1))
        for x in range(0, int(rect.width()), 34):
            p.drawLine(x, 0, x, int(rect.height()))
        for y in range(0, int(rect.height()), 34):
            p.drawLine(0, y, int(rect.width()), y)

        cad = self.active_assembly()
        src_note = cad.source_label if cad else "LOCAL CAD"
        dims_note = f"  |  {self._engineering.exterior_dimensions.label()}" if self._engineering else ""
        ext_hint = "  |  EXT STL READY [M]" if (self._fetched_cad is not None and not self._use_fetched) else ""
        banner = QRectF(18, 56, rect.width() - 36, 26)
        p.fillRect(banner, QColor(pri.red(), pri.green(), pri.blue(), 22))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(_AMBER), 1.0))
        p.drawRect(banner)
        p.setFont(QFont(_MONO, 8, QFont.Weight.Bold))
        p.setPen(QColor(_AMBER))
        p.drawText(
            banner,
            Qt.AlignmentFlag.AlignCenter,
            f"STATE 03 · {src_note}{dims_note}{ext_hint} · NOT MANUFACTURING-VERIFIED",
        )

        cx = rect.center().x() + self._pan_x
        base_cy = rect.bottom() - 102.0 + self._pan_y * 0.25
        p.setBrush(Qt.BrushStyle.NoBrush)
        for rx_f, ry_f, alpha, lw in ((0.30, 0.072, 185, 1.8), (0.25, 0.060, 120, 1.0), (0.18, 0.044, 95, 1.2)):
            p.setPen(QPen(QColor(pri.red(), pri.green(), pri.blue(), alpha), lw))
            p.drawEllipse(QPointF(cx, base_cy), rect.width() * rx_f, rect.height() * ry_f)
        amb = QColor(_AMBER)
        p.setPen(QPen(QColor(amb.red(), amb.green(), amb.blue(), 150), 2.0, Qt.PenStyle.DashLine))
        p.drawArc(
            QRectF(cx - rect.width() * 0.22, base_cy - rect.height() * 0.052, rect.width() * 0.44, rect.height() * 0.104),
            int(self._phase * 48 * 16),
            210 * 16,
        )

        if cad is None or not cad.parts:
            p.setFont(QFont(_DISPLAY, 10))
            p.setPen(QColor(_TEXT_MED))
            p.drawText(rect.adjusted(30, 150, -30, -120), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, "Capture 1+ views and press GENERATE CAD to reconstruct a 3D engineering assembly.")
            p.end()
            return

        hidden_names: set[str] = set()
        if self._engineering and self._hidden_comp_ids:
            cmap = self._engineering.component_map()
            hidden_names = {cmap[cid].name for cid in self._hidden_comp_ids if cid in cmap}

        cad_rect = QRectF(rect.width() * 0.22, 114.0, rect.width() * 0.56, max(210.0, base_cy - 110.0))
        anchors, comp_anchors = _render_cad_assembly_3d(
            p,
            cad_rect,
            cad,
            yaw=self._yaw,
            pitch=self._pitch,
            explode=self._explode,
            zoom=self._zoom,
            pan_px=(self._pan_x, self._pan_y),
            highlighted_part=self._highlighted_part,
            hidden_names=hidden_names,
            hide_shells=self._hide_shells,
        )
        self._draw_connection_edges(p, comp_anchors)

        p.setFont(QFont(_MONO, 11, QFont.Weight.Bold))
        p.setPen(QColor(_TEXT_HI))
        p.drawText(QRectF(16, 88, rect.width() - 32, 22), Qt.AlignmentFlag.AlignCenter, f"{cad.object_name.upper()}  ·  3D CAD RECONSTRUCTION")
        p.setFont(QFont(_DISPLAY, 8))
        p.setPen(QColor(_TEXT_MED))
        p.drawText(QRectF(60, rect.bottom() - 72, rect.width() - 120, 22), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, "Drag: Orbit  ·  Right/Shift-Drag: Pan  ·  Scroll: Zoom  ·  [R] Reset  ·  [E] Explode  ·  [H] Shell")

        self._side_card_rects = []
        if not self._show_labels:
            p.end()
            return

        eng_map = self._engineering.component_map() if self._engineering else {}
        visible_anchors = [it for it in anchors if it[0].name not in hidden_names][:8]
        left_items = [it for i, it in enumerate(visible_anchors) if i % 2 == 0]
        right_items = [it for i, it in enumerate(visible_anchors) if i % 2 == 1]

        def _draw_cad_cards(items, is_left: bool) -> None:
            cw = max(185.0, min(260.0, rect.width() * 0.21))
            ch = 64.0
            gap = 10.0
            total_h = len(items) * ch + max(0, len(items) - 1) * gap
            start_y = max(120.0, rect.center().y() - total_h * 0.5)
            x = 18.0 if is_left else rect.right() - cw - 18.0
            for idx, (part, pt2d) in enumerate(items):
                y = start_y + idx * (ch + gap)
                cr = QRectF(x, y, cw, ch)
                self._side_card_rects.append((part.name, cr))
                col = _theme_col(part.color)
                is_hl = self._highlighted_part == part.name
                p.fillRect(cr, QColor(28, 14, 4, 232) if is_hl else QColor(6, 4, 2, 214))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(QColor(_TEXT_HI) if is_hl else QColor(col.red(), col.green(), col.blue(), 145), 1.4 if is_hl else 1.0))
                p.drawRect(cr)
                p.fillRect(QRectF(cr.left(), cr.top(), 3, cr.height()), col)

                ax = cr.right() if is_left else cr.left()
                mid_x = ax + (20.0 if is_left else -20.0)
                p.setPen(QPen(QColor(col.red(), col.green(), col.blue(), 220 if is_hl else 155), 1.4 if is_hl else 1.0))
                p.drawLine(QPointF(ax, cr.center().y()), QPointF(mid_x, cr.center().y()))
                p.drawLine(QPointF(mid_x, cr.center().y()), pt2d)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QBrush(col))
                p.drawEllipse(pt2d, 3.6 if is_hl else 2.8, 3.6 if is_hl else 2.8)
                p.setBrush(Qt.BrushStyle.NoBrush)

                ev_badge = ""
                if part.components and part.components[0] in eng_map:
                    ec = eng_map[part.components[0]]
                    ev_badge = f" [{ec.evidence.value} {int(round(ec.confidence * 100))}%]"
                p.setFont(QFont(_MONO, 8, QFont.Weight.Bold))
                p.setPen(QColor(_TEXT_HI))
                p.drawText(QRectF(cr.left() + 10, cr.top() + 4, cr.width() - 16, 15), Qt.AlignmentFlag.AlignLeft, part.name.upper()[:24])
                p.setFont(QFont(_MONO, 6))
                p.setPen(col)
                p.drawText(QRectF(cr.left() + 10, cr.top() + 19, cr.width() - 16, 12), Qt.AlignmentFlag.AlignLeft, (ev_badge.strip() or part.layer.upper()))
                p.setFont(QFont(_DISPLAY, 7))
                p.setPen(QColor(_TEXT_MED))
                p.drawText(QRectF(cr.left() + 10, cr.top() + 31, cr.width() - 16, ch - 34), Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextWordWrap, part.role)

        _draw_cad_cards(left_items, is_left=True)
        _draw_cad_cards(right_items, is_left=False)
        p.end()


class VisionScanVisor(QWidget):
    """A.U.R.A. Vision Scan visor with live feed and floating angular telemetry panels."""

    closed = pyqtSignal()
    _frame_sig = pyqtSignal(object)
    _state_sig = pyqtSignal(object)
    _op_done_sig = pyqtSignal(str, bool, str)
    _cams_sig = pyqtSignal(object)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        session: VisionScanSession | None = None,
        ui_bridge: Any = None,
        embedded: bool = False,
    ) -> None:
        _sync_palette_from_ui()
        super().__init__(parent)
        self._embedded = bool(embedded)
        self.setObjectName("AuraVisionScanVisor")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"QWidget#AuraVisionScanVisor {{ background: {_BG_VOID}; }}")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        self._session = session or get_scan_session()
        if ui_bridge is not None:
            self._session.attach_ui(ui_bridge)

        self._frame_sig.connect(self._on_frame_ui)
        self._state_sig.connect(self._on_snapshot_ui)
        self._cams_sig.connect(self._apply_cameras)
        self._session.set_listeners(
            on_frame=lambda cf: self._frame_sig.emit(cf),
            on_state=lambda snap: self._state_sig.emit(snap),
        )

        # Serialized background queue for camera start/stop so UI never lags
        self._op_queue: queue.Queue[tuple[str, int]] = queue.Queue()
        self._op_gen = 0
        self._op_thread: threading.Thread | None = None
        self._op_lock = threading.Lock()
        self._cams_loaded = False
        self._cams_loading = False

        self._last_tick = time.monotonic()
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(33)  # ~30 FPS
        self._anim_timer.timeout.connect(self._on_anim_tick)

        self._pulse_on = False
        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(520)
        self._pulse_timer.timeout.connect(self._on_pulse_tick)

        self._last_snapshot: ScanSnapshot | None = None
        self._show_holo_panels = True
        self._rendered_comp_key: Any = None
        self._rendered_spec_key: Any = None

        self._build_ui()
        self._cam_combo.addItem("Default Camera (0)", (0, ""))
        self._position_floating_overlays()
        self._on_snapshot_ui(self._session.snapshot())

    def _enqueue_session_op(self, op: str) -> None:
        with self._op_lock:
            self._op_gen += 1
            gen = self._op_gen
            self._op_queue.put((op, gen))
            if self._op_thread is None or not self._op_thread.is_alive():
                th = threading.Thread(target=self._run_session_ops, name="aura-vs-ops", daemon=True)
                self._op_thread = th
                th.start()

    def _run_session_ops(self) -> None:
        while True:
            try:
                op, gen = self._op_queue.get(timeout=0.15)
            except queue.Empty:
                with self._op_lock:
                    if self._op_queue.empty():
                        self._op_thread = None
                        return
                continue
            with self._op_lock:
                if gen != self._op_gen:
                    # Superseded by a newer start/stop before we ran it
                    continue
            try:
                if op == "start":
                    if self._session.camera.is_running:
                        msg = self._session.refresh_scan()
                        ok = True
                    else:
                        ok, msg = self._session.start()
                    self._op_done_sig.emit("start", bool(ok), str(msg or ""))
                elif op == "stop":
                    msg = self._session.stop()
                    self._op_done_sig.emit("stop", True, str(msg or ""))
            except Exception as exc:
                self._op_done_sig.emit(op, False, f"{type(exc).__name__}: {exc}")

    def _build_ui(self) -> None:
        pri_c = QColor(_PRI)
        # 1. FULL-BLEED live viewport stack fills 100% of the visor
        self._view_stack = QStackedWidget(self)
        self._canvas = _VisorCanvas(self._view_stack)
        self._canvas.annotation_clicked.connect(self._on_canvas_annotation_clicked)
        self._canvas.focus_point_clicked.connect(self._on_focus_point_clicked)
        self._view_stack.addWidget(self._canvas)

        self._internal_widget = _InternalStructureWidget(self._view_stack)
        self._view_stack.addWidget(self._internal_widget)

        # 2. Floating top-left title pill
        self._title_pill = QFrame(self)
        self._title_pill.setStyleSheet(
            f"QFrame {{ background: rgba(6,4,2,226); border: 1px solid {_BORDER_A}; border-left: 2px solid {_PRI}; border-radius: 0px; }}"
        )
        tpl = QHBoxLayout(self._title_pill)
        tpl.setContentsMargins(10, 4, 10, 4)
        tpl.setSpacing(10)
        t_lbl = QLabel("◈ A.U.R.A. VISION")
        t_lbl.setFont(QFont(_MONO, 9, QFont.Weight.Bold))
        t_lbl.setStyleSheet(f"color: {_PRI}; background: transparent; border: none; letter-spacing: 2px;")
        self._track_lbl = QLabel("OPTICAL TRACK: STANDBY")
        self._track_lbl.setFont(QFont(_MONO, 8))
        self._track_lbl.setStyleSheet(f"color: {_TEXT_MED}; background: transparent; border: none;")
        tpl.addWidget(t_lbl)
        tpl.addWidget(self._track_lbl)

        # 3. Floating top-right status pill
        self._status_pill = QFrame(self)
        self._status_pill.setStyleSheet(
            f"QFrame {{ background: rgba(6,4,2,226); border: 1px solid {_BORDER_A}; border-right: 2px solid {_PRI}; border-radius: 0px; }}"
        )
        spl = QHBoxLayout(self._status_pill)
        spl.setContentsMargins(10, 4, 8, 4)
        spl.setSpacing(10)
        self._scan_badge = QLabel("○ STANDBY")
        self._scan_badge.setFont(QFont(_MONO, 8, QFont.Weight.Bold))
        self._scan_badge.setStyleSheet(f"color: {_TEXT_MED}; background: transparent; border: none;")
        self._cam_badge = QLabel("CAM OFF")
        self._cam_badge.setFont(QFont(_MONO, 8, QFont.Weight.Bold))
        self._cam_badge.setStyleSheet(f"color: {_TEXT_DIM}; background: transparent; border: none;")
        self._privacy_badge = QLabel("RAM-ONLY")
        self._privacy_badge.setFont(QFont(_MONO, 7, QFont.Weight.Bold))
        self._privacy_badge.setStyleSheet(f"color: {_EMERALD}; background: transparent; border: none;")
        self._privacy_badge.setToolTip(OBJECT_SCAN_PRIVACY_DISCLOSURE)
        spl.addWidget(self._scan_badge)
        spl.addWidget(self._cam_badge)
        spl.addWidget(self._privacy_badge)
        if not self._embedded:
            close_x = QPushButton("✕")
            close_x.setFixedSize(20, 18)
            close_x.setCursor(Qt.CursorShape.PointingHandCursor)
            close_x.setStyleSheet(_pill_btn_style(_RED))
            close_x.clicked.connect(self.close_visor)
            spl.addWidget(close_x)

        # 4. Floating draggable holographic window: OBJECT TELEMETRY (top-right edge)
        self._obj_win = _FloatingHoloWindow("OBJECT TELEMETRY", _PRI, self)
        self._obj_win.setFixedWidth(268)
        self._obj_name_lbl = QLabel("No target locked")
        self._obj_name_lbl.setWordWrap(True)
        self._obj_name_lbl.setFont(QFont(_DISPLAY, 11, QFont.Weight.Bold))
        self._obj_name_lbl.setStyleSheet(f"color: {_TEXT_HI}; background: transparent; border: none;")
        self._obj_meta_lbl = QLabel("CATEGORY: —  |  CONF: —")
        self._obj_meta_lbl.setFont(QFont(_MONO, 7))
        self._obj_meta_lbl.setStyleSheet(f"color: {_PRI}; background: transparent; border: none;")
        self._obj_conf_bar = QProgressBar()
        self._obj_conf_bar.setRange(0, 100)
        self._obj_conf_bar.setValue(0)
        self._obj_conf_bar.setFixedHeight(3)
        self._obj_conf_bar.setTextVisible(False)
        self._obj_conf_bar.setStyleSheet(
            f"QProgressBar {{ background: {_PRI_GHO}; border: none; }} QProgressBar::chunk {{ background: {_PRI}; }}"
        )
        self._obj_desc_lbl = QLabel("Click any object or say \"Scan This\" to lock tracking.")
        self._obj_desc_lbl.setWordWrap(True)
        self._obj_desc_lbl.setFont(QFont(_DISPLAY, 8))
        self._obj_desc_lbl.setStyleSheet(f"color: {_TEXT_MED}; background: transparent; border: none;")
        self._safety_lbl = QLabel("")
        self._safety_lbl.setWordWrap(True)
        self._safety_lbl.setFont(QFont(_DISPLAY, 7))
        self._safety_lbl.setStyleSheet(
            f"color: {_AMBER}; background: rgba(255,204,0,18); border: 1px solid rgba(255,204,0,75); padding: 3px 5px;"
        )
        self._safety_lbl.hide()
        for w in (self._obj_name_lbl, self._obj_meta_lbl, self._obj_conf_bar, self._obj_desc_lbl, self._safety_lbl):
            self._obj_win.body.addWidget(w)

        # 5. Floating draggable holographic window: COMPONENTS & SPECS (right edge)
        self._comp_win = _FloatingHoloWindow("COMPONENTS & SPECS", _AMBER, self)
        self._comp_win.setFixedWidth(268)
        self._comp_win.setMinimumHeight(210)
        self._comp_win.setMaximumHeight(360)

        self._comp_scroll = QScrollArea()
        self._comp_scroll.setWidgetResizable(True)
        self._comp_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._comp_scroll.setStyleSheet(f"""
            QScrollArea {{ background: transparent; border: none; }}
            QScrollBar:vertical {{ background: #000000; width: 4px; border: none; }}
            QScrollBar::handle:vertical {{ background: rgba({pri_c.red()},{pri_c.green()},{pri_c.blue()},140); border-radius: 0px; }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; }}
        """)
        self._comp_container = QWidget()
        self._comp_container.setStyleSheet("background: transparent;")
        self._comp_list_layout = QVBoxLayout(self._comp_container)
        self._comp_list_layout.setContentsMargins(0, 0, 2, 0)
        self._comp_list_layout.setSpacing(4)
        self._comp_list_layout.addStretch(1)
        self._comp_scroll.setWidget(self._comp_container)
        self._comp_scroll.setMinimumHeight(110)
        self._comp_scroll.setMaximumHeight(175)
        self._comp_win.body.addWidget(self._comp_scroll)

        self._spec_divider = QFrame()
        self._spec_divider.setFrameShape(QFrame.Shape.HLine)
        self._spec_divider.setStyleSheet(f"background: {_BORDER_A}; max-height: 1px; border: none;")
        self._comp_win.body.addWidget(self._spec_divider)

        self._spec_container = QWidget()
        self._spec_container.setStyleSheet("background: transparent;")
        self._spec_layout = QVBoxLayout(self._spec_container)
        self._spec_layout.setContentsMargins(0, 2, 0, 0)
        self._spec_layout.setSpacing(3)
        self._comp_win.body.addWidget(self._spec_container)

        # 6. Floating bottom command dock
        self._dock = QFrame(self)
        self._dock.setStyleSheet(
            f"QFrame {{ background: rgba(6,4,2,232); border: 1px solid {_BORDER_A}; border-bottom: 2px solid {_PRI}; border-radius: 0px; }}"
        )
        dl = QHBoxLayout(self._dock)
        dl.setContentsMargins(10, 6, 10, 6)
        dl.setSpacing(6)

        self._btn_scan = QPushButton("SCAN")
        self._btn_scan.setStyleSheet(_pill_btn_style(_PRI, filled=True))
        self._btn_scan.clicked.connect(self._on_scan_clicked)

        self._btn_pause = QPushButton("PAUSE")
        self._btn_pause.setStyleSheet(_pill_btn_style(_AMBER))
        self._btn_pause.clicked.connect(self._on_pause_clicked)

        self._btn_stop = QPushButton("STOP")
        self._btn_stop.setStyleSheet(_pill_btn_style(_RED))
        self._btn_stop.clicked.connect(self._on_stop_clicked)

        self._btn_detail = QPushButton("DETAIL")
        self._btn_detail.setStyleSheet(_pill_btn_style(_PRI))
        self._btn_detail.clicked.connect(self._on_detail_clicked)
        self._btn_detail.hide()

        self._btn_holo = QPushButton("HOLO ON")
        self._btn_holo.setStyleSheet(_pill_btn_style(_PRI))
        self._btn_holo.clicked.connect(self._on_toggle_holo)

        self._btn_add_view = QPushButton("+ VIEW (0)")
        self._btn_add_view.setStyleSheet(_pill_btn_style(_EMERALD))
        self._btn_add_view.clicked.connect(self._on_capture_view_clicked)

        self._btn_gen_cad = QPushButton("GEN CAD")
        self._btn_gen_cad.setStyleSheet(_pill_btn_style(_AMBER, filled=True))
        self._btn_gen_cad.clicked.connect(self._on_generate_cad_clicked)

        self._btn_internal = QPushButton("3D CAD")
        self._btn_internal.setStyleSheet(_pill_btn_style(_PRI))
        self._btn_internal.clicked.connect(self._on_internal_clicked)

        self._btn_export = QPushButton("EXPORT")
        self._btn_export.setStyleSheet(_pill_btn_style(_EMERALD))
        self._btn_export.clicked.connect(self._on_export_cad_clicked)

        self._btn_settings = QPushButton("SETTINGS")
        self._btn_settings.setStyleSheet(_pill_btn_style(_TEXT_MED))
        self._btn_settings.clicked.connect(self._toggle_settings)

        self._btn_close = QPushButton("CLOSE")
        self._btn_close.setStyleSheet(_pill_btn_style(_TEXT_MED))
        self._btn_close.clicked.connect(self.close_visor)

        for b in (
            self._btn_scan, self._btn_pause, self._btn_stop, self._btn_add_view,
            self._btn_gen_cad, self._btn_holo, self._btn_internal, self._btn_export,
            self._btn_settings, self._btn_close,
        ):
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            dl.addWidget(b)

        # 7. Subtle floating status chip above bottom dock
        self._status_lbl = QLabel("Standby — ready to scan.", self)
        self._status_lbl.setFont(QFont(_MONO, 8))
        self._status_lbl.setStyleSheet(
            f"color: {_PRI}; background: rgba(6,4,2,210); border: 1px solid {_BORDER}; padding: 2px 10px;"
        )

        # 8. Floating Settings Drawer
        self._settings_panel = self._build_settings_panel()
        self._settings_panel.hide()

    def _build_settings_panel(self) -> QFrame:
        panel = QFrame(self)
        panel.setStyleSheet(f"""
            QFrame {{
                background: rgba(6, 4, 2, 242);
                border: 1px solid {_BORDER_A};
                border-top: 2px solid {_PRI};
                border-radius: 0px;
            }}
            QLabel {{ color: {_TEXT_MED}; background: transparent; border: none; font-family: '{_MONO}'; font-size: 9px; }}
            QComboBox {{
                background: #000000; color: {_TEXT_HI};
                border: 1px solid {_BORDER_A}; border-radius: 0px;
                padding: 3px 6px; font-family: '{_MONO}'; font-size: 9px;
            }}
            QComboBox::drop-down {{ border: none; width: 16px; }}
            QComboBox QAbstractItemView {{
                background: #080604; color: {_TEXT_HI};
                border: 1px solid {_PRI};
                selection-background-color: {_PRI_GHO}; selection-color: {_PRI};
            }}
            QSlider::groove:horizontal {{ background: {_PRI_GHO}; height: 3px; border: none; }}
            QSlider::handle:horizontal {{ background: {_PRI}; width: 8px; margin: -4px 0; border-radius: 0px; }}
            QSlider::sub-page:horizontal {{ background: {_PRI}; }}
        """)
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(6)

        row1 = QHBoxLayout()
        row1.setSpacing(12)
        row1.addWidget(QLabel("CAMERA:"))
        self._cam_combo = QComboBox()
        self._cam_combo.setMinimumWidth(160)
        self._cam_combo.currentIndexChanged.connect(self._on_camera_selected)
        row1.addWidget(self._cam_combo)

        row1.addWidget(QLabel("RES:"))
        self._res_combo = QComboBox()
        for w, h in SUPPORTED_RESOLUTIONS:
            self._res_combo.addItem(f"{w}×{h}", (w, h))
        self._res_combo.setCurrentIndex(1)
        self._res_combo.currentIndexChanged.connect(self._on_resolution_selected)
        row1.addWidget(self._res_combo)

        row1.addWidget(QLabel("AI INTERVAL:"))
        self._interval_slider = QSlider(Qt.Orientation.Horizontal)
        self._interval_slider.setRange(2, 15)
        self._interval_slider.setValue(int(round(self._session.analysis_interval_s)))
        self._interval_slider.setFixedWidth(90)
        self._interval_slider.valueChanged.connect(self._on_interval_changed)
        self._interval_lbl = QLabel(f"{self._interval_slider.value()}s")
        row1.addWidget(self._interval_slider)
        row1.addWidget(self._interval_lbl)

        self._auto_chk = QCheckBox("AUTO AI")
        self._auto_chk.setChecked(True)
        self._auto_chk.setStyleSheet(f"color: {_PRI}; font-family: '{_MONO}'; font-size: 9px;")
        self._auto_chk.toggled.connect(self._session.set_auto_analyze)
        row1.addWidget(self._auto_chk)

        self._cloud_chk = QCheckBox("GEMINI CLOUD")
        self._cloud_chk.setChecked(self._session.privacy.is_cloud_vision_enabled())
        self._cloud_chk.setStyleSheet(f"color: {_EMERALD}; font-family: '{_MONO}'; font-size: 9px;")
        self._cloud_chk.toggled.connect(self._on_cloud_toggled)
        row1.addWidget(self._cloud_chk)

        snap_btn = QPushButton("DIAG SNAP")
        snap_btn.setStyleSheet(_pill_btn_style(_AMBER))
        snap_btn.clicked.connect(self._on_diagnostic_snapshot)
        row1.addWidget(snap_btn)
        lay.addLayout(row1)

        ocr_state = self._session.analyzer.spec_reader.ocr.engine_name
        note = QLabel(
            f"OCR: {ocr_state.upper()}  |  Click any object on the feed to lock optical flow onto it.  |  "
            "RAM-only local handling; frames sent to Gemini are subject to Google API policies."
        )
        note.setWordWrap(True)
        note.setStyleSheet(f"color: {_TEXT_DIM}; font-size: 8px; font-family: '{_DISPLAY}';")
        lay.addWidget(note)
        return panel

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._view_stack.setGeometry(self.rect())
        self._position_floating_overlays()

    def _position_floating_overlays(self) -> None:
        w, h = self.width(), self.height()
        if w < 100 or h < 100:
            return
        self._title_pill.adjustSize()
        self._title_pill.move(14, 12)
        self._title_pill.raise_()

        self._status_pill.adjustSize()
        self._status_pill.move(w - self._status_pill.width() - 14, 12)
        self._status_pill.raise_()

        self._dock.adjustSize()
        self._dock.move((w - self._dock.width()) // 2, h - self._dock.height() - 14)
        self._dock.raise_()

        self._status_lbl.adjustSize()
        self._status_lbl.move((w - self._status_lbl.width()) // 2, h - self._dock.height() - 42)
        self._status_lbl.raise_()

        if not self._obj_win.user_moved:
            self._obj_win.adjustSize()
            self._obj_win.move(w - self._obj_win.width() - 16, 56)
        if not self._comp_win.user_moved:
            self._comp_win.adjustSize()
            cy = self._obj_win.y() + self._obj_win.height() + 10
            self._comp_win.move(w - self._comp_win.width() - 16, cy)
        self._obj_win.raise_()
        self._comp_win.raise_()

        if self._settings_panel.isVisible():
            self._settings_panel.adjustSize()
            sw = min(w - 28, max(self._settings_panel.sizeHint().width(), 680))
            sh = self._settings_panel.sizeHint().height()
            self._settings_panel.setGeometry((w - sw) // 2, h - self._dock.height() - sh - 52, sw, sh)
            self._settings_panel.raise_()

    def _populate_cameras(self, *, async_probe: bool = True) -> None:
        if self._cams_loading:
            return
        if not async_probe:
            self._apply_cameras(detect_available_cameras())
            return
        self._cams_loading = True

        def _probe() -> None:
            try:
                cams = detect_available_cameras()
            except Exception:
                cams = []
            self._cams_sig.emit(cams)

        threading.Thread(target=_probe, name="aura-vs-cams", daemon=True).start()

    def _apply_cameras(self, cams: object) -> None:
        self._cams_loading = False
        self._cams_loaded = True
        cam_list = cams if isinstance(cams, list) else []
        self._cam_combo.blockSignals(True)
        self._cam_combo.clear()
        if not cam_list:
            self._cam_combo.addItem("Default Camera (0)", (0, ""))
        else:
            for cam in cam_list:
                idx = int(cam.get("index", 0))
                name = str(cam.get("name", f"Camera {idx}"))
                self._cam_combo.addItem(f"{name} (#{idx})", (idx, name))
        self._cam_combo.blockSignals(False)

    # ── Lifecycle & Events ───────────────────────────────────────────────────

    def _on_anim_tick(self) -> None:
        now = time.monotonic()
        dt = max(0.01, min(0.1, now - self._last_tick))
        self._last_tick = now
        if self._view_stack.currentIndex() == 0:
            self._canvas.tick_animation(dt)
        else:
            self._internal_widget.tick_animation(dt)

    def activate_scan(
        self,
        *,
        refresh_if_active: bool = True,
        async_start: bool = False,
    ) -> tuple[bool, str]:
        self.show()
        self.raise_()
        self.setFocus()
        self._view_stack.setGeometry(self.rect())
        self._position_floating_overlays()
        self._last_tick = time.monotonic()
        if not self._anim_timer.isActive():
            self._anim_timer.start()
        if not self._pulse_timer.isActive():
            self._pulse_timer.start()
        self._view_stack.setCurrentIndex(0)
        self._session.set_mode(ScanMode.LIVE_VISIBLE)
        if async_start:
            self._status_lbl.setText("Initializing optical sensor…")
            self._status_lbl.adjustSize()
            self._status_lbl.move((self.width() - self._status_lbl.width()) // 2, self.height() - self._dock.height() - 42)
            self._enqueue_session_op("start")
            return True, "Initializing camera…"
        if self._session.camera.is_running and refresh_if_active:
            msg = self._session.refresh_scan()
            return True, msg
        return self._session.start()

    def close_visor(self, *, async_stop: bool = True) -> None:
        self._anim_timer.stop()
        self._pulse_timer.stop()
        self._canvas.clear_frame()
        self.hide()
        self.closed.emit()
        if async_stop:
            self._enqueue_session_op("stop")
        else:
            self._session.stop()

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self.close_visor()
            return
        if key == Qt.Key.Key_Space:
            self._on_pause_clicked()
            return
        if key == Qt.Key.Key_S:
            self._on_scan_clicked()
            return
        if key == Qt.Key.Key_Tab:
            self._session.cycle_next_object()
            return
        if key == Qt.Key.Key_X:
            self._on_toggle_holo()
            return
        if key == Qt.Key.Key_E:
            self._internal_widget.toggle_explode()
            return
        if key == Qt.Key.Key_M:
            self._internal_widget.toggle_source()
            return
        if key == Qt.Key.Key_R:
            self._internal_widget.reset_camera()
            return
        if key == Qt.Key.Key_H:
            self._internal_widget.toggle_shells()
            return
        if key == Qt.Key.Key_L:
            self._internal_widget.toggle_labels()
            return
        if key == Qt.Key.Key_C:
            self._session.set_connections_visible(not self._internal_widget._show_connections)
            return
        if key == Qt.Key.Key_P:
            self._session.set_power_flow_active(not self._internal_widget._power_flow)
            return
        super().keyPressEvent(event)

    # ── Slots ────────────────────────────────────────────────────────────────

    def _on_frame_ui(self, cf: object) -> None:
        if isinstance(cf, CameraFrame):
            self._canvas.set_frame(cf)

    def _on_pulse_tick(self) -> None:
        self._pulse_on = not self._pulse_on
        snap = self._last_snapshot
        if snap is None:
            return
        if snap.state == ScanState.SCANNING and snap.camera_connected:
            dot = "●" if self._pulse_on else "○"
            txt = f"{dot} ANALYZING" if snap.analyzing else f"{dot} LIVE SCAN"
            col = _AMBER if snap.analyzing else _CYAN
            self._scan_badge.setText(txt)
            self._scan_badge.setStyleSheet(f"color: {col}; background: transparent; border: none;")

    def _on_snapshot_ui(self, snap: object) -> None:
        if not isinstance(snap, ScanSnapshot):
            return
        self._last_snapshot = snap
        self._canvas.set_snapshot(snap)
        self._internal_widget.set_guide(snap.internal_guide)
        self._internal_widget.set_cad(
            snap.cad_assembly,
            snap.fetched_cad_assembly,
            engineering=snap.engineering_assembly,
            highlighted=snap.highlighted_cad_part,
            show_connections=snap.show_connections,
            power_flow=snap.power_flow_active,
            hidden_ids=snap.hidden_component_ids,
        )
        self._btn_add_view.setText(f"+ VIEW ({snap.view_count})")
        self._btn_gen_cad.setText("BUILDING…" if snap.reconstructing_cad else "GEN CAD")

        if snap.tracking_quality >= 0.35 and snap.tracked_object_box is not None:
            self._track_lbl.setText(f"LOCKED · {int(round(snap.tracking_quality * 100))}%")
            self._track_lbl.setStyleSheet(f"color: {_EMERALD}; background: transparent; border: none;")
        elif snap.camera_connected:
            self._track_lbl.setText("SEEKING TARGET")
            self._track_lbl.setStyleSheet(f"color: {_TEXT_MED}; background: transparent; border: none;")
        else:
            self._track_lbl.setText("OPTICAL TRACK: STANDBY")
            self._track_lbl.setStyleSheet(f"color: {_TEXT_DIM}; background: transparent; border: none;")

        if snap.camera_connected:
            self._cam_badge.setText(f"{snap.fps:.0f} FPS")
            self._cam_badge.setStyleSheet(f"color: {_EMERALD}; background: transparent; border: none;")
        else:
            self._cam_badge.setText("CAM OFF")
            self._cam_badge.setStyleSheet(f"color: {_RED if snap.state == ScanState.ERROR else _TEXT_DIM}; background: transparent; border: none;")

        if snap.state == ScanState.PAUSED:
            self._scan_badge.setText("❚❚ PAUSED")
            self._scan_badge.setStyleSheet(f"color: {_AMBER}; background: transparent; border: none;")
            self._btn_pause.setText("RESUME")
        elif snap.state == ScanState.STOPPED:
            self._scan_badge.setText("■ STOPPED")
            self._scan_badge.setStyleSheet(f"color: {_TEXT_MED}; background: transparent; border: none;")
            self._btn_pause.setText("PAUSE")
        elif snap.state == ScanState.ERROR:
            self._scan_badge.setText("▲ ERROR")
            self._scan_badge.setStyleSheet(f"color: {_RED}; background: transparent; border: none;")
            self._btn_pause.setText("PAUSE")
        else:
            self._btn_pause.setText("PAUSE")

        cloud_on = bool(snap.privacy_stats.get("cloud_vision_enabled", True))
        self._privacy_badge.setText("RAM · CLOUD" if cloud_on else "LOCAL ONLY")

        is_internal = snap.mode == ScanMode.EDUCATIONAL_INTERNAL
        self._view_stack.setCurrentIndex(1 if is_internal else 0)
        self._btn_internal.setText("LIVE FEED" if is_internal else "3D INTERNALS")
        show_floats = self._show_holo_panels and not is_internal
        self._obj_win.setVisible(show_floats)
        self._comp_win.setVisible(show_floats)

        self._status_lbl.setText(snap.status_message)
        self._status_lbl.adjustSize()
        self._status_lbl.move((self.width() - self._status_lbl.width()) // 2, self.height() - self._dock.height() - 42)
        self._status_lbl.setVisible(not is_internal)
        self._title_pill.adjustSize()
        self._status_pill.adjustSize()
        self._status_pill.move(self.width() - self._status_pill.width() - 14, 12)

        analysis = snap.analysis
        if analysis and analysis.ok and analysis.detected_object:
            obj = analysis.detected_object
            conf_pct = int(round(obj.confidence * 100))
            self._obj_name_lbl.setText(obj.name)
            self._obj_meta_lbl.setText(f"{obj.category.upper()}  ·  CONF {conf_pct}%")
            self._obj_conf_bar.setValue(conf_pct)
            self._obj_desc_lbl.setText(analysis.overall_description)
            if analysis.safety_notes:
                self._safety_lbl.setText("⚠ " + analysis.safety_notes[0][:120])
                self._safety_lbl.show()
            else:
                self._safety_lbl.hide()
        else:
            self._obj_name_lbl.setText("No target locked" if not snap.last_error else "Scan notice")
            self._obj_meta_lbl.setText("CATEGORY: —  |  CONF: —")
            self._obj_conf_bar.setValue(0)
            self._obj_desc_lbl.setText(snap.last_error or "Click any object or say \"Scan This\" to lock tracking.")
            self._safety_lbl.hide()

        # Dirty-checked floating window rebuilds
        analysis_id = id(analysis) if analysis is not None else 0
        key = (analysis_id, snap.selected_component_id)
        if key != self._rendered_comp_key:
            self._rendered_comp_key = key
            self._rebuild_components_panel(snap)
            self._rebuild_specs_panel(snap)
            self._position_floating_overlays()

    def _clear_layout(self, layout: QVBoxLayout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def _rebuild_components_panel(self, snap: ScanSnapshot) -> None:
        self._clear_layout(self._comp_list_layout)
        comps = snap.analysis.components if (snap.analysis and snap.analysis.ok) else []
        if not comps:
            lbl = QLabel("Hold an object in view or click it to lock.")
            lbl.setWordWrap(True)
            lbl.setFont(QFont(_DISPLAY, 8))
            lbl.setStyleSheet(f"color: {_TEXT_DIM}; background: transparent; border: none;")
            self._comp_list_layout.addWidget(lbl)
            self._comp_list_layout.addStretch(1)
            return

        for comp in comps:
            is_sel = comp.id == snap.selected_component_id
            border = _PRI if is_sel else _BORDER_A
            bg = _PRI_GHO if is_sel else "rgba(6,4,2,215)"
            card = QFrame()
            card.setCursor(Qt.CursorShape.PointingHandCursor)
            card.setStyleSheet(f"QFrame {{ background: {bg}; border: 1px solid {border}; border-left: 2px solid {border}; border-radius: 0px; }}")
            cl = QVBoxLayout(card)
            cl.setContentsMargins(7, 4, 7, 4)
            cl.setSpacing(1)
            t = QLabel(f"{comp.name} ({int(round(comp.confidence*100))}%)")
            t.setWordWrap(True)
            t.setFont(QFont(_MONO, 8, QFont.Weight.Bold))
            t.setStyleSheet(f"color: {_PRI if is_sel else _TEXT_HI}; background: transparent; border: none;")
            fn = QLabel((comp.function or comp.category)[:75])
            fn.setWordWrap(True)
            fn.setFont(QFont(_DISPLAY, 7))
            fn.setStyleSheet(f"color: {_TEXT_MED}; background: transparent; border: none;")
            cl.addWidget(t)
            cl.addWidget(fn)
            cid = comp.id
            card.mousePressEvent = lambda _ev, c=cid: self._session.select_component(c)
            self._comp_list_layout.addWidget(card)
        self._comp_list_layout.addStretch(1)

    def _rebuild_specs_panel(self, snap: ScanSnapshot) -> None:
        self._clear_layout(self._spec_layout)
        target: DetectedComponent | None = None
        if snap.analysis and snap.analysis.ok and snap.analysis.components:
            for c in snap.analysis.components:
                if c.id == snap.selected_component_id:
                    target = c
                    break
            if target is None:
                target = snap.analysis.components[0]
        if target is None or not target.specifications:
            lbl = QLabel("No verified electrical markings yet.")
            lbl.setWordWrap(True)
            lbl.setFont(QFont(_DISPLAY, 7))
            lbl.setStyleSheet(f"color: {_TEXT_DIM}; background: transparent; border: none;")
            self._spec_layout.addWidget(lbl)
            return

        for spec in list(target.specifications.values())[:4]:
            col = _STATUS_COLORS.get(spec.status, _TEXT_DIM)
            row = QLabel(f"<b>{spec.name.replace('_', ' ').upper()}:</b> {spec.value}<br><span style='color:{col};font-size:8px;'>{spec.status.label}</span>")
            row.setWordWrap(True)
            row.setStyleSheet(f"color: {_TEXT_HI}; background: rgba(6,4,2,215); border-left: 2px solid {col}; padding: 3px 6px; font-family: '{_MONO}'; font-size: 9px;")
            self._spec_layout.addWidget(row)

    def _on_canvas_annotation_clicked(self, comp_id: str, track_id: object) -> None:
        if comp_id:
            self._session.select_component(comp_id)
        elif isinstance(track_id, int):
            self._session.select_track(track_id)

    def _on_focus_point_clicked(self, nx: float, ny: float) -> None:
        self._session.focus_at(nx, ny)

    def _on_scan_clicked(self) -> None:
        self._view_stack.setCurrentIndex(0)
        self._session.set_mode(ScanMode.LIVE_VISIBLE)
        self._last_tick = time.monotonic()
        if not self._anim_timer.isActive():
            self._anim_timer.start()
        if not self._pulse_timer.isActive():
            self._pulse_timer.start()
        self._enqueue_session_op("start")

    def _on_pause_clicked(self) -> None:
        if self._session.state == ScanState.PAUSED:
            self._session.resume()
        else:
            self._session.pause()

    def _on_stop_clicked(self) -> None:
        self._canvas.clear_frame()
        self._enqueue_session_op("stop")

    def _on_detail_clicked(self) -> None:
        self._view_stack.setCurrentIndex(0)
        self._session.set_mode(ScanMode.LIVE_VISIBLE)
        self._session.analyze_selected()

    def _on_toggle_holo(self) -> None:
        self._show_holo_panels = not self._show_holo_panels
        self._canvas.set_hologram_visible(self._show_holo_panels)
        self._btn_holo.setText("HOLO ON" if self._show_holo_panels else "HOLO OFF")
        self._btn_holo.setStyleSheet(_pill_btn_style(_CYAN if self._show_holo_panels else _TEXT_MED))
        is_internal = self._session.mode == ScanMode.EDUCATIONAL_INTERNAL
        self._obj_win.setVisible(self._show_holo_panels and not is_internal)
        self._comp_win.setVisible(self._show_holo_panels and not is_internal)

    def _on_internal_clicked(self) -> None:
        if self._session.mode == ScanMode.EDUCATIONAL_INTERNAL:
            self._session.set_mode(ScanMode.LIVE_VISIBLE)
        else:
            self._session.request_internal_structure()

    def _on_capture_view_clicked(self) -> None:
        _ok, msg = self._session.capture_viewpoint(force=True)
        self._status_lbl.setText(msg)
        self._status_lbl.adjustSize()

    def _on_generate_cad_clicked(self) -> None:
        self._session.generate_universal_cad(async_run=True)

    def _on_export_cad_clicked(self) -> None:
        snap = self._last_snapshot
        if snap is None or snap.engineering_assembly is None:
            QMessageBox.information(
                self,
                "No Universal CAD Yet",
                "Press GEN CAD first to build the universal 3D engineering assembly before exporting STEP / STL / GLB / JSON.",
            )
            return
        dest_dir = QFileDialog.getExistingDirectory(
            self,
            "Select Folder to Export CAD Package (STEP / STL / GLB / JSON)",
            str(Path.home()),
        )
        if not dest_dir:
            return
        try:
            exported = self._session.export_current_cad(dest_dir)
            if not exported:
                QMessageBox.warning(self, "Export Empty", "No files were exported.")
                return
            lines = [f"- {k.upper()}: {v.name}" for k, v in exported.items()]
            QMessageBox.information(
                self,
                "CAD Package Exported",
                "Exported educational Level 1 + Level 2 CAD files (NOT manufacturing-verified):\n\n"
                + "\n".join(lines),
            )
        except Exception as exc:
            QMessageBox.warning(self, "Export Error", f"Export failed ({type(exc).__name__}).")

    def _toggle_settings(self) -> None:
        show = not self._settings_panel.isVisible()
        if show:
            if not self._cams_loaded:
                self._populate_cameras(async_probe=True)
            self._cloud_chk.setChecked(self._session.privacy.is_cloud_vision_enabled())
        self._settings_panel.setVisible(show)
        self._position_floating_overlays()

    def _on_camera_selected(self, idx: int) -> None:
        data = self._cam_combo.itemData(idx)
        if not isinstance(data, tuple) or len(data) != 2:
            return
        cam_idx, cam_name = data
        was_running = self._session.camera.is_running
        if was_running:
            self._session.stop()
        self._session.camera.select_camera(int(cam_idx), str(cam_name))
        if was_running:
            self._session.start()

    def _on_resolution_selected(self, idx: int) -> None:
        res = self._res_combo.itemData(idx)
        if not isinstance(res, tuple) or len(res) != 2:
            return
        self._session.camera.set_resolution(int(res[0]), int(res[1]))

    def _on_interval_changed(self, value: int) -> None:
        self._interval_lbl.setText(f"{value}s")
        self._session.set_analysis_interval(float(value))

    def _on_cloud_toggled(self, enabled: bool) -> None:
        try:
            from memory.config_manager import save_vision_config
            save_vision_config({"cloud_vision_enabled": bool(enabled)})
        except Exception:
            pass
        self._on_snapshot_ui(self._session.snapshot())

    def _on_diagnostic_snapshot(self) -> None:
        bgr = self._canvas.latest_bgr()
        if bgr is None:
            QMessageBox.information(self, "No Frame", "Start Vision Scan first to capture a diagnostic snapshot.")
            return
        reply = QMessageBox.question(
            self,
            "Save Diagnostic Image?",
            "Vision Scan normally keeps frames strictly in RAM and never writes them to disk.\n\n"
            "Do you explicitly permit saving ONE diagnostic PNG snapshot to a location you choose?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        dest, _ = QFileDialog.getSaveFileName(
            self, "Save Diagnostic Snapshot", str(Path.home() / "aura_vision_diagnostic.png"), "PNG Images (*.png)"
        )
        if not dest:
            return
        try:
            from PIL import Image
            from memory.config_manager import get_vision_config, save_vision_config

            prev_cfg = bool(get_vision_config().get("save_diagnostic_screenshots", False))
            self._session.privacy.set_diagnostic_opt_in(True)
            if not prev_cfg:
                save_vision_config({"save_diagnostic_screenshots": True})
            try:
                img = Image.fromarray(bgr[..., ::-1])
                ok, msg = self._session.privacy.save_diagnostic_snapshot(img, dest, explicit_opt_in=True)
            finally:
                self._session.privacy.set_diagnostic_opt_in(False)
                if not prev_cfg:
                    save_vision_config({"save_diagnostic_screenshots": False})
            if ok:
                QMessageBox.information(self, "Snapshot Saved", msg)
            else:
                QMessageBox.warning(self, "Save Blocked", msg)
        except Exception as exc:
            QMessageBox.warning(self, "Save Error", f"Could not save snapshot ({type(exc).__name__}).")

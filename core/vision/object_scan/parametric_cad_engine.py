"""Universal local parametric 3D CAD kernel (OpenCascade/build123d + Trimesh).

Converts validated declarative ``EngineeringAssembly`` JSON structures into:
1. Real B-Rep OpenCascade solids (via ``build123d`` when installed) supporting:
   - hollow shells, filleted rounded enclosures, tubes, cones, spheres, toroids
   - boolean cutouts (holes, slots, pockets) for ports, buttons, screens, vents
   - custom 2D profile extrusions
   - reusable electronic & mechanical primitives (PCB, QFP/DIP ICs, capacitors,
     resistors, inductors, batteries, connectors, speakers, motors, heatsinks,
     fans, antennas, springs, displays, buttons)
2. Lightweight visor-ready wireframe crease edges & translucent faces
3. Real interchange exports: **STEP** (OpenCascade ISO 10303-21), **STL**,
   **GLB/glTF** (multi-node colored scene), and **`.aura_cad.json`**!

SECURITY: Never executes arbitrary AI-generated Python code.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from core.vision.object_scan.cad_blueprint import (
    CadAssembly,
    CadPart,
    COL_COPPER,
    COL_IC,
    COL_MECH,
    COL_OPTIC,
    COL_PCB,
    COL_POWER,
    COL_SHELL,
    _box_geo,
    _cylinder_geo,
    _helix_geo,
    _ic_package_geo,
    _merge_geo,
    _torus_geo,
    _trace_lines_geo,
    _transform,
)
from core.vision.object_scan.engineering_schema import (
    CutoutSpec,
    EngineeringAssembly,
    EngineeringComponent,
    EvidenceClass,
    GeometrySpec,
)

LOGGER = logging.getLogger(__name__)

# Lazy check for OpenCascade / build123d kernel (avoids slowing app startup)
_B3D_LOCK = threading.Lock()
_B3D_MOD: Any = None
_B3D_PROBED = False


def _get_build123d() -> Any:
    global _B3D_MOD, _B3D_PROBED
    if _B3D_PROBED:
        return _B3D_MOD
    with _B3D_LOCK:
        if _B3D_PROBED:
            return _B3D_MOD
        _B3D_PROBED = True
        try:
            import build123d as b3d  # type: ignore[import-not-found]
            _B3D_MOD = b3d
        except Exception as exc:
            LOGGER.debug("build123d unavailable (%s); using NumPy/Trimesh fallback.", type(exc).__name__)
            _B3D_MOD = None
        return _B3D_MOD


def color_for_component(comp: EngineeringComponent) -> str:
    cat = f"{comp.category} {comp.name} {comp.geometry.primitive}".lower()
    if comp.is_exterior or comp.geometry.primitive in {"hollow_box", "rounded_box"}:
        return COL_SHELL
    if any(k in cat for k in ("battery", "cell", "power", "bms", "charger", "capacitor")):
        return COL_POWER
    if any(k in cat for k in ("camera", "led", "ir", "optic", "laser", "sensor")):
        return COL_OPTIC
    if any(k in cat for k in ("pcb", "board", "trace", "antenna", "module", "wireless")):
        return COL_PCB
    if any(k in cat for k in ("motor", "coil", "inductor", "transformer", "speaker", "driver")):
        return COL_COPPER
    if any(k in cat for k in ("ic", "mcu", "cpu", "processor", "chip", "regulator", "mosfet", "transistor", "heatsink")):
        return COL_IC
    return COL_MECH


# ── Pure-NumPy Instant Wireframe Primitive Synthesis (zero startup lag!) ────

def _build_primitive_geo(spec: GeometrySpec) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    sx, sy, sz = spec.size_mm
    prim = spec.primitive

    if prim == "hollow_box":
        t = min(spec.wall_thickness_mm, min(sx, sy, sz) * 0.25)
        items = [
            _box_geo((sx, sy, sz), with_faces=True),
            _box_geo((max(0.5, sx - 2 * t), max(0.5, sy - 2 * t), max(0.5, sz - 2 * t)), with_faces=False),
        ]
        # Render boolean cutouts visually as recessed perimeter frames
        for cut in spec.cutouts:
            items.append(_box_geo(cut.size_mm, pos=cut.position_mm, with_faces=False))
        return _merge_geo(items)

    if prim == "rounded_box":
        items = [_box_geo((sx, sy, sz), with_faces=True)]
        for cut in spec.cutouts:
            items.append(_box_geo(cut.size_mm, pos=cut.position_mm, with_faces=False))
        return _merge_geo(items)

    if prim == "cylinder":
        return _cylinder_geo(min(sx, sz) * 0.5, sy, segs=22, vertical_struts=6)

    if prim == "tube":
        r_out = min(sx, sz) * 0.5
        r_in = max(0.4, r_out - spec.wall_thickness_mm)
        return _merge_geo([
            _cylinder_geo(r_out, sy, segs=22, vertical_struts=6, with_faces=True),
            _cylinder_geo(r_in, sy, segs=18, vertical_struts=4, with_faces=False),
        ])

    if prim == "sphere":
        r = min(sx, sy, sz) * 0.5
        return _merge_geo([
            _torus_geo(r * 0.99, r * 0.015, 22, 4),
            _torus_geo(r * 0.99, r * 0.015, 22, 4, rot=(math.pi * 0.5, 0, 0)),
            _torus_geo(r * 0.99, r * 0.015, 22, 4, rot=(0, 0, math.pi * 0.5)),
        ])

    if prim == "cone":
        return _cylinder_geo(min(sx, sz) * 0.5, sy, segs=20, r_top=max(0.5, min(sx, sz) * 0.12), vertical_struts=6)

    if prim == "torus":
        return _torus_geo(max(sx, sz) * 0.42, max(0.6, sy * 0.35), major_segs=24, minor_segs=8)

    if prim == "custom_profile" and len(spec.profile_2d) >= 3:
        pts = np.array(spec.profile_2d, dtype=np.float32)
        n = len(pts)
        hy = sy * 0.5
        bot = np.column_stack([pts[:, 0], np.full(n, -hy), pts[:, 1]])
        top = np.column_stack([pts[:, 0], np.full(n, hy), pts[:, 1]])
        v = np.vstack([bot, top]).astype(np.float32)
        edges = [[i, (i + 1) % n] for i in range(n)] + [[n + i, n + (i + 1) % n] for i in range(n)] + [[i, n + i] for i in range(n)]
        return v, np.array(edges, dtype=np.int32), None

    if prim == "pcb_board":
        items = [_box_geo((sx, sy, sz), with_faces=True)]
        # Corner mounting rings
        mx, mz = sx * 0.42, sz * 0.42
        mr = max(1.0, min(sx, sz) * 0.055)
        for px, pz in ((-mx, -mz), (mx, -mz), (-mx, mz), (mx, mz)):
            items.append(_torus_geo(mr, max(0.25, mr * 0.25), 10, 4, pos=(px, 0.0, pz)))
        # Symbolic routed bus traces on top surface
        y_top = sy * 0.5 + 0.2
        items.append(_trace_lines_geo([
            [(-sx * 0.32, y_top, -sz * 0.15), (0.0, y_top, -sz * 0.15), (sx * 0.15, y_top, 0.0)],
            [(-sx * 0.32, y_top, sz * 0.10), (sx * 0.28, y_top, sz * 0.10)],
            [(0.0, y_top, -sz * 0.32), (0.0, y_top, sz * 0.32)],
        ]))
        return _merge_geo(items)

    if prim in {"ic_qfp", "ic_dip"}:
        pins = max(3, min(10, (spec.pins_count // 4) if spec.pins_count >= 8 else 5))
        return _ic_package_geo((sx, sy, sz), pins_per_side=pins)

    if prim == "capacitor_can":
        r = min(sx, sz) * 0.5
        return _merge_geo([
            _cylinder_geo(r, sy, segs=18, vertical_struts=5),
            _torus_geo(r * 0.85, max(0.25, r * 0.08), 14, 4, pos=(0.0, sy * 0.48, 0.0)),
        ])

    if prim == "resistor_axial":
        r = min(sy, sz) * 0.5
        return _merge_geo([
            _cylinder_geo(r, sx * 0.65, segs=12, rot=(0, 0, math.pi * 0.5), vertical_struts=3),
            _cylinder_geo(max(0.3, r * 0.18), sx * 1.15, segs=8, rot=(0, 0, math.pi * 0.5), vertical_struts=2, with_faces=False),
        ])

    if prim == "inductor_toroid":
        return _torus_geo(max(sx, sz) * 0.38, max(0.8, min(sx, sy, sz) * 0.26), major_segs=18, minor_segs=8)

    if prim == "battery_cyl":
        r = min(sx, sz) * 0.5
        return _merge_geo([
            _cylinder_geo(r, sy * 0.94, segs=20, vertical_struts=6),
            _cylinder_geo(r * 0.36, sy * 0.08, segs=14, pos=(0.0, sy * 0.50, 0.0), vertical_struts=3),
        ])

    if prim == "battery_pouch":
        return _merge_geo([
            _box_geo((sx, sy, sz), with_faces=True),
            _box_geo((sx * 0.86, max(0.8, sy * 0.85), max(1.2, sz * 0.10)), pos=(0.0, 0.0, sz * 0.55), with_faces=False),
        ])

    if prim == "connector_port":
        return _merge_geo([
            _box_geo((sx, sy, sz), with_faces=True),
            _box_geo((sx * 0.72, sy * 0.48, sz * 0.65), pos=(0.0, 0.0, sz * 0.22), with_faces=False),
        ])

    if prim == "button_cap":
        return _cylinder_geo(min(sx, sz) * 0.5, sy, segs=14, r_top=min(sx, sz) * 0.42, vertical_struts=4)

    if prim == "display_panel":
        return _merge_geo([
            _box_geo((sx, sy, sz), with_faces=True),
            _box_geo((sx * 0.92, max(0.4, sy * 0.6), sz * 0.88), pos=(0.0, sy * 0.25, 0.0), with_faces=False),
        ])

    if prim == "speaker_driver":
        r = min(sx, sz) * 0.5
        return _merge_geo([
            _cylinder_geo(r, sy * 0.35, segs=20, pos=(0.0, sy * 0.25, 0.0), r_top=r * 0.35, vertical_struts=6),
            _cylinder_geo(r * 0.52, sy * 0.42, segs=16, pos=(0.0, -sy * 0.18, 0.0), vertical_struts=4),
        ])

    if prim == "motor_body":
        r = min(sy, sz) * 0.5
        return _merge_geo([
            _cylinder_geo(r, sx * 0.78, segs=20, rot=(0, 0, math.pi * 0.5), vertical_struts=6),
            _cylinder_geo(max(0.8, r * 0.18), sx * 1.18, segs=12, rot=(0, 0, math.pi * 0.5), vertical_struts=3),
            _torus_geo(r * 0.34, max(0.5, r * 0.08), 14, 5, pos=(sx * 0.40, 0.0, 0.0), rot=(0, 0, math.pi * 0.5)),
        ])

    if prim == "heatsink_fin":
        items = [_box_geo((sx, max(1.0, sy * 0.2), sz), pos=(0.0, -sy * 0.4, 0.0), with_faces=True)]
        n_fins = max(3, min(8, int(sx // 6) or 5))
        for i in range(n_fins):
            fx = -sx * 0.45 + (i / max(1, n_fins - 1)) * sx * 0.90
            items.append(_box_geo((max(0.8, sx / (n_fins * 3.0)), sy * 0.85, sz), pos=(fx, sy * 0.05, 0.0), with_faces=True))
        return _merge_geo(items)

    if prim == "antenna_trace":
        return _trace_lines_geo([
            [(-sx * 0.4, 0.0, -sz * 0.3), (-sx * 0.4, 0.0, sz * 0.3), (-sx * 0.15, 0.0, sz * 0.3),
             (-sx * 0.15, 0.0, -sz * 0.3), (sx * 0.15, 0.0, -sz * 0.3), (sx * 0.15, 0.0, sz * 0.3),
             (sx * 0.4, 0.0, sz * 0.3)],
        ])

    if prim == "spring_helix":
        return _helix_geo(min(sx, sz) * 0.42, sy, turns=5, steps=36)

    if prim == "fan_rotor":
        r = min(sx, sz) * 0.5
        items = [_cylinder_geo(r * 0.24, sy, segs=12, vertical_struts=3)]
        for i in range(7):
            ang = i * math.tau / 7.0
            bx, bz = math.cos(ang) * r * 0.58, math.sin(ang) * r * 0.58
            items.append(_box_geo((r * 0.65, max(0.8, sy * 0.25), r * 0.22), pos=(bx, 0.0, bz), rot=(0.25, -ang, 0.0), with_faces=True))
        return _merge_geo(items)

    # Default box
    return _box_geo((sx, sy, sz), with_faces=True)


# ── OpenCascade / build123d B-Rep Solid Construction (for real STEP exports!) ─

def _build_b3d_solid(comp: EngineeringComponent) -> Any:
    """Build a real OpenCascade B-Rep solid using build123d from validated GeometrySpec."""
    b3d = _get_build123d()
    if b3d is None:
        return None
    sx, sy, sz = comp.geometry.size_mm
    prim = comp.geometry.primitive
    rx, ry, rz = comp.rotation_deg
    px, py, pz = comp.position_mm

    try:
        solid = None
        if prim == "hollow_box":
            outer = b3d.Box(sx, sy, sz)
            t = min(comp.geometry.wall_thickness_mm, min(sx, sy, sz) * 0.25)
            inner = b3d.Box(max(0.5, sx - 2 * t), max(0.5, sy - 2 * t), max(0.5, sz - 2 * t))
            solid = outer - inner
            for cut in comp.geometry.cutouts:
                solid = _apply_b3d_cutout(b3d, solid, cut)
        elif prim == "rounded_box":
            solid = b3d.Box(sx, sy, sz)
            r = min(comp.geometry.fillet_radius_mm, min(sx, sy, sz) * 0.22)
            if r >= 0.4:
                try:
                    solid = b3d.fillet(solid.edges(), radius=r)
                except Exception:
                    pass
            for cut in comp.geometry.cutouts:
                solid = _apply_b3d_cutout(b3d, solid, cut)
        elif prim in {"cylinder", "capacitor_can", "battery_cyl", "button_cap"}:
            solid = b3d.Cylinder(radius=min(sx, sz) * 0.5, height=sy)
        elif prim == "tube":
            ro = min(sx, sz) * 0.5
            ri = max(0.4, ro - comp.geometry.wall_thickness_mm)
            solid = b3d.Cylinder(radius=ro, height=sy) - b3d.Cylinder(radius=ri, height=sy + 0.2)
        elif prim == "sphere":
            solid = b3d.Sphere(radius=min(sx, sy, sz) * 0.5)
        elif prim == "cone":
            solid = b3d.Cone(bottom_radius=min(sx, sz) * 0.5, top_radius=max(0.5, min(sx, sz) * 0.12), height=sy)
        elif prim in {"torus", "inductor_toroid"}:
            maj = max(sx, sz) * 0.40
            mnr = max(0.6, min(sx, sy, sz) * 0.22)
            solid = b3d.Torus(major_radius=maj, minor_radius=mnr)
        elif prim == "custom_profile" and len(comp.geometry.profile_2d) >= 3:
            pts = list(comp.geometry.profile_2d)
            if pts[0] != pts[-1]:
                pts.append(pts[0])
            with b3d.BuildPart() as bp:
                with b3d.BuildSketch():
                    b3d.Polygon(*pts, align=None)
                b3d.extrude(amount=sy, both=True)
            solid = bp.part
        elif prim == "heatsink_fin":
            base = b3d.Box(sx, max(1.0, sy * 0.22), sz)
            base = b3d.Pos(0, -sy * 0.39, 0) * base
            n_fins = max(3, min(8, int(sx // 6) or 5))
            solid = base
            for i in range(n_fins):
                fx = -sx * 0.44 + (i / max(1, n_fins - 1)) * sx * 0.88
                fin = b3d.Pos(fx, sy * 0.06, 0) * b3d.Box(max(0.8, sx / (n_fins * 3.0)), sy * 0.85, sz)
                solid = solid + fin
        else:
            solid = b3d.Box(sx, sy, sz)

        if solid is None:
            return None
        if any(abs(a) > 0.01 for a in (rx, ry, rz)):
            solid = b3d.Rot(rx, ry, rz) * solid
        solid = b3d.Pos(px, py, pz) * solid
        try:
            solid.label = comp.id
        except Exception:
            pass
        return solid
    except Exception as exc:
        LOGGER.debug("build123d solid fallback for %s (%s)", comp.id, type(exc).__name__)
        return None


def _apply_b3d_cutout(b3d: Any, solid: Any, cut: CutoutSpec) -> Any:
    try:
        cx, cy, cz = cut.position_mm
        wx, wy, wz = cut.size_mm
        if cut.kind == "hole":
            r = max(0.5, min(wx, wz) * 0.5)
            h = max(wx, wy, wz) + 2.0
            rot = (90, 0, 0) if cut.axis == "z" else ((0, 90, 0) if cut.axis == "x" else (0, 0, 0))
            tool = b3d.Pos(cx, cy, cz) * b3d.Rot(*rot) * b3d.Cylinder(radius=r, height=h)
        else:
            tool = b3d.Pos(cx, cy, cz) * b3d.Box(wx, wy, wz)
        return solid - tool
    except Exception:
        return solid


@dataclass
class UniversalCadModel:
    """Generated local 3D CAD assembly pairing visor wireframe + exportable solids."""

    engineering: EngineeringAssembly
    cad_assembly: CadAssembly
    comp_to_anchor_mm: dict[str, tuple[float, float, float]] = field(default_factory=dict)
    comp_id_order: list[str] = field(default_factory=list)
    scale_factor: float = 1.0
    center_mm: tuple[float, float, float] = (0.0, 0.0, 0.0)
    kernel_name: str = "numpy-trimesh"
    cache_key: str = ""

    def world_anchor_normalized(self, comp_id: str, explode: float = 0.0) -> tuple[float, float, float] | None:
        comp = self.engineering.component_map().get(comp_id)
        if comp is None:
            return None
        cx, cy, cz = self.center_mm
        px, py, pz = comp.position_mm
        ex, ey, ez = comp.explode_offset_mm
        return (
            (px - cx) * self.scale_factor + ex * self.scale_factor * explode,
            (py - cy) * self.scale_factor + ey * self.scale_factor * explode,
            (pz - cz) * self.scale_factor + ez * self.scale_factor * explode,
        )


def _assembly_hash(assembly: EngineeringAssembly) -> str:
    raw = json.dumps(assembly.to_dict(), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


_MODEL_CACHE: dict[str, UniversalCadModel] = {}
_MODEL_CACHE_LOCK = threading.Lock()


def build_universal_cad_model(
    assembly: EngineeringAssembly,
    *,
    use_cache: bool = True,
) -> UniversalCadModel:
    """Compile any validated ``EngineeringAssembly`` into a visor-ready 3D CAD model."""
    key = _assembly_hash(assembly)
    if use_cache:
        with _MODEL_CACHE_LOCK:
            cached = _MODEL_CACHE.get(key)
            if cached is not None:
                return cached

    parts: list[CadPart] = []
    anchors_mm: dict[str, tuple[float, float, float]] = {}
    id_order: list[str] = []

    for comp in assembly.components:
        v, e, f = _build_primitive_geo(comp.geometry)
        rot_rad = tuple(math.radians(a) for a in comp.rotation_deg)
        v_world = _transform(v, pos=comp.position_mm, rot=rot_rad)
        color = color_for_component(comp)
        layer = "shell" if comp.is_exterior else comp.category.lower()
        # Store raw mm coordinates first; normalized together below
        parts.append(
            CadPart(
                name=comp.name,
                role=comp.function or comp.description,
                layer=layer,
                color=color,
                vertices=v_world,
                edges=e,
                faces=f,
                explode_dir=comp.explode_offset_mm,
                anchor=comp.position_mm,
                components=[comp.id],
            )
        )
        anchors_mm[comp.id] = comp.position_mm
        id_order.append(comp.id)

    # Compute uniform normalization transform across the entire assembly
    if parts:
        all_v = np.vstack([p.vertices for p in parts if len(p.vertices) > 0])
        vmin = np.min(all_v, axis=0)
        vmax = np.max(all_v, axis=0)
        center = (vmin + vmax) * 0.5
        span = float(np.max(vmax - vmin))
        scale = 1.80 / max(1e-4, span)
        center_t = (float(center[0]), float(center[1]), float(center[2]))
    else:
        center_t = (0.0, 0.0, 0.0)
        scale = 1.0

    for p in parts:
        p.vertices = ((p.vertices - np.array(center_t, dtype=np.float32)) * scale).astype(np.float32)
        p.explode_dir = (p.explode_dir[0] * scale, p.explode_dir[1] * scale, p.explode_dir[2] * scale)
        p.anchor = (
            (p.anchor[0] - center_t[0]) * scale,
            (p.anchor[1] - center_t[1]) * scale,
            (p.anchor[2] - center_t[2]) * scale,
        )

    cad_asm = CadAssembly(
        object_name=assembly.name,
        category=assembly.category,
        summary=assembly.description,
        parts=parts,
        source="universal_cad",
        source_label=f"UNIVERSAL CAD · {assembly.exterior_dimensions.source.upper()}",
        disclaimer=assembly.manufacturing_warning,
    )

    kernel = "build123d/OCP" if _B3D_MOD is not None else "numpy-trimesh"
    model = UniversalCadModel(
        engineering=assembly,
        cad_assembly=cad_asm,
        comp_to_anchor_mm=anchors_mm,
        comp_id_order=id_order,
        scale_factor=scale,
        center_mm=center_t,
        kernel_name=kernel,
        cache_key=key,
    )
    with _MODEL_CACHE_LOCK:
        if len(_MODEL_CACHE) >= 16:
            _MODEL_CACHE.pop(next(iter(_MODEL_CACHE)))
        _MODEL_CACHE[key] = model
    return model


# ── Real CAD Interchange Exporters (STEP, STL, GLB, .aura_cad.json) ──────────

def _hex_to_rgba(hex_col: str, alpha: int = 230) -> tuple[int, int, int, int]:
    h = hex_col.lstrip("#")
    if len(h) != 6:
        return (0, 229, 255, alpha)
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), alpha)


def _to_trimesh_scene(assembly: EngineeringAssembly) -> Any:
    """Build a named, colored multi-node Trimesh Scene for STL / GLB export."""
    import trimesh

    scene = trimesh.Scene()
    for comp in assembly.components:
        sx, sy, sz = comp.geometry.size_mm
        prim = comp.geometry.primitive
        if prim in {"cylinder", "tube", "capacitor_can", "battery_cyl", "button_cap"}:
            mesh = trimesh.creation.cylinder(radius=min(sx, sz) * 0.5, height=sy, sections=24)
        elif prim == "sphere":
            mesh = trimesh.creation.icosphere(subdivisions=2, radius=min(sx, sy, sz) * 0.5)
        elif prim == "cone":
            mesh = trimesh.creation.cone(radius=min(sx, sz) * 0.5, height=sy, sections=20)
        elif prim in {"torus", "inductor_toroid"}:
            mesh = trimesh.creation.torus(major_radius=max(sx, sz) * 0.38, minor_radius=max(0.6, min(sx, sy, sz) * 0.2))
        else:
            mesh = trimesh.creation.box(extents=(sx, sy, sz))

        # Apply rotation (deg -> rad) and translation (mm)
        rx, ry, rz = (math.radians(a) for a in comp.rotation_deg)
        T = trimesh.transformations.euler_matrix(rx, ry, rz)
        T[:3, 3] = list(comp.position_mm)
        mesh.apply_transform(T)

        rgba = _hex_to_rgba(color_for_component(comp), 140 if comp.is_exterior else 235)
        mesh.visual.face_colors = rgba
        scene.add_geometry(mesh, node_name=comp.id, geom_name=comp.name)
    return scene


def export_cad_package(
    assembly: EngineeringAssembly,
    output_dir: str | Path,
    *,
    formats: tuple[str, ...] = ("step", "stl", "glb", "json"),
) -> dict[str, Path]:
    """Export validated assembly to STEP (OpenCascade), STL, GLB, and reusable JSON.

    Always writes honest educational approximation metadata in JSON output.
    """
    out_dir = Path(output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = assembly.object_id or "aura_model"
    exported: dict[str, Path] = {}
    want = {f.lower().strip(".") for f in formats}

    if "json" in want:
        jpath = out_dir / f"{stem}.aura_cad.json"
        jpath.write_text(json.dumps(assembly.to_dict(), indent=2), encoding="utf-8")
        exported["json"] = jpath

    if "stl" in want or "glb" in want:
        scene = _to_trimesh_scene(assembly)
        if "glb" in want:
            gpath = out_dir / f"{stem}.glb"
            scene.export(str(gpath), file_type="glb")
            if gpath.is_file() and gpath.stat().st_size > 0:
                exported["glb"] = gpath
        if "stl" in want:
            spath = out_dir / f"{stem}.stl"
            combined = scene.to_geometry() if hasattr(scene, "to_geometry") else scene.dump(concatenate=True)
            combined.export(str(spath), file_type="stl")
            if spath.is_file() and spath.stat().st_size > 0:
                exported["stl"] = spath

    if "step" in want:
        b3d = _get_build123d()
        if b3d is not None:
            solids = [s for comp in assembly.components if (s := _build_b3d_solid(comp)) is not None]
            if solids:
                compound = b3d.Compound(children=solids)
                step_path = out_dir / f"{stem}.step"
                b3d.export_step(compound, str(step_path))
                if step_path.is_file() and step_path.stat().st_size > 0:
                    exported["step"] = step_path
        else:
            LOGGER.warning("STEP export skipped: build123d/OpenCascade unavailable.")

    return exported

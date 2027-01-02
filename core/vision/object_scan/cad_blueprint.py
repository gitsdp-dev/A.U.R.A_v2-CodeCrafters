"""Parametric 3D engineering CAD assembly engine for A.U.R.A. Vision Scan.

Generates real 3D wireframe + translucent-surface engineering assemblies
(using NumPy + optional Trimesh crease extraction) instead of flat 2D boxes.
Supports:
- Headphones / Headset (arched headband, yokes, earcups, torus cushions,
  40mm acoustic driver + voice coil + cone, Bluetooth PCB + QFN IC, Li-Po cell)
- TV Remote Control (exploded ABS shell, dome keypad matrix, encoder PCB + IC,
  940nm IR LED, twin AAA cells + helical coil springs)
- PCB / Circuit Board / Motherboard (FR-4 layers, mounting holes, QFP IC with
  gull-wing pins, electrolytic caps, resistors, inductor coil, TO-220 regulator,
  pin headers, 3D routed copper traces)
- DC Electric Motor (finned casing, dual curved stator magnets, slotted rotor +
  copper coils, commutator, bearings, stepped shaft)
- Battery / Cell (shell, vent cap, jelly-roll spiral electrodes, BMS PCB)
- Power Supply / SMPS (EMI choke, fuse, bulk caps, E-core transformer,
  finned heatsink + MOSFETs, output inductors)
- Smartphone (mid-frame, OLED glass, L-logic board + shields, triple camera
  barrels, Li-ion pouch cell, USB-C port)
- Parametric JSON builder so Gemini can also generate custom 3D CAD primitives
  for any unknown object class.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np

# Visor-matched semantic engineering colors
COL_SHELL = "#38bdf8"      # electric blue ghosted housing
COL_PCB = "#00e5ff"        # glowing cyan PCB/traces
COL_IC = "#ff9e2c"         # amber semiconductor ICs / actuators
COL_POWER = "#10b981"      # emerald battery / power cells
COL_OPTIC = "#ff4d6d"      # crimson IR / laser / optical sensors
COL_MECH = "#7dd3fc"       # crisp steel-cyan mechanical parts
COL_COPPER = "#ffb84d"     # warm copper windings / traces


@dataclass
class CadPart:
    """Single 3D sub-assembly inside a CadAssembly."""

    name: str
    role: str
    layer: str  # shell | pcb | ic | power | mechanical | optic | trace
    color: str
    vertices: np.ndarray  # (N, 3) float32
    edges: np.ndarray     # (M, 2) int32
    faces: np.ndarray | None = None  # optional (F, 3) int32 for subtle translucent fill
    explode_dir: tuple[float, float, float] = (0.0, 0.0, 0.0)
    anchor: tuple[float, float, float] = (0.0, 0.0, 0.0)
    components: list[str] = field(default_factory=list)


@dataclass
class CadAssembly:
    """Complete 3D engineering CAD model ready for real-time projection."""

    object_name: str
    category: str
    summary: str
    parts: list[CadPart]
    source: str = "procedural_cad"  # "procedural_cad" | "gemini_cad" | "fetched_cad"
    source_label: str = "LOCAL CAD BLUEPRINT"
    disclaimer: str = (
        "ILLUSTRATIVE 3D CAD ARCHITECTURE — Typical internal engineering layout. "
        "NOT a live X-ray scan of your specific device."
    )

    def normalize(self) -> CadAssembly:
        """Fit all vertices neatly inside [-1.0, 1.0] cube centered at origin."""
        if not self.parts:
            return self
        all_v = np.vstack([p.vertices for p in self.parts if len(p.vertices) > 0])
        if len(all_v) == 0:
            return self
        vmin = np.min(all_v, axis=0)
        vmax = np.max(all_v, axis=0)
        center = (vmin + vmax) * 0.5
        span = float(np.max(vmax - vmin))
        scale = 1.85 / max(1e-4, span)
        for p in self.parts:
            p.vertices = ((p.vertices - center) * scale).astype(np.float32)
            a = np.array(p.anchor, dtype=np.float32)
            p.anchor = tuple(((a - center) * scale).tolist())
        return self


# ── Geometric Primitive Builders (exact CAD wireframe edges, zero clutter) ───

def _rot_matrix(rx: float = 0.0, ry: float = 0.0, rz: float = 0.0) -> np.ndarray:
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)
    Rx = np.array([[1, 0, 0], [0, cx, -sx], [0, sx, cx]], dtype=np.float32)
    Ry = np.array([[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]], dtype=np.float32)
    Rz = np.array([[cz, -sz, 0], [sz, cz, 0], [0, 0, 1]], dtype=np.float32)
    return Rz @ Ry @ Rx


def _transform(
    verts: np.ndarray,
    pos: tuple[float, float, float] = (0.0, 0.0, 0.0),
    rot: tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> np.ndarray:
    out = verts.astype(np.float32)
    if any(abs(a) > 1e-6 for a in rot):
        out = out @ _rot_matrix(*rot).T
    out = out + np.array(pos, dtype=np.float32)
    return out


def _merge_geo(items: list[tuple[np.ndarray, np.ndarray, np.ndarray | None]]) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    vs: list[np.ndarray] = []
    es: list[np.ndarray] = []
    fs: list[np.ndarray] = []
    offset = 0
    for v, e, f in items:
        if len(v) == 0:
            continue
        vs.append(v.astype(np.float32))
        if len(e) > 0:
            es.append(e.astype(np.int32) + offset)
        if f is not None and len(f) > 0:
            fs.append(f.astype(np.int32) + offset)
        offset += len(v)
    if not vs:
        return np.zeros((0, 3), dtype=np.float32), np.zeros((0, 2), dtype=np.int32), None
    return (
        np.vstack(vs),
        np.vstack(es) if es else np.zeros((0, 2), dtype=np.int32),
        np.vstack(fs) if fs else None,
    )


def _box_geo(
    size: tuple[float, float, float],
    pos: tuple[float, float, float] = (0.0, 0.0, 0.0),
    rot: tuple[float, float, float] = (0.0, 0.0, 0.0),
    *,
    with_faces: bool = True,
) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    sx, sy, sz = size[0] * 0.5, size[1] * 0.5, size[2] * 0.5
    v = np.array([
        [-sx, -sy, -sz], [sx, -sy, -sz], [sx, sy, -sz], [-sx, sy, -sz],
        [-sx, -sy,  sz], [sx, -sy,  sz], [sx, sy,  sz], [-sx, sy,  sz],
    ], dtype=np.float32)
    e = np.array([
        [0, 1], [1, 2], [2, 3], [3, 0],
        [4, 5], [5, 6], [6, 7], [7, 4],
        [0, 4], [1, 5], [2, 6], [3, 7],
    ], dtype=np.int32)
    f = np.array([
        [0, 1, 2], [0, 2, 3], [4, 6, 5], [4, 7, 6],
        [0, 4, 5], [0, 5, 1], [2, 6, 7], [2, 7, 3],
        [0, 3, 7], [0, 7, 4], [1, 5, 6], [1, 6, 2],
    ], dtype=np.int32) if with_faces else None
    return _transform(v, pos, rot), e, f


def _cylinder_geo(
    radius: float,
    height: float,
    segs: int = 20,
    pos: tuple[float, float, float] = (0.0, 0.0, 0.0),
    rot: tuple[float, float, float] = (0.0, 0.0, 0.0),
    *,
    r_top: float | None = None,
    vertical_struts: int = 4,
    with_faces: bool = True,
) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    rt = radius if r_top is None else r_top
    hy = height * 0.5
    ang = np.linspace(0, math.tau, segs, endpoint=False)
    bot = np.stack([np.cos(ang) * radius, np.full(segs, -hy), np.sin(ang) * radius], axis=1)
    top = np.stack([np.cos(ang) * rt, np.full(segs, hy), np.sin(ang) * rt], axis=1)
    v = np.vstack([bot, top]).astype(np.float32)

    edges: list[list[int]] = []
    for i in range(segs):
        j = (i + 1) % segs
        edges.append([i, j])
        edges.append([segs + i, segs + j])
    stride = max(1, segs // max(2, vertical_struts))
    for i in range(0, segs, stride):
        edges.append([i, segs + i])

    faces = None
    if with_faces:
        flist: list[list[int]] = []
        for i in range(segs):
            j = (i + 1) % segs
            flist.append([i, j, segs + j])
            flist.append([i, segs + j, segs + i])
        faces = np.array(flist, dtype=np.int32)
    return _transform(v, pos, rot), np.array(edges, dtype=np.int32), faces


def _torus_geo(
    major_r: float,
    minor_r: float,
    major_segs: int = 24,
    minor_segs: int = 8,
    pos: tuple[float, float, float] = (0.0, 0.0, 0.0),
    rot: tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    u = np.linspace(0, math.tau, major_segs, endpoint=False)
    w = np.linspace(0, math.tau, minor_segs, endpoint=False)
    verts = []
    for ui in u:
        cu, su = math.cos(ui), math.sin(ui)
        for wi in w:
            r = major_r + minor_r * math.cos(wi)
            verts.append([r * cu, minor_r * math.sin(wi), r * su])
    v = np.array(verts, dtype=np.float32)
    edges = []
    for i in range(major_segs):
        ni = (i + 1) % major_segs
        for j in range(minor_segs):
            nj = (j + 1) % minor_segs
            a = i * minor_segs + j
            edges.append([a, ni * minor_segs + j])
            if i % 2 == 0:
                edges.append([a, i * minor_segs + nj])
    return _transform(v, pos, rot), np.array(edges, dtype=np.int32), None


def _tube_path_geo(
    points: np.ndarray,
    radius: float,
    segs: int = 8,
) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    """Sweep a circular tube profile along a 3D polyline (for arches, cables, heatpipes)."""
    n = len(points)
    if n < 2:
        return np.zeros((0, 3), dtype=np.float32), np.zeros((0, 2), dtype=np.int32), None
    ang = np.linspace(0, math.tau, segs, endpoint=False)
    verts = []
    for i in range(n):
        if i == 0:
            tangent = points[1] - points[0]
        elif i == n - 1:
            tangent = points[-1] - points[-2]
        else:
            tangent = points[i + 1] - points[i - 1]
        t_norm = float(np.linalg.norm(tangent))
        tangent = tangent / max(1e-6, t_norm)
        ref = np.array([0.0, 0.0, 1.0], dtype=np.float32)
        if abs(float(np.dot(tangent, ref))) > 0.9:
            ref = np.array([1.0, 0.0, 0.0], dtype=np.float32)
        b1 = np.cross(tangent, ref)
        b1 = b1 / max(1e-6, float(np.linalg.norm(b1)))
        b2 = np.cross(tangent, b1)
        for a in ang:
            verts.append(points[i] + radius * (math.cos(a) * b1 + math.sin(a) * b2))
    v = np.array(verts, dtype=np.float32)
    edges = []
    for i in range(n):
        for j in range(segs):
            a = i * segs + j
            nj = (j + 1) % segs
            edges.append([a, i * segs + nj])
            if i < n - 1 and j % 2 == 0:
                edges.append([a, (i + 1) * segs + j])
    return v, np.array(edges, dtype=np.int32), None


def _helix_geo(
    radius: float,
    height: float,
    turns: int = 5,
    steps: int = 40,
    pos: tuple[float, float, float] = (0.0, 0.0, 0.0),
    rot: tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    t = np.linspace(0.0, 1.0, steps)
    ang = t * turns * math.tau
    v = np.stack([np.cos(ang) * radius, (t - 0.5) * height, np.sin(ang) * radius], axis=1).astype(np.float32)
    e = np.array([[i, i + 1] for i in range(steps - 1)], dtype=np.int32)
    return _transform(v, pos, rot), e, None


def _ic_package_geo(
    size: tuple[float, float, float],
    pins_per_side: int = 4,
    pos: tuple[float, float, float] = (0.0, 0.0, 0.0),
    rot: tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    """Engineering QFP/SOIC IC chip with chamfered body and gull-wing pins."""
    items = [_box_geo(size, with_faces=True)]
    sx, sy, sz = size
    pin_len = max(0.025, sx * 0.16)
    pin_w = max(0.008, sz / (pins_per_side * 3.0))
    pin_h = max(0.008, sy * 0.45)
    for side in (-1.0, 1.0):
        for i in range(pins_per_side):
            z = -sz * 0.36 + (i / max(1, pins_per_side - 1)) * (sz * 0.72) if pins_per_side > 1 else 0.0
            items.append(_box_geo((pin_len, pin_h, pin_w), pos=(side * (sx * 0.5 + pin_len * 0.5), -sy * 0.25, z), with_faces=False))
            items.append(_box_geo((pin_w, pin_h, pin_len), pos=(z * (sx / max(1e-4, sz)), -sy * 0.25, side * (sz * 0.5 + pin_len * 0.5)), with_faces=False))
    v, e, f = _merge_geo(items)
    return _transform(v, pos, rot), e, f


def _trace_lines_geo(
    polylines: list[list[tuple[float, float, float]]],
) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    vs = []
    es = []
    off = 0
    for line in polylines:
        arr = np.array(line, dtype=np.float32)
        vs.append(arr)
        for i in range(len(arr) - 1):
            es.append([off + i, off + i + 1])
        off += len(arr)
    return np.vstack(vs), np.array(es, dtype=np.int32), None


# ── High-Detail Engineering CAD Assembly Builders ────────────────────────────

def build_headphones_cad(name: str = "Over-Ear Headphones") -> CadAssembly:
    # 1. Curved spring-steel headband arch + swivel yokes + cable
    t = np.linspace(-math.pi * 0.44, math.pi * 0.44, 26)
    arch_pts = np.stack([np.sin(t) * 0.72, np.cos(t) * 0.78 + 0.08, np.zeros_like(t)], axis=1).astype(np.float32)
    hb_items = [
        _tube_path_geo(arch_pts, 0.065, segs=10),
        _cylinder_geo(0.035, 0.28, 10, pos=(-0.70, 0.04, 0.0), rot=(0, 0, -0.15)),
        _cylinder_geo(0.035, 0.28, 10, pos=(0.70, 0.04, 0.0), rot=(0, 0, 0.15)),
        # L-R hinge yokes
        _box_geo((0.06, 0.10, 0.34), pos=(-0.71, -0.10, 0.0)),
        _box_geo((0.06, 0.10, 0.34), pos=(0.71, -0.10, 0.0)),
    ]
    hv, he, hf = _merge_geo(hb_items)

    # 2. Left & Right sculpted earcup housings
    shell_items = [
        _cylinder_geo(0.32, 0.16, 24, pos=(-0.72, -0.32, 0.0), rot=(0, 0, math.pi * 0.5), r_top=0.25, vertical_struts=6),
        _cylinder_geo(0.32, 0.16, 24, pos=(0.72, -0.32, 0.0), rot=(0, 0, -math.pi * 0.5), r_top=0.25, vertical_struts=6),
    ]
    sv, se, sf = _merge_geo(shell_items)

    # 3. Toroidal memory-foam ear cushions (real 3D torus!)
    cush_items = [
        _torus_geo(0.24, 0.075, 24, 8, pos=(-0.56, -0.32, 0.0), rot=(0, 0, math.pi * 0.5)),
        _torus_geo(0.24, 0.075, 24, 8, pos=(0.56, -0.32, 0.0), rot=(0, 0, math.pi * 0.5)),
    ]
    cv, ce, cf = _merge_geo(cush_items)

    # 4. 40mm Neodymium Acoustic Driver Assemblies (magnet ring + voice coil + diaphragm cone)
    drv_items = [
        _cylinder_geo(0.11, 0.07, 18, pos=(-0.66, -0.32, 0.0), rot=(0, 0, math.pi * 0.5)),
        _cylinder_geo(0.21, 0.08, 22, pos=(-0.60, -0.32, 0.0), rot=(0, 0, math.pi * 0.5), r_top=0.07),
        _cylinder_geo(0.11, 0.07, 18, pos=(0.66, -0.32, 0.0), rot=(0, 0, -math.pi * 0.5)),
        _cylinder_geo(0.21, 0.08, 22, pos=(0.60, -0.32, 0.0), rot=(0, 0, -math.pi * 0.5), r_top=0.07),
    ]
    dv, de, df = _merge_geo(drv_items)

    # 5. Bluetooth / ANC Audio Control PCB + QFN SoC + SMD passives (left cup)
    pcb_items = [
        _box_geo((0.03, 0.30, 0.24), pos=(-0.74, -0.32, 0.0)),
        _ic_package_geo((0.08, 0.025, 0.08), pins_per_side=3, pos=(-0.78, -0.30, 0.02), rot=(0, 0, math.pi * 0.5)),
        _box_geo((0.02, 0.06, 0.06), pos=(-0.76, -0.44, -0.04)),  # USB-C port
        _cylinder_geo(0.025, 0.04, 10, pos=(-0.76, -0.22, -0.07), rot=(0, 0, math.pi * 0.5)),  # ANC mic
    ]
    pv, pe, pf = _merge_geo(pcb_items)

    # 6. Pouch Li-Po Battery Cell + BMS strip (right cup)
    bat_items = [
        _box_geo((0.055, 0.26, 0.19), pos=(0.74, -0.32, 0.0)),
        _box_geo((0.02, 0.035, 0.18), pos=(0.74, -0.17, 0.0)),  # BMS protection strip
    ]
    bv, be, bf = _merge_geo(bat_items)

    return CadAssembly(
        object_name=name,
        category="Audio Electronics",
        summary="3D CAD cutaway showing headband arch, swivel yokes, 40mm neodymium drivers, Bluetooth/ANC PCB, and Li-Po cell.",
        parts=[
            CadPart("Headband & Hinges", "Spring-steel slider arch carrying shielded L/R audio harness.", "mechanical", COL_MECH, hv, he, hf, explode_dir=(0.0, 0.28, 0.0), anchor=(0.0, 0.84, 0.0), components=["Spring-steel band", "Swivel yoke"]),
            CadPart("Earcup Housings", "Injection-moulded acoustic rear chambers with bass ports.", "shell", COL_SHELL, sv, se, sf, explode_dir=(0.32, 0.0, 0.0), anchor=(0.75, -0.22, 0.18), components=["ABS shell", "Acoustic vent"]),
            CadPart("Ear Cushions", "Toroidal memory-foam seal tuning low-frequency response.", "shell", COL_SHELL, cv, ce, cf, explode_dir=(-0.18, 0.0, 0.0), anchor=(-0.56, -0.12, 0.18), components=["Memory foam torus", "Acoustic mesh"]),
            CadPart("40mm Acoustic Drivers", "Permanent magnet, voice-coil former, and conical diaphragm.", "ic", COL_COPPER, dv, de, df, explode_dir=(-0.06, -0.16, 0.0), anchor=(-0.62, -0.32, 0.0), components=["Neodymium ring", "Voice coil", "Diaphragm"]),
            CadPart("Bluetooth / ANC PCB", "Audio SoC, Class-D amp, MEMS mic, and USB-C charging port.", "pcb", COL_PCB, pv, pe, pf, explode_dir=(-0.40, 0.0, 0.0), anchor=(-0.78, -0.30, 0.02), components=["Audio SoC QFN", "MEMS mic", "USB-C port"]),
            CadPart("Li-Po Battery Cell", "Rechargeable pouch cell with integrated BMS protection strip.", "power", COL_POWER, bv, be, bf, explode_dir=(0.38, -0.10, 0.0), anchor=(0.76, -0.32, 0.0), components=["Li-Po pouch", "BMS PCB"]),
        ],
    ).normalize()


def build_remote_cad(name: str = "TV Remote Control") -> CadAssembly:
    # 1. Sculpted ABS outer shell (exploded top + bottom halves)
    sh_items = [
        _box_geo((0.46, 1.38, 0.06), pos=(0.0, 0.0, 0.14)),
        _box_geo((0.46, 1.38, 0.07), pos=(0.0, 0.0, -0.15)),
        _box_geo((0.36, 0.34, 0.04), pos=(0.0, -0.44, -0.19)),  # battery door
    ]
    sv, se, sf = _merge_geo(sh_items)

    # 2. Silicone keypad button dome matrix
    kp_items = []
    for r in range(5):
        for c in range(3):
            kp_items.append(_cylinder_geo(0.042, 0.035, 10, pos=((c - 1) * 0.115, 0.44 - r * 0.135, 0.08), rot=(math.pi * 0.5, 0, 0), vertical_struts=2))
    # D-pad navigation ring
    kp_items.append(_torus_geo(0.11, 0.022, 16, 6, pos=(0.0, 0.02, 0.08), rot=(math.pi * 0.5, 0, 0)))
    kv, ke, kf = _merge_geo(kp_items)

    # 3. Single-sided Control PCB + traces + Encoder IC
    pcb_items = [
        _box_geo((0.38, 0.94, 0.022), pos=(0.0, 0.14, 0.0)),
        _trace_lines_geo([
            [(0.0, -0.14, 0.015), (0.0, 0.58, 0.015)],
            [(-0.12, -0.06, 0.015), (-0.12, 0.48, 0.015)],
            [(0.12, -0.06, 0.015), (0.12, 0.48, 0.015)],
        ]),
    ]
    pv, pe, pf = _merge_geo(pcb_items)

    ic_items = [
        _ic_package_geo((0.14, 0.035, 0.22), pins_per_side=4, pos=(0.0, -0.08, 0.025), rot=(math.pi * 0.5, 0, 0)),
        _cylinder_geo(0.03, 0.08, 12, pos=(0.12, 0.16, 0.04), rot=(math.pi * 0.5, 0, 0)),  # filter capacitor
    ]
    iv, ie, iff = _merge_geo(ic_items)

    # 4. 940nm IR Emitter LED + leads
    ir_items = [
        _cylinder_geo(0.045, 0.11, 14, pos=(0.0, 0.68, 0.01), vertical_struts=4),
        _box_geo((0.012, 0.09, 0.012), pos=(-0.02, 0.60, 0.01)),
        _box_geo((0.012, 0.09, 0.012), pos=(0.02, 0.60, 0.01)),
    ]
    rv, re_, rf = _merge_geo(ir_items)

    # 5. Twin AAA cells + helical coil springs
    bat_items = [
        _cylinder_geo(0.072, 0.36, 16, pos=(-0.09, -0.44, -0.05), vertical_struts=4),
        _cylinder_geo(0.072, 0.36, 16, pos=(0.09, -0.44, -0.05), vertical_struts=4),
        _helix_geo(0.045, 0.06, turns=4, steps=28, pos=(-0.09, -0.65, -0.05)),
        _helix_geo(0.045, 0.06, turns=4, steps=28, pos=(0.09, -0.23, -0.05)),
    ]
    bv, be, bf = _merge_geo(bat_items)

    return CadAssembly(
        object_name=name,
        category="Consumer Electronics",
        summary="Exploded 3D CAD assembly of a handheld remote: ABS housing, keypad matrix, encoder PCB, IR LED, and dual AAA cells.",
        parts=[
            CadPart("ABS Housing Shell", "Two-piece moulded enclosure protecting electronics and battery bay.", "shell", COL_SHELL, sv, se, sf, explode_dir=(0.0, 0.0, 0.25), anchor=(0.23, 0.20, 0.14), components=["Top bezel", "Battery door"]),
            CadPart("Silicone Keypad Matrix", "Elastomer button array with carbon-ink pads bridging PCB contacts.", "mechanical", COL_MECH, kv, ke, kf, explode_dir=(0.0, 0.0, 0.18), anchor=(-0.18, 0.30, 0.08), components=["D-pad ring", "Carbon dome"]),
            CadPart("Control PCB & Traces", "Single-sided matrix board routing key rows/columns to the encoder IC.", "pcb", COL_PCB, pv, pe, pf, explode_dir=(0.0, 0.0, 0.0), anchor=(0.19, 0.14, 0.0), components=["FR-4/CEM board", "Contact fingers"]),
            CadPart("Encoder IC & Passives", "Scans button matrix and modulates infrared pulse codes.", "ic", COL_IC, iv, ie, iff, explode_dir=(0.0, -0.05, 0.08), anchor=(0.0, -0.08, 0.04), components=["SOIC Encoder IC", "Decoupling cap"]),
            CadPart("940 nm IR Emitter", "High-output infrared LED transmitting modulated command bursts.", "optic", COL_OPTIC, rv, re_, rf, explode_dir=(0.0, 0.22, 0.0), anchor=(0.0, 0.72, 0.01), components=["940 nm IR LED", "Lens window"]),
            CadPart("AAA Battery Bay & Springs", "Dual 1.5 V cells wired in series (3 V rail) with coil springs.", "power", COL_POWER, bv, be, bf, explode_dir=(0.0, -0.18, -0.14), anchor=(0.14, -0.44, -0.05), components=["2× AAA cells", "Helical springs"]),
        ],
    ).normalize()


def build_pcb_cad(name: str = "Electronic Circuit Board") -> CadAssembly:
    # 1. Multi-layer FR-4 PCB substrate + corner mounting holes
    board_items = [
        _box_geo((1.35, 0.05, 0.92), pos=(0.0, 0.0, 0.0)),
        _torus_geo(0.05, 0.012, 12, 6, pos=(-0.58, 0.0, -0.38)),
        _torus_geo(0.05, 0.012, 12, 6, pos=(0.58, 0.0, -0.38)),
        _torus_geo(0.05, 0.012, 12, 6, pos=(-0.58, 0.0, 0.38)),
        _torus_geo(0.05, 0.012, 12, 6, pos=(0.58, 0.0, 0.38)),
    ]
    bv, be, bf = _merge_geo(board_items)

    # 2. Routed copper traces & buses
    tr_v, tr_e, tr_f = _trace_lines_geo([
        [(-0.42, 0.03, -0.12), (-0.18, 0.03, -0.12), (-0.08, 0.03, 0.0)],
        [(-0.42, 0.03, 0.0), (-0.10, 0.03, 0.0)],
        [(-0.42, 0.03, 0.12), (-0.18, 0.03, 0.12), (-0.08, 0.03, 0.0)],
        [(0.18, 0.03, 0.0), (0.42, 0.03, 0.0)],
        [(0.18, 0.03, -0.14), (0.36, 0.03, -0.26), (0.50, 0.03, -0.26)],
        [(0.0, 0.03, 0.18), (0.0, 0.03, 0.34), (0.34, 0.03, 0.34)],
    ])

    # 3. Main QFP Microcontroller IC with real gull-wing pins
    ic_v, ic_e, ic_f = _ic_package_geo((0.30, 0.06, 0.30), pins_per_side=6, pos=(0.0, 0.055, 0.0))

    # 4. Electrolytic capacitors + inductor coil
    cap_items = [
        _cylinder_geo(0.09, 0.24, 16, pos=(-0.40, 0.14, -0.24)),
        _cylinder_geo(0.075, 0.19, 14, pos=(-0.22, 0.12, -0.28)),
        _torus_geo(0.095, 0.042, 16, 8, pos=(-0.38, 0.10, 0.22)),  # toroid inductor
    ]
    cv, ce, cf = _merge_geo(cap_items)

    # 5. TO-220 voltage regulator + heatsink tab + pin headers
    reg_items = [
        _box_geo((0.18, 0.22, 0.06), pos=(0.38, 0.14, -0.24)),
        _box_geo((0.18, 0.12, 0.015), pos=(0.38, 0.29, -0.265)),  # metal tab
        # Resistors
        _cylinder_geo(0.025, 0.12, 10, pos=(0.28, 0.055, 0.16), rot=(0, 0, math.pi * 0.5)),
        _cylinder_geo(0.025, 0.12, 10, pos=(0.28, 0.055, 0.26), rot=(0, 0, math.pi * 0.5)),
    ]
    rv, re_, rf = _merge_geo(reg_items)

    # 6. Dual-row pin header connector
    hdr_items = [_box_geo((0.08, 0.06, 0.44), pos=(0.56, 0.055, 0.06))]
    for i in range(6):
        hdr_items.append(_box_geo((0.016, 0.14, 0.016), pos=(0.56, 0.12, -0.10 + i * 0.065), with_faces=False))
    hv, he, hf = _merge_geo(hdr_items)

    return CadAssembly(
        object_name=name,
        category="Electronics / PCB",
        summary="3D engineering PCB CAD assembly with FR-4 substrate, routed copper buses, QFP MCU, electrolytic caps, toroid inductor, and TO-220 regulator.",
        parts=[
            CadPart("FR-4 Substrate & Vias", "Multi-layer fibreglass substrate with corner mounting rings.", "shell", COL_SHELL, bv, be, bf, explode_dir=(0.0, -0.16, 0.0), anchor=(-0.58, 0.0, 0.38), components=["FR-4 core", "Mounting pads"]),
            CadPart("Copper Trace Buses", "Etched signal and power distribution routing between pads.", "trace", COL_PCB, tr_v, tr_e, tr_f, explode_dir=(0.0, 0.04, 0.0), anchor=(-0.30, 0.03, 0.0), components=["Signal traces", "Power rail"]),
            CadPart("QFP Microcontroller IC", "Primary processor/logic package with gull-wing perimeter leads.", "ic", COL_IC, ic_v, ic_e, ic_f, explode_dir=(0.0, 0.22, 0.0), anchor=(0.0, 0.09, 0.0), components=["QFP IC body", "24 gull-wing pins"]),
            CadPart("Filter Caps & Inductor", "Bulk electrolytic decoupling cans and toroidal choke coil.", "power", COL_POWER, cv, ce, cf, explode_dir=(-0.18, 0.18, 0.0), anchor=(-0.40, 0.22, -0.24), components=["Electrolytic caps", "Toroid inductor"]),
            CadPart("Regulator & Resistors", "TO-220 linear/buck regulator with thermal tab and axial resistors.", "ic", COL_COPPER, rv, re_, rf, explode_dir=(0.14, 0.18, -0.10), anchor=(0.38, 0.25, -0.24), components=["TO-220 tab", "Axial resistors"]),
            CadPart("Pin Header Interface", "Detachable I/O connector for power and signal harnesses.", "mechanical", COL_MECH, hv, he, hf, explode_dir=(0.24, 0.10, 0.0), anchor=(0.56, 0.14, 0.06), components=["Shroud block", "Header pins"]),
        ],
    ).normalize()


def build_motor_cad(name: str = "Electric Motor") -> CadAssembly:
    # 1. Outer cylindrical casing + mounting flange
    c_items = [
        _cylinder_geo(0.46, 0.92, 24, pos=(0.0, 0.0, 0.0), rot=(0, 0, math.pi * 0.5), vertical_struts=8),
        _box_geo((0.06, 1.06, 1.06), pos=(0.45, 0.0, 0.0)),
    ]
    cv, ce, cf = _merge_geo(c_items)

    # 2. Dual curved stator magnet arcs
    st_items = [
        _cylinder_geo(0.39, 0.60, 18, pos=(0.0, 0.0, 0.0), rot=(0, 0, math.pi * 0.5), vertical_struts=6),
    ]
    sv, se, sf = _merge_geo(st_items)

    # 3. Slotted rotor core + multi-pole copper windings
    rt_items = [_cylinder_geo(0.24, 0.56, 18, pos=(0.0, 0.0, 0.0), rot=(0, 0, math.pi * 0.5), vertical_struts=6)]
    for i in range(6):
        a = i * math.tau / 6.0
        rt_items.append(_cylinder_geo(0.085, 0.48, 10, pos=(0.0, math.cos(a) * 0.24, math.sin(a) * 0.24), rot=(0, 0, math.pi * 0.5), vertical_struts=3))
    rv, re_, rf = _merge_geo(rt_items)

    # 4. Commutator + bearings + stepped shaft
    sh_items = [
        _cylinder_geo(0.068, 1.65, 16, pos=(0.12, 0.0, 0.0), rot=(0, 0, math.pi * 0.5)),
        _torus_geo(0.14, 0.032, 16, 6, pos=(0.48, 0.0, 0.0), rot=(0, 0, math.pi * 0.5)),
        _torus_geo(0.14, 0.032, 16, 6, pos=(-0.48, 0.0, 0.0), rot=(0, 0, math.pi * 0.5)),
        _cylinder_geo(0.14, 0.14, 14, pos=(-0.34, 0.0, 0.0), rot=(0, 0, math.pi * 0.5)),  # commutator
    ]
    av, ae, af = _merge_geo(sh_items)

    return CadAssembly(
        object_name=name,
        category="Electromechanical",
        summary="Exploded 3D CAD cutaway of a DC electric motor: outer stator frame, permanent magnets, 6-pole copper armature, commutator, bearings, and shaft.",
        parts=[
            CadPart("Housing & Mounting Flange", "Protective steel shell with bolt-on face plate.", "shell", COL_SHELL, cv, ce, cf, explode_dir=(0.0, 0.30, 0.0), anchor=(0.0, 0.46, 0.0), components=["Cylindrical shell", "End flange"]),
            CadPart("Stator Magnets", "Stationary radial magnetic field ring surrounding rotor.", "mechanical", COL_MECH, sv, se, sf, explode_dir=(0.0, 0.10, 0.16), anchor=(0.0, 0.0, 0.39), components=["North/South magnets"]),
            CadPart("Armature & Copper Coils", "6-pole laminated iron core wound with enamelled copper.", "ic", COL_COPPER, rv, re_, rf, explode_dir=(-0.22, 0.0, 0.0), anchor=(0.0, 0.28, 0.0), components=["Laminated core", "6 copper windings"]),
            CadPart("Shaft, Bearings & Commutator", "Hardened steel shaft, dual ball bearings, and brush ring.", "pcb", COL_PCB, av, ae, af, explode_dir=(0.28, -0.10, 0.0), anchor=(0.82, 0.0, 0.0), components=["Output shaft", "Ball bearings", "Commutator"]),
        ],
    ).normalize()


def build_battery_cad(name: str = "Rechargeable Battery Cell") -> CadAssembly:
    # 1. Outer cylindrical can + positive button terminal
    c_items = [
        _cylinder_geo(0.32, 1.15, 24, pos=(0.0, 0.0, 0.0), vertical_struts=6),
        _cylinder_geo(0.11, 0.08, 16, pos=(0.0, 0.61, 0.0)),
    ]
    cv, ce, cf = _merge_geo(c_items)

    # 2. Concentric jelly-roll electrode cutaway
    e_items = [
        _cylinder_geo(0.25, 0.94, 20, pos=(0.0, -0.04, 0.0), vertical_struts=4),
        _cylinder_geo(0.17, 0.92, 16, pos=(0.0, -0.04, 0.0), vertical_struts=4),
        _cylinder_geo(0.08, 0.90, 12, pos=(0.0, -0.04, 0.0), vertical_struts=3),
    ]
    ev, ee, ef = _merge_geo(e_items)

    # 3. Top BMS protection PCB disc
    b_items = [
        _cylinder_geo(0.28, 0.04, 20, pos=(0.0, 0.50, 0.0)),
        _ic_package_geo((0.12, 0.03, 0.12), pins_per_side=2, pos=(0.0, 0.535, 0.0)),
    ]
    bv, be, bf = _merge_geo(b_items)

    return CadAssembly(
        object_name=name,
        category="Power & Energy",
        summary="3D cylindrical cell cutaway showing outer steel shell, concentric jelly-roll anode/separator/cathode layers, and top BMS protection board.",
        parts=[
            CadPart("Steel Cell Can & Cap", "Sealed enclosure with safety vent and positive terminal nub.", "shell", COL_SHELL, cv, ce, cf, explode_dir=(0.0, 0.25, 0.0), anchor=(0.32, 0.22, 0.0), components=["Steel shell", "Terminal cap"]),
            CadPart("Jelly-Roll Electrode Core", "Wound cathode, microporous separator, and anode foil layers.", "power", COL_POWER, ev, ee, ef, explode_dir=(0.0, -0.10, 0.0), anchor=(0.25, -0.10, 0.0), components=["Cathode foil", "Separator", "Anode foil"]),
            CadPart("BMS Protection Board", "Overcharge, overcurrent, and short-circuit MOSFET disc.", "ic", COL_IC, bv, be, bf, explode_dir=(0.0, 0.42, 0.0), anchor=(0.28, 0.50, 0.0), components=["Protection IC", "MOSFETs"]),
        ],
    ).normalize()


def build_psu_cad(name: str = "Switch-Mode Power Supply") -> CadAssembly:
    # 1. Base PCB + vented case frame
    b_items = [_box_geo((1.42, 0.05, 0.88), pos=(0.0, -0.18, 0.0))]
    bv, be, bf = _merge_geo(b_items)

    # 2. High-voltage bulk capacitors + EMI choke
    c_items = [
        _cylinder_geo(0.11, 0.34, 16, pos=(-0.44, 0.02, -0.18)),
        _cylinder_geo(0.11, 0.34, 16, pos=(-0.44, 0.02, 0.16)),
        _torus_geo(0.10, 0.042, 16, 8, pos=(-0.18, -0.06, -0.22)),  # EMI choke
    ]
    cv, ce, cf = _merge_geo(c_items)

    # 3. E-core ferrite switching transformer
    t_items = [
        _box_geo((0.30, 0.32, 0.34), pos=(0.06, 0.0, 0.0)),
        _cylinder_geo(0.12, 0.24, 14, pos=(0.06, 0.0, 0.0), rot=(math.pi * 0.5, 0, 0)),
    ]
    tv, te, tf = _merge_geo(t_items)

    # 4. Finned extruded heatsink + MOSFETs
    h_items = [_box_geo((0.52, 0.34, 0.04), pos=(0.36, 0.02, -0.28))]
    for i in range(6):
        h_items.append(_box_geo((0.025, 0.34, 0.12), pos=(0.14 + i * 0.088, 0.02, -0.34)))
    hv, he, hf = _merge_geo(h_items)

    # 5. Secondary output filter caps + terminals
    o_items = [
        _cylinder_geo(0.08, 0.24, 14, pos=(0.48, -0.04, 0.08)),
        _cylinder_geo(0.08, 0.24, 14, pos=(0.48, -0.04, 0.28)),
        _box_geo((0.10, 0.14, 0.44), pos=(0.64, -0.08, 0.16)),
    ]
    ov, oe, of = _merge_geo(o_items)

    return CadAssembly(
        object_name=name,
        category="Power Electronics",
        summary="3D SMPS architecture: EMI choke, twin bulk electrolytic caps, ferrite switching transformer, finned MOSFET heatsink, and DC output filter.",
        parts=[
            CadPart("Primary PCB Base", "High-voltage isolated FR-4 substrate with creepage slots.", "shell", COL_SHELL, bv, be, bf, explode_dir=(0.0, -0.18, 0.0), anchor=(-0.55, -0.18, 0.35), components=["FR-4 substrate", "Isolation barrier"]),
            CadPart("Bulk Caps & EMI Choke", "Input AC noise filter and high-voltage DC smoothing cans.", "power", COL_POWER, cv, ce, cf, explode_dir=(-0.22, 0.18, 0.0), anchor=(-0.44, 0.19, -0.18), components=["Bulk caps", "Common-mode choke"]),
            CadPart("Ferrite Transformer", "High-frequency magnetic core isolating primary and secondary.", "ic", COL_COPPER, tv, te, tf, explode_dir=(0.0, 0.26, 0.0), anchor=(0.06, 0.18, 0.0), components=["E-core ferrite", "Primary/secondary coils"]),
            CadPart("Heatsink & MOSFETs", "Extruded aluminium fins dissipating switching losses.", "mechanical", COL_MECH, hv, he, hf, explode_dir=(0.0, 0.16, -0.24), anchor=(0.36, 0.20, -0.34), components=["Fin heatsink", "Power MOSFETs"]),
            CadPart("Output Filter Stage", "Low-ESR secondary smoothing caps and DC output block.", "pcb", COL_PCB, ov, oe, of, explode_dir=(0.24, 0.08, 0.0), anchor=(0.64, 0.0, 0.16), components=["Low-ESR caps", "Terminal block"]),
        ],
    ).normalize()


def build_phone_cad(name: str = "Smartphone") -> CadAssembly:
    # 1. Mid-frame + OLED display glass
    f_items = [
        _box_geo((0.68, 1.38, 0.03), pos=(0.0, 0.0, 0.16)),  # OLED
        _box_geo((0.70, 1.40, 0.05), pos=(0.0, 0.0, -0.12)), # Aluminium chassis
    ]
    fv, fe, ff = _merge_geo(f_items)

    # 2. L-shaped Logic Board + SoC shield cans
    l_items = [
        _box_geo((0.56, 0.42, 0.025), pos=(0.0, 0.36, 0.02)),
        _ic_package_geo((0.18, 0.035, 0.18), pins_per_side=3, pos=(-0.08, 0.38, 0.045), rot=(math.pi * 0.5, 0, 0)),
        _box_geo((0.16, 0.18, 0.035), pos=(0.14, 0.32, 0.045)),
    ]
    lv, le, lf = _merge_geo(l_items)

    # 3. Triple Camera Module
    cam_items = [
        _box_geo((0.24, 0.34, 0.07), pos=(-0.18, 0.48, -0.06)),
        _cylinder_geo(0.052, 0.08, 16, pos=(-0.22, 0.56, -0.09), rot=(math.pi * 0.5, 0, 0)),
        _cylinder_geo(0.052, 0.08, 16, pos=(-0.22, 0.42, -0.09), rot=(math.pi * 0.5, 0, 0)),
        _cylinder_geo(0.042, 0.08, 14, pos=(-0.11, 0.49, -0.09), rot=(math.pi * 0.5, 0, 0)),
    ]
    cv, ce, cf = _merge_geo(cam_items)

    # 4. Li-ion pouch battery
    bat_items = [_box_geo((0.52, 0.62, 0.055), pos=(0.0, -0.22, 0.0))]
    bv, be, bf = _merge_geo(bat_items)

    # 5. USB-C port & speaker box
    io_items = [
        _box_geo((0.12, 0.06, 0.04), pos=(0.0, -0.66, 0.0)),
        _box_geo((0.36, 0.10, 0.045), pos=(-0.12, -0.60, 0.0)),
    ]
    iv, ie, iff = _merge_geo(io_items)

    return CadAssembly(
        object_name=name,
        category="Mobile Electronics",
        summary="Exploded 3D smartphone architecture: OLED panel, mid-frame, L-shaped SoC logic board, triple camera barrels, Li-ion pouch cell, and USB-C speaker module.",
        parts=[
            CadPart("Display & Chassis", "OLED glass stack over machined mid-frame housing.", "shell", COL_SHELL, fv, fe, ff, explode_dir=(0.0, 0.0, 0.24), anchor=(0.35, 0.28, 0.16), components=["OLED glass", "Aluminium frame"]),
            CadPart("Logic Board & SoC", "Multi-layer HDI PCB housing processor, memory, and RF cans.", "pcb", COL_PCB, lv, le, lf, explode_dir=(0.0, 0.18, 0.08), anchor=(0.28, 0.36, 0.04), components=["SoC IC", "RF shields"]),
            CadPart("Camera Optical Array", "Stacked CMOS lenses with autofocus VCM actuator barrels.", "optic", COL_OPTIC, cv, ce, cf, explode_dir=(-0.18, 0.14, -0.22), anchor=(-0.22, 0.56, -0.10), components=["3× lens barrels", "CMOS sensors"]),
            CadPart("Li-Ion Pouch Battery", "High-energy-density cell with integrated protection flex.", "power", COL_POWER, bv, be, bf, explode_dir=(0.0, -0.06, -0.06), anchor=(0.26, -0.22, 0.0), components=["Li-ion cell", "Thermal film"]),
            CadPart("USB-C & Speaker Box", "Charging interface, haptic motor, and sealed bottom speaker.", "ic", COL_IC, iv, ie, iff, explode_dir=(0.0, -0.24, 0.0), anchor=(0.0, -0.66, 0.0), components=["USB-C port", "Speaker chamber"]),
        ],
    ).normalize()


# ── Parametric JSON -> 3D CAD Compiler (for Gemini custom models) ────────────

def compile_parametric_cad(payload: dict[str, Any], fallback_name: str = "Scanned Device") -> CadAssembly | None:
    """Compile a validated JSON list of 3D primitives into a real CadAssembly."""
    if not isinstance(payload, dict) or not isinstance(payload.get("parts"), list):
        return None
    parts: list[CadPart] = []
    for item in payload["parts"][:10]:
        if not isinstance(item, dict):
            continue
        pname = str(item.get("name", "")).strip()[:60]
        if not pname:
            continue
        prole = str(item.get("role", "")).strip()[:160]
        layer = str(item.get("layer", "mechanical")).strip().lower()
        color = {
            "shell": COL_SHELL,
            "pcb": COL_PCB,
            "ic": COL_IC,
            "power": COL_POWER,
            "optic": COL_OPTIC,
            "trace": COL_PCB,
        }.get(layer, COL_MECH)
        prim = str(item.get("primitive", "box")).strip().lower()
        pos = tuple(float(x) for x in (item.get("pos") or [0, 0, 0])[:3])
        size = tuple(max(0.03, min(2.0, float(x))) for x in (item.get("size") or [0.4, 0.2, 0.4])[:3])
        rot = tuple(float(x) for x in (item.get("rot") or [0, 0, 0])[:3])
        exp = tuple(float(x) for x in (item.get("explode") or [0, 0, 0])[:3])

        if prim == "cylinder":
            v, e, f = _cylinder_geo(size[0] * 0.5, size[1], 18, pos=pos, rot=rot)
        elif prim == "torus":
            v, e, f = _torus_geo(size[0] * 0.45, max(0.025, size[1] * 0.2), 20, 8, pos=pos, rot=rot)
        elif prim == "ic":
            v, e, f = _ic_package_geo(size, pins_per_side=4, pos=pos, rot=rot)
        elif prim == "spring":
            v, e, f = _helix_geo(size[0] * 0.4, size[1], turns=5, pos=pos, rot=rot)
        else:
            v, e, f = _box_geo(size, pos=pos, rot=rot)

        parts.append(CadPart(pname, prole, layer, color, v, e, f, explode_dir=exp, anchor=pos))

    if not parts:
        return None
    return CadAssembly(
        object_name=str(payload.get("object_name") or fallback_name)[:60],
        category=str(payload.get("category") or "Engineering Model")[:50],
        summary=str(payload.get("summary") or "Generated parametric 3D CAD assembly.")[:240],
        parts=parts,
        source="gemini_cad",
        source_label="AI PARAMETRIC CAD",
    ).normalize()


def build_cad_assembly(object_name: str) -> CadAssembly:
    """Return the richest local 3D engineering CAD assembly matching *object_name*."""
    low = str(object_name or "").strip().lower()
    if any(k in low for k in ("headphone", "headset", "earphone", "earbud", "earcup", "airpod")):
        return build_headphones_cad(object_name)
    if any(k in low for k in ("remote", "controller", "gamepad", "joystick")):
        return build_remote_cad(object_name)
    if any(k in low for k in ("pcb", "board", "circuit", "arduino", "raspberry", "esp32", "motherboard", "module", "gpu")):
        return build_pcb_cad(object_name)
    if any(k in low for k in ("motor", "fan", "actuator", "servo", "pump", "drill")):
        return build_motor_cad(object_name)
    if any(k in low for k in ("battery", "cell", "18650", "aa ", "aaa", "lipo", "li-ion")):
        return build_battery_cad(object_name)
    if any(k in low for k in ("power supply", "psu", "smps", "charger", "adapter", "converter", "inverter")):
        return build_psu_cad(object_name)
    if any(k in low for k in ("phone", "iphone", "android", "smartphone", "mobile", "tablet")):
        return build_phone_cad(object_name)
    # Fallback to detailed PCB + module assembly (still real engineering CAD, never 3 flat boxes!)
    return build_pcb_cad(object_name or "Electronic Assembly")


def mesh_to_cad_assembly(
    mesh: Any,
    object_name: str,
    source_label: str,
    *,
    max_edges: int = 1800,
) -> CadAssembly | None:
    """Convert any Trimesh 3D CAD file (.stl/.obj/.ply) into a crisp wireframe CadAssembly."""
    try:
        verts = np.asarray(mesh.vertices, dtype=np.float32)
        faces = np.asarray(mesh.faces, dtype=np.int32)
        if len(verts) < 3 or len(faces) < 1:
            return None

        # Extract true CAD feature/crease edges where adjacent face normals diverge (>24°)
        edges = None
        try:
            adj_edges = mesh.face_adjacency_edges
            adj_angles = mesh.face_adjacency_angles
            sharp_mask = adj_angles > math.radians(24.0)
            edges = np.asarray(adj_edges[sharp_mask], dtype=np.int32)
            # Boundary edges (open shells)
            if hasattr(mesh, "edges_unique") and len(edges) < 120:
                edges = np.asarray(mesh.edges_unique, dtype=np.int32)
        except Exception:
            edges = np.asarray(mesh.edges_unique, dtype=np.int32)

        if edges is None or len(edges) == 0:
            return None
        if len(edges) > max_edges:
            step = max(1, len(edges) // max_edges)
            edges = edges[::step][:max_edges]

        # Subsample faces only for ultra-light translucent shading
        vis_faces = faces if len(faces) <= 1200 else faces[:: max(1, len(faces) // 1200)][:1200]

        part = CadPart(
            name=f"{object_name} CAD Mesh",
            role="Fetched open-license 3D engineering geometry styled to the A.U.R.A. visor theme.",
            layer="pcb",
            color=COL_PCB,
            vertices=verts,
            edges=edges,
            faces=vis_faces,
            explode_dir=(0.0, 0.0, 0.0),
            anchor=(0.0, 0.0, 0.0),
        )
        return CadAssembly(
            object_name=object_name,
            category="Fetched 3D CAD Model",
            summary=f"External 3D CAD geometry ({source_label}) rendered as holographic wireframe.",
            parts=[part],
            source="fetched_cad",
            source_label=source_label,
        ).normalize()
    except Exception:
        return None

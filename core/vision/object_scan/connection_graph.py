"""Component Connection Graph subsystem for A.U.R.A. Vision Scan.

Represents validated EngineeringComponents as nodes and functional/physical
relationships as typed, evidence-classified edges. Provides power-flow tracing,
inferred-part queries, neighborhood lookups, and visor rendering style metadata.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from core.vision.object_scan.engineering_schema import (
    ConnectionEdge,
    ConnectionType,
    EngineeringAssembly,
    EngineeringComponent,
    EvidenceClass,
)

# Consistent visor color semantics per relationship type
EDGE_COLORS: dict[ConnectionType, str] = {
    ConnectionType.POWER: "#ff9e2c",       # amber power rails
    ConnectionType.SIGNAL: "#00e5ff",      # cyan control/analog signals
    ConnectionType.DATA: "#38bdf8",        # electric blue data buses
    ConnectionType.PHYSICAL: "#7dd3fc",    # steel-cyan physical mounts
    ConnectionType.MECHANICAL: "#10b981",  # emerald mechanical drives
    ConnectionType.THERMAL: "#ff4d6d",     # crimson thermal paths
    ConnectionType.FUNCTIONAL: "#a5b4fc",  # soft slate-indigo functional links
}


@dataclass(frozen=True)
class EdgeStyle:
    color: str
    dash_style: str  # "solid" | "dash" | "dot"
    width: float


def style_for_edge(edge: ConnectionEdge) -> EdgeStyle:
    color = EDGE_COLORS.get(edge.conn_type, "#94a3b8")
    if edge.evidence in (EvidenceClass.OBSERVED, EvidenceClass.IDENTIFIED):
        return EdgeStyle(color=color, dash_style="solid", width=1.6)
    if edge.evidence == EvidenceClass.INFERRED:
        return EdgeStyle(color=color, dash_style="dash", width=1.25)
    return EdgeStyle(color=color, dash_style="dot", width=1.0)


class ConnectionGraph:
    """Validated queryable graph of components and relationships."""

    def __init__(self, assembly: EngineeringAssembly | None = None) -> None:
        self._nodes: dict[str, EngineeringComponent] = {}
        self._edges: list[ConnectionEdge] = []
        self._out: dict[str, list[ConnectionEdge]] = {}
        self._in: dict[str, list[ConnectionEdge]] = {}
        if assembly is not None:
            self.load(assembly)

    def load(self, assembly: EngineeringAssembly) -> None:
        self._nodes = {c.id: c for c in assembly.components}
        self._edges = []
        self._out = {cid: [] for cid in self._nodes}
        self._in = {cid: [] for cid in self._nodes}
        seen: set[tuple[str, str, ConnectionType]] = set()
        for edge in assembly.connections:
            if edge.source_id not in self._nodes or edge.target_id not in self._nodes:
                continue
            if edge.source_id == edge.target_id:
                continue
            key = (edge.source_id, edge.target_id, edge.conn_type)
            if key in seen:
                continue
            seen.add(key)
            self._edges.append(edge)
            self._out[edge.source_id].append(edge)
            self._in[edge.target_id].append(edge)

    @property
    def nodes(self) -> list[EngineeringComponent]:
        return list(self._nodes.values())

    @property
    def edges(self) -> list[ConnectionEdge]:
        return list(self._edges)

    def node(self, comp_id: str) -> EngineeringComponent | None:
        return self._nodes.get(comp_id)

    def outgoing(self, comp_id: str) -> list[ConnectionEdge]:
        return list(self._out.get(comp_id, ()))

    def incoming(self, comp_id: str) -> list[ConnectionEdge]:
        return list(self._in.get(comp_id, ()))

    def neighbors(self, comp_id: str) -> list[tuple[ConnectionEdge, EngineeringComponent]]:
        out: list[tuple[ConnectionEdge, EngineeringComponent]] = []
        for e in self._out.get(comp_id, ()):
            n = self._nodes.get(e.target_id)
            if n is not None:
                out.append((e, n))
        for e in self._in.get(comp_id, ()):
            n = self._nodes.get(e.source_id)
            if n is not None:
                out.append((e, n))
        return out

    def by_evidence(self, ev: EvidenceClass) -> list[EngineeringComponent]:
        return [c for c in self._nodes.values() if c.evidence == ev]

    def inferred_components(self) -> list[EngineeringComponent]:
        return self.by_evidence(EvidenceClass.INFERRED)

    def observed_components(self) -> list[EngineeringComponent]:
        return [
            c for c in self._nodes.values()
            if c.evidence in (EvidenceClass.OBSERVED, EvidenceClass.IDENTIFIED)
        ]

    def unknown_components(self) -> list[EngineeringComponent]:
        return self.by_evidence(EvidenceClass.UNKNOWN)

    def trace_power_flow(self) -> tuple[list[str], list[ConnectionEdge]]:
        """BFS along POWER edges starting from battery/supply/power-input nodes."""
        power_edges = [e for e in self._edges if e.conn_type == ConnectionType.POWER]
        if not power_edges:
            return [], []

        has_incoming_power = {e.target_id for e in power_edges}
        roots = [
            cid for cid, node in self._nodes.items()
            if cid not in has_incoming_power
            and any(k in f"{node.name} {node.category}".lower() for k in ("battery", "cell", "power", "usb", "input", "psu", "supply", "adapter"))
        ]
        if not roots:
            roots = [e.source_id for e in power_edges if e.source_id not in has_incoming_power] or [power_edges[0].source_id]

        visited_nodes: list[str] = []
        seen_n: set[str] = set()
        flow_edges: list[ConnectionEdge] = []
        q = deque(roots)
        for r in roots:
            seen_n.add(r)
            visited_nodes.append(r)

        adj: dict[str, list[ConnectionEdge]] = {}
        for e in power_edges:
            adj.setdefault(e.source_id, []).append(e)

        while q:
            cur = q.popleft()
            for e in adj.get(cur, ()):
                flow_edges.append(e)
                if e.target_id not in seen_n:
                    seen_n.add(e.target_id)
                    visited_nodes.append(e.target_id)
                    q.append(e.target_id)
        return visited_nodes, flow_edges

    def explain_component(self, comp_id: str) -> str:
        node = self._nodes.get(comp_id)
        if node is None:
            return "Component not found in the current assembly."
        lines = [
            f"{node.name} ({node.category}) — [{node.evidence.value}, {int(round(node.confidence * 100))}% confidence]",
            node.function or node.description or "Sub-component of the reconstructed assembly.",
        ]
        sx, sy, sz = node.geometry.size_mm
        lines.append(f"Approx. geometry: {node.geometry.primitive} ({sx:g} × {sy:g} × {sz:g} mm).")
        if node.parent_assembly_id != "root":
            parent = self._nodes.get(node.parent_assembly_id)
            if parent:
                lines.append(f"Parent assembly: {parent.name}.")
        if node.specifications:
            specs_txt = "; ".join(f"{s.name}: {s.value} [{s.evidence.value}]" for s in node.specifications.values())
            lines.append(f"Specs: {specs_txt}")
        nbrs = self.neighbors(comp_id)
        if nbrs:
            rels = ", ".join(f"{n.name} ({e.conn_type.value}/{e.evidence.value})" for e, n in nbrs[:6])
            lines.append(f"Connected to: {rels}.")
        if node.evidence == EvidenceClass.INFERRED:
            lines.append("Note: Inferred from typical engineering architecture — not confirmed physically inside this device.")
        elif node.evidence == EvidenceClass.UNKNOWN:
            lines.append("Note: Insufficient visual evidence to confirm details.")
        return "\n".join(lines)

    def summarize_power_flow(self) -> str:
        node_ids, edges = self.trace_power_flow()
        if not edges:
            return "No power-flow connections have been modeled in the current assembly."
        steps = [
            f"{self._nodes[e.source_id].name} -> {self._nodes[e.target_id].name} [{e.evidence.value}]"
            for e in edges
            if e.source_id in self._nodes and e.target_id in self._nodes
        ]
        return "Illustrative power flow:\n" + "\n".join(f"- {s}" for s in steps)

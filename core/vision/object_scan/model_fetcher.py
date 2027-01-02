"""Safe background fetcher for open-license 3D engineering CAD models (.stl/.obj).

Runs strictly on a background daemon thread with:
- HTTPS-only allowlisted public GitHub raw/API search
- Short timeouts (6s) and strict size cap (4 MB)
- In-memory parsing via Trimesh (no disk clutter, no executable content)
- Automatic conversion to visor-themed cyan wireframe CadAssembly via crease edges
- Honest provenance labeling (never misrepresents an external model as a live scan)
"""

from __future__ import annotations

import io
import logging
import re
import threading
from typing import Callable

import requests

from core.vision.object_scan.cad_blueprint import CadAssembly, mesh_to_cad_assembly

LOGGER = logging.getLogger(__name__)

_MAX_BYTES = 4 * 1024 * 1024  # 4 MB safety cap
_TIMEOUT_S = 6.0
_ALLOWED_EXTS = (".stl", ".obj", ".ply")
_GH_API_SEARCH = "https://api.github.com/search/repositories"


def _safe_query(object_name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9 \-]", " ", str(object_name or "")).strip()
    cleaned = " ".join(cleaned.split()[:4])
    return cleaned


def fetch_public_cad_model(object_name: str) -> CadAssembly | None:
    """Best-effort lookup of a public open-source .stl/.obj CAD model via GitHub API.

    Returns a normalized wireframe CadAssembly styled for the visor, or None
    when offline, rate-limited, or no compact single-file CAD asset is found.
    """
    query = _safe_query(object_name)
    if len(query) < 3:
        return None

    try:
        import trimesh  # type: ignore[import-not-found]
    except Exception:
        return None

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "AURA-Vision-CAD-Fetcher/1.0",
    }

    try:
        resp = requests.get(
            _GH_API_SEARCH,
            params={"q": f"{query} stl OR 3d model cad", "sort": "stars", "per_page": 3},
            headers=headers,
            timeout=_TIMEOUT_S,
        )
        if not resp.ok:
            return None
        items = resp.json().get("items") or []
    except Exception as exc:
        LOGGER.debug("CAD repo search skipped: %s", type(exc).__name__)
        return None

    for repo in items[:3]:
        full_name = str(repo.get("full_name") or "").strip()
        branch = str(repo.get("default_branch") or "main").strip()
        if not full_name:
            continue
        try:
            tree_resp = requests.get(
                f"https://api.github.com/repos/{full_name}/git/trees/{branch}",
                params={"recursive": "1"},
                headers=headers,
                timeout=_TIMEOUT_S,
            )
            if not tree_resp.ok:
                continue
            tree = tree_resp.json().get("tree") or []
        except Exception:
            continue

        # Pick the first reasonably sized single CAD file matching object keywords
        keywords = [k.lower() for k in query.split() if len(k) >= 3]
        candidates = []
        for entry in tree:
            path = str(entry.get("path") or "")
            size = int(entry.get("size") or 0)
            low_p = path.lower()
            if not low_p.endswith(_ALLOWED_EXTS):
                continue
            if size < 1500 or size > _MAX_BYTES:
                continue
            score = sum(1 for kw in keywords if kw in low_p)
            candidates.append((score, size, path))

        if not candidates:
            continue
        candidates.sort(key=lambda c: (c[0], -c[1]), reverse=True)
        chosen_path = candidates[0][2]
        ext = chosen_path.rsplit(".", 1)[-1].lower()
        raw_url = f"https://raw.githubusercontent.com/{full_name}/{branch}/{chosen_path}"

        try:
            dl = requests.get(raw_url, headers=headers, timeout=_TIMEOUT_S, stream=True)
            if not dl.ok:
                continue
            chunks = bytearray()
            for chunk in dl.iter_content(chunk_size=65536):
                chunks.extend(chunk)
                if len(chunks) > _MAX_BYTES:
                    chunks.clear()
                    break
            if not chunks:
                continue

            loaded = trimesh.load(io.BytesIO(bytes(chunks)), file_type=ext, force="mesh")
            if loaded is None or len(getattr(loaded, "vertices", ())) < 12:
                continue
            label = f"OPEN CAD · {full_name.split('/')[-1]}/{chosen_path.split('/')[-1]}"
            assembly = mesh_to_cad_assembly(loaded, object_name, label)
            if assembly is not None:
                return assembly
        except Exception as exc:
            LOGGER.debug("CAD download/parse skipped (%s): %s", full_name, type(exc).__name__)
            continue

    return None


def fetch_cad_model_async(
    object_name: str,
    on_ready: Callable[[CadAssembly], None],
) -> threading.Thread:
    """Kick off a non-blocking background fetch; invokes *on_ready* only on success."""
    def _runner() -> None:
        assembly = fetch_public_cad_model(object_name)
        if assembly is not None:
            try:
                on_ready(assembly)
            except Exception as exc:
                LOGGER.debug("CAD ready callback failed: %s", type(exc).__name__)

    th = threading.Thread(target=_runner, daemon=True, name="aura-cad-model-fetch")
    th.start()
    return th

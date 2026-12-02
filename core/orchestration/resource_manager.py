"""Resource-aware concurrency limit calculator (8 GB RAM safe, psutil optional)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

from .orchestration_settings import DEFAULT_RESOURCE_LIMITS, get_logger, load_settings

_LOG = get_logger("aura.orchestration.resource_manager")

try:
    import psutil  # type: ignore
except ImportError:
    psutil = None


@dataclass(frozen=True)
class SystemSnapshot:
    cpu_count: int
    cpu_percent: float
    available_ram_mb: float
    total_ram_mb: float
    under_pressure: bool


class ResourceManager:
    """Computes safe per-resource concurrency limits based on host capacity."""

    def __init__(self, custom_limits: dict[str, int] | None = None) -> None:
        cfg = load_settings()
        self._base_limits: dict[str, int] = dict(DEFAULT_RESOURCE_LIMITS)
        self._base_limits.update(cfg.get("resource_limits", {}))
        if custom_limits:
            for k, v in custom_limits.items():
                self._base_limits[str(k)] = max(1, int(v))

    def snapshot(self) -> SystemSnapshot:
        cpu_count = os.cpu_count() or 2
        if psutil is not None:
            try:
                vm = psutil.virtual_memory()
                avail_mb = vm.available / (1024 * 1024)
                total_mb = vm.total / (1024 * 1024)
                cpu_pct = float(psutil.cpu_percent(interval=None))
                pressure = avail_mb < 1536.0 or vm.percent >= 85.0 or cpu_pct >= 88.0
                return SystemSnapshot(
                    cpu_count=cpu_count,
                    cpu_percent=cpu_pct,
                    available_ram_mb=avail_mb,
                    total_ram_mb=total_mb,
                    under_pressure=pressure,
                )
            except Exception as exc:
                _LOG.debug("psutil snapshot failed, using fallback: %s", exc)
        # Graceful fallback when psutil is absent (assume 8 GB class PC)
        return SystemSnapshot(
            cpu_count=cpu_count,
            cpu_percent=0.0,
            available_ram_mb=4096.0,
            total_ram_mb=8192.0,
            under_pressure=False,
        )

    def get_limit(self, resource: str) -> int:
        """Return effective concurrency limit for a resource class."""
        base = max(1, int(self._base_limits.get(resource, self._base_limits.get("general", 3))))
        snap = self.snapshot()

        # Hard safety caps for 8 GB RAM / CPU-only PCs
        if resource in {"model", "browser", "desktop"}:
            return 1
        if resource == "cpu":
            cap = 1 if (snap.cpu_count <= 2 or snap.under_pressure) else min(base, 2)
            return max(1, cap)
        if snap.under_pressure:
            return max(1, min(base, 2 if resource in {"network", "lightweight_python"} else 1))
        if snap.total_ram_mb <= 8500.0:
            if resource == "lightweight_python":
                return min(base, 5)
            if resource == "network":
                return min(base, 3)
            if resource == "disk":
                return min(base, 2)
        return base

    def all_limits(self) -> dict[str, int]:
        return {k: self.get_limit(k) for k in self._base_limits}

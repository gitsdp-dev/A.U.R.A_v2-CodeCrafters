"""Benchmark and smoke-test the compiled `aura-engine.exe` sidecar on this machine."""

from __future__ import annotations

import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from screen_agent.aura_engine import AuraEngineClient  # noqa: E402


def main() -> int:
    exe = ROOT / "bin" / "aura-engine.exe"
    if not exe.is_file():
        exe = ROOT / "native" / "buadive" / "target" / "release" / "aura-engine.exe"
    if not exe.is_file():
        print("aura-engine.exe not found", file=sys.stderr)
        return 1

    with tempfile.TemporaryDirectory(prefix="aura-engine-bench-") as tmp:
        client = AuraEngineClient(binary_path=exe, data_dir=Path(tmp))
        try:
            t0 = time.perf_counter()
            health = client.start(timeout_s=10.0)
            cold_start_ms = (time.perf_counter() - t0) * 1000.0

            # Warm RPC ping latency
            pings = []
            for _ in range(10):
                t1 = time.perf_counter()
                client.health()
                pings.append((time.perf_counter() - t1) * 1000.0)

            # Local routing latency (0 model calls)
            route_samples = []
            for cmd in ("open calculator", "scroll down", "stop", "hold on", "switch tab"):
                t1 = time.perf_counter()
                res = client.local_route(cmd)
                route_samples.append((time.perf_counter() - t1) * 1000.0)
                assert res.get("model_calls") == 0

            # Window listing
            t1 = time.perf_counter()
            windows = client.list_windows()
            list_windows_ms = (time.perf_counter() - t1) * 1000.0

            # UIA snapshot
            t1 = time.perf_counter()
            snap = client.uia_dump(max_nodes=60)
            uia_ms = (time.perf_counter() - t1) * 1000.0

            # Tile-based CV diff (two frames)
            client.capture_diff()
            t1 = time.perf_counter()
            diff = client.capture_diff()
            diff_ms = (time.perf_counter() - t1) * 1000.0

            # Process RSS memory via psutil if installed
            rss_mb = None
            try:
                import psutil
                proc = psutil.Process(int(health["pid"]))
                rss_mb = round(proc.memory_info().rss / (1024 * 1024), 2)
            except Exception:
                pass

            # Steer partial stays local (0 model calls)
            steer_res = client.steer("open note", is_final=False, source="voice")
            assert steer_res.get("forwarded_to_model") is False

            # Cancel & clear history
            client.cancel("benchmark test")
            cleared = client.clear_history()
            assert cleared.get("cleared") is True

            state = client.query_state()
            report = {
                "binary": str(exe),
                "binary_mb": round(exe.stat().st_size / (1024 * 1024), 2),
                "protocol": health.get("protocol"),
                "dpi_scale_pct": health.get("dpi_scale_pct"),
                "cold_start_plus_health_ms": round(cold_start_ms, 2),
                "warm_rpc_ping_median_ms": round(statistics.median(pings), 2),
                "local_route_median_ms": round(statistics.median(route_samples), 2),
                "list_windows_ms": round(list_windows_ms, 2),
                "window_count": len(windows),
                "uia_dump_wall_ms": round(uia_ms, 2),
                "uia_dump_internal_ms": snap.get("capture_ms"),
                "uia_total_nodes": snap.get("total_nodes"),
                "cv_diff_wall_ms": round(diff_ms, 2),
                "cv_diff_internal_us": diff.get("elapsed_us"),
                "rss_mb": rss_mb,
                "model_calls": state.get("model_calls"),
                "held_inputs": state.get("held_inputs"),
            }
            out_path = ROOT / "reports" / "buadive_engine_benchmark.json"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
            print(json.dumps(report, indent=2))
            return 0
        finally:
            client.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())

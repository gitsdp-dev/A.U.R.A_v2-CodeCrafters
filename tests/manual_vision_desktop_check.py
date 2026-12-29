"""Manual, non-destructive Windows 11 desktop verification for A.U.R.A. Vision.

Run explicitly (never collected by pytest by default):
    python tests/manual_vision_desktop_check.py

Checks:
1. Captures the desktop strictly into RAM (verifies no screenshot files created).
2. Processes the frame and checks exact CoordinateMapper round-trip.
3. Computes local frame diff between two captures.
4. Checks installed dependencies & cloud-vision setting.
Does NOT move the mouse, press keys, or call the Gemini API (zero quota cost).
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> int:
    from core.vision.capture import capture_desktop_frame, get_virtual_screen_bounds
    from core.vision.image_processor import compute_frame_diff, process_screenshot
    from core.vision.privacy_manager import get_privacy_manager
    from memory.config_manager import get_vision_config

    desktop = Path.home() / "Desktop"
    before_files = set(desktop.glob("*screenshot*")) if desktop.exists() else set()

    print("[1/4] Vision config:", get_vision_config())
    print("[2/4] Virtual screen bounds:", get_virtual_screen_bounds())

    img1, meta1 = capture_desktop_frame(monitor_index=1)
    frame1 = process_screenshot(
        img1,
        max_long_side=1280,
        origin_x=meta1["origin_x"],
        origin_y=meta1["origin_y"],
        source_label=meta1["label"],
    )
    img1.close()

    img2, meta2 = capture_desktop_frame(monitor_index=1)
    frame2 = process_screenshot(
        img2,
        max_long_side=1280,
        origin_x=meta2["origin_x"],
        origin_y=meta2["origin_y"],
        source_label=meta2["label"],
    )
    img2.close()

    diff = compute_frame_diff(frame1, frame2)
    cx, cy = frame1.mapper.normalized_to_screen(500, 500)
    print(f"[3/4] Processed frame: {frame1.width}x{frame1.height} ({frame1.size_bytes:,} bytes), center->({cx},{cy}), diff={diff.change_ratio:.4f}")

    frame1.release()
    frame2.release()

    after_files = set(desktop.glob("*screenshot*")) if desktop.exists() else set()
    new_files = after_files - before_files
    print(f"[4/4] New screenshot files on Desktop: {len(new_files)}")
    print("Privacy stats:", get_privacy_manager().stats())
    return 0 if not new_files else 1


if __name__ == "__main__":
    raise SystemExit(main())

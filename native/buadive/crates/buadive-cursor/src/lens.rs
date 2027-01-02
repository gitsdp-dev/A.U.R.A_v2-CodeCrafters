use crate::annotate::{clear_screen_annotations, show_screen_annotations, AnnotationItem};
use crate::screenshot::{capture_screenshot, ScreenResolution, ScreenshotResult, ScreenshotScope};
use anyhow::{anyhow, Result};
use parking_lot::RwLock;
use serde::{Deserialize, Serialize};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;

#[cfg(windows)]
#[path = "lens/windows.rs"]
mod platform;
#[cfg(target_os = "macos")]
#[path = "lens/macos.rs"]
mod platform;
#[cfg(target_os = "linux")]
#[path = "lens/linux.rs"]
mod platform;

use platform::{resolve_root_hwnd_at, window_rect_of};

/// Read the physical user's pointer, never the animated agent overlay.
pub fn user_pointer() -> Option<(i32, i32, isize)> {
    let (x, y) = crate::cursor_pos()?;
    Some((x, y, resolve_root_hwnd_at(x, y)?))
}

static NEXT_LENS_ID: AtomicU64 = AtomicU64::new(1);

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum LensMode {
    /// Circle/point at a control and ask what it does — places a brief explanation beside it without clicking.
    #[default]
    ShowMe,
    /// Highlight the next control, wait for user action, and advance when the screen changes.
    AssistMe,
    /// Structured selection input for an action — verifies both endpoints; gesture alone never grants authorization.
    DoIt,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum LensGesture {
    Point {
        x: i32,
        y: i32,
    },
    Circle {
        cx: i32,
        cy: i32,
        rx: i32,
        ry: i32,
        bounds: (i32, i32, i32, i32),
    },
    Box {
        left: i32,
        top: i32,
        right: i32,
        bottom: i32,
    },
    Arrow {
        from: (i32, i32),
        to: (i32, i32),
    },
    MultiSelect {
        regions: Vec<LensGesture>,
    },
}

impl LensGesture {
    /// Physical bounding box `(left, top, right, bottom)` enclosing this gesture (handles negative coords).
    pub fn physical_bounds(&self) -> (i32, i32, i32, i32) {
        match self {
            LensGesture::Point { x, y } => (*x - 16, *y - 16, *x + 16, *y + 16),
            LensGesture::Circle { bounds, .. } => *bounds,
            LensGesture::Box {
                left,
                top,
                right,
                bottom,
            } => (*left, *top, *right, *bottom),
            LensGesture::Arrow { from, to } => (
                from.0.min(to.0) - 16,
                from.1.min(to.1) - 16,
                from.0.max(to.0) + 16,
                from.1.max(to.1) + 16,
            ),
            LensGesture::MultiSelect { regions } => {
                let mut l = i32::MAX;
                let mut t = i32::MAX;
                let mut r = i32::MIN;
                let mut b = i32::MIN;
                for reg in regions {
                    let (rl, rt, rr, rb) = reg.physical_bounds();
                    l = l.min(rl);
                    t = t.min(rt);
                    r = r.max(rr);
                    b = b.max(rb);
                }
                if l == i32::MAX {
                    (0, 0, 0, 0)
                } else {
                    (l, t, r, b)
                }
            }
        }
    }

    /// Physical anchor center used to resolve monitor/DPI and target window identity.
    pub fn anchor_point(&self) -> (i32, i32) {
        match self {
            LensGesture::Point { x, y } => (*x, *y),
            LensGesture::Circle { cx, cy, .. } => (*cx, *cy),
            LensGesture::Box {
                left,
                top,
                right,
                bottom,
            } => ((left + right) / 2, (top + bottom) / 2),
            LensGesture::Arrow { from, .. } => *from,
            LensGesture::MultiSelect { regions } => regions
                .first()
                .map(Self::anchor_point)
                .unwrap_or((0, 0)),
        }
    }

    pub fn to_preview_annotations(&self, color: &str) -> Vec<AnnotationItem> {
        let mut items = Vec::new();
        self.push_preview_annotations(color, &mut items);
        items
    }

    fn push_preview_annotations(&self, color: &str, out: &mut Vec<AnnotationItem>) {
        match self {
            LensGesture::Point { x, y } => out.push(AnnotationItem::Circle {
                cx: *x,
                cy: *y,
                rx: 14,
                ry: Some(14),
                color: Some(color.to_string()),
                label: Some("Selected point".into()),
            }),
            LensGesture::Circle { cx, cy, rx, ry, .. } => out.push(AnnotationItem::Circle {
                cx: *cx,
                cy: *cy,
                rx: (*rx).max(12),
                ry: Some((*ry).max(12)),
                color: Some(color.to_string()),
                label: Some("Dive Lens".into()),
            }),
            LensGesture::Box {
                left,
                top,
                right,
                bottom,
            } => out.push(AnnotationItem::Box {
                x: *left,
                y: *top,
                width: (right - left).max(12),
                height: (bottom - top).max(12),
                color: Some(color.to_string()),
                label: Some("Dive Lens".into()),
                fill_alpha: Some(24),
            }),
            LensGesture::Arrow { from, to } => {
                out.push(AnnotationItem::Circle {
                    cx: from.0,
                    cy: from.1,
                    rx: 10,
                    ry: Some(10),
                    color: Some(color.to_string()),
                    label: Some("From".into()),
                });
                out.push(AnnotationItem::Arrow {
                    from_x: from.0,
                    from_y: from.1,
                    to_x: to.0,
                    to_y: to.1,
                    color: Some(color.to_string()),
                    label: Some("To".into()),
                });
            }
            LensGesture::MultiSelect { regions } => {
                for reg in regions {
                    reg.push_preview_annotations(color, out);
                }
            }
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MonitorBinding {
    pub monitor_id: isize,
    pub dpi_x: u32,
    pub dpi_y: u32,
    pub scale: f32,
    pub monitor_rect: (i32, i32, i32, i32),
}

impl MonitorBinding {
    /// Resolves monitor handle, effective per-monitor DPI scale, and monitor bounds for any
    /// physical screen point (including negative coordinates on upper/left monitors).
    pub fn from_physical_point(x: i32, y: i32) -> Self {
        platform::monitor_at(x, y)
    }

    /// Converts a physical screen point to monitor-relative logical DIP coordinates.
    pub fn to_logical(&self, phys_x: i32, phys_y: i32) -> (f32, f32) {
        let s = self.scale.max(0.5);
        (
            (phys_x - self.monitor_rect.0) as f32 / s,
            (phys_y - self.monitor_rect.1) as f32 / s,
        )
    }
}

/// Complete Dive Lens selection bound to monitor, DPI, physical coords, window identity,
/// and screen revision (DIVE2.md §Dive Lens).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LensSelection {
    pub id: u64,
    pub mode: LensMode,
    pub gesture: LensGesture,
    pub monitor: MonitorBinding,
    pub window_hwnd: isize,
    pub window_title: String,
    pub window_rect_at_select: (i32, i32, i32, i32),
    pub screen_revision: u64,
    /// Optional destination window identity when `gesture` is an `Arrow` across windows.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub dest_window_hwnd: Option<isize>,
}

impl LensSelection {
    pub fn build(
        mode: LensMode,
        gesture: LensGesture,
        window_hwnd: isize,
        window_title: impl Into<String>,
        window_rect: (i32, i32, i32, i32),
        screen_revision: u64,
    ) -> Self {
        let (ax, ay) = gesture.anchor_point();
        let monitor = MonitorBinding::from_physical_point(ax, ay);
        let dest_window_hwnd = match &gesture {
            LensGesture::Arrow { to, .. } => resolve_root_hwnd_at(to.0, to.1),
            _ => None,
        };
        Self {
            id: NEXT_LENS_ID.fetch_add(1, Ordering::Relaxed),
            mode,
            gesture,
            monitor,
            window_hwnd,
            window_title: window_title.into(),
            window_rect_at_select: window_rect,
            screen_revision,
            dest_window_hwnd,
        }
    }

    /// Checks whether the bound window stayed in place and active (detects mid-selection window moves!).
    pub fn is_still_valid(
        &self,
        current_window_hwnd: isize,
        current_window_rect: (i32, i32, i32, i32),
        tolerance_px: i32,
    ) -> bool {
        if self.window_hwnd != 0 && current_window_hwnd != self.window_hwnd {
            return false;
        }
        let r0 = self.window_rect_at_select;
        let r1 = current_window_rect;
        (r0.0 - r1.0).abs() <= tolerance_px
            && (r0.1 - r1.1).abs() <= tolerance_px
            && (r0.2 - r1.2).abs() <= tolerance_px
            && (r0.3 - r1.3).abs() <= tolerance_px
    }

    /// Shows the click-through selection preview on screen.
    pub fn show_preview(&self) -> Result<usize> {
        let items = self.gesture.to_preview_annotations("cyan");
        show_screen_annotations(items, 12_000, false)
    }

    /// Captures a tight crop of ONLY the selected region after hiding our annotation overlay so
    /// Dive's own UI never contaminates the visual input (DIVE2.md §Dive Lens).
    pub fn capture_crop_hiding_overlay(
        &self,
        resolution: ScreenResolution,
        pad_px: i32,
        restore_preview: bool,
    ) -> Result<ScreenshotResult> {
        let _ = clear_screen_annotations();
        std::thread::sleep(Duration::from_millis(28));

        let (l, t, r, b) = self.gesture.physical_bounds();
        let pad = pad_px.clamp(0, 120);
        let left = l - pad;
        let top = t - pad;
        let width = (r - l + pad * 2).max(32);
        let height = (b - t + pad * 2).max(32);
        let shot = capture_screenshot(
            resolution,
            ScreenshotScope::Region {
                left,
                top,
                width,
                height,
            },
            &[],
        );
        if restore_preview {
            let _ = self.show_preview();
        }
        shot
    }
}

/// Classifies a freehand physical-coordinate stroke into Point, Circle, Box, or Arrow.
pub fn classify_lens_stroke(points: &[(i32, i32)]) -> Result<LensGesture> {
    if points.is_empty() {
        return Err(anyhow!("Dive Lens stroke has no points"));
    }
    let first = points[0];
    let last = points[points.len() - 1];
    let (mut min_x, mut min_y, mut max_x, mut max_y) = (first.0, first.1, first.0, first.1);
    let mut path_len = 0.0f64;

    for w in points.windows(2) {
        let (x0, y0) = w[0];
        let (x1, y1) = w[1];
        min_x = min_x.min(x1);
        min_y = min_y.min(y1);
        max_x = max_x.max(x1);
        max_y = max_y.max(y1);
        path_len += ((x1 - x0) as f64).hypot((y1 - y0) as f64);
    }

    let width = max_x - min_x;
    let height = max_y - min_y;
    let diag = (width as f64).hypot(height as f64);
    if diag < 18.0 || path_len < 22.0 {
        return Ok(LensGesture::Point {
            x: (min_x + max_x) / 2,
            y: (min_y + max_y) / 2,
        });
    }

    let end_gap = ((last.0 - first.0) as f64).hypot((last.1 - first.1) as f64);
    let straightness = end_gap / path_len.max(1.0);

    // Directional open stroke from source to destination -> Arrow!
    if straightness >= 0.58 && end_gap >= 36.0 {
        return Ok(LensGesture::Arrow {
            from: first,
            to: last,
        });
    }

    // Closed or looped lasso -> Circle (or Box when wide & flat with sharp bounds)
    let cx = (min_x + max_x) / 2;
    let cy = (min_y + max_y) / 2;
    let rx = (width / 2).max(12);
    let ry = (height / 2).max(12);
    if end_gap <= diag * 0.55 || points.len() >= 6 {
        Ok(LensGesture::Circle {
            cx,
            cy,
            rx,
            ry,
            bounds: (min_x, min_y, max_x, max_y),
        })
    } else {
        Ok(LensGesture::Box {
            left: min_x,
            top: min_y,
            right: max_x,
            bottom: max_y,
        })
    }
}

/// Thread-safe holder for the user's current Dive Lens selection (supports multi-select & Esc clear).
#[derive(Clone, Default)]
pub struct DiveLensStore {
    active: Arc<RwLock<Option<LensSelection>>>,
}

impl DiveLensStore {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn set(&self, selection: LensSelection) {
        *self.active.write() = Some(selection);
    }

    /// Appends another gesture into an existing selection (turning it into `MultiSelect`).
    pub fn append_gesture(&self, gesture: LensGesture, mode: LensMode, screen_revision: u64) -> LensSelection {
        let mut guard = self.active.write();
        if let Some(existing) = guard.as_mut() {
            let merged = match existing.gesture.clone() {
                LensGesture::MultiSelect { mut regions } => {
                    regions.push(gesture);
                    LensGesture::MultiSelect { regions }
                }
                first => LensGesture::MultiSelect {
                    regions: vec![first, gesture],
                },
            };
            existing.gesture = merged;
            existing.mode = mode;
            existing.screen_revision = screen_revision;
            return existing.clone();
        }
        let (ax, ay) = gesture.anchor_point();
        let hwnd = resolve_root_hwnd_at(ax, ay).unwrap_or(0);
        let rect = window_rect_of(hwnd).unwrap_or((0, 0, 0, 0));
        let sel = LensSelection::build(mode, gesture, hwnd, "", rect, screen_revision);
        *guard = Some(sel.clone());
        sel
    }

    pub fn current(&self) -> Option<LensSelection> {
        self.active.read().clone()
    }

    /// Esc clears the selection and hides the preview overlay immediately.
    pub fn clear(&self) {
        *self.active.write() = None;
        let _ = clear_screen_annotations();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn classifies_point_circle_arrow_and_multiselect_with_negative_monitor_coords() {
        // Point on upper/left negative-coordinate monitor
        let pt = classify_lens_stroke(&[(-1200, -640), (-1196, -638)]).unwrap();
        assert_eq!(pt, LensGesture::Point { x: -1198, y: -639 });

        // Arrow from negative monitor to primary monitor
        let arrow = classify_lens_stroke(&[(-800, -400), (-500, -250), (-200, -100), (120, 80)]).unwrap();
        assert_eq!(
            arrow,
            LensGesture::Arrow {
                from: (-800, -400),
                to: (120, 80),
            }
        );

        // Closed circle lasso on negative monitor
        let mut loop_pts = Vec::new();
        for i in 0..=24 {
            let theta = 2.0 * std::f64::consts::PI * (i as f64) / 24.0;
            loop_pts.push((
                (-900.0 + 70.0 * theta.cos()).round() as i32,
                (-500.0 + 45.0 * theta.sin()).round() as i32,
            ));
        }
        let circle = classify_lens_stroke(&loop_pts).unwrap();
        assert!(matches!(circle, LensGesture::Circle { cx, cy, .. } if (cx + 900).abs() <= 2 && (cy + 500).abs() <= 2));

        // Multi-select combines bounds cleanly
        let multi = LensGesture::MultiSelect {
            regions: vec![pt, circle],
        };
        let (l, t, r, b) = multi.physical_bounds();
        assert!(l <= -1214 && t <= -655 && r >= -830 && b >= -455);
        assert!(multi.to_preview_annotations("cyan").len() >= 2);
    }

    #[test]
    fn detects_mixed_dpi_scaling_and_invalidates_moved_window_mid_selection() {
        let mon = MonitorBinding {
            monitor_id: 42,
            dpi_x: 144,
            dpi_y: 144,
            scale: 1.5,
            monitor_rect: (-1920, 0, 0, 1080),
        };
        let (lx, ly) = mon.to_logical(-1620, 150);
        assert!((lx - 200.0).abs() < 0.01);
        assert!((ly - 100.0).abs() < 0.01);

        let sel = LensSelection {
            id: 1,
            mode: LensMode::ShowMe,
            gesture: LensGesture::Point { x: 400, y: 300 },
            monitor: mon,
            window_hwnd: 777,
            window_title: "Blender 5.3".into(),
            window_rect_at_select: (100, 100, 1500, 900),
            screen_revision: 5,
            dest_window_hwnd: None,
        };
        assert!(sel.is_still_valid(777, (100, 100, 1500, 900), 4));
        // Window moved by 40px mid-selection -> invalidated!
        assert!(!sel.is_still_valid(777, (140, 100, 1540, 900), 4));
        // Different window took focus -> invalidated!
        assert!(!sel.is_still_valid(888, (100, 100, 1500, 900), 4));
    }

    #[test]
    fn lens_store_accumulates_multiselect_and_clears_on_escape() {
        let store = DiveLensStore::new();
        let g1 = LensGesture::Point { x: 100, y: 120 };
        let g2 = LensGesture::Point { x: 240, y: 120 };
        store.append_gesture(g1, LensMode::DoIt, 1);
        let merged = store.append_gesture(g2, LensMode::DoIt, 2);
        assert!(matches!(merged.gesture, LensGesture::MultiSelect { ref regions } if regions.len() == 2));
        store.clear();
        assert!(store.current().is_none());
    }
}

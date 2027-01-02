mod ink;
pub use ink::Ink;
use anyhow::{anyhow, Result};
use crate::panel::{monitor_at, pump_messages, Panel};
use fontdue::Font;
use crate::typography::{inter, measure_text, draw_text as draw_text_premul};
use serde::{Deserialize, Serialize};
use std::sync::{mpsc, OnceLock};
use std::time::{Duration, Instant};
use tiny_skia::{
    Color, FillRule, LineCap, LineJoin, Paint, PathBuilder, Pixmap, Stroke, Transform,
};

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "lowercase")]
pub enum AnnotationItem {
    #[serde(alias = "rect", alias = "highlight")]
    Box {
        x: i32,
        y: i32,
        width: i32,
        height: i32,
        #[serde(default)]
        color: Option<String>,
        #[serde(default)]
        label: Option<String>,
        #[serde(default)]
        fill_alpha: Option<u8>,
    },
    #[serde(alias = "oval", alias = "ellipse")]
    Circle {
        cx: i32,
        cy: i32,
        rx: i32,
        #[serde(default)]
        ry: Option<i32>,
        #[serde(default)]
        color: Option<String>,
        #[serde(default)]
        label: Option<String>,
    },
    Arrow {
        from_x: i32,
        from_y: i32,
        to_x: i32,
        to_y: i32,
        #[serde(default)]
        color: Option<String>,
        #[serde(default)]
        label: Option<String>,
    },
    #[serde(alias = "polyline", alias = "stroke", alias = "freehand")]
    Line {
        points: Vec<(i32, i32)>,
        #[serde(default)]
        color: Option<String>,
        #[serde(default)]
        width: Option<f32>,
    },
    #[serde(alias = "text", alias = "callout")]
    Label {
        x: i32,
        y: i32,
        text: String,
        #[serde(default)]
        color: Option<String>,
    },
}

enum AnnotateCmd {
    Show {
        items: Vec<AnnotationItem>,
        duration_ms: u64,
        append: bool,
        ink: Vec<Ink>,
    },
    Clear,
}

static OVERLAY: OnceLock<mpsc::Sender<AnnotateCmd>> = OnceLock::new();

fn overlay_tx() -> Result<&'static mpsc::Sender<AnnotateCmd>> {
    if let Some(tx) = OVERLAY.get() {
        return Ok(tx);
    }
    let (tx, rx) = mpsc::channel::<AnnotateCmd>();
    std::thread::Builder::new()
        .name("buadive-screen-annotate".into())
        .spawn(move || {
            if let Err(e) = run_annotate_loop(rx) {
                tracing::warn!("Screen annotation overlay loop ended: {e:#}");
            }
        })?;
    let _ = OVERLAY.set(tx);
    OVERLAY
        .get()
        .ok_or_else(|| anyhow!("failed to initialize screen annotation overlay"))
}

/// Draws one or more click-through highlights, boxes, circles, arrows, freehand lines, and
/// callout labels directly over the user's Windows desktop without stealing focus or blocking input.
///
/// `duration_ms == 0` persists until `clear_screen_annotations()` is called; default is 9000 ms.
pub fn show_screen_annotations(
    items: Vec<AnnotationItem>,
    duration_ms: u64,
    append: bool,
) -> Result<usize> {
    show_with_pointer(items, duration_ms, append, None, 0)
}

/// Preview the stroke independently of native input. Numbered controls and
/// large multi-mark overlays appear immediately so they remain usable.
pub fn show_with_pointer(
    items: Vec<AnnotationItem>, duration_ms: u64, append: bool,
    cursor: Option<&crate::CursorAnimator>, glide_ms: u64,
) -> Result<usize> {
    if items.is_empty() {
        return Err(anyhow!("annotate_screen requires at least one annotation item"));
    }
    let count = items.len();
    let tx = overlay_tx()?;
    let ink = cursor.map_or_else(Vec::new, |c| {
        let strokes = Ink::sequence(&items, Instant::now(), glide_ms);
        if strokes.is_empty() { c.hide(); } else { c.trace(strokes.clone()); }
        strokes
    });
    tx.send(AnnotateCmd::Show {
            ink,
            items,
            duration_ms,
            append,
        })
        .map_err(|_| anyhow!("screen annotation overlay channel closed"))?;
    Ok(count)
}

/// Immediately hides and clears all active on-screen annotations.
pub fn clear_screen_annotations() -> Result<()> {
    if let Some(tx) = OVERLAY.get() {
        let _ = tx.send(AnnotateCmd::Clear);
    }
    Ok(())
}

/// Reveal the current stroke while retaining completed marks, including earlier appends.
pub fn annotation_frame(
    items: &[AnnotationItem], strokes: &[Ink], now: Instant,
) -> Option<(i32, i32, Pixmap)> {
    if let Some(i) = strokes.iter().position(|s| now < s.end()) {
        let ink = &strokes[i];
        let index = items.len().checked_sub(strokes.len())? + i;
        let (previous, rest) = items.split_at(index);
        let last = rest.first()?;
        if ink.progress(now) <= 0. {
            return render_annotations(previous, inter(true));
        }
        let mut visible = previous.to_vec();
        visible.push(ink.partial(last, now));
        return render_annotations(&visible, inter(true));
    }
    render_annotations(items, inter(true))
}

fn run_annotate_loop(rx: mpsc::Receiver<AnnotateCmd>) -> Result<()> {
    let panel = Panel::new("BUADiveScreenAnnotateClass", "BUADive Screen Annotations")?;
    let mut items = Vec::new();
    let mut expires: Option<Instant> = None;
    let mut ink = Vec::new();
    let mut visible = false;
    let mut cached = None;
    loop {
        pump_messages();
        let fading = expires.is_some_and(|end| end.saturating_duration_since(Instant::now()) <= Duration::from_millis(175));
        let wait = if !ink.is_empty() || fading { 14 } else { 100 };
        let mut dirty = !ink.is_empty();
        match rx.recv_timeout(Duration::from_millis(wait)) {
            Ok(AnnotateCmd::Show { items: added, duration_ms, append, ink: trace }) => {
                if !append { items.clear(); }
                items.extend(added);
                // Avoid repeatedly uploading a full virtual desktop to a layered window.
                ink = trace;
                if !ink.is_empty() && compute_bounds(&items).is_some_and(|(_,_,w,h)| w*h > 1_200_000) {
                    ink.clear();
                }
                let end = ink.last().map_or_else(Instant::now, Ink::end);
                expires = (duration_ms != 0).then(|| end + Duration::from_millis(duration_ms.clamp(500, 120_000)));
                dirty = true;
            }
            Ok(AnnotateCmd::Clear) => expires = Some(Instant::now()),
            Err(mpsc::RecvTimeoutError::Timeout) => {}
            Err(mpsc::RecvTimeoutError::Disconnected) => break,
        }
        let now = Instant::now();
        let alpha = expires.map_or(1., |end| (end.saturating_duration_since(now).as_secs_f32()/0.16).min(1.));
        if alpha <= 0. {
            items.clear();
            expires = None;
            ink.clear();
            cached = None;
        } else if dirty {
            cached = annotation_frame(&items, &ink, now);
            if ink.last().is_some_and(|stroke| now >= stroke.end()) { ink.clear(); }
        }
        if let Some((x,y,frame)) = cached.as_ref() {
            if dirty || alpha < 1. { panel.present(*x, *y, frame, alpha); }
            if !visible {
                panel.raise();
                panel.set_visible(true);
                visible = true;
            }
        } else if visible {
            panel.set_visible(false);
            visible = false;
        }
    }
    Ok(())
}

const CALLOUT_PADDING: i32 = 12;

// Lay out callouts once in screen coordinates, before allocating the transparent surface.
struct Callout {
    x: i32, y: i32, width: i32, text: String,
}

fn callout(item: &AnnotationItem, font: Option<&Font>) -> Option<Callout> {
    let (x, top, bottom, label, standalone) = match item {
        AnnotationItem::Box { x, y, height, label, .. } =>
            (*x, *y, y + height, label.as_ref()?, false),
        AnnotationItem::Circle { cx, cy, rx, ry, label, .. } => {
            let r = ry.unwrap_or(*rx).abs();
            (cx - rx.abs(), cy - r, cy + r, label.as_ref()?, false)
        }
        AnnotationItem::Arrow { from_x, from_y, label, .. } =>
            (*from_x, *from_y, *from_y, label.as_ref()?, false),
        AnnotationItem::Label { x, y, text, .. } => (*x, *y, *y, text, true),
        AnnotationItem::Line { .. } => return None,
    };
    let text = label.split_whitespace().collect::<Vec<_>>().join(" ");
    if text.is_empty() { return None; }
    let text = crate::typography::fit(&text, 14., font, 340.);
    let width = measure_text(&text, 14., font).ceil() as i32 + 2 * CALLOUT_PADDING;
    let mut pos = Callout { x, y: if standalone { top } else { top - 38 }, width, text };
    let screen = monitor_at(x, top);
    let fits = |x: i32| screen.is_none_or(|(l, _, r, _)| x >= l + 6 && x + width <= r - 6);
    match item {
        AnnotationItem::Arrow { from_x, from_y, to_x, to_y, .. } => {
            // Put the caption behind the tail so even an upward arrow stays legible.
            let behind = if to_x >= from_x { from_x - width - 9 } else { from_x + 9 };
            if fits(behind) {
                pos.x = behind;
                pos.y = from_y - 15;
            } else if to_y < from_y {
                pos.y = from_y + 8;
            }
        }
        AnnotationItem::Circle { cx, cy, rx, .. } => {
            // Beside a small control keeps the row above it unobstructed.
            let left = cx - rx.abs() - width - 10;
            let right = cx + rx.abs() + 10;
            if let Some(side) = [left, right].into_iter().find(|x| fits(*x)) {
                pos.x = side;
                pos.y = cy - 15;
            }
        }
        _ => {}
    }
    if let Some((left, screen_top, right, screen_bottom)) = screen {
        pos.x = pos.x.clamp(left + 6, (right - width - 6).max(left + 6));
        if !standalone && pos.y < screen_top + 6 { pos.y = bottom + 8; }
        pos.y = pos.y.clamp(screen_top + 6, (screen_bottom - 36).max(screen_top + 6));
    }
    Some(pos)
}

fn layout_labels(items: &[AnnotationItem], font: Option<&Font>) -> Vec<Callout> {
    let mut placed: Vec<Callout> = Vec::new();
    for item in items {
        let Some(mut label) = callout(item, font) else { continue };
        // Explicit text and numbered hints keep their exact screen coordinates.
        if !matches!(item, AnnotationItem::Label { .. }) {
            let screen = monitor_at(label.x, label.y);
            for offset in [0, -36, 36, -72, 72] {
                let y = label.y + offset;
                if screen.is_some_and(|(_, top, _, bottom)| y < top + 4 || y + 34 > bottom) { continue; }
                if !placed.iter().any(|p| (p.y - y).abs() < 34 && label.x < p.x + p.width + 4
                    && p.x < label.x + label.width + 4) {
                    label.y = y;
                    break;
                }
            }
        }
        placed.push(label);
    }
    placed
}

pub fn compute_bounds(items: &[AnnotationItem]) -> Option<(i32, i32, i32, i32)> {
    let labels = layout_labels(items, inter(true));
    bounds(items, &labels)
}

fn bounds(items: &[AnnotationItem], labels: &[Callout]) -> Option<(i32, i32, i32, i32)> {
    let (mut l, mut t, mut r, mut b) = (i32::MAX, i32::MAX, i32::MIN, i32::MIN);
    let mut include = |x: i32, y: i32| {
        l = l.min(x);
        t = t.min(y);
        r = r.max(x);
        b = b.max(y);
    };
    for item in items {
        match item {
            AnnotationItem::Box { x, y, width, height, .. } => {
                include(*x, *y);
                include(x + (*width).max(6), y + (*height).max(6));
            }
            AnnotationItem::Circle { cx, cy, rx, ry, .. } => {
                let ry = ry.unwrap_or(*rx).abs().max(6);
                include(cx - rx.abs(), cy - ry);
                include(cx + rx.abs(), cy + ry);
            }
            AnnotationItem::Arrow { from_x, from_y, to_x, to_y, .. } => {
                include(*from_x, *from_y);
                include(*to_x, *to_y);
            }
            AnnotationItem::Line { points, .. } => {
                for &(x, y) in points { include(x, y); }
            }
            AnnotationItem::Label { .. } => {}
        }
    }
    for label in labels {
        include(label.x, label.y);
        include(label.x + label.width, label.y + 30);
    }
    if l == i32::MAX { return None; }
    Some((l - 20, t - 20, (r - l + 40).clamp(16, 3840), (b - t + 40).clamp(16, 2160)))
}

fn render_annotations(items: &[AnnotationItem], font: Option<&Font>) -> Option<(i32, i32, Pixmap)> {
    let labels = layout_labels(items, font);
    let (ox, oy, w, h) = bounds(items, &labels)?;
    let mut pixmap = Pixmap::new(w as u32, h as u32)?;

    for item in items {
        match item {
            AnnotationItem::Box {
                x,
                y,
                width,
                height,
                color,
                label: _,
                fill_alpha,
            } => {
                let rgb = parse_color(color.as_deref());
                let lx = (*x - ox) as f32;
                let ly = (*y - oy) as f32;
                let lw = (*width).max(6) as f32;
                let lh = (*height).max(6) as f32;

                // Translucent highlight fill + crisp accent outline
                if let Some(path) = rounded_rect(lx, ly, lw, lh, 7.0) {
                    let mut fill = Paint::default();
                    fill.set_color(Color::from_rgba8(
                        rgb.0,
                        rgb.1,
                        rgb.2,
                        fill_alpha.unwrap_or(18),
                    ));
                    fill.anti_alias = true;
                    pixmap.fill_path(&path, &fill, FillRule::Winding, Transform::identity(), None);

                    let mut border = Paint::default();
                    border.set_color(Color::from_rgba8(rgb.0, rgb.1, rgb.2, 245));
                    border.anti_alias = true;
                    pixmap.stroke_path(
                        &path,
                        &border,
                        &Stroke { width: 2.0, ..Stroke::default() },
                        Transform::identity(),
                        None,
                    );
                }

            }

            AnnotationItem::Circle {
                cx,
                cy,
                rx,
                ry,
                color,
                label: _,
            } => {
                let rgb = parse_color(color.as_deref());
                let lcx = (*cx - ox) as f32;
                let lcy = (*cy - oy) as f32;
                let rx_f = rx.abs().max(6) as f32;
                let ry_f = ry.unwrap_or(*rx).abs().max(6) as f32;

                if let Some(path) = ellipse_path(lcx, lcy, rx_f, ry_f) {
                    let mut fill = Paint::default();
                    fill.set_color(Color::from_rgba8(rgb.0, rgb.1, rgb.2, 17));
                    fill.anti_alias = true;
                    pixmap.fill_path(&path, &fill, FillRule::Winding, Transform::identity(), None);

                    let mut border = Paint::default();
                    border.set_color(Color::from_rgba8(rgb.0, rgb.1, rgb.2, 245));
                    border.anti_alias = true;
                    pixmap.stroke_path(
                        &path,
                        &border,
                        &Stroke { width: 2.0, ..Stroke::default() },
                        Transform::identity(),
                        None,
                    );
                }

            }

            AnnotationItem::Arrow {
                from_x,
                from_y,
                to_x,
                to_y,
                color,
                label: _,
            } => {
                let rgb = parse_color(color.as_deref());
                let x0 = (*from_x - ox) as f32;
                let y0 = (*from_y - oy) as f32;
                let x1 = (*to_x - ox) as f32;
                let y1 = (*to_y - oy) as f32;
                let dx = x1 - x0;
                let dy = y1 - y0;
                let len = dx.hypot(dy).max(1.0);
                let ux = dx / len;
                let uy = dy / len;
                let head_len = 13.0f32.min(len * 0.45);
                let head_w = 6.5f32;
                let shaft_end_x = x1 - ux * (head_len * 0.7);
                let shaft_end_y = y1 - uy * (head_len * 0.7);

                let mut pb = PathBuilder::new();
                pb.move_to(x0, y0);
                pb.line_to(shaft_end_x, shaft_end_y);
                if let Some(shaft) = pb.finish() {
                    let mut line_p = Paint::default();
                    line_p.set_color(Color::from_rgba8(rgb.0, rgb.1, rgb.2, 250));
                    line_p.anti_alias = true;
                    pixmap.stroke_path(
                        &shaft,
                        &line_p,
                        &Stroke {
                            width: 2.6,
                            line_cap: LineCap::Round,
                            ..Stroke::default()
                        },
                        Transform::identity(),
                        None,
                    );
                }

                // Crisp filled arrowhead
                let bx = x1 - ux * head_len;
                let by = y1 - uy * head_len;
                let px = -uy * head_w;
                let py = ux * head_w;
                let mut head_pb = PathBuilder::new();
                head_pb.move_to(x1, y1);
                head_pb.line_to(bx + px, by + py);
                head_pb.line_to(bx - px, by - py);
                head_pb.close();
                if let Some(head) = head_pb.finish() {
                    let mut hp = Paint::default();
                    hp.set_color(Color::from_rgba8(rgb.0, rgb.1, rgb.2, 255));
                    hp.anti_alias = true;
                    pixmap.fill_path(&head, &hp, FillRule::Winding, Transform::identity(), None);
                }

            }

            AnnotationItem::Line {
                points,
                color,
                width,
            } => {
                if points.len() < 2 {
                    continue;
                }
                let rgb = parse_color(color.as_deref());
                let stroke_w = width.unwrap_or(4.0).clamp(1.5, 24.0);
                let mut pb = PathBuilder::new();
                pb.move_to((points[0].0 - ox) as f32, (points[0].1 - oy) as f32);
                for &(px, py) in &points[1..] {
                    pb.line_to((px - ox) as f32, (py - oy) as f32);
                }
                if let Some(path) = pb.finish() {
                    let mut p = Paint::default();
                    p.set_color(Color::from_rgba8(rgb.0, rgb.1, rgb.2, 245));
                    p.anti_alias = true;
                    pixmap.stroke_path(
                        &path,
                        &p,
                        &Stroke {
                            width: stroke_w,
                            line_cap: LineCap::Round,
                            line_join: LineJoin::Round,
                            ..Stroke::default()
                        },
                        Transform::identity(),
                        None,
                    );
                }
            }

            AnnotationItem::Label { .. } => {}
        }
    }
    for label in &labels {
        let x = (label.x - ox) as f32;
        let y = (label.y - oy) as f32;
        let w = label.width as f32;
        let mut paint = Paint::default();
        for (spread, dy, alpha) in [(4., 2., 12), (2., 1., 21), (1., 1., 32)] {
            let path = rounded_rect(x - spread, y + dy - spread, w + spread * 2., 30. + spread * 2., 8. + spread)?;
            paint.set_color(Color::from_rgba8(0, 0, 0, alpha));
            pixmap.fill_path(&path, &paint, FillRule::Winding, Transform::identity(), None);
        }
        let path = rounded_rect(x, y, w, 30., 8.)?;
        paint.set_color(Color::from_rgba8(16, 16, 19, 255));
        pixmap.fill_path(&path, &paint, FillRule::Winding, Transform::identity(), None);
        paint.set_color(Color::from_rgba8(255, 255, 255, 65));
        pixmap.stroke_path(&path, &paint, &Stroke { width: 1., ..Stroke::default() }, Transform::identity(), None);
        if let Some(f) = font {
            draw_text_premul(&mut pixmap, f, &label.text, 14., x as i32 + CALLOUT_PADDING, y as i32 + 20, (250,250,251));
        }
    }
    Some((ox, oy, pixmap))
}

pub fn preview(path: &str) -> Result<()> {
    let item = AnnotationItem::Box {
        x: 150, y: 180, width: 268, height: 36, label: Some("Quarterly report.pdf".into()),
        color: None, fill_alpha: None,
    };
    let (_, _, pm) = render_annotations(&[item], inter(true)).ok_or_else(|| anyhow!("No annotation"))?;
    pm.save_png(path)?;
    Ok(())
}

pub fn parse_color(name: Option<&str>) -> (u8, u8, u8) {
    let Some(raw) = name.map(str::trim).filter(|s| !s.is_empty()) else {
        return (65, 124, 237);
    };
    if let Some(hex) = raw.strip_prefix('#') {
        if hex.len() == 6 && hex.is_ascii() {
            if let (Ok(r), Ok(g), Ok(b)) = (
                u8::from_str_radix(&hex[0..2], 16),
                u8::from_str_radix(&hex[2..4], 16),
                u8::from_str_radix(&hex[4..6], 16),
            ) {
                return (r, g, b);
            }
        }
    }
    match raw.to_ascii_lowercase().as_str() {
        "green" | "lime" | "emerald" => (34, 197, 94),
        "yellow" | "amber" | "gold" => (250, 204, 21),
        "orange" => (251, 146, 60),
        "red" | "crimson" => (239, 68, 68),
        "pink" | "magenta" | "rose" => (236, 72, 153),
        "purple" | "violet" => (168, 85, 247),
        "white" => (248, 250, 252),
        "blue" | "cyan" | "sky" => (56, 189, 248),
        _ => (56, 189, 248),
    }
}

pub(crate) fn rounded_rect(x: f32, y: f32, w: f32, h: f32, r: f32) -> Option<tiny_skia::Path> {
    let r = r.min(w * 0.5).min(h * 0.5);
    let mut pb = PathBuilder::new();
    pb.move_to(x + r, y);
    pb.line_to(x + w - r, y);
    pb.quad_to(x + w, y, x + w, y + r);
    pb.line_to(x + w, y + h - r);
    pb.quad_to(x + w, y + h, x + w - r, y + h);
    pb.line_to(x + r, y + h);
    pb.quad_to(x, y + h, x, y + h - r);
    pb.line_to(x, y + r);
    pb.quad_to(x, y, x + r, y);
    pb.close();
    pb.finish()
}

fn ellipse_path(cx: f32, cy: f32, rx: f32, ry: f32) -> Option<tiny_skia::Path> {
    let segs = 40;
    let mut pb = PathBuilder::new();
    for i in 0..=segs {
        let theta = 2.0 * std::f32::consts::PI * (i as f32) / (segs as f32);
        let px = cx + rx * theta.cos();
        let py = cy + ry * theta.sin();
        if i == 0 {
            pb.move_to(px, py);
        } else {
            pb.line_to(px, py);
        }
    }
    pb.close();
    pb.finish()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn callout_text_has_even_padding_and_no_color_marker() {
        let font = inter(true);
        let render = |color: &str| {
            let item = AnnotationItem::Label {
                x: 200, y: 120, text: "Compact mode".into(), color: Some(color.into()),
            };
            let label = callout(&item, font).unwrap();
            assert_eq!(label.width, measure_text(&label.text, 14., font).ceil() as i32 + 24);
            render_annotations(&[item], font).unwrap().2
        };
        assert_eq!(render("blue").data(), render("green").data());
    }

    #[test]
    fn arrow_label_stays_behind_the_tail_and_circles_use_the_same_row() {
        let arrow = AnnotationItem::Arrow { from_x: 480, from_y: 320, to_x: 560, to_y: 230,
            label: Some("Edit".into()), color: None };
        let a = callout(&arrow, None).unwrap();
        assert!(a.x + a.width < 480);
        let circle = AnnotationItem::Circle { cx: 450, cy: 360, rx: 30, ry: None,
            label: Some("Save".into()), color: None };
        let c = callout(&circle, None).unwrap();
        assert_eq!(c.y + 15, 360);
        assert!(c.x + c.width < 420);
    }

    #[test]
    fn computes_tight_overlay_bounds_and_renders_all_primitives() {
        let items = vec![
            AnnotationItem::Box {
                x: 400,
                y: 300,
                width: 240,
                height: 36,
                color: Some("green".into()),
                label: Some("setup.exe is right here".into()),
                fill_alpha: None,
            },
            AnnotationItem::Arrow {
                from_x: 320,
                from_y: 250,
                to_x: 400,
                to_y: 315,
                color: Some("#FF6B6B".into()),
                label: None,
            },
            AnnotationItem::Circle {
                cx: 520,
                cy: 318,
                rx: 40,
                ry: Some(22),
                color: Some("yellow".into()),
                label: None,
            },
        ];
        let (ox, oy, w, h) = compute_bounds(&items).unwrap();
        assert!(ox < 320 && oy < 250 && w > 240 && h > 80);
        let rendered = render_annotations(&items, None).unwrap();
        assert!(rendered.2.data().iter().any(|&b| b > 0));
        assert_eq!(parse_color(Some("#FF6B6B")), (255, 107, 107));
        assert_eq!(parse_color(Some("green")), (34, 197, 94));
    }
}

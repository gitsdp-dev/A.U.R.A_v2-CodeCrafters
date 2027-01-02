//! One screen-space clock drives both the pen tip and the revealed ink.
use super::AnnotationItem;
use std::sync::Arc;
use std::time::{Duration, Instant};

type Point = (i32, i32);

#[derive(Clone)]
pub struct Ink {
    pub(crate) start: Instant,
    pub(crate) approach: Duration,
    pub(crate) duration: Duration,
    points: Arc<[Point]>,
    lengths: Arc<[f32]>,
}

impl Ink {
    /// A small group is drawn in order. Dense hint grids must be immediately usable.
    pub fn sequence(items: &[AnnotationItem], mut start: Instant, glide_ms: u64) -> Vec<Self> {
        if items.len() > 4 {
            return Vec::new();
        }
        let mut sequence = Vec::new();
        for item in items {
            let ms = if sequence.is_empty() {
                glide_ms
            } else {
                glide_ms.min(155)
            };
            let Some(mut stroke) = Self::new(item, start, ms) else {
                return Vec::new();
            };
            if items.len() > 1 {
                stroke.duration = stroke.duration.min(Duration::from_millis(275));
            }
            start = stroke.end();
            sequence.push(stroke);
        }
        sequence
    }

    pub fn new(item: &AnnotationItem, start: Instant, glide_ms: u64) -> Option<Self> {
        let mut points = Vec::new();
        let mut arc = |x: f32, y: f32, rx: f32, ry: f32, from: f32, sweep: f32, segments| {
            for i in 0..=segments {
                let angle = (from + sweep * i as f32 / segments as f32).to_radians();
                points.push((
                    (x + rx * angle.cos()).round() as i32,
                    (y + ry * angle.sin()).round() as i32,
                ));
            }
        };
        match item {
            AnnotationItem::Box {
                x,
                y,
                width,
                height,
                ..
            } => {
                let (x, y, w, h) = (
                    *x as f32,
                    *y as f32,
                    (*width).max(6) as f32,
                    (*height).max(6) as f32,
                );
                let r = 7f32.min(w * 0.5).min(h * 0.5);
                arc(x + r, y + r, r, r, 180., 90., 8);
                arc(x + w - r, y + r, r, r, 270., 90., 8);
                arc(x + w - r, y + h - r, r, r, 0., 90., 8);
                arc(x + r, y + h - r, r, r, 90., 90., 8);
                points.push(points[0]);
            }
            AnnotationItem::Circle { cx, cy, rx, ry, .. } => {
                arc(
                    *cx as f32,
                    *cy as f32,
                    rx.unsigned_abs().max(6) as f32,
                    ry.unwrap_or(*rx).unsigned_abs().max(6) as f32,
                    -105.,
                    360.,
                    128,
                );
            }
            AnnotationItem::Arrow {
                from_x,
                from_y,
                to_x,
                to_y,
                ..
            } => {
                points.extend([(*from_x, *from_y), (*to_x, *to_y)]);
            }
            AnnotationItem::Line { points: path, .. } if path.len() <= 4096 => {
                points.clone_from(path)
            }
            _ => return None,
        }
        points.dedup();
        if points.len() < 2 {
            return None;
        }
        let mut lengths = vec![0.];
        for p in points.windows(2) {
            let dx = p[1].0 as f32 - p[0].0 as f32;
            let dy = p[1].1 as f32 - p[0].1 as f32;
            lengths.push(lengths.last()? + dx.hypot(dy));
        }
        let duration =
            Duration::from_millis((155. + *lengths.last()? * 0.64).clamp(210., 540.) as u64);
        Some(Self {
            start,
            approach: Duration::from_millis(glide_ms.clamp(85, 320)),
            duration,
            points: points.into(),
            lengths: lengths.into(),
        })
    }

    pub fn end(&self) -> Instant {
        self.start + self.approach + self.duration
    }

    pub fn progress(&self, now: Instant) -> f32 {
        let t = (now
            .saturating_duration_since(self.start + self.approach)
            .as_secs_f32()
            / self.duration.as_secs_f32())
        .min(1.);
        t * t * (3. - 2. * t)
    }

    // Arc length, rather than point count, keeps long straight segments at the same speed as curves.
    pub(crate) fn sample(&self, progress: f32) -> (usize, Point) {
        let total = self.lengths[self.lengths.len() - 1];
        let d = total * progress.clamp(0., 1.);
        let i = self
            .lengths
            .partition_point(|&v| v < d)
            .clamp(1, self.points.len() - 1);
        let f =
            (d - self.lengths[i - 1]) / (self.lengths[i] - self.lengths[i - 1]).max(f32::EPSILON);
        let mix = |a: i32, b: i32| (a as f32 + (b as f32 - a as f32) * f).round() as i32;
        let (a, b) = (self.points[i - 1], self.points[i]);
        (i, (mix(a.0, b.0), mix(a.1, b.1)))
    }

    pub(super) fn partial(&self, item: &AnnotationItem, now: Instant) -> AnnotationItem {
        let (i, tip) = self.sample(self.progress(now));
        let mut points = self.points[..i].to_vec();
        points.push(tip);
        let (color, width) = match item {
            AnnotationItem::Box { color, .. } | AnnotationItem::Circle { color, .. } => {
                (color, Some(2.))
            }
            AnnotationItem::Arrow { color, .. } => (color, Some(2.6)),
            AnnotationItem::Line { color, width, .. } => (color, *width),
            AnnotationItem::Label { .. } => return item.clone(),
        };
        AnnotationItem::Line {
            points,
            color: color.clone(),
            width,
        }
    }
}

#[test]
fn pen_and_ink_agree_across_uneven_intervals() {
    let now = Instant::now();
    let item = AnnotationItem::Line {
        points: vec![(-50, 20), (-50, 20), (-49, 20), (50, 20)],
        color: None,
        width: None,
    };
    let ink = Ink::new(&item, now, 160).unwrap();
    assert_eq!(ink.sample(ink.progress(now)).1, (-50, 20));
    let mid = now + ink.approach + ink.duration / 2;
    assert_eq!(ink.sample(ink.progress(mid)).1, (0, 20));
    let AnnotationItem::Line { points, .. } = ink.partial(&item, mid) else {
        panic!()
    };
    assert_eq!(points.last(), Some(&(0, 20)));
    assert_eq!(ink.sample(ink.progress(ink.end())).1, (50, 20));
}

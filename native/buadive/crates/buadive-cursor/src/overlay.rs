use crate::annotate::Ink;
use crate::panel::{escape_down, pump_messages, Panel};
use anyhow::Result;
use buadive_core::SteeringHub;
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::mpsc;
use std::time::{Duration, Instant};
use tiny_skia::{Color, FillRule, Paint, PathBuilder, Pixmap, Stroke, Transform};
const TIP: i32 = 40;

// Default A.U.R.A. accent (#ff9300) stored as packed 0x00RRGGBB; updated live from `theme_color`.
static ACCENT_RGB: AtomicU32 = AtomicU32::new(0x00FF_9300);

/// Update the cursor overlay accent color using RGB bytes (matches A.U.R.A.'s live theme).
pub fn set_accent_rgb(r: u8, g: u8, b: u8) {
    let packed = ((r as u32) << 16) | ((g as u32) << 8) | (b as u32);
    ACCENT_RGB.store(packed, Ordering::Relaxed);
}

/// Update the cursor overlay accent color from a `#RRGGBB` hex string.
pub fn set_accent_hex(hex: &str) -> bool {
    let s = hex.trim().trim_start_matches('#');
    if s.len() != 6 {
        return false;
    }
    if let (Ok(r), Ok(g), Ok(b)) = (
        u8::from_str_radix(&s[0..2], 16),
        u8::from_str_radix(&s[2..4], 16),
        u8::from_str_radix(&s[4..6], 16),
    ) {
        set_accent_rgb(r, g, b);
        return true;
    }
    false
}

fn accent_rgb() -> (u8, u8, u8) {
    let p = ACCENT_RGB.load(Ordering::Relaxed);
    (((p >> 16) & 0xFF) as u8, ((p >> 8) & 0xFF) as u8, (p & 0xFF) as u8)
}

fn mix_rgb(c: (u8, u8, u8), target: (u8, u8, u8), t: f32) -> (u8, u8, u8) {
    let k = t.clamp(0., 1.);
    (
        (c.0 as f32 + (target.0 as f32 - c.0 as f32) * k).round() as u8,
        (c.1 as f32 + (target.1 as f32 - c.1 as f32) * k).round() as u8,
        (c.2 as f32 + (target.2 as f32 - c.2 as f32) * k).round() as u8,
    )
}

#[derive(Debug, Clone)]
pub struct CursorState {
    pub x: i32,
    pub y: i32,
    pub label: String,
    pub visible: bool,
}

enum CursorCmd {
    GlideTo {
        x: i32,
        y: i32,
        duration_ms: u64,
        ripple: bool,
    },
    Follow(i32, i32),
    Trace(Vec<Ink>),
    Hide,
    Shutdown,
}

/// Click-through agent pointer. Status text belongs in the notch.
#[derive(Clone)]
pub struct CursorAnimator {
    tx: mpsc::Sender<CursorCmd>,
    hub: SteeringHub,
}

impl CursorAnimator {
    pub fn start(hub: SteeringHub, human_override: bool) -> Result<Self> {
        let (tx, rx) = mpsc::channel::<CursorCmd>();

        let worker = hub.clone();
        std::thread::Builder::new()
            .name("buadive-cursor-overlay".into())
            .spawn(move || {
                if let Err(e) = run_overlay_loop(rx, worker, human_override) {
                    tracing::warn!("Cursor overlay thread ended: {e:#}");
                }
            })?;

        Ok(Self { tx, hub })
    }

    /// Presentation runs independently. Never put animation on the input path.
    pub fn glide_to(
        &self,
        x: i32,
        y: i32,
        duration_ms: u64,
        _label: impl Into<String>,
        ripple: bool,
    ) -> bool {
        if self.hub.is_cancelled() || is_escape_pressed() {
            self.hub.request_cancel();
            return false;
        }
        let _ = self.tx.send(CursorCmd::GlideTo {
            x,
            y,
            duration_ms,
            ripple,
        });
        true
    }

    /// Track submitted gesture samples. The renderer coalesces them at frame rate.
    pub fn follow(&self, x: i32, y: i32) {
        let _ = self.tx.send(CursorCmd::Follow(x, y));
    }

    pub(crate) fn trace(&self, ink: Vec<Ink>) {
        let _ = self.tx.send(CursorCmd::Trace(ink));
    }

    pub fn hide(&self) {
        let _ = self.tx.send(CursorCmd::Hide);
    }

    pub fn shutdown(&self) {
        let _ = self.tx.send(CursorCmd::Shutdown);
    }
}

type Point = (f32, f32);

struct Motion {
    start: Instant,
    from: Point,
    to: Point,
    velocity: Point,
    duration: f32,
    ripple: bool,
    tracking: bool,
    initial_alpha: f32,
}

struct Sample {
    pos: Point,
    velocity: Point,
    pulse: f32,
    alpha: f32,
}

impl Motion {
    fn sample(&self, now: Instant) -> Sample {
        let ms = now.saturating_duration_since(self.start).as_secs_f32() * 1000.;
        let t = (ms / self.duration).min(1.);
        let (dx, dy) = (self.to.0 - self.from.0, self.to.1 - self.from.1);
        // Cubic Hermite interpolation carries momentum through a change of target.
        // The perpendicular offset and its slope both vanish at each end.
        let u = t * t * (3. - 2. * t);
        let du = 6. * t * (1. - t) / self.duration;
        let carry = t * (1. - t).powi(2) * self.duration;
        let dc = (1. - t) * (1. - 3. * t);
        let arc = if self.tracking {
            0.
        } else {
            16. * 0.07f32.min(42. / dx.hypot(dy).max(1.))
        };
        let bend = arc * t * t * (1. - t).powi(2);
        let db = 2. * arc * t * (1. - t) * (1. - 2. * t) / self.duration;
        let (vx, vy) = self.velocity;
        let arrival = ms - self.duration;
        let fade_in = self.initial_alpha + (1. - self.initial_alpha) * (ms / 65.).min(1.);
        Sample {
            pos: (
                self.from.0 + dx * u + vx * carry - dy * bend,
                self.from.1 + dy * u + vy * carry + dx * bend,
            ),
            velocity: (dx * du + vx * dc - dy * db, dy * du + vy * dc + dx * db),
            pulse: if self.ripple {
                (arrival / 310.).clamp(0., 1.)
            } else {
                0.
            },
            alpha: fade_in * ((630. - arrival) / 175.).clamp(0., 1.),
        }
    }
}

/// Time-based presentation used by the live overlay and deterministic captures.
#[derive(Default)]
pub struct PointerMotion {
    motion: Option<Motion>,
    last: Option<(Point, Instant)>,
    ink: Vec<Ink>,
}

impl PointerMotion {
    pub fn target(&mut self, now: Instant, x: i32, y: i32, ms: u64, ripple: bool) {
        self.retarget(now, (x as f32, y as f32), ms, ripple, false);
    }

    fn retarget(&mut self, now: Instant, to: Point, ms: u64, ripple: bool, tracking: bool) {
        let current = self.sample(now);
        self.ink.clear();
        let previous = self
            .last
            .filter(|(_, at)| now.saturating_duration_since(*at) < Duration::from_secs(5));
        let from = current
            .as_ref()
            .filter(|s| s.alpha > 0.)
            .map(|s| s.pos)
            .or_else(|| previous.map(|(pt, _)| pt))
            .unwrap_or(to);
        let distance = (to.0 - from.0).hypot(to.1 - from.1);
        let duration = if distance < 1. {
            1.
        } else if tracking {
            29.
        } else {
            let base = ms.clamp(75, 340) as f32;
            (base * (0.54 + distance.sqrt() / 47.).min(1.32)).clamp(62., 360.)
        };
        let (vx, vy) = current.as_ref().map_or((0., 0.), |s| s.velocity);
        // Limit overshoot when an abrupt reversal is very close to the old target.
        let gain = (distance * 1.6 / (duration * vx.hypot(vy)).max(0.001)).min(1.);
        self.motion = Some(Motion {
            start: now,
            from,
            to,
            duration,
            ripple,
            tracking,
            velocity: (vx * gain, vy * gain),
            initial_alpha: current.map_or(0., |s| s.alpha),
        });
    }

    pub fn trace(&mut self, strokes: Vec<Ink>) {
        let Some(ink) = strokes.first() else { return };
        let (x, y) = ink.sample(0.).1;
        self.target(ink.start, x, y, ink.approach.as_millis() as u64, false);
        if let Some(m) = &mut self.motion {
            m.duration = (ink.approach.as_secs_f32() * 1000.).max(1.);
        }
        self.ink = strokes;
    }

    fn sample(&self, now: Instant) -> Option<Sample> {
        let m = self.motion.as_ref()?;
        let count = self.ink.partition_point(|s| now >= s.start);
        if count == 0 {
            return Some(m.sample(now));
        }
        let ink = &self.ink[count - 1];
        if now < ink.start + ink.approach {
            if count == 1 {
                return Some(m.sample(now));
            }
            let (x, y) = self.ink[count - 2].sample(1.).1;
            let (tx, ty) = ink.sample(0.).1;
            let transition = Motion {
                start: ink.start,
                from: (x as f32, y as f32),
                to: (tx as f32, ty as f32),
                duration: ink.approach.as_secs_f32() * 1000.,
                velocity: (0., 0.),
                ripple: false,
                tracking: false,
                initial_alpha: 1.,
            };
            return Some(transition.sample(now));
        }
        let (x, y) = ink.sample(ink.progress(now)).1;
        let elapsed = now.saturating_duration_since(ink.end()).as_secs_f32();
        Some(Sample {
            pos: (x as f32, y as f32),
            velocity: (0., 0.),
            pulse: 0.,
            alpha: ((0.43 - elapsed) / 0.18).clamp(0., 1.),
        })
    }

    pub fn hide(&mut self) {
        self.motion = None;
        self.ink.clear();
    }

    pub fn frame(&mut self, now: Instant) -> Option<(i32, i32, Pixmap, f32)> {
        let m = self.motion.as_ref()?;
        let sample = self.sample(now)?;
        if sample.alpha == 0. && now > m.start {
            self.hide();
            return None;
        }
        self.last = Some((sample.pos, now));
        let frame = pointer_frame(sample.pulse, sample.velocity)?;
        Some((
            sample.pos.0.round() as i32 - TIP,
            sample.pos.1.round() as i32 - TIP,
            frame,
            sample.alpha,
        ))
    }
}

fn run_overlay_loop(
    rx: mpsc::Receiver<CursorCmd>,
    hub: SteeringHub,
    _human_override: bool,
) -> Result<()> {
    let panel = Panel::new("BUADiveCursorOverlayClass", "BUADive Cursor")?;
    let mut pointer = PointerMotion::default();
    let mut visible = false;
    let mut next_frame = Instant::now();
    let mut pending = None;
    'worker: loop {
        pump_messages();
        let timeout = if pointer.motion.is_some() || pending.is_some() {
            next_frame.saturating_duration_since(Instant::now())
        } else {
            Duration::from_millis(100)
        };
        match rx.recv_timeout(timeout) {
            Err(mpsc::RecvTimeoutError::Disconnected) | Ok(CursorCmd::Shutdown) => break,
            Ok(first) => {
                for cmd in std::iter::once(first).chain(rx.try_iter().take(256)) {
                    match cmd {
                        CursorCmd::Shutdown => break 'worker,
                        CursorCmd::Hide => {
                            pointer.hide();
                            pending = None;
                        }
                        CursorCmd::GlideTo {
                            x,
                            y,
                            duration_ms,
                            ripple,
                        } => {
                            pointer.target(Instant::now(), x, y, duration_ms, ripple);
                            pending = None;
                        }
                        CursorCmd::Trace(ink) => {
                            pointer.trace(ink);
                            pending = None;
                        }
                        CursorCmd::Follow(x, y) => pending = Some((x as f32, y as f32)),
                    }
                }
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {}
        }
        if visible && is_escape_pressed() {
            hub.request_cancel();
        }
        let now = Instant::now();
        if hub.is_cancelled() {
            pointer = PointerMotion::default();
            pending = None;
        }
        if pointer.motion.is_some() || pending.is_some() {
            if now < next_frame {
                continue;
            }
            if let Some(target) = pending.take() {
                pointer.retarget(now, target, 0, false, true);
            }
            if let Some((x, y, frame, alpha)) = pointer.frame(now) {
                panel.present(x, y, &frame, alpha);
                if !visible {
                    panel.set_visible(true);
                    visible = true;
                }
                next_frame = now + Duration::from_micros(13_889);
            }
        }
        if visible && pointer.motion.is_none() {
            panel.set_visible(false);
            visible = false;
        }
    }
    Ok(())
}

#[test]
fn glide_reaches_target_before_pulse_and_fades_even_without_hide() {
    let start = Instant::now();
    let m = Motion {
        start,
        from: (10., 20.),
        to: (-600., 90.),
        duration: 180.,
        ripple: true,
        tracking: false,
        velocity: (0., 0.),
        initial_alpha: 1.,
    };
    assert_eq!(m.sample(start).pos, m.from);
    assert_eq!(m.sample(start + Duration::from_millis(180)).pos, m.to);
    assert!(m.sample(start + Duration::from_millis(250)).pulse > 0.);
    assert_eq!(m.sample(start + Duration::from_millis(1100)).alpha, 0.);
}

/// The hot spot stays at the center of the overlay even during a press or a turn.
fn pointer_frame(pulse: f32, velocity: (f32, f32)) -> Option<Pixmap> {
    let mut frame = Pixmap::new((TIP * 2) as u32, (TIP * 2) as u32)?;
    let (x, y) = (TIP as f32, TIP as f32);
    let mut paint = Paint::default();
    let acc = accent_rgb();
    let light = mix_rgb(acc, (255, 255, 255), 0.45);
    let deep = mix_rgb(acc, (0, 0, 0), 0.25);
    if pulse > 0. && pulse < 1. {
        let radius = 5. + 29. * (1. - (1. - pulse).powi(2));
        let circle = PathBuilder::from_circle(x, y, radius)?;
        let fade = (1. - pulse).powi(2);
        paint.set_color_rgba8(acc.0, acc.1, acc.2, (75. * fade) as u8);
        frame.fill_path(
            &circle,
            &paint,
            FillRule::Winding,
            Transform::identity(),
            None,
        );
        for (width, color) in [(4., (deep.0, deep.1, deep.2, 125.)), (1.9, (light.0, light.1, light.2, 255.))] {
            paint.set_color_rgba8(color.0, color.1, color.2, (color.3 * fade) as u8);
            frame.stroke_path(
                &circle,
                &paint,
                &Stroke {
                    width,
                    ..Default::default()
                },
                Transform::identity(),
                None,
            );
        }
    }

    // Rounded BUA silhouette, tilted very slightly into the direction of travel.
    let mut body = PathBuilder::new();
    body.move_to(0., 0.);
    body.cubic_to(-1.8, -1.2, -3., -0.3, -5., 1.4);
    body.line_to(-21., 15.4);
    body.cubic_to(-23.1, 17.3, -22., 19.7, -19., 19.5);
    body.line_to(-11.8, 19.);
    body.quad_to(-10.4, 18.9, -9.7, 20.2);
    body.line_to(-6., 27.2);
    body.cubic_to(-4.8, 29.7, -2., 29.3, -1.6, 26.4);
    body.line_to(0.9, 3.);
    body.quad_to(1.1, 0.8, 0., 0.);
    let path = body.finish()?;
    let press = (pulse * 2.6).min(1.) * std::f32::consts::PI;
    let scale = 1. - 0.13 * press.sin();
    let angle = (velocity.0 * 0.035).clamp(-0.16, 0.16);
    let (s, c) = angle.sin_cos();
    let pose = Transform::from_row(scale * c, scale * s, -scale * s, scale * c, x, y);
    // The fill covers the inner half of the stroke, leaving a fine edge on light surfaces.
    paint.set_color_rgba8(0, 0, 0, 144);
    frame.stroke_path(
        &path,
        &paint,
        &Stroke {
            width: 1.5,
            ..Default::default()
        },
        pose,
        None,
    );
    paint.shader = tiny_skia::LinearGradient::new(
        tiny_skia::Point::from_xy(-4., 0.),
        tiny_skia::Point::from_xy(-8., 28.),
        vec![
            tiny_skia::GradientStop::new(0., Color::from_rgba8(light.0, light.1, light.2, 255)),
            tiny_skia::GradientStop::new(0.55, Color::from_rgba8(acc.0, acc.1, acc.2, 255)),
            tiny_skia::GradientStop::new(1., Color::from_rgba8(deep.0, deep.1, deep.2, 255)),
        ],
        tiny_skia::SpreadMode::Pad,
        Transform::identity(),
    )?;
    frame.fill_path(&path, &paint, FillRule::Winding, pose, None);
    paint.set_color_rgba8(9, 18, 40, 250);
    for x in [-7.1, -3.55] {
        let mut eye = PathBuilder::new();
        eye.move_to(x, 8.4);
        eye.line_to(x, 10.8);
        let stroke = Stroke {
            width: 2.15,
            line_cap: tiny_skia::LineCap::Round,
            ..Default::default()
        };
        frame.stroke_path(&eye.finish()?, &paint, &stroke, pose, None);
    }
    Some(frame)
}

fn is_escape_pressed() -> bool {
    !crate::input::is_synthetic_escape_active() && escape_down()
}

#[test]
fn pointer_preserves_position_and_momentum_when_redirected() {
    let mut p = PointerMotion::default();
    let start = Instant::now();
    p.target(start, 50, 80, 180, true);
    assert_eq!(p.motion.as_ref().unwrap().from, (50., 80.));
    let at = |ms| start + Duration::from_millis(ms);
    p.target(at(100), 320, 200, 180, false);
    let before = p.motion.as_ref().unwrap().sample(at(155));
    p.target(at(155), -730, 400, 180, true);
    let after = p.motion.as_ref().unwrap().sample(at(155));
    assert_eq!(before.pos, after.pos);
    assert_eq!(before.velocity, after.velocity);
    assert!(p.frame(at(540)).is_some());
    assert!(p.frame(at(1500)).is_none());
    p.target(at(1700), 240, 200, 100, false);
    assert_eq!(p.motion.as_ref().unwrap().from, (-730., 400.));
    p.hide();
    assert!(p.frame(at(1800)).is_none());
    p.target(at(9000), 80, 40, 0, false);
    assert_eq!(p.motion.as_ref().unwrap().from, (80., 40.));
}

#[test]
fn pen_lifts_between_marks_without_drawing_a_connector() {
    use crate::annotate::{annotation_frame, AnnotationItem};
    let line = |x| AnnotationItem::Line {
        points: vec![(x, 50), (x + 100, 50)],
        color: None,
        width: None,
    };
    let items = [line(0), line(500)];
    let start = Instant::now();
    let strokes = Ink::sequence(&items, start, 150);
    let mut pointer = PointerMotion::default();
    pointer.trace(strokes.clone());
    let between = strokes[1].start + strokes[1].approach / 2;
    let position = pointer.sample(between).unwrap().pos;
    assert!(position.0 > 100. && position.0 < 500.);
    let (x, _, pm) = annotation_frame(&items, &strokes, between).unwrap();
    assert!(x + (pm.width() as i32) < 500);
    assert_eq!(pointer.sample(strokes[1].end()).unwrap().pos, (600., 50.));
    pointer.hide();
    assert!(pointer.frame(between).is_none());
}

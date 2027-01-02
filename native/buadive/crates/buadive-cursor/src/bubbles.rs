//! Click-through reply history. The panel exists only while messages are visible.
use crate::{
    panel::{Panel, escape_down, pump_messages},
    typography::{draw_text, fit, inter, measure_text},
};
use buadive_core::config::OverlayScale;
use std::{
    collections::VecDeque,
    sync::{OnceLock, mpsc},
    time::{Duration, Instant},
};
use tiny_skia::{FillRule, Paint, Pixmap, Transform};

enum Message {
    Show(String, OverlayScale),
    Resize(OverlayScale),
    Clear,
}

static TX: OnceLock<mpsc::Sender<Message>> = OnceLock::new();

pub fn clear() {
    if let Some(tx) = TX.get() {
        let _ = tx.send(Message::Clear);
    }
}

pub fn resize(scale: OverlayScale) {
    if let Some(tx) = TX.get() {
        let _ = tx.send(Message::Resize(scale));
    }
}

pub fn show(text: &str, scale: OverlayScale) {
    if text.trim().is_empty() {
        return;
    }
    let tx = TX.get_or_init(|| {
        let (tx, rx) = mpsc::channel();
        std::thread::spawn(move || run(rx));
        tx
    });
    let _ = tx.send(Message::Show(text.chars().take(1500).collect(), scale));
}

fn run(rx: mpsc::Receiver<Message>) {
    while let Ok(first) = rx.recv() {
        let Message::Show(first, mut scale) = first else {
            continue;
        };
        let Ok(panel) = Panel::new("BUADiveBubbles", "BUA Dive Answer") else {
            continue;
        };
        let mut history = VecDeque::from([first]);
        let mut end = Instant::now() + Duration::from_secs(18);
        loop {
            let Some((x, y)) = crate::cursor_pos() else {
                break;
            };
            #[cfg(target_os = "macos")]
            let bounds = crate::panel::caption_screen_at(x, y).map(|s| s.bounds);
            #[cfg(not(target_os = "macos"))]
            let bounds = crate::panel::monitor_at(x, y);
            let Some((left, top, right, bottom)) = bounds else {
                break;
            };
            let width = (right - left - 32).clamp(140, (390. * scale.size()).round() as i32);
            let Some(image) = render(&history, width, bottom - top - 64, scale) else {
                break;
            };
            panel.present(
                right - width - 16,
                (bottom - image.height() as i32 - 64).max(top),
                &image,
                1.,
            );
            panel.set_visible(true);

            loop {
                pump_messages();
                if Instant::now() >= end || (escape_down() && !crate::is_synthetic_escape_active())
                {
                    history.clear();
                    break;
                }
                match rx.recv_timeout(Duration::from_millis(50)) {
                    Ok(Message::Resize(next)) => {
                        scale = next;
                        break;
                    }
                    Ok(Message::Show(text, next)) => {
                        scale = next;
                        end = Instant::now() + Duration::from_secs(18);
                        if history.len() == 4 {
                            history.pop_front();
                        }
                        history.push_back(text);
                        break;
                    }
                    Ok(Message::Clear) | Err(mpsc::RecvTimeoutError::Disconnected) => {
                        history.clear();
                        break;
                    }
                    Err(mpsc::RecvTimeoutError::Timeout) => {}
                }
            }
            if history.is_empty() {
                break;
            }
        }
        panel.set_visible(false);
    }
}

fn render(
    history: &VecDeque<String>,
    width: i32,
    max_height: i32,
    scale: OverlayScale,
) -> Option<Pixmap> {
    let font = inter(false)?;
    let unit = |n: f32| (n * scale.size()).round() as i32;
    let px = 15. * scale.size() * scale.text();
    let line_h = (px * 1.4).ceil() as i32;
    let limit = (width - 2 * unit(16.)) as f32;
    let mut groups = Vec::new();
    let mut height = 0;
    for msg in history.iter().rev() {
        let mut lines = vec![String::new()];
        for word in msg.split_whitespace() {
            let line = lines.last_mut()?;
            let longer = format!("{line} {word}");
            if !line.is_empty() && measure_text(&longer, px, Some(font)) > limit {
                if lines.len() == 4 {
                    let last = lines.last_mut()?;
                    *last = format!(
                        "{}...",
                        fit(
                            last,
                            px,
                            Some(font),
                            limit - measure_text("...", px, Some(font))
                        )
                    );
                    break;
                }
                lines.push(fit(word, px, Some(font), limit));
            } else {
                *line = fit(longer.trim_start(), px, Some(font), limit);
            }
        }
        let h = unit(20.) + lines.len() as i32 * line_h + unit(8.);
        if !groups.is_empty() && height + h > max_height {
            break;
        }
        height += h;
        groups.push(lines);
    }
    let mut image = Pixmap::new(width as u32, height as u32)?;
    let mut paint = Paint::default();
    paint.set_color_rgba8(19, 26, 39, 238);
    let mut y = 0;
    for lines in groups.into_iter().rev() {
        let h = unit(20.) + lines.len() as i32 * line_h;
        let path =
            crate::annotate::rounded_rect(0., y as f32, width as f32, h as f32, unit(16.) as f32)?;
        image.fill_path(
            &path,
            &paint,
            FillRule::Winding,
            Transform::identity(),
            None,
        );
        for (i, line) in lines.iter().enumerate() {
            draw_text(
                &mut image,
                font,
                line,
                px,
                unit(16.),
                y + unit(10.) + px.ceil() as i32 + 1 + i as i32 * line_h,
                (241, 245, 255),
            );
        }
        y += h + unit(8.);
    }
    Some(image)
}

#[test]
fn four_messages_fit_with_transparent_gaps() {
    let msgs = VecDeque::from(["one".into(), "two".into(), "three".into(), "four".into()]);
    let image = render(
        &msgs,
        340,
        720,
        OverlayScale {
            size_percent: 100,
            text_percent: 100,
        },
    )
    .unwrap();
    assert_eq!(image.height(), 196);
    assert_eq!(image.pixel(90, 44).unwrap().alpha(), 0);
    assert!(image.pixel(90, 50).unwrap().alpha() > 0);
}

#[test]
fn larger_bubbles_keep_the_latest_message_on_short_displays() {
    let scale = OverlayScale {
        size_percent: 150,
        text_percent: 125,
    };
    let msgs = VecDeque::from(["old".into(), "latest".into()]);
    let image = render(&msgs, 480, 100, scale).unwrap();
    let latest = render(&VecDeque::from(["latest".into()]), 480, 100, scale).unwrap();
    assert_eq!(image.data(), latest.data());
    assert!(image.height() > 49);
}

// not Bend: upstream Rust transport for the GTK panel.
use anyhow::Result;
use parking_lot::Mutex;
use std::{
    io::{BufRead, BufReader, Write},
    process::{Child, Stdio},
    sync::atomic::{AtomicBool, Ordering},
};
use tiny_skia::Pixmap;

static ESC: AtomicBool = AtomicBool::new(false);
pub fn escape_down() -> bool {
    ESC.load(Ordering::Acquire)
}
pub(crate) fn pump_messages() {}
pub(crate) fn monitor_at(x: i32, y: i32) -> Option<(i32, i32, i32, i32)> {
    let (l, t, w, h) = crate::screenshot::display_at(x, y)?;
    Some((l, t, l + w, t + h))
}
pub struct Panel(Mutex<Child>);
impl Panel {
    pub fn new(_class: &str, title: &str) -> Result<Self> {
        Self::spawn(title, false, |_| {})
    }
    pub fn spawn(
        title: &str,
        interactive: bool,
        on_event: impl Fn(&str) + Send + 'static,
    ) -> Result<Self> {
        let mut child = buadive_core::linux::python(include_str!("panel.py"))
            .arg(title)
            .arg(if interactive { "notch" } else { "overlay" })
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()?;
        let output = child.stdout.take().unwrap();
        std::thread::spawn(move || {
            for line in BufReader::new(output).lines().map_while(Result::ok) {
                match line.as_str() {
                    "escape" => ESC.store(true, Ordering::Release),
                    "release" => ESC.store(false, Ordering::Release),
                    s => on_event(s),
                }
            }
        });
        Ok(Self(Mutex::new(child)))
    }
    pub fn present(&self, x: i32, y: i32, p: &Pixmap, opacity: f32) {
        self.present_scaled(x, y, p, 1., opacity);
    }
    pub fn present_scaled(&self, x: i32, y: i32, p: &Pixmap, scale: f32, opacity: f32) {
        let scale = (scale.round() as u32).max(1);
        if let Some(pipe) = self.0.lock().stdin.as_mut() {
            let _ = writeln!(pipe, "{x} {y} {} {} {opacity} {scale}", p.width(), p.height())
                .and_then(|_| pipe.write_all(p.data()));
        }
    }
    pub fn set_visible(&self, visible: bool) {
        if !visible {
            if let Some(pipe) = self.0.lock().stdin.as_mut() {
                let _ = writeln!(pipe, "hide");
            }
        }
    }
    pub fn raise(&self) {} // All surfaces use the overlay layer or keep-above.
}
impl Drop for Panel {
    fn drop(&mut self) {
        let c = self.0.get_mut();
        let _ = c.kill();
        let _ = c.wait();
    }
}
pub(crate) fn caption_screen_at(x: i32, y: i32) -> Option<crate::caption::Screen> {
    Some(crate::caption::Screen { bounds: monitor_at(x, y)?, scale: 1. })
}

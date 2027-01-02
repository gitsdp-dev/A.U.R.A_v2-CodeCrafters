//! Borderless AppKit panel. AppKit needs the main thread, so calls are queued there and the
//! main run loop must be running for anything to appear.
use anyhow::Result;
use dispatch2::DispatchQueue;
use objc2::rc::Retained;
use objc2::{MainThreadMarker, MainThreadOnly};
use objc2_app_kit::{
    NSApplication, NSBackingStoreType, NSColor, NSPanel, NSWindowCollectionBehavior, NSWindowStyleMask,
};
use objc2_core_foundation::{CFData, CFRetained, CGPoint, CGRect, CGSize};
use objc2_core_graphics::{
    CGBitmapInfo, CGColorRenderingIntent, CGColorSpace, CGDataProvider, CGDisplayBounds,
    CGEventSource, CGEventSourceStateID, CGImage, CGImageAlphaInfo, CGMainDisplayID,
};
use parking_lot::Mutex;
use std::cell::RefCell;
use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use tiny_skia::Pixmap;

/// Above menus and full-screen apps, like the Windows top-most overlay.
const OVERLAY_LEVEL: isize = 1000;

thread_local! {
    static PANELS: RefCell<HashMap<u64, Retained<NSPanel>>> = RefCell::new(HashMap::new());
}

pub fn on_main(work: impl FnOnce(MainThreadMarker) + Send + 'static) {
    DispatchQueue::main().exec_async(move || {
        if let Some(mtm) = MainThreadMarker::new() {
            work(mtm);
        }
    });
}

/// Converts a top-left global rectangle to AppKit's bottom-left one.
fn flip(x: i32, y: i32, w: i32, h: i32, main_height: f64) -> CGRect {
    CGRect {
        origin: CGPoint { x: x as f64, y: main_height - (y + h) as f64 },
        size: CGSize { width: w as f64, height: h as f64 },
    }
}

pub fn appkit_rect(x: i32, y: i32, w: i32, h: i32) -> CGRect {
    flip(x, y, w, h, CGDisplayBounds(CGMainDisplayID()).size.height)
}

pub fn image_from_pixmap(pixmap: &Pixmap) -> Option<CFRetained<CGImage>> {
    let (w, h) = (pixmap.width() as usize, pixmap.height() as usize);
    let provider = CGDataProvider::with_cf_data(Some(&CFData::from_bytes(pixmap.data())))?;
    let space = unsafe { CGColorSpace::with_name(Some(objc2_core_graphics::kCGColorSpaceSRGB)) }?;
    unsafe {
        CGImage::new(
            w, h, 8, 32, w * 4, Some(&space), CGBitmapInfo(CGImageAlphaInfo::PremultipliedLast.0),
            Some(&provider), std::ptr::null(), false, CGColorRenderingIntent::RenderingIntentDefault,
        )
    }
}

/// A transparent, always-on-top panel that never takes focus.
pub fn new_panel(mtm: MainThreadMarker, title: &str) -> Retained<NSPanel> {
    // Creates the connection to the window server when nothing else has yet.
    let _ = NSApplication::sharedApplication(mtm);
    let panel = NSPanel::initWithContentRect_styleMask_backing_defer(
        NSPanel::alloc(mtm),
        appkit_rect(0, 0, 16, 16),
        NSWindowStyleMask::Borderless | NSWindowStyleMask::NonactivatingPanel,
        NSBackingStoreType::Buffered,
        false,
    );
    unsafe { panel.setReleasedWhenClosed(false) };
    panel.setTitle(&objc2_foundation::NSString::from_str(title));
    panel.setOpaque(false);
    panel.setBackgroundColor(Some(&NSColor::clearColor()));
    panel.setHasShadow(false);
    panel.setHidesOnDeactivate(false);
    panel.setIgnoresMouseEvents(true);
    panel.setLevel(OVERLAY_LEVEL);
    panel.setCollectionBehavior(
        NSWindowCollectionBehavior::CanJoinAllSpaces
            | NSWindowCollectionBehavior::FullScreenAuxiliary
            | NSWindowCollectionBehavior::Stationary
            | NSWindowCollectionBehavior::IgnoresCycle,
    );
    if let Some(view) = panel.contentView() {
        view.setWantsLayer(true);
    }
    panel
}

pub fn show_image(panel: &NSPanel, frame: CGRect, image: &CGImage, opacity: f32) {
    panel.setFrame_display(frame, false);
    panel.setAlphaValue(opacity as f64);
    if let Some(layer) = panel.contentView().and_then(|v| v.layer()) {
        unsafe { layer.setContents(Some(image.as_ref())) };
    }
}

struct Frame {
    x: i32,
    y: i32,
    pixmap: Pixmap,
    scale: f32,
    opacity: f32,
}

pub(crate) struct Panel {
    id: u64,
    /// Only the newest frame matters when the main thread falls behind.
    next: Arc<Mutex<Option<Frame>>>,
}

impl Panel {
    pub fn new(_class: &str, title: &str) -> Result<Self> {
        static NEXT_ID: AtomicU64 = AtomicU64::new(1);
        let id = NEXT_ID.fetch_add(1, Ordering::Relaxed);
        let title = title.to_string();
        on_main(move |mtm| {
            let panel = new_panel(mtm, &title);
            PANELS.with_borrow_mut(|all| all.insert(id, panel));
        });
        Ok(Self { id, next: Arc::default() })
    }

    pub fn present(&self, x: i32, y: i32, pixmap: &Pixmap, opacity: f32) {
        self.present_scaled(x, y, pixmap, 1., opacity);
    }

    /// `scale` is how many pixels of the pixmap cover one point.
    pub fn present_scaled(&self, x: i32, y: i32, pixmap: &Pixmap, scale: f32, opacity: f32) {
        let frame = Frame { x, y, pixmap: pixmap.clone(), scale, opacity };
        if self.next.lock().replace(frame).is_some() {
            return; // The main thread has yet to draw the frame this one replaces.
        }
        let next = Arc::clone(&self.next);
        self.with(move |panel| {
            let Some(f) = next.lock().take() else { return };
            let Some(image) = image_from_pixmap(&f.pixmap) else { return };
            let points = |pixels: u32| (pixels as f32 / f.scale).round() as i32;
            let rect = appkit_rect(f.x, f.y, points(f.pixmap.width()), points(f.pixmap.height()));
            show_image(panel, rect, &image, f.opacity);
        });
    }

    pub fn raise(&self) {}

    pub fn set_visible(&self, visible: bool) {
        self.with(move |panel| if visible { panel.orderFrontRegardless() } else { panel.orderOut(None) });
    }

    fn with(&self, work: impl FnOnce(&NSPanel) + Send + 'static) {
        let id = self.id;
        on_main(move |_| {
            let panel = PANELS.with_borrow(|all| all.get(&id).cloned());
            if let Some(panel) = panel {
                work(&panel);
            }
        });
    }
}

impl Drop for Panel {
    fn drop(&mut self) {
        let id = self.id;
        on_main(move |_| {
            if let Some(panel) = PANELS.with_borrow_mut(|all| all.remove(&id)) {
                panel.close();
            }
        });
    }
}

pub(crate) use crate::screenshot::display_at as monitor_at;

pub(crate) fn caption_screen_at(x: i32, y: i32) -> Option<crate::caption::Screen> {
    use objc2_core_graphics::{CGDisplayCopyDisplayMode, CGDisplayMode};
    let (id, bounds) = crate::screenshot::display_with_id_at(x, y)?;
    let scale = CGDisplayCopyDisplayMode(id).map_or(1., |mode| {
        let points = CGDisplayMode::width(Some(&mode)).max(1);
        CGDisplayMode::pixel_width(Some(&mode)) as f32 / points as f32
    });
    Some(crate::caption::Screen { bounds, scale: scale.max(1.) })
}

pub fn escape_down() -> bool {
    const ESCAPE: u16 = 53;
    CGEventSource::key_state(CGEventSourceStateID::CombinedSessionState, ESCAPE)
}

pub(crate) fn pump_messages() {}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn flips_to_appkit_coordinates_on_any_display() {
        let at = |x, y| flip(x, y, 100, 50, 1080.0).origin;
        assert_eq!((at(0, 0).x, at(0, 0).y), (0.0, 1030.0));
        assert_eq!(at(0, 1030).y, 0.0);
        // A display above the main one has negative top-left coordinates.
        assert_eq!(at(-300, -900).y, 1930.0);
    }
}

//! The click-through, always-on-top surface behind the cursor and screen annotations.

#[cfg(windows)]
#[path = "panel/windows.rs"]
mod platform;
#[cfg(target_os = "macos")]
#[path = "panel/macos.rs"]
mod platform;
#[cfg(target_os = "linux")]
#[path = "panel/linux.rs"]
mod platform;

pub(crate) use platform::*;
#[cfg(target_os = "macos")]
pub use platform::{appkit_rect, escape_down, image_from_pixmap, new_panel, on_main, show_image};
#[cfg(target_os = "linux")]
pub use platform::{Panel, escape_down};

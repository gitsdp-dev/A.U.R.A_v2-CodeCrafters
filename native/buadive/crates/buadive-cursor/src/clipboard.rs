use anyhow::{anyhow, Context, Result};
use arboard::{Clipboard, ImageData};
use std::borrow::Cow;
use std::path::{Path, PathBuf};

#[cfg(windows)]
#[path = "clipboard/windows.rs"]
mod platform;
#[cfg(target_os = "macos")]
#[path = "clipboard/macos.rs"]
mod platform;
#[cfg(target_os = "linux")]
#[path = "clipboard/linux.rs"]
mod platform;

#[derive(Debug, Clone)]
pub enum ClipboardContent {
    Text(String),
    Image { width: usize, height: usize },
    Empty,
}

/// Reads current Windows clipboard text (truncated cleanly to `max_chars`), or reports if the
/// clipboard currently holds an image.
pub fn clipboard_read(max_chars: usize) -> Result<ClipboardContent> {
    let mut cb = clipboard()?;
    match cb.get_text() {
        Ok(text) => {
            let cap = max_chars.clamp(64, 32_000);
            let truncated: String = text.chars().take(cap).collect();
            if truncated.is_empty() {
                if let Ok(img) = cb.get_image() {
                    return Ok(ClipboardContent::Image {
                        width: img.width,
                        height: img.height,
                    });
                }
                return Ok(ClipboardContent::Empty);
            }
            Ok(ClipboardContent::Text(truncated))
        }
        Err(_) => {
            if let Ok(img) = cb.get_image() {
                return Ok(ClipboardContent::Image {
                    width: img.width,
                    height: img.height,
                });
            }
            Ok(ClipboardContent::Empty)
        }
    }
}

/// Copies UTF-8 text to the Windows clipboard in <2ms.
pub fn clipboard_write_text(text: &str) -> Result<()> {
    let mut cb = clipboard()?;
    cb.set_text(text.to_string())
        .context("failed to write text to the clipboard")
}

/// Copies RGBA8 image bytes directly to the Windows clipboard (ready for instant Ctrl+V paste!).
pub fn clipboard_write_image_rgba(width: usize, height: usize, rgba: Vec<u8>) -> Result<()> {
    let expected = width
        .checked_mul(height)
        .and_then(|px| px.checked_mul(4))
        .ok_or_else(|| anyhow!("clipboard image dimensions overflow: {}x{}", width, height))?;
    if rgba.len() != expected {
        return Err(anyhow!(
            "clipboard RGBA buffer size mismatch: got {}, expected {}",
            rgba.len(),
            expected
        ));
    }
    let mut cb = clipboard()?;
    cb.set_image(ImageData {
        width,
        height,
        bytes: Cow::Owned(rgba),
    })
    .context("failed to write image to the clipboard")
}

/// Decodes a PNG or JPEG image file from disk (supports `"Downloads\\file.jpg"` shorthand!) and
/// copies its RGBA pixels directly onto the Windows clipboard (`CF_DIB`), ready for instant
/// `Ctrl+V` pasting into Excalidraw, Figma, Paint, Google Docs, Discord, or WhatsApp!
pub fn clipboard_write_image_file(raw_path: &str) -> Result<(PathBuf, u32, u32)> {
    let p = resolve_user_file_path(raw_path);
    if !p.exists() {
        return Err(anyhow!("image file not found: {}", p.display()));
    }
    let img = image::open(&p)
        .with_context(|| format!("failed to decode image file {}", p.display()))?
        .to_rgba8();
    let (w, h) = img.dimensions();
    clipboard_write_image_rgba(w as usize, h as usize, img.into_raw())?;
    Ok((p, w, h))
}

/// Places one or more existing file/folder paths on the Windows clipboard in standard `CF_HDROP`
/// format (identical to Ctrl+C in File Explorer), ready for instant `Ctrl+V` file paste into
/// Discord, WhatsApp, Slack, Gmail, File Explorer, or any file-accepting app!
pub fn clipboard_write_files(paths: &[String]) -> Result<Vec<PathBuf>> {
    let mut resolved = Vec::new();
    for raw in paths {
        let p = resolve_user_file_path(raw);
        if !p.exists() {
            return Err(anyhow!("file not found for clipboard copy: {}", p.display()));
        }
        let abs = std::fs::canonicalize(&p).unwrap_or(p);
        // Strip Windows \\?\ extended-length prefix so Explorer/Chromium CF_HDROP consumers accept it
        let clean_str = abs.to_string_lossy();
        let normalized = clean_str
            .strip_prefix(r"\\?\")
            .map(PathBuf::from)
            .unwrap_or(abs);
        resolved.push(normalized);
    }
    if resolved.is_empty() {
        return Err(anyhow!("clipboard_copy_files requires at least one file path"));
    }

    platform::write_files(&resolved)?;
    Ok(resolved)
}

fn resolve_user_file_path(raw: &str) -> PathBuf {
    let t = raw.trim().trim_matches('"');
    let p = Path::new(t);
    if p.is_absolute() {
        return p.to_path_buf();
    }
    let profile = crate::apps::home();
    let low = t.to_ascii_lowercase();
    for (prefix, folder) in [
        ("downloads\\", "Downloads"),
        ("downloads/", "Downloads"),
        ("desktop\\", "Desktop"),
        ("desktop/", "Desktop"),
        ("documents\\", "Documents"),
        ("documents/", "Documents"),
    ] {
        if low.starts_with(prefix) {
            return profile
                .join(folder)
                .join(&t[prefix.len()..]);
        }
    }
    PathBuf::from(t)
}

#[cfg(not(target_os = "linux"))]
fn clipboard() -> Result<Clipboard> {
    Clipboard::new().context("failed to open the clipboard")
}

// X11 selections disappear when their last owner drops.
#[cfg(target_os = "linux")]
fn clipboard() -> Result<Clipboard> {
    static OWNER: std::sync::OnceLock<Clipboard> = std::sync::OnceLock::new();
    if OWNER.get().is_none() {
        let _ = OWNER.set(Clipboard::new()?);
    }
    Clipboard::new().context("failed to open the clipboard")
}

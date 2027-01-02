use anyhow::{anyhow, Context, Result};
use base64::Engine;
use image::{ImageBuffer, Rgb, Rgba};
use serde::{Deserialize, Serialize};
use std::io::Cursor;
use std::path::PathBuf;
use std::time::Instant;
#[cfg(windows)]
#[path = "screenshot/windows.rs"]
mod platform;
#[cfg(target_os = "macos")]
#[path = "screenshot/macos.rs"]
mod platform;
#[cfg(target_os = "linux")]
#[path = "screenshot/linux.rs"]
mod platform;

pub(crate) use platform::{capture_scaled_bgra, foreground_hwnd, primary_screen, window_rect};
#[cfg(target_os = "macos")]
pub use platform::{can_record_screen, request_screen_recording};
#[cfg(target_os = "macos")]
pub(crate) use platform::{capture_without, display_at, display_with_id_at, usable_screen_at};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ScreenResolution {
    /// 170x96 max — ultra-tiny instant layout check (~2-4 KB JPEG)
    P96,
    /// 256x144 max — lightning-fast coarse scene & panel locator (~4-8 KB JPEG)
    P144,
    /// 426x240 max — fast default visual fallback (~10-18 KB JPEG)
    P240,
    /// 640x360 max — sharp buttons/menus/medium text (~18-32 KB JPEG)
    P360,
    /// 854x480 max — detailed inspection (~32-55 KB JPEG)
    P480,
    /// 1280x720 max — fine small text & dense icons (~65-110 KB JPEG)
    P720,
}

impl ScreenResolution {
    pub fn from_str_loose(s: &str) -> Self {
        let low = s.trim().to_ascii_lowercase();
        let digits: String = low.chars().filter(|c| c.is_ascii_digit()).collect();
        if let Ok(h) = digits.parse::<u32>() {
            return match h {
                0..=110 => ScreenResolution::P96,
                111..=180 => ScreenResolution::P144,
                181..=290 => ScreenResolution::P240,
                291..=410 => ScreenResolution::P360,
                411..=580 => ScreenResolution::P480,
                _ => ScreenResolution::P720,
            };
        }
        match low.as_str() {
            "tiny" | "micro" | "lowest" => ScreenResolution::P96,
            "low" | "fast" | "ultra_fast" => ScreenResolution::P144,
            "small" => ScreenResolution::P240,
            "medium" | "med" => ScreenResolution::P360,
            "hd" | "high" => ScreenResolution::P720,
            _ => ScreenResolution::P240,
        }
    }

    pub fn max_dims(&self) -> (u32, u32) {
        match self {
            ScreenResolution::P96 => (170, 96),
            ScreenResolution::P144 => (256, 144),
            ScreenResolution::P240 => (426, 240),
            ScreenResolution::P360 => (640, 360),
            ScreenResolution::P480 => (854, 480),
            ScreenResolution::P720 => (1280, 720),
        }
    }

    pub fn jpeg_quality(&self) -> u8 {
        match self {
            ScreenResolution::P96 => 64,
            ScreenResolution::P144 => 68,
            ScreenResolution::P240 => 72,
            ScreenResolution::P360 => 75,
            ScreenResolution::P480 => 78,
            ScreenResolution::P720 => 84,
        }
    }

    pub fn label(&self) -> &'static str {
        match self {
            ScreenResolution::P96 => "96p",
            ScreenResolution::P144 => "144p",
            ScreenResolution::P240 => "240p",
            ScreenResolution::P360 => "360p",
            ScreenResolution::P480 => "480p",
            ScreenResolution::P720 => "720p",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ScreenshotScope {
    Screen,
    Window,
    Region {
        left: i32,
        top: i32,
        width: i32,
        height: i32,
    },
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SnippetResult {
    pub screenshot: ScreenshotResult,
    pub copied_to_clipboard: bool,
    pub saved_path: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ScreenshotResult {
    /// Ephemeral, unannotated pixels for comparing successive input batches.
    #[cfg(target_os = "linux")]
    #[serde(skip)]
    pub progress_frame: Option<crate::LumaFrame>,
    pub mime_type: String,
    pub base64_data: String,
    pub resolution: String,
    pub img_width: u32,
    pub img_height: u32,
    pub orig_left: i32,
    pub orig_top: i32,
    pub orig_width: i32,
    pub orig_height: i32,
    pub size_bytes: usize,
}

fn progress_frame(
    bgra: &[u8], width: u32, height: u32, hwnd: Option<isize>, bounds: (i32, i32, i32, i32),
) -> crate::LumaFrame {
    use crate::cv_watch::{CV_H, CV_W};
    let (w, h) = (width as usize, height as usize);
    let mut luma = Vec::with_capacity(CV_W * CV_H);
    for row in 0..CV_H {
        let y = (2 * row + 1) * h / (2 * CV_H);
        for col in 0..CV_W {
            let x = (2 * col + 1) * w / (2 * CV_W);
            let p = &bgra[4 * (y * w + x)..];
            luma.push(((77 * p[2] as u32 + 150 * p[1] as u32 + 29 * p[0] as u32) >> 8) as u8);
        }
    }
    crate::LumaFrame::from_luma(hwnd.unwrap_or(0), bounds, luma)
}

fn fit_dimensions(orig_w: u32, orig_h: u32, max_w: u32, max_h: u32) -> (u32, u32) {
    if orig_w == 0 || orig_h == 0 {
        return (1, 1);
    }
    if orig_w <= max_w && orig_h <= max_h {
        return (orig_w, orig_h);
    }
    let scale = (max_w as f64 / orig_w as f64).min(max_h as f64 / orig_h as f64);
    let out_w = ((orig_w as f64 * scale).round() as u32).clamp(1, max_w);
    let out_h = ((orig_h as f64 * scale).round() as u32).clamp(1, max_h);
    (out_w, out_h)
}

fn resolve_scope_bounds(scope: ScreenshotScope) -> (Option<isize>, i32, i32, i32, i32) {
    // On Linux both foreground_hwnd() and window_rect() enumerate the entire
    // accessibility tree's top-level windows. Bind identity and bounds to one
    // live observation so a focus change cannot mix two different windows.
    #[cfg(target_os = "linux")]
    if scope == ScreenshotScope::Window {
        let win = buadive_uia::foreground_window();
        let bounds = win.as_ref().map(|w| w.rect).filter(|r| !r.is_empty())
            .map(|r| (r.left, r.top, r.width(), r.height())).unwrap_or_else(primary_screen);
        return (win.map(|w| w.hwnd), bounds.0, bounds.1, bounds.2, bounds.3);
    }
    let fg = foreground_hwnd();
    let (target, (left, top, width, height)) = match scope {
        ScreenshotScope::Window => match fg.and_then(|h| Some((h, window_rect(h)?))) {
            Some((hwnd, rect)) => (Some(hwnd), rect),
            None => (None, primary_screen()),
        },
        ScreenshotScope::Screen => (None, fg.and_then(platform::screen_of).unwrap_or_else(primary_screen)),
        ScreenshotScope::Region { left, top, width, height } => {
            (None, (left, top, width.max(1), height.max(1)))
        }
    };
    // Linux captures by screen coordinates, but progress comparisons also need
    // the foreground identity for explicit crops and entire displays.
    #[cfg(target_os = "linux")]
    let target = target.or(fg);
    (target, left, top, width, height)
}

#[derive(Debug, Clone)]
pub struct RawBgraFrame {
    pub bgra: Vec<u8>,
    pub width: u32,
    pub height: u32,
    pub orig_left: i32,
    pub orig_top: i32,
    pub orig_width: i32,
    pub orig_height: i32,
}

/// Ultra-fast raw BGRA capture (zero JPEG/base64 encoding) for local vision engines
/// (Tic-Tac-Toe, board/CV detectors) — typically ~10–25ms!
pub fn capture_raw_bgra_frame(
    resolution: ScreenResolution,
    scope: ScreenshotScope,
) -> Result<RawBgraFrame> {
    // A raw Linux crop has no progress identity or HWND-based capture.
    // Avoid re-enumerating all AT-SPI windows after the game's focus check.
    #[cfg(target_os = "linux")]
    let (target_hwnd, left, top, width, height) = match scope {
        ScreenshotScope::Region { left, top, width, height } => (None, left, top, width, height),
        _ => resolve_scope_bounds(scope),
    };
    #[cfg(not(target_os = "linux"))]
    let (target_hwnd, left, top, width, height) = resolve_scope_bounds(scope);
    if width <= 0 || height <= 0 {
        return Err(anyhow!("invalid capture dimensions {}x{}", width, height));
    }
    let (max_w, max_h) = resolution.max_dims();
    let (out_w, out_h) = fit_dimensions(width as u32, height as u32, max_w, max_h);
    let bgra = capture_scaled_bgra(
        target_hwnd,
        left,
        top,
        width,
        height,
        out_w as i32,
        out_h as i32,
    )?;
    Ok(RawBgraFrame {
        bgra,
        width: out_w,
        height: out_h,
        orig_left: left,
        orig_top: top,
        orig_width: width,
        orig_height: height,
    })
}

/// Ultra-fast pure-Rust screenshot (96p / 144p / 240p / 360p / 480p / 720p JPEG).
pub fn capture_screenshot(
    resolution: ScreenResolution,
    scope: ScreenshotScope,
    annotate_rects: &[(i32, i32, i32, i32)],
) -> Result<ScreenshotResult> {
    let (shot, _) = capture_screenshot_with_som(resolution, scope, annotate_rects, &[])?;
    Ok(shot)
}

/// A foreground crop whose window was checked around pixel acquisition.
type Bounds = (i32, i32, i32, i32);

pub struct ObservedScreenshot {
    pub image: ScreenshotResult,
    pub window: buadive_uia::WindowInfo,
    pub captured_at: Instant,
    pub source: Option<crate::LumaFrame>,
}

pub fn capture_observed_window(
    resolution: ScreenResolution,
    expected_hwnd: Option<isize>,
) -> Result<ObservedScreenshot> {
    capture_observed(resolution, expected_hwnd, None, None)
}

pub fn capture_observed_crop(
    resolution: ScreenResolution,
    (hwnd, bounds): (isize, Bounds),
    region: Option<Bounds>,
) -> Result<ObservedScreenshot> {
    capture_observed(resolution, Some(hwnd), Some(bounds), region)
}

fn capture_observed(
    resolution: ScreenResolution,
    expected_hwnd: Option<isize>,
    expected_bounds: Option<Bounds>,
    region: Option<Bounds>,
) -> Result<ObservedScreenshot> {
    #[cfg(target_os = "linux")]
    let capture = platform::capture_scaled_bgra_timed;
    #[cfg(not(target_os = "linux"))]
    let capture = |hwnd, x, y, w, h, ow, oh| {
        capture_scaled_bgra(hwnd, x, y, w, h, ow, oh).map(|pixels| (pixels, None))
    };
    capture_checked_window(resolution, expected_hwnd, expected_bounds, region, buadive_uia::foreground_window, capture)
}

fn capture_checked_window(
    resolution: ScreenResolution,
    expected_hwnd: Option<isize>,
    expected_bounds: Option<Bounds>,
    region: Option<Bounds>,
    mut foreground: impl FnMut() -> Option<buadive_uia::WindowInfo>,
    capture: impl FnOnce(Option<isize>, i32, i32, i32, i32, i32, i32) -> Result<(Vec<u8>, Option<Instant>)>,
) -> Result<ObservedScreenshot> {
    let window = foreground()
        .filter(|w| w.hwnd != 0 && !w.rect.is_empty() && !w.is_minimized && !buadive_uia::is_self_window(w))
        .filter(|w| expected_hwnd.is_none_or(|hwnd| hwnd == w.hwnd))
        .context("no matching foreground window for observation")?;
    let r = window.rect;
    let bounds = (r.left, r.top, r.width(), r.height());
    anyhow::ensure!(expected_bounds.is_none_or(|expected| expected == bounds), "window moved before observation capture");
    let crop @ (left, top, width, height) = region.unwrap_or(bounds);
    anyhow::ensure!(width > 0 && height > 0 && left >= r.left && top >= r.top
        && left.saturating_add(width) <= r.right && top.saturating_add(height) <= r.bottom,
        "observation crop is outside its window");
    let (max_w, max_h) = resolution.max_dims();
    let (out_w, out_h) = fit_dimensions(width as u32, height as u32, max_w, max_h);
    let target = region.is_none().then_some(window.hwnd);

    // A conservative timestamp for backends that do not return the compositor's frame time.
    let captured_at = Instant::now();
    let (bgra, frame_time) = capture(
        target, left, top, width, height, out_w as i32, out_h as i32,
    )?;
    let captured_at = frame_time.unwrap_or(captured_at);
    let still_current = foreground().is_some_and(|live| {
        live.hwnd == window.hwnd && live.rect == r && live.process_name == window.process_name
            && live.title == window.title && !live.is_minimized
    });
    anyhow::ensure!(still_current, "foreground changed during observation capture");
    let source = region.is_none().then(|| progress_frame(&bgra, out_w, out_h, target, crop));
    let (image, _) = encode_screenshot(bgra, resolution, target, crop, (out_w, out_h), &[], &[])?;
    Ok(ObservedScreenshot { image, window, captured_at, source })
}

/// Single-pass ultra-fast screenshot with optional in-memory Set-of-Mark `#1..#48` stamping.
/// Stamps badges directly onto the raw frame BEFORE JPEG encoding ONCE (eliminating redundant
/// JPEG encode -> base64 -> decode -> JPEG decode -> re-encode for a 4-6x speedup!).
pub fn capture_screenshot_with_som(
    resolution: ScreenResolution,
    scope: ScreenshotScope,
    annotate_rects: &[(i32, i32, i32, i32)],
    som_candidates: &[crate::som::SomCandidate],
) -> Result<(ScreenshotResult, Vec<crate::som::SomCandidate>)> {
    let (target_hwnd, left, top, width, height) = resolve_scope_bounds(scope);

    if width <= 0 || height <= 0 {
        return Err(anyhow!("invalid capture dimensions {}x{}", width, height));
    }

    let (max_w, max_h) = resolution.max_dims();
    let (out_w, out_h) = fit_dimensions(width as u32, height as u32, max_w, max_h);

    let bgra = capture_scaled_bgra(
        target_hwnd,
        left,
        top,
        width,
        height,
        out_w as i32,
        out_h as i32,
    )?;

    encode_screenshot(bgra, resolution, target_hwnd, (left, top, width, height), (out_w, out_h), annotate_rects, som_candidates)
}

fn encode_screenshot(
    bgra: Vec<u8>,
    resolution: ScreenResolution,
    _target_hwnd: Option<isize>,
    (left, top, width, height): (i32, i32, i32, i32),
    (out_w, out_h): (u32, u32),
    annotate_rects: &[(i32, i32, i32, i32)],
    som_candidates: &[crate::som::SomCandidate],
) -> Result<(ScreenshotResult, Vec<crate::som::SomCandidate>)> {
    let (mut rgb, kept_som) = if !som_candidates.is_empty() {
        let mut pixmap = tiny_skia::Pixmap::new(out_w, out_h)
            .ok_or_else(|| anyhow!("failed to allocate Set-of-Mark pixmap"))?;
        for (src, dst) in bgra.chunks_exact(4).zip(pixmap.data_mut().chunks_exact_mut(4)) {
            dst[0] = src[2];
            dst[1] = src[1];
            dst[2] = src[0];
            dst[3] = 255;
        }
        let kept = crate::som::stamp_set_of_mark_on_pixmap(
            &mut pixmap,
            (left, top),
            (width as u32, height as u32),
            som_candidates,
        );
        let mut rgb_bytes = vec![0u8; (out_w * out_h * 3) as usize];
        for (src, dst) in pixmap.data().chunks_exact(4).zip(rgb_bytes.chunks_exact_mut(3)) {
            dst[0] = src[0];
            dst[1] = src[1];
            dst[2] = src[2];
        }
        let img = ImageBuffer::<Rgb<u8>, Vec<u8>>::from_raw(out_w, out_h, rgb_bytes)
            .ok_or_else(|| anyhow!("failed to build RGB image buffer"))?;
        (img, kept)
    } else {
        let mut rgb_bytes = vec![0u8; (out_w * out_h * 3) as usize];
        for (src, dst) in bgra.chunks_exact(4).zip(rgb_bytes.chunks_exact_mut(3)) {
            dst[0] = src[2];
            dst[1] = src[1];
            dst[2] = src[0];
        }
        let img = ImageBuffer::<Rgb<u8>, Vec<u8>>::from_raw(out_w, out_h, rgb_bytes)
            .ok_or_else(|| anyhow!("failed to build RGB image buffer"))?;
        (img, Vec::new())
    };

    // Optional lightweight cyan outlines directly in target coordinates (O(perimeter), ~0ms!)
    if !annotate_rects.is_empty() {
        let sx = out_w as f64 / width as f64;
        let sy = out_h as f64 / height as f64;
        let cyan = Rgb([0, 210, 255]);
        for &(rl, rt, rr, rb) in annotate_rects.iter().take(40) {
            let x0 = (((rl - left) as f64 * sx).round() as i32).clamp(0, out_w as i32 - 1) as u32;
            let y0 = (((rt - top) as f64 * sy).round() as i32).clamp(0, out_h as i32 - 1) as u32;
            let x1 = (((rr - left) as f64 * sx).round() as i32).clamp(0, out_w as i32 - 1) as u32;
            let y1 = (((rb - top) as f64 * sy).round() as i32).clamp(0, out_h as i32 - 1) as u32;
            if x1 > x0 + 1 && y1 > y0 + 1 {
                for x in x0..=x1 {
                    rgb.put_pixel(x, y0, cyan);
                    rgb.put_pixel(x, y1, cyan);
                }
                for y in y0..=y1 {
                    rgb.put_pixel(x0, y, cyan);
                    rgb.put_pixel(x1, y, cyan);
                }
            }
        }
    }

    let mut buf = Cursor::new(Vec::with_capacity((out_w * out_h / 4).max(4096) as usize));
    let mut enc = image::codecs::jpeg::JpegEncoder::new_with_quality(&mut buf, resolution.jpeg_quality());
    enc.encode_image(&rgb)?;

    let bytes = buf.into_inner();
    let size_bytes = bytes.len();
    let base64_data = base64::engine::general_purpose::STANDARD.encode(&bytes);

    Ok((
        ScreenshotResult {
            #[cfg(target_os = "linux")]
            progress_frame: Some(progress_frame(&bgra, out_w, out_h, _target_hwnd, (left, top, width, height))),
            mime_type: "image/jpeg".to_string(),
            base64_data,
            resolution: resolution.label().to_string(),
            img_width: out_w,
            img_height: out_h,
            orig_left: left,
            orig_top: top,
            orig_width: width,
            orig_height: height,
            size_bytes,
        },
        kept_som,
    ))
}

/// Captures a cropped region / window / screen snippet: returns a compact JPEG `ScreenshotResult`
/// for the LLM AND optionally copies a crisp native-res (up to 1920x1080) RGBA image straight to
/// the Windows clipboard and/or saves a PNG file to disk.
pub fn capture_snippet(
    resolution: ScreenResolution,
    scope: ScreenshotScope,
    copy_to_clipboard: bool,
    save_path: Option<&str>,
) -> Result<SnippetResult> {
    capture_snippet_sized(resolution, scope, copy_to_clipboard, save_path, 1920)
}

/// Captures a cropped region / window / screen snippet with a configurable clipboard/PNG max
/// dimension (`max_dim`, e.g. 720–900 for clean side-by-side whiteboard pasting or 1920 for HD).
pub fn capture_snippet_sized(
    resolution: ScreenResolution,
    scope: ScreenshotScope,
    copy_to_clipboard: bool,
    save_path: Option<&str>,
    max_dim: u32,
) -> Result<SnippetResult> {
    let screenshot = capture_screenshot(resolution, scope, &[])?;
    let mut copied_to_clipboard = false;
    let mut saved_path: Option<String> = None;

    if copy_to_clipboard || save_path.is_some() {
        let (target_hwnd, left, top, width, height) = resolve_scope_bounds(scope);
        let cap_w = max_dim.clamp(200, 1920);
        let cap_h = ((cap_w as u64 * 9) / 16).max(cap_w as u64 * 3 / 4).min(1080) as u32;
        let (hi_w, hi_h) = fit_dimensions(width as u32, height as u32, cap_w, cap_h.max(cap_w));
        let bgra = capture_scaled_bgra(
            target_hwnd,
            left,
            top,
            width,
            height,
            hi_w as i32,
            hi_h as i32,
        )?;
        let mut rgba = vec![0u8; (hi_w * hi_h * 4) as usize];
        for (src, dst) in bgra.chunks_exact(4).zip(rgba.chunks_exact_mut(4)) {
            dst[0] = src[2];
            dst[1] = src[1];
            dst[2] = src[0];
            dst[3] = 255;
        }

        if let Some(raw_path) = save_path.map(str::trim).filter(|s| !s.is_empty()) {
            let path: PathBuf = if raw_path.eq_ignore_ascii_case("auto") {
                let dir = buadive_core::paths::config_root().join("BUADive-Computer").join("snippets");
                let _ = std::fs::create_dir_all(&dir);
                let ts = std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .map(|d| d.as_millis())
                    .unwrap_or(0);
                dir.join(format!("snippet-{ts}.png"))
            } else {
                let p = PathBuf::from(raw_path);
                if let Some(parent) = p.parent() {
                    let _ = std::fs::create_dir_all(parent);
                }
                p
            };
            let img: ImageBuffer<Rgba<u8>, Vec<u8>> =
                ImageBuffer::from_raw(hi_w, hi_h, rgba.clone())
                    .ok_or_else(|| anyhow!("failed to build snippet PNG buffer"))?;
            img.save(&path)
                .with_context(|| format!("failed to save snippet PNG to {}", path.display()))?;
            saved_path = Some(path.to_string_lossy().to_string());
        }

        if copy_to_clipboard {
            crate::clipboard::clipboard_write_image_rgba(hi_w as usize, hi_h as usize, rgba)?;
            copied_to_clipboard = true;
        }
    }

    Ok(SnippetResult {
        screenshot,
        copied_to_clipboard,
        saved_path,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_sub_480p_resolutions_and_preserves_aspect_ratio() {
        assert_eq!(ScreenResolution::from_str_loose("96p"), ScreenResolution::P96);
        assert_eq!(ScreenResolution::from_str_loose("144p"), ScreenResolution::P144);
        assert_eq!(ScreenResolution::from_str_loose("120"), ScreenResolution::P144);
        assert_eq!(ScreenResolution::from_str_loose("240p"), ScreenResolution::P240);
        assert_eq!(ScreenResolution::from_str_loose("360p"), ScreenResolution::P360);
        assert_eq!(ScreenResolution::from_str_loose("480p"), ScreenResolution::P480);
        assert_eq!(ScreenResolution::from_str_loose("720p"), ScreenResolution::P720);

        let (w, h) = fit_dimensions(3862, 2110, 256, 144);
        assert!(w <= 256 && h <= 144 && w >= 240);
    }
}

/// Detect a blank Paint canvas in an already captured preview. Require near-solid
/// white interior and nonwhite margins so we never recenter edits to an existing scene.
impl ScreenshotResult {
    pub fn blank_paper(&self) -> Option<[i32; 4]> {
        let bytes = base64::engine::general_purpose::STANDARD.decode(&self.base64_data).ok()?;
        let pixels = image::load_from_memory(&bytes).ok()?.to_rgb8();
        let (w, h) = pixels.dimensions();
        if w < 48 || h < 48 { return None; }
        let white = |x,y| pixels.get_pixel(x,y).0.iter().all(|v| *v >= 243);
        let (cx,cy) = (w/2, h*3/5);
        let mut l = cx;
        let mut r = cx;
        let mut t = cy;
        let mut b = cy;
        while l > 0 && white(l-1,cy) { l -= 1; }
        while r+1 < w && white(r+1,cy) { r += 1; }
        while t > 0 && white(cx,t-1) { t -= 1; }
        while b+1 < h && white(cx,b+1) { b += 1; }
        if r-l < w/4 || b-t < h/4 || t < h/10 || l == 0 || r+1 == w || b+1 == h {
            return None;
        }
        // Ignore JPEG ringing on the edges and a small pointer over the page.
        let area = (b-t-6) * (r-l-6);
        let ink: usize = (t+3..b-3).map(|y| (l+3..r-3).filter(|&x| !white(x,y)).count()).sum();
        if ink > (area / 1000) as usize { return None; }
        let x = |v:u32| self.orig_left + v as i32 * self.orig_width / w as i32;
        let y = |v:u32| self.orig_top + v as i32 * self.orig_height / h as i32;
        Some([x(l+3), y(t+3), x(r-3), y(b-3)])
    }

    /// Detects the exact painted canvas bounding box inside MS Paint (even when filled with
    /// colored sky/grass/art!) by scanning the non-dark-backdrop interior in the canvas band.
    pub fn painted_canvas(&self) -> Option<[i32; 4]> {
        if let Some(blank) = self.blank_paper() {
            return Some(blank);
        }
        let bytes = base64::engine::general_purpose::STANDARD.decode(&self.base64_data).ok()?;
        let pixels = image::load_from_memory(&bytes).ok()?.to_rgb8();
        let (w, h) = pixels.dimensions();
        if w < 64 || h < 64 {
            return None;
        }
        // MS Paint dark-mode workspace surround sits below the ribbon (~22%..93% height) and is
        // uniform dark neutral gray (RGB <= 56, low chroma); light-mode surround is ~235..248 gray.
        let sample_bg = pixels.get_pixel(w / 12, h * 3 / 5).0;
        let is_bg = |x: u32, y: u32| -> bool {
            let p = pixels.get_pixel(x, y).0;
            let dr = (p[0] as i32 - sample_bg[0] as i32).abs();
            let dg = (p[1] as i32 - sample_bg[1] as i32).abs();
            let db = (p[2] as i32 - sample_bg[2] as i32).abs();
            dr <= 18 && dg <= 18 && db <= 18
        };
        let y_start = (h * 22) / 100;
        let y_end = (h * 94) / 100;
        let x_start = (w * 6) / 100;
        let x_end = (w * 95) / 100;

        let mut min_x = x_end;
        let mut max_x = x_start;
        let mut min_y = y_end;
        let mut max_y = y_start;
        // Count non-bg pixels per column/row so thin resize handles or scrollbars are ignored
        for y in y_start..y_end {
            let mut row_non_bg = 0u32;
            for x in x_start..x_end {
                if !is_bg(x, y) {
                    row_non_bg += 1;
                }
            }
            if row_non_bg > (w / 5) {
                min_y = min_y.min(y);
                max_y = max_y.max(y);
            }
        }
        if max_y <= min_y + h / 5 {
            return None;
        }
        for x in x_start..x_end {
            let mut col_non_bg = 0u32;
            for y in min_y..=max_y {
                if !is_bg(x, y) {
                    col_non_bg += 1;
                }
            }
            if col_non_bg > (max_y - min_y) / 2 {
                min_x = min_x.min(x);
                max_x = max_x.max(x);
            }
        }
        if max_x <= min_x + w / 5 {
            return None;
        }
        let sx = |v: u32| self.orig_left + v as i32 * self.orig_width / w as i32;
        let sy = |v: u32| self.orig_top + v as i32 * self.orig_height / h as i32;
        Some([sx(min_x + 2), sy(min_y + 2), sx(max_x.saturating_sub(2)), sy(max_y.saturating_sub(2))])
    }
}

#[cfg(target_os = "linux")]
pub(crate) use platform::{DESKTOP, display_at};

#[cfg(target_os = "linux")]
pub(crate) fn capture_without(
    _title: Option<&str>,
    (x, y, w, h): (i32, i32, i32, i32),
    ow: i32,
    oh: i32,
) -> Result<Vec<u8>> {
    capture_scaled_bgra(None, x, y, w, h, ow, oh)
}


#[cfg(test)]
mod observation_tests {
    use super::*;
    use buadive_uia::{Rect, WindowInfo};

    fn window(hwnd: isize) -> WindowInfo {
        WindowInfo {
            hwnd,
            title: format!("Window {hwnd}"),
            process_name: "example-browser".into(),
            rect: Rect { left: 0, top: 0, right: 16, bottom: 16 },
            ..WindowInfo::default()
        }
    }

    fn pixels(_: Option<isize>, _: i32, _: i32, _: i32, _: i32, w: i32, h: i32) -> Result<(Vec<u8>, Option<Instant>)> {
        Ok((vec![0; (w * h * 4) as usize], None))
    }

    #[test]
    fn reused_stream_frame_keeps_its_original_capture_time() {
        let original = Instant::now() - std::time::Duration::from_secs(4);
        let capture = || {
            capture_checked_window(ScreenResolution::P480, Some(7), None, None, || Some(window(7)),
                |hwnd, x, y, w, h, ow, oh| {
                    let (bgra, _) = pixels(hwnd, x, y, w, h, ow, oh)?;
                    Ok((bgra, Some(original)))
                },
            ).unwrap()
        };
        assert_eq!(capture().captured_at, original);
        assert_eq!(capture().captured_at, original);
    }

    #[test]
    fn rejects_the_new_foreground_when_the_luma_frame_belonged_to_another_window() {
        let result = capture_checked_window(
            ScreenResolution::P480, Some(1), None, None, || Some(window(2)),
            |_, _, _, _, _, _, _| panic!("must not capture a different target"),
        );
        assert!(result.is_err());
    }

    #[test]
    fn rejects_a_foreground_switch_during_pixel_capture() {
        let mut windows = [window(1), window(2)].into_iter();
        let result = capture_checked_window(ScreenResolution::P480, None, None, None, || windows.next(), pixels);
        assert!(result.is_err());
    }

    #[test]
    fn image_identity_and_timestamp_come_from_its_capture() {
        let mut acquisition = None;
        let frame = capture_checked_window(
            ScreenResolution::P480, Some(7), None, None, || Some(window(7)),
            |hwnd, x, y, w, h, ow, oh| {
                assert_eq!(hwnd, Some(7));
                acquisition = Some(Instant::now());
                pixels(hwnd, x, y, w, h, ow, oh)
            },
        ).unwrap();
        assert_eq!(frame.window.title, "Window 7");
        assert!(frame.captured_at <= acquisition.unwrap());
    }
}

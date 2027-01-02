#![cfg(windows)]
use anyhow::ensure;
use buadive_cursor::{ScreenResolution, ScreenshotScope, capture_screenshot};
use buadive_uia::UiaEngine;

#[tokio::test]
#[ignore = "Captures the current Excalidraw canvas to target for visual inspection"]
async fn inspect_excalidraw_canvas() -> anyhow::Result<()> {
    use windows::Win32::UI::HiDpi::*;
    unsafe {
        let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    }
    let snap = UiaEngine::start()?.snapshot_foreground(140).await?;
    let doc = snap
        .nodes
        .iter()
        .find(|n| n.role == "doc" && n.value.as_deref() == Some("https://excalidraw.com/"))
        .ok_or_else(|| anyhow::anyhow!("Expected Excalidraw in the foreground"))?;
    ensure!(
        buadive_cursor::foreground_window_rect().map(|w| w.0) == Some(snap.window.hwnd),
        "Window changed"
    );
    let r = doc.rect;
    let shot = capture_screenshot(
        ScreenResolution::P720,
        ScreenshotScope::Region {
            left: r.left,
            top: r.top,
            width: r.width(),
            height: r.height(),
        },
        &[],
    )?;
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../target/excalidraw-inspection.b64");
    std::fs::write(path, shot.base64_data)?;
    Ok(())
}

//! Dive Lens agent resolver (DIVE2.md §Dive Lens / QwenDive).
//!
//! Resolves underlying UIA controls under a user's Point/Circle/Box/Arrow/MultiSelect gesture,
//! captures a tight overlay-free crop ONLY when UIA lacks context, and formats structured
//! ShowMe / AssistMe / DoIt prompt context (a gesture alone never grants authorization).

use buadive_cursor::{LensGesture, LensMode, LensSelection, ScreenResolution};
use buadive_providers::ChatImage;
use buadive_uia::{Rect, UiNode, UiaEngine};

#[derive(Debug, Clone)]
pub struct ResolvedLensContext {
    pub selection: LensSelection,
    pub source_nodes: Vec<UiNode>,
    pub dest_nodes: Vec<UiNode>,
    pub crop_image: Option<ChatImage>,
    pub prompt_block: String,
}

/// Resolves a live `LensSelection` against Windows UIA (and a tight crop fallback if UIA is sparse).
pub async fn resolve_lens_selection(
    uia: &UiaEngine,
    selection: &LensSelection,
) -> ResolvedLensContext {
    let (l, t, r, b) = selection.gesture.physical_bounds();
    let region = Rect {
        left: l,
        top: t,
        right: r,
        bottom: b,
    };

    let (source_nodes, dest_nodes) = match &selection.gesture {
        LensGesture::Arrow { from, to } => {
            let src_rect = Rect {
                left: from.0 - 24,
                top: from.1 - 24,
                right: from.0 + 24,
                bottom: from.1 + 24,
            };
            let dst_rect = Rect {
                left: to.0 - 24,
                top: to.1 - 24,
                right: to.0 + 24,
                bottom: to.1 + 24,
            };
            let src = uia
                .query_region(selection.window_hwnd, src_rect, 8)
                .await
                .unwrap_or_default();
            let dst_hwnd = selection.dest_window_hwnd.unwrap_or(selection.window_hwnd);
            let dst = uia
                .query_region(dst_hwnd, dst_rect, 8)
                .await
                .unwrap_or_default();
            (src, dst)
        }
        _ => {
            let src = uia
                .query_region(selection.window_hwnd, region, 12)
                .await
                .unwrap_or_default();
            (src, Vec::new())
        }
    };

    // Only capture a tight visual crop when UIA lacks meaningful labels (e.g. Blender viewport!)
    let has_named_uia = source_nodes
        .iter()
        .any(|n| !n.name.trim().is_empty() && n.is_interactive());
    let crop_image = if !has_named_uia {
        selection
            .capture_crop_hiding_overlay(ScreenResolution::P360, 24, true)
            .ok()
            .map(|shot| ChatImage {
                mime_type: shot.mime_type,
                base64_data: shot.base64_data,
            })
    } else {
        None
    };

    let prompt_block = format_lens_prompt(selection, &source_nodes, &dest_nodes, crop_image.is_some());
    ResolvedLensContext {
        selection: selection.clone(),
        source_nodes,
        dest_nodes,
        crop_image,
        prompt_block,
    }
}

/// Formats structured Dive Lens context for the planner according to ShowMe / AssistMe / DoIt.
pub fn format_lens_prompt(
    selection: &LensSelection,
    source_nodes: &[UiNode],
    dest_nodes: &[UiNode],
    has_crop: bool,
) -> String {
    let (l, t, r, b) = selection.gesture.physical_bounds();
    let mode_rule = match selection.mode {
        LensMode::ShowMe => {
            "MODE=SHOW_ME: Explain what the selected control/region does and place a brief callout beside it via annotate_screen WITHOUT clicking or activating it."
        }
        LensMode::AssistMe => {
            "MODE=ASSIST_ME: Highlight the next recommended control with annotate_screen, wait for the user's own action, and advance only after the screen changes."
        }
        LensMode::DoIt => {
            "MODE=DO_IT: Use the selected source/destination endpoints as structured targets. Verify both endpoints before acting. A visual gesture alone NEVER grants authorization for sends, posts, purchases, or deletions."
        }
    };

    let mut out = format!(
        "[DIVE LENS SELECTION #{} | {} | bounds=[{},{}..{},{}] | dpi={:.0}% | window=\"{}\"]\n{}\n",
        selection.id,
        gesture_label(&selection.gesture),
        l,
        t,
        r,
        b,
        selection.monitor.scale * 100.0,
        selection.window_title,
        mode_rule,
    );

    if !source_nodes.is_empty() {
        out.push_str("Selected UIA controls:\n");
        for n in source_nodes.iter().take(6) {
            let (cx, cy) = n.center();
            out.push_str(&format!(
                "- {} {} \"{}\" @({},{})\n",
                n.id, n.role, n.name, cx, cy
            ));
        }
    } else if has_crop {
        out.push_str("Selected region had sparse UIA; a tight visual crop of ONLY the selected region is attached.\n");
    }

    if !dest_nodes.is_empty() {
        out.push_str("Arrow destination UIA controls:\n");
        for n in dest_nodes.iter().take(4) {
            let (cx, cy) = n.center();
            out.push_str(&format!(
                "- {} {} \"{}\" @({},{})\n",
                n.id, n.role, n.name, cx, cy
            ));
        }
    }
    out
}

fn gesture_label(g: &LensGesture) -> &'static str {
    match g {
        LensGesture::Point { .. } => "point",
        LensGesture::Circle { .. } => "circle",
        LensGesture::Box { .. } => "box",
        LensGesture::Arrow { .. } => "source_to_dest_arrow",
        LensGesture::MultiSelect { .. } => "multi_select",
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use buadive_cursor::MonitorBinding;

    #[test]
    fn formats_show_me_assist_me_and_do_it_prompts_without_implicit_authorization() {
        let sel = LensSelection {
            id: 7,
            mode: LensMode::ShowMe,
            gesture: LensGesture::Circle {
                cx: 420,
                cy: 260,
                rx: 48,
                ry: 32,
                bounds: (372, 228, 468, 292),
            },
            monitor: MonitorBinding {
                monitor_id: 1,
                dpi_x: 144,
                dpi_y: 144,
                scale: 1.5,
                monitor_rect: (0, 0, 2560, 1440),
            },
            window_hwnd: 100,
            window_title: "Blender 5.3".into(),
            window_rect_at_select: (0, 0, 2560, 1440),
            screen_revision: 3,
            dest_window_hwnd: None,
        };
        let p_show = format_lens_prompt(&sel, &[], &[], true);
        assert!(p_show.contains("MODE=SHOW_ME"));
        assert!(p_show.contains("WITHOUT clicking"));
        assert!(p_show.contains("150%"));
        assert!(p_show.contains("tight visual crop"));

        let mut sel_do = sel.clone();
        sel_do.mode = LensMode::DoIt;
        sel_do.gesture = LensGesture::Arrow {
            from: (200, 300),
            to: (900, 450),
        };
        let p_do = format_lens_prompt(&sel_do, &[], &[], false);
        assert!(p_do.contains("MODE=DO_IT"));
        assert!(p_do.contains("NEVER grants authorization"));
        assert!(p_do.contains("source_to_dest_arrow"));
    }
}

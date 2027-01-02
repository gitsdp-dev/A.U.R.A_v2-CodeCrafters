// not Bend: upstream fontdue adapter for Linux font collections.
//! Inter is shipped with the app so native overlays and the Rune UI share metrics.
//! When text contains scripts missing from Inter (such as Arabic and Hebrew), we fall back to a system font
//! and apply contextual shaping + visual BiDi ordering for `fontdue`'s glyph-by-glyph rasterizer.
use fontdue::{Font, FontSettings};
use std::sync::OnceLock;
use tiny_skia::Pixmap;

pub const TRACKING: f32 = -0.06;

pub fn inter(semibold: bool) -> Option<&'static Font> {
    static REGULAR: OnceLock<Option<Font>> = OnceLock::new();
    static SEMIBOLD: OnceLock<Option<Font>> = OnceLock::new();
    let (slot, bytes): (_, &[u8]) = if semibold {
        (
            &SEMIBOLD,
            include_bytes!("../../../assets/fonts/Inter-SemiBold.ttf"),
        )
    } else {
        (
            &REGULAR,
            include_bytes!("../../../assets/fonts/Inter-Regular.ttf"),
        )
    };
    slot.get_or_init(|| Font::from_bytes(bytes, FontSettings::default()).ok())
        .as_ref()
}

// Noto Sans CJK's regional TTC faces share Unicode coverage but not glyph shapes.
#[cfg(not(any(target_os = "macos", windows)))]
fn noto_face(locale: &str) -> u32 {
    let tag = locale
        .split(['.', '@'])
        .next()
        .unwrap_or_default()
        .to_ascii_lowercase();
    let mut parts = tag.split(['-', '_']);
    match parts.next() {
        Some("ko") => 1,
        Some("zh") => match (parts.next(), parts.next()) {
            (Some("hans"), _) => 2,
            (Some("hk" | "mo"), _) | (Some("hant"), Some("hk" | "mo")) => 4,
            (Some("hant" | "tw"), _) => 3,
            _ => 2,
        },
        _ => 0, // Japanese and the existing default for unrelated locales.
    }
}

#[cfg(not(any(target_os = "macos", windows)))]
fn noto_candidates(single_face: &str) -> [(&str, u32); 5] {
    const DEBIAN: &str = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc";
    const ARCH: &str = "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc";
    let index = ["LC_ALL", "LC_CTYPE", "LANG"]
        .iter()
        .filter_map(|key| std::env::var(key).ok())
        .find(|value| !value.is_empty())
        .map_or(0, |locale| noto_face(&locale));
    // Older collections can lack a regional face. Keep the original fallbacks.
    [
        (DEBIAN, index),
        (ARCH, index),
        (DEBIAN, 0),
        (ARCH, 0),
        (single_face, 0),
    ]
}

#[cfg(all(test, target_os = "linux"))]
#[test]
fn noto_collection_respects_script_region_and_posix_suffixes() {
    for (locale, index) in [
        ("C", 0),
        ("en_US.UTF-8", 0),
        ("ja_JP", 0),
        ("ko_KR.utf8", 1),
        ("zh_CN", 2),
        ("zh-SG", 2),
        ("zh-Hans-TW", 2),
        ("zh_TW.UTF-8", 3),
        ("zh-Hant", 3),
        ("zh_HK", 4),
        ("zh-Hant-MO", 4),
    ] {
        assert_eq!(noto_face(locale), index, "{locale}");
    }
}

/// System fallback font for Simplified Chinese scripts missing from Inter.
fn chinese_fallback(semibold: bool) -> Option<&'static Font> {
    static REGULAR: OnceLock<Option<Font>> = OnceLock::new();
    static SEMIBOLD: OnceLock<Option<Font>> = OnceLock::new();
    let slot = if semibold { &SEMIBOLD } else { &REGULAR };
    slot.get_or_init(|| {
        #[cfg(target_os = "macos")]
        let candidates: &[(&str, u32)] = &[
            (
                "/System/Library/Fonts/Hiragino Sans GB.ttc",
                if semibold { 2 } else { 0 },
            ),
            (
                if semibold {
                    "/System/Library/Fonts/STHeiti Medium.ttc"
                } else {
                    "/System/Library/Fonts/STHeiti Light.ttc"
                },
                0,
            ),
            ("/System/Library/Fonts/STHeiti Medium.ttc", 0),
            ("/System/Library/Fonts/Supplemental/Songti.ttc", 0),
            ("/System/Library/Fonts/Supplemental/Arial Unicode.ttf", 0),
            ("/Library/Fonts/Arial Unicode.ttf", 0),
        ];
        #[cfg(windows)]
        let candidates: &[(&str, u32)] = &[
            (
                if semibold {
                    r"C:\Windows\Fonts\msyhbd.ttc"
                } else {
                    r"C:\Windows\Fonts\msyh.ttc"
                },
                0,
            ),
            (r"C:\Windows\Fonts\msyh.ttc", 0),
        ];
        #[cfg(not(any(target_os = "macos", windows)))]
        let candidates: &[(&str, u32)] =
            &noto_candidates("/usr/share/fonts/opentype/noto/NotoSansSC-Regular.otf");

        for &(path, collection_index) in candidates {
            let Ok(bytes) = std::fs::read(path) else {
                continue;
            };
            let settings = FontSettings {
                collection_index,
                ..FontSettings::default()
            };
            let Ok(font) = Font::from_bytes(bytes, settings) else {
                continue;
            };
            if font.lookup_glyph_index('中') != 0
                && font.lookup_glyph_index('设') != 0
                && font.lookup_glyph_index('置') != 0
            {
                return Some(font);
            }
        }
        None
    })
    .as_ref()
}

/// System fallback font for Korean / CJK scripts missing from Inter.
fn cjk_fallback(semibold: bool) -> Option<&'static Font> {
    static REGULAR: OnceLock<Option<Font>> = OnceLock::new();
    static SEMIBOLD: OnceLock<Option<Font>> = OnceLock::new();
    let slot = if semibold { &SEMIBOLD } else { &REGULAR };
    slot.get_or_init(|| {
        #[cfg(target_os = "macos")]
        let candidates: &[(&str, u32)] = &[
            (
                "/System/Library/Fonts/AppleSDGothicNeo.ttc",
                if semibold { 4 } else { 0 },
            ),
            ("/System/Library/Fonts/Supplemental/AppleGothic.ttf", 0),
            ("/System/Library/Fonts/Supplemental/Arial Unicode.ttf", 0),
            ("/Library/Fonts/Arial Unicode.ttf", 0),
        ];
        #[cfg(windows)]
        let candidates: &[(&str, u32)] = &[
            (
                if semibold {
                    r"C:\Windows\Fonts\malgunbd.ttf"
                } else {
                    r"C:\Windows\Fonts\malgun.ttf"
                },
                0,
            ),
            (r"C:\Windows\Fonts\malgun.ttf", 0),
            (r"C:\Windows\Fonts\msyh.ttc", 0),
        ];
        #[cfg(not(any(target_os = "macos", windows)))]
        let candidates: &[(&str, u32)] =
            &noto_candidates("/usr/share/fonts/truetype/noto/NotoSansKR-Regular.otf");

        for &(path, collection_index) in candidates {
            let Ok(bytes) = std::fs::read(path) else {
                continue;
            };
            let settings = FontSettings {
                collection_index,
                ..FontSettings::default()
            };
            let Ok(font) = Font::from_bytes(bytes, settings) else {
                continue;
            };
            if font.lookup_glyph_index('한') != 0 && font.lookup_glyph_index('글') != 0 {
                return Some(font);
            }
        }
        None
    })
    .as_ref()
}

/// Keep the OpenType data and rasterizer together so their glyph IDs agree.
fn arabic_font() -> Option<&'static (Font, Vec<u8>)> {
    static FALLBACK: OnceLock<Option<(Font, Vec<u8>)>> = OnceLock::new();
    FALLBACK
        .get_or_init(|| {
            #[cfg(target_os = "macos")]
            let candidates = [
                "/System/Library/Fonts/Supplemental/Arial.ttf",
                "/System/Library/Fonts/Supplemental/Tahoma.ttf",
                "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
                "/Library/Fonts/Arial Unicode.ttf",
            ];
            #[cfg(windows)]
            let candidates = [
                r"C:\Windows\Fonts\segoeui.ttf",
                r"C:\Windows\Fonts\arial.ttf",
                r"C:\Windows\Fonts\tahoma.ttf",
            ];
            #[cfg(not(any(target_os = "macos", windows)))]
            let candidates = [
                "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                "/usr/share/fonts/TTF/DejaVuSans.ttf",
            ];

            for path in candidates {
                let Ok(bytes) = std::fs::read(path) else {
                    continue;
                };
                let Ok(font) = Font::from_bytes(bytes.as_slice(), FontSettings::default()) else {
                    continue;
                };
                if font.lookup_glyph_index('\u{FE8E}') != 0
                    && font.lookup_glyph_index('\u{FEFC}') != 0
                {
                    return Some((font, bytes));
                }
            }
            None
        })
        .as_ref()
}

fn is_arabic_base(c: char) -> bool {
    matches!(c, '\u{0600}'..='\u{06FF}')
}

fn is_arabic_presentation(c: char) -> bool {
    matches!(c, '\u{FB50}'..='\u{FDFF}' | '\u{FE70}'..='\u{FEFF}')
}

fn is_hebrew(c: char) -> bool {
    matches!(c, '\u{0590}'..='\u{05FF}' | '\u{FB1D}'..='\u{FB4F}')
}

/// Invisible marks that only tell a text engine which way to go. Drawn directly they are boxes.
fn is_direction_mark(c: char) -> bool {
    matches!(c, '\u{061C}' | '\u{200E}' | '\u{200F}' | '\u{202A}'..='\u{202E}' | '\u{2066}'..='\u{2069}')
}

fn is_rtl_char(c: char) -> bool {
    is_arabic_base(c) || is_arabic_presentation(c) || is_hebrew(c)
}

/// Measure and paint the same positioned glyphs. A Sindhi letter can have several
/// contextual glyphs without having corresponding Unicode presentation forms.
fn layout(
    primary: &Font,
    text: &str,
    px: f32,
    mut emit: impl FnMut(&Font, u16, f32, f32),
) -> f32 {
    let mut pen = 0.0;
    let plain = |run: &str, pen: &mut f32, emit: &mut dyn FnMut(&Font, u16, f32, f32)| {
        for ch in run.chars().filter(|&c| !is_direction_mark(c)) {
            let (face, fallback) = face_for(primary, ch);
            let glyph = face.lookup_glyph_index(ch);
            emit(face, glyph, *pen, 0.0);
            let width = face.metrics_indexed(glyph, px).advance_width;
            *pen += if fallback { width.max(0.) } else { advance(width, px) };
        }
    };
    if !text.chars().any(|c| is_arabic_base(c) || is_hebrew(c)) {
        plain(text, &mut pen, &mut emit);
        return pen;
    }

    static FACE: OnceLock<Option<rustybuzz::Face<'static>>> = OnceLock::new();
    let face = FACE.get_or_init(|| rustybuzz::Face::from_slice(&arabic_font()?.1, 0));
    let bidi = unicode_bidi::BidiInfo::new(text, None);
    for para in &bidi.paragraphs {
        let (levels, runs) = bidi.visual_runs(para, para.range.clone());
        for range in runs {
            let run = &text[range.clone()];
            let Some(((font, _), face)) = arabic_font()
                .zip(face.as_ref())
                .filter(|_| levels[range.start].is_rtl())
            else {
                plain(run, &mut pen, &mut emit);
                continue;
            };
            let mut buffer = rustybuzz::UnicodeBuffer::new();
            buffer.push_str(run);
            // Keep missing symbols addressable even next to combining marks.
            buffer.set_cluster_level(rustybuzz::BufferClusterLevel::MonotoneCharacters);
            buffer.set_direction(rustybuzz::Direction::RightToLeft);
            let hebrew = run.chars().any(is_hebrew) && !run.chars().any(is_arabic_base);
            buffer.set_script(if hebrew { rustybuzz::script::HEBREW } else { rustybuzz::script::ARABIC });
            let shaped = rustybuzz::shape(face, &[], buffer);
            let scale = px / face.units_per_em() as f32;
            for (glyph, pos) in shaped.glyph_infos().iter().zip(shaped.glyph_positions()) {
                if glyph.glyph_id == 0 {
                    // Clusters are UTF-8 byte offsets. Keep the visual position
                    // chosen by the shaper and advance by the fallback's width.
                    let tail = &run[glyph.cluster as usize..];
                    if let Some(ch) = tail.chars().next() {
                        plain(&tail[..ch.len_utf8()], &mut pen, &mut emit);
                        continue;
                    }
                }
                emit(
                    font,
                    glyph.glyph_id as u16,
                    pen + pos.x_offset as f32 * scale,
                    pos.y_offset as f32 * scale,
                );
                pen += pos.x_advance as f32 * scale;
            }
        }
    }
    pen
}

fn face_for<'a>(primary: &'a Font, ch: char) -> (&'a Font, bool) {
    if primary.lookup_glyph_index(ch) != 0 {
        return (primary, false);
    }
    let semibold = inter(true).is_some_and(|b| std::ptr::eq(primary, b));
    if is_rtl_char(ch) {
        if let Some((fb, _)) = arabic_font() {
            if fb.lookup_glyph_index(ch) != 0 {
                return (fb, true);
            }
        }
        if let Some(fb) = cjk_fallback(semibold) {
            if fb.lookup_glyph_index(ch) != 0 {
                return (fb, true);
            }
        }
    } else {
        if let Some(fb) = chinese_fallback(semibold) {
            if fb.lookup_glyph_index(ch) != 0 {
                return (fb, true);
            }
        }
        if let Some(fb) = cjk_fallback(semibold) {
            if fb.lookup_glyph_index(ch) != 0 {
                return (fb, true);
            }
        }
        if let Some((fb, _)) = arabic_font() {
            if fb.lookup_glyph_index(ch) != 0 {
                return (fb, true);
            }
        }
    }
    (primary, false)
}

pub fn advance(width: f32, size: f32) -> f32 {
    (width + size * TRACKING).max(0.)
}

pub fn char_advance(primary: &Font, ch: char, px: f32) -> f32 {
    let (face, fallback) = face_for(primary, ch);
    let w = face.metrics(ch, px).advance_width;
    if fallback || is_rtl_char(ch) {
        w.max(0.)
    } else {
        advance(w, px)
    }
}

pub fn measure_text(text: &str, px: f32, font: Option<&Font>) -> f32 {
    let Some(f) = font else {
        return text.chars().count() as f32 * px * 0.55;
    };
    layout(f, text, px, |_, _, _, _| {})
}

pub fn fit(text: &str, px: f32, font: Option<&Font>, limit: f32) -> String {
    let text = text.trim();
    if measure_text(text, px, font) <= limit {
        return text.into();
    }
    let ellipsis = measure_text("…", px, font);
    let mut last_fit = 0;
    for (i, ch) in text.char_indices() {
        let next = i + ch.len_utf8();
        if measure_text(&text[..next], px, font) + ellipsis > limit {
            return format!("{}…", text[..last_fit].trim_end());
        }
        last_fit = next;
    }
    text.into()
}

pub fn draw_text(
    pixmap: &mut Pixmap,
    font: &Font,
    text: &str,
    px: f32,
    start_x: i32,
    baseline_y: i32,
    rgb: (u8, u8, u8),
) {
    let w = pixmap.width() as i32;
    let h = pixmap.height() as i32;
    let data = pixmap.data_mut();
    layout(font, text, px, |face, glyph, x, y| {
        let (metrics, bitmap) = face.rasterize_indexed(glyph, px);
        let gx0 = start_x + x.round() as i32 + metrics.xmin;
        let gy0 = baseline_y - y.round() as i32 - metrics.height as i32 - metrics.ymin;

        for row in 0..metrics.height {
            let dy = gy0 + row as i32;
            if dy < 0 || dy >= h {
                continue;
            }
            for col in 0..metrics.width {
                let dx = gx0 + col as i32;
                if dx < 0 || dx >= w {
                    continue;
                }
                let cov = bitmap[row * metrics.width + col];
                if cov == 0 {
                    continue;
                }
                let idx = ((dy * w + dx) * 4) as usize;
                let sa = cov as f32 / 255.0;
                let inv = 1.0 - sa;
                data[idx] = (rgb.0 as f32 * sa + data[idx] as f32 * inv).min(255.0) as u8;
                data[idx + 1] = (rgb.1 as f32 * sa + data[idx + 1] as f32 * inv).min(255.0) as u8;
                data[idx + 2] = (rgb.2 as f32 * sa + data[idx + 2] as f32 * inv).min(255.0) as u8;
                data[idx + 3] = (sa * 255.0 + data[idx + 3] as f32 * inv).min(255.0) as u8;
            }
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bundled_faces_and_tracked_truncation() {
        for bold in [false, true] {
            let font = inter(bold).unwrap();
            let line = fit("Résumé — detailed project notes.pdf", 14., Some(font), 110.);
            assert!(line.ends_with('…'));
            assert!(measure_text(&line, 14., Some(font)) <= 110.);
            assert_eq!(advance(10., 20.), 8.8);
        }
    }

    #[test]
    fn shapes_arabic_ligatures_and_preserves_inline_english() {
        let Some((font, _)) = arabic_font() else { return };
        let primary = inter(false).unwrap();
        let glyphs = |text| {
            let mut ids = Vec::new();
            layout(primary, text, 22., |_, id, _, _| ids.push(id));
            ids
        };
        // Some OpenType fonts use two contextual glyphs for lam-alef.
        let joined = glyphs("لا");
        assert!(!joined.is_empty() && !joined.contains(&0));
        assert_ne!(joined, [glyphs("ا"), glyphs("ل")].concat());
        let ltr = glyphs("GitHub 123");
        assert!(glyphs("افتح GitHub 123 الآن").windows(ltr.len()).any(|w| w == ltr));
        if "سنڌي ٻولي".chars().all(|ch| font.lookup_glyph_index(ch) != 0) {
            assert!(!glyphs("سنڌي ٻولي").contains(&0));
            let joined = glyphs("ٻٻٻ");
            assert_eq!(joined.len(), 3);
            assert!(!joined.contains(&0));
            // Windows' Segoe UI has distinct initial and final forms. Other
            // system faces may cover the character without both substitutions.
            #[cfg(windows)]
            assert_ne!(joined[0], joined[2]);
        }
    }

    #[test]
    fn missing_rtl_symbol_uses_primary_face_and_advance() {
        let Some((arabic, _)) = arabic_font() else { return };
        let primary = inter(false).unwrap();
        // Pick a neutral symbol so it stays inside the Arabic bidi run.
        let Some(ch) = ('\u{2190}'..='\u{2bff}').find(|&ch| {
            unicode_bidi::bidi_class(ch) == unicode_bidi::BidiClass::ON
                && primary.lookup_glyph_index(ch) != 0
                && arabic.lookup_glyph_index(ch) == 0
        }) else { return };
        let mut glyphs = Vec::new();
        let width = layout(primary, &format!("ب{ch}ت"), 22., |face, id, x, _| {
            glyphs.push((std::ptr::eq(face, primary), id, x));
        });
        assert_eq!(glyphs.len(), 3);
        assert_eq!(glyphs[0].1, arabic.lookup_glyph_index('ت'));
        assert!(glyphs[1].0);
        assert_eq!(glyphs[1].1, primary.lookup_glyph_index(ch));
        assert_eq!(glyphs[2].1, arabic.lookup_glyph_index('ب'));
        assert!((glyphs[2].2 - glyphs[1].2 - char_advance(primary, ch, 22.)).abs() < 0.01);
        assert_eq!(width, measure_text(&format!("ب{ch}ت"), 22., Some(primary)));
    }

    /// The characters of `text` from left to right, as they are painted.
    fn painted(text: &str) -> Vec<(u16, f32)> {
        let mut glyphs = Vec::new();
        layout(inter(false).unwrap(), text, 22., |_, id, x, _| glyphs.push((id, x)));
        assert!(glyphs.windows(2).all(|pair| pair[0].1 <= pair[1].1), "{text}");
        glyphs
    }

    #[cfg(any(target_os = "macos", windows))]
    #[test]
    fn orders_hebrew_right_to_left_and_keeps_english_and_numbers_intact() {
        for (text, visual) in [
            ("שלום", "םולש"),
            ("תפתח YouTube עכשיו", "וישכע YouTube חתפת"),
            ("(שלום)", "(םולש)"),
            ("Open מחשבון now", "Open ןובשחמ now"),
            ("3 הודעות", "תועדוה 3"),
            ("הנחה 50%", "50% החנה"),
        ] {
            let want: Vec<u16> = visual
                .chars()
                .filter(|c| !c.is_whitespace())
                .map(|c| face_for(inter(false).unwrap(), c).0.lookup_glyph_index(c))
                .collect();
            let painted = painted(text);
            let spaces: Vec<u16> = [inter(false).unwrap(), &arabic_font().unwrap().0]
                .iter()
                .map(|f| f.lookup_glyph_index(' '))
                .collect();
            let bracket = visual.starts_with('(');
            let got: Vec<u16> = painted.iter().map(|g| g.0).filter(|id| !spaces.contains(id)).collect();
            if bracket {
                // The brackets come from the Hebrew font inside a Hebrew run, mirrored by the shaper.
                let face = &arabic_font().unwrap().0;
                assert_eq!(got.first(), Some(&face.lookup_glyph_index('(')));
                assert_eq!(got.last(), Some(&face.lookup_glyph_index(')')));
                assert_eq!(got[1..got.len() - 1], want[1..want.len() - 1], "{text}");
            } else {
                assert_eq!(got, want, "{text}");
            }
        }
    }

    #[cfg(any(target_os = "macos", windows))]
    #[test]
    fn hebrew_points_and_direction_marks_take_no_room() {
        let font = inter(false);
        let plain = measure_text("שלום", 22., font);
        assert!((measure_text("שָׁלוֹם", 22., font) - plain).abs() < 1.0);
        assert!((measure_text("\u{200F}שלום\u{200E}", 22., font) - plain).abs() < 0.01);
        assert_eq!(measure_text("\u{200E}Open", 22., font), measure_text("Open", 22., font));
    }

    #[cfg(any(target_os = "macos", windows))]
    #[test]
    fn renders_hebrew_via_system_fallback() {
        for bold in [false, true] {
            for ch in 'א'..='ת' {
                let (face, used_fb) = face_for(inter(bold).unwrap(), ch);
                assert!(used_fb && face.lookup_glyph_index(ch) != 0, "{ch}");
            }
        }
    }

    #[cfg(any(target_os = "macos", windows))]
    #[test]
    fn renders_korean_hangul_via_system_fallback() {
        for bold in [false, true] {
            let primary = inter(bold).unwrap();
            let (face, used_fb) = face_for(primary, '한');
            assert!(used_fb, "Korean should resolve via system CJK fallback font");
            assert_ne!(face.lookup_glyph_index('한'), 0);
            let (metrics, bitmap) = face.rasterize('한', 24.0);
            assert!(metrics.width > 0 && metrics.height > 0);
            assert!(bitmap.iter().any(|&b| b > 128));
        }
        let mut pixmap = Pixmap::new(500, 60).unwrap();
        draw_text(
            &mut pixmap,
            inter(false).unwrap(),
            "계산기를 열어주세요. Open Calculator.",
            20.0,
            12,
            38,
            (240, 240, 245),
        );
        assert!(pixmap.pixels().iter().any(|p| p.alpha() > 200));
    }

    #[cfg(any(target_os = "macos", windows))]
    #[test]
    fn renders_simplified_chinese_via_system_fallback() {
        for bold in [false, true] {
            let primary = inter(bold).unwrap();
            for ch in ['中', '设', '置', '隐'] {
                let (face, used_fb) = face_for(primary, ch);
                assert!(used_fb, "Chinese '{ch}' should resolve via system fallback font");
                assert_ne!(face.lookup_glyph_index(ch), 0, "missing glyph for '{ch}'");
                let (metrics, bitmap) = face.rasterize(ch, 24.0);
                assert!(metrics.width > 0 && metrics.height > 0);
                assert!(bitmap.iter().any(|&b| b > 128));
            }
        }
        let mut pixmap = Pixmap::new(500, 60).unwrap();
        draw_text(
            &mut pixmap,
            inter(false).unwrap(),
            "打开计算器并设置。Open Calculator.",
            20.0,
            12,
            38,
            (240, 240, 245),
        );
        assert!(pixmap.pixels().iter().any(|p| p.alpha() > 200));
    }
}

/// Text for any background: a contrasting outline keeps it readable without a box behind it.
/// Position and size are in points.
#[cfg(unix)]
#[allow(clippy::too_many_arguments)]
pub(crate) fn draw_outlined(pixmap: &mut Pixmap, font: &Font, text: &str, px: f32, scale: f32, x: f32, baseline: f32, face: (u8, u8, u8), edge: (u8, u8, u8)) {
    let (x, y) = ((x * scale) as i32, (baseline * scale) as i32);
    let radius = (1.6 * scale).round() as i32;
    for dy in -radius..=radius {
        for dx in -radius..=radius {
            if (dx, dy) != (0, 0) && dx * dx + dy * dy <= radius * radius + 1 {
                draw_text(pixmap, font, text, px * scale, x + dx, y + dy, edge);
            }
        }
    }
    draw_text(pixmap, font, text, px * scale, x, y, face);
}

#[cfg(unix)]
#[test]
fn outlined_text_has_a_light_face_and_dark_edge_but_no_box() {
    let mut pixmap = Pixmap::new(200, 60).unwrap();
    draw_outlined(&mut pixmap, inter(true).unwrap(), "Save", 15., 2., 10., 20., (255, 255, 255), (14, 14, 16));
    let pixels = pixmap.pixels();
    assert!(pixels.iter().any(|p| p.alpha() == 255 && p.red() > 240));
    assert!(pixels.iter().any(|p| p.alpha() == 255 && p.red() < 30));
    let clear = pixels.iter().filter(|p| p.alpha() == 0).count();
    assert!(clear * 2 > pixels.len(), "only the letters should be drawn");
}

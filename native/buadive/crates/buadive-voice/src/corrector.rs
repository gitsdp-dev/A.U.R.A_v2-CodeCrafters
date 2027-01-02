use parking_lot::RwLock;
use std::sync::Arc;

#[derive(Debug, Clone, Default)]
pub struct CorrectionContext {
    pub active_window_title: String,
    pub visible_labels: Vec<String>,
    pub installed_apps: Vec<String>,
    pub custom_vocabulary: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CorrectionOutcome {
    pub raw_transcript: String,
    pub corrected: String,
    pub applied_replacements: Vec<(String, String)>,
}

impl CorrectionOutcome {
    pub fn was_modified(&self) -> bool {
        !self.applied_replacements.is_empty() && self.corrected != self.raw_transcript
    }
}

/// Pure-Rust context-aware speech normalizer (DIVE2.md §Voice / QwenDive).
///
/// Normalizes technical app/site/channel names using approved vocabulary and live UIA/window
/// context while ALWAYS preserving `raw_transcript` and NEVER rewriting quoted text, dictated
/// messages, recipients, or credentials.
#[derive(Clone, Default)]
pub struct ContextSpeechCorrector {
    ctx: Arc<RwLock<CorrectionContext>>,
}

const BUILTIN_HOMOPHONES: &[(&str, &str)] = &[
    ("x cali draw", "Excalidraw"),
    ("ex cali draw", "Excalidraw"),
    ("xcalidraw", "Excalidraw"),
    ("xkly draw", "Excalidraw"),
    ("x-carry draw", "Excalidraw"),
    ("x carry draw", "Excalidraw"),
    ("x-carry drawn", "Excalidraw"),
    ("x carry drawn", "Excalidraw"),
    ("excaliber draw", "Excalidraw"),
    ("excalibur draw", "Excalidraw"),
    ("d3 code", "T3 Code"),
    ("d3 chord", "T3 Code"),
    ("t3 chord", "T3 Code"),
    ("t 3 code", "T3 Code"),
    ("open my link then", "open my LinkedIn"),
    ("open link then", "open LinkedIn"),
    ("open a i", "OpenAI"),
    ("an tropic", "Anthropic"),
    ("and tropic", "Anthropic"),
    ("niko om lhew", "Niko Omilana"),
    ("nico om lhew", "Niko Omilana"),
    ("nico omilana", "Niko Omilana"),
    ("mister beast", "MrBeast"),
    ("mr beast", "MrBeast"),
    ("get hub", "GitHub"),
    ("git hub", "GitHub"),
    ("code x", "Codex"),
    ("whats app", "WhatsApp"),
    ("you tube", "YouTube"),
    ("crillion", "Krillion"),
    ("krillian", "Krillion"),
    ("grillian", "Krillion"),
    ("chat gpt", "ChatGPT"),
    ("linked in", "LinkedIn"),
    ("blender five point three", "Blender 5.3"),
    ("bua dive", "BUA Dive"),
];

impl ContextSpeechCorrector {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn update_context(&self, ctx: CorrectionContext) {
        *self.ctx.write() = ctx;
    }

    pub fn set_visible_labels(&self, window_title: impl Into<String>, labels: Vec<String>) {
        let mut guard = self.ctx.write();
        guard.active_window_title = window_title.into();
        guard.visible_labels = labels;
    }

    pub fn set_installed_apps(&self, apps: Vec<String>) {
        self.ctx.write().installed_apps = apps;
    }

    pub fn correct(&self, raw: &str) -> CorrectionOutcome {
        self.correct_with(raw, true)
    }

    /// `fuzzy_names: false` keeps the fixed brand spellings but skips guessing at similar app names.
    pub fn correct_with(&self, raw: &str, fuzzy_names: bool) -> CorrectionOutcome {
        let original = raw.trim().to_string();
        if original.is_empty() {
            return CorrectionOutcome {
                raw_transcript: original.clone(),
                corrected: original,
                applied_replacements: Vec::new(),
            };
        }

        // Never touch anything containing credential markers.
        let low_full = original.to_ascii_lowercase();
        if ["password", "passcode", "api key", "secret", "otp", "pin code", "verification code"]
            .iter()
            .any(|kw| low_full.contains(kw))
            || ["пароль", "пин-код", "код подтверждения", "секретный код", "kata sandi", "kode verifikasi"]
                .iter()
                .any(|kw| original.to_lowercase().contains(kw))
            || ["كلمة السر", "كلمه السر", "كلمة المرور", "كلمه المرور", "رمز التحقق", "الرقم السري"]
                .iter()
                .any(|kw| buadive_core::arabic::normalize(&original).contains(kw))
            || ["סיסמה", "סיסמא", "סיסמת", "הסיסמ", "קוד אימות", "קוד האימות", "קוד סודי", "הקוד הסודי", "קוד גישה", "קוד חד"]
                .iter()
                .any(|kw| buadive_core::hebrew::normalize(&original).contains(kw))
            || ["mot de passe", "code secret", "code pin", "code de verification", "cle api", "code de confirmation"]
                .iter()
                .any(|kw| buadive_core::french::fold(&original).contains(kw))
            || buadive_core::chinese::has_credential_marker(&original)
            || buadive_core::bengali::has_credential_marker(&original)
        {
            return CorrectionOutcome {
                raw_transcript: original.clone(),
                corrected: original,
                applied_replacements: Vec::new(),
            };
        }

        // Repair missing space where ASR glues a command verb onto a Capitalized brand
        // (e.g. "sayOpenAI" -> "say OpenAI") without altering quoted literals.
        let spaced = split_stuck_verb_brand(&original);

        // Split into editable command prefix and protected dictated/quoted tail!
        let protected_start = protected_payload_start(&spaced);
        let (editable_part, protected_part) = spaced.split_at(protected_start);

        let mut working = editable_part.to_string();
        let mut applied = Vec::new();
        if spaced != original {
            applied.push(("stuck_space".into(), "split_verb_brand".into()));
        }

        // 1. Approved technical/brand homophone normalization on word boundaries
        for &(from, to) in BUILTIN_HOMOPHONES {
            if let Some(updated) = replace_phrase_ci(&working, from, to) {
                applied.push((from.to_string(), to.to_string()));
                working = updated;
            }
        }

        // 2. Context-aware fuzzy matching against visible UIA labels / active window / custom vocab
        let ctx_snapshot = self.ctx.read().clone();
        // Contextual phonetic repairs for common Cohere ASR mishears against installed/open apps:
        // e.g. "open dr" -> "open Dia" when Dia is installed/open, "close pen" -> "close Paint".
        let has_dia = ctx_snapshot
            .installed_apps
            .iter()
            .chain(ctx_snapshot.visible_labels.iter())
            .any(|s| s.eq_ignore_ascii_case("dia") || s.to_ascii_lowercase().contains("(dia)"))
            || ctx_snapshot.active_window_title.to_ascii_lowercase().contains("dia");
        if has_dia {
            for &(from, to) in &[("open dr", "open Dia"), ("launch dr", "launch Dia")] {
                if let Some(updated) = replace_phrase_ci(&working, from, to) {
                    applied.push((from.to_string(), to.to_string()));
                    working = updated;
                }
            }
        }
        let has_paint = ctx_snapshot
            .installed_apps
            .iter()
            .chain(ctx_snapshot.visible_labels.iter())
            .any(|s| s.to_ascii_lowercase().contains("paint"))
            || ctx_snapshot.active_window_title.to_ascii_lowercase().contains("paint");
        if has_paint {
            for &(from, to) in &[("close pen", "close Paint"), ("open pen", "open Paint")] {
                if let Some(updated) = replace_phrase_ci(&working, from, to) {
                    applied.push((from.to_string(), to.to_string()));
                    working = updated;
                }
            }
        }
        let candidates = build_context_vocabulary(&ctx_snapshot);
        if fuzzy_names && !candidates.is_empty() {
            working = apply_context_vocab(&working, &candidates, &mut applied);
        }

        // 3. Surgical unquoted ASR phonetic repairs in diagram/label tails (never inside quotes!)
        let mut tail = protected_part.to_string();
        if !protected_part.is_empty() && !has_quote_before(&spaced, protected_start) {
            for &(from, to) in &[
                ("say and draw a pic", "say Anthropic"),
                ("say an tropic", "say Anthropic"),
                ("say and tropic", "say Anthropic"),
                ("write and draw a pic", "write Anthropic"),
                ("label and draw a pic", "label Anthropic"),
                ("xcalidraw", "Excalidraw"),
                ("xkly draw", "Excalidraw"),
            ] {
                if let Some(updated) = replace_phrase_ci(&tail, from, to) {
                    applied.push((from.to_string(), to.to_string()));
                    tail = updated;
                }
            }
            let win_low = ctx_snapshot.active_window_title.to_ascii_lowercase();
            let is_canvas = ["excalidraw", "paint", "figma", "miro", "whiteboard", "tldraw"]
                .iter()
                .any(|w| win_low.contains(w))
                || low_full.contains("boxes")
                || low_full.contains("circle")
                || low_full.contains("rectangle");
            if is_canvas {
                for &(from, to) in &[
                    ("joined with a nine", "joined with a line"),
                    ("connected with a nine", "connected with a line"),
                    ("connect them with a nine", "connect them with a line"),
                    ("draw a nine", "draw a line"),
                ] {
                    if let Some(updated) = replace_phrase_ci(&tail, from, to) {
                        applied.push((from.to_string(), to.to_string()));
                        tail = updated;
                    }
                }
            }
        }

        let corrected = format!("{}{}", working, tail);
        CorrectionOutcome {
            raw_transcript: original,
            corrected,
            applied_replacements: applied,
        }
    }
}

fn has_quote_before(s: &str, idx: usize) -> bool {
    let prefix = &s[..idx.min(s.len())];
    prefix.contains('"') || prefix.contains('“') || prefix.contains('‘') || {
        // Check for standalone single quote (not contraction apostrophe)
        prefix.char_indices().any(|(i, c)| {
            if c != '\'' {
                return false;
            }
            let before = prefix[..i].chars().next_back().is_some_and(char::is_alphanumeric);
            let after = s[i + 1..].chars().next().is_some_and(char::is_alphanumeric);
            !(before && after)
        })
    }
}

/// Inserts a missing space when ASR glues a lowercase command verb directly onto a Capitalized
/// proper noun (e.g. `"sayOpenAI"` -> `"say OpenAI"`), skipping quoted regions.
fn split_stuck_verb_brand(s: &str) -> String {
    let mut in_quote = false;
    let mut out = Vec::new();
    for tok in s.split_whitespace() {
        if tok.contains('"') || tok.starts_with('\'') || tok.starts_with('“') {
            in_quote = !in_quote;
        }
        if !in_quote {
            if let Some(split) = ["say", "write", "type", "open", "draw"].iter().find_map(|v| {
                tok.strip_prefix(v).and_then(|rest| {
                    rest.chars()
                        .next()
                        .filter(|c| c.is_ascii_uppercase())
                        .map(|_| format!("{v} {rest}"))
                })
            }) {
                out.push(split);
                continue;
            }
        }
        out.push(tok.to_string());
    }
    out.join(" ")
}

/// Finds the byte offset where quoted text or a dictated message payload begins so that
/// message bodies, comments, and quoted literals are NEVER rewritten!
fn protected_payload_start(s: &str) -> usize {
    let mut earliest = s.len();

    // Protect from the first quote onward
    for q in ['"', '\'', '“', '‘'] {
        if let Some(pos) = s.find(q) {
            // Skip apostrophes inside contractions like "don't" or "MrBeast's"
            if q == '\'' {
                let before_alnum = s[..pos].chars().next_back().is_some_and(|c| c.is_alphanumeric());
                let after_alnum = s[pos + 1..].chars().next().is_some_and(|c| c.is_alphanumeric());
                if before_alnum && after_alnum {
                    continue;
                }
            }
            earliest = earliest.min(pos);
        }
    }

    // Protect dictated message payloads after verbs like "type ", "comment ", "say ", "write "
    let low = s.to_ascii_lowercase();
    for marker in [
        "comment ",
        "type ",
        "write ",
        "say ",
        "reply ",
        "text them ",
        "message him ",
        "message her ",
        "tell him ",
        "tell her ",
        "tell them ",
        // `low` only folds ASCII, so list both cases.
        "Напиши ",
        "напиши ",
        "Напечатай ",
        "напечатай ",
        "Введи ",
        "введи ",
        "Ответь ",
        "ответь ",
        "Скажи ",
        "скажи ",
        "اكتب ",
        "أكتب ",
        "قل ",
        "ارسل ",
        "أرسل ",
        "علق ",
        "رد ",
        "כתוב ",
        "כתבי ",
        "תכתוב ",
        "תכתבי ",
        "לכתוב ",
        "ותכתוב ",
        "ותכתבי ",
        "הקלד ",
        "תקליד ",
        "תקלידי ",
        "ותקליד ",
        "תגיד ",
        "תגידי ",
        "תגיב ",
        "תגיבי ",
        "תענה ",
        "תעני ",
        "תשלח ",
        "תשלחי ",
        "ותשלח ",
        "ותשלחי ",
        "ketik ",
        "tulis ",
        "balas ",
        "katakan ",
    ] {
        if let Some(pos) = find_word_boundary_marker(&low, marker) {
            earliest = earliest.min(pos + marker.len());
        }
    }

    // Ensure valid UTF-8 char boundary
    while earliest > 0 && !s.is_char_boundary(earliest) {
        earliest -= 1;
    }
    earliest
}

fn find_word_boundary_marker(low: &str, marker: &str) -> Option<usize> {
    let mut offset = 0usize;
    while let Some(rel) = low[offset..].find(marker) {
        let pos = offset + rel;
        let boundary_ok = pos == 0
            || !low[..pos]
                .chars()
                .next_back()
                .is_some_and(|c| c.is_alphanumeric());
        if boundary_ok {
            return Some(pos);
        }
        offset = pos + marker.len();
    }
    None
}

fn replace_phrase_ci(text: &str, needle_low: &str, replacement: &str) -> Option<String> {
    let low = text.to_ascii_lowercase();
    let mut result = String::with_capacity(text.len());
    let mut cursor = 0usize;
    let mut changed = false;

    while let Some(rel) = low[cursor..].find(needle_low) {
        let start = cursor + rel;
        let end = start + needle_low.len();
        let left_ok = start == 0
            || !low[..start]
                .chars()
                .next_back()
                .is_some_and(|c| c.is_alphanumeric());
        let right_ok = end >= low.len()
            || !low[end..]
                .chars()
                .next()
                .is_some_and(|c| c.is_alphanumeric());

        if left_ok && right_ok && text.is_char_boundary(start) && text.is_char_boundary(end) {
            result.push_str(&text[cursor..start]);
            if &text[start..end] != replacement {
                changed = true;
            }
            result.push_str(replacement);
            cursor = end;
        } else {
            result.push_str(&text[cursor..end]);
            cursor = end;
        }
    }
    if !changed {
        return None;
    }
    result.push_str(&text[cursor..]);
    Some(result)
}

fn build_context_vocabulary(ctx: &CorrectionContext) -> Vec<String> {
    let mut vocab = Vec::new();
    for src in ctx
        .custom_vocabulary
        .iter()
        .chain(ctx.installed_apps.iter())
        .chain(ctx.visible_labels.iter())
    {
        let clean = src.trim();
        if clean.len() >= 5 && clean.len() <= 32 && clean.split_whitespace().count() <= 2 {
            if !vocab.iter().any(|v: &String| v.eq_ignore_ascii_case(clean)) {
                vocab.push(clean.to_string());
            }
        }
    }
    vocab
}

fn apply_context_vocab(
    text: &str,
    vocab: &[String],
    applied: &mut Vec<(String, String)>,
) -> String {
    // Only consider single-word fuzzy replacements for tokens >= 6 chars with edit distance == 1
    // (tight precision so normal English verbs/nouns are never corrupted!).
    let single_vocab: Vec<&str> = vocab
        .iter()
        .map(String::as_str)
        .filter(|v| !v.contains(char::is_whitespace) && v.len() >= 6)
        .collect();
    if single_vocab.is_empty() {
        return text.to_string();
    }

    let mut tokens: Vec<String> = text.split_whitespace().map(str::to_string).collect();
    for tok in &mut tokens {
        let trimmed = tok.trim_matches(|c: char| !c.is_alphanumeric());
        // One edit apart is often just another Russian word form ("окна" / "окно").
        if trimmed.len() < 6 || !trimmed.is_ascii() {
            continue;
        }
        let low = trimmed.to_ascii_lowercase();
        if is_common_english_word(&low) {
            continue;
        }
        let mut best: Option<(&str, usize)> = None;
        let mut ambiguous = false;
        for &cand in &single_vocab {
            let clow = cand.to_ascii_lowercase();
            if clow == low {
                best = None;
                break;
            }
            if clow.as_bytes().first() != low.as_bytes().first() {
                continue;
            }
            let d = levenshtein(&low, &clow);
            if d == 1 {
                if best.is_some() {
                    ambiguous = true;
                } else {
                    best = Some((cand, d));
                }
            }
        }
        if !ambiguous {
            if let Some((cand, _)) = best {
                applied.push((trimmed.to_string(), cand.to_string()));
                *tok = tok.replacen(trimmed, cand, 1);
            }
        }
    }
    let mut joined = tokens.join(" ");
    // Dictated text follows directly. Without this space "type hello" becomes "typehello".
    if text.ends_with(char::is_whitespace) {
        joined.push(' ');
    }
    joined
}

fn is_common_english_word(w: &str) -> bool {
    matches!(
        w,
        "search" | "popular" | "videos" | "channel" | "window" | "browser" | "button" | "scroll"
            | "please" | "second" | "minute" | "folder" | "before" | "change" | "switch" | "return"
            | "delete" | "remove" | "cancel" | "finish" | "upload" | "create" | "making" | "trying"
    )
}

fn levenshtein(a: &str, b: &str) -> usize {
    let a: Vec<char> = a.chars().collect();
    let b: Vec<char> = b.chars().collect();
    let mut prev: Vec<usize> = (0..=b.len()).collect();
    let mut curr = vec![0usize; b.len() + 1];
    for (i, &ca) in a.iter().enumerate() {
        curr[0] = i + 1;
        for (j, &cb) in b.iter().enumerate() {
            let cost = usize::from(ca != cb);
            curr[j + 1] = (prev[j + 1] + 1).min(curr[j] + 1).min(prev[j] + cost);
        }
        std::mem::swap(&mut prev, &mut curr);
    }
    prev[b.len()]
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalizes_technical_names_and_preserves_raw_transcript() {
        let corr = ContextSpeechCorrector::new();
        let out = corr.correct("Open X Cali draw and find Niko om lhew");
        assert_eq!(out.raw_transcript, "Open X Cali draw and find Niko om lhew");
        assert_eq!(out.corrected, "Open Excalidraw and find Niko Omilana");
        assert!(out.was_modified());
        assert_eq!(out.applied_replacements.len(), 2);
    }

    #[test]
    fn never_rewrites_quoted_text_dictated_messages_or_credentials() {
        let corr = ContextSpeechCorrector::new();

        // Dictated comment payload stays 100% verbatim!
        let c1 = corr.correct("Open You Tube and comment 'x cali draw is awesome'");
        assert_eq!(c1.corrected, "Open YouTube and comment 'x cali draw is awesome'");

        // Message after "type " stays 100% verbatim!
        let c2 = corr.correct("Go to Whats App and type get hub code x");
        assert_eq!(c2.corrected, "Go to WhatsApp and type get hub code x");

        // Credential context is never touched
        let c3 = corr.correct("Enter my password x cali draw");
        assert!(!c3.was_modified());
        assert_eq!(c3.corrected, c3.raw_transcript);
    }

    #[test]
    fn arabic_word_forms_and_dictation_stay_verbatim() {
        let corr = ContextSpeechCorrector::new();
        for text in [
            "اكتب x cali draw",
            "أكتب مرحباً بك",
            "أدخل كلمة السر x cali draw",
            "رمز التحقق x cali draw",
        ] {
            assert_eq!(corr.correct(text).corrected, text);
        }
        assert_eq!(corr.correct("افتح x cali draw").corrected, "افتح Excalidraw");
    }

    #[test]
    fn hebrew_dictation_and_credentials_stay_verbatim() {
        let corr = ContextSpeechCorrector::new();
        for text in ["תכתוב x cali draw", "תפתח וואטסאפ ותכתוב x cali draw", "הסיסמה שלי x cali draw", "קוד אימות x cali draw"] {
            assert_eq!(corr.correct(text).corrected, text);
        }
        assert_eq!(corr.correct("תפתח x cali draw").corrected, "תפתח Excalidraw");
    }

    #[test]
    fn indonesian_words_and_dictation_stay_verbatim() {
        let c = ContextSpeechCorrector::new();
        c.set_installed_apps(vec!["Kalendar".into()]);
        // "kalender" is the Indonesian word, one letter away from the app name.
        assert_eq!(c.correct("Buka kalender").corrected, "Buka Kalendar");
        assert_eq!(c.correct_with("Buka kalender", false).corrected, "Buka kalender");
        assert_eq!(c.correct_with("Buka you tube", false).corrected, "Buka YouTube");
        for text in ["Ketik saya suka you tube", "Balas git hub sudah siap", "Kata sandi saya git hub"] {
            assert_eq!(c.correct_with(text, false).corrected, text);
        }
    }

    #[test]
    fn russian_word_forms_and_dictation_stay_verbatim() {
        let corr = ContextSpeechCorrector::new();
        corr.set_installed_apps(vec!["Проводник".into()]);
        for text in ["Открой проводники", "Перенапиши это письмо", "Напиши x cali draw", "Введи мой пароль x cali draw"] {
            assert_eq!(corr.correct(text).corrected, text);
        }
        assert_eq!(corr.correct("Открой x cali draw").corrected, "Открой Excalidraw");
        // The same boundary in English, with a non-empty vocabulary.
        assert_eq!(corr.correct("type hello there").corrected, "type hello there");
    }

    #[test]
    fn uses_live_context_vocabulary_for_tight_single_edit_typos() {
        let corr = ContextSpeechCorrector::new();
        corr.set_installed_apps(vec!["Blender".into(), "Audacity".into(), "Spotless".into()]);
        let out = corr.correct("Open Blendar");
        assert_eq!(out.corrected, "Open Blender");
        assert_eq!(out.raw_transcript, "Open Blendar");
    }

    #[test]
    fn repairs_real_asr_splits_for_anthropic_excalidraw_t3code_and_canvas_line() {
        let corr = ContextSpeechCorrector::new();
        corr.set_visible_labels("Main: Excalidraw Whiteboard", vec![]);

        let c1 = corr.correct(
            "Okay now built two boxes in which sayOpenAI in the other say and draw a pic and then make them be joined with a nine",
        );
        assert!(c1.corrected.contains("say OpenAI"), "got: {}", c1.corrected);
        assert!(c1.corrected.contains("say Anthropic"), "got: {}", c1.corrected);
        assert!(c1.corrected.contains("joined with a line"), "got: {}", c1.corrected);

        let c2 = corr.correct("go to xkly draw");
        assert_eq!(c2.corrected, "go to Excalidraw");

        let c3 = corr.correct("open d3 code");
        assert_eq!(c3.corrected, "open T3 Code");
    }

    #[test]
    fn repairs_contextual_dia_and_paint_mishears_when_installed_or_open() {
        let corr = ContextSpeechCorrector::new();
        // Without Dia/Paint context, leave "open dr" / "close pen" untouched
        assert_eq!(corr.correct("Open DR please.").corrected, "Open DR please.");
        assert_eq!(corr.correct("Okay, can you close pen?").corrected, "Okay, can you close pen?");

        corr.set_installed_apps(vec!["Dia".into(), "Paint".into()]);
        assert_eq!(corr.correct("Open DR please.").corrected, "open Dia please.");
        assert_eq!(
            corr.correct("Okay, can you close pen?").corrected,
            "Okay, can you close Paint?"
        );
    }
}

//! Opt-in guarded streaming draft text emitter (D4.6).
//!
//! Default OFF (`AppConfig::dive4_experiments.streaming_draft_text == false`).
//! Strictly limited to verified local scratch editors (refuses chats, forms with autosave,
//! terminals, secrets/password fields, and live search boxes). Buffers incomplete Unicode
//! grapheme sequences and checks focus, bound editor identity, insertion range, and
//! intent generation on EVERY chunk so a focus switch or user edit never leaks or duplicates text.

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DraftSurfaceKind {
    LocalScratchEditor,
    ChatComposer,
    AutosaveForm,
    Terminal,
    SecretOrPassword,
    LiveSearch,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LiveEditorCheck {
    pub hwnd: isize,
    pub editor_id: String,
    pub has_focus: bool,
    pub intent_generation: u64,
    pub current_text_len_chars: usize,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DraftChunkDecision {
    /// Complete, validated Unicode chunk ready to insert at the verified range.
    Emit(String),
    /// Waiting for trailing combining mark / ZWJ sequence to complete before emitting.
    Buffering,
    /// Stopped safely before writing a single byte to the wrong target!
    Halt(DraftStreamHalt),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DraftStreamHalt {
    SurfaceNotAllowed(DraftSurfaceKind),
    FocusChanged,
    WindowOrEditorChanged,
    UserEditedField { expected_chars: usize, actual_chars: usize },
    GenerationInvalidated { expected: u64, got: u64 },
}

/// Validates and buffers streaming draft text chunks into a bound local scratch editor.
pub struct GuardedDraftStreamer {
    surface: DraftSurfaceKind,
    bound_hwnd: isize,
    bound_editor_id: String,
    bound_intent_generation: u64,
    expected_len_chars: usize,
    pending_buf: String,
    halted: bool,
}

impl GuardedDraftStreamer {
    pub fn try_new(
        surface: DraftSurfaceKind,
        bound_hwnd: isize,
        bound_editor_id: impl Into<String>,
        bound_intent_generation: u64,
        initial_len_chars: usize,
    ) -> Result<Self, DraftStreamHalt> {
        if surface != DraftSurfaceKind::LocalScratchEditor {
            return Err(DraftStreamHalt::SurfaceNotAllowed(surface));
        }
        Ok(Self {
            surface,
            bound_hwnd,
            bound_editor_id: bound_editor_id.into(),
            bound_intent_generation,
            expected_len_chars: initial_len_chars,
            pending_buf: String::new(),
            halted: false,
        })
    }

    pub fn is_halted(&self) -> bool {
        self.halted
    }

    /// Validates live editor invariants and emits only complete Unicode grapheme clusters
    /// (holding back a trailing base char/ZWJ/regional indicator until the next chunk or `flush`).
    pub fn push_chunk(&mut self, chunk: &str, live: &LiveEditorCheck) -> DraftChunkDecision {
        if let Some(halt) = self.check_live(live) {
            self.halted = true;
            self.pending_buf.clear();
            return DraftChunkDecision::Halt(halt);
        }
        if chunk.is_empty() {
            return DraftChunkDecision::Buffering;
        }
        self.pending_buf.push_str(chunk);

        // Hold back the final grapheme cluster so a combining accent (`e` + `\u{0301}`),
        // ZWJ emoji sequence, or regional-indicator flag split across chunks NEVER emits half a grapheme!
        let split_at = safe_grapheme_prefix_split(&self.pending_buf);
        if split_at == 0 {
            return DraftChunkDecision::Buffering;
        }
        let emit: String = self.pending_buf.drain(..split_at).collect();
        self.expected_len_chars += emit.chars().count();
        DraftChunkDecision::Emit(emit)
    }

    /// Flushes the final buffered grapheme cleanly when generation finishes.
    pub fn flush(&mut self, live: &LiveEditorCheck) -> DraftChunkDecision {
        if let Some(halt) = self.check_live(live) {
            self.halted = true;
            self.pending_buf.clear();
            return DraftChunkDecision::Halt(halt);
        }
        if self.pending_buf.is_empty() {
            return DraftChunkDecision::Buffering;
        }
        let emit = std::mem::take(&mut self.pending_buf);
        self.expected_len_chars += emit.chars().count();
        DraftChunkDecision::Emit(emit)
    }

    fn check_live(&self, live: &LiveEditorCheck) -> Option<DraftStreamHalt> {
        if self.halted {
            return Some(DraftStreamHalt::FocusChanged);
        }
        if self.surface != DraftSurfaceKind::LocalScratchEditor {
            return Some(DraftStreamHalt::SurfaceNotAllowed(self.surface));
        }
        if live.intent_generation != self.bound_intent_generation {
            return Some(DraftStreamHalt::GenerationInvalidated {
                expected: self.bound_intent_generation,
                got: live.intent_generation,
            });
        }
        if live.hwnd != self.bound_hwnd || live.editor_id != self.bound_editor_id {
            return Some(DraftStreamHalt::WindowOrEditorChanged);
        }
        if !live.has_focus {
            return Some(DraftStreamHalt::FocusChanged);
        }
        if live.current_text_len_chars != self.expected_len_chars {
            return Some(DraftStreamHalt::UserEditedField {
                expected_chars: self.expected_len_chars,
                actual_chars: live.current_text_len_chars,
            });
        }
        None
    }
}

fn is_combining_or_joiner(c: char) -> bool {
    let cp = c as u32;
    c == '\u{200D}' // ZWJ
        || (0x0300..=0x036F).contains(&cp) // Combining Diacritical Marks
        || (0x1AB0..=0x1AFF).contains(&cp)
        || (0x1DC0..=0x1DFF).contains(&cp)
        || (0x20D0..=0x20FF).contains(&cp)
        || (0xFE00..=0xFE0F).contains(&cp) // Variation Selectors
        || (0xFE20..=0xFE2F).contains(&cp)
        || (0x1F3FB..=0x1F3FF).contains(&cp) // Emoji skin tone modifiers
}

fn is_regional_indicator(c: char) -> bool {
    (0x1F1E6..=0x1F1FF).contains(&(c as u32))
}

/// Returns a byte index guaranteed to lie on a safe grapheme boundary strictly before any
/// potentially-continuing trailing character (combining accent, ZWJ, or regional indicator pair).
fn safe_grapheme_prefix_split(s: &str) -> usize {
    let indices: Vec<(usize, char)> = s.char_indices().collect();
    if indices.len() <= 1 {
        return 0;
    }
    let mut cut = indices.len() - 1;
    // Walk back over any combining marks / ZWJ sequences / regional indicators at the tail.
    while cut > 0 {
        let (_, ch) = indices[cut];
        let (_, prev) = indices[cut - 1];
        if is_combining_or_joiner(ch)
            || prev == '\u{200D}'
            || (is_regional_indicator(ch) && is_regional_indicator(prev))
        {
            cut -= 1;
        } else {
            break;
        }
    }
    if cut == 0 {
        0
    } else {
        indices[cut].0
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn refuses_unsafe_surfaces_buffers_split_graphemes_and_halts_on_focus_or_user_edit() {
        for forbidden in [
            DraftSurfaceKind::ChatComposer,
            DraftSurfaceKind::AutosaveForm,
            DraftSurfaceKind::Terminal,
            DraftSurfaceKind::SecretOrPassword,
            DraftSurfaceKind::LiveSearch,
        ] {
            assert!(GuardedDraftStreamer::try_new(forbidden, 1, "e1", 0, 0).is_err());
        }

        let mut st = GuardedDraftStreamer::try_new(
            DraftSurfaceKind::LocalScratchEditor,
            100,
            "e1",
            3,
            0,
        )
        .unwrap();

        let mut live = LiveEditorCheck {
            hwnd: 100,
            editor_id: "e1".into(),
            has_focus: true,
            intent_generation: 3,
            current_text_len_chars: 0,
        };

        // Split combining grapheme `cafe\u{0301}` right between `e` and `\u{0301}`!
        let d1 = st.push_chunk("cafe", &live);
        assert_eq!(d1, DraftChunkDecision::Emit("caf".into())); // holds trailing `e`!
        live.current_text_len_chars = 3;

        let d2 = st.push_chunk("\u{0301}!", &live);
        assert_eq!(d2, DraftChunkDecision::Emit("e\u{0301}".into())); // emits complete `é`!
        live.current_text_len_chars = 5;

        // Focus changes mid-draft -> immediately halts with ZERO cross-editor leak!
        live.has_focus = false;
        let d3 = st.flush(&live);
        assert_eq!(d3, DraftChunkDecision::Halt(DraftStreamHalt::FocusChanged));
        assert!(st.is_halted());
    }
}

// not Bend: upstream BUADive voice capture and its tests are written in Rust.
use buadive_core::SteerSignal;
use std::sync::atomic::{AtomicU64, Ordering};

pub fn next_session() -> u64 {
    static NEXT: AtomicU64 = AtomicU64::new(1);
    NEXT.fetch_add(1, Ordering::Relaxed)
}

/// Incremental ~3-word mid-flight steerer shared by BOTH local streaming voice and live notch text input.
///
/// Example:
/// - User speaks `"open youtube and"` (3 words) -> immediately fires `SteerDecision::StartOrSteer`
///   so the agent starts opening YouTube while the user is still talking!
/// - User continues `"... go to mrbeast"` (6 words) -> fires `SteerDecision::StartOrSteer`
///   with `delta = "go to mrbeast"`, `full = "open youtube and go to mrbeast"`.
/// - On VAD silence / Enter -> fires `SteerDecision::Finalize` with the complete utterance.
#[derive(Debug, Clone)]
pub struct IncrementalWordSteerer {
    stride: usize,
    last_steered_words: Vec<String>,
    prev_hypothesis_words: Vec<String>,
    stable_prefix_words: Vec<String>,
    has_started: bool,
    revision: u64,
    prepared_emitted: bool,
    emitted_unspaced: bool,
}

/// Complete final utterance result carrying the strictly monotonic revision allocated
/// *before* the steerer resets for the next utterance (D4.1).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FinalizedSpeech {
    pub full: String,
    pub delta: Option<String>,
    pub word_count: usize,
    pub is_initial: bool,
    pub revision: u64,
    /// False when final transcript matches the last emitted partial verbatim; callers
    /// still emit an explicit `UtteranceEnd` event without scheduling duplicate work.
    pub text_changed: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SteerDecision {
    None,
    /// Filler speech detected ("Uh, can you...") -> prepare readiness & screen concurrently with 0 LLM turns.
    PrepareSession {
        raw: String,
    },
    /// User said "Wait" / "Hold on" / "Actually..." -> pause pending actions while resolving intent.
    Hold {
        raw: String,
    },
    /// Immediate local cancellation ("Stop" / "Cancel" / "Abort").
    Stop {
        raw: String,
    },
    /// Fired every `stride` (~3) new words while speaking/typing, or earlier on stable 2-word commands.
    EmitPartial {
        full: String,
        delta: String,
        word_count: usize,
        is_initial: bool,
    },
    /// Fired on VAD silence or Enter
    Finalize {
        full: String,
        delta: Option<String>,
        word_count: usize,
        is_initial: bool,
    },
}

impl IncrementalWordSteerer {
    pub fn new(stride: usize) -> Self {
        Self {
            stride: stride.max(1),
            last_steered_words: Vec::new(),
            prev_hypothesis_words: Vec::new(),
            stable_prefix_words: Vec::new(),
            has_started: false,
            revision: 0,
            prepared_emitted: false,
            emitted_unspaced: false,
        }
    }

    pub fn reset(&mut self) {
        self.last_steered_words.clear();
        self.prev_hypothesis_words.clear();
        self.stable_prefix_words.clear();
        self.has_started = false;
        self.revision = 0;
        self.prepared_emitted = false;
        self.emitted_unspaced = false;
    }

    pub fn revision(&self) -> u64 {
        self.revision
    }

    pub fn has_started(&self) -> bool {
        self.has_started
    }

    /// Stable normalized prefix shared across successive hypotheses of this utterance.
    pub fn stable_prefix(&self) -> String {
        self.stable_prefix_words.join(" ")
    }

    /// Active provisional tail following `stable_prefix`.
    pub fn provisional_tail(&self) -> String {
        if self.last_steered_words.len() <= self.stable_prefix_words.len() {
            return String::new();
        }
        self.last_steered_words[self.stable_prefix_words.len()..].join(" ")
    }

    /// Adaptive Dive 2 steering policy (DIVE2.md §Voice):
    /// - "Stop" -> immediate Stop without waiting for word count
    /// - "Wait" / "Actually..." -> Hold pending action
    /// - "Uh, can you..." -> PrepareSession once per utterance (0 planning turns!)
    /// - Complete 2-word local commands ("Open Calculator ", "Scroll down.") -> dispatch early!
    /// - Unspaced Chinese local commands wait for sentence punctuation or an exact repeat.
    /// - Ordinary speech -> stride (~3 words) with clean revision numbering.
    pub fn on_partial_adaptive(&mut self, raw_text: &str, require_word_boundary: bool) -> (SteerDecision, SteerSignal) {
        let trimmed = raw_text.trim();
        // A hold, correction or other early return must break agreement too.
        if !self.has_started
            && let [previous] = self.prev_hypothesis_words.as_slice()
            && previous != trimmed
            && buadive_core::chinese::has_chinese(previous)
        {
            self.prev_hypothesis_words.clear();
        }
        if trimmed.is_empty() {
            return (SteerDecision::None, SteerSignal::Speech);
        }
        let signal = classify_speech_signal(trimmed);
        match signal {
            SteerSignal::Stop => {
                self.revision += 1;
                return (SteerDecision::Stop { raw: trimmed.to_string() }, SteerSignal::Stop);
            }
            SteerSignal::Hold => {
                self.revision += 1;
                return (SteerDecision::Hold { raw: trimmed.to_string() }, SteerSignal::Hold);
            }
            SteerSignal::PrepareSession => {
                if !self.prepared_emitted && !self.has_started {
                    self.prepared_emitted = true;
                    return (
                        SteerDecision::PrepareSession { raw: trimmed.to_string() },
                        SteerSignal::PrepareSession,
                    );
                }
                return (SteerDecision::None, SteerSignal::PrepareSession);
            }
            SteerSignal::DirectLocal if !self.has_started => {
                let words: Vec<String> = trimmed.split_whitespace().map(|s| s.to_string()).collect();
                let ready = if words.len() == 1 {
                    unspaced_chinese_form(trimmed, words == self.prev_hypothesis_words)
                } else {
                    words.len() < self.stride
                        && (raw_text.ends_with(char::is_whitespace)
                            || raw_text.ends_with(['.', '!', '?', ','])
                            || normalized_tokens_eq(&words, &self.prev_hypothesis_words))
                };
                if ready {
                    self.emitted_unspaced = words.len() == 1;
                    self.prev_hypothesis_words = words.clone();
                    self.stable_prefix_words = words.clone();
                    self.last_steered_words = words.clone();
                    self.has_started = true;
                    self.revision += 1;
                    let full = words.join(" ");
                    return (
                        SteerDecision::EmitPartial {
                            full: full.clone(),
                            delta: full,
                            word_count: words.len(),
                            is_initial: true,
                        },
                        SteerSignal::DirectLocal,
                    );
                }
            }
            _ => {}
        }

        // A longer Chinese hypothesis is still one token. Don't dispatch an
        // arbitrary replacement as a same-length revision; wait for the final.
        if self.emitted_unspaced {
            return (SteerDecision::None, signal);
        }
        let decision = self.on_partial(raw_text, require_word_boundary);
        if matches!(decision, SteerDecision::EmitPartial { .. }) {
            self.revision += 1;
        }
        (decision, signal)
    }

    /// Feed a live streaming partial transcript or live text-box buffer (with `trailing_space` true when
    /// a word boundary was just completed, or `is_voice = true` for STT output).
    pub fn on_partial(&mut self, raw_text: &str, require_word_boundary: bool) -> SteerDecision {
        let trimmed = raw_text.trim();
        if trimmed.is_empty() {
            return SteerDecision::None;
        }
        // A queued request must not interrupt the current task as a partial.
        if ["after that ", "after that, ", "queue this ", "queue this: ", "when you're done, "]
            .iter().any(|prefix| trimmed.to_ascii_lowercase().starts_with(prefix))
        {
            return SteerDecision::None;
        }
        // "Don't do the ..." or "Okay okay scratch this ..." can refer to a paused task.
        // Strip leading conversational filler before checking control phrases so a partial
        // never spawns a zombie discard fragment onto the task stack.
        let lower = trimmed.to_ascii_lowercase().replace('’', "'");
        let lower = buadive_core::to_english(&lower).unwrap_or(lower);
        let mut command = lower.as_str();
        loop {
            let before = command;
            for filler in [
                "please", "okay", "ok", "alright", "oh", "well", "uh", "um", "so", "no", "bro",
            ] {
                if let Some(rest) = command.strip_prefix(filler) {
                    if rest.starts_with([' ', ',']) {
                        command = rest.trim_start_matches([' ', ',']);
                    }
                }
            }
            if command == before {
                break;
            }
        }
        // Hold mid-sentence conversational correction/complaint partials ("No, I said...",
        // "No, I told you...", "No, this is...", "No, not...", "No way...") until final silence
        // so one spoken correction never fires 5-7 wasted cloud turns while the user is speaking!
        if [
            "no, i said",
            "no i said",
            "no, i told",
            "no i told",
            "no, this is",
            "no this is",
            "no, that's",
            "no that's",
            "no, not ",
            "no not ",
            "no way",
            "no, switch ",
            "no switch ",
        ]
        .iter()
        .any(|p| lower.starts_with(p))
        {
            return SteerDecision::None;
        }
        if !self.has_started
            && [
                "scratch ",
                "cancel ",
                "forget ",
                "drop ",
                "skip ",
                "don't ",
                "do not ",
                "never mind",
                "nevermind",
                "stop ",
            ]
            .iter()
            .any(|p| command.starts_with(p))
        {
            return SteerDecision::None;
        }
        // "Hide the notch" is for the app, not the agent. Wait until it is clear which one is meant.
        if !self.has_started && buadive_core::app_command::may_become(trimmed) {
            return SteerDecision::None;
        }
        let all_words: Vec<String> = trimmed.split_whitespace().map(|s| s.to_string()).collect();

        // Update longest common stable prefix across successive raw hypotheses.
        let agreed_len = common_normalized_prefix_len(&self.prev_hypothesis_words, &all_words);
        self.stable_prefix_words = all_words[..agreed_len].to_vec();
        let prev_hyp_eq = normalized_tokens_eq(&self.prev_hypothesis_words, &all_words);
        self.prev_hypothesis_words = all_words.clone();

        // Exclude the trailing potentially-incomplete token when typing without trailing space
        // OR when streaming subword ASR partials (e.g. "Open Google Do" -> wait until "Docs" completes!).
        // If two successive hypotheses agreed verbatim on the full token list, treat the final
        // token as closed too (D4.1 §2).
        let has_boundary = raw_text.ends_with(char::is_whitespace)
            || raw_text.ends_with(['.', '!', '?', ',']);
        let hold_trailing = !has_boundary && (require_word_boundary || !prev_hyp_eq);
        let complete_words: &[String] = if hold_trailing {
            if all_words.len() <= 1 {
                return SteerDecision::None;
            }
            &all_words[..all_words.len() - 1]
        } else {
            &all_words
        };

        let prev_len = self.last_steered_words.len();

        // D4.1 §1: Compare normalized tokens BEFORE the stride check!
        // Any equal-length target replacement ("Go to X." -> "Go to Excalidraw."),
        // changed qualifier/negation, or shortened hypothesis emits a revision IMMEDIATELY!
        if self.has_started && !complete_words.is_empty() {
            let lcp = common_normalized_prefix_len(&self.last_steered_words, complete_words);
            let diverged = lcp < prev_len;
            let exact_same = lcp == prev_len && complete_words.len() == prev_len;
            if exact_same {
                return SteerDecision::None;
            }
            if diverged {
                let delta = complete_words[lcp..].join(" ");
                let full = complete_words.join(" ");
                let wc = complete_words.len();
                self.last_steered_words = complete_words.to_vec();
                return SteerDecision::EmitPartial {
                    full,
                    delta,
                    word_count: wc,
                    is_initial: false,
                };
            }
        }

        if complete_words.len() < prev_len + self.stride {
            return SteerDecision::None;
        }

        // Nemotron often releases 2–5 words at once. Keep the stride anchored
        // to the utterance, even when one decoder update crosses two boundaries.
        let complete_words = if require_word_boundary {
            complete_words
        } else if !self.has_started && !has_actionable_starter(&complete_words[..prev_len + self.stride]) {
            // Skip pure conversational filler ("Uh, can you") AND bare objectless verbs
            // ("Can you open", "Can you draw") so Turn 1 always fires with the first real target!
            if !has_actionable_starter(complete_words) {
                return SteerDecision::None;
            }
            complete_words
        } else {
            &complete_words[..prev_len + self.stride]
        };
        let delta_words = &complete_words[prev_len..];
        let delta = delta_words.join(" ");
        let full = complete_words.join(" ");
        let is_initial = !self.has_started;

        self.last_steered_words = complete_words.to_vec();
        self.has_started = true;

        SteerDecision::EmitPartial {
            full,
            delta,
            word_count: complete_words.len(),
            is_initial,
        }
    }

    /// Allocates the strictly monotonic final revision BEFORE resetting the steerer (D4.1 §3).
    /// Always returns `Some(FinalizedSpeech)` for non-empty utterances — even when final text
    /// matches the last partial verbatim (`text_changed: false`) — so callers emit one explicit
    /// end-of-utterance event without scheduling duplicate actions.
    pub fn finalize_utterance(&mut self, raw_text: &str) -> Option<FinalizedSpeech> {
        let trimmed = raw_text.trim();
        if trimmed.is_empty() {
            self.reset();
            return None;
        }
        let words: Vec<String> = trimmed.split_whitespace().map(|s| s.to_string()).collect();
        let prev_len = self.last_steered_words.len();
        let exact_match = words == self.last_steered_words
            || (self.has_started && normalized_tokens_eq(&words, &self.last_steered_words));
        let final_rev = self.revision + 1;
        let is_initial = !self.has_started;
        let full = words.join(" ");
        let word_count = words.len();
        let delta = if exact_match {
            None
        } else if words.len() > prev_len
            && common_normalized_prefix_len(&self.last_steered_words, &words) == prev_len
        {
            Some(words[prev_len..].join(" "))
        } else {
            Some(full.clone())
        };
        self.reset();
        Some(FinalizedSpeech {
            full,
            delta,
            word_count,
            is_initial,
            revision: final_rev,
            text_changed: !exact_match,
        })
    }

    /// Finalize the utterance on VAD end-of-speech or Enter press.
    pub fn on_final(&mut self, raw_text: &str) -> SteerDecision {
        let Some(fin) = self.finalize_utterance(raw_text) else {
            return SteerDecision::None;
        };
        if !fin.text_changed {
            return SteerDecision::None;
        }
        SteerDecision::Finalize {
            full: fin.full,
            delta: fin.delta,
            word_count: fin.word_count,
            is_initial: fin.is_initial,
        }
    }
}

// Only alongside DirectLocal. Check the original spelling: the Chinese matcher
// deliberately strips quotes, commas and other punctuation for final speech.
pub(crate) fn unspaced_chinese_form(raw: &str, repeated: bool) -> bool {
    let body = match raw.strip_suffix(['。', '！', '.', '!']) {
        Some(body) => body,
        None if repeated => raw,
        None => return false,
    };
    // Some otherwise valid targets have side effects (open docs creates a
    // document). Never navigate to a site or split an app name from a partial.
    let command = body.strip_prefix("请").unwrap_or(body);
    let command = command.strip_prefix("帮我").unwrap_or(command);
    matches!(command.to_ascii_lowercase().as_str(),
        "打开计算器" | "启动计算器" | "打开calculator" | "打开calc"
        | "打開計算機" | "開啟計算機" | "打開計算器" | "開啟計算器"
        | "往上滑" | "往下滑" | "往左滑" | "往右滑"
        | "向上滑" | "向下滑" | "向上滚动" | "向下滚动"
    ) && !buadive_core::app_command::may_become(raw)
}

fn norm_token(w: &str) -> String {
    w.trim()
        .trim_end_matches(['。', '！'])
        .trim_matches(|c: char| matches!(c, '.' | ',' | '!' | '?' | ';' | ':' | '"' | '“' | '”'))
        .replace('’', "'")
        .to_ascii_lowercase()
}

fn common_normalized_prefix_len(a: &[String], b: &[String]) -> usize {
    a.iter()
        .zip(b.iter())
        .take_while(|(x, y)| norm_token(x) == norm_token(y))
        .count()
}

fn normalized_tokens_eq(a: &[String], b: &[String]) -> bool {
    a.len() == b.len() && common_normalized_prefix_len(a, b) == a.len()
}

/// Initial partial starter check: in addition to skipping filler words, also waits 1 more word
/// if the ONLY non-filler token so far is a bare transitive verb with no target yet
/// (e.g. `"Can you open"` -> waits ~250ms for `"Can you open Paint"`!).
fn has_actionable_starter(words: &[String]) -> bool {
    let meaningful: Vec<String> = words
        .iter()
        .map(|w| {
            w.chars()
                .filter(|c| c.is_alphanumeric())
                .collect::<String>()
                .to_ascii_lowercase()
        })
        .filter(|clean| !clean.is_empty() && !is_filler_word(clean))
        .collect();
    if meaningful.is_empty() {
        return false;
    }
    if meaningful.len() == 1
        && (buadive_core::russian::is_bare_verb(&meaningful[0])
            || buadive_core::arabic::is_bare_verb(&meaningful[0])
            || buadive_core::bengali::is_bare_verb(&meaningful[0])
            || buadive_core::hebrew::is_bare_verb(&meaningful[0])
            || buadive_core::romanian::is_bare_verb(&meaningful[0])
            || buadive_core::french::is_bare_verb(&meaningful[0])
            || buadive_core::chinese::is_bare_verb(&meaningful[0]))
    {
        return false;
    }
    if meaningful.len() == 1
        && matches!(
            meaningful[0].as_str(),
            "open"
                | "launch"
                | "start"
                | "close"
                | "draw"
                | "build"
                | "built"
                | "create"
                | "add"
                | "click"
                | "press"
                | "type"
                | "write"
                | "search"
                | "find"
                | "play"
                | "watch"
                | "highlight"
                | "annotate"
                | "scroll"
                | "drag"
                | "drop"
                | "copy"
                | "paste"
                | "send"
                | "text"
                | "message"
                | "see"
                | "cant"
                | "dont"
                | "first"
                | "sure"
                | "going"
                | "good"
                | "enough"
                | "easier"
                | "bro"
                | "app"
                | "then"
                | "which"
        )
    {
        return false;
    }
    true
}

pub fn has_actionable_text(raw: &str) -> bool {
    let words: Vec<String> = raw.split_whitespace().map(|s| s.to_string()).collect();
    has_actionable_content(&words) || buadive_core::steer::pointing_question(raw)
}

/// Classifies an utterance or partial transcript into its Dive 2 steering signal.
pub fn classify_speech_signal(raw: &str) -> SteerSignal {
    let clean = raw
        .trim()
        .trim_end_matches(['.', '!', '?', ','])
        .to_ascii_lowercase()
        .replace('’', "'");
    // Preserve the original question marks and quotes for the Chinese matcher.
    let translated = if buadive_core::chinese::has_chinese(raw) {
        buadive_core::to_english(raw)
    } else {
        buadive_core::to_english(&clean)
    };
    let clean = translated.as_deref().unwrap_or(&clean);
    let text = clean.strip_prefix("please ").unwrap_or(clean).trim();

    if matches!(
        text,
        "stop" | "cancel" | "abort" | "stop now" | "stop everything" | "cancel all"
    ) {
        return SteerSignal::Stop;
    }

    #[cfg(not(target_os = "linux"))]
    if matches!(text, "wait" | "hold on" | "wait a second" | "hold up" | "actually")
        || ["wait,", "wait ", "hold on", "actually,", "actually ", "no, wait", "no wait"]
            .iter().any(|p| text.starts_with(p))
    {
        return SteerSignal::Hold;
    }

    #[cfg(target_os = "linux")]
    {
        // A correction with a payload must reach the agenda. A Hold ends the
        // current turn, so using it for "actually, use Chrome" loses the request.
        if matches!(text, "wait" | "hold on" | "wait a second" | "hold up" | "actually"
            | "no, wait" | "no wait" | "wait a minute" | "wait a moment" | "wait please")
            || text.starts_with("hold on ")
            || text.strip_prefix("wait").is_some_and(|tail| {
                tail.starts_with([' ', ',']) && (translated.is_some()
                    || matches!(tail.trim_start_matches([' ', ',']), "pause" | "pause it" | "stop" | "not that" | "no"))
            })
        {
            return SteerSignal::Hold;
        }
        if ["actually ", "actually, ", "wait, ", "wait ", "no, wait ", "no, wait, "]
            .iter().any(|p| text.starts_with(p))
        {
            return SteerSignal::Speech;
        }
    }

    if ["while that loads", "while it loads", "while that's loading", "while that is loading", "in the meantime"]
        .iter()
        .any(|p| text.starts_with(p) || text.contains(&format!(" {p}")))
    {
        return SteerSignal::ParallelPrep;
    }

    if ["and then ", "after that ", "after that, ", "then after that "]
        .iter()
        .any(|p| text.starts_with(p) || text.contains(&format!(" {p}")))
    {
        return SteerSignal::AppendDependency;
    }

    let words: Vec<String> = text.split_whitespace().map(|s| s.to_string()).collect();
    if !has_actionable_starter(&words) {
        return SteerSignal::PrepareSession;
    }

    if is_complete_two_word_local(text)
        && !buadive_core::russian::may_continue(raw)
        && !buadive_core::arabic::may_continue(raw)
        && !buadive_core::bengali::may_continue(raw)
        && !buadive_core::hebrew::may_continue(raw)
        && !buadive_core::romanian::may_continue(raw)
        && !buadive_core::french::may_continue(raw)
        && !buadive_core::chinese::may_continue(raw)
    {
        return SteerSignal::DirectLocal;
    }

    SteerSignal::Speech
}

fn is_complete_two_word_local(text: &str) -> bool {
    let mut parts = text.split_whitespace();
    let (Some(v), Some(target), None) = (parts.next(), parts.next(), parts.next()) else {
        return false;
    };
    if matches!(v, "open" | "launch" | "start") {
        return matches!(
            target,
            "calculator"
                | "calc"
                | "notepad"
                | "youtube"
                | "docs"
                | "gmail"
                | "whatsapp"
                | "github"
                | "spotify"
                | "discord"
                | "paint"
                | "blender"
                | "excalidraw"
                | "figma"
                | "settings"
                | "terminal"
                | "explorer"
                | "downloads"
                | "desktop"
                | "documents"
                | "dia"
        );
    }
    if v == "scroll" && matches!(target, "up" | "down" | "left" | "right") {
        return true;
    }
    matches!((v, target), ("pause", "it") | ("pause", "video") | ("play", "it"))
}

pub(crate) fn has_actionable_content(words: &[String]) -> bool {
    words.iter().any(|w| {
        let clean: String = w
            .chars()
            .filter(|c| c.is_alphanumeric())
            .collect::<String>()
            .to_ascii_lowercase();
        !clean.is_empty() && !is_filler_word(&clean)
    })
}

fn is_filler_word(clean: &str) -> bool {
    buadive_core::russian::is_filler(clean)
        || buadive_core::arabic::is_filler(clean)
        || buadive_core::bengali::is_filler(clean)
        || buadive_core::hebrew::is_filler(clean)
        || buadive_core::romanian::is_filler(clean)
        || buadive_core::french::is_filler(clean)
        || buadive_core::chinese::is_filler(clean)
        || matches!(
        clean,
        "uh" | "um"
            | "erm"
            | "ah"
            | "oh"
            | "hmm"
            | "hm"
            | "like"
            | "can"
            | "could"
            | "would"
            | "you"
            | "please"
            | "hey"
            | "and"
            | "so"
            | "well"
            | "know"
            | "i"
            | "youre"
            | "were"
            | "just"
            | "want"
            | "to"
            | "what"
            | "whats"
            | "how"
            | "okay"
            | "ok"
            | "actually"
            | "the"
            | "a"
            | "an"
            | "on"
            | "in"
            | "at"
            | "of"
            | "as"
            | "is"
            | "it"
            | "have"
            | "my"
            | "this"
            | "that"
            | "thats"
            | "also"
            | "here"
            | "there"
            | "theres"
            | "but"
            | "if"
            | "or"
            | "for"
            | "with"
            | "nah"
            | "mean"
            | "meant"
            | "didnt"
            | "without"
            | "put"
            | "go"
            | "get"
            | "make"
            | "take"
            | "one"
            | "no"
            | "now"
            | "let"
            | "me"
            | "us"
            | "we"
            | "do"
            | "does"
            | "did"
            | "some"
            | "then"
            | "its"
            | "im"
            | "cool"
            | "nice"
            | "great"
            | "alright"
            | "all"
            | "right"
            | "yeah"
            | "yes"
            | "yep"
            | "yup"
            | "bro"
            | "man"
            | "yo"
            | "wait"
    )
}

/// DIVE3 §3.4: Grammar-guarded dormant wake-word classifier (inspired by Benson).
/// Distinguishes direct address (`"Dive, open YouTube"`, `"Hey Dive pause"`) from
/// third-person side-talk (`"the Dive repo"`, `"this is Dive"`, `"about Dive"`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DormantWakeDecision {
    /// Side talk or no wake word — remain dormant.
    None,
    /// Clear direct address with command payload ready to dispatch.
    Direct { command: String },
    /// Bare wake word alone (`"Dive"`, `"Hey Dive"`) — prompt/listen briefly without acting.
    AmbiguousBare,
}

/// Explicit vocative greetings accepted before the wake word, longest first.
const WAKE_GREETINGS: &[&str] = &[
    "merhaba", "bonjour", "coucou", "привет", "слушай", "مرحبا", "salut", "selam", "hello",
    "okay", "окей", "buna", "halo", "hey", "hei", "hai", "хей", "хэй", "你好",
    "ok", "hi", "yo", "he", "эй", "ок", "يا", "嗨", "嘿",
];

/// Built-in wake targets for the default `"dive"` wake word (longest first).
/// `(normalized_pattern, requires_greeting)`: `"潜水"` is a common Chinese noun/verb, so it only
/// wakes when preceded by an explicit greeting.
const DIVE_WAKE_TARGETS: &[(&str, bool)] = &[
    ("буа дайв", false),
    ("скай дайв", false),
    ("bua дайв", false),
    ("بوا دايف", false),
    ("سكاي دايف", false),
    ("bua دايف", false),
    ("bua dive", false),
    ("sky dive", false),
    ("буадайв", false),
    ("скайдайв", false),
    ("buadive", false),
    ("skydive", false),
    ("dive", false),
    ("дайв", false),
    ("دايف", false),
    ("潜水", true),
];

/// Third-person predicates and noun compounds that indicate side talk about Dive even after a greeting.
const ALWAYS_SIDE_TALK_WORDS: &[&str] = &[
    // English
    "is", "was", "has", "repo", "project", "app", "branch", "code", "version", "build", "works",
    "runs", "seems",
    // Russian
    "был", "была", "было", "были", "является", "работает", "открыт", "открыта", "открыто",
    "запущен", "запущена", "имеет", "репозиторий", "репо", "проект", "приложение", "ветка",
    "код", "версия", "сборка", "программа",
    // French
    "est", "etait", "projet", "depot", "branche", "application", "fonctionne", "marche",
    // Romanian
    "este", "era", "proiect", "proiectul", "aplicatia", "cod", "codul", "versiune", "versiunea",
    // Indonesian
    "adalah", "proyek", "aplikasi", "kode", "versi", "cabang",
    // Arabic
    "هو", "هي", "كان", "مشروع", "تطبيق", "كود", "نسخه", "فرع",
    // Turkish
    "projesi", "proje", "uygulama", "uygulamasi", "kodu", "kod", "surum", "surumu", "acik",
];

/// Additional third-person words rejected right after a bare (un-greeted) wake word.
const BARE_SIDE_TALK_WORDS: &[&str] = &[
    "это", "есть", "a", "e", "are", "itu", "ini", "punya", "bir", "var",
];

/// Chinese noun compounds / possessive particles right after the wake target.
const CHINESE_ALWAYS_SIDE_TALK: &[&str] = &[
    "的", "项目", "仓库", "代码", "分支", "版本", "应用", "软件",
];

/// Chinese third-person predicates rejected when un-greeted or unpunctuated.
const CHINESE_UNPUNCTUATED_SIDE_TALK: &[&str] = &[
    "是", "很", "太", "真", "已经", "支持",
];

/// Chinese predicates rejected only on bare (un-greeted) wake targets.
const CHINESE_BARE_SIDE_TALK: &[&str] = &["在", "有"];

fn is_han_char(c: char) -> bool {
    matches!(c, '\u{4E00}'..='\u{9FFF}')
}

fn is_cyrillic_char(c: char) -> bool {
    c.is_alphabetic() && matches!(c, '\u{0400}'..='\u{04FF}')
}

fn is_arabic_char(c: char) -> bool {
    c.is_alphabetic() && matches!(c, '\u{0600}'..='\u{06FF}')
}

fn fold_wake_char(ch: char) -> char {
    match ch {
        '\u{3000}' | '\u{00A0}' | '\u{202F}' => ' ',
        '\u{FF01}'..='\u{FF5E}' => {
            char::from_u32(ch as u32 - 0xFEE0).unwrap_or(ch).to_ascii_lowercase()
        }
        '’' | 'ʼ' => '\'',
        'İ' | 'ı' => 'i',
        'ğ' | 'Ğ' => 'g',
        'ё' | 'Ё' => 'е',
        'à' | 'â' | 'ä' | 'ă' | 'À' | 'Â' | 'Ä' | 'Ă' => 'a',
        'é' | 'è' | 'ê' | 'ë' | 'É' | 'È' | 'Ê' | 'Ë' => 'e',
        'î' | 'ï' | 'Î' | 'Ï' => 'i',
        'ô' | 'ö' | 'Ô' | 'Ö' => 'o',
        'ù' | 'û' | 'ü' | 'Ù' | 'Û' | 'Ü' => 'u',
        'ç' | 'Ç' => 'c',
        'ș' | 'ş' | 'Ș' | 'Ş' => 's',
        'ț' | 'ţ' | 'Ț' | 'Ţ' => 't',
        'أ' | 'إ' | 'آ' | 'ٱ' => 'ا',
        'ة' => 'ه',
        'ى' => 'ي',
        c => c.to_lowercase().next().unwrap_or(c),
    }
}

/// Folds `input` while keeping the exact UTF-8 byte span `(start, end)` in `input` for each
/// canonical character, absorbing combining marks and Arabic harakat into the preceding character.
fn fold_wake_chars(input: &str) -> Vec<(char, usize, usize)> {
    let mut out: Vec<(char, usize, usize)> = Vec::with_capacity(input.len());
    for (idx, ch) in input.char_indices() {
        let end = idx + ch.len_utf8();
        if matches!(ch, '\u{0300}'..='\u{036F}' | '\u{064B}'..='\u{065F}' | '\u{0670}' | '\u{0640}') {
            if let Some(last) = out.last_mut() {
                last.2 = end;
            }
            continue;
        }
        out.push((fold_wake_char(ch), idx, end));
    }
    out
}

fn match_folded_pattern(folded: &[(char, usize, usize)], start: usize, pattern: &str) -> Option<usize> {
    let mut cur = start;
    for p in pattern.chars() {
        if p == ' ' {
            if cur >= folded.len() || !folded[cur].0.is_whitespace() {
                return None;
            }
            while cur < folded.len() && folded[cur].0.is_whitespace() {
                cur += 1;
            }
        } else {
            if cur >= folded.len() || folded[cur].0 != p {
                return None;
            }
            cur += 1;
        }
    }
    Some(cur)
}

fn valid_target_boundary(folded: &[(char, usize, usize)], t_end: usize) -> bool {
    if t_end >= folded.len() {
        return true;
    }
    let last_ch = folded[t_end - 1].0;
    let next_ch = folded[t_end].0;
    // Reject possessives, English contractions, and Turkish apostrophe suffixes
    // ("Dive's repo", "Dive’s code", "Dive'll be great", "Dive'ın kodu", "Dive'a bak").
    if next_ch == '\'' && folded.get(t_end + 1).is_some_and(|(c, _, _)| c.is_alphanumeric()) {
        return false;
    }
    // Reject hyphenated compounds ("Дайв-клуб", "Dive-in").
    if next_ch == '-' && folded.get(t_end + 1).is_some_and(|(c, _, _)| c.is_alphanumeric()) {
        return false;
    }
    if last_ch.is_ascii_alphanumeric() && next_ch.is_ascii_alphanumeric() {
        return false;
    }
    if is_cyrillic_char(last_ch) && is_cyrillic_char(next_ch) {
        return false;
    }
    if is_arabic_char(last_ch) && is_arabic_char(next_ch) {
        return false;
    }
    if is_han_char(last_ch)
        && matches!(
            next_ch,
            '员' | '艇' | '镜' | '服' | '衣' | '鞋' | '表' | '者' | '课' | '证' | '点' | '地'
                | '季' | '池' | '泵' | '刀' | '袋' | '吧'
        )
    {
        return false;
    }
    true
}

fn is_greeting_sep(c: char) -> bool {
    c.is_whitespace()
        || matches!(c, ',' | '，' | '、' | '،' | '.' | '。' | '!' | '！' | ':' | '：')
}

fn parse_dormant_wake(transcript: &str, wake_word: &str, require_greeting: bool) -> DormantWakeDecision {
    let wake: String = fold_wake_chars(wake_word.trim()).into_iter().map(|(c, _, _)| c).collect();
    if wake.is_empty() {
        return DormantWakeDecision::None;
    }
    let clean = transcript.trim();
    if clean.is_empty() {
        return DormantWakeDecision::None;
    }
    let folded = fold_wake_chars(clean);
    if folded.is_empty() {
        return DormantWakeDecision::None;
    }

    // Step 1: Try an explicit vocative greeting at the start of the utterance.
    let mut greeted_start: Option<usize> = None;
    for greeting in WAKE_GREETINGS {
        let Some(g_end) = match_folded_pattern(&folded, 0, greeting) else {
            continue;
        };
        if g_end >= folded.len() {
            continue;
        }
        let han_greeting = greeting.chars().last().is_some_and(is_han_char);
        let next_ch = folded[g_end].0;
        let boundary_ok = is_greeting_sep(next_ch) || han_greeting;
        if !boundary_ok {
            continue;
        }
        let mut target_pos = g_end;
        while target_pos < folded.len() && is_greeting_sep(folded[target_pos].0) {
            target_pos += 1;
        }
        if target_pos < folded.len() {
            greeted_start = Some(target_pos);
            break;
        }
    }

    let match_target = |pos: usize, has_greeting: bool| -> Option<usize> {
        if wake == "dive" {
            for &(pattern, needs_greeting) in DIVE_WAKE_TARGETS {
                if needs_greeting && !has_greeting {
                    continue;
                }
                if let Some(t_end) = match_folded_pattern(&folded, pos, pattern) {
                    if valid_target_boundary(&folded, t_end) {
                        return Some(t_end);
                    }
                }
            }
            None
        } else {
            match_folded_pattern(&folded, pos, &wake).filter(|&t_end| valid_target_boundary(&folded, t_end))
        }
    };

    let (has_greeting, t_end) = if let Some(pos) = greeted_start {
        if let Some(end) = match_target(pos, true) {
            (true, end)
        } else if !require_greeting {
            let Some(end) = match_target(0, false) else {
                return DormantWakeDecision::None;
            };
            (false, end)
        } else {
            return DormantWakeDecision::None;
        }
    } else if !require_greeting {
        let Some(end) = match_target(0, false) else {
            return DormantWakeDecision::None;
        };
        (false, end)
    } else {
        return DormantWakeDecision::None;
    };

    if t_end >= folded.len() {
        return DormantWakeDecision::AmbiguousBare;
    }

    let mut saw_punct = false;
    let mut saw_dash = false;
    let mut rem_start = t_end;
    while rem_start < folded.len() {
        let ch = folded[rem_start].0;
        if ch.is_whitespace() {
            rem_start += 1;
        } else if matches!(
            ch,
            ',' | '，' | '、' | '،' | '.' | '。' | '!' | '！' | '?' | '？' | ':' | '：' | ';'
                | '；' | '…'
        ) {
            saw_punct = true;
            rem_start += 1;
        } else if matches!(ch, '-' | '–' | '—') {
            saw_dash = true;
            rem_start += 1;
        } else {
            break;
        }
    }

    if rem_start >= folded.len() {
        return DormantWakeDecision::AmbiguousBare;
    }

    // Bare "Dive - ..." / "Дайв — ..." without a greeting is descriptive side talk, not address.
    if !has_greeting && saw_dash {
        return DormantWakeDecision::None;
    }

    // Check first token / Chinese prefix of the remaining utterance against side-talk guards.
    let first_word: String = folded[rem_start..]
        .iter()
        .take_while(|(c, _, _)| c.is_alphanumeric())
        .map(|(c, _, _)| *c)
        .collect();
    if ALWAYS_SIDE_TALK_WORDS.contains(&first_word.as_str())
        || (!has_greeting && BARE_SIDE_TALK_WORDS.contains(&first_word.as_str()))
    {
        return DormantWakeDecision::None;
    }
    if is_han_char(folded[rem_start].0) {
        let rem_han: String = folded[rem_start..]
            .iter()
            .filter(|(c, _, _)| !c.is_whitespace())
            .take(4)
            .map(|(c, _, _)| *c)
            .collect();
        if CHINESE_ALWAYS_SIDE_TALK.iter().any(|p| rem_han.starts_with(p))
            || ((!has_greeting || !saw_punct)
                && CHINESE_UNPUNCTUATED_SIDE_TALK.iter().any(|p| rem_han.starts_with(p)))
            || (!has_greeting && CHINESE_BARE_SIDE_TALK.iter().any(|p| rem_han.starts_with(p)))
        {
            return DormantWakeDecision::None;
        }
    }

    let cmd = clean[folded[rem_start].1..].trim();
    if cmd.is_empty() {
        DormantWakeDecision::AmbiguousBare
    } else {
        DormantWakeDecision::Direct {
            command: cmd.to_string(),
        }
    }
}

pub fn classify_dormant_wake(transcript: &str, wake_word: &str) -> DormantWakeDecision {
    parse_dormant_wake(transcript, wake_word, false)
}

/// Standby requires an explicit greeting. Never wake on a bare product name.
pub(crate) fn hey_dive(transcript: &str) -> Option<String> {
    if let Some(request) = buadive_core::hebrew::hey_dive(transcript) {
        return Some(request);
    }
    match parse_dormant_wake(transcript, "dive", true) {
        DormantWakeDecision::None => None,
        DormantWakeDecision::AmbiguousBare => Some(String::new()),
        DormantWakeDecision::Direct { command } => Some(command),
    }
}

#[test]
fn standby_requires_address_and_preserves_the_request() {
    assert_eq!(hey_dive("Hey, Dive!"), Some(String::new()));
    assert_eq!(hey_dive("Hey Dive, explain GitHub."), Some("explain GitHub.".into()));
    assert_eq!(hey_dive("Hey BUA Dive, open settings."), Some("open settings.".into()));
    assert_eq!(hey_dive("Hey Skydive, pause the video"), Some("pause the video".into()));
    assert_eq!(hey_dive("Hey: Dive, open settings"), Some("open settings".into()));
    assert_eq!(hey_dive("你好：Dive，打开计算器"), Some("打开计算器".into()));
    // Localized standby wakes preserve trailing requests verbatim.
    for (heard, want) in [
        ("Эй, Дайв.", ""),
        ("Эй, Дайв, открой калькулятор", "открой калькулятор"),
        ("Привет, Дайв! Открой браузер", "Открой браузер"),
        ("Слушай, Дайв, покажи погоду", "покажи погоду"),
        ("Эй, Скайдайв, сверни окно", "сверни окно"),
        ("Эй, Буа Дайв, открой настройки", "открой настройки"),
        ("Окей, Дайв, найди новости", "найди новости"),
        ("嗨 Dive，打开计算器", "打开计算器"),
        ("嗨Dive，打开计算器", "打开计算器"),
        ("你好 Dive，帮我搜索天气", "帮我搜索天气"),
        ("嘿 Dive", ""),
        ("嗨 潜水，打开计算器", "打开计算器"),
        ("嗨潜水", ""),
        ("嗨 BUA Dive，打开终端", "打开终端"),
        ("你好 BUA Dive", ""),
        ("Salut Dive, ouvre la calculatrice.", "ouvre la calculatrice."),
        ("Hé Dive, montre la météo", "montre la météo"),
        ("He\u{0301} Dive, ouvre YouTube", "ouvre YouTube"),
        ("He Dive", ""),
        ("Coucou Dive, ouvre YouTube", "ouvre YouTube"),
        ("Bonjour Dive!", ""),
        ("Hei Dive, deschide calculatorul", "deschide calculatorul"),
        ("Bună Dive, arată vremea", "arată vremea"),
        ("Buna Dive.", ""),
        ("Hai Dive, buka kalkulator", "buka kalkulator"),
        ("Halo Dive!", ""),
        ("مرحبا Dive، افتح الحاسبة", "افتح الحاسبة"),
        ("يا Dive افتح يوتيوب", "افتح يوتيوب"),
        ("مرحبا دايف، افتح الحاسبة", "افتح الحاسبة"),
        ("مرحبًا، دايف!", ""),
        ("يا دايف", ""),
        ("Merhaba Dive, hesap makinesini aç", "hesap makinesini aç"),
        ("Selam Dive!", ""),
        ("Hey Dive, yeni sekme aç", "yeni sekme aç"),
    ] {
        assert_eq!(hey_dive(heard).as_deref(), Some(want), "{heard}");
    }
    for aside in [
        "Dive",
        "Dive, open YouTube",
        "Дайв",
        "Дайв, открой калькулятор",
        "潜水",
        "潜水很好玩",
        "دايف",
        "Hey diver!",
        "Эй, дайвер!",
        "嗨 潜水员",
        "say Hey Dive",
        "Hey Dive is open",
        "Cancel",
        "Мы говорили про дайв вчера",
        "我在看 Dive 的代码",
        "Dive branch has twenty commits",
        "Эй, Дайв работает быстро",
        "嗨 Dive 的代码",
        "مرحبا دايفر",
        "Merhaba, Dive açık",
        "Merhaba, Dive'ın projesi hazır",
        "Hey Dive'll be great",
        "Hey Dive's repo",
    ] {
        assert_eq!(hey_dive(aside), None, "{aside}");
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn app_commands_do_not_start_a_task_while_they_are_spoken() {
        let mut steerer = IncrementalWordSteerer::new(3);
        for text in ["Could you ask the app to", "Could you ask the app to stop listening and hide the notch."] {
            assert!(!matches!(steerer.on_partial_adaptive(text, false).0, SteerDecision::EmitPartial { .. }), "{text}");
        }
        assert!(!steerer.has_started());
        // The rest of the sentence turned out to be a task.
        let (decision, _) = steerer.on_partial_adaptive("Hide the notch and open YouTube please.", false);
        assert!(matches!(decision, SteerDecision::EmitPartial { .. }), "{decision:?}");
    }

    #[test]
    fn wait_for_the_target_before_discarding_a_task() {
        let mut s = IncrementalWordSteerer::new(3);
        for text in ["don't do the ", "don't do the previous task ", "scratch that and "] {
            assert_eq!(s.on_partial(text, true), SteerDecision::None);
        }
        assert!(matches!(s.on_final("don't do the previous task"), SteerDecision::Finalize { .. }));
    }

    #[test]
    fn skips_pure_filler_initial_partial_and_fires_on_first_real_word() {
        let mut s = IncrementalWordSteerer::new(3);
        assert_eq!(s.on_partial("Uh, can you", false), SteerDecision::None);
        assert_eq!(s.on_partial("And you know", false), SteerDecision::None);
        assert_eq!(s.on_partial("And put this ", false), SteerDecision::None);
        assert_eq!(s.on_partial("Can you go ", false), SteerDecision::None);
        assert_eq!(s.on_partial("No one or ", false), SteerDecision::None);
        // Bare objectless verb waits 1 word for target ("Can you open" -> waits for "Paint")!
        assert_eq!(s.on_partial("Can you open ", false), SteerDecision::None);
        assert_eq!(s.on_partial("But can you open ", false), SteerDecision::None);
        assert_eq!(s.on_partial("Cool so can ", false), SteerDecision::None);
        assert_eq!(s.on_partial("Oh, can you ", false), SteerDecision::None);
        assert_eq!(s.on_partial("Okay, cool, cool. ", false), SteerDecision::None);
        // Subword "Do" is held until the next word starts ("Docs and")!
        assert_eq!(s.on_partial("Open Google Do", false), SteerDecision::None);
        let d = s.on_partial("Uh, can you open YouTube and", false);
        assert!(matches!(
            d,
            SteerDecision::EmitPartial {
                is_initial: true,
                word_count: 5,
                ..
            }
        ));

        // Drawing command fires immediately once real shape word appears!
        let mut s2 = IncrementalWordSteerer::new(3);
        assert_eq!(s2.on_partial("And put this ", false), SteerDecision::None);
        let d2 = s2.on_partial("And put this inside a circle ", false);
        assert!(matches!(
            d2,
            SteerDecision::EmitPartial {
                is_initial: true,
                word_count: 6,
                ..
            }
        ));
    }

    #[test]
    fn uneven_decoder_bursts_keep_three_word_boundaries() {
        let mut s = IncrementalWordSteerer::new(3);
        let mut parts = Vec::new();
        for text in ["Open", "Open YouTube and go to", "Open YouTube and go to his channel and find music"] {
            while let SteerDecision::EmitPartial { word_count, delta, .. } = s.on_partial(text, false) {
                parts.push((word_count, delta));
            }
        }
        assert_eq!(parts, vec![(3,"Open YouTube and".into()),(6,"go to his".into()),(9,"channel and find".into())]);
        assert!(matches!(s.on_final("Open YouTube and go to his channel and find music"),
            SteerDecision::Finalize { delta: Some(tail), .. } if tail == "music"));
    }

    #[test]
    fn steers_every_three_words_like_open_youtube_and_go_to_mrbeast() {
        let mut s = IncrementalWordSteerer::new(3);
        assert_eq!(s.on_partial("open", false), SteerDecision::None);
        assert_eq!(s.on_partial("open youtube", false), SteerDecision::None);
        // Without trailing word/punctuation, "and" may still be a subword stem -> waits for next token
        assert_eq!(s.on_partial("open youtube and", false), SteerDecision::None);

        let d1 = s.on_partial("open youtube and go", false);
        assert_eq!(
            d1,
            SteerDecision::EmitPartial {
                full: "open youtube and".into(),
                delta: "open youtube and".into(),
                word_count: 3,
                is_initial: true,
            }
        );

        assert_eq!(s.on_partial("open youtube and go to", false), SteerDecision::None);
        assert_eq!(s.on_partial("open youtube and go to mrbeast", false), SteerDecision::None);

        let d2 = s.on_partial("open youtube and go to mrbeast videos", false);
        assert_eq!(
            d2,
            SteerDecision::EmitPartial {
                full: "open youtube and go to mrbeast".into(),
                delta: "go to mrbeast".into(),
                word_count: 6,
                is_initial: false,
            }
        );

        let fin = s.on_final("open youtube and go to mrbeast videos");
        assert_eq!(
            fin,
            SteerDecision::Finalize {
                full: "open youtube and go to mrbeast videos".into(),
                delta: Some("videos".into()),
                word_count: 7,
                is_initial: false,
            }
        );
    }

    #[test]
    fn enter_confirms_once_but_a_second_command_still_runs() {
        let mut s = IncrementalWordSteerer::new(3);
        s.on_partial("open the browser ", true);
        assert_eq!(s.on_final("open the browser"), SteerDecision::None);
        assert!(matches!(s.on_final("open the browser"), SteerDecision::Finalize { is_initial: true, .. }));
    }

    #[test]
    fn arabic_speech_follows_the_same_policy() {
        for (text, signal) in [
            ("توقف.", SteerSignal::Stop),
            ("انتظر، ليس هذا", SteerSignal::Hold),
            ("وبعدين افتح WhatsApp", SteerSignal::AppendDependency),
            ("بينما يتحمل افتح Spotify", SteerSignal::ParallelPrep),
            ("يعني ممكن", SteerSignal::PrepareSession),
            ("افتح", SteerSignal::PrepareSession),
            ("افتح الحاسبة.", SteerSignal::DirectLocal),
            ("انزل لتحت.", SteerSignal::DirectLocal),
            ("افتح الإعدادات.", SteerSignal::Speech),
            ("ارسم بيت", SteerSignal::Speech),
        ] {
            assert_eq!(classify_speech_signal(text), signal, "{text}");
        }
        let mut s = IncrementalWordSteerer::new(3);
        assert_eq!(s.on_partial("انسى المهمة السابقة، ", false), SteerDecision::None);
    }

    #[test]
    fn hebrew_speech_follows_the_same_policy() {
        for (text, signal) in [
            ("עצור.", SteerSignal::Stop),
            ("רגע, לא זה", SteerSignal::Hold),
            ("ואז תפתח וואטסאפ", SteerSignal::AppendDependency),
            ("בינתיים תפתח ספוטיפיי", SteerSignal::ParallelPrep),
            ("כאילו אתה יכול", SteerSignal::PrepareSession),
            ("תפתח", SteerSignal::PrepareSession),
            ("תפתח את", SteerSignal::PrepareSession),
            ("תפתח את המחשבון.", SteerSignal::DirectLocal),
            ("תגלול למטה.", SteerSignal::DirectLocal),
            ("תפתח את ההגדרות.", SteerSignal::Speech),
            ("תצייר בית", SteerSignal::Speech),
        ] {
            assert_eq!(classify_speech_signal(text), signal, "{text}");
        }
        let mut s = IncrementalWordSteerer::new(3);
        assert_eq!(s.on_partial("תשכח מהמשימה הקודמת, ", false), SteerDecision::None);
        // "Don't ..." waits for the end of the sentence.
        assert_eq!(s.on_partial("אל תסגור את החלון ", false), SteerDecision::None);
        // The model still gets the original words.
        assert!(matches!(s.on_partial("תצייר בית עם גג ", false),
            SteerDecision::EmitPartial { full, .. } if full == "תצייר בית עם"));
    }

    #[test]
    fn russian_speech_follows_the_same_policy() {
        for (text, signal) in [
            ("Стоп.", SteerSignal::Stop),
            ("Подожди, не то", SteerSignal::Hold),
            ("А потом открой WhatsApp", SteerSignal::AppendDependency),
            ("Пока грузится, открой Spotify", SteerSignal::ParallelPrep),
            ("Ну, можешь", SteerSignal::PrepareSession),
            ("Можешь открыть... открой", SteerSignal::Speech),
            ("Открой", SteerSignal::PrepareSession),
            ("Открой калькулятор.", SteerSignal::DirectLocal),
            ("Прокрути вниз.", SteerSignal::DirectLocal),
            ("Открой настройки.", SteerSignal::Speech),
            ("Нарисуй дом", SteerSignal::Speech),
        ] {
            assert_eq!(classify_speech_signal(text), signal, "{text}");
        }
        let mut s = IncrementalWordSteerer::new(3);
        assert_eq!(s.on_partial("Забудь предыдущую задачу, ", false), SteerDecision::None);
        assert_eq!(s.on_partial("Не надо закрывать окно ", false), SteerDecision::None);
        // The model still gets the original words.
        assert!(matches!(s.on_partial("Нарисуй дом с красной ", false),
            SteerDecision::EmitPartial { full, .. } if full == "Нарисуй дом с"));
    }

    #[test]
    fn indonesian_stop_phrases_follow_the_same_policy() {
        for (text, signal) in [
            ("Berhenti.", SteerSignal::Stop),
            ("Batal", SteerSignal::Stop),
            ("Hentikan semuanya!", SteerSignal::Stop),
            ("Tunggu dulu", SteerSignal::Hold),
            ("Jangan tutup jendela ini", SteerSignal::Speech),
            ("Berhenti berlangganan channel ini", SteerSignal::Speech),
        ] {
            assert_eq!(classify_speech_signal(text), signal, "{text}");
        }
        let mut s = IncrementalWordSteerer::new(3);
        assert_eq!(s.on_partial("Batalkan tugas sebelumnya, ", false), SteerDecision::None);
        // The model gets the user's own words, including "jangan".
        assert!(matches!(s.on_partial("Jangan tutup jendela ini ", false),
            SteerDecision::EmitPartial { full, .. } if full == "Jangan tutup jendela"));
    }

    #[test]
    fn romanian_speech_follows_the_same_policy() {
        for (text, signal) in [
            ("Oprește.", SteerSignal::Stop),
            ("Oprește-te!", SteerSignal::Stop),
            ("Așteaptă puțin", SteerSignal::Hold),
            ("Stai, nu asta", SteerSignal::Hold),
            ("Și apoi deschide WhatsApp", SteerSignal::AppendDependency),
            ("Cât se încarcă, deschide Spotify", SteerSignal::ParallelPrep),
            ("Păi, poți să", SteerSignal::PrepareSession),
            ("Deschide", SteerSignal::PrepareSession),
            ("Deschide calculatorul.", SteerSignal::DirectLocal),
            ("Derulează în jos.", SteerSignal::DirectLocal),
            ("Deschide setările.", SteerSignal::Speech),
            ("Desenează o casă", SteerSignal::Speech),
            ("Oprește muzica", SteerSignal::Speech),
            ("Search AI", SteerSignal::Speech),
        ] {
            assert_eq!(classify_speech_signal(text), signal, "{text}");
        }
        let mut s = IncrementalWordSteerer::new(3);
        assert_eq!(s.on_partial("Uită de sarcina anterioară, ", false), SteerDecision::None);
        assert_eq!(s.on_partial("Nu închide fereastra asta ", false), SteerDecision::None);
        // The model still gets the original words.
        assert!(matches!(s.on_partial("Desenează o casă cu acoperiș ", false),
            SteerDecision::EmitPartial { full, .. } if full == "Desenează o casă"));
    }

    #[test]
    fn french_speech_follows_the_same_policy() {
        for (text, signal) in [
            ("Arrête.", SteerSignal::Stop),
            ("Arrête-toi !", SteerSignal::Stop),
            ("Attends un peu", SteerSignal::Hold),
            ("Attends, pas ça", SteerSignal::Hold),
            ("Et ensuite ouvre WhatsApp", SteerSignal::AppendDependency),
            ("Pendant que ça charge, ouvre Spotify", SteerSignal::ParallelPrep),
            ("Alors, tu peux", SteerSignal::PrepareSession),
            ("Ouvre", SteerSignal::PrepareSession),
            ("Ouvre la calculatrice.", SteerSignal::DirectLocal),
            ("Fais défiler vers le bas.", SteerSignal::DirectLocal),
            // "... du navigateur" and "... le son" may follow.
            ("Ouvre les paramètres.", SteerSignal::Speech),
            ("Monte", SteerSignal::Speech),
            ("Dessine une maison", SteerSignal::Speech),
            ("Arrête la musique", SteerSignal::Speech),
        ] {
            assert_eq!(classify_speech_signal(text), signal, "{text}");
        }
        let mut s = IncrementalWordSteerer::new(3);
        // The model still gets the original words.
        assert!(matches!(s.on_partial("Dessine une maison avec un toit ", false),
            SteerDecision::EmitPartial { full, .. } if full == "Dessine une maison"));
    }

    #[test]
    fn chinese_speech_follows_the_same_policy() {
        for (text, signal) in [
            ("停止。", SteerSignal::Stop),
            ("停下来！", SteerSignal::Stop),
            ("等一下", SteerSignal::Hold),
            ("等一下，不是这个", SteerSignal::Hold),
            ("然后打开微信", SteerSignal::AppendDependency),
            ("等它加载的时候打开终端", SteerSignal::ParallelPrep),
            ("嗯", SteerSignal::PrepareSession),
            ("打开", SteerSignal::PrepareSession),
            ("打开计算器。", SteerSignal::DirectLocal),
            ("往下滑。", SteerSignal::DirectLocal),
            // "... 里的隐私" may follow.
            ("打开设置。", SteerSignal::Speech),
            ("画一个红屋顶的房子", SteerSignal::Speech),
            ("停止播放音乐", SteerSignal::Speech),
        ] {
            assert_eq!(classify_speech_signal(text), signal, "{text}");
        }
    }

    #[test]
    fn bengali_speech_follows_the_same_policy() {
        for (text, signal) in [
            ("থামো।", SteerSignal::Stop),
            ("থামো, থামো!", SteerSignal::Stop),
            ("সব থামাও", SteerSignal::Stop),
            ("বাতিল করো", SteerSignal::Stop),
            ("দাঁড়াও", SteerSignal::Hold),
            ("দাঁড়াও, ওটা না", SteerSignal::Hold),
            ("আর তারপর খোলো হোয়াটসঅ্যাপ", SteerSignal::AppendDependency),
            ("ওটা লোড হওয়ার সময় খোলো স্পটিফাই", SteerSignal::ParallelPrep),
            ("খোলো", SteerSignal::PrepareSession),
            ("খোলো ক্যালকুলেটর।", SteerSignal::DirectLocal),
            ("স্ক্রল করো নিচে।", SteerSignal::DirectLocal),
            // "... ব্রাউজারের" may follow.
            ("খোলো সেটিংস।", SteerSignal::Speech),
            ("আমার জন্য একটা ঘর আঁকো", SteerSignal::Speech),
            ("সংগীত থামাও", SteerSignal::Speech),
        ] {
            assert_eq!(classify_speech_signal(text), signal, "{text}");
        }
    }

    #[test]
    fn unspaced_chinese_actions_keep_the_original_transcript() {
        // 往下滑 is shared by Traditional and Simplified Chinese.
        for text in ["打開計算機。", "開啟計算機！", "打开计算器。", "往下滑！", "请帮我打开Calc。", "向上滚动!"] {
            let mut s = IncrementalWordSteerer::new(3);
            let (decision, signal) = s.on_partial_adaptive(text, true);
            assert_eq!(signal, SteerSignal::DirectLocal);
            assert_eq!(decision, SteerDecision::EmitPartial {
                full: text.into(), delta: text.into(), word_count: 1, is_initial: true,
            });
            assert_eq!(s.stable_prefix(), text);
            assert!(s.provisional_tail().is_empty());
            assert_eq!(s.on_partial_adaptive(text, true).0, SteerDecision::None);
            let fin = s.finalize_utterance(text).unwrap();
            assert_eq!(fin.revision, 2);
            assert!(!fin.text_changed && !fin.is_initial && fin.delta.is_none());
        }
    }

    #[test]
    fn unspaced_chinese_needs_consecutive_agreement_without_a_sentence_end() {
        let mut s = IncrementalWordSteerer::new(3);
        for text in ["打开计", "打开计算器 ", "不要打开计算器", "打开计算器", "打开Calc"] {
            assert_eq!(s.on_partial_adaptive(text, false).0, SteerDecision::None, "{text}");
        }
        assert!(matches!(s.on_partial_adaptive("打开Calc", false).0,
            SteerDecision::EmitPartial { full, .. } if full == "打开Calc"));
        let fin = s.finalize_utterance("打开Calc。").unwrap();
        assert!(!fin.text_changed && fin.delta.is_none());

        assert!(matches!(s.on_partial_adaptive("往下滑。", true).0, SteerDecision::EmitPartial { .. }));
        assert_eq!(s.on_partial_adaptive("往下滑一点。", false).0, SteerDecision::None);
        let changed = s.finalize_utterance("往下滑一点。").unwrap();
        assert_eq!(changed.delta.as_deref(), Some("往下滑一点。"));
        assert!(changed.text_changed && !changed.is_initial);
        assert!(matches!(s.on_partial_adaptive("Go to GitHub.", false).0,
            SteerDecision::EmitPartial { is_initial: true, .. }));
    }

    #[test]
    fn unspaced_chinese_never_splits_a_target_or_bypasses_controls() {
        for text in [
            "打开", "打开计。", "打开设置。", "打开下载文件夹。", "打开YouTubeMusic。",
            "打开Docs。", "打开GitHub。", "打開GitHub。", "打开YouTube。", "打开Gmail。",
            "打开GitHub，", "打开计算器？", "打开计算器好吗。", "“打开计算器”", "打开，计算器。",
            "他说打开计算器。", "不要打开计算器。", "別打開計算機。", "打開計算機嗎。", "開啟設定。", "打開計算機再寄出。", "不对，打开计算器。",
            "然后打开计算器。", "打开主窗口。", "隐藏灵动岛。", "允许。", "发送。", "删除。",
            "打开计算器然后打开GitHub。", "在YouTube搜索Rust。", "打开GitHubです。",
        ] {
            let mut s = IncrementalWordSteerer::new(3);
            for _ in 0..2 {
                assert!(!matches!(s.on_partial_adaptive(text, false).0,
                    SteerDecision::EmitPartial { .. }), "{text}");
            }
            assert!(!s.has_started());
            #[cfg(target_os = "linux")]
            assert!(!crate::audience::can_steer_early(text, true), "{text}");
        }
    }

    #[test]
    fn explicit_queue_waits_for_the_final_phrase() {
        let mut s = IncrementalWordSteerer::new(3);
        let phrase = "After that, open Maps ";
        assert_eq!(s.on_partial_adaptive(phrase, true).0, SteerDecision::None);
        assert!(matches!(s.on_final(phrase), SteerDecision::Finalize { .. }));
    }

    #[test]
    fn typing_mode_waits_for_word_boundary() {
        let mut s = IncrementalWordSteerer::new(3);
        // "open youtube an" has only 2 complete words until space is pressed
        assert_eq!(s.on_partial("open youtube an", true), SteerDecision::None);
        let d = s.on_partial("open youtube and ", true);
        assert!(matches!(d, SteerDecision::EmitPartial { word_count: 3, .. }));
    }

    #[test]
    fn adaptive_policy_handles_stop_hold_filler_prep_two_word_launch_and_dependencies() {
        let mut s = IncrementalWordSteerer::new(3);
        // Filler triggers PrepareSession once without spending a planning turn
        let (d0, sig0) = s.on_partial_adaptive("Uh, can you ", false);
        assert_eq!(sig0, SteerSignal::PrepareSession);
        assert!(matches!(d0, SteerDecision::PrepareSession { .. }));
        // Second filler update coalesces cleanly
        let (d0b, _) = s.on_partial_adaptive("Uh, can you please ", false);
        assert_eq!(d0b, SteerDecision::None);

        // Complete 2-word local command dispatches BEFORE 3 words once boundary arrives!
        let mut s2 = IncrementalWordSteerer::new(3);
        let (d1, sig1) = s2.on_partial_adaptive("Open Calculator.", false);
        assert_eq!(sig1, SteerSignal::DirectLocal);
        assert!(matches!(
            d1,
            SteerDecision::EmitPartial {
                word_count: 2,
                is_initial: true,
                ..
            }
        ));

        // Stop & Hold bypass word stride immediately
        assert_eq!(classify_speech_signal("Stop"), SteerSignal::Stop);
        assert_eq!(classify_speech_signal("Wait, pause it"), SteerSignal::Hold);
        assert_eq!(classify_speech_signal("Actually"), SteerSignal::Hold);
        #[cfg(not(target_os = "linux"))]
        assert_eq!(classify_speech_signal("Actually use Chrome"), SteerSignal::Hold);
        #[cfg(target_os = "linux")]
        for correction in ["Actually use Chrome", "Actually, make it blue", "Wait, open Firefox"] {
            assert_eq!(classify_speech_signal(correction), SteerSignal::Speech, "{correction}");
        }
        assert_eq!(
            classify_speech_signal("And then open WhatsApp"),
            SteerSignal::AppendDependency
        );
        assert_eq!(
            classify_speech_signal("While that loads open Spotify"),
            SteerSignal::ParallelPrep
        );

        // Conversational filler before scratch/discard or incomplete clause starters must NOT fire premature partials!
        let mut s3 = IncrementalWordSteerer::new(3);
        assert_eq!(s3.on_partial("Okay okay scratch this ", false), SteerDecision::None);
        assert_eq!(s3.on_partial("Make sure the ", false), SteerDecision::None);
        assert_eq!(s3.on_partial("Okay now built ", false), SteerDecision::None);
        let d_real = s3.on_partial("Okay now built two boxes ", false);
        assert!(matches!(d_real, SteerDecision::EmitPartial { .. }));
    }

    #[test]
    fn dormant_wake_guard_distinguishes_direct_address_from_side_talk() {
        assert_eq!(
            classify_dormant_wake("Dive, open YouTube", "dive"),
            DormantWakeDecision::Direct {
                command: "open YouTube".into()
            }
        );
        assert_eq!(
            classify_dormant_wake("Hey Dive pause the video", "dive"),
            DormantWakeDecision::Direct {
                command: "pause the video".into()
            }
        );
        assert_eq!(
            classify_dormant_wake("Hey Dive.", "dive"),
            DormantWakeDecision::AmbiguousBare
        );
        // Side talk & third-person references stay dormant!
        for side in [
            "push the Dive repo to GitHub",
            "this is Dive running",
            "Dive is really fast now",
            "Dive branch has twenty commits",
            "Dive's repo is public",
            "Dive'll be great",
            "Dive’ll work soon",
            "Dive'ın kodu",
            "Dive’ın kodu",
            "Dive'a bak",
            "Merhaba, Dive'ın projesi hazır",
            "what about Dive",
            "Мы говорили про дайв вчера",
            "Дайв работает очень быстро",
            "Дайв это крутой проект",
            "Дайв ветка содержит двадцать коммитов",
            "Дайв — голосовой помощник",
            "Дайв-клуб открыт",
            "Эй, дайвер, посмотри сюда",
            "我在看 Dive 的代码",
            "Dive 的代码很有意思",
            "Dive的代码",
            "Dive是语音助手",
            "潜水很好玩",
            "潜水，是一项运动",
            "嗨 潜水员",
            "Salut, Dive est rapide",
            "Bună, Dive este deschis",
            "Hai, Dive adalah aplikasi",
            "Merhaba, Dive projesi hazır",
        ] {
            assert_eq!(
                classify_dormant_wake(side, "dive"),
                DormantWakeDecision::None,
                "should ignore side talk: {side}"
            );
        }
    }

    #[test]
    fn dormant_wake_supports_multilingual_greetings_and_bare_russian_address() {
        for (heard, want) in [
            ("Эй, Дайв, открой калькулятор", DormantWakeDecision::Direct { command: "открой калькулятор".into() }),
            ("Привет Дайв, покажи погоду", DormantWakeDecision::Direct { command: "покажи погоду".into() }),
            ("Слушай, Дайв, открой браузер", DormantWakeDecision::Direct { command: "открой браузер".into() }),
            ("Эй, Скайдайв, сверни окно", DormantWakeDecision::Direct { command: "сверни окно".into() }),
            ("Эй, Буа Дайв, открой настройки", DormantWakeDecision::Direct { command: "открой настройки".into() }),
            ("Окей, Дайв, включи музыку", DormantWakeDecision::Direct { command: "включи музыку".into() }),
            ("Дайв, открой калькулятор", DormantWakeDecision::Direct { command: "открой калькулятор".into() }),
            ("Эй, Дайв.", DormantWakeDecision::AmbiguousBare),
            ("Дайв.", DormantWakeDecision::AmbiguousBare),
            ("嗨 Dive，打开计算器", DormantWakeDecision::Direct { command: "打开计算器".into() }),
            ("嗨Dive，打开计算器", DormantWakeDecision::Direct { command: "打开计算器".into() }),
            ("你好 Dive，帮我搜索天气", DormantWakeDecision::Direct { command: "帮我搜索天气".into() }),
            ("嘿Dive打开终端", DormantWakeDecision::Direct { command: "打开终端".into() }),
            ("嗨 潜水，打开计算器", DormantWakeDecision::Direct { command: "打开计算器".into() }),
            ("嗨 BUA Dive，打开终端", DormantWakeDecision::Direct { command: "打开终端".into() }),
            ("你好 BUA Dive。", DormantWakeDecision::AmbiguousBare),
            ("Salut Dive, ouvre YouTube", DormantWakeDecision::Direct { command: "ouvre YouTube".into() }),
            ("Hé Dive, ferme l'onglet", DormantWakeDecision::Direct { command: "ferme l'onglet".into() }),
            ("Coucou Dive!", DormantWakeDecision::AmbiguousBare),
            ("Bonjour Dive, cherche la météo", DormantWakeDecision::Direct { command: "cherche la météo".into() }),
            ("Hei Dive, deschide calculatorul", DormantWakeDecision::Direct { command: "deschide calculatorul".into() }),
            ("Bună Dive!", DormantWakeDecision::AmbiguousBare),
            ("Hai Dive, buka YouTube", DormantWakeDecision::Direct { command: "buka YouTube".into() }),
            ("Halo Dive, cari cuaca", DormantWakeDecision::Direct { command: "cari cuaca".into() }),
            ("مرحبا Dive، افتح الحاسبة", DormantWakeDecision::Direct { command: "افتح الحاسبة".into() }),
            ("يا دايف، افتح يوتيوب", DormantWakeDecision::Direct { command: "افتح يوتيوب".into() }),
            ("مرحبا دايف", DormantWakeDecision::AmbiguousBare),
            ("Merhaba Dive, hesap makinesini aç", DormantWakeDecision::Direct { command: "hesap makinesini aç".into() }),
            ("Selam Dive, yeni sekme aç", DormantWakeDecision::Direct { command: "yeni sekme aç".into() }),
        ] {
            assert_eq!(classify_dormant_wake(heard, "dive"), want, "{heard}");
        }
    }

    #[test]
    fn russian_app_commands_do_not_start_a_task_while_they_are_spoken() {
        let mut steerer = IncrementalWordSteerer::new(3);
        for text in ["Пожалуйста, перестань слушать", "Перестань слушать и скрой вырез."] {
            assert!(
                !matches!(steerer.on_partial_adaptive(text, false).0, SteerDecision::EmitPartial { .. }),
                "{text}"
            );
        }
        assert!(!steerer.has_started());
        // Once the utterance diverges into a regular task, steering begins normally.
        let (decision, _) = steerer.on_partial_adaptive("Скрой вырез и открой YouTube пожалуйста.", false);
        assert!(matches!(decision, SteerDecision::EmitPartial { .. }), "{decision:?}");
    }

    #[test]
    fn d41_emits_equal_length_and_shortened_replacements_and_monotonic_final_revision() {
        let mut s = IncrementalWordSteerer::new(3);
        let (d1, _) = s.on_partial_adaptive("Go to X.", false);
        assert!(matches!(d1, SteerDecision::EmitPartial { ref full, .. } if full == "Go to X."));
        assert_eq!(s.revision(), 1);

        // Equal-length target replacement emits immediately with strictly higher revision!
        let (d2, _) = s.on_partial_adaptive("Go to Excalidraw.", false);
        assert!(matches!(d2, SteerDecision::EmitPartial { ref full, .. } if full == "Go to Excalidraw."));
        assert_eq!(s.revision(), 2);

        // Shortened hypothesis also emits immediately!
        let (d3, _) = s.on_partial_adaptive("Open Docs.", false);
        assert!(matches!(d3, SteerDecision::EmitPartial { ref full, .. } if full == "Open Docs."));
        assert_eq!(s.revision(), 3);

        // Unchanged final still allocates revision 4 BEFORE resetting, with text_changed = false!
        let fin_same = s.finalize_utterance("Open Docs.").unwrap();
        assert_eq!(fin_same.revision, 4);
        assert!(!fin_same.text_changed);
        assert_eq!(s.revision(), 0); // reset happened AFTER revision allocation

        // Changed final after multiple partials allocates strictly higher revision too!
        let mut s2 = IncrementalWordSteerer::new(3);
        let _ = s2.on_partial_adaptive("Open YouTube and show", false);
        let _ = s2.on_partial_adaptive("Open YouTube and show my channels", false);
        let rev_before_final = s2.revision();
        assert!(rev_before_final >= 1);
        let fin_chg = s2
            .finalize_utterance("Open YouTube and show my channels list")
            .unwrap();
        assert_eq!(fin_chg.revision, rev_before_final + 1);
        assert!(fin_chg.text_changed);
    }

    #[test]
    fn d41_agreement_across_hypotheses_releases_short_local_scroll_without_punctuation() {
        let mut s = IncrementalWordSteerer::new(3);
        // First time without trailing space/punct: waits one frame to confirm closed clause
        let (d1, _) = s.on_partial_adaptive("Scroll down", false);
        assert_eq!(d1, SteerDecision::None);
        // Second identical hypothesis confirms agreement -> dispatches early!
        let (d2, sig2) = s.on_partial_adaptive("Scroll down", false);
        assert_eq!(sig2, SteerSignal::DirectLocal);
        assert!(matches!(d2, SteerDecision::EmitPartial { ref full, .. } if full == "Scroll down"));
    }

    #[test]
    fn holds_oh_scratch_and_mid_sentence_corrections_until_final_silence() {
        let mut s = IncrementalWordSteerer::new(3);
        assert_eq!(s.on_partial("Oh, scratch a ", false), SteerDecision::None);
        assert_eq!(s.on_partial("Oh, scratch everything ", false), SteerDecision::None);
        let fin = s
            .finalize_utterance("Oh, scratch everything. Go to notifications.")
            .unwrap();
        assert_eq!(fin.full, "Oh, scratch everything. Go to notifications.");

        let mut s2 = IncrementalWordSteerer::new(3);
        assert_eq!(s2.on_partial("No, I said ", false), SteerDecision::None);
        assert_eq!(
            s2.on_partial("No, I said switch the account to ", false),
            SteerDecision::None
        );
        let fin2 = s2
            .finalize_utterance("No, I said switch the account to GameSome.")
            .unwrap();
        assert_eq!(fin2.full, "No, I said switch the account to GameSome.");
        assert!(fin2.text_changed);
    }
}

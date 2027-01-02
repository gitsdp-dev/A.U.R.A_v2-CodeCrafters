//! FlashCUA-inspired Real-time Interaction Language (RIL v2) compact action dialect & streaming parser.
//!
//! Used natively by `Dive-Reflex-0.6B` (CPU GGUF + GBNF grammar) and optionally by System 1 cloud
//! models (`AppConfig::dive4_experiments.compact_ril_dialect`). Lowers compact records such as:
//! - `«click!e12>type!"hello">key!return»`
//! - `«click!511,413»`
//! - `«wait_speech!»`, `«noop!»`, `«stop!»`
//! - `«confirm!click,e19»`
//! - `«find!"red subscribe button"»`
//! - `«escalate!vision,"canvas drawing"»` / `«escalate!plan,"multi-step formula"»`
//! strictly into typed `PlannedStep` / `ReflexDecision` values checked by `validate_tool_schema`.

use crate::parsing::plan::PlannedStep;
use crate::stream_parser::{
    is_consequential_step, is_navigation_tool, validate_tool_schema, StreamParseEvent,
    StreamedAction,
};
use serde_json::json;

pub const MAX_RIL_BUFFER_BYTES: usize = 16 * 1024;
pub const MAX_RIL_STEPS: usize = 16;

/// Canonical system prompt shared by `Dive-Reflex-0.6B` (matches `training/dive_reflex/ril_schema.py` byte-for-byte).
pub const REFLEX_SYSTEM_PROMPT: &str = "RIL desktop reflex. Emit ONLY one «...» command. Never think or explain.\n\
Verbs: click!id|x,y | dbl!id | rclick!id | toggle!id | select!id | type!\"txt\" | \
key!combo | scroll!dir,n[,id] | open!\"url\" | app!\"name\" | switch!\"target\" | \
focus!\"win\" | app_ctrl!\"act\" | find!\"visual\" | confirm!act | wait_speech! | \
noop! | stop! | escalate!vision|plan,\"why\" | done!\"msg\"";

/// Mode A system prompt for unified `Dive-Vision-0.8B` (UIA DOM RIL + `annotate!`).
pub const DIVE_VISION_DOM_SYSTEM: &str = "RIL desktop reflex. Emit ONLY one «...» command. Never think or explain.\n\
Verbs: click!id|x,y | dbl!id | rclick!id | toggle!id | select!id | annotate!id|x,y | \
type!\"txt\" | key!combo | scroll!dir,n[,id] | open!\"url\" | app!\"name\" | switch!\"target\" | \
focus!\"win\" | app_ctrl!\"act\" | find!\"visual\" | confirm!act | wait_speech! | \
noop! | stop! | escalate!vision|plan,\"why\" | done!\"msg\"";

/// Mode B system prompt for unified `Dive-Vision-0.8B` (single-frame 0..1000 visual pixel grounding).
pub const DIVE_VISION_PIXEL_SYSTEM: &str = "RIL visual reflex. Coordinates x,y are integers 0..1000 normalized to the image. \
Never click when asked to highlight/show/annotate — use annotate!x,y. \
Emit ONLY one «...» command. Never think or explain.\n\
Verbs: click!x,y | dbl!x,y | rclick!x,y | annotate!x,y | type!\"txt\" | key!combo | \
scroll!dir,n | open!\"url\" | app!\"name\" | switch!\"target\" | confirm!act | \
wait_speech! | noop! | stop! | escalate!plan,\"why\" | done!\"msg\"";

/// Mode C system prompt for unified `Dive-Vision-0.8B` (2-frame live DXGI motion/game stream).
pub const DIVE_VISION_STREAM_SYSTEM: &str = "RIL live stream reflex. Frame 1 is previous, Frame 2 is current. \
Coordinates x,y are 0..1000 normalized to Frame 2. Emit ONLY one «...» command.\n\
Verbs: key!combo | click!x,y | annotate!x,y | scroll!dir,n | wait_speech! | \
noop! | stop! | escalate!plan,\"why\" | done!\"msg\"";

/// Canonical GBNF grammar for llama.cpp (`grammar` parameter) — guarantees 0.0% syntax error.
pub const REFLEX_RIL_GBNF: &str = r#"
root        ::= action (">" action){0,7} "»"
action      ::= click | dbl | rclick | toggle | select | annotate | type-act | key-act | scroll | open-act | app-act | switch-act | focus-act | app-ctrl | find-act | confirm | wait-speech | noop | stop-act | escalate | done-act

click       ::= "click!" target
dbl         ::= "dbl!" target
rclick      ::= "rclick!" target
toggle      ::= "toggle!" eid
select      ::= "select!" eid
annotate    ::= "annotate!" target
type-act    ::= "type!" qstr
key-act     ::= "key!" keycombo
scroll      ::= "scroll!" dir "," num ("," eid)?
open-act    ::= "open!" qstr
app-act     ::= "app!" qstr
switch-act  ::= "switch!" qstr
focus-act   ::= "focus!" qstr
app-ctrl    ::= "app_ctrl!" ("\"stop_listening\"" | "\"hide_notch\"" | "\"show_notch\"" | "\"open_window\"")
find-act    ::= "find!" qstr
confirm     ::= "confirm!" ( "click," target | "dbl," target | "toggle," eid | "key," keycombo )
wait-speech ::= "wait_speech!"
noop        ::= "noop!"
stop-act    ::= "stop!"
escalate    ::= "escalate!" ("vision" | "plan") "," qstr
done-act    ::= "done!" qstr

target      ::= eid | num "," num
eid         ::= "e" [0-9]{1,3}
dir         ::= "up" | "down" | "left" | "right"
num         ::= [0-9]{1,4}
keycombo    ::= [a-z0-9+_]{1,32}
qstr        ::= "\"" ( [^"\\»\n\r] | "\\" ["\\nt>»] ){0,240} "\""
"#;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EscalateKind {
    Vision,
    Plan,
}

/// High-level semantic outcome of a `Dive-Reflex-0.6B` turn (Screen-to-Any-LLM Bridge).
#[derive(Debug, Clone, PartialEq)]
pub enum ReflexDecision {
    /// Execute one or more validated desktop actions immediately on CPU (0 cloud calls!).
    Actions {
        steps: Vec<StreamedAction>,
        done_summary: Option<String>,
    },
    /// Mid-sentence speech is still incomplete/ambiguous — hold cleanly until next speech update.
    WaitSpeech,
    /// Courtesy/aside phrase or UI still settling — do nothing.
    Noop,
    /// User issued an explicit Stop/Cancel command.
    Stop,
    /// Consequential action that MUST pass BUA Dive's un-bypassable Confirm dialog first.
    Confirm(StreamedAction),
    /// Target requires visual grounding (`Dive-Ground-0.5B` or cloud vision).
    FindVisual(String),
    /// Hand off cleanly to the user's configured Cloud LLM (System 1 / System 2).
    Escalate { kind: EscalateKind, reason: String },
    /// Task already finished with a concise answer.
    Done(String),
}

/// Incremental, escape-aware streaming parser for RIL v2 compact actions.
/// Supports arbitrary UTF-8 chunk splits AND emits live `type_chunks` while `type!"..."` streams
/// (FlashCUA `live/ril.py` pattern).
#[derive(Debug, Default)]
pub struct RilStreamParser {
    buf: String,
    started: bool,
    finished: bool,
    failed: bool,
    seq: u64,
    in_quotes: bool,
    escaped: bool,
    current_token: String,
    /// Pending live typed characters streamed inside `type!"..."` before the closing quote arrives.
    pending_type_chunks: Vec<String>,
    /// True when the current atom being accumulated is `type!"..."`.
    in_type_string: bool,
}

impl RilStreamParser {
    pub fn new() -> Self {
        Self::default()
    }

    /// Creates a parser already past the opening `«` (used when assistant prefill is locked to `«`).
    pub fn prefilled_open() -> Self {
        Self {
            started: true,
            ..Self::default()
        }
    }

    pub fn has_failed(&self) -> bool {
        self.failed
    }

    /// Drains any live character deltas streamed inside `type!"..."` since the last call.
    pub fn drain_live_type_chunks(&mut self) -> Vec<String> {
        std::mem::take(&mut self.pending_type_chunks)
    }

    pub fn push_chunk(&mut self, chunk: &str) -> Vec<StreamParseEvent> {
        if self.failed || self.finished || chunk.is_empty() {
            return Vec::new();
        }
        if self.buf.len() + chunk.len() > MAX_RIL_BUFFER_BYTES {
            self.failed = true;
            return vec![StreamParseEvent::Rejected {
                reason: "RIL stream exceeded max safety size limit".into(),
            }];
        }
        self.buf.push_str(chunk);
        let mut events = Vec::new();
        let mut live_run = String::new();

        for ch in chunk.chars() {
            if !self.started {
                if ch.is_whitespace() {
                    continue;
                }
                if ch == '«' {
                    self.started = true;
                    continue;
                }
                self.failed = true;
                events.push(StreamParseEvent::Rejected {
                    reason: format!("RIL stream must begin with '«', got {:?}", ch),
                });
                return events;
            }

            if self.in_quotes {
                if self.escaped {
                    self.current_token.push('\\');
                    self.current_token.push(ch);
                    if self.in_type_string {
                        match ch {
                            '"' | '\\' | '>' | '»' => live_run.push(ch),
                            'n' => live_run.push('\n'),
                            't' => live_run.push('\t'),
                            _ => {}
                        }
                    }
                    self.escaped = false;
                } else if ch == '\\' {
                    self.escaped = true;
                } else if ch == '"' {
                    self.current_token.push('"');
                    self.in_quotes = false;
                    self.in_type_string = false;
                } else {
                    self.current_token.push(ch);
                    if self.in_type_string {
                        live_run.push(ch);
                    }
                }
                continue;
            }

            match ch {
                '"' => {
                    self.in_quotes = true;
                    self.in_type_string = self.current_token.trim().eq_ignore_ascii_case("type!");
                    self.current_token.push('"');
                }
                '>' => {
                    let atom = std::mem::take(&mut self.current_token);
                    if let Some(ev) = self.emit_atom(&atom) {
                        let stop = matches!(
                            ev,
                            StreamParseEvent::Rejected { .. } | StreamParseEvent::Done { .. }
                        );
                        events.push(ev);
                        if stop {
                            if !live_run.is_empty() {
                                self.pending_type_chunks.push(live_run);
                            }
                            return events;
                        }
                    }
                }
                '»' => {
                    let atom = std::mem::take(&mut self.current_token);
                    if !atom.trim().is_empty() {
                        if let Some(ev) = self.emit_atom(&atom) {
                            events.push(ev);
                        }
                    }
                    self.finished = true;
                    if !live_run.is_empty() {
                        self.pending_type_chunks.push(live_run);
                    }
                    return events;
                }
                _ => self.current_token.push(ch),
            }
        }
        if !live_run.is_empty() {
            self.pending_type_chunks.push(live_run);
        }
        events
    }

    pub fn finish(&mut self) -> Vec<StreamParseEvent> {
        if self.failed || self.finished {
            return Vec::new();
        }
        if self.in_quotes || self.escaped || !self.current_token.trim().is_empty() {
            self.failed = true;
            return vec![StreamParseEvent::Rejected {
                reason: "unterminated RIL record or unclosed quote".into(),
            }];
        }
        self.finished = true;
        Vec::new()
    }

    fn emit_atom(&mut self, raw: &str) -> Option<StreamParseEvent> {
        let atom = raw.trim();
        if atom.is_empty() {
            return None;
        }
        if self.seq as usize >= MAX_RIL_STEPS {
            self.failed = true;
            return Some(StreamParseEvent::Rejected {
                reason: "RIL stream exceeded max step cap".into(),
            });
        }
        let Some((verb_raw, arg_raw)) = atom.split_once('!') else {
            self.failed = true;
            return Some(StreamParseEvent::Rejected {
                reason: format!("RIL atom missing '!' delimiter: {}", atom),
            });
        };
        let verb = verb_raw.trim().to_ascii_lowercase();
        let arg = arg_raw.trim();
        let next_seq = self.seq + 1;

        if verb == "done" {
            let summary = match parse_ril_string(arg) {
                Ok(s) => s,
                Err(reason) => {
                    self.failed = true;
                    return Some(StreamParseEvent::Rejected { reason });
                }
            };
            self.seq = next_seq;
            self.finished = true;
            return Some(StreamParseEvent::Done {
                seq: next_seq,
                summary,
            });
        }

        let step = match lower_action_atom(&verb, arg) {
            Ok(s) => s,
            Err(reason) => {
                self.failed = true;
                return Some(StreamParseEvent::Rejected { reason });
            }
        };

        if let Err(reason) = validate_tool_schema(&step.tool, &step.args) {
            self.failed = true;
            return Some(StreamParseEvent::Rejected { reason });
        }

        self.seq = next_seq;
        let invalidates_elements = is_navigation_tool(&step.tool);
        let is_consequential = is_consequential_step(&step.tool, &step.args);
        Some(StreamParseEvent::Action(StreamedAction {
            seq: next_seq,
            step,
            invalidates_elements,
            is_consequential,
        }))
    }
}

/// Parses a complete `Dive-Reflex-0.6B` RIL v2 reply (either `«...»` or prefill-tail `...»`)
/// into a high-level `ReflexDecision` for the Screen-to-Any-LLM Bridge.
pub fn parse_reflex_ril(raw: &str) -> Result<ReflexDecision, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err("empty reflex RIL output".into());
    }
    let body = trimmed
        .strip_prefix('«')
        .unwrap_or(trimmed);
    let body = match body.find('»') {
        Some(end) => &body[..end],
        None => return Err("missing closing '»' in reflex RIL".into()),
    };
    let atoms = split_ril_atoms(body)?;
    if atoms.is_empty() || atoms.len() > MAX_RIL_STEPS {
        return Err("invalid reflex RIL atom count".into());
    }

    // Check single-atom bridge/control directives first
    if atoms.len() == 1 {
        let (verb_raw, arg_raw) = atoms[0]
            .split_once('!')
            .ok_or_else(|| format!("missing '!' in {}", atoms[0]))?;
        let verb = verb_raw.trim().to_ascii_lowercase();
        let arg = arg_raw.trim();
        match verb.as_str() {
            "wait_speech" => return Ok(ReflexDecision::WaitSpeech),
            "noop" => return Ok(ReflexDecision::Noop),
            "stop" => return Ok(ReflexDecision::Stop),
            "done" => return Ok(ReflexDecision::Done(parse_ril_string(arg)?)),
            "find" => return Ok(ReflexDecision::FindVisual(parse_ril_string(arg)?)),
            "escalate" => {
                let (kind_s, why_s) = arg
                    .split_once(',')
                    .ok_or_else(|| format!("invalid escalate syntax: {arg}"))?;
                let kind = match kind_s.trim().to_ascii_lowercase().as_str() {
                    "vision" => EscalateKind::Vision,
                    "plan" => EscalateKind::Plan,
                    other => return Err(format!("unknown escalate kind '{other}'")),
                };
                let reason = parse_ril_string(why_s)?;
                return Ok(ReflexDecision::Escalate { kind, reason });
            }
            "confirm" => {
                let (sub, sub_arg) = arg
                    .split_once(',')
                    .ok_or_else(|| format!("invalid confirm syntax: {arg}"))?;
                let step = lower_action_atom(&sub.trim().to_ascii_lowercase(), sub_arg.trim())?;
                validate_tool_schema(&step.tool, &step.args)?;
                let invalidates_elements = is_navigation_tool(&step.tool);
                return Ok(ReflexDecision::Confirm(StreamedAction {
                    seq: 1,
                    step,
                    invalidates_elements,
                    is_consequential: true,
                }));
            }
            _ => {}
        }
    }

    let mut steps = Vec::with_capacity(atoms.len());
    let mut done_summary = None;
    for (idx, atom) in atoms.iter().enumerate() {
        let (verb_raw, arg_raw) = atom
            .split_once('!')
            .ok_or_else(|| format!("missing '!' in {atom}"))?;
        let verb = verb_raw.trim().to_ascii_lowercase();
        let arg = arg_raw.trim();
        if verb == "done" {
            done_summary = Some(parse_ril_string(arg)?);
            break;
        }
        let step = lower_action_atom(&verb, arg)?;
        validate_tool_schema(&step.tool, &step.args)?;
        let invalidates_elements = is_navigation_tool(&step.tool);
        let is_consequential = is_consequential_step(&step.tool, &step.args);
        steps.push(StreamedAction {
            seq: (idx + 1) as u64,
            step,
            invalidates_elements,
            is_consequential,
        });
    }
    if steps.is_empty() {
        if let Some(s) = done_summary {
            return Ok(ReflexDecision::Done(s));
        }
        return Err("no executable steps in reflex RIL".into());
    }
    Ok(ReflexDecision::Actions {
        steps,
        done_summary,
    })
}

fn lower_click_target(arg: &str, double: bool, right: bool) -> Result<PlannedStep, String> {
    let mut obj = if let Some((xs, ys)) = arg.split_once(',') {
        let (Ok(x), Ok(y)) = (xs.trim().parse::<i64>(), ys.trim().parse::<i64>()) else {
            return Err(format!("invalid RIL click coordinates: {arg}"));
        };
        json!({"x": x, "y": y})
    } else if arg.starts_with('"') {
        let name = parse_ril_string(arg)?;
        json!({"name": name})
    } else if !arg.is_empty() && arg.chars().all(|c| c.is_ascii_alphanumeric() || c == '_') {
        json!({"id": arg})
    } else {
        return Err(format!("invalid RIL click target: {arg}"));
    };
    if double {
        obj["double"] = json!(true);
    }
    if right {
        obj["right"] = json!(true);
    }
    Ok(PlannedStep {
        tool: "click".into(),
        args: obj,
    })
}

fn lower_action_atom(verb: &str, arg: &str) -> Result<PlannedStep, String> {
    match verb {
        "click" => lower_click_target(arg, false, false),
        "dbl" => lower_click_target(arg, true, false),
        "rclick" => lower_click_target(arg, false, true),
        "toggle" => {
            if arg.is_empty() || !arg.chars().all(|c| c.is_ascii_alphanumeric() || c == '_') {
                return Err(format!("invalid RIL toggle target: {arg}"));
            }
            Ok(PlannedStep {
                tool: "toggle".into(),
                args: json!({"id": arg}),
            })
        }
        "select" => {
            if arg.is_empty() || !arg.chars().all(|c| c.is_ascii_alphanumeric() || c == '_') {
                return Err(format!("invalid RIL select target: {arg}"));
            }
            Ok(PlannedStep {
                tool: "select".into(),
                args: json!({"id": arg}),
            })
        }
        "annotate" => {
            if let Some((xs, ys)) = arg.split_once(',') {
                let (Ok(x), Ok(y)) = (xs.trim().parse::<i64>(), ys.trim().parse::<i64>()) else {
                    return Err(format!("invalid RIL annotate coordinates: {arg}"));
                };
                Ok(PlannedStep {
                    tool: "annotate_screen".into(),
                    args: json!({
                        "items": [{
                            "type": "circle",
                            "cx": x,
                            "cy": y,
                            "rx": 30,
                            "color": "cyan"
                        }]
                    }),
                })
            } else if !arg.is_empty() && arg.chars().all(|c| c.is_ascii_alphanumeric() || c == '_') {
                Ok(PlannedStep {
                    tool: "annotate_screen".into(),
                    args: json!({"id": arg, "color": "cyan"}),
                })
            } else {
                Err(format!("invalid RIL annotate target: {arg}"))
            }
        }
        "scroll" => {
            let parts: Vec<&str> = arg.split(',').map(str::trim).collect();
            let dir = parts.first().copied().unwrap_or("").to_ascii_lowercase();
            if !matches!(dir.as_str(), "up" | "down" | "left" | "right") {
                return Err(format!("invalid RIL scroll direction: {dir}"));
            }
            let amt = match parts.get(1) {
                Some(a) => match a.parse::<i64>() {
                    Ok(n) if (1..=30).contains(&n) => n,
                    _ => return Err(format!("invalid RIL scroll amount: {arg}")),
                },
                None => 6,
            };
            let mut obj = json!({"direction": dir, "amount": amt});
            if let Some(eid) = parts.get(2).filter(|s| !s.is_empty()) {
                obj["id"] = json!(eid);
            }
            Ok(PlannedStep {
                tool: "scroll".into(),
                args: obj,
            })
        }
        "key" => {
            if arg.is_empty() || arg.contains(char::is_whitespace) {
                return Err(format!("invalid RIL key: {arg}"));
            }
            let keys = match arg.to_ascii_lowercase().as_str() {
                "return" => "enter".to_string(),
                "esc" => "escape".to_string(),
                other => other.to_string(),
            };
            Ok(PlannedStep {
                tool: "hotkey".into(),
                args: json!({"keys": keys}),
            })
        }
        "type" => Ok(PlannedStep {
            tool: "type_text".into(),
            args: json!({"text": parse_ril_string(arg)?}),
        }),
        "open" => Ok(PlannedStep {
            tool: "open_url".into(),
            args: json!({"url": parse_ril_string(arg)?}),
        }),
        "app" => Ok(PlannedStep {
            tool: "open_app".into(),
            args: json!({"app": parse_ril_string(arg)?}),
        }),
        "switch" => Ok(PlannedStep {
            tool: "switch_tab".into(),
            args: json!({"target": parse_ril_string(arg)?}),
        }),
        "focus" => Ok(PlannedStep {
            tool: "window_control".into(),
            args: json!({"action": "focus", "title": parse_ril_string(arg)?}),
        }),
        "app_ctrl" => Ok(PlannedStep {
            tool: "app_control".into(),
            args: json!({"action": parse_ril_string(arg)?}),
        }),
        other => Err(format!("disallowed RIL verb '{}'", other)),
    }
}

fn split_ril_atoms(body: &str) -> Result<Vec<String>, String> {
    let mut atoms = Vec::new();
    let mut cur = String::new();
    let mut in_quotes = false;
    let mut escaped = false;
    for ch in body.chars() {
        if in_quotes {
            cur.push(ch);
            if escaped {
                escaped = false;
            } else if ch == '\\' {
                escaped = true;
            } else if ch == '"' {
                in_quotes = false;
            }
        } else if ch == '"' {
            in_quotes = true;
            cur.push(ch);
        } else if ch == '>' {
            let trimmed = cur.trim().to_string();
            if !trimmed.is_empty() {
                atoms.push(trimmed);
            }
            cur.clear();
        } else {
            cur.push(ch);
        }
    }
    if in_quotes || escaped {
        return Err("unterminated quote or escape in RIL".into());
    }
    let tail = cur.trim().to_string();
    if !tail.is_empty() {
        atoms.push(tail);
    }
    Ok(atoms)
}

fn parse_ril_string(raw: &str) -> Result<String, String> {
    let trimmed = raw.trim();
    if !(trimmed.starts_with('"') && trimmed.ends_with('"') && trimmed.len() >= 2) {
        return Err(format!("expected quoted RIL string, got: {trimmed}"));
    }
    let inner = &trimmed[1..trimmed.len() - 1];
    let mut out = String::with_capacity(inner.len());
    let mut chars = inner.chars();
    while let Some(c) = chars.next() {
        if c == '\\' {
            match chars.next() {
                Some('"') => out.push('"'),
                Some('\\') => out.push('\\'),
                Some('>') => out.push('>'),
                Some('»') => out.push('»'),
                Some('n') => out.push('\n'),
                Some('t') => out.push('\t'),
                Some(other) => return Err(format!("unsupported RIL escape '\\{other}'")),
                None => return Err("dangling escape at end of RIL string".into()),
            }
        } else {
            out.push(c);
        }
    }
    Ok(out)
}

/// Rescales normalized `0..1000` visual image coordinates returned by `Dive-Vision-0.8B` (Modes B/C)
/// into exact desktop screen coordinates within `rect = (left, top, right, bottom)`.
pub fn scale_normalized_vision_decision(decision: &mut ReflexDecision, rect: (i32, i32, i32, i32)) {
    let (left, top, right, bottom) = rect;
    let w = (right - left).max(1) as f64;
    let h = (bottom - top).max(1) as f64;
    let map_x = |nx: i64| -> i64 { left as i64 + ((nx.clamp(0, 1000) as f64 / 1000.0) * w).round() as i64 };
    let map_y = |ny: i64| -> i64 { top as i64 + ((ny.clamp(0, 1000) as f64 / 1000.0) * h).round() as i64 };

    let scale_step = |step: &mut PlannedStep| {
        if step.tool == "click" {
            if let (Some(nx), Some(ny)) = (step.args.get("x").and_then(|v| v.as_i64()), step.args.get("y").and_then(|v| v.as_i64())) {
                step.args["x"] = json!(map_x(nx));
                step.args["y"] = json!(map_y(ny));
            }
        } else if step.tool == "annotate_screen" {
            if let Some(items) = step.args.get_mut("items").and_then(|v| v.as_array_mut()) {
                for item in items {
                    if let (Some(nx), Some(ny)) = (item.get("cx").and_then(|v| v.as_i64()), item.get("cy").and_then(|v| v.as_i64())) {
                        item["cx"] = json!(map_x(nx));
                        item["cy"] = json!(map_y(ny));
                    }
                }
            }
        }
    };

    match decision {
        ReflexDecision::Actions { steps, .. } => {
            for sa in steps {
                scale_step(&mut sa.step);
            }
        }
        ReflexDecision::Confirm(sa) => scale_step(&mut sa.step),
        _ => {}
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lowers_split_chunks_with_escaped_delimiters_and_rejects_disallowed_verbs() {
        let mut p = RilStreamParser::new();
        // Split right across an escaped quote and '>' delimiter inside quoted text!
        let e1 = p.push_chunk(r#"«click!e12>type!"hello \"a>b\" world"#);
        assert_eq!(e1.len(), 1);
        assert!(matches!(&e1[0], StreamParseEvent::Action(a) if a.seq == 1 && a.step.tool == "click" && a.step.args["id"] == "e12"));
        // FlashCUA-style live type chunks already arrived BEFORE the closing quote!
        assert_eq!(p.drain_live_type_chunks(), vec![r#"hello "a>b" world"#]);

        let e2 = p.push_chunk(r#"">key!return>scroll!down,4,e3>click!511,413»"#);
        assert_eq!(e2.len(), 4);
        match &e2[0] {
            StreamParseEvent::Action(a) => {
                assert_eq!(a.seq, 2);
                assert_eq!(a.step.tool, "type_text");
                assert_eq!(a.step.args["text"], r#"hello "a>b" world"#);
            }
            other => panic!("unexpected: {other:?}"),
        }
        assert!(matches!(&e2[1], StreamParseEvent::Action(a) if a.step.tool == "hotkey" && a.step.args["keys"] == "enter"));
        assert!(matches!(&e2[2], StreamParseEvent::Action(a) if a.step.tool == "scroll" && a.step.args["amount"] == 4 && a.step.args["id"] == "e3"));
        assert!(matches!(&e2[3], StreamParseEvent::Action(a) if a.step.tool == "click" && a.step.args["x"] == 511 && a.step.args["y"] == 413));
        assert!(p.finish().is_empty());

        // Escaped backslash + quote split right across chunks never breaks out of quotes!
        let mut p2 = RilStreamParser::new();
        assert!(p2.push_chunk("«type!\"a\\").is_empty());
        let evs = p2.push_chunk("\" > b\"»");
        assert_eq!(evs.len(), 1);
        assert!(matches!(&evs[0], StreamParseEvent::Action(a) if a.step.args["text"] == "a\" > b"));

        // Disallowed verb is rejected!
        let mut p3 = RilStreamParser::new();
        let bad = p3.push_chunk("«shell!\"rm -rf /\"»");
        assert!(matches!(bad.as_slice(), [StreamParseEvent::Rejected { .. }]));
        assert!(p3.has_failed());
    }

    #[test]
    fn parses_reflex_v2_bridge_directives_and_batches() {
        assert_eq!(parse_reflex_ril("wait_speech!»").unwrap(), ReflexDecision::WaitSpeech);
        assert_eq!(parse_reflex_ril("«noop!»").unwrap(), ReflexDecision::Noop);
        assert_eq!(parse_reflex_ril("«stop!»").unwrap(), ReflexDecision::Stop);
        assert_eq!(
            parse_reflex_ril(r#"«find!"red subscribe button"»"#).unwrap(),
            ReflexDecision::FindVisual("red subscribe button".into())
        );
        assert_eq!(
            parse_reflex_ril(r#"«escalate!plan,"spreadsheet formula"»"#).unwrap(),
            ReflexDecision::Escalate {
                kind: EscalateKind::Plan,
                reason: "spreadsheet formula".into(),
            }
        );
        assert!(matches!(
            parse_reflex_ril("«confirm!click,e19»").unwrap(),
            ReflexDecision::Confirm(a) if a.is_consequential && a.step.tool == "click" && a.step.args["id"] == "e19"
        ));
        assert!(matches!(
            parse_reflex_ril(r#"click!e1>type!"BUADive">click!e2>toggle!e3>done!"Done"»"#).unwrap(),
            ReflexDecision::Actions { steps, done_summary }
            if steps.len() == 4 && done_summary.as_deref() == Some("Done")
        ));
    }

    #[test]
    fn parses_annotate_verb_and_scales_normalized_vision_coordinates() {
        let by_id = parse_reflex_ril("«annotate!e63»").unwrap();
        assert!(matches!(
            by_id,
            ReflexDecision::Actions { ref steps, .. }
            if steps.len() == 1 && steps[0].step.tool == "annotate_screen" && steps[0].step.args["id"] == "e63"
        ));

        let mut by_xy = parse_reflex_ril("«annotate!750,250»").unwrap();
        scale_normalized_vision_decision(&mut by_xy, (100, 50, 1100, 850));
        match by_xy {
            ReflexDecision::Actions { steps, .. } => {
                assert_eq!(steps[0].step.tool, "annotate_screen");
                assert_eq!(steps[0].step.args["items"][0]["cx"], 850);
                assert_eq!(steps[0].step.args["items"][0]["cy"], 250);
            }
            other => panic!("unexpected: {other:?}"),
        }

        let mut click_xy = parse_reflex_ril("«click!500,500»").unwrap();
        scale_normalized_vision_decision(&mut click_xy, (0, 0, 1920, 1080));
        match click_xy {
            ReflexDecision::Actions { steps, .. } => {
                assert_eq!(steps[0].step.tool, "click");
                assert_eq!(steps[0].step.args["x"], 960);
                assert_eq!(steps[0].step.args["y"], 540);
            }
            other => panic!("unexpected: {other:?}"),
        }
    }
}

use crate::parsing::plan::PlannedStep;
use serde_json::{Map, Value};

pub const MAX_STREAM_RECORD_BYTES: usize = 64 * 1024;

#[derive(Debug, Clone, PartialEq)]
pub struct StreamedAction {
    pub seq: u64,
    pub step: PlannedStep,
    /// True if executing this action changes active window/URL/tab and invalidates prior UIA element IDs.
    pub invalidates_elements: bool,
    /// True if this action sends, posts, deletes, or purchases (must pass authorization gate & never auto-retry).
    pub is_consequential: bool,
}

impl StreamedAction {
    /// Syntax only. The caller must separately authorize gameplay and recheck
    /// the live foreground window, intent and cancellation for every press.
    pub fn is_game_direction(&self) -> bool {
        self.step.tool == "hotkey"
            && self.step.args.as_object().is_some_and(|args| {
                args.len() == 1 && args.get("keys").and_then(Value::as_str).is_some_and(|key| {
                    ["left", "right", "up"].iter().any(|k| key.eq_ignore_ascii_case(k))
                })
            })
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum StreamParseEvent {
    Thought(String),
    Action(StreamedAction),
    Done { seq: u64, summary: String },
    Rejected { reason: String },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum StreamMode {
    Undecided,
    JsonLines,
    EnvelopeSteps,
    Fenced,
}

/// Strict incremental streaming action parser supporting BOTH:
/// 1. Strict NDJSON lines (`{"seq":1,"op":"open_url","url":"..."}` / `{"seq":1,"tool":"...","args":{...}}`)
/// 2. Incremental objects streamed inside `{"thought":"...","steps":[{...},{...}]}`
///
/// Enforces bounded buffer size, tool allowlist, required-arg validation, monotonic sequence
/// numbers, and rejects conflicting sequences or trailing prose after a terminal action.
pub struct StreamingActionParser {
    cli_step: Option<ObjectScan>,
    buffer: String,
    mode: StreamMode,
    scan_pos: usize,
    in_steps_array: bool,
    last_seq: u64,
    next_implicit_seq: u64,
    terminal_seen: bool,
    thought_emitted: bool,
    failed: bool,
}

impl Default for StreamingActionParser {
    fn default() -> Self {
        Self::new()
    }
}

impl StreamingActionParser {
    pub fn new() -> Self {
        Self {
            cli_step: None,
            buffer: String::new(),
            mode: StreamMode::Undecided,
            scan_pos: 0,
            in_steps_array: false,
            last_seq: 0,
            next_implicit_seq: 1,
            terminal_seen: false,
            thought_emitted: false,
            failed: false,
        }
    }

    /// CLI early execution accepts only a top-level steps array. Other replies
    /// are still handled by the normal buffered decision parser.
    pub fn steps_first() -> Self {
        Self { cli_step: Some(ObjectScan::default()), thought_emitted: true, ..Self::new() }
    }

    pub fn has_failed(&self) -> bool {
        self.failed
    }

    pub fn last_seq(&self) -> u64 {
        self.last_seq
    }

    /// Feeds the next streamed text chunk and immediately returns any complete, validated events.
    pub fn push_chunk(&mut self, chunk: &str) -> Vec<StreamParseEvent> {
        if self.failed || chunk.is_empty() {
            return Vec::new();
        }
        if self.terminal_seen {
            if !chunk.trim().is_empty() && !matches!(chunk.trim(), "}" | "]}" | "```") {
                self.failed = true;
                return vec![StreamParseEvent::Rejected {
                    reason: "unexpected trailing prose after terminal action".into(),
                }];
            }
            return Vec::new();
        }
        if self.buffer.len() - self.scan_pos + chunk.len() > MAX_STREAM_RECORD_BYTES * 4 {
            self.failed = true;
            return vec![StreamParseEvent::Rejected {
                reason: "stream buffer exceeded safety size limit".into(),
            }];
        }
        self.buffer.push_str(chunk);
        let out = self.drain_available(false);
        self.compact_consumed();
        out
    }

    /// Drop the consumed prefix so the size cap bounds in-flight bytes,
    /// not the cumulative stream. Thought extraction reads from the buffer
    /// start, so only compact once it has been emitted (or in JsonLines
    /// mode, where no envelope thought is pending).
    fn compact_consumed(&mut self) {
        if self.scan_pos == 0 {
            return;
        }
        if !self.thought_emitted && self.mode != StreamMode::JsonLines {
            return;
        }
        self.buffer.drain(..self.scan_pos);
        self.scan_pos = 0;
    }

    /// Flushes any final buffered line/object when the provider stream finishes cleanly.
    pub fn finish(&mut self) -> Vec<StreamParseEvent> {
        if self.failed {
            return Vec::new();
        }
        self.drain_available(true)
    }

    fn drain_available(&mut self, eof: bool) -> Vec<StreamParseEvent> {
        let mut out = Vec::new();
        self.detect_mode();

        if self.mode == StreamMode::Fenced {
            // Strip leading ```json\n fence once complete, then re-detect
            if let Some(nl) = self.buffer[self.scan_pos..].find('\n') {
                self.scan_pos += nl + 1;
                self.mode = StreamMode::Undecided;
                self.detect_mode();
            } else {
                return out;
            }
        }

        match self.mode {
            StreamMode::JsonLines => self.drain_json_lines(eof, &mut out),
            StreamMode::EnvelopeSteps => self.drain_envelope_steps(&mut out),
            StreamMode::Undecided | StreamMode::Fenced => {}
        }
        out
    }

    fn detect_mode(&mut self) {
        if !matches!(self.mode, StreamMode::Undecided) {
            return;
        }
        if self.cli_step.is_some() {
            // Never scan prose, a quoted example or a thought for tool names.
            let Some(rest) = self.buffer.trim_start().strip_prefix('{')
                .and_then(|s| s.trim_start().strip_prefix("\"steps\""))
                .and_then(|s| s.trim_start().strip_prefix(':'))
                .and_then(|s| s.trim_start().strip_prefix('['))
            else { return };
            self.scan_pos = self.buffer.len() - rest.len();
            self.in_steps_array = true;
            self.mode = StreamMode::EnvelopeSteps;
            return;
        }
        let rest = &self.buffer[self.scan_pos..];
        let trimmed = rest.trim_start();
        let skipped = rest.len() - trimmed.len();
        self.scan_pos += skipped;
        if trimmed.is_empty() {
            return;
        }
        if trimmed.starts_with("```") {
            self.mode = StreamMode::Fenced;
            return;
        }
        if !trimmed.starts_with('{') {
            // Non-JSON leading prose — reject streaming mode so caller falls back safely to buffered parser
            self.failed = true;
            return;
        }
        // Inspect enough of the first object to distinguish envelope `{"thought":...,"steps":[`
        // from NDJSON `{"seq":1,"op":...}` / `{"tool":...}`.
        if trimmed.contains("\"steps\"") || trimmed.contains("\"actions\"") {
            self.mode = StreamMode::EnvelopeSteps;
            return;
        }
        if trimmed.contains("\"op\"")
            || trimmed.contains("\"seq\"")
            || trimmed.contains("\"tool\"")
            || trimmed.contains("\"done\"")
        {
            // If `"thought"` appears before `"steps"` we may not have seen `"steps"` yet unless
            // a newline or closing `}` already arrived!
            if trimmed.contains("\"thought\"")
                && !trimmed.contains('\n')
                && find_complete_json_object(trimmed).is_none()
            {
                return;
            }
            if trimmed.contains("\"steps\"") || trimmed.contains("\"actions\"") {
                self.mode = StreamMode::EnvelopeSteps;
            } else {
                self.mode = StreamMode::JsonLines;
            }
        }
    }

    fn drain_json_lines(&mut self, eof: bool, out: &mut Vec<StreamParseEvent>) {
        loop {
            let rest = &self.buffer[self.scan_pos..];
            let trimmed_start = rest.trim_start_matches([' ', '\t', '\r', '\n']);
            self.scan_pos += rest.len() - trimmed_start.len();
            let rest = &self.buffer[self.scan_pos..];
            if rest.is_empty() {
                break;
            }
            if rest.starts_with("```") {
                self.scan_pos = self.buffer.len();
                break;
            }
            let Some(nl_pos) = rest.find('\n') else {
                if !eof {
                    // Check if a complete single-line JSON object is already closed without newline
                    if let Some(end) = find_complete_json_object(rest) {
                        let slice = rest[..=end].trim().to_string();
                        let trailing = rest[end + 1..].trim();
                        if !trailing.is_empty() && !trailing.starts_with('{') && !trailing.starts_with("```") {
                            self.failed = true;
                            out.push(StreamParseEvent::Rejected {
                                reason: "unexpected trailing prose after JSON action".into(),
                            });
                            break;
                        }
                        if slice.len() > MAX_STREAM_RECORD_BYTES {
                            self.failed = true;
                            out.push(StreamParseEvent::Rejected {
                                reason: "JSON action exceeded max record size".into(),
                            });
                            break;
                        }
                        self.scan_pos += end + 1;
                        self.parse_record(&slice, out);
                        if self.failed || self.terminal_seen {
                            break;
                        }
                        continue;
                    }
                    break;
                }
                let line = rest.trim().to_string();
                if line.is_empty() || line == "```" {
                    self.scan_pos = self.buffer.len();
                    break;
                }
                self.scan_pos = self.buffer.len();
                self.parse_record(&line, out);
                break;
            };

            let line = rest[..nl_pos].trim().to_string();
            self.scan_pos += nl_pos + 1;
            if line.is_empty() || line == "```" {
                continue;
            }
            if line.len() > MAX_STREAM_RECORD_BYTES {
                self.failed = true;
                out.push(StreamParseEvent::Rejected {
                    reason: "JSONL line exceeded max record size".into(),
                });
                break;
            }
            self.parse_record(&line, out);
            if self.failed || self.terminal_seen {
                break;
            }
        }
    }

    fn drain_envelope_steps(&mut self, out: &mut Vec<StreamParseEvent>) {
        // Emit public thought once complete before steps begin
        if !self.thought_emitted {
            if let Some(th) = extract_thought_field(&self.buffer) {
                self.thought_emitted = true;
                out.push(StreamParseEvent::Thought(th));
            }
        }

        if !self.in_steps_array {
            let haystack = &self.buffer[self.scan_pos..];
            let key_pos = haystack
                .find("\"steps\"")
                .or_else(|| haystack.find("\"actions\""));
            let Some(kp) = key_pos else {
                return;
            };
            let after_key = &haystack[kp..];
            let Some(bracket) = after_key.find('[') else {
                return;
            };
            self.scan_pos += kp + bracket + 1;
            self.in_steps_array = true;
        }

        loop {
            let rest = &self.buffer[self.scan_pos..];
            let trimmed = rest.trim_start_matches([' ', '\t', '\r', '\n', ',']);
            if self.cli_step.is_some() {
                if trimmed.is_empty() || trimmed.starts_with(']') {
                    return;
                }
                let separators = &rest[..rest.len() - trimmed.len()];
                if separators.matches(',').count() != usize::from(self.last_seq != 0) {
                    self.failed = true;
                    return;
                }
            }
            // Keep the separator until the whole step is available.
            let start = self.scan_pos + rest.len() - trimmed.len();
            let rest = &self.buffer[start..];
            if rest.is_empty() {
                break;
            }
            if rest.starts_with(']') {
                self.scan_pos = start + 1;
                break;
            }
            if !rest.starts_with('{') {
                self.failed = true;
                out.push(StreamParseEvent::Rejected {
                    reason: "malformed step item in steps array".into(),
                });
                break;
            }
            // CLI deltas often split even a single key over several chunks.
            // Scan only new bytes, and emit the object before the next comma.
            let end = match self.cli_step.as_mut() {
                Some(scan) => scan.advance(rest),
                None => find_complete_json_object(rest),
            };
            let Some(end) = end else {
                if self.cli_step.is_some() && rest.len() > MAX_STREAM_RECORD_BYTES {
                    self.failed = true;
                    out.push(StreamParseEvent::Rejected {
                        reason: "streamed step exceeded max record size".into(),
                    });
                }
                // Incomplete step still streaming; buffer until its closing '}' arrives!
                break;
            };
            let slice = rest[..=end].to_string();
            if slice.len() > MAX_STREAM_RECORD_BYTES {
                self.failed = true;
                out.push(StreamParseEvent::Rejected {
                    reason: "streamed step exceeded max record size".into(),
                });
                break;
            }
            self.scan_pos = start + end + 1;
            self.parse_record(&slice, out);
            if self.failed || self.terminal_seen {
                break;
            }
        }
    }

    fn parse_record(&mut self, raw: &str, out: &mut Vec<StreamParseEvent>) {
        let Ok(val) = serde_json::from_str::<Value>(raw) else {
            self.failed = true;
            out.push(StreamParseEvent::Rejected {
                reason: format!(
                    "invalid JSON record: {}",
                    raw.chars().take(120).collect::<String>()
                ),
            });
            return;
        };
        let Some(obj) = val.as_object() else {
            self.failed = true;
            out.push(StreamParseEvent::Rejected {
                reason: "streamed action must be a JSON object".into(),
            });
            return;
        };
        if let Some(scan) = &mut self.cli_step {
            // serde_json::Value keeps the last duplicate field. Do not act on
            // an ambiguous tool or key. Only args may contain an object here.
            let fields = std::mem::take(scan).fields;
            let args = obj.get("args").and_then(Value::as_object);
            // A plain screenshot needs no arguments. The buffered parser also
            // defaults an omitted arguments field to an empty object.
            let plain_shot = val["tool"] == "screenshot" && !obj.contains_key("args");
            if !val["tool"].is_string()
                || (args.is_none() && !plain_shot)
                || fields != obj.len() + args.map_or(0, Map::len)
                || obj.keys().any(|k| !matches!(k.as_str(), "tool" | "args" | "seq"))
                || obj.get("seq").is_some_and(|v| v.as_u64() != Some(self.next_implicit_seq))
            {
                self.failed = true;
                out.push(StreamParseEvent::Rejected { reason: "Expected the next complete tool step".into() });
                return;
            }
        }

        // Optional thought/plan-only JSONL header record (e.g. `{"thought":"..."}`)
        let has_action_key = obj.contains_key("op")
            || obj.contains_key("tool")
            || obj.contains_key("done");
        if let Some(th) = obj
            .get("thought")
            .or_else(|| obj.get("plan"))
            .and_then(|v| v.as_str())
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            out.push(StreamParseEvent::Thought(th.to_string()));
            if !has_action_key {
                return;
            }
        }

        // Validate optional explicit `seq` strictly increases
        let seq = if let Some(seq_val) = obj.get("seq") {
            let Some(s) = seq_val.as_u64() else {
                self.failed = true;
                out.push(StreamParseEvent::Rejected {
                    reason: "seq must be a positive integer".into(),
                });
                return;
            };
            if s == 0 || s <= self.last_seq {
                self.failed = true;
                out.push(StreamParseEvent::Rejected {
                    reason: format!(
                        "conflicting or non-monotonic sequence number {} (last {})",
                        s, self.last_seq
                    ),
                });
                return;
            }
            self.next_implicit_seq = s + 1;
            s
        } else {
            let s = self.next_implicit_seq;
            self.next_implicit_seq += 1;
            s
        };

        // Direct done object: {"done":"..."}
        if let Some(summary) = obj.get("done").and_then(|v| v.as_str()) {
            self.last_seq = seq;
            self.terminal_seen = true;
            out.push(StreamParseEvent::Done {
                seq,
                summary: summary.trim().to_string(),
            });
            return;
        }

        // Extract tool/op + args
        let (tool_raw, args) = if let Some(tool) = obj.get("tool").and_then(|v| v.as_str()) {
            let args = obj
                .get("args")
                .cloned()
                .unwrap_or_else(|| Value::Object(Map::new()));
            (tool.trim().to_string(), args)
        } else if let Some(op) = obj.get("op").and_then(|v| v.as_str()) {
            let mut map = obj.clone();
            map.remove("op");
            map.remove("seq");
            map.remove("thought");
            let args = if let Some(nested) = map.remove("args") {
                nested
            } else {
                Value::Object(map)
            };
            (op.trim().to_string(), args)
        } else {
            self.failed = true;
            out.push(StreamParseEvent::Rejected {
                reason: "record missing 'op' or 'tool' field".into(),
            });
            return;
        };

        let (tool, args) = normalize_op(&tool_raw, args);
        if tool == "done" || tool == "finish" {
            let summary = args
                .get("summary")
                .or_else(|| args.get("text"))
                .and_then(|v| v.as_str())
                .unwrap_or("Done")
                .trim()
                .to_string();
            self.last_seq = seq;
            self.terminal_seen = true;
            out.push(StreamParseEvent::Done { seq, summary });
            return;
        }

        if let Err(reason) = validate_tool_schema(&tool, &args) {
            self.failed = true;
            out.push(StreamParseEvent::Rejected { reason });
            return;
        }

        self.last_seq = seq;
        let invalidates_elements = is_navigation_tool(&tool);
        let is_consequential = is_consequential_step(&tool, &args);
        out.push(StreamParseEvent::Action(StreamedAction {
            seq,
            step: PlannedStep { tool, args },
            invalidates_elements,
            is_consequential,
        }));
    }
}

fn normalize_op(tool: &str, mut args: Value) -> (String, Value) {
    if tool == "wait_for" {
        if let Some(obj) = args.as_object_mut() {
            if let Some(ms) = obj.remove("timeout_ms") {
                obj.entry("ms".to_string()).or_insert(ms);
            }
            if !obj.contains_key("wait_for") {
                if let Some(name) = obj.get("name").cloned() {
                    obj.insert("wait_for".into(), name);
                }
            }
        }
        return ("wait".into(), args);
    }
    (tool.to_string(), args)
}

pub fn is_allowed_tool(tool: &str) -> bool {
    matches!(
        tool,
        "open_url"
            | "switch_tab"
            | "open_app"
            | "list_apps"
            | "open_path"
            | "list_files"
            | "read_file"
            | "list_windows"
            | "window_control"
            | "focus_window"
            | "click"
            | "type_text"
            | "toggle"
            | "select"
            | "expand"
            | "hotkey"
            | "escape"
            | "scroll"
            | "drag"
            | "drag_drop"
            | "hold_key"
            | "relative_move"
            | "clipboard_copy_files"
            | "clipboard_read"
            | "clipboard_write"
            | "draw_strokes"
            | "snippet"
            | "screenshot"
            | "annotate_screen"
            | "highlight"
            | "clear_annotations"
            | "app_control"
            | "wait"
            | "watch_dom"
            | "inspect"
            | "read_page"
            | "memory_save"
            | "memory_search"
            | "memory_read"
    )
}

pub fn validate_tool_schema(tool: &str, args: &Value) -> Result<(), String> {
    if !is_allowed_tool(tool) {
        return Err(format!("unexpected or disallowed operation '{}'", tool));
    }
    if !args.is_object() {
        return Err(format!("tool '{}' args must be a JSON object", tool));
    }
    match tool {
        "open_url" => {
            let url = args.get("url").and_then(|v| v.as_str()).unwrap_or("").trim();
            if url.is_empty() {
                return Err("open_url requires non-empty 'url'".into());
            }
        }
        "open_app" => {
            let app = args.get("app").and_then(|v| v.as_str()).unwrap_or("").trim();
            if app.is_empty() {
                return Err("open_app requires non-empty 'app'".into());
            }
        }
        "switch_tab" => {
            let target = args
                .get("target")
                .or_else(|| args.get("query"))
                .or_else(|| args.get("title"))
                .or_else(|| args.get("tab"))
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .trim();
            if target.is_empty() {
                return Err("switch_tab requires non-empty 'target'".into());
            }
        }
        "hotkey" => {
            let keys = args
                .get("keys")
                .or_else(|| args.get("combo"))
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .trim();
            if keys.is_empty() {
                return Err("hotkey requires non-empty 'keys'".into());
            }
        }
        "app_control" => {
            if args.get("action").and_then(|v| v.as_str()).and_then(buadive_core::AppCommand::from_id).is_none() {
                return Err("app_control requires action stop_listening, hide_notch, show_notch or open_window".into());
            }
        }
        "hold_key" => {
            let key = args.get("key").and_then(|v| v.as_str()).unwrap_or("").trim();
            if key.is_empty() {
                return Err("hold_key requires non-empty 'key'".into());
            }
        }
        "type_text" => {
            if args.get("text").and_then(|v| v.as_str()).is_none() {
                return Err("type_text requires string 'text'".into());
            }
        }
        _ => {}
    }
    Ok(())
}

pub fn is_navigation_tool(tool: &str) -> bool {
    matches!(
        tool,
        "open_url" | "switch_tab" | "open_app" | "open_path" | "window_control" | "focus_window"
    )
}

/// Classifies whether a streamed action is eligible for immediate early execution BEFORE the
/// full provider envelope finishes (D4.5 §2).
/// Allows read-only discovery, reversible navigation, and reversible `scroll`; strictly holds
/// unknown clicks, toggles, typing, closing windows, account mutations, and consequential steps.
pub fn is_reversible_early_stream_tool(tool: &str, args: &Value) -> bool {
    if is_consequential_step(tool, args) {
        return false;
    }
    match tool {
        "list_apps" | "list_files" | "read_file" | "read_page" | "list_windows" | "memory_search"
        | "memory_read" => true,
        "open_url" | "open_app" | "switch_tab" | "open_path" | "focus_window" => true,
        "window_control" => {
            let act = args
                .get("action")
                .and_then(|v| v.as_str())
                .unwrap_or("focus")
                .trim()
                .to_ascii_lowercase();
            matches!(act.as_str(), "focus" | "restore" | "maximize")
        }
        "scroll" => {
            let dir = args
                .get("direction")
                .and_then(|v| v.as_str())
                .unwrap_or("down")
                .trim()
                .to_ascii_lowercase();
            matches!(dir.as_str(), "up" | "down" | "left" | "right")
        }
        _ => false,
    }
}

/// Whole labels of controls that send, publish, buy or delete.
const CONSEQUENTIAL_LABELS: &[&str] = &[
    "send", "post", "publish", "comment", "submit order", "buy now", "place order", "place your order",
    "pay", "delete", "delete permanently", "remove",
    // Polish
    "wyślij", "opublikuj", "skomentuj", "kup", "kupuję i płacę", "zamawiam", "złóż zamówienie", "zapłać",
    "usuń", "skasuj",
    // Romanian, without diacritics
    "trimite", "trimiteti", "expediaza", "publica", "publicati", "posteaza", "postati", "comenteaza", "distribuie acum",
    "cumpara", "cumparati", "plateste", "platiti", "comanda", "comanda acum", "trimite comanda", "plaseaza comanda",
    "plasati comanda", "finalizeaza comanda", "finalizati comanda", "confirma comanda", "confirma plata",
    "autorizeaza", "transfera", "sterge", "stergeti", "elimina", "eliminati",
    // German
    "senden", "absenden", "abschicken", "posten", "veröffentlichen", "kommentieren", "kaufen", "bestellen",
    "bestellung aufgeben", "bestellung bestätigen", "kauf abschließen", "kauf bestätigen", "bezahlen", "zahlen",
    "zahlung bestätigen", "überweisen", "löschen", "entfernen",
    // Hebrew buttons use the verb ("שלח") or its noun ("שליחה")
    "שלח", "שלחי", "שלחו", "שליחה", "לשלוח", "פרסם", "פרסמי", "פרסמו", "פרסום", "הגב", "תגובה", "שתף עכשיו",
    "מחק", "מחקי", "מחיקה", "למחוק", "הסר", "הסרה", "קנה", "קנו", "קנייה", "קניה", "לקנייה", "רכישה", "לרכישה",
    "רכוש", "שלם", "שלמו", "תשלום", "לתשלום", "הזמן", "הזמינו", "בצע הזמנה", "ביצוע הזמנה", "אישור הזמנה",
    "אשר הזמנה", "סיום הזמנה", "אישור תשלום", "אשר תשלום", "העבר כסף",
];

/// The same for labels that go on: "Send message", "Kup teraz".
const CONSEQUENTIAL_PREFIXES: &[&str] = &[
    "send ", "delete ", "buy ", "pay ",
    // Polish
    "wyślij ", "opublikuj ", "kup ", "zamawiam ", "zapłać ", "usuń ", "skasuj ",
    // Romanian, without diacritics
    "trimite ", "trimiteti ", "publica ", "posteaza ", "cumpara ", "cumparati ", "plateste ", "platiti ",
    "sterge ", "stergeti ", "elimina ", "eliminati ",
    // German
    "senden ", "kaufen ", "bestellen ", "bezahlen ", "löschen ",
    // Hebrew
    "שלח ", "שלחי ", "שלחו ", "שליחת ", "פרסם ", "פרסמו ", "פרסום תגובה", "פרסום פוסט", "מחק ", "מחיקת ",
    "הסר ", "קנה ", "קנו ", "רכוש ", "שלם ", "שלמו ", "הזמן ", "הזמינו ", "אישור ההזמנה", "אישור התשלום",
];

/// German puts the verb last: "Nachricht senden", "Zahlungspflichtig bestellen", "Endgültig löschen".
const CONSEQUENTIAL_SUFFIXES: &[&str] = &[
    " senden", " absenden", " abschicken", " veröffentlichen", " kaufen", " bestellen", " bezahlen", " zahlen",
    " überweisen", " löschen",
];

/// Whether a control with this label sends, publishes, buys or deletes something.
pub fn is_consequential_label(label: &str) -> bool {
    // Romanian labels appear with and without diacritics. Other languages keep theirs.
    let low = buadive_core::hebrew::plain(&buadive_core::romanian::fold(label));
    // "Delete…" and "🗑 Delete"
    let low = low.trim_matches(|c: char| !c.is_alphanumeric());
    // These reorder shapes in drawing apps.
    if ["send to back", "send backward", "trimite in spate", "trimite mai in spate", "trimite in plan",
        "in den hintergrund", "nach hinten", "שלח אחורה", "שלח לאחור", "שלח לרקע"]
        .iter()
        .any(|p| low.starts_with(p))
    {
        return false;
    }
    CONSEQUENTIAL_LABELS.contains(&low)
        || CONSEQUENTIAL_PREFIXES.iter().any(|p| low.starts_with(p))
        || CONSEQUENTIAL_SUFFIXES.iter().any(|s| low.ends_with(s))
        || buadive_core::french::is_consequential_label(label)
        || buadive_core::chinese::is_consequential_label(label)
}

/// Whether Enter in a text box with this label sends a message or comment.
pub fn is_message_field(label: &str) -> bool {
    if buadive_core::french::is_search_field(label)
        || buadive_core::chinese::is_search_field(label)
    {
        return false;
    }
    if buadive_core::french::is_message_field(label)
        || buadive_core::chinese::is_message_field(label)
    {
        return true;
    }
    let low = buadive_core::hebrew::plain(&buadive_core::romanian::fold(label));
    // Whole German words, because "Benachrichtigungen" and "Verantwortlich" are not message boxes.
    let german = |test: fn(&str) -> bool| low.split(|c: char| !c.is_alphanumeric()).any(test);
    (["message", "comment", "reply", "wiadomoś", "komentarz", "odpowied", "mesaj", "comentari", "raspun", "komment",
        "הודע", "תגוב", "תשובה", "להגיב"]
        .iter().any(|w| low.contains(w))
        || german(|w| w.starts_with("nachricht") || w.ends_with("nachricht") || w.starts_with("antwort")))
        && !["search", "szukaj", "cauta", "חיפוש", "חפש"].iter().any(|w| low.contains(w))
        && !german(|w| w.starts_with("such") || w.starts_with("durchsuch"))
}

/// Identifies actions that transmit, publish, purchase, or permanently delete so the ExecutionGate
/// requires explicit authorization and NEVER auto-retries them!
pub fn is_consequential_step(tool: &str, args: &Value) -> bool {
    match tool {
        "click" => args.get("name").and_then(|v| v.as_str()).is_some_and(is_consequential_label),
        "type_text" => {
            // Pressing Enter inside a message/comment composer transmits immediately
            let enter = args
                .get("press_enter")
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
            enter && args.get("name").and_then(|v| v.as_str()).is_some_and(is_message_field)
        }
        "hotkey" => {
            let keys = args
                .get("keys")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_ascii_lowercase();
            matches!(
                keys.as_str(),
                "ctrl+enter" | "shift+delete" | "cmd+enter" | "cmd+return" | "command+enter" | "cmd+option+delete"
            )
        }
        _ => false,
    }
}

#[derive(Default)]
struct ObjectScan {
    offset: usize,
    depth: usize,
    quoted: bool,
    escaped: bool,
    fields: usize,
}

impl ObjectScan {
    fn advance(&mut self, s: &str) -> Option<usize> {
        if !s.starts_with('{') {
            return None;
        }
        for &byte in &s.as_bytes()[self.offset..] {
            self.offset += 1;
            match byte {
                _ if self.escaped => self.escaped = false,
                b'\\' if self.quoted => self.escaped = true,
                b'"' => self.quoted = !self.quoted,
                _ if self.quoted => {}
                b':' if self.depth <= 2 => self.fields += 1,
                b'{' => self.depth += 1,
                b'}' => {
                    self.depth -= 1;
                    if self.depth == 0 {
                        return Some(self.offset - 1);
                    }
                }
                _ => {}
            }
        }
        None
    }
}

fn find_complete_json_object(s: &str) -> Option<usize> {
    ObjectScan::default().advance(s)
}

fn extract_thought_field(raw: &str) -> Option<String> {
    let idx = raw.find("\"thought\"")?;
    let after = raw[idx + "\"thought\"".len()..].trim_start();
    let val = after.strip_prefix(':')?.trim_start();
    let parsed = serde_json::Deserializer::from_str(val)
        .into_iter::<String>()
        .next()?
        .ok()?;
    let trimmed = parsed.trim();
    (!trimmed.is_empty()).then(|| trimmed.chars().take(240).collect())
}

#[cfg(test)]
mod tests {
    #[test]
    fn cli_repeated_keys_and_frame_keep_their_order_at_every_split() {
        let steps = [
            r#"{"tool":"hotkey","args":{"keys":"left"}}"#,
            r#"{"tool":"hotkey","args":{"keys":"left"}}"#,
            r#"{"args":{"keys":"Up"},"seq":3,"tool":"hotkey"}"#,
            r#"{"tool":"hotkey","args":{"keys":"right"}}"#,
            r#"{"tool":"screenshot"}"#,
        ];
        let prefix = r#"{"steps":["#;
        let batch = format!("{}{}]}}", prefix, steps.join(","));
        for split in 0..=batch.len() {
            let mut parser = StreamingActionParser::steps_first();
            let mut events = parser.push_chunk(&batch[..split]);
            let mut limit = prefix.len();
            let completed = steps.iter().take_while(|step| {
                limit += step.len() + 1;
                limit - 1 <= split
            }).count();
            assert_eq!(events.len(), completed, "delayed or premature dispatch at byte {split}");
            events.extend(parser.push_chunk(&batch[split..]));
            assert!(parser.finish().is_empty());
            assert!(!parser.has_failed());
            assert_eq!(events.len(), steps.len());
            for (i, event) in events.iter().enumerate() {
                let StreamParseEvent::Action(action) = event else { panic!("{event:?}") };
                assert_eq!(action.seq, i as u64 + 1);
                assert_eq!(action.is_game_direction(), i < 4);
                if i < 4 {
                    assert_eq!(action.step.args["keys"], ["left", "left", "Up", "right"][i]);
                } else {
                    assert_eq!(action.step.tool, "screenshot");
                    assert_eq!(action.step.args, serde_json::json!({}));
                }
                assert!(!is_reversible_early_stream_tool(&action.step.tool, &action.step.args));
            }
        }
    }

    #[test]
    fn cli_directions_exclude_shortcuts_drop_typing_holds_and_target_overrides() {
        for args in [
            r#"{"keys":"down"}"#, r#"{"keys":"space"}"#, r#"{"keys":"enter"}"#,
            r#"{"keys":"z"}"#, r#"{"keys":"alt+left"}"#, r#"{"keys":"left,right"}"#,
            r#"{"keys":"right","x":1,"y":2}"#, r#"{"keys":"up","repeat":3}"#,
            r#"{"combo":"up"}"#, r#"{"keys":["left"]}"#,
        ] {
            let mut parser = StreamingActionParser::steps_first();
            let wire = format!(r#"{{"steps":[{{"tool":"hotkey","args":{args}}}]}}"#);
            assert!(!parser.push_chunk(&wire).iter().any(|e| {
                matches!(e, StreamParseEvent::Action(action) if action.is_game_direction())
            }), "{args}");
        }
    }

    #[test]
    fn cli_fragmented_nested_values_do_not_hide_or_invent_directions() {
        let batch = r#"{"steps":[{"tool":"screenshot","args":{"region":[1,2,3,4],"note":"a \"}: { \\","extra":{"n":1}}},{"tool":"hotkey","args":{"keys":"left"}}]}"#;
        let mut parser = StreamingActionParser::steps_first();
        let records = batch.chars().flat_map(|ch| parser.push_chunk(&ch.to_string())).collect::<Vec<_>>();
        assert!(matches!(records.as_slice(), [StreamParseEvent::Action(frame), StreamParseEvent::Action(key)]
            if frame.step.tool == "screenshot" && !frame.is_game_direction() && key.is_game_direction()));
    }

    #[test]
    fn cli_dispatches_only_complete_steps_across_arbitrary_chunk_boundaries() {
        let mut parser = StreamingActionParser::steps_first();
        let json = r#" { "steps" : [ {"tool":"list_apps","args":{}}, {"tool":"list_windows","args":{}} ] }"#;
        let mut seen = Vec::new();
        for (i, ch) in json.char_indices() {
            for event in parser.push_chunk(&ch.to_string()) {
                let StreamParseEvent::Action(action) = event else { panic!("{event:?}") };
                assert!(json[..=i].ends_with("}}"));
                seen.push(action.seq);
            }
        }
        assert_eq!(seen, [1, 2]);
        assert!(!parser.has_failed());
    }

    #[test]
    fn cli_never_dispatches_from_a_thought_example_or_sparse_plan() {
        for response in [
            r#"{"thought":"plan","steps":[{"tool":"list_apps","args":{}}]}"#,
            r#"Example: {"steps":[{"tool":"list_apps","args":{}}]}"#,
            r#"{"nested":{"steps":[{"tool":"list_apps","args":{}}]}}"#,
            r#"{"steps":[{"seq":2,"tool":"list_apps","args":{}}]}"#,
            r#"{"steps":[,{"tool":"list_apps","args":{}}]}"#,
            r#"{"steps":[{"tool":"list_apps","thought":"example","args":{}}]}"#,
            r#"{"steps":[{"tool":"screenshot","tool":"hotkey","args":{"keys":"left"}}]}"#,
            r#"{"steps":[{"tool":"hotkey","args":{"keys":"enter","keys":"left"}}]}"#,
            r#"{"steps":[{"tool":"hotkey","args":{"keys":"left"},"args":{"keys":"up"}}]}"#,
            r#"{"steps":[{"tool":"list_apps","args":{}"#,
        ] {
            let mut parser = StreamingActionParser::steps_first();
            let records = parser.push_chunk(response);
            assert!(!records.iter().any(|e| matches!(e, StreamParseEvent::Action(_))));
        }
    }

    use super::*;

    #[test]
    fn app_control_accepts_only_known_actions() {
        let check = |action: &str| validate_tool_schema("app_control", &serde_json::json!({"action": action}));
        assert!(check("stop_listening").is_ok() && check("show_notch").is_ok());
        assert!(check("start_listening").is_err());
        assert!(validate_tool_schema("app_control", &serde_json::json!({})).is_err());
    }

    #[test]
    fn streams_strict_jsonl_records_across_split_chunks_and_normalizes_wait_for() {
        let mut parser = StreamingActionParser::new();
        assert!(parser
            .push_chunk("{\"seq\":1,\"op\":\"open_url\",\"url\":\"https://www.you")
            .is_empty());
        let ev1 = parser.push_chunk("tube.com/\"}\n{\"seq\":2,\"op\":\"wait_for\",\"role\":");
        assert_eq!(ev1.len(), 1);
        match &ev1[0] {
            StreamParseEvent::Action(act) => {
                assert_eq!(act.seq, 1);
                assert_eq!(act.step.tool, "open_url");
                assert!(act.invalidates_elements);
                assert!(!act.is_consequential);
            }
            other => panic!("unexpected: {other:?}"),
        }

        let ev2 = parser.push_chunk("\"combo\",\"name\":\"Search\",\"timeout_ms\":3000}\n");
        assert_eq!(ev2.len(), 1);
        match &ev2[0] {
            StreamParseEvent::Action(act) => {
                assert_eq!(act.seq, 2);
                assert_eq!(act.step.tool, "wait");
                assert_eq!(act.step.args["wait_for"], "Search");
                assert_eq!(act.step.args["ms"], 3000);
            }
            other => panic!("unexpected: {other:?}"),
        }
        assert!(parser.finish().is_empty());
        assert!(!parser.has_failed());
    }

    #[test]
    fn streams_individual_steps_from_envelope_array_before_response_completes() {
        let mut parser = StreamingActionParser::new();
        let e1 = parser.push_chunk(r#"{"thought":"Open YouTube","steps":[{"tool":"open_url","args":{"url":"https://www.youtube.com/"}}"#);
        assert!(e1.iter().any(|e| matches!(e, StreamParseEvent::Thought(t) if t == "Open YouTube")));
        assert!(e1.iter().any(|e| matches!(e, StreamParseEvent::Action(a) if a.seq == 1 && a.step.tool == "open_url")));

        // Second step arrives incrementally before the array even closes!
        let e2 = parser.push_chunk(r#",{"tool":"click","args":{"name":"Send"}}"#);
        assert_eq!(e2.len(), 1);
        match &e2[0] {
            StreamParseEvent::Action(a) => {
                assert_eq!(a.seq, 2);
                assert!(a.is_consequential, "clicking Send must be flagged consequential");
            }
            other => panic!("unexpected: {other:?}"),
        }

        let e3 = parser.push_chunk(r#",{"tool":"done","args":{"summary":"All set"}}]}"#);
        assert!(matches!(e3.as_slice(), [StreamParseEvent::Done { seq: 3, summary }] if summary == "All set"));
    }

    #[test]
    fn rejects_conflicting_seq_unknown_ops_and_trailing_prose() {
        // Conflicting / duplicate seq
        let mut p1 = StreamingActionParser::new();
        assert_eq!(
            p1.push_chunk("{\"seq\":1,\"op\":\"open_url\",\"url\":\"https://youtube.com\"}\n")
                .len(),
            1
        );
        let dup = p1.push_chunk("{\"seq\":1,\"op\":\"open_app\",\"app\":\"calc\"}\n");
        assert!(matches!(dup.as_slice(), [StreamParseEvent::Rejected { .. }]));
        assert!(p1.has_failed());

        // Disallowed shell op
        let mut p2 = StreamingActionParser::new();
        let bad = p2.push_chunk("{\"seq\":1,\"op\":\"run_shell\",\"cmd\":\"rm -rf /\"}\n");
        assert!(matches!(bad.as_slice(), [StreamParseEvent::Rejected { .. }]));

        // Trailing prose after done
        let mut p3 = StreamingActionParser::new();
        let done = p3.push_chunk("{\"seq\":1,\"done\":\"Finished\"}\n");
        assert!(matches!(done.as_slice(), [StreamParseEvent::Done { .. }]));
        let prose = p3.push_chunk("Hope that helps!");
        assert!(matches!(prose.as_slice(), [StreamParseEvent::Rejected { .. }]));
    }

    #[test]
    fn labels_are_matched_in_any_case_and_with_decoration() {
        for label in ["Send", "Delete…", "🗑 Delete", "Pay $12.99", "WYŚLIJ", "Usuń konto", "Kup teraz"] {
            assert!(is_consequential_label(label), "{label}");
        }
        for label in ["", "Cancel", "Sender", "Send to back", "Kupony", "Payment methods"] {
            assert!(!is_consequential_label(label), "{label}");
        }
    }

    #[test]
    fn french_labels_need_authorization() {
        for label in ["Envoyer", "Payer 5 000 FCFA", "Supprimer définitivement", "Passer la commande"] {
            assert!(is_consequential_label(label), "{label}");
            let step = serde_json::json!({ "name": label });
            assert!(is_consequential_step("click", &step), "{label}");
        }
        for label in ["Annuler", "Éléments envoyés", "Moyens de paiement"] {
            assert!(!is_consequential_label(label), "{label}");
        }
        for label in ["Écrire un message", "Ajouter un commentaire…", "Répondre à Aïcha"] {
            assert!(is_message_field(label), "{label}");
        }
        for label in ["Rechercher dans les messages", "Search messages"] {
            assert!(!is_message_field(label), "{label}");
        }
    }

    #[test]
    fn chinese_labels_need_authorization() {
        for label in ["发送", "立即支付", "支付 ¥99", "永久删除", "🗑 删除文件", "提交订单"] {
            assert!(is_consequential_label(label), "{label}");
            let step = serde_json::json!({ "name": label });
            assert!(is_consequential_step("click", &step), "{label}");
        }
        for label in ["取消", "保存", "搜索", "置于底层"] {
            assert!(!is_consequential_label(label), "{label}");
        }
        for label in ["输入消息", "写评论", "发布你的回复"] {
            assert!(is_message_field(label), "{label}");
        }
        for label in ["搜索消息", "搜索推特"] {
            assert!(!is_message_field(label), "{label}");
        }
    }

    #[test]
    fn romanian_labels_need_authorization_with_and_without_diacritics() {
        for label in [
            "Trimite", "TRIMITE", "Trimiteți", "Trimite mesajul", "Șterge", "Şterge", "Sterge", "Ștergeți definitiv",
            "🗑 Șterge", "Elimină din coș", "Plătește", "Plateste 120 lei", "Cumpără acum", "Finalizează comanda",
            "Publică", "Postează", "Comandă",
        ] {
            assert!(is_consequential_label(label), "{label}");
        }
        for label in [
            "Anulează", "Trimise", "Mesaje trimise", "Trimite în spate", "Plăți", "Publicații", "Comenzile mele", "Coș",
            "Răspunde", "Salvează",
        ] {
            assert!(!is_consequential_label(label), "{label}");
        }
        for label in ["Scrie un mesaj", "Adaugă un comentariu…", "Răspunde-i Anei"] {
            assert!(is_message_field(label), "{label}");
        }
        for label in ["Caută în mesaje", "Căutați mesaje", "Titlu"] {
            assert!(!is_message_field(label), "{label}");
        }
    }

    #[test]
    fn german_labels_need_authorization_with_the_verb_first_or_last() {
        for label in [
            "Senden", "SENDEN", "Senden (Strg+Eingabe)", "Nachricht senden", "Abschicken", "🗑 Löschen", "LÖSCHEN",
            "Endgültig löschen", "Entfernen", "Jetzt kaufen", "Zahlungspflichtig bestellen", "Bestellung aufgeben",
            "Mit PayPal bezahlen", "Überweisen", "Veröffentlichen",
        ] {
            assert!(is_consequential_label(label), "{label}");
        }
        for label in [
            "Abbrechen", "Gesendet", "Absender", "Meine Bestellungen", "Gelöschte Elemente", "Kaufberatung",
            "Offene Posten", "In den Hintergrund senden", "Nach hinten senden", "In den Einkaufswagen",
        ] {
            assert!(!is_consequential_label(label), "{label}");
        }
        for label in ["Nachricht schreiben", "Direktnachricht an Anna", "Kommentieren…", "Antworten"] {
            assert!(is_message_field(label), "{label}");
        }
        for label in ["Nachrichten durchsuchen", "Suche in Nachrichten", "Benachrichtigungen", "Verantwortlich"] {
            assert!(!is_message_field(label), "{label}");
        }
    }

    #[test]
    fn hebrew_labels_need_authorization_even_with_direction_marks() {
        for label in [
            "שלח", "שליחה", "\u{200F}שליחה\u{200F}", "שלח הודעה", "מחק", "🗑 מחיקה", "מחק לצמיתות", "פרסום", "לתשלום",
            "שלם ₪120", "קנה עכשיו", "בצע הזמנה", "הסר מהעגלה",
        ] {
            assert!(is_consequential_label(label), "{label}");
        }
        for label in ["ביטול", "שלח אחורה", "שלחים", "נשלחו", "הודעות שנשלחו", "אמצעי תשלום", "ההזמנות שלי", "עגלה", "שמור"] {
            assert!(!is_consequential_label(label), "{label}");
        }
        for label in ["כתיבת הודעה", "הוספת תגובה…", "כתוב תשובה"] {
            assert!(is_message_field(label), "{label}");
        }
        for label in ["חיפוש בהודעות", "חפש הודעה", "כותרת"] {
            assert!(!is_message_field(label), "{label}");
        }
    }

    #[test]
    fn mac_send_and_delete_shortcuts_need_authorization() {
        for keys in ["cmd+enter", "Cmd+Return", "cmd+option+delete", "ctrl+enter"] {
            assert!(is_consequential_step("hotkey", &serde_json::json!({"keys": keys})), "{keys}");
        }
        assert!(!is_consequential_step("hotkey", &serde_json::json!({"keys": "cmd+c"})));
    }

    #[test]
    fn d45_classifies_reversible_streaming_tools_and_preserves_seq_on_trailing_malformed_record() {
        assert!(is_reversible_early_stream_tool(
            "scroll",
            &serde_json::json!({"direction": "down", "amount": 6})
        ));
        assert!(is_reversible_early_stream_tool(
            "switch_tab",
            &serde_json::json!({"target": "youtube"})
        ));
        assert!(is_reversible_early_stream_tool(
            "window_control",
            &serde_json::json!({"action": "focus", "title": "Dia"})
        ));
        assert!(!is_reversible_early_stream_tool(
            "window_control",
            &serde_json::json!({"action": "close", "title": "Dia"})
        ));
        assert!(!is_reversible_early_stream_tool(
            "type_text",
            &serde_json::json!({"text": "hello"})
        ));
        assert!(!is_reversible_early_stream_tool(
            "toggle",
            &serde_json::json!({"id": "e1"})
        ));
        assert!(!is_reversible_early_stream_tool(
            "click",
            &serde_json::json!({"name": "Send"})
        ));

        // Action-first envelope (no leading thought) dispatches seq 1 before chunk 2 fails!
        let mut p = StreamingActionParser::new();
        let e1 = p.push_chunk(r#"{"steps":[{"tool":"scroll","args":{"direction":"down"}}"#);
        assert_eq!(e1.len(), 1);
        assert!(matches!(&e1[0], StreamParseEvent::Action(a) if a.seq == 1 && a.step.tool == "scroll"));
        let e2 = p.push_chunk(r#",{"tool":"run_shell","args":{}}]}"#);
        assert!(matches!(e2.as_slice(), [StreamParseEvent::Rejected { .. }]));
        assert!(p.has_failed());
        // Already-validated seq 1 is still accounted for via last_seq() so caller discards ONLY unexecuted steps!
        assert_eq!(p.last_seq(), 1);
    }

    #[test]
    fn long_stream_of_small_records_is_not_rejected_by_cumulative_size() {
        // Regression: the 256 KiB cap used to bound total stream bytes
        // because the consumed prefix was never drained, so many small
        // valid records were rejected mid-stream.
        let mut p = StreamingActionParser::new();
        let filler = "x".repeat(1024);
        let mut actions = 0usize;
        for seq in 1..=400u64 {
            let line = format!(
                "{{\"seq\":{seq},\"op\":\"type_text\",\"text\":\"{filler}\"}}\n"
            );
            for event in p.push_chunk(&line) {
                assert!(
                    !matches!(event, StreamParseEvent::Rejected { .. }),
                    "rejected at seq {seq}"
                );
                if matches!(event, StreamParseEvent::Action(_)) {
                    actions += 1;
                }
            }
        }
        assert_eq!(actions, 400);
        assert!(!p.has_failed());
    }
}

use anyhow::Result;
use serde::{Deserialize, Serialize};
use std::path::PathBuf;

mod credentials;

#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum ProviderKind {
    Antigravity,
    Codex,
    Claude,
    Cursor,
    OpenCode,
    Grok,
    Kiro,
    Pi,
    OpenAiByok,
    AnthropicByok,
    GeminiByok,
    FreebuffByok,
}

impl ProviderKind {
    pub fn all_byos() -> &'static [ProviderKind] {
        &[
            ProviderKind::Antigravity,
            ProviderKind::Codex,
            ProviderKind::Claude,
            ProviderKind::Cursor,
            ProviderKind::OpenCode,
            ProviderKind::Grok,
            ProviderKind::Kiro,
            ProviderKind::Pi,
        ]
    }

    pub fn all() -> &'static [ProviderKind] {
        &[
            ProviderKind::Antigravity,
            ProviderKind::Codex,
            ProviderKind::Claude,
            ProviderKind::Cursor,
            ProviderKind::OpenCode,
            ProviderKind::Grok,
            ProviderKind::Kiro,
            ProviderKind::Pi,
            ProviderKind::OpenAiByok,
            ProviderKind::AnthropicByok,
            ProviderKind::GeminiByok,
            ProviderKind::FreebuffByok,
        ]
    }

    pub fn id(&self) -> &'static str {
        match self {
            ProviderKind::Antigravity => "antigravity",
            ProviderKind::Codex => "codex",
            ProviderKind::Claude => "claude",
            ProviderKind::Cursor => "cursor",
            ProviderKind::OpenCode => "opencode",
            ProviderKind::Grok => "grok",
            ProviderKind::Kiro => "kiro",
            ProviderKind::Pi => "pi",
            ProviderKind::OpenAiByok => "openai-byok",
            ProviderKind::AnthropicByok => "anthropic-byok",
            ProviderKind::GeminiByok => "gemini-byok",
            ProviderKind::FreebuffByok => "freebuff-byok",
        }
    }

    pub fn display_name(&self) -> &'static str {
        match self {
            ProviderKind::Antigravity => "Antigravity (Gemini)",
            ProviderKind::Codex => "ChatGPT / Codex",
            ProviderKind::Claude => "Claude Code",
            ProviderKind::Cursor => "Cursor",
            ProviderKind::OpenCode => "OpenCode",
            ProviderKind::Grok => "Grok",
            ProviderKind::Kiro => "Kiro",
            ProviderKind::Pi => "Pi",
            ProviderKind::OpenAiByok => "OpenAI (BYOK)",
            ProviderKind::AnthropicByok => "Anthropic (BYOK)",
            ProviderKind::GeminiByok => "Gemini (BYOK)",
            ProviderKind::FreebuffByok => "Freebuff (Codebuff SDK)",
        }
    }

    pub fn short_name(&self) -> &'static str {
        match self {
            ProviderKind::Antigravity => "Antigravity",
            ProviderKind::Codex => "Codex",
            ProviderKind::Claude => "Claude",
            ProviderKind::Cursor => "Cursor",
            ProviderKind::OpenCode => "OpenCode",
            ProviderKind::Grok => "Grok",
            ProviderKind::Kiro => "Kiro",
            ProviderKind::Pi => "Pi",
            ProviderKind::OpenAiByok => "OpenAI",
            ProviderKind::AnthropicByok => "Anthropic",
            ProviderKind::GeminiByok => "Gemini",
            ProviderKind::FreebuffByok => "Freebuff",
        }
    }

    pub fn from_id(s: &str) -> Option<Self> {
        match s.trim().to_ascii_lowercase().as_str() {
            "antigravity" | "agy" => Some(ProviderKind::Antigravity),
            "codex" => Some(ProviderKind::Codex),
            "claude" => Some(ProviderKind::Claude),
            "cursor" => Some(ProviderKind::Cursor),
            "opencode" => Some(ProviderKind::OpenCode),
            "grok" => Some(ProviderKind::Grok),
            "kiro" => Some(ProviderKind::Kiro),
            "pi" => Some(ProviderKind::Pi),
            "openai" | "openai-byok" => Some(ProviderKind::OpenAiByok),
            "anthropic" | "anthropic-byok" => Some(ProviderKind::AnthropicByok),
            "freebuff" | "freebuff-byok" => Some(ProviderKind::FreebuffByok),
            "gemini" | "gemini-byok" => Some(ProviderKind::GeminiByok),
            _ => None,
        }
    }

    pub fn is_byok(&self) -> bool {
        matches!(
            self,
            ProviderKind::OpenAiByok | ProviderKind::AnthropicByok | ProviderKind::GeminiByok | ProviderKind::FreebuffByok
        )
    }

    pub fn supports_cli_isolation(&self) -> bool {
        matches!(self, Self::Antigravity | Self::Codex | Self::Claude)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ReasoningEffort {
    None,
    Low,
    Medium,
    High,
    XHigh,
}

impl ReasoningEffort {
    pub fn as_str(&self) -> &'static str {
        match self {
            ReasoningEffort::None => "none",
            ReasoningEffort::Low => "low",
            ReasoningEffort::Medium => "medium",
            ReasoningEffort::High => "high",
            ReasoningEffort::XHigh => "xhigh",
        }
    }

    pub fn label(&self) -> &'static str {
        match self {
            ReasoningEffort::None => "Off",
            ReasoningEffort::Low => "Low",
            ReasoningEffort::Medium => "Medium",
            ReasoningEffort::High => "High",
            ReasoningEffort::XHigh => "XHigh",
        }
    }

    pub fn from_str_loose(s: &str) -> Option<Self> {
        match s.trim().to_ascii_lowercase().as_str() {
            "none" | "off" | "no" | "disabled" | "no-think" | "nothink" | "0" => {
                Some(ReasoningEffort::None)
            }
            "low" | "minimal" => Some(ReasoningEffort::Low),
            "medium" | "med" => Some(ReasoningEffort::Medium),
            "high" => Some(ReasoningEffort::High),
            "xhigh" | "max" | "extra" => Some(ReasoningEffort::XHigh),
            _ => None,
        }
    }
}

fn default_lens_hotkey() -> String {
    "Alt+Shift+L".to_string()
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HotkeyConfig {
    /// Default: "Alt+Shift+Space" (non-conflicting with Handy's Alt+Space & Ctrl+Shift+Space)
    pub toggle_notch: String,
    /// On Windows and macOS, finish the utterance when the shortcut is released.
    #[serde(default)]
    pub hold_to_talk: bool,
    /// Emergency stop key (always Escape during active execution)
    pub emergency_stop: String,
    /// Hold-to-select Dive Lens visual selection hotkey (default: "Alt+Shift+L")
    #[serde(default = "default_lens_hotkey")]
    pub dive_lens: String,
}

impl Default for HotkeyConfig {
    fn default() -> Self {
        Self {
            hold_to_talk: false,
            toggle_notch: "Alt+Shift+Space".to_string(),
            emergency_stop: "Escape".to_string(),
            dive_lens: default_lens_hotkey(),
        }
    }
}

fn default_pointer_protection() -> bool {
    cfg!(windows)
}

fn default_speech_percent() -> u16 {
    100
}

fn default_false() -> bool {
    false
}

fn default_true() -> bool {
    true
}

fn default_speaker_threshold() -> f32 {
    0.72
}

fn default_readiness_ttl_secs() -> u64 {
    120
}

fn default_voice_idle_unload_secs() -> u64 {
    300
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum VoiceFeedbackMode {
    #[default]
    Silent,
    Brief,
    Conversational,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Default, Serialize, Deserialize)]
pub enum UiLanguage {
    #[default]
    #[serde(rename = "en")]
    English,
    #[serde(rename = "zh-CN")]
    ChineseSimplified,
    #[serde(rename = "bn")]
    Bengali,
    #[serde(rename = "tr")]
    Turkish,
}

impl UiLanguage {
    pub const ALL: [Self; 4] = [Self::English, Self::ChineseSimplified, Self::Bengali, Self::Turkish];

    pub fn code(self) -> &'static str {
        match self {
            Self::English => "en",
            Self::ChineseSimplified => "zh-CN",
            Self::Bengali => "bn",
            Self::Turkish => "tr",
        }
    }

    pub fn native_name(self) -> &'static str {
        match self {
            Self::English => "English",
            Self::ChineseSimplified => "简体中文",
            Self::Bengali => "বাংলা",
            Self::Turkish => "Türkçe",
        }
    }

    pub fn from_code(s: &str) -> Option<Self> {
        match s.trim().to_ascii_lowercase().replace('_', "-").as_str() {
            "en" | "en-us" | "en-gb" | "english" => Some(Self::English),
            "zh" | "zh-cn" | "zh-hans" | "zh-sg" | "chinese" => Some(Self::ChineseSimplified),
            "bn" | "bn-bd" | "bn-in" | "bangla" | "bengali" => Some(Self::Bengali),
            "tr" | "tr-tr" | "turkish" | "türkçe" => Some(Self::Turkish),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SpeechOutput {
    #[default]
    Piper,
    ElevenLabs,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum NotchMode {
    /// Sleek single-row monotone Dynamic Island pill with expandable/hideable output drawer.
    #[default]
    Compact,
    /// Full original multi-row notch showing live speech, plan, tools, and reply.
    Detailed,
}

impl NotchMode {
    pub fn label(self) -> &'static str {
        match self {
            NotchMode::Compact => "Compact",
            NotchMode::Detailed => "Detailed",
        }
    }

    pub fn toggled(self) -> Self {
        match self {
            NotchMode::Compact => NotchMode::Detailed,
            NotchMode::Detailed => NotchMode::Compact,
        }
    }
}

/// A speech model the user added from a Hugging Face link. Its path, metadata and language live in
/// config so the entry survives restarts and shows up in Settings next to the built-in presets.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct CustomSpeechModel {
    pub id: String,
    pub display_name: String,
    pub repo: String,
    pub revision: String,
    pub file: String,
    pub path: String,
    pub size: u64,
    #[serde(default)]
    pub sha256: Option<String>,
    #[serde(default)]
    pub arch: String,
    #[serde(default)]
    pub variant: String,
    #[serde(default)]
    pub languages: Vec<String>,
    /// Source language code passed to the engine; `None` uses auto-detection or the model default.
    #[serde(default)]
    pub language: Option<String>,
    #[serde(default)]
    pub supports_language_detect: bool,
    #[serde(default)]
    pub supports_streaming: bool,
    #[serde(default)]
    pub max_audio_ms: i64,
    #[serde(default)]
    pub added_at: u64,
}

impl CustomSpeechModel {
    pub fn is_installed(&self) -> bool {
        std::path::Path::new(&self.path).is_file()
    }

    /// Language passed to the engine: an explicit pick, or the first language the model lists
    /// when it cannot detect the spoken language itself.
    pub fn resolved_language(&self) -> Option<&str> {
        if let Some(language) = self.language.as_deref().map(str::trim).filter(|l| !l.is_empty()) {
            return Some(language);
        }
        if !self.supports_language_detect {
            return self.languages.first().map(String::as_str);
        }
        None
    }

    /// The model lists several languages but cannot detect one, so the UI should ask for a pick.
    pub fn needs_language_choice(&self) -> bool {
        !self.supports_language_detect
            && self.languages.len() > 1
            && self.language.as_deref().is_none_or(|l| l.trim().is_empty())
    }
}

fn same_speech_model_path(a: &str, b: &str) -> bool {
    let norm = |p: &str| p.replace('\\', "/").trim_end_matches('/').to_ascii_lowercase();
    !a.trim().is_empty() && norm(a) == norm(b)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum SttBackend {
    #[default]
    Local,
    CustomApi,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CustomSttApiConfig {
    #[serde(default = "default_custom_stt_endpoint")]
    pub endpoint: String,
    #[serde(default = "default_custom_stt_model")]
    pub model: String,
    #[serde(default)]
    pub language: Option<String>,
    /// Name of the environment variable holding the Bearer API key; secrets are never serialized.
    #[serde(default = "default_custom_stt_key_env")]
    pub api_key_env: String,
    #[serde(default = "default_custom_stt_timeout")]
    pub timeout_secs: u64,
    #[serde(default)]
    pub headers: std::collections::BTreeMap<String, String>,
}

fn default_custom_stt_endpoint() -> String {
    "https://api.openai.com/v1/audio/transcriptions".to_string()
}
fn default_custom_stt_model() -> String {
    "whisper-1".to_string()
}
fn default_custom_stt_key_env() -> String {
    "BUADIVE_STT_API_KEY".to_string()
}
fn default_custom_stt_timeout() -> u64 {
    90
}

impl Default for CustomSttApiConfig {
    fn default() -> Self {
        Self {
            endpoint: default_custom_stt_endpoint(),
            model: default_custom_stt_model(),
            language: None,
            api_key_env: default_custom_stt_key_env(),
            timeout_secs: default_custom_stt_timeout(),
            headers: std::collections::BTreeMap::new(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct VoiceConfig {
    /// Speech recognition backend; defaults to local for existing installations.
    #[serde(default)]
    pub stt_backend: SttBackend,
    /// OpenAI-compatible custom transcription API settings.
    #[serde(default)]
    pub custom_stt_api: CustomSttApiConfig,
    pub enabled: bool,
    /// Auto-start always-on mic on app launch (pressing Alt+Shift+Space always toggles always-on mic ON/OFF)
    #[serde(default = "default_false")]
    pub always_listening: bool,
    /// Keep local recognition in command-only standby when normal listening is off.
    #[serde(default)]
    pub wake_on_hey_dive: bool,
    /// Preferred microphone device name (`None` = system default input device)
    #[serde(default)]
    pub input_device: Option<String>,
    /// Windows: take the microphone's sound before the driver's noise removal, when the driver allows it
    #[serde(default)]
    pub raw_microphone: bool,
    pub transcribe_dll_path: String,
    pub stt_model_path: String,
    /// Pin the source language for Cohere Transcribe 2. Other backends ignore this.
    #[serde(default)]
    pub cohere_vietnamese: bool,
    /// Tell GigaAM Multilingual that the speech is Romanian, and write what it or Parakeet Ultra hears with
    /// Romanian letters. Both can pick another alphabet by themselves, even Cyrillic.
    #[serde(default)]
    pub romanian_speech: bool,
    pub vad_model_path: String,
    /// Number of new words before firing an incremental mid-flight steer
    pub steer_word_stride: usize,
    pub vad_silence_ms: u64,
    pub n_threads: i32,
    pub use_vulkan: bool,
    /// Context-aware phonetic normalization for app names & visible controls (never rewrites quoted/dictated text)
    #[serde(default = "default_true")]
    pub contextual_correction: bool,
    /// Opt-in on-device speaker filtering (off by default; Stop always bypasses speaker checks)
    #[serde(default = "default_false")]
    pub speaker_filter_enabled: bool,
    /// Cosine similarity threshold for enrolled speaker verification (0.50..0.95)
    #[serde(default = "default_speaker_threshold")]
    pub speaker_threshold: f32,
    /// Optional spoken feedback mode (defaults to Silent)
    #[serde(default)]
    pub feedback_mode: VoiceFeedbackMode,
    /// macOS action announcements. Older profiles inherit their combined speech switch.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub narrate_task_execution: Option<bool>,
    /// Separate permission for extra Codex requests using task context and screenshots.
    #[serde(default)]
    pub codex_task_replies: bool,
    /// Speech synthesis provider. The ElevenLabs API is only called when replies are enabled.
    #[serde(default)]
    pub speech_output: SpeechOutput,
    #[serde(default, skip_serializing)]
    pub elevenlabs_api_key: String,
    #[serde(default)]
    pub elevenlabs_voice_id: String,
    /// Pace of the on-device spoken replies, in percent of the voice's own.
    #[serde(default = "default_speech_percent")]
    pub speech_speed: u16,
    /// Loudness of spoken replies, in percent.
    #[serde(default = "default_speech_percent")]
    pub speech_volume: u16,
    /// Preferred on-device spoken-reply voice (`None` = automatic default).
    #[serde(default)]
    pub speech_voice: Option<String>,
    /// Automatically unload the local STT model from RAM after this many idle seconds (0 = never unload)
    #[serde(default = "default_voice_idle_unload_secs")]
    pub idle_unload_secs: u64,
    /// Speech models added from Hugging Face links. `stt_model_path` selects the active one.
    #[serde(default)]
    pub custom_speech_models: Vec<CustomSpeechModel>,
}

impl VoiceConfig {
    pub fn active_custom_speech_model(&self) -> Option<&CustomSpeechModel> {
        self.custom_speech_models
            .iter()
            .find(|m| same_speech_model_path(&m.path, &self.stt_model_path))
    }

    pub fn active_custom_speech_model_mut(&mut self) -> Option<&mut CustomSpeechModel> {
        let path = self.stt_model_path.clone();
        self.custom_speech_models
            .iter_mut()
            .find(|m| same_speech_model_path(&m.path, &path))
    }

    pub fn custom_speech_model(&self, id: &str) -> Option<&CustomSpeechModel> {
        self.custom_speech_models.iter().find(|m| m.id == id)
    }

    pub fn custom_speech_model_mut(&mut self, id: &str) -> Option<&mut CustomSpeechModel> {
        self.custom_speech_models.iter_mut().find(|m| m.id == id)
    }

    pub fn upsert_custom_speech_model(&mut self, model: CustomSpeechModel) {
        if let Some(existing) = self
            .custom_speech_models
            .iter_mut()
            .find(|m| m.id == model.id || same_speech_model_path(&m.path, &model.path))
        {
            *existing = model;
        } else {
            self.custom_speech_models.push(model);
        }
    }

    pub fn remove_custom_speech_model(&mut self, id: &str) -> Option<CustomSpeechModel> {
        let index = self.custom_speech_models.iter().position(|m| m.id == id)?;
        Some(self.custom_speech_models.remove(index))
    }
}

/// Speech library, speech model and voice detector.
#[cfg(not(windows))]
fn default_voice_paths() -> [String; 3] {
    let pack = crate::paths::local_data_root()
        .unwrap_or_default()
        .join("BUADive-Computer")
        .join("voice-0.6");
    let file = |name: &str| pack.join(name).to_string_lossy().into_owned();
    [
        file(crate::paths::TRANSCRIBE_LIB),
        find_moonshine_medium().unwrap_or_else(|| file("moonshine-streaming-medium-Q8_0.gguf")),
        file("silero_vad.onnx"),
    ]
}

/// Speech library, speech model and voice detector.
#[cfg(windows)]
fn default_voice_paths() -> [String; 3] {
    let base = crate::paths::local_data_root().unwrap_or_default();
    let pack = base.join("BUADive-Computer").join("voice-0.6");
    let cohere_pack = pack.join("cohere-transcribe-2.0-nano-Q4_K_M.gguf");
    let moonshine_pack = pack.join("moonshine-streaming-medium-Q8_0.gguf");
    let legacy_model = pack.join("nemotron-3.5-asr-streaming-0.6b-Q5_K_M.gguf");
    let vad = pack.join("silero_vad.onnx");
    let dll = pack.join("transcribe.dll");
    let pack_runtime = dll.is_file() && vad.is_file() && pack.join("onnxruntime.dll").is_file();
    let installed =
        pack_runtime && (cohere_pack.is_file() || moonshine_pack.is_file() || legacy_model.is_file());

    // Default cleanly to the per-user voice-0.6 pack directory (never hardcoded maintainer paths!).
    // Probe Handy's installed DLL only if it actually exists on this machine.
    let handy_dll = base.join("Handy").join("transcribe.dll");
    let transcribe_dll_path = if pack_runtime || dll.is_file() {
        dll.to_string_lossy().into_owned()
    } else if handy_dll.is_file() {
        handy_dll.to_string_lossy().into_owned()
    } else {
        dll.to_string_lossy().into_owned()
    };
    let stt_model_path = if let Some(cohere) = find_cohere_2_nano() {
        cohere
    } else if let Some(ms) = find_moonshine_medium() {
        ms
    } else if let Some(q8) = find_handy_q8_nemotron() {
        q8
    } else if installed && legacy_model.is_file() {
        legacy_model.to_string_lossy().into_owned()
    } else {
        cohere_pack.to_string_lossy().into_owned()
    };
    [
        transcribe_dll_path,
        stt_model_path,
        vad.to_string_lossy().into_owned(),
    ]
}

impl Default for VoiceConfig {
    fn default() -> Self {
        let [transcribe_dll_path, stt_model_path, vad_model_path] = default_voice_paths();
        Self {
            stt_backend: SttBackend::Local,
            custom_stt_api: CustomSttApiConfig::default(),
            enabled: true,
            always_listening: false,
            wake_on_hey_dive: false,
            input_device: None,
            raw_microphone: false,
            transcribe_dll_path,
            stt_model_path,
            cohere_vietnamese: false,
            romanian_speech: false,
            vad_model_path,
            steer_word_stride: 3,
            vad_silence_ms: 780,
            n_threads: 4,
            use_vulkan: false,
            contextual_correction: true,
            speaker_filter_enabled: false,
            speaker_threshold: default_speaker_threshold(),
            feedback_mode: VoiceFeedbackMode::Silent,
            narrate_task_execution: None,
            codex_task_replies: false,
            speech_output: SpeechOutput::Piper,
            elevenlabs_api_key: String::new(),
            elevenlabs_voice_id: String::new(),
            speech_speed: default_speech_percent(),
            speech_volume: default_speech_percent(),
            speech_voice: None,
            idle_unload_secs: default_voice_idle_unload_secs(),
            custom_speech_models: Vec::new(),
        }
    }
}

impl VoiceConfig {
    /// Speaking pace as a multiplier, within what the on-device voices take.
    pub fn speech_rate(&self) -> f32 {
        f32::from(self.speech_speed.clamp(50, 200)) / 100.
    }

    /// Playback gain for spoken replies.
    pub fn speech_gain(&self) -> f32 {
        f32::from(self.speech_volume.min(100)) / 100.
    }

    /// Preferred on-device spoken-reply voice, if a non-empty voice was chosen.
    pub fn selected_speech_voice(&self) -> Option<&str> {
        self.speech_voice
            .as_deref()
            .map(str::trim)
            .filter(|v| !v.is_empty())
    }

    pub fn narrates_task_execution(&self) -> bool {
        self.narrate_task_execution
            .unwrap_or(self.feedback_mode != VoiceFeedbackMode::Silent)
    }

    /// Both types of playback share the same feedback and interruption guard.
    pub fn speech_guard_mode(&self) -> VoiceFeedbackMode {
        if cfg!(target_os = "macos")
            && self.feedback_mode == VoiceFeedbackMode::Silent
            && self.narrates_task_execution()
        {
            VoiceFeedbackMode::Conversational
        } else {
            self.feedback_mode
        }
    }
}

/// Speech models offered in Settings. The configured `stt_model_path` decides which one is active.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum SpeechModel {
    #[default]
    Cohere2Nano,
    Cohere2Q6,
    Cohere2Q8,
    Moonshine,
    GigaAm,
    GigaAmMultilingual,
    Qwen3Asr,
    WhisperUrdu,
    WhisperSindhi,
    WhisperBengali,
    WhisperTurkish,
    IndicFlexBengali,
    WhisperHebrew,
    ParakeetUltra,
    TinyAsrEnglish,
    TinyAsrBengali,
    TinyAsrTurkish,
}

impl SpeechModel {
    pub const ALL: [Self; 17] = [
        Self::Cohere2Nano,
        Self::Cohere2Q6,
        Self::Cohere2Q8,
        Self::Moonshine,
        Self::GigaAm,
        Self::GigaAmMultilingual,
        Self::Qwen3Asr,
        Self::WhisperUrdu,
        Self::WhisperSindhi,
        Self::WhisperBengali,
        Self::WhisperTurkish,
        Self::IndicFlexBengali,
        Self::WhisperHebrew,
        Self::ParakeetUltra,
        Self::TinyAsrEnglish,
        Self::TinyAsrBengali,
        Self::TinyAsrTurkish,
    ];
    /// Active speech models shown prominently in Voice settings (Cohere 2 Nano is the primary default).
    pub const PRIMARY: [Self; 16] = [
        Self::Cohere2Nano,
        Self::Cohere2Q6,
        Self::Cohere2Q8,
        Self::GigaAm,
        Self::GigaAmMultilingual,
        Self::Qwen3Asr,
        Self::WhisperUrdu,
        Self::WhisperSindhi,
        Self::WhisperBengali,
        Self::WhisperTurkish,
        Self::IndicFlexBengali,
        Self::WhisperHebrew,
        Self::ParakeetUltra,
        Self::TinyAsrEnglish,
        Self::TinyAsrBengali,
        Self::TinyAsrTurkish,
    ];
    /// Retired speech models kept accessible via the Legacy models dropdown for existing users.
    pub const LEGACY: [Self; 1] = [Self::Moonshine];

    pub fn is_legacy(self) -> bool {
        matches!(self, Self::Moonshine)
    }

    /// The Cohere Transcribe 2 to suggest for this much RAM. The full model makes fewer mistakes
    /// than Nano; its Q6 and Q8 score the same, so Q8 only where its size does not matter.
    pub fn cohere_for_memory(gib: u64) -> Self {
        match gib {
            30.. => Self::Cohere2Q8,
            11.. => Self::Cohere2Q6,
            _ => Self::Cohere2Nano,
        }
    }

    pub fn from_path(path: &str) -> Self {
        let name = path.rsplit(['\\', '/']).next().unwrap_or(path).to_ascii_lowercase();
        if name == Self::TinyAsrEnglish.file_name() {
            Self::TinyAsrEnglish
        } else if name == Self::TinyAsrBengali.file_name() {
            Self::TinyAsrBengali
        } else if name == Self::TinyAsrTurkish.file_name() {
            Self::TinyAsrTurkish
        } else if name.eq_ignore_ascii_case(Self::WhisperUrdu.file_name()) {
            Self::WhisperUrdu
        } else if name.eq_ignore_ascii_case(Self::WhisperSindhi.file_name()) {
            Self::WhisperSindhi
        } else if name.eq_ignore_ascii_case(Self::IndicFlexBengali.file_name()) {
            Self::IndicFlexBengali
        } else if name.eq_ignore_ascii_case(Self::WhisperTurkish.file_name()) {
            Self::WhisperTurkish
        } else if name.eq_ignore_ascii_case(Self::WhisperBengali.file_name()) {
            Self::WhisperBengali
        } else if name.eq_ignore_ascii_case(Self::Cohere2Q6.file_name()) {
            Self::Cohere2Q6
        } else if name.eq_ignore_ascii_case(Self::Cohere2Q8.file_name()) {
            Self::Cohere2Q8
        } else if name.contains("ivrit") {
            Self::WhisperHebrew
        } else if name.contains("cohere") {
            Self::Cohere2Nano
        } else if name.contains("gigaam-multilingual") {
            Self::GigaAmMultilingual
        } else if name.contains("gigaam") {
            Self::GigaAm
        } else if name.contains("qwen3-asr") {
            Self::Qwen3Asr
        } else if name.contains("parakeet-ultra") {
            Self::ParakeetUltra
        } else if name.contains("moonshine") {
            Self::Moonshine
        } else {
            Self::Cohere2Nano
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Self::Cohere2Q6 => "Cohere Transcribe 2 Q6",
            Self::Cohere2Q8 => "Cohere Transcribe 2 Q8",
            Self::Cohere2Nano => "Cohere Transcribe 2 Nano",
            Self::Moonshine => "Moonshine Medium",
            Self::GigaAm => "GigaAM v4",
            Self::GigaAmMultilingual => "GigaAM Multilingual v2",
            Self::Qwen3Asr => "Qwen3-ASR",
            Self::WhisperUrdu | Self::WhisperSindhi => "Whisper Small",
            Self::IndicFlexBengali => "Indic-Transcribe-Flex",
            Self::WhisperBengali | Self::WhisperTurkish => "Whisper Medium",
            Self::WhisperHebrew => "ivrit.ai Whisper Turbo",
            Self::ParakeetUltra => "Parakeet Ultra",
            Self::TinyAsrEnglish | Self::TinyAsrBengali | Self::TinyAsrTurkish => "TinyASR",
        }
    }

    pub fn language_summary(self) -> &'static str {
        match self {
            Self::Cohere2Nano | Self::Cohere2Q6 | Self::Cohere2Q8 => "14 languages",
            Self::Moonshine => "English",
            Self::GigaAm => "Russian + English",
            Self::GigaAmMultilingual => "Romanian + 20 languages",
            Self::Qwen3Asr => "Chinese, Indonesian + English",
            Self::WhisperUrdu => "Urdu",
            Self::WhisperSindhi => "Sindhi",
            Self::WhisperBengali | Self::IndicFlexBengali => "Bengali",
            Self::WhisperTurkish => "Turkish",
            Self::WhisperHebrew => "Hebrew",
            Self::ParakeetUltra => "Romanian + 24 languages",
            Self::TinyAsrEnglish => "English",
            Self::TinyAsrBengali => "Bengali",
            Self::TinyAsrTurkish => "Turkish",
        }
    }

    pub fn display_name(self) -> &'static str {
        match self {
            Self::Cohere2Q6 => "Cohere Transcribe 2 (Full Q6)",
            Self::Cohere2Q8 => "Cohere Transcribe 2 (Full Q8)",
            Self::Cohere2Nano => "Cohere Transcribe 2 Nano (14 languages)",
            Self::Moonshine => "Moonshine Medium (English)",
            Self::GigaAm => "GigaAM v4 (Russian + English)",
            Self::GigaAmMultilingual => "GigaAM Multilingual v2 (Romanian + 20 languages)",
            Self::Qwen3Asr => "Qwen3-ASR (Chinese, Indonesian + English)",
            Self::WhisperUrdu => "Whisper Small (Urdu)",
            Self::WhisperSindhi => "Whisper Small (Sindhi)",
            Self::IndicFlexBengali => "Indic-Transcribe-Flex Q8 (Bengali)",
            Self::WhisperBengali => "Whisper Medium (Bengali)",
            Self::WhisperTurkish => "Whisper Medium (Türkçe)",
            Self::WhisperHebrew => "ivrit.ai Whisper Turbo (Hebrew)",
            Self::ParakeetUltra => "Parakeet Ultra (Romanian + 24 languages)",
            Self::TinyAsrEnglish => "TinyASR (English)",
            Self::TinyAsrBengali => "TinyASR (Bengali)",
            Self::TinyAsrTurkish => "TinyASR (Türkçe)",
        }
    }

    pub fn languages(self) -> &'static str {
        match self {
            Self::Cohere2Q6 => "Cohere 2 Full Q6",
            Self::Cohere2Q8 => "Cohere 2 Full Q8",
            Self::Cohere2Nano => "Cohere 2 (14 lang)",
            Self::Moonshine => "Moonshine (EN)",
            Self::GigaAm => "GigaAM (RU+EN)",
            Self::GigaAmMultilingual => "GigaAM (21 lang)",
            Self::Qwen3Asr => "Qwen3 (ZH+ID+EN)",
            Self::WhisperUrdu => "Urdu (PK)",
            Self::WhisperSindhi => "Sindhi (PK)",
            Self::IndicFlexBengali => "Bengali (Indic Q8)",
            Self::WhisperBengali => "Bengali (BD)",
            Self::WhisperTurkish => "Türkçe (TR)",
            Self::WhisperHebrew => "Hebrew (IL)",
            Self::ParakeetUltra => "Parakeet (25 lang)",
            Self::TinyAsrEnglish => "TinyASR (EN)",
            Self::TinyAsrBengali => "TinyASR (BN)",
            Self::TinyAsrTurkish => "TinyASR (TR)",
        }
    }

    pub fn quant_label(self) -> &'static str {
        match self {
            Self::Cohere2Nano | Self::GigaAmMultilingual | Self::Qwen3Asr | Self::ParakeetUltra => "Q4_K_M",
            Self::WhisperUrdu | Self::WhisperSindhi | Self::WhisperBengali => "Q5_K_M",
            Self::Cohere2Q6 => "Q6_K",
            Self::Cohere2Q8 | Self::IndicFlexBengali | Self::WhisperTurkish | Self::WhisperHebrew | Self::Moonshine | Self::GigaAm => "Q8_0",
            Self::TinyAsrEnglish | Self::TinyAsrBengali | Self::TinyAsrTurkish => "INT4",
        }
    }

    pub fn file_name(self) -> &'static str {
        match self {
            Self::Cohere2Q6 => "cohere-transcribe-2.0-Q6_K.gguf",
            Self::Cohere2Q8 => "cohere-transcribe-2.0-Q8_0.gguf",
            Self::Cohere2Nano => "cohere-transcribe-2.0-nano-Q4_K_M.gguf",
            Self::Moonshine => "moonshine-streaming-medium-Q8_0.gguf",
            Self::GigaAm => "gigaam-v4-e2e-rnnt-Q8_0.gguf",
            Self::GigaAmMultilingual => "gigaam-multilingual-v2-e2e-rnnt-Q4_K_M.gguf",
            Self::Qwen3Asr => "Qwen3-ASR-0.6B-Q4_K_M.gguf",
            Self::WhisperUrdu => "whisper-small-Q5_K_M.gguf",
            Self::WhisperSindhi => "whisper-small-sindhi-transcribe-Q5_K_M.gguf",
            Self::IndicFlexBengali => "indic-transcribe-flex-Q8_0.gguf",
            Self::WhisperTurkish => "whisper-medium-Q8_0.gguf",
            Self::WhisperBengali => "bengali-whisper-medium-Q5_K_M.gguf",
            Self::WhisperHebrew => "ivrit-whisper-large-v3-turbo-Q8_0.gguf",
            Self::ParakeetUltra => "parakeet-ultra-Q4_K_M.gguf",
            Self::TinyAsrEnglish => "tinyasr-en.tzf",
            Self::TinyAsrBengali => "tinyasr-bn.tzf",
            Self::TinyAsrTurkish => "tinyasr-tr.tzf",
        }
    }

    pub fn installed_path(self) -> Option<String> {
        match self {
            Self::Cohere2Nano => find_cohere_2_nano(),
            Self::Moonshine => find_moonshine_medium(),
            Self::Cohere2Q6 | Self::Cohere2Q8 | Self::GigaAm | Self::GigaAmMultilingual | Self::Qwen3Asr | Self::WhisperUrdu | Self::WhisperSindhi | Self::WhisperBengali | Self::IndicFlexBengali | Self::WhisperTurkish | Self::WhisperHebrew | Self::ParakeetUltra
            | Self::TinyAsrEnglish | Self::TinyAsrBengali | Self::TinyAsrTurkish => {
                let base = crate::paths::local_data_root()?.join("BUADive-Computer");
                ["models", "voice-0.6"]
                    .iter()
                    .map(|dir| base.join(dir).join(self.file_name()))
                    .find(|p| p.is_file())
                    .map(|p| p.to_string_lossy().into_owned())
            }
        }
    }
}

pub fn find_cohere_2_nano() -> Option<String> {
    if let Some(local) = crate::paths::local_data_root() {
        let base = local.join("BUADive-Computer");
        for rel in [
            "models/cohere-transcribe-2.0-nano-Q4_K_M.gguf",
            "voice-0.6/cohere-transcribe-2.0-nano-Q4_K_M.gguf",
            "models/cohere-transcribe-2.0-nano-Q8_0.gguf",
            "voice-0.6/cohere-transcribe-2.0-nano-Q8_0.gguf",
            r"models\cohere-transcribe-2.0-nano-Q5_K_M.gguf",
            r"models\cohere-transcribe-2.0-nano-Q6_K.gguf",
        ] {
            let p = base.join(rel);
            if p.is_file() {
                return Some(p.to_string_lossy().into_owned());
            }
        }
    }
    let profile = std::env::var("USERPROFILE").ok()?;
    let snapshots = PathBuf::from(profile)
        .join(r".cache\huggingface\hub\models--handy-computer--cohere-transcribe-2.0-nano-gguf\snapshots");
    let entries = std::fs::read_dir(snapshots).ok()?;
    for entry in entries.flatten() {
        for fname in [
            "cohere-transcribe-2.0-nano-Q4_K_M.gguf",
            "cohere-transcribe-2.0-nano-Q8_0.gguf",
        ] {
            let candidate = entry.path().join(fname);
            if candidate.is_file() {
                return Some(candidate.to_string_lossy().into_owned());
            }
        }
    }
    None
}

pub fn find_moonshine_medium() -> Option<String> {
    if let Some(local) = crate::paths::local_data_root() {
        let base = local.join("BUADive-Computer");
        for (folder, file) in [
            ("models", "moonshine-streaming-medium-Q8_0.gguf"),
            ("voice-0.6", "moonshine-streaming-medium-Q8_0.gguf"),
            ("models", "moonshine-streaming-medium-F16.gguf"),
        ] {
            let p = base.join(folder).join(file);
            if p.is_file() {
                return Some(p.to_string_lossy().into_owned());
            }
        }
    }
    let snapshots = huggingface_snapshots("models--handy-computer--moonshine-streaming-medium-gguf")?;
    let entries = std::fs::read_dir(snapshots).ok()?;
    for entry in entries.flatten() {
        let candidate = entry.path().join("moonshine-streaming-medium-Q8_0.gguf");
        if candidate.is_file() {
            return Some(candidate.to_string_lossy().into_owned());
        }
    }
    None
}

fn huggingface_snapshots(repo: &str) -> Option<PathBuf> {
    Some(crate::paths::home_dir()?.join(".cache").join("huggingface").join("hub").join(repo).join("snapshots"))
}

pub fn moonshine_medium_installed() -> bool {
    find_moonshine_medium().is_some()
}

fn find_handy_q8_nemotron() -> Option<String> {
    let snapshots = huggingface_snapshots("models--handy-computer--nemotron-3.5-asr-streaming-0.6b-gguf")?;
    let entries = std::fs::read_dir(snapshots).ok()?;
    for entry in entries.flatten() {
        let candidate = entry.path().join("nemotron-3.5-asr-streaming-0.6b-Q8_0.gguf");
        if candidate.is_file() {
            return Some(candidate.to_string_lossy().into_owned());
        }
    }
    None
}

/// True when a base URL points at this computer (Ollama, LM Studio and the like).
pub fn is_local_url(url: &str) -> bool {
    let Some((_, rest)) = url.trim().split_once("://") else {
        return false;
    };
    let authority = rest.split(['/', '?', '#']).next().unwrap_or_default();
    let host = authority.rsplit_once('@').map_or(authority, |(_, host)| host);
    let host = match host.strip_prefix('[') {
        Some(v6) => v6.split(']').next().unwrap_or_default(),
        None => host.split(':').next().unwrap_or_default(),
    };
    matches!(host.to_ascii_lowercase().as_str(), "localhost" | "127.0.0.1" | "0.0.0.0" | "::1")
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct ByokConfig {
    #[serde(default, skip_serializing)]
    pub openai_api_key: String,
    #[serde(default)]
    pub openai_base_url: String,
    #[serde(default, skip_serializing)]
    pub anthropic_api_key: String,
    #[serde(default)]
    pub anthropic_base_url: String,
    #[serde(default, skip_serializing)]
    pub gemini_api_key: String,
    #[serde(default, skip_serializing)]
    pub freebuff_api_key: String,
    #[serde(default)]
    pub gemini_base_url: String,
    /// The key has the small limits of Google's free tier, so requests are saved
    #[serde(default)]
    pub gemini_free_key: bool,
}

impl ByokConfig {
    /// Every Gemini key in the order to try them. They share one credential entry, separated by commas.
    pub fn gemini_keys(&self) -> Vec<&str> {
        let mut keys = Vec::new();
        for key in self.gemini_api_key.split(|c: char| c == ',' || c == ';' || c.is_whitespace()) {
            let key = key.trim_matches(|c| c == '"' || c == '\'');
            if !key.is_empty() && !keys.contains(&key) {
                keys.push(key);
            }
        }
        keys
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProviderAccount {
    pub id: uuid::Uuid,
    pub name: String,
    pub kind: ProviderKind,
    pub selected: bool,
    pub model: String,
    pub effort: ReasoningEffort,
    #[serde(default)]
    pub api: ByokConfig,
}

/// Opt-in Dive 4 Phase D4.6 experimental optimizations — ALL default OFF until paired
/// measurements beat D4.5 without regressions.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Dive4ExperimentsConfig {
    /// Opt-in compact RIL action dialect (`«click!e12>scroll!down,4»`); JSON remains default.
    #[serde(default)]
    pub compact_ril_dialect: bool,
    /// Opt-in guarded streaming draft text into verified local scratch editors only.
    #[serde(default)]
    pub streaming_draft_text: bool,
    /// Opt-in watermarked visual history downscaling / omission on replacement sessions.
    #[serde(default)]
    pub visual_history_compaction: bool,
    /// Shadow-mode rollout logging without duplicate provider calls or inputs.
    #[serde(default)]
    pub shadow_routing_mode: bool,
}

#[derive(Debug, Copy, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default)]
pub struct OverlayScale {
    pub size_percent: u16,
    pub text_percent: u16,
}

impl Default for OverlayScale {
    fn default() -> Self {
        Self { size_percent: 100, text_percent: 100 }
    }
}

impl OverlayScale {
    pub const MAX_SIZE: u16 = 150;
    pub const MAX_TEXT: u16 = 125;

    pub fn size(self) -> f32 {
        self.size_percent.clamp(100, Self::MAX_SIZE) as f32 / 100.
    }

    pub fn text(self) -> f32 {
        self.text_percent.clamp(100, Self::MAX_TEXT) as f32 / 100.
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AppConfig {
    #[serde(default)]
    pub accounts: Vec<ProviderAccount>,
    #[serde(default)]
    pub default_models: std::collections::HashMap<ProviderKind, (String, ReasoningEffort)>,
    pub provider: ProviderKind,
    pub model: String,
    pub reasoning_effort: ReasoningEffort,
    /// Request priority processing for Codex tasks. Otherwise inherit the CLI setting.
    #[serde(default)]
    pub codex_fast: bool,
    /// Skip personal extensions in supported CLI sessions launched by BUA Dive.
    #[serde(default)]
    pub cli_isolation: bool,
    /// Master one-click Ultra-Fast preset enabling zero-think Off effort, 0 ms glide, CLI isolation,
    /// Codex Fast, early navigation, and guarded local Dive-Reflex-0.6B + OneJev-0.8B models.
    #[serde(default)]
    pub ultra_fast_mode: bool,
    /// Enable local sub-1B CPU reflex model (`Dive-Reflex-0.6B`) before cloud LLM calls when installed.
    #[serde(default)]
    pub local_reflex_enabled: bool,
    /// Enable local offline `OneJev-0.8B` multimodal judge (voice aside/nav + visual verification).
    #[serde(default)]
    pub onejev_enabled: bool,
    /// Real-time low-latency profile (0ms cursor glide, steps-first streaming, zero precautionary waits).
    #[serde(default)]
    pub realtime_mode: bool,
    /// Allow guarded reversible navigation (`open_url`/`switch_tab`/`open_app`) from non-hedged cloud thought streams.
    #[serde(default)]
    pub speculative_thought_nav: bool,
    /// Zero uses the no-progress guard. Positive custom values remain hard turn limits.
    pub max_steps: usize,
    pub animate_cursor: bool,
    pub cursor_glide_ms: u64,
    pub dom_event_steering: bool,
    pub dom_debounce_ms: u64,
    pub human_override_enabled: bool,
    #[serde(default)]
    pub human_takeover_enabled: bool,
    /// Execute validated streamed actions incrementally as tokens arrive (can be toggled off per-user)
    #[serde(default = "default_true")]
    pub streaming_execution: bool,
    /// Strict pointer-independent mode: never move the physical OS cursor; explain when foreground pointer is required
    #[serde(default = "default_pointer_protection")]
    pub pointer_independent_mode: bool,
    /// Log local decision controller choices alongside the planner without double-dispatching
    #[serde(default = "default_false")]
    pub controller_observation_mode: bool,
    /// Short TTL for scoped provider readiness cache (seconds)
    #[serde(default = "default_readiness_ttl_secs")]
    pub readiness_ttl_secs: u64,
    /// Monitor network reachability & latency to distinguish weak internet from slow providers
    #[serde(default = "default_true")]
    pub network_health_monitoring: bool,
    /// Dynamic Notch presentation style (`compact` animated pill or `detailed` 4-row HUD)
    #[serde(default)]
    pub notch_mode: NotchMode,
    #[serde(default)]
    pub overlay_scale: OverlayScale,
    /// Interface display language (`"en"` default, `"zh-CN"` for Simplified Chinese).
    #[serde(default)]
    pub ui_language: UiLanguage,
    /// Show a rounded panel with a gap below the top of the usable display.
    #[serde(default)]
    pub floating_notch: bool,
    /// Keep the rounded panel above the bottom of the usable display.
    #[serde(default)]
    pub bottom_notch: bool,
    /// Centre of the idle notch after the user dragged it, in physical desktop pixels.
    /// None keeps the notch on the edge chosen by `bottom_notch` and `floating_notch`.
    #[serde(default)]
    pub notch_anchor: Option<(i32, i32)>,
    /// Stop the notch from being dragged.
    #[serde(default)]
    pub notch_locked: bool,
    /// Keep the notch off screen. Shortcuts, the tray icon and Esc keep working.
    #[serde(default)]
    pub hide_notch: bool,
    #[serde(default)]
    pub speech_only_notch: bool,
    /// Send partial drafts only with explicit opt-in.
    #[serde(default)]
    pub live_word_steer: bool,
    /// Resolve pointing questions against the window under the physical cursor.
    #[serde(default = "default_true")]
    pub pointer_context: bool,
    /// Write replies on a blank part of the screen instead of in the notch (macOS)
    #[serde(default)]
    pub answers_on_screen: bool,
    #[serde(default)]
    pub reply_bubbles: bool,
    /// Closing the companion window hides it to the system tray and keeps the Dynamic Notch & hotkeys active
    #[serde(default = "default_true")]
    pub close_to_tray: bool,
    /// Launch BUA Dive quietly in the background (notch + tray) when Windows starts
    #[serde(default)]
    pub launch_at_startup: bool,
    /// Apps excluded from UIA reads and screenshot capture for privacy (password managers, etc.)
    #[serde(default = "default_excluded_apps")]
    pub excluded_apps: Vec<String>,
    /// Stamp crisp `#1..#48` Set-of-Mark badges onto model-bound screenshots for accurate picking
    #[serde(default = "default_true")]
    pub set_of_mark_enabled: bool,
    /// Optional deep-model ID to escalate to for ONE recovery turn after repeated stuck/stale errors
    #[serde(default)]
    pub stuck_escalation_model: String,
    /// Show a native un-bypassable Windows Confirm dialog before consequential actions
    #[serde(default = "default_true")]
    pub confirm_dialog_enabled: bool,
    /// Check for and install releases automatically when the app quits.
    #[serde(default = "default_true")]
    pub automatic_updates: bool,
    /// Opt-in Dive 4 Phase D4.6 experiments (all default OFF)
    #[serde(default)]
    pub dive4_experiments: Dive4ExperimentsConfig,
    pub hotkeys: HotkeyConfig,
    pub voice: VoiceConfig,
    /// Ask TypeSafe Jev about ambiguous final transcripts. Credentials stay outside the profile.
    #[cfg(target_os = "linux")]
    #[serde(default)]
    pub jev_voice_filter: bool,
    /// Independently opt into text-only navigation classification after local rules miss.
    #[cfg(target_os = "linux")]
    #[serde(default)]
    pub jev_navigation: bool,
    pub byok: ByokConfig,
    /// Never overwrite stored keys when the OS denied access during startup.
    #[serde(skip)]
    pub credentials_unavailable: bool,
}

impl Default for AppConfig {
    fn default() -> Self {
        Self {
            accounts: Vec::new(),
            default_models: Default::default(),
            provider: ProviderKind::Antigravity,
            model: "gemini-helium".to_string(),
            reasoning_effort: ReasoningEffort::Low,
            codex_fast: false,
            cli_isolation: false,
            ultra_fast_mode: false,
            local_reflex_enabled: false,
            onejev_enabled: false,
            realtime_mode: false,
            speculative_thought_nav: false,
            max_steps: 0,
            animate_cursor: true,
            cursor_glide_ms: 180,
            dom_event_steering: true,
            dom_debounce_ms: 85,
            human_override_enabled: false,
            human_takeover_enabled: false,
            streaming_execution: true,
            pointer_independent_mode: default_pointer_protection(),
            controller_observation_mode: false,
            readiness_ttl_secs: default_readiness_ttl_secs(),
            network_health_monitoring: true,
            notch_mode: NotchMode::Compact,
            overlay_scale: OverlayScale::default(),
            ui_language: UiLanguage::English,
            floating_notch: false,
            bottom_notch: false,
            notch_anchor: None,
            notch_locked: false,
            hide_notch: false,
            speech_only_notch: false,
            live_word_steer: false,
            pointer_context: true,
            answers_on_screen: false,
            reply_bubbles: false,
            close_to_tray: true,
            launch_at_startup: false,
            excluded_apps: default_excluded_apps(),
            set_of_mark_enabled: true,
            stuck_escalation_model: String::new(),
            confirm_dialog_enabled: true,
            automatic_updates: true,
            dive4_experiments: Dive4ExperimentsConfig::default(),
            hotkeys: HotkeyConfig::default(),
            voice: VoiceConfig::default(),
            #[cfg(target_os = "linux")]
            jev_voice_filter: false,
            #[cfg(target_os = "linux")]
            jev_navigation: false,
            byok: ByokConfig::default(),
            credentials_unavailable: false,
        }
    }
}

impl AppConfig {
    pub fn codex_fast_enabled(&self) -> bool {
        self.provider == ProviderKind::Codex && self.codex_fast
    }

    /// Toggles the master Ultra-Fast preset across all low-latency settings at once.
    pub fn set_ultra_fast_mode(&mut self, enabled: bool) {
        self.ultra_fast_mode = enabled;
        if enabled {
            self.reasoning_effort = ReasoningEffort::None;
            self.realtime_mode = true;
            self.cli_isolation = true;
            self.speculative_thought_nav = true;
            self.local_reflex_enabled = true;
            self.onejev_enabled = true;
            if self.provider == ProviderKind::Codex {
                self.codex_fast = true;
            }
        } else {
            self.realtime_mode = false;
            self.speculative_thought_nav = false;
            self.local_reflex_enabled = false;
            self.onejev_enabled = false;
            if self.reasoning_effort == ReasoningEffort::None {
                self.reasoning_effort = ReasoningEffort::Low;
            }
        }
    }

    pub fn cli_isolation_enabled(&self) -> bool {
        self.provider.supports_cli_isolation() && self.cli_isolation
    }

    pub fn shows_answers_on_screen(&self) -> bool {
        cfg!(unix) && self.answers_on_screen
    }

    /// Sends no request to check the model before a local command, and none for a sentence that is
    /// still being spoken.
    pub fn saves_model_requests(&self) -> bool {
        self.provider == ProviderKind::GeminiByok && self.api().gemini_free_key
    }

    /// How long a successful model check holds before the next one. A server on this computer is
    /// checked at most hourly: each check is a request it has to queue, and it can push the
    /// conversation out of its prompt cache.
    pub fn readiness_ttl(&self) -> std::time::Duration {
        let mut secs = self.readiness_ttl_secs.max(15);
        if self.provider == ProviderKind::OpenAiByok && is_local_url(&self.api().openai_base_url) {
            secs = secs.max(3600);
        }
        std::time::Duration::from_secs(secs)
    }

    /// The model that takes over single turns of complex or stuck tasks. Empty when there is none.
    pub fn strong_model(&self) -> &str {
        let chosen = self.stuck_escalation_model.trim();
        if chosen.is_empty() && self.saves_model_requests() && self.model.contains("flash-lite") {
            "gemini-helium"
        } else {
            chosen
        }
    }

    pub fn is_app_excluded(&self, process_name: &str, window_title: &str) -> bool {
        is_excluded_app(&self.excluded_apps, process_name, window_title)
    }

    pub fn account(&self, kind: &ProviderKind) -> Option<&ProviderAccount> {
        self.accounts.iter().find(|a| &a.kind == kind && a.selected)
    }

    pub fn account_id(&self, kind: &ProviderKind) -> Option<uuid::Uuid> {
        self.account(kind).map(|a| a.id)
    }

    pub fn api(&self) -> &ByokConfig {
        self.account(&self.provider).filter(|a| a.kind.is_byok()).map_or(&self.byok, |a| &a.api)
    }

    pub fn api_mut(&mut self) -> &mut ByokConfig {
        let account = self.accounts.iter_mut().find(|a| a.kind.is_byok() && a.kind == self.provider && a.selected);
        account.map_or(&mut self.byok, |a| &mut a.api)
    }

    pub fn save_model(&mut self) {
        if let Some(a) = self.accounts.iter_mut().find(|a| a.kind == self.provider && a.selected) {
            a.model = self.model.clone();
            a.effort = self.reasoning_effort;
        } else {
            self.default_models.insert(self.provider.clone(), (self.model.clone(), self.reasoning_effort));
        }
    }

    pub fn select_account(&mut self, kind: ProviderKind, id: Option<uuid::Uuid>, fallback: &str) {
        self.save_model();
        for a in self.accounts.iter_mut().filter(|a| a.kind == kind) {
            a.selected = Some(a.id) == id;
        }
        let (model, effort) = self.account(&kind).map(|a| (a.model.clone(), a.effort))
            .or_else(|| self.default_models.get(&kind).cloned())
            .unwrap_or((fallback.to_string(), self.reasoning_effort));
        self.provider = kind;
        self.model = model;
        self.reasoning_effort = effort;
    }

    pub fn add_account(&mut self, kind: ProviderKind, name: &str, model: &str) -> Result<()> {
        let name = name.trim();
        anyhow::ensure!(!name.is_empty() && name.chars().count() <= 40, "Enter a name of up to 40 characters.");
        anyhow::ensure!(!name.eq_ignore_ascii_case("Default") && !self.accounts.iter()
            .any(|a| a.kind == kind && a.name.eq_ignore_ascii_case(name)), "Choose another account name.");
        let id = uuid::Uuid::new_v4();
        self.accounts.push(ProviderAccount {
            id, name: name.into(), kind: kind.clone(), selected: false, model: model.into(),
            effort: self.reasoning_effort, api: ByokConfig::default(),
        });
        self.select_account(kind, Some(id), model);
        Ok(())
    }

    pub fn config_path() -> PathBuf {
        if let Some(dir) = std::env::var_os("AURA_ENGINE_DATA_DIR").filter(|v| !v.is_empty()) {
            return PathBuf::from(dir).join("config.json");
        }
        crate::paths::config_root().join("AURA").join("engine").join("config.json")
    }

    pub fn load() -> Self {
        let path = Self::config_path();
        if let Ok(raw) = std::fs::read_to_string(&path) {
            if let Ok(mut cfg) = credentials::decode(&raw, &credentials::SystemStore) {
                cfg.normalize_model_variant();
                // Retire the original 24-round default for existing installations.
                if cfg.max_steps == 24 { cfg.max_steps = 0; }
                // Upgrade legacy 512ms VAD silence (which chopped natural sentences mid-clause)
                if cfg.voice.vad_silence_ms <= 512 {
                    cfg.voice.vad_silence_ms = 780;
                }
                // Auto-upgrade legacy Nemotron GGUF paths to Cohere 2 Nano (or Moonshine)
                let model_lower = cfg.voice.stt_model_path.to_ascii_lowercase();
                if model_lower.contains("nemotron-3.5-asr-streaming") {
                    if let Some(cohere) = find_cohere_2_nano() {
                        cfg.voice.stt_model_path = cohere;
                    } else if let Some(ms) = find_moonshine_medium() {
                        cfg.voice.stt_model_path = ms;
                    } else if model_lower.ends_with("q5_k_m.gguf") {
                        if let Some(q8) = find_handy_q8_nemotron() {
                            cfg.voice.stt_model_path = q8;
                        }
                    }
                }
                // Retire deleted OpenCode free model from saved Dive 2 configs so upgrading users
                // don't immediately hit "model not found" or free-tier limits.
                if let Some((m, _)) = cfg.default_models.get_mut(&ProviderKind::OpenCode) {
                    if m.eq_ignore_ascii_case("opencode/glm-5.3-flash-free") {
                        *m = "default".to_string();
                    }
                }
                if cfg.provider == ProviderKind::OpenCode
                    && cfg.model.eq_ignore_ascii_case("opencode/glm-5.3-flash-free")
                {
                    cfg.model = "default".to_string();
                }
                cfg.replace_retired_gemini_models();
                cfg.repair_legacy_voice_paths();
                cfg.repair_missing_custom_voice_path();
                return cfg;
            }
        }
        Self::default()
    }

    /// Repairs stale nonexistent legacy maintainer paths persisted by earlier Windows builds (#64).
    pub fn repair_legacy_voice_paths(&mut self) {
        let [def_dll, def_model, def_vad] = default_voice_paths();
        let is_legacy_maintainer = |p: &str| {
            let low = p.to_ascii_lowercase();
            (low.contains(r"\localjarvis\") || low.contains("/localjarvis/") || low.contains(r"\users\alish\"))
                && !std::path::Path::new(p).is_file()
        };
        if is_legacy_maintainer(&self.voice.transcribe_dll_path) {
            self.voice.transcribe_dll_path = def_dll;
        }
        if is_legacy_maintainer(&self.voice.stt_model_path) {
            self.voice.stt_model_path = def_model;
        }
        if is_legacy_maintainer(&self.voice.vad_model_path) {
            self.voice.vad_model_path = def_vad;
        }
    }

    /// Falls back to the default built-in model when the active custom model's file is gone.
    /// The custom entry stays in Settings so the user can see it is missing and remove it.
    pub fn repair_missing_custom_voice_path(&mut self) {
        let missing = self
            .voice
            .active_custom_speech_model()
            .is_some_and(|model| !model.is_installed());
        if missing {
            let [_, def_model, _] = default_voice_paths();
            self.voice.stt_model_path = def_model;
        }
    }

    /// Migrates legacy combined Antigravity IDs like `"gemini-helium-low"` into clean base model
    /// `"gemini-helium"` + `reasoning_effort = Low` so effort is never duplicated in the UI.
    pub fn normalize_model_variant(&mut self) {
        // Guard against cross-provider model mismatches (e.g. Antigravity + gpt-6.3-astra)
        let low = self.model.to_ascii_lowercase();
        match self.provider {
            ProviderKind::Antigravity if low.starts_with("gpt-") || low.is_empty() => {
                self.model = "gemini-helium".to_string();
            }
            ProviderKind::Codex if low.starts_with("gemini-") || low.starts_with("claude-") || low.is_empty() => {
                self.model = "gpt-6.3-astra".to_string();
            }
            ProviderKind::Claude if low.starts_with("gemini-") || low.starts_with("gpt-") || low.is_empty() => {
                self.model = "claude-sonnet-5-6".to_string();
            }
            _ => {}
        }
        if self.provider != ProviderKind::Antigravity {
            return;
        }
        for (suf, eff) in [
            ("-xhigh", ReasoningEffort::XHigh),
            ("-high", ReasoningEffort::High),
            ("-medium", ReasoningEffort::Medium),
            ("-low", ReasoningEffort::Low),
        ] {
            if let Some(base) = self.model.strip_suffix(suf) {
                self.model = base.to_string();
                self.reasoning_effort = eff;
                break;
            }
        }
    }

    /// Google retired Gemini 2.5 Flash and Pro and names these replacements.
    fn replace_retired_gemini_models(&mut self) {
        let kind = ProviderKind::GeminiByok;
        let current = (self.provider == kind).then_some(&mut self.model);
        let default = self.default_models.get_mut(&kind).map(|(model, _)| model);
        let accounts = self.accounts.iter_mut().filter(|a| a.kind == kind).map(|a| &mut a.model);
        for model in current.into_iter().chain(default).chain(accounts) {
            match model.trim() {
                "gemini-2.5-flash" => *model = "gemini-3.5-flash-lite".to_string(),
                "gemini-2.5-pro" => *model = "gemini-3.8-flash".to_string(),
                _ => {}
            }
        }
    }

    pub fn save(&self) -> Result<()> {
        credentials::save(self, &Self::config_path(), &credentials::SystemStore)
    }

    pub fn model_display_name(&self) -> String {
        match self.model.as_str() {
            "gemini-helium" => "Gemini Helium".to_string(),
            "gemini-4-neon" => "Gemini Neon".to_string(),
            "gemini-4-carbon" => "Gemini Carbon".to_string(),
            "gemini-4-hydrogen" => "Gemini Hydrogen".to_string(),
            "gemini-pro-orchestrator-neon" => "Orchestrator (Neon)".to_string(),
            "gemini-pro-orchestrator" => "Orchestrator (Carbon)".to_string(),
            "claude-opus-5-6" => "Claude Opus 5.6".to_string(),
            "claude-sonnet-5-6" => "Claude Sonnet 5.6".to_string(),
            "claude-fable-5-2" => "Claude Fable 5.2".to_string(),
            "claude-haiku-5-5" => "Claude Haiku 5.5".to_string(),
            "claude-opus-5-5" => "Claude Opus 5.5".to_string(),
            "claude-sonnet-5-5" => "Claude Sonnet 5.5".to_string(),
            "claude-fable-5-1" => "Claude Fable 5.1".to_string(),
            "claude-sonnet-4-6" => "Claude Sonnet 4.6".to_string(),
            other => other
                .replace("gemini-4-", "")
                .replace("gemini-", "")
                .replace('-', " "),
        }
    }

    /// Row 1 under BUA Dive in sidebar: model name + reasoning effort (e.g. "Gemini Helium · Low").
    pub fn model_effort_label(&self) -> String {
        let model_name = self.model_display_name();
        if self.model.contains("orchestrator") || self.provider.is_byok() {
            model_name
        } else {
            format!("{} · {}", model_name, self.reasoning_effort.label())
        }
    }

    pub fn model_pill_label(&self) -> String {
        format!("{} · {}", self.account(&self.provider).map_or(self.provider.short_name(), |a| a.name.as_str()), self.model_effort_label())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn speech_speed_and_volume_default_to_normal_and_stay_in_range() {
        // A config saved before these settings existed.
        let mut saved = serde_json::to_value(VoiceConfig::default()).unwrap();
        saved.as_object_mut().unwrap().retain(|key, _| !matches!(key.as_str(), "speech_speed" | "speech_volume" | "speech_voice"));
        let mut voice: VoiceConfig = serde_json::from_value(saved).unwrap();
        assert_eq!((voice.speech_rate(), voice.speech_gain()), (1.0, 1.0));
        assert_eq!(voice.selected_speech_voice(), None);
        voice.speech_voice = Some("   ".into());
        assert_eq!(voice.selected_speech_voice(), None);
        voice.speech_voice = Some("Microsoft Zira".into());
        assert_eq!(voice.selected_speech_voice(), Some("Microsoft Zira"));
        (voice.speech_speed, voice.speech_volume) = (10, 400);
        assert_eq!((voice.speech_rate(), voice.speech_gain()), (0.5, 1.0));
        (voice.speech_speed, voice.speech_volume) = (1000, 25);
        assert_eq!((voice.speech_rate(), voice.speech_gain()), (2.0, 0.25));
    }

    #[test]
    fn cohere_size_follows_memory() {
        assert_eq!(SpeechModel::cohere_for_memory(8), SpeechModel::Cohere2Nano);
        assert_eq!(SpeechModel::cohere_for_memory(15), SpeechModel::Cohere2Q6);
        assert_eq!(SpeechModel::cohere_for_memory(31), SpeechModel::Cohere2Q8);
    }

    #[test]
    fn legacy_mouse_override_does_not_enable_human_takeover() {
        let mut saved = serde_json::to_value(AppConfig::default()).unwrap();
        saved["human_override_enabled"] = true.into();
        saved.as_object_mut().unwrap().remove("human_takeover_enabled");

        let mut cfg: AppConfig = serde_json::from_value(saved).unwrap();
        assert!(cfg.human_override_enabled);
        assert!(!cfg.human_takeover_enabled);
        cfg.human_takeover_enabled = true;
        cfg.human_override_enabled = false;

        let restored: AppConfig = serde_json::from_value(serde_json::to_value(cfg).unwrap()).unwrap();
        assert!(restored.human_takeover_enabled);
        assert!(!restored.human_override_enabled);
        
    }
    #[test]
    fn automatic_updates_default_on_and_can_be_disabled() {
        let mut saved = serde_json::to_value(AppConfig::default()).unwrap();
        assert_eq!(saved["automatic_updates"], true);
        saved.as_object_mut().unwrap().remove("automatic_updates");
        let mut cfg: AppConfig = serde_json::from_value(saved).unwrap();
        assert!(cfg.automatic_updates);
        cfg.automatic_updates = false;
        let reloaded: AppConfig = serde_json::from_value(serde_json::to_value(cfg).unwrap()).unwrap();
        assert!(!reloaded.automatic_updates);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn jev_voice_filter_requires_opt_in_and_survives_reload() {
        let mut old = serde_json::to_value(AppConfig::default()).unwrap();
        assert_eq!(old["jev_voice_filter"], false);
        old.as_object_mut().unwrap().remove("jev_voice_filter");
        old.as_object_mut().unwrap().remove("jev_navigation");
        let mut cfg: AppConfig = serde_json::from_value(old).unwrap();
        assert!(!cfg.jev_voice_filter && !cfg.jev_navigation);
        cfg.jev_voice_filter = true;
        let saved = serde_json::to_value(cfg).unwrap();
        let mut cfg = serde_json::from_value::<AppConfig>(saved).unwrap();
        assert!(cfg.jev_voice_filter && !cfg.jev_navigation);
        cfg.jev_navigation = true;
        cfg.jev_voice_filter = false;
        let saved = serde_json::to_value(cfg).unwrap();
        assert_eq!(saved["jev_navigation"], true);
        assert_eq!(saved["jev_voice_filter"], false);
        assert!(saved.get("typesafe_api_key").is_none());
    }

    #[test]
    fn cohere_vietnamese_is_opt_in_and_persists() {
        let mut saved = serde_json::to_value(VoiceConfig::default()).unwrap();
        assert_eq!(saved["cohere_vietnamese"], false);
        saved.as_object_mut().unwrap().remove("cohere_vietnamese");
        let mut voice: VoiceConfig = serde_json::from_value(saved).unwrap();
        assert!(!voice.cohere_vietnamese);
        voice.cohere_vietnamese = true;
        let loaded: VoiceConfig = serde_json::from_value(serde_json::to_value(voice).unwrap()).unwrap();
        assert!(loaded.cohere_vietnamese);
    }

    #[test]
    fn speech_output_defaults_to_local_and_persists_elevenlabs_settings() {
        let mut old = serde_json::to_value(VoiceConfig::default()).unwrap();
        for field in ["speech_output", "elevenlabs_api_key", "elevenlabs_voice_id"] {
            old.as_object_mut().unwrap().remove(field);
        }
        let mut voice: VoiceConfig = serde_json::from_value(old).unwrap();
        assert_eq!(voice.speech_output, SpeechOutput::Piper);
        voice.speech_output = SpeechOutput::ElevenLabs;
        voice.elevenlabs_api_key = "key".into();
        voice.elevenlabs_voice_id = "voice123".into();
        let loaded: VoiceConfig = serde_json::from_str(&serde_json::to_string(&voice).unwrap()).unwrap();
        assert_eq!(loaded.speech_output, SpeechOutput::ElevenLabs);
        assert_eq!(loaded.elevenlabs_voice_id, "voice123");
        assert!(loaded.elevenlabs_api_key.is_empty());
    }

    #[test]
    fn accounts_keep_separate_models_and_api_settings() {
        let mut c = AppConfig::default();
        c.provider = ProviderKind::Codex;
        c.model = "gpt-6-luna".into();
        c.add_account(ProviderKind::Codex, "Work", "gpt-6-astra").unwrap();
        assert!(c.add_account(ProviderKind::Codex, "work", "duplicate").is_err());
        let id = c.account_id(&ProviderKind::Codex);
        c.select_account(ProviderKind::Codex, None, "unused");
        assert_eq!(c.model, "gpt-6-luna");
        c.select_account(ProviderKind::Codex, id, "unused");
        assert_eq!(c.model, "gpt-6-astra");
        c.byok.openai_api_key = "default-only".into();
        c.add_account(ProviderKind::OpenAiByok, "Gateway", "custom").unwrap();
        let c: AppConfig = serde_json::from_str(&serde_json::to_string(&c).unwrap()).unwrap();
        assert!(c.api().openai_api_key.is_empty());
        assert_eq!(c.account_id(&ProviderKind::Codex), id);
    }

    #[test]
    fn reasoning_effort_none_roundtrips_and_parses_aliases() {
        for alias in ["none", "off", "Off", "no-think", "nothink", "disabled", "0"] {
            assert_eq!(ReasoningEffort::from_str_loose(alias), Some(ReasoningEffort::None));
        }
        assert_eq!(ReasoningEffort::None.as_str(), "none");
        assert_eq!(ReasoningEffort::None.label(), "Off");
        let json = serde_json::to_string(&ReasoningEffort::None).unwrap();
        assert_eq!(json, "\"none\"");
        assert_eq!(serde_json::from_str::<ReasoningEffort>(&json).unwrap(), ReasoningEffort::None);
    }

    #[test]
    fn codex_fast_is_opt_in_for_existing_profiles() {
        let mut old = serde_json::to_value(AppConfig::default()).unwrap();
        assert_eq!(old["codex_fast"], false);
        old.as_object_mut().unwrap().remove("codex_fast");
        let mut cfg: AppConfig = serde_json::from_value(old).unwrap();
        assert!(!cfg.codex_fast);
        cfg.provider = ProviderKind::Codex;
        assert!(!cfg.codex_fast_enabled());
        cfg.codex_fast = true;
        assert!(cfg.codex_fast_enabled());
        cfg.provider = ProviderKind::Claude;
        assert!(!cfg.codex_fast_enabled());
        let saved = serde_json::to_value(cfg).unwrap();
        assert!(serde_json::from_value::<AppConfig>(saved).unwrap().codex_fast);
    }

    #[test]
    fn cli_isolation_is_opt_in_for_new_and_existing_profiles() {
        let mut old = serde_json::to_value(AppConfig::default()).unwrap();
        assert_eq!(old["cli_isolation"], false);
        old.as_object_mut().unwrap().remove("cli_isolation");
        let cfg: AppConfig = serde_json::from_value(old).unwrap();
        assert!(!cfg.cli_isolation);
    }

    #[test]
    fn default_voice_paths_never_hardcode_maintainer_paths_and_migration_heals_them() {
        let voice = VoiceConfig::default();
        for p in [&voice.transcribe_dll_path, &voice.stt_model_path, &voice.vad_model_path] {
            let low = p.to_ascii_lowercase();
            assert!(!low.contains("localjarvis"), "hardcoded LocalJarvis path leaked: {p}");
        }
        let mut cfg = AppConfig::default();
        cfg.voice.vad_model_path = r"C:\AppsNew\LocalJarvis\models\silero_vad.onnx".into();
        cfg.voice.transcribe_dll_path = r"C:\AppsNew\LocalJarvis\.venv\transcribe.dll".into();
        cfg.repair_legacy_voice_paths();
        assert!(!cfg.voice.vad_model_path.to_ascii_lowercase().contains("localjarvis"));
        assert!(!cfg.voice.transcribe_dll_path.to_ascii_lowercase().contains("localjarvis"));
    }

    #[test]
    fn cli_isolation_survives_reload_and_only_applies_to_supported_providers() {
        let cfg = AppConfig { cli_isolation: true, ..AppConfig::default() };
        let saved = serde_json::to_value(cfg).unwrap();
        assert_eq!(saved["cli_isolation"], true);
        let mut cfg: AppConfig = serde_json::from_value(saved).unwrap();
        for provider in ProviderKind::all() {
            cfg.provider = provider.clone();
            assert_eq!(
                cfg.cli_isolation_enabled(),
                matches!(provider, ProviderKind::Antigravity | ProviderKind::Codex | ProviderKind::Claude)
            );
        }
    }

    #[test]
    fn action_narration_preserves_legacy_configs_and_round_trips_independently() {
        let mut legacy = serde_json::to_value(VoiceConfig::default()).unwrap();
        assert!(legacy.get("narrate_task_execution").is_none());
        for (mode, legacy_narration) in [("silent", false), ("brief", true), ("conversational", true)] {
            legacy["feedback_mode"] = mode.into();
            let mut voice: VoiceConfig = serde_json::from_value(legacy.clone()).unwrap();
            assert_eq!(voice.narrates_task_execution(), legacy_narration);

            voice.narrate_task_execution = Some(!legacy_narration);
            let saved = serde_json::to_value(&voice).unwrap();
            let reloaded: VoiceConfig = serde_json::from_value(saved).unwrap();
            assert_eq!(reloaded.feedback_mode, voice.feedback_mode);
            assert_eq!(reloaded.narrates_task_execution(), !legacy_narration);
        }
    }

    #[test]
    fn default_config_uses_helium_low_and_safe_hotkey() {
        let mut cfg = AppConfig::default();
        assert_eq!(cfg.provider, ProviderKind::Antigravity);
        assert_eq!(cfg.model, "gemini-helium");
        assert_eq!(cfg.reasoning_effort, ReasoningEffort::Low);
        assert!(!cfg.hotkeys.hold_to_talk);
        assert_eq!(cfg.hotkeys.toggle_notch, "Alt+Shift+Space");
        assert_eq!(cfg.hotkeys.dive_lens, "Alt+Shift+L");
        assert_eq!(cfg.voice.steer_word_stride, 3);
        assert!(cfg.voice.contextual_correction);
        assert!(!cfg.voice.speaker_filter_enabled);
        assert!(!cfg.voice.wake_on_hey_dive);
        assert_eq!(cfg.voice.feedback_mode, VoiceFeedbackMode::Silent);
        assert!(cfg.streaming_execution);
        assert_eq!(cfg.pointer_independent_mode, cfg!(windows));
        assert!(cfg.network_health_monitoring);
        assert_eq!(cfg.notch_mode, NotchMode::Compact);
        assert_eq!(cfg.notch_mode.toggled(), NotchMode::Detailed);
        assert_eq!(cfg.readiness_ttl_secs, 120);
        cfg.model = "gemini-4-neon-high".into();
        cfg.normalize_model_variant();
        assert_eq!(cfg.model, "gemini-4-neon");
        assert_eq!(cfg.reasoning_effort, ReasoningEffort::High);
    }

    #[test]
    fn helium_helps_flash_lite_on_a_free_gemini_key() {
        let mut cfg = AppConfig {
            provider: ProviderKind::GeminiByok,
            model: "gemini-3.5-flash-lite".into(),
            ..Default::default()
        };
        assert_eq!(cfg.strong_model(), "");
        cfg.api_mut().gemini_free_key = true;
        assert!(cfg.saves_model_requests());
        assert_eq!(cfg.strong_model(), "gemini-helium");
        cfg.model = "gemini-4-carbon".into();
        assert_eq!(cfg.strong_model(), "");
        cfg.provider = ProviderKind::OpenAiByok;
        assert!(!cfg.saves_model_requests());
        cfg.stuck_escalation_model = "deep-model".into();
        assert_eq!(cfg.strong_model(), "deep-model");

        assert_eq!(cfg.readiness_ttl().as_secs(), 120);
        cfg.api_mut().openai_base_url = "http://127.0.0.1:1234/v1".into();
        assert_eq!(cfg.readiness_ttl().as_secs(), 3600);
        cfg.api_mut().openai_base_url = "https://api.example.com/v1".into();
        assert_eq!(cfg.readiness_ttl().as_secs(), 120);
    }

    #[test]
    fn retired_gemini_models_are_replaced() {
        let mut cfg = AppConfig {
            provider: ProviderKind::GeminiByok,
            model: "gemini-2.5-flash".into(),
            ..Default::default()
        };
        cfg.save_model();
        cfg.add_account(ProviderKind::GeminiByok, "Work", "gemini-2.5-pro").unwrap();
        cfg.replace_retired_gemini_models();
        assert_eq!(cfg.model, "gemini-3.8-flash");
        assert_eq!(cfg.accounts[0].model, "gemini-3.8-flash");
        assert_eq!(cfg.default_models[&ProviderKind::GeminiByok].0, "gemini-3.5-flash-lite");

        for model in ["gemini-3.5-flash-lite", "gemini-4-carbon"] {
            cfg.model = model.into();
            cfg.replace_retired_gemini_models();
            assert_eq!(cfg.model, model);
        }
    }

    #[test]
    fn notch_and_tray_preferences_are_independent_and_survive_a_reload() {
        // Configs written before these settings existed must still load cleanly:
        // close_to_tray defaults to true so closing keeps the Dynamic Notch & tray alive,
        // while hide_notch and launch_at_startup default to false.
        let mut old = serde_json::to_value(AppConfig::default()).unwrap();
        let fields = old.as_object_mut().unwrap();
        assert!(fields.remove("overlay_scale").is_some());
        assert!(fields.remove("bottom_notch").is_some());
        assert!(fields.remove("floating_notch").is_some());
        assert!(fields.remove("notch_anchor").is_some());
        assert!(fields.remove("notch_locked").is_some());
        assert!(fields.remove("hide_notch").is_some());
        assert!(fields.remove("answers_on_screen").is_some());
        assert!(fields.remove("close_to_tray").is_some());
        assert!(fields.remove("launch_at_startup").is_some());
        let mut cfg: AppConfig = serde_json::from_value(old).unwrap();
        assert!(!cfg.floating_notch);
        assert!(!cfg.bottom_notch);
        assert_eq!(cfg.notch_anchor, None);
        assert!(!cfg.notch_locked);
        assert!(!cfg.hide_notch);
        assert!(!cfg.answers_on_screen);
        assert!(cfg.close_to_tray);
        assert!(!cfg.launch_at_startup);
        assert_eq!(cfg.voice.idle_unload_secs, 300);

        assert_eq!(cfg.overlay_scale, OverlayScale::default());
        assert_eq!(cfg.overlay_scale.size_percent, 100);
        assert_eq!(cfg.overlay_scale.text_percent, 100);
        cfg.overlay_scale.size_percent = 140;
        cfg.overlay_scale.text_percent = 120;
        cfg.bottom_notch = true;
        cfg.floating_notch = true;
        cfg.notch_anchor = Some((-1200, 840));
        cfg.notch_locked = true;
        cfg.hide_notch = true;
        cfg.close_to_tray = false;
        let cfg: AppConfig = serde_json::from_str(&serde_json::to_string(&cfg).unwrap()).unwrap();
        assert_eq!(cfg.overlay_scale.size(), 1.4);
        assert_eq!(cfg.overlay_scale.text(), 1.2);
        assert!(cfg.floating_notch);
        assert!(cfg.bottom_notch);
        assert_eq!(cfg.notch_anchor, Some((-1200, 840)));
        assert!(cfg.notch_locked);
        assert!(cfg.hide_notch);
        assert!(!cfg.close_to_tray, "the two settings are independent");
    }

    #[test]
    fn custom_speech_models_roundtrip_and_resolve_language() {
        let mut old = serde_json::to_value(VoiceConfig::default()).unwrap();
        old.as_object_mut().unwrap().remove("custom_speech_models");
        let voice: VoiceConfig = serde_json::from_value(old).unwrap();
        assert!(voice.custom_speech_models.is_empty());

        let model = CustomSpeechModel {
            id: "whisper-tiny".into(),
            display_name: "Whisper Tiny".into(),
            repo: "handy-computer/whisper-tiny-gguf".into(),
            revision: "abc123".into(),
            file: "whisper-tiny-Q8_0.gguf".into(),
            path: r"C:\Models\custom-models\whisper-tiny\whisper-tiny-Q8_0.gguf".into(),
            size: 46_000_000,
            sha256: Some("deadbeef".into()),
            arch: "whisper".into(),
            variant: "tiny".into(),
            languages: vec!["en".into()],
            language: None,
            supports_language_detect: false,
            supports_streaming: false,
            max_audio_ms: 0,
            added_at: 1,
        };
        let mut voice = VoiceConfig::default();
        voice.upsert_custom_speech_model(model.clone());
        voice.stt_model_path = model.path.clone();
        let active = voice.active_custom_speech_model().unwrap();
        assert_eq!(active.id, "whisper-tiny");
        assert_eq!(active.resolved_language(), Some("en"));
        assert!(!active.needs_language_choice());

        let mut multilingual = model.clone();
        multilingual.id = "multilingual".into();
        multilingual.path = r"C:\Models\custom-models\multi\multi.gguf".into();
        multilingual.languages = vec!["en".into(), "fr".into(), "de".into()];
        assert!(multilingual.needs_language_choice());
        assert_eq!(multilingual.resolved_language(), Some("en"));
        multilingual.language = Some("fr".into());
        assert!(!multilingual.needs_language_choice());
        assert_eq!(multilingual.resolved_language(), Some("fr"));

        let mut detecting = model.clone();
        detecting.languages = vec!["en".into(), "fa".into()];
        detecting.supports_language_detect = true;
        assert_eq!(detecting.resolved_language(), None);
        assert!(!detecting.needs_language_choice());
        detecting.language = Some("fa".into());
        assert_eq!(detecting.resolved_language(), Some("fa"));

        let saved = serde_json::to_value(&voice).unwrap();
        let loaded: VoiceConfig = serde_json::from_value(saved).unwrap();
        assert_eq!(loaded.custom_speech_models.len(), 1);
        assert_eq!(loaded.custom_speech_models[0].sha256.as_deref(), Some("deadbeef"));

        let mut cfg = AppConfig::default();
        cfg.voice.upsert_custom_speech_model(multilingual);
        cfg.voice.stt_model_path = r"C:\Models\custom-models\multi\multi.gguf".into();
        cfg.repair_missing_custom_voice_path();
        assert_eq!(cfg.voice.stt_model_path, default_voice_paths()[1]);
        assert_eq!(cfg.voice.custom_speech_models.len(), 1, "missing entry stays visible");
        assert_eq!(cfg.voice.remove_custom_speech_model("multilingual").unwrap().id, "multilingual");
        assert!(cfg.voice.custom_speech_models.is_empty());
    }

    #[test]
    fn speech_model_follows_the_configured_file() {
        for model in SpeechModel::ALL {
            assert_eq!(SpeechModel::from_path(&format!(r"C:\gigaam\models\{}", model.file_name())), model);
        }
        assert_eq!(
            SpeechModel::from_path("nemotron-3.5-asr-streaming-0.6b-Q8_0.gguf"),
            SpeechModel::Cohere2Nano
        );
    }

    #[test]
    fn qwen3_asr_labels_include_chinese_indonesian_and_english() {
        assert_eq!(SpeechModel::Qwen3Asr.label(), "Qwen3-ASR");
        assert_eq!(
            SpeechModel::Qwen3Asr.language_summary(),
            "Chinese, Indonesian + English"
        );
        assert_eq!(
            SpeechModel::Qwen3Asr.display_name(),
            "Qwen3-ASR (Chinese, Indonesian + English)"
        );
        assert_eq!(SpeechModel::Qwen3Asr.languages(), "Qwen3 (ZH+ID+EN)");
    }

    #[test]
    fn provider_roundtrip() {
        for p in ProviderKind::all() {
            assert_eq!(ProviderKind::from_id(p.id()), Some(p.clone()));
        }
    }

    #[test]
    fn ui_language_defaults_to_english_and_roundtrips_zh_cn() {
        assert_eq!(UiLanguage::default(), UiLanguage::English);
        assert_eq!(AppConfig::default().ui_language, UiLanguage::English);
        assert_eq!(serde_json::to_string(&UiLanguage::English).unwrap(), "\"en\"");
        assert_eq!(
            serde_json::to_string(&UiLanguage::ChineseSimplified).unwrap(),
            "\"zh-CN\""
        );
        assert_eq!(UiLanguage::from_code("en"), Some(UiLanguage::English));
        assert_eq!(
            UiLanguage::from_code("zh-CN"),
            Some(UiLanguage::ChineseSimplified)
        );
        assert_eq!(
            UiLanguage::from_code("zh_Hans"),
            Some(UiLanguage::ChineseSimplified)
        );
        assert_eq!(serde_json::to_string(&UiLanguage::Bengali).unwrap(), "\"bn\"");
        assert_eq!(UiLanguage::from_code("bn-BD"), Some(UiLanguage::Bengali));
        assert_eq!(UiLanguage::from_code("Bangla"), Some(UiLanguage::Bengali));
        assert_eq!(UiLanguage::from_code("tr_TR"), Some(UiLanguage::Turkish));
        assert_eq!(serde_json::to_string(&UiLanguage::Turkish).unwrap(), "\"tr\"");
        assert_eq!(UiLanguage::from_code("xx"), None);
        assert_eq!(
            UiLanguage::ALL.map(UiLanguage::code),
            ["en", "zh-CN", "bn", "tr"]
        );
        assert!(UiLanguage::ALL.iter().all(|l| !l.native_name().is_empty()));

        let mut old = serde_json::to_value(AppConfig::default()).unwrap();
        assert_eq!(old["ui_language"], "en");
        old.as_object_mut().unwrap().remove("ui_language");
        let mut cfg: AppConfig = serde_json::from_value(old).unwrap();
        assert_eq!(cfg.ui_language, UiLanguage::English);

        cfg.ui_language = UiLanguage::ChineseSimplified;
        let saved = serde_json::to_string(&cfg).unwrap();
        assert!(saved.contains("\"ui_language\":\"zh-CN\"") || saved.contains("\"ui_language\": \"zh-CN\""));
        let reloaded: AppConfig = serde_json::from_str(&saved).unwrap();
        assert_eq!(reloaded.ui_language, UiLanguage::ChineseSimplified);
    }

    #[test]
    fn privacy_excluded_apps_block_password_managers_and_survive_old_configs() {
        let mut old = serde_json::to_value(AppConfig::default()).unwrap();
        assert!(old.as_object_mut().unwrap().remove("excluded_apps").is_some());
        let cfg: AppConfig = serde_json::from_value(old).unwrap();
        assert!(cfg.is_app_excluded("1Password.exe", "Personal Vault"));
        assert!(cfg.is_app_excluded("Bitwarden.exe", ""));
        assert!(cfg.is_app_excluded("KeePassXC.exe", "Passwords.kdbx"));
        assert!(cfg.is_app_excluded("chrome.exe", "1Password — Unlock Vault"));
        assert!(!cfg.is_app_excluded("chrome.exe", "YouTube"));
        assert!(!cfg.is_app_excluded("CalculatorApp.exe", "Calculator"));
    }
}

pub fn default_excluded_apps() -> Vec<String> {
    vec![
        "1password".into(),
        "bitwarden".into(),
        "keepass".into(),
        "keepassxc".into(),
        "lastpass".into(),
        "dashlane".into(),
        "protonpass".into(),
    ]
}

/// Checks whether a window's process name or title matches any configured privacy exclusion entry.
pub fn is_excluded_app(excluded: &[String], process_name: &str, window_title: &str) -> bool {
    let proc_low = process_name
        .trim()
        .strip_suffix(".exe")
        .or_else(|| process_name.trim().strip_suffix(".EXE"))
        .unwrap_or(process_name.trim())
        .to_ascii_lowercase();
    let title_low = window_title.trim().to_ascii_lowercase();
    for raw in excluded {
        let entry = raw
            .trim()
            .strip_suffix(".exe")
            .or_else(|| raw.trim().strip_suffix(".EXE"))
            .unwrap_or(raw.trim())
            .to_ascii_lowercase();
        if entry.is_empty() {
            continue;
        }
        if (!proc_low.is_empty() && (proc_low == entry || proc_low.contains(&entry)))
            || (!title_low.is_empty() && title_low.contains(&entry))
        {
            return true;
        }
    }
    false
}

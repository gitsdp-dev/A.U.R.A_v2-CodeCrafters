//! One module per language whose spoken commands the local matchers understand.
//!
//! Each module maps that language's phrases onto the English commands the matchers in the voice
//! loop, the agent and the confirmation card already know. Everything that is not a complete
//! known phrase is left alone: the model always receives the user's own words.
//!
//! | Module | Script | Entry points |
//! |---|---|---|
//! | [`arabic`] | Arabic | `command`, `lead`, `interpret`, `normalize`, fillers, `answer` |
//! | [`bengali`] | Bengali | `command`, `lead`, `interpret`, `normalize`, fillers, `answer` |
//! | [`chinese`] | CJK | `command`, `lead`, `interpret`, `normalize`, labels, `answer` |
//! | [`french`] | Latin | `command`, `lead`, `interpret`, `fold`, `answer`, labels |
//! | [`hebrew`] | Hebrew | `command`, `lead`, `interpret`, `normalize`, fillers, `is_negated`, `hey_dive`, `answer` |
//! | [`indonesian`] | Latin | `command`, `answer` |
//! | [`romanian`] | Latin | `command`, `lead`, `interpret`, `fold`, `spelled`, `answer` |
//! | [`russian`] | Cyrillic | `command`, `lead`, `interpret`, fillers |
//! | [`turkish`] | Latin | `command` |
//!
//! Adding a language: drop `<language>.rs` in this folder with `command` (and `lead`/`interpret`
//! if the language has sentence openings), add it to the [`crate::to_english`] chain and to the
//! per-language lists in `buadive-voice`, `buadive-agent` and `buadive-app` that call the others.

pub mod arabic;
pub mod bengali;
pub mod chinese;
pub mod french;
pub mod hebrew;
pub mod indonesian;
pub mod romanian;
pub mod russian;
pub mod turkish;

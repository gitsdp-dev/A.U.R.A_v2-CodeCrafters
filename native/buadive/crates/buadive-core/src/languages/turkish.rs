//! Turkish command phrases, mapped onto the English ones the local matchers already know.
//!
//! Turkish shares the Latin alphabet with English, so only a complete known phrase matches and
//! arbitrary dictation reaches the model unchanged.

fn fold(text: &str) -> String {
    text.trim()
        .trim_end_matches(['.', '!', '?'])
        .replace('\u{130}', "i")
        .to_lowercase()
}

/// Match complete Turkish commands only, preserving arbitrary dictation.
pub fn command(text: &str) -> Option<String> {
    let folded = fold(text);
    Some(match folded.as_str() {
        "dur" | "durdur" | "iptal et" => "stop",
        "devam et" => "resume",
        "a\u{15f}a\u{11f}\u{131} kayd\u{131}r" => "scroll down",
        "yukar\u{131} kayd\u{131}r" => "scroll up",
        "geri git" => "go back",
        "yeni sekme a\u{e7}" => "open a new tab",
        "hesap makinesini a\u{e7}" => "open calculator",
        _ => return None,
    }.into())
}

/// A spoken yes or no on the confirmation card. A refusal anywhere wins. An approval must be the
/// whole phrase and not a question, so "tamam ama silme" or "olur mu?" approves nothing.
pub fn answer(raw: &str) -> Option<bool> {
    let folded = fold(raw);
    let words: Vec<&str> = folded.split(|c: char| !c.is_alphanumeric()).filter(|w| !w.is_empty()).collect();
    const REFUSALS: [&str; 11] = [
        "hay\u{131}r", "hayir", "iptal", "vazge\u{e7}", "yapma", "g\u{f6}nderme", "silme", "reddet", "durdur", "dur", "olmaz",
    ];
    if words.iter().any(|w| REFUSALS.contains(w)) {
        return Some(false);
    }
    let approved = matches!(
        words.join(" ").as_str(),
        "evet" | "tamam" | "olur" | "onayla" | "onayl\u{131}yorum" | "izin ver" | "devam et"
            | "evet onayla" | "evet izin ver" | "evet devam et" | "tamam devam et"
    );
    (approved && !raw.contains('?')).then_some(true)
}

/// The command. Turkish has no partial openings yet.
pub fn interpret(raw: &str) -> Option<String> {
    command(raw)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::to_english;

    #[test]
    fn turkish_commands_preserve_dictated_phrases() {
        assert_eq!(to_english("Durdur!").as_deref(), Some("stop"));
        assert_eq!(to_english("Yeni sekme a\u{e7}.").as_deref(), Some("open a new tab"));
        assert!(command("dur yaz").is_none());
    }

    #[test]
    fn only_a_clear_turkish_yes_approves() {
        for text in ["Hayır.", "HAYIR", "İptal", "Tamam ama silme", "Evet, hayır"] {
            assert_eq!(answer(text), Some(false), "{text}");
        }
        for text in ["Evet", "Evet, devam et.", "Tamam", "İzin ver", "Onaylıyorum"] {
            assert_eq!(answer(text), Some(true), "{text}");
        }
        for text in ["", "Olur mu?", "Tamam?", "Evet ama sonra", "Yes"] {
            assert_eq!(answer(text), None, "{text}");
        }
        // The confirm card asks the other languages first, so none of them may claim these.
        for text in ["Evet", "Tamam", "Hayır", "İptal", "Devam et", "İzin ver"] {
            assert_eq!(crate::indonesian::answer(text), None, "{text}");
            assert_eq!(crate::romanian::answer(text), None, "{text}");
            assert_eq!(crate::french::answer(text), None, "{text}");
        }
    }
}

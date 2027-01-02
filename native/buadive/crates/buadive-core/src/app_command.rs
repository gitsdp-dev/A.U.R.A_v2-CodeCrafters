//! Spoken or typed commands that control BUA Dive itself, in English, Indonesian, Romanian,
//! French, Hebrew, Russian and Chinese.
//!
//! Only an utterance made up entirely of known commands and polite filler matches, so "stop
//! listening to music" and "hide the notch and open YouTube" still go to the model.
use std::sync::LazyLock;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AppCommand {
    StopListening,
    HideOutput,
    StopSpeaking,
    HideNotch,
    ShowNotch,
    OpenWindow,
}
use AppCommand::*;

impl AppCommand {
    /// Name used by the model's `app_control` tool.
    pub fn from_id(id: &str) -> Option<Self> {
        match id {
            "stop_listening" => Some(StopListening),
            "hide_notch" => Some(HideNotch),
            "show_notch" => Some(ShowNotch),
            "open_window" => Some(OpenWindow),
            _ => None,
        }
    }
}

static PHRASES: LazyLock<Vec<(String, AppCommand)>> = LazyLock::new(|| {
    let mut out = Vec::new();
    let mut add = |command, verbs: &[&str], objects: &[&str], after: &str| {
        for verb in verbs {
            for object in objects {
                out.push((format!("{verb} {object}{after}"), command));
            }
        }
    };

    // "my mic" is left out because it usually means the one in a call.
    let mic = ["mic", "the mic", "your mic", "microphone", "the microphone", "your microphone"];
    let hush = ["stop", "quit", "pause", "no more", "dont", "do not"];
    add(StopListening, &hush[..4], &["listening", "listening to me"], "");
    add(StopListening, &hush[4..], &["listen", "listen to me"], "");
    add(StopListening, &["mute", "turn off", "switch off", "disable"], &mic, "");
    add(StopListening, &["turn", "switch"], &mic, " off");
    add(StopListening, &["mute"], &["yourself"], "");
    add(StopListening, &["turn off", "stop", "exit"], &["voice mode"], "");
    add(StopListening,
        &["berhenti", "stop", "jangan"],
        &["mendengarkan", "mendengar", "dengarkan", "dengerin", "dengar",
          "mendengarkan saya", "mendengarkan aku", "dengarkan saya", "dengarkan aku", "dengerin aku"], "");
    add(StopListening, &["matikan", "matiin", "nonaktifkan"],
        &["mic", "mik", "mikrofon", "microphone", "micnya", "miknya", "mikrofonnya", "mic nya", "mode suara"], "");

    // Spellings the speech models really produce for "notch".
    let notch: Vec<String> = ["notch", "noch", "nutch", "knotch"].iter()
        .flat_map(|n| ["", "the ", "your ", "this ", "that "].map(|the| format!("{the}{n}"))).collect();
    let notch: Vec<&str> = notch.iter().map(String::as_str).collect();
    add(HideNotch, &["hide", "close", "dismiss", "remove", "get rid of", "put away", "turn off"], &notch, "");
    add(HideNotch, &["put", "take"], &notch, " away");
    add(HideNotch, &["turn"], &notch, " off");
    add(HideNotch, &["hide"], &["yourself"], "");
    add(ShowNotch, &["show", "show me", "unhide", "bring back", "restore", "display", "open", "turn on"], &notch, "");
    add(ShowNotch, &["bring"], &notch, " back");
    add(ShowNotch, &["turn"], &notch, " on");

    // Qwen3-ASR writes "note" or "not" for an Indonesian "notch". "Tutup note" and "buka note"
    // are real requests, so those verbs need the exact word.
    let suffixed = |names: &[&str]| -> Vec<String> {
        names.iter().flat_map(|n| ["", "nya", " nya", " ini", " itu"].map(|s| format!("{n}{s}"))).collect()
    };
    let exact = suffixed(&["notch", "noch", "noc"]);
    let heard = suffixed(&["notch", "noch", "noc", "note", "not"]);
    let exact: Vec<&str> = exact.iter().map(String::as_str).collect();
    let heard: Vec<&str> = heard.iter().map(String::as_str).collect();
    add(HideNotch, &["sembunyikan", "sembunyiin", "umpetin", "hilangkan", "hilangin"], &heard, "");
    add(HideNotch, &["tutup", "matikan", "matiin"], &exact, "");
    add(ShowNotch, &["tampilkan", "tampilin", "munculkan", "munculin", "perlihatkan"], &heard, "");
    add(ShowNotch, &["buka"], &exact, "");

    add(OpenWindow, &["open", "show", "show me"],
        &["bua dive", "buadive", "your window", "your settings", "the app window", "bua dive settings"], "");
    add(OpenWindow, &["buka", "tampilkan"],
        &["bua dive", "buadive", "aplikasi bua dive", "jendela bua dive", "jendela aplikasi", "pengaturan bua dive"], "");

    // Romanian, without diacritics. "notch-ul" arrives here as "notch ul".
    let notch_ro: Vec<String> = ["notch", "noch", "nutch"].iter()
        .flat_map(|n| ["", "ul", " ul", " ul asta"].map(|s| format!("{n}{s}"))).collect();
    let notch_ro: Vec<&str> = notch_ro.iter().map(String::as_str).collect();
    add(StopListening, &["nu mai", "nu ma mai"], &["asculta"], "");
    add(StopListening, &["opreste", "opreste te din"], &["ascultarea", "ascultat"], "");
    add(StopListening, &["opreste", "inchide", "dezactiveaza"], &["microfonul", "microfon", "modul vocal"], "");
    add(HideNotch, &["ascunde", "inchide"], &notch_ro, "");
    add(ShowNotch, &["arata", "arata mi", "afiseaza"], &notch_ro, "");
    add(OpenWindow, &["deschide", "arata"],
        &["bua dive", "buadive", "aplicatia bua dive", "fereastra bua dive", "setarile bua dive"], "");
    // French, without accents or apostrophes: "arrête d'écouter" arrives here as "arrete decouter".
    // "Coupe le micro" often means the one in a call, so that verb needs "ton".
    let notch_fr: Vec<String> = ["notch", "noch", "encoche"].iter()
        .flat_map(|n| ["", "le ", "la ", "l", "ton ", "cette "].map(|the| format!("{the}{n}"))).collect();
    let notch_fr: Vec<&str> = notch_fr.iter().map(String::as_str).collect();
    add(StopListening, &["arrete", "arreter", "arretes", "arretez"], &["decouter", "de mecouter", "lecoute"], "");
    add(StopListening, &["necoute", "ne mecoute"], &["plus", "pas"], "");
    add(StopListening, &["coupe", "couper", "coupes", "desactive", "desactiver", "eteins", "eteindre", "ferme"],
        &["ton micro", "ton microphone"], "");
    add(StopListening, &["desactive", "desactiver", "eteins", "eteindre"], &["le micro", "le microphone", "le mode vocal"], "");
    add(HideNotch, &["cache", "cacher", "masque", "masquer", "enleve", "enlever", "ferme", "fermer"], &notch_fr, "");
    add(ShowNotch, &["montre", "montrer", "affiche", "afficher", "remets", "remettre"], &notch_fr, "");
    add(OpenWindow, &["ouvre", "ouvrir", "montre", "affiche", "afficher"],
        &["bua dive", "buadive", "ta fenetre", "tes parametres", "tes reglages", "la fenetre de bua dive"], "");
    add(HideOutput, &["hide", "dismiss", "close"], &[
        "output", "the output", "the notch output", "notch output", "the reply", "reply", "the answer",
    ], "");
    for phrase in ["done reading", "im done reading", "finished reading"] {
        out.push((phrase.into(), HideOutput));
    }
    for phrase in ["shush", "quiet", "be quiet", "stop speaking", "stop reading aloud"] {
        out.push((phrase.into(), StopSpeaking));
    }
    // Hebrew, for men and women. "תכבה את המיקרופון" often means the one in a call, so it needs "שלך".
    for (command, phrases) in [
        (StopListening, &["תפסיק להקשיב", "תפסיקי להקשיב", "להפסיק להקשיב", "אל תקשיב", "אל תקשיבי",
            "תכבה את המיקרופון שלך", "תכבי את המיקרופון שלך"][..]),
        (HideOutput, &["תסתיר את התשובה", "תסתירי את התשובה", "הסתר את התשובה", "סיימתי לקרוא"]),
        (StopSpeaking, &["שקט", "ששש", "שש", "בשקט", "תהיה בשקט", "תהיי בשקט", "שתוק", "שתקי", "תשתוק", "תשתקי",
            "תפסיק לדבר", "תפסיקי לדבר", "תפסיק להקריא", "תפסיקי להקריא"]),
        (OpenWindow, &["תפתח את ההגדרות שלך", "תפתחי את ההגדרות שלך", "תפתח את bua dive", "תפתחי את bua dive"]),
    ] {
        out.extend(phrases.iter().map(|phrase| (phrase.to_string(), command)));
    }
    out
});

const LEADING: &[&str] = &[
    "hey", "ok", "okay", "oh", "alright", "so", "now", "please", "just", "also", "and", "then",
    "can you", "could you", "would you", "will you", "you can", "you could", "go ahead and",
    "i want you to", "i need you to", "id like you to", "i would like you to", "i want the app to",
    "ask the app to", "tell the app to", "have the app", "make the app", "buadive", "bua dive",
    "oke", "eh", "tolong", "ayo", "coba", "dan", "lalu", "terus", "kemudian", "sekalian", "sekarang",
    "bisa", "bisakah", "kamu", "bisa kamu", "bisakah kamu", "kamu bisa", "saya mau kamu", "aku mau kamu",
    "minta aplikasinya", "suruh aplikasinya", "minta aplikasi", "suruh aplikasi",
    "te rog", "va rog", "poti sa", "hai", "si", "apoi", "acum",
    "tu peux", "peux tu", "est ce que tu peux", "sil te plait", "stp", "svp", "et", "puis", "ensuite", "maintenant", "bon", "alors",
    "faut", "il faut", "essaie de",
    "בבקשה", "אתה יכול", "את יכולה", "אוקי", "עכשיו",
];
const TRAILING: &[&str] = &[
    "please", "now", "right now", "for now", "for me", "for a while", "for a bit", "anymore",
    "any more", "again", "too", "as well", "thanks", "thank you", "ok", "okay", "oke",
    "dong", "deh", "ya", "dulu", "sekarang", "lagi", "sebentar", "saja", "aja", "juga", "tolong",
    "makasih", "terima kasih",
    "te rog", "va rog", "acum", "un pic", "putin", "din nou", "mersi", "multumesc",
    "sil te plait", "sil vous plait", "stp", "svp", "maintenant", "un peu", "pour linstant", "encore", "merci",
    "בבקשה", "עכשיו", "רגע", "תודה",
];

struct Scan {
    commands: Vec<AppCommand>,
    /// Whatever is left once the known words are used up.
    rest: String,
    /// Ends in "and" or similar, so more is probably coming.
    dangling: bool,
}

/// Longest entry that `text` starts with, up to a word boundary.
fn longest<'a>(text: &str, entries: impl Iterator<Item = &'a str>) -> Option<usize> {
    entries
        .filter(|e| text.strip_prefix(*e).is_some_and(|rest| rest.is_empty() || rest.starts_with(' ')))
        .map(str::len)
        .max()
}

fn scan(raw: &str) -> Scan {
    let text = crate::french::fold(&crate::romanian::fold(&crate::hebrew::plain(raw))).replace(['\'', '’'], "");
    let words: Vec<&str> = text.split(|c: char| !c.is_alphanumeric()).filter(|w| !w.is_empty()).collect();
    let mut rest = words.join(" ");
    let mut commands = Vec::new();
    let mut after_command = false;
    let mut dangling = false;
    loop {
        // On its own this can be a real note. After another app command it is a misheard notch.
        if after_command && longest(&rest, ["hide the note"].into_iter()).is_some() {
            rest = rest.replacen("note", "notch", 1);
        }
        let phrase = longest(&rest, PHRASES.iter().map(|(p, _)| p.as_str()));
        let used = if let Some(len) = phrase {
            commands.extend(PHRASES.iter().find(|(p, _)| p == &rest[..len]).map(|(_, c)| *c));
            dangling = false;
            len
        } else {
            let trailing = if after_command { TRAILING } else { &[] };
            match longest(&rest, trailing.iter().chain(LEADING).copied()) {
                Some(len) => {
                    dangling = !trailing.contains(&&rest[..len]);
                    len
                }
                None => return Scan { commands, rest, dangling },
            }
        };
        after_command |= phrase.is_some();
        rest = rest[used..].trim_start().to_string();
    }
}

/// The app commands in a complete utterance, in order, or `None` if it asks for anything else.
pub fn parse(raw: &str) -> Option<Vec<AppCommand>> {
    if let Some(cmds) = crate::chinese::app_commands(raw) {
        return Some(cmds);
    }
    if let Some(cmds) = crate::russian::app_commands(raw) {
        return Some(cmds);
    }
    let scan = scan(raw);
    (scan.rest.is_empty() && !scan.dangling && !scan.commands.is_empty()).then_some(scan.commands)
}

/// Whether unfinished speech could still turn out to be only app commands. Until that is settled
/// it must not start a task, and "stop listening" must not act before "... to music" is heard.
pub fn may_become(raw: &str) -> bool {
    if crate::chinese::may_become_app_command(raw) || crate::russian::may_become_app_command(raw) {
        return true;
    }
    let scan = scan(raw);
    if scan.rest.is_empty() {
        return raw.chars().any(char::is_alphanumeric);
    }
    let trailing = if scan.commands.is_empty() { &[] } else { TRAILING };
    PHRASES.iter().map(|(p, _)| p.as_str())
        .chain(LEADING.iter().chain(trailing).copied())
        .any(|entry| entry.starts_with(&scan.rest))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn natural_variations_map_to_app_commands() {
        for (text, want) in [
            ("Hide the output, please.", vec![HideOutput]),
            ("Done reading.", vec![HideOutput]),
            ("Quiet!", vec![StopSpeaking]),
            ("Shush and hide the reply.", vec![StopSpeaking, HideOutput]),
            ("Stop listening.", vec![StopListening]),
            ("You can stop listening now.", vec![StopListening]),
            ("Don't listen any more.", vec![StopListening]),
            ("Turn the mic off, please", vec![StopListening]),
            ("Mute yourself", vec![StopListening]),
            ("Hide the notch.", vec![HideNotch]),
            ("Can you please hide the notch for now?", vec![HideNotch]),
            ("Please get rid of the notch.", vec![HideNotch]),
            ("Unhide the nutch.", vec![ShowNotch]),
            ("Bring the notch back", vec![ShowNotch]),
            ("Show the notch again.", vec![ShowNotch]),
            ("Open BUA Dive.", vec![OpenWindow]),
            ("Could you ask the app to stop listening and hide the notch?", vec![StopListening, HideNotch]),
            ("Stop listening and hide the note.", vec![StopListening, HideNotch]),
            ("Hide the notch, then stop listening", vec![HideNotch, StopListening]),
            ("Berhenti mendengarkan.", vec![StopListening]),
            ("Bisa tolong berhenti mendengarkan sekarang.", vec![StopListening]),
            ("Jangan dengarkan lagi.", vec![StopListening]),
            ("Matiin mic dulu ya", vec![StopListening]),
            ("Tolong sembunyikan notchnya ya", vec![HideNotch]),
            ("tolong sembunyikan note dulu", vec![HideNotch]),
            ("Berhenti dengerin dan sembunyikan note", vec![StopListening, HideNotch]),
            ("Munculkan notnya lagi.", vec![ShowNotch]),
            ("Buka jendela aplikasi.", vec![OpenWindow]),
            ("Nu mai asculta.", vec![StopListening]),
            ("Te rog oprește microfonul", vec![StopListening]),
            ("Ascunde notch-ul, te rog.", vec![HideNotch]),
            ("Nu mai asculta și ascunde notch-ul", vec![StopListening, HideNotch]),
            ("Arată notch-ul din nou", vec![ShowNotch]),
            ("Deschide BUA Dive", vec![OpenWindow]),
            ("תפסיקי להקשיב בבקשה.", vec![StopListening]),
            ("שֶׁקֶט!", vec![StopSpeaking]),
            ("תסתיר את התשובה", vec![HideOutput]),
            ("Arrête d'écouter.", vec![StopListening]),
            ("Arrête de m’écouter, s'il te plaît", vec![StopListening]),
            ("N'écoute plus", vec![StopListening]),
            ("Tu peux couper ton micro ?", vec![StopListening]),
            ("Cache le notch", vec![HideNotch]),
            ("Affiche l'encoche", vec![ShowNotch]),
            ("Ouvre tes paramètres", vec![OpenWindow]),
            ("停止监听。", vec![StopListening]),
            ("请隐藏灵动岛", vec![HideNotch]),
            ("停止监听并隐藏灵动岛", vec![StopListening, HideNotch]),
            ("显示灵动岛", vec![ShowNotch]),
            ("Перестань слушать.", vec![StopListening]),
            ("Пожалуйста, выключи микрофон.", vec![StopListening]),
            ("Можешь скрыть вырез?", vec![HideNotch]),
            ("Покажи островок", vec![ShowNotch]),
            ("Открой BUA Dive.", vec![OpenWindow]),
            ("Открой буа дайв", vec![OpenWindow]),
            ("Открой главное окно", vec![OpenWindow]),
            ("Скрой ответ.", vec![HideOutput]),
            ("Перестань говорить", vec![StopSpeaking]),
            ("Тихо!", vec![StopSpeaking]),
            ("Перестань слушать и скрой вырез", vec![StopListening, HideNotch]),
            ("Перестань слушать, а потом скрой вырез.", vec![StopListening, HideNotch]),
            ("Скрой вырез, потом перестань слушать", vec![HideNotch, StopListening]),
        ] {
            assert_eq!(parse(text), Some(want), "{text}");
            assert!(may_become(text), "{text}");
        }
    }

    #[test]
    fn requests_about_anything_else_are_left_to_the_model() {
        for text in [
            "",
            "Okay",
            "Can you",
            "Stop",
            "Berhenti",
            "Stop listening to music",
            "Berhenti mendengarkan musik",
            "Don't stop listening",
            "Jangan berhenti mendengarkan",
            "Don't hide the notch",
            "How do I hide the notch",
            "Mute my mic",
            "Mute the video",
            "Hide the note",
            "Stop listening and hide the notes",
            "Hide the taskbar",
            "Tutup note",
            "Nu mai asculta muzica",
            "Oprește",
            "Ascunde bara de activități",
            "Ascunde notch-ul și deschide YouTube",
            "Arrête d'écouter la musique",
            "תפסיק להקשיב למוזיקה",
            "תכבה את המיקרופון",
            "Coupe le micro",
            "Écoute",
            "Cache la barre des tâches",
            "Cache le notch et ouvre YouTube",
            "Ouvre les paramètres",
            "Open settings",
            "Hide the notch and open YouTube",
            "Stop listening and",
            "Не скрывай вырез",
            "Не выключай микрофон",
            "Перестань слушать музыку",
            "Скрой вырез и открой YouTube",
            "Скрой панель задач",
            "Открой калькулятор",
            "Перестань слушать и",
        ] {
            assert_eq!(parse(text), None, "{text}");
        }
    }

    #[test]
    fn unfinished_app_commands_are_recognised_without_holding_back_other_requests() {
        for text in ["Hide", "Hide the no", "Could you ask the app", "Stop listening and hide the", "Hide the notch for", "Berhenti dengerin dan",
            "Скрой выр", "Перестань слушать и", "Можешь выкл", "Открой буа"] {
            assert!(may_become(text), "{text}");
        }
        for text in ["", "Open YouTube", "Open calculator", "Close the tab", "Scroll down", "Show me the weather",
            "Stop listening to music", "Hide the notch and open YouTube", "Buka YouTube", "Can you find",
            "Deschide YouTube", "Oprește muzica", "Arată-mi vremea",
            "Открой калькулятор", "Не скрывай вырез", "Не выключай микрофон", "Перестань слушать музыку", "Скрой вырез и открой YouTube"] {
            assert!(!may_become(text), "{text}");
        }
    }

    #[test]
    fn tool_names_are_known() {
        assert_eq!(AppCommand::from_id("hide_notch"), Some(HideNotch));
        assert_eq!(AppCommand::from_id("start_listening"), None, "the model must not turn the mic on");
    }
}

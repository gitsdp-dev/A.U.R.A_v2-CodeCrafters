//! Romanian command phrases, mapped onto the English ones the local matchers already know.
//!
//! Romanian shares the Latin alphabet with English, so there is no script check like the one in
//! `russian`. A command must match a known phrase completely, and the short openings that are also
//! words in other languages ("nu" is "now" in Danish) need another Romanian word next to them.
//! Phrases are stored without diacritics because speech models and people often leave them out.
//! Only matchers use the result. The model always receives the user's own words.

/// Phrases that mean the same thing as a whole utterance.
/// A bare "anulează" is not a hard cancel: it is also how "anulează comanda" (cancel the order) starts.
const PHRASES: &[(&str, &[&str])] = &[
    ("stop", &[
        "opreste", "opreste te", "opriti", "opriti va", "opreste asta", "opreste acum", "stop acum", "ajunge",
        "inceteaza", "nu mai desena", "nu mai scrie", "nu mai da click",
    ]),
    ("cancel", &["anulare"]),
    ("stop everything", &["opreste tot", "opreste totul", "anuleaza tot", "anuleaza totul"]),
    ("wait", &[
        "stai", "stai asa", "stai putin", "stai un pic", "asteapta", "asteapta putin", "asteapta un pic",
        "stoi", "stoj", "staic", "staig", "stoig", "o secunda", "un moment", "o clipa", "stai o secunda", "asteapta o secunda", "asteapta un moment",
    ]),
    ("scratch that", &[
        "anuleaza", "anulaza", "anuleaza asta", "renunta", "renunta la asta", "las o balta", "lasa o balta", "lasa asta",
        "uita de asta", "uita asta",
    ]),
    ("never mind", &["lasa", "nu conteaza", "nu mai conteaza", "nu mai trebuie", "nu mai e nevoie", "nu i nimic"]),
    ("cancel previous task", &[
        "anuleaza sarcina anterioara", "anuleaza sarcina precedenta", "uita de sarcina anterioara",
    ]),
    ("cancel first task", &["anuleaza prima sarcina", "uita de prima sarcina"]),
    ("continue", &["continua", "mai departe", "mergi mai departe"]),
    ("yes", &["da"]),
    ("no", &["nu", "non"]),
    ("okay", &["bine", "in regula", "e bine"]),
    ("go back", &["inapoi", "mergi inapoi", "du te inapoi", "da inapoi", "pagina anterioara", "pagina precedenta"]),
    ("go forward", &["inainte", "mergi inainte", "du te inainte"]),
    ("refresh page", &[
        "reincarca", "reincarca pagina", "actualizeaza pagina", "reimprospateaza pagina", "da refresh", "da un refresh",
    ]),
    ("close tab", &["inchide tabul", "inchide tab", "inchide fila", "inchide tabul asta", "inchide acest tab"]),
    ("new tab", &["tab nou", "fila noua", "deschide un tab nou", "deschide un tabnou", "deschide tab nou", "deschide o fila noua"]),
    ("next tab", &["tabul urmator", "urmatorul tab", "fila urmatoare", "mergi la tabul urmator"]),
    ("previous tab", &["tabul anterior", "tabul precedent", "fila anterioara", "mergi la tabul anterior"]),
    ("reopen closed tab", &["redeschide tabul", "redeschide fila", "redeschide tabul inchis", "redeschide ultimul tab"]),
    ("undo", &["anuleaza ultima actiune", "anuleaza actiunea", "anuleaza modificarea", "da undo"]),
    ("redo", &["refa", "refa actiunea", "da redo"]),
    ("copy", &["copiaza", "copiaza asta"]),
    ("paste", &["lipeste", "lipeste aici", "lipeste asta"]),
    ("cut", &["decupeaza", "decupeaza asta", "taie asta"]),
    ("select all", &["selecteaza tot", "selecteaza totul"]),
    ("save", &["salveaza", "salveaza asta", "salveaza fisierul", "salveaza documentul"]),
    ("zoom in", &["mareste zoomul", "da zoom in", "apropie imaginea"]),
    ("zoom out", &["micsoreaza zoomul", "da zoom out", "departeaza imaginea"]),
    ("reset zoom", &["reseteaza zoomul", "zoom normal"]),
    ("find on page", &["cauta in pagina", "cauta pe pagina"]),
    ("press enter", &["apasa enter", "da enter"]),
    ("press escape", &["apasa escape", "apasa esc"]),
    ("volume up", &["mai tare", "da mai tare", "mareste volumul", "creste volumul", "da volumul mai tare"]),
    // A bare "mai încet" also means "slower".
    ("volume down", &["da mai incet", "micsoreaza volumul", "scade volumul", "redu volumul", "da volumul mai incet"]),
    ("next track", &["melodia urmatoare", "urmatoarea melodie", "piesa urmatoare", "urmatoarea piesa"]),
    ("previous track", &["melodia anterioara", "melodia precedenta", "piesa anterioara", "piesa precedenta"]),
    ("minimize window", &["minimizeaza fereastra", "minimizeaza"]),
    ("maximize window", &["maximizeaza fereastra", "maximizeaza", "fereastra pe tot ecranul"]),
    ("page down", &["o pagina in jos", "o pagina mai jos"]),
    ("page up", &["o pagina in sus", "o pagina mai sus"]),
    // "my jos", "maisus", "anulaza", "stoj" and "merge la" are how Parakeet Ultra writes these short commands.
    ("scroll down", &["mai jos", "mai in jos", "coboara", "my jos", "maijos"]),
    ("scroll up", &["mai sus", "mai in sus", "urca", "my sus", "maisus"]),
];

const SCROLL_VERBS: &[&str] = &[
    "deruleaza", "deruleaza pagina", "derulati", "gliseaza", "scroleaza", "scrolleaza", "scroll", "da scroll",
    "fa scroll", "da pagina", "muta pagina", "mergi", "merge", "merg", "du te", "coboara", "urca",
];

const SCROLL: &[(&str, &[&str])] = &[
    ("scroll down", &["in jos", "mai jos", "mai in jos", "inca in jos", "jos"]),
    ("scroll down a bit", &[
        "putin in jos", "un pic in jos", "in jos putin", "in jos un pic", "putin mai jos", "un pic mai jos",
        "mai jos putin", "mai jos un pic",
    ]),
    ("scroll up", &["in sus", "mai sus", "mai in sus", "inca in sus", "sus"]),
    ("scroll up a bit", &[
        "putin in sus", "un pic in sus", "in sus putin", "in sus un pic", "putin mai sus", "un pic mai sus",
        "mai sus putin", "mai sus un pic",
    ]),
    ("scroll left", &["la stanga", "spre stanga", "in stanga"]),
    ("scroll right", &["la dreapta", "spre dreapta", "in dreapta"]),
    ("scroll to the top", &["la inceput", "la inceputul paginii", "la inceputul paginei", "pana sus", "sus de tot", "pana la inceput"]),
    ("scroll to the bottom", &[
        "la sfarsit", "la final", "la sfarsitul paginii", "la sfarsitul paginei", "la finalul paginii", "pana jos", "jos de tot",
        "pana la capat", "pana la sfarsit", "pana la final",
    ]),
];

const OPEN_VERBS: &[&str] = &[
    "deschide", "deschideti", "deschizi", "deschid", "opan", "porneste", "pornesti", "lanseaza", "acceseaza", "intra pe",
    "intra in", "intra la", "mergi pe", "mergi la", "mergi in", "du te pe", "du te la", "du te in",
];

const RETURN_VERBS: &[&str] = &[
    "intoarce te la", "intoarce te in", "intoarce te pe", "revino la", "revino in", "revino pe", "comuta la",
    "treci la", "treci pe", "treci in",
];

/// "deschide documentul" and "deschide videoclipul cu pisici" are requests for the model, so every
/// name must be listed. The definite article ("YouTube-ul", "calculatorul") is removed before the lookup.
const TARGETS: &[(&str, &[&str])] = &[
    ("calculator", &["calculator", "aplicatia calculator"]),
    ("notepad", &["notepad", "blocnotes", "bloc notes"]),
    ("explorer", &["explorer", "file explorer", "exploratorul de fisiere"]),
    ("settings", &["setari", "setarile", "setarile windows", "setari windows"]),
    ("terminal", &["terminal"]),
    ("paint", &["paint"]),
    ("blender", &["blender"]),
    ("spotify", &["spotify"]),
    ("discord", &["discord"]),
    ("browser", &["browser"]),
    ("chrome", &["chrome", "google chrome"]),
    ("firefox", &["firefox"]),
    ("edge", &["edge", "microsoft edge"]),
    ("word", &["word", "microsoft word"]),
    ("excel", &["excel", "microsoft excel"]),
    ("powerpoint", &["powerpoint", "power point", "microsoft powerpoint"]),
    ("outlook", &["outlook"]),
    ("telegram", &["telegram"]),
    ("steam", &["steam"]),
    ("vlc", &["vlc"]),
    ("visual studio code", &["visual studio code", "vs code"]),
    ("downloads", &["downloads", "descarcari", "descarcarile", "folderul descarcari", "folderul downloads"]),
    ("documents", &["documente", "documentele", "documentele mele", "folderul documente"]),
    ("desktop", &["desktop"]),
    // "deschide muzica" usually goes on: "... de ieri". Require the word "folder" here.
    ("pictures", &["folderul imagini", "folderul poze"]),
    ("videos", &["folderul videoclipuri", "folderul video"]),
    ("music", &["folderul muzica"]),
    ("youtube", &["youtube", "you tube", "iutub"]),
    ("google", &["google"]),
    ("google docs", &["google docs", "documente google", "documentele google"]),
    ("google sheets", &["google sheets", "foi de calcul google", "foile de calcul google"]),
    ("google slides", &["google slides", "prezentari google", "prezentarile google"]),
    ("google drive", &["google drive"]),
    ("google calendar", &["google calendar", "calendarul google"]),
    ("google maps", &["google maps", "harti google", "hartile google"]),
    ("gmail", &["gmail"]),
    ("github", &["github"]),
    ("whatsapp", &["whatsapp", "whats app"]),
    ("wikipedia", &["wikipedia"]),
    ("facebook", &["facebook"]),
    ("instagram", &["instagram"]),
    ("netflix", &["netflix"]),
    ("chatgpt", &["chatgpt", "chat gpt"]),
];

/// Openings that decide how the rest of the sentence relates to the running task. Longer ones first.
/// Hyphens matter here: "fă-o roșie" is "make it red", but "fă o casă" is "make a house".
const LEADS: &[(&str, &str)] = &[
    ("in timp ce se incarca", "while that loads"),
    ("cat timp se incarca", "while that loads"),
    ("cat se incarca", "while that loads"),
    ("intre timp", "in the meantime"),
    ("si dupa aceea", "and then"),
    ("dupa aceea", "and then"),
    ("dupa asta", "and then"),
    ("si apoi", "and then"),
    ("iar apoi", "and then"),
    ("apoi", "then"),
    ("nu, stai", "no, wait"),
    ("nu stai", "no wait"),
    ("nu, asteapta", "no, wait"),
    ("stai", "wait"),
    ("asteapta", "wait"),
    ("de fapt", "actually"),
    ("las-o balta", "scratch that"),
    ("lasa asta", "scratch that"),
    ("uita de asta", "scratch that"),
    ("uita asta", "scratch that"),
    ("anuleaza asta", "scratch that"),
    ("renunta la asta", "scratch that"),
    // "uită-te la ecran" is "look at the screen", not "forget".
    ("uita-te", "look"),
    ("uita te", "look"),
    ("uita", "forget"),
    ("anuleaza", "cancel"),
    ("nu asta", "not that"),
    ("nu face asta", "don't do that"),
    ("nu mai", "don't"),
    // "Nu, roșu" corrects the task. "Nu închide fereastra" must never lose its negation.
    ("nu,", "no,"),
    ("nu", "don't"),
    ("voiam sa spun", "i meant"),
    ("vroiam sa spun", "i meant"),
    ("am vrut sa spun", "i meant"),
    ("vreau sa spun", "i mean"),
    ("ma refeream la", "i meant"),
    ("ma refer la", "i mean"),
    ("fa-o", "make it"),
    ("fa-l", "make it"),
    ("fa-le", "make it"),
    ("fa-i", "make it"),
    ("schimba", "change the"),
    ("modifica", "change the"),
    ("foloseste", "use"),
    ("in schimb", "instead"),
    ("in loc de asta", "instead"),
    ("acum", "now"),
    ("de asemenea", "also"),
    ("mai adauga", "also add"),
    ("mai deseneaza", "also draw"),
    ("mai pune", "also put"),
    ("si", "and"),
    ("iar", "and"),
    ("dar", "but"),
    ("cu", "with"),
];

/// Openings that are also words in other languages.
const SHARED_LEADS: &[&str] = &["nu", "nu,", "si", "cu", "dar", "iar", "modifica"];

/// Only words that are not English words or names. "ai", "la" and "o" would swallow "search AI",
/// "LA" and "press O".
const FILLERS: &[&str] = &[
    "pai", "deci", "hai", "haide", "gata", "bun", "uite", "auzi", "asculta", "ok", "okay", "te rog", "va rog",
    "salutare", "salut", "buna ziua", "buna", "poti sa", "poti", "ai putea sa", "ai putea", "as vrea sa", "vreau sa", "vrei sa", "mi", "imi",
];

const WEAK_WORDS: &[&str] = &[
    "pai", "deci", "hai", "haide", "uite", "auzi", "rog", "poti", "putea", "vrei", "vreau", "imi", "niste", "adica",
    "si", "sa",
];

const BARE_VERBS: &[&str] = &[
    "deschide", "deschideti", "deschizi", "porneste", "lanseaza", "inchide", "deseneaza", "creeaza", "construieste",
    "adauga", "apasa", "scrie", "tasteaza", "introdu", "cauta", "gaseste", "pune", "reda", "arata", "deruleaza",
    "trage", "trimite", "fa", "mergi", "intra", "selecteaza", "schimba", "sterge", "muta", "citeste", "ruleaza",
    "redenumeste", "descarca", "instaleaza", "acceseaza",
];

/// A pause after one of these comes before the object: "Desenează o... casă".
const DANGLING: &[&str] = &["un", "o", "niste", "pe", "la", "in", "cu", "despre", "pentru", "de"];

/// Common words that show a sentence is Romanian even without diacritics.
const MARKERS: &[&str] = &[
    "asta", "aceasta", "acest", "acesta", "sunt", "este", "vreau", "trebuie", "fereastra", "pagina", "fisierul",
    "rosu", "rosie", "albastru", "albastra", "verde", "galben", "galbena", "negru", "neagra", "alb", "alba",
    "mare", "mic", "mica", "doua", "trei", "primul", "prima", "ultimul", "ultima", "celalalt", "cealalta",
];

/// Lower case without Romanian diacritics, one character for one. Other accents stay, so words in
/// other languages keep their own spelling. The cedilla forms are common in older text.
pub fn fold(s: &str) -> String {
    s.chars().map(fold_char).collect()
}

fn fold_char(c: char) -> char {
    match c {
        'ă' | 'Ă' | 'â' | 'Â' => 'a',
        'î' | 'Î' => 'i',
        'ș' | 'Ș' | 'ş' | 'Ş' => 's',
        'ț' | 'Ț' | 'ţ' | 'Ţ' => 't',
        '‑' | '–' => '-',
        // Every upper case letter used in Romanian has a single lower case one.
        _ => c.to_lowercase().next().unwrap_or(c),
    }
}

/// Parakeet Ultra detects the language on its own and writes some one-word Romanian commands in
/// Cyrillic: "Стай." for "Stai." and "Да." for "Da." Returns the folded Latin spelling, or `None`
/// when there is no Cyrillic.
fn from_cyrillic(raw: &str) -> Option<String> {
    if !raw.contains(|c| matches!(c, '\u{0400}'..='\u{04FF}')) {
        return None;
    }
    let mut latin = String::with_capacity(raw.len());
    for c in raw.chars().map(fold_char) {
        latin.push_str(match c {
            // "э" is "ă" in Moldovan spelling.
            'а' | 'ъ' | 'э' => "a",
            'б' => "b",
            'в' => "v",
            'г' => "g",
            'д' => "d",
            'е' | 'ё' => "e",
            'ж' => "j",
            'з' => "z",
            'и' | 'й' | 'ы' => "i",
            'к' | 'ч' => "c",
            'л' => "l",
            'м' => "m",
            'н' => "n",
            'о' => "o",
            'п' => "p",
            'р' => "r",
            'с' | 'ш' => "s",
            'т' | 'ц' => "t",
            'у' => "u",
            'ф' => "f",
            'х' => "h",
            'щ' => "st",
            'ю' => "iu",
            'я' => "ea",
            'ь' => "",
            _ => {
                latin.push(c);
                continue;
            }
        });
    }
    Some(latin)
}

/// Text from a speech model, written with Romanian letters. Parakeet Ultra picks the alphabet by itself,
/// so "Stop" can come back as "Стоп" and "în jos" as "gandžius". Only for people who speak Romanian.
pub fn spelled(raw: &str) -> String {
    if raw.chars().all(|c| c.is_ascii() || "ăâîșțĂÂÎȘȚ„”–—’…".contains(c)) {
        return raw.into();
    }
    let raw = raw.replace("Ютуб", "YouTube").replace("ютуб", "YouTube");
    let letters: Vec<char> = raw.chars().collect();
    let mut out = String::with_capacity(raw.len());
    for (i, &c) in letters.iter().enumerate() {
        let small = c.to_lowercase().next().unwrap_or(c);
        let starts = i == 0 || !letters[i - 1].is_alphabetic();
        let soft = letters.get(i + 1).is_some_and(|n| "еёиіяюьЕИ".contains(*n));
        let latin = match small {
            'а' => "a", 'б' => "b", 'в' => "v", 'д' => "d", 'е' | 'ё' => "e", 'ж' => "j", 'з' => "z",
            'и' | 'й' | 'і' => "i", 'л' => "l", 'м' => "m", 'н' => "n", 'о' => "o", 'п' => "p", 'р' => "r",
            'с' => "s", 'т' => "t", 'у' | 'ў' => "u", 'ф' => "f", 'х' => "h", 'ц' => "ț", 'ш' => "ș", 'щ' => "șt",
            'г' if soft => "gh", 'г' => "g", 'к' if soft => "ch", 'к' => "c", 'ч' if soft => "c", 'ч' => "ci",
            'ъ' | 'э' => "ă", 'ы' if starts => "î", 'ы' => "â", 'ь' => "", 'ю' => "iu",
            'я' if starts => "ia", 'я' => "ea",
            'ş' | 'š' | 'ś' => "ș", 'ţ' => "ț", 'ž' | 'ż' => "j", 'ź' => "z", 'č' | 'ć' => "c", 'ł' | 'ľ' | 'ļ' => "l",
            'ė' | 'ę' | 'ē' | 'ě' | 'è' | 'é' | 'ê' | 'ë' => "e", 'ą' | 'ā' | 'á' | 'à' | 'ä' | 'å' | 'ã' => "a",
            'į' | 'ī' | 'í' | 'ì' | 'ï' => "i", 'ó' | 'ò' | 'ô' | 'õ' | 'ö' | 'ő' => "o",
            'ų' | 'ū' | 'ú' | 'ù' | 'ü' | 'ű' | 'ů' => "u", 'ñ' | 'ń' | 'ň' | 'ņ' => "n", 'ř' => "r", 'ý' => "i",
            _ => {
                out.push(c);
                continue;
            }
        };
        let mut latin = latin.chars();
        if let Some(first) = latin.next() {
            if c == small { out.push(first) } else { out.extend(first.to_uppercase()) }
            out.extend(latin);
        }
    }
    out
}

/// Stopping must not depend on one letter. Said alone, "Oprește" often comes back from Parakeet Ultra
/// as "Obrešte", "Oprezte", "Oprechte" or "O preste", so compare the sounds of the whole utterance.
fn sounds_like_stop(folded: &str) -> Option<&'static str> {
    let mut sounds = String::new();
    for c in folded.replace("ch", "s").chars().filter(|c| c.is_alphanumeric()) {
        let c = match c {
            'š' | 'ž' | 'z' | 'j' => 's',
            'b' => 'p',
            'd' | 'k' => 't',
            'l' => 'r',
            'y' => 'i',
            _ => c,
        };
        if !sounds.ends_with(c) {
            sounds.push(c);
        }
    }
    let text = sounds.strip_prefix("gata").unwrap_or(&sounds);
    let rest = text.strip_prefix(['o', 'u'])?.strip_prefix("pr")?.strip_prefix(['e', 'i'])?.strip_prefix('s')?;
    match rest {
        "te" | "ti" | "t" | "tes" | "c" | "tete" | "tite" | "tet" => Some("stop"),
        "tetot" | "titot" | "tot" => Some("stop everything"),
        _ => None,
    }
}

/// Scrolling and going back are harmless and easy to undo, so a letter or two may be wrong:
/// "Deruliazan jos", "Se rulează în sus", "Un apoy". Nothing that closes, sends or deletes belongs here.
fn sounds_like_moving(folded: &str) -> Option<&'static str> {
    if folded.len() > 40 {
        return None;
    }
    let all = words(folded);
    if all.iter().any(|w| matches!(*w, "nu" | "no" | "non" | "not")) {
        return None;
    }
    let sounds: Vec<char> = all.concat().replace("jio", "jo").chars().map(|c| if c == 'y' { 'i' } else { c }).collect();
    let far = |phrase: &str| edits(&sounds, phrase);
    let (down, up) = (far("deruleazainjos"), far("deruleazainsus"));
    if down.min(up) <= 2 && down.abs_diff(up) >= 2 {
        return Some(if down < up { "scroll down" } else { "scroll up" });
    }
    (far("inapoi") <= 1 || far("iunapoi") == 0).then_some("go back")
}

/// Letters to add, remove or replace to get from one text to the other.
fn edits(a: &[char], b: &str) -> usize {
    let mut row: Vec<usize> = (0..=a.len()).collect();
    for (i, y) in b.chars().enumerate() {
        let mut diagonal = std::mem::replace(&mut row[0], i + 1);
        for (j, x) in a.iter().enumerate() {
            let best = (diagonal + usize::from(*x != y)).min(row[j] + 1).min(row[j + 1] + 1);
            diagonal = std::mem::replace(&mut row[j + 1], best);
        }
    }
    row[a.len()]
}

fn words(folded: &str) -> Vec<&str> {
    folded.split(|c: char| !c.is_alphanumeric()).filter(|w| !w.is_empty()).collect()
}

/// `rest` of `text` after the whole word or phrase `prefix`.
fn after<'a>(text: &'a str, prefix: &str) -> Option<&'a str> {
    text.strip_prefix(prefix).filter(|rest| !rest.starts_with(|c: char| c.is_alphanumeric() || c == '-'))
}

fn without_fillers(mut text: &str) -> &str {
    loop {
        let before = text;
        if let Some(rest) = FILLERS.iter().find_map(|f| after(text, f)) {
            let rest = rest.trim_start_matches([' ', ',', '.', '-']);
            if !rest.is_empty() {
                text = rest;
            }
        }
        for tail in [" te rog", " va rog", " acum", " mersi", " multumesc"] {
            text = text.strip_suffix(tail).unwrap_or(text);
        }
        if text == before {
            return text;
        }
    }
}

fn lookup(table: &[(&'static str, &[&str])], text: &str) -> Option<&'static str> {
    table.iter().find(|(_, forms)| forms.contains(&text)).map(|(english, _)| *english)
}

fn target(text: &str) -> Option<&'static str> {
    let text = text.trim();
    let text = ["aplicatia ", "programul ", "siteul "]
        .iter()
        .find_map(|p| text.strip_prefix(p))
        .unwrap_or(text);
    lookup(TARGETS, text).or_else(|| {
        // "youtubeul", "gmailul"
        lookup(TARGETS, text.strip_suffix("ul")?)
    })
}

/// "emag.ro" keeps its dots. Leave full URLs alone: their case matters.
fn web_address(raw: &str) -> Option<String> {
    let last = raw.split_whitespace().next_back()?.trim_end_matches(['.', '!', '?', ',', '…']);
    let (name, end) = last.rsplit_once('.')?;
    let valid = |s: &str| !s.is_empty() && s.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '.'));
    (valid(name) && (2..=6).contains(&end.len()) && end.chars().all(|c| c.is_ascii_alphabetic()))
        .then(|| last.to_ascii_lowercase())
}

/// The English command for a complete Romanian one: "Deschide, te rog, calculatorul." -> "open calculator".
/// `None` when the text is not Romanian or not a known command.
pub fn command(raw: &str) -> Option<String> {
    if let Some(latin) = from_cyrillic(raw) {
        let mut all = words(&latin);
        all.dedup();
        // "Ну" is how many Russian sentences start, so it is not "no" here.
        return lookup(PHRASES, &all.join(" ")).filter(|c| *c != "no").map(Into::into);
    }
    let folded = fold(raw);
    if let Some(english) = sounds_like_stop(&folded) {
        return Some(english.into());
    }
    let mut all = words(&folded);
    // "Oprește, oprește!"
    all.dedup();
    // "tab-ul" and "tabul" are the same word. "ul" never stands alone.
    let joined = format!("{} ", all.join(" ")).replace(" ul ", "ul ");
    let joined = joined.trim_end();
    if let Some(english) = lookup(PHRASES, joined) {
        return Some(english.into());
    }
    let text = without_fillers(joined);
    if let Some(english) = lookup(PHRASES, text) {
        return Some(english.into());
    }
    // "Deschide, te rog, calculatorul"
    let text = &text.replacen(" te rog ", " ", 1).replacen(" va rog ", " ", 1);
    if let Some(english) = SCROLL_VERBS.iter().find_map(|v| lookup(SCROLL, after(text, v)?.trim_start())) {
        return Some(english.into());
    }
    if let Some(name) = RETURN_VERBS.iter().find_map(|v| target(after(text, v)?)) {
        return Some(format!("go back to {name}"));
    }
    if let Some(english) = sounds_like_moving(text) {
        return Some(english.into());
    }
    let rest = OPEN_VERBS.iter().find_map(|v| after(text, v))?.trim_start();
    let rest = rest.strip_prefix("mi ").unwrap_or(rest);
    if let Some(name) = target(rest) {
        return Some(format!("open {name}"));
    }
    let address = web_address(raw)?;
    // Nothing else may stand between the verb and the address.
    (words(&address).join(" ") == rest).then(|| format!("open {address}"))
}

/// Whether the whole text stops, pauses or drops the task. "Bine" and "Da" can be a dictated reply.
pub fn is_control(raw: &str) -> bool {
    command(raw).is_some_and(|c| {
        matches!(c.as_str(), "stop" | "cancel" | "stop everything" | "wait" | "scratch that" | "never mind"
            | "cancel previous task" | "cancel first task")
    })
}

/// Whether the text has a letter or a word that only makes sense in Romanian.
fn looks_romanian(raw: &str) -> bool {
    raw.contains(['ă', 'Ă', 'ș', 'Ș', 'ş', 'Ş', 'ț', 'Ț', 'ţ', 'Ţ'])
        || words(&fold(raw)).iter().any(|w| MARKERS.contains(w) || (*w != "fa" && BARE_VERBS.contains(w)))
}

/// Translate only the opening of a longer sentence: "fă-o roșie" -> "make it roșie".
pub fn lead(raw: &str) -> Option<String> {
    let clean = raw.trim().trim_end_matches(['.', '!', '?', ',', '…']).to_lowercase();
    let folded = fold(&clean);
    let mut text = folded.as_str();
    for filler in ["pai", "deci", "hai", "uite", "ok", "okay"] {
        if let Some(rest) = after(text, filler).map(|r| r.trim_start_matches([' ', ','])).filter(|r| !r.is_empty()) {
            text = rest;
        }
    }
    let (rest, romanian, english) = LEADS.iter().find_map(|(ro, en)| {
        // "nu," already ends in punctuation, so a word may follow it directly.
        let rest = if ro.ends_with(',') { text.strip_prefix(ro) } else { after(text, ro) }?;
        Some((rest, *ro, *en))
    })?;
    if SHARED_LEADS.contains(&romanian) && !looks_romanian(raw) {
        return None;
    }
    // "și deschide ..." starts another task, "și adaugă ..." refines this one.
    if english == "and" {
        if let Some(tail) = OPEN_VERBS.iter().find_map(|v| after(rest.trim_start(), v)) {
            return Some(format!("{english} open{tail}"));
        }
    }
    // Folding keeps the number of characters, so the user's own spelling can be restored.
    let kept = rest.chars().count();
    let start = clean.chars().count().checked_sub(kept)?;
    let tail: String = clean.chars().skip(start).collect();
    Some(format!("{english}{tail}"))
}

/// The command, or failing that the sentence with a translated opening.
pub fn interpret(raw: &str) -> Option<String> {
    command(raw).or_else(|| lead(raw))
}

/// Words that carry no request of their own.
pub fn is_filler(word: &str) -> bool {
    WEAK_WORDS.contains(&fold(word).as_str())
}

/// Verbs that need an object before there is anything to do.
pub fn is_bare_verb(word: &str) -> bool {
    BARE_VERBS.contains(&fold(word).as_str())
}

/// The speaker paused before naming the object.
pub fn is_unfinished(text: &str) -> bool {
    let folded = fold(text);
    let words = words(&folded);
    let Some((last, before)) = words.split_last() else {
        return false;
    };
    let waiting = BARE_VERBS.contains(last)
        || (DANGLING.contains(last) && before.iter().any(|w| BARE_VERBS.contains(w)));
    waiting && command(text).is_none()
}

/// "Deschide setările" may continue with "... browserului". Wait for the end of the phrase.
pub fn may_continue(raw: &str) -> bool {
    command(raw).is_some_and(|c| {
        ["settings", "documents", "downloads", "desktop"].iter().any(|t| c.ends_with(t))
    })
}

const REFUSALS: &[&str] = &[
    "nu", "non", "opreste", "anuleaza", "anulaza", "anulare", "refuz", "renunta", "stai", "asteapta", "lasa", "niciodata",
];
const APPROVALS: &[&str] = &[
    "da", "sigur", "desigur", "confirm", "confirma", "aprob", "aproba", "accept", "continua", "bine", "trimite", "ok",
    "okay",
];
/// Allowed next to an approval, but not an answer on their own.
const POLITE: &[&str] = &["te", "rog", "va", "l", "o", "le", "acum", "de", "acord", "in", "regula", "mersi", "multumesc"];

/// The answer to a yes or no question. One refusal is enough, but an approval must contain nothing
/// else, because "da" also starts ordinary sentences: "Da ce face asta?"
pub fn answer(raw: &str) -> Option<bool> {
    let latin = from_cyrillic(raw);
    let cyrillic = latin.is_some();
    let folded = latin.unwrap_or_else(|| fold(raw));
    let words = words(&folded);
    // In Cyrillic, "ну" is a refusal only on its own: "Ну да" is a Russian yes.
    let only_no = !words.is_empty() && words.iter().all(|w| *w == "nu");
    let refuses = |w: &&str| if cyrillic {
        *w == "stop" || only_no || (*w != "nu" && REFUSALS.contains(w))
    } else {
        REFUSALS.contains(w)
    };
    if sounds_like_stop(&folded).is_some() || words.iter().any(refuses) {
        return Some(false);
    }
    let agreed = matches!(words.join(" ").as_str(), "de acord" | "in regula")
        || words.iter().any(|w| APPROVALS.contains(w));
    (agreed && words.iter().all(|w| APPROVALS.contains(w) || POLITE.contains(w))).then_some(true)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn complete_commands_map_to_known_english_ones() {
        for (ro, en) in [
            ("Oprește.", "stop"),
            ("Oprește-te!", "stop"),
            ("Opreste", "stop"),
            ("Opreşte", "stop"),
            ("OPREȘTE", "stop"),
            ("Oprešte.", "stop"),
            ("Oprešte-te!", "stop"),
            ("Oprește, oprește!", "stop"),
            ("Gata, oprește-te, te rog.", "stop"),
            ("Oprește tot", "stop everything"),
            ("Anulează.", "scratch that"),
            ("Anulaza.", "scratch that"),
            ("My Jos.", "scroll down"),
            ("Maisus", "scroll up"),
            ("Merg la începutul paginii.", "scroll to the top"),
            ("Deschide un tabnou.", "new tab"),
            ("Opăn YouTube.", "open youtube"),
            ("Las-o baltă", "scratch that"),
            ("Așteaptă puțin", "wait"),
            ("Stai o secundă!", "wait"),
            ("Nu mai trebuie", "never mind"),
            ("Deschide calculatorul.", "open calculator"),
            ("Deschide, te rog, calculatorul", "open calculator"),
            ("Deschide calculatorul, te rog.", "open calculator"),
            ("Poți să deschizi YouTube?", "open youtube"),
            ("Deschide-mi YouTube-ul", "open youtube"),
            ("Te rog intră pe Gmail", "open gmail"),
            ("Pornește Visual Studio Code", "open visual studio code"),
            ("Deschide aplicația Spotify", "open spotify"),
            ("Mergi pe emag.ro", "open emag.ro"),
            ("Deschide setările", "open settings"),
            ("Deschide folderul Descărcări", "open downloads"),
            ("Salut. Deschide folderul descărcări.", "open downloads"),
            ("Bună ziua, deschide calculatorul", "open calculator"),
            ("Derulează în jos.", "scroll down"),
            ("Dă scroll în jos", "scroll down"),
            ("Derulează pagina puțin mai jos", "scroll down a bit"),
            ("Mergi până jos", "scroll to the bottom"),
            ("Mergi la începutul paginii", "scroll to the top"),
            ("Mai sus", "scroll up"),
            ("Întoarce-te la YouTube", "go back to youtube"),
            ("Anulează ultima acțiune", "undo"),
            ("Închide tab-ul", "close tab"),
            ("Închide tabul", "close tab"),
            ("Următorul tab", "next tab"),
            ("Dă mai tare", "volume up"),
        ] {
            assert_eq!(command(ro).as_deref(), Some(en), "{ro}");
        }
    }

    #[test]
    fn everything_else_is_left_to_the_model() {
        for text in [
            "",
            "...",
            "stop",
            "Stop, stop!",
            "Stop the music",
            "open calculator",
            "No",
            "Oprește muzica",
            "Nu te opri",
            "Nu închide fereastra asta",
            "Anulează comanda de pe eMAG",
            "Desenează o casă cu acoperiș roșu",
            "Deschide documentul de ieri",
            "Deschide videoclipul cu pisici",
            "Deschide setările browserului",
            "Deschide YouTube și caută un tutorial de chitară",
            "Deschide ultimul e-mail de la Google",
            "Deschide https://example.com/Path",
            "Închide fereastra",
            "Așteaptă până se încarcă pagina",
            "Mergi la prima postare",
            "Copiază linkul",
        ] {
            assert_eq!(command(text), None, "{text}");
        }
    }

    #[test]
    fn openings_keep_the_rest_of_the_sentence() {
        for (ro, en) in [
            ("Fă-o roșie", "make it roșie"),
            ("Fă-l mai mare.", "make it mai mare"),
            ("Și adaugă un coș", "and adaugă un coș"),
            ("Și deschide YouTube", "and open youtube"),
            ("Nu închide fereastra", "don't închide fereastra"),
            ("Nu, roșu", "no, roșu"),
            ("De fapt, folosește Chrome", "actually, folosește chrome"),
            ("Lasă asta, deschide Paint", "scratch that, deschide paint"),
            ("Și apoi deschide poșta", "and then deschide poșta"),
            ("Uită-te la ecran", "look la ecran"),
            ("Schimbă culoarea în verde", "change the culoarea în verde"),
        ] {
            assert_eq!(lead(ro).as_deref(), Some(en), "{ro}");
        }
        for text in [
            "Fă o casă", "Făină și ouă", "Nucă", "Sigur", "make it red", "Nu skal du åbne den", "Si vous voulez",
            "Curs valutar", "Acumulator",
        ] {
            assert_eq!(lead(text), None, "{text}");
        }
    }

    #[test]
    fn incomplete_speech_waits_for_its_object() {
        assert!(is_filler("Păi") && is_filler("să") && is_filler("poți"));
        for word in ["AI", "la", "o", "um", "calculator", "un"] {
            assert!(!is_filler(word), "{word}");
        }
        for text in ["Deschide", "Poți să desenezi... desenează", "Desenează o", "Caută pe"] {
            assert!(is_unfinished(text), "{text}");
        }
        for text in ["Copiază", "Desenează o casă", "Search for LA", "", "Oprește"] {
            assert!(!is_unfinished(text), "{text}");
        }
        assert!(may_continue("Deschide setările.") && !may_continue("Deschide calculatorul."));
        assert!(!may_continue("open settings"));
    }

    #[test]
    fn a_refusal_wins_and_an_approval_must_stand_alone() {
        for text in ["Nu", "Nu, mersi", "Da, nu trimite", "Nu trimite", "Anulează", "Oprește!", "Oprešte.", "Ok, nu", "Bine, stai"] {
            assert_eq!(answer(text), Some(false), "{text}");
        }
        for text in ["Da", "Da, te rog.", "Da, trimite-l", "Sigur", "Sunt de acord", "De acord", "În regulă", "Confirmă"] {
            let want = (text != "Sunt de acord").then_some(true);
            assert_eq!(answer(text), want, "{text}");
        }
        for text in ["", "...", "Da ce face asta?", "Te rog", "Trimite un mesaj", "Yes", "Go ahead"] {
            assert_eq!(answer(text), None, "{text}");
        }
    }

    #[test]
    fn a_misheard_stop_still_stops() {
        // Each of these is what Parakeet Ultra returned for a spoken "Oprește", "Oprește-te" or "Oprește tot".
        for text in [
            "Oprezte.", "Oprechte.", "Oprejte.", "Oprezti.", "Opresc.", "Obreșke.", "O preșkej.", "O plește.", "Gata, uprește.",
            "Oprešte.", "Oprežte.", "Obrešte.", "O prešte!", "O preste.", "Obrește de.", "Opreștete!", "Oprež te de.",
            "Gata, o preste!", "Gata, o oprește.", "O oprește tot.",
        ] {
            assert!(command(text).is_some_and(|c| c.starts_with("stop")), "{text}");
            assert!(is_control(text), "{text}");
            assert_eq!(answer(text), Some(false), "{text}");
        }
        for text in ["Oprește muzica", "O prăjitură", "O presă", "O priză", "Oprește-l", "Peste", "O poveste", "Gata", "Press the button", "Operate"] {
            assert!(command(text).is_none_or(|c| !c.starts_with("stop")), "{text}");
        }
    }

    #[test]
    fn harmless_moves_survive_a_wrong_letter() {
        // Returned for a real voice through a laptop microphone.
        for (text, english) in [
            ("Deruliazan jos.", "scroll down"), ("Deruliazanjios.", "scroll down"), ("Se rulează în jos.", "scroll down"), ("Se rulează în sus.", "scroll up"),
            ("Un apoy.", "go back"), ("Yunapoi.", "go back"), ("Napoi.", "go back"),
            ("Merge la începutul paginei.", "scroll to the top"), ("Stoj.", "wait"), ("Non.", "no"),
        ] {
            assert_eq!(command(text).as_deref(), Some(english), "{text}");
        }
        for text in [
            "Nu derula în jos", "Nu derulează în jos", "Rulează în joc", "Derulează în", "Apoi", "Derulează în jos până la comentarii",
            "Înapoi la treabă", "Merge", "Not point.",
        ] {
            assert!(command(text).is_none(), "{text} -> {:?}", command(text));
        }
    }

    #[test]
    fn a_romanian_speaker_gets_romanian_letters() {
        for (heard, text) in [
            ("Стоп.", "Stop."), ("Да.", "Da."), ("Ну", "Nu"), ("Опен Ютуб.", "Open YouTube."), ("Oprežte.", "Oprejte."),
            ("Oprešte", "Oprește"), ("Аштяптэ", "Așteaptă"), ("Кеамэ-л пе Ион", "Cheamă-l pe Ion"),
            ("Închide fereastra – „acum”.", "Închide fereastra – „acum”."), ("Şterge", "Șterge"),
        ] {
            assert_eq!(spelled(heard), text, "{heard}");
        }
        assert_eq!(command(&spelled("Ну")).as_deref(), Some("no"));
        assert_eq!(command(&spelled("Стой.")).as_deref(), Some("wait"));
    }

    #[test]
    fn short_words_written_in_cyrillic_keep_their_meaning() {
        for (text, english) in [
            ("Стай.", "wait"), ("Опреште!", "stop"), ("Стай, стай!", "wait"), ("Аштяптэ.", "wait"), ("Анулязэ", "scratch that"),
        ] {
            assert_eq!(command(text).as_deref(), Some(english), "{text}");
            assert!(is_control(text), "{text}");
        }
        for text in ["Ну", "Ну, ну", "Ну ладно", "Открой калькулятор", "Стая птиц", "Нарисуй дом"] {
            assert_eq!(command(text), None, "{text}");
        }
        for (text, want) in [
            ("Да.", Some(true)), ("Да, да", Some(true)), ("Ну.", Some(false)), ("Ну, ну", Some(false)), ("Стай.", Some(false)),
            ("Стоп.", Some(false)), ("Да, стоп", Some(false)), ("Ну да", None), ("Да, но потом", None), ("Отправь", None),
        ] {
            assert_eq!(answer(text), want, "{text}");
        }
        // This turns confirmations off in English, so it must not become a refusal here.
        assert_eq!(answer("Stop asking"), None);
    }

    #[test]
    fn folding_keeps_the_length_and_leaves_other_languages_alone() {
        for (raw, folded) in [("ȘTERGE", "sterge"), ("Plăteşte", "plateste"), ("Înțeles", "inteles"), ("Wyślij", "wyślij"), ("Sí", "sí")] {
            assert_eq!(fold(raw), folded, "{raw}");
            assert_eq!(fold(raw).chars().count(), raw.chars().count(), "{raw}");
        }
    }

    #[test]
    fn matching_is_far_below_one_audio_frame() {
        let text = "Auzi, desenează o casă mare cu acoperiș roșu și două ferestre";
        let start = std::time::Instant::now();
        for _ in 0..1_000 {
            assert!(interpret(std::hint::black_box(text)).is_none());
        }
        let each = start.elapsed() / 1_000;
        println!("interpret: {each:?} per call");
        // One microphone frame is 32 ms.
        assert!(each < std::time::Duration::from_millis(1), "{each:?}");
    }
}

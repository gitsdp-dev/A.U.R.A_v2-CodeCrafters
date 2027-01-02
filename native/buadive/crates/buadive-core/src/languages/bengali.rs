//! Bengali (Bangla) command phrases, mapped onto the English ones the local matchers already know.
//!
//! Every function ignores text without Bengali characters, so English input takes the same path
//! as before. Only matchers use the result. The model always receives the user's own words.

/// Phrases that mean the same thing as a whole utterance (normalized).
/// A bare "বাতিল" is not a hard cancel: it is also how "বাতিল করো" starts.
const PHRASES: &[(&str, &[&str])] = &[
    (
        "stop",
        &[
            "থামো", "থাম", "থামুন", "থামো তো", "এখন থামো", "এখনই থামো", "স্টপ", "স্টপ করো",
            "বন্ধ করো", "বন্ধ কর", "বন্ধ করুন", "থামিয়ে দাও",
        ],
    ),
    ("cancel", &["বাতিল", "বাতিল করো", "বাতিল কর", "বাতিল করুন", "ক্যান্সেল", "ক্যান্সেল করো"]),
    (
        "stop everything",
        &[
            "সব থামাও", "সব থামান", "সবকিছু থামাও", "সব বন্ধ করো", "সব বন্ধ কর", "সবকিছু বন্ধ করো",
            "সব বাতিল করো", "সবকিছু বাতিল করো", "সব থামিয়ে দাও",
        ],
    ),
    (
        "wait",
        &[
"একটু দাঁড়াও তো", "একটু দাঁড়ান তো",             "দাঁড়াও", "দাঁড়ান", "দাঁড়াও তো", "একটু দাঁড়াও", "একটু দাঁড়ান", "এক সেকেন্ড",
            "এক সেকেন্ড দাঁড়াও", "এক মিনিট", "অপেক্ষা করো", "অপেক্ষা করুন", "একটু অপেক্ষা করো",
        ],
    ),
    (
        "scratch that",
        &[
            "বাদ দাও", "ওটা বাদ দাও", "এটা বাদ দাও", "ওটা বাদ", "এটা বাদ", "ভুলে যাও",
            "ওটা ভুলে যাও", "এটা ভুলে যাও", "ভুলে যাও এটা", "ওটা বাতিল করো", "এটা বাতিল করো",
        ],
    ),
    (
        "never mind",
        &[
            "কিছু না", "কিছুই না", "কোনো ব্যাপার না", "কোন ব্যাপার না", "না থাক", "থাক না", "থাক",
            "ছাড়ো", "ছাড়", "দরকার নেই", "আর দরকার নেই",
        ],
    ),
    (
        "cancel previous task",
        &[
            "আগের কাজ বাতিল করো", "আগের কাজ বাতিল", "আগের কাজটা বাতিল করো", "শেষ কাজ বাতিল করো",
            "আগের কাজ ভুলে যাও",
        ],
    ),
    ("cancel first task", &["প্রথম কাজ বাতিল করো", "প্রথম কাজটা বাতিল করো", "প্রথম কাজ ভুলে যাও"]),
    ("continue", &["চালিয়ে যাও", "চালিয়ে যান", "চালাও", "চালান", "এগিয়ে যাও", "জারি রাখো", "চালু রাখো"]),
    ("yes", &["হ্যাঁ", "হ্যা", "হাঁ", "জি", "জ্বি", "জি হ্যাঁ", "হ্যাঁ ঠিক আছে"]),
    ("no", &["না", "না না", "নাহ"]),
    ("okay", &["ঠিক আছে", "ঠিক", "আচ্ছা", "ওকে", "আচ্ছা ঠিক আছে", "ঠিক আছে তো"]),
    (
        "go back",
        &[
            "পিছনে যাও", "পেছনে যাও", "ফিরে যাও", "ফিরে চলো", "পিছনে ফেরো", "আগের পাতায় যাও",
            "ব্যাক করো", "ব্যাক যাও",
        ],
    ),
    ("go forward", &["সামনে যাও", "পরের পাতায় যাও", "ফরওয়ার্ড করো"]),
    (
        "refresh page",
        &["রিফ্রেশ করো", "রিফ্রেশ কর", "পেজ রিফ্রেশ করো", "পাতা রিফ্রেশ করো", "রিলোড করো"],
    ),
    (
        "close tab",
        &[
            "ট্যাব বন্ধ করো", "ট্যাব বন্ধ কর", "ট্যাব বন্ধ করুন", "এই ট্যাব বন্ধ করো",
            "ট্যাবটা বন্ধ করো",
        ],
    ),
    (
        "new tab",
        &[
            "নতুন ট্যাব", "নতুন ট্যাব খোলো", "নতুন ট্যাব খুলো", "নতুন ট্যাব খুলে দাও",
            "নতুন ট্যাব খোল",
        ],
    ),
    (
        "next tab",
        &["পরের ট্যাব", "পরের ট্যাবে যাও", "পরবর্তী ট্যাব", "সামনের ট্যাব"],
    ),
    (
        "previous tab",
        &["আগের ট্যাব", "আগের ট্যাবে যাও", "পিছনের ট্যাব"],
    ),
    (
        "reopen closed tab",
        &[
            "বন্ধ ট্যাব আবার খোলো", "বন্ধ ট্যাব ফিরিয়ে দাও", "বন্ধ ট্যাব ফেরত দাও",
            "আগের ট্যাব ফিরিয়ে আনো",
        ],
    ),
    (
        "undo",
        &[
            "আনডু", "আনডু করো", "আনডু কর", "আগের অবস্থায় ফেরাও", "পূর্বাবস্থায় ফেরাও",
            "শেষ কাজ ফিরিয়ে দাও", "শেষ কাজটা ফিরিয়ে দাও", "শেষ কাজ ফেরত দাও",
        ],
    ),
    ("redo", &["রিডু", "রিডু করো", "রি-ডু করো"]),
    ("copy", &["কপি", "কপি করো", "কপি কর", "এটা কপি করো"]),
    ("paste", &["পেস্ট", "পেস্ট করো", "পেস্ট কর", "এখানে পেস্ট করো"]),
    ("cut", &["কাট", "কাট করো", "কাট কর", "এটা কাট করো"]),
    ("select all", &["সব সিলেক্ট করো", "সবকিছু সিলেক্ট করো", "সব সিলেক্ট কর", "সব বাছাই করো"]),
    ("save", &["সেভ", "সেভ করো", "সেভ কর", "সেভ করুন", "ফাইল সেভ করো"]),
    ("zoom in", &["জুম ইন করো", "জুম ইন কর", "জুম বাড়াও"]),
    ("zoom out", &["জুম আউট করো", "জুম আউট কর", "জুম কমাও", "জুম ছোট করো"]),
    ("reset zoom", &["জুম রিসেট করো", "জুম আগের মতো করো"]),
    (
        "find on page",
        &["পেজে খুঁজো", "পেজে খোঁজো", "পাতায় খুঁজো", "পেজে সার্চ করো", "পেজে খুঁজে দাও"],
    ),
    ("press enter", &["এন্টার চাপো", "এন্টার চাপুন", "এন্টার প্রেস করো", "এন্টার দাও"]),
    ("press escape", &["এস্কেপ চাপো", "এস্কেপ চাপুন", "এস্কেপ প্রেস করো", "এস্কেপ দাও"]),
    (
        "volume up",
        &[
            "সাউন্ড বাড়াও", "সাউন্ড বাড়ান", "ভলিউম বাড়াও", "ভলিউম বাড়ান", "আওয়াজ বাড়াও",
            "জোরে করো", "জোরে কর",
        ],
    ),
    (
        "volume down",
        &[
            "সাউন্ড কমাও", "সাউন্ড কমান", "ভলিউম কমাও", "ভলিউম কমান", "আওয়াজ কমাও", "আস্তে করো",
            "আস্তে কর",
        ],
    ),
    ("next track", &["পরের গান", "পরের গান চালাও", "পরের গান দাও", "পরবর্তী গান", "পরের ট্র্যাক"]),
    (
        "previous track",
        &["আগের গান", "আগের গান চালাও", "পিছনের গান", "আগের ট্র্যাক"],
    ),
    (
        "minimize window",
        &["উইন্ডো মিনিমাইজ করো", "উইন্ডো মিনিমাইজ কর", "উইন্ডো ছোট করো", "উইন্ডোটা মিনিমাইজ করো"],
    ),
    (
        "maximize window",
        &[
            "উইন্ডো ম্যাক্সিমাইজ করো", "উইন্ডো ম্যাক্সিমাইজ কর", "উইন্ডো বড় করো", "উইন্ডোটা বড় করো",
            "ফুল স্ক্রিন করো",
        ],
    ),
    ("page down", &["পেজ ডাউন", "পেজ নিচে", "পাতা নিচে"]),
    ("page up", &["পেজ আপ", "পেজ উপরে", "পাতা উপরে"]),
];

const SCROLL_VERBS: &[&str] = &[
    "স্ক্রল করো", "স্ক্রল কর", "স্ক্রল করুন", "স্ক্রল", "নামাও", "নামান", "উঠাও", "উঠান",
];

const SCROLL: &[(&str, &[&str])] = &[
    ("scroll down", &["নিচে", "নিচের দিকে", "নিচে দিকে", "আরও নিচে"]),
    ("scroll down a bit", &["একটু নিচে", "অল্প নিচে", "সামান্য নিচে", "একটু নিচের দিকে"]),
    ("scroll up", &["উপরে", "উপরের দিকে", "উপরে দিকে", "আরও উপরে"]),
    ("scroll up a bit", &["একটু উপরে", "অল্প উপরে", "সামান্য উপরে", "একটু উপরের দিকে"]),
    ("scroll left", &["বামে", "বাম দিকে", "বামদিকে"]),
    ("scroll right", &["ডানে", "ডান দিকে", "ডানদিকে"]),
    (
        "scroll to the top",
        &["একদম উপরে", "সবচেয়ে উপরে", "শুরুতে", "একদম শুরুতে", "উপরের শুরুতে"],
    ),
    (
        "scroll to the bottom",
        &["একদম নিচে", "সবচেয়ে নিচে", "শেষে", "একদম শেষে", "নিচের শেষে"],
    ),
];

const OPEN_VERBS: &[&str] = &[
    "খুলে দাও", "খুলে দিন", "ওপেন করো", "ওপেন কর", "চালু করো", "চালু কর", "খোলো",
    "খুলো", "খুলুন", "চালাও", "চালান", "শুরু করো",
];

const RETURN_VERBS: &[&str] = &["ফিরে যাও", "ফিরে চলো", "ফিরে যান", "ব্যাক করো", "ব্যাক যাও"];

const TARGETS: &[(&str, &[&str])] = &[
    ("calculator", &["ক্যালকুলেটর", "ক্যালকুলেটরটা", "হিসাবের মেশিন"]),
    ("notepad", &["নোটপ্যাড", "নোটপ্যাডটা", "নোটপ্যাডে"]),
    ("explorer", &["ফাইল এক্সপ্লোরার", "এক্সপ্লোরার", "ফাইল ম্যানেজার"]),
    ("settings", &["সেটিংস", "সেটিং", "সেটিংসে", "সেটিংস মেনু"]),
    ("terminal", &["টার্মিনাল", "টার্মিনালে", "কমান্ড প্রম্পট"]),
    ("paint", &["পেইন্ট"]),
    ("blender", &["ব্লেন্ডার"]),
    ("spotify", &["স্পটিফাই"]),
    ("discord", &["ডিসকর্ড"]),
    ("browser", &["ব্রাউজার", "ব্রাউজারে"]),
    ("downloads", &["ডাউনলোড", "ডাউনলোডস", "ডাউনলোড ফোল্ডার", "ডাউনলোড ফোল্ডারটা"]),
    ("documents", &["ডকুমেন্ট", "ডকুমেন্টস", "ডকুমেন্ট ফোল্ডার", "ডকুমেন্টস ফোল্ডার"]),
    ("desktop", &["ডেস্কটপ", "ডেস্কটপে"]),
    // "খোলো ছবি" usually goes on: "...র ফোল্ডার". Require the word "folder" here.
    ("pictures", &["ছবি ফোল্ডার", "ছবির ফোল্ডার", "পিকচার্স ফোল্ডার"]),
    ("videos", &["ভিডিও ফোল্ডার", "ভিডিওর ফোল্ডার"]),
    ("music", &["মিউজিক ফোল্ডার", "গানের ফোল্ডার"]),
    ("youtube", &["ইউটিউব", "ইউটিউবে", "ইউ টিউব"]),
    ("google", &["গুগল", "গুগলে"]),
    ("google docs", &["গুগল ডকস", "গুগল ডকুমেন্টস"]),
    ("google sheets", &["গুগল শিটস", "গুগল শিট"]),
    ("google slides", &["গুগল স্লাইড", "গুগল স্লাইডস"]),
    ("google drive", &["গুগল ড্রাইভ"]),
    ("google calendar", &["গুগল ক্যালেন্ডার"]),
    ("google maps", &["গুগল ম্যাপ", "গুগল ম্যাপস"]),
    ("gmail", &["জিমেইল", "জি মেইল"]),
    ("github", &["গিটহাব"]),
    ("whatsapp", &["হোয়াটসঅ্যাপ", "হোয়াটসঅ্যাপে"]),
    ("wikipedia", &["উইকিপিডিয়া", "উইকিপিডিয়ায়"]),
];

/// Openings that decide how the rest of the sentence relates to the running task. Longer ones first.
const LEADS: &[(&str, &str)] = &[
    ("যতক্ষণ এটা লোড হয়", "while that loads"),
    ("ওটা লোড হওয়ার সময়", "while that loads"),
    ("এটা লোড হওয়ার সময়", "while that loads"),
    ("লোড হওয়ার সময়", "while that loads"),
    ("এর মধ্যে", "in the meantime"),
    ("এদিকে", "in the meantime"),
    ("না, দাঁড়াও", "no, wait"),
    ("না দাঁড়াও", "no wait"),
    ("একটু দাঁড়াও", "wait"),
    ("অপেক্ষা করো", "wait"),
    ("দাঁড়াও", "wait"),
    ("ওটা বাদ দাও", "scratch that"),
    ("এটা বাদ দাও", "scratch that"),
    ("বাদ দাও", "scratch that"),
    ("এর পরে", "and then"),
    ("আর এরপর", "and then"),
    ("আর তারপর", "and then"),
    ("তারপর", "then"),
    ("এরপর", "then"),
    ("পরে", "then"),
    ("আসলে", "actually"),
    ("আমি বলতে চেয়েছিলাম", "i meant"),
    ("আমি বলতে চাই", "i mean"),
    ("মানে", "i mean"),
    ("ওটা ভুলে যাও", "forget"),
    ("এটা ভুলে যাও", "forget"),
    ("ভুলে যাও", "forget"),
    ("করো না", "don't"),
    ("করবেন না", "don't"),
    ("পারব না", "don't"),
    ("এটা করো", "make it"),
    ("ওটা করো", "make it"),
    ("এটাকে", "make it"),
    ("ওটাকে", "make it"),
    ("পরিবর্তন করো", "change the"),
    ("বদলে দাও", "change the"),
    ("বদলাও", "change the"),
    ("ব্যবহার করো", "use"),
    ("এর বদলে", "instead"),
    ("তার বদলে", "instead"),
    ("এখন", "now"),
    ("এবং", "and"),
    ("কিন্তু", "but"),
    ("সাথে", "with"),
    ("আর", "and"),
    ("না", "no"),
    ("সহ", "with"),
];

const FILLERS: &[&str] = &[
    "এই", "ইয়ে", "উম", "হুম", "আম", "মানে", "তাহলে", "প্লিজ", "দয়া করে", "শুনো", "শুনুন", "ওকে",
    "ঠিক আছে", "আচ্ছা", "হ্যাঁ", "ভাই", "দোস্ত"
];

const WEAK_WORDS: &[&str] = &[
    "আমাকে", "এবং", "আর", "ও", "আমি", "চাই", "যে", "এটা", "ওটা", "সেটা", "একটা", "একটি", "কেমন", "যেন",
    "দিয়ে", "থেকে", "জন্য", "করে", "তে", "এ",
];

const BARE_VERBS: &[&str] = &[
    "খোলো", "খুলো", "খুলুন", "খুলে দাও", "ওপেন করো", "বন্ধ করো", "বন্ধ কর", "বন্ধ করুন", "করো",
    "কর", "করুন", "বানাও", "বানান", "তৈরি করো", "আঁকো", "লিখো", "লেখো", "লিখুন", "টাইপ করো",
    "খোঁজো", "খুঁজো", "খুঁজুন", "সার্চ করো", "চালাও", "চালান", "চালু করো", "দেখাও", "দেখান",
    "দেখো", "নাও", "এনে দাও", "কপি করো", "পেস্ট করো", "পাঠাও", "পাঠান", "স্ক্রল করো", "বাড়াও",
    "কমানো", "কমাও", "নামাও", "উঠাও", "ক্লিক করো", "চাপো", "চাপুন", "বদলাও", "বদলান",
    "সিলেক্ট করো", "মুছো", "মুছে ফেলো", "ডিলিট করো",
];

fn has_bengali(s: &str) -> bool {
    s.chars().any(|c| matches!(c, '\u{0980}'..='\u{09FF}'))
}

/// Normalizes Bengali text for command matching: drops zero-width joiners, composes the three
/// nukta letters (ড় ঢ় য়) that input layers often type as a letter plus a combining dot, lowercases
/// ASCII, and collapses whitespace.
pub fn normalize(s: &str) -> String {
    let trimmed = s.trim().trim_end_matches(['.', '!', '?', ',', '…', '।', '॥']);
    let mut out = String::with_capacity(trimmed.len());
    let mut prev_space = false;
    for ch in trimmed.chars() {
        if matches!(ch, '\u{200c}' | '\u{200d}' | '\u{feff}') {
            continue;
        }
        if ch == '\u{09bc}' {
            let composed = match out.chars().next_back() {
                Some('ড') => Some('ড়'),
                Some('ঢ') => Some('ঢ়'),
                Some('য') => Some('য়'),
                _ => None,
            };
            if let Some(c) = composed {
                out.pop();
                out.push(c);
                continue;
            }
        }
        for c in ch.to_lowercase() {
            if c.is_whitespace() {
                if !prev_space && !out.is_empty() {
                    out.push(' ');
                    prev_space = true;
                }
            } else {
                out.push(c);
                prev_space = false;
            }
        }
    }
    out.trim_end_matches([' ', '.', '!', '?', ',', '।']).to_string()
}

/// `rest` of `text` after the whole word or phrase `prefix`.
fn after<'a>(text: &'a str, prefix: &str) -> Option<&'a str> {
    text.strip_prefix(prefix)
        .filter(|rest| !rest.starts_with(char::is_alphanumeric))
}

fn without_fillers(mut text: &str) -> &str {
    while let Some(rest) = FILLERS.iter().find_map(|f| after(text, f)) {
        let rest = rest.trim_start_matches([' ', ',', '.', '-']);
        if rest.is_empty() {
            break;
        }
        text = rest;
    }
    for tail in [" দয়া করে", " প্লিজ"] {
        if let Some(stripped) = text.strip_suffix(tail) {
            text = stripped.trim_end_matches([' ', ',']);
        }
    }
    text
}

fn lookup(table: &[(&'static str, &[&str])], text: &str) -> Option<&'static str> {
    table.iter().find(|(_, forms)| forms.contains(&text)).map(|(english, _)| *english)
}

/// "থামো, থামো" and "না না" repeat a whole phrase.
fn collapse_repeats(text: &str) -> String {
    let mut out: Vec<&str> = Vec::new();
    for word in text.split(|c: char| c == ' ' || c == ',').filter(|w| !w.is_empty()) {
        if out.last() != Some(&word) {
            out.push(word);
        }
    }
    out.join(" ")
}

fn target(text: &str) -> Option<String> {
    let text = text.trim();
    if let Some(known) = lookup(TARGETS, text) {
        return Some(known.into());
    }
    let name = ["অ্যাপ ", "অ্যাপটা ", "অ্যাপ্লিকেশন ", "প্রোগ্রাম ", "সাইট ", "ওয়েবসাইট ", "ফোল্ডার "]
        .iter()
        .find_map(|p| text.strip_prefix(p))
        .unwrap_or(text);
    // Speech recognition writes most brands in Latin letters. Leave URLs alone: their case matters.
    (!name.is_empty() && name.is_ascii() && !name.contains("://"))
        .then(|| name.to_owned())
        .or_else(|| lookup(TARGETS, name).map(Into::into))
}

fn scroll(text: &str) -> Option<&'static str> {
    // "স্ক্রল করো নিচে", "স্ক্রল উপরে"
    if let Some(rest) = SCROLL_VERBS.iter().find_map(|v| after(text, v)) {
        if let Some(english) = lookup(SCROLL, rest.trim()) {
            return Some(english);
        }
    }
    // "নিচে স্ক্রল করো", "একটু উপরে নামাও"
    if let Some(direction) = SCROLL_VERBS.iter().find_map(|v| text.strip_suffix(v)) {
        if let Some(english) = lookup(SCROLL, direction.trim().trim_end_matches(',').trim()) {
            return Some(english);
        }
    }
    None
}

/// The English command for a complete Bengali one: "খোলো, দয়া করে, ক্যালকুলেটর।" -> "open calculator".
/// `None` when the text is not Bengali or not a known command.
pub fn command(raw: &str) -> Option<String> {
    if !has_bengali(raw) {
        return None;
    }
    let clean = normalize(raw).replace(", দয়া করে,", "").replace(" দয়া করে ", " ");
    // "ঠিক আছে" and "আচ্ছা" are fillers in front of a command and answers on their own.
    if let Some(english) = lookup(PHRASES, &clean) {
        return Some(english.into());
    }
    let repeated = collapse_repeats(&clean);
    if repeated != clean {
        if let Some(english) = lookup(PHRASES, &repeated) {
            return Some(english.into());
        }
    }
    let text = without_fillers(&clean);
    if let Some(english) = lookup(PHRASES, text) {
        return Some(english.into());
    }
    if let Some(english) = scroll(text) {
        return Some(english.into());
    }
    if let Some(rest) = RETURN_VERBS.iter().find_map(|v| after(text, v)) {
        return target(rest).map(|t| format!("go back to {t}"));
    }
    let rest = OPEN_VERBS.iter().find_map(|v| after(text, v))?.trim_start();
    let rest = rest.strip_prefix("আমাকে ").unwrap_or(rest);
    target(rest).map(|t| format!("open {t}"))
}

/// Translate only the opening of a longer sentence: "ওটা লাল করো" -> "make it লাল করো".
pub fn lead(raw: &str) -> Option<String> {
    if !has_bengali(raw) {
        return None;
    }
    let clean = normalize(raw);
    let text = without_fillers(&clean);
    let (rest, english) = LEADS.iter().find_map(|(bn, en)| after(text, bn).map(|rest| (rest, *en)))?;
    // "আর খোলো ..." starts another task, "এবং যোগ করো ..." refines this one.
    if matches!(english, "and" | "also") {
        if let Some(tail) = OPEN_VERBS.iter().find_map(|v| after(rest.trim_start(), v)) {
            return Some(format!("{english} open{tail}"));
        }
    }
    Some(format!("{english}{rest}"))
}

/// The command, or failing that the sentence with a translated opening.
pub fn interpret(raw: &str) -> Option<String> {
    command(raw).or_else(|| lead(raw))
}

/// Bengali vowel signs and marks. The voice loop keeps only alphanumeric characters, so a word
/// handed to [`is_filler`] or [`is_bare_verb`] may arrive without them.
fn is_mark(c: char) -> bool {
    matches!(
        c,
        '\u{0981}'..='\u{0983}' | '\u{09bc}'..='\u{09cd}' | '\u{09d7}' | '\u{09e2}'..='\u{09e3}'
    )
}

fn without_marks(s: &str) -> String {
    s.chars().filter(|c| !is_mark(*c)).flat_map(char::to_lowercase).collect()
}

/// Whether `word` is one of `table`, with or without its vowel signs.
fn is_listed(table: &[&str], word: &str) -> bool {
    if table.contains(&word) {
        return true;
    }
    let word = without_marks(word);
    !word.is_empty() && table.iter().any(|form| without_marks(form) == word)
}

/// Whitespace-separated words with surrounding punctuation removed. Splitting on non-alphanumeric
/// characters would cut Bengali words at their vowel signs.
fn words(text: &str) -> Vec<&str> {
    text.split_whitespace()
        .map(|w| {
            w.trim_matches(|c: char| {
                matches!(c, ',' | '.' | '!' | '?' | ';' | ':' | '"' | '\'' | '\u{201c}' | '\u{201d}' | '\u{2018}' | '\u{2019}' | '\u{0964}' | '\u{2026}')
            })
        })
        .filter(|w| !w.is_empty())
        .collect()
}

/// Words that carry no request of their own.
pub fn is_filler(word: &str) -> bool {
    if !has_bengali(word) {
        return false;
    }
    let word = normalize(word);
    is_listed(FILLERS, &word) || is_listed(WEAK_WORDS, &word)
}

/// Verbs that need an object before there is anything to do.
pub fn is_bare_verb(word: &str) -> bool {
    if !has_bengali(word) {
        return false;
    }
    is_listed(BARE_VERBS, &normalize(word))
}

/// The speaker paused before naming the object. Bengali puts the verb last, so a complete request
/// like "একটা ঘর আঁকো" also ends with a verb; only the verb on its own is unfinished.
pub fn is_unfinished(text: &str) -> bool {
    if !has_bengali(text) || command(text).is_some() {
        return false;
    }
    let clean = normalize(text);
    let rest = without_fillers(&clean);
    let meaningful: Vec<&str> = words(rest).into_iter().filter(|w| !is_filler(w)).collect();
    meaningful.len() == 1 && is_bare_verb(meaningful[0])
}

/// "খোলো সেটিংস" may continue with "... ব্রাউজারের". Wait for the end of the phrase.
pub fn may_continue(raw: &str) -> bool {
    has_bengali(raw)
        && command(raw).is_some_and(|c| {
            ["settings", "documents", "downloads", "desktop"].iter().any(|t| c.ends_with(t))
        })
}

/// Whether the whole text stops, pauses or drops the task. "ঠিক আছে" and "হ্যাঁ" can be a dictated reply.
pub fn is_control(raw: &str) -> bool {
    command(raw).is_some_and(|c| {
        matches!(
            c.as_str(),
            "stop"
                | "cancel"
                | "stop everything"
                | "wait"
                | "scratch that"
                | "never mind"
                | "cancel previous task"
                | "cancel first task"
        )
    })
}

/// "ধন্যবাদ", "চমৎকার": courtesy that must not interrupt or extend a running task.
pub fn is_thanks(raw: &str) -> bool {
    if !has_bengali(raw) {
        return false;
    }
    let clean = normalize(raw);
    let text = without_fillers(&clean);
    matches!(
        text,
        "ধন্যবাদ" | "অনেক ধন্যবাদ" | "আপনাকে ধন্যবাদ" | "আপনাকে অনেক ধন্যবাদ" | "ধন্যবাদ আপনাকে"
            | "থ্যাংকস" | "থ্যাংক ইউ" | "দারুণ" | "চমৎকার" | "বাহ" | "বাহ বাহ" | "খুব ভালো"
            | "দুর্দান্ত" | "পারফেক্ট" | "ভালো কাজ" | "বেশ"
    )
}

/// A task that deletes something must not be resumed on its own after an interruption.
pub fn is_destructive(goal: &str) -> bool {
    if !has_bengali(goal) {
        return false;
    }
    let text = normalize(goal);
    [
        "মুছে ফেলো", "মুছে দাও", "মুছে ফেল", "ডিলিট করো", "ডিলিট কর", "স্থায়ীভাবে মুছে",
        "আনইনস্টল", "রিসাইকেল বিন খালি", "সব মুছে", "সবকিছু মুছে", "ফরম্যাট করো",
        "অ্যাকাউন্ট মুছে",
    ]
    .iter()
    .any(|kw| text.contains(kw))
}

const REFUSALS: &[&str] = &[
    "না", "নাহ", "নেই", "থাক", "বাতিল", "থামো", "থামান", "ক্যান্সেল", "আনচে",
];
const APPROVALS: &[&str] = &[
    "হ্যাঁ", "হ্যা", "হাঁ", "জি", "জ্বি", "ঠিক", "আচ্ছা", "অবশ্যই", "নিশ্চয়ই", "করো", "কর", "করুন",
    "চালাও", "চালান", "continue",
];
/// Allowed next to an approval, but not an answer on their own.
const POLITE: &[&str] = &[
    "প্লিজ", "দয়া", "করে", "একটু", "তো", "এখন", "বলো", "দাও", "ভাই", "ঠিক", "আচ্ছা", "যাও", "এগিয়ে",
    "চালিয়ে", "হ্যাঁ", "জি", "করো", "কর",
];

/// The answer to a yes or no question. One refusal is enough, but an approval must contain nothing
/// else, because "হ্যাঁ" also ends ordinary sentences: "তুমি কি আসবে হ্যাঁ?"
pub fn answer(raw: &str) -> Option<bool> {
    if !has_bengali(raw) {
        return None;
    }
    let folded = normalize(raw);
    let all = words(&folded);
    if all.is_empty() {
        return None;
    }
    let text = all.join(" ");
    if matches!(
        text.as_str(),
        "ঠিক আছে" | "হ্যাঁ ঠিক আছে" | "আচ্ছা ঠিক আছে" | "জি ঠিক আছে" | "হ্যাঁ করে দাও" | "জি করে দাও"
            | "চালিয়ে যাও" | "হ্যাঁ চালিয়ে যাও" | "এগিয়ে যাও" | "হ্যাঁ এগিয়ে যাও"
    ) {
        return Some(true);
    }
    if all.iter().any(|w| is_listed(REFUSALS, w)) {
        return Some(false);
    }
    if matches!(text.as_str(), "হ্যাঁ" | "হ্যা" | "হাঁ" | "জি" | "জ্বি" | "ঠিক" | "অবশ্যই" | "নিশ্চয়ই") {
        return Some(true);
    }
    let approving = all.iter().any(|w| is_listed(APPROVALS, w));
    (approving && all.iter().all(|w| is_listed(APPROVALS, w) || is_listed(POLITE, w))).then_some(true)
}

/// Sensitive Bengali terms that must never be altered by contextual speech correction.
pub fn has_credential_marker(text: &str) -> bool {
    has_bengali(text)
        && ["পাসওয়ার্ড", "পিন কোড", "সিক্রেট কোড", "গোপন কোড", "ভেরিফিকেশন কোড", "যাচাইকরণ কোড", "ওটিপি", "ও টি পি", "এপিআই কী"]
            .iter()
            .any(|kw| text.contains(kw) || normalize(text).contains(&normalize(kw)))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn complete_commands_map_to_known_english_ones() {
        for (bn, en) in [
            ("থামো!", "stop"),
            ("থামো, থামো!", "stop"),
            ("বাতিল, বাতিল", "cancel"),
            ("থামুন।", "stop"),
            ("বন্ধ করো।", "stop"),
            ("বাতিল করো", "cancel"),
            ("সব থামাও", "stop everything"),
            ("দাঁড়াও", "wait"),
            ("একটু দাঁড়াও তো", "wait"),
            ("ওটা বাদ দাও", "scratch that"),
            ("কিছু না", "never mind"),
            ("আগের কাজ বাতিল করো", "cancel previous task"),
            ("চালিয়ে যাও", "continue"),
            ("হ্যাঁ", "yes"),
            ("না", "no"),
            ("ঠিক আছে", "okay"),
            ("পিছনে যাও", "go back"),
            ("পেজ রিফ্রেশ করো", "refresh page"),
            ("ট্যাব বন্ধ করো", "close tab"),
            ("নতুন ট্যাব খোলো", "new tab"),
            ("আনডু করো", "undo"),
            ("কপি করো", "copy"),
            ("সেভ করো", "save"),
            ("জুম ইন করো", "zoom in"),
            ("পেজে খুঁজো", "find on page"),
            ("এন্টার চাপো", "press enter"),
            ("ভলিউম বাড়াও", "volume up"),
            ("পরের গান চালাও", "next track"),
            ("উইন্ডো মিনিমাইজ করো", "minimize window"),
            ("পেজ ডাউন", "page down"),
            ("খোলো ক্যালকুলেটর।", "open calculator"),
            ("দয়া করে খোলো ক্যালকুলেটর", "open calculator"),
            ("খোলো, দয়া করে, ক্যালকুলেটর", "open calculator"),
            ("ঠিক আছে, খোলো ইউটিউব", "open youtube"),
            ("খোলো YouTube", "open youtube"),
            ("খোলো নোটপ্যাড", "open notepad"),
            ("খোলো সেটিংস", "open settings"),
            ("খোলো ডাউনলোড ফোল্ডার", "open downloads"),
            ("খোলো ফাইল এক্সপ্লোরার", "open explorer"),
            ("স্ক্রল করো নিচে", "scroll down"),
            ("নিচে স্ক্রল করো", "scroll down"),
            ("উপরে স্ক্রল করো", "scroll up"),
            ("একটু নিচে নামাও", "scroll down a bit"),
            ("একদম নিচে স্ক্রল করো", "scroll to the bottom"),
            ("বামে স্ক্রল করো", "scroll left"),
            ("ফিরে যাও ইউটিউবে", "go back to youtube"),
            ("স্ক্রল করো ডানে", "scroll right"),
        ] {
            assert_eq!(command(bn).as_deref(), Some(en), "{bn}");
        }
    }

    #[test]
    fn everything_else_is_left_to_the_model() {
        for text in [
            "stop",
            "open calculator",
            "",
            "খোলো ভিডিও প্রেমের গল্প",
            "খোলো সেটিংস ব্রাউজারের",
            "খোলো ইউটিউব আর গিটারের শিক্ষা খুঁজো",
            "খোলো https://example.com/Path",
            "খোলো ছবি",
            "এটা বন্ধ করো",
            "আজকের আবহাওয়া কেমন?",
            "আমার জন্য একটা কবিতা লেখো",
            "নিচে",
            "উপরে",
        ] {
            assert_eq!(command(text), None, "{text}");
        }
    }

    #[test]
    fn openings_keep_the_rest_of_the_sentence() {
        for (bn, en) in [
            ("ওটাকে লাল করো", "make it লাল করো"),
            ("এবং পাইপ যোগ করো", "and পাইপ যোগ করো"),
            ("আর খোলো ইউটিউব", "and open ইউটিউব"),
            ("তারপর খোলো পেইন্ট", "then খোলো পেইন্ট"),
            ("ভুলে যাও এটা, খোলো পেইন্ট", "forget এটা, খোলো পেইন্ট"),
            ("করো না জানালা বন্ধ", "don't জানালা বন্ধ"),
            ("দাঁড়াও, ওটা না", "wait, ওটা না"),
        ] {
            assert_eq!(lead(bn).as_deref(), Some(en), "{bn}");
        }
        assert_eq!(lead("খেলা শুরু হলো"), None);
        assert_eq!(lead("make it red"), None);
    }

    #[test]
    fn incomplete_speech_waits_for_its_object() {
        assert!(is_filler("আচ্ছা,") && is_filler("উম") && !is_filler("ক্যালকুলেটর") && !is_filler("um"));
        // The voice loop strips vowel signs before calling is_filler/is_bare_verb; marks must not matter.
        assert!(is_filler("আচছ") && is_bare_verb("খোল"));
        assert!(is_unfinished("খোলো") && is_unfinished("দয়া করে খোলো"));
        assert!(is_unfinished("আমাকে খোলো"));
        assert!(!is_unfinished("কপি করো") && !is_unfinished("খোলো ইউটিউব"));
        assert!(!is_unfinished("একটা ঘর আঁকো"));
        assert!(may_continue("খোলো সেটিংস।") && !may_continue("খোলো ক্যালকুলেটর।"));
        assert!(!may_continue("open settings"));
    }

    #[test]
    fn a_refusal_wins_and_an_approval_must_stand_alone() {
        for text in ["না", "না না", "কিছু না", "বাতিল করো", "হ্যাঁ, না", "থাক না", "দরকার নেই"] {
            assert_eq!(answer(text), Some(false), "{text}");
        }
        for text in ["হ্যাঁ", "জি হ্যাঁ", "ঠিক আছে", "অবশ্যই", "হ্যাঁ, চালিয়ে যাও", "চালিয়ে যাও"] {
            assert_eq!(answer(text), Some(true), "{text}");
        }
        for text in ["", "...", "তুমি কি আসবে হ্যাঁ?", "Yes", "No", "খোলো ইউটিউব"] {
            assert_eq!(answer(text), None, "{text}");
        }
    }

    #[test]
    fn courtesy_destructive_and_credential_checks_work() {
        assert!(is_thanks("ধন্যবাদ") && is_thanks("আপনাকে অনেক ধন্যবাদ।") && is_thanks("চমৎকার"));
        assert!(!is_thanks("ধন্যবাদ লিখে পাঠাও"));
        assert!(is_destructive("সব মুছে ফেলো"));
        assert!(!is_destructive("খোলো ক্যালকুলেটর"));
        assert!(has_credential_marker("আমার পাসওয়ার্ড বলব"));
        assert!(!has_credential_marker("আমার নাম বলব"));
        assert!(is_control("থামো") && is_control("ওটা বাদ দাও") && !is_control("খোলো ইউটিউব"));
    }

    #[test]
    fn matching_is_far_below_one_audio_frame() {
        let text = "আমার জন্য একটা বড় বাড়ির ছবি আঁকো যেখানে লাল ছাদ আর দুটো জানালা আছে";
        let start = std::time::Instant::now();
        for _ in 0..1_000 {
            assert!(interpret(std::hint::black_box(text)).is_none());
        }
        let each = start.elapsed() / 1_000;
        println!("interpret: {each:?} per call");
        assert!(each < std::time::Duration::from_millis(1), "{each:?}");
    }
}

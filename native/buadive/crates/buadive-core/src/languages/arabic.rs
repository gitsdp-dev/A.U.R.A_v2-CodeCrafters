//! Arabic command phrases, mapped onto the English ones the local matchers already know.
//!
//! Every function ignores text without Arabic characters, so English and Russian input take the
//! same path as before. Only matchers use the result. The model always receives the user's own words.

/// Phrases that mean the same thing as a whole utterance (normalized).
const PHRASES: &[(&str, &[&str])] = &[
    ("stop", &["توقف", "قف", "وقف", "بس", "خلاص", "كفايه", "يكفي", "ستوب"]),
    ("cancel", &["الغاء", "الغي", "كنسل"]),
    (
        "stop everything",
        &[
            "وقف كل شي",
            "وقف كل شيء",
            "اوقف كل شي",
            "اوقف كل شيء",
            "الغي كل شي",
            "الغي كل شيء",
        ],
    ),
    (
        "wait",
        &[
            "انتظر",
            "استني",
            "استن",
            "لحظه",
            "ثانيه",
            "دقيقه",
            "انتظر لحظه",
            "انتظر ثانيه",
            "استني شوي",
            "استني شويه",
        ],
    ),
    (
        "scratch that",
        &["انسي", "انسي هذا", "انسي ده", "انسي الموضوع", "الغي هذا", "الغي ده", "اترك هذا"],
    ),
    ("never mind", &["مو مهم", "مش مهم", "ما في داعي", "خلاص مو مهم", "لا داعي"]),
    (
        "cancel previous task",
        &["الغي المهمه السابقه", "انسي المهمه السابقه", "الغي الطلب السابق"],
    ),
    ("cancel first task", &["الغي المهمه الاولي", "انسي المهمه الاولي"]),
    ("continue", &["كمل", "اكمل", "استمر", "تابع", "واصل"]),
    ("yes", &["نعم", "اي", "ايوه", "ايه", "صح", "اكيد"]),
    ("no", &["لا", "كلا"]),
    ("okay", &["تمام", "حسنا", "طيب", "ماشي", "اوكي", "اوك"]),
    ("go back", &["ارجع", "رجوع", "ارجع للخلف", "ارجع لورا", "الصفحه السابقه"]),
    ("go forward", &["تقدم", "للامام", "الصفحه التاليه"]),
    (
        "refresh page",
        &["حدث", "حدث الصفحه", "اعد التحميل", "اعاده تحميل الصفحه", "سوي تحديث"],
    ),
    (
        "close tab",
        &["اغلق التبويب", "سكر التبويب", "اقفل التبويب", "اغلق هذا التبويب", "سكر التاب", "قفل التاب"],
    ),
    ("new tab", &["تبويب جديد", "افتح تبويب جديد", "تاب جديد", "افتح تاب جديد"]),
    ("next tab", &["التبويب التالي", "انتقل للتبويب التالي", "التاب التالي"]),
    ("previous tab", &["التبويب السابق", "انتقل للتبويب السابق", "التاب السابق"]),
    ("reopen closed tab", &["اعد فتح التبويب", "رجع التبويب", "افتح التبويب المغلق"]),
    ("undo", &["تراجع", "تراجع عن اخر خطوه", "رجع اخر خطوه", "الغي اخر خطوه"]),
    ("redo", &["اعاده", "اعد الخطوه", "كرر الخطوه"]),
    ("copy", &["انسخ", "نسخ", "انسخ هذا", "انسخ ده"]),
    ("paste", &["الصق", "لصق", "الصق هنا", "الصق هذا"]),
    ("cut", &["قص", "اقص", "قص هذا"]),
    ("select all", &["حدد الكل", "اختر الكل", "تحديد الكل"]),
    ("save", &["احفظ", "حفظ", "احفظ هذا", "احفظ الملف"]),
    ("zoom in", &["كبر", "كبر الشاشه", "قرب", "تكبير"]),
    ("zoom out", &["صغر", "صغر الشاشه", "ابعد", "تصغير"]),
    ("reset zoom", &["الحجم الطبيعي", "رجع الحجم الطبيعي", "اعاده الحجم"]),
    ("find on page", &["ابحث في الصفحه", "بحث في الصفحه"]),
    ("press enter", &["اضغط انتر", "اضغط ادخال", "اضغط enter"]),
    ("press escape", &["اضغط اسكيب", "اضغط خروج", "اضغط escape", "الغي التحديد"]),
    ("volume up", &["ارفع الصوت", "علي الصوت", "زيد الصوت", "اعلي الصوت"]),
    ("volume down", &["اخفض الصوت", "وطي الصوت", "قلل الصوت", "نزل الصوت"]),
    ("mute", &["اكتم الصوت", "كتم الصوت", "صامت"]),
    ("next track", &["الاغنيه التاليه", "المقطع التالي", "شغل التالي"]),
    ("previous track", &["الاغنيه السابقه", "المقطع السابق", "شغل السابق"]),
    ("minimize window", &["صغر النافذه", "اخفي النافذه"]),
    ("maximize window", &["كبر النافذه", "ملء الشاشه", "النافذه بكامل الشاشه"]),
    ("page down", &["صفحه لاسفل", "الصفحه لاسفل"]),
    ("page up", &["صفحه لاعلي", "الصفحه لاعلي"]),
    (
        "scroll down",
        &["انزل", "انزل تحت", "انزل لتحت", "انزل لاسفل", "نزل تحت", "نزل لتحت", "انزل اكثر"],
    ),
    (
        "scroll down a bit",
        &["انزل شوي", "انزل شويه", "انزل قليلا", "انزل لتحت شوي", "انزل لتحت شويه", "نزل شوي", "نزل شويه"],
    ),
    (
        "scroll up",
        &["اطلع", "اطلع فوق", "اطلع لفوق", "اطلع لاعلي", "ارفع لفوق", "اطلع اكثر"],
    ),
    (
        "scroll up a bit",
        &["اطلع شوي", "اطلع شويه", "اطلع قليلا", "اطلع لفوق شوي", "اطلع لفوق شويه"],
    ),
    ("scroll left", &["اسحب يسار", "روح يسار"]),
    ("scroll right", &["اسحب يمين", "روح يمين"]),
    (
        "scroll to the top",
        &["اطلع للاعلي", "اطلع لاول الصفحه", "روح لاول الصفحه", "لاعلي الصفحه", "لاول الصفحه"],
    ),
    (
        "scroll to the bottom",
        &["انزل للاسفل", "انزل لاخر الصفحه", "روح لاخر الصفحه", "لاخر الصفحه", "لاسفل الصفحه"],
    ),
];

const SCROLL_VERBS: &[&str] = &["مرر", "حرك", "اسحب", "لف", "سكرول"];

const SCROLL: &[(&str, &[&str])] = &[
    ("scroll down", &["لاسفل", "لتحت", "تحت", "اسفل", "تحت اكثر"]),
    ("scroll down a bit", &["لاسفل قليلا", "لتحت شوي", "لتحت شويه", "شوي تحت"]),
    ("scroll up", &["لاعلي", "لفوق", "فوق", "اعلي", "فوق اكثر"]),
    ("scroll up a bit", &["لاعلي قليلا", "لفوق شوي", "لفوق شويه", "شوي فوق"]),
    ("scroll left", &["لليسار", "يسار"]),
    ("scroll right", &["لليمين", "يمين"]),
    ("scroll to the top", &["للبدايه", "لاول الصفحه", "لاعلي الصفحه"]),
    ("scroll to the bottom", &["للنهايه", "لاخر الصفحه", "لاسفل الصفحه"]),
];

const OPEN_VERBS: &[&str] = &[
    "افتح", "تفتح", "افتح لي", "تفتح لي", "شغل", "تشغل", "شغل لي", "ادخل علي", "ادخل الي", "ادخل", "اذهب الي", "روح علي", "روح الي",
];

const RETURN_VERBS: &[&str] = &[
    "ارجع الي", "ارجع علي", "ارجع ل", "انتقل الي", "انتقل علي", "حول علي", "حول الي",
];

const TARGETS: &[(&str, &[&str])] = &[
    ("calculator", &["الحاسبه", "اله حاسبه", "الاله الحاسبه", "حاسبه"]),
    ("notepad", &["المفكره", "النوت باد", "مفكره"]),
    ("explorer", &["الملفات", "مستكشف الملفات", "الفايندر", "فايندر"]),
    ("settings", &["الاعدادات", "اعدادات", "الضبط", "اعدادات النظام"]),
    ("terminal", &["الطرفيه", "التيرمنال", "تيرمنال", "موجه الاوامر"]),
    ("paint", &["الرسام", "بينت"]),
    ("blender", &["بلندر"]),
    ("spotify", &["سبوتيفاي"]),
    ("discord", &["ديسكورد"]),
    ("browser", &["المتصفح", "متصفح"]),
    ("downloads", &["التحميلات", "التنزيلات", "مجلد التحميلات", "مجلد التنزيلات"]),
    ("documents", &["المستندات", "مجلد المستندات"]),
    ("desktop", &["سطح المكتب"]),
    ("pictures", &["مجلد الصور"]),
    ("videos", &["مجلد الفيديو", "مجلد الفيديوهات"]),
    ("music", &["مجلد الموسيقي"]),
    ("youtube", &["يوتيوب", "اليوتيوب"]),
    ("google", &["جوجل", "غوغل", "قوقل"]),
    ("google docs", &["مستندات جوجل", "جوجل دوكس"]),
    ("google sheets", &["جداول جوجل", "جوجل شيتس"]),
    ("google slides", &["عروض جوجل", "جوجل سلايدز"]),
    ("google drive", &["جوجل درايف", "غوغل درايف"]),
    ("google calendar", &["تقويم جوجل"]),
    ("google maps", &["خرائط جوجل", "جوجل مابس"]),
    ("gmail", &["جيميل", "الجيميل"]),
    ("github", &["جيتهاب", "جيت هب", "غيت هب", "قيت هب"]),
    ("whatsapp", &["واتساب", "الواتساب", "واتس", "الواتس", "واتس اب"]),
    ("wikipedia", &["ويكيبيديا"]),
];

/// Openings that decide how the rest of the sentence relates to the running task. Longer ones first.
const LEADS: &[(&str, &str)] = &[
    ("بينما يتحمل", "while that loads"),
    ("علي ما يتحمل", "while that loads"),
    ("بينما يفتح", "while that loads"),
    ("في نفس الوقت", "in the meantime"),
    ("في هذه الاثناء", "in the meantime"),
    ("بعد ذلك", "and then"),
    ("وبعد ذلك", "and then"),
    ("وبعدين", "and then"),
    ("وبعدها", "and then"),
    ("بعدين", "then"),
    ("ثم", "then"),
    ("لا انتظر", "no wait"),
    ("لا استني", "no wait"),
    ("انتظر", "wait"),
    ("استني", "wait"),
    ("في الحقيقه", "actually"),
    ("فعليا", "actually"),
    ("بصراحه", "actually"),
    ("انسي هذا", "scratch that"),
    ("انسي ده", "scratch that"),
    ("الغي هذا", "scratch that"),
    ("الغي ده", "scratch that"),
    ("الغي", "cancel"),
    ("انسي", "forget"),
    ("لا تفعل", "don't do"),
    ("لا تسوي", "don't do"),
    ("لا تعمل", "don't do"),
    ("كنت اقصد", "i meant"),
    ("اقصد", "i mean"),
    ("قصدي", "i mean"),
    ("اجعله", "make it"),
    ("اجعلها", "make it"),
    ("خليه", "make it"),
    ("خليها", "make it"),
    ("سويه", "make it"),
    ("سويها", "make it"),
    ("غير", "change the"),
    ("بدل", "change the"),
    ("استخدم", "use"),
    ("الان", "now"),
    ("الحين", "now"),
    ("بدلا من ذلك", "instead"),
    ("بدل هذا", "instead"),
    ("ايضا", "also"),
    ("كمان", "also"),
    ("برضو", "also"),
    ("و", "and"),
    ("لكن", "but"),
    ("بس", "but"),
    ("مع", "with"),
    ("لا", "no"),
];

const FILLERS: &[&str] = &[
    "امم",
    "ام",
    "اه",
    "يعني",
    "طيب",
    "حسنا",
    "اسمع",
    "لو سمحت",
    "من فضلك",
    "رجاء",
    "بليز",
    "ممكن",
    "تقدر",
    "هل يمكنك",
    "معلش",
    "اوكي",
    "اوك",
    "تمام",
    "يلا",
];

const WEAK_WORDS: &[&str] = &[
    "و", "في", "من", "الي", "علي", "عن", "مع", "انا", "اريد", "ابغي", "عايز", "بدي", "ان", "هذا",
    "هذه", "ذلك", "هنا", "هناك", "لي", "له", "لها",
];

const BARE_VERBS: &[&str] = &[
    "افتح", "شغل", "اغلق", "سكر", "اقفل", "ارسم", "انشئ", "اضف", "اضغط", "انقر", "اكتب", "ادخل",
    "ابحث", "جد", "اعرض", "مرر", "اسحب", "انسخ", "الصق", "ارسل", "اجعل", "انتقل", "حدد", "ارجع",
    "غير",
];

fn has_arabic(s: &str) -> bool {
    s.chars().any(|c| matches!(c, '\u{0600}'..='\u{06FF}'))
}

fn is_arabic_diacritic(c: char) -> bool {
    matches!(c, '\u{064B}'..='\u{065F}' | '\u{0670}' | '\u{0640}')
}

/// Normalizes Arabic text for command matching: strips diacritics/tatweel, folds Alef variants,
/// Teh Marbuta, and Alef Maksura, and lowercases ASCII.
pub fn normalize(s: &str) -> String {
    let trimmed = s
        .trim()
        .trim_end_matches(['.', '!', '?', ',', '،', '؟', '…']);
    let mut out = String::with_capacity(trimmed.len());
    let mut prev_space = false;
    for ch in trimmed.chars() {
        if is_arabic_diacritic(ch) {
            continue;
        }
        let mapped = match ch {
            'أ' | 'إ' | 'آ' | 'ٱ' => 'ا',
            'ة' => 'ه',
            'ى' => 'ي',
            '،' => ',',
            '؟' => '?',
            c if c.is_ascii_uppercase() => c.to_ascii_lowercase(),
            c => c,
        };
        if mapped.is_whitespace() {
            if !prev_space && !out.is_empty() {
                out.push(' ');
                prev_space = true;
            }
        } else {
            out.push(mapped);
            prev_space = false;
        }
    }
    out.trim_end_matches([' ', '.', '!', '?', ',']).to_string()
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
    for tail in [" لو سمحت", " من فضلك", " رجاء", " بليز"] {
        if let Some(stripped) = text.strip_suffix(tail) {
            text = stripped.trim_end_matches([' ', ',']);
        }
    }
    text
}

fn lookup(table: &[(&'static str, &[&str])], text: &str) -> Option<&'static str> {
    table
        .iter()
        .find(|(_, forms)| forms.contains(&text))
        .map(|(english, _)| *english)
}

fn target(text: &str) -> Option<String> {
    let text = text.trim();
    if let Some(known) = lookup(TARGETS, text) {
        return Some(known.into());
    }
    let name = ["تطبيق ", "برنامج ", "موقع ", "مجلد "]
        .iter()
        .find_map(|p| text.strip_prefix(p))
        .unwrap_or(text);
    (!name.is_empty() && name.is_ascii() && !name.contains("://"))
        .then(|| name.to_owned())
        .or_else(|| lookup(TARGETS, name).map(Into::into))
}

/// The English command for a complete Arabic one: "افتح الحاسبة لو سمحت." -> "open calculator".
/// `None` when the text is not Arabic or not a known command.
pub fn command(raw: &str) -> Option<String> {
    if !has_arabic(raw) {
        return None;
    }
    let clean = normalize(raw)
        .replace(", لو سمحت,", "")
        .replace(" لو سمحت ", " ")
        .replace(", من فضلك,", "")
        .replace(" من فضلك ", " ");
    if let Some(english) = lookup(PHRASES, &clean) {
        return Some(english.into());
    }
    let text = without_fillers(&clean);
    if let Some(english) = lookup(PHRASES, text) {
        return Some(english.into());
    }
    if let Some(rest) = SCROLL_VERBS.iter().find_map(|v| after(text, v)) {
        let rest = rest.trim();
        let rest = rest.strip_prefix("الصفحه ").unwrap_or(rest);
        return lookup(SCROLL, rest).map(Into::into);
    }
    if let Some(rest) = RETURN_VERBS.iter().find_map(|v| after(text, v)) {
        return target(rest).map(|t| format!("go back to {t}"));
    }
    let rest = OPEN_VERBS.iter().find_map(|v| after(text, v))?.trim_start();
    let rest = rest.strip_prefix("لي ").unwrap_or(rest);
    target(rest).map(|t| format!("open {t}"))
}

/// Translate only the opening of a longer sentence: "خليها حمراء" -> "make it حمراء".
pub fn lead(raw: &str) -> Option<String> {
    if !has_arabic(raw) {
        return None;
    }
    let clean = normalize(raw);
    let text = without_fillers(&clean);
    // Arabic conjunction "و" is frequently attached directly to the next verb ("وافتح يوتيوب").
    if let Some(attached) = text.strip_prefix('و') {
        if let Some(tail) = OPEN_VERBS.iter().find_map(|v| after(attached, v)) {
            return Some(format!("and open{tail}"));
        }
    }
    let (rest, english) = LEADS
        .iter()
        .find_map(|(ar, en)| after(text, ar).map(|rest| (rest, *en)))?;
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

/// Words that carry no request of their own.
pub fn is_filler(word: &str) -> bool {
    if !has_arabic(word) {
        return false;
    }
    let word = normalize(word);
    FILLERS.contains(&word.as_str()) || WEAK_WORDS.contains(&word.as_str())
}

/// Verbs that need an object before there is anything to do.
pub fn is_bare_verb(word: &str) -> bool {
    if !has_arabic(word) {
        return false;
    }
    BARE_VERBS.contains(&normalize(word).as_str())
}

/// The speaker paused before naming the object.
pub fn is_unfinished(text: &str) -> bool {
    has_arabic(text)
        && text.split_whitespace().next_back().is_some_and(is_bare_verb)
        && command(text).is_none()
}

/// "افتح الإعدادات" may continue with "... المتصفح". Wait for the end of the phrase.
pub fn may_continue(raw: &str) -> bool {
    has_arabic(raw)
        && command(raw).is_some_and(|c| {
            ["settings", "documents", "downloads", "desktop"]
                .iter()
                .any(|t| c.ends_with(t))
        })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn complete_commands_map_to_known_english_ones() {
        for (ar, en) in [
            ("توقف.", "stop"),
            ("توقّف!", "stop"),
            ("خلاص!", "stop"),
            ("إلغاء", "cancel"),
            ("أفتح الحاسبة.", "open calculator"),
            ("افتح الحاسبة لو سمحت", "open calculator"),
            ("لو سمحت، افتح يوتيوب؟", "open youtube"),
            ("ممكن تفتح YouTube؟", "open youtube"),
            ("افتح YouTube.", "open youtube"),
            ("شغل Visual Studio Code", "open visual studio code"),
            ("افتح مجلد التحميلات", "open downloads"),
            ("أنزل لتحت.", "scroll down"),
            ("انزل شويه", "scroll down a bit"),
            ("اطلع لفوق", "scroll up"),
            ("مرر الصفحة لأسفل", "scroll down"),
            ("ارجع إلى YouTube", "go back to youtube"),
            ("تراجع عن آخر خطوة", "undo"),
            ("أغلق التبويب", "close tab"),
            ("ارفع الصوت", "volume up"),
        ] {
            assert_eq!(command(ar).as_deref(), Some(en), "{ar}");
        }
    }

    #[test]
    fn everything_else_is_left_to_the_model() {
        for text in [
            "stop",
            "open calculator",
            "",
            "ارسم بيت بسقف أحمر",
            "افتح فيديو عن القطط",
            "افتح إعدادات المتصفح",
            "افتح يوتيوب وابحث عن درس رستم",
            "افتح https://example.com/Path",
            "أغلق هذه النافذة",
        ] {
            assert_eq!(command(text), None, "{text}");
        }
    }

    #[test]
    fn openings_keep_the_rest_of_the_sentence() {
        for (ar, en) in [
            ("اجعلها حمراء", "make it حمراء"),
            ("خليها زرقاء", "make it زرقاء"),
            ("وافتح YouTube", "and open youtube"),
            ("وبعدين افتح البريد", "and then افتح البريد"),
            ("انسى هذا، افتح الرسام", "scratch that, افتح الرسام"),
            ("لا تغلق النافذة", "no تغلق النافذه"),
            ("انتظر، ليس هذا", "wait, ليس هذا"),
        ] {
            assert_eq!(lead(ar).as_deref(), Some(en), "{ar}");
        }
        assert_eq!(lead("بدأت اللعبة"), None);
        assert_eq!(lead("make it red"), None);
    }

    #[test]
    fn matching_is_far_below_one_audio_frame() {
        let text = "لو سمحت ارسم بيت كبير بسقف أحمر ونافذتين على اليمين";
        let start = std::time::Instant::now();
        for _ in 0..1_000 {
            assert!(interpret(std::hint::black_box(text)).is_none());
        }
        let each = start.elapsed() / 1_000;
        assert!(each < std::time::Duration::from_millis(1), "{each:?}");
    }

    #[test]
    fn incomplete_speech_waits_for_its_object() {
        assert!(is_filler("يعني") && is_filler("طيب") && !is_filler("الحاسبة") && !is_filler("um"));
        assert!(is_unfinished("ممكن ترسم... ارسم") && is_unfinished("افتح"));
        assert!(!is_unfinished("انسخ") && !is_unfinished("ارسم بيت"));
        assert!(may_continue("افتح الإعدادات.") && !may_continue("افتح الحاسبة."));
        assert!(!may_continue("open settings"));
    }
}

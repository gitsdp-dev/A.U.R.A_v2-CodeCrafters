//! Indonesian stop and cancel phrases, mapped onto the English ones the local matchers already know.
//!
//! Indonesian shares the Latin alphabet with English, so there is no script check like the one in
//! `russian`. Only a complete known phrase matches; everything else reaches the model unchanged.

/// "berhenti di halaman tiga" and "batalkan pesanan" are ordinary requests and must not match.
/// A bare "batalkan" is not a hard cancel because it is also how "batalkan pesanan" starts.
const PHRASES: &[(&str, &[&str])] = &[
    ("stop", &[
        "berhenti", "stop", "setop", "hentikan", "hentikan itu", "hentikan ini",
        "berhenti menggambar", "berhenti mengetik", "berhenti mengklik",
    ]),
    ("cancel", &["batal"]),
    ("stop everything", &["berhenti semua", "hentikan semua", "hentikan semuanya", "batalkan semua", "batalkan semuanya"]),
    ("wait", &["tunggu", "tunggu sebentar", "sebentar"]),
    ("scratch that", &["batalkan", "batalkan itu", "batalkan ini", "lupakan", "lupakan itu", "lupakan saja"]),
    ("never mind", &["tidak jadi", "nggak jadi", "enggak jadi", "gak jadi", "ga jadi"]),
    ("cancel previous task", &["batalkan tugas sebelumnya", "lupakan tugas sebelumnya"]),
];

const LEADING_FILLERS: &[&str] = &["oke", "eh", "tolong", "ayo", "sudah", "udah"];
const TRAILING_FILLERS: &[&str] = &["dong", "deh", "ya", "dulu", "sekarang", "tolong"];

/// The English command for a complete Indonesian one: "Oke, berhenti dulu ya." -> "stop".
/// `None` when the text is anything else, including plain English.
pub fn command(raw: &str) -> Option<&'static str> {
    let text = raw.to_lowercase();
    let mut words: Vec<&str> = text
        .split(|c: char| !c.is_alphanumeric())
        .filter(|w| !w.is_empty())
        .collect();
    // English matchers already handle a plain "stop" or "stop, stop".
    if words.iter().all(|w| *w == "stop") {
        return None;
    }
    // "Berhenti, berhenti!"
    words.dedup();
    let mut rest = words.as_slice();
    loop {
        let text = rest.join(" ");
        if let Some((english, _)) = PHRASES.iter().find(|(_, forms)| forms.contains(&text.as_str())) {
            return Some(*english);
        }
        rest = match rest {
            [first, tail @ ..] if LEADING_FILLERS.contains(first) => tail,
            [head @ .., last] if TRAILING_FILLERS.contains(last) => head,
            _ => return None,
        };
    }
}

const REFUSALS: &[&str] = &[
    "jangan", "tidak", "nggak", "enggak", "ngga", "gak", "ga", "tak", "bukan",
    "batal", "batalkan", "berhenti", "hentikan", "tolak",
];
const APPROVALS: &[&str] = &["ya", "iya", "oke", "setuju", "lanjut", "lanjutkan", "boleh", "silakan", "izinkan"];

/// The answer to a yes or no question. One refusal is enough, but an approval must contain nothing
/// else, because "ya" also ends ordinary sentences: "Itu apa ya?"
pub fn answer(raw: &str) -> Option<bool> {
    let text = raw.to_lowercase();
    let mut words = text.split(|c: char| !c.is_alphanumeric()).filter(|w| !w.is_empty()).peekable();
    words.peek()?;
    if words.clone().any(|w| REFUSALS.contains(&w)) {
        return Some(false);
    }
    words.all(|w| APPROVALS.contains(&w)).then_some(true)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_refusal_wins_and_an_approval_must_stand_alone() {
        for text in ["Jangan", "Oke, jangan", "Ya, jangan dikirim", "Tidak.", "Gak usah", "Batalkan saja"] {
            assert_eq!(answer(text), Some(false), "{text}");
        }
        for text in ["Ya", "Iya, lanjutkan.", "Oke, boleh", "Setuju"] {
            assert_eq!(answer(text), Some(true), "{text}");
        }
        for text in ["", "...", "Itu apa ya?", "Boleh lihat dulu", "Yes", "No"] {
            assert_eq!(answer(text), None, "{text}");
        }
    }

    #[test]
    fn stop_and_cancel_phrases_map_to_english() {
        for (id, en) in [
            ("Berhenti.", "stop"),
            ("Berhenti, berhenti!", "stop"),
            ("Oke, berhenti dulu ya.", "stop"),
            ("Tolong hentikan sekarang", "stop"),
            ("Stop dong", "stop"),
            ("Batal.", "cancel"),
            ("Hentikan semuanya", "stop everything"),
            ("Tunggu sebentar", "wait"),
            ("Batalkan.", "scratch that"),
            ("Gak jadi deh", "never mind"),
            ("Batalkan tugas sebelumnya", "cancel previous task"),
        ] {
            assert_eq!(command(id), Some(en), "{id}");
        }
    }

    #[test]
    fn other_requests_are_left_alone() {
        for text in [
            "",
            "Jangan berhenti",
            "Jangan tutup jendela ini",
            "Jangan batalkan",
            "Berhenti berlangganan channel ini",
            "Berhenti di halaman tiga",
            "Hentikan videonya",
            "Batalkan pesanan terakhir",
            "Buka YouTube",
            "Oke",
            "Ya",
            "Stop",
            "Stop, stop!",
            "Stop the music",
            "Cancel",
            "Wait",
            "Стоп",
        ] {
            assert_eq!(command(text), None, "{text}");
        }
    }
}

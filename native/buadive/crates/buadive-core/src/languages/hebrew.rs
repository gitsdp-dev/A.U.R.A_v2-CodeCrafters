//! Hebrew command phrases, mapped onto the English ones the local matchers already know.
//!
//! Every function ignores text without Hebrew letters, so other languages take the same path as before.
//! Spoken Hebrew asks with the future tense ("תפתח") more often than with the imperative ("פתח"), so both
//! are listed, for men and women. "And", "to" and "the" are written as part of the next word ("ותפתח",
//! "ליוטיוב", "המחשבון") and are taken off before a lookup.
//! Only matchers use the result. The model always receives the user's own words.

/// Phrases that mean the same thing as a whole utterance (see `words`).
/// A bare "בטל" is not a hard cancel: it is also how "בטל את ההזמנה" (cancel the order) starts.
const PHRASES: &[(&str, &[&str])] = &[
    ("stop", &[
        "עצור", "עצרי", "תעצור", "תעצרי", "לעצור", "עצור עכשיו", "תעצור עכשיו", "עצור רגע", "לא עצור", "די", "די כבר",
        "מספיק", "מספיק כבר", "סטופ", "הפסק", "תפסיק", "תפסיקי", "הפסיקי", "להפסיק", "תפסיק עכשיו", "תפסיק את זה",
    ]),
    ("cancel", &["ביטול"]),
    ("stop everything", &[
        "עצור הכל", "עצור את הכל", "תעצור הכל", "תעצור את הכל", "תעצרי הכל", "תעצרי את הכל", "תפסיק הכל",
        "תפסיק את הכל", "תפסיקי הכל", "תפסיקי את הכל", "בטל הכל", "בטל את הכל", "תבטל הכל", "תבטל את הכל",
        "תבטלי הכל", "תבטלי את הכל",
    ]),
    ("wait", &[
        "חכה", "חכי", "תחכה", "תחכי", "חכה רגע", "חכי רגע", "תחכה רגע", "תחכי רגע", "חכה שניה", "חכי שניה",
        "תחכה שניה", "תחכי שניה", "רגע", "רגע אחד", "שניה", "שניה אחת", "רק רגע", "רק שניה", "המתן", "המתיני",
        "לא רגע", "לא חכה",
    ]),
    ("scratch that", &[
        "בטל", "בטלי", "תבטל", "תבטלי", "בטל את זה", "בטלי את זה", "תבטל את זה", "תבטלי את זה", "שכח מזה",
        "שכחי מזה", "תשכח מזה", "תשכחי מזה", "עזוב את זה", "עזבי את זה", "תעזוב את זה", "תעזבי את זה",
        "רד מזה", "תרד מזה",
    ]),
    ("never mind", &["עזוב", "עזבי", "תעזוב", "תעזבי", "לא משנה", "לא חשוב", "לא צריך", "אין צורך", "עזוב לא משנה"]),
    ("cancel previous task", &[
        "בטל את המשימה הקודמת", "תבטל את המשימה הקודמת", "תבטלי את המשימה הקודמת", "שכח מהמשימה הקודמת",
        "תשכח מהמשימה הקודמת", "תשכחי מהמשימה הקודמת",
    ]),
    ("cancel first task", &[
        "בטל את המשימה הראשונה", "תבטל את המשימה הראשונה", "תבטלי את המשימה הראשונה", "תשכח מהמשימה הראשונה",
    ]),
    ("continue", &["המשך", "המשיכי", "תמשיך", "תמשיכי", "להמשיך", "תמשיך הלאה", "הלאה"]),
    ("yes", &["כן", "כן כן", "נכון"]),
    ("no", &["לא", "לא לא"]),
    ("okay", &["בסדר", "אוקיי", "אוקי", "אוקי דוקי", "טוב", "סבבה", "בסדר גמור"]),
    ("go back", &[
        "אחורה", "חזור", "חזרי", "תחזור", "תחזרי", "חזור אחורה", "חזרי אחורה", "תחזור אחורה", "תחזרי אחורה",
        "לך אחורה", "הדף הקודם", "העמוד הקודם", "חזור לדף הקודם", "תחזור לדף הקודם", "תחזרי לדף הקודם",
        "תחזור לעמוד הקודם",
    ]),
    ("go forward", &["קדימה בדף", "לך קדימה", "תתקדם", "הדף הבא", "העמוד הבא", "תעבור לדף הבא", "תעבור לעמוד הבא"]),
    ("refresh page", &[
        "רענן", "תרענן", "תרענני", "רענן את הדף", "תרענן את הדף", "תרענני את הדף", "רענן את העמוד", "תרענן את העמוד",
        "טען מחדש", "תטען מחדש", "תטען מחדש את הדף", "תטען את הדף מחדש", "ריענון", "רענון", "תעשה רענון", "תעשה ריענון",
    ]),
    ("close tab", &[
        "סגור לשונית", "סגור את הלשונית", "תסגור את הלשונית", "תסגרי את הלשונית", "סגור את הלשונית הזאת",
        "תסגור את הלשונית הזאת", "תסגור את הלשונית הזו", "סגור טאב", "סגור את הטאב", "תסגור טאב", "תסגור את הטאב",
        "תסגרי את הטאב", "תסגור את הטאב הזה", "תסגרי את הטאב הזה", "סגור את הכרטיסיה", "תסגור את הכרטיסיה",
        "תסגרי את הכרטיסיה",
    ]),
    ("new tab", &[
        "לשונית חדשה", "טאב חדש", "כרטיסיה חדשה", "פתח לשונית חדשה", "תפתח לשונית חדשה", "תפתחי לשונית חדשה",
        "פתח טאב חדש", "תפתח טאב חדש", "תפתחי טאב חדש", "פתח כרטיסיה חדשה", "תפתח כרטיסיה חדשה",
        "תפתחי כרטיסיה חדשה",
    ]),
    ("next tab", &[
        "הלשונית הבאה", "לשונית הבאה", "הטאב הבא", "טאב הבא", "עבור ללשונית הבאה", "תעבור ללשונית הבאה",
        "תעברי ללשונית הבאה", "עבור לטאב הבא", "תעבור לטאב הבא", "תעברי לטאב הבא", "תעבור לכרטיסיה הבאה",
    ]),
    ("previous tab", &[
        "הלשונית הקודמת", "לשונית קודמת", "הטאב הקודם", "טאב קודם", "עבור ללשונית הקודמת", "תעבור ללשונית הקודמת",
        "תחזור ללשונית הקודמת", "תחזרי ללשונית הקודמת", "תעבור לטאב הקודם", "תחזור לטאב הקודם", "תחזרי לטאב הקודם",
        "תחזור לכרטיסיה הקודמת",
    ]),
    ("reopen closed tab", &[
        "תפתח מחדש את הלשונית", "תפתח מחדש את הטאב", "תפתח את הלשונית שסגרתי", "תפתח את הטאב שסגרתי",
        "תפתחי את הטאב שסגרתי", "תפתחי את הלשונית שסגרתי", "תחזיר את הלשונית", "תחזיר את הטאב",
        "תחזיר את הטאב שסגרתי", "תחזיר את הלשונית שסגרתי",
    ]),
    ("undo", &[
        "בטל פעולה אחרונה", "בטל את הפעולה האחרונה", "תבטל את הפעולה האחרונה", "תבטלי את הפעולה האחרונה",
        "בטל את השינוי", "תבטל את השינוי", "תבטל את השינוי האחרון", "תחזור צעד אחורה", "צעד אחורה",
    ]),
    ("redo", &["בצע שוב", "תבצע שוב", "בצע שוב את הפעולה", "תחזיר את השינוי", "צעד קדימה"]),
    ("copy", &["העתק", "העתיקי", "תעתיק", "תעתיקי", "להעתיק", "תעתיק את זה", "תעתיקי את זה", "העתק את זה"]),
    ("paste", &["הדבק", "הדביקי", "תדביק", "תדביקי", "להדביק", "תדביק את זה", "תדביקי את זה", "תדביק פה", "תדביק כאן", "הדבק כאן"]),
    ("cut", &["גזור", "תגזור", "תגזרי", "גזור את זה", "תגזור את זה"]),
    ("select all", &[
        "בחר הכל", "בחר את הכל", "תבחר הכל", "תבחר את הכל", "תבחרי הכל", "תבחרי את הכל", "סמן הכל", "סמן את הכל",
        "תסמן הכל", "תסמן את הכל", "תסמני הכל", "תסמני את הכל",
    ]),
    ("save", &[
        "שמור", "שמרי", "תשמור", "תשמרי", "לשמור", "שמור את זה", "תשמור את זה", "תשמרי את זה", "שמור את הקובץ",
        "תשמור את הקובץ", "תשמרי את הקובץ", "תשמור את המסמך",
    ]),
    ("zoom in", &["זום אין", "תעשה זום אין", "תגדיל את התצוגה", "הגדל את התצוגה", "תתקרב", "תקרב"]),
    ("zoom out", &["זום אאוט", "תעשה זום אאוט", "תקטין את התצוגה", "הקטן את התצוגה", "תתרחק", "תרחיק"]),
    ("reset zoom", &["אפס זום", "תאפס את הזום", "תאפס זום", "זום רגיל", "גודל רגיל"]),
    ("find on page", &["חפש בדף", "תחפש בדף", "תחפשי בדף", "חיפוש בדף", "חפש בעמוד", "תחפש בעמוד"]),
    ("press enter", &["לחץ אנטר", "תלחץ אנטר", "תלחצי אנטר", "תלחץ על אנטר", "לחץ על אנטר", "תלחצי על אנטר", "תלחץ enter", "אנטר"]),
    ("press escape", &["לחץ אסקייפ", "תלחץ אסקייפ", "תלחצי אסקייפ", "תלחץ על אסקייפ", "תלחצי על אסקייפ", "תלחץ escape", "אסקייפ"]),
    ("volume up", &[
        "תגביר", "תגבירי", "הגבר", "תגביר את הווליום", "תגביר את הווליום קצת", "תגביר את הקול", "תגבירי את הקול",
        "תגביר את עוצמת הקול", "תגבירי את הווליום", "הגבר את הקול", "הגבר את עוצמת הקול", "יותר חזק",
    ]),
    ("volume down", &[
        "תנמיך", "תנמיכי", "הנמך", "תחליש", "תחלישי", "תנמיך את הווליום", "תנמיכי את הווליום", "תנמיך את הקול",
        "תנמיכי את הקול", "תנמיך את עוצמת הקול", "תחליש את הווליום", "תחלישי את הווליום", "תחליש את הקול",
        "הנמך את הקול", "הנמך את עוצמת הקול", "יותר חלש",
    ]),
    ("mute", &["השתק", "השתיקי", "תשתיק", "תשתיקי", "תשתיק את הקול", "השתק את הקול"]),
    ("next track", &["השיר הבא", "שיר הבא", "תעבור לשיר הבא", "תעברי לשיר הבא", "עבור לשיר הבא"]),
    ("previous track", &["השיר הקודם", "שיר קודם", "תחזור לשיר הקודם", "תחזרי לשיר הקודם", "חזור לשיר הקודם"]),
    ("minimize window", &["מזער", "תמזער", "תמזערי", "מזער את החלון", "תמזער את החלון", "תמזערי את החלון"]),
    ("maximize window", &["הגדל את החלון", "תגדיל את החלון", "תגדילי את החלון", "חלון מלא", "תגדיל למסך מלא"]),
    ("page down", &["דף למטה", "עמוד למטה"]),
    ("page up", &["דף למעלה", "עמוד למעלה"]),
    ("scroll down", &["תרד", "תרדי", "רד למטה", "למטה", "עוד למטה"]),
    ("scroll up", &["תעלה", "תעלי", "למעלה", "עוד למעלה"]),
];

const SCROLL_VERBS: &[&str] = &[
    "גלול", "גללי", "תגלול", "תגללי", "לגלול", "רד", "רדי", "תרד", "תרדי", "לרדת", "עלה", "עלי", "תעלה", "תעלי",
    "לעלות", "זוז", "תזוז", "תזוזי", "תזיז", "תזיזי", "סקרול", "לך", "לכי", "תלך", "תלכי",
];

const SCROLL: &[(&str, &[&str])] = &[
    ("scroll down", &["למטה", "מטה", "עוד למטה", "למטה עוד", "יותר למטה"]),
    ("scroll down a bit", &[
        "קצת למטה", "למטה קצת", "עוד קצת למטה", "למטה עוד קצת", "טיפה למטה", "למטה טיפה", "עוד טיפה למטה", "מעט למטה",
        "קצת", "עוד קצת",
    ]),
    ("scroll up", &["למעלה", "מעלה", "עוד למעלה", "למעלה עוד", "יותר למעלה"]),
    ("scroll up a bit", &[
        "קצת למעלה", "למעלה קצת", "עוד קצת למעלה", "למעלה עוד קצת", "טיפה למעלה", "למעלה טיפה", "עוד טיפה למעלה",
        "מעט למעלה",
    ]),
    ("scroll left", &["שמאלה", "לשמאל", "לצד שמאל"]),
    ("scroll right", &["ימינה", "לימין", "לצד ימין"]),
    ("scroll to the top", &[
        "להתחלה", "לתחילת הדף", "לתחילת העמוד", "להתחלה של הדף", "לראש הדף", "לראש העמוד", "עד למעלה", "הכי למעלה",
        "עד ההתחלה",
    ]),
    ("scroll to the bottom", &[
        "לסוף", "לסוף הדף", "לסוף העמוד", "לסוף של הדף", "לתחתית הדף", "לתחתית העמוד", "עד למטה", "הכי למטה", "עד הסוף",
    ]),
];

const OPEN_VERBS: &[&str] = &[
    "פתח", "פתחי", "תפתח", "תפתחי", "לפתוח", "הפעל", "הפעילי", "תפעיל", "תפעילי", "להפעיל", "כנס", "כנסי", "היכנס",
    "היכנסי", "תכנס", "תכנסי", "תיכנס", "תיכנסי", "להיכנס", "לך", "לכי", "תלך", "תלכי",
];

/// These need "to" before the name: "תחזור ליוטיוב".
const RETURN_VERBS: &[&str] = &[
    "חזור", "חזרי", "תחזור", "תחזרי", "לחזור", "עבור", "עברי", "תעבור", "תעברי", "לעבור",
];

/// Speech models trained on Hebrew write most brand names in Hebrew letters. Names are listed without
/// "the". "פתח מסמך" and "תפתח סרטון על חתולים" are requests for the model, so every name must be listed.
const TARGETS: &[(&str, &[&str])] = &[
    ("calculator", &["מחשבון"]),
    ("notepad", &["פנקס רשימות", "פנקס הרשימות", "נוטפד", "נוטפאד"]),
    ("explorer", &["סייר קבצים", "סייר הקבצים", "אקספלורר"]),
    ("settings", &["הגדרות", "הגדרות מערכת", "הגדרות המערכת", "הגדרות המחשב"]),
    ("terminal", &["טרמינל", "מסוף", "שורת הפקודה"]),
    ("paint", &["צייר", "פיינט"]),
    ("blender", &["בלנדר"]),
    ("spotify", &["ספוטיפיי", "ספוטיפי"]),
    ("discord", &["דיסקורד"]),
    ("browser", &["דפדפן"]),
    ("chrome", &["כרום", "גוגל כרום"]),
    ("firefox", &["פיירפוקס"]),
    ("edge", &["אדג'", "אדג"]),
    ("word", &["וורד"]),
    ("excel", &["אקסל"]),
    ("powerpoint", &["פאוורפוינט", "פאואר פוינט", "פאוור פוינט"]),
    ("outlook", &["אאוטלוק"]),
    ("telegram", &["טלגרם"]),
    ("steam", &["סטים"]),
    ("downloads", &["הורדות", "תיקיית ההורדות", "תיקיית הורדות"]),
    ("documents", &["מסמכים", "מסמכים שלי", "תיקיית המסמכים", "תיקיית מסמכים"]),
    ("desktop", &["שולחן עבודה", "שולחן העבודה"]),
    // "תפתח את התמונות" usually goes on: "... מאתמול". Require the word "folder" here.
    ("pictures", &["תיקיית התמונות", "תיקיית תמונות"]),
    ("videos", &["תיקיית הסרטונים", "תיקיית סרטונים", "תיקיית הווידאו"]),
    ("music", &["תיקיית המוזיקה", "תיקיית מוזיקה"]),
    ("youtube", &["יוטיוב", "יו טיוב"]),
    ("google", &["גוגל"]),
    ("google docs", &["גוגל דוקס", "מסמכי גוגל"]),
    ("google sheets", &["גוגל שיטס"]),
    ("google slides", &["גוגל סליידס"]),
    ("google drive", &["גוגל דרייב", "דרייב"]),
    ("google calendar", &["יומן גוגל", "גוגל קלנדר"]),
    ("google maps", &["גוגל מפס", "מפות גוגל"]),
    ("gmail", &["ג'ימייל", "גימייל", "ג'מייל", "ג'י מייל"]),
    ("github", &["גיטהאב", "גיט האב"]),
    ("whatsapp", &["וואטסאפ", "ווטסאפ", "ווצאפ", "וואצאפ", "וואטסאפ ווב"]),
    ("wikipedia", &["ויקיפדיה"]),
];

/// Openings that decide how the rest of the sentence relates to the running task. Longer ones first.
const LEADS: &[(&str, &str)] = &[
    ("בזמן שזה נטען", "while that loads"),
    ("עד שזה נטען", "while that loads"),
    ("עד שזה ייטען", "while that loads"),
    ("בזמן שזה עולה", "while that loads"),
    ("עד שזה יעלה", "while that loads"),
    ("בינתיים", "in the meantime"),
    ("ואחר כך", "and then"),
    ("ואחרי זה", "and then"),
    ("ולאחר מכן", "and then"),
    ("ואז", "and then"),
    ("אחר כך", "then"),
    ("אחרי זה", "then"),
    ("לאחר מכן", "then"),
    ("לא רגע", "no wait"),
    ("לא חכה", "no wait"),
    ("לא, רגע", "no, wait"),
    ("לא, חכה", "no, wait"),
    ("חכה רגע", "wait"),
    ("חכי רגע", "wait"),
    ("תחכה", "wait"),
    ("תחכי", "wait"),
    ("חכה", "wait"),
    ("חכי", "wait"),
    ("רגע", "wait"),
    ("שניה", "wait"),
    ("בעצם", "actually"),
    ("למעשה", "actually"),
    ("תשכח מזה", "scratch that"),
    ("תשכחי מזה", "scratch that"),
    ("שכח מזה", "scratch that"),
    ("שכחי מזה", "scratch that"),
    ("עזוב את זה", "scratch that"),
    ("עזבי את זה", "scratch that"),
    ("תעזוב את זה", "scratch that"),
    ("תעזבי את זה", "scratch that"),
    ("בטל את זה", "scratch that"),
    ("תבטל את זה", "scratch that"),
    ("תבטלי את זה", "scratch that"),
    ("עזוב", "never mind"),
    ("עזבי", "never mind"),
    ("בטל את", "cancel"),
    ("תבטל את", "cancel"),
    ("תבטלי את", "cancel"),
    ("תשכח", "forget"),
    ("תשכחי", "forget"),
    // "אל תסגור את החלון" must never turn into "close the window".
    ("אל", "don't"),
    ("התכוונתי", "i meant"),
    ("הכוונה שלי", "i mean"),
    ("אני מתכוון", "i mean"),
    ("אני מתכוונת", "i mean"),
    ("תעשה את זה", "make it"),
    ("תעשי את זה", "make it"),
    ("תעשה אותו", "make it"),
    ("תעשה אותה", "make it"),
    ("תעשי אותו", "make it"),
    ("תעשי אותה", "make it"),
    ("שיהיה", "make it"),
    ("שתהיה", "make it"),
    ("תשנה את", "change the"),
    ("תשני את", "change the"),
    ("שנה את", "change the"),
    ("תחליף את", "change the"),
    ("תחליפי את", "change the"),
    ("תשתמש ב", "use"),
    ("תשתמשי ב", "use"),
    ("עכשיו", "now"),
    ("במקום זה", "instead"),
    ("וגם", "also"),
    ("גם", "also"),
    ("אבל", "but"),
    ("עם", "with"),
    ("לא", "no"),
];

const FILLERS: &[&str] = &[
    "אממ", "אמממ", "אמ", "אה", "אהה", "אההה", "המ", "הממ", "נו", "היי", "הי", "שלום", "טוב", "אוקיי", "אוקי", "בסדר",
    "סבבה", "יאללה", "יאלה", "תקשיב", "תקשיבי", "תשמע", "תשמעי", "כאילו", "בעצם תוכל", "אתה יכול", "את יכולה", "אתה מוכן",
    "את מוכנה", "תוכל", "תוכלי", "אפשר", "אפשר בבקשה", "אני רוצה", "אני צריך", "אני צריכה", "בוא", "בואי", "אז", "אנא",
    "סליחה", "יכול", "יכולה",
];

/// Taken out wherever it stands in a command.
const PLEASE: &str = "בבקשה";

const WEAK_WORDS: &[&str] = &[
    PLEASE, "אתה", "את", "אני", "אנחנו", "רוצה", "צריך", "צריכה", "מוכן", "מוכנה", "של", "שלי", "עם", "על", "אל", "אם",
    "זה", "זאת", "זו", "הזה", "הזאת", "הזו", "לי", "לו", "לה", "פה", "כאן", "שם", "כי", "ש", "ו", "וגם", "יודע", "יודעת",
];

/// Verbs that need an object before there is anything to do.
const BARE_VERBS: &[&str] = &[
    "פתח", "פתחי", "תפתח", "תפתחי", "לפתוח", "הפעל", "תפעיל", "תפעילי", "כנס", "כנסי", "תכנס", "תכנסי", "תיכנס", "תיכנסי",
    "סגור", "סגרי", "תסגור", "תסגרי", "לסגור", "צייר", "ציירי", "תצייר", "תציירי", "לצייר", "צור", "תיצור", "תיצרי", "ליצור",
    "תכין", "תכיני", "תבנה", "תבני", "תעשה", "תעשי", "הוסף", "תוסיף", "תוסיפי", "להוסיף", "לחץ", "לחצי", "תלחץ", "תלחצי",
    "ללחוץ", "תקליק", "כתוב", "כתבי", "תכתוב", "תכתבי", "לכתוב", "תקליד", "תקלידי", "הקלד", "חפש", "חפשי", "תחפש", "תחפשי",
    "לחפש", "מצא", "תמצא", "תמצאי", "תראה", "תראי", "גלול", "גללי", "תגלול", "תגללי", "לגלול", "גרור", "תגרור", "תגררי",
    "שלח", "שלחי", "תשלח", "תשלחי", "לשלוח", "נגן", "תנגן", "תנגני", "עבור", "תעבור", "תעברי", "תשנה", "תשני", "תחליף",
    "תחליפי", "מחק", "תמחק", "תמחקי", "למחוק", "תזיז", "תזיזי", "תשים", "תשימי", "תצבע", "תצבעי", "תקרא", "תקראי",
];

pub fn has_hebrew(s: &str) -> bool {
    s.chars().any(|c| matches!(c, 'א'..='ת'))
}

/// Vowel points, cantillation and the invisible direction marks that right-to-left interfaces add to labels.
fn is_mark(c: char) -> bool {
    matches!(c, '\u{0591}'..='\u{05BD}' | '\u{05BF}' | '\u{05C1}' | '\u{05C2}' | '\u{05C4}' | '\u{05C5}' | '\u{05C7}'
        | '\u{200E}' | '\u{200F}' | '\u{061C}' | '\u{202A}'..='\u{202E}' | '\u{2066}'..='\u{2069}')
}

/// Text without points and direction marks, with Hebrew punctuation replaced by its ASCII form.
/// Other scripts pass through, so labels in any language can go through it.
pub fn plain(s: &str) -> String {
    s.chars()
        .filter(|c| !is_mark(*c))
        .map(|c| match c {
            '\u{05BE}' => '-',          // maqaf
            '\u{05F3}' | '’' => '\'',   // geresh
            '\u{05F4}' | '“' | '”' => '"', // gershayim
            '\u{00A0}' => ' ',
            c => c,
        })
        .collect()
}

/// `plain`, lower case, single spaces, one spelling for words that have two, and no closing punctuation.
pub fn normalize(s: &str) -> String {
    let clean = plain(s).to_lowercase();
    clean
        .split_whitespace()
        .map(|word| word.replace("שנייה", "שניה").replace("כרטיסייה", "כרטיסיה").replace("אוקיי", "אוקי").replace("הכול", "הכל"))
        .collect::<Vec<_>>()
        .join(" ")
        .trim_end_matches([' ', '.', '!', '?', ',', '…'])
        .to_owned()
}

/// Whether the text says not to do something: "אל תפתח", "לא לפתוח", "בלי לסגור".
/// "אל" before anything but a verb means "to", as in "לך אל יוטיוב".
pub fn is_negated(raw: &str) -> bool {
    let text = plain(raw);
    let mut words = text.split(|c: char| !c.is_alphanumeric()).filter(|w| !w.is_empty()).peekable();
    while let Some(word) = words.next() {
        match word {
            "לא" | "ולא" | "שלא" | "בלי" | "ובלי" | "אסור" => return true,
            "אל" | "ואל" | "שאל" if words.peek().is_some_and(|next| next.starts_with('ת')) => return true,
            _ => {}
        }
    }
    false
}

#[test]
fn negation_is_a_whole_word_before_a_verb() {
    for text in ["אל תעצור", "בבקשה אַל תִּפתח Google", "לא, תסגור", "תפתח search ואל תסגור", "בלי לשמור"] {
        assert!(is_negated(text), "{text}");
    }
    for text in ["תעצור", "לך אל YouTube", "תפתח את לאומי", "תחפש אלבום", "don't stop", ""] {
        assert!(!is_negated(text), "{text}");
    }
}

/// The request after "Hey Dive" written in Hebrew letters. Empty when that is all that was said.
pub fn hey_dive(transcript: &str) -> Option<String> {
    let text = plain(transcript);
    let separator = |c: char| c.is_whitespace() || matches!(c, ',' | '.' | '!' | '?' | ':' | '-');
    let (greeting, rest) = text.trim().split_once(separator)?;
    let rest = rest.trim_start_matches(separator);
    let (name, request) = rest.split_once(separator).unwrap_or((rest, ""));
    (matches!(greeting, "היי" | "הי" | "הייי") && matches!(name, "דייב" | "דיב" | "דאיב" | "דייוו" | "דייבב"))
        .then(|| request.trim_start_matches(separator).to_owned())
}

#[test]
fn wake_phrase_needs_the_greeting_and_the_whole_name() {
    assert_eq!(hey_dive("היי דייב!").as_deref(), Some(""));
    assert_eq!(hey_dive("היי, דייב, תפתח את המחשבון.").as_deref(), Some("תפתח את המחשבון."));
    for text in ["דייב", "היי דייבים", "אמרתי היי דייב", "היי דוד", "היי"] {
        assert_eq!(hey_dive(text), None, "{text}");
    }
}

/// `rest` of `text` after the whole word or phrase `prefix`.
fn after<'a>(text: &'a str, prefix: &str) -> Option<&'a str> {
    text.strip_prefix(prefix)
        .filter(|rest| !rest.starts_with(|c: char| c.is_alphanumeric() || c == '\''))
}

fn without_fillers(mut text: &str) -> &str {
    while let Some(rest) = FILLERS.iter().chain([&PLEASE]).find_map(|f| after(text, f)) {
        let rest = rest.trim_start_matches([' ', ',', '.', '-', '?', '!']);
        if rest.is_empty() {
            break;
        }
        text = rest;
    }
    text
}

/// The words of a command, without punctuation, "please" and repeats ("עצור, עצור!").
fn words(raw: &str) -> String {
    let clean = normalize(raw).replace([',', '!', '?', ';', '…'], " ");
    let mut words: Vec<&str> = clean
        .split_whitespace()
        .map(|w| w.trim_end_matches('.'))
        .filter(|w| !w.is_empty() && *w != PLEASE)
        .collect();
    words.dedup();
    words.join(" ")
}

fn lookup(table: &[(&'static str, &[&str])], text: &str) -> Option<&'static str> {
    table
        .iter()
        .find(|(_, forms)| forms.contains(&text))
        .map(|(english, _)| *english)
}

/// "לי את המחשבון" -> "המחשבון"
fn object(text: &str) -> &str {
    let mut text = text.trim_start();
    for word in ["לי", "לנו", "שוב", "את"] {
        text = after(text, word).map_or(text, str::trim_start);
    }
    text
}

/// "ליוטיוב", "ל-YouTube" and "אל יוטיוב" -> the name without "to".
fn destination(text: &str) -> Option<&str> {
    let text = text.trim_start();
    after(text, "אל")
        .or_else(|| text.strip_prefix('ל'))
        .map(|rest| rest.trim_start_matches(['-', ' ']))
        .filter(|rest| !rest.is_empty())
}

fn target(text: &str) -> Option<String> {
    let mut name = text.trim();
    if let Some(known) = lookup(TARGETS, name) {
        return Some(known.into());
    }
    for word in ["האפליקציה", "אפליקציית", "אפליקציה", "התוכנה", "תוכנת", "תוכנה", "האתר של", "האתר", "אתר"] {
        if let Some(rest) = after(name, word) {
            name = rest.trim_start();
            break;
        }
    }
    let bare = name.strip_prefix('ה').map(|rest| rest.trim_start_matches('-'));
    for name in [Some(name), bare].into_iter().flatten().filter(|n| !n.is_empty()) {
        if let Some(known) = lookup(TARGETS, name) {
            return Some(known.into());
        }
        if name.is_ascii() && !name.contains("://") {
            return Some(name.to_owned());
        }
    }
    None
}

/// The English command for a complete Hebrew one: "תפתח את המחשבון בבקשה." -> "open calculator".
/// `None` when the text is not Hebrew or not a known command.
pub fn command(raw: &str) -> Option<String> {
    if !has_hebrew(raw) {
        return None;
    }
    let clean = words(raw);
    if let Some(english) = lookup(PHRASES, &clean) {
        return Some(english.into());
    }
    let text = without_fillers(&clean);
    if let Some(english) = lookup(PHRASES, text) {
        return Some(english.into());
    }
    if let Some(rest) = SCROLL_VERBS.iter().find_map(|v| after(text, v)) {
        let rest = object(rest);
        let rest = ["הדף", "העמוד", "המסך"].iter().find_map(|p| after(rest, p)).unwrap_or(rest).trim();
        if let Some(english) = lookup(SCROLL, rest) {
            // "תעלה קצת" goes up.
            let up = english == "scroll down a bit" && !rest.contains("למטה") && text.contains("על");
            return Some(if up { "scroll up a bit" } else { english }.into());
        }
    }
    if let Some(rest) = RETURN_VERBS.iter().find_map(|v| after(text, v)) {
        return destination(rest).and_then(target).map(|t| format!("go back to {t}"));
    }
    let rest = object(OPEN_VERBS.iter().find_map(|v| after(text, v))?);
    target(rest)
        .or_else(|| destination(rest).and_then(target))
        .map(|t| format!("open {t}"))
}

fn first_word(text: &str) -> &str {
    text.split([' ', ',', '.', '?', '!']).next().unwrap_or(text)
}

/// "And" is written as part of the next word. Only known verbs count, because "וידאו" and "ורוד" start with
/// the same letter.
fn joined_verb(text: &str) -> Option<&str> {
    let rest = text.strip_prefix('ו')?;
    let verb = first_word(rest);
    (BARE_VERBS.contains(&verb) || OPEN_VERBS.contains(&verb) || SCROLL_VERBS.contains(&verb)).then_some(rest)
}

/// Splits "תפתח יוטיוב ותחפש שיר" before the second verb. Both parts keep the user's own words.
pub fn split_clause(raw: &str) -> Option<(&str, &str)> {
    raw.match_indices(" ו").find_map(|(at, _)| {
        let tail = &raw[at + 1..];
        joined_verb(tail).map(|rest| (&raw[..at], rest))
    })
}

/// Translate only the opening of a longer sentence: "תעשה אותו אדום" -> "make it אדום".
pub fn lead(raw: &str) -> Option<String> {
    if !has_hebrew(raw) {
        return None;
    }
    let clean = normalize(raw);
    let text = without_fillers(&clean);
    let open = |text: &str| {
        let rest = OPEN_VERBS.iter().find_map(|v| after(text, v))?;
        let name = object(rest);
        Some(format!("open {}", target(name).unwrap_or_else(|| name.to_owned())).trim_end().to_owned())
    };
    if let Some(rest) = joined_verb(text) {
        return Some(format!("and {}", open(rest).unwrap_or_else(|| rest.to_owned())));
    }
    // "לא לסגור את החלון" is "don't close the window".
    if let Some(rest) = after(text, "לא").map(str::trim_start) {
        if first_word(rest).starts_with('ל') && BARE_VERBS.contains(&first_word(rest)) {
            return Some(format!("don't {rest}"));
        }
    }
    let (rest, english) = LEADS.iter().find_map(|(hebrew, english)| {
        // "ב" is part of the next word.
        let rest = if hebrew.ends_with(" ב") { text.strip_prefix(hebrew) } else { after(text, hebrew) }?;
        Some((rest, *english))
    })?;
    if english == "also" {
        if let Some(command) = open(rest.trim_start()) {
            return Some(format!("also {command}"));
        }
    }
    let gap = if rest.is_empty() || rest.starts_with([' ', ',', '.', '?', '!', '-']) { "" } else { " " };
    Some(format!("{english}{gap}{rest}"))
}

/// The command, or failing that the sentence with a translated opening.
pub fn interpret(raw: &str) -> Option<String> {
    command(raw).or_else(|| lead(raw))
}

/// Phrases that steer the task itself, so they are never text to type.
pub fn is_control(raw: &str) -> bool {
    command(raw).is_some_and(|c| {
        matches!(c.as_str(), "stop" | "cancel" | "stop everything" | "wait" | "scratch that" | "never mind"
            | "cancel previous task" | "cancel first task")
    })
}

/// Words that carry no request of their own.
pub fn is_filler(word: &str) -> bool {
    if !has_hebrew(word) {
        return false;
    }
    let word = normalize(word);
    FILLERS.contains(&word.as_str()) || WEAK_WORDS.contains(&word.as_str())
}

/// Verbs that need an object before there is anything to do.
pub fn is_bare_verb(word: &str) -> bool {
    has_hebrew(word) && BARE_VERBS.contains(&normalize(word).as_str())
}

/// The speaker paused before naming the object: "תפתח", "תפתח את".
pub fn is_unfinished(text: &str) -> bool {
    if !has_hebrew(text) {
        return false;
    }
    let clean = words(text);
    let words: Vec<&str> = clean.split(' ').collect();
    let Some((last, before)) = words.split_last() else {
        return false;
    };
    let waiting = BARE_VERBS.contains(last)
        || (["את", "לי", "על", "עם", "של"].contains(last) && before.iter().any(|w| BARE_VERBS.contains(w)));
    waiting && command(text).is_none()
}

/// "תפתח את ההגדרות" may continue with "... של הדפדפן". Wait for the end of the phrase.
pub fn may_continue(raw: &str) -> bool {
    has_hebrew(raw)
        && command(raw).is_some_and(|c| {
            ["settings", "documents", "downloads", "desktop"].iter().any(|t| c.ends_with(t))
        })
}

const REFUSALS: &[&str] = &[
    "לא", "אל", "די", "עצור", "עצרי", "תעצור", "תעצרי", "סטופ", "תפסיק", "תפסיקי", "הפסק", "ביטול", "בטל", "בטלי", "תבטל",
    "תבטלי", "חכה", "חכי", "תחכה", "תחכי", "רגע", "שניה", "עזוב", "עזבי", "תעזוב", "תעזבי", "מסרב", "מסרבת", "סירוב",
    "דחה", "תדחה", "תדחי", "אסור", "עדיף", "no", "stop", "cancel", "don't", "deny",
];
const APPROVALS: &[&str] = &[
    "כן", "אישור", "מאשר", "מאשרת", "אשר", "אשרי", "תאשר", "תאשרי", "מאושר", "בסדר", "אוקי", "סבבה", "בטח", "ברור", "קדימה",
    "יאללה", "המשך", "המשיכי", "תמשיך", "תמשיכי", "נכון", "ok", "okay", "yes",
];
/// Allowed next to an approval, but not an answer on their own.
const POLITE: &[&str] = &[
    PLEASE, "תודה", "רבה", "אני", "גמור", "את", "זה", "שלח", "שלחי", "תשלח", "תשלחי", "תעשה", "תעשי", "מחק", "תמחק", "תמחקי",
    "אותו", "אותה", "טוב", "אה", "עכשיו",
];

/// A spoken answer to a confirmation: `Some(false)` as soon as anything in it refuses, `Some(true)` only when
/// every word belongs to an approval. Anything else is not an answer.
pub fn answer(raw: &str) -> Option<bool> {
    if !has_hebrew(raw) {
        return None;
    }
    let clean = normalize(raw);
    let words: Vec<&str> = clean
        .split(|c: char| !c.is_alphanumeric() && c != '\'')
        .filter(|w| !w.is_empty())
        .collect();
    if words.iter().any(|w| REFUSALS.contains(w)) {
        return Some(false);
    }
    // "כן?" asks something back.
    let question = raw.trim_end().ends_with('?');
    (!question
        && words.iter().any(|w| APPROVALS.contains(w))
        && words.iter().all(|w| APPROVALS.contains(w) || POLITE.contains(w)))
    .then_some(true)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn complete_commands_map_to_known_english_ones() {
        for (he, en) in [
            ("עצור.", "stop"),
            ("עצור, עצור!", "stop"),
            ("עֲצוֹר", "stop"),
            ("די!", "stop"),
            ("תפסיקי בבקשה", "stop"),
            ("ביטול", "cancel"),
            ("תעצור את הכול", "stop everything"),
            ("שנייה", "wait"),
            ("תפתח את המחשבון.", "open calculator"),
            ("תפתחי מחשבון בבקשה", "open calculator"),
            ("בבקשה, תפתח לי את המחשבון", "open calculator"),
            ("אתה יכול לפתוח את יוטיוב?", "open youtube"),
            ("אפשר לפתוח יוטיוב בבקשה?", "open youtube"),
            ("היי, תיכנס ליוטיוב", "open youtube"),
            ("תפתח את YouTube.", "open youtube"),
            ("תפתח את ה-Chrome", "open chrome"),
            ("פתח Visual Studio Code", "open visual studio code"),
            ("תפתח ג׳ימייל", "open gmail"),
            ("תפתח את תיקיית ההורדות", "open downloads"),
            ("תפתח את ההגדרות", "open settings"),
            ("תפתח את האפליקציה ספוטיפיי", "open spotify"),
            ("תגלול למטה.", "scroll down"),
            ("תגלול את הדף למטה", "scroll down"),
            ("תרדי קצת למטה", "scroll down a bit"),
            ("תרד עוד קצת", "scroll down a bit"),
            ("תעלה עוד קצת", "scroll up a bit"),
            ("תגללי למעלה", "scroll up"),
            ("תגלול לסוף הדף", "scroll to the bottom"),
            ("תעלה לתחילת הדף", "scroll to the top"),
            ("תחזור ל-YouTube", "go back to youtube"),
            ("תעבור לכרום", "go back to chrome"),
            ("תעבור ללשונית הבאה", "next tab"),
            ("תסגור את הלשונית", "close tab"),
            ("תפתח כרטיסייה חדשה", "new tab"),
            ("תבטל את הפעולה האחרונה", "undo"),
            ("תגביר את הווליום", "volume up"),
        ] {
            assert_eq!(command(he).as_deref(), Some(en), "{he}");
        }
    }

    #[test]
    fn everything_else_is_left_to_the_model() {
        for text in [
            "stop",
            "open calculator",
            "",
            "توقف",
            "תצייר בית עם גג אדום",
            "תפתח סרטון על חתולים",
            "תפתח את הגדרות הדפדפן",
            "תפתח את התמונות",
            "תפתח יוטיוב ותחפש שיעור גיטרה",
            "תפתח https://example.com/Path",
            "תסגור את החלון הזה",
            "אל תעצור",
            "אל תפתח את המחשבון",
            "לא לפתוח את המחשבון",
            "תפסיק את המוזיקה",
            "תבטל את ההזמנה",
            "תחזור על זה",
            "די יפה",
            "תעלה את הקובץ לדרייב",
        ] {
            assert_eq!(command(text), None, "{text}");
        }
    }

    #[test]
    fn openings_keep_the_rest_of_the_sentence() {
        for (he, en) in [
            ("תעשה אותו אדום", "make it אדום"),
            ("ותפתח YouTube", "and open youtube"),
            ("ותוסיף ארובה", "and תוסיף ארובה"),
            ("ואז תפתח את המייל", "and then תפתח את המייל"),
            ("וגם תפתח את בלנדר", "also open blender"),
            ("תשכח מזה, תפתח צייר", "scratch that, תפתח צייר"),
            ("אל תסגור את החלון", "don't תסגור את החלון"),
            ("לא לסגור את החלון", "don't לסגור את החלון"),
            ("רגע, לא זה", "wait, לא זה"),
            ("בעצם, תשתמש בכרום", "actually, תשתמש בכרום"),
            ("תשתמש בכרום", "use כרום"),
        ] {
            assert_eq!(lead(he).as_deref(), Some(en), "{he}");
        }
        for text in ["וידאו חדש", "ורוד", "אלבום חדש", "עמוד הבית", "make it red"] {
            assert_eq!(lead(text), None, "{text}");
        }
    }

    #[test]
    fn a_joined_and_splits_only_before_a_verb() {
        assert_eq!(split_clause("תפתח יוטיוב ותחפש שיר"), Some(("תפתח יוטיוב", "תחפש שיר")));
        assert_eq!(split_clause("תצייר בית ועץ"), None);
        assert_eq!(split_clause("תפתח את וורד"), None);
        assert_eq!(split_clause("open youtube and search"), None);
    }

    #[test]
    fn incomplete_speech_waits_for_its_object() {
        assert!(is_filler("כאילו") && is_filler("אתה") && !is_filler("מחשבון") && !is_filler("um"));
        assert!(is_unfinished("תפתח") && is_unfinished("תפתח את") && is_unfinished("אתה יכול לצייר"));
        assert!(!is_unfinished("תעתיק") && !is_unfinished("תצייר בית") && !is_unfinished("open"));
        assert!(may_continue("תפתח את ההגדרות.") && !may_continue("תפתח מחשבון.") && !may_continue("open settings"));
    }

    #[test]
    fn only_a_clear_yes_approves() {
        for no in ["לא", "לא, תודה", "כן, לא", "אוקיי, לא", "אל תשלח", "רגע", "בטל", "ממש לא", "okay לא", "לֹא"] {
            assert_eq!(answer(no), Some(false), "{no}");
        }
        for yes in ["כן", "כן.", "כן, תשלח", "כן בבקשה", "בסדר גמור", "אוקיי", "מאשרת", "כן okay"] {
            assert_eq!(answer(yes), Some(true), "{yes}");
        }
        for unclear in ["מה זה?", "כן?", "תשלח הודעה", "תשלח", "מה זה okay", "כן אבל למי", "yes", ""] {
            assert_eq!(answer(unclear), None, "{unclear}");
        }
    }

    #[test]
    fn points_and_direction_marks_are_removed() {
        assert_eq!(plain("\u{200F}שָׁלוֹם\u{200E}"), "שלום");
        assert_eq!(plain("Șterge"), "Șterge");
        assert_eq!(normalize("אי־מייל!"), "אי-מייל");
    }

    #[test]
    fn matching_is_far_below_one_audio_frame() {
        let text = "בבקשה תצייר בית גדול עם גג אדום ושני חלונות בצד ימין";
        let start = std::time::Instant::now();
        for _ in 0..1_000 {
            assert!(interpret(std::hint::black_box(text)).is_none());
        }
        let each = start.elapsed() / 1_000;
        assert!(each < std::time::Duration::from_millis(1), "{each:?}");
    }
}

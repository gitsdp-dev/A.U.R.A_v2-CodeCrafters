//! French command phrases, mapped onto the English ones the local matchers already know, and the
//! French labels of controls that send, publish, buy, move money or delete.
//!
//! French shares its alphabet and many words with English ("stop", "pause", "page"), so a command
//! must match a known phrase completely. Phrases are stored without accents, and an apostrophe or a
//! hyphen counts as a space, because speech models and people write both in several ways.
//! Only matchers use the result. The model always receives the user's own words.

/// Phrases that mean the same thing as a whole utterance. The first verb is in the imperative:
/// `imperative` brings "fermer l'onglet", "fermez l'onglet" and "que tu fermes l'onglet" here.
const PHRASES: &[(&str, &[&str])] = &[
    ("stop", &[
        "arrete", "arret", "arrete toi", "arretez vous", "arrete ca", "arrete tout de suite", "arrete la",
        "stoppe", "stoppe ca", "stop arrete", "ca suffit", "c est bon arrete", "halte", "arrete de dessiner", "arrete d ecrire",
        "arrete de cliquer", "arrete de taper", "ne dessine plus", "n ecris plus", "ne clique plus",
        "ne touche plus a rien", "touche plus a rien",
    ]),
    ("cancel", &["annuler", "annulation"]),
    ("stop everything", &["arrete tout", "annule tout", "stop tout", "stoppe tout", "laisse tout tomber"]),
    ("wait", &[
        "attends", "attends un peu", "attends une seconde", "attends deux secondes", "attends une minute", "attends deux minutes",
        "attends un instant", "attends un moment", "attends d abord", "attends voir", "attends moi", "une seconde", "deux secondes",
        "une minute", "deux minutes", "un instant", "un moment", "patiente", "patiente un peu",
    ]),
    // A bare "annule" is not a hard cancel: it is also how "annule la commande" starts.
    ("scratch that", &[
        "annule", "annule ca", "laisse tomber", "laisse tomber ca", "laisse ca", "oublie", "oublie ca", "oublie ce que j ai dit",
        "abandonne", "abandonne ca",
    ]),
    ("never mind", &[
        "laisse", "peu importe", "c est pas grave", "ce n est pas grave", "pas grave", "tant pis", "pas la peine", "plus besoin",
        "c est plus la peine", "ce n est plus la peine", "c est bon laisse",
    ]),
    ("cancel previous task", &["annule la tache precedente", "annule la derniere tache", "oublie la tache precedente", "oublie la derniere tache"]),
    ("cancel first task", &["annule la premiere tache", "oublie la premiere tache"]),
    ("continue", &["continue", "vas y", "allez y", "vas y continue", "continue comme ca", "poursuis"]),
    ("yes", &["oui", "ouais", "c est ca", "oui c est ca", "oui vas y"]),
    ("no", &["non", "nan"]),
    ("okay", &["d accord", "ca marche", "c est bon", "ca va", "tres bien", "entendu"]),
    ("go back", &[
        "retour", "retour en arriere", "reviens", "reviens en arriere", "retourne en arriere", "page precedente",
        "reviens a la page precedente", "retourne a la page precedente", "recule",
    ]),
    ("go forward", &["avance d une page", "va en avant"]),
    ("refresh page", &["actualise", "actualise la page", "recharge la page", "rafraichis", "rafraichis la page"]),
    ("close tab", &["ferme l onglet", "ferme cet onglet", "ferme l onglet actuel", "ferme la page", "ferme cette page"]),
    ("new tab", &["nouvel onglet", "un nouvel onglet", "ouvre un nouvel onglet", "ouvre un onglet", "ouvre un autre onglet"]),
    ("next tab", &["onglet suivant", "l onglet suivant", "va a l onglet suivant", "passe a l onglet suivant", "change d onglet"]),
    ("previous tab", &[
        "onglet precedent", "l onglet precedent", "va a l onglet precedent", "passe a l onglet precedent",
        "reviens a l onglet precedent", "retourne a l onglet precedent",
    ]),
    ("reopen closed tab", &["rouvre l onglet", "rouvre l onglet ferme", "rouvre le dernier onglet", "rouvre le dernier onglet ferme"]),
    ("undo", &["annule la derniere action", "annule l action", "annule la modification", "annule la derniere modification", "defais ca"]),
    // "Refais ça" asks for the whole task again, so it is not here.
    ("redo", &["retablis", "retablis ca", "retablis l action"]),
    ("copy", &["copie", "copie ca", "copie le", "copie la selection", "copie le texte"]),
    ("paste", &["colle", "colle ca", "colle le", "colle ici", "colle le ici", "colle ca ici", "colle le texte"]),
    ("cut", &["coupe ca", "coupe le texte", "coupe la selection"]),
    ("select all", &["selectionne tout", "tout selectionner", "selectionne tout le texte", "selectionne toute la page"]),
    ("save", &[
        "enregistre", "enregistre ca", "enregistre le fichier", "enregistre le document", "sauvegarde", "sauvegarde ca",
        "sauvegarde le fichier", "sauvegarde le document",
    ]),
    ("zoom in", &["zoome", "zoome un peu", "zoom avant", "fais un zoom", "agrandis la page"]),
    ("zoom out", &["dezoome", "dezoome un peu", "zoom arriere"]),
    ("reset zoom", &["zoom normal", "taille normale", "remets le zoom normal", "remets le zoom a 100"]),
    ("find on page", &["cherche dans la page", "recherche dans la page", "cherche sur la page", "recherche sur la page"]),
    ("press enter", &["appuie sur entree", "appuie sur la touche entree", "tape entree", "tape sur entree", "fais entree", "clique sur entree"]),
    ("press escape", &["appuie sur echap", "appuie sur la touche echap", "appuie sur escape", "fais echap", "echap"]),
    ("volume up", &[
        "plus fort", "un peu plus fort", "monte le son", "monte un peu le son", "monte le volume", "monte un peu le volume",
        "augmente le son", "augmente un peu le son", "augmente le volume", "augmente un peu le volume", "mets plus fort",
        "mets le son plus fort",
    ]),
    ("volume down", &[
        "moins fort", "un peu moins fort", "baisse le son", "baisse un peu le son", "baisse le volume", "baisse un peu le volume",
        "diminue le son", "diminue un peu le son", "diminue le volume", "diminue un peu le volume", "mets moins fort",
        "mets le son moins fort",
    ]),
    ("mute", &["coupe le son", "enleve le son", "mets en sourdine", "mets la video en sourdine"]),
    ("unmute", &["remets le son", "reactive le son"]),
    ("pause", &["mets en pause", "mets pause", "mets sur pause", "fais pause", "mets la video en pause", "mets la musique en pause"]),
    ("play", &["enleve la pause", "reprends la lecture", "relance la video", "relance la musique", "remets la video", "remets la musique"]),
    ("fullscreen", &["plein ecran", "mets en plein ecran", "mets la video en plein ecran", "passe en plein ecran"]),
    ("exit fullscreen", &["quitte le plein ecran", "enleve le plein ecran", "sors du plein ecran"]),
    // In West Africa a "son" is also a song.
    ("next track", &[
        "musique suivante", "chanson suivante", "morceau suivant", "titre suivant", "piste suivante", "son suivant",
        "passe a la musique suivante", "passe a la chanson suivante", "change de musique", "change de chanson", "change de son",
    ]),
    ("previous track", &[
        "musique precedente", "chanson precedente", "morceau precedent", "titre precedent", "piste precedente", "son precedent",
    ]),
    ("minimize window", &["reduis la fenetre", "minimise la fenetre", "minimise"]),
    ("maximize window", &[
        "agrandis la fenetre", "maximise la fenetre", "maximise", "mets la fenetre en grand", "mets la fenetre en plein ecran",
    ]),
    ("page down", &["descends d une page", "une page plus bas", "une page vers le bas"]),
    ("page up", &["remonte d une page", "monte d une page", "une page plus haut", "une page vers le haut"]),
    ("scroll down", &[
        "descends", "descends encore", "descends la page", "descends plus bas", "plus bas", "encore plus bas", "vers le bas",
        "continue de descendre", "continue a descendre",
    ]),
    ("scroll down a bit", &[
        "descends un peu", "descends un peu plus", "descends encore un peu", "descends un peu la page", "descends legerement",
        "un peu plus bas",
    ]),
    ("scroll up", &[
        "monte", "monte encore", "monte la page", "monte plus haut", "remonte", "remonte encore", "remonte la page",
        "remonte plus haut", "plus haut", "encore plus haut", "vers le haut", "continue de monter", "continue a monter",
        "continue de remonter", "continue a remonter",
    ]),
    ("scroll up a bit", &[
        "monte un peu", "monte encore un peu", "monte un peu la page", "remonte un peu", "remonte un peu plus",
        "remonte encore un peu", "remonte un peu la page", "remonte legerement", "un peu plus haut",
    ]),
    ("scroll to the top", &[
        "tout en haut", "en haut de la page", "va en haut", "va tout en haut", "va en haut de la page", "va au debut",
        "va au debut de la page", "monte en haut", "monte tout en haut", "monte jusqu en haut", "remonte en haut",
        "remonte tout en haut", "remonte jusqu en haut", "remonte en haut de la page", "remonte au debut",
        "remonte au debut de la page", "reviens en haut", "reviens tout en haut", "reviens en haut de la page", "reviens au debut",
        "reviens au debut de la page", "retourne en haut", "retourne en haut de la page", "retourne au debut",
    ]),
    ("scroll to the bottom", &[
        "tout en bas", "en bas de la page", "va en bas", "va tout en bas", "va en bas de la page", "va a la fin",
        "va a la fin de la page", "descends en bas", "descends tout en bas", "descends jusqu en bas", "descends en bas de la page",
        "descends a la fin", "descends jusqu a la fin", "descends jusqu a la fin de la page",
    ]),
];

const SCROLL_VERBS: &[&str] = &[
    "fais defiler la page", "fait defiler la page", "fais defiler l ecran", "fais defiler", "fait defiler", "defile la page", "defile",
    "scrolle la page", "scrolle", "scroll", "glisse",
];

const SCROLL: &[(&str, &[&str])] = &[
    ("scroll down", &["vers le bas", "en bas", "plus bas", "encore vers le bas", "encore plus bas", "encore en bas", "bas"]),
    ("scroll down a bit", &[
        "un peu vers le bas", "un peu en bas", "un peu plus bas", "vers le bas un peu", "legerement vers le bas",
    ]),
    ("scroll up", &["vers le haut", "en haut", "plus haut", "encore vers le haut", "encore plus haut", "encore en haut", "haut"]),
    ("scroll up a bit", &[
        "un peu vers le haut", "un peu en haut", "un peu plus haut", "vers le haut un peu", "legerement vers le haut",
    ]),
    ("scroll left", &["vers la gauche", "a gauche", "sur la gauche"]),
    ("scroll right", &["vers la droite", "a droite", "sur la droite"]),
    ("scroll to the top", &["tout en haut", "jusqu en haut", "jusqu au debut", "jusqu en haut de la page"]),
    ("scroll to the bottom", &["tout en bas", "jusqu en bas", "jusqu a la fin", "jusqu en bas de la page"]),
];

const OPEN_VERBS: &[&str] = &["ouvre", "ouvre moi", "lance", "lance moi", "demarre", "va sur", "va dans", "affiche"];

const RETURN_VERBS: &[&str] = &[
    "reviens sur", "reviens a", "reviens dans", "reviens au", "retourne sur", "retourne a", "retourne dans", "retourne au", "bascule sur",
    "passe sur", "repasse sur",
];

/// "ouvre le document" and "ouvre la vidéo de chats" are requests for the model, so every name must
/// be listed. Articles and "l'application" are removed before the lookup.
const TARGETS: &[(&str, &[&str])] = &[
    ("calculator", &["calculatrice", "calculette", "calculator"]),
    ("notepad", &["bloc notes", "bloc note", "blocnotes", "notepad"]),
    ("explorer", &["explorateur de fichiers", "explorateur de fichier", "explorateur windows", "explorateur", "gestionnaire de fichiers", "explorer"]),
    ("settings", &["parametres", "parametre", "parametres windows", "parametres de windows", "reglages", "reglages windows"]),
    ("terminal", &["terminal"]),
    ("powershell", &["powershell"]),
    ("paint", &["paint"]),
    ("blender", &["blender"]),
    ("spotify", &["spotify"]),
    ("discord", &["discord"]),
    ("browser", &["navigateur", "navigateur web", "navigateur internet"]),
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
    ("visual studio code", &["visual studio code", "vs code", "vscode"]),
    ("downloads", &["telechargements", "telechargement", "dossier telechargements", "dossier telechargement", "dossier des telechargements", "downloads"]),
    ("documents", &["documents", "dossier documents"]),
    ("desktop", &["bureau", "dossier bureau"]),
    // "ouvre les images" usually goes on: "... d'hier". Require the word "dossier" here.
    ("pictures", &["dossier images", "dossier photos"]),
    ("videos", &["dossier videos"]),
    ("music", &["dossier musique"]),
    ("youtube", &["youtube", "you tube"]),
    ("google", &["google"]),
    ("google docs", &["google docs", "google doc"]),
    ("google sheets", &["google sheets"]),
    ("google slides", &["google slides"]),
    ("google drive", &["google drive"]),
    ("google calendar", &["google agenda", "agenda google", "google calendar"]),
    ("google maps", &["google maps"]),
    ("gmail", &["gmail"]),
    ("github", &["github", "git hub"]),
    ("linkedin", &["linkedin", "linked in"]),
    ("whatsapp", &["whatsapp", "whats app", "watsapp"]),
    ("wikipedia", &["wikipedia"]),
    ("facebook", &["facebook"]),
    ("instagram", &["instagram", "insta"]),
    ("tiktok", &["tiktok", "tik tok"]),
    ("netflix", &["netflix"]),
    ("chatgpt", &["chatgpt", "chat gpt"]),
    ("claude", &["claude"]),
    ("gemini", &["gemini"]),
];

const SEARCH_VERBS: &[&str] = &["cherche moi", "cherche", "recherche", "trouve moi", "trouve"];
const PLAY_VERBS: &[&str] = &["mets moi", "mets", "joue moi", "joue", "lance moi", "lance", "fais jouer", "ecoute", "regarde"];
const ON_YOUTUBE: &[&str] = &["sur youtube", "dans youtube", "sur you tube"];
const ON_THE_WEB: &[&str] = &["sur google", "dans google", "sur internet", "sur le web", "sur le net"];

/// Openings that decide how the rest of the sentence relates to the running task. Longer ones first.
/// Hyphens matter here: "mets-le en rouge" is "make it red", but "mets le son" is "turn on the sound".
const LEADS: &[(&str, &str)] = &[
    ("pendant que ca charge", "while that loads"),
    ("le temps que ca charge", "while that loads"),
    ("pendant ce temps", "in the meantime"),
    ("en attendant", "in the meantime"),
    ("et ensuite", "and then"),
    ("et apres ca", "and then"),
    ("et apres", "and then"),
    ("et puis", "and then"),
    ("apres ca", "and then"),
    ("ensuite", "then"),
    ("puis", "then"),
    ("non, attends", "no, wait"),
    ("non attends", "no wait"),
    ("attends", "wait"),
    ("attendez", "wait"),
    ("en fait", "actually"),
    ("finalement", "actually"),
    ("laisse tomber", "scratch that"),
    ("laisse ca", "scratch that"),
    ("oublie ca", "scratch that"),
    ("annule ca", "scratch that"),
    ("oublie", "forget"),
    ("annule", "cancel"),
    ("pas ca", "not that"),
    ("ne fais pas ca", "don't do that"),
    ("fais pas ca", "don't do that"),
    // "Non, rouge" corrects the task. "Ne ferme pas la fenêtre" must never lose its negation.
    ("non,", "no,"),
    ("non", "no"),
    ("ne", "don't"),
    ("n'", "don't "),
    ("je voulais dire", "i meant"),
    ("je veux dire", "i mean"),
    ("je parlais de", "i meant"),
    ("je parle de", "i mean"),
    ("fais-le", "make it"),
    ("fais-la", "make it"),
    ("fais-les", "make it"),
    ("mets-le", "make it"),
    ("mets-la", "make it"),
    ("mets-les", "make it"),
    ("rends-le", "make it"),
    ("rends-la", "make it"),
    ("change le", "change the"),
    ("change la", "change the"),
    ("change les", "change the"),
    ("change l'", "change the "),
    ("modifie", "change the"),
    ("utilise", "use"),
    ("a la place", "instead"),
    ("plutot", "instead"),
    ("maintenant", "now"),
    ("ajoute aussi", "also add"),
    ("dessine aussi", "also draw"),
    ("mets aussi", "also put"),
    ("aussi", "also"),
    ("et", "and"),
    ("mais", "but"),
    ("avec", "with"),
];

/// Openings that are also words in other languages.
const SHARED_LEADS: &[&str] = &["et", "mais", "avec", "non", "non,", "ne", "n'", "puis"];

/// "Tu peux", "s'il te plaît" and what people say while they think. "Faut" is a common way to ask
/// in West Africa: "faut ouvrir YouTube".
const FILLERS: &[&str] = &[
    "euh", "heu", "bon", "bah", "ben", "alors", "donc", "voila", "allez", "eh", "he", "hey", "ecoute", "dis moi", "dis", "tiens",
    "ok", "okay", "d accord", "maintenant", "bonjour", "bonsoir", "salut", "coucou", "merci de", "s il te plait", "s il vous plait",
    "stp", "svp", "est ce que tu peux", "est ce que tu pourrais", "est ce que vous pouvez", "est ce que", "tu peux", "peux tu",
    "tu pourrais", "pourrais tu", "vous pouvez", "pouvez vous", "pourriez vous", "tu veux bien", "veux tu", "il faut que tu",
    "faut que tu", "il faut", "faut", "je veux que tu", "je voudrais que tu", "j aimerais que tu", "je veux", "je voudrais",
    "j aimerais", "m", "me", "nous", "essaie de", "essaie d", "essaye de", "essaye d", "essaies de", "essayer de", "va juste", "juste",
];

/// Said after a request. "Quoi" and "là" end many spoken sentences.
const TRAILERS: &[&str] = &[
    "s il te plait", "s il vous plait", "stp", "svp", "merci", "maintenant", "tout de suite", "vite", "rapidement", "pour moi",
    "hein", "quoi", "la", "d abord", "un coup",
];

/// Only words that are not English words or names. "Ben" and "me" would swallow "call Ben" and "me".
const WEAK_WORDS: &[&str] = &[
    "euh", "heu", "bah", "alors", "donc", "voila", "allez", "ecoute", "peux", "pourrais", "pourrait", "pouvez", "veux", "voudrais",
    "aimerais", "faut", "stp", "svp", "plait", "sil", "tu", "je", "que", "essaie", "essaye",
];

const BARE_VERBS: &[&str] = &[
    "ouvre", "ferme", "demarre", "dessine", "cree", "construis", "ajoute", "appuie", "clique", "ecris", "saisis", "cherche", "recherche",
    "trouve", "mets", "joue", "montre", "affiche", "defile", "envoie", "fais", "va", "choisis", "selectionne", "modifie", "supprime",
    "efface", "deplace", "lis", "renomme", "telecharge", "installe", "remplace", "reponds",
];

/// The same, but also English words: "what should I change" is a complete English request.
const SHARED_VERBS: &[&str] = &["lance", "tape", "change", "execute"];

/// A pause after one of these comes before the object: "Dessine une... maison".
const DANGLING: &[&str] = &[
    "un", "une", "des", "du", "de", "d", "le", "la", "les", "l", "sur", "dans", "a", "au", "aux", "avec", "pour", "mon", "ma", "mes", "moi",
];

/// Common words that show a sentence is French.
const MARKERS: &[&str] = &[
    "le", "les", "une", "des", "est", "sur", "dans", "pas", "ca", "cette", "ces", "ce", "mon", "ma", "mes", "ton", "ta", "tes", "moi",
    "toi", "je", "tu", "il", "elle", "nous", "vous", "qui", "aussi", "ensuite", "apres", "bouton", "fenetre", "fichier", "onglet",
    "rouge", "bleu", "bleue", "vert", "verte", "jaune", "noir", "noire", "blanc", "blanche", "grand", "grande", "petit", "petite",
    "deux", "trois", "premier", "premiere", "dernier", "derniere", "autre",
];

/// Regular verbs in the imperative. "Fermer", "fermes" and "fermez" differ from "ferme" by one letter.
const REGULAR: &[&str] = &[
    "ferme", "monte", "remonte", "arrete", "stoppe", "copie", "colle", "coupe", "enregistre", "sauvegarde", "lance", "relance",
    "demarre", "retourne", "actualise", "recharge", "augmente", "baisse", "diminue", "selectionne", "annule", "passe", "repasse",
    "bascule", "cherche", "recherche", "trouve", "joue", "regarde", "montre", "affiche", "tape", "clique", "zoome", "dezoome",
    "defile", "scrolle", "minimise", "maximise", "change", "quitte", "reactive", "continue", "laisse", "oublie", "recule", "avance",
    "ajoute", "dessine", "supprime", "efface", "telecharge", "installe", "patiente", "abandonne",
];

const IRREGULAR: &[(&str, &[&str])] = &[
    ("ouvre", &["ouvrir", "ouvres", "ouvrez"]),
    ("rouvre", &["rouvrir", "rouvres", "rouvrez"]),
    ("descends", &["descendre", "descend", "descendez", "descendes"]),
    ("va", &["aller", "vas", "allez", "ailles"]),
    ("mets", &["mettre", "met", "mettez", "mettes"]),
    ("remets", &["remettre", "remet", "remettez", "remettes"]),
    ("fais", &["faire", "faites", "fasses"]),
    ("reviens", &["revenir", "revient", "revenez", "reviennes"]),
    ("attends", &["attendre", "attend", "attendez", "attendes"]),
    ("reduis", &["reduire", "reduit", "reduisez", "reduises"]),
    ("agrandis", &["agrandir", "agrandit", "agrandissez", "agrandisses"]),
    ("rafraichis", &["rafraichir", "rafraichit", "rafraichissez", "rafraichisses"]),
    ("retablis", &["retablir", "retablit", "retablissez"]),
    ("reprends", &["reprendre", "reprend", "reprenez", "reprennes"]),
    ("enleve", &["enlever", "enleves", "enlevez"]),
    ("appuie", &["appuyer", "appuies", "appuyez"]),
    ("defais", &["defaire", "defaites"]),
    ("sors", &["sortir", "sort", "sortez"]),
    ("ecris", &["ecrire", "ecrit", "ecrivez", "ecrives"]),
    ("envoie", &["envoyer", "envoies", "envoyez"]),
];

/// Lower case, without accents, with plain apostrophes and spaces.
pub fn fold(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        match fold_char(c) {
            'œ' => out.push_str("oe"),
            // Combining accents, for text stored in decomposed form.
            '\u{300}'..='\u{36f}' => {}
            c => out.push(c),
        }
    }
    out
}

/// One character for one, so a position in the folded text is also a position in the original.
fn fold_char(c: char) -> char {
    match c.to_lowercase().next().unwrap_or(c) {
        'à' | 'â' | 'ä' => 'a',
        'é' | 'è' | 'ê' | 'ë' => 'e',
        'î' | 'ï' => 'i',
        'ô' | 'ö' => 'o',
        'ù' | 'û' | 'ü' => 'u',
        'ç' => 'c',
        '’' | 'ʼ' => '\'',
        '‑' | '–' => '-',
        '\u{a0}' | '\u{202f}' => ' ',
        c => c,
    }
}

fn words(folded: &str) -> Vec<&str> {
    folded.split(|c: char| !c.is_alphanumeric()).filter(|w| !w.is_empty()).collect()
}

/// `rest` of `text` after the whole word or phrase `prefix`.
fn after<'a>(text: &'a str, prefix: &str) -> Option<&'a str> {
    text.strip_prefix(prefix).filter(|rest| !rest.starts_with(|c: char| c.is_alphanumeric() || c == '-'))
}

/// Remove polite words around a request, but never the whole request.
fn without_fillers(mut text: &str) -> &str {
    loop {
        let before = text;
        if let Some(rest) = FILLERS.iter().filter_map(|f| after(text, f)).map(str::trim_start).min_by_key(|r| r.len()) {
            if !rest.is_empty() {
                text = rest;
            }
        }
        for tail in TRAILERS {
            if let Some(rest) = text.strip_suffix(tail).and_then(|r| r.strip_suffix(' ')) {
                text = rest;
            }
        }
        if text == before {
            return text;
        }
    }
}

/// The imperative of a verb, so "tu peux fermer l'onglet" and "fermez l'onglet" read as "ferme l'onglet".
fn imperative(word: &str) -> &str {
    if let Some((verb, _)) = IRREGULAR.iter().find(|(_, forms)| forms.contains(&word)) {
        return verb;
    }
    match word.strip_suffix(['r', 's', 'z']) {
        Some(stem) if REGULAR.contains(&stem) => stem,
        _ => word,
    }
}

/// "ouvre moi le navigateur" once the first verb is in the imperative.
fn normalized(text: &str) -> String {
    let (first, rest) = text.split_once(' ').unwrap_or((text, ""));
    let verb = imperative(first);
    if rest.is_empty() { verb.to_owned() } else { format!("{verb} {rest}") }
}

fn needs_object(word: &str) -> bool {
    let verb = imperative(word);
    BARE_VERBS.contains(&verb) || SHARED_VERBS.contains(&verb)
}

fn lookup(table: &[(&'static str, &[&str])], text: &str) -> Option<&'static str> {
    table.iter().find(|(_, forms)| forms.contains(&text)).map(|(english, _)| *english)
}

fn without_article(text: &str) -> &str {
    let mut text = text.trim();
    for group in [
        &["le ", "la ", "les ", "l ", "mon ", "ma ", "mes "][..],
        &["application ", "appli ", "app ", "logiciel ", "programme ", "site de ", "site "][..],
    ] {
        text = group.iter().find_map(|p| text.strip_prefix(p)).unwrap_or(text);
    }
    text
}

fn target(text: &str) -> Option<&'static str> {
    lookup(TARGETS, without_article(text))
}

/// "jumia.ci" keeps its dots. Leave full URLs alone: their case matters.
fn web_address(raw: &str) -> Option<String> {
    let last = raw.split_whitespace().next_back()?.trim_end_matches(['.', '!', '?', ',', '…']);
    let (name, end) = last.rsplit_once('.')?;
    let valid = |s: &str| !s.is_empty() && s.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '.'));
    (valid(name) && (2..=6).contains(&end.len()) && end.chars().all(|c| c.is_ascii_alphabetic()))
        .then(|| last.to_ascii_lowercase())
}

/// The request in folded words, without polite words, its first verb in the imperative.
fn request(raw: &str) -> String {
    let folded = fold(raw);
    let mut all = words(&folded);
    // "Arrête, arrête !"
    all.dedup();
    normalized(without_fillers(&all.join(" ")))
}

/// The English command for a complete French one: "Ouvre la calculatrice, s'il te plaît." -> "open calculator".
/// `None` when the text is not French or not a known command.
pub fn command(raw: &str) -> Option<String> {
    let folded = fold(raw);
    let mut all = words(&folded);
    all.dedup();
    // Whole phrases first, because "d'accord" and "c'est bon arrête" contain fillers.
    if let Some(english) = lookup(PHRASES, &all.join(" ")) {
        return Some(english.into());
    }
    let text = request(raw);
    if let Some(english) = lookup(PHRASES, &text) {
        return Some(english.into());
    }
    if let Some(english) = SCROLL_VERBS.iter().find_map(|v| lookup(SCROLL, after(&text, v)?.trim_start())) {
        return Some(english.into());
    }
    if let Some(name) = RETURN_VERBS.iter().find_map(|v| target(after(&text, v)?)) {
        return Some(format!("go back to {name}"));
    }
    if let Some(name) = OPEN_VERBS.iter().find_map(|v| target(after(&text, v)?)) {
        return Some(format!("open {name}"));
    }
    if let Some(address) = web_address(raw) {
        // Nothing else may stand between the verb and the address.
        let spoken = words(&address).join(" ");
        if OPEN_VERBS.iter().any(|v| after(&text, v).is_some_and(|rest| without_article(rest) == spoken)) {
            return Some(format!("open {address}"));
        }
    }
    search(raw)
}

/// "Cherche des vidéos de chats sur YouTube" -> "search youtube for vidéos de chats".
/// The words to look for keep the user's own spelling.
fn search(raw: &str) -> Option<String> {
    let raw = raw.trim().trim_end_matches(['.', '!', '?', '…', ' ', '\u{a0}', '\u{202f}']);
    let letters: Vec<char> = raw.chars().collect();
    // Same length as `letters`, with apostrophes and hyphens as spaces.
    let plain: String = letters.iter().map(|c| match fold_char(*c) { '\'' | '-' | ',' => ' ', c => c }).collect();
    if plain.contains(['\n', '"', '«', '“']) || plain.len() > 160 {
        return None;
    }
    let mut plain = plain.as_str();
    while let Some(rest) = TRAILERS.iter().find_map(|t| plain.strip_suffix(t)?.strip_suffix(' ')) {
        plain = rest.trim_end();
    }
    let letters = &letters[..plain.chars().count()];
    let mut start = 0;
    loop {
        let rest = plain_from(plain, start);
        let spaces = rest.len() - rest.trim_start().len();
        let text = rest.trim_start();
        let filler = FILLERS.iter().filter(|f| after(text, f).is_some()).map(|f| f.chars().count()).max();
        start += spaces + filler.unwrap_or(0);
        if filler.is_none() {
            break;
        }
    }
    let text = plain_from(plain, start);
    let (first, _) = text.split_once(' ')?;
    let verb = imperative(first);
    // "ouvre youtube et cherche ..."
    if matches!(verb, "ouvre" | "va" | "lance") {
        for (site, english) in [("youtube", "search youtube for "), ("google", "search google for ")] {
            for link in ["et cherche", "et recherche", "et tape", "puis cherche", "pour chercher", "et chercher", "et rechercher"] {
                for lead in ["", "sur ", "moi "] {
                    let opening = format!("{first} {lead}{site} {link} ");
                    if text.starts_with(&opening) {
                        return query(letters, start + opening.chars().count(), letters.len()).map(|q| format!("{english}{q}"));
                    }
                }
            }
        }
        if verb != "lance" {
            return None;
        }
    }
    let shift = first.chars().count() as isize - verb.chars().count() as isize;
    let said = normalized(text);
    let find = |verbs: &[&str]| verbs.iter().find(|v| after(&said, v).is_some())
        .map(|v| (start as isize + v.chars().count() as isize + shift) as usize);
    let end = |places: &[&str]| places.iter().find_map(|p| plain.strip_suffix(p))
        .filter(|head| head.ends_with(' ')).map(|head| head.chars().count());
    let opening = |from: usize, places: &[&str]| {
        let rest = plain_from(plain, from).trim_start();
        let skipped = plain_from(plain, from).chars().count() - rest.chars().count();
        places.iter().find(|p| after(rest, p).is_some()).map(|p| from + skipped + p.chars().count())
    };
    if let Some(from) = find(SEARCH_VERBS) {
        for (places, english) in [(ON_YOUTUBE, "search youtube for "), (ON_THE_WEB, "search google for ")] {
            let span = opening(from, places).map(|from| (from, letters.len())).or_else(|| end(places).map(|to| (from, to)));
            if let Some((from, to)) = span {
                return query(letters, from, to).map(|q| format!("{english}{q}"));
            }
        }
        return None;
    }
    let from = find(PLAY_VERBS)?;
    query(letters, from, end(ON_YOUTUBE)?).map(|q| format!("play {q} on youtube"))
}

/// `text` without its first `skip` characters.
fn plain_from(text: &str, skip: usize) -> &str {
    text.char_indices().nth(skip).map_or("", |(i, _)| &text[i..])
}

/// The words to look for, or `None` when they hold another request ("... et ouvre la première").
fn query(letters: &[char], from: usize, to: usize) -> Option<String> {
    let text: String = letters.get(from..to)?.iter().collect();
    let mut text = text.trim().trim_matches(|c: char| matches!(c, ',' | ':' | ' ')).to_owned();
    for article in ["des ", "une ", "un ", "du "] {
        if fold(&text).starts_with(article) {
            text = text.chars().skip(article.chars().count()).collect();
            break;
        }
    }
    let folded = fold(&text);
    let all = words(&folded);
    let goes_on = all.windows(2).any(|w| matches!(w[0], "et" | "puis" | "ensuite") && needs_object(w[1]));
    let vague = matches!(folded.as_str(), "ca" | "la video" | "videos" | "video" | "musique" | "la musique" | "le son" | "quelque chose");
    (text.chars().count() >= 2 && all.len() <= 12 && !goes_on && !vague).then_some(text)
}

/// "Ouvre PyCharm": the name of a program that is not in `TARGETS`, for a lookup among the installed
/// ones. The caller must ignore it when no program has this name.
pub fn program_name(raw: &str) -> Option<String> {
    const NOT_A_NAME: &[&str] = &[
        "un", "une", "des", "du", "de", "d", "et", "puis", "sur", "dans", "avec", "pour", "ce", "cet", "cette", "ces", "le", "la", "les",
        "dernier", "derniere", "premier", "premiere", "nouveau", "nouvelle", "fichier", "document", "video", "photo", "mail", "message",
        "lien", "page", "onglet", "fenetre", "dossier", "menu", "porte", "suite", "autre", "tout", "ca",
    ];
    let text = request(raw);
    let rest = ["ouvre moi", "ouvre", "lance moi", "lance", "demarre"].iter().find_map(|v| after(&text, v))?;
    let name = without_article(rest);
    let parts = words(name);
    ((1..=3).contains(&parts.len()) && name.len() >= 4 && !parts.iter().any(|w| NOT_A_NAME.contains(w))).then(|| name.to_owned())
}

/// Whether the whole text stops, pauses or drops the task. "D'accord" and "Oui" can be a dictated reply.
pub fn is_control(raw: &str) -> bool {
    command(raw).is_some_and(|c| {
        matches!(c.as_str(), "stop" | "cancel" | "stop everything" | "wait" | "scratch that" | "never mind"
            | "cancel previous task" | "cancel first task")
    })
}

/// "Merci beaucoup", "Parfait": courtesy that must not interrupt or extend a running task.
pub fn is_thanks(raw: &str) -> bool {
    let folded = fold(raw);
    let text = words(&folded).join(" ");
    matches!(without_fillers(&text), "merci" | "merci beaucoup" | "merci bien" | "merci a toi" | "je te remercie" | "parfait" | "genial"
        | "super" | "excellent" | "nickel" | "impeccable" | "bravo" | "bien joue" | "c est parfait" | "c est super"
        | "c est genial" | "c est bien" | "tres bien" | "beau travail" | "bon travail")
}

/// A task that deletes something must not be resumed on its own after an interruption.
pub fn is_destructive(goal: &str) -> bool {
    let folded = fold(goal);
    let all = words(&folded);
    all.iter().any(|w| matches!(imperative(w), "supprime" | "efface" | "desinstalle") || matches!(*w, "desinstaller" | "suppression"))
        || all.join(" ").contains("vide la corbeille")
}

/// Whether the text has a word that only makes sense in French.
fn looks_french(raw: &str) -> bool {
    raw.contains(['ç', 'Ç', 'œ', 'Œ', 'ê', 'Ê']) || words(&fold(raw)).iter()
        .any(|w| MARKERS.contains(w) || BARE_VERBS.contains(&imperative(w)))
}

/// Translate only the opening of a longer sentence: "mets-le en rouge" -> "make it en rouge".
pub fn lead(raw: &str) -> Option<String> {
    let clean = raw.trim().trim_end_matches(['.', '!', '?', ',', '…', ' ', '\u{a0}', '\u{202f}']).to_lowercase();
    // Folding keeps the number of characters, so the user's own spelling can be restored.
    let folded: String = clean.chars().map(fold_char).collect();
    let mut text = folded.as_str();
    for filler in ["bon", "bah", "ben", "euh", "alors", "donc", "ok", "okay"] {
        if let Some(rest) = after(text, filler).map(|r| r.trim_start_matches([' ', ','])).filter(|r| !r.is_empty()) {
            text = rest;
        }
    }
    let (rest, french, english) = LEADS.iter().find_map(|(fr, en)| {
        // "non," and "n'" already end in punctuation, so a word may follow them directly.
        let rest = if fr.ends_with([',', '\'']) { text.strip_prefix(fr) } else { after(text, fr) }?;
        Some((rest, *fr, *en))
    })?;
    if SHARED_LEADS.contains(&french) && !looks_french(raw) {
        return None;
    }
    // "et ouvre ..." starts another task, "et ajoute ..." refines this one.
    if english == "and" {
        let next = rest.trim_start();
        if let Some(tail) = OPEN_VERBS.iter().find_map(|v| after(next, v)) {
            return Some(format!("{english} open{tail}"));
        }
    }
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
    needs_object(&fold(word))
}

/// The speaker paused before naming the object.
pub fn is_unfinished(text: &str) -> bool {
    let folded = fold(text);
    let words = words(&folded);
    let Some((last, before)) = words.split_last() else {
        return false;
    };
    let french = before.is_empty() || before.iter().any(|w| WEAK_WORDS.contains(w)) || looks_french(text);
    let waiting = needs_object(last) || (DANGLING.contains(last) && before.iter().any(|w| needs_object(w)));
    waiting && french && command(text).is_none()
}

/// "Ouvre les paramètres" may continue with "... du navigateur", and "monte" with "... le son".
/// Wait for the end of the phrase.
pub fn may_continue(raw: &str) -> bool {
    command(raw).is_some_and(|c| {
        ["settings", "documents", "downloads", "desktop"].iter().any(|t| c.ends_with(t))
            || matches!(c.as_str(), "scroll up" | "scroll down") && words(&fold(raw)).len() == 1
    })
}

const REFUSALS: &[&str] = &[
    "non", "nan", "ne", "n", "pas", "jamais", "arrete", "arret", "stoppe", "annule", "annuler", "annulation", "refuse", "attends",
    "laisse", "surtout",
];
const APPROVALS: &[&str] = &[
    "oui", "ouais", "ok", "okay", "accord", "confirme", "accepte", "valide", "autorise", "approuve", "envoie", "continue", "parfait",
    "absolument", "carrement",
];
/// Allowed next to an approval, but not an answer on their own.
const POLITE: &[&str] = &[
    "s", "il", "te", "vous", "plait", "stp", "svp", "merci", "le", "la", "les", "l", "maintenant", "d", "c", "est", "bon", "bien", "sur",
    "vas", "allez", "y", "tu", "peux", "je", "ca", "marche", "tout", "de", "suite",
];

/// The answer to a yes or no question. One refusal is enough, but an approval must contain nothing
/// else, because "oui" also starts ordinary sentences: "Oui, mais ça fait quoi ?"
pub fn answer(raw: &str) -> Option<bool> {
    let folded = fold(raw);
    let all = words(&folded);
    let text = all.join(" ");
    if matches!(text.as_str(), "pas de probleme" | "pas de souci" | "pas de soucis" | "oui pas de probleme" | "oui pas de souci") {
        return Some(true);
    }
    let verb = |w: &str| {
        let verb = imperative(w).to_owned();
        match w.strip_suffix(['r', 's', 'z']) {
            Some(stem) if REFUSALS.contains(&stem) || APPROVALS.contains(&stem) => stem.to_owned(),
            _ => verb,
        }
    };
    let verbs: Vec<String> = all.iter().map(|w| verb(w)).collect();
    if verbs.iter().any(|w| REFUSALS.contains(&w.as_str())) {
        // "Non" is English too ("non-stop"), and "pas" can be a step in a dance.
        return looks_french(raw).then_some(false).or_else(|| (all.len() <= 3).then_some(false));
    }
    let agreed = matches!(text.as_str(), "c est bon" | "vas y" | "allez y" | "ca marche" | "bien sur" | "c est d accord" | "tu peux y aller" | "tu peux")
        || verbs.iter().any(|w| APPROVALS.contains(&w.as_str()));
    (agreed && verbs.iter().zip(&all).all(|(v, w)| APPROVALS.contains(&v.as_str()) || POLITE.contains(w)
        || text == "tu peux y aller")).then_some(true)
}

/// Whole labels.
const LABELS: &[&str] = &[
    "envoyer", "envoyez", "publier", "publiez", "poster", "commenter", "partager maintenant", "tweeter",
    "payer", "payez", "acheter", "achetez", "commander", "commandez", "virer", "transferer", "recharger",
    "supprimer", "supprimez", "effacer", "retirer", "desinstaller", "resilier", "debiter", "crediter",
];

/// Labels that go on: "Envoyer le message", "Payer 5 000 FCFA".
const PREFIXES: &[&str] = &[
    "envoyer ", "envoyez ", "publier ", "publiez ", "poster ", "payer ", "payez ", "acheter ", "achetez ",
    "commander ", "supprimer ", "supprimez ", "effacer ", "desinstaller ", "resilier ", "transferer ",
    "vider la corbeille", "vider le compte",
    "passer commande", "passer la commande", "passer au paiement", "proceder au paiement", "finaliser",
    "regler maintenant", "regler la commande", "regler ma commande", "regler l'achat",
    "valider et payer", "valider la commande", "valider ma commande", "valider le paiement", "valider l'achat",
    "valider le virement", "valider le transfert", "valider le retrait",
    "confirmer et payer", "confirmer la commande", "confirmer ma commande", "confirmer le paiement",
    "confirmer l'achat", "confirmer le virement", "confirmer le transfert", "confirmer l'envoi",
    "confirmer le retrait", "confirmer la suppression", "confirmer et envoyer",
    "effectuer le paiement", "effectuer un paiement", "effectuer le virement", "effectuer un virement",
    "faire un virement", "faire un transfert", "retirer de l'argent", "retirer mon argent",
    "fermer le compte", "cloturer le compte", "enchérir",
];

/// Layer order in drawing apps, where nothing leaves the computer.
const HARMLESS: &[&str] = &["envoyer a l'arriere", "envoyer vers l'arriere", "envoyer au fond", "envoyer derriere"];

pub fn is_consequential_label(label: &str) -> bool {
    let low = fold(label);
    // "Supprimer…" and "🗑 Supprimer"
    let low = low.trim_matches(|c: char| !c.is_alphanumeric());
    if HARMLESS.iter().any(|p| low.starts_with(p)) {
        return false;
    }
    LABELS.contains(&low) || PREFIXES.iter().any(|p| low.starts_with(&fold(p)))
}

/// Whether Enter in a text box with this label sends something. "Message" and "commentaire" are
/// left to the caller, which knows those words in every language.
pub fn is_message_field(label: &str) -> bool {
    let low = fold(label);
    ["repondre", "repondez", "votre reponse", "exprimez-vous", "quoi de neuf"]
        .iter()
        .any(|w| low.contains(w))
        && !is_search_field(label)
}

pub fn is_search_field(label: &str) -> bool {
    let low = fold(label);
    ["recherche", "chercher", "trouver"].iter().any(|w| low.contains(w))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn complete_commands_map_to_known_english_ones() {
        for (fr, en) in [
            ("Arrête.", "stop"),
            ("Arrête-toi !", "stop"),
            ("ARRÊTE", "stop"),
            ("Arrete", "stop"),
            ("Arrête, arrête !", "stop"),
            ("Arrêtez.", "stop"),
            ("Bon, arrête, s'il te plaît.", "stop"),
            ("Ça suffit", "stop"),
            ("Arrête d’écrire", "stop"),
            ("Arrête tout", "stop everything"),
            ("Annule.", "scratch that"),
            ("Laisse tomber", "scratch that"),
            ("Oublie ça", "scratch that"),
            ("Attends !", "wait"),
            ("Attends un peu", "wait"),
            ("Attends d'abord", "wait"),
            ("Deux minutes", "wait"),
            ("C'est pas grave", "never mind"),
            ("Oui.", "yes"),
            ("Non", "no"),
            ("D'accord", "okay"),
            ("Vas-y", "continue"),
            ("Ouvre la calculatrice.", "open calculator"),
            ("Ouvre la calculatrice, s’il te plaît", "open calculator"),
            ("Tu peux ouvrir YouTube ?", "open youtube"),
            ("Peux-tu m'ouvrir YouTube", "open youtube"),
            ("Est-ce que tu peux ouvrir Gmail ?", "open gmail"),
            ("Je veux que tu ouvres Google Drive", "open google drive"),
            ("Faut ouvrir YouTube", "open youtube"),
            ("Essaie d'ouvrir WhatsApp quoi", "open whatsapp"),
            ("Bon, ouvre-moi YouTube là", "open youtube"),
            ("Va sur TikTok", "open tiktok"),
            ("Lance l'application Spotify", "open spotify"),
            ("Ouvre VS Code", "open visual studio code"),
            ("Ouvre les paramètres", "open settings"),
            ("Ouvre mes téléchargements", "open downloads"),
            ("Ouvre le dossier Téléchargements", "open downloads"),
            ("Ouvre le bloc-notes", "open notepad"),
            ("Ouvre l'explorateur de fichiers", "open explorer"),
            ("Va sur jumia.ci", "open jumia.ci"),
            ("Ouvre le site jumia.ci", "open jumia.ci"),
            ("Retourne sur YouTube", "go back to youtube"),
            ("Reviens à la page précédente", "go back"),
            ("Retour", "go back"),
            ("Actualise la page", "refresh page"),
            ("Ferme l'onglet", "close tab"),
            ("Ferme l’onglet.", "close tab"),
            ("Tu peux fermer l'onglet ?", "close tab"),
            ("Ouvre un nouvel onglet", "new tab"),
            ("Onglet suivant", "next tab"),
            ("Descends", "scroll down"),
            ("Descends un peu", "scroll down a bit"),
            ("Descends tout en bas", "scroll to the bottom"),
            ("Remonte en haut de la page", "scroll to the top"),
            ("Fais défiler vers le bas", "scroll down"),
            ("Scrolle un peu vers le haut", "scroll up a bit"),
            ("Plus bas", "scroll down"),
            ("Monte le son", "volume up"),
            ("Baisse un peu le volume", "volume down"),
            ("Coupe le son", "mute"),
            ("Mets en pause", "pause"),
            ("Musique suivante", "next track"),
            ("Son suivant", "next track"),
            ("Copie ça", "copy"),
            ("Colle-le ici", "paste"),
            ("Sélectionne tout", "select all"),
            ("Enregistre le fichier", "save"),
            ("Annule la dernière action", "undo"),
            ("Appuie sur Entrée", "press enter"),
            ("Agrandis la fenêtre", "maximize window"),
            ("Dézoome", "zoom out"),
        ] {
            assert_eq!(command(fr).as_deref(), Some(en), "{fr}");
        }
    }

    #[test]
    fn everything_else_is_left_to_the_model() {
        for text in [
            "",
            "...",
            "Stop",
            "Stop, stop!",
            "Pause",
            "Stop the music",
            "open calculator",
            "Yes",
            "No",
            "Arrête la musique",
            "N'arrête pas",
            "Ne t'arrête pas",
            "Ne ferme pas l'onglet",
            "N'ouvre pas YouTube",
            "Annule la commande sur Jumia",
            "Dessine une maison avec un toit rouge",
            "Ouvre le document d'hier",
            "Ouvre la vidéo de chats",
            "Ouvre les paramètres du navigateur",
            "Ouvre YouTube et mets la première vidéo",
            "Ouvre le dernier mail de Google",
            "Ouvre https://example.com/Path",
            "Ferme la fenêtre",
            "Ferme tout",
            "Attends que la page charge",
            "Va à la première vidéo",
            "Copie le lien",
            "Refais ça",
            "Supprime le fichier",
            "Envoie le message",
            "Monte une vidéo avec mes photos",
            "Descends à la section prix",
            "Mets le texte en rouge",
            "Page",
            "Important",
        ] {
            assert_eq!(command(text), None, "{text}");
        }
    }

    #[test]
    fn a_search_keeps_the_words_of_the_user() {
        for (fr, en) in [
            ("Cherche des vidéos de chats sur YouTube", "search youtube for vidéos de chats"),
            ("Cherche MrBeast sur YouTube.", "search youtube for MrBeast"),
            ("Recherche sur YouTube comment faire un attiéké", "search youtube for comment faire un attiéké"),
            ("Tu peux chercher Didi B sur YouTube ?", "search youtube for Didi B"),
            ("Ouvre YouTube et cherche Himra", "search youtube for Himra"),
            ("Va sur YouTube et cherche l'histoire d'Onoda", "search youtube for l'histoire d'Onoda"),
            ("Cherche le prix du dollar sur Google", "search google for le prix du dollar"),
            ("Cherche sur internet la météo à Bouaké", "search google for la météo à Bouaké"),
            ("Mets La Casa de Papel sur YouTube", "play La Casa de Papel on youtube"),
            ("Mets-moi Tiken Jah sur YouTube", "play Tiken Jah on youtube"),
            ("Bon, cherche Himra sur YouTube, s’il te plaît", "search youtube for Himra"),
        ] {
            assert_eq!(command(fr).as_deref(), Some(en), "{fr}");
        }
        for text in [
            "Cherche MrBeast sur YouTube et ouvre la première vidéo", "Cherche un restaurant", "Cherche mon fichier de notes",
            "Mets la musique sur YouTube", "Mets de la musique", "Cherche sur YouTube", "Regarde sur YouTube si la vidéo est sortie",
        ] {
            assert_eq!(command(text), None, "{text}");
        }
    }

    #[test]
    fn installed_programs_can_be_named() {
        for (text, name) in [
            ("Ouvre PyCharm", "pycharm"), ("Lance Android Studio", "android studio"), ("Tu peux ouvrir l'application CapCut ?", "capcut"),
            ("Ouvre Power BI Desktop", "power bi desktop"),
        ] {
            assert_eq!(program_name(text).as_deref(), Some(name), "{text}");
        }
        for text in [
            "Ouvre le document", "Ouvre la première vidéo", "Ouvre un fichier", "Ouvre YouTube et cherche Himra", "Ferme PyCharm",
            "Ouvre ça", "Open Notepad", "N'ouvre pas PyCharm", "Ouvre",
        ] {
            assert_eq!(program_name(text), None, "{text}");
        }
    }

    #[test]
    fn openings_keep_the_rest_of_the_sentence() {
        for (fr, en) in [
            ("Mets-le en rouge", "make it en rouge"),
            ("Fais-la plus grande.", "make it plus grande"),
            ("Et ajoute une cheminée", "and ajoute une cheminée"),
            ("Et ouvre YouTube", "and open youtube"),
            ("Ne ferme pas la fenêtre", "don't ferme pas la fenêtre"),
            ("N'ouvre pas le fichier", "don't ouvre pas le fichier"),
            ("Non, le bouton rouge", "no, le bouton rouge"),
            ("En fait, utilise Chrome", "actually, utilise chrome"),
            ("Laisse tomber, ouvre Paint", "scratch that, ouvre paint"),
            ("Et ensuite ouvre le mail", "and then ouvre le mail"),
            ("Change la couleur en vert", "change the couleur en vert"),
            ("Utilise plutôt Firefox", "use plutôt firefox"),
        ] {
            assert_eq!(lead(fr).as_deref(), Some(en), "{fr}");
        }
        for text in [
            "Mets le son", "Dessine une maison", "Et hus ved søen", "Non-stop music", "make it red", "change the color", "Mais alto", "Netflix",
        ] {
            assert_eq!(lead(text), None, "{text}");
        }
    }

    #[test]
    fn incomplete_speech_waits_for_its_object() {
        assert!(is_filler("Euh") && is_filler("peux") && is_filler("alors"));
        for word in ["AI", "Ben", "me", "on", "calculatrice", "un"] {
            assert!(!is_filler(word), "{word}");
        }
        for text in ["Ouvre", "Lance", "Tu peux ouvrir", "Dessine une", "Cherche sur", "Ouvre l'"] {
            assert!(is_unfinished(text), "{text}");
        }
        for text in ["Copie", "Dessine une maison", "Search for LA", "", "Arrête", "Descends", "What should I change", "Cut the tape"] {
            assert!(!is_unfinished(text), "{text}");
        }
        for text in ["Ouvre les paramètres.", "Monte", "Descends"] {
            assert!(may_continue(text), "{text}");
        }
        for text in ["Ouvre la calculatrice.", "Descends un peu", "open settings", "scroll down"] {
            assert!(!may_continue(text), "{text}");
        }
    }

    #[test]
    fn a_refusal_wins_and_an_approval_must_stand_alone() {
        for text in [
            "Non", "Non merci", "Oui... non, attends", "Oui mais n'envoie pas", "N'envoie pas", "Ne l'envoie pas", "Annule", "Arrête !",
            "OK, non", "Attends", "Surtout pas", "Pas maintenant", "Laisse",
        ] {
            assert_eq!(answer(text), Some(false), "{text}");
        }
        for text in [
            "Oui", "Oui, s'il te plaît.", "Oui, envoie-le", "Ouais vas-y", "Vas-y", "D'accord", "C'est bon", "Bien sûr", "Je confirme",
            "Oui, tu peux", "OK merci", "Pas de problème",
        ] {
            assert_eq!(answer(text), Some(true), "{text}");
        }
        for text in ["", "...", "Oui mais ça fait quoi ?", "Merci", "Envoie un message", "Yes", "Go ahead", "Bon", "Le bouton rouge", "Stop asking"] {
            assert_eq!(answer(text), None, "{text}");
        }
    }

    #[test]
    fn deleting_is_recognised() {
        for text in ["Supprime le fichier rapport.docx", "Tu peux effacer mes photos ?", "Vide la corbeille", "Désinstalle CapCut"] {
            assert!(is_destructive(text), "{text}");
        }
        for text in ["Ouvre la corbeille", "Ouvre YouTube", "Range mes fichiers"] {
            assert!(!is_destructive(text), "{text}");
        }
    }

    #[test]
    fn courtesy_is_not_a_task() {
        for text in ["Merci !", "Merci beaucoup.", "Ok merci", "Parfait", "C'est super", "Bien joué"] {
            assert!(is_thanks(text), "{text}");
        }
        for text in ["Écris merci à Aïcha", "Super Mario", "Ouvre YouTube", ""] {
            assert!(!is_thanks(text), "{text}");
        }
    }

    #[test]
    fn matching_is_far_below_one_audio_frame() {
        let text = "Bon, tu peux dessiner une grande maison avec un toit rouge et deux fenêtres, s'il te plaît";
        let start = std::time::Instant::now();
        for _ in 0..1_000 {
            assert!(interpret(std::hint::black_box(text)).is_none());
        }
        let each = start.elapsed() / 1_000;
        println!("interpret: {each:?} per call");
        // One microphone frame is 32 ms.
        assert!(each < std::time::Duration::from_millis(1), "{each:?}");
    }

    #[test]
    fn labels_that_send_pay_or_delete_need_approval() {
        for label in [
            "Envoyer", "ENVOYER", "Envoyer le message", "Publier", "Payer", "Payer 5 000 FCFA", "Payer\u{a0}5000 F",
            "Acheter maintenant", "Commander", "Passer la commande", "Valider et payer", "Confirmer l’achat",
            "Confirmer l'achat", "Régler maintenant", "Effectuer un virement", "Transférer", "Recharger",
            "Supprimer", "Supprimer…", "🗑 Supprimer", "SUPPRIMER DÉFINITIVEMENT", "Supprimer definitivement",
            "Effacer l'historique", "Vider la corbeille", "Désinstaller", "Résilier l’abonnement",
            "De\u{301}sinstaller", "Clôturer le compte", "Enchérir",
        ] {
            assert!(is_consequential_label(label), "{label}");
        }
    }

    #[test]
    fn ordinary_labels_do_not_ask() {
        for label in [
            "", "Annuler", "Fermer", "Enregistrer", "Éléments envoyés", "Envoyés", "Paiements", "Mes commandes",
            "Panier", "Réglages", "Régler le volume", "Répondre", "Éléments supprimés", "Moyens de paiement",
            "Envoyer à l’arrière-plan", "Envoyer vers l'arrière", "Ouvrir", "Confirmer", "Valider", "Publications",
        ] {
            assert!(!is_consequential_label(label), "{label}");
        }
    }

    #[test]
    fn message_boxes_are_told_from_search_boxes() {
        for label in ["Répondre à Aïcha", "Votre réponse", "Quoi de neuf ?"] {
            assert!(is_message_field(label), "{label}");
        }
        for label in ["Rechercher dans les messages", "Recherche", "Chercher un commentaire", "Titre"] {
            assert!(!is_message_field(label), "{label}");
        }
    }
}

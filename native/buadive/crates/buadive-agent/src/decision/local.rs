//! Deterministic shortcuts only for complete, unambiguous requests or clear
//! multi-clause prefixes ("open docs and type ...", "open blender, delete cube").
//! Also resolves installed Windows apps via `AppCatalog` so ANY installed app
//! launches in <25ms mid-sentence while the user is still speaking!
use buadive_cursor::AppCatalog;
use buadive_uia::UiSnapshot;
use serde_json::{json, Value};

#[derive(Debug, Clone, PartialEq)]
pub struct LocalLaunch {
    pub tool: &'static str,
    pub args: Value,
    /// True when the user's goal has more instructions after the launch (or is still streaming),
    /// so the harness must continue into the LLM loop after launching instead of calling Done.
    pub has_trailing_clause: bool,
}

fn command(goal: &str) -> String {
    if let Some(english) = buadive_core::russian::command(goal)
        .or_else(|| buadive_core::arabic::command(goal))
        .or_else(|| buadive_core::bengali::command(goal))
        .or_else(|| buadive_core::hebrew::command(goal))
        .or_else(|| buadive_core::romanian::command(goal))
        .or_else(|| buadive_core::french::command(goal))
        .or_else(|| buadive_core::chinese::command(goal))
        // Only acts when an installed program has this name.
        .or_else(|| buadive_core::french::program_name(goal).map(|name| format!("open {name}")))
    {
        return english;
    }
    let normalized = goal
        .trim()
        .trim_end_matches(['.', '!', '?'])
        .to_ascii_lowercase()
        // Normalize Cohere/ASR mid-pause punctuation & hesitations like
        // "open? uh, tic-tac-toe" or "can you? okay, can you? open docs"
        .replace("? uh, ", " ")
        .replace("? uh ", " ")
        .replace("? um, ", " ")
        .replace("? um ", " ")
        .replace(", uh, ", " ")
        .replace(", um, ", " ")
        .replace(" uh, ", " ")
        .replace(" um, ", " ")
        .replace(" uh ", " ")
        .replace(" um ", " ");
    let mut rest = normalized.as_str().trim();
    loop {
        let before = rest;
        for prefix in [
            "uh",
            "um",
            "erm",
            "oh",
            "hey",
            "yo",
            "bro",
            "okay",
            "ok",
            "alright",
            "cool",
            "nice",
            "yeah",
            "yes",
            "so",
            "but",
            "and",
            "now",
            "actually",
            "wait no",
            "wait",
            "how can you",
            "again you",
            "can you",
            "could you",
            "would you",
            "please",
            "just",
        ] {
            if let Some(after) = rest.strip_prefix(prefix) {
                if after.starts_with([' ', ',', '?', '.', '!']) {
                    rest = after.trim_start_matches([' ', ',', '?', '.', '!']);
                }
            }
        }
        if rest == before {
            break;
        }
    }
    // Collapse any lingering pause punctuation right after the launch verb (e.g. "open? docs")
    rest.replace("open? ", "open ")
        .replace("open, ", "open ")
        .replace("launch? ", "launch ")
        .replace("play? ", "play ")
}

#[allow(dead_code)]
pub fn launch(goal: &str) -> Option<(&'static str, Value)> {
    launch_with_catalog(goal, None)
}

pub fn launch_with_catalog(goal: &str, apps: Option<&AppCatalog>) -> Option<(&'static str, Value)> {
    launch_with_catalog_state(goal, true, apps)
}

fn known_site_url(name: &str) -> Option<&'static str> {
    match name {
        "youtube" | "you tube" | "yt" => Some("https://www.youtube.com/"),
        "google docs" | "docs" | "google doc" => Some("https://docs.google.com/"),
        "google sheets" | "sheets" => Some("https://sheets.google.com/"),
        "google slides" | "slides" => Some("https://slides.google.com/"),
        "gmail" | "google mail" => Some("https://mail.google.com/"),
        "whatsapp" | "whats app" => Some("https://web.whatsapp.com/"),
        "x" | "twitter" => Some("https://x.com/"),
        "chatgpt" | "chat gpt" => Some("https://chatgpt.com/"),
        "claude" => Some("https://claude.ai/"),
        "gemini" => Some("https://gemini.google.com/"),
        "github" | "git hub" => Some("https://github.com/"),
        "google" => Some("https://www.google.com/"),
        "excalidraw" | "xcalidraw" | "xcalydraw" | "xkly draw" | "x carry draw" | "x-carry draw"
        | "excaliber draw" | "excalibur draw" | "excalibur" | "excaliber" => {
            Some("https://excalidraw.com/")
        }
        "2048" | "2048 game" | "twenty forty eight" | "twenty forty eight game" => {
            Some("https://play2048.co/")
        }
        "figma" => Some("https://www.figma.com/"),
        "krea" | "krea ai" => Some("https://www.krea.ai/"),
        "reddit" => Some("https://www.reddit.com/"),
        "linkedin" | "linked in" => Some("https://www.linkedin.com/"),
        "notion" => Some("https://www.notion.so/"),
        "vercel" => Some("https://vercel.com/"),
        "perplexity" => Some("https://www.perplexity.ai/"),
        "netflix" => Some("https://www.netflix.com/"),
        "twitch" => Some("https://www.twitch.tv/"),
        "instagram" => Some("https://www.instagram.com/"),
        "amazon" => Some("https://www.amazon.com/"),
        "wikipedia" => Some("https://www.wikipedia.org/"),
        "facebook" => Some("https://www.facebook.com/"),
        "tiktok" | "tik tok" => Some("https://www.tiktok.com/"),
        "google drive" | "drive" => Some("https://drive.google.com/"),
        "google calendar" | "calendar" => Some("https://calendar.google.com/"),
        "google maps" | "maps" => Some("https://maps.google.com/"),
        "chess" | "chess.com" | "chess dot com" => Some("https://www.chess.com/"),
        "tic tac toe" | "tic-tac-toe" | "tictactoe" => {
            Some("https://www.google.com/search?q=tic+tac+toe")
        }
        "krillion" | "krillian" | "krilion" | "krilian" | "grillian" | "guralian" | "crillion"
        | "krillion game" => Some("https://krillion.io/"),
        _ => None,
    }
}

fn known_desktop_app(name: &str) -> Option<&'static str> {
    match name {
        "file explorer" | "my file explorer" | "explorer" | "files" => Some("explorer"),
        "calculator" | "calc" => Some("calculator"),
        "notepad" => Some("notepad"),
        "spotify" => Some("spotify"),
        "discord" => Some("discord"),
        "settings" => Some("settings"),
        "paint" | "ms paint" | "microsoft paint" => Some("paint"),
        "blender" => Some("blender"),
        "audacity" => Some("audacity"),
        "capcut" => Some("capcut"),
        "terminal" => Some("terminal"),
        "powershell" => Some("powershell"),
        "dia" | "dia browser" => Some("Dia"),
        _ => None,
    }
}

fn is_self_app_alias(name: &str) -> bool {
    let compact: String = name
        .trim()
        .to_ascii_lowercase()
        .chars()
        .filter(|c| c.is_ascii_alphanumeric())
        .collect();
    matches!(compact.as_str(), "buadive" | "buadiveexe" | "buadivecomputer")
}

/// Instant target-return / tab-switch resolver for `"go back to whatsapp"`, `"return to youtube"`,
/// `"switch back to paint"`, `"switch to github"`, etc. NEVER fires browser Back (`alt+left`)
/// when a destination target is named; switches to the already-open tab or window instead!
fn switch_target_action(
    cmd: &str,
    is_final: bool,
    apps: Option<&AppCatalog>,
) -> Option<(&'static str, Value)> {
    let raw_target = [
        "go back to ",
        "back to ",
        "return to ",
        "switch back to ",
        "switch to ",
        "bring back ",
        "take me back to ",
        "jump back to ",
        "hop back to ",
        "go back on ",
        "back on ",
    ]
    .iter()
    .find_map(|prefix| cmd.strip_prefix(prefix))?
    .trim();

    if raw_target.is_empty()
        || raw_target.contains(" and ")
        || raw_target.contains(" then ")
        || raw_target.contains(", ")
        || raw_target.ends_with(" and")
        || raw_target.ends_with(" then")
        || raw_target.ends_with(',')
    {
        return None;
    }

    // "go back to the previous page" / "go back to last page" IS browser history Back!
    if matches!(
        raw_target,
        "previous page"
            | "the previous page"
            | "last page"
            | "the last page"
            | "previous"
            | "before"
    ) {
        return is_final.then(|| ("hotkey", json!({"keys": BACK})));
    }

    let mut target = raw_target;
    for suffix in [
        " on my browser",
        " in my browser",
        " on browser",
        " in browser",
        " on the browser",
        " in the browser",
        " tab",
        " window",
        " page",
        " app",
        " please",
    ] {
        if let Some(stripped) = target.strip_suffix(suffix) {
            target = stripped.trim();
        }
    }
    if matches!(
        target,
        "browser" | "my browser" | "the browser" | "web browser"
    ) {
        return Some(("window_control", json!({"action": "focus", "title": "browser"})));
    }
    for leading in ["the ", "my "] {
        if let Some(stripped) = target.strip_prefix(leading) {
            target = stripped.trim();
        }
    }

    // Skip generic pronouns, STT mishearings like "our screen", and self ("BUA Dive")
    if target.len() < 2
        || is_self_app_alias(target)
        || matches!(
            target,
            "it" | "that"
                | "this"
                | "there"
                | "here"
                | "where"
                | "screen"
                | "our screen"
                | "my screen"
                | "home"
                | "top"
                | "bottom"
                | "our"
                | "a"
                | "an"
        )
    {
        return None;
    }

    let site_url = known_site_url(target);
    let desktop_app = known_desktop_app(target);
    let catalog_app = if site_url.is_none() && desktop_app.is_none() && target.len() >= 4 {
        apps.and_then(|c| c.search(Some(target), 1).into_iter().next())
            .filter(|best| {
                let b = best.name.to_ascii_lowercase();
                b == target
                    || b.strip_prefix(target)
                        .is_some_and(|rest| rest.starts_with(' ') || rest.starts_with('-'))
            })
            .map(|best| best.name)
    } else {
        None
    };

    // Mid-sentence partial speech safety: only fire early when the target is an unambiguous known
    // site or app (never on partial fragments like "Now go back to our"!).
    if !is_final && site_url.is_none() && desktop_app.is_none() && catalog_app.is_none() {
        return None;
    }
    // Never fire a blind literal `switch_tab("profile on github")` for compound sub-page targets
    // when it doesn't map directly to a known site/app — let Cloud LLM resolve the exact tab/URL!
    if site_url.is_none()
        && desktop_app.is_none()
        && catalog_app.is_none()
        && (target.contains(" on ")
            || target.contains(" in ")
            || target.contains(" of ")
            || target.contains("profile")
            || target.contains("repo")
            || target.contains("issues")
            || target.contains("channel")
            || target.contains("video"))
    {
        return None;
    }

    let mut payload = serde_json::Map::new();
    payload.insert("target".into(), json!(target));
    if let Some(url) = site_url {
        payload.insert("fallback_url".into(), json!(url));
    }
    if let Some(app) = desktop_app {
        payload.insert("fallback_app".into(), json!(app));
    } else if let Some(app) = catalog_app {
        payload.insert("fallback_app".into(), json!(app));
    }
    Some(("switch_tab", Value::Object(payload)))
}

pub fn launch_with_catalog_state(
    goal: &str,
    is_final: bool,
    apps: Option<&AppCatalog>,
) -> Option<(&'static str, Value)> {
    // Preserve exact case for direct URLs (e.g. file:///C:/Users/... or https://...)
    let trimmed = goal.trim().trim_end_matches(['.', '!', '?']);
    let low = trimmed.to_ascii_lowercase();
    for prefix in ["open ", "go to ", "launch ", "start "] {
        if low.starts_with(prefix) {
            let raw_target = trimmed[prefix.len()..].trim();
            if raw_target.contains("://") && !raw_target.contains(char::is_whitespace) {
                return Some(("open_url", json!({"url": raw_target})));
            }
        }
    }

    let cmd = command(goal);
    #[cfg(target_os = "linux")]
    if let Some(args) = desktop_command(&cmd) {
        return is_final.then_some(("window_control", args));
    }
    if let Some(action) = switch_target_action(&cmd, is_final, apps) {
        return Some(action);
    }
    // CRITICAL: instant browser nav hotkeys ("go back" -> alt+left, "close tab" -> ctrl+w)
    // MUST ONLY fire on a finalized utterance! On a live partial ("Now go back."), the user may
    // still be saying "...to WhatsApp", so firing alt+left mid-sentence breaks the current tab!
    if let Some(action) = instant_scroll(&cmd).or_else(|| is_final.then(|| instant_nav_hotkey(&cmd)).flatten()) {
        return Some(action);
    }
    // Finalized bare well-known site/app utterance (e.g. user says "LinkedIn." or "Excalidraw."
    // as a quick follow-up correction) — execute locally in <50ms instead of a 10s LLM turn!
    if is_final && cmd.split_whitespace().count() <= 2 {
        if let Some(url) = known_site_url(&cmd).filter(|_| cmd != "x" && cmd != "google") {
            return Some(("switch_tab", json!({"target": cmd, "fallback_url": url})));
        }
        if let Some(app) = known_desktop_app(&cmd) {
            return Some(("open_app", json!({"app": app})));
        }
    }
    let is_go_to = cmd.starts_with("go to ");
    let name = cmd
        .strip_prefix("open ")
        .or_else(|| cmd.strip_prefix("go to "))
        .or_else(|| cmd.strip_prefix("launch "))
        .or_else(|| cmd.strip_prefix("start "))?
        .trim();
    let name = name
        .strip_prefix("a ")
        .or_else(|| name.strip_prefix("an "))
        .or_else(|| name.strip_prefix("the "))
        .unwrap_or(name)
        .trim();
    let (name, explicit_browser) = [
        " on my browser",
        " in my browser",
        " on browser",
        " in browser",
        " on the browser",
        " in the browser",
        " in this",
        " here",
    ]
    .iter()
    .find_map(|sfx| name.strip_suffix(sfx).map(|s| (s.trim(), sfx.contains("browser"))))
    .unwrap_or((name, false));
    match name {
        "youtube" | "you tube" => Some(("open_url", json!({"url":"https://www.youtube.com/"}))),
        "google docs" | "docs" | "google doc" | "a google doc" if is_go_to => {
            Some(("switch_tab", json!({"target": "google docs", "fallback_url": "https://docs.new"})))
        }
        "google docs" | "docs" | "google doc" | "a google doc" | "new doc" | "new google doc"
        | "a new doc" | "a new google doc" | "blank doc" | "blank google doc" => {
            Some(("open_url", json!({"url":"https://docs.new"})))
        }
        "google sheets" | "sheets" | "new sheet" | "a new sheet" => {
            Some(("open_url", json!({"url":"https://sheets.new"})))
        }
        "google slides" | "slides" | "new slide" | "a new slide" => {
            Some(("open_url", json!({"url":"https://slides.new"})))
        }
        "gmail" | "google mail" => Some(("open_url", json!({"url":"https://mail.google.com/"}))),
        "whatsapp" | "whats app" => Some(("open_url", json!({"url":"https://web.whatsapp.com/"}))),
        // Single-letter "x" on partial speech is frequently the prefix of "xcalidraw" (Excalidraw) —
        // only fast-launch x.com on finalized speech (or explicit "twitter")!
        "x" if is_final => Some(("open_url", json!({"url":"https://x.com/"}))),
        "twitter" => Some(("open_url", json!({"url":"https://x.com/"}))),
        "chatgpt" | "chat gpt" => Some(("open_url", json!({"url":"https://chatgpt.com/"}))),
        "claude" => Some(("open_url", json!({"url":"https://claude.ai/"}))),
        "gemini" => Some(("open_url", json!({"url":"https://gemini.google.com/"}))),
        "github" => Some(("open_url", json!({"url":"https://github.com/"}))),
        "google" => Some(("open_url", json!({"url":"https://www.google.com/"}))),
        "excalidraw" | "xcalidraw" | "xcalydraw" | "xkly draw" | "x carry draw" | "x-carry draw"
        | "excaliber draw" | "excalibur draw" | "excalibur" | "excaliber" => {
            Some(("open_url", json!({"url":"https://excalidraw.com/"})))
        }
        "2048" | "2048 game" | "twenty forty eight" | "twenty forty eight game" => {
            Some(("open_url", json!({"url":"https://play2048.co/"})))
        }
        "figma" => Some(("open_url", json!({"url":"https://www.figma.com/"}))),
        "krea" | "krea ai" => Some(("open_url", json!({"url":"https://www.krea.ai/"}))),
        "reddit" => Some(("open_url", json!({"url":"https://www.reddit.com/"}))),
        "linkedin" | "linked in" => Some(("open_url", json!({"url":"https://www.linkedin.com/"}))),
        "notion" => Some(("open_url", json!({"url":"https://www.notion.so/"}))),
        "vercel" => Some(("open_url", json!({"url":"https://vercel.com/"}))),
        "perplexity" => Some(("open_url", json!({"url":"https://www.perplexity.ai/"}))),
        "netflix" => Some(("open_url", json!({"url":"https://www.netflix.com/"}))),
        "twitch" => Some(("open_url", json!({"url":"https://www.twitch.tv/"}))),
        "instagram" => Some(("open_url", json!({"url":"https://www.instagram.com/"}))),
        "amazon" => Some(("open_url", json!({"url":"https://www.amazon.com/"}))),
        "wikipedia" => Some(("open_url", json!({"url":"https://www.wikipedia.org/"}))),
        "facebook" => Some(("open_url", json!({"url":"https://www.facebook.com/"}))),
        "tiktok" | "tik tok" => Some(("open_url", json!({"url":"https://www.tiktok.com/"}))),
        "google drive" | "drive" => Some(("open_url", json!({"url":"https://drive.google.com/"}))),
        "google calendar" | "calendar" => Some(("open_url", json!({"url":"https://calendar.google.com/"}))),
        "google maps" | "maps" => Some(("open_url", json!({"url":"https://maps.google.com/"}))),
        "browser" | "my browser" | "the browser" | "web browser" => {
            Some(("window_control", json!({"action":"focus","title":"browser"})))
        }
        "dia" | "dia browser" => Some(("open_app", json!({"app":"Dia"}))),
        "chess" | "chess.com" | "chess dot com" => Some(("open_url", json!({"url":"https://www.chess.com/"}))),
        "tic tac toe" | "tic-tac-toe" | "tictactoe" => {
            Some(("open_url", json!({"url":"https://www.google.com/search?q=tic+tac+toe"})))
        }
        "krillion" | "krillian" | "krilion" | "krilian" | "grillian" | "guralian" | "crillion"
        | "krillion game" => Some(("open_url", json!({"url":"https://krillion.io/"}))),
        "downloads" | "my downloads" | "downloads folder" | "file explorer downloads" => {
            Some(("open_path", json!({"path":"Downloads"})))
        }
        "desktop" | "my desktop" | "desktop folder" => Some(("open_path", json!({"path":"Desktop"}))),
        "documents" | "my documents" | "documents folder" => {
            Some(("open_path", json!({"path":"Documents"})))
        }
        "pictures" | "my pictures" | "pictures folder" => {
            Some(("open_path", json!({"path":"Pictures"})))
        }
        "videos" | "my videos" | "videos folder" => Some(("open_path", json!({"path":"Videos"}))),
        "music" | "my music" | "music folder" => Some(("open_path", json!({"path":"Music"}))),
        "file explorer" | "my file explorer" | "files" => Some(("open_app", json!({"app":"explorer"}))),
        "calculator" | "calc" | "notepad" | "spotify" | "discord" | "explorer" | "settings"
        | "paint" | "ms paint" | "microsoft paint" | "blender" | "audacity" | "capcut"
        | "terminal" | "powershell" => {
            let app_key = match name {
                "ms paint" | "microsoft paint" => "paint",
                other => other,
            };
            Some(("open_app", json!({"app": app_key})))
        }
        _ => {
            // Direct bare domain like "excalidraw.com", "krea.ai", "rust-lang.org"
            if !name.contains(char::is_whitespace)
                && [".com", ".ai", ".io", ".org", ".dev", ".app", ".net", ".co", ".gg", ".tv", ".so",
                    ".ci", ".fr", ".be", ".ch", ".ca", ".sn", ".cm", ".ma", ".tn", ".ro", ".id", ".eu"]
                    .iter()
                    .any(|tld| name.ends_with(tld) && name.len() > tld.len() + 1)
            {
                return Some(("open_url", json!({"url": format!("https://{name}")})));
            }
            // Explicit "open <X> on my browser" -> instant Google search with 0 LLM turns!
            if explicit_browser && name.len() >= 2 && !name.starts_with("my ") {
                return Some((
                    "open_url",
                    json!({"url": format!("https://www.google.com/search?q={}", encode_query_param(name))}),
                ));
            }
            // Dynamically match any installed Windows app in AppCatalog (exact or clean prefix match, >= 4 chars)
            if name.len() >= 4
                && !is_self_app_alias(name)
                && !name.contains('.')
                && !name.starts_with("my ")
                && !name.starts_with("the ")
            {
                if let Some(catalog) = apps {
                    if let Some(best) = catalog.search(Some(name), 1).into_iter().next() {
                        let best_low = best.name.to_ascii_lowercase();
                        let clean_prefix = best_low == name
                            || best_low
                                .strip_prefix(name)
                                .is_some_and(|rest| rest.starts_with(' ') || rest.starts_with('-'));
                        if clean_prefix {
                            return Some(("open_app", json!({"app": best.name})));
                        }
                    }
                }
            }
            None
        }
    }
}

/// Instant <20ms local fast-path for unambiguous scroll voice/text commands.
pub(crate) fn is_scroll_command(text: &str) -> bool {
    let cmd = command(text);
    matches!(instant_scroll(&cmd), Some(("scroll", _)))
        || matches!(cmd.as_str(), "more down" | "more up" | "further down" | "further up")
}

fn instant_scroll(original: &str) -> Option<(&'static str, Value)> {
    // A corrective "no" only qualifies a positive wheel command. Never strip negation generally.
    let cmd = original.strip_prefix("no, ").or_else(|| original.strip_prefix("no "))
        .filter(|s| s.starts_with("scroll ")).unwrap_or(original);
    let normalized = cmd.strip_prefix("keep ").unwrap_or(cmd).trim();
    match normalized {
        "page down" | "go down a page" => return Some(("hotkey", json!({"keys": "pagedown"}))),
        "page up" | "go up a page" => return Some(("hotkey", json!({"keys": "pageup"}))),
        "go to top" | "go to the top" | "scroll to top" | "scroll to the top" => {
            return Some(("hotkey", json!({"keys": "home"})));
        }
        "go to bottom" | "go to the bottom" | "scroll to bottom" | "scroll to the bottom" => {
            return Some(("hotkey", json!({"keys": "end"})));
        }
        "a little up" | "a bit up" | "slightly up" | "little bit up" => {
            return Some(("scroll", json!({"direction": "up", "amount": 2})));
        }
        "a little down" | "a bit down" | "slightly down" | "little bit down" => {
            return Some(("scroll", json!({"direction": "down", "amount": 2})));
        }
        _ => {}
    }
    let rest = normalized.strip_prefix("scroll ")?.trim();
    for noun in [" this list", " the list", " this menu", " this dropdown", " this panel", " the panel"] {
        if let Some(dir @ ("up" | "down")) = rest.strip_suffix(noun) {
            return Some(("scroll", json!({"direction":dir, "amount":3, "require_panel":true})));
        }
    }
    let (dir, amount) = match rest {
        "down" | "down more" | "more down" | "further down" | "more" => ("down", 3),
        "down a bit" | "down a little" | "down slightly" | "slightly down" | "a bit down" | "a little down" => ("down", 2),
        "down a lot" | "way down" | "all the way down" | "to bottom" | "to the bottom" => ("down", 6),
        "up" | "back up" | "up more" | "more up" | "further up" => ("up", 3),
        "up a bit" | "up a little" | "up slightly" | "slightly up" | "a bit up" | "a little up" | "back up a bit" | "back up a little" => ("up", 2),
        "up a lot" | "way up" | "all the way up" | "back up a lot" | "to top" | "to the top" => ("up", 6),
        "left" | "more left" | "left more" => ("left", 3),
        "right" | "more right" | "right more" => ("right", 3),
        _ => return None,
    };
    Some(("scroll", json!({"direction": dir, "amount": amount})))
}

#[cfg(target_os = "macos")]
const BACK: &str = "cmd+[";
#[cfg(target_os = "macos")]
const FORWARD: &str = "cmd+]";
#[cfg(target_os = "macos")]
const REDO: &str = "cmd+shift+z";
#[cfg(not(target_os = "macos"))]
const BACK: &str = "alt+left";
#[cfg(not(target_os = "macos"))]
const FORWARD: &str = "alt+right";
#[cfg(not(target_os = "macos"))]
const REDO: &str = "ctrl+y";

fn key(letter: &str) -> String {
    format!("{}+{letter}", if cfg!(target_os = "macos") { "cmd" } else { "ctrl" })
}

/// Instant <20ms local fast-path for standard browser/desktop navigation, editing, zoom,
/// window, and volume/media hotkeys.
fn instant_nav_hotkey(cmd: &str) -> Option<(&'static str, Value)> {
    match cmd {
        "go back" | "navigate back" => Some(("hotkey", json!({"keys": BACK}))),
        "go forward" | "navigate forward" => Some(("hotkey", json!({"keys": FORWARD}))),
        "refresh" | "reload" | "refresh page" | "reload page" | "refresh this page" | "reload this page" => {
            Some(("hotkey", json!({"keys": key("r")})))
        }
        "close tab" | "close this tab" => Some(("hotkey", json!({"keys": key("w")}))),
        "new tab" | "open new tab" | "open a new tab" => Some(("hotkey", json!({"keys": key("t")}))),
        "next tab" | "switch to next tab" => Some(("hotkey", json!({"keys": "ctrl+tab"}))),
        "previous tab" | "prev tab" | "last tab" | "switch to previous tab" => {
            Some(("hotkey", json!({"keys": "ctrl+shift+tab"})))
        }
        "reopen tab" | "reopen closed tab" | "reopen last tab" => {
            Some(("hotkey", json!({"keys": key("shift+t")})))
        }
        "undo" | "undo that" | "undo last" | "undo it" => Some(("hotkey", json!({"keys": key("z")}))),
        "redo" | "redo that" | "redo it" => Some(("hotkey", json!({"keys": REDO}))),
        "copy" | "copy that" | "copy this" | "copy it" => Some(("hotkey", json!({"keys": key("c")}))),
        "paste" | "paste it" | "paste that" | "paste here" => Some(("hotkey", json!({"keys": key("v")}))),
        "cut" | "cut that" | "cut this" => Some(("hotkey", json!({"keys": key("x")}))),
        "select all" | "select everything" => Some(("hotkey", json!({"keys": key("a")}))),
        "save" | "save this" | "save file" | "save it" => Some(("hotkey", json!({"keys": key("s")}))),
        "zoom in" | "zoom in a bit" => Some(("hotkey", json!({"keys": key("+")}))),
        "zoom out" | "zoom out a bit" => Some(("hotkey", json!({"keys": key("-")}))),
        "reset zoom" | "actual size" => Some(("hotkey", json!({"keys": key("0")}))),
        "find on page" | "open find" => Some(("hotkey", json!({"keys": key("f")}))),
        "press enter" | "hit enter" | "click enter" | "press return" | "hit return" => {
            Some(("hotkey", json!({"keys": "enter"})))
        }
        "press escape" | "hit escape" | "click escape" | "deselect" => {
            Some(("hotkey", json!({"keys": "escape"})))
        }
        "volume up" | "turn up the volume" | "turn volume up" | "louder" => {
            Some(("hotkey", json!({"keys": "volume_up"})))
        }
        "volume down" | "turn down the volume" | "turn volume down" | "quieter" => {
            Some(("hotkey", json!({"keys": "volume_down"})))
        }
        "next song" | "next track" | "skip song" | "skip track" => {
            Some(("hotkey", json!({"keys": "media_next"})))
        }
        "previous song" | "previous track" | "last song" => {
            Some(("hotkey", json!({"keys": "media_prev"})))
        }
        "minimize" | "minimize window" | "minimize this" | "minimize this window" => {
            Some(("window_control", json!({"action": "minimize", "title": ""})))
        }
        "maximize" | "maximize window" | "maximize this" | "maximize this window" => {
            Some(("window_control", json!({"action": "maximize", "title": ""})))
        }
        _ => None,
    }
}

/// Instant YouTube deep-search launcher: turns `"open skydive's launch video on youtube"`,
/// `"play lofi beats on youtube"`, `"put a youtube video about rust"`, or `"search youtube for X"`
/// directly into `open_url("https://www.youtube.com/results?search_query=...")` with zero wasted
/// screenshot/list_apps turns. When the user asked to open/play/watch/put a video, sets
/// `has_trailing_clause = true` so the LLM immediately clicks the matching `/watch?v=` result.
fn youtube_search_launch(goal: &str, is_final: bool) -> Option<LocalLaunch> {
    let cmd = command(goal);
    let (query, should_open_video) = if let Some(q) = cmd
        .strip_prefix("search youtube for ")
        .or_else(|| cmd.strip_prefix("search on youtube for "))
        .or_else(|| cmd.strip_prefix("search youtube "))
    {
        if !is_final {
            return None;
        }
        (q.trim(), false)
    } else if let Some(head) = cmd
        .strip_suffix(" on youtube")
        .or_else(|| cmd.strip_suffix(" in youtube"))
    {
        let q = head
            .strip_prefix("open ")
            .or_else(|| head.strip_prefix("play "))
            .or_else(|| head.strip_prefix("watch "))
            .or_else(|| head.strip_prefix("put on "))
            .or_else(|| head.strip_prefix("put "))
            .or_else(|| head.strip_prefix("find "))
            .or_else(|| head.strip_prefix("look up "))
            .or_else(|| head.strip_prefix("pull up "))?
            .trim();
        (q, true)
    } else if is_final {
        let rest = cmd
            .strip_prefix("open ")
            .or_else(|| cmd.strip_prefix("play "))
            .or_else(|| cmd.strip_prefix("watch "))
            .or_else(|| cmd.strip_prefix("put on "))
            .or_else(|| cmd.strip_prefix("put "))?;
        let after_yt = rest
            .strip_prefix("a youtube video ")
            .or_else(|| rest.strip_prefix("youtube video "))
            .or_else(|| rest.strip_prefix("a yt video "))
            .or_else(|| rest.strip_prefix("yt video "))?;
        let q = after_yt
            .strip_prefix("of ")
            .or_else(|| after_yt.strip_prefix("about "))
            .or_else(|| after_yt.strip_prefix("on "))
            .or_else(|| after_yt.strip_prefix("for "))
            .unwrap_or(after_yt)
            .trim();
        (q, true)
    } else {
        return None;
    };

    let clean = query
        .trim_start_matches("a ")
        .trim_start_matches("the ")
        .trim();
    if clean.len() < 2 || matches!(clean, "video" | "videos" | "music" | "something" | "this" | "that" | "it") {
        return None;
    }

    let url = format!(
        "https://www.youtube.com/results?search_query={}",
        encode_query_param(clean)
    );
    Some(LocalLaunch {
        tool: "open_url",
        args: json!({"url": url}),
        has_trailing_clause: should_open_video || !is_final,
    })
}

/// Instant mid-sentence launcher for action-in-app phrases like `"make it in blender"`,
/// `"play krillion for me"`, or `"play chess against the bot"` so the target app/game opens
/// immediately (<25ms) while the LLM plans the task!
fn action_in_target_launch(goal: &str) -> Option<LocalLaunch> {
    let cmd = command(goal);
    if cmd.ends_with(" in blender") || cmd.starts_with("make a ") && cmd.contains(" in blender") {
        return Some(LocalLaunch {
            tool: "open_app",
            args: json!({"app": "blender"}),
            has_trailing_clause: true,
        });
    }
    if [
        "play krillion",
        "play krillian",
        "play krilion",
        "play krilian",
        "play grillian",
    ]
    .iter()
    .any(|p| cmd == *p || cmd.starts_with(&format!("{p} ")))
    {
        return Some(LocalLaunch {
            tool: "switch_tab",
            args: json!({"target": "krillion", "fallback_url": "https://krillion.io/"}),
            has_trailing_clause: true,
        });
    }
    if cmd.starts_with("play chess") || (cmd.contains("chess.com") && cmd.contains("checkmate")) {
        return Some(LocalLaunch {
            tool: "switch_tab",
            args: json!({"target": "chess", "fallback_url": "https://www.chess.com/play/computer"}),
            has_trailing_clause: true,
        });
    }
    if cmd.starts_with("play tic tac toe")
        || cmd.starts_with("play tic-tac-toe")
        || cmd.starts_with("play tictactoe")
    {
        return Some(LocalLaunch {
            tool: "open_url",
            args: json!({"url": "https://www.google.com/search?q=tic+tac+toe"}),
            has_trailing_clause: true,
        });
    }
    None
}

fn encode_query_param(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 16);
    let mut prev_space = false;
    for b in s.bytes() {
        match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(b as char);
                prev_space = false;
            }
            b' ' | b'\t' | b'\n' | b'\r' => {
                if !prev_space && !out.is_empty() {
                    out.push('+');
                    prev_space = true;
                }
            }
            other => {
                out.push_str(&format!("%{:02X}", other));
                prev_space = false;
            }
        }
    }
    while out.ends_with('+') {
        out.pop();
    }
    out
}

/// Instant <15ms fast-path for `"open (my) file explorer and go to downloads/desktop/documents"`
/// and `"search <query> on google"` / `"google <query>"` (when final).
fn direct_folder_or_web_search(goal: &str, is_final: bool) -> Option<LocalLaunch> {
    let cmd = command(goal);
    for (needle, folder) in [
        ("go to downloads", "Downloads"),
        ("to downloads", "Downloads"),
        ("go to desktop", "Desktop"),
        ("go to documents", "Documents"),
        ("go to pictures", "Pictures"),
        ("go to videos", "Videos"),
    ] {
        if cmd.contains("explorer") && cmd.ends_with(needle) {
            return Some(LocalLaunch {
                tool: "open_path",
                args: json!({"path": folder}),
                has_trailing_clause: !is_final,
            });
        }
    }
    if is_final {
        let bare_google_q = cmd.strip_prefix("google ").filter(|rest| {
            // Never hijack Google product names ("Google Docs, which he opened", "Google Drive",
            // "Google Sheets", "Google Chrome") as a literal `google.com/search?q=docs...`!
            let first_word = rest
                .trim_start()
                .split(|c: char| !c.is_ascii_alphanumeric())
                .next()
                .unwrap_or("");
            !matches!(
                first_word,
                "docs" | "doc" | "sheets" | "sheet" | "slides" | "slide" | "drive" | "calendar"
                | "maps" | "mail" | "chrome" | "meet" | "photos" | "translate" | "keep"
                | "classroom" | "cloud" | "forms" | "gemini" | "earth" | "finance" | "flights"
                | "news" | "scholar" | "workspace" | "account"
            )
        });
        let google_q = bare_google_q
            .or_else(|| cmd.strip_prefix("search google for "))
            .or_else(|| cmd.strip_prefix("search on google for "))
            .or_else(|| {
                cmd.strip_suffix(" on google").and_then(|h| {
                    h.strip_prefix("search ")
                        .or_else(|| h.strip_prefix("search for "))
                        .or_else(|| h.strip_prefix("look up "))
                })
            });
        if let Some(q) = google_q.map(str::trim).filter(|q| q.len() >= 2) {
            return Some(LocalLaunch {
                tool: "open_url",
                args: json!({"url": format!("https://www.google.com/search?q={}", encode_query_param(q))}),
                has_trailing_clause: false,
            });
        }
    }
    None
}

/// Dispatches unambiguous launches immediately — including mid-sentence prefixes like
/// "open google docs and", "open calculator and", or "open blender, delete the cube"
/// so the browser or desktop app opens in <25ms WHILE the user keeps speaking!
pub fn early_launch(input: &buadive_core::SteerEvent, apps: Option<&AppCatalog>) -> Option<LocalLaunch> {
    #[cfg(target_os = "linux")]
    if !input.is_final && input.source == buadive_core::SteerSource::VoicePartial
        && input.signal == buadive_core::SteerSignal::DirectLocal
        && let Some(args) = absolute_workspace(&input.text)
    {
        return Some(LocalLaunch { tool: "window_control", args, has_trailing_clause: true });
    }
    if let Some(special) = direct_folder_or_web_search(&input.text, input.is_final) {
        return Some(special);
    }
    if let Some((tool, args)) = launch_with_catalog_state(&input.text, input.is_final, apps) {
        return Some(LocalLaunch {
            tool,
            args,
            has_trailing_clause: !input.is_final,
        });
    }
    if let Some(yt) = youtube_search_launch(&input.text, input.is_final) {
        return Some(yt);
    }
    if let Some(act) = action_in_target_launch(&input.text) {
        return Some(act);
    }
    let raw = input.text.trim().trim_end_matches(['.', '!', '?']);
    let low = raw.to_ascii_lowercase();

    // 1. Trailing conjunction (works even on a paused partial like "Open Calculator and")
    for suffix in [
        " and", " then", " а потом", " и потом", " и", " потом", " затем", " وبعدين",
        " وبعد ذلك", " ثم", " و", " și apoi", " si apoi", " și", " si", " apoi", " ואז", " ואחר כך",
        " ואחרי זה", " אחר כך", " ו", " et puis", " et ensuite",
        " et", " puis", " ensuite", ",", "،",
    ] {
        if let Some(head) = low.strip_suffix(suffix) {
            let head_raw = &raw[..head.len()];
            if let Some((tool, args)) =
                launch_with_catalog_state(head_raw.trim_end_matches([',', '،']), false, apps)
            {
                return Some(LocalLaunch {
                    tool,
                    args,
                    has_trailing_clause: true,
                });
            }
        }
    }
    // 2. Multi-clause sentence: "open google docs and type what's up" / "go back to whatsapp and message saim"
    for sep in [
        " and ", " then ", " а потом ", " и потом ", " и ", " потом ", " затем ", " وبعدين ",
        " وبعد ذلك ", " ثم ", " و ", " și apoi ", " si apoi ", " și ", " si ", " apoi ", " ואז ",
        " ואחר כך ", " ואחרי זה ", " אחר כך ", " et puis ",
        " et ensuite ", " et ", " puis ", " ensuite ", ", ", "، ",
    ] {
        if let Some(pos) = low.find(sep) {
            let head_raw = &raw[..pos];
            let tail = &raw[pos + sep.len()..];
            if !tail.trim().is_empty() {
                if let Some((tool, args)) =
                    launch_with_catalog_state(head_raw.trim_end_matches([',', '،']), input.is_final, apps)
                {
                    return Some(LocalLaunch {
                        tool,
                        args,
                        has_trailing_clause: true,
                    });
                }
            }
        }
    }
    // 3. Hebrew writes "and" as part of the next verb: "תפתח יוטיוב ותחפש שיר"
    if let Some((head, _)) = buadive_core::hebrew::split_clause(raw) {
        if let Some((tool, args)) = launch_with_catalog_state(head.trim_end_matches(','), input.is_final, apps) {
            return Some(LocalLaunch { tool, args, has_trailing_clause: true });
        }
    }
    None
}

/// Location questions point to an existing control or text. Preserve filenames and punctuation.
pub(crate) fn location_query(goal: &str) -> Option<String> {
    let cmd = command(goal);
    let mut q = ["point where ", "point out where ", "show me where ", "show where ", "where exactly is ", "where is ",
        "where's ", "where’s ", "where can i find ", "where does it say ", "point out ",
        "point to ", "highlight ", "locate ", "find on screen "]
        .iter().find_map(|prefix| cmd.strip_prefix(prefix))?.trim();
    for suffix in [" please", " on my screen", " on the screen", " on this page", " on screen",
        " written", " located", " shown", " is", " appears"] {
        q = q.strip_suffix(suffix).unwrap_or(q).trim();
    }
    for prefix in ["is ", "it says ", "it reads ", "i can find ", "i can see ", "the ", "number of ", "file named ",
        "file called ", "file ", "words ", "word ", "phrase ", "text "] {
        q = q.strip_prefix(prefix).unwrap_or(q).trim();
    }
    for suffix in [" on this repo", " on this repository", " file", " button", " link"] {
        q = q.strip_suffix(suffix).unwrap_or(q).trim();
    }
    let q = q.trim_matches(['"', '\'', '“', '”', '‘', '’']).trim();
    (!q.is_empty()).then(|| q.to_lowercase())
}

fn contains_phrase(text: &str, q: &str) -> bool {
    text.match_indices(q).any(|(i, _)| {
        let is_word = |c: char| c.is_alphanumeric() || c == '_';
        !text[..i].chars().next_back().is_some_and(is_word)
            && !text[i + q.len()..].chars().next().is_some_and(is_word)
    })
}

pub(crate) fn point_out(goal: &str, snap: &UiSnapshot) -> Option<LocalLaunch> {
    let q = location_query(goal)?;
    let repo_stars = q == "stars" && snap.nodes.iter().any(|n| n.role == "doc"
        && n.value.as_deref().is_some_and(|v| v.starts_with("https://github.com/")));
    let mut best = 0;
    let mut hit = None;
    for node in &snap.nodes {
        if node.rect.is_empty() || matches!(node.role.as_str(), "doc" | "window" | "pane") {
            continue;
        }
        let mut score = 0;
        if repo_stars && node.role == "btn" && ["star ", "unstar "].iter()
            .any(|p| node.name.to_ascii_lowercase().starts_with(p)) && node.name.contains('/') {
            score = 3;
        }
        for field in [node.name.as_str(), node.value.as_deref().unwrap_or("")] {
            let text = field.trim().to_lowercase();
            if text == q {
                score = 2;
                break;
            }
            // Never silently select the wrong file by matching a prefix like setup.exe.bak.
            if !q.contains('.') && q.chars().count() >= 3 && contains_phrase(&text, &q) {
                score = 1;
            }
        }
        if score > best {
            best = score;
            hit = Some(node);
        } else if score == best && hit.is_some_and(|n| n.rect != node.rect) {
            hit = None;
        }
    }
    let node = hit?;
    let label = if best == 2 && node.name.eq_ignore_ascii_case(&q) {
        node.name.as_str()
    } else { &q };
    Some(LocalLaunch {
        tool: "annotate_screen",
        args: json!({"id": node.id, "label": label, "arrow": false}),
        has_trailing_clause: false,
    })
}

/// Contextual `"more down"` / `"more up"` / `"a bit more"` fast-path (D4.3 §1):
/// ONLY fires when a recently verified scroll panel exists in the same document & window!
/// Outside that context, returns `None` so ambiguous phrases never scroll randomly.
pub(crate) fn contextual_scroll_followup(
    goal: &str,
    verified: Option<&crate::task_record::VerifiedScrollTarget>,
) -> Option<LocalLaunch> {
    let target = verified?;
    let cmd = command(goal);
    let (dir, amount) = match cmd.as_str() {
        "more down" | "down more" | "further down" | "keep going down" | "keep scrolling down" => {
            ("down", 3)
        }
        "a bit more down" | "a little more down" | "slightly more down" => ("down", 2),
        "more up" | "up more" | "further up" | "keep going up" | "keep scrolling up" => ("up", 3),
        "a bit more up" | "a little more up" | "slightly more up" => ("up", 2),
        "more" | "scroll more" | "keep scrolling" | "a bit more" => {
            (target.last_direction.as_str(), 3)
        }
        _ => return None,
    };
    Some(LocalLaunch {
        tool: "scroll",
        args: json!({
            "direction": dir,
            "amount": amount,
            "x": target.point_x,
            "y": target.point_y,
            "require_panel": true
        }),
        has_trailing_clause: false,
    })
}

/// Resolves a unique, enabled, safe menu link locally (D4.3 §2) — e.g. `"Click my profile."`
/// or `"My profile"` or `"Open my profile"` matching `"Your profile"` inside an open menu
/// with ZERO planner calls! Never matches consequential controls (`Sign out`, `Delete`, `Send`).
pub(crate) fn competing_menu_scopes(goal: &str, snap: &UiSnapshot) -> bool {
    let has_competing = |candidate: &str| {
        let Some(hit) = click_unique_menu_link(candidate, snap) else { return false };
        let label = hit.args["name"].as_str().unwrap_or("").to_lowercase();
        !label.is_empty() && snap.nodes.iter().any(|n| {
            n.is_enabled && !n.rect.is_empty() && matches!(n.role.as_str(), "link" | "btn" | "menu" | "tab")
                && !n.name.eq_ignore_ascii_case(&label)
                && contains_phrase(&n.name.to_lowercase(), &label)
        })
    };
    if has_competing(goal) {
        return true;
    }
    // Hold mid-sentence scope qualifiers (e.g. "Can you click insights for this latest?")
    // locally until the utterance finalizes instead of starting a planner turn mid-phrase.
    let cmd = command(goal);
    for sep in [" for ", " on ", " of ", " in ", " under "] {
        if let Some((prefix, tail)) = cmd.split_once(sep) {
            if !tail.trim().is_empty() && has_competing(prefix) {
                return true;
            }
        }
    }
    false
}

pub(crate) fn navigation_reached(goal: &str, snap: &UiSnapshot) -> bool {
    let Some(url) = snap.nodes.iter().find(|n| n.role == "doc").and_then(|n| n.value.as_deref()) else {
        return false;
    };
    let cmd = command(goal);
    let path = url.split(['?', '#']).next().unwrap_or("").trim_end_matches('/');
    if matches!(cmd.as_str(), "open youtube" | "go to youtube") {
        return matches!(path, "https://www.youtube.com" | "https://youtube.com");
    }
    if matches!(cmd.as_str(), "go to my profile" | "click my profile" | "open my profile") {
        // Confirm profile layout as well as the single-component URL. Never infer
        // the current user's identity from a repository owner for dispatch.
        return path.strip_prefix("https://github.com/").is_some_and(|s| !s.is_empty() && !s.contains('/'))
            && snap.nodes.iter().any(|n| n.name.eq_ignore_ascii_case("Edit profile")
                || n.name.eq_ignore_ascii_case("Drag to reorder"));
    }
    latest_video_goal(&cmd) && path.starts_with("https://studio.youtube.com/video/")
        && path.contains("/analytics")
}

fn latest_video_goal(cmd: &str) -> bool {
    let Some(target) = cmd.strip_prefix("click ").or_else(|| cmd.strip_prefix("open "))
        .or_else(|| cmd.strip_prefix("go to ")) else { return false };
    matches!(target, "insights for this latest performing video" | "insights for this latest video"
        | "insights for the latest video" | "insights for my latest video" | "latest video insights"
        | "insights for this latest performance video" | "insights for the latest performing video")
}

pub(crate) fn latest_video_insights(goal: &str, snap: &UiSnapshot) -> Option<LocalLaunch> {
    let cmd = command(goal);
    if !latest_video_goal(&cmd) { return None; }
    let header = snap.nodes.iter().position(|n| n.name.eq_ignore_ascii_case("Latest video performance"))?;
    let mut links = snap.nodes.iter().enumerate().filter(|(_, n)| {
        n.role == "link" && n.name.eq_ignore_ascii_case("Go to video insights") && n.is_enabled
            && !n.is_protected && !n.rect.is_empty()
            && n.value.as_deref().is_some_and(|v| v.starts_with("https://studio.youtube.com/video/") && v.contains("/analytics/"))
    });
    let (pos, link) = links.next()?;
    if links.next().is_some() || pos <= header || pos - header > 20 { return None; }
    Some(LocalLaunch { tool: "click", args: json!({"id":link.id,"name":link.name}), has_trailing_clause: false })
}

pub(crate) fn click_unique_menu_link(goal: &str, snap: &UiSnapshot) -> Option<LocalLaunch> {
    let cmd = command(goal);
    let raw = cmd
        .strip_prefix("click on ")
        .or_else(|| cmd.strip_prefix("click the "))
        .or_else(|| cmd.strip_prefix("click "))
        .or_else(|| cmd.strip_prefix("open the "))
        .or_else(|| cmd.strip_prefix("open "))
        .or_else(|| cmd.strip_prefix("go to the "))
        .or_else(|| cmd.strip_prefix("go to "))
        .or_else(|| cmd.strip_prefix("show me "))
        .or_else(|| cmd.strip_prefix("show "))
        .unwrap_or(&cmd)
        .trim();
    if raw.len() < 4 || raw.contains(" and ") || raw.contains(" then ") {
        return None;
    }
    let clean_target = raw
        .strip_suffix(" link")
        .or_else(|| raw.strip_suffix(" page"))
        .or_else(|| raw.strip_suffix(" menu"))
        .unwrap_or(raw)
        .trim();
    let alt_your = clean_target
        .strip_prefix("my ")
        .map(|rest| format!("your {rest}"));
    let alt_bare = clean_target
        .strip_prefix("my ")
        .or_else(|| clean_target.strip_prefix("your "))
        .map(str::to_string);

    let matches_label = |label: &str| -> bool {
        let l = label.trim().to_ascii_lowercase();
        if l.is_empty() {
            return false;
        }
        if l == clean_target {
            return true;
        }
        if alt_your.as_deref() == Some(l.as_str()) {
            return true;
        }
        if let Some(ref bare) = alt_bare {
            if bare.len() >= 5 && (l == *bare || l == format!("your {bare}") || l == format!("my {bare}")) {
                return true;
            }
        }
        false
    };

    // First look strictly inside open menu overlays (`UiLayer::Menu`)!
    let menu_hits: Vec<&buadive_uia::UiNode> = snap
        .nodes
        .iter()
        .filter(|n| {
            matches!(n.layer, Some(buadive_uia::UiLayer::Menu))
                && matches!(n.role.as_str(), "link" | "menu" | "item" | "btn")
                && n.is_enabled
                && !n.is_protected
                && !n.rect.is_empty()
                && matches_label(&n.name)
        })
        .collect();
    if menu_hits.len() == 1 {
        let node = menu_hits[0];
        let args = json!({"id": node.id, "name": node.name});
        if !buadive_providers::is_consequential_step("click", &args) {
            return Some(LocalLaunch {
                tool: "click",
                args,
                has_trailing_clause: false,
            });
        }
    }
    None
}

/// Zero-LLM local click when a finalized spoken/typed command directly names a unique
/// visible enabled UIA button (e.g. `"show full message"`, `"click show full message"`).
pub(crate) fn click_visible_button(goal: &str, snap: &UiSnapshot) -> Option<LocalLaunch> {
    let cmd = command(goal);
    let raw = cmd
        .strip_prefix("click on ")
        .or_else(|| cmd.strip_prefix("click the "))
        .or_else(|| cmd.strip_prefix("click "))
        .or_else(|| cmd.strip_prefix("press the "))
        .or_else(|| cmd.strip_prefix("press "))
        .or_else(|| cmd.strip_prefix("tap the "))
        .or_else(|| cmd.strip_prefix("tap "))
        .unwrap_or(&cmd)
        .trim();
    let target = raw
        .strip_suffix(" button")
        .or_else(|| raw.strip_suffix(" btn"))
        .unwrap_or(raw)
        .trim();
    if target.len() < 4 || target.contains(" and ") || target.contains(" then ") {
        return None;
    }
    let mut matches = snap.nodes.iter().filter(|n| {
        matches!(n.role.as_str(), "btn" | "link" | "tab")
            && n.is_enabled
            && !n.is_protected
            && !n.rect.is_empty()
            && n.name.trim().eq_ignore_ascii_case(target)
    });
    let node = matches.next()?;
    // Must be unique and non-consequential so Send/Delete/Submit still go through full safety gates
    if matches.next().is_some() {
        return None;
    }
    let args = json!({"id": node.id, "name": node.name});
    if buadive_providers::is_consequential_step("click", &args) {
        return None;
    }
    Some(LocalLaunch {
        tool: "click",
        args,
        has_trailing_clause: false,
    })
}

pub fn playback(goal: &str, snap: &UiSnapshot) -> Option<(&'static str, Value)> {
    let cmd = command(goal);
    let is_youtube_watch = snap.nodes.iter().any(|n| {
        n.role == "doc"
            && n.value
                .as_deref()
                .is_some_and(|url| url.starts_with("https://www.youtube.com/watch?"))
    });
    let is_media_window = is_youtube_watch || {
        let t = snap.window.title.to_ascii_lowercase();
        let p = snap.window.process_name.to_ascii_lowercase();
        [
            "youtube",
            "spotify",
            "netflix",
            "twitch",
            "vlc",
            "media player",
            "prime video",
            "disney+",
            "soundcloud",
        ]
        .iter()
        .any(|k| t.contains(k) || p.contains(k))
    };

    // Helper: click an unambiguous UIA button matching any of the prefixes on YouTube watch
    let find_yt_btn = |prefixes: &[&str]| -> Option<(&'static str, Value)> {
        if !is_youtube_watch {
            return None;
        }
        let mut matches = snap.nodes.iter().filter(|n| {
            n.role == "btn"
                && n.is_enabled
                && prefixes.iter().any(|p| n.name.eq_ignore_ascii_case(p))
        });
        let first = matches.next()?;
        matches
            .next()
            .is_none()
            .then(|| ("click", json!({"id": first.id})))
    };

    match cmd.as_str() {
        "pause" | "pause it" | "pause video" | "pause the video" | "pause this video"
        | "pause music" | "pause the music" => {
            if let Some(hit) = find_yt_btn(&["Pause (k)", "Pause keyboard shortcut k"]) {
                return Some(hit);
            }
            if is_youtube_watch {
                return Some(("hotkey", json!({"keys": "k"})));
            }
            is_media_window.then(|| ("hotkey", json!({"keys": "media_play_pause"})))
        }
        "play" | "play it" | "play video" | "play the video" | "play this video"
        | "resume" | "resume video" | "resume the video" | "resume music" | "unpause" => {
            if let Some(hit) = find_yt_btn(&["Play (k)", "Play keyboard shortcut k"]) {
                return Some(hit);
            }
            if is_youtube_watch {
                return Some(("hotkey", json!({"keys": "k"})));
            }
            is_media_window.then(|| ("hotkey", json!({"keys": "media_play_pause"})))
        }
        "mute" | "mute it" | "mute video" | "mute the video" => {
            if let Some(hit) = find_yt_btn(&["Mute (m)", "Mute keyboard shortcut m"]) {
                return Some(hit);
            }
            if is_youtube_watch {
                return Some(("hotkey", json!({"keys": "m"})));
            }
            Some(("hotkey", json!({"keys": "volume_mute"})))
        }
        "unmute" | "unmute it" | "unmute video" | "unmute the video" => {
            if let Some(hit) = find_yt_btn(&["Unmute (m)", "Unmute keyboard shortcut m"]) {
                return Some(hit);
            }
            if is_youtube_watch {
                return Some(("hotkey", json!({"keys": "m"})));
            }
            Some(("hotkey", json!({"keys": "volume_mute"})))
        }
        "fullscreen" | "full screen" | "make it fullscreen" | "make it full screen" => {
            if let Some(hit) = find_yt_btn(&["Full screen (f)", "Full screen keyboard shortcut f"]) {
                return Some(hit);
            }
            is_media_window.then(|| ("hotkey", json!({"keys": "f"})))
        }
        "exit fullscreen" | "exit full screen" | "leave fullscreen" => {
            if let Some(hit) = find_yt_btn(&["Exit full screen (f)", "Exit full screen keyboard shortcut f"]) {
                return Some(hit);
            }
            is_media_window.then(|| ("hotkey", json!({"keys": "escape"})))
        }
        "skip forward" | "fast forward" | "forward 10 seconds" | "skip 10 seconds" => {
            if is_youtube_watch {
                return Some(("hotkey", json!({"keys": "l"})));
            }
            is_media_window.then(|| ("hotkey", json!({"keys": "right"})))
        }
        "rewind" | "skip back" | "go back 10 seconds" | "rewind 10 seconds" => {
            if is_youtube_watch {
                return Some(("hotkey", json!({"keys": "j"})));
            }
            is_media_window.then(|| ("hotkey", json!({"keys": "left"})))
        }
        "next video" => {
            if is_youtube_watch {
                return Some(("hotkey", json!({"keys": "shift+n"})));
            }
            is_media_window.then(|| ("hotkey", json!({"keys": "media_next"})))
        }
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn location_questions_highlight_one_visible_match_without_opening_it() {
        let make = |name: &str, top| serde_json::from_value::<buadive_uia::UiNode>(json!({
            "id": format!("e{top}"), "role":"item", "name":name, "actions":[],
            "rect":{"left":12, "top":top, "right":252, "bottom":top+24}
        })).unwrap();
        let mut snap = UiSnapshot::default();
        snap.nodes.push(make("Report.pdf", 10));
        snap.nodes.push(make("Report.pdf.bak", 40));
        snap.nodes.push(make("Your payment is due on Friday", 70));
        for goal in ["Show me where the file Report.pdf is", "Where is report.pdf?",
            "Can you point to the Report.pdf file?"] {
            let launch = point_out(goal, &snap).unwrap();
            assert_eq!(launch.tool, "annotate_screen");
            assert_eq!(launch.args["id"], "e10");
        }
        for goal in ["Where is 'payment' written?", "Show me where it says payment is due",
            "Show me where payment is written",
            "Where does it say Friday?"] {
            assert_eq!(point_out(goal, &snap).unwrap().args["id"], "e70");
        }
        snap.nodes.push(make("Payment history", 100));
        for goal in ["Where is payment written", "Where is pay", "Open Report.pdf",
            "Where is missing.pdf", "Show me where report.pdf is and open it"] {
            assert!(point_out(goal, &snap).is_none(), "{goal}");
        }
    }

    #[test]
    fn launch_at_a_clear_clause_boundary() {
        use buadive_core::SteerEvent;
        let partial = |text| SteerEvent::voice_partial(text, text, 3);
        let final_ev = |text| SteerEvent::voice_final(text, 6);

        let yt = early_launch(&partial("Open YouTube and"), None).unwrap();
        assert_eq!((yt.tool, yt.args), launch("Open YouTube").unwrap());
        assert!(yt.has_trailing_clause);

        let docs_mid = early_launch(&partial("Uh, can you open Google Docs and"), None).unwrap();
        assert_eq!(docs_mid.tool, "open_url");
        assert_eq!(docs_mid.args["url"], "https://docs.new");
        assert!(docs_mid.has_trailing_clause);

        let docs_full = early_launch(&final_ev("Open docs and type what's up"), None).unwrap();
        assert_eq!(docs_full.tool, "open_url");
        assert_eq!(docs_full.args["url"], "https://docs.new");
        assert!(docs_full.has_trailing_clause);

        let blender_comma = early_launch(&final_ev("Open Blender, delete the cube"), None).unwrap();
        assert_eq!(blender_comma.tool, "open_app");
        assert_eq!(blender_comma.args["app"], "blender");
        assert!(blender_comma.has_trailing_clause);

        let file_url = early_launch(
            &final_ev("Open file:///C:/Temp/Form.html and fill Full Name"),
            None,
        )
        .unwrap();
        assert_eq!(file_url.tool, "open_url");
        assert_eq!(file_url.args["url"], "file:///C:/Temp/Form.html");
        assert!(file_url.has_trailing_clause);

        assert!(early_launch(&partial("Open YouTube Music"), None).is_none());
        assert!(early_launch(&partial("Open my account"), None).is_none());
        assert!(early_launch(&partial("Don't open YouTube"), None).is_none());
    }

    #[test]
    fn launch_only_exact_goals() {
        assert!(launch("Uh again you open Youtube.").is_some());
        assert_eq!(
            launch("Uh, can you open Google Docs.").unwrap().1["url"],
            "https://docs.new"
        );
        assert!(launch("open youtube and find music").is_none());
        assert!(launch("do not open YouTube").is_none());
        assert!(launch("open youtube.example").is_none());
        assert!(playback("pause it", &UiSnapshot::default()).is_none());
    }

    #[test]
    fn fast_paths_scroll_nav_and_youtube_video_queries() {
        use buadive_core::SteerEvent;
        let final_ev = |text| SteerEvent::voice_final(text, 6);
        let partial_ev = |text| SteerEvent::voice_partial(text, text, 4);

        let sc = early_launch(&final_ev("Can you scroll down?"), None).unwrap();
        assert_eq!(sc.tool, "scroll");
        assert_eq!(sc.args["direction"], "down");
        assert!(!sc.has_trailing_clause);

        let sc_up = early_launch(&final_ev("Please scroll back up."), None).unwrap();
        assert_eq!(sc_up.tool, "scroll");
        assert_eq!(sc_up.args["direction"], "up");
        assert_eq!(sc_up.args["amount"], 3);

        let sc_little = early_launch(&final_ev("A little up."), None).unwrap();
        assert_eq!(sc_little.tool, "scroll");
        assert_eq!(sc_little.args["direction"], "up");
        assert_eq!(sc_little.args["amount"], 2);

        let sc_lot = early_launch(&final_ev("Scroll back up a lot"), None).unwrap();
        assert_eq!(sc_lot.args["amount"], 6);

        // "go to a Google Doc" prefers switching to an existing Google Docs tab (fallback docs.new)
        // instead of creating a duplicate blank doc, while "go back to my profile on GitHub" defers to Cloud LLM!
        let go_doc = early_launch(&final_ev("Can you go to a Google Doc?"), None).unwrap();
        assert_eq!(go_doc.tool, "switch_tab");
        assert_eq!(go_doc.args["target"], "google docs");
        assert_eq!(go_doc.args["fallback_url"], "https://docs.new");
        assert!(early_launch(&final_ev("Okay, so can you go back to my profile on GitHub?"), None).is_none());

        let yt = early_launch(&final_ev("Can you open sky dive's launch video on youtube?"), None).unwrap();
        assert_eq!(yt.tool, "open_url");
        assert_eq!(
            yt.args["url"],
            "https://www.youtube.com/results?search_query=sky+dive%27s+launch+video"
        );
        assert!(yt.has_trailing_clause);

        let yt_put = early_launch(&final_ev("Put a youtube video about rust async"), None).unwrap();
        assert_eq!(yt_put.tool, "open_url");
        assert_eq!(
            yt_put.args["url"],
            "https://www.youtube.com/results?search_query=rust+async"
        );
        assert!(yt_put.has_trailing_clause);

        let yt_search = early_launch(&final_ev("Search youtube for blender donut"), None).unwrap();
        assert_eq!(yt_search.tool, "open_url");
        assert!(!yt_search.has_trailing_clause);

        // Partial "Search youtube for..." waits until utterance finishes so query isn't cut off
        assert!(early_launch(&partial_ev("Search youtube for blender"), None).is_none());

        let back = early_launch(&final_ev("Go back"), None).unwrap();
        assert_eq!(back.tool, "hotkey");
        assert_eq!(back.args["keys"], BACK);

        let browser_q = early_launch(&final_ev("Can you open Krillian on my browser?"), None).unwrap();
        assert_eq!(browser_q.tool, "open_url");
        assert_eq!(browser_q.args["url"], "https://krillion.io/");
        assert!(!browser_q.has_trailing_clause);

        let browser_other = early_launch(&final_ev("Can you open zombocom on my browser?"), None).unwrap();
        assert_eq!(browser_other.tool, "open_url");
        assert_eq!(browser_other.args["url"], "https://www.google.com/search?q=zombocom");

        let excal = early_launch(&final_ev("Open excalidraw"), None).unwrap();
        assert_eq!(excal.args["url"], "https://excalidraw.com/");

        let bare = early_launch(&final_ev("Open krea.ai"), None).unwrap();
        assert_eq!(bare.args["url"], "https://krea.ai");

        let dl = early_launch(&final_ev("Can you open my file explorer and go to downloads"), None).unwrap();
        assert_eq!(dl.tool, "open_path");
        assert_eq!(dl.args["path"], "Downloads");
        assert!(!dl.has_trailing_clause);

        let chess = early_launch(&final_ev("Cool so can you go to chess.com"), None).unwrap();
        assert_eq!(chess.args["url"], "https://www.chess.com/");

        let li = early_launch(&final_ev("But can you open LinkedIn"), None).unwrap();
        assert_eq!(li.args["url"], "https://www.linkedin.com/");

        // Regression for S278: "Google Docs, which he opened." must switch to the open Google Docs
        // tab (with trailing clause), NEVER hijack into `google.com/search?q=docs...`!
        let gd = early_launch(&final_ev("Google Docs, which he opened."), None).unwrap();
        assert_eq!(gd.tool, "switch_tab");
        assert_eq!(gd.args["target"], "google docs");
        assert!(gd.has_trailing_clause);
        assert!(early_launch(&final_ev("Google Drive folder from earlier"), None).is_none());

        let g = early_launch(&final_ev("Search rust async on google"), None).unwrap();
        assert_eq!(g.args["url"], "https://www.google.com/search?q=rust+async");

        let br = early_launch(&final_ev("Ok, can you open my browser?"), None).unwrap();
        assert_eq!(br.tool, "window_control");
        assert_eq!(br.args["title"], "browser");

        let kr = early_launch(&final_ev("Can you open grillian in this."), None).unwrap();
        assert_eq!(kr.tool, "open_url");
        assert_eq!(kr.args["url"], "https://krillion.io/");
    }

    #[test]
    fn disambiguates_go_back_history_vs_go_back_to_target_and_blocks_partial_alt_left() {
        use buadive_core::SteerEvent;
        let partial = |text| SteerEvent::voice_partial(text, text, 3);
        let final_ev = |text| SteerEvent::voice_final(text, 5);

        // CRITICAL: Mid-sentence partial "Now go back." MUST NOT fire alt+left!
        assert!(early_launch(&partial("Now go back."), None).is_none());
        assert!(early_launch(&partial("Go back"), None).is_none());
        // Partial STT mishearing "Now go back to our screen" MUST NOT fire!
        assert!(early_launch(&partial("Now go back to our"), None).is_none());
        assert!(early_launch(&final_ev("Now go back to our screen"), None).is_none());

        // Finalized pure "Now go back." or "Go back to the previous page" DOES use alt+left
        let hist = early_launch(&final_ev("Now go back."), None).unwrap();
        assert_eq!(hist.tool, "hotkey");
        assert_eq!(hist.args["keys"], BACK);
        let prev_pg = early_launch(&final_ev("Go back to the previous page"), None).unwrap();
        assert_eq!(prev_pg.tool, "hotkey");
        assert_eq!(prev_pg.args["keys"], BACK);

        // "Now go back to WhatsApp." MUST route to switch_tab (never alt+left, never blind duplicate open_url!)
        let wa = early_launch(&final_ev("Now go back to WhatsApp."), None).unwrap();
        assert_eq!(wa.tool, "switch_tab");
        assert_eq!(wa.args["target"], "whatsapp");
        assert_eq!(wa.args["fallback_url"], "https://web.whatsapp.com/");
        assert!(!wa.has_trailing_clause);

        // Multi-clause "Go back to WhatsApp and message Saim" switches tab immediately and continues!
        let wa_multi = early_launch(&final_ev("Go back to WhatsApp and message Saim"), None).unwrap();
        assert_eq!(wa_multi.tool, "switch_tab");
        assert_eq!(wa_multi.args["target"], "whatsapp");
        assert!(wa_multi.has_trailing_clause);

        // Returning to desktop app or browser works too, and NEVER targets BUA Dive itself!
        let paint = early_launch(&final_ev("Switch back to Paint"), None).unwrap();
        assert_eq!(paint.tool, "switch_tab");
        assert_eq!(paint.args["fallback_app"], "paint");
        let br = early_launch(&final_ev("Go back to my browser"), None).unwrap();
        assert_eq!(br.tool, "window_control");
        assert_eq!(br.args["title"], "browser");
        assert!(early_launch(&final_ev("Go back to BUA Dive"), None).is_none());

        // Demo-grade generalized mid-sentence launches:
        let lofi = early_launch(&final_ev("Open lofi music in YouTube"), None).unwrap();
        assert_eq!(lofi.tool, "open_url");
        assert_eq!(lofi.args["url"], "https://www.youtube.com/results?search_query=lofi+music");
        assert!(lofi.has_trailing_clause);

        let bl = early_launch(&final_ev("Now make it in Blender"), None).unwrap();
        assert_eq!(bl.tool, "open_app");
        assert_eq!(bl.args["app"], "blender");
        assert!(bl.has_trailing_clause);

        let kr_play = early_launch(&final_ev("Play Krillion for me and guess the hardest things"), None).unwrap();
        assert_eq!(kr_play.tool, "switch_tab");
        assert_eq!(kr_play.args["target"], "krillion");
        assert!(kr_play.has_trailing_clause);

        // Single-letter "go to x" on partial speech must NOT launch x.com (prefix of "xcalidraw"!)
        assert!(early_launch(&partial("go to x"), None).is_none());
        let x_final = early_launch(&final_ev("go to x"), None).unwrap();
        assert_eq!(x_final.args["url"], "https://x.com/");
        let xcali = early_launch(&final_ev("go to xcalidraw"), None).unwrap();
        assert_eq!(xcali.args["url"], "https://excalidraw.com/");
        let xcaly = early_launch(&final_ev("Open Xcalydraw"), None).unwrap();
        assert_eq!(xcaly.args["url"], "https://excalidraw.com/");
        let excal = early_launch(&final_ev("Open Excalibur"), None).unwrap();
        assert_eq!(excal.args["url"], "https://excalidraw.com/");
        let g2048 = early_launch(&final_ev("Open 2048 game"), None).unwrap();
        assert_eq!(g2048.args["url"], "https://play2048.co/");
        // Finalized bare well-known site ("LinkedIn.") fast-switches locally in <50ms!
        let bare_li = early_launch(&final_ev("LinkedIn."), None).unwrap();
        assert_eq!(bare_li.tool, "switch_tab");
        assert_eq!(bare_li.args["fallback_url"], "https://www.linkedin.com/");

        // Instant <20ms mini-actions (edit, zoom, tabs, scroll, volume, media)
        assert_eq!(early_launch(&final_ev("Undo"), None).unwrap().args["keys"], key("z"));
        assert_eq!(early_launch(&final_ev("Redo that"), None).unwrap().args["keys"], REDO);
        assert_eq!(early_launch(&final_ev("Copy that"), None).unwrap().args["keys"], key("c"));
        assert_eq!(early_launch(&final_ev("Paste here"), None).unwrap().args["keys"], key("v"));
        assert_eq!(early_launch(&final_ev("Zoom in"), None).unwrap().args["keys"], key("+"));
        assert_eq!(early_launch(&final_ev("Next tab"), None).unwrap().args["keys"], "ctrl+tab");
        assert_eq!(early_launch(&final_ev("Page down"), None).unwrap().args["keys"], "pagedown");
        assert_eq!(early_launch(&final_ev("Volume up"), None).unwrap().args["keys"], "volume_up");

        // Playback mini-actions work across Spotify/YouTube/general media players
        let mut yt_snap = UiSnapshot::default();
        yt_snap.window.title = "Spotify".into();
        yt_snap.window.process_name = "Spotify.exe".into();
        assert_eq!(playback("Pause", &yt_snap).unwrap().1["keys"], "media_play_pause");
        assert_eq!(playback("Play", &yt_snap).unwrap().1["keys"], "media_play_pause");
        assert_eq!(playback("Mute", &yt_snap).unwrap().1["keys"], "volume_mute");
        assert_eq!(playback("Skip forward", &yt_snap).unwrap().1["keys"], "right");
    }

    #[test]
    fn arabic_commands_use_the_same_local_actions() {
        let event = |text: &str| buadive_core::SteerEvent::voice_final(text, text.split_whitespace().count());
        for (text, tool, trailing) in [
            ("افتح الحاسبة.", "open_app", false),
            ("افتح التحميلات.", "open_path", false),
            ("انزل لتحت.", "scroll", false),
            ("أغلق التبويب", "hotkey", false),
            ("ارجع إلى YouTube", "switch_tab", false),
            ("افتح YouTube ثم ابحث عن درس برمجة.", "open_url", true),
            ("افتح المفكرة، وبعدين اكتب مرحبا", "open_app", true),
        ] {
            let launch = early_launch(&event(text), None).unwrap_or_else(|| panic!("{text}"));
            assert_eq!((launch.tool, launch.has_trailing_clause), (tool, trailing), "{text}");
        }
        for text in ["ارسم بيت وشجرة", "افتح فيديو عن القطط", "لا تفتح الحاسبة"] {
            assert!(early_launch(&event(text), None).is_none(), "{text}");
        }
    }

    #[test]
    fn hebrew_commands_use_the_same_local_actions() {
        let event = |text: &str| buadive_core::SteerEvent::voice_final(text, text.split_whitespace().count());
        for (text, tool, trailing) in [
            ("תפתח את המחשבון.", "open_app", false),
            ("תפתח את ההורדות.", "open_path", false),
            ("תגלול למטה.", "scroll", false),
            ("תסגור את הלשונית", "hotkey", false),
            ("תחזור ליוטיוב", "switch_tab", false),
            ("תפתח יוטיוב ותחפש שיעור גיטרה.", "open_url", true),
            ("תפתח את פנקס הרשימות, ואז תכתוב שלום", "open_app", true),
        ] {
            let launch = early_launch(&event(text), None).unwrap_or_else(|| panic!("{text}"));
            assert_eq!((launch.tool, launch.has_trailing_clause), (tool, trailing), "{text}");
        }
        for text in ["תצייר בית ועץ", "תפתח סרטון על חתולים", "אל תפתח את המחשבון", "לא לפתוח את המחשבון"] {
            assert!(early_launch(&event(text), None).is_none(), "{text}");
        }
    }

    #[test]
    fn russian_commands_use_the_same_local_actions() {
        let event = |text: &str| buadive_core::SteerEvent::voice_final(text, text.split_whitespace().count());
        for (text, tool, trailing) in [
            ("Открой калькулятор.", "open_app", false),
            ("Открой загрузки.", "open_path", false),
            ("Прокрути вниз.", "scroll", false),
            ("Закрой вкладку", "hotkey", false),
            ("Вернись в YouTube", "switch_tab", false),
            ("Открой YouTube и найди урок по гитаре.", "open_url", true),
            ("Открой блокнот, потом напиши привет", "open_app", true),
        ] {
            let launch = early_launch(&event(text), None).unwrap_or_else(|| panic!("{text}"));
            assert_eq!((launch.tool, launch.has_trailing_clause), (tool, trailing), "{text}");
        }
        for text in ["Нарисуй дом и дерево", "Открой видео про котов", "Не открывай калькулятор"] {
            assert!(early_launch(&event(text), None).is_none(), "{text}");
        }
    }

    #[test]
    fn romanian_commands_use_the_same_local_actions() {
        let event = |text: &str| buadive_core::SteerEvent::voice_final(text, text.split_whitespace().count());
        for (text, tool, trailing) in [
            ("Deschide calculatorul.", "open_app", false),
            ("Deschide descărcările.", "open_path", false),
            ("Derulează în jos.", "scroll", false),
            ("Închide tabul", "hotkey", false),
            ("Întoarce-te la YouTube", "switch_tab", false),
            ("Deschide YouTube și caută o lecție de chitară.", "open_url", true),
            ("Deschide Notepad, apoi scrie salut", "open_app", true),
        ] {
            let launch = early_launch(&event(text), None).unwrap_or_else(|| panic!("{text}"));
            assert_eq!((launch.tool, launch.has_trailing_clause), (tool, trailing), "{text}");
        }
        for text in ["Desenează o casă și un copac", "Deschide videoclipul cu pisici", "Nu deschide calculatorul"] {
            assert!(early_launch(&event(text), None).is_none(), "{text}");
        }
        // Heard while "Salut, deschide folderul descărcări" is still being said.
        for text in ["Salut, deschide fur.", "Salut, deschide folderul."] {
            let half = buadive_core::SteerEvent::voice_partial(text, text, 3);
            assert!(early_launch(&half, None).is_none(), "{text}");
        }
    }

    #[test]
    fn french_commands_use_the_same_local_actions() {
        let event = |text: &str| buadive_core::SteerEvent::voice_final(text, text.split_whitespace().count());
        for (text, tool, trailing) in [
            ("Ouvre la calculatrice.", "open_app", false),
            ("Ouvre mes téléchargements.", "open_path", false),
            ("Descends.", "scroll", false),
            ("Descends tout en bas", "hotkey", false),
            ("Tu peux fermer l'onglet ?", "hotkey", false),
            ("Monte le son", "hotkey", false),
            ("Réduis la fenêtre", "window_control", false),
            ("Retourne sur YouTube", "switch_tab", false),
            ("Faut ouvrir WhatsApp", "open_url", false),
            ("Va sur jumia.ci", "open_url", false),
            ("Cherche Himra sur YouTube", "open_url", false),
            ("Mets Tiken Jah sur YouTube", "open_url", true),
            ("Cherche la météo à Bouaké sur Google", "open_url", false),
            ("Ouvre YouTube et mets la première vidéo.", "open_url", true),
            ("Ouvre le bloc-notes, puis écris bonjour", "open_app", true),
        ] {
            let launch = early_launch(&event(text), None).unwrap_or_else(|| panic!("{text}"));
            assert_eq!((launch.tool, launch.has_trailing_clause), (tool, trailing), "{text}");
        }
        assert_eq!(early_launch(&event("Cherche l'histoire d'Onoda sur YouTube"), None).unwrap().args["url"],
            "https://www.youtube.com/results?search_query=l%27histoire+d%27Onoda");
        for text in [
            "Dessine une maison et un arbre", "Ouvre la vidéo de chats", "N'ouvre pas la calculatrice", "Ne ferme pas l'onglet",
            // No installed program has this name, so the model decides.
            "Ouvre Pycharm",
        ] {
            assert!(early_launch(&event(text), None).is_none(), "{text}");
        }
        // Heard while "Ouvre le dossier Téléchargements" is still being said.
        for text in ["Ouvre le", "Ouvre le dossier", "Va sur"] {
            let half = buadive_core::SteerEvent::voice_partial(text, text, 2);
            assert!(early_launch(&half, None).is_none(), "{text}");
        }
    }

    #[test]
    fn chinese_commands_use_the_same_local_actions() {
        let event = |text: &str| buadive_core::SteerEvent::voice_final(text, text.split_whitespace().count().max(1));
        for (text, tool, trailing) in [
            ("帮我打开计算器。", "open_app", false),
            ("打开下载文件夹。", "open_path", false),
            ("往下滑。", "scroll", false),
            ("滑到底部", "hotkey", false),
            ("关闭标签页", "hotkey", false),
            ("调大音量", "hotkey", false),
            ("最小化窗口", "window_control", false),
            ("回到 YouTube", "switch_tab", false),
            ("在YouTube搜索 Rust 教程", "open_url", false),
            ("打开谷歌搜索明天天气", "open_url", false),
        ] {
            let launch = early_launch(&event(text), None).unwrap_or_else(|| panic!("{text}"));
            assert_eq!((launch.tool, launch.has_trailing_clause), (tool, trailing), "{text}");
        }
        assert_eq!(
            early_launch(&event("在YouTube搜索 Rust 教程"), None).unwrap().args["url"],
            "https://www.youtube.com/results?search_query=Rust+%E6%95%99%E7%A8%8B"
        );
        for text in [
            "画一个房子和一棵树",
            "不要打开计算器",
            "别关闭标签页",
            "打开 https://example.com/path",
        ] {
            assert!(early_launch(&event(text), None).is_none(), "{text}");
        }
        for text in ["打开", "帮我打开", "搜索"] {
            let half = buadive_core::SteerEvent::voice_partial(text, text, 1);
            assert!(early_launch(&half, None).is_none(), "{text}");
        }
    }

    #[test]
    fn bengali_commands_use_the_same_local_actions() {
        let event = |text: &str| buadive_core::SteerEvent::voice_final(text, text.split_whitespace().count());
        for (text, tool, trailing) in [
            ("খোলো ক্যালকুলেটর।", "open_app", false),
            ("খোলো ডাউনলোড ফোল্ডার।", "open_path", false),
            ("স্ক্রল করো নিচে।", "scroll", false),
            ("ট্যাব বন্ধ করো", "hotkey", false),
            ("ফিরে যাও ইউটিউবে", "switch_tab", false),
        ] {
            let launch = early_launch(&event(text), None).unwrap_or_else(|| panic!("{text}"));
            assert_eq!((launch.tool, launch.has_trailing_clause), (tool, trailing), "{text}");
        }
        for text in ["একটা ঘর আঁকো", "খোলো ভিডিও ক্যাটদের নিয়ে", "খোলো না ক্যালকুলেটর"] {
            assert!(early_launch(&event(text), None).is_none(), "{text}");
        }
    }

    #[test]
    fn launches_immediately_through_cohere_pause_punctuation_and_clicks_visible_button() {
        let partial = |text: &str| {
            buadive_core::SteerEvent::voice_partial(text, text, text.split_whitespace().count())
        };
        let final_ev = |text: &str| {
            buadive_core::SteerEvent::voice_final(text, text.split_whitespace().count())
        };

        // Exact Cohere 2 live partial transcripts from real logs
        let docs = early_launch(&partial("Can you? Okay, can you? Open docs and"), None).unwrap();
        assert_eq!(docs.tool, "open_url");
        assert_eq!(docs.args["url"], "https://docs.new");
        assert!(docs.has_trailing_clause);

        let yt = early_launch(&partial("Okay, uh, can you open a YouTube?"), None).unwrap();
        assert_eq!(yt.tool, "open_url");
        assert_eq!(yt.args["url"], "https://www.youtube.com/");

        let ttt = early_launch(
            &partial("Uh, can you open? uh, tic-tac-toe on browser and"),
            None,
        )
        .unwrap();
        assert_eq!(ttt.tool, "open_url");
        assert_eq!(ttt.args["url"], "https://www.google.com/search?q=tic+tac+toe");
        assert!(ttt.has_trailing_clause);

        let mut snap = UiSnapshot::default();
        snap.nodes.push(buadive_uia::UiNode {
            id: "e56".into(),
            role: "btn".into(),
            name: "Show full message".into(),
            rect: buadive_uia::Rect {
                left: 100,
                top: 200,
                right: 220,
                bottom: 230,
            },
            is_enabled: true,
            ..Default::default()
        });
        let btn = click_visible_button("Uh, can you show full message?", &snap).unwrap();
        assert_eq!(btn.tool, "click");
        assert_eq!(btn.args["id"], "e56");
        assert_eq!(early_launch(&final_ev("play tic-tac-toe for me"), None).unwrap().args["url"],
            "https://www.google.com/search?q=tic+tac+toe");
    }
}

#[test]
fn corrections_only_strip_no_before_an_exact_wheel_request() {
    assert!(instant_scroll("no scroll up").is_some());
    assert!(instant_scroll("no, scroll down").is_some());
    assert!(instant_scroll("no, go to top").is_none());
    assert!(instant_scroll("no, do not scroll down").is_none());
    assert_eq!(instant_scroll("scroll down this list").unwrap().1["require_panel"], true);
}

#[test]
fn locate_real_spoken_metrics_without_clicking_them() {
    use buadive_uia::{UiNode, Rect};
    let q = "Uh, can you show me where I can see the number of contributions in the last year?";
    assert_eq!(location_query(q).as_deref(), Some("contributions in the last year"));
    let mut snap = UiSnapshot::default();
    snap.nodes.push(UiNode {role:"doc".into(),value:Some("https://github.com/example/project".into()),..Default::default()});
    snap.nodes.push(UiNode {role:"btn".into(),name:"Unstar example/project".into(),id:"e63".into(),
        rect:Rect{left:0,top:0,right:100,bottom:25}, ..Default::default()});
    let hit = point_out("Uh, can you point where I can see the number of stars on this repo?", &snap).unwrap();
    assert_eq!((hit.tool,hit.args["id"].as_str()),("annotate_screen",Some("e63")));
}

#[test]
fn navigation_retirement_does_not_discard_trailing_work() {
    let snap = UiSnapshot { nodes:vec![buadive_uia::UiNode {
        role:"doc".into(), value:Some("https://www.youtube.com/".into()), ..Default::default()
    }],..Default::default() };
    assert!(navigation_reached("Uh, can you open YouTube?", &snap));
    assert!(!navigation_reached("Open YouTube and play a video", &snap));
    assert!(!navigation_reached("Open YouTube Studio", &snap));
}

/// Relative switches and launcher toggles cannot safely be retried.
#[cfg(target_os = "linux")]
pub(crate) fn absolute_workspace(text: &str) -> Option<Value> {
    let args = desktop_command(&command(text))?;
    (args["action"] == "workspace").then_some(args)
}

#[cfg(target_os = "linux")]
fn desktop_command(cmd: &str) -> Option<Value> {
    let mut cmd = cmd;
    while let Some(tail) = ["skydive", "sky dive", "bua dive", "buadive", "dive", "please", "can you", "could you", "i want you to", "i need you to", "i'd like you to"]
        .iter().find_map(|p| cmd.strip_prefix(p).filter(|tail| tail.starts_with([' ', ',']))) {
        cmd = tail.trim_start_matches([' ', ',']);
    }
    let words: Vec<_> = cmd.split_whitespace().collect();
    let number = |n: &str| {
        // The recognizer can spell the spoken workspace number as "too".
        let n = if n == "too" { "two" } else { n };
        let names = ["one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve"];
        n.parse::<u16>().ok().filter(|n| (1..=999).contains(n))
            .or_else(|| names.iter().position(|name| *name == n).map(|i| (i + 1) as u16))
    };
    Some(match words.as_slice() {
        ["switch" | "go", "to", "workspace" | "desktop", n] | ["workspace", n] => {
            json!({"action":"workspace","workspace":number(n)?})
        }
        [
            "move",
            "this" | "the",
            "window" | "tile",
            "to",
            "workspace" | "desktop",
            n,
        ]
        | ["move", "window" | "tile", "to", "workspace" | "desktop", n] => {
            json!({"action":"move_to_workspace","workspace":number(n)?})
        }
        [
            "move",
            "tile" | "window",
            d @ ("left" | "right" | "up" | "down"),
        ] => json!({"action":"move_tile","direction":d}),
        ["next", "workspace"] | ["switch", "to", "next", "workspace"] => {
            json!({"action":"next_workspace"})
        }
        ["previous", "workspace"] | ["switch", "to", "previous", "workspace"] => {
            json!({"action":"previous_workspace"})
        }
        ["open" | "show", "app" | "application", "launcher"]
        | ["open", "the", "app", "launcher"] => json!({"action":"launcher"}),
        _ => return None,
    })
}

#[cfg(all(test, target_os = "linux"))]
#[test]
fn early_workspace_needs_a_voice_clause_and_an_absolute_target() {
    use buadive_core::{SteerEvent, SteerSignal};
    let phrase = "Switch to workspace three";
    let event = SteerEvent::voice_partial(phrase, phrase, 4);
    assert!(early_launch(&event, None).is_none());
    let action = early_launch(&event.with_signal(SteerSignal::DirectLocal), None).unwrap();
    assert_eq!(action.tool, "window_control");
    assert_eq!(action.args["workspace"], 3);
    assert!(action.has_trailing_clause);
    for text in ["switch to workspace", "switch to next workspace", "open app launcher",
        "move this window to workspace three", "go to workspace 0", "go to workspace 3 or 4",
        "type hello", "open docs", "I told him to go to workspace three"]
    {
        assert!(absolute_workspace(text).is_none(), "{text}");
    }
}

#[cfg(all(test, target_os = "linux"))]
#[test]
fn desktop_commands_wait_for_complete_speech() {
    assert_eq!(
        launch("switch to workspace 3"),
        Some((
            "window_control",
            json!({"action":"workspace","workspace":3})
        ))
    );
    assert!(launch_with_catalog_state("switch to workspace 3", false, None).is_none());
    assert_eq!(launch("move tile left").unwrap().1["direction"], "left");
    assert_eq!(launch("open app launcher").unwrap().1["action"], "launcher");
    assert!(desktop_command("workspace 3 and close everything").is_none());
    assert!(desktop_command("workspace 0").is_none());
    for phrase in ["Okay, I want you to go to workspace two.", "Hey Skydive, switch to workspace two", "Go to workspace too."] {
        assert_eq!(launch(phrase), Some(("window_control", json!({"action":"workspace","workspace":2}))));
        assert!(launch_with_catalog_state(phrase, false, None).is_none());
    }
    assert!(desktop_command("do not go to workspace two").is_none());
}

//! Optional Linux routing for short requests that missed the local controller.
//! Jev only sees the command. The target, key chords and desktop arguments are local.
use crate::{gate::WindowBinding, local::LocalLaunch};
use buadive_core::{AppConfig, SteerEvent, SteerSignal, SteerSource, SteeringHub};
use buadive_providers::jev::{self, Navigation};
use buadive_uia::UiSnapshot;
use buadive_voice::audience;
use serde_json::json;

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Topic {
    Workspace(Option<u16>),
    Launcher,
    Tab,
    Scroll,
}

fn number(word: &str) -> Option<u16> {
    let names = [
        ["one", "first", "en", "første"],
        ["two", "second", "to", "anden"],
        ["three", "third", "tre", "tredje"],
        ["four", "fourth", "fire", "fjerde"],
        ["five", "fifth", "fem", "femte"],
        ["six", "sixth", "seks", "sjette"],
        ["seven", "seventh", "syv", "syvende"],
        ["eight", "eighth", "otte", "ottende"],
        ["nine", "ninth", "ni", "niende"],
        ["ten", "tenth", "ti", "tiende"],
    ];
    names
        .iter()
        .position(|row| row.contains(&word))
        .map(|n| n as u16 + 1)
        .or_else(|| word.parse::<u16>().ok().filter(|n| (1..=999).contains(n)))
}

// Limit what can leave this device even if a command contains a navigation word.
// Do not forward URLs, quoted payloads, identifiers, private free text or compound requests.
fn topic(input: &SteerEvent) -> Option<Topic> {
    if !input.is_final
        || !input.text_changed
        || input.signal != SteerSignal::Speech
        || !matches!(
            input.source,
            SteerSource::TextFinal | SteerSource::VoiceFinal
        )
        || input.text.len() > 128
        || audience::follow_up(&input.text)
        || (input.source == SteerSource::VoiceFinal
            && (!audience::can_steer_early(&input.text, true)
                || audience::side_conversation(&input.text)))
    {
        return None;
    }
    let text = input
        .text
        .trim()
        .trim_end_matches(['.', '!', '?'])
        .to_lowercase();
    let words: Vec<_> = text.split_whitespace().collect();
    if !(2..=16).contains(&words.len()) {
        return None;
    }
    let mut subject = None;
    let mut target = None;
    let mut direction = None;
    for (i, &word) in words.iter().enumerate() {
        let item = match word {
            "workspace" | "desktop" | "skrivebord" | "arbejdsområde" => Topic::Workspace(None),
            "launcher" | "appmenu" | "appstarter" | "programstarter" => Topic::Launcher,
            "tab" | "fane" | "faneblad" => Topic::Tab,
            "scroll" | "scrolling" | "page" | "rul" | "siden" | "side" => Topic::Scroll,
            "to" if i == 0 || !matches!(words[i - 1], "skrivebord" | "arbejdsområde") => continue,
            "en" if words.get(i + 1) == Some(&"fane") => continue,
            "skydive" | "bua" | "dive" | "buadive" | "hey" | "please" | "can" | "could"
            | "would" | "you" | "i" | "like" | "me" | "the" | "a" | "this" | "my" | "on"
            | "that" | "is" | "in" | "of" | "by" | "from" | "for" | "over" | "there" | "switch"
            | "go" | "take" | "jump" | "show" | "open" | "bring" | "pull" | "get" | "put"
            | "head" | "hop" | "navigate" | "flip" | "change" | "see" | "view" | "give" | "let"
            | "across" | "back" | "through" | "current" | "before" | "after" | "application"
            | "app" | "system" | "virtual" | "browser" | "web" | "number" | "just" | "little"
            | "bit" | "slightly" | "further" | "farther" | "more" | "nudge" | "some" | "hej"
            | "kan" | "du" | "lige" | "mig" | "til" | "på" | "det" | "den" | "et" | "gå"
            | "tag" | "skift" | "vis" | "åbn" | "lidt" | "længere" | "venligst" | "virtuelle"
            | "nummer" | "min" | "mod" => continue,
            "previous" | "prior" | "left" | "forrige" | "venstre" | "next" | "right" | "næste"
            | "højre" | "down" | "lower" | "ned" | "up" | "higher" | "op" => {
                if direction.replace(word).is_some() {
                    return None;
                }
                continue;
            }
            _ => {
                if word.len() > 3 && word.chars().all(|c| c.is_numeric()) {
                    return None;
                }
                if target.replace(number(word)?).is_some() {
                    return None;
                }
                continue;
            }
        };
        if subject.replace(item).is_some_and(|prior| prior != item) {
            return None;
        }
    }
    match (subject?, target, direction) {
        (Topic::Workspace(_), Some(n), None) => Some(Topic::Workspace(Some(n))),
        (subject, None, _) => Some(subject),
        _ => None,
    }
}

fn action(topic: Topic, selection: Navigation, text: &str) -> Option<LocalLaunch> {
    use Navigation::*;
    // Reject a wrong direction even on a highly confident response.
    let lower = text.to_lowercase();
    let conflicts = lower
        .split(|c: char| !c.is_alphabetic())
        .any(|word| match word {
            "previous" | "prior" | "left" | "forrige" | "venstre" => {
                !matches!(selection, PreviousTab | PreviousWorkspace)
            }
            "next" | "right" | "næste" | "højre" => !matches!(selection, NextTab | NextWorkspace),
            "down" | "lower" | "ned" => selection != ScrollDown,
            "up" | "higher" | "op" => !matches!(selection, ScrollUp | AppLauncher),
            _ => false,
        });
    if conflicts {
        return None;
    }
    let (tool, args) = match (topic, selection) {
        (Topic::Workspace(Some(n)), NumberedWorkspace) => (
            "window_control",
            json!({"action":"workspace","workspace":n}),
        ),
        (Topic::Workspace(None), NextWorkspace) => {
            ("window_control", json!({"action":"next_workspace"}))
        }
        (Topic::Workspace(None), PreviousWorkspace) => {
            ("window_control", json!({"action":"previous_workspace"}))
        }
        (Topic::Launcher, AppLauncher) => ("window_control", json!({"action":"launcher"})),
        (Topic::Tab, NextTab) => ("hotkey", json!({"keys":"ctrl+tab"})),
        (Topic::Tab, PreviousTab) => ("hotkey", json!({"keys":"ctrl+shift+tab"})),
        (Topic::Scroll, ScrollDown) => ("scroll", json!({"direction":"down","amount":4})),
        (Topic::Scroll, ScrollUp) => ("scroll", json!({"direction":"up","amount":4})),
        _ => return None,
    };
    Some(LocalLaunch {
        tool,
        args,
        has_trailing_clause: false,
    })
}

#[derive(Clone)]
pub(crate) struct Hint {
    input: SteerEvent,
    generation: u64,
    epoch: u64,
    pub window: Option<WindowBinding>,
    pub launch: LocalLaunch,
}

impl Hint {
    pub fn applies(&self, input: &SteerEvent, hub: &SteeringHub) -> bool {
        !hub.is_cancelled()
            && !hub.is_paused()
            && self.epoch == hub.cancel_epoch()
            && self.generation == hub.intent_generation()
            && self.input.text == input.text
            && self.input.source == input.source
            && self.input.session == input.session
            && self.input.utterance == input.utterance
            && self.input.revision == input.revision
            && self.input.signal == input.signal
            && self.input.queued_epoch == input.queued_epoch
            && input.is_final
    }
}

pub(crate) async fn classify(
    input: &SteerEvent,
    cfg: &AppConfig,
    snapshot: Option<&UiSnapshot>,
    hub: &SteeringHub,
) -> Option<Hint> {
    let subject = topic(input)?;
    if !jev::is_configured() || hub.is_paused() || hub.is_cancelled() {
        return None;
    }
    if snapshot.is_some_and(|s| {
        s.is_excluded_window
            || cfg.is_app_excluded(&s.window.process_name, &s.window.title)
            || s.nodes.iter().any(|n| n.has_focus && n.is_protected)
    }) {
        return None;
    }
    let window = if matches!(subject, Topic::Tab | Topic::Scroll) {
        let w = &snapshot?.window;
        if !w.is_foreground
            || w.hwnd == 0
            || buadive_uia::is_self_window(w)
            || (subject == Topic::Tab && !buadive_uia::is_browser_process(&w.process_name))
        {
            return None;
        }
        Some(WindowBinding {
            hwnd: w.hwnd,
            process_name: w.process_name.clone(),
            title: w.title.clone(),
        })
    } else {
        None
    };
    let generation = hub.intent_generation();
    let epoch = hub.cancel_epoch();
    let selection = tokio::select! {
        biased;
        _ = hub.cancelled() => return None,
        result = jev::navigation(&input.text) => result?,
    };
    Some(Hint {
        input: input.clone(),
        generation,
        epoch,
        window,
        launch: action(subject, selection, &input.text)?,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    fn typed(s: &str) -> SteerEvent {
        SteerEvent::text_final(s, s.split_whitespace().count())
    }

    #[test]
    fn only_short_navigation_requests_leave_the_device() {
        for text in [
            "the password for my tab is test",
            "show tab 2345123",
            "open https://example.com/",
            "don't switch to the next tab",
            "I told him to scroll down",
            "go to workspace 2 then launch my app",
            "play tetris",
            "click the cookie",
            "type big tab",
            "switch to workspace 2 or 3",
            "move this to the next desktop",
            "switch to workspace 3 4",
            "go to desktop zero",
        ] {
            assert_eq!(topic(&typed(text)), None, "{text}");
        }
        let text = "show the next tab please";
        assert!(topic(&SteerEvent::voice_partial(text, text, 5)).is_none());
        assert!(topic(&typed(text).with_signal(SteerSignal::Hold)).is_none());
        assert!(topic(&typed(text).with_signal(SteerSignal::Stop)).is_none());
    }

    #[test]
    fn classification_never_supplies_a_target_or_key_chord() {
        for (text, choice, tool, args) in [
            (
                "take me over to the third desktop",
                Navigation::NumberedWorkspace,
                "window_control",
                json!({"action":"workspace","workspace":3}),
            ),
            (
                "gå til skrivebord to",
                Navigation::NumberedWorkspace,
                "window_control",
                json!({"action":"workspace","workspace":2}),
            ),
            (
                "bring up my app launcher",
                Navigation::AppLauncher,
                "window_control",
                json!({"action":"launcher"}),
            ),
            (
                "show the tab to the left",
                Navigation::PreviousTab,
                "hotkey",
                json!({"keys":"ctrl+shift+tab"}),
            ),
            (
                "go a bit lower on this page",
                Navigation::ScrollDown,
                "scroll",
                json!({"direction":"down","amount":4}),
            ),
        ] {
            let topic = topic(&typed(text)).unwrap_or_else(|| panic!("{text}"));
            let launch = action(topic, choice, text).unwrap();
            assert_eq!(launch.tool, tool);
            assert_eq!(launch.args, args);
            assert!(!launch.has_trailing_clause);
        }
        assert!(
            action(
                Topic::Tab,
                Navigation::NextTab,
                "take me to the tab on the left"
            )
            .is_none()
        );
        assert!(action(Topic::Tab, Navigation::AppLauncher, "go to next tab").is_none());
        assert!(
            action(
                Topic::Workspace(None),
                Navigation::NumberedWorkspace,
                "show the workspace"
            )
            .is_none()
        );
    }

    #[test]
    fn revisions_cancellation_and_changed_intent_invalidate_pending_choices() {
        let hub = SteeringHub::new();
        let event = typed("go a bit lower on this page");
        let hint = Hint {
            input: event.clone(),
            generation: hub.intent_generation(),
            epoch: hub.cancel_epoch(),
            window: None,
            launch: action(Topic::Scroll, Navigation::ScrollDown, &event.text).unwrap(),
        };
        assert!(hint.applies(&event, &hub));
        let mut edit = event.clone();
        edit.revision += 1;
        assert!(!hint.applies(&edit, &hub));
        assert!(!hint.applies(&typed("go higher on the page"), &hub));
        hub.bump_intent_generation();
        assert!(!hint.applies(&event, &hub));
        let hint = Hint {
            generation: hub.intent_generation(),
            ..hint
        };
        hub.request_cancel();
        hub.reset_for_run();
        assert!(!hint.applies(&event, &hub));
    }
}

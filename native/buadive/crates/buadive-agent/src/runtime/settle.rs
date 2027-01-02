//! Dive 3 Phase 2 adaptive change-driven settle detector.
//! Replaces static post-action sleeps with meaningful UIA delta checks that ignore
//! periodic ticking clocks, playback counters, and blinking cursors.

use buadive_uia::{UiNode, UiSnapshot};
use std::time::{Duration, Instant};

/// Returns true when a UIA text/name value is purely a ticking clock or media timestamp
/// (e.g. `12:34`, `12:34:56`, `1:05 PM`, `04:19 / 12:00`), so settle watchers ignore it.
pub fn is_clock_like_text(s: &str) -> bool {
    let t = s.trim();
    if t.is_empty() || t.len() > 24 {
        return false;
    }
    let stripped = t
        .to_ascii_lowercase()
        .replace("am", "")
        .replace("pm", "")
        .replace('/', " ")
        .replace('-', " ");
    let parts: Vec<&str> = stripped.split_whitespace().collect();
    if parts.is_empty() {
        return false;
    }
    let mut saw_colon = false;
    for part in parts {
        if !part.contains(':') {
            return false;
        }
        saw_colon = true;
        let segs: Vec<&str> = part.split(':').collect();
        if !(2..=3).contains(&segs.len()) {
            return false;
        }
        if segs
            .iter()
            .any(|seg| seg.is_empty() || seg.len() > 2 || !seg.chars().all(|c| c.is_ascii_digit()))
        {
            return false;
        }
    }
    saw_colon
}

fn node_signature(n: &UiNode) -> Option<String> {
    let val = if n.is_protected {
        "[P]"
    } else {
        n.value.as_deref().unwrap_or("")
    };
    if !n.is_interactive() && is_clock_like_text(&n.name) && (val.is_empty() || is_clock_like_text(val)) {
        return None;
    }
    let filtered_val = if is_clock_like_text(val) { "" } else { val };
    Some(format!(
        "{}|{}|{}|{}|{}",
        n.role,
        n.name.trim(),
        filtered_val.trim(),
        n.state.as_deref().unwrap_or(""),
        n.has_focus as u8
    ))
}

/// Returns true when `curr` differs meaningfully from `prev` (window switch, added/removed
/// interactive controls, focus/state/value changes — ignoring pure ticking clock updates).
pub fn has_meaningful_ui_change(prev: &UiSnapshot, curr: &UiSnapshot) -> bool {
    if prev.window.hwnd != curr.window.hwnd || prev.window.title != curr.window.title {
        return true;
    }
    let prev_sigs: Vec<String> = prev.nodes.iter().filter_map(node_signature).collect();
    let curr_sigs: Vec<String> = curr.nodes.iter().filter_map(node_signature).collect();
    prev_sigs != curr_sigs
}

// No bare "m" or "h": they also mean metres and millions.
const TIME_UNITS: [&str; 11] =
    ["s", "sec", "secs", "second", "seconds", "min", "mins", "minute", "minutes", "hr", "hours"];

/// Blanks times and countdowns inside a label, so "0:54 remaining" reads the
/// same a second later while "tailwind 6 kt" still reads as a new value.
pub fn without_ticks(s: &str) -> String {
    let c: Vec<char> = s.chars().collect();
    let digits = |from: usize| from + c[from..].iter().take_while(|d| d.is_ascii_digit()).count();
    let mut out = String::with_capacity(s.len());
    let mut i = 0;
    while i < c.len() {
        // Digits glued to letters ("A4", "v2") name things rather than count time.
        if !c[i].is_ascii_digit() || (i > 0 && c[i - 1].is_alphanumeric()) {
            out.push(c[i]);
            i += 1;
            continue;
        }
        let mut end = digits(i);
        let mut clock = false;
        while end + 1 < c.len() && matches!(c[end], ':' | '.') && c[end + 1].is_ascii_digit() {
            clock |= c[end] == ':';
            end = digits(end + 1);
        }
        let word_start = end + usize::from(c.get(end) == Some(&' '));
        let word_end = word_start + c[word_start.min(c.len())..].iter().take_while(|w| w.is_alphanumeric()).count();
        let word: String = c[word_start.min(c.len())..word_end.min(c.len())].iter().collect::<String>().to_ascii_lowercase();
        if clock && matches!(word.as_str(), "am" | "pm") {
            out.push('~');
            i = word_end;
        } else if clock || TIME_UNITS.contains(&word.as_str()) {
            out.push('~');
            i = if clock { end } else { word_end };
        } else {
            out.extend(&c[i..end]);
            i = end;
        }
    }
    out
}

fn watch_line(n: &UiNode) -> Option<(String, String)> {
    let val = if n.is_protected { "" } else { n.value.as_deref().unwrap_or("").trim() };
    let name = n.name.trim();
    if name.is_empty() && val.is_empty() && n.state.is_none() {
        return None;
    }
    let mut shown = format!("{} \"{}\"", n.role, name.chars().take(120).collect::<String>());
    if !val.is_empty() && val != name {
        shown.push_str(&format!(" val=\"{}\"", val.chars().take(80).collect::<String>()));
    }
    if let Some(state) = &n.state {
        shown.push_str(&format!(" ({state})"));
    }
    let key = without_ticks(&shown);
    // A label that is nothing but a running clock says nothing by itself.
    (without_ticks(name) != "~" || !val.is_empty()).then_some((key, shown))
}

/// Blanks bare whole numbers, such as the countdown badge in "13 Hushgate
/// Arming". Prices, decimals, codes and names like "19R" keep their digits.
fn without_counters(s: &str) -> String {
    // '/' too: running stamps such as "1806/32" tick like any counter.
    let edge = |c: Option<char>| c.is_none_or(|c| c.is_whitespace() || matches!(c, '"' | '(' | ')' | '/'));
    let c: Vec<char> = s.chars().collect();
    let mut out = String::with_capacity(s.len());
    let mut i = 0;
    while i < c.len() {
        let end = i + c[i..].iter().take_while(|d| d.is_ascii_digit()).count();
        if end > i && edge(i.checked_sub(1).map(|p| c[p])) && edge(c.get(end).copied()) {
            out.push('#');
            i = end;
        } else {
            let end = end.max(i + 1);
            out.extend(&c[i..end]);
            i = end;
        }
    }
    out
}

/// What appeared and disappeared between two snapshots of one screen, ignoring
/// focus, element order and running clocks. `None` means it reads the same.
pub fn screen_changes(prev: &UiSnapshot, curr: &UiSnapshot) -> Option<String> {
    changes_by(prev, curr, str::to_string)
}

/// The same, also ignoring bare numbers.
pub fn screen_changes_ignoring_counters(prev: &UiSnapshot, curr: &UiSnapshot) -> Option<String> {
    changes_by(prev, curr, without_counters)
}

/// A value that differs only in bare numbers from what was at the same spot.
pub struct NumberChange {
    spot: String,
    reading: String,
    line: String,
}

pub fn number_changes(prev: &UiSnapshot, curr: &UiSnapshot) -> Vec<NumberChange> {
    let spot = |n: &UiNode| format!("{} {},{}", n.role, n.rect.left, n.rect.top);
    let before: std::collections::HashMap<String, String> = prev
        .nodes
        .iter()
        .filter_map(|n| Some((spot(n), watch_line(n)?.0)))
        .collect();
    let changed = |(i, n): (usize, &UiNode)| {
        let (key, reading) = watch_line(n)?;
        let old = before.get(&spot(n))?;
        if *old == key || without_counters(old) != without_counters(&key) {
            return None;
        }
        let line = match label_before(&curr.nodes, i) {
            Some(label) => format!("+ {reading} after \"{}\"", label.chars().take(48).collect::<String>()),
            None => format!("+ {reading}"),
        };
        Some(NumberChange { spot: spot(n), reading, line })
    };
    curr.nodes.iter().enumerate().filter_map(changed).collect()
}

/// Tells a number that changed once, such as a new count, from a running
/// counter, each spot on its own.
#[derive(Default)]
pub struct Readings {
    held: std::collections::HashMap<String, (String, Instant)>,
    moving: std::collections::HashSet<String>,
}

impl Readings {
    /// The changed lines that have now read the same for `hold`.
    pub fn settled(&mut self, changes: Vec<NumberChange>, now: Instant, hold: Duration) -> Option<String> {
        let mut settled = Vec::new();
        for NumberChange { spot, reading, line } in changes {
            if self.moving.contains(&spot) {
                continue;
            }
            match self.held.get(&spot) {
                Some((held, since)) if *held == reading => {
                    if now.duration_since(*since) >= hold {
                        settled.push(line);
                    }
                }
                Some(_) => {
                    self.moving.insert(spot);
                }
                None => {
                    self.held.insert(spot, (reading, now));
                }
            }
        }
        settled.truncate(12);
        (!settled.is_empty()).then(|| settled.join("\n"))
    }
}

/// The name a short value such as "Open" follows, which says what it belongs to.
fn label_before(nodes: &[UiNode], i: usize) -> Option<&str> {
    let node = &nodes[i];
    (node.name.chars().count() <= 24)
        .then(|| nodes[..i].iter().rev().take(3).map(|n| n.name.trim()).find(|n| n.len() > 1 && *n != node.name))
        .flatten()
}

fn changes_by(prev: &UiSnapshot, curr: &UiSnapshot, key_of: fn(&str) -> String) -> Option<String> {
    let lines_of = |snap: &UiSnapshot| -> Vec<(usize, String, String, String)> {
        snap.nodes
            .iter()
            .enumerate()
            .filter_map(|(i, n)| {
                let (key, shown) = watch_line(n)?;
                let place = label_before(&snap.nodes, i).map(|l| key_of(&without_ticks(l))).unwrap_or_default();
                Some((i, place, key_of(&key), shown))
            })
            .collect()
    };
    let before = lines_of(prev);
    let mut placed: std::collections::HashMap<(&str, &str), usize> = Default::default();
    let mut left: std::collections::HashMap<&str, Vec<&str>> = Default::default();
    for (_, place, key, shown) in &before {
        *placed.entry((place, key)).or_default() += 1;
        left.entry(key).or_default().push(shown);
    }
    // Match lines that stayed in their place first, so a repeated value such as
    // "Open" is reported against the item it newly appeared on, not another one.
    let after = lines_of(curr);
    let mut moved = Vec::new();
    for line @ (_, place, key, _) in &after {
        match placed.get_mut(&(place.as_str(), key.as_str())).filter(|n| **n > 0) {
            Some(n) => {
                *n -= 1;
                left.get_mut(key.as_str()).and_then(Vec::pop);
            }
            None => moved.push(line),
        }
    }
    let added: Vec<String> = moved
        .into_iter()
        .filter(|(_, _, key, _)| left.get_mut(key.as_str()).and_then(Vec::pop).is_none())
        .map(|(i, _, _, shown)| match label_before(&curr.nodes, *i) {
            Some(label) => format!("+ {shown} after \"{}\"", label.chars().take(48).collect::<String>()),
            None => format!("+ {shown}"),
        })
        .collect();
    let mut removed: Vec<String> = left.into_values().flatten().map(|shown| format!("- {shown}")).collect();
    removed.sort();
    let switched = prev.window.hwnd != curr.window.hwnd || prev.window.title != curr.window.title;
    if added.is_empty() && removed.is_empty() && !switched {
        return None;
    }
    let mut lines = Vec::new();
    if switched {
        lines.push(format!("~ window is now \"{}\"", curr.window.title));
    }
    let extra = added.len().saturating_sub(12) + removed.len().saturating_sub(6);
    lines.extend(added.into_iter().take(12));
    lines.extend(removed.into_iter().take(6));
    if extra > 0 {
        lines.push(format!("(+{extra} more)"));
    }
    Some(lines.join("\n"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use buadive_uia::{UiAction, WindowInfo};

    #[test]
    fn ticking_text_reads_the_same_but_new_values_do_not() {
        assert_eq!(without_ticks("Opens in 0:54 remaining"), "Opens in ~ remaining");
        assert_eq!(without_ticks("Arming: 42 s left, 9:01:20 AM"), "Arming: ~ left, ~");
        assert_eq!(without_ticks("5 minutes ago"), "~ ago");
        for kept in ["tailwind 6 kt", "$28.90", "Unread 4", "Runway 19R", "100 shares", "Site 008", "A4 paper"] {
            assert_eq!(without_ticks(kept), kept);
        }
    }

    #[test]
    fn screen_changes_ignore_clocks_order_and_focus() {
        let node = |name: &str| UiNode { role: "text".into(), name: name.into(), ..Default::default() };
        let before = UiSnapshot {
            nodes: vec![node("10:00:01"), node("Closes in 0:54"), node("Pending")],
            ..Default::default()
        };
        let mut after = before.clone();
        after.nodes[0].name = "10:00:02".into();
        after.nodes[1].name = "Closes in 0:53".into();
        after.nodes[2].has_focus = true;
        after.nodes.swap(1, 2);
        assert_eq!(screen_changes(&before, &after), None);
        after.nodes.push(node("Samir Farah declined"));
        after.nodes[1].name = "Declined".into();
        let report = screen_changes(&before, &after).unwrap();
        assert!(report.contains("+ text \"Samir Farah declined\""), "{report}");
        assert!(report.contains("+ text \"Declined\""), "{report}");
        assert!(report.contains("- text \"Pending\""), "{report}");

        // A second "Open" is reported on the window that just opened.
        let windows = |nursery: &str| UiSnapshot {
            nodes: ["Nursery Window Left", nursery, "Loft Window Right", "Open"].map(node).to_vec(),
            ..Default::default()
        };
        let opened = screen_changes(&windows("Closed"), &windows("Open")).unwrap();
        assert!(opened.contains("+ text \"Open\" after \"Nursery Window Left\""), "{opened}");
        assert!(!opened.contains("after \"Loft Window Right\""), "{opened}");

        let badge = |name: &str| UiSnapshot { nodes: vec![node(name)], ..Default::default() };
        let (at_18, at_13) = (badge("18 Hushgate Arming"), badge("13 Hushgate Arming"));
        assert!(screen_changes(&at_18, &at_13).is_some());
        assert_eq!(screen_changes_ignoring_counters(&at_18, &at_13), None);
        assert_eq!(screen_changes_ignoring_counters(&badge("1806/31"), &badge("1806/32")), None);
        for (before, after) in [("$28.85", "$28.95"), ("Runway 19R", "Runway 1L"), ("Pending", "Declined")] {
            assert!(screen_changes_ignoring_counters(&badge(before), &badge(after)).is_some(), "{after}");
        }
    }

    #[test]
    fn a_number_that_holds_is_news_while_a_moving_one_is_not() {
        let at = |name: &str, top: i32| UiNode {
            role: "text".into(),
            name: name.into(),
            rect: buadive_uia::Rect { left: 0, top, right: 40, bottom: top + 10 },
            ..Default::default()
        };
        let strip = |altitude: &str, wind: &str| UiSnapshot {
            nodes: vec![at("Altitude", 0), at(altitude, 20), at("Wind", 40), at(wind, 60)],
            ..Default::default()
        };
        let before = strip("4200", "3");
        let mut readings = Readings::default();
        let hold = Duration::from_millis(1300);
        let t0 = Instant::now();
        let seen = |r: &mut Readings, after: &UiSnapshot, ms| {
            r.settled(number_changes(&before, after), t0 + Duration::from_millis(ms), hold)
        };
        assert_eq!(seen(&mut readings, &strip("4100", "21"), 0), None);
        assert_eq!(seen(&mut readings, &strip("4000", "21"), 200), None);
        let report = seen(&mut readings, &strip("3900", "21"), 1400).unwrap();
        assert_eq!(report, "+ text \"21\" after \"Wind\"");
    }

    #[test]
    fn clock_filter_ignores_timestamps_and_keeps_real_text() {
        for clk in ["12:34", "12:34:56", "1:05 PM", "04:19 / 12:00", "00:01"] {
            assert!(is_clock_like_text(clk), "expected clock: {clk}");
        }
        for real in ["Save", "Meeting at 3:00", "213x62", "Display is 42", "Error 404"] {
            assert!(!is_clock_like_text(real), "unexpected clock: {real}");
        }
    }

    #[test]
    fn meaningful_ui_change_ignores_clock_ticks_but_detects_real_updates() {
        let base = UiSnapshot {
            window: WindowInfo {
                hwnd: 1,
                title: "Player".into(),
                ..Default::default()
            },
            nodes: vec![
                UiNode {
                    id: "e1".into(),
                    role: "text".into(),
                    name: "01:23".into(),
                    ..Default::default()
                },
                UiNode {
                    id: "e2".into(),
                    role: "btn".into(),
                    name: "Pause".into(),
                    actions: vec![UiAction::Invoke],
                    is_enabled: true,
                    ..Default::default()
                },
            ],
            ..Default::default()
        };

        let mut clock_tick = base.clone();
        clock_tick.nodes[0].name = "01:24".into();
        assert!(!has_meaningful_ui_change(&base, &clock_tick));

        let mut real_change = base.clone();
        real_change.nodes[1].name = "Play".into();
        assert!(has_meaningful_ui_change(&base, &real_change));
    }
}

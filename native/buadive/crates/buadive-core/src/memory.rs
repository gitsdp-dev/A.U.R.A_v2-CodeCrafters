use anyhow::{anyhow, Context, Result};
use chrono::{Local, NaiveDateTime, TimeZone};
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use unicode_normalization::{char::is_combining_mark, UnicodeNormalization};

/// Notes written when a full conversation is replaced, oldest first.
const SESSION_SUMMARIES: &str = "session-summaries.md";
/// The saved session chain, continued after a relaunch.
const SESSION_CHAIN: &str = "session.json";

/// Okapi BM25 term saturation and length normalisation.
const BM25_K1: f64 = 1.2;
const BM25_B: f64 = 0.75;

#[derive(Debug, Clone)]
pub struct MemoryHit {
    pub file: String,
    pub heading: String,
    pub snippet: String,
    pub score: usize,
}

/// Compact working-memory entry tracking a browser tab, URL, or desktop window recently visited
/// by the user or agent so `"go back to <site/app>"` and 5–30 minute recall never lose track of open tabs.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct RecentVisit {
    pub timestamp_epoch: i64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub url: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub host: Option<String>,
    pub tab_title: String,
    pub window_title: String,
    pub process_name: String,
}

/// Persistent human-readable Markdown memory & scratchpad store (`%APPDATA%\BUADive-Computer\memory\`).
///
/// Maintains:
/// - `scratchpad.md`: active working context, pending messages/drafts, multi-task state (deduplicated by heading)
/// - `memory.md`: durable timestamped long-term facts, drafts, people, preferences (searchable across 1M+ tokens)
/// - `session-log.md`: automatic rolling log of every completed turn so nothing is ever lost after diversions
/// - `session-summaries.md`: the notes carried over each time a full conversation was replaced
/// - `notes/<topic>.md`: optional topic-specific markdown files
/// - `session.json`: the running session, continued after a relaunch
#[derive(Debug, Clone)]
pub struct MemoryStore {
    root: PathBuf,
}

impl Default for MemoryStore {
    fn default() -> Self {
        Self::new_default()
    }
}

impl MemoryStore {
    pub fn new_default() -> Self {
        let root = crate::AppConfig::config_path()
            .parent()
            .map(|p| p.join("memory"))
            .unwrap_or_else(|| std::env::temp_dir().join("buadive-memory"));
        let store = Self { root };
        let _ = store.ensure_initialized();
        store
    }

    pub fn in_dir(root: PathBuf) -> Self {
        let store = Self { root };
        let _ = store.ensure_initialized();
        store
    }

    pub fn root(&self) -> &Path {
        &self.root
    }

    fn ensure_initialized(&self) -> Result<()> {
        fs::create_dir_all(self.root.join("notes"))
            .with_context(|| format!("failed to create memory dir {}", self.root.display()))?;
        let scratch = self.root.join("scratchpad.md");
        if !scratch.exists() {
            fs::write(
                &scratch,
                "# BUADive Working Scratchpad\n\nActive tasks, drafts, and mid-task context.\n",
            )?;
        }
        let mem = self.root.join("memory.md");
        if !mem.exists() {
            fs::write(
                &mem,
                "# BUADive Long-Term Memory\n\nSaved facts, messages, people, and notes across sessions.\n",
            )?;
        }
        Ok(())
    }

    /// Clears all saved memory (`scratchpad.md`, `memory.md`, `session-log.md`,
    /// `recent-tabs.json`, and all topic notes in `notes/`) and re-initializes clean headers.
    pub fn clear_all(&self) -> Result<usize> {
        let mut cleared = 0usize;
        for name in ["scratchpad.md", "memory.md", "session-log.md", "recent-tabs.json", SESSION_SUMMARIES, SESSION_CHAIN] {
            let p = self.root.join(name);
            if p.is_file() && fs::remove_file(&p).is_ok() {
                cleared += 1;
            }
        }
        let notes_dir = self.root.join("notes");
        if let Ok(entries) = fs::read_dir(&notes_dir) {
            for e in entries.flatten() {
                let p = e.path();
                if p.is_file() && fs::remove_file(&p).is_ok() {
                    cleared += 1;
                }
            }
        }
        self.ensure_initialized()?;
        Ok(cleared)
    }

    /// Saves or updates a Markdown entry in `scratchpad.md`, `memory.md`, or `notes/<key>.md`.
    pub fn save(&self, kind: &str, key: &str, content: &str) -> Result<String> {
        self.ensure_initialized()?;
        let key = key.trim();
        let content = content.trim();
        if key.is_empty() || content.is_empty() {
            return Err(anyhow!("memory_save requires non-empty 'key' and 'content'"));
        }
        let stamp = Local::now().format("%Y-%m-%d %H:%M").to_string();
        match kind.trim().to_ascii_lowercase().as_str() {
            "scratchpad" | "scratch" | "task" => {
                let path = self.root.join("scratchpad.md");
                let existing = fs::read_to_string(&path).unwrap_or_default();
                // A heading at the start of a line would end this section, so the next save would
                // leave it behind as a stray copy. Indented by a space it is still a heading.
                let body: Vec<String> = content
                    .lines()
                    .map(|line| if line.starts_with('#') { format!(" {line}") } else { line.to_string() })
                    .collect();
                let updated = upsert_markdown_section(&existing, key, &format!("_Updated {}_\n{}", stamp, body.join("\n")));
                fs::write(&path, updated)?;
                Ok(format!("Saved '{}' to scratchpad.md", key))
            }
            "note" | "topic" => {
                let slug = sanitize_slug(key);
                let rel = format!("notes/{}.md", slug);
                let path = self.root.join(&rel);
                let mut f = OpenOptions::new().create(true).append(true).open(&path)?;
                writeln!(f, "\n## [{}] {}\n{}\n", stamp, key, content)?;
                Ok(format!("Saved '{}' to {}", key, rel))
            }
            _ => {
                let path = self.root.join("memory.md");
                let mut f = OpenOptions::new().create(true).append(true).open(&path)?;
                writeln!(f, "\n## [{}] {}\n{}\n", stamp, key, content)?;
                Ok(format!("Saved '{}' to memory.md", key))
            }
        }
    }

    /// Appends a compact one-line turn checkpoint to `session-log.md` for long-horizon recall.
    pub fn append_session_turn(&self, goal: &str, summary: &str) {
        let goal = goal.trim();
        let summary = summary.trim();
        if goal.is_empty() || summary.is_empty() {
            return;
        }
        let _ = self.ensure_initialized();
        let path = self.root.join("session-log.md");
        if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(&path) {
            let stamp = Local::now().format("%Y-%m-%d %H:%M:%S");
            let g_clean = goal.replace('\n', " ");
            let s_clean = summary.replace('\n', " ");
            let _ = writeln!(f, "- [{}] **Goal**: {} | **Result**: {}", stamp, g_clean, s_clean);
        }
    }

    /// Reads one of the memory markdown files (`scratchpad.md`, `memory.md`, `session-log.md`, or `notes/<name>.md`).
    pub fn read(&self, file: &str, max_chars: usize) -> Result<String> {
        self.ensure_initialized()?;
        let clean = file.trim().replace('\\', "/");
        let absolute = clean.starts_with('/') || (clean.ends_with(".md") && clean.contains(':'));
        if clean.contains("..") || absolute {
            return Err(anyhow!("invalid memory file path '{}'", file));
        }
        if ["index", "list", "files"].iter().any(|word| clean.eq_ignore_ascii_case(word)) {
            return Ok(self.index(max_chars));
        }
        let rel = if clean.is_empty() || clean.eq_ignore_ascii_case("scratchpad") {
            "scratchpad.md".to_string()
        } else if clean.eq_ignore_ascii_case("memory") {
            "memory.md".to_string()
        } else if clean.eq_ignore_ascii_case("session-log") || clean.eq_ignore_ascii_case("log") {
            "session-log.md".to_string()
        } else if clean.ends_with(".md") {
            clean
        } else {
            format!("notes/{}.md", sanitize_slug(&clean))
        };
        let path = self.root.join(&rel);
        if !path.is_file() {
            return Ok(format!("({} does not exist yet)", rel));
        }
        let raw = fs::read_to_string(&path)?;
        let total = raw.chars().count();
        if total <= max_chars {
            Ok(raw)
        } else {
            // Keep the newest tail (most recent entries!) when truncating
            let skip = total - max_chars;
            let tail: String = raw.chars().skip(skip).collect();
            Ok(format!("…(truncated older entries)\n{}", tail))
        }
    }

    /// Ranks every Markdown section in memory against `query` with BM25. Part of a longer
    /// word still matches, and a section containing the whole query ranks higher.
    pub fn search(&self, query: &str, max_hits: usize) -> Result<Vec<MemoryHit>> {
        self.ensure_initialized()?;
        let mut hits: Vec<MemoryHit> = self.rank(query).into_iter().map(|(_, hit)| hit).collect();
        hits.truncate(max_hits.max(1));
        Ok(hits)
    }

    /// Earlier notes that bear on a new request, for its first prompt. Two of the request's
    /// words must match, so one common word cannot drag in unrelated history. Sections
    /// already in `shown`, and the last half hour's turns (always shown), are left out.
    pub fn recall_for(&self, goal: &str, shown: &str, max_hits: usize) -> String {
        let needed = query_terms(goal).len().min(2);
        let now = Local::now().timestamp();
        let recent_turn = |hit: &MemoryHit| {
            hit.file == "session-log.md"
                && hit.snippet.lines().nth(1).and_then(|line| parse_session_log_age_secs(line, now)).is_some_and(|age| age <= 30 * 60)
        };
        let lines: Vec<String> = self
            .rank(goal)
            .into_iter()
            .filter(|(matched, hit)| *matched >= needed && !recent_turn(hit))
            .filter_map(|(_, hit)| {
                let text = hit.snippet.replace('\n', " ");
                let probe: String = text.chars().skip(hit.heading.chars().count() + 1).take(60).collect();
                if !probe.trim().is_empty() && shown.contains(probe.trim()) {
                    return None;
                }
                let short: String = text.chars().take(220).collect();
                Some(format!("- ({}) {}", hit.file, short))
            })
            .take(max_hits)
            .collect();
        if lines.is_empty() {
            return String::new();
        }
        format!("[RELATED MEMORY from earlier work, reference only]:\n{}\n", lines.join("\n"))
    }

    /// Records a context checkpoint: the notes a task carried past a full conversation.
    pub fn append_session_summary(&self, goal: &str, summary: &str) {
        if summary.trim().is_empty() {
            return;
        }
        let _ = self.ensure_initialized();
        let path = self.root.join(SESSION_SUMMARIES);
        if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(&path) {
            let stamp = Local::now().format("%Y-%m-%d %H:%M");
            let goal: String = goal.replace('\n', " ").chars().take(100).collect();
            // Headings inside the notes would split them into unrelated sections.
            let body = summary.trim().replace("\n#", "\n-");
            let _ = writeln!(f, "\n## [{stamp}] Checkpoint: {goal}\n{body}\n");
        }
    }

    /// Scratchpad sections written since `since_epoch`, in full: the notes of the task in hand.
    pub fn scratchpad_since(&self, since_epoch: i64, max_chars: usize) -> String {
        // Section stamps carry minutes only.
        let since = since_epoch - since_epoch.rem_euclid(60);
        let Ok(scratch) = fs::read_to_string(self.root.join("scratchpad.md")) else {
            return String::new();
        };
        let mut kept = Vec::new();
        let mut used = 0usize;
        for (heading, body) in split_markdown_blocks(&scratch, false).into_iter().rev() {
            if !heading.starts_with("## ") || updated_epoch(&body).is_none_or(|at| at < since) {
                continue;
            }
            let section = format!("{}\n{}", heading, body.trim());
            used += section.chars().count();
            if used > max_chars && !kept.is_empty() {
                break;
            }
            kept.push(section.chars().take(max_chars).collect::<String>());
        }
        kept.reverse();
        kept.join("\n")
    }

    /// Where the running session is saved.
    pub fn session_chain_path(&self) -> PathBuf {
        self.root.join(SESSION_CHAIN)
    }

    /// Every Markdown file in memory, as `(name, path)`.
    fn markdown_files(&self) -> Vec<(String, PathBuf)> {
        let mut files = Vec::new();
        for (dir, prefix) in [(self.root.clone(), ""), (self.root.join("notes"), "notes/")] {
            let Ok(entries) = fs::read_dir(dir) else { continue };
            for entry in entries.flatten() {
                let path = entry.path();
                if !path.is_file() || path.extension().and_then(|s| s.to_str()) != Some("md") {
                    continue;
                }
                if let Some(name) = path.file_name().and_then(|s| s.to_str()) {
                    files.push((format!("{prefix}{name}"), path));
                }
            }
        }
        files.sort();
        files
    }

    /// The memory files with their size and newest heading.
    fn index(&self, max_chars: usize) -> String {
        let lines: Vec<String> = self
            .markdown_files()
            .into_iter()
            .filter_map(|(name, path)| {
                let content = fs::read_to_string(path).ok()?;
                let newest = content.lines().rev().find(|line| line.starts_with("## ")).unwrap_or("");
                Some(format!("{name} ({} chars) {}", content.chars().count(), newest.trim_start_matches("## ")))
            })
            .collect();
        lines.join("\n").chars().take(max_chars).collect()
    }

    /// Sections matching `query`, best first, each with how many of its words matched.
    fn rank(&self, query: &str) -> Vec<(usize, MemoryHit)> {
        let terms = query_terms(query);
        if terms.is_empty() {
            return Vec::new();
        }
        let phrase = query.trim().to_lowercase();
        let mut sections = Vec::new();
        for (file, path) in self.markdown_files() {
            let Ok(content) = fs::read_to_string(&path) else {
                continue;
            };
            let blocks = split_markdown_blocks(&content, file == "session-log.md");
            let count = blocks.len().max(1) as f64;
            for (idx, (heading, body)) in blocks.into_iter().enumerate() {
                let text = format!("{}\n{}", heading, body).trim().to_string();
                let lower = text.to_lowercase();
                let mut frequency: HashMap<String, f64> = HashMap::new();
                let mut length = 0.0;
                for token in tokens(&text) {
                    *frequency.entry(token).or_default() += 1.0;
                    length += 1.0;
                }
                sections.push(Section {
                    file: file.clone(),
                    heading,
                    text,
                    lower,
                    frequency,
                    length,
                    recency: idx as f64 / count,
                });
            }
        }
        let total = sections.len() as f64;
        let average = (sections.iter().map(|s| s.length).sum::<f64>() / total.max(1.0)).max(1.0);
        let partial = |s: &Section, term: &str| term.chars().count() >= 3 && s.lower.contains(term);
        let weights: Vec<f64> = terms
            .iter()
            .map(|term| {
                let found = sections
                    .iter()
                    .filter(|s| s.frequency.contains_key(term) || partial(s, term))
                    .count() as f64;
                (1.0 + (total - found + 0.5) / (found + 0.5)).ln()
            })
            .collect();
        let rarest = weights.iter().copied().fold(0.0_f64, f64::max);
        let mut ranked: Vec<(f64, usize, MemoryHit)> = sections
            .iter()
            .filter_map(|section| {
                let mut score = 0.0;
                let mut matched = 0;
                for (term, weight) in terms.iter().zip(&weights) {
                    if let Some(tf) = section.frequency.get(term) {
                        let norm = BM25_K1 * (1.0 - BM25_B + BM25_B * section.length / average);
                        score += weight * tf * (BM25_K1 + 1.0) / (tf + norm);
                    } else if partial(section, term) {
                        score += weight * 0.5;
                    } else {
                        continue;
                    }
                    matched += 1;
                }
                if matched == 0 {
                    return None;
                }
                if terms.len() > 1 && section.lower.contains(&phrase) {
                    score += rarest;
                }
                // Among near equals, the later entry of an append-only file is the current one.
                score *= 1.0 + 0.15 * section.recency;
                let hit = MemoryHit {
                    file: section.file.clone(),
                    heading: section.heading.clone(),
                    snippet: snippet(&section.text, &terms, 360),
                    score: (score * 100.0).round() as usize,
                };
                Some((score, matched, hit))
            })
            .collect();
        ranked.sort_by(|a, b| b.0.total_cmp(&a.0));
        ranked.into_iter().map(|(_, matched, hit)| (matched, hit)).collect()
    }

    /// Records a visited browser tab, URL, or desktop window into `recent-tabs.json`
    /// so returning to a tab/app 5–30 minutes later resolves its exact live tab title instantly.
    pub fn record_visit(
        &self,
        url: Option<&str>,
        tab_title: &str,
        window_title: &str,
        process_name: &str,
    ) {
        let proc_low = process_name.trim().to_ascii_lowercase();
        let win_trim = window_title.trim();
        let tab_trim = tab_title.trim();
        if matches!(proc_low.as_str(), "buadive.exe" | "buadive" | "bua dive")
            || win_trim.eq_ignore_ascii_case("bua dive")
            || (tab_trim.is_empty() && win_trim.is_empty() && url.is_none())
        {
            return;
        }
        let _ = self.ensure_initialized();
        let now = Local::now().timestamp();
        let clean_url = url
            .map(str::trim)
            .filter(|u| !u.is_empty() && (u.contains("://") || u.contains('.')))
            .map(|u| u.to_string());
        let host = clean_url.as_deref().and_then(extract_url_host);
        let effective_tab = if !tab_trim.is_empty() {
            tab_trim.to_string()
        } else {
            strip_browser_space_prefix(win_trim)
        };
        if effective_tab.eq_ignore_ascii_case("New Tab") && host.is_none() {
            return;
        }

        let mut visits = self.load_recent_visits();
        // Prune stale visits older than 6 hours
        visits.retain(|v| now.saturating_sub(v.timestamp_epoch) <= 6 * 3600);

        let eff_low = effective_tab.to_lowercase();
        // Prevent cross-site pollution: never associate a URL/host from one known brand
        // (e.g. youtube.com) with a tab title that explicitly belongs to another brand (e.g. GitHub)!
        let url_brand = host
            .as_deref()
            .and_then(detect_known_site_brand)
            .or_else(|| clean_url.as_deref().and_then(detect_known_site_brand));
        let title_brand = detect_known_site_brand(&effective_tab)
            .or_else(|| detect_known_site_brand(win_trim));
        let (clean_url, host) = match (url_brand, title_brand) {
            (Some(ub), Some(tb)) if ub != tb => (None, None),
            _ => (clean_url, host),
        };

        let mut preserved_url = clean_url.clone();
        let mut preserved_host = host.clone();
        if let Some(pos) = visits.iter().position(|v| {
            let same_host = host.is_some() && v.host == host && v.tab_title.eq_ignore_ascii_case(&effective_tab);
            let same_tab = !eff_low.is_empty()
                && v.tab_title.to_lowercase() == eff_low
                && v.process_name.eq_ignore_ascii_case(process_name.trim());
            let same_url = clean_url.is_some() && v.url == clean_url;
            same_host || same_tab || same_url
        }) {
            let old = visits.remove(pos);
            let old_brand = old.host.as_deref().and_then(detect_known_site_brand);
            let old_conflicts = match (old_brand, title_brand) {
                (Some(ob), Some(tb)) if ob != tb => true,
                _ => false,
            };
            if preserved_url.is_none() && !old_conflicts {
                preserved_url = old.url;
            }
            if preserved_host.is_none() && !old_conflicts {
                preserved_host = old.host;
            }
        }

        visits.push(RecentVisit {
            timestamp_epoch: now,
            url: preserved_url,
            host: preserved_host,
            tab_title: effective_tab,
            window_title: win_trim.to_string(),
            process_name: process_name.trim().to_string(),
        });
        if visits.len() > 30 {
            let drop_n = visits.len() - 30;
            visits.drain(0..drop_n);
        }
        let path = self.root.join("recent-tabs.json");
        if let Ok(json) = serde_json::to_string_pretty(&visits) {
            let _ = fs::write(path, json);
        }
    }

    fn load_recent_visits(&self) -> Vec<RecentVisit> {
        let path = self.root.join("recent-tabs.json");
        fs::read_to_string(path)
            .ok()
            .and_then(|raw| serde_json::from_str::<Vec<RecentVisit>>(&raw).ok())
            .unwrap_or_default()
    }

    /// Returns recent visited tabs/windows within `max_age_secs`, newest first.
    pub fn recent_visits(&self, max_age_secs: i64, limit: usize) -> Vec<RecentVisit> {
        let now = Local::now().timestamp();
        self.load_recent_visits()
            .into_iter()
            .rev()
            .filter(|v| now.saturating_sub(v.timestamp_epoch) <= max_age_secs)
            .take(limit)
            .collect()
    }

    /// Returns the most recently recorded host for an exact live tab title (ignoring browser
    /// space prefixes like `"Main: "` and unread prefixes like `"(3) "`), so `switch_tab` never
    /// mistakenly switches a known `github.com` tab when looking for `"youtube"`.
    pub fn host_for_tab_title(&self, tab_title: &str) -> Option<String> {
        let target = normalize_tab_match_key(tab_title);
        if target.len() < 2 {
            return None;
        }
        for visit in self.recent_visits(6 * 3600, 30) {
            let v_tab = normalize_tab_match_key(&visit.tab_title);
            let v_win = normalize_tab_match_key(&visit.window_title);
            if v_tab == target || v_win == target {
                if let Some(h) = visit.host {
                    return Some(h);
                }
            }
        }
        None
    }

    /// Looks up recently observed tab titles matching a site name, domain, or keyword
    /// (e.g. `"youtube"` -> `["(39) lofi music"]`, `"github"` -> `["AliSharjeell/BUADive..."]`),
    /// newest first, so `switch_tab` finds existing tabs even when the tab title omits the brand name!
    pub fn lookup_recent_tab_titles(&self, query: &str) -> Vec<String> {
        let q = query.trim().to_lowercase();
        // "x" is a site name, but on its own the letter is in nearly every title.
        let q = if q == "x" { "twitter" } else { q.as_str() };
        if q.len() < 2 {
            return Vec::new();
        }
        let expanded = expand_site_aliases(q);
        let mut titles = Vec::new();
        for visit in self.recent_visits(6 * 3600, 30) {
            let haystack = format!(
                "{} {} {} {}",
                visit.url.as_deref().unwrap_or(""),
                visit.host.as_deref().unwrap_or(""),
                visit.tab_title,
                visit.window_title
            )
            .to_lowercase();
            let matched = expanded.iter().any(|term| mentions_site(&haystack, term));
            if !matched {
                continue;
            }
            if !visit.tab_title.is_empty()
                && !is_generic_tab_title(&visit.tab_title)
                && !titles.iter().any(|t: &String| t.to_lowercase() == visit.tab_title.to_lowercase())
            {
                titles.push(visit.tab_title.clone());
            }
            let stripped = strip_browser_space_prefix(&visit.window_title);
            if !stripped.is_empty()
                && !is_generic_tab_title(&stripped)
                && !titles.iter().any(|t: &String| t.to_lowercase() == stripped.to_lowercase())
            {
                titles.push(stripped);
            }
        }
        titles
    }

    /// Returns a compact, high-signal summary of working scratchpad, saved memory facts (with values!),
    /// recently visited tabs/apps, and recent session turns (last 30 minutes) for prompt injection.
    pub fn compact_prompt_context(&self, max_chars: usize) -> String {
        let mut out = String::new();
        let now = Local::now().timestamp();

        if let Ok(scratch) = fs::read_to_string(self.root.join("scratchpad.md")) {
            let blocks = split_markdown_blocks(&scratch, false);
            let mut active: Vec<String> = blocks
                .into_iter()
                .filter(|(h, b)| !h.starts_with("# BUADive") && !b.trim().is_empty())
                .rev()
                .take(4)
                .map(|(h, b)| {
                    let body_short: String = b.trim().replace('\n', " ").chars().take(150).collect();
                    format!("- {}: {}", h.trim_start_matches('#').trim(), body_short)
                })
                .collect();
            active.reverse();
            if !active.is_empty() {
                out.push_str("[SCRATCHPAD (scratchpad.md)]:\n");
                out.push_str(&active.join("\n"));
                out.push('\n');
            }
        }

        if let Ok(mem) = fs::read_to_string(self.root.join("memory.md")) {
            let blocks = split_markdown_blocks(&mem, false);
            let mut saved: Vec<String> = blocks
                .into_iter()
                .filter(|(h, b)| h.starts_with("## ") && !b.trim().is_empty())
                .rev()
                .take(4)
                .map(|(h, b)| {
                    let clean_h = h.trim_start_matches('#').trim();
                    let body_short: String = b.trim().replace('\n', " ").chars().take(120).collect();
                    format!("- {}: {}", clean_h, body_short)
                })
                .collect();
            saved.reverse();
            if !saved.is_empty() {
                out.push_str("[SAVED MEMORY (memory.md — use memory_search for older entries)]:\n");
                out.push_str(&saved.join("\n"));
                out.push('\n');
            }
        }

        let recent_tabs = self.recent_visits(30 * 60, 6);
        if !recent_tabs.is_empty() {
            let items: Vec<String> = recent_tabs
                .into_iter()
                .map(|v| {
                    let age = format_relative_age(now.saturating_sub(v.timestamp_epoch));
                    let title: String = v.tab_title.chars().take(36).collect();
                    if let Some(host) = v.host {
                        format!("\"{}\" ({}, {})", title, host, age)
                    } else {
                        format!("\"{}\" ({}, {})", title, v.process_name, age)
                    }
                })
                .collect();
            out.push_str("[RECENT TABS & APPS (last 30m — prefer switch_tab over opening duplicate tabs)]: ");
            out.push_str(&items.join(" | "));
            out.push('\n');
        }

        if let Ok(log) = fs::read_to_string(self.root.join("session-log.md")) {
            let mut recent_turns: Vec<String> = log
                .lines()
                .rev()
                .filter(|l| l.starts_with("- ["))
                .filter_map(|line| {
                    let age_secs = parse_session_log_age_secs(line, now)?;
                    if age_secs > 30 * 60 {
                        return None;
                    }
                    let rest = line.split_once("] ").map(|(_, r)| r).unwrap_or(line);
                    let compact: String = rest
                        .replace("**Goal**: ", "")
                        .replace(" | **Result**: ", " -> ")
                        .chars()
                        .take(120)
                        .collect();
                    Some(format!("- [{}] {}", format_relative_age(age_secs), compact))
                })
                .take(5)
                .collect();
            recent_turns.reverse();
            if !recent_turns.is_empty() {
                out.push_str("[RECENT SESSION MEMORY (last 30m)]:\n");
                out.push_str(&recent_turns.join("\n"));
                out.push('\n');
            }
        }

        if out.chars().count() > max_chars {
            out.chars().take(max_chars).collect()
        } else {
            out
        }
    }
}

struct Section {
    file: String,
    heading: String,
    text: String,
    lower: String,
    frequency: HashMap<String, f64>,
    length: f64,
    recency: f64,
}

/// Lowercased words and numbers, with plural endings folded so "invoices" finds "invoice".
fn tokens(text: &str) -> impl Iterator<Item = String> + '_ {
    text.split(|c: char| !c.is_alphanumeric()).filter_map(|word| {
        let word = word.to_lowercase();
        let short = word.chars().count() < 2 && !word.chars().all(|c| c.is_ascii_digit());
        if word.is_empty() || short || is_stopword(&word) {
            return None;
        }
        Some(match word.strip_suffix('s') {
            Some(stem) if word.len() > 3 && !stem.ends_with('s') => stem.to_string(),
            _ => word,
        })
    })
}

fn query_terms(query: &str) -> Vec<String> {
    let mut seen = HashSet::new();
    tokens(query).filter(|term| seen.insert(term.clone())).collect()
}

fn is_stopword(word: &str) -> bool {
    matches!(
        word,
        "the" | "and" | "for" | "that" | "this" | "with" | "from" | "what" | "was" | "were" | "did"
            | "an" | "of" | "to" | "in" | "on" | "is" | "it" | "my" | "me" | "you" | "your" | "we"
            | "or" | "be" | "at" | "as" | "do" | "can" | "please" | "then" | "there" | "them"
            | "they" | "have" | "has" | "had" | "so" | "if" | "about" | "just"
    )
}

/// Up to `width` characters of `text` around the first matching term.
fn snippet(text: &str, terms: &[String], width: usize) -> String {
    let chars: Vec<char> = text.chars().collect();
    if chars.len() <= width {
        return text.to_string();
    }
    let lower: Vec<char> = chars.iter().map(|c| c.to_lowercase().next().unwrap_or(*c)).collect();
    let first = terms
        .iter()
        .filter_map(|term| {
            let needle: Vec<char> = term.chars().collect();
            lower.windows(needle.len()).position(|window| window == needle.as_slice())
        })
        .min()
        .unwrap_or(0);
    let start = first.saturating_sub(width / 4).min(chars.len() - width);
    let body: String = chars[start..start + width].iter().collect();
    if start == 0 {
        return body;
    }
    let heading = text.lines().next().unwrap_or("");
    format!("{heading}\n…{body}")
}

/// The time in a section's `_Updated <stamp>_` line.
fn updated_epoch(body: &str) -> Option<i64> {
    let stamp = body.trim_start().strip_prefix("_Updated ")?.split('_').next()?;
    let naive = NaiveDateTime::parse_from_str(stamp.trim(), "%Y-%m-%d %H:%M").ok()?;
    Some(Local.from_local_datetime(&naive).single()?.timestamp())
}

fn extract_url_host(url: &str) -> Option<String> {
    let after_scheme = url.split_once("://").map_or(url, |(_, rest)| rest);
    let host_port = after_scheme.split(['/', '?', '#']).next()?.trim();
    let host = host_port
        .rsplit('@')
        .next()?
        .split(':')
        .next()?
        .trim()
        .trim_start_matches("www.")
        .to_ascii_lowercase();
    if host.is_empty() || !host.contains('.') {
        None
    } else {
        Some(host)
    }
}

fn strip_browser_space_prefix(title: &str) -> String {
    let t = title.trim();
    // Dia / Arc prefix window titles with the Space name, e.g. "Main: (170) WhatsApp"
    if let Some((prefix, rest)) = t.split_once(": ") {
        if prefix.len() <= 20 && !prefix.contains("http") && !rest.trim().is_empty() {
            return rest.trim().to_string();
        }
    }
    t.to_string()
}

pub fn normalize_tab_match_key(title: &str) -> String {
    let stripped = strip_browser_space_prefix(title);
    let mut s = stripped.trim();
    // Strip leading unread counter like "(39) " or "(170) "
    if let Some(rest) = s.strip_prefix('(') {
        if let Some((digits, after)) = rest.split_once(')') {
            if !digits.is_empty() && digits.chars().all(|c| c.is_ascii_digit()) {
                s = after.trim();
            }
        }
    }
    s.to_lowercase()
}

pub fn detect_known_site_brand(text: &str) -> Option<&'static str> {
    let low = text.trim().to_ascii_lowercase();
    if low.is_empty() {
        return None;
    }
    const BRANDS: &[(&str, &[&str])] = &[
        ("youtube", &["youtube.com", "youtu.be", "youtube"]),
        ("github", &["github.com", "github"]),
        ("whatsapp", &["web.whatsapp.com", "whatsapp"]),
        ("docs", &["docs.google.com", "google docs"]),
        ("sheets", &["sheets.google.com", "google sheets"]),
        ("slides", &["slides.google.com", "google slides"]),
        ("drive", &["drive.google.com", "google drive"]),
        ("gmail", &["mail.google.com", "gmail"]),
        ("excalidraw", &["excalidraw.com", "excalidraw"]),
        ("chess", &["chess.com"]),
        ("linkedin", &["linkedin.com", "linkedin"]),
        ("huggingface", &["huggingface.co", "hugging face"]),
        ("chatgpt", &["chatgpt.com", "chatgpt"]),
        ("claude", &["claude.ai"]),
        ("gemini", &["gemini.google.com"]),
        ("reddit", &["reddit.com", "reddit"]),
        ("figma", &["figma.com", "figma"]),
        ("notion", &["notion.so", "notion"]),
    ];
    for (brand, needles) in BRANDS {
        if needles.iter().any(|n| low.contains(n)) {
            return Some(*brand);
        }
    }
    None
}

fn is_generic_tab_title(title: &str) -> bool {
    let k = normalize_tab_match_key(title);
    matches!(
        k.as_str(),
        "" | "new tab" | "untitled" | "feed" | "home" | "settings" | "profile" | "dashboard" | "notifications"
    )
}

/// Whether `haystack` contains `term`. A domain must not start inside a longer name, so
/// "x.com" finds "mobile.x.com" but not "netflix.com".
fn mentions_site(haystack: &str, term: &str) -> bool {
    let domain = term.contains('.') && !term.contains(char::is_whitespace);
    haystack.match_indices(term).any(|(at, _)| {
        !domain || !haystack[..at].ends_with(|c: char| c.is_alphanumeric() || c == '-')
    })
}

fn expand_site_aliases(q: &str) -> Vec<String> {
    let mut terms = vec![q.to_string()];
    let extras: &[&str] = match q {
        "whatsapp" | "whats app" => &["web.whatsapp.com", "whatsapp"],
        "youtube" | "you tube" | "yt" => &["youtube.com", "youtu.be", "youtube"],
        "gmail" | "google mail" | "email" | "mail" => &["mail.google.com", "gmail", "inbox"],
        "docs" | "google docs" | "google doc" => &["docs.google.com", "google docs"],
        "sheets" | "google sheets" => &["sheets.google.com", "google sheets"],
        "slides" | "google slides" => &["slides.google.com", "google slides"],
        "drive" | "google drive" => &["drive.google.com", "google drive"],
        "calendar" | "google calendar" => &["calendar.google.com", "google calendar"],
        "x" | "twitter" => &["x.com", "twitter.com", "/ x"],
        "github" | "git hub" => &["github.com", "github"],
        "excalidraw" => &["excalidraw.com", "excalidraw"],
        "linkedin" | "linked in" => &["linkedin.com", "linkedin"],
        "chess" | "chess.com" => &["chess.com", "chess"],
        "krillion" | "krillian" => &["krillion.io", "krillion"],
        "chatgpt" | "chat gpt" => &["chatgpt.com", "chatgpt"],
        "claude" => &["claude.ai", "claude"],
        "gemini" => &["gemini.google.com", "gemini"],
        "notion" => &["notion.so", "notion"],
        "figma" => &["figma.com", "figma"],
        "reddit" => &["reddit.com", "reddit"],
        "netflix" => &["netflix.com", "netflix"],
        _ => &[],
    };
    for e in extras {
        if !terms.iter().any(|t| t == e) {
            terms.push((*e).to_string());
        }
    }
    terms
}

fn format_relative_age(secs: i64) -> String {
    if secs < 60 {
        "just now".to_string()
    } else if secs < 3600 {
        format!("{}m ago", secs / 60)
    } else {
        format!("{}h ago", secs / 3600)
    }
}

fn parse_session_log_age_secs(line: &str, now_epoch: i64) -> Option<i64> {
    let inner = line.strip_prefix("- [")?;
    let (stamp, _) = inner.split_once(']')?;
    let naive = NaiveDateTime::parse_from_str(stamp.trim(), "%Y-%m-%d %H:%M:%S").ok()?;
    let dt = Local.from_local_datetime(&naive).single()?;
    Some(now_epoch.saturating_sub(dt.timestamp()))
}

fn sanitize_slug(raw: &str) -> String {
    let slug: String = raw
        .nfc()
        .flat_map(char::to_lowercase)
        .nfc()
        .map(|c| if c.is_alphanumeric() || is_combining_mark(c) { c } else { '-' })
        .collect();
    let trimmed = slug.trim_matches('-');
    if trimmed.is_empty() {
        "note".to_string()
    } else {
        // At most 192 UTF-8 bytes, even with four-byte letters.
        trimmed.chars().take(48).collect()
    }
}

fn upsert_markdown_section(existing: &str, key: &str, new_body: &str) -> String {
    let target_header = format!("## {}", key);
    let target_low = target_header.to_ascii_lowercase();
    let lines: Vec<&str> = existing.lines().collect();
    let mut out: Vec<String> = Vec::with_capacity(lines.len() + 4);
    let mut replaced = false;
    let mut skipping = false;

    for line in lines {
        if line.starts_with("## ") {
            if skipping {
                skipping = false;
            }
            if line.trim().to_ascii_lowercase() == target_low {
                out.push(target_header.clone());
                out.push(new_body.to_string());
                out.push(String::new());
                replaced = true;
                skipping = true;
                continue;
            }
        }
        if !skipping {
            out.push(line.to_string());
        }
    }

    if !replaced {
        if !out.last().is_some_and(|l| l.trim().is_empty()) {
            out.push(String::new());
        }
        out.push(target_header);
        out.push(new_body.to_string());
        out.push(String::new());
    }
    out.join("\n")
}

fn split_markdown_blocks(content: &str, session_log: bool) -> Vec<(String, String)> {
    let mut blocks = Vec::new();
    let mut cur_heading = String::new();
    let mut cur_body = String::new();

    for line in content.lines() {
        if line.starts_with("# ") || line.starts_with("## ") || line.starts_with("### ") {
            if !cur_heading.is_empty() || !cur_body.trim().is_empty() {
                blocks.push((cur_heading.clone(), cur_body.clone()));
            }
            cur_heading = line.trim().to_string();
            cur_body.clear();
        } else if session_log && line.strip_prefix("- [").is_some_and(|rest| rest.starts_with(|c: char| c.is_ascii_digit())) {
            // Session log lines are each their own searchable unit
            if !cur_heading.is_empty() || !cur_body.trim().is_empty() {
                blocks.push((cur_heading.clone(), cur_body.clone()));
                cur_heading.clear();
                cur_body.clear();
            }
            blocks.push(("session-log".to_string(), line.to_string()));
        } else {
            cur_body.push_str(line);
            cur_body.push('\n');
        }
    }
    if !cur_heading.is_empty() || !cur_body.trim().is_empty() {
        blocks.push((cur_heading, cur_body));
    }
    blocks
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn looking_up_x_does_not_return_sites_whose_domain_ends_in_x_com() {
        let dir = tempfile::tempdir().unwrap();
        let store = MemoryStore::in_dir(dir.path().to_path_buf());
        store.record_visit(Some("https://x.com/home"), "(3) Timeline", "(3) Timeline", "chrome.exe");
        store.record_visit(Some("https://www.netflix.com/browse"), "Stranger Things", "Stranger Things", "chrome.exe");
        store.record_visit(Some("https://www.dropbox.com/home"), "My files", "My files", "chrome.exe");
        for query in ["twitter", "x", "X", "x.com"] {
            assert_eq!(store.lookup_recent_tab_titles(query), ["(3) Timeline"], "{query}");
        }
        assert_eq!(store.lookup_recent_tab_titles("netflix"), ["Stranger Things"]);
        // A page address still finds the pages below it, and a domain its subdomains.
        assert_eq!(store.lookup_recent_tab_titles("https://x.com/"), ["(3) Timeline"]);
        store.record_visit(Some("https://mobile.x.com/home"), "Mobile timeline", "Mobile timeline", "chrome.exe");
        assert_eq!(store.lookup_recent_tab_titles("twitter"), ["Mobile timeline", "(3) Timeline"]);
    }

    #[test]
    fn unicode_topic_notes_stay_separate_when_saved_and_read_by_name() {
        let dir = tempfile::tempdir().unwrap();
        let store = MemoryStore::in_dir(dir.path().to_path_buf());
        store.save("note", "خوراک", "Buy groceries").unwrap();
        store.save("note", "موسم", "Check the forecast").unwrap();
        let food = store.read("خوراک", 1024).unwrap();
        let weather = store.read("موسم", 1024).unwrap();
        assert!(food.contains("Buy groceries"));
        assert!(!food.contains("Check the forecast"));
        assert!(weather.contains("Check the forecast"));
        assert!(!weather.contains("Buy groceries"));
    }

    #[test]
    fn topic_slugs_keep_equivalent_spellings_and_safe_filename_bounds() {
        assert_eq!(sanitize_slug("CAFE\u{301}"), sanitize_slug("Café"));
        assert_ne!(sanitize_slug("عِلْم"), sanitize_slug("عَلَم"));
        assert_eq!(sanitize_slug("../A/B\\C..."), "a-b-c");
        assert_eq!(sanitize_slug("Work  Notes"), "work--notes");
        assert_eq!(sanitize_slug("..."), "note");
        assert_eq!(sanitize_slug(&"𐐨".repeat(100)), "𐐨".repeat(48));
    }

    #[test]
    fn saving_a_unicode_note_leaves_the_old_ascii_note_file_readable() {
        let dir = tempfile::tempdir().unwrap();
        let store = MemoryStore::in_dir(dir.path().to_path_buf());
        let legacy = "## [2026-12-01 09:00] خوراک\nOriginal entry\n";
        fs::write(dir.path().join("notes/note.md"), legacy).unwrap();

        store.save("note", "موسم", "New entry").unwrap();
        assert_eq!(store.read("notes/note.md", 1024).unwrap(), legacy);
    }

    #[test]
    fn search_keeps_link_bullets_with_their_note_across_restarts() {
        let dir = tempfile::tempdir().unwrap();
        let store = MemoryStore::in_dir(dir.path().to_owned());
        let idea = "Orbiting project cards";
        let source = "- [2026 portfolio](https://ada.example/work)";
        store.save("note", "Portfolio", &format!("{idea}\n{source}")).unwrap();
        store.append_session_turn("First task", "Alpha result");
        store.append_session_turn("Second task", "Beta result");

        let reopened = MemoryStore::in_dir(dir.path().to_owned());
        for query in ["orbiting", "ada.example"] {
            let hits = reopened.search(query, 5).unwrap();
            assert_eq!(hits.len(), 1);
            assert!(hits[0].heading.contains("Portfolio"));
            assert!(hits[0].snippet.contains(idea));
            assert!(hits[0].snippet.contains(source));
        }
        let turns = reopened.search("result", 5).unwrap();
        assert_eq!(turns.len(), 2);
        assert!(turns.iter().all(|hit| hit.heading == "session-log"));
    }

    #[test]
    fn a_link_late_in_a_long_note_stays_visible_when_searching_its_domain() {
        let dir = tempfile::tempdir().unwrap();
        let store = MemoryStore::in_dir(dir.path().to_owned());
        let link = "- [2026 portfolio](https://ada.example/work)";
        let body = format!("{}\n{link}", "案例".repeat(220));
        store.save("note", "Long note", &body).unwrap();
        let hit = store.search("ada.example", 1).unwrap().remove(0);
        assert!(hit.heading.contains("Long note"));
        assert!(hit.snippet.contains(link));
    }

    #[test]
    fn unicode_memory_and_tab_search_preserve_display_case() {
        let dir = std::env::temp_dir().join(format!("buadive-unicode-{}", uuid::Uuid::new_v4()));
        let store = MemoryStore::in_dir(dir.clone());
        store.save("memory", "Встреча с Иваном", "José's café order").unwrap();
        for query in ["встреча иваном", "JOSÉ CAFÉ"] {
            let hits = store.search(query, 5).unwrap();
            assert!(hits.iter().any(|h| h.snippet.contains("José's café order")));
        }
        let title = "Москва — Википедия";
        store.record_visit(None, title, title, "firefox");
        assert_eq!(store.lookup_recent_tab_titles("москва"), [title]);
        assert_eq!(store.lookup_recent_tab_titles("ВИКИПЕДИЯ"), [title]);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn saves_updates_scratchpad_and_recalls_across_long_memory() {
        let dir = std::env::temp_dir().join(format!("buadive-mem-test-{}", uuid::Uuid::new_v4()));
        let store = MemoryStore::in_dir(dir.clone());

        store
            .save("memory", "Message for Ahmad", "Tell Ahmad the build ships at 8 PM sharp.")
            .unwrap();
        store
            .save("scratchpad", "Active Task", "Step 1: check Gmail, Step 2: reply to Ahmad")
            .unwrap();
        store
            .save("scratchpad", "Active Task", "Step 2: reply to Ahmad on WhatsApp")
            .unwrap();
        store.append_session_turn("Open Gmail", "Summarized 4 emails including NayaPay.");

        let scratch = store.read("scratchpad.md", 4000).unwrap();
        assert!(scratch.contains("reply to Ahmad on WhatsApp"));
        assert!(!scratch.contains("Step 1: check Gmail"));

        let hits = store.search("Ahmad build ships", 5).unwrap();
        assert!(!hits.is_empty());
        assert_eq!(hits[0].file, "memory.md");
        assert!(hits[0].snippet.contains("8 PM sharp"));

        let log_hits = store.search("NayaPay Gmail", 5).unwrap();
        assert!(log_hits.iter().any(|h| h.file == "session-log.md"));

        let ctx = store.compact_prompt_context(1400);
        assert!(ctx.contains("Active Task"));
        assert!(ctx.contains("Message for Ahmad"));
        assert!(ctx.contains("8 PM sharp"));
        assert!(ctx.contains("Open Gmail -> Summarized 4 emails"));

        // Verify recent-tabs working memory remembers URL -> non-brand tab titles!
        store.record_visit(
            Some("https://web.whatsapp.com/"),
            "WhatsApp",
            "Main: (170) WhatsApp",
            "Dia.exe",
        );
        store.record_visit(
            Some("https://www.youtube.com/watch?v=12345"),
            "(39) lofi music",
            "Main: (39) lofi music - YouTube",
            "Dia.exe",
        );
        store.record_visit(None, "BUA Dive", "BUA Dive", "buadive.exe");

        let yt_tabs = store.lookup_recent_tab_titles("youtube");
        assert!(yt_tabs.iter().any(|t| t == "(39) lofi music"));
        let wa_tabs = store.lookup_recent_tab_titles("whatsapp");
        assert!(wa_tabs.iter().any(|t| t == "WhatsApp"));

        let ctx2 = store.compact_prompt_context(1600);
        assert!(ctx2.contains("[RECENT TABS & APPS"));
        assert!(ctx2.contains("web.whatsapp.com"));
        assert!(ctx2.contains("(39) lofi music"));
        assert!(!ctx2.contains("BUA Dive"));

        // Verify clear_all wipes scratchpad, long-term memory, session log, notes, and recent tabs!
        store.save("note", "Project Ideas", "Some saved topic note").unwrap();
        let cleared = store.clear_all().unwrap();
        assert!(cleared >= 4);
        assert!(store.search("Ahmad", 5).unwrap().is_empty());
        assert!(store.recent_visits(3600, 10).is_empty());
        assert!(store.compact_prompt_context(1600).trim().is_empty());

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn search_ranks_by_bm25_and_recall_needs_two_words() {
        let dir = std::env::temp_dir().join(format!("buadive-bm25-{}", uuid::Uuid::new_v4()));
        let store = MemoryStore::in_dir(dir.clone());
        store.save("memory", "Invoices", "Acme invoice 4471 totals $920, due Friday.").unwrap();
        store.save("memory", "Lunch", "Friday lunch with the design team.").unwrap();
        store.save("note", "Acme", "Acme contact is Dana.").unwrap();
        for i in 0..8 {
            store.append_session_turn(&format!("Open tab {i}"), "Opened it.");
        }

        // The section with the rarer words wins, plural or not.
        let hits = store.search("Acme invoices Friday", 3).unwrap();
        assert_eq!(hits[0].heading.contains("Invoices"), true, "{hits:?}");
        // Part of a longer word still finds it.
        assert!(store.search("447", 3).unwrap().iter().any(|h| h.snippet.contains("4471")));

        let recalled = store.recall_for("pay the Acme invoice", "", 3);
        assert!(recalled.contains("4471"), "{recalled}");
        // One shared word is not enough, and nothing already shown is repeated.
        store.append_session_turn("Open the Acme invoice", "Opened.");
        assert!(!store.recall_for("pay the Acme invoice", "", 5).contains("session-log"));
        assert!(store.recall_for("book a Friday flight to Oslo", "", 3).is_empty());
        assert!(!store.recall_for("pay the Acme invoice", &recalled, 3).contains("4471"));

        store.append_session_summary("Pay invoices", "Paid 2 of 3.\n# Remaining\nAcme 4471 $920");
        let summary = store.search("remaining 4471", 1).unwrap();
        assert_eq!(summary[0].file, "session-summaries.md");

        assert!(store.read("index", 2000).unwrap().contains("notes/acme.md"));
        assert!(store.read("C:/Users/someone/secret.md", 100).is_err());
        assert!(store.read("../secret.md", 100).is_err());

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn scratchpad_since_returns_this_tasks_notes_in_full() {
        let dir = std::env::temp_dir().join(format!("buadive-notes-{}", uuid::Uuid::new_v4()));
        let store = MemoryStore::in_dir(dir.clone());
        fs::write(
            dir.join("scratchpad.md"),
            "# BUADive Working Scratchpad\n\n## Old\n_Updated 2020-01-01 09:00_\nstale\n",
        )
        .unwrap();
        let started = Local::now().timestamp();
        let long = format!("- [ ] pick a date\n- [ ] confirm 2:00 PM {}", "x".repeat(400));
        store.save("scratchpad", "Booking", &long).unwrap();

        let notes = store.scratchpad_since(started, 2000);
        assert!(notes.contains("## Booking") && notes.contains("confirm 2:00 PM") && notes.contains(&"x".repeat(400)));
        assert!(!notes.contains("stale"));
        // A checklist is part of its section, not a list of log entries.
        assert_eq!(store.search("confirm date", 5).unwrap()[0].heading, "## Booking");

        assert!(store.clear_all().unwrap() >= 2);
        assert!(store.scratchpad_since(0, 2000).is_empty());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn guards_against_cross_site_tab_pollution_and_tracks_exact_hosts() {
        let dir = std::env::temp_dir().join(format!("buadive-tabguard-{}", uuid::Uuid::new_v4()));
        let store = MemoryStore::in_dir(dir.clone());

        store.record_visit(
            Some("https://www.youtube.com/@alisharjeelofficial"),
            "Ali Sharjeel",
            "Main: Ali Sharjeel - YouTube",
            "Dia.exe",
        );
        store.record_visit(
            Some("https://github.com/AliSharjeell"),
            "AliSharjeell (Ali Sharjeel)",
            "Main: AliSharjeell (Ali Sharjeel)",
            "Dia.exe",
        );
        // Attempted cross-site corruption: youtube URL paired with a GitHub title must NOT bind!
        store.record_visit(
            Some("https://www.youtube.com/"),
            "Pull requests · GitHub",
            "Main: Pull requests · GitHub",
            "Dia.exe",
        );

        assert_eq!(
            store.host_for_tab_title("AliSharjeell (Ali Sharjeel)").as_deref(),
            Some("github.com")
        );
        assert_eq!(store.host_for_tab_title("Pull requests · GitHub"), None);
        assert_eq!(
            normalize_tab_match_key("Main: (169) WhatsApp"),
            "whatsapp"
        );
        assert_ne!(
            normalize_tab_match_key("Ali Sharjeel"),
            normalize_tab_match_key("AliSharjeell (Ali Sharjeel)")
        );
        assert_eq!(detect_known_site_brand("github.com"), Some("github"));
        assert_eq!(detect_known_site_brand("https://www.youtube.com/"), Some("youtube"));

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn scratchpad_entries_with_headings_stay_one_section() {
        let dir = tempfile::tempdir().unwrap();
        let store = MemoryStore::in_dir(dir.path().to_path_buf());
        store.save("scratchpad", "Trip", "## Flights\nLHR 09:40\n### Hotel\nOld Inn").unwrap();
        store.save("scratchpad", "Trip", "## Flights\nLHR 11:15\n### Hotel\nNew Inn").unwrap();

        let pad = store.read("scratchpad", 4096).unwrap();
        assert_eq!(pad.matches("## Flights").count(), 1, "{pad}");
        assert!(!pad.contains("09:40") && !pad.contains("Old Inn"), "{pad}");

        // Everything saved is carried into the next conversation.
        let carried = store.scratchpad_since(Local::now().timestamp() - 120, 4096);
        for part in ["## Trip", "Flights", "LHR 11:15", "Hotel", "New Inn"] {
            assert!(carried.contains(part), "{part} missing from {carried}");
        }
    }
}

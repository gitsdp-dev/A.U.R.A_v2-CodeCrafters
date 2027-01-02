//! Token counts per model call, for cost tracking and benchmarks.

use serde_json::{json, Value};
use std::collections::HashMap;
use std::io::Write;
use std::sync::Mutex;

static FILE_LOCK: Mutex<()> = Mutex::new(());

/// Appends one model call to `BUADIVE_USAGE_FILE`, when set, as a JSON line
/// `{"model", "usage"}`: the `usage_file` shape Realtime-Bench's launcher reads.
pub(crate) fn record(model: &str, usage: Value) {
    let Some(path) = std::env::var_os("BUADIVE_USAGE_FILE") else { return };
    let line = json!({"model": model, "usage": usage}).to_string();
    let _guard = FILE_LOCK.lock();
    let written = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(path)
        .and_then(|mut file| writeln!(file, "{line}"));
    if let Err(err) = written {
        tracing::debug!("could not record model usage: {err}");
    }
}

/// What one Codex model call added to its thread's running token total.
/// `None` when the total did not grow, so a repeated update is not counted twice.
pub(crate) fn codex_call(seen: &mut HashMap<String, [u64; 5]>, thread: &str, total: &Value) -> Option<Value> {
    let read = |key: &str| total.get(key).and_then(Value::as_u64).unwrap_or(0);
    let now = [
        read("inputTokens"),
        read("cachedInputTokens"),
        read("outputTokens"),
        read("reasoningOutputTokens"),
        read("cacheWriteInputTokens"),
    ];
    let before = seen.insert(thread.to_string(), now).unwrap_or_default();
    let grew = |i: usize| now[i].saturating_sub(before[i]);
    (grew(0) + grew(2) > 0).then(|| {
        json!({
            "input_tokens": grew(0),
            "cached_input_tokens": grew(1),
            "output_tokens": grew(2),
            "reasoning_output_tokens": grew(3),
            "cache_write_input_tokens": grew(4),
        })
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn codex_totals_become_one_entry_per_call() {
        let mut seen = HashMap::new();
        let total = |i: u64, o: u64| json!({"inputTokens": i, "cachedInputTokens": i / 2, "outputTokens": o, "reasoningOutputTokens": 0});
        assert_eq!(codex_call(&mut seen, "a", &total(100, 10)).unwrap()["input_tokens"], 100);
        assert!(codex_call(&mut seen, "a", &total(100, 10)).is_none());
        let second = codex_call(&mut seen, "a", &total(260, 30)).unwrap();
        assert_eq!((second["input_tokens"].as_u64(), second["output_tokens"].as_u64()), (Some(160), Some(20)));
        assert_eq!(codex_call(&mut seen, "b", &total(5, 1)).unwrap()["input_tokens"], 5);
    }
}

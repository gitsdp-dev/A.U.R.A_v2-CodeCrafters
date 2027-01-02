# Upstream Changes in `native/buadive/`

Vendored from https://github.com/AliSharjeell/BUADive at commit
`2cbcf42495dfa2e910495556d41dd00a05018614` (MIT License, Copyright (c) 2026 Ali Sharjeel).

## Workspace & Removed Crates

- Removed `crates/buadive-app` (notch, tray, companion window, onboarding, hotkey registration, self-updater, `rune` UI dependencies, `Inter` font).
- Added `crates/aura-engine` (persistent JSON-RPC sidecar binary speaking `aura-engine/1.0` over stdin/stdout with `--parent-pid` watchdog, emergency input release, password-field redaction, and `uia-helper` / `sandbox-window` subcommands).
- Updated root `Cargo.toml` to remove `buadive-app`, `rune*`, `reqwest`, `ort`, `cpal`, `tinyasr`, `clap`, `keyframe`, `ring`, `semver`, `sha2`, `flate2`, `zip`. (Platform `objc2*`/`block2`/`dispatch2` entries remain declared in `[workspace.dependencies]` so upstream macOS cfg tables parse cleanly.)

## Per-Crate Modifications

### `crates/buadive-core`
- `src/paths.rs`: Honor `AURA_ENGINE_DATA_DIR` for `config_root()` and `local_data_root()`.
- `src/config.rs`: `AppConfig::config_path()` honors `AURA_ENGINE_DATA_DIR` and defaults to `%APPDATA%\AURA\engine\config.json` instead of `BUADive-Computer`.

### `crates/buadive-voice`
- Slimmed to steering/audience text logic only (`src/audience.rs`, `src/steerer.rs`, `src/lib.rs`).
- Removed all audio capture, TTS, VAD, ONNX/GGUF speech models, and `tinyasr` (`GPL-3.0-or-later`).
- Stripped `Cargo.toml` down to `buadive-core`, `serde`, `serde_json`, `tracing`.

### `crates/buadive-providers`
- Removed `reqwest`, `src/byos/` (subscription CLI runners), `src/byok/` (direct HTTP API clients), `src/decision/jev.rs` (TypeSafe Jev client), `src/local/local_reflex.rs`, `src/local/onejev.rs`, and `tests/`.
- Added `src/bridge.rs` (`BridgeBackend`, `BridgeTurnRequest`, `BridgeTurnResponse`, `BridgeError`, `BridgeCallCounter`).
- Replaced `src/engine.rs` with bridge-only `ProviderEngine`: zero CLI spawning, zero direct HTTP calls, zero API keys in Rust; `ensure_ready()` returns `Ok((0, true))` (no readiness probe), `warm_up_session()` is a no-op, `compact_context()` returns `Ok(None)`, and `max_turns_per_task` caps model turns per task.
- Added minimal disabled stubs in `src/local/mod.rs`, `src/decision/mod.rs`, and `src/discovery/mod.rs`.
- Kept upstream `src/parsing/` (`plan.rs`, `ril.rs`, `stream_parser.rs`), `src/types.rs`, `src/discovery/readiness.rs`, and `src/discovery/cli_version.rs`.

### `crates/buadive-agent`
- `src/runtime/dialogue.rs`: Removed `WarmCodexClient` import and disabled background CLI answer worker in bridge mode.
- `src/harness.rs`:
  - Disabled background model-based pre-warm & pre-compaction (`if false && session_chain::replace_near(...)`).
  - `write_notes()` returns `None` (no extra model call on session rollover).
  - `should_prewarm_standby_session()` returns `false`.
  - `replenish_stopped_codex()` returns `false`.

### `crates/buadive-uia`
- Kept unchanged.

### `crates/buadive-cursor`
- Kept unchanged. (`CursorAnimator` is already optional via `Option<CursorAnimator>` in `ToolExecutor`; sidecar disables it by default and enables it only when `show_overlay: true`.)

# Third-Party Notices

This repository incorporates adapted Rust source code from **BUADive** inside `native/buadive/`.

## BUADive (Vendored Computer-Use Engine)

- **Upstream Repository:** https://github.com/AliSharjeell/BUADive
- **Pinned Commit:** `2cbcf42495dfa2e910495556d41dd00a05018614`
- **Copyright:** Copyright (c) 2026 Ali Sharjeel
- **License:** MIT License (full license text preserved in `native/buadive/LICENSE`)
- **Additional Permission:** The A.U.R.A. project owner confirms explicit permission from the BUADive owner to integrate and adapt the engine code for A.U.R.A.

### License Text (MIT)

```
MIT License

Copyright (c) 2026 Ali Sharjeel

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

### Vendored vs. Removed Components

- **Kept / adapted:** `buadive-core`, `buadive-uia`, `buadive-cursor`, `buadive-agent`, `buadive-providers` (bridge provider + decision parser only), `buadive-voice` (`audience.rs` and `steerer.rs` only).
- **Removed (not shipped in A.U.R.A.):**
  - `buadive-app` (notch, tray, companion window, onboarding, hotkey registration, self-updater, `rune` UI crates).
- **Fonts retained for `buadive-cursor`:** `Inter-Regular.ttf` and `Inter-SemiBold.ttf` (SIL Open Font License 1.1; license text retained in `native/buadive/assets/fonts/Inter-LICENSE.txt`).
  - Subscription CLI runners (`byos/`), direct HTTP API clients (`byok/`, `reqwest`), external decision-model clients (`jev`), and local speech/vision model packs (`ort`, `cpal`, `tinyasr`).
- **Notable dependency license audit finding:** Upstream `buadive-voice` depends on `tinyasr 0.1.0` (`GPL-3.0-or-later`). `tinyasr` was **completely removed** from the vendored workspace and is not linked into `aura-engine.exe`. Upstream `r-efi 7.2.0` is dual-licensed `MIT OR Apache-2.0 OR LGPL-2.1-or-later` and used under permissive terms. All remaining crates in the vendored workspace use permissive licenses (MIT, Apache-2.0, BSD-2/3-Clause, Zlib, ISC, Unicode-3.0, BSL-1.0, CDLA-Permissive-2.0).

See `native/buadive/UPSTREAM_CHANGES.md` for the exact list of modifications to upstream files.

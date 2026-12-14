# rwkv-fukibi

**RWKV-Instant** and **RWKV-Curve** scheduling from [JSchoreels/anki](https://github.com/JSchoreels/anki), packaged as an add-on for unmodified desktop Anki. See the fork's [README](https://github.com/JSchoreels/anki#readme) and [RWKV FAQ](https://github.com/JSchoreels/anki/blob/main/RWKV_FAQ.md) for how RWKV scheduling works.

## Install

Requires desktop **Anki 26.09+** (Linux / Windows / macOS) with the **v3 scheduler** and **FSRS** enabled. *Back up your collection before switching schedulers.*

1. Download `rwkv_fukibi.ankiaddon` from [Releases](../../releases).
2. In Anki: **Tools → Add-ons → Install from file…**, select the file, and restart.
3. On first start, accept the prompt to build your local RWKV state (decks show `…` while it builds in the background); adjust per-preset **RWKV-Instant** / **RWKV-Curve** / **FSRS** choices in **Deck Options**.

## Notes

- **Fork-compatible**: Deck Options, Card Info, RWKV searches & filtered decks, Statistics (native Card Retrievability RWKV series, plus compatibility with the standalone [Search Stats Extended](https://github.com/JSchoreels/Anki-Search-Stats-Extended) add-on), and efficiency comparison share the fork's settings keys.
- **Data-safe**: Never modifies notes or `revlog` directly; bulk rescheduling and ordered filtered decks are undoable, and Anki's scheduler takes over if the engine stops.
- **Where no program can be started**: The engine normally runs as a program beside Anki. On systems that start no programs (Anki builds for iOS and Android that load add-ons), or when starting it fails, the add-on runs the same engine as WebAssembly in a hidden web view, several times slower; the add-on's window says when it does. If that engine is lost (a phone's system may end it while the app is in the background), the add-on starts it again by itself. `RWKV_USE_WASM=1` forces this and `RWKV_USE_WASM=0` forbids it. This path is tested on desktop only, not on a mobile device, and needs `rwkv-sim-wasm.wasm` in the package. See [Technical Reference](docs/TECHNICAL.md#5-the-webassembly-engine-wasm_enginepy).
- **Limitations**: AnkiMobile and AnkiDroid do not load desktop add-ons (reviews made there fold in on next sync); FSRS-6 only (no FSRS-7 or Dynamic DR); RWKV search terms don't apply in Rust-only Deck Options boxes. Full details in [FORK_PARITY.md](docs/FORK_PARITY.md).

## Docs & License

- [Technical Reference](docs/TECHNICAL.md) · [Fork Parity](docs/FORK_PARITY.md) · [Engine](engine/README.md)
- **GNU AGPL-3.0-or-later** ([LICENSE](LICENSE)). Code and inference from [JSchoreels/anki](https://github.com/JSchoreels/anki). Bundled model weights are **not** covered by AGPL-3.0; see [WEIGHTS-NOTICE.md](WEIGHTS-NOTICE.md).

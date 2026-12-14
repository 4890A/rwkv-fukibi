# Prebuilt Engines & Model Weights

Prebuilt `rwkv-sim` binaries and RWKV model weights from [JSchoreels/anki](https://github.com/JSchoreels/anki) (`26.11b1+fsrs7.build.124`, pinned in `engine/CORE_COMMIT` on `main`), used by CI tests and `package.sh`.

See [WEIGHTS-NOTICE.md](WEIGHTS-NOTICE.md) for terms governing the trained model weights.

## Binaries (`rwkv-sim`)

| File | Target |
|---|---|
| `rwkv-sim-linux-x86_64` | `x86_64-unknown-linux-musl` (static) |
| `rwkv-sim-windows-x86_64.exe` | `x86_64-pc-windows-gnu` |
| `rwkv-sim-macos-aarch64` | `aarch64-apple-darwin` (ad-hoc signed) |
| `rwkv-sim-macos-x86_64` | `x86_64-apple-darwin` (ad-hoc signed) |
| `rwkv-sim-wasm.wasm` | `wasm32-wasip1` (`+simd128`) |

## Weights & Answer-Time Heads

| File | Model |
|---|---|
| `sm113.bin` + `sm113.time_head.f32.bin` | Small — RWKV-Instant *(default)* |
| `sm118.bin` + `sm118.time_head.f32.bin` | Small — two-head (Curve + Instant) |
| `sm130io.bin` + `sm130io.time_head.f32.bin` | Tiny — 6-layer RWKV-Instant |
| `sm130th.bin` + `sm130th.time_head.f32.bin` | Tiny — 6-layer two-head |
| `sm99.bin` + `sm99.time_head.f32.bin` | Big — RWKV-Instant |
| `legacy.bin` + `legacy.time_head.f32.bin` | Big — two-head (`SM91s2`) |
| `sm92.bin` + `sm92.time_head.f32.bin` | Preserved legacy Small two-head |

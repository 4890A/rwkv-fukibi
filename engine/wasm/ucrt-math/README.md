# ucrt-math: Windows x64 arithmetic for the WebAssembly engine

The WebAssembly engine (Kioku and other Anki builds that start no programs)
predicts recall differently from the JSchoreels fork on Windows, card by card,
although both run the same model on the same reviews. Two things differ:

1. **Maths functions.** The fork calls `expf`, `logf`, `log1pf`, `tanhf`,
   `sinf` and `cosf` of Microsoft's C runtime (UCRT); WebAssembly calls musl's.
2. **Fused multiply-add.** The fork's matrix kernels fuse on x86-64 with
   AVX2/FMA; WebAssembly multiplies and adds separately.

A last bit of difference anywhere is carried by the RWKV state into every later
prediction, so both have to be equal for the predictions to be equal.

## What is here

- `expf logf log1pf tanhf sinf cosf`: ports of AMD's LibM (aocl-libm-ose,
  BSD-3, which UCRT's x64 maths comes from), equal to `ucrtbase.dll`
  10.0.26100.9711 (Windows 11 26200, CPU with FMA3) on **all 2^32 inputs**:
  `cargo run --release --example check_windows --target x86_64-pc-windows-msvc`.
  - `log1pf`: UCRT computes `logf(u) + (x - (u - 1)) / u`, u = 1 + x in f32,
    not AMD's routine (found from its outputs).
  - `sinf`/`cosf`: AMD's FMA3 routine, plus a table of the 138 inputs where
    UCRT differs from it (trig_exceptions.rs).
  - f64 FMAs are computed unfused and redone fused only near an f32 rounding
    boundary; the exhaustive check covers that too.
- `fma_f32`: an exact single-rounding f32 FMA in f64 arithmetic, fast except
  for sums on an f32 midpoint that are not exact; tested against hardware FMA.
- `add_scaled_fused8`, `dot_fused8`: the fork's two AVX2/FMA kernels with that
  FMA, four lanes at a time in WebAssembly SIMD.

engine/wasm/stubs/anki/build.rs sends the fork's maths calls and kernels here
in the WebAssembly build only (`MATHS`, `MATHS_CALLS`, `KERNELS`).

## Result

Replaying a real collection (296,740 reviews, 8,790 review cards, SM113,
`compact_lowrank`) in Node: the WebAssembly engine's recall equals the native
engine on Windows on every card, bit for bit, and the native engine equals the
fork's desktop app (47 cards at or below 85% on both).

## Cost (why this is not shipped)

Measured in Node on a Ryzen 9 9900X, against the engine as shipped:

| | Shipped | With ucrt-math |
| --- | --- | --- |
| Full replay | 30.6 s | 85.5 s (2.8x) |
| Query of all 8,790 cards | 0.58 s | 2.26 s (3.9x) |
| One answer | ~10 ms | ~30 ms |

The maths functions cost little (about +5 s of the replay); the rest is the
emulated FMA in the matrix multiply, which plain f32 SIMD does in a fraction of
the operations. Keeping a block of outputs in registers across columns was
slower still in V8. WebAssembly's relaxed SIMD (`f32x4.relaxed_madd`, a
hardware FMA on ARM) would remove that cost, but iOS's web engine does not
ship it.

## Fast queries confirmed exactly (what is shipped)

The drift between WebAssembly and Windows builds up in the RWKV **state**,
review after review. A query carries nothing forward: from an exact state, a
query in plain arithmetic differs from the exact query by at most one unit in
the last place (measured on the collection above: 1.2e-7; 74% of cards bit
for bit). So:

- the state is always computed exactly (replay, every answer);
- a query may ask for the fast arithmetic (`"fast": true`: the C library's
  maths and plain multiply-adds, with the projection's outputs held in
  registers, `linear_row_plain`), switched per query in the stub crate;
- the add-on's full refresh (`rwkv_review/screening.py`, `session.py`
  `_confirm_exactly`) predicts every card fast, then exactly, at the same
  moment, every card within 1e-4 of its target or below it and the next
  lowest ones a daily minimum still takes, plus a sample of 16 others as a
  running check; if the sample is ever off by more than 1e-5 the pass and
  all later ones are exact.

On the same collection the result equals an all-exact query in due cards,
their order and their values. A full refresh (query of all 8,790 cards),
against the engine as shipped before any of this:

| | Shipped | Exact query | Fast + exact confirmation |
| --- | --- | --- | --- |
| Node (V8) | 657 ms | 2,218 ms | ~663 ms (638 + ~25) |
| Bun (JavaScriptCore) | 857 ms | 3,289 ms | ~754 ms (719 + ~35) |

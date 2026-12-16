# WebAssembly vs. desktop: why the recall differs, and what makes it equal

An experiment, not part of the add-on: nothing here is built into the package
or applied by `engine/build.sh`.

## The question

The same collection, model (SM113), state precision (`compact_lowrank`) and
desired retention gave a different RWKV-Instant due count on an iPhone (the
add-on's WebAssembly engine) than on Windows with the fork
(`26.11b1+fsrs7.build.124`): 57 cards at or below 85% against 47, with the
same 296,740 reviews replayed on both.

## What was measured

With `make_native.py` the WebAssembly engine's own code is built as a program
for the machine, and `host.mjs` runs the `.wasm` module in Node (WebAssembly
arithmetic is the same in every engine, so Node gives what the phone's web view
gives). Both were fed the same input (`make_input.py`) and queried at the same
moment. On an AMD Ryzen 9 9900X (AVX2, FMA, AVX-512):

| Engine | Cards ≤ 85% | Equal bit for bit to the desktop |
| --- | --- | --- |
| Fork, desktop (Anki itself, searched through AnkiConnect) | 47 | — |
| Native build of the add-on's engine | 47 | every card (33/33 at 84.9%, 47/47 at 85%, 312/312 at 86%) |
| WebAssembly, as shipped | 60 | no card; mean 0.0015, max 0.015 apart |
| WebAssembly + `0002` (x86 FMA parity) | 63 | no card; mean 0.0013, max 0.019 apart |
| Native + `0002` + `0003` (one maths library) | 56 | — |
| WebAssembly + `0002` + `0003` | 56 | equal to the native build with the same patches, every card |

Also measured: the add-on's re-typing of same-day repeats written by stock Anki
(`history.fed_type`) changes nothing here; the native engine gives the same
bits with and without it.

## The two causes

1. **Fused multiply-add.** The fork's matrix kernels (`add_scaled_in_place`,
   `linear_apply_block`, `dot_product`, `FusedLinear::apply`) use AVX2/FMA on
   x86-64 and NEON on AArch64, and a separate multiply and add elsewhere,
   WebAssembly included. `0002-wasm-x86-avx2-fma-parity.patch` gives the
   WebAssembly build the x86 bits: a fused operation on every element of a
   complete eight-float vector, the x86 kernels' accumulation order in
   `dot_product`, and a separate multiply and add in the tails. The fused
   operation is `f32::mul_add`, a software `fmaf` on WebAssembly: a full
   replay takes about six times as long (31 s to 3 min 15 s in Node).
2. **The maths library.** `exp`, `ln`, `ln_1p`, `tanh`, `powf`, `sin` and `cos`
   come from the platform's C library: Microsoft's UCRT on Windows, musl
   (wasi-libc) in WebAssembly, Apple's on macOS. They are not correctly
   rounded and do not agree in the last bit. UCRT is also not "the double
   result rounded to float": of 20 million random arguments, `expf` differed
   from that in 1,633, `tanhf` in 330,285. UCRT's source is not public, so a
   WebAssembly build cannot reproduce it.
   `0003-portable-libm-math.patch` (the fork's `rslib/src/rwkv`) and
   `0003-stubs-portable-libm-math.patch` (`engine/wasm/stubs/anki`) send every
   such call through the `libm` crate instead, which gives the same bits on
   every target.

Either one alone is enough to move the results: the model is recurrent and the
state is quantized after every answer, so a difference in the last bit of one
value early in the history grows into the same 0.001–0.002 drift as many such
differences. That is why fixing the FMA alone did not narrow the gap.

## What would make phone and desktop equal

Both sides have to compute the same way; the WebAssembly side alone cannot
follow Windows' maths library:

- the fork (desktop) and the add-on's engine both use one maths library
  (`0003`), and
- the WebAssembly build computes the FMA as the desktop's CPU does (`0002`
  for x86-64 with AVX2/FMA; a Mac's NEON kernels end their vectors at four
  floats, not eight, so they need their own variant).

For the fork that is a change to JSchoreels/anki's `rslib/src/rwkv`, which also
changes its results on every platform (once: it is the same model, computed
with other rounding).

## Reproducing

From the repository root, with Rust and Node:

```
engine/build.sh wasm32-wasip1                    # fetches the fork into engine/anki, builds the module
python engine/experiments/wasm-desktop-parity/make_native.py
(cd engine/native && cargo build --release)
python engine/experiments/wasm-desktop-parity/make_input.py <collection db> in.ndjson --deck <deck> --now <ms>
node engine/experiments/wasm-desktop-parity/host.mjs engine/wasm/target/wasm32-wasip1/release/rwkv_sim_wasm.wasm <dir with weights.f32.bin> '{"model":"/main/weights.f32.bin","kind":"sm113","precision":"compact_lowrank","day0":"<day0>"}' in.ndjson > wasm.ndjson
engine/native/target/release/rwkv-sim-native '{"model":"<path>/weights.f32.bin","kind":"sm113","precision":"compact_lowrank","day0":"<day0>"}' < in.ndjson > native.ndjson
python engine/experiments/wasm-desktop-parity/compare.py wasm.ndjson native.ndjson
```

To try the patches, apply `0002` and `0003-portable-libm-math.patch` in
`engine/anki` and `0003-stubs-portable-libm-math.patch` at the repository root,
then build both again (`make_native.py` copies the patched stubs). Add the
`predictions` option (a file in the preopened directory for `host.mjs`) and
`compare.py --predictions` finds the first review where two engines part.

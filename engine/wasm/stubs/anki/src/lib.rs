// Copyright: Ankitects Pty Ltd and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! In place of the fork's `anki` crate for the WebAssembly engine: its
//! `rslib/src/rwkv` (put here by build.rs) and the little of the rest of the
//! crate that code uses. The FSRS helpers in `scheduler::fsrs` and
//! `relative_overdueness` are copied from the fork's
//! `rslib/src/scheduler/fsrs` and `rslib/src/scheduler/rwkv.rs` as they are.

#![allow(dead_code, unused_imports, unused_variables)]

#[link(wasm_import_module = "env")]
extern "C" {
    /// The host's, as the engine itself asks it (engine/wasm/src/lib.rs).
    fn rwkv_cancelled() -> i32;
}

/// Whether the caller has asked to stop the request under way. Asked by the
/// workload jobs at every day they simulate (build.rs puts the question in).
pub(crate) fn stop_asked() -> bool {
    // SAFETY: the host's function takes nothing and returns a number.
    unsafe { rwkv_cancelled() != 0 }
}

pub mod card {
    #[derive(Clone, Copy, Debug, PartialEq, Eq)]
    #[repr(u8)]
    pub enum CardType {
        New = 0,
        Learn = 1,
        Review = 2,
        Relearn = 3,
    }

    #[derive(Clone, Copy, Debug, Default, PartialEq)]
    pub struct FsrsMemoryState {
        pub stability: f32,
        pub stability_internal: f32,
        pub stability_fast: Option<f32>,
        pub difficulty: f32,
    }
}

pub mod deckconfig {
    pub use anki_proto::deck_config::deck_config::config::ReviewCardOrder;

    #[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Hash)]
    pub struct DeckConfigId(pub i64);

    #[derive(Clone, Debug, Default)]
    pub struct DeckConfigInner {
        pub reviews_per_day: u32,
        pub new_per_day: u32,
        pub rwkv_review_minimum_reviews_per_day: u32,
    }

    #[derive(Clone, Debug, Default)]
    pub struct DeckConfig {
        pub id: DeckConfigId,
        pub name: String,
        pub inner: DeckConfigInner,
    }

    impl From<anki_proto::deck_config::DeckConfig> for DeckConfig {
        fn from(v: anki_proto::deck_config::DeckConfig) -> Self {
            Self {
                id: DeckConfigId(v.id),
                name: v.name,
                inner: DeckConfigInner::default(),
            }
        }
    }

    impl prost::Message for DeckConfig {}
}

pub mod decks {
    #[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Hash)]
    pub struct DeckId(pub i64);

    #[derive(Clone, Debug, Default)]
    pub struct NativeDeckName(pub String);

    impl NativeDeckName {
        pub fn from_human_name(s: impl Into<String>) -> Self {
            Self(s.into())
        }
        pub fn as_str(&self) -> &str {
            &self.0
        }
        pub fn as_native_str(&self) -> &str {
            &self.0
        }
    }

    #[derive(Clone, Debug, Default)]
    pub struct NormalDeck {
        pub config_id: i64,
    }

    #[derive(Clone, Debug, Default)]
    pub struct Deck {
        pub id: DeckId,
        pub name: NativeDeckName,
        pub normal: NormalDeck,
    }

    impl Deck {
        pub fn new_normal() -> Self {
            Self::default()
        }
        pub fn normal_mut(&mut self) -> Option<&mut NormalDeck> {
            Some(&mut self.normal)
        }
    }

    impl From<anki_proto::decks::Deck> for Deck {
        fn from(v: anki_proto::decks::Deck) -> Self {
            Self {
                id: DeckId(v.id),
                name: NativeDeckName(v.name),
                normal: NormalDeck::default(),
            }
        }
    }

    impl prost::Message for Deck {}
}

pub mod scheduler {
    pub mod rwkv {
        pub(crate) fn relative_overdueness(retrievability: f32, target_retention: f32) -> f32 {
            retrievability / target_retention.max(0.0001)
        }
    }

    pub mod fsrs {
        use std::io;

        use fsrs::FSRS;

        pub(crate) fn legacy_fsrs_params(params: &[f32]) -> &[f32] {
            if params.is_empty() {
                &fsrs::FSRS6_DEFAULT_PARAMETERS
            } else {
                params
            }
        }

        pub(crate) fn uses_fractional_intervals(params: &[f32]) -> bool {
            params.len() == fsrs::DEFAULT_PARAMETERS.len()
        }

        pub mod memory_state {
            use std::io;

            use fsrs::MemoryState;
            use fsrs::FSRS;

            use super::legacy_fsrs_params;
            use crate::card::FsrsMemoryState;

            pub(crate) fn fsrs_memory_state_for_params(
                params: &[f32],
                memory_state: MemoryState,
            ) -> io::Result<FsrsMemoryState> {
                let fsrs = FSRS::new(legacy_fsrs_params(params))
                    .map_err(|e| io::Error::new(io::ErrorKind::InvalidInput, e.to_string()))?;
                let stability = fsrs.s90(memory_state);
                Ok(FsrsMemoryState {
                    stability,
                    stability_internal: memory_state.stability,
                    stability_fast: Some(memory_state.stability_fast),
                    difficulty: memory_state.difficulty,
                })
            }
        }

        pub mod simulator {
            use std::io;

            pub(crate) fn normalized_fsrs_parameters(params: &[f32]) -> io::Result<Vec<f32>> {
                let converted = match params.len() {
                    0 => fsrs::DEFAULT_PARAMETERS.to_vec(),
                    17 => {
                        let mut parameters = params.to_vec();
                        parameters[4] = parameters[5].mul_add(2.0, parameters[4]);
                        parameters[5] = parameters[5].mul_add(3.0, 1.0).ln() / 3.0;
                        parameters[6] += 0.5;
                        parameters.extend_from_slice(&[0.0, 0.0, 0.0, fsrs::FSRS5_DEFAULT_DECAY]);
                        parameters
                    }
                    19 => {
                        let mut parameters = params.to_vec();
                        parameters.extend_from_slice(&[0.0, fsrs::FSRS5_DEFAULT_DECAY]);
                        parameters
                    }
                    21 | 34 => params.to_vec(),
                    _ => {
                        return Err(io::Error::new(
                            io::ErrorKind::InvalidInput,
                            "invalid FSRS parameter count",
                        ));
                    }
                };
                if converted.iter().any(|w| !w.is_finite()) {
                    Err(io::Error::new(
                        io::ErrorKind::InvalidInput,
                        "invalid FSRS parameter values",
                    ))
                } else {
                    Ok(converted)
                }
            }
        }
    }
}


/// Whether the query being answered may use this target's own, faster
/// arithmetic (the `fast` option of a query: engine/src/run.rs) instead of
/// what Windows x64 computes. Never while reviews are added: the state is
/// always computed as Windows computes it.
/// (A plain static, not an atomic: the engine has one thread, and the
/// compiler may then take the test out of the loops it is in.)
static mut FAST: bool = false;

#[inline(always)]
fn fast() -> bool {
    // SAFETY: WebAssembly without threads: one thread reads and writes it.
    unsafe { FAST }
}

/// The fast arithmetic for as long as this is held (then what was before).
pub struct FastArithmetic(bool);

impl FastArithmetic {
    pub fn enter(on: bool) -> Self {
        // SAFETY: as in `fast`.
        unsafe {
            let before = FAST;
            FAST = on;
            Self(before)
        }
    }
}

impl Drop for FastArithmetic {
    fn drop(&mut self) {
        // SAFETY: as in `fast`.
        unsafe { FAST = self.0 };
    }
}

/// The exact functions behind a call each, so that the fast path inlines as
/// small as the C library's call it replaces.
mod exact {
    #[inline(never)]
    pub fn expf(x: f32) -> f32 { ucrt_math::expf(x) }
    #[inline(never)]
    pub fn logf(x: f32) -> f32 { ucrt_math::logf(x) }
    #[inline(never)]
    pub fn log1pf(x: f32) -> f32 { ucrt_math::log1pf(x) }
    #[inline(never)]
    pub fn tanhf(x: f32) -> f32 { ucrt_math::tanhf(x) }
    #[inline(never)]
    pub fn sinf(x: f32) -> f32 { ucrt_math::sinf(x) }
    #[inline(never)]
    pub fn cosf(x: f32) -> f32 { ucrt_math::cosf(x) }
    #[inline(never)]
    pub fn add_scaled(out: &mut [f32], weights: &[f32], scale: f32) { ucrt_math::add_scaled_fused8(out, weights, scale) }
    #[inline(never)]
    pub fn dot(left: &[f32], right: &[f32]) -> f32 { ucrt_math::dot_fused8(left, right) }
    #[inline(never)]
    pub fn linear_row(input: &[f32], weights: &[f32], out: &mut [f32], inputs: usize, outputs: usize) {
        ucrt_math::linear_row_fused8(input, weights, out, inputs, outputs)
    }
}

/// The maths functions the fork's RWKV code calls, as Windows x64 computes
/// them (Microsoft UCRT on a CPU with FMA3, where the fork's desktop app
/// runs): build.rs sends every `.exp()`, `.ln()`, `.ln_1p()`, `.tanh()`,
/// `.sin()` and `.cos()` of that code here. For `f32` they are ucrt-math's
/// (equal to UCRT on every input), or the C library's in a fast query; no
/// `f64` function runs while reviews are replayed or cards predicted, and
/// those keep the C library's.
pub trait UcrtMath {
    fn ucrt_exp(self) -> Self;
    fn ucrt_ln(self) -> Self;
    fn ucrt_ln_1p(self) -> Self;
    fn ucrt_tanh(self) -> Self;
    fn ucrt_sin(self) -> Self;
    fn ucrt_cos(self) -> Self;
}

impl UcrtMath for f32 {
    #[inline(always)]
    fn ucrt_exp(self) -> f32 {
        if fast() { self.exp() } else { exact::expf(self) }
    }
    #[inline(always)]
    fn ucrt_ln(self) -> f32 {
        if fast() { self.ln() } else { exact::logf(self) }
    }
    #[inline(always)]
    fn ucrt_ln_1p(self) -> f32 {
        if fast() { self.ln_1p() } else { exact::log1pf(self) }
    }
    #[inline(always)]
    fn ucrt_tanh(self) -> f32 {
        if fast() { self.tanh() } else { exact::tanhf(self) }
    }
    #[inline(always)]
    fn ucrt_sin(self) -> f32 {
        if fast() { self.sin() } else { exact::sinf(self) }
    }
    #[inline(always)]
    fn ucrt_cos(self) -> f32 {
        if fast() { self.cos() } else { exact::cosf(self) }
    }
}

impl UcrtMath for f64 {
    #[inline(always)]
    fn ucrt_exp(self) -> f64 {
        self.exp()
    }
    #[inline(always)]
    fn ucrt_ln(self) -> f64 {
        self.ln()
    }
    #[inline(always)]
    fn ucrt_ln_1p(self) -> f64 {
        self.ln_1p()
    }
    #[inline(always)]
    fn ucrt_tanh(self) -> f64 {
        self.tanh()
    }
    #[inline(always)]
    fn ucrt_sin(self) -> f64 {
        self.sin()
    }
    #[inline(always)]
    fn ucrt_cos(self) -> f64 {
        self.cos()
    }
}

/// `a * b + c` with one rounding, as x86's `vfmadd*ps` (build.rs, KERNELS);
/// in a fast query a multiply and an add.
#[inline(always)]
pub(crate) fn fma_f32(a: f32, b: f32, c: f32) -> f32 {
    if fast() { a * b + c } else { ucrt_math::fma_f32(a, b, c) }
}

/// The fork's x86-64 AVX2/FMA kernels (build.rs, KERNELS), or in a fast
/// query this target's plain loops (the fork's own fallbacks).
#[inline(always)]
pub(crate) fn add_scaled_fused8(out: &mut [f32], weights: &[f32], scale: f32) {
    if fast() {
        for (output, weight) in out.iter_mut().zip(weights) {
            *output += weight * scale;
        }
    } else {
        exact::add_scaled(out, weights, scale)
    }
}

#[inline(always)]
pub(crate) fn dot_fused8(left: &[f32], right: &[f32]) -> f32 {
    if fast() {
        left.iter().zip(right).map(|(left, right)| left * right).sum()
    } else {
        exact::dot(left, right)
    }
}

#[inline(always)]
pub(crate) fn linear_row_fused8(input: &[f32], weights: &[f32], out: &mut [f32], inputs: usize, outputs: usize) {
    if fast() {
        ucrt_math::linear_row_plain(input, weights, out, inputs, outputs)
    } else {
        exact::linear_row(input, weights, out, inputs, outputs)
    }
}

include!(concat!(env!("OUT_DIR"), "/rwkv_entry.rs"));

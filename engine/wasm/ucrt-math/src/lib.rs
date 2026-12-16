//! What Windows on x86-64 computes, in portable Rust, for the WebAssembly
//! engine: the single-precision maths functions of Microsoft's C runtime
//! (UCRT, as it runs on a CPU with FMA3) and the fused multiply-add of the
//! fork's x86 kernels, bit for bit.
//!
//! The JSchoreels fork on Windows calls UCRT's `expf`, `logf`, `log1pf`,
//! `tanhf`, `sinf` and `cosf`; WebAssembly would otherwise call musl's, which
//! differ in last bits, and the RWKV state carries such a bit into every
//! later prediction. UCRT's x64 maths is AMD's LibM, which AMD publishes
//! (aocl-libm-ose); the functions here are ports of it, checked against
//! `ucrtbase.dll` on every one of the 2^32 inputs (examples/check_windows.rs).
//!
//! Every operation here is a basic IEEE operation (no platform maths
//! library; the one `f64::mul_add` is correctly rounded everywhere and off
//! the hot paths), so the results are the same on every target, WebAssembly
//! included.

mod expf;
mod fma;
mod kernels;
mod logf;
mod log1pf;
mod tables;
mod tanhf;
mod trig_exceptions;
mod trigf;

pub use expf::expf;
pub use fma::fma_f32;
pub use kernels::{add_scaled_fused8, dot_fused8, linear_row_fused8, linear_row_plain};
pub use logf::logf;
pub use log1pf::log1pf;
pub use tanhf::tanhf;
pub use trigf::{cosf, sinf};

/// `a * b + c` with one rounding, in f64 (the f64 fused multiply-add of
/// AMD's FMA3 routines). Correct on every target; slow where there is no FMA
/// instruction (WebAssembly: a call into the C library's `fma`), so only
/// taken where a result needs it.
#[inline]
pub(crate) fn fma_f64(a: f64, b: f64, c: f64) -> f64 {
    a.mul_add(b, c)
}

/// How close (in f64 units in the last place) a result computed with
/// unfused multiply-adds may come to a point where its rounding to f32
/// changes before it is computed again with the fused ones. The two differ
/// far less than this; examples/check_windows.rs proves the choice on every
/// input.
pub(crate) const SLACK: u64 = 1 << 20;

/// Whether `t`, about to be rounded to f32, is within `slack` f64 ulps of a
/// point halfway between two f32 (where the rounding changes), or outside
/// the normal f32 range (where the halfway points lie elsewhere).
#[inline(always)]
pub(crate) fn near_f32_boundary(t: f64, slack: u64) -> bool {
    const LOW_BITS: u64 = (1 << 29) - 1;
    const HALFWAY: u64 = 1 << 28;
    const NORMAL_LOW: u64 = (1023 - 126) << 52;
    const NORMAL_HIGH: u64 = (1023 + 128) << 52;
    let bits = t.to_bits() & !(1 << 63);
    if !(NORMAL_LOW..NORMAL_HIGH).contains(&bits) {
        return true;
    }
    (bits & LOW_BITS).abs_diff(HALFWAY) <= slack
}

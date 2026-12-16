//! `expf`: AMD's FMA3 routine (aocl-libm-ose src/isa/avx2/gas/expf_fma3.S).
//! In double precision: x = n ln2/64 + r, exp(x) = 2^(n/64) (1 + q(r)),
//! 2^(j/64) from a table. Its four f64 multiply-adds are fused; they are
//! computed unfused, and again fused where the result lies within a hair of
//! an f32 rounding boundary (the plain AVX routine, all unfused, differs from
//! UCRT on one input of 2^32).

use crate::tables::TWO_TO_JBY64;
use crate::{fma_f64, near_f32_boundary, SLACK};

const MAX_ARG: f32 = f32::from_bits(0x42B1_7218); // above: +inf
const MIN_ARG: f32 = f32::from_bits(0xC2CE_8ED0); // AMD's cut-off to zero
const C64_BY_LN2: f64 = f64::from_bits(0x4057_1547_652b_82fe);
const LN2_BY_64: f64 = f64::from_bits(0x3f86_2e42_fefa_39ef);

#[inline(always)]
fn fmadd<const EXACT: bool>(a: f64, b: f64, c: f64) -> f64 {
    if EXACT {
        fma_f64(a, b, c)
    } else {
        a * b + c
    }
}

/// expf_fma3 before its result is scaled by 2^m and rounded to f32.
#[inline(always)]
fn exp_with<const EXACT: bool>(x2: f64, n: i32) -> f64 {
    let r = fmadd::<EXACT>(n as f64, -LN2_BY_64, x2);
    let a = fmadd::<EXACT>(r, 1.0 / 6.0, 0.5);
    let q = fmadd::<EXACT>(r * r, a, r);
    let f = f64::from_bits(TWO_TO_JBY64[(n & 0x3f) as usize]);
    fmadd::<EXACT>(q, f, f)
}

#[inline]
pub fn expf(x: f32) -> f32 {
    if x.is_nan() {
        return x + x;
    }
    if x > MAX_ARG {
        return f32::INFINITY;
    }
    // Below AMD's cut-off UCRT still returns the subnormal results the same
    // formula gives, down to where they round to zero.
    if x < MIN_ARG && x < -104.0 {
        return 0.0;
    }
    let x2 = x as f64;
    let n = (x2 * C64_BY_LN2).round_ties_even() as i32; // cvtpd2dq
    // 2^(n >> 6) into the exponent (psrad 6, psllq 52, paddq)
    let m = ((n >> 6) as u32 as u64) << 52;
    let y = f64::from_bits(exp_with::<false>(x2, n).to_bits().wrapping_add(m));
    if near_f32_boundary(y, SLACK) {
        return f64::from_bits(exp_with::<true>(x2, n).to_bits().wrapping_add(m)) as f32;
    }
    y as f32
}

//! `log1pf`: UCRT computes log(1 + x) as `logf(u) + (x - (u - 1)) / u` with
//! u = 1 + x rounded to f32: the logarithm of the rounded sum, corrected to
//! first order for what the rounding lost. Found from its outputs (where
//! 1 + x is exact in f32, UCRT's `log1pf(x)` equals its `logf(1 + x)` on
//! every input) and checked on all 2^32 inputs. AMD's own `log1pf` routines,
//! in double precision, are more accurate and differ on about 3% of inputs.

use crate::logf;

#[inline]
pub fn log1pf(x: f32) -> f32 {
    let ux = x.to_bits();
    if ux & 0x7f80_0000 == 0x7f80_0000 {
        if ux == 0x7f80_0000 {
            return x; // +inf
        }
        return f32::from_bits(0xffc0_0000 | (ux & 0x007f_ffff)); // NaN (and -inf)
    }
    if x == 0.0 {
        return x; // (-0 stays -0)
    }
    if x == -1.0 {
        return f32::NEG_INFINITY;
    }
    if x < -1.0 {
        return f32::from_bits(0xffc0_0000);
    }
    let u = 1.0f32 + x;
    logf(u) + (x - (u - 1.0)) / u
}

//! A fused multiply-add of single-precision floats, exact (one rounding, as
//! x86's `vfmadd*ss` gives it) and fast where there is no FMA instruction.
//!
//! The product of two `f32` is exact in `f64` (24 + 24 bits of 53), so the
//! fused result is the sum `p + c` rounded once to `f32`. Adding in `f64`
//! rounds it first to 53 bits and then to 24: that second rounding gives the
//! single rounding's result except when the `f64` sum lands exactly on a
//! point halfway between two `f32` (rounding is monotone and those points are
//! `f64` numbers, so the sum cannot pass one). Only then, and outside the
//! normal `f32` range, is the exact error of the sum needed: there the sum is
//! moved one `f64` step towards it before the rounding to `f32`.

const MIDPOINT_MASK: u64 = (1 << 29) - 1; // the f64 mantissa bits below an f32 mantissa
const MIDPOINT: u64 = 1 << 28;
const NORMAL_LOW: u64 = (1023 - 126) << 52; // |t| >= 2^-126
const NORMAL_HIGH: u64 = (1023 + 128) << 52; // |t| < 2^128

/// `a * b + c` rounded once to `f32`.
#[inline(always)]
pub fn fma_f32(a: f32, b: f32, c: f32) -> f32 {
    let p = a as f64 * b as f64;
    let t = p + c as f64;
    let bits = t.to_bits();
    let magnitude = bits & !(1 << 63);
    if bits & MIDPOINT_MASK != MIDPOINT && magnitude >= NORMAL_LOW && magnitude < NORMAL_HIGH {
        return t as f32;
    }
    fma_f32_rare(p, c as f64, t)
}

/// The sums the second rounding may get wrong: on an `f32` midpoint, or out
/// of the normal range (zero, subnormal, overflow, infinity, NaN).
#[cold]
#[inline(never)]
pub(crate) fn fma_f32_rare(p: f64, c: f64, t: f64) -> f32 {
    if !t.is_finite() || t == 0.0 {
        return t as f32; // (an exact zero, or the inputs' infinity or NaN)
    }
    // the exact error of t = p + c (TwoSum; exact, nothing here overflows)
    let bp = t - p;
    let err = (p - (t - bp)) + (c - bp);
    if err == 0.0 || !is_f32_midpoint(t) {
        return t as f32;
    }
    // past the midpoint, towards the exact sum
    let away = (err > 0.0) == (t > 0.0);
    let nudged = f64::from_bits(if away { t.to_bits() + 1 } else { t.to_bits() - 1 });
    nudged as f32
}

/// Whether `t` lies exactly halfway between two neighbouring `f32` values
/// (subnormal ones too, and the largest `f32` and the point where rounding
/// gives infinity).
fn is_f32_midpoint(t: f64) -> bool {
    let r = t as f32;
    let rf = r as f64;
    if rf == t {
        return false;
    }
    let toward = if r.is_infinite() {
        // above the largest f32: the midpoint between it and 2^128
        return t.abs() == (f32::MAX as f64 + 2f64.powi(103));
    } else if t > rf {
        f32_next_up(r)
    } else {
        f32_next_down(r)
    };
    let other = toward as f64;
    if other.is_infinite() {
        return t.abs() == (f32::MAX as f64 + 2f64.powi(103));
    }
    (rf + other) * 0.5 == t
}

fn f32_next_up(x: f32) -> f32 {
    let bits = x.to_bits();
    if x == 0.0 {
        f32::from_bits(1)
    } else if bits >> 31 == 0 {
        f32::from_bits(bits + 1)
    } else {
        f32::from_bits(bits - 1)
    }
}

fn f32_next_down(x: f32) -> f32 {
    -f32_next_up(-x)
}

#[cfg(test)]
mod tests {
    use super::fma_f32;

    fn reference(a: f32, b: f32, c: f32) -> f32 {
        a.mul_add(b, c) // correctly rounded on every target (hardware or libm)
    }

    fn same(x: f32, y: f32) -> bool {
        x.to_bits() == y.to_bits() || (x.is_nan() && y.is_nan())
    }

    #[test]
    fn random_triples() {
        let mut state = 0x9E37_79B9_7F4A_7C15u64;
        let mut next = move || {
            state ^= state << 13;
            state ^= state >> 7;
            state ^= state << 17;
            state
        };
        for _ in 0..20_000_000 {
            let r = next();
            let a = f32::from_bits(r as u32);
            let b = f32::from_bits((r >> 32) as u32);
            let c = f32::from_bits(next() as u32);
            assert!(same(fma_f32(a, b, c), reference(a, b, c)), "{a:e} {b:e} {c:e}");
        }
    }

    #[test]
    fn values_of_a_model() {
        // moderate magnitudes, where midpoints are as likely as anywhere
        let mut state = 0x2545_F491_4F6C_DD1Du64;
        let mut next = move || {
            state ^= state << 13;
            state ^= state >> 7;
            state ^= state << 17;
            state
        };
        let unit = |r: u64| ((r >> 40) as f32 / (1u64 << 24) as f32) * 4.0 - 2.0;
        for _ in 0..20_000_000 {
            let (a, b, c) = (unit(next()), unit(next()), unit(next()));
            assert!(same(fma_f32(a, b, c), reference(a, b, c)), "{a:e} {b:e} {c:e}");
        }
    }

    #[test]
    fn crafted_midpoints() {
        // a*b + c exactly an f32 midpoint, and off it by a little each way
        let mut state = 0xD1B5_4A32_D192_ED03u64;
        let mut next = move || {
            state ^= state << 13;
            state ^= state >> 7;
            state ^= state << 17;
            state
        };
        let mut checked = 0;
        for _ in 0..2_000_000 {
            let a = f32::from_bits(0x3f80_0000 | (next() as u32 & 0x007f_ffff));
            let c = f32::from_bits(0x3f80_0000 | (next() as u32 & 0x007f_ffff));
            for k in [1u32, 2, 3, 4096, 1 << 12 | 1] {
                let b = f32::from_bits(0x3300_0000 + k); // tiny: a*b sits in c's last bits
                for (x, y, z) in [(a, b, c), (-a, b, c), (a, b, -c), (a, -b, -c)] {
                    assert!(same(fma_f32(x, y, z), reference(x, y, z)), "{x:e} {y:e} {z:e}");
                    checked += 1;
                }
            }
        }
        // subnormal, overflow and special results
        let specials = [0.0f32, -0.0, f32::MIN_POSITIVE, 1e-45, -1e-45, f32::MAX, -f32::MAX, f32::INFINITY, f32::NEG_INFINITY, f32::NAN, 1.0, -1.0, 3.4e38, 1e-38, 0.5];
        for &a in &specials {
            for &b in &specials {
                for &c in &specials {
                    assert!(same(fma_f32(a, b, c), reference(a, b, c)), "{a:e} {b:e} {c:e}");
                    checked += 1;
                }
            }
        }
        assert!(checked > 0);
    }
}

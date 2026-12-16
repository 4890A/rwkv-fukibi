//! `sinf` and `cosf`: AMD's FMA3 routines (aocl-libm-ose
//! src/isa/avx2/gas/sinf_fma3.S and cosf_fma3.S, with the macros of
//! src/isa/avx2/include/trig_func.h). In double precision: reduce by pi/2
//! (Cody-Waite below 5e6, Payne-Hanek with 2/pi's bits above), then a
//! polynomial on [-pi/4, pi/4].
//!
//! The range reduction is always computed with exact fused multiply-adds (a
//! quadrant off by one would not show in the result's last bits). The
//! polynomials are computed unfused, and again fused where the result lies
//! within a hair of an f32 rounding boundary (`crate::near_f32_boundary`).
//! On 138 inputs UCRT returns other results than these routines; they are
//! taken from a table (trig_exceptions.rs).

use crate::trig_exceptions::{COSF_EXCEPTIONS, SINF_EXCEPTIONS};
use crate::{fma_f64, near_f32_boundary, SLACK};

const SIN: [f64; 4] = [
    f64::from_bits(0xbfc5555555555555),
    f64::from_bits(0x3f81111111110bb3),
    f64::from_bits(0xbf2a01a019e83e5c),
    f64::from_bits(0x3ec71de3796cde01),
];
const COS: [f64; 4] = [
    f64::from_bits(0x3fa5555555555555),
    f64::from_bits(0xbf56c16c16c16967),
    f64::from_bits(0x3efa01a019f4ec91),
    f64::from_bits(0xbe927e4fa17f667b),
];
const PI_BY_4_BITS: u64 = 0x3fe921fb54442d18; // above: reduce
const TWO_M7_BITS: u64 = 0x3f80000000000000; // from 2^-7: the polynomial
const TWO_M13_BITS: u64 = 0x3f20000000000000; // from 2^-13: one term
const E5_BITS: u64 = 0x415312d000000000; // from 5e6: Payne-Hanek
const TWO_BY_PI: f64 = f64::from_bits(0x3fe45f306dc9c883);
const PIBY2_1: f64 = f64::from_bits(0x3ff921fb54400000);
const PIBY2_1TAIL: f64 = f64::from_bits(0x3dd0b4611a626331);
const PIBY2_LEAD: f64 = f64::from_bits(0x3ff921fb54442d18);
const ONE_SIXTH: f64 = f64::from_bits(0x3fc5555555555555);

#[inline(always)]
fn fmadd<const EXACT: bool>(a: f64, b: f64, c: f64) -> f64 {
    if EXACT {
        fma_f64(a, b, c)
    } else {
        a * b + c
    }
}

/// sin_piby4_sf_fma3
#[inline(always)]
fn sin_piby4<const EXACT: bool>(x: f64) -> f64 {
    let x2 = x * x;
    let mut t = fmadd::<EXACT>(x2, SIN[3], SIN[2]);
    t = fmadd::<EXACT>(x2, t, SIN[1]);
    t = fmadd::<EXACT>(x2, t, SIN[0]);
    let x3 = x * x2;
    fmadd::<EXACT>(t, x3, x)
}

/// cos_piby4_sf_fma3
#[inline(always)]
fn cos_piby4<const EXACT: bool>(x: f64) -> f64 {
    let x2 = x * x;
    let head = 1.0 - x2 * 0.5;
    let mut t = fmadd::<EXACT>(x2, COS[3], COS[2]);
    t = fmadd::<EXACT>(x2, t, COS[1]);
    t = fmadd::<EXACT>(x2, t, COS[0]);
    let x4 = x2 * x2;
    fmadd::<EXACT>(t, x4, head)
}

/// |x| reduced by pi/2: (r, region). range_e_5_sf_fma3 below 5e6,
/// call_remainder_piby2_f above.
fn reduce(ax: f64) -> (f64, u64) {
    if ax.to_bits() < E5_BITS {
        let n = fma_f64(ax, TWO_BY_PI, 0.5) as i32; // vcvttpd2dq: truncate
        let region = (n as i64 as u64) & 3;
        let nf = n as f64;
        let rhead = fma_f64(-nf, PIBY2_1, ax);
        let rtail = nf * PIBY2_1TAIL;
        (rhead - rtail, region)
    } else {
        remainder_piby2(ax)
    }
}

const PIBITS: [u8; 158] = [224, 241, 27, 193, 12, 88, 33, 116, 53, 126, 196, 126, 237, 175, 169, 75, 74, 41, 222, 231, 28, 244, 236, 197, 151, 175, 31, 235, 158, 212, 181, 168, 127, 121, 154, 253, 24, 61, 221, 38, 44, 159, 60, 251, 217, 180, 125, 180, 41, 104, 45, 70, 188, 188, 63, 96, 22, 120, 255, 95, 226, 127, 236, 160, 228, 247, 46, 126, 17, 114, 210, 231, 76, 13, 230, 88, 71, 230, 4, 249, 125, 209, 154, 192, 113, 166, 19, 18, 237, 186, 212, 215, 8, 162, 251, 156, 166, 196, 114, 172, 119, 248, 115, 72, 70, 39, 168, 187, 36, 25, 128, 75, 55, 9, 233, 184, 145, 220, 134, 21, 239, 122, 175, 142, 69, 249, 7, 65, 14, 241, 100, 86, 138, 109, 3, 119, 211, 212, 71, 95, 157, 240, 167, 84, 16, 57, 185, 13, 230, 139, 2, 0, 0, 0, 0, 0, 0, 0];

fn load64(at: usize) -> u64 {
    let mut b = [0u8; 8];
    b.copy_from_slice(&PIBITS[at..at + 8]);
    u64::from_le_bytes(b)
}

/// call_remainder_piby2_f: |x| * 2/pi with 2/pi's bits, in integers.
fn remainder_piby2(ax: f64) -> (f64, u64) {
    let xbits = ax.to_bits();
    let mut xexp = (xbits >> 52) as i64 - 1023;
    let last = (134 - (xexp >> 3)) as usize;
    let mant = (xbits & ((1u64 << 52) - 1)) | (1u64 << 52);
    let p0 = load64(last) as u128 * mant as u128;
    let mut r8 = p0 as u64;
    let carry = (p0 >> 64) as u64;
    let p1 = load64(last + 8) as u128 * mant as u128 + carry as u128;
    let mut r9 = p1 as u64;
    let r10_carry = (p1 >> 64) as u64;
    let p2 = (load64(last + 16).wrapping_mul(mant)).wrapping_add(r10_carry);
    let mut r10 = p2;
    let resexp = (xexp & 7) as u32;
    // the region: the bits above the point, rounded by the next one
    let shift = 54 - resexp;
    let mut region = r10 >> shift;
    let point_five = (r10 >> (shift - 1)) & 1;
    let mut sign = 0u64;
    if point_five == 1 {
        r10 = !r10;
        r9 = !r9;
        r8 = !r8;
        sign = 1 << 63;
    }
    region = (region + point_five) & 3;
    // keep the fraction's bits
    let int_bits = resexp + 10;
    r10 = (r10 << int_bits) >> int_bits;
    xexp = int_bits as i64 - 64;
    if r10 == 0 {
        r10 = r9;
        r9 = r8;
        r8 = 0;
        xexp -= 64;
    }
    let hsb = 63 - r10.leading_zeros() as i64;
    xexp += hsb;
    let s = hsb - 52;
    if s < 0 {
        let s = (-s) as u32;
        let rax = r9;
        r10 <<= s;
        r10 |= rax >> (64 - s);
    } else if s > 0 {
        r10 >>= s as u32;
    }
    let _ = (r9, r8);
    let bits = (r10 & !(1u64 << 52)) | sign | (((xexp + 1023) as u64) << 52);
    (f64::from_bits(bits) * PIBY2_LEAD, region)
}

#[inline(always)]
fn sinf_with<const EXACT: bool>(x: f32) -> f64 {
    let xd = x as f64;
    let ax = xd.to_bits() & !(1u64 << 63);
    if ax > PI_BY_4_BITS {
        let (r, region) = reduce(f64::from_bits(ax));
        let y = if region & 1 == 1 { cos_piby4::<EXACT>(r) } else { sin_piby4::<EXACT>(r) };
        let negate = (region == 2 || region == 3) != (x < 0.0);
        if negate { -y } else { y }
    } else if ax >= TWO_M7_BITS {
        sin_piby4::<EXACT>(xd)
    } else {
        let x3 = xd * xd * xd;
        fmadd::<EXACT>(-x3, ONE_SIXTH, xd)
    }
}

#[inline]
pub fn sinf(x: f32) -> f32 {
    let bits = x.to_bits();
    if bits & 0x7f80_0000 == 0x7f80_0000 {
        return x - x; // NaN for infinities and NaNs
    }
    if ((x as f64).to_bits() & !(1u64 << 63)) < TWO_M13_BITS {
        return x; // sin(x) = x
    }
    let y = sinf_with::<false>(x);
    let y = if near_f32_boundary(y, SLACK) { sinf_with::<true>(x) as f32 } else { y as f32 };
    exception(&SINF_EXCEPTIONS, bits, y)
}

/// UCRT's result where it differs from the routine (all with |y| between
/// 0.46 and 0.79, so only those are looked up).
#[inline(always)]
fn exception(table: &[(u32, u32)], bits: u32, y: f32) -> f32 {
    let a = y.abs();
    if !(0.46..=0.80).contains(&a) {
        return y;
    }
    match table.binary_search_by_key(&bits, |e| e.0) {
        Ok(i) => f32::from_bits(table[i].1),
        Err(_) => y,
    }
}

#[inline(always)]
fn cosf_with<const EXACT: bool>(x: f32) -> f64 {
    let xd = x as f64;
    let ax = xd.to_bits() & !(1u64 << 63);
    if ax > PI_BY_4_BITS {
        let (r, region) = reduce(f64::from_bits(ax));
        let y = if region & 1 == 1 { sin_piby4::<EXACT>(r) } else { cos_piby4::<EXACT>(r) };
        if region == 1 || region == 2 { -y } else { y }
    } else if ax >= TWO_M7_BITS {
        cos_piby4::<EXACT>(xd)
    } else {
        let h = xd * 0.5;
        fmadd::<EXACT>(-xd, h, 1.0)
    }
}

#[inline]
pub fn cosf(x: f32) -> f32 {
    let bits = x.to_bits();
    if bits & 0x7f80_0000 == 0x7f80_0000 {
        return x - x;
    }
    if ((x as f64).to_bits() & !(1u64 << 63)) < TWO_M13_BITS {
        return 1.0;
    }
    let y = cosf_with::<false>(x);
    let y = if near_f32_boundary(y, SLACK) { cosf_with::<true>(x) as f32 } else { y as f32 };
    exception(&COSF_EXCEPTIONS, bits, y)
}

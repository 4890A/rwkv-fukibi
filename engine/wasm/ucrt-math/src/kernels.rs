//! The fork's x86-64 AVX2/FMA kernels, computed bit for bit where there is no
//! FMA instruction: a fused multiply-add on every element of a complete
//! eight-float vector, a separate multiply and add on the rest, and the x86
//! order of accumulation. In WebAssembly four lanes at a time (simd128): the
//! fused operation in double precision, as `fma_f32` does it (fma.rs), with
//! the rare sums it cannot round directly done lane by lane.

#[cfg(not(all(target_arch = "wasm32", target_feature = "simd128")))]
use crate::fma_f32;

/// `add_scaled_in_place_avx2_fma`: `out[i] += weights[i] * scale`.
#[inline]
pub fn add_scaled_fused8(out: &mut [f32], weights: &[f32], scale: f32) {
    let len = out.len().min(weights.len());
    let vector_end = len / 8 * 8;
    #[cfg(all(target_arch = "wasm32", target_feature = "simd128"))]
    {
        use core::arch::wasm32::*;
        let s = f32x4_splat(scale);
        let mut i = 0;
        while i < vector_end {
            // SAFETY: i + 4 <= vector_end <= the length of both slices.
            unsafe {
                let o = v128_load(out.as_ptr().add(i) as *const v128);
                let w = v128_load(weights.as_ptr().add(i) as *const v128);
                v128_store(out.as_mut_ptr().add(i) as *mut v128, simd::fma_f32x4(w, s, o));
            }
            i += 4;
        }
    }
    #[cfg(not(all(target_arch = "wasm32", target_feature = "simd128")))]
    for i in 0..vector_end {
        out[i] = fma_f32(weights[i], scale, out[i]);
    }
    for i in vector_end..len {
        out[i] += weights[i] * scale;
    }
}

/// `dot_product_avx2_fma`: four accumulators of eight lanes over blocks of
/// 32, combined as (0 + 1) + (2 + 3), then one accumulator over blocks of
/// eight, its lanes summed in order, and the rest added one product at a
/// time; every lane step a fused multiply-add.
#[inline]
pub fn dot_fused8(left: &[f32], right: &[f32]) -> f32 {
    let len = left.len().min(right.len());
    let mut lanes = [0.0_f32; 8];
    let mut offset = 0;
    #[cfg(all(target_arch = "wasm32", target_feature = "simd128"))]
    {
        use core::arch::wasm32::*;
        let zero = f32x4_splat(0.0);
        let mut acc = [zero; 8]; // (accumulator k: lanes 0..4 in 2k, 4..8 in 2k + 1)
        // SAFETY: every load reads within offset + 32 <= len, resp. offset + 8 <= len.
        unsafe {
            let l = left.as_ptr();
            let r = right.as_ptr();
            while offset + 32 <= len {
                for (k, a) in acc.iter_mut().enumerate() {
                    let at = offset + k * 4;
                    *a = simd::fma_f32x4(v128_load(l.add(at) as *const v128), v128_load(r.add(at) as *const v128), *a);
                }
                offset += 32;
            }
            let mut lo = f32x4_add(f32x4_add(acc[0], acc[2]), f32x4_add(acc[4], acc[6]));
            let mut hi = f32x4_add(f32x4_add(acc[1], acc[3]), f32x4_add(acc[5], acc[7]));
            while offset + 8 <= len {
                lo = simd::fma_f32x4(v128_load(l.add(offset) as *const v128), v128_load(r.add(offset) as *const v128), lo);
                hi = simd::fma_f32x4(v128_load(l.add(offset + 4) as *const v128), v128_load(r.add(offset + 4) as *const v128), hi);
                offset += 8;
            }
            v128_store(lanes.as_mut_ptr() as *mut v128, lo);
            v128_store(lanes.as_mut_ptr().add(4) as *mut v128, hi);
        }
    }
    #[cfg(not(all(target_arch = "wasm32", target_feature = "simd128")))]
    {
        let mut accs = [[0.0_f32; 8]; 4];
        while offset + 32 <= len {
            for (block, acc) in accs.iter_mut().enumerate() {
                let base = offset + block * 8;
                for lane in 0..8 {
                    acc[lane] = fma_f32(left[base + lane], right[base + lane], acc[lane]);
                }
            }
            offset += 32;
        }
        for lane in 0..8 {
            lanes[lane] = (accs[0][lane] + accs[1][lane]) + (accs[2][lane] + accs[3][lane]);
        }
        while offset + 8 <= len {
            for lane in 0..8 {
                lanes[lane] = fma_f32(left[offset + lane], right[offset + lane], lanes[lane]);
            }
            offset += 8;
        }
    }
    let mut sum = lanes.iter().copied().sum::<f32>();
    while offset < len {
        sum += left[offset] * right[offset];
        offset += 1;
    }
    sum
}

#[cfg(all(target_arch = "wasm32", target_feature = "simd128"))]
pub mod simd {
    use core::arch::wasm32::*;

    /// `a * b + c` on four lanes, each rounded once to f32 (`fma_f32`).
    #[inline(always)]
    pub fn fma_f32x4(a: v128, b: v128, c: v128) -> v128 {
        // lanes 0, 1 and 2, 3 in double precision: the product is exact
        let high = |v: v128| i32x4_shuffle::<2, 3, 2, 3>(v, v);
        let tl = f64x2_add(f64x2_mul(f64x2_promote_low_f32x4(a), f64x2_promote_low_f32x4(b)), f64x2_promote_low_f32x4(c));
        let th = f64x2_add(f64x2_mul(f64x2_promote_low_f32x4(high(a)), f64x2_promote_low_f32x4(high(b))), f64x2_promote_low_f32x4(high(c)));
        let r = i32x4_shuffle::<0, 1, 4, 5>(f32x4_demote_f64x2_zero(tl), f32x4_demote_f64x2_zero(th));
        // the sums the rounding to f32 may get wrong: on an f32 midpoint, or
        // with a result that is zero, subnormal, at the smallest normal
        // exponent, infinite or NaN
        let low_bits = i64x2_splat((1 << 29) - 1);
        let halfway = i64x2_splat(1 << 28);
        let on_midpoint = v128_or(i64x2_eq(v128_and(tl, low_bits), halfway), i64x2_eq(v128_and(th, low_bits), halfway));
        let exponent = v128_and(r, i32x4_splat(0x7f80_0000));
        let out_of_range = v128_or(
            v128_or(i32x4_eq(exponent, i32x4_splat(0)), i32x4_eq(exponent, i32x4_splat(0x0080_0000))),
            i32x4_eq(exponent, i32x4_splat(0x7f80_0000)),
        );
        if v128_any_true(out_of_range) {
            return rare(a, b, c);
        }
        if v128_any_true(on_midpoint) {
            // (a sum on a midpoint that is exact is rounded right: ties to even)
            let pl = f64x2_mul(f64x2_promote_low_f32x4(a), f64x2_promote_low_f32x4(b));
            let ph = f64x2_mul(f64x2_promote_low_f32x4(high(a)), f64x2_promote_low_f32x4(high(b)));
            let cl = f64x2_promote_low_f32x4(c);
            let ch = f64x2_promote_low_f32x4(high(c));
            let zero = f64x2_splat(0.0);
            if inexact_on_midpoint(&[pl, ph, zero, zero], &[cl, ch, zero, zero], &[tl, th, zero, zero], low_bits, halfway) {
                return rare(a, b, c);
            }
        }
        r
    }


    /// Whether one of the sums `t = p + c` lies on an f32 midpoint and is not
    /// exact (TwoSum's error is not zero): the only ones the rounding to f32
    /// gets wrong.
    #[inline(always)]
    fn inexact_on_midpoint(p: &[v128; 4], c: &[v128; 4], t: &[v128; 4], low_bits: v128, halfway: v128) -> bool {
        let mut bad = f64x2_splat(0.0);
        for i in 0..4 {
            let bp = f64x2_sub(t[i], p[i]);
            let err = f64x2_add(f64x2_sub(p[i], f64x2_sub(t[i], bp)), f64x2_sub(c[i], bp));
            let midpoint = i64x2_eq(v128_and(t[i], low_bits), halfway);
            bad = v128_or(bad, v128_and(midpoint, f64x2_ne(err, f64x2_splat(0.0))));
        }
        v128_any_true(bad)
    }

    #[cold]
    #[inline(never)]
    fn rare(a: v128, b: v128, c: v128) -> v128 {
        let mut x = [0.0_f32; 4];
        let mut y = [0.0_f32; 4];
        let mut z = [0.0_f32; 4];
        // SAFETY: four f32 to and from arrays of four.
        unsafe {
            v128_store(x.as_mut_ptr() as *mut v128, a);
            v128_store(y.as_mut_ptr() as *mut v128, b);
            v128_store(z.as_mut_ptr() as *mut v128, c);
        }
        for i in 0..4 {
            z[i] = crate::fma_f32(x[i], y[i], z[i]);
        }
        // SAFETY: as above.
        unsafe { v128_load(z.as_ptr() as *const v128) }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn add_scaled_matches_fma_where_x86_fuses() {
        let w: Vec<f32> = (0..37).map(|i| (i as f32 * 0.37).sin()).collect();
        let mut out: Vec<f32> = (0..37).map(|i| (i as f32 * 0.11).cos()).collect();
        let before = out.clone();
        add_scaled_fused8(&mut out, &w, 0.731);
        for i in 0..37 {
            let want = if i < 32 { w[i].mul_add(0.731, before[i]) } else { before[i] + w[i] * 0.731 };
            assert_eq!(out[i].to_bits(), want.to_bits(), "{i}");
        }
    }
}

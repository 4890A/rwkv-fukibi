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

/// `Linear::apply_into` as x86-64 with AVX2/FMA computes it (column by
/// column `add_scaled_in_place_avx2_fma`): each output starts from `out`
/// (its bias), then for every column with a non-zero input in ascending
/// order `out[o] = fma(weights[c * outputs + o], input[c], out[o])` on
/// outputs below `outputs / 8 * 8`, a separate multiply and add above.
///
/// WebAssembly holds 16 outputs (then 8) in double precision through all
/// columns and rounds them to f32 after every step; one check per column
/// finds the steps the rounding may get wrong (a sum on an f32 midpoint
/// that is not exact, or a result below 2^-125), and only those columns are
/// redone with `fma_f32`, lane by lane.
pub fn linear_row_fused8(input: &[f32], weights: &[f32], out: &mut [f32], inputs: usize, outputs: usize) {
    assert!(input.len() >= inputs && out.len() >= outputs && weights.len() >= inputs * outputs);
    let vector_end = outputs / 8 * 8;
    #[cfg(all(target_arch = "wasm32", target_feature = "simd128"))]
    {
        let mut block = 0;
        while block + 16 <= vector_end {
            // SAFETY: the lengths were checked above; block + 16 <= outputs.
            unsafe { simd::row_block::<8>(input, weights, out, inputs, outputs, block) };
            block += 16;
        }
        while block < vector_end {
            // SAFETY: as above, block + 8 <= outputs.
            unsafe { simd::row_block::<4>(input, weights, out, inputs, outputs, block) };
            block += 8;
        }
    }
    #[cfg(not(all(target_arch = "wasm32", target_feature = "simd128")))]
    for o in 0..vector_end {
        let mut acc = out[o];
        for c in 0..inputs {
            let scale = input[c];
            if scale != 0.0 {
                acc = fma_f32(weights[c * outputs + o], scale, acc);
            }
        }
        out[o] = acc;
    }
    for o in vector_end..outputs {
        let mut acc = out[o];
        for c in 0..inputs {
            let scale = input[c];
            if scale != 0.0 {
                acc += weights[c * outputs + o] * scale;
            }
        }
        out[o] = acc;
    }
}

/// `Linear::apply_into` with a separate multiply and add (the fork's own
/// fallback, `add_scaled_in_place_scalar` column by column), for the fast
/// queries: each output gets `out[o] += weights[c * outputs + o] * input[c]`
/// for the columns with a non-zero input in ascending order: the same
/// operations as that loop, with the outputs held in registers through all
/// columns instead of loaded and stored for each.
pub fn linear_row_plain(input: &[f32], weights: &[f32], out: &mut [f32], inputs: usize, outputs: usize) {
    assert!(input.len() >= inputs && out.len() >= outputs && weights.len() >= inputs * outputs);
    let mut block = 0;
    #[cfg(all(target_arch = "wasm32", target_feature = "simd128"))]
    {
        use core::arch::wasm32::*;
        while block + 16 <= outputs {
            // SAFETY: block + 16 <= outputs; every column's weights within the length checked.
            unsafe {
                let o = out.as_mut_ptr().add(block);
                let mut a0 = v128_load(o as *const v128);
                let mut a1 = v128_load(o.add(4) as *const v128);
                let mut a2 = v128_load(o.add(8) as *const v128);
                let mut a3 = v128_load(o.add(12) as *const v128);
                for c in 0..inputs {
                    let scale = *input.get_unchecked(c);
                    if scale == 0.0 {
                        continue;
                    }
                    let s = f32x4_splat(scale);
                    let w = weights.as_ptr().add(c * outputs + block);
                    a0 = f32x4_add(a0, f32x4_mul(v128_load(w as *const v128), s));
                    a1 = f32x4_add(a1, f32x4_mul(v128_load(w.add(4) as *const v128), s));
                    a2 = f32x4_add(a2, f32x4_mul(v128_load(w.add(8) as *const v128), s));
                    a3 = f32x4_add(a3, f32x4_mul(v128_load(w.add(12) as *const v128), s));
                }
                v128_store(o as *mut v128, a0);
                v128_store(o.add(4) as *mut v128, a1);
                v128_store(o.add(8) as *mut v128, a2);
                v128_store(o.add(12) as *mut v128, a3);
            }
            block += 16;
        }
        while block + 4 <= outputs {
            // SAFETY: as above, block + 4 <= outputs.
            unsafe {
                let o = out.as_mut_ptr().add(block);
                let mut a0 = v128_load(o as *const v128);
                for c in 0..inputs {
                    let scale = *input.get_unchecked(c);
                    if scale == 0.0 {
                        continue;
                    }
                    let w = weights.as_ptr().add(c * outputs + block);
                    a0 = f32x4_add(a0, f32x4_mul(v128_load(w as *const v128), f32x4_splat(scale)));
                }
                v128_store(o as *mut v128, a0);
            }
            block += 4;
        }
    }
    for o in block..outputs {
        let mut acc = out[o];
        for c in 0..inputs {
            let scale = input[c];
            if scale != 0.0 {
                acc += weights[c * outputs + o] * scale;
            }
        }
        out[o] = acc;
    }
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


    /// N double-precision pairs (2N outputs from `block`) through all
    /// columns; see `linear_row_fused8`.
    #[inline(always)]
    pub(super) unsafe fn row_block<const N: usize>(input: &[f32], weights: &[f32], out: &mut [f32], inputs: usize, outputs: usize, block: usize) {
        let low_bits = i64x2_splat((1 << 29) - 1);
        let halfway = i64x2_splat(1 << 28);
        let tiny = f64x2_splat(f64::from_bits((1023 - 125) << 52)); // 2^-125
        let o = out.as_mut_ptr().add(block);
        let mut acc = [f64x2_splat(0.0); N];
        for k in 0..N / 2 {
            let v = v128_load(o.add(4 * k) as *const v128);
            acc[2 * k] = f64x2_promote_low_f32x4(v);
            acc[2 * k + 1] = f64x2_promote_low_f32x4(i32x4_shuffle::<2, 3, 2, 3>(v, v));
        }
        for c in 0..inputs {
            let scale = *input.get_unchecked(c);
            if scale == 0.0 {
                continue;
            }
            let s = f64x2_splat(scale as f64);
            let w = weights.as_ptr().add(c * outputs + block);
            let mut t = [f64x2_splat(0.0); N];
            let mut p = [f64x2_splat(0.0); N];
            let mut flag = i64x2_splat(0);
            for k in 0..N / 2 {
                let v = v128_load(w.add(4 * k) as *const v128);
                p[2 * k] = f64x2_mul(f64x2_promote_low_f32x4(v), s);
                p[2 * k + 1] = f64x2_mul(f64x2_promote_low_f32x4(i32x4_shuffle::<2, 3, 2, 3>(v, v)), s);
            }
            for i in 0..N {
                t[i] = f64x2_add(p[i], acc[i]);
                flag = v128_or(flag, i64x2_eq(v128_and(t[i], low_bits), halfway));
                flag = v128_or(flag, f64x2_lt(f64x2_abs(t[i]), tiny));
            }
            if v128_any_true(flag) && column_needs_care::<N>(&p, &acc, &t, low_bits, halfway, tiny) {
                // this column lane by lane, each fused exactly
                let mut lanes = [0.0f64; 16];
                for i in 0..N {
                    v128_store(lanes.as_mut_ptr().add(2 * i) as *mut v128, acc[i]);
                }
                for (k, lane) in lanes.iter_mut().enumerate().take(2 * N) {
                    *lane = crate::fma_f32(*w.add(k), scale, *lane as f32) as f64;
                }
                for i in 0..N {
                    acc[i] = v128_load(lanes.as_ptr().add(2 * i) as *const v128);
                }
                continue;
            }
            for i in 0..N {
                acc[i] = f64x2_promote_low_f32x4(f32x4_demote_f64x2_zero(t[i]));
            }
        }
        for k in 0..N / 2 {
            let v = i32x4_shuffle::<0, 1, 4, 5>(f32x4_demote_f64x2_zero(acc[2 * k]), f32x4_demote_f64x2_zero(acc[2 * k + 1]));
            v128_store(o.add(4 * k) as *mut v128, v);
        }
    }

    /// Whether a column's step has a lane the rounding to f32 may get
    /// wrong: a sum on an f32 midpoint that is not exact (TwoSum's error is
    /// not zero; an exact one is rounded right, ties to even), or a sum below
    /// 2^-125 that is not zero (where f32's halfway points lie elsewhere).
    #[cold]
    #[inline(never)]
    fn column_needs_care<const N: usize>(p: &[v128; N], c: &[v128; N], t: &[v128; N], low_bits: v128, halfway: v128, tiny: v128) -> bool {
        let mut bad = i64x2_splat(0);
        for i in 0..N {
            let bp = f64x2_sub(t[i], p[i]);
            let err = f64x2_add(f64x2_sub(p[i], f64x2_sub(t[i], bp)), f64x2_sub(c[i], bp));
            let midpoint = i64x2_eq(v128_and(t[i], low_bits), halfway);
            bad = v128_or(bad, v128_and(midpoint, f64x2_ne(err, f64x2_splat(0.0))));
            let small = v128_and(f64x2_lt(f64x2_abs(t[i]), tiny), f64x2_ne(t[i], f64x2_splat(0.0)));
            bad = v128_or(bad, small);
        }
        v128_any_true(bad)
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

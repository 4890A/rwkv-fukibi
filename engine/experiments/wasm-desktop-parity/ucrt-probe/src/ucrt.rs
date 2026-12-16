//! Microsoft UCRT's x64 single-precision maths functions, as computed with
//! FMA3, in portable Rust: ports of AMD's LibM routines (aocl-libm-ose), which
//! were found to give UCRT's bits on every one of the 2^32 inputs (main.rs).
//!
//! Ported from aocl-libm-ose (https://github.com/amd/aocl-libm-ose):
//!   expf  src/isa/avx2/gas/expf_fma3.S (UCRT also returns the subnormal
//!         results below AMD's cut-off: the same formula down to -104)
//!   logf  src/isa/avx2/masm/logf_fma3.asm (without its x == e shortcut)
//!   tanhf src/ref/tanhf.c (WINDOWS branches), with the multiply-adds the
//!         FMA3 build fuses (found by search: `TANHF_FUSE`)
//!
//! Copyright (C) 2008-2022 Advanced Micro Devices, Inc. All rights reserved.
//! Redistribution and use in source and binary forms, with or without
//! modification, are permitted provided that the following conditions are met:
//! 1. Redistributions of source code must retain the above copyright notice,
//!    this list of conditions and the following disclaimer.
//! 2. Redistributions in binary form must reproduce the above copyright notice,
//!    this list of conditions and the following disclaimer in the documentation
//!    and/or other materials provided with the distribution.
//! 3. Neither the name of the copyright holder nor the names of its
//!    contributors may be used to endorse or promote products derived from this
//!    software without specific prior written permission.
//! THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
//! AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
//! IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
//! ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE
//! LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
//! CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
//! SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
//! INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
//! CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
//! ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
//! POSSIBILITY OF SUCH DAMAGE.

/// The multiply-adds of `amd_tanhf` that UCRT's FMA3 build fuses (bit k: the
/// k-th `ma`); bit 8: `r1 + r2` as one fused `r1 - n * trail`.
pub const TANHF_FUSE: u32 = 0b01_1111_1111;

const MAX_ARG: u32 = 0x42B17218;
const MIN_ARG: u32 = 0xC2CE8ED0;
const C64_BY_LN2: u64 = 0x40571547652b82fe;
const MLN2_BY_64: u64 = 0xbf862e42fefa39ef;

pub fn amd_expf(x: f32) -> f32 {
    let max = f32::from_bits(MAX_ARG);
    let min = f32::from_bits(MIN_ARG);
    if x.is_nan() {
        return x + x;
    }
    if x > max {
        return f32::INFINITY;
    }
    if x < min {
        // UCRT: the same formula into the subnormal range, then 0
        if x < -104.0 { return 0.0; }
    }
    let x2 = x as f64;
    let x3 = x2 * f64::from_bits(C64_BY_LN2);
    let n = x3.round_ties_even() as i32; // cvtpd2dq, round to nearest even
    let nd = n as f64;
    let r = nd.mul_add(f64::from_bits(MLN2_BY_64), x2); // vfmadd231sd
    let rr = r.mul_add(r, 0.0); // lane 0 of vfmadd213pd (r*r + 0)
    let a = r.mul_add(1.0 / 6.0, 0.5); // lane 1
    let q = rr.mul_add(a, r); // vfmadd213sd
    let f = f64::from_bits(super::exp_log_tables::TWO_TO_JBY64[(n & 0x3f) as usize]);
    let y = q.mul_add(f, f); // vfmadd231sd
    let m = (n >> 6) as u32 as u64; // vpsrad 6, then vpsllq 52 of the low qword
    let bits = y.to_bits().wrapping_add(m << 52);
    f64::from_bits(bits) as f32 // cvtpd2ps
}



/// AMD's MASM logf_fma3 (aocl-libm-ose src/isa/avx2/masm/logf_fma3.asm).
pub fn amd_logf(x: f32) -> f32 {
    let c = f32::from_bits;
    let ux = x.to_bits();
    if ux & 0x7f80_0000 == 0x7f80_0000 {
        if ux == 0x7f80_0000 { return x; }
        if ux == 0xff80_0000 { return c(0xffc0_0000); }
        return c(ux | 0x0040_0000);
    }
    if x <= 0.0 {
        return if x == 0.0 { f32::NEG_INFINITY } else { c(0xffc0_0000) };
    }
    let mut xexp = ((ux >> 23) as i32 - 127) as f32;
    let mut y_bits = ux & 0x007f_ffff;
    let xm1 = x - 1.0;
    let mut x0 = ux; // xmm0 as bits
    if xexp == -127.0 {
        let temp = c(y_bits | 0x3f80_0000) - 1.0;
        let tb = temp.to_bits();
        xexp = ((tb >> 23) as i32 - 253) as f32;
        y_bits = tb & 0x007f_ffff;
        x0 = y_bits;
    }
    let idx_bits = (x0 & 0x007f_0000) + ((x0 & 0x0000_8000) << 1);
    if xm1.abs() < c(0x3d80_0000) {
        let r = c(x0) - 1.0;
        let u = r / (2.0 + r);
        let corr = r * u;
        let u = u + u;
        let v = u * u;
        let u3 = u * v;
        let t = v.mul_add(c(0x3c4c_cccd), c(0x3daa_aaab));
        let r2 = u3.mul_add(t, -corr);
        return r + r2;
    }
    let index = (idx_bits >> 16) as usize;
    let yv = c(y_bits | 0x3f00_0000);
    let fv = c(idx_bits | 0x3f00_0000);
    let r = (fv - yv) * c(super::exp_log_tables::LOG_F_INV[index]);
    let t = r.mul_add(c(0x3eaa_aaab), c(0x3f00_0000));
    let rr = r * r;
    let poly = t.mul_add(rr, r);
    let z2a = xexp.mul_add(c(0x3805_fdf4), -poly);
    let z1 = xexp.mul_add(c(0x3f31_7000), c(super::exp_log_tables::LOG_128_LEAD[index]));
    let z2 = z2a + c(super::exp_log_tables::LOG_128_TAIL[index]);
    z1 + z2
}

#[inline(always)]
fn ma(fuse: u32, k: u32, a: f32, b: f32, c: f32) -> f32 {
    if fuse & (1 << k) != 0 { a.mul_add(b, c) } else { a * b + c }
}

pub fn amd_tanhf(x: f32) -> f32 {
    amd_tanhf_with(x, TANHF_FUSE)
}

pub fn amd_tanhf_with(x: f32, fuse: u32) -> f32 {
    let ux = x.to_bits();
    let aux = ux & 0x7fff_ffff;
    if aux < 0x3900_0000 {
        return x;
    }
    if aux > 0x7f80_0000 {
        return f32::from_bits(ux | 0x0040_0000);
    }
    let xneg = 1.0f32 - 2.0f32 * ((aux != ux) as i32 as f32);
    let y = xneg * x;
    let z;
    if y > 10.0 {
        z = 1.0;
    } else if y <= 1.0 {
        let y2 = y * y;
        let (c1, c2, c3, c4, c5) = if y < 0.9 {
            (-0.28192806108402678e0f32, -0.14628356048797849e-2f32, 0.4891631088530669873e-4f32, 0.845784192581041099e0f32, 0.3427017942262751343e0f32)
        } else {
            (-0.24069858695196524e0f32, -0.12325644183611929e-2f32, 0.3827534993599483396e-4f32, 0.72209738473684982e0f32, 0.292529068698052819e0f32)
        };
        let inner = ma(fuse, 0, c3, y2, c2);
        let num = ma(fuse, 1, inner, y2, c1);
        let den = ma(fuse, 2, c5, y2, c4);
        z = y + y * y2 * num / den;
    } else {
        let xx = 2.0 * y;
        let r = xx * 4.6166240692e+01f32;
        let n = if r > 0.0 { (r + 0.5) as i32 } else { (r - 0.5) as i32 };
        let nf = n as f32;
        let r1 = ma(fuse, 3, -nf, 2.1659851074e-02f32, xx);
        let r2 = -nf * 9.9831822808e-07f32;
        let j = (n & 0x1f) as usize;
        let f1 = f32::from_bits(super::tanhf_tables::LEAD[j]);
        let f2 = f32::from_bits(super::tanhf_tables::TRAIL[j]);
        let m = (n - j as i32) / 32;
        let r = if fuse & (1 << 8) != 0 { (-nf).mul_add(9.9831822808e-07f32, r1) } else { r1 + r2 };
        let t = ma(fuse, 4, r, 1.66666666665260878863e-01f32, 5.00000000000000008883e-01f32);
        let q = r1 + ma(fuse, 5, r * r, t, r2);
        let z1 = f1;
        let z2 = ma(fuse, 6, f1 + f2, q, f2);
        let n1 = m / 2;
        let n2 = m - n1;
        let t1 = f32::from_bits(((n1 + 127) as u32) << 23);
        let t2 = f32::from_bits(((n2 + 127) as u32) << 23);
        let p = ma(fuse, 7, (z1 + z2) * t1, t2, 1.0);
        z = 1.0 - 2.0 / p;
    }
    xneg * z
}


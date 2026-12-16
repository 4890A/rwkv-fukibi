//! `logf`: AMD's FMA3 routine (aocl-libm-ose src/isa/avx2/masm/logf_fma3.asm,
//! without its `x == e` shortcut, which UCRT does not take). log(x) =
//! k ln2 + log(F) + log1p(f/F), F from a 128-entry table, in single precision
//! with fused multiply-adds.

use crate::fma_f32 as fma;
use crate::tables::{LOG_128_LEAD, LOG_128_TAIL, LOG_F_INV};

const fn c(bits: u32) -> f32 {
    f32::from_bits(bits)
}

#[inline]
pub fn logf(x: f32) -> f32 {
    let ux = x.to_bits();
    if ux & 0x7f80_0000 == 0x7f80_0000 {
        if ux == 0x7f80_0000 {
            return x; // +inf
        }
        if ux == 0xff80_0000 {
            return c(0xffc0_0000); // log(-inf): negative quiet NaN
        }
        return c(ux | 0x0040_0000); // NaN, quieted
    }
    if x <= 0.0 {
        return if x == 0.0 { f32::NEG_INFINITY } else { c(0xffc0_0000) };
    }
    let mut xexp = ((ux >> 23) as i32 - 127) as f32;
    let mut y_bits = ux & 0x007f_ffff;
    let xm1 = x - 1.0;
    let mut x0 = ux; // (the register the index is taken from)
    if xexp == -127.0 {
        // subnormal: 1.m - 1 is normal and carries m; its exponent, less 126, is x's
        let temp = c(y_bits | 0x3f80_0000) - 1.0;
        let tb = temp.to_bits();
        xexp = ((tb >> 23) as i32 - 253) as f32;
        y_bits = tb & 0x007f_ffff;
        x0 = y_bits;
    }
    let idx_bits = (x0 & 0x007f_0000) + ((x0 & 0x0000_8000) << 1);
    if xm1.abs() < c(0x3d80_0000) {
        // near 1: log(1 + r) = 2 atanh(r / (2 + r))
        let r = c(x0) - 1.0;
        let u = r / (2.0 + r);
        let corr = r * u;
        let u = u + u;
        let v = u * u;
        let u3 = u * v;
        let t = fma(v, c(0x3c4c_cccd), c(0x3daa_aaab));
        let r2 = fma(u3, t, -corr);
        return r + r2;
    }
    let index = (idx_bits >> 16) as usize;
    let yv = c(y_bits | 0x3f00_0000);
    let fv = c(idx_bits | 0x3f00_0000);
    let r = (fv - yv) * c(LOG_F_INV[index]);
    let t = fma(r, c(0x3eaa_aaab), c(0x3f00_0000));
    let rr = r * r;
    let poly = fma(t, rr, r);
    let z2a = fma(xexp, c(0x3805_fdf4), -poly);
    let z1 = fma(xexp, c(0x3f31_7000), c(LOG_128_LEAD[index]));
    let z2 = z2a + c(LOG_128_TAIL[index]);
    z1 + z2
}

//! `tanhf`: AMD's reference routine (aocl-libm-ose src/ref/tanhf.c, its
//! WINDOWS branches) as UCRT's FMA3 build compiles it: the multiply-adds
//! marked `fma` below are fused there (found by search, checked on all 2^32
//! inputs). [2,1] rational approximations up to |x| = 1, 1 - 2/(e^2x + 1)
//! above, 1 from 10 on.

use crate::fma_f32 as fma;

const LEAD: [u32; 32] = [
    0x3F800000, 0x3F82C000, 0x3F858000, 0x3F888000, 0x3F8B8000, 0x3F8E8000, 0x3F91C000, 0x3F94C000,
    0x3F980000, 0x3F9B8000, 0x3F9EC000, 0x3FA24000, 0x3FA5C000, 0x3FA98000, 0x3FAD4000, 0x3FB10000,
    0x3FB50000, 0x3FB8C000, 0x3FBD0000, 0x3FC10000, 0x3FC54000, 0x3FC98000, 0x3FCE0000, 0x3FD28000,
    0x3FD74000, 0x3FDBC000, 0x3FE0C000, 0x3FE58000, 0x3FEAC000, 0x3FEFC000, 0x3FF50000, 0x3FFA8000,
];
const TRAIL: [u32; 32] = [
    0x00000000, 0x39D86988, 0x3AAB0D9F, 0x3A407404, 0x3A2E0F1E, 0x3A90E62D, 0x38F4DCE0, 0x3AD3BEA3,
    0x3ADFC146, 0x39D39B9C, 0x3AD4C982, 0x3AC10C0C, 0x3AFB5AA6, 0x3A856AD3, 0x3A41F752, 0x3A8FD607,
    0x391E6678, 0x3AEEBD1D, 0x398A39F4, 0x3AB13329, 0x3A9CA845, 0x3AE6F619, 0x3A923054, 0x3AA07647,
    0x391F9958, 0x3AEEDE5F, 0x39CDEEC0, 0x3AE41B9D, 0x37C6E7C0, 0x3A92E66F, 0x3A95F454, 0x38ECB6D0,
];

const THIRTYTWO_BY_LN2: f32 = 4.6166240692e+01;
const LN2_BY_32_LEAD: f32 = 2.1659851074e-02;
const LN2_BY_32_TAIL: f32 = 9.9831822808e-07;

#[inline]
pub fn tanhf(x: f32) -> f32 {
    let ux = x.to_bits();
    let aux = ux & 0x7fff_ffff;
    if aux < 0x3900_0000 {
        return x; // tanh(x) = x (and ±0)
    }
    if aux > 0x7f80_0000 {
        return f32::from_bits(ux | 0x0040_0000); // NaN, quieted
    }
    let xneg: f32 = if aux != ux { -1.0 } else { 1.0 };
    let y = xneg * x;
    let z = if y > 10.0 {
        1.0
    } else if y <= 1.0 {
        let y2 = y * y;
        let (c1, c2, c3, c4, c5) = if y < 0.9 {
            (-0.28192806108402678e0f32, -0.14628356048797849e-2f32, 0.4891631088530669873e-4f32, 0.845784192581041099e0f32, 0.3427017942262751343e0f32)
        } else {
            (-0.24069858695196524e0f32, -0.12325644183611929e-2f32, 0.3827534993599483396e-4f32, 0.72209738473684982e0f32, 0.292529068698052819e0f32)
        };
        let inner = fma(c3, y2, c2);
        let num = fma(inner, y2, c1);
        let den = fma(c5, y2, c4);
        y + y * y2 * num / den
    } else {
        // p = e^(2y) + 1, as AMD's splitexpf and scaleFloat_2 compute it
        let xx = 2.0 * y;
        let r = xx * THIRTYTWO_BY_LN2;
        let n = if r > 0.0 { (r + 0.5) as i32 } else { (r - 0.5) as i32 };
        let nf = n as f32;
        let r1 = fma(-nf, LN2_BY_32_LEAD, xx);
        let r2 = -nf * LN2_BY_32_TAIL;
        let j = (n & 0x1f) as usize;
        let f1 = f32::from_bits(LEAD[j]);
        let f2 = f32::from_bits(TRAIL[j]);
        let m = (n - j as i32) / 32;
        let r = fma(-nf, LN2_BY_32_TAIL, r1); // (r1 + r2, fused)
        let t = fma(r, 1.66666666665260878863e-01f32, 5.00000000000000008883e-01f32);
        let q = r1 + fma(r * r, t, r2);
        let z2 = fma(f1 + f2, q, f2);
        let n1 = m / 2;
        let n2 = m - n1;
        let t1 = f32::from_bits(((n1 + 127) as u32) << 23);
        let t2 = f32::from_bits(((n2 + 127) as u32) << 23);
        let p = fma((f1 + z2) * t1, t2, 1.0);
        1.0 - 2.0 / p
    };
    xneg * z
}

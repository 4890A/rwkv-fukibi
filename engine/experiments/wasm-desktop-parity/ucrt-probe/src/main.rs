//! Checks the ports in ucrt.rs against this machine's ucrtbase.dll on every
//! f32 input (Windows x64; run with `cargo run --release`). Found equal with
//! ucrtbase 10.0.26100.9711 (Windows 11 26200) on a CPU with FMA3.
mod exp_log_tables;
mod tanhf_tables;
mod ucrt;

use std::sync::atomic::{AtomicU64, Ordering};

extern "C" {
    fn expf(x: f32) -> f32;
    fn logf(x: f32) -> f32;
    fn tanhf(x: f32) -> f32;
}

fn check(name: &str, port: fn(f32) -> f32, ucrt: unsafe extern "C" fn(f32) -> f32) {
    let diff = AtomicU64::new(0);
    let threads = std::thread::available_parallelism().map_or(4, |n| n.get()) as u64;
    std::thread::scope(|scope| {
        for t in 0..threads {
            let diff = &diff;
            scope.spawn(move || {
                let span = (1u64 << 32) / threads + 1;
                let mut local = 0;
                for bits in t * span..((t + 1) * span).min(1 << 32) {
                    let x = f32::from_bits(bits as u32);
                    let (a, b) = (port(x), unsafe { ucrt(x) });
                    if a.to_bits() != b.to_bits() && !(a.is_nan() && b.is_nan() && name != "tanhf") {
                        local += 1;
                    }
                }
                diff.fetch_add(local, Ordering::Relaxed);
            });
        }
    });
    println!("{name}: {} of 2^32 inputs differ from ucrtbase", diff.into_inner());
}

fn main() {
    check("expf", ucrt::amd_expf, expf);
    check("logf", ucrt::amd_logf, logf);
    check("tanhf", ucrt::amd_tanhf, tanhf);
}

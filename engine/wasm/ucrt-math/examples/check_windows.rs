//! Compares each function of ucrt-math with this machine's `ucrtbase.dll` on
//! every one of the 2^32 f32 inputs (Windows x64, on a CPU with FMA3, which
//! UCRT then uses), and prints a digest of every function's outputs over all
//! inputs, for `tests/digests.rs` on machines without Windows.
//!
//!     cargo run --release --example check_windows --target x86_64-pc-windows-msvc
//!
//! (engine/wasm/.cargo/config.toml makes WebAssembly the default target of
//! the folder: the target has to be named.) NaN results count as equal
//! whatever their payload: WebAssembly does not keep NaN payloads anyway.

#[cfg(not(all(windows, target_arch = "x86_64")))]
fn main() {
    eprintln!("check_windows compares with Windows' ucrtbase.dll: run it on Windows x64");
    std::process::exit(2);
}

#[cfg(all(windows, target_arch = "x86_64"))]
fn main() {
    use std::sync::atomic::{AtomicU64, Ordering};
    use std::sync::Mutex;

    #[link(name = "ucrt")]
    extern "C" {
        fn expf(x: f32) -> f32;
        fn logf(x: f32) -> f32;
        fn log1pf(x: f32) -> f32;
        fn tanhf(x: f32) -> f32;
        fn sinf(x: f32) -> f32;
        fn cosf(x: f32) -> f32;
    }

    type F = fn(f32) -> f32;
    type U = unsafe extern "C" fn(f32) -> f32;
    let functions: [(&str, F, U); 6] = [
        ("expf", ucrt_math::expf, expf),
        ("logf", ucrt_math::logf, logf),
        ("log1pf", ucrt_math::log1pf, log1pf),
        ("tanhf", ucrt_math::tanhf, tanhf),
        ("sinf", ucrt_math::sinf, sinf),
        ("cosf", ucrt_math::cosf, cosf),
    ];
    let only: Vec<String> = std::env::args().skip(1).collect();
    let threads = std::thread::available_parallelism().map_or(4, |n| n.get()) as u64;
    let mut failed = false;
    for (name, port, ucrt) in functions {
        if !only.is_empty() && !only.iter().any(|o| o == name) {
            continue;
        }
        let started = std::time::Instant::now();
        let differ = AtomicU64::new(0);
        let examples = Mutex::new(Vec::new());
        let digests = Mutex::new(vec![0u64; threads as usize]);
        std::thread::scope(|scope| {
            for t in 0..threads {
                let (differ, examples, digests) = (&differ, &examples, &digests);
                scope.spawn(move || {
                    let span = (1u64 << 32).div_ceil(threads);
                    let (lo, hi) = (t * span, ((t + 1) * span).min(1 << 32));
                    let mut local = 0u64;
                    let mut digest = 0u64;
                    for bits in lo..hi {
                        let x = f32::from_bits(bits as u32);
                        let ours = port(x);
                        let theirs = unsafe { ucrt(x) };
                        digest = digest.wrapping_add(mix(bits as u32, if ours.is_nan() { 0x7fc0_0000 } else { ours.to_bits() }));
                        if ours.to_bits() != theirs.to_bits() && !(ours.is_nan() && theirs.is_nan()) {
                            local += 1;
                            let mut e = examples.lock().unwrap();
                            if e.len() < 8 {
                                e.push((bits as u32, ours.to_bits(), theirs.to_bits()));
                            }
                        }
                    }
                    differ.fetch_add(local, Ordering::Relaxed);
                    digests.lock().unwrap()[t as usize] = digest;
                });
            }
        });
        let differ = differ.into_inner();
        let digest = digests.into_inner().unwrap().iter().fold(0u64, |a, &d| a.wrapping_add(d));
        println!(
            "{name}: {differ} of 2^32 inputs differ from ucrtbase ({:.1} s); digest {digest:#018x}",
            started.elapsed().as_secs_f64()
        );
        if differ > 0 {
            failed = true;
            for (x, ours, theirs) in examples.into_inner().unwrap() {
                println!("    x = {:#010x} ({:e}): ours {ours:#010x}, ucrtbase {theirs:#010x}", x, f32::from_bits(x));
            }
        }
    }
    if failed {
        std::process::exit(1);
    }
}

/// A hash of one input and its result (splitmix64); the digest of a
/// function is the sum over all inputs, so the order they are taken in does
/// not matter (tests/digests.rs computes the same).
#[allow(dead_code)]
fn mix(x: u32, y: u32) -> u64 {
    let mut z = ((x as u64) << 32 | y as u64).wrapping_add(0x9e37_79b9_7f4a_7c15);
    z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
    z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
    z ^ (z >> 31)
}

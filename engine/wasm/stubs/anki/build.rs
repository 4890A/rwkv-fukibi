// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! Puts the fork's `rslib/src/rwkv` (engine/anki, as engine/build.sh checks
//! it out and patches it) into this crate, with what WebAssembly cannot have
//! taken out: the instant forecast (which needs Anki's queue builder), and
//! the threads of the three workload sweeps. Two things are put in: a job
//! of a sweep asks, at every day it simulates, whether it is to stop; and the
//! states can be written out one at a time (`write_warm_up_states`).
//!
//! Every change is made to text that must be there exactly once: after a
//! change of the fork's commit (engine/CORE_COMMIT) that moved it, the build
//! stops here and says so, rather than build an engine that fails later.

use std::env;
use std::fs;
use std::path::{Path, PathBuf};

const INSTANT_FORECAST_STUB: &str = r#"
use std::io;
use super::*;

impl RwkvInference {
    pub fn forecast_instant_workload_from_warm_up(
        &self,
        _inputs: Vec<RwkvInstantForecastCard>,
        _config: RwkvInstantForecastConfig,
        _progress: &mut dyn FnMut(u32, u32) -> io::Result<()>,
        _day_progress: &mut dyn FnMut(u32, u32, [f32; 5]) -> io::Result<()>,
    ) -> io::Result<RwkvWorkloadForecastOutput> {
        Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "instant workload forecast is not available in the WebAssembly engine",
        ))
    }
}
"#;

/// The fork runs a sweep's jobs on threads and has the calling thread take
/// their results from a channel, telling the caller of each (`progress`,
/// which also says when the caller wants to stop). Without threads the jobs
/// would all be done before the first result is taken. Each sweep is
/// therefore replaced by a loop: one job, then `progress`.
///
/// (the file, the loop that takes the place of the threads)
const SWEEPS: [(&str, &str); 3] = [
    (
        "engine.rs",
        r#"        {
            let _ = (concurrent_targets, &next_target, &stopped);
            let mut completed = 0;
            for &(index, dr) in &queue {
                points[index] = Some(simulate_target(dr)?);
                completed += 1;
                progress(completed + 1, total_steps)?;
            }
        }
"#,
    ),
    (
        "workload_comparison.rs",
        r#"        {
            let _ = (workers, &next_job, &stopped, &progress_pending);
            let mut completed = 1;
            for &(index, job) in jobs.iter() {
                let point = self.compare_target(prepared, config, background, job, &mut || {
                    progress(completed, total)
                })?;
                points[index] = Some(point);
                completed += 1;
                progress(completed, total)?;
            }
        }
"#,
    ),
    (
        "workload_forecast.rs",
        r#"        {
            let _ = (concurrent, &next_path, &stopped);
            let mut completed = 0;
            for path in 0..total {
                results[path as usize] = Some(simulate_path(path)?);
                completed += 1;
                progress(completed, total)?;
            }
        }
"#,
    ),
];

/// With threads, the fork's sweep is stopped between two jobs and the jobs
/// under way are left to end, a few at once. Here a job is alone and the
/// caller waits for it, minutes for a large collection: each day a job
/// simulates therefore begins by asking the host whether to stop (`stop_asked`
/// of this crate). The comparison's jobs ask the caller themselves.
///
/// (the file, the line its loop over the days begins with)
const DAYS: [(&str, &str); 2] = [
    (
        "engine.rs",
        "        for day in 0..config.days_to_simulate {\n",
    ),
    ("workload_forecast.rs", "        for day in 0..days {\n"),
];

const STOP: &str = r#"            if crate::stop_asked() {
                return Err(std::io::Error::new(
                    std::io::ErrorKind::Interrupted,
                    "cancelled",
                ));
            }
"#;

/// `source` with a job's loop over the days asking whether to stop.
fn stopped_by_the_day(name: &str, source: &str) -> String {
    let Some((_, days)) = DAYS.iter().find(|(file, _)| *file == name) else {
        return source.to_string();
    };
    if source.matches(days).count() != 1 {
        panic!(
            "engine/wasm/stubs/anki/build.rs: expected exactly one `{}` in the fork's \
             rslib/src/rwkv/{name}. The fork's source has changed (engine/CORE_COMMIT): look \
             at the loop over the days of its workload job and bring DAYS in this file up to date.",
            days.trim()
        );
    }
    source.replacen(days, &format!("{days}{STOP}"), 1)
}

/// The fork hands out its states for saving as one copy of all of them
/// (`warm_up_snapshot`). WebAssembly memory is never given back, so an
/// engine that saved would hold its state twice from then on: here the
/// states are written to the file one at a time instead, in the layout of
/// the engine's state file (engine/src/store.rs, which the program fills
/// from the snapshot): for each of the four kinds of stream the number of
/// states, then for each state in the order of its id the id, the length
/// and the bytes; then the global state behind a byte that says whether
/// there is one. A pair of models' states are joined as the fork joins them.
///
/// (the file, what is put at its end)
const ADDED: [(&str, &str); 2] = [
    (
        "engine.rs",
        r#"
fn write_each_state(
    out: &mut dyn io::Write,
    states: &HashMap<i64, ModuleState>,
    paired: Option<&HashMap<i64, ModuleState>>,
) -> io::Result<()> {
    if paired.is_some_and(|paired| paired.len() != states.len()) {
        return Err(paired_streams_differ());
    }
    out.write_all(&(states.len() as u64).to_le_bytes())?;
    let mut sorted = states.iter().collect::<Vec<_>>();
    sorted.sort_unstable_by_key(|(identity, _)| **identity);
    for (identity, state) in sorted {
        let mut bytes = serialize_module_state(state);
        if let Some(paired) = paired {
            let other = paired.get(identity).ok_or_else(paired_streams_differ)?;
            bytes = crate::rwkv::paired::join_state(&bytes, &serialize_module_state(other));
        }
        out.write_all(&identity.to_le_bytes())?;
        out.write_all(&(bytes.len() as u64).to_le_bytes())?;
        out.write_all(&bytes)?;
    }
    Ok(())
}

impl RwkvInference {
    /// (rwkv-sim-wasm: engine/wasm/stubs/anki/build.rs)
    pub fn write_warm_up_states(
        &self,
        out: &mut dyn io::Write,
        paired: Option<&RwkvInference>,
    ) -> io::Result<()> {
        let ours = &self.warm_up_states;
        let theirs = paired.map(|paired| &paired.warm_up_states);
        write_each_state(out, &ours.card, theirs.map(|states| &states.card))?;
        write_each_state(out, &ours.note, theirs.map(|states| &states.note))?;
        write_each_state(out, &ours.deck, theirs.map(|states| &states.deck))?;
        write_each_state(out, &ours.preset, theirs.map(|states| &states.preset))?;
        let mut global = ours.global.as_ref().map(serialize_module_state);
        if let Some(theirs) = theirs {
            global = match (global, theirs.global.as_ref().map(serialize_module_state)) {
                (Some(ours), Some(theirs)) => {
                    Some(crate::rwkv::paired::join_state(&ours, &theirs))
                }
                (None, None) => None,
                _ => return Err(paired_streams_differ()),
            };
        }
        match global {
            Some(bytes) => {
                out.write_all(&[1])?;
                out.write_all(&(bytes.len() as u64).to_le_bytes())?;
                out.write_all(&bytes)
            }
            None => out.write_all(&[0]),
        }
    }
}
"#,
    ),
    (
        "runtime.rs",
        r#"
impl RwkvRuntime {
    /// (rwkv-sim-wasm: engine/wasm/stubs/anki/build.rs)
    pub fn write_warm_up_states(&self, out: &mut dyn io::Write) -> io::Result<()> {
        dispatch!(self, engine, engine.write_warm_up_states(out, None), pair => {
            pair.release.write_warm_up_states(out, Some(&pair.instant))
        })
    }
}
"#,
    ),
];

/// `source` with what `ADDED` has for the file at its end.
fn with_additions(name: &str, mut source: String) -> String {
    if let Some((_, added)) = ADDED.iter().find(|(file, _)| *file == name) {
        source.push_str(added);
    }
    source
}

const CHANNEL: &str = "        let (sender, receiver) = std::sync::mpsc::channel();\n";
const SCOPE: &str = "        std::thread::scope(|scope| {\n";
const SCOPE_END: &str = "\n        })?;\n";

/// `source` with its sweep's channel and threads replaced by `in_turn`.
fn without_threads(name: &str, source: &str, in_turn: &str) -> String {
    let stop = |what: &str| -> ! {
        panic!(
            "engine/wasm/stubs/anki/build.rs: {what} in the fork's rslib/src/rwkv/{name}. \
             The fork's source has changed (engine/CORE_COMMIT): look at its workload sweep \
             and bring SWEEPS in this file up to date."
        )
    };
    if source.matches(CHANNEL).count() != 1 {
        stop("expected exactly one channel of a workload sweep");
    }
    let channel = source.find(CHANNEL).unwrap();
    let Some(scope) = source[channel..].find(SCOPE).map(|at| channel + at) else {
        stop("no thread scope after the sweep's channel");
    };
    // (between the two: the list the results are put in, which stays)
    if source[channel + CHANNEL.len()..scope].lines().count() > 3 {
        stop("the thread scope is not where the sweep's channel is");
    }
    let Some(end) = source[scope..].find(SCOPE_END).map(|at| scope + at + SCOPE_END.len()) else {
        stop("the end of the sweep's thread scope was not found");
    };
    let mut patched = String::with_capacity(source.len());
    patched.push_str(&source[..channel]);
    patched.push_str(&source[channel + CHANNEL.len()..scope]);
    patched.push_str(in_turn);
    patched.push_str(&source[end..]);
    // What is left may only be in the fork's tests, which are not built.
    let tests = patched.find("#[cfg(test)]\nmod tests").unwrap_or(patched.len());
    if patched[..tests].contains("thread::scope(") || patched[..tests].contains("mpsc::channel(") {
        stop("threads are used outside the workload sweep");
    }
    patched
}

// ---- Windows arithmetic -----------------------------------------------------
//
// The fork's desktop app on Windows x64 computes the model with the x86
// kernels below (fused multiply-adds) and with Microsoft UCRT's maths
// functions; WebAssembly would compute it with a separate multiply and add
// and with musl's functions, which differ in last bits, and the RWKV state
// carries every such bit into later predictions. So that the WebAssembly
// engine predicts what the desktop app predicts, bit for bit:
//
//  - MATHS: every `.exp()`, `.ln()`, `.ln_1p()`, `.tanh()`, `.sin()` and
//    `.cos()` of the fork's RWKV code goes to this crate's `UcrtMath`
//    (src/lib.rs: ucrt-math, equal to UCRT on every f32 input);
//  - KERNELS: the WebAssembly fallbacks of the kernels the fork writes for
//    x86-64 with AVX2/FMA compute what those compute: a fused multiply-add
//    on every element of a complete eight-float vector, a separate multiply
//    and add on the rest, and their order of accumulation.

/// The maths methods sent to `UcrtMath`.
const MATHS: [&str; 6] = ["exp", "ln", "ln_1p", "tanh", "sin", "cos"];

/// How many calls of MATHS each file of the fork's RWKV code has (outside
/// its *_tests.rs and *bench*.rs files), at engine/CORE_COMMIT: a file that
/// has other numbers stops the build, so a change of the fork's maths is
/// looked at rather than missed.
const MATHS_CALLS: [(&str, usize); 9] = [
    ("answer_time.rs", 17),
    ("answer_time_recal.rs", 7),
    ("bulk.rs", 2),
    ("engine.rs", 50),
    ("fused_packed.rs", 2),
    ("instant_forecast_sampling.rs", 4),
    ("packed_weights.rs", 1),
    ("runtime.rs", 5),
    ("session_inputs.rs", 5),
];

/// (the file, the fork's text, what WebAssembly computes in its place)
const KERNELS: [(&str, &str, &str); 5] = [
    (
        "engine.rs",
        r#"#[cfg(all(not(target_arch = "aarch64"), not(target_arch = "x86_64")))]
#[inline(always)]
fn add_scaled_in_place_arch(out: &mut [f32], weights: &[f32], scale: f32) {
    add_scaled_in_place_scalar(out, weights, scale)
}
"#,
        r#"#[cfg(all(not(target_arch = "aarch64"), not(target_arch = "x86_64")))]
#[inline(always)]
fn add_scaled_in_place_arch(out: &mut [f32], weights: &[f32], scale: f32) {
    let _ = add_scaled_in_place_scalar;
    crate::add_scaled_fused8(out, weights, scale) // (as add_scaled_in_place_avx2_fma)
}
"#,
    ),
    (
        "engine.rs",
        r#"#[cfg(all(not(target_arch = "aarch64"), not(target_arch = "x86_64")))]
#[inline(always)]
fn dot_product_arch(left: &[f32], right: &[f32]) -> f32 {
    dot_product_scalar(left, right)
}
"#,
        r#"#[cfg(all(not(target_arch = "aarch64"), not(target_arch = "x86_64")))]
#[inline(always)]
fn dot_product_arch(left: &[f32], right: &[f32]) -> f32 {
    let _ = dot_product_scalar;
    crate::dot_fused8(left, right) // (as dot_product_avx2_fma)
}
"#,
    ),
    (
        "fused_packed.rs",
        r#"                    #[cfg(target_arch = "x86_64")]
                    if super::x86_avx2_fma_available() && output < self.output / 8 * 8 {
                        *value = weight.mul_add(activation, *value);
                        continue;
                    }
"#,
        r#"                    #[cfg(target_arch = "x86_64")]
                    if super::x86_avx2_fma_available() && output < self.output / 8 * 8 {
                        *value = weight.mul_add(activation, *value);
                        continue;
                    }
                    // (WebAssembly: as x86-64 with AVX2/FMA)
                    #[cfg(target_arch = "wasm32")]
                    if output < self.output / 8 * 8 {
                        *value = crate::fma_f32(weight, activation, *value);
                        continue;
                    }
"#,
    ),
    (
        "engine.rs",
        r#"        #[cfg(target_arch = "x86_64")]
        if rows >= 4 && x86_avx2_fma_available() {
"#,
        r#"        // (WebAssembly: row by row, as add_scaled_in_place_avx2_fma
        // computes each element; linear_apply_block_avx2_fma gives the same)
        #[cfg(target_arch = "wasm32")]
        #[allow(clippy::needless_return)]
        {
            for (row, out) in outs.chunks_exact_mut(self.output).enumerate() {
                crate::linear_row_fused8(&inputs[row * self.input..(row + 1) * self.input], &weight_by_input, out, self.input, self.output);
            }
            return;
        }

        #[cfg(target_arch = "x86_64")]
        if rows >= 4 && x86_avx2_fma_available() {
"#,
    ),
    (
        "engine.rs",
        r#"        #[allow(unreachable_code)]
        for (column, scale) in input.iter().copied().enumerate() {
            if scale == 0.0 {
                continue;
            }
            let weight_column = &weight_by_input[column * self.output..(column + 1) * self.output];
            add_scaled_in_place(out, weight_column, scale);
        }
"#,
        r#"        // (WebAssembly: as add_scaled_in_place_avx2_fma computes each
        // element, the outputs held in registers through all columns)
        #[cfg(target_arch = "wasm32")]
        #[allow(clippy::needless_return)]
        {
            crate::linear_row_fused8(input, &weight_by_input, out, self.input, self.output);
            return;
        }

        #[allow(unreachable_code)]
        for (column, scale) in input.iter().copied().enumerate() {
            if scale == 0.0 {
                continue;
            }
            let weight_column = &weight_by_input[column * self.output..(column + 1) * self.output];
            add_scaled_in_place(out, weight_column, scale);
        }
"#,
    ),
];

/// `source` computing what Windows x64 computes: MATHS and KERNELS above.
fn with_windows_arithmetic(name: &str, source: String) -> String {
    let stop = |what: String| -> ! {
        panic!(
            "engine/wasm/stubs/anki/build.rs: {what} in the fork's rslib/src/rwkv/{name}. \
             The fork's source has changed (engine/CORE_COMMIT): bring MATHS_CALLS and \
             KERNELS in this file up to date, and check the WebAssembly engine against \
             Windows again (engine/wasm/ucrt-math, docs/TECHNICAL.md)."
        )
    };
    let mut source = source;
    for (file, theirs, ours) in KERNELS {
        if file == name {
            if source.matches(theirs).count() != 1 {
                stop(format!("expected exactly one of the kernel `{}`", theirs.lines().nth(2).unwrap_or(theirs).trim()));
            }
            source = source.replacen(theirs, ours, 1);
        }
    }
    if name.ends_with("_tests.rs") || name.contains("bench") {
        return source;
    }
    let mut calls = 0;
    for function in MATHS {
        let call = format!(".{function}()");
        calls += source.matches(&call).count();
        source = source.replace(&call, &format!(".ucrt_{function}()"));
    }
    let expected = MATHS_CALLS.iter().find(|(file, _)| *file == name).map_or(0, |(_, n)| *n);
    if calls != expected {
        stop(format!("{calls} maths calls (.exp() .ln() .ln_1p() .tanh() .sin() .cos()) where {expected} were expected"));
    }
    if calls > 0 {
        source.push_str("\n#[allow(unused_imports)]\nuse crate::UcrtMath as _;\n");
    }
    source
}

fn main() {
    let manifest_dir = PathBuf::from(env::var("CARGO_MANIFEST_DIR").unwrap());
    let src_dir = manifest_dir.join("../../../anki/rslib/src/rwkv");
    let out_root = PathBuf::from(env::var("OUT_DIR").unwrap());
    let out_dir = out_root.join("rwkv");
    let _ = fs::remove_dir_all(&out_dir);
    fs::create_dir_all(&out_dir).unwrap();
    fs::write(
        out_root.join("rwkv_entry.rs"),
        "#[path = \"rwkv/mod.rs\"]\npub mod rwkv;\n",
    )
    .unwrap();

    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rerun-if-changed={}", src_dir.display());
    let entries = fs::read_dir(&src_dir).unwrap_or_else(|err| {
        panic!(
            "{}: {err}. engine/build.sh fetches the fork's source into engine/anki.",
            src_dir.display()
        )
    });
    let mut replaced = Vec::new();
    for entry in entries {
        let entry = entry.unwrap();
        let path = entry.path();
        if path.extension().and_then(|s| s.to_str()) != Some("rs") {
            continue;
        }
        let name = entry.file_name();
        let name_str = name.to_str().unwrap();
        let dest = out_dir.join(&name);
        println!("cargo:rerun-if-changed={}", path.display());
        if name_str == "instant_forecast_queue.rs" {
            fs::write(&dest, "").unwrap();
            replaced.push(name_str.to_string());
        } else if name_str == "instant_workload_forecast.rs" {
            fs::write(&dest, INSTANT_FORECAST_STUB).unwrap();
            replaced.push(name_str.to_string());
        } else if let Some((_, in_turn)) = SWEEPS.iter().find(|(file, _)| *file == name_str) {
            let source = fs::read_to_string(&path).unwrap();
            let patched = stopped_by_the_day(name_str, &without_threads(name_str, &source, in_turn));
            fs::write(&dest, with_windows_arithmetic(name_str, with_additions(name_str, patched))).unwrap();
            replaced.push(name_str.to_string());
        } else if ADDED.iter().any(|(file, _)| *file == name_str) {
            let source = fs::read_to_string(&path).unwrap();
            fs::write(&dest, with_windows_arithmetic(name_str, with_additions(name_str, source))).unwrap();
            replaced.push(name_str.to_string());
        } else {
            let source = fs::read_to_string(&path).unwrap();
            if !name_str.ends_with("_tests.rs")
                && (source.contains("thread::scope(") || source.contains("thread::spawn("))
            {
                panic!(
                    "engine/wasm/stubs/anki/build.rs: the fork's rslib/src/rwkv/{name_str} starts \
                     threads, which the WebAssembly engine has none of: it needs a place in SWEEPS."
                );
            }
            let windows = with_windows_arithmetic(name_str, source.clone());
            if windows == source {
                copy_or_link(&path, &dest);
            } else {
                fs::write(&dest, windows).unwrap();
                replaced.push(name_str.to_string());
            }
        }
    }
    for (file, expected) in MATHS_CALLS {
        assert!(
            expected == 0 || replaced.iter().any(|name| name == file),
            "engine/wasm/stubs/anki/build.rs: the fork's rslib/src/rwkv/{file} is gone \
             (engine/CORE_COMMIT): bring MATHS_CALLS up to date."
        );
    }
    for (file, _, _) in KERNELS {
        assert!(
            replaced.iter().any(|name| name == file),
            "engine/wasm/stubs/anki/build.rs: the fork's rslib/src/rwkv/{file} is gone \
             (engine/CORE_COMMIT): bring KERNELS up to date."
        );
    }
    for expected in [
        "instant_forecast_queue.rs",
        "instant_workload_forecast.rs",
        "engine.rs",
        "runtime.rs",
        "workload_comparison.rs",
        "workload_forecast.rs",
    ] {
        assert!(
            replaced.iter().any(|name| name == expected),
            "engine/wasm/stubs/anki/build.rs: the fork's rslib/src/rwkv/{expected} is gone \
             (engine/CORE_COMMIT): what this file does with it needs another place."
        );
    }
}

fn copy_or_link(src: &Path, dst: &Path) {
    #[cfg(unix)]
    if std::os::unix::fs::symlink(src, dst).is_ok() {
        return;
    }
    fs::copy(src, dst).unwrap();
}

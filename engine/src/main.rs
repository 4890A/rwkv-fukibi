// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! The RWKV recall model of the JSchoreels/anki fork as a command-line program.
//!
//! `rwkv-sim run` reads JSON lines on stdin and writes one JSON line per
//! request that has a reply. The add-on starts it and talks to it over pipes
//! (`rwkv_review/engine.py`). The protocol is described in `README.md`.

mod memorised;
mod predict;
mod run;
mod store;
mod workload;

use std::collections::HashMap;

use anyhow::bail;
use anyhow::Result;

#[global_allocator]
static GLOBAL: mimalloc::MiMalloc = mimalloc::MiMalloc;

extern "C" {
    fn mi_collect(force: bool);
}

/// Returns unused mimalloc arenas to the OS. The fork's
/// `release_free_memory_to_os` trims glibc/macOS system allocators, which
/// are bypassed when mimalloc is the global allocator.
pub(crate) fn collect_memory() {
    // SAFETY: mi_collect(true) forces eager garbage collection and purging of
    // unused pages in mimalloc; live allocations are unaffected.
    unsafe {
        mi_collect(true);
    }
}

/// Whether the caller has sent `cancel` for what is being worked on. (The
/// WebAssembly engine, which has no thread to read its input meanwhile, asks
/// its host instead: engine/wasm/src/lib.rs.)
pub(crate) fn cancel_requested(cancel: &std::sync::atomic::AtomicUsize) -> bool {
    cancel.load(std::sync::atomic::Ordering::Acquire) > 0
}

const USAGE: &str = "\
rwkv-sim run --model WEIGHTS [--kind sm113] [--precision compact_lowrank] [--meta meta.json]
             [--day0 EPOCH_SECS] [--target 0.9] [--load STATE] [--input FILE]
             [--predictions FILE.csv]
             [--instant-model WEIGHTS --instant-kind sm113]
             [--time-head FILE] [--instant-time-head FILE] [--undo-frames 128]
    Reads JSON lines (stdin, or FILE), writes one JSON line per request that
    has a reply. --instant-model: a second model beside the first for recall
    and button probabilities (the fork's pair). --time-head / --instant-time-head:
    the answer-time head of the first / instant model.";

/// `--name value` pairs and the other arguments.
pub(crate) struct Args {
    pub options: HashMap<String, String>,
    pub positional: Vec<String>,
}

impl Args {
    fn parse(args: impl Iterator<Item = String>) -> Result<Self> {
        let mut options = HashMap::new();
        let mut positional = Vec::new();
        let mut args = args.peekable();
        while let Some(arg) = args.next() {
            if let Some(name) = arg.strip_prefix("--") {
                let Some(value) = args.next() else {
                    bail!("--{name} needs a value");
                };
                options.insert(name.to_string(), value);
            } else {
                positional.push(arg);
            }
        }
        Ok(Self {
            options,
            positional,
        })
    }

    pub fn get(&self, name: &str) -> Option<&str> {
        self.options.get(name).map(String::as_str)
    }
}

fn main() {
    let mut args = std::env::args().skip(1);
    let result = match args.next().as_deref() {
        Some("run") => Args::parse(args).and_then(run::main),
        _ => {
            eprintln!("{USAGE}");
            std::process::exit(2);
        }
    };
    if let Err(err) = result {
        eprintln!("rwkv-sim: {err:#}");
        std::process::exit(1);
    }
}

/// The day a time falls on, counted from the collection's first day, as the
/// fork's `rwkv_historical_day_offset` counts it. `day0`: when day 0 starts,
/// in seconds since the epoch.
pub(crate) fn day_offset(millis: i64, day0: i64) -> i64 {
    millis.div_euclid(1000).saturating_sub(day0).div_euclid(86_400).max(0)
}

/// The model's name for the state a card is answered in (the fork's
/// `RwkvReviewState`): 0 is the first answer of a learning sequence, the
/// others are the review log's kind + 1.
pub(crate) const KINDS: [&str; 7] = [
    "new",
    "learning",
    "review",
    "relearning",
    "filtered",
    "manual",
    "rescheduled",
];

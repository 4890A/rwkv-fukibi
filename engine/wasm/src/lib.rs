// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! The engine (`engine/src`) as a WebAssembly module, for systems where the
//! add-on cannot start a program (`rwkv_review/wasm_engine.py`).
//!
//! The host calls `rwkv_start` once with the options the program takes on
//! its command line, then `rwkv_step` with the lines the program reads on
//! its standard input. What the program writes to its standard output goes
//! to the host through `rwkv_emit`, every line in the order the program
//! writes it. The engine has no thread that reads ahead for a `cancel`:
//! where the program looks whether one has come, this asks the host
//! (`rwkv_cancelled`).

#![allow(dead_code, unused_imports, unused_variables)]

// (the simulation kernels are written for four floats at a time; without
// this the module is correct and several times slower)
#[cfg(not(target_feature = "simd128"))]
compile_error!(
    "rwkv-sim-wasm must be built with +simd128: engine/build.sh wasm32-wasip1, or cargo build in engine/wasm"
);

#[path = "../../src/memorised.rs"]
mod memorised;
#[path = "../../src/predict.rs"]
mod predict;
#[path = "../../src/run.rs"]
mod run;
#[path = "../../src/store.rs"]
mod store;
#[path = "../../src/workload.rs"]
mod workload;

use std::alloc::Layout;
use std::collections::HashMap;
use std::io::{self, Write};
use std::sync::atomic::AtomicUsize;
use std::sync::Mutex;
use std::time::Instant;

use serde_json::json;

#[link(wasm_import_module = "env")]
extern "C" {
    /// Lines of the engine's output for the host, each ended by a newline.
    fn rwkv_emit(ptr: *const u8, len: usize);
    /// Whether the caller has asked to stop what `rwkv_step` is working on.
    fn rwkv_cancelled() -> i32;
}

pub(crate) fn collect_memory() {}

/// The module's memory, grown in large steps.
///
/// The allocator behind `System` (wasi-libc's) asks for more memory 64 KiB
/// at a time, thousands of times on the way to a large collection's state.
/// Where the host has reserved the memory's whole address range that costs
/// nothing. Where it has not (JavaScriptCore without its fast memories, as
/// on a phone short of address space: `Memory::grow` in its WasmMemory.cpp),
/// every growth allocates the new size and copies the whole memory into it.
/// So whenever the memory is found to have grown, as much again as an eighth
/// of it (8 MiB at least) is taken from the allocator and given straight
/// back: the allocator keeps it for what is asked of it next, and the memory
/// grows a few dozen times instead. What is held ahead is never touched
/// until it is used.
struct InLargeSteps;

#[global_allocator]
static ALLOCATOR: InLargeSteps = InLargeSteps;

/// The memory's size in pages when it was last looked at, and how often it
/// was found larger (`stats` reports it as `memory_grows`).
static PAGES: AtomicUsize = AtomicUsize::new(0);
static GROWN: AtomicUsize = AtomicUsize::new(0);
const AHEAD_LEAST: usize = 8 << 20;
const PAGE: usize = 65_536;

pub(crate) fn memory_grows() -> usize {
    GROWN.load(std::sync::atomic::Ordering::Relaxed)
}

impl InLargeSteps {
    #[inline(always)]
    fn look(&self) {
        let pages = core::arch::wasm32::memory_size::<0>();
        if pages != PAGES.load(std::sync::atomic::Ordering::Relaxed) {
            self.grew(pages);
        }
    }

    #[cold]
    fn grew(&self, pages: usize) {
        use std::alloc::{GlobalAlloc, System};
        use std::sync::atomic::Ordering::Relaxed;
        if PAGES.swap(pages, Relaxed) == 0 {
            return; // (the first look: as the module was made)
        }
        GROWN.fetch_add(1, Relaxed);
        let ahead = AHEAD_LEAST.max(pages.saturating_mul(PAGE) / 8);
        if let Ok(layout) = Layout::from_size_align(ahead, 16) {
            // SAFETY: a block of a size that is not zero, given back as it was taken.
            unsafe {
                let block = System.alloc(layout);
                if !block.is_null() {
                    System.dealloc(block, layout);
                }
            }
        }
        let after = core::arch::wasm32::memory_size::<0>();
        if after > pages {
            GROWN.fetch_add(1, Relaxed);
        }
        PAGES.store(after, Relaxed);
    }
}

// SAFETY: every call is `System`'s own, with what it was called with.
unsafe impl std::alloc::GlobalAlloc for InLargeSteps {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        let block = std::alloc::System.alloc(layout);
        self.look();
        block
    }

    unsafe fn alloc_zeroed(&self, layout: Layout) -> *mut u8 {
        let block = std::alloc::System.alloc_zeroed(layout);
        self.look();
        block
    }

    unsafe fn realloc(&self, block: *mut u8, layout: Layout, size: usize) -> *mut u8 {
        let block = std::alloc::System.realloc(block, layout, size);
        self.look();
        block
    }

    unsafe fn dealloc(&self, block: *mut u8, layout: Layout) {
        std::alloc::System.dealloc(block, layout)
    }
}

/// Whether the caller has sent `cancel` for what is being worked on: the
/// host knows (see the module's description).
pub(crate) fn cancel_requested(_cancel: &AtomicUsize) -> bool {
    // SAFETY: an import without arguments that the host always provides.
    unsafe { rwkv_cancelled() != 0 }
}

pub(crate) fn day_offset(millis: i64, day0: i64) -> i64 {
    millis
        .div_euclid(1000)
        .saturating_sub(day0)
        .div_euclid(86_400)
        .max(0)
}

pub(crate) const KINDS: [&str; 7] = [
    "new",
    "learning",
    "review",
    "relearning",
    "filtered",
    "manual",
    "rescheduled",
];

pub(crate) struct Args {
    pub options: HashMap<String, String>,
    pub positional: Vec<String>,
}

impl Args {
    pub fn get(&self, name: &str) -> Option<&str> {
        self.options.get(name).map(String::as_str)
    }
}

/// The options `rwkv_start` takes: those of the program that work here.
/// `load` and `input` are the program's own doing (the host sends a `load`
/// line), and the answer-time heads are found beside the weights.
const OPTIONS: &[&str] = &[
    "model",
    "kind",
    "precision",
    "meta",
    "day0",
    "target",
    "undo-frames",
    "predictions",
    "instant-model",
    "instant-kind",
];

struct Session {
    sim: run::Sim,
    started: Instant,
    /// How many lines have been read, for the `"line"` of an error.
    lines: u64,
}

static SESSION: Mutex<Option<Session>> = Mutex::new(None);
static LAST_OUT: Mutex<Vec<u8>> = Mutex::new(Vec::new());

/// The engine's output on its way to the host. Lines are held until the
/// engine flushes (after a progress line, and after the replies it writes
/// itself) or the step ends, and then sent together: what the host gets is
/// one stream in the order of the writes, whoever made them.
struct Emitter {
    buf: Vec<u8>,
}

impl Emitter {
    fn send(&mut self) {
        if let Some(end) = self.buf.iter().rposition(|&byte| byte == b'\n') {
            // SAFETY: the host reads `end + 1` bytes of `buf` during the call.
            unsafe { rwkv_emit(self.buf.as_ptr(), end + 1) };
            self.buf.drain(..=end);
        }
    }

    fn line(&mut self, value: &serde_json::Value) {
        let _ = serde_json::to_writer(&mut self.buf, value);
        self.buf.push(b'\n');
    }
}

impl Write for Emitter {
    fn write(&mut self, data: &[u8]) -> io::Result<usize> {
        self.buf.extend_from_slice(data);
        Ok(data.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        self.send();
        Ok(())
    }
}

fn layout(len: usize) -> Option<Layout> {
    Layout::from_size_align(len.max(1), 1).ok()
}

/// Memory for the host to write `len` bytes of input into. Null if there is none.
#[no_mangle]
pub extern "C" fn rwkv_alloc(len: usize) -> *mut u8 {
    match layout(len) {
        // SAFETY: the layout has a size of at least one byte.
        Some(layout) => unsafe { std::alloc::alloc(layout) },
        None => std::ptr::null_mut(),
    }
}

/// Gives back what `rwkv_alloc(len)` returned.
#[no_mangle]
pub extern "C" fn rwkv_free(ptr: *mut u8, len: usize) {
    if let (false, Some(layout)) = (ptr.is_null(), layout(len)) {
        // SAFETY: by the contract above `ptr` came from `alloc` with this layout.
        unsafe { std::alloc::dealloc(ptr, layout) };
    }
}

#[no_mangle]
pub extern "C" fn rwkv_out_ptr() -> *const u8 {
    LAST_OUT.lock().unwrap().as_ptr()
}

#[no_mangle]
pub extern "C" fn rwkv_out_len() -> usize {
    LAST_OUT.lock().unwrap().len()
}

fn error_line(message: &str) -> Vec<u8> {
    (json!({ "error": message }).to_string() + "\n").into_bytes()
}

/// Keeps `bytes` for `rwkv_out_ptr` / `rwkv_out_len`; their length.
fn set_out(bytes: Vec<u8>) -> i32 {
    let len = i32::try_from(bytes.len()).expect("a status line is short");
    *LAST_OUT.lock().unwrap() = bytes;
    len
}

fn failed(message: &str) -> i32 {
    -set_out(error_line(message))
}

/// The host's bytes as text.
fn input<'a>(ptr: *const u8, len: usize) -> Result<&'a str, String> {
    if len == 0 {
        return Ok("");
    }
    if ptr.is_null() {
        return Err("no input".into());
    }
    // SAFETY: the host wrote `len` bytes at `ptr`, which `rwkv_alloc` gave
    // it, and keeps them until the call returns.
    let bytes = unsafe { std::slice::from_raw_parts(ptr, len) };
    std::str::from_utf8(bytes).map_err(|err| format!("the input is not UTF-8: {err}"))
}

/// Loads the model. `opts`: a JSON object of the program's options, without
/// their dashes. Returns the length of `{"ok":true}`, or minus the length of
/// an `{"error":…}` line; either is at `rwkv_out_ptr`.
#[no_mangle]
pub extern "C" fn rwkv_start(opts_ptr: *const u8, opts_len: usize) -> i32 {
    let raw = match input(opts_ptr, opts_len) {
        Ok(raw) => raw,
        Err(err) => return failed(&err),
    };
    let options: HashMap<String, String> = match serde_json::from_str(raw) {
        Ok(options) => options,
        Err(err) => return failed(&format!("the options: {err}")),
    };
    let mut unknown: Vec<&str> = options
        .keys()
        .map(String::as_str)
        .filter(|name| !OPTIONS.contains(name))
        .collect();
    unknown.sort_unstable();
    if let Some(name) = unknown.first() {
        return failed(&format!(
            "the option {name:?} is not available in the WebAssembly engine; it takes {OPTIONS:?}"
        ));
    }
    let args = Args {
        options,
        positional: Vec::new(),
    };
    match run::open(&args) {
        Ok(sim) => {
            *SESSION.lock().unwrap() = Some(Session {
                sim,
                started: Instant::now(),
                lines: 0,
            });
            set_out(b"{\"ok\":true}\n".to_vec())
        }
        Err(err) => failed(&format!("{err:#}")),
    }
}

/// Works through lines as the program does through its standard input. The
/// replies go to `rwkv_emit`, in the order of the lines. Returns 0, or minus
/// the length of an `{"error":…}` line at `rwkv_out_ptr` when the lines
/// could not be read at all.
#[no_mangle]
pub extern "C" fn rwkv_step(lines_ptr: *const u8, lines_len: usize) -> i32 {
    let raw = match input(lines_ptr, lines_len) {
        Ok(raw) => raw,
        Err(err) => return failed(&err),
    };
    let mut guard = SESSION.lock().unwrap();
    let Some(session) = guard.as_mut() else {
        return failed("session not started");
    };
    let mut out = Emitter { buf: Vec::new() };
    for line in raw.lines() {
        session.lines += 1;
        if line.trim().is_empty() {
            continue;
        }
        match session.sim.handle(line, &mut out, session.started) {
            Ok(Some(reply)) => out.line(&reply),
            Ok(None) => {}
            Err(err) => {
                out.line(&json!({"error": format!("{err:#}"), "line": session.lines}));
            }
        }
    }
    out.send();
    0
}

/// Writes out what the engine still holds (the reviews not yet taken in, the
/// predictions of a replay), as the program does when its input ends.
#[no_mangle]
pub extern "C" fn rwkv_finish() -> i32 {
    let mut guard = SESSION.lock().unwrap();
    let Some(session) = guard.as_mut() else {
        return set_out(b"{\"ok\":true}\n".to_vec());
    };
    match session.sim.finish() {
        Ok(()) => set_out(b"{\"ok\":true}\n".to_vec()),
        Err(err) => failed(&format!("{err:#}")),
    }
}

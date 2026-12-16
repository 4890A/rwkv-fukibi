"""Builds engine/native: the WebAssembly engine's own code (engine/wasm/src/lib.rs,
engine/src, the stub crates and the fork's rslib/src/rwkv) as a program for this
machine, to compare its results with the WebAssembly module's bit for bit.

It differs from the module only where WebAssembly forces it to: the host's two
imports become functions of the program (output to stdout, never cancelled), the
module's allocator is left out, and the stub rayon gets the `spawn` fsrs-rs calls
off WebAssembly. Run from the repository root after engine/build.sh wasm32-wasip1
has fetched the fork's source into engine/anki:

    python engine/experiments/wasm-desktop-parity/make_native.py
    cd engine/native && cargo build --release

The program takes the options of `rwkv_start` as JSON in its first argument and
protocol lines on stdin: target/release/rwkv-sim-native '{"model":...}' < lines
"""

from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
WASM = ROOT / "engine" / "wasm"
NATIVE = ROOT / "engine" / "native"

MAIN = r'''
fn main() {
    use std::io::BufRead;
    let opts = std::env::args().nth(1).expect("the options, as JSON");
    let started = rwkv_start(opts.as_ptr(), opts.len());
    eprint!("{}", String::from_utf8_lossy(&LAST_OUT.lock().unwrap().clone()));
    if started < 0 {
        std::process::exit(1);
    }
    // reviews by 1,024, anything else on its own: as the add-on hands them over
    let mut chunk = String::new();
    let mut count = 0;
    for line in std::io::stdin().lock().lines() {
        let line = line.unwrap();
        chunk.push_str(&line);
        chunk.push('\n');
        count += 1;
        if count >= 1024 || !line.contains("\"op\":\"review\"") {
            rwkv_step(chunk.as_ptr(), chunk.len());
            chunk.clear();
            count = 0;
        }
    }
    if !chunk.is_empty() {
        rwkv_step(chunk.as_ptr(), chunk.len());
    }
    rwkv_finish();
    eprint!("{}", String::from_utf8_lossy(&LAST_OUT.lock().unwrap().clone()));
}
'''

HOST = r'''
unsafe fn rwkv_emit(ptr: *const u8, len: usize) {
    use std::io::Write;
    let mut out = std::io::stdout().lock();
    let _ = out.write_all(std::slice::from_raw_parts(ptr, len));
    let _ = out.flush();
}

#[no_mangle]
pub extern "C" fn rwkv_cancelled() -> i32 {
    0
}
'''

SPAWN = '''
/// (native harness only: fsrs-rs calls this off WebAssembly; run it here)
pub fn spawn<F: FnOnce() + Send + 'static>(f: F) {
    f()
}
'''


def main() -> None:
    if not (ROOT / "engine" / "anki" / "rslib" / "src" / "rwkv").is_dir():
        sys.exit("engine/anki is missing: run engine/build.sh wasm32-wasip1 first")
    if NATIVE.exists():
        shutil.rmtree(NATIVE)
    (NATIVE / "src").mkdir(parents=True)
    shutil.copytree(WASM / "stubs", NATIVE / "stubs")
    rayon = NATIVE / "stubs" / "rayon" / "src" / "lib.rs"
    rayon.write_text(rayon.read_text(encoding="utf8") + SPAWN, encoding="utf8", newline="\n")

    cargo = (WASM / "Cargo.toml").read_text(encoding="utf8")
    cargo = cargo.replace('name = "rwkv-sim-wasm"', 'name = "rwkv-sim-native"')
    cargo = re.sub(r"\[lib\]\ncrate-type = \[[^\]]*\]\n", "", cargo)
    (NATIVE / "Cargo.toml").write_text(cargo, encoding="utf8", newline="\n")

    src = (WASM / "src" / "lib.rs").read_text(encoding="utf8")
    src = src.replace('#[cfg(not(target_feature = "simd128"))]\ncompile_error!', "#[cfg(any())]\ncompile_error!")
    src = src.replace('#[path = "../../src/', '#[path = "../../src/')  # (engine/native/src: same depth)
    src, imports = re.subn(r'#\[link\(wasm_import_module = "env"\)\]\nextern "C" \{.*?\n\}\n', HOST, src, count=1, flags=re.S)
    start = src.index("/// The module's memory, grown in large steps.")
    end = src.index("/// Whether the caller has sent `cancel`")
    src = src[:start] + "pub(crate) fn memory_grows() -> usize {\n    0\n}\n\n" + src[end:] + MAIN
    if imports != 1:
        sys.exit("engine/wasm/src/lib.rs has changed: its host imports were not found")
    (NATIVE / "src" / "main.rs").write_text(src, encoding="utf8", newline="\n")
    print(f"wrote {NATIVE}; now: cd engine/native && cargo build --release")


if __name__ == "__main__":
    main()

// Runs rwkv_sim_wasm.wasm under Node's WASI, as the add-on's web view does:
// rwkv_start(opts), then rwkv_step over the lines of a file, rwkv_finish.
// usage: node host.mjs <module.wasm> <main dir> <opts json> <lines file>
import { readFileSync, writeSync } from "node:fs";
import { WASI } from "node:wasi";

const [wasmPath, mainDir, optsJson, linesPath] = process.argv.slice(2);
const wasi = new WASI({ version: "preview1", args: [], env: {}, preopens: { "/main": mainDir } });
let mem;
const env = {
  rwkv_emit(ptr, len) {
    writeSync(1, Buffer.from(new Uint8Array(mem.buffer, ptr >>> 0, len >>> 0)));
  },
  rwkv_cancelled() { return 0; },
};
const mod = new WebAssembly.Module(readFileSync(wasmPath));
const inst = new WebAssembly.Instance(mod, { wasi_snapshot_preview1: wasi.wasiImport, env });
mem = inst.exports.memory;
wasi.initialize(inst);
const x = inst.exports;

function call(fn, text) {
  const bytes = Buffer.from(text, "utf8");
  const ptr = x.rwkv_alloc(bytes.length);
  new Uint8Array(mem.buffer, ptr, bytes.length).set(bytes);
  const r = fn(ptr, bytes.length);
  x.rwkv_free(ptr, bytes.length);
  return r;
}
function status() {
  return Buffer.from(new Uint8Array(mem.buffer, x.rwkv_out_ptr(), x.rwkv_out_len())).toString();
}

if (call(x.rwkv_start, optsJson) < 0) { process.stderr.write(status()); process.exit(1); }
const lines = readFileSync(linesPath, "utf8").split("\n");
let chunk = [];
for (const line of lines) {
  if (!line) continue;
  chunk.push(line);
  // the add-on hands reviews over in parts; anything else on its own
  if (chunk.length >= 1024 || !line.includes('"op":"review"')) {
    call(x.rwkv_step, chunk.join("\n") + "\n");
    chunk = [];
  }
}
if (chunk.length) call(x.rwkv_step, chunk.join("\n") + "\n");
x.rwkv_finish();
process.stderr.write(status());

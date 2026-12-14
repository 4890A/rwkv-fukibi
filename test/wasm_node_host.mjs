// In place of the add-on's hidden web view, for tests without Qt
// (test_wasm.py): loads the bridge's page from its server and runs the page's
// own script, and the worker's own script, in Node.
//
//   node wasm_node_host.mjs <the page's address> [without-wasm | without-simd]
//
// (the second word: as a web view that lacks WebAssembly, or its SIMD)
//
// What a browser gives those scripts and Node does not is made here: `Worker`
// (a thread), and in the worker `XMLHttpRequest` (synchronous, as the worker
// uses it) with `self`, `location` and `close`, and `WebSocket` as far as the
// worker uses it: opened, and closed when the worker ends.
//
// Lines on the standard input, for what a test wants to happen to the page:
//   terminate <engine id>   ends that engine's worker and tells nobody
// The end of the input ends the process, and its workers with it.

import readline from "node:readline";
import { Worker as Thread } from "node:worker_threads";

// Does the worker's requests, so that the worker can wait for each, and holds
// its sockets (this thread ends with the worker, and they with it).
const FETCHER = `
const { parentPort } = require("node:worker_threads");
let port, flag;
const sockets = [];
parentPort.on("message", async (asked) => {
  if (asked.port) {
    port = asked.port;
    flag = asked.flag;
    return;
  }
  if (asked.socket) {
    if (typeof WebSocket !== "undefined") sockets.push(new WebSocket(asked.socket));
    return;
  }
  let got;
  try {
    const reply = await fetch(asked.url, { method: asked.method, headers: asked.headers, body: asked.body === null ? undefined : asked.body });
    got = { status: reply.status, headers: Object.fromEntries(reply.headers.entries()), body: await reply.arrayBuffer() };
  } catch (err) {
    got = { error: String((err && err.cause) || err) };
  }
  port.postMessage(got);
  Atomics.store(flag, 0, 1);
  Atomics.notify(flag, 0);
});
`;

const WORKER = `
const { workerData, Worker, MessageChannel, receiveMessageOnPort } = require("node:worker_threads");
const fetcher = new Worker(${JSON.stringify(FETCHER)}, { eval: true });
const { port1, port2 } = new MessageChannel();
const flag = new Int32Array(new SharedArrayBuffer(4));
fetcher.postMessage({ port: port2, flag }, [port2]);

class XMLHttpRequest {
  constructor() {
    this.responseType = "";
    this.status = 0;
    this.sent = {};
    this.got = {};
  }
  open(method, url, later) {
    if (later !== false) throw new Error("only synchronous requests here");
    this.method = method;
    this.url = url;
  }
  setRequestHeader(name, value) {
    this.sent[name] = value;
  }
  send(body) {
    // (a view of the engine's memory: its bytes alone, not the memory)
    if (ArrayBuffer.isView(body)) body = body.slice();
    Atomics.store(flag, 0, 0);
    fetcher.postMessage({ method: this.method, url: this.url, headers: this.sent, body: body == null ? null : body });
    Atomics.wait(flag, 0, 0);
    const got = receiveMessageOnPort(port1).message;
    if (got.error) throw new Error("NetworkError: " + got.error);
    this.status = got.status;
    this.got = got.headers;
    if (this.responseType === "arraybuffer") this.response = got.body;
    else this.response = this.responseText = new TextDecoder().decode(got.body);
  }
  getResponseHeader(name) {
    const value = this.got[name.toLowerCase()];
    return value === undefined ? null : value;
  }
}

globalThis.XMLHttpRequest = XMLHttpRequest;
globalThis.WebSocket = class {
  constructor(url) {
    fetcher.postMessage({ socket: url });
    // (as a browser: told that it has opened when the script has a turn for it)
    setTimeout(() => this.onopen && this.onopen(), 0);
  }
};
globalThis.self = globalThis;
globalThis.location = new URL(workerData.url);
globalThis.close = () => process.exit(0);
if (workerData.without === "without-wasm") delete globalThis.WebAssembly;
if (workerData.without === "without-simd") WebAssembly.validate = () => false;
(0, eval)(workerData.source);
`;

class Worker {
  constructor(url) {
    this.onerror = null;
    this.onmessageerror = null;
    this.thread = null;
    this.ended = false;
    const failed = (err) => {
      if (this.onerror) this.onerror({ message: String((err && err.stack) || err) });
    };
    fetch(url)
      .then((reply) => reply.text())
      .then((source) => {
        if (this.ended) return;
        this.thread = new Thread(WORKER, { eval: true, workerData: { url, source, without: process.argv[3] || "" } });
        this.thread.on("error", failed);
      }, failed);
  }
  terminate() {
    this.ended = true;
    if (this.thread) this.thread.terminate();
  }
}

const page = await (await fetch(process.argv[2])).text();
globalThis.self = globalThis;
globalThis.Worker = Worker;
(0, eval)(/<script>([\s\S]*)<\/script>/.exec(page)[1]);

const lines = readline.createInterface({ input: process.stdin });
lines.on("line", (line) => {
  const [what, id] = line.trim().split(" ");
  if (what === "terminate" && globalThis.rwkvWorkers[id]) globalThis.rwkvWorkers[id].terminate();
});
lines.on("close", () => process.exit(0));

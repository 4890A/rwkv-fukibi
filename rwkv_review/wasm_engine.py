"""The RWKV engine as WebAssembly, in a hidden web view.

For systems where no program can be started beside Anki (Kioku on iOS and
Android): the engine's code built for `wasm32-wasip1` (`engine/wasm/` of
this repository) takes the same JSON lines as the program does.

How it is put together:
- One HTTP server for the process, on 127.0.0.1 and a port of the system's
  choosing, behind a random token in the path. It serves a small page, the
  worker's script, the engine and the model weights, and carries the lines.
- The page is loaded in a hidden web view. It starts one Web Worker for each
  engine (`WasmTransport`) and stops it when the engine is closed, which is
  what gives the engine's memory back.
- The worker runs the engine. It asks the server for its next piece of work
  with a request that waits (synchronous, so the engine can ask for nothing
  in between), and posts the engine's replies. Files the engine reads and
  writes (weights, a saved state, the predictions of a replay) are in the
  worker's memory and go to and from Python over the same server.

What can go wrong is found out rather than waited for: a piece of work stays
with the server until the worker has asked for the one after it; a file
comes back under the number it was asked for with; a worker or a page that
hangs up while it waits, a page that loads again and a web process that
ends are told to the engines they carried, which then say they have stopped.
A worker also opens a socket when it starts and never reads it (its life
line): the server sees that end when the worker ends, also in the middle of
a computation, when the worker asks for nothing.

On desktop Qt the web view's requests need the Qt main thread to keep going.
A wait on that thread therefore keeps Qt's events going (without the user's
input): `wait_queue`, `wait_event`, `join_thread` and `PumpLock`.
"""

from __future__ import annotations

import atexit
import base64
from collections import deque
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import queue
import secrets
import select
import socket
import sys
import threading
import time
import traceback
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))


def wasm_path() -> str | None:
    """Path to the bundled WebAssembly engine, if present."""
    override = os.environ.get("RWKV_WASM_PATH")
    if override and os.path.exists(override):
        return override
    path = os.path.join(HERE, "bin", "rwkv-sim-wasm.wasm")
    return path if os.path.exists(path) else None


# ---- waiting on the Qt main thread -------------------------------------------

_pump_depth = 0  # how many waits of the Qt main thread are, one inside the other, delivering events
_pump_thread: int | None = None  # that thread, once it has waited so


def _main_app() -> Any:
    """Qt's application if this is its thread (the Qt main thread), else None.
    Qt is not loaded for the question: a process without it has no such thread."""
    core = sys.modules.get("PyQt6.QtCore")
    if core is None:
        return None
    app = core.QCoreApplication.instance()
    if app is None or core.QThread.currentThread() != app.thread():
        return None
    return app


def on_main() -> bool:
    """Whether this is the Qt main thread."""
    return _main_app() is not None


def _pump(app: Any) -> None:
    """Delivers Qt's waiting events, the user's input left out."""
    global _pump_depth, _pump_thread
    flags = sys.modules["PyQt6.QtCore"].QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents
    _pump_thread = threading.get_ident()
    _pump_depth += 1
    try:
        app.processEvents(flags)
    finally:
        _pump_depth -= 1


def _wait(ready: Callable[[float | None], bool], timeout: float | None = None) -> bool:
    """Waits until `ready` says so, at most `timeout` seconds (None: without
    limit). `ready(seconds)` waits that long for what is waited for (None:
    as long as it takes) and says whether it is there.

    On the Qt main thread the wait keeps Qt's events going while a
    WebAssembly engine is in use: its requests are carried by that thread."""
    if ready(0):
        return True
    app = _main_app()
    if app is None:
        return ready(timeout)
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        left = None if deadline is None else deadline - time.monotonic()
        if left is not None and left <= 0:
            return ready(0)
        if _HOST.active():
            _pump(app)
            piece = 0.001
        else:
            piece = 0.05  # (an engine may be started meanwhile, and need this thread)
        if ready(piece if left is None else min(piece, left)):
            return True


def wait_queue(q: "queue.Queue[Any]", timeout: float | None) -> Any:
    """`q.get(timeout=timeout)`, as `_wait` waits."""
    got: list[Any] = []

    def ready(seconds: float | None) -> bool:
        try:
            got.append(q.get_nowait() if seconds == 0 else q.get(timeout=seconds))
        except queue.Empty:
            return False
        return True

    if not _wait(ready, timeout):
        raise queue.Empty
    return got[0]


def wait_event(event: threading.Event, timeout: float | None = None) -> bool:
    """`event.wait(timeout)`, as `_wait` waits."""
    return _wait(lambda seconds: event.wait(seconds), timeout)


def join_thread(thread: threading.Thread) -> None:
    """`thread.join()`, as `_wait` waits."""

    def ready(seconds: float | None) -> bool:
        thread.join(seconds)
        return not thread.is_alive()

    _wait(ready)


class PumpLock:
    """A lock its holder can take again (`threading.RLock`), taken as `_wait`
    waits: the Qt main thread does not stop a WebAssembly engine that another
    thread, holding the lock, is waiting for.

    That wait delivers Qt's events, and one of them can bring the main thread
    here again while it holds the lock further down its stack, in the middle
    of what the lock is there to keep whole. `reentered` tells; taking the
    lock without waiting then fails as if another thread held it."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        # for each time the Qt main thread holds the lock: how deep in waits it was then
        self._marks: list[int] = []

    def reentered(self) -> bool:
        """Whether this is the Qt main thread, holding the lock and waiting
        for a WebAssembly engine below: what runs now was started by an
        event delivered in that wait."""
        return bool(self._marks) and threading.get_ident() == _pump_thread and _pump_depth > self._marks[-1]

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if not blocking:
            got = not self.reentered() and self._lock.acquire(blocking=False)
        else:
            limit = None if timeout < 0 else timeout
            got = _wait(lambda seconds: self._lock.acquire(timeout=-1 if seconds is None else seconds), limit)
        if got and on_main():
            self._marks.append(_pump_depth)
        return got

    def release(self) -> None:
        if self._marks and on_main():
            self._marks.pop()
        self._lock.release()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *exc: Any) -> None:
        self.release()


# ---- the page and the worker -------------------------------------------------

_HOST_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>rwkv</title></head><body><script>
(function () {
  var BASE = __BASE__;
  // this load of the page: after another load the workers of this one are gone
  var PAGE = Array.from(crypto.getRandomValues(new Uint8Array(8)), function (b) {
    return (b + 256).toString(16).slice(1);
  }).join("");
  var workers = Object.create(null);
  self.rwkvWorkers = workers;
  var lastSeq = 0;

  function sleep(ms) { return new Promise(function (res) { setTimeout(res, ms); }); }

  function postError(id, msg) {
    try {
      fetch(BASE + "/e/" + id + "/error", {
        method: "POST",
        body: String(msg || "worker error")
      }).catch(function () {});
    } catch (e) {}
  }

  function kill(id) {
    var w = workers[id];
    if (w) {
      try { w.terminate(); } catch (e) {}
      delete workers[id];
    }
  }

  function spawn(id) {
    kill(id);
    try {
      var w = new Worker(BASE + "/worker.js?id=" + encodeURIComponent(id));
      w.onerror = function (ev) {
        postError(id, (ev && ev.message) || "worker crashed");
      };
      w.onmessageerror = function () {
        postError(id, "worker message error");
      };
      workers[id] = w;
    } catch (e) {
      postError(id, "the worker could not be started: " + e);
    }
  }

  async function loop() {
    while (true) {
      try {
        var hello = await fetch(BASE + "/host/ready?page=" + PAGE, { method: "POST", body: "ok" });
        if (hello.ok) break;
        if (hello.status === 403 || hello.status === 410) return;
      } catch (e) {}
      await sleep(200);
    }
    while (true) {
      try {
        var r = await fetch(BASE + "/host/cmd?page=" + PAGE + "&ack=" + lastSeq, { cache: "no-store" });
        if (r.status === 410 || r.status === 403) {
          // another load of the page has taken over, or the server is another
          for (var gone in workers) kill(gone);
          return;
        }
        if (!r.ok) { await sleep(100); continue; }
        var cmd = await r.json();
        if (cmd.seq) {
          if (cmd.seq <= lastSeq) continue;  // sent again
          lastSeq = cmd.seq;
        }
        if (cmd.cmd === "spawn") spawn(cmd.id);
        else if (cmd.cmd === "kill") kill(cmd.id);
        else if (cmd.cmd === "shutdown") {
          for (var k in workers) kill(k);
          return;
        }
      } catch (e) {
        await sleep(200);
      }
    }
  }

  loop();
})();
</script></body></html>
"""

_WORKER_JS = """(function () {
  var BASE = __BASE__;
  var EID = new URLSearchParams(self.location.search).get("id");
  var URL_E = BASE + "/e/" + EID;
  var dec = new TextDecoder();

  // The life line: a socket that is opened here and never read. The server
  // sees it end when the worker ends, also in the middle of a computation,
  // when the worker asks for nothing. Once at work this script runs in one
  // loop and gives the socket no turn, and WebKit opens a worker's socket
  // only when the worker has such a turn (Chromium opens it meanwhile): the
  // work therefore begins when the socket has opened (`begin`, at the end).
  // (Where there are no such sockets, or this one does not open, the server
  // finds a worker that is gone in its other ways.)
  var lifeLine = null;
  try {
    lifeLine = new WebSocket(URL_E.replace(/^http/, "ws") + "/life");
  } catch (e) {}

  function xhrReq(method, url, body, responseType, headers) {
    var x = new XMLHttpRequest();
    x.open(method, url, false);
    if (responseType) x.responseType = responseType;
    if (headers) {
      for (var k in headers) x.setRequestHeader(k, headers[k]);
    }
    x.send(body === undefined ? null : body);
    return x;
  }

  // A POST the server must have taken: anything else ends the worker (its
  // engine is then reported as stopped), rather than lose a reply unseen.
  function post(path, body, headers) {
    var x = xhrReq("POST", URL_E + path, body, null, headers);
    if (x.status !== 200) throw new Error("the bridge answered " + x.status + " to " + path.split("?")[0]);
    return x;
  }

  function normPath(p) {
    var out = [];
    var parts = p.split("/");
    for (var i = 0; i < parts.length; i++) {
      var s = parts[i];
      if (s === "" || s === ".") continue;
      if (s === "..") out.pop();
      else out.push(s);
    }
    return "/" + out.join("/");
  }

  function parentOf(p) {
    var idx = p.lastIndexOf("/");
    return idx <= 0 ? "/" : p.slice(0, idx);
  }

  // WASI error numbers
  var EBADF = 8, EEXIST = 20, EINVAL = 28, EISDIR = 31, ENOENT = 44, ENOSYS = 52,
      ENOTDIR = 54, ENOTEMPTY = 55, ENOTSUP = 58, ESPIPE = 70;

  var lastStderr = "";
  // Files in memory. A name leads to a file ({data, len}: `data` may be
  // longer than the file); an open file keeps its file, whatever becomes of
  // the name (renamed, removed, written again under the same name).
  var files = new Map();
  var dirs = new Set(["/"]);
  var fds = new Map();
  var nextFd = 4;
  var mem = null;
  var dv = function () { return new DataView(mem.buffer); };
  var u8 = function () { return new Uint8Array(mem.buffer); };
  var pathAt = function (pp, pl) { return normPath(dec.decode(u8().subarray(pp, pp + pl))); };

  function ensureParentDirs(p) {
    var idx = p.indexOf("/", 1);
    while (idx !== -1) {
      dirs.add(p.slice(0, idx));
      idx = p.indexOf("/", idx + 1);
    }
  }

  // A file is held in pieces of this size, not as one run of bytes: one
  // that grows as the engine writes it (a saved state, of tens or hundreds
  // of megabytes) is then never copied to a larger place, and is handed to
  // the server piece by piece, each let go of when it has arrived.
  var PIECE = 1 << 20;

  // (a file from the server: its pieces are the bytes it arrived in, not copies)
  function fileOf(bytes) {
    var pieces = [];
    for (var at = 0; at < bytes.length; at += PIECE) pieces.push(bytes.subarray(at, Math.min(bytes.length, at + PIECE)));
    return { pieces: pieces, len: bytes.length };
  }

  // `n` bytes of the file from `pos` on, into `to` at `at` (they are there: the caller has looked at `len`)
  function readFile(node, pos, n, to, at) {
    while (n > 0) {
      var piece = node.pieces[Math.floor(pos / PIECE)];
      var off = pos % PIECE;
      var take = Math.min(n, PIECE - off);
      if (piece === undefined) to.fill(0, at, at + take);  // (never written: a gap)
      else to.set(piece.subarray(off, off + take), at);
      pos += take;
      at += take;
      n -= take;
    }
  }

  function writeFile(node, pos, from) {
    var done = 0;
    while (done < from.length) {
      var k = Math.floor(pos / PIECE);
      var off = pos % PIECE;
      var take = Math.min(from.length - done, PIECE - off);
      var piece = node.pieces[k];
      if (piece === undefined || piece.length < PIECE) {
        var whole = new Uint8Array(PIECE);
        if (piece !== undefined) whole.set(piece);
        node.pieces[k] = piece = whole;
      }
      piece.set(from.subarray(done, done + take), off);
      pos += take;
      done += take;
    }
    if (pos > node.len) node.len = pos;
  }

  // the file's `k`th piece as it is sent
  function pieceOf(node, k) {
    var size = Math.min(PIECE, node.len - k * PIECE);
    var piece = node.pieces[k];
    return piece === undefined ? new Uint8Array(size) : piece.subarray(0, size);
  }

  function putFile(p, bytes) {
    ensureParentDirs(p);
    files.set(p, fileOf(bytes));
  }

  // the piece of work in hand, and whether the caller has asked to stop it
  var curSeq = 0;
  var stop = false;
  var lastAsked = 0;

  function emit(ptr, len) {
    var x = post("/reply?seq=" + curSeq, u8().subarray(ptr, ptr + len));
    if (x.responseText === "cancel") stop = true;
    lastAsked = performance.now();
  }

  function cancelled() {
    if (stop) return 1;
    var now = performance.now();
    if (now - lastAsked < 100) return 0;
    lastAsked = now;
    var x = xhrReq("GET", URL_E + "/cancel?seq=" + curSeq);
    if (x.status !== 200) throw new Error("the bridge answered " + x.status + " to /cancel");
    if (x.responseText === "1") stop = true;
    return stop ? 1 : 0;
  }

  var wasi = {
    args_sizes_get: function (c, s) { dv().setUint32(c, 0, true); dv().setUint32(s, 0, true); return 0; },
    args_get: function () { return 0; },
    environ_sizes_get: function (c, s) { dv().setUint32(c, 0, true); dv().setUint32(s, 0, true); return 0; },
    environ_get: function () { return 0; },
    clock_time_get: function (id, prec, out) {
      var ms = id === 1 ? performance.now() : Date.now();
      dv().setBigUint64(out, BigInt(Math.max(0, Math.round(ms * 1000))) * 1000n, true);
      return 0;
    },
    random_get: function (buf, len) {
      var view = u8().subarray(buf, buf + len);
      if (self.crypto && self.crypto.getRandomValues) {
        for (var off = 0; off < len; off += 65536) {
          self.crypto.getRandomValues(view.subarray(off, Math.min(len, off + 65536)));
        }
      } else {
        for (var i = 0; i < len; i++) view[i] = (Math.random() * 256) | 0;
      }
      return 0;
    },
    proc_exit: function (code) { throw new Error("wasm exit " + code); },
    sched_yield: function () { return 0; },
    poll_oneoff: function () { return ENOSYS; },
    fd_prestat_get: function (fd, out) {
      if (fd === 3) {
        dv().setUint8(out, 0);
        dv().setUint32(out + 4, 1, true);
        return 0;
      }
      return EBADF;
    },
    fd_prestat_dir_name: function (fd, p, l) {
      if (fd === 3 && l >= 1) { u8()[p] = 47; return 0; }
      return EBADF;
    },
    path_create_directory: function (dirfd, pp, pl) {
      var p = pathAt(pp, pl);
      if (dirs.has(p) || files.has(p)) return EEXIST;
      if (!dirs.has(parentOf(p))) return ENOENT;
      dirs.add(p);
      return 0;
    },
    path_remove_directory: function (dirfd, pp, pl) {
      var p = pathAt(pp, pl);
      if (files.has(p)) return ENOTDIR;
      if (!dirs.has(p) || p === "/") return ENOENT;
      var inside = p + "/";
      var busy = false;
      files.forEach(function (_node, name) { if (name.startsWith(inside)) busy = true; });
      dirs.forEach(function (name) { if (name.startsWith(inside)) busy = true; });
      if (busy) return ENOTEMPTY;
      dirs.delete(p);
      return 0;
    },
    path_open: function (dirfd, df, pp, pl, oflags, rb, ri, fflags, out) {
      var p = pathAt(pp, pl);
      var create = (oflags & 1) !== 0;
      var directory = (oflags & 2) !== 0;
      var excl = (oflags & 4) !== 0;
      var trunc = (oflags & 8) !== 0;
      var entry;
      if (dirs.has(p)) {
        if (create && excl) return EEXIST;
        if (create || trunc) return EISDIR;
        entry = { dir: p };
      } else {
        var node = files.get(p);
        if (node !== undefined) {
          if (create && excl) return EEXIST;
          if (directory) return ENOTDIR;
          if (trunc) {
            node.pieces = [];
            node.len = 0;
          }
        } else {
          if (!create || directory) return ENOENT;
          if (!dirs.has(parentOf(p))) return ENOENT;
          node = { pieces: [], len: 0 };
          files.set(p, node);
        }
        entry = { node: node, pos: 0, append: (fflags & 1) !== 0 };
      }
      var fd = nextFd++;
      fds.set(fd, entry);
      dv().setUint32(out, fd, true);
      return 0;
    },
    path_filestat_get: function (dirfd, flags, pp, pl, out) {
      var p = pathAt(pp, pl);
      var node = files.get(p);
      if (node !== undefined) {
        u8().fill(0, out, out + 64);
        dv().setUint8(out + 16, 4);
        dv().setBigUint64(out + 32, BigInt(node.len), true);
        return 0;
      }
      if (dirs.has(p)) {
        u8().fill(0, out, out + 64);
        dv().setUint8(out + 16, 3);
        return 0;
      }
      return ENOENT;
    },
    path_rename: function (d1, p1, l1, d2, p2, l2) {
      var a = pathAt(p1, l1);
      var b = pathAt(p2, l2);
      var node = files.get(a);
      if (node === undefined) return dirs.has(a) ? ENOTSUP : ENOENT;
      if (dirs.has(b)) return EISDIR;
      if (!dirs.has(parentOf(b))) return ENOENT;
      files.set(b, node);
      if (a !== b) files.delete(a);
      return 0;
    },
    path_unlink_file: function (dirfd, pp, pl) {
      var p = pathAt(pp, pl);
      if (!files.has(p)) return dirs.has(p) ? EISDIR : ENOENT;
      files.delete(p);
      return 0;
    },
    fd_filestat_get: function (fd, out) {
      var e = fds.get(fd);
      if (!e && (fd < 0 || fd > 3)) return EBADF;
      u8().fill(0, out, out + 64);
      if (!e) {
        dv().setUint8(out + 16, fd === 3 ? 3 : 2);
      } else if (e.node) {
        dv().setUint8(out + 16, 4);
        dv().setBigUint64(out + 32, BigInt(e.node.len), true);
      } else {
        dv().setUint8(out + 16, 3);
      }
      return 0;
    },
    fd_fdstat_get: function (fd, out) {
      var e = fds.get(fd);
      if (!e && (fd < 0 || fd > 3)) return EBADF;
      u8().fill(0, out, out + 24);
      dv().setUint8(out, e ? (e.node ? 4 : 3) : (fd === 3 ? 3 : 2));
      if (e && e.append) dv().setUint16(out + 2, 1, true);
      dv().setBigUint64(out + 8, 0xffffffffffffffffn, true);
      dv().setBigUint64(out + 16, 0xffffffffffffffffn, true);
      return 0;
    },
    fd_fdstat_set_flags: function (fd, flags) {
      var e = fds.get(fd);
      if (!e || !e.node) return EBADF;
      e.append = (flags & 1) !== 0;
      return 0;
    },
    fd_read: function (fd, iovs, iovs_len, nread) {
      var e = fds.get(fd);
      if (!e) return EBADF;
      if (!e.node) return EISDIR;
      var node = e.node;
      var total = 0;
      for (var i = 0; i < iovs_len; i++) {
        var ptr = dv().getUint32(iovs + i * 8, true);
        var len = dv().getUint32(iovs + i * 8 + 4, true);
        var n = Math.min(len, node.len - e.pos);
        if (n > 0) {
          readFile(node, e.pos, n, u8(), ptr);
          e.pos += n;
          total += n;
        }
      }
      dv().setUint32(nread, total, true);
      return 0;
    },
    fd_write: function (fd, iovs, iovs_len, nwritten) {
      var total = 0;
      for (var i = 0; i < iovs_len; i++) {
        var ptr = dv().getUint32(iovs + i * 8, true);
        var len = dv().getUint32(iovs + i * 8 + 4, true);
        if (fd === 1 || fd === 2) {
          // (the last of what the engine said of itself: why it ended, if it does)
          if (fd === 2) {
            lastStderr = (lastStderr + dec.decode(u8().subarray(ptr, ptr + len))).slice(-4096);
          }
          total += len;
          continue;
        }
        var e = fds.get(fd);
        if (!e) return EBADF;
        if (!e.node) return EISDIR;
        var node = e.node;
        if (e.append) e.pos = node.len;
        writeFile(node, e.pos, u8().subarray(ptr, ptr + len));
        e.pos += len;
        total += len;
      }
      dv().setUint32(nwritten, total, true);
      return 0;
    },
    fd_seek: function (fd, off, whence, newoff) {
      var e = fds.get(fd);
      if (!e) return fd >= 0 && fd <= 2 ? ESPIPE : EBADF;
      if (!e.node) return EISDIR;
      var base;
      if (whence === 0) base = 0;
      else if (whence === 1) base = e.pos;
      else if (whence === 2) base = e.node.len;
      else return EINVAL;
      var pos = base + Number(off);
      if (pos < 0) return EINVAL;
      e.pos = pos;
      dv().setBigUint64(newoff, BigInt(pos), true);
      return 0;
    },
    fd_close: function (fd) {
      if (!fds.delete(fd)) return fd >= 0 && fd <= 3 ? 0 : EBADF;
      return 0;
    },
    fd_sync: function (fd) { return fds.has(fd) ? 0 : EBADF; }
  };

  // The engine's addresses and lengths are unsigned; they arrive here as
  // signed numbers, negative above 2 GiB.
  Object.keys(wasi).forEach(function (name) {
    var call = wasi[name];
    wasi[name] = function () {
      for (var i = 0; i < arguments.length; i++) {
        if (typeof arguments[i] === "number") arguments[i] = arguments[i] >>> 0;
      }
      return call.apply(null, arguments);
    };
  });

  var env = {
    rwkv_emit: function (ptr, len) { emit(ptr >>> 0, len >>> 0); },
    rwkv_cancelled: function () { return cancelled(); }
  };

  // Loads the engine and starts it. What was fetched for that (the engine's
  // code, the weights) is let go of when this returns.
  function boot() {
    var initReq = xhrReq("GET", URL_E + "/init");
    if (initReq.status !== 200) throw new Error("init failed: " + initReq.status);
    var init = JSON.parse(initReq.responseText);

    // What the engine needs of this web view, said in so many words where
    // it is missing rather than as whatever fails first.
    if (typeof WebAssembly !== "object" || typeof WebAssembly.Module !== "function") {
      throw new Error("this system's web view has no WebAssembly, which the engine runs as (on an iPhone or iPad, Lockdown Mode turns it off)");
    }
    // (a module of one function that uses a 128-bit vector)
    var simd = new Uint8Array([0, 97, 115, 109, 1, 0, 0, 0, 1, 5, 1, 96, 0, 1, 123, 3, 2, 1, 0, 10, 10, 1, 8, 0, 65, 0, 253, 15, 253, 98, 11]);
    if (!WebAssembly.validate(simd)) {
      throw new Error("this system's web view is too old for the engine: it has no WebAssembly SIMD (Android System WebView 91, iOS 16.4 or later have)");
    }

    var wasmReq = xhrReq("GET", URL_E + "/wasm", null, "arraybuffer");
    if (wasmReq.status !== 200) throw new Error("wasm fetch failed: " + wasmReq.status);
    var mod = new WebAssembly.Module(wasmReq.response);
    wasmReq = null;

    var initFiles = init.files || [];
    for (var i = 0; i < initFiles.length; i++) {
      var item = initFiles[i];
      var fr = xhrReq("GET", URL_E + "/init-file?key=" + encodeURIComponent(item.key), null, "arraybuffer");
      if (fr.status !== 200) throw new Error("weight fetch failed: " + item.key);
      putFile(normPath(item.vfs), new Uint8Array(fr.response));
      fr = null;
    }

    // A system call the engine names but these files do not have (it calls
    // none today) says so when it is called, rather than keep the engine
    // from starting.
    var asksToStop = false;
    WebAssembly.Module.imports(mod).forEach(function (wanted) {
      if (wanted.module === "wasi_snapshot_preview1" && wanted.kind === "function" && !(wanted.name in wasi)) {
        wasi[wanted.name] = function () { return ENOSYS; };
      }
      if (wanted.module === "env" && wanted.name === "rwkv_cancelled") asksToStop = true;
    });
    // (an engine built before this script's way of carrying its lines would
    // start and then never be heard from)
    if (!asksToStop) throw new Error("this rwkv-sim-wasm.wasm is not the one this add-on was made with: build it again (engine/build.sh wasm32-wasip1)");
    var inst = new WebAssembly.Instance(mod, { wasi_snapshot_preview1: wasi, env: env });
    mem = inst.exports.memory;
    var ex = inst.exports;
    var opts = new TextEncoder().encode(JSON.stringify(init.opts));
    var ptr = ex.rwkv_alloc(opts.length) >>> 0;
    u8().set(opts, ptr);
    var rc = ex.rwkv_start(ptr, opts.length);
    ex.rwkv_free(ptr, opts.length);
    var said = lastOut(ex);
    // the engine has read the weights: they are not kept here as well
    for (var j = 0; j < initFiles.length; j++) {
      files.delete(normPath(initFiles[j].vfs));
    }
    post("/ready", rc < 0 ? said : JSON.stringify({ ok: true }));
    return rc < 0 ? null : ex;
  }

  function lastOut(ex) {
    var at = ex.rwkv_out_ptr() >>> 0;
    return dec.decode(u8().subarray(at, at + (ex.rwkv_out_len() >>> 0)));
  }

  function run() {
    var ex = boot();
    if (ex === null) return;
    var lastSeq = 0;
    while (true) {
      // (the number of the last piece taken: the server keeps a piece until then)
      var next = xhrReq("GET", URL_E + "/next?ack=" + lastSeq, null, "arraybuffer");
      if (next.status !== 200) break;
      var op = next.getResponseHeader("X-RWKV-Op") || "";
      var seq = parseInt(next.getResponseHeader("X-RWKV-Seq") || "0", 10);
      var path = normPath(next.getResponseHeader("X-RWKV-Path") || "");
      var body = next.response;
      next = null;
      if (op === "ping") continue;
      if (op === "close") break;
      if (seq <= lastSeq) continue;  // sent again
      lastSeq = curSeq = seq;
      stop = false;
      lastAsked = performance.now();
      if (op === "lines") {
        var bytes = new Uint8Array(body);
        body = null;
        var ptr = ex.rwkv_alloc(bytes.length) >>> 0;
        if (ptr === 0) throw new Error("the engine has no memory for " + bytes.length + " bytes of input");
        u8().set(bytes, ptr);
        var rc = ex.rwkv_step(ptr, bytes.length);
        ex.rwkv_free(ptr, bytes.length);
        if (rc < 0) post("/reply?seq=" + seq, lastOut(ex));
      } else if (op === "finish") {
        var finRc = ex.rwkv_finish();
        post("/ack?seq=" + seq, finRc < 0 ? lastOut(ex) : "ok");
      } else if (op === "put_file") {
        putFile(path, new Uint8Array(body));
        body = null;
        post("/ack?seq=" + seq, "ok");
      } else if (op === "get_file") {
        var node = files.get(path);
        if (node === undefined) {
          post("/file?seq=" + seq, new Uint8Array(0), { "X-RWKV-Missing": "1" });
        } else {
          // piece by piece, each let go of when it has arrived: the file
          // is at no time held twice, here or on its way
          var last = Math.max(1, Math.ceil(node.len / PIECE)) - 1;
          for (var k = 0; k < last; k++) {
            post("/file?seq=" + seq + "&more=1", pieceOf(node, k));
            node.pieces[k] = undefined;
          }
          post("/file?seq=" + seq, node.len ? pieceOf(node, last) : new Uint8Array(0));
          files.delete(path);  // (it has arrived)
        }
      } else if (op === "del_file") {
        files.delete(path);
        post("/ack?seq=" + seq, "ok");
      }
    }
  }

  function work() {
  try {
    run();
  } catch (err) {
    try {
      // (WebKit's stack is the frames alone, without what went wrong)
      var msg = String(err) + (err && err.stack ? "\\n" + err.stack : "");
      if (lastStderr) msg = lastStderr.trim() + "\\n" + msg;
      // The engine asked for memory and there was none: the most a
      // WebAssembly engine can hold is 4 GiB, and a system may give less.
      if (/memory allocation of \\d+ bytes failed/.test(lastStderr) || /out of memory/i.test(String(err))) {
        var held = mem ? Math.round(mem.buffer.byteLength / 1048576) : 0;
        msg = "out of memory: the WebAssembly engine holds " + held + " MiB and got no more (it can hold 4096 MiB at most). " +
          "This collection needs more with this model and state precision: a smaller model, or a more compact precision, needs less.\\n" + msg;
      }
      xhrReq("POST", URL_E + "/error", msg);
    } catch (e) {}
  }
  self.close();
  }

  // When the life line has opened, or has failed, or after a second of
  // neither (a socket that is not answered is no reason for no engine).
  var began = false;
  function begin() {
    if (began) return;
    began = true;
    work();
  }
  if (lifeLine) {
    lifeLine.onopen = begin;
    lifeLine.onerror = begin;
    lifeLine.onclose = begin;
    setTimeout(begin, 1000);
  } else {
    begin();
  }
})();
"""


# ---- the server -------------------------------------------------------------

# How long a request for the next piece of work is kept waiting, before it is
# answered with nothing and made again. Short: no web view is known to cut off
# a worker's waiting request, but one report has a phone's doing so after 10 s.
_POLL = 5.0
_WORKER_GONE_AFTER = 3.0  # a worker that hung up while it waited, and has not asked again
_PAGE_GONE_AFTER = 8.0  # the same of the page
_LIFE_PING = 20.0  # how often a worker's life line is written to, so that nothing takes it for unused
_WS_KEY = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"  # (RFC 6455: what a WebSocket's key is answered with)
# The page asks for its next command as soon as it has one. One that has not
# asked for this long, without having hung up, is gone as well (ended between
# two requests). Long: on desktop its requests wait for the Qt main thread,
# which Anki may keep for a while.
_PAGE_SILENT_AFTER = 60.0
_RETRY_AFTER = 10.0  # after a web view that did not come up: this long until the next try
_LISTEN_CHECK = 3.0  # how often the server's own socket is tried (`_WasmHost._listens`)
_MAX_BODY = 1 << 31


def _hung_up(conn: Any) -> bool:
    """Whether the other end of a request that is kept waiting has closed it."""
    try:
        readable, _, _ = select.select([conn], [], [], 0)
        return bool(readable) and conn.recv(1, socket.MSG_PEEK) == b""
    except (OSError, ValueError):
        return True


def _signal(owner: Any, name: str) -> Any:
    """The Qt signal `name` of `owner`, or None where it has none.

    Not `hasattr`: the web view of a phone's Anki (Kioku's, over the
    system's web view) stands in for Qt's and answers for any name it does
    not know with something that does nothing. Only a signal can be
    connected to."""
    try:
        found = getattr(owner, name, None)
    except Exception:
        return None
    return found if callable(getattr(found, "connect", None)) else None


class _StartTimeout(RuntimeError):
    """The web view did not come up in time."""


class _WasmBridgeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64  # (several engines' requests and the checks of `_listens` at once)

    def handle_error(self, request: Any, client_address: Any) -> None:
        # (not to stderr: Anki shows what is written there as an error of the add-on)
        error = sys.exc_info()[1]
        if not isinstance(error, (ConnectionError, TimeoutError)):
            _HOST.note_error(traceback.format_exc())


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    timeout = 60  # for a request to arrive whole and a reply to be taken

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _reply(self, status: int, body: bytes = b"", content_type: str = "text/plain", extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _route(self) -> tuple[str, dict[str, list[str]]] | None:
        """The path behind the token and the query; None, answered with 403,
        for a request without the token."""
        parsed = urlparse(self.path)
        parts = parsed.path.split("/", 3)
        if len(parts) < 4 or parts[1] != "t" or not _HOST.token or not hmac.compare_digest(parts[2].encode("utf8", "replace"), _HOST.token.encode("ascii")):
            self._reply(403, b"forbidden")
            return None
        return "/" + parts[3], parse_qs(parsed.query)

    @staticmethod
    def _number(qs: dict[str, list[str]], name: str) -> int:
        try:
            return int((qs.get(name) or ["0"])[0])
        except ValueError:
            return 0

    def _transport(self, route: str) -> tuple[Any, str] | None:
        """The engine a path `/e/<id>/<what>` names, and `what`; None,
        answered, where the path is another or the engine is gone."""
        parts = route.strip("/").split("/")
        if len(parts) != 3 or parts[0] != "e":
            self._reply(404, b"not found")
            return None
        transport = _HOST.transport(parts[1])
        if transport is None:
            self._reply(410)
            return None
        transport.seen()
        return transport, parts[2]

    def do_GET(self) -> None:
        routed = self._route()
        if routed is None:
            return
        route, qs = routed
        base_js = json.dumps(f"http://127.0.0.1:{_HOST.port}/t/{_HOST.token}")
        if route == "/host.html":
            self._reply(200, _HOST_HTML.replace("__BASE__", base_js).encode("utf8"), "text/html; charset=utf-8")
            return
        if route == "/worker.js":
            self._reply(200, _WORKER_JS.replace("__BASE__", base_js).encode("utf8"), "application/javascript; charset=utf-8")
            return
        if route == "/host/cmd":
            page = (qs.get("page") or [""])[0]
            cmd = _HOST.next_command(page, self._number(qs, "ack"), self.connection)
            if cmd is None:
                self._reply(410)
            else:
                self._reply(200, json.dumps(cmd).encode("utf8"), "application/json")
            return
        found = self._transport(route)
        if found is None:
            return
        transport, what = found
        if what == "init":
            self._reply(200, json.dumps(transport.init_payload).encode("utf8"), "application/json")
        elif what in ("wasm", "init-file"):
            path = transport.wasm_file if what == "wasm" else transport.init_files.get((qs.get("key") or [""])[0])
            try:
                if not path:
                    raise FileNotFoundError
                with open(path, "rb") as file:
                    data = file.read()
            except OSError:
                self._reply(404, b"missing")
                return
            self._reply(200, data, "application/wasm" if what == "wasm" else "application/octet-stream")
        elif what == "next":
            seq, op, payload, path = transport.next_work(self._number(qs, "ack"), self.connection)
            extra = {"X-RWKV-Op": op, "X-RWKV-Seq": str(seq)}
            if path:
                extra["X-RWKV-Path"] = path
            self._reply(200, payload, "application/octet-stream", extra)
        elif what == "cancel":
            self._reply(200, b"1" if transport.cancelled(self._number(qs, "seq")) else b"0")
        elif what == "life":
            self._life_line(transport)
        else:
            self._reply(404, b"not found")

    def _life_line(self, transport: Any) -> None:
        """A worker's life line: a WebSocket it opens when it starts and
        never reads. It is kept open, and written to now and then, for as
        long as the engine is; when the other end closes it the worker has
        ended (`WasmTransport.life_ended`)."""
        key = self.headers.get("Sec-WebSocket-Key")
        if not key or "websocket" not in (self.headers.get("Upgrade") or "").lower():
            self._reply(400, b"not a WebSocket")
            return
        accept = base64.b64encode(hashlib.sha1((key + _WS_KEY).encode("ascii", "replace")).digest()).decode("ascii")
        self.close_connection = True
        self.wfile.write(f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode("ascii"))
        self.wfile.flush()
        conn = self.connection
        transport.life_opened()
        held = b""
        written = time.monotonic()
        while transport.alive():
            try:
                readable, _, _ = select.select([conn], [], [], 0.25)
                data = conn.recv(4096) if readable else None
                if data is None and time.monotonic() - written > _LIFE_PING:
                    conn.sendall(b"\x89\x00")  # a ping, which the system at the other end answers by itself
                    written = time.monotonic()
            except (OSError, ValueError):
                data = b""
            if data is None:
                continue
            held += data
            closed = not data or len(held) > 65536
            # what arrives: answers to the pings, and at the end a closing frame
            while not closed and len(held) >= 2:
                length = held[1] & 0x7F
                head = 2 + (2 if length == 126 else 8 if length == 127 else 0)
                if len(held) < head:
                    break
                if length >= 126:
                    length = int.from_bytes(held[2:head], "big")
                whole = head + (4 if held[1] & 0x80 else 0) + length
                if len(held) < whole:
                    break
                closed = held[0] & 0x0F == 8
                held = held[whole:]
            if closed:
                transport.life_ended()
                return

    def do_POST(self) -> None:
        routed = self._route()
        if routed is None:
            return
        route, qs = routed
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if length < 0 or length > _MAX_BODY:
            self._reply(413, b"too large")
            return
        body = self.rfile.read(length) if length else b""
        if route == "/host/ready":
            _HOST.page_ready((qs.get("page") or [""])[0])
            self._reply(200, b"ok")
            return
        found = self._transport(route)
        if found is None:
            return
        transport, what = found
        seq = self._number(qs, "seq")
        answer = b"ok"
        try:
            if what == "ready":
                transport.on_ready(body)
            elif what == "reply":
                if transport.on_reply(seq, body):
                    answer = b"cancel"
            elif what == "ack":
                transport.on_file_reply(seq, body)
            elif what == "file":
                if (qs.get("more") or [""])[0] == "1":
                    transport.on_file_piece(seq, body)  # (more of the file follows)
                else:
                    transport.on_file_reply(seq, None if self.headers.get("X-RWKV-Missing") == "1" else transport.whole_file(seq, body))
            elif what == "error":
                transport.on_error(body.decode("utf8", "replace"))
            else:
                self._reply(404, b"not found")
                return
        except Exception:
            # (of the engine's caller, not of the worker: it goes on)
            transport.log("error while taking a reply:\n" + traceback.format_exc())
        self._reply(200, answer)


class _WasmHost:
    """The server and the hidden web view, one of each for the process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()  # for the fields below; not held while anything is waited for
        self._server: _WasmBridgeServer | None = None
        self.port = 0
        self.token = ""
        self._view: Any = None
        self._ready = threading.Event()  # the page has said it is there
        self._page: str | None = None  # the load of the page that asks for commands now
        self._starting: threading.Event | None = None  # a start is under way: set when it has ended
        self._failed: tuple[float, str] | None = None  # when the web view last did not come up, and how
        self._transports: dict[str, WasmTransport] = {}
        self._cmds: deque[dict[str, Any]] = deque()  # for the page, each until it has asked for the next
        self._cmd_seq = 0
        self._cmd_cond = threading.Condition()
        self._page_polls = 0
        self._page_lost_at: float | None = None  # when the page hung up on its request for a command
        self._page_idle_at: float | None = None  # since when it has no such request
        self._hooked = False
        self.errors: deque[str] = deque(maxlen=20)  # what went wrong in the server's threads

    def active(self) -> bool:
        """Whether the server runs: engines may be waiting for the Qt main thread."""
        return self._server is not None

    def note_error(self, text: str) -> None:
        self.errors.append(text)

    def transport(self, eid: str) -> "WasmTransport | None":
        return self._transports.get(eid)

    # -- starting and stopping

    def ensure_started(self) -> None:
        """Returns when the server runs and the page is there. RuntimeError
        when the web view cannot be had; a later call tries again (after a
        web view that did not come up in time, not before some seconds)."""
        while True:
            with self._lock:
                server = self._server
                running = server is not None and self._ready.is_set()
            if running and not self._listens(server):
                self._page_gone(server, "the server's socket was taken away (the app was in the background)", wait=False)
            with self._lock:
                if self._server is not None and self._ready.is_set():
                    return
                if self._failed is not None and time.monotonic() - self._failed[0] < _RETRY_AFTER:
                    raise RuntimeError(self._failed[1])
                starting = self._starting
                mine = starting is None
                if mine:
                    starting = self._starting = threading.Event()
            assert starting is not None
            if not mine:
                wait_event(starting, 60.0)  # another thread's start: what came of it is seen above
                continue
            try:
                self._start()
                return
            except BaseException as err:
                self._stop("the WebAssembly web view could not be started")
                if isinstance(err, _StartTimeout):
                    with self._lock:
                        self._failed = (time.monotonic(), str(err))
                raise
            finally:
                with self._lock:
                    self._starting = None
                starting.set()

    def _start(self) -> None:
        if self._server is None:
            self.token = secrets.token_hex(16)
            server = _WasmBridgeServer(("127.0.0.1", 0), _Handler)
            self.port = int(server.server_address[1])
            self._ready.clear()
            self._page = None
            self._page_lost_at = self._page_idle_at = None
            self._server = server
            threading.Thread(target=server.serve_forever, name="rwkv-wasm-bridge", daemon=True).start()
            threading.Thread(target=self._watch, args=(server,), name="rwkv-wasm-watch", daemon=True).start()
            if not self._hooked:
                self._hooked = True
                atexit.register(self.shutdown)
            self._launch_webview()
        if not wait_event(self._ready, 20.0):
            raise _StartTimeout("WebAssembly host WebView did not initialize in time")

    def _launch_webview(self) -> None:
        url = f"http://127.0.0.1:{self.port}/t/{self.token}/host.html"
        try:
            qt: Any
            try:
                from aqt import qt  # as Anki has imported Qt, the web engine with it
            except Exception:
                from types import SimpleNamespace

                from PyQt6.QtCore import QCoreApplication, Qt, QTimer, QUrl
                from PyQt6.QtWebEngineWidgets import QWebEngineView
                from PyQt6.QtWidgets import QWidget

                qt = SimpleNamespace(QCoreApplication=QCoreApplication, Qt=Qt, QTimer=QTimer, QUrl=QUrl, QWebEngineView=QWebEngineView, QWidget=QWidget)
            app: Any = qt.QCoreApplication.instance()
        except Exception as err:
            raise RuntimeError(f"QtWebEngine is unavailable for WebAssembly engine: {err}") from err
        if app is None:
            raise RuntimeError("no QApplication is running for WebAssembly engine")
        server = self._server
        created = threading.Event()
        outcome: dict[str, BaseException] = {}
        given_up: list[bool] = []

        def without_focus(view: Any) -> None:
            view.setFocusPolicy(qt.Qt.FocusPolicy.NoFocus)
            proxy = view.focusProxy()
            if proxy is not None:  # (the widget the page is drawn in: Tab would reach it)
                proxy.setFocusPolicy(qt.Qt.FocusPolicy.NoFocus)

        def create_on_main() -> None:
            try:
                if given_up or self._server is not server:
                    return  # the start that asked for this has ended
                mw = _anki_window()
                parent = mw if isinstance(mw, qt.QWidget) else None
                view = qt.QWebEngineView(parent)
                size = 0 if sys.platform == "ios" else 1
                view.setFixedSize(size, size)
                view.setAttribute(qt.Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
                without_focus(view)
                if parent is None:
                    view.setAttribute(qt.Qt.WidgetAttribute.WA_DontShowOnScreen, True)
                if sys.platform not in ("ios", "android"):
                    # (out of sight. Not on a phone, where the system's own
                    # web view is laid over the widget: there it stays where
                    # hidden pages are known to run, at the window's corner.)
                    view.move(-10, -10)
                view.show()
                if parent is not None:
                    view.lower()
                loaded = _signal(view, "loadFinished")
                if loaded is not None:
                    loaded.connect(lambda _ok: without_focus(view))
                # The web process ended: Qt's view says so. (Where the view
                # loads the page again by itself instead, as on a phone, the
                # new load says it is there: `page_ready`.)
                ended = _signal(view, "renderProcessTerminated")
                if ended is not None:
                    # (not from inside the signal: Qt is in the middle of the page's end)
                    ended.connect(lambda *_: qt.QTimer.singleShot(0, lambda: self._page_gone(server, "the web view's process ended")))
                view.setUrl(qt.QUrl(url))
                self._view = view
                quitting = _signal(app, "aboutToQuit")
                if quitting is not None and not getattr(self, "_quit_hooked", False):
                    self._quit_hooked = True
                    quitting.connect(self.shutdown)
            except BaseException as exc:
                outcome["error"] = exc
            finally:
                created.set()

        _run_on_main(create_on_main)
        if not created.wait(timeout=15.0):
            given_up.append(True)
            raise _StartTimeout("the Qt main thread did not make the WebAssembly web view in time")
        if "error" in outcome:
            raise outcome["error"]

    def _stop(self, reason: str, wait: bool = True) -> None:
        """Ends the server and the view, and the engines with them. A later
        `ensure_started` makes new ones. `wait`: until the server's thread
        has ended (not for a server whose socket the system took away, whose
        thread may take its time)."""
        with self._lock:
            server, self._server = self._server, None
            view, self._view = self._view, None
            self._ready.clear()
            self._page = None
            self._page_lost_at = self._page_idle_at = None
        for transport in list(self._transports.values()):
            transport.on_error(reason)
        self._transports.clear()
        with self._cmd_cond:
            self._cmds.clear()
            self._cmd_cond.notify_all()
        if server is not None:

            def close_server() -> None:
                try:
                    server.shutdown()
                    server.server_close()
                except Exception:
                    pass

            if wait:
                close_server()
            else:
                try:
                    threading.Thread(target=close_server, name="rwkv-wasm-bridge-close", daemon=True).start()
                except RuntimeError:  # (Python is ending: it starts no threads)
                    close_server()
        if view is not None:

            def close_view() -> None:
                try:
                    view.close()
                    view.deleteLater()
                except Exception:
                    pass

            try:
                _run_on_main(close_view)
            except Exception:
                pass

    def shutdown(self) -> None:
        self._stop("Anki is closing")

    # -- the page

    def page_ready(self, page: str) -> None:
        with self._lock:
            before, self._page = self._page, page
            self._page_lost_at = None
            self._page_idle_at = time.monotonic()
        if before is not None and before != page:
            # The page was loaded again (the system ended the web view's
            # process and the web view started another): the workers went
            # with the old load.
            for transport in list(self._transports.values()):
                transport.on_error("the web view was loaded again")
            with self._cmd_cond:
                self._cmds.clear()
        self._ready.set()

    def _command(self, cmd: dict[str, Any]) -> None:
        with self._cmd_cond:
            self._cmd_seq += 1
            self._cmds.append({**cmd, "seq": self._cmd_seq})
            self._cmd_cond.notify_all()

    def next_command(self, page: str, ack: int, conn: Any) -> dict[str, Any] | None:
        """The next command for the page, waited for. A command is kept
        until the page asks for the one after it (`ack`: the last it has),
        so that one sent into a connection that was gone is sent again.
        None for a load of the page that is not the one in charge."""
        deadline = time.monotonic() + _POLL
        with self._cmd_cond:
            if page != self._page:
                return None
            while self._cmds and self._cmds[0]["seq"] <= ack:
                self._cmds.popleft()
            self._page_polls += 1
            self._page_lost_at = self._page_idle_at = None
            try:
                while True:
                    if page != self._page:
                        return None
                    if self._cmds:
                        return self._cmds[0]
                    if time.monotonic() >= deadline:
                        return {"cmd": "ping"}
                    self._cmd_cond.wait(0.25)
                    if _hung_up(conn):
                        if self._page_polls == 1 and page == self._page:
                            self._page_lost_at = time.monotonic()
                        return {"cmd": "ping"}  # (to nobody)
            finally:
                self._page_polls -= 1
                if self._page_polls == 0 and page == self._page:
                    self._page_idle_at = time.monotonic()

    def _page_gone(self, server: Any, reason: str, wait: bool = True) -> None:
        if self._server is server and server is not None:
            self._stop(reason, wait)

    @staticmethod
    def _listens(server: Any) -> bool:
        """Whether the server's socket still takes connections. A phone's
        system takes the listening sockets of an app that was in the
        background: the server's thread goes on and every connection is
        refused. (Refused, not slow: a busy machine is no reason.)"""
        try:
            socket.create_connection(("127.0.0.1", int(server.server_address[1])), timeout=2).close()
        except ConnectionRefusedError:
            return False
        except OSError:
            pass
        return True

    def _watch(self, server: Any) -> None:
        """Finds workers and pages that hung up and did not come back, and a
        server nothing can reach any more."""
        checked = time.monotonic()
        while self._server is server:
            time.sleep(0.5)
            now = time.monotonic()
            if now - checked >= _LISTEN_CHECK:
                checked = now
                if not self._listens(server):
                    # (its page and workers cannot reach it: new ones are made by the next engine)
                    self._page_gone(server, "the server's socket was taken away (the app was in the background)", wait=False)
                    return
            for transport in list(self._transports.values()):
                transport.check(now)
            lost, idle = self._page_lost_at, self._page_idle_at
            if self._page_polls == 0 and ((lost is not None and now - lost > _PAGE_GONE_AFTER) or (idle is not None and now - idle > _PAGE_SILENT_AFTER)):
                self._page_gone(server, "the web view stopped")

    # -- the engines

    def register(self, transport: "WasmTransport") -> None:
        self._transports[transport.eid] = transport
        self._command({"cmd": "spawn", "id": transport.eid})

    def unregister(self, eid: str) -> None:
        if self._transports.pop(eid, None) is not None:
            self._command({"cmd": "kill", "id": eid})


def _anki_window() -> Any:
    try:
        import aqt

        return getattr(aqt, "mw", None)
    except Exception:
        return None


_dispatcher_lock = threading.Lock()
_dispatcher: Any = None
_call_event: Any = None


def _run_on_main(call: Callable[[], None]) -> None:
    """Runs `call` on the Qt main thread: now if this is it, else when that
    thread next delivers events."""
    if on_main():
        call()
        return
    mw = _anki_window()
    if mw is not None and getattr(mw, "taskman", None) is not None:
        mw.taskman.run_on_main(call)
        return
    from PyQt6.QtCore import QCoreApplication, QEvent, QObject

    global _dispatcher, _call_event
    app: Any = QCoreApplication.instance()
    if app is None:
        raise RuntimeError("no QApplication is running for WebAssembly engine")
    with _dispatcher_lock:
        if _call_event is None:
            _call_event = QEvent.Type(QEvent.registerEventType())
        event_type = _call_event
        if _dispatcher is None:

            class _Dispatcher(QObject):
                def event(self, ev: QEvent | None) -> bool:
                    run = getattr(ev, "call", None)
                    if run is not None:
                        run()
                        return True
                    return super().event(ev)

            dispatcher = _Dispatcher()
            dispatcher.moveToThread(app.thread())
            _dispatcher = dispatcher
        target = _dispatcher

    class _Call(QEvent):
        def __init__(self) -> None:
            super().__init__(event_type)
            self.call = call

    QCoreApplication.postEvent(target, _Call())


_HOST = _WasmHost()


def host_active() -> bool:
    """Whether a WebAssembly engine's server runs in this process."""
    return _HOST.active()


_EOF = object()  # in place of a file operation's answer: the engine has stopped


class WasmTransport:
    """One engine in a worker: lines to it, lines from it, and its files."""

    def __init__(
        self,
        wasm_file: str,
        opts: dict[str, str],
        init_files: dict[str, tuple[str, str]],
        on_line: Callable[[bytes], None],
        on_eof: Callable[[], None],
        log_path: str | None = None,
    ) -> None:
        """
        `opts`: the options the program takes on its command line.
        `init_files`: key -> (the file's name for the engine, its path on disk).
        `on_line` is given each line of the engine, `on_eof` told when it
        has stopped, both on threads of the server.
        """
        self.eid = secrets.token_hex(8)
        self.wasm_file = wasm_file
        self._on_line = on_line
        self._on_eof = on_eof
        self._log_path = log_path
        self._trace: deque[str] = deque(maxlen=40)
        self.init_files = {k: disk for k, (_vfs, disk) in init_files.items()}
        self.init_payload = {
            "opts": opts,
            "files": [{"key": k, "vfs": vfs} for k, (vfs, _disk) in init_files.items()],
        }
        # Work for the worker, each piece (number, kind, bytes, file name)
        # kept until the worker asks for the one after it.
        self._work: deque[tuple[int, str, bytes, str]] = deque()
        self._cond = threading.Condition()
        self._seq = 0
        self._cancel_upto = 0  # pieces up to this number are to be stopped
        self._file_ops: dict[int, queue.Queue[Any]] = {}  # the file operations under way, by number
        self._file_pieces: dict[int, list[bytes]] = {}  # of a file that arrives in pieces: those it has so far
        self._ready = threading.Event()
        self._ready_error: str | None = None
        self._alive = True
        self._closed = False  # by `close`: the worker is told to end
        self._close_taken = threading.Event()
        self._eof_sent = False
        self._polls = 0  # requests for work that are waiting now
        self._lost_at: float | None = None  # when the worker hung up on such a request, or its life line ended
        self.life_line = False  # whether the worker's life line is open
        self.last_seen = time.monotonic()
        self.last_error: str | None = None

        _HOST.ensure_started()
        _HOST.register(self)
        if not wait_event(self._ready, 60.0):
            self.close(0)
            raise RuntimeError("WebAssembly engine worker did not start in time")
        if self._ready_error:
            self.close(0)
            raise RuntimeError(self._ready_error)

    # -- what the server's threads call

    def seen(self) -> None:
        """The worker has asked or said something."""
        self.last_seen = time.monotonic()
        self._lost_at = None

    def life_opened(self) -> None:
        self._note("life line open")
        self.life_line = True

    def life_ended(self) -> None:
        """The other end has closed the worker's life line: the worker has
        ended, unless it is heard from again (`check`)."""
        self._note("life line ended")
        self.life_line = False
        if self._alive and not self._closed:
            self._lost_at = time.monotonic()

    def check(self, now: float) -> None:
        """Called now and then: a worker that hung up while it waited for
        work, or whose life line ended, and that has not asked again is
        gone (ended by the system, or with its page), and its engine has
        stopped."""
        lost = self._lost_at
        if lost is not None and self._polls == 0 and self._alive and now - lost > _WORKER_GONE_AFTER:
            self.on_error("the WebAssembly worker stopped")

    def next_work(self, ack: int, conn: Any) -> tuple[int, str, bytes, str]:
        """The next piece of work, waited for (`ack`: the last piece the
        worker has). The piece stays first in line until the worker asks
        again, so that one written into a connection that was gone is not lost."""
        deadline = time.monotonic() + _POLL
        with self._cond:
            while self._work and self._work[0][0] <= ack:
                self._work.popleft()
            self._polls += 1
            try:
                while True:
                    if not self._alive:
                        return (0, "close", b"", "")
                    if self._work:
                        piece = self._work[0]
                        if piece[1] == "close":
                            self._close_taken.set()
                        self._note(f"work-> #{piece[0]} {piece[1]} {len(piece[2])}B")
                        return piece
                    if time.monotonic() >= deadline:
                        return (0, "ping", b"", "")
                    self._cond.wait(0.25)
                    if _hung_up(conn):
                        if self._polls == 1:
                            self._lost_at = time.monotonic()
                        return (0, "ping", b"", "")  # (to nobody)
            finally:
                self._polls -= 1

    def cancelled(self, seq: int) -> bool:
        return 0 < seq <= self._cancel_upto

    def on_ready(self, body: bytes) -> None:
        self._note(f"ready {len(body)}B")
        try:
            data = json.loads(body.decode("utf8", "replace"))
            if "error" in data:
                self._ready_error = str(data["error"])
        except Exception:
            self._ready_error = body.decode("utf8", "replace") or "invalid startup reply"
        self._ready.set()

    def on_reply(self, seq: int, body: bytes) -> bool:
        """Lines of the engine, made while it worked on piece `seq`.
        Whether that piece is to be stopped."""
        self._note(f"reply #{seq} {len(body)}B")
        for line in body.splitlines():
            if line:
                self._on_line(line)
        return self.cancelled(seq)

    def on_file_piece(self, seq: int, body: bytes) -> None:
        """A piece of a file the worker hands over, with more to follow."""
        if seq in self._file_ops:  # (else of an operation that is no longer waited for)
            self._file_pieces.setdefault(seq, []).append(body)

    def whole_file(self, seq: int, last: bytes) -> bytes:
        """The file whose last piece this is."""
        pieces = self._file_pieces.pop(seq, None)
        return last if not pieces else b"".join([*pieces, last])

    def on_file_reply(self, seq: int, body: bytes | None) -> None:
        box = self._file_ops.get(seq)
        if box is not None:  # (else of an operation that is no longer waited for)
            box.put(body)

    def on_error(self, message: str) -> None:
        if not self._alive:
            return
        self.last_error = message
        self.log(f"error: {message}")
        if not self._ready.is_set():
            self._ready_error = message
            self._ready.set()
        self._stopped()
        _HOST.unregister(self.eid)

    # -- for the engine's caller

    def _note(self, msg: str) -> None:
        self._trace.append(f"{time.monotonic():.3f} {msg}")

    def dump_trace(self, reason: str) -> None:
        self.log(f"{reason}\n  trace:\n    " + "\n    ".join(self._trace))

    def log(self, message: str) -> None:
        if not self._log_path:
            return
        try:
            with open(self._log_path, "a", encoding="utf8") as f:
                f.write(f"[wasm {self.eid}] {message}\n")
        except OSError:
            pass

    def _stopped(self) -> None:
        """The engine is gone: whoever waits for it is told, once."""
        with self._cond:
            self._alive = False
            first = not self._eof_sent
            self._eof_sent = True
            self._work.clear()
            self._cond.notify_all()
        if not first:
            return
        for box in list(self._file_ops.values()):
            box.put(_EOF)
        self._on_eof()

    def alive(self) -> bool:
        return self._alive and not self._closed

    def _put(self, kind: str, payload: bytes = b"", path: str = "", box: "queue.Queue[Any] | None" = None) -> int:
        with self._cond:
            if not self._alive or self._closed:
                raise OSError("WebAssembly engine stopped")
            self._seq += 1
            if box is not None:
                self._file_ops[self._seq] = box
            self._work.append((self._seq, kind, payload, path))
            self._cond.notify_all()
            return self._seq

    def write(self, data: bytes) -> None:
        self._note(f"write {len(data)}B")
        self._put("lines", data)

    def request_cancel(self) -> None:
        """What has been written so far is to be stopped where it can be
        (the engine asks while it works on it); what is written from now on
        is not touched."""
        with self._cond:
            self._cancel_upto = self._seq

    def _file_op(self, kind: str, path: str, payload: bytes, timeout: float) -> Any:
        """A piece of work that is answered apart from the engine's lines,
        under its number. One that is not answered in time ends the engine:
        whatever the worker is doing instead, what it says later could not
        be told from an answer to the next request."""
        box: queue.Queue[Any] = queue.Queue()
        seq = self._put(kind, payload, path, box)
        try:
            answer = wait_queue(box, timeout)
        except queue.Empty as err:
            self.dump_trace(f"timeout ({timeout}s) waiting for {kind} #{seq}")
            self.on_error(f"the WebAssembly engine did not answer ({kind})")
            raise TimeoutError("WebAssembly engine did not answer") from err
        finally:
            self._file_ops.pop(seq, None)
            self._file_pieces.pop(seq, None)
        if answer is _EOF:
            raise OSError(f"WebAssembly engine stopped ({kind})")
        return answer

    def put_file(self, vfs_path: str, data: bytes, timeout: float = 120.0) -> None:
        self._file_op("put_file", vfs_path, data, timeout)

    def get_file(self, vfs_path: str, timeout: float = 120.0) -> bytes | None:
        """The file's content, taken from the worker; None if it is not there."""
        return self._file_op("get_file", vfs_path, b"", timeout)

    def del_file(self, vfs_path: str, timeout: float = 30.0) -> None:
        if self.alive():
            self._file_op("del_file", vfs_path, b"", timeout)

    def finish(self, timeout: float = 120.0) -> None:
        """Has the engine write out what it still holds (the predictions of a replay)."""
        ack = self._file_op("finish", "", b"", timeout)
        if ack != b"ok":
            raise RuntimeError((ack or b"").decode("utf8", "replace"))

    def close(self, wait: float = 0.0) -> None:
        """Ends the worker. `wait`: how long it may take to work through
        what was written before (0: it is ended now)."""
        with self._cond:
            already = self._closed
            self._closed = True
            if not already and wait > 0 and self._alive:
                self._seq += 1
                self._work.append((self._seq, "close", b"", ""))
                self._cond.notify_all()
            else:
                wait = 0
        if wait > 0:
            wait_event(self._close_taken, wait)
        self._stopped()
        _HOST.unregister(self.eid)

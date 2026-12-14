"""How the add-on picks, starts and talks to its engine, without Anki's
window, Qt or a web view.

    python test_engine.py

Needs `pip install anki` and the engines folder (see common.py). Exits
non-zero on the first failed check.

The engine as a program: which engine a system gets, what happens when the
program cannot be started, that a failed `add` is told to the next request
and that a request's time limit is its own. The WebAssembly engine's server
(rwkv_review/wasm_engine.py), with this file in place of the web view: what
it does when the other side repeats itself, answers late, hangs up or loads
again. (The WebAssembly engine itself: test_wasm.py.)
"""

from __future__ import annotations

import errno
import http.client
import json
import os
import queue
import socket
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import common  # noqa: E402

WORK = tempfile.mkdtemp(prefix="rwkv-engine-test-")
TIDY = common.keep_logs_on_exit(WORK)
ADDON = common.assemble(WORK)
sys.path.insert(0, os.path.dirname(ADDON))
os.environ.pop("RWKV_WASM_PATH", None)
if not os.path.exists(os.path.join(ADDON, "bin", "rwkv-sim-wasm.wasm")):
    # Which engine a system gets depends on whether the add-on carries a
    # WebAssembly one, not on what is in it, and the server's checks here
    # run no engine: an empty file stands for it where none was built.
    open(os.path.join(ADDON, "bin", "rwkv-sim-wasm.wasm"), "wb").close()

from rwkv_review import engine, wasm_engine  # noqa: E402
from rwkv_review.engine import EngineError  # noqa: E402
from rwkv_review.history import Review  # noqa: E402

DAY0 = 1_764_547_200 - 4 * 3600
checks = 0


def check(condition: bool, what: str) -> None:
    global checks
    checks += 1
    if not condition:
        print(f"FAILED: {what}")
        sys.exit(1)


def refused(call) -> str:
    """What `call` fails with; "" if it does not."""
    try:
        call()
    except (EngineError, OSError, RuntimeError) as err:
        return str(err) or type(err).__name__
    return ""


def until(condition, seconds: float) -> float | None:
    """How long it took until `condition()`; None if it did not within `seconds`."""
    started = time.monotonic()
    while time.monotonic() - started < seconds:
        if condition():
            return time.monotonic() - started
        time.sleep(0.02)
    return None


class Setting:
    """Sets attributes and environment variables, and puts them back."""

    def __init__(self) -> None:
        self._undo: list = []

    def attr(self, owner, name: str, value) -> None:
        self._undo.append(lambda old=getattr(owner, name): setattr(owner, name, old))
        setattr(owner, name, value)

    def env(self, name: str, value: str | None) -> None:
        old = os.environ.get(name)
        self._undo.append(lambda: os.environ.pop(name, None) if old is None else os.environ.__setitem__(name, old))
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value

    def __enter__(self) -> "Setting":
        return self

    def __exit__(self, *exc) -> None:
        for undo in reversed(self._undo):
            undo()


def reviews(count: int, bad: int | None = None) -> list[Review]:
    """`count` reviews of 50 cards in time order; the one at `bad` with a rating the engine refuses."""
    start = (DAY0 + 10 * 86_400) * 1000
    return [Review(start + i * 600_000, 1000 + i % 50, 2000 + i % 50, 1, 9 if i == bad else 1 + i % 4, 3000, 0 if i < 50 else 2) for i in range(count)]


# --- which engine ------------------------------------------------------------------------


def selection() -> None:
    here = engine.binary_path()
    check(here is not None and engine.wasm_path() is not None, "the tests' add-on carries this machine's program and the WebAssembly engine")
    with Setting() as s:
        s.env("RWKV_USE_WASM", None)
        s.attr(engine, "_native_failed", None)
        check(engine.engine_mode() == engine.NATIVE and engine.engine_available() and engine.fallback_reason() is None, "a desktop takes its program")
        s.env("RWKV_USE_WASM", "1")
        check(engine.engine_mode() == engine.WASM, "RWKV_USE_WASM=1 asks for WebAssembly")
        s.env("RWKV_USE_WASM", "0")
        check(engine.engine_mode() == engine.NATIVE, "RWKV_USE_WASM=0 asks for the program")
        s.attr(engine, "_native_failed", "OSError: no")
        check(engine.engine_mode() == engine.NATIVE, "also after the program could not be started")
        s.env("RWKV_USE_WASM", None)
        check(engine.engine_mode() == engine.WASM, "which without the variable leaves WebAssembly")
    for system in ("ios", "android"):
        with Setting() as s:
            s.env("RWKV_USE_WASM", None)
            s.attr(engine, "_native_failed", None)
            s.attr(sys, "platform", system)
            check(engine.binary_path() is None, f"{system}: no program is carried (none could be started)")
            check(engine.engine_mode() == engine.WASM and engine.engine_available(), f"{system}: WebAssembly")
            s.env("RWKV_USE_WASM", "0")
            check(engine.engine_mode() is None and not engine.engine_available() and "no engine" in refused(engine._mode), f"{system} with RWKV_USE_WASM=0: no engine, and said so")
            s.env("RWKV_USE_WASM", None)
            s.attr(engine, "wasm_path", lambda: None)
            check(not engine.engine_available(), f"{system} without the WebAssembly engine: none")
    with Setting() as s:
        # a desktop the add-on has no program for (Linux on ARM, say)
        s.env("RWKV_USE_WASM", None)
        s.attr(engine, "_native_failed", None)
        s.env("RWKV_ENGINE_ARCH", "riscv64")
        check(engine.binary_path() is None and engine.engine_mode() is None, "a desktop without a program is not given WebAssembly unasked")
        check("no engine for" in refused(lambda: engine.Engine("sm113", "f32", DAY0, run_dir=WORK)), "and an engine started there says what is missing")
        s.env("RWKV_USE_WASM", "1")
        check(engine.engine_mode() == engine.WASM, "asked for, it is")
        s.attr(engine, "wasm_path", lambda: None)
        check("RWKV_USE_WASM=1" in refused(engine._mode), "RWKV_USE_WASM=1 without the WebAssembly engine: said so")


class _FakeTransport:
    """In place of a WebAssembly engine: remembers that it was asked for."""

    made: list[dict] = []

    def __init__(self, wasm_file, opts, init_files, on_line, on_eof, log_path=None) -> None:
        self.made.append(opts)

    def close(self, wait: float = 0.0) -> None:
        pass

    last_error: str | None = None

    def alive(self) -> bool:
        return True


def fallback() -> None:
    def no_programs(*args, **kwargs):
        raise OSError(errno.ENOTSUP, "ios does not support processes")

    def no_permission(*args, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")

    for popen, said in ((no_programs, "does not support processes"), (no_permission, "Permission denied")):
        with Setting() as s:
            s.env("RWKV_USE_WASM", None)
            s.attr(engine, "_native_failed", None)
            s.attr(engine.subprocess, "Popen", popen)
            s.attr(engine, "WasmTransport", _FakeTransport)
            _FakeTransport.made.clear()
            started = engine.Engine("sm113", "f32", DAY0, run_dir=WORK)
            check(started.mode == engine.WASM and len(_FakeTransport.made) == 1 and _FakeTransport.made[0]["kind"] == "sm113", f"a program that cannot be started ({said}): WebAssembly takes over")
            check(said in (engine.fallback_reason() or "") and engine.engine_mode() == engine.WASM, "why is kept, and engines started later are WebAssembly ones")
            check(str(started._gone()) == "the engine stopped", "a WebAssembly engine that stopped without a word: said to have stopped")
            started._wasm.last_error = "out of memory: the WebAssembly engine holds 4096 MiB and got no more.\nmemory allocation of 16384 bytes failed\nRuntimeError: unreachable"
            check(str(started._gone()) == "the engine stopped: out of memory: the WebAssembly engine holds 4096 MiB and got no more.", "one that said why it stopped: its reason goes to whoever asked it, its first line")
            replayed: list[int] = []
            s.attr(engine, "_predictions_wasm", lambda reviews, *rest: replayed.append(len(reviews)) or {})
            s.attr(engine, "_native_failed", None)
            check(engine.predictions_before_each_review(reviews(10), {1: 1}, "sm113", "f32", DAY0, WORK) == {} and replayed == [10], "the replay of a history falls back in the same way")
        with Setting() as s:
            s.env("RWKV_USE_WASM", "0")
            s.attr(engine, "_native_failed", None)
            s.attr(engine.subprocess, "Popen", popen)
            s.attr(engine, "WasmTransport", _FakeTransport)
            _FakeTransport.made.clear()
            why = refused(lambda: engine.Engine("sm113", "f32", DAY0, run_dir=WORK))
            check("could not be started" in why and said in why and not _FakeTransport.made and engine.fallback_reason() is None, f"RWKV_USE_WASM=0 forbids it: the engine fails with the reason ({why})")
            check("could not be started" in refused(lambda: engine.predictions_before_each_review(reviews(10), {1: 1}, "sm113", "f32", DAY0, WORK)), "so does the replay")
    with Setting() as s:
        s.env("RWKV_USE_WASM", None)
        s.attr(engine, "_native_failed", None)
        s.attr(engine.subprocess, "Popen", no_programs)
        s.attr(engine, "wasm_path", lambda: None)
        check("could not be started" in refused(lambda: engine.Engine("sm113", "f32", DAY0, run_dir=WORK)) and engine.fallback_reason() is None, "without a WebAssembly engine there is nothing to fall back to")


# --- the engine as a program -------------------------------------------------------------


def failed_adds() -> None:
    os.environ.pop("RWKV_USE_WASM", None)
    for pause in (0.0, 0.5):  # asked at once, and after the engine has said what it refused
        one = engine.Engine("sm113", "f32", DAY0, run_dir=WORK)
        check(one.mode == engine.NATIVE, "the program")
        one.add(reviews(400, bad=200), {1: 1})
        time.sleep(pause)
        why = refused(one.stats)
        check("rating" in why, f"`stats` after an `add` the engine refused a review of fails with what it said (asked {pause} s later: {why!r})")
        check(one.stats()["reviews"] == 399 and any("rating" in said for said in one.errors), "once: the next is answered, and the engine's words are kept")
        one.add(reviews(401, bad=400)[400:], {1: 1})
        time.sleep(pause)
        why = refused(lambda: one.ask_together([{"op": "query", "cards": [1000], "t": (DAY0 + 400 * 86_400) * 1000}]))
        check("rating" in why, f"requests made together fail after such an `add` as well ({why!r})")
        both = one.ask_together([{"op": "query", "cards": [1000], "t": (DAY0 + 400 * 86_400) * 1000}, {"op": "nonsense"}])
        check(isinstance(both[0], dict) and both[0].get("op") == "query" and isinstance(both[1], EngineError), "and afterwards answer each request in its place, an error among them")
        one.add(reviews(402)[401:], {1: 1})
        check(one.stats()["reviews"] == 400, "an `add` that worked is not told about")
        one.close()


FAKE = r"""
import json, sys, time
for line in sys.stdin:
    asked = json.loads(line)
    time.sleep(asked.get("sleep", 0))
    if asked.get("progress"):
        for step in range(asked["progress"]):
            time.sleep(asked["every"])
            print(json.dumps({"op": "progress", "step": step}), flush=True)
    print(json.dumps({"op": asked["op"], "name": asked.get("name")}), flush=True)
"""


def time_limits() -> None:
    fake = os.path.join(WORK, "fake_engine.py")
    with open(fake, "w", encoding="utf8") as file:
        file.write(FAKE)
    with Setting() as s:
        s.env("RWKV_USE_WASM", None)
        s.attr(engine, "_command", lambda *args, **kwargs: [sys.executable, fake])
        slow = engine.Engine("sm113", "f32", DAY0, run_dir=WORK)
        out: dict[str, object] = {}

        def ask(name: str, request: dict, limit: float) -> threading.Thread:
            def run() -> None:
                started = time.monotonic()
                try:
                    out[name] = slow._ask({**request, "name": name}, timeout=limit)["name"]
                except EngineError as err:
                    out[name] = err
                out[name + " took"] = time.monotonic() - started

            thread = threading.Thread(target=run)
            thread.start()
            return thread

        first = ask("long", {"op": "a", "sleep": 2.0}, 10.0)
        time.sleep(0.2)
        behind = [ask(f"quick {n}", {"op": "b"}, 1.0) for n in range(3)]
        for thread in [first, *behind]:
            thread.join(30)
        check(out["long"] == "long" and all(out[f"quick {n}"] == f"quick {n}" for n in range(3)), f"requests behind another thread's long one are answered, though they waited longer in line than their limit ({out})")
        check(all(1.5 < out[f"quick {n} took"] < 3.5 for n in range(3)) and slow.alive(), "after it, and the engine was left running")

        steps: list[int] = []
        told = slow._ask({"op": "c", "progress": 4, "every": 0.4}, timeout=1.0, progress=lambda line: steps.append(line["step"]))
        check(told["op"] == "c" and steps == [0, 1, 2, 3], "a request that tells of its progress may take longer than its limit in all")

        started = time.monotonic()
        why = refused(lambda: slow._ask({"op": "d", "sleep": 30.0}, timeout=0.5))
        took = time.monotonic() - started
        check("did not answer" in why and 0.4 < took < 3.0 and not slow.alive(), f"a request the engine itself takes too long over: failed after its limit, and the engine stopped ({why!r} after {took:.2f} s)")
        check("stopped" in refused(lambda: slow._ask({"op": "e"}, timeout=5.0)), "what is asked of it afterwards fails at once")

        both = engine.Engine("sm113", "f32", DAY0, run_dir=WORK)
        out.clear()

        def ask_both(name: str, request: dict, limit: float) -> threading.Thread:
            def run() -> None:
                started = time.monotonic()
                try:
                    out[name] = both._ask(request, timeout=limit)
                except EngineError as err:
                    out[name] = str(err)
                out[name + " took"] = time.monotonic() - started

            thread = threading.Thread(target=run)
            thread.start()
            return thread

        first = ask_both("stuck", {"op": "a", "sleep": 30.0}, 1.0)
        time.sleep(0.2)
        second = ask_both("behind", {"op": "b"}, 60.0)
        first.join(30)
        second.join(30)
        check("did not answer" in str(out["stuck"]) and "stopped" in str(out["behind"]) and out["behind took"] < 3.0, f"a request behind one that ran out of time is told the engine stopped, without waiting its own limit out ({out})")


# --- the WebAssembly engine's server -------------------------------------------------------


class Page:
    """In place of the web view: the page's requests, and by hand a worker's."""

    def __init__(self, name: str = "page-1", workers_start: bool = True) -> None:
        self.name = name
        self.workers_start = workers_start
        self.commands: "queue.Queue[dict]" = queue.Queue()
        self.ended: int | None = None  # what the server said when it sent this load away
        self._waiting: http.client.HTTPConnection | None = None  # its request for commands
        self._left = False
        host = wasm_engine._HOST
        self.port, self.token = host.port, host.token
        threading.Thread(target=self._run, daemon=True).start()

    def request(self, method: str, path: str, body: bytes = b"", headers: dict | None = None, token: str | None = None) -> tuple[int, dict, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=40)
        try:
            conn.request(method, f"/t/{self.token if token is None else token}{path}", body=body or None, headers=headers or {})
            reply = conn.getresponse()
            return reply.status, {k.lower(): v for k, v in reply.getheaders()}, reply.read()
        finally:
            conn.close()

    def leave(self) -> None:
        """The page is gone, as when the system ends the web view's process: it hangs up and asks no more."""
        self._left = True
        waiting = self._waiting
        if waiting is not None and waiting.sock is not None:
            waiting.sock.shutdown(socket.SHUT_RDWR)

    def _command(self, last: int) -> tuple[int, bytes]:
        self._waiting = conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=40)
        try:
            conn.request("GET", f"/t/{self.token}/host/cmd?page={self.name}&ack={last}")
            reply = conn.getresponse()
            return reply.status, reply.read()
        finally:
            conn.close()

    def _run(self) -> None:
        try:
            if self.request("POST", f"/host/ready?page={self.name}", b"ok")[0] != 200:
                return
            last = 0
            while not self._left:
                status, body = self._command(last)
                if status != 200:
                    self.ended = status
                    return
                command = json.loads(body)
                if command.get("seq", 0) > last:
                    last = command["seq"]
                    self.commands.put(command)
                    if command["cmd"] == "spawn" and self.workers_start:
                        self.request("POST", f"/e/{command['id']}/ready", b'{"ok":true}')
        except (OSError, http.client.HTTPException):
            self.ended = -1  # the server is gone, or the page has left

    def next(self, eid: str, ack: int) -> tuple[int, str, bytes, str]:
        status, headers, body = self.request("GET", f"/e/{eid}/next?ack={ack}")
        assert status == 200, status
        return int(headers["x-rwkv-seq"]), headers["x-rwkv-op"], body, headers.get("x-rwkv-path", "")


def life_line(page: Page, eid: str) -> socket.socket:
    """A worker's life line, opened as a browser opens a WebSocket."""
    line = socket.create_connection(("127.0.0.1", page.port))
    line.settimeout(5)
    line.sendall(f"GET /t/{page.token}/e/{eid}/life HTTP/1.1\r\nHost: 127.0.0.1:{page.port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
    answer = b""
    while b"\r\n\r\n" not in answer:
        answer += line.recv(1)
    # (the key of RFC 6455's own example, and what it is answered with there)
    assert answer.startswith(b"HTTP/1.1 101") and b"s3pPLMBiTxaQ9kYGzzhZRbK+xOo=" in answer, answer
    return line


def transport(lines: list[bytes], ended: list[bool]) -> wasm_engine.WasmTransport:
    return wasm_engine.WasmTransport(engine.wasm_path() or "", {"kind": "test"}, {}, lines.append, lambda: ended.append(True), log_path=os.path.join(WORK, "bridge.log"))


def bridge() -> None:
    host = wasm_engine._HOST
    pages: list[Page] = []
    with Setting() as s:
        s.attr(host, "_launch_webview", lambda: pages.append(Page()))
        lines: list[bytes] = []
        ended: list[bool] = []
        one = transport(lines, ended)
        page = pages[0]
        check(wasm_engine.host_active() and one.alive() and page.commands.get(timeout=5) == {"cmd": "spawn", "id": one.eid, "seq": 1}, "an engine: the server runs and the page is told to start a worker")
        check(page.request("GET", f"/e/{one.eid}/init", token="0" * 32)[0] == 403 and page.request("GET", "/host.html", token="")[0] == 403, "nothing is served without the token")
        status, headers, body = page.request("GET", "/host.html")
        check(status == 200 and b"rwkvWorkers" in body and headers.get("cache-control") == "no-store", "the page, not to be kept by the browser")
        check(json.loads(page.request("GET", f"/e/{one.eid}/init")[2])["opts"] == {"kind": "test"}, "the worker is given the engine's options")

        # a piece of work is the worker's when it asks for the next
        one.write(b"A\n")
        check(page.next(one.eid, 0) == (1, "lines", b"A\n", "") and page.next(one.eid, 0) == (1, "lines", b"A\n", ""), "a piece of work is sent again to a worker that asks without having it")
        one.write(b"B\n")
        check(page.next(one.eid, 1) == (2, "lines", b"B\n", ""), "and the next one once it has")
        check(page.request("POST", f"/e/{one.eid}/reply?seq=2", b'{"op":"x"}\n{"op":"y"}\n')[2] == b"ok" and lines == [b'{"op":"x"}', b'{"op":"y"}'], "the engine's lines reach the caller, in their order")

        # stopping
        check(page.request("GET", f"/e/{one.eid}/cancel?seq=2")[2] == b"0", "nothing is stopped unasked")
        one.request_cancel()
        check(page.request("GET", f"/e/{one.eid}/cancel?seq=2")[2] == b"1" and page.request("POST", f"/e/{one.eid}/reply?seq=2", b"")[2] == b"cancel", "`cancel` reaches the work under way, asked about or with a reply")
        one.write(b"C\n")
        check(page.next(one.eid, 2)[0] == 3 and page.request("GET", f"/e/{one.eid}/cancel?seq=3")[2] == b"0" and page.request("GET", f"/e/{one.eid}/cancel?seq=2")[2] == b"1", "and not what is written after it, which does not undo it either")

        # files come back under their number
        got: dict[str, object] = {}
        asker = threading.Thread(target=lambda: got.update(file=one.get_file("/a.bin", timeout=20.0)))
        asker.start()
        seq, op, _, path = page.next(one.eid, 3)
        check((seq, op, path) == (4, "get_file", "/a.bin"), "a file is asked for as a piece of work")
        page.request("POST", f"/e/{one.eid}/file?seq=3", b"an old answer")
        page.request("POST", f"/e/{one.eid}/ack?seq=2", b"ok")
        time.sleep(0.3)
        check("file" not in got, "an answer under another number is not taken for it")
        page.request("POST", f"/e/{one.eid}/file?seq=4", b"the file")
        asker.join(10)
        check(got.get("file") == b"the file", "the answer under its own number is")
        asker = threading.Thread(target=lambda: got.update(missing=one.get_file("/none", timeout=20.0)))
        asker.start()
        seq = page.next(one.eid, 4)[0]
        page.request("POST", f"/e/{one.eid}/file?seq={seq}", b"", {"X-RWKV-Missing": "1"})
        asker.join(10)
        check("missing" in got and got["missing"] is None, "a file that is not there: None")
        # a large file comes in pieces, under the one number
        asker = threading.Thread(target=lambda: got.update(pieces=one.get_file("/big.bin", timeout=20.0)))
        asker.start()
        seq = page.next(one.eid, seq)[0]
        page.request("POST", f"/e/{one.eid}/file?seq={seq - 1}&more=1", b"a piece of an old file, ")
        page.request("POST", f"/e/{one.eid}/file?seq={seq}&more=1", b"one, ")
        page.request("POST", f"/e/{one.eid}/file?seq={seq}&more=1", b"two, ")
        time.sleep(0.3)
        check("pieces" not in got, "a file's pieces are waited for until the last")
        page.request("POST", f"/e/{one.eid}/file?seq={seq}", b"three")
        asker.join(10)
        check(got.get("pieces") == b"one, two, three" and not one._file_pieces, "and put together in their order, without what came under another number")

        # a file that does not come ends the engine
        started = time.monotonic()
        why = refused(lambda: one.put_file("/b.bin", b"x" * 10, timeout=0.5))
        check("did not answer" in why and time.monotonic() - started < 3 and not one.alive() and ended == [True], f"a file operation that is not answered in time ends the engine: what comes later cannot be mistaken for the next answer ({why!r})")
        check(page.request("POST", f"/e/{one.eid}/ack?seq={seq + 1}", b"ok")[0] == 410 and page.request("GET", f"/e/{one.eid}/next?ack=0")[0] == 410, "the late answer is turned away, and the worker told its engine is gone")
        check("stopped" in refused(lambda: one.write(b"D\n")) and page.commands.get(timeout=5)["cmd"] == "kill", "nothing more can be written to it, and the page ends its worker")

        # a worker that hangs up
        lines2: list[bytes] = []
        ended2: list[bool] = []
        two = transport(lines2, ended2)
        check(page.commands.get(timeout=5)["cmd"] == "spawn", "a second engine")
        waiting = socket.create_connection(("127.0.0.1", page.port))
        waiting.sendall(f"GET /t/{page.token}/e/{two.eid}/next?ack=0 HTTP/1.0\r\n\r\n".encode())
        time.sleep(0.5)
        check(two.alive(), "a worker that waits for work")
        waiting.close()
        took = until(lambda: not two.alive(), 10.0)
        check(took is not None and took < 8.0 and ended2 == [True], f"a worker that hung up and does not ask again: its engine is told it stopped ({took} s)")

        three = transport([], [])
        check(page.commands.get(timeout=5)["cmd"] == "kill" and page.commands.get(timeout=5)["cmd"] == "spawn", "a third")
        waiting = socket.create_connection(("127.0.0.1", page.port))
        waiting.sendall(f"GET /t/{page.token}/e/{three.eid}/next?ack=0 HTTP/1.0\r\n\r\n".encode())
        time.sleep(0.3)
        waiting.close()
        time.sleep(1.0)
        three.write(b"E\n")
        check(page.next(three.eid, 0)[0] == 1, "a worker that hung up and asks again")
        time.sleep(4.0)
        check(three.alive(), "is not taken for gone")

        # a worker's life line: open while the worker lives, whatever it does
        check(page.request("GET", f"/e/{three.eid}/life")[0] == 400 and not three.life_line, "a request for a life line that is no WebSocket is refused")
        s.attr(wasm_engine, "_LIFE_PING", 0.3)
        line = life_line(page, three.eid)
        check(until(lambda: three.life_line, 2.0) is not None, "a worker's life line is open")
        check(line.recv(2) == b"\x89\x00", "it is written to now and then")
        line.sendall(b"\x8a\x80abcd")  # (the answer a browser gives by itself)
        check(line.recv(2) == b"\x89\x00" and three.life_line and three.alive(), "and what comes back is taken")
        line.sendall(b"\x88\x80abcd")  # closed by the other end
        line.close()
        check(until(lambda: not three.life_line, 2.0) is not None, "a life line that the other end closes is seen to end")
        time.sleep(1.0)
        check(page.request("POST", f"/e/{three.eid}/reply?seq=1", b"line\n")[0] == 200, "(the worker is heard from)")
        time.sleep(4.0)
        check(three.alive(), "a worker whose life line ended and that is heard from again is not taken for gone")
        ended3: list[bool] = []
        busy = transport([], ended3)
        busy.write(b"F\n")
        check(page.next(busy.eid, 0)[0] == 1, "a worker at work: it has taken its piece and asks for nothing")
        line = life_line(page, busy.eid)
        time.sleep(0.5)
        check(busy.alive() and busy.life_line, "its life line open")
        line.close()  # the worker ended in the middle of its work: no request of its is there to hang up
        took = until(lambda: not busy.alive(), 10.0)
        check(took is not None and took < 8.0 and ended3 == [True] and "stopped" in str(busy.last_error), f"a worker at work whose life line ends and that is not heard from: its engine is told it stopped ({took} s)")

        # the page loaded again: its workers went with the old load
        again = Page("page-2")
        took = until(lambda: not three.alive(), 5.0)
        check(took is not None, "a page that loads again: the engines of the load before are told they stopped")
        check(until(lambda: page.ended == 410, 30.0) is not None, "and the old load's requests are turned away")
        four = transport([], [])
        commands = []
        while True:
            commands.append(again.commands.get(timeout=5))
            if commands[-1]["cmd"] == "spawn":
                break
        check(commands[-1]["id"] == four.eid and four.alive(), "engines started afterwards are the new load's")

        # a page that goes
        s.attr(wasm_engine, "_PAGE_GONE_AFTER", 1.0)
        time.sleep(0.5)  # (it is asking for its next command)
        again.leave()
        took = until(lambda: not four.alive() and not wasm_engine.host_active(), 10.0)
        check(took is not None, f"a page that hung up and does not ask again (the system ended the web view's process): its engines are told they stopped, and the server ends ({took} s)")
        pages.clear()
        s.attr(host, "_launch_webview", lambda: pages.append(Page("page-2b")))
        s.attr(wasm_engine, "_PAGE_SILENT_AFTER", 1.0)
        quiet = transport([], [])
        pages[0]._left = True  # ended between two requests: the one it has is answered, it makes no other
        host._command({"cmd": "ping"})
        took = until(lambda: not quiet.alive() and not wasm_engine.host_active(), 10.0)
        check(took is not None, f"so is a page that just asks no more ({took} s)")

        # starting again, and a start that fails
        def broken() -> None:
            raise RuntimeError("no web view here")

        s.attr(host, "_launch_webview", broken)
        why = refused(lambda: transport([], []))
        check("no web view here" in why and not wasm_engine.host_active(), f"a web view that cannot be made: the engine fails, nothing is left half started ({why!r})")
        pages.clear()
        s.attr(host, "_launch_webview", lambda: pages.append(Page("page-3")))
        five = transport([], [])
        check(five.alive() and wasm_engine.host_active() and (pages[0].port, pages[0].token) != (page.port, page.token), "the next engine starts a server and a page of its own")
        server = host._server
        assert server is not None
        host._page_gone(server, "the web view's process ended")  # (what Qt's renderProcessTerminated leads to)
        check(not five.alive() and not wasm_engine.host_active() and five.last_error == "the web view's process ended", "a web view whose process Qt says has ended: the same, at once")
        pages.clear()
        five = transport([], [])
        check(five.alive(), "and the engine after it starts anew")
        five.close()
        check(not five.alive() and "stopped" in refused(lambda: five.write(b"x")), "closed")

        # The server's socket taken away, as a phone's system does with an
        # app that was in the background: nothing reaches the server any more.
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        stand_in = type("Server", (), {"server_address": listener.getsockname()})()
        check(host._listens(stand_in), "a socket that listens is told from")
        listener.close()
        check(not host._listens(stand_in), "one that was taken away")
        s.attr(wasm_engine, "_LISTEN_CHECK", 0.5)
        pages.clear()
        seven = transport([], [])
        old = host._server
        check(seven.alive() and old is not None, "(an engine)")
        real_listens = host._listens
        s.attr(host, "_listens", lambda server: server is not old and real_listens(server))
        found = until(lambda: not seven.alive(), 5.0)
        check(found is not None and found < 3 and not wasm_engine.host_active() and "socket was taken away" in seven.last_error, f"a server whose socket was taken away: its engines are stopped within seconds ({found}, {seven.last_error!r})")
        pages.clear()
        eight = transport([], [])
        check(eight.alive() and host._server is not old and len(pages) == 1, "and the next engine has a server and a page of its own")
        # (found by the engine that starts, too: before the watch has looked)
        s.attr(wasm_engine, "_LISTEN_CHECK", 600.0)
        pages.clear()
        host.shutdown()
        nine = transport([], [])
        old = host._server
        s.attr(host, "_listens", lambda server: server is not old and real_listens(server))
        pages.clear()
        ten = transport([], [])
        check(not nine.alive() and ten.alive() and host._server is not old and len(pages) == 1, "an engine started on a server whose socket was taken away: a new server and page, the old engine stopped")
        ten.close()
        s.attr(host, "_listens", real_listens)

        # Kioku's web view (a phone's Anki) answers for any name it does not
        # know with something that does nothing: only signals are connected to.
        class Lenient:
            def __getattr__(self, name):
                if name.startswith("_"):
                    raise AttributeError(name)
                return lambda *args, **kwargs: None

        class Signal:
            def connect(self, slot):
                pass

        has = type("View", (Lenient,), {"loadFinished": Signal()})()
        check(wasm_engine._signal(has, "loadFinished") is has.loadFinished and wasm_engine._signal(has, "renderProcessTerminated") is None and wasm_engine._signal(object(), "aboutToQuit") is None, "a signal is told from a name a stand-in web view merely answers for")

        # a page that never says it is there
        host.shutdown()
        s.attr(wasm_engine, "_RETRY_AFTER", 1.0)
        s.attr(host, "_launch_webview", lambda: None)
        real_wait = wasm_engine.wait_event
        s.attr(wasm_engine, "wait_event", lambda event, timeout=None: real_wait(event, 0.5 if timeout == 20.0 else timeout))
        why = refused(lambda: transport([], []))
        check("did not initialize" in why and not wasm_engine.host_active(), f"a page that does not come up: the engine fails ({why!r})")
        started = time.monotonic()
        check("did not initialize" in refused(lambda: transport([], [])) and time.monotonic() - started < 0.2, "for a moment engines fail at once, rather than each wait for it again")
        time.sleep(1.1)
        s.attr(host, "_launch_webview", lambda: pages.append(Page("page-4")))
        six = transport([], [])
        check(six.alive(), "then the web view is tried again")
        six.close()
        host.shutdown()
        check(not wasm_engine.host_active(), "shut down")


def main() -> None:
    selection()
    fallback()
    failed_adds()
    time_limits()
    bridge()
    print(f"ok: {checks} checks")


if __name__ == "__main__":
    main()

"""The RWKV engine: a process beside Anki, or WebAssembly in a hidden web view.

The engine is the fork's own recall code, built as a command-line program
(`rwkv-sim`, in `engine/` of this repository): it reads JSON lines on its
standard input, keeps the model state, and answers queries on its standard
output. Where programs cannot be started (iOS, Android), the same code built
as WebAssembly (`engine/wasm/`) takes the same lines in a web view
(`wasm_engine.py`).
"""

from __future__ import annotations

import json
import os
import platform
import queue
import shutil
import struct
import subprocess
import sys
import threading
import time
from array import array
from collections import deque
from typing import Any, Callable, Iterable, Mapping, NamedTuple, Sequence

from . import wasm_engine
from .history import KINDS, Review
from .wasm_engine import WasmTransport, wasm_path

HERE = os.path.dirname(os.path.abspath(__file__))

# How an engine runs: as the program beside Anki, or as WebAssembly in a web view.
NATIVE = "native"
WASM = "WebAssembly"

# Why the program could not be started here, once it could not: engines
# started afterwards are WebAssembly ones (see `_fall_back`).
_native_failed: str | None = None


def engine_mode() -> str | None:
    """How an engine started now would run: NATIVE, WASM, or None where the
    add-on has no engine for this system.

    `RWKV_USE_WASM=1` asks for WebAssembly and `RWKV_USE_WASM=0` for the
    program, whatever the system. Otherwise iOS and Android, where no
    program can be started, take WebAssembly; every other system takes the
    program built for it, and WebAssembly only after that program could not
    be started (`_fall_back`). A desktop the add-on has no program for is
    not given WebAssembly unasked: it is several times slower."""
    forced = os.environ.get("RWKV_USE_WASM")
    if forced == "1":
        return WASM if wasm_path() is not None else None
    if forced == "0":
        return NATIVE if binary_path() is not None else None
    if sys.platform in ("ios", "android") or _native_failed is not None:
        return WASM if wasm_path() is not None else None
    return NATIVE if binary_path() is not None else None


def engine_available() -> bool:
    """Whether the add-on has an engine that can be started here."""
    return engine_mode() is not None


def fallback_reason() -> str | None:
    """Why engines run as WebAssembly on a system that has a program: what
    starting the program failed with. None where that did not happen."""
    return _native_failed


def _mode() -> str:
    mode = engine_mode()
    if mode is None:
        if os.environ.get("RWKV_USE_WASM") == "1":
            raise EngineError("RWKV_USE_WASM=1 is set, but there is no rwkv-sim-wasm.wasm in this add-on")
        raise EngineError(f"no engine for {sys.platform} {platform.machine()} in this add-on")
    return mode


def _fall_back(err: OSError) -> bool:
    """The program could not be started (`err`: a folder nothing may be run
    from, a system that starts no programs). Whether WebAssembly takes over,
    for this engine and the ones after it: not where `RWKV_USE_WASM=0`
    forbids it or the add-on carries no WebAssembly engine."""
    global _native_failed
    if os.environ.get("RWKV_USE_WASM") == "0" or wasm_path() is None:
        return False
    _native_failed = f"{type(err).__name__}: {err}"
    return True


def binary_path() -> str | None:
    """The engine built for this machine, if the add-on carries one."""
    machine = platform.machine().lower()
    arch = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}.get(machine, machine)
    # for the tests: the Intel engine on an Apple Silicon Mac, where Rosetta runs it
    arch = os.environ.get("RWKV_ENGINE_ARCH") or arch
    system = {"linux": "linux", "darwin": "macos", "win32": "windows"}.get(sys.platform, sys.platform)
    name = f"rwkv-sim-{system}-{arch}" + (".exe" if system == "windows" else "")
    path = os.path.join(HERE, "bin", name)
    return path if os.path.exists(path) else None


class EngineError(Exception):
    pass


def _outside_the_addon(path: str, run_dir: str) -> str:
    """A copy of `path` in `run_dir`, made if it is not there yet.

    Windows does not let a running program's file be replaced or deleted, so
    an engine started from the add-on's folder would keep Anki from updating
    or removing the add-on. The copy is what runs there."""
    stat = os.stat(path)
    base, extension = os.path.splitext(os.path.basename(path))
    target_dir = os.path.join(run_dir, "engine")
    os.makedirs(target_dir, exist_ok=True)
    target = os.path.join(target_dir, f"{base}-{stat.st_size}-{int(stat.st_mtime)}{extension}")
    if not os.path.exists(target) or os.path.getsize(target) != stat.st_size:
        for name in os.listdir(target_dir):  # copies of older versions
            if name.startswith(base + "-") and name.endswith(extension):
                try:
                    os.remove(os.path.join(target_dir, name))
                except OSError:
                    pass  # still running somewhere
        partial = f"{target}.{os.getpid()}.{threading.get_ident()}.partial"
        try:
            shutil.copyfile(path, partial)
            try:
                os.replace(partial, target)
            except (PermissionError, FileExistsError):
                if not (os.path.exists(target) and os.path.getsize(target) == stat.st_size):
                    raise
        finally:
            try:
                os.remove(partial)
            except OSError:
                pass
    return target


def _weights_of(name: str, suffix: str = ".bin", needed: bool = True, run_dir: str | None = None) -> str | None:
    path = os.path.join(HERE, "models", name + suffix)
    if not os.path.exists(path):
        if needed:
            raise EngineError(f"no weights for model {name} in this add-on")
        return None
    return _outside_the_addon(path, run_dir) if os.name == "nt" and run_dir else path


def _command(model: str, precision: str, day0: int, run_dir: str | None = None, instant_model: str | None = None) -> list[str]:
    """How the engine is started. `instant_model`: a second model beside the
    first, for recall and button probabilities (the fork's pair: `model`
    keeps the curve, intervals, S90 and answer times). A model's answer-time
    head is used when the add-on carries it (`models/<model>.time_head.f32.bin`)."""
    binary = binary_path()
    if binary is None:
        raise EngineError(f"no engine for {sys.platform} {platform.machine()} in this add-on")

    weights = _weights_of(model, run_dir=run_dir)
    assert weights is not None
    if os.name == "nt" and run_dir:
        binary = _outside_the_addon(binary, run_dir)
    elif os.name != "nt" and not os.access(binary, os.X_OK):
        try:
            os.chmod(binary, 0o755)  # a zip may have dropped the permission
        except OSError:
            pass  # (starting it says what is wrong)
    command = [binary, "run", "--model", weights, "--kind", model, "--precision", precision, "--day0", str(day0)]
    second = _weights_of(instant_model, run_dir=run_dir) if instant_model else None
    if instant_model and second:
        command += ["--instant-model", second, "--instant-kind", instant_model]
        instant_head = _weights_of(instant_model, ".time_head.f32.bin", needed=False, run_dir=run_dir)
        if instant_head:
            command += ["--instant-time-head", instant_head]
    head = _weights_of(model, ".time_head.f32.bin", needed=False, run_dir=run_dir)
    if head:
        command += ["--time-head", head]
    return command


def _wasm_spec(
    model: str,
    precision: str,
    day0: int,
    instant_model: str | None = None,
    predictions: str | None = None,
) -> tuple[str, dict[str, str], dict[str, tuple[str, str]]]:
    wasm_file = wasm_path()
    if wasm_file is None:
        raise EngineError(f"no engine for {sys.platform} {platform.machine()} in this add-on")
    weights = _weights_of(model)
    assert weights is not None
    opts: dict[str, str] = {
        "model": "/main/weights.f32.bin",
        "kind": model,
        "precision": precision,
        "day0": str(day0),
    }
    init_files: dict[str, tuple[str, str]] = {"main": ("/main/weights.f32.bin", weights)}
    head = _weights_of(model, ".time_head.f32.bin", needed=False)
    if head:
        init_files["main_head"] = ("/main/time_head.f32.bin", head)
    if instant_model:
        second = _weights_of(instant_model)
        assert second is not None
        opts["instant-model"] = "/instant/weights.f32.bin"
        opts["instant-kind"] = instant_model
        init_files["instant"] = ("/instant/weights.f32.bin", second)
        instant_head = _weights_of(instant_model, ".time_head.f32.bin", needed=False)
        if instant_head:
            init_files["instant_head"] = ("/instant/time_head.f32.bin", instant_head)
    if predictions:
        opts["predictions"] = predictions
    return wasm_file, opts, init_files


def _review(r: Review, presets: dict[int, int]) -> dict[str, Any]:
    """A review as the requests that carry reviews take it (`_line` is the same as a line of its own)."""
    return {"id": r.id, "card": r.card, "note": r.note, "deck": r.deck, "preset": presets.get(r.deck, 1), "t": r.id, "rating": r.rating, "ms": r.ms, "kind": KINDS[r.kind]}


def _line(r: Review, presets: dict[int, int]) -> str:
    return (
        '{"op":"review","id":%d,"card":%d,"note":%d,"deck":%d,"preset":%d,"t":%d,"rating":%d,"ms":%d,"kind":"%s"}\n'
        % (r.id, r.card, r.note, r.deck, presets.get(r.deck, 1), r.id, r.rating, r.ms, KINDS[r.kind])
    )


# The program takes reviews in by this many (`REVIEW_BATCH` in
# engine/src/run.rs), the WebAssembly engine by 1,024, which divides it. A
# replay handed over in parts of this size, each waited for, is worked through
# exactly as one handed over at once.
_REPLAY_PART = 16_384


def predictions_before_each_review(
    reviews: list[Review],
    presets: dict[int, int],
    model: str,
    precision: str,
    day0: int,
    work_dir: str,
    progress: Callable[[int], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[int, float]:
    """What the model predicted for every review before its answer, from the
    reviews before it: a replay of the whole history in an engine of its own.

    `progress` is told how many reviews have been handed over; when
    `cancelled` says so the engine is stopped and InterruptedError raised."""
    if _mode() == NATIVE:
        try:
            return _predictions_native(reviews, presets, model, precision, day0, work_dir, progress, cancelled)
        except _NotStarted as failed:
            if not _fall_back(failed.error):
                raise EngineError(f"the engine could not be started: {failed.error}") from failed.error
    return _predictions_wasm(reviews, presets, model, precision, day0, work_dir, progress, cancelled)


class _NotStarted(Exception):
    """The engine's program could not be started."""

    def __init__(self, error: OSError):
        super().__init__(str(error))
        self.error = error


def _predictions_wasm(
    reviews: list[Review],
    presets: dict[int, int],
    model: str,
    precision: str,
    day0: int,
    work_dir: str,
    progress: Callable[[int], None] | None,
    cancelled: Callable[[], bool] | None,
) -> dict[int, float]:
    """The replay in a WebAssembly engine. Nothing holds a writer back
    there, so each part is waited for: the reviews not yet taken in stay
    few, `progress` says what is done, and `cancelled` is asked in between."""
    engine = Engine(model, precision, day0, run_dir=work_dir, _predictions="/predictions.csv")
    try:
        for index in range(0, len(reviews), _REPLAY_PART):
            if cancelled is not None and cancelled():
                raise InterruptedError("stopped")
            if progress is not None:
                progress(index)
            engine.add(reviews[index : index + _REPLAY_PART], presets)
            engine.stats(timeout=7200)  # waits until they are in the state
        if cancelled is not None and cancelled():
            raise InterruptedError("stopped")
        assert engine._wasm is not None
        try:
            engine._wasm.finish(timeout=600.0)
            raw = engine._wasm.get_file("/predictions.csv", timeout=600.0)
        except Exception as err:
            raise EngineError("the engine failed while replaying the history") from err
        if raw is None:
            raise EngineError("the engine wrote no predictions")
        out: dict[int, float] = {}
        rows = iter(raw.decode("utf8").splitlines())
        next(rows, None)
        for row in rows:
            if row:
                review_id, _card, recall = row.split(",")
                out[int(review_id)] = float(recall)
        return out
    finally:
        engine.close(0)


def _predictions_native(
    reviews: list[Review],
    presets: dict[int, int],
    model: str,
    precision: str,
    day0: int,
    work_dir: str,
    progress: Callable[[int], None] | None,
    cancelled: Callable[[], bool] | None,
) -> dict[int, float]:
    path = os.path.join(work_dir, "predictions.csv")
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0  # type: ignore[attr-defined]
    command = _command(model, precision, day0, work_dir) + ["--predictions", path]
    try:
        proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
    except OSError as err:
        raise _NotStarted(err) from err
    assert proc.stdin is not None

    def stop_if_cancelled() -> None:
        if cancelled is not None and cancelled():
            proc.kill()
            proc.wait()
            try:
                os.remove(path)  # what it had written so far
            except OSError:
                pass
            raise InterruptedError("stopped")

    try:
        # In small parts: a part is taken as fast as the engine works through it,
        # and between two parts the replay can be stopped.
        for index in range(0, len(reviews), 2_000):
            stop_if_cancelled()
            if progress is not None and index % 20_000 == 0:
                progress(index)
            try:
                proc.stdin.write("".join(_line(r, presets) for r in reviews[index : index + 2_000]).encode("utf8"))
            except OSError as err:
                raise EngineError("the engine stopped while replaying the history") from err
        try:
            proc.stdin.close()
        except OSError as err:
            raise EngineError("the engine stopped while replaying the history") from err
        while True:  # it finishes what it was given and writes its predictions
            try:
                code = proc.wait(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                stop_if_cancelled()
        if code != 0:
            raise EngineError("the engine failed while replaying the history")
        out: dict[int, float] = {}
        with open(path) as file:
            next(file, None)
            for row in file:
                review_id, _card, recall = row.split(",")
                out[int(review_id)] = float(recall)
        return out
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            os.remove(path)
        except OSError:
            pass


class Prediction(NamedTuple):
    """What the model says about a card at a time (the fork's `ReviewPredictionOutput`)."""

    p_recall: float | None  # recall now; of a pair, the second model's
    curve_recall: float | None  # recall now by the forgetting curve; None without a curve
    buttons: tuple[float, float, float, float]  # the chance of Again, Hard, Good, Easy
    interval: int | None  # whole days from the last answer to the target (the third of `targets`)
    s90: float | None  # days from the last answer to 90% recall
    intervals: tuple[float | None, ...]  # days to its target after each answer given now
    s90s: tuple[float | None, ...]  # days to 90% recall after each answer given now


class Current(NamedTuple):
    """A card's curve now: the fields of `Prediction` the question alone gives."""

    curve_recall: float | None
    interval: int | None
    s90: float | None


# An engine that announces it in `hello` answers a `predict` asked for some
# of its values; curve recall, interval and S90 alone it works out from the
# question alone (engine/README.md, `predict`).
PREDICT_FIELDS = "predict_fields"


class AnswerTimes(NamedTuple):
    """How long an answer will take (the fork's `AnswerTimePrediction`)."""

    seconds: tuple[float, float, float, float]  # the median for each answer
    fast: tuple[float, float, float, float]  # the chance of under 3.9 s for each answer
    expected: float  # the median over the answers, weighted by `buttons`
    buttons: tuple[float, float, float, float]


class Answered(NamedTuple):
    ids: list[int]  # the reviews added
    p_recall: list[float | None] | None  # what was recorded for each, if asked for
    frames: int  # how many answers the engine can take back now


class MemorisedHistory(NamedTuple):
    """Every card's recall on every day (the fork's `RwkvMemorisedHistoryResult`)."""

    first_day: int
    last_day: int
    completed_through_day: int | None  # the last day all cards have a value for
    complete: bool
    # card -> (note, the day of its first value, a value a day: recall * 65535, rounded)
    cards: dict[int, tuple[int, int, array]]


def memorised_history(
    reviews: list[Review],
    presets: dict[int, int],
    model: str,
    precision: str,
    day0: int,
    work_dir: str,
    last_day: int,
    skip_through: int | None = None,
    progress: Callable[[int], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    told: Callable[[dict[str, Any]], None] | None = None,
) -> MemorisedHistory:
    """The recall of every card at each day from its first review to
    `last_day`, by replaying the history a day at a time in an engine of its
    own (the fork's Memorised history).

    `skip_through`: days up to this one are replayed without values, for a
    run that continues an earlier one. `progress` is told how many reviews
    have been handed over. When `cancelled` says so, what is complete so far
    is returned (`complete` is false). `told` is given the engine's progress
    lines while it asks about the days (`current` of `total` days)."""
    path = os.path.join(work_dir, "memorised.bin")
    engine = Engine(model, precision, day0, run_dir=work_dir)
    try:
        mem_path = "/memorised.bin" if engine._wasm is not None else path
        request: dict[str, Any] = {"op": "memorised_begin", "path": mem_path}
        if skip_through is not None:
            request["skip_through"] = skip_through
        engine._ask(request)
        stopped = False
        for index in range(0, len(reviews), 2_000):
            if cancelled is not None and cancelled():
                stopped = True
                engine.cancel()
                break
            if progress is not None and index % 20_000 == 0:
                progress(index)
            engine.add(reviews[index : index + 2_000], presets)
            if engine._wasm is not None and (index // 2_000) % 4 == 3:
                # Nothing holds a writer back there: wait for what was handed
                # over, so that `progress` says what is done and a stop is
                # heard while the days between the reviews are asked about.
                engine.stats(timeout=7200)
        if cancelled is not None and not stopped:
            watching = threading.Event()

            def watch() -> None:
                while not watching.wait(0.2):
                    if cancelled():
                        try:
                            engine.cancel()
                        except EngineError:
                            pass
                        return

            threading.Thread(target=watch, daemon=True).start()
        try:
            reply = engine._ask({"op": "memorised_end", "last_day": last_day, "stop": stopped}, timeout=7200, progress=told)
        finally:
            if cancelled is not None and not stopped:
                watching.set()
        if engine._wasm is not None:
            raw = engine._wasm.get_file(mem_path)
            data = raw if raw is not None else b""
        else:
            with open(path, "rb") as file:
                data = file.read()
            os.remove(path)
    finally:
        engine.close(0)
    if data[:8] != b"RWKVMEM1":
        raise EngineError("the engine wrote no memorised history")
    first_day, last, _completed, count = struct.unpack_from("<qqqQ", data, 8)
    at = 40
    cards: dict[int, tuple[int, int, array]] = {}
    for _ in range(count):
        card, note, start, length = struct.unpack_from("<qqqQ", data, at)
        at += 32
        values = array("H")
        values.frombytes(data[at : at + 2 * length])
        if sys.byteorder == "big":
            values.byteswap()
        at += 2 * length
        cards[card] = (note, start, values)
    return MemorisedHistory(first_day, last, reply["completed_through_day"], reply["complete"], cards)


class _Waiter:
    """The replies of one `_ask` or `ask_together` call: the engine answers
    in the order it was asked, and the thread that reads its replies gives
    each to the request that is first in line."""

    def __init__(self, op: str, use_marker: bool, needs_drain: bool, batch: int | None = None) -> None:
        self.op = op
        self.use_marker = use_marker
        self.needs_drain = needs_drain
        self.batch = batch
        self.found: dict[str, Any] | None = None
        self.out: list[dict[str, Any] | EngineError] = []
        # what the engine said of writes nothing waited for (`add`,
        # `answer_later`) before this request: see `Engine._enqueue`
        self.errors: list[str] = []
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.left_at: float | None = None  # when its caller stopped waiting without an outcome

    def first_in_line(self) -> None:
        """The engine has answered every request before this one: the time
        it may take counts from here (`Engine._wait_for`)."""
        self.events.put(("first", time.monotonic()))

    def feed(self, reply: dict[str, Any], engine_errors: list[str]) -> bool:
        """Consumes one JSON reply; returns True when this waiter is complete."""
        if self.batch is not None:
            if reply.get("op") == "progress":
                return False
            if len(self.out) < self.batch:
                if "error" in reply:
                    engine_errors.append(reply["error"])
                    self.out.append(EngineError(reply["error"]))
                else:
                    self.out.append(reply)
                return False
            if reply.get("op") == "stats":
                self.events.put(("done", self.out))
                return True
            if "error" in reply:
                engine_errors.append(reply["error"])
            return False

        if "error" in reply:
            engine_errors.append(reply["error"])
            self.errors.append(reply["error"])
            if not self.needs_drain:
                self.events.put(("error", EngineError(reply["error"])))
                return True
            return False
        if reply.get("op") == self.op and self.found is None:
            self.found = reply
            if not self.use_marker:
                if self.needs_drain and self.errors:
                    self.events.put(("error", EngineError("; ".join(self.errors))))
                else:
                    self.events.put(("done", self.found))
                return True
            return False
        if reply.get("op") == "stats":
            if self.found is None:
                self.events.put(("error", EngineError("; ".join(self.errors) or "no reply")))
            else:
                self.events.put(("done", self.found))
            return True
        if reply.get("op") == "progress":
            self.events.put(("progress", reply))
        return False

    def fail(self, err: EngineError) -> None:
        self.events.put(("error", err))


class Engine:
    def __init__(
        self,
        model: str,
        precision: str,
        day0: int,
        log_path: str | None = None,
        run_dir: str | None = None,
        instant_model: str | None = None,
        *,
        _predictions: str | None = None,
    ):
        # Replies are read by a thread of their own and given, in the order
        # of the requests, to each request's own waiter: several threads can
        # ask at once, and a request that waits on the Qt main thread (where
        # a WebAssembly engine keeps Qt's events going meanwhile) can be
        # followed by another made from inside that wait.
        self._out = threading.Lock()  # one writer to the engine's input at a time
        self._waiters_lock = threading.Lock()
        self._waiters: deque[_Waiter] = deque()
        # what the engine said of `add` and `answer_later` writes while no
        # request waited: the next request that drains is told (`_enqueue`)
        self._pending_errors: list[str] = []
        self._needs_marker = False  # True after fire-and-forget writes (`add`, `answer_later`)
        # `answer_later`: the reviews' ids -> what is told the reply
        self._later: dict[tuple[int, ...], Callable[[dict[str, Any]], None]] = {}
        self.errors: list[str] = []
        self._capabilities: frozenset[str] | None = None  # from `hello`, asked once
        self._proc: subprocess.Popen[bytes] | None = None
        self._log: Any = subprocess.DEVNULL
        self._wasm: WasmTransport | None = None
        self._files = 0  # names the files of `save` and `load` in a WebAssembly engine apart
        self._log_path = log_path
        self.mode = _mode()  # NATIVE or WASM
        if self.mode == NATIVE:
            command = _command(model, precision, day0, run_dir, instant_model)
            self._log = open(log_path, "ab") if log_path else subprocess.DEVNULL
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0  # type: ignore[attr-defined]
            try:
                self._proc = subprocess.Popen(
                    command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=self._log,
                    creationflags=flags,
                )
            except BaseException as err:
                if self._log is not subprocess.DEVNULL:
                    self._log.close()
                    self._log = subprocess.DEVNULL
                if not isinstance(err, OSError):
                    raise
                # iOS says "does not support processes" (ENOTSUP), a folder
                # nothing may be run from "permission denied"
                if not _fall_back(err):
                    raise EngineError(f"the engine could not be started: {err}") from err
                self.mode = WASM
            else:
                threading.Thread(target=self._read, daemon=True).start()
        if self.mode == WASM:
            wasm_file, opts, init_files = _wasm_spec(model, precision, day0, instant_model, _predictions)
            try:
                self._wasm = WasmTransport(
                    wasm_file,
                    opts,
                    init_files,
                    on_line=self._handle_line,
                    on_eof=self._handle_eof,
                    log_path=self._log_path,
                )
            except Exception as err:
                raise EngineError(str(err)) from err

    def _handle_line(self, line: bytes) -> None:
        try:
            reply = json.loads(line)
        except ValueError:
            self.errors.append(line.decode("utf8", "replace"))
            return
        if self._later and reply.get("op") == "answer":
            # (an `answer_later` reply goes to its caller, not to a request that waits)
            told = self._later.pop(tuple(reply.get("ids") or ()), None)
            if told is not None:
                try:
                    told(reply)
                except Exception as err:
                    self.errors.append(f"answer_later: {err}")
                return
        with self._waiters_lock:
            if not self._waiters:
                # of a write nothing waits for: kept for the next request that drains
                if "error" in reply:
                    self.errors.append(reply["error"])
                    self._pending_errors.append(reply["error"])
                return
            if self._waiters[0].feed(reply, self.errors):
                self._waiters.popleft()
                if self._waiters:
                    self._waiters[0].first_in_line()

    def _gone(self) -> EngineError:
        """What is said of an engine that has stopped: with the WebAssembly
        engine's own reason where it gave one (the rest of it is in the
        engine's log). The program's reasons are in the log alone."""
        why = self._wasm.last_error if self._wasm is not None else None
        first = why.strip().splitlines()[0] if why and why.strip() else ""
        return EngineError(f"the engine stopped: {first}" if first else "the engine stopped")

    def _handle_eof(self) -> None:
        with self._waiters_lock:
            while self._waiters:
                self._waiters.popleft().fail(self._gone())

    def _read(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        for line in self._proc.stdout:
            self._handle_line(line)
        self._handle_eof()

    def _write_raw(self, data: bytes) -> None:
        if self._wasm is not None:
            self._wasm.write(data)
            return
        assert self._proc is not None and self._proc.stdin is not None
        self._proc.stdin.write(data)
        self._proc.stdin.flush()

    def _send(self, lines: Iterable[str], mark: bool = False) -> None:
        try:
            data = "".join(lines).encode("utf8")
            with self._out:
                if mark:
                    self._needs_marker = True
                self._write_raw(data)
        except (OSError, ValueError) as err:  # a broken pipe, or a pipe closed by close()
            raise self._gone() from err

    def _enqueue(self, data: bytes, waiters: Sequence[_Waiter], drains: _Waiter | None) -> None:
        """Writes a request (`data`) with the waiters of its replies, in the
        order the engine gives them. With `_out` held: the order of the
        waiters is that of the writes. `drains`: the waiter that is given
        what the engine said of earlier `add` and `answer_later` writes;
        what it said before now is handed over here, the rest comes with
        its replies."""
        with self._waiters_lock:
            if drains is not None and self._pending_errors:
                drains.errors.extend(self._pending_errors)
                self._pending_errors.clear()
            alone = not self._waiters
            self._waiters.extend(waiters)
            if alone:
                waiters[0].first_in_line()
        try:
            self._write_raw(data)
        except (OSError, ValueError) as err:
            with self._waiters_lock:
                for waiter in waiters:
                    try:
                        self._waiters.remove(waiter)
                    except ValueError:
                        pass
            raise self._gone() from err

    def _next_event(self, waiter: _Waiter, timeout: float | None) -> tuple[str, Any]:
        if self._wasm is not None:
            return wasm_engine.wait_queue(waiter.events, timeout)
        return waiter.events.get(timeout=timeout)

    def _wait_for(self, waiter: _Waiter, timeout: float, progress: Callable[[dict[str, Any]], None] | None = None) -> Any:
        """The outcome of `waiter`'s request. `timeout`: how long the engine
        may stay silent on it, counted from when it has answered every
        request before this one: the time other threads' requests take is
        not this one's."""
        deadline: float | None = None
        try:
            while True:
                try:
                    # (in line behind others: looks now and then whether the first was left alone)
                    kind, payload = self._next_event(waiter, 5.0 if deadline is None else max(0.0, deadline - time.monotonic()))
                except queue.Empty as err:
                    try:  # (it may have answered just now)
                        kind, payload = waiter.events.get_nowait()
                    except queue.Empty:
                        if deadline is None and not self._first_left_alone(timeout):
                            continue
                        # Kill the timed-out engine so a late reply cannot desync future calls.
                        if self._wasm is not None:
                            self._wasm.dump_trace(f"timeout ({timeout}s) waiting for op={waiter.op!r} batch={waiter.batch} use_marker={waiter.use_marker} needs_drain={waiter.needs_drain}")
                        self.close(0)
                        raise EngineError("the engine did not answer") from err
                if kind == "done":
                    return payload
                if kind == "error":
                    raise payload
                if kind == "first":
                    deadline = payload + timeout
                elif kind == "progress":
                    if deadline is not None:
                        deadline = time.monotonic() + timeout
                    if progress is not None:
                        progress(payload)
        except BaseException:
            waiter.left_at = time.monotonic()  # (means nothing once it is out of the line)
            raise

    def _first_left_alone(self, timeout: float) -> bool:
        """Whether the request first in line was given up by its caller (an
        error in its `progress`, say) longer than `timeout` ago: nothing
        then waits for the engine's answer to it, and a request behind it
        does so in its place."""
        with self._waiters_lock:
            first = self._waiters[0] if self._waiters else None
        return first is not None and first.left_at is not None and time.monotonic() - first.left_at > timeout

    def _ask(self, request: dict[str, Any], timeout: float = 600.0, progress: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
        """Sends one request and returns its reply.

        After fire-and-forget writes (`add`, `answer_later`), a `stats` marker
        is appended so any error lines from those writes are drained cleanly;
        `stats` itself then fails with what the engine said of them, also
        where it said so before this request was made.
        Otherwise a single-reply request waits directly for its own reply or
        error line, avoiding an extra round trip and `/proc/self/statm` read.
        """
        payload = json.dumps(request, separators=(",", ":")) + "\n"
        with self._out:
            needs_drain = self._needs_marker
            use_marker = needs_drain and request["op"] != "stats"
            self._needs_marker = False
            data = (payload + '{"op":"stats"}\n' if use_marker else payload).encode("utf8")
            waiter = _Waiter(request["op"], use_marker, needs_drain)
            self._enqueue(data, [waiter], waiter if needs_drain else None)
        return self._wait_for(waiter, timeout, progress)

    def ask_together(self, requests: Sequence[dict[str, Any]], timeout: float = 60.0) -> list[dict[str, Any] | EngineError]:
        """Sends several requests at once and returns, for each, its reply
        or the EngineError the engine gave for it: one write and one wait for
        all of them (Card Info asks three questions about a card). The engine
        answers each request with one line, in the order of the requests.
        EngineError if an `add` or `answer_later` before them failed."""
        lines = [json.dumps(request, separators=(",", ":")) + "\n" for request in requests]
        lines.append('{"op":"stats"}\n')
        with self._out:
            prefix = ""
            fence: _Waiter | None = None
            if self._needs_marker:
                # what the engine says of earlier writes ends at a `stats` of
                # its own, so that it cannot be taken for a reply of these
                self._needs_marker = False
                prefix = '{"op":"stats"}\n'
                fence = _Waiter("stats", False, True)
            batch = _Waiter("", False, False, batch=len(requests))
            data = (prefix + "".join(lines)).encode("utf8")
            self._enqueue(data, [batch] if fence is None else [fence, batch], fence)
        if fence is not None:
            try:
                self._wait_for(fence, timeout)  # (the batch is answered in any case, to its waiter)
            except BaseException:
                batch.left_at = time.monotonic()
                raise
        return self._wait_for(batch, timeout)

    def add(self, reviews: Iterable[Review], presets: dict[int, int]) -> int:
        """Adds answers to the model state. Reviews must be in time order.

        Does not wait for a request that is being answered: the engine reads
        its input line by line and takes the reviews in after it (an answer
        in the reviewer is not held up by a query in the background). A
        request made after this call finds them in the state."""
        count = 0
        chunk: list[str] = []
        for r in reviews:
            chunk.append(_line(r, presets))
            count += 1
            if len(chunk) >= 20_000:
                self._send(chunk, mark=True)
                chunk = []
        if chunk:
            self._send(chunk, mark=True)
        return count

    def query(self, cards: list[int], now_ms: int, timeout: float = 60.0, fast: bool = False) -> dict[int, float]:
        """The recall predicted now for cards that have a review. `fast`:
        in the engine's fast arithmetic rather than the fork's (the
        WebAssembly engine; see screening.py), within a unit in the last
        place of the exact prediction."""
        if not cards:
            return {}
        request: dict[str, Any] = {"op": "query", "cards": cards, "t": now_ms}
        if fast:
            request["fast"] = True
        reply = self._ask(request, timeout)
        return {cid: p for cid, p in zip(reply["cards"], reply["p_recall"]) if p is not None}

    def stats(self, timeout: float = 600.0) -> dict[str, Any]:
        return self._ask({"op": "stats"}, timeout)

    def save(self, path: str) -> None:
        if self._wasm is None:
            self._ask({"op": "save", "path": path})
            return
        # The engine writes into the worker's memory; the file comes from
        # there. Under a name of its own: a save made from inside another's
        # wait (the Qt main thread) cannot take that one's file.
        self._files += 1
        inside = f"/save-{self._files}.bin"
        self._ask({"op": "save", "path": inside})
        try:
            data = self._wasm.get_file(inside)
        except Exception as err:
            raise EngineError(f"failed to retrieve state file: {err}") from err
        if data is None:
            raise EngineError("the engine wrote no state file")
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.partial"
        try:
            with open(tmp, "wb") as file:
                file.write(data)
            os.replace(tmp, path)
        except OSError as err:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise EngineError(f"cannot write state file: {err}") from err

    def load(self, path: str) -> dict[str, Any]:
        """Reads the state `save` wrote. The reply says how many reviews
        ("reviews") and cards ("cards") it holds."""
        if self._wasm is None:
            return self._ask({"op": "load", "path": path})
        try:
            with open(path, "rb") as file:
                data = file.read()
        except OSError as err:
            raise EngineError(f"cannot read state file: {err}") from err
        self._files += 1
        inside = f"/load-{self._files}.bin"
        try:
            self._wasm.put_file(inside, data)
        except Exception as err:
            raise EngineError(f"failed to transfer state file: {err}") from err
        del data
        try:
            return self._ask({"op": "load", "path": inside})
        finally:
            try:
                self._wasm.del_file(inside)
            except Exception:
                pass

    def reset(self) -> None:
        self._ask({"op": "reset"})

    # --- the second protocol (engine/README.md) ---------------------------------
    #
    # Cards are given as ids, or as dictionaries with "card" and what replaces
    # the engine's own inputs for it: "note", "deck", "preset", "state",
    # "created", "day", "elapsed_days", "elapsed_seconds", "target",
    # "targets", "enforce_grade_order". A card without a review needs "note"
    # and "deck". Recall and intervals are the model's single-precision
    # numbers, widened.

    def hello(self, timeout: float = 60.0) -> dict[str, Any] | None:
        """What the engine is: "protocol", "operations", "model", and whether
        it has a curve ("curve"), a second model ("paired") and an answer-time
        head ("answer_times"). None from an engine of the first protocol."""
        try:
            return self._ask({"op": "hello"}, timeout)
        except EngineError:
            if not self.alive():
                raise
            return None

    def predict(
        self,
        cards: Sequence[int | Mapping[str, Any]],
        now_ms: int,
        target: float | None = None,
        targets: Sequence[float | None] | None = None,
        enforce_grade_order: bool = True,
        timeout: float = 600.0,
    ) -> dict[int, Prediction]:
        """All the model says about cards now (the fork's `predict_many`).

        `target`: the desired retention the intervals are for; `targets`:
        one for each answer (Again, Hard, Good, Easy). Cards the engine
        cannot place are left out."""
        if not cards:
            return {}
        request: dict[str, Any] = {"op": "predict", "cards": list(cards), "t": now_ms, "enforce_grade_order": enforce_grade_order}
        if targets is not None:
            request["targets"] = list(targets)
        elif target is not None:
            request["target"] = target
        reply = self._ask(request, timeout)
        out: dict[int, Prediction] = {}
        for index, card in enumerate(reply["cards"]):
            if reply["buttons"][index] is not None:
                out[card] = Prediction(
                    reply["p_recall"][index],
                    reply["curve_recall"][index],
                    tuple(reply["buttons"][index]),
                    reply["interval"][index],
                    reply["s90"][index],
                    tuple(reply["intervals"][index]),
                    tuple(reply["s90s"][index]),
                )
        return out

    def capabilities(self) -> frozenset[str]:
        """What the engine announces in `hello` beyond its requests (none
        from an engine built before `capabilities`, or of the first
        protocol). Asked once."""
        known = self._capabilities
        if known is None:
            hello = self.hello()
            known = frozenset((hello or {}).get("capabilities") or ())
            self._capabilities = known
        return known

    def current(
        self,
        cards: Sequence[int | Mapping[str, Any]],
        now_ms: int,
        target: float | None = None,
        enforce_grade_order: bool = True,
        timeout: float = 600.0,
    ) -> dict[int, Current]:
        """Curve recall, interval and S90 now: the numbers `predict` gives
        for them. An engine with `predict_fields` works them out from the
        question alone; another is asked the full `predict`. Cards the
        engine cannot place are left out."""
        if not cards:
            return {}
        if PREDICT_FIELDS not in self.capabilities():
            return {card: Current(p.curve_recall, p.interval, p.s90) for card, p in self.predict(cards, now_ms, target=target, enforce_grade_order=enforce_grade_order, timeout=timeout).items()}
        request: dict[str, Any] = {"op": "predict", "cards": list(cards), "t": now_ms, "enforce_grade_order": enforce_grade_order, "fields": list(Current._fields)}
        if target is not None:
            request["target"] = target
        reply = self._ask(request, timeout)
        curve, interval, s90 = reply["curve_recall"], reply["interval"], reply["s90"]
        return {card: Current(curve[index], interval[index], s90[index]) for index, card in enumerate(reply["cards"]) if reply["placed"][index]}

    def recall_after_answers(self, cards: Sequence[int | Mapping[str, Any]], now_ms: int, offsets: Sequence[int] = (0, 600), timeout: float = 600.0) -> dict[int, list[list[float | None]]]:
        """A card's recall after each answer given now, `offsets` seconds
        later: for each card four rows (Again, Hard, Good, Easy) with a value
        for each offset. The state is not changed."""
        if not cards:
            return {}
        reply = self._ask({"op": "after", "cards": list(cards), "t": now_ms, "offsets": list(offsets)}, timeout)
        return {card: rows for card, rows in zip(reply["cards"], reply["p_recall"]) if rows is not None}

    def answer_times(self, cards: Sequence[int | Mapping[str, Any]], now_ms: int, timeout: float = 600.0) -> dict[int, AnswerTimes]:
        """How long the answer to a card will take (the fork's
        `predict_answer_times`; a model with an answer-time head only). No
        entry for a card last answered today, as in the fork."""
        if not cards:
            return {}
        reply = self._ask({"op": "answer_times", "cards": list(cards), "t": now_ms}, timeout)
        out: dict[int, AnswerTimes] = {}
        for index, card in enumerate(reply["cards"]):
            if reply["seconds"][index] is not None:
                out[card] = AnswerTimes(tuple(reply["seconds"][index]), tuple(reply["fast"][index]), reply["expected"][index], tuple(reply["buttons"][index]))
        return out

    def answer_time_features(self, cards: Sequence[int], timeout: float = 600.0) -> dict[int, list[float]]:
        """The 26 numbers the answer-time head reads of the history, for each
        card (the fork's `rwkv_answer_time_history_features`)."""
        reply = self._ask({"op": "answer_time_features", "cards": list(cards)}, timeout)
        return dict(zip(reply["cards"], reply["features"]))

    def set_answer_history(self, history: Iterable[tuple[int, int, int]], timeout: float = 600.0) -> None:
        """Card, rating and milliseconds of every review the engine has, in
        order: for a state read from a file that did not hold them
        (`stats()["times_complete"]` is false then)."""
        self._ask({"op": "answer_history", "history": [list(row) for row in history]}, timeout)

    def answer(
        self,
        reviews: Iterable[Review],
        presets: dict[int, int],
        undo: bool = True,
        record: str = "none",
        queries: Sequence[Mapping[str, int | None]] | None = None,
        timeout: float = 600.0,
    ) -> Answered:
        """Adds answers and waits until they are in the state.

        With `undo` each can be taken back with `undo()`. `record`: "before"
        (what the model predicted for each review before its answer, as a
        replay of the history records it), "after" (right after it), or
        "query_before" / "query_after" with `queries`: for each review the
        "day", "elapsed_days" and "elapsed_seconds" of a question about its
        card, asked before or after the answer."""
        rows = [_review(r, presets) for r in reviews]
        if queries is not None:
            for row, query in zip(rows, queries):
                row["query"] = dict(query)
        reply = self._ask({"op": "answer", "reviews": rows, "undo": undo, "record": record}, timeout)
        return Answered(reply["ids"], reply.get("p_recall"), reply["frames"])

    def answer_later(self, reviews: Sequence[Review], presets: dict[int, int], told: Callable[[Answered], None], record: str = "before") -> None:
        """`answer` without waiting for it: the reviews are added as `add`
        adds them (up to 8 one by one, kept for `undo`), and `told` is given
        the reply on the thread that reads the engine's replies. Requests
        made after this call find the reviews in the state. The reply is
        known by its review ids, which must not be given again meanwhile."""
        rows = [_review(r, presets) for r in reviews]
        key = tuple(int(r.id) for r in reviews)
        self._later[key] = lambda reply: told(Answered(reply["ids"], reply.get("p_recall"), reply["frames"]))
        try:
            self._send([json.dumps({"op": "answer", "reviews": rows, "undo": True, "record": record}, separators=(",", ":")) + "\n"], mark=True)
        except EngineError:
            self._later.pop(key, None)
            raise

    def undo(self, ids: Sequence[int] | None = None, count: int | None = None, timeout: float = 60.0) -> list[int]:
        """Takes back the last answers: those with the review ids `ids`, or
        the last `count`. EngineError, and nothing changed, if they are not
        the last ones given or the engine no longer keeps them (a replay, a
        state read from a file, more answers since than it keeps)."""
        request: dict[str, Any] = {"op": "undo"}
        if ids is not None:
            request["ids"] = list(ids)
        elif count is not None:
            request["count"] = count
        return self._ask(request, timeout)["undone"]

    def checkpoint(self, path: str, full: bool | None = None, durable: bool = True, timeout: float = 600.0) -> dict[str, Any]:
        """Writes the state to `path`: all of it the first time, afterwards
        what changed since the last checkpoint there (`full`: all of it
        now). A file of another model or start of day is replaced."""
        request: dict[str, Any] = {"op": "checkpoint", "path": path, "durable": durable}
        if full is not None:
            request["full"] = full
        return self._ask(request, timeout)

    def restore(self, path: str, timeout: float = 600.0) -> dict[str, Any]:
        """Reads the state `checkpoint` wrote. EngineError if the file is not
        there, is of another model or start of day, or was not written to the
        end: the state is then to be built from the history."""
        return self._ask({"op": "restore", "path": path}, timeout)

    def cancel(self) -> None:
        """Stops the long request another thread is waiting for (a workload,
        `history_predictions`): it ends with an EngineError there. So do
        requests made before this call that the engine has not come to yet;
        those made after it are not touched."""
        if self._wasm is not None:
            self._wasm.request_cancel()
            return
        self._send(['{"op":"cancel"}\n'])

    def history_predictions(self, reviews: Iterable[Review], presets: dict[int, int], progress: Callable[[dict[str, Any]], None] | None = None, timeout: float = 600.0) -> dict[int, float]:
        """What the model predicts before each of `reviews`, replayed from
        nothing beside the state held, which stays as it is (the fork's
        `forecast_history_predictions`)."""
        reply = self._ask({"op": "history_predictions", "reviews": [_review(r, presets) for r in reviews]}, timeout, progress)
        return {review_id: p for review_id, p in zip(reply["ids"], reply["p_recall"]) if p is not None}

    def _workload(self, op: str, cards: Sequence[int | Mapping[str, Any]], now_ms: int, settings: dict[str, Any], progress: Callable[[dict[str, Any]], None] | None, timeout: float) -> dict[str, Any]:
        return self._ask({"op": op, "cards": list(cards), "t": now_ms, **settings}, timeout, progress)

    def simulate_workload(self, cards: Sequence[int | Mapping[str, Any]], now_ms: int, progress: Callable[[dict[str, Any]], None] | None = None, timeout: float = 600.0, **settings: Any) -> dict[str, Any]:
        """The fork's desired-retention simulation (`simulate_workload_from_warm_up`).

        Cards carry "ivl", "factor", "reps", "lapses". Settings: min_dr,
        max_dr, step, days, review_limit, new_limit,
        new_cards_ignore_review_limit, max_interval, review_order,
        suspend_after_lapses, state_update_interval, grade_seconds,
        bucket_probabilities. The reply has "points": for each retention
        (percent) memorized, weighted memorized, cost and reviews."""
        return self._workload("simulate_workload", cards, now_ms, settings, progress, timeout)

    def compare_workloads(self, cards: Sequence[int | Mapping[str, Any]], now_ms: int, progress: Callable[[dict[str, Any]], None] | None = None, timeout: float = 600.0, **settings: Any) -> dict[str, Any]:
        """The fork's comparison of RWKV-Curve with FSRS on a simulated
        learner (`compare_workloads_from_warm_up`). Cards also carry
        "due_day", "fsrs_memory", "fsrs_parameters", "historical_retention";
        settings as `simulate_workload` without state_update_interval, and
        learner, scenario, repetitions, output_scale, background."""
        return self._workload("compare_workloads", cards, now_ms, settings, progress, timeout)

    def forecast_workload(self, cards: Sequence[int | Mapping[str, Any]], now_ms: int, progress: Callable[[dict[str, Any]], None] | None = None, timeout: float = 600.0, **settings: Any) -> dict[str, Any]:
        """The fork's forecast of the coming days (`forecast_workload_from_warm_up`).
        Cards also carry "due_day", "group", "desired_retention",
        "scheduler"; settings: days, paths, seed, groups,
        default_review_limit, default_new_limit, and those of
        `simulate_workload` that are not about retention."""
        return self._workload("forecast_workload", cards, now_ms, settings, progress, timeout)

    def forecast_instant_workload(self, cards: Sequence[int | Mapping[str, Any]], now_ms: int, progress: Callable[[dict[str, Any]], None] | None = None, timeout: float = 600.0, **settings: Any) -> dict[str, Any]:
        """The fork's forecast for RWKV-Instant (`forecast_instant_workload_from_warm_up`);
        its settings are listed in engine/README.md."""
        return self._workload("forecast_instant_workload", cards, now_ms, settings, progress, timeout)

    def alive(self) -> bool:
        if self._wasm is not None:
            return self._wasm.alive()
        assert self._proc is not None
        return self._proc.poll() is None

    def close(self, wait: float = 5.0) -> None:
        """Stops the engine. `wait`: how long it may take to finish by
        itself (0: stop it now, whatever it is doing)."""
        if self._wasm is not None:
            self._wasm.close(wait)
            return
        assert self._proc is not None
        try:
            if wait <= 0:
                self._proc.kill()
            with self._out:
                if self._proc.stdin:
                    self._proc.stdin.close()
            self._proc.wait(timeout=max(wait, 5.0))
        except Exception:
            self._proc.kill()
            try:
                self._proc.wait(timeout=5.0)
            except Exception:
                pass
        if self._log is not subprocess.DEVNULL:
            self._log.close()

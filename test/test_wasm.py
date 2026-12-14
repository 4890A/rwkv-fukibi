"""The WebAssembly engine against the engine as a program, without Qt.

    python test_wasm.py [part ...]     parts: hello parity ordering long replays lost
    python test_wasm.py memory         an engine that runs out of memory (fills 4 GiB: only when named)

Needs `pip install anki`, Node 22 or later (`node` on the PATH, or $NODE),
and the engines folder with rwkv-sim-wasm.wasm (see common.py). Exits
non-zero on the first failed check.

The add-on's `Engine` runs once as the program and once as WebAssembly, and
is asked the same. In place of the hidden web view Node runs the page's and
the worker's own scripts (wasm_node_host.mjs): the engine, the files the
worker keeps for it and the server between the two are the add-on's.
"""

from __future__ import annotations

import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import common  # noqa: E402

NODE = os.environ.get("NODE") or shutil.which("node")
if NODE is None:
    sys.exit("no node on the PATH: Node 22 or later runs the WebAssembly engine for this test ($NODE names another)")

WORK = tempfile.mkdtemp(prefix="rwkv-wasm-test-")
TIDY = common.keep_logs_on_exit(WORK)
sys.path.insert(0, os.path.dirname(common.assemble(WORK)))

from rwkv_review import engine, models, wasm_engine  # noqa: E402

if engine.wasm_path() is None:
    sys.exit(f"no rwkv-sim-wasm.wasm in {common.engines_dir()}: build it with engine/build.sh wasm32-wasip1 and copy engine/wasm/target/wasm32-wasip1/release/rwkv_sim_wasm.wasm there under that name")
from rwkv_review.engine import EngineError  # noqa: E402
from rwkv_review.history import Review  # noqa: E402

DAY = 86_400
DAY0 = 1_764_547_200 - 4 * 3600
PRESETS = {1: 1, 2: 1, 3: 2}
# How far the WebAssembly engine's answers may be from the program's, by the
# state's precision: of a recall (0 to 1), and of an answer time in seconds.
# The two run the same model on different arithmetic: the program's kernels
# are written for the CPU's vectors and fused multiply-add, WebAssembly runs
# the plain ones, and a sum comes out different in its last bits. The exact
# state carries that through as it is; a compact one rounds its numbers to a
# few bits after every review, and a last bit now and then decides which way.
# What was measured is in docs/TECHNICAL.md ("The WebAssembly engine"):
# 4e-7 for the exact state, up to 9e-3 for the compact ones. The bounds here
# leave room.
TOLERANCE = {"f32": 1e-5, "int8": 5e-3, "compact_lowrank": 3e-2, "compact_cards_int4": 3e-2}
SECONDS = {"f32": 1e-3, "int8": 0.5, "compact_lowrank": 0.5, "compact_cards_int4": 0.5}
checks = 0
measured: dict[str, float] = {}
hosts: list[subprocess.Popen] = []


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
    started = time.monotonic()
    while time.monotonic() - started < seconds:
        if condition():
            return time.monotonic() - started
        time.sleep(0.02)
    return None


without: list[str] = []  # what the next "web view" lacks: "without-wasm", "without-simd"


def launch() -> None:
    """In place of the web view: Node with the page's address."""
    host = wasm_engine._HOST
    url = f"http://127.0.0.1:{host.port}/t/{host.token}/host.html"
    hosts.append(subprocess.Popen([NODE, os.path.join(HERE, "wasm_node_host.mjs"), url, *without], stdin=subprocess.PIPE))


wasm_engine._HOST._launch_webview = launch  # type: ignore[method-assign]


def start(how: str, model: str = "sm113", precision: str = "f32", **more) -> engine.Engine:
    os.environ["RWKV_USE_WASM"] = "1" if how == engine.WASM else "0"
    made = engine.Engine(model, precision, DAY0, log_path=os.path.join(WORK, f"{how}.log"), run_dir=WORK, **more)
    check(made.mode == how, f"an engine as {how}")
    return made


def history(cards: int, each: int, seed: int = 7) -> list[Review]:
    """A made-up history: `cards` cards with `each` reviews, at intervals
    that grow to two months, in time order. It spans about two years."""
    rng = random.Random(seed)
    start_ms = (DAY0 + 10 * DAY) * 1000
    rows = []
    for index in range(cards):
        card = start_ms + index * 1000 + 7
        at = card + 60_000 + rng.randrange(20 * DAY * 1000)
        interval = 1.0
        for nth in range(each):
            roll = rng.random()
            rating = (1 if roll < 0.3 else 3) if nth == 0 else 1 if roll < 0.12 else 2 if roll < 0.25 else 3 if roll < 0.9 else 4
            kind = 0 if nth == 0 else 1 if interval < 1 else 2  # new, learning, review
            rows.append([at, card, card - 3, 1 + index % 3, rating, 1500 + rng.randrange(12_000), kind])
            interval = 0.01 if rating == 1 else min(60.0, max(1.0, interval) * (1.3 if rating == 2 else 2.4 if rating == 3 else 3.5))
            at += int(interval * DAY * 1000 * (0.8 + 0.5 * rng.random())) + 1000
    rows.sort(key=lambda row: (row[0], row[1]))
    for index in range(1, len(rows)):  # (a review's id is its time, and no two are the same)
        if rows[index][0] <= rows[index - 1][0]:
            rows[index][0] = rows[index - 1][0] + 1
    return [Review(*row) for row in rows]


def apart(a, b) -> float:
    """The largest difference between the numbers of two replies of the same shape; infinite if the shapes differ."""
    if isinstance(a, bool) or isinstance(b, bool) or a is None or b is None or isinstance(a, str) or isinstance(b, str):
        return 0.0 if a == b else float("inf")
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b)
    if isinstance(a, dict) and isinstance(b, dict):
        return max((apart(a[key], b[key]) for key in a), default=0.0) if set(a) == set(b) else float("inf")
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return max((apart(x, y) for x, y in zip(a, b)), default=0.0) if len(a) == len(b) else float("inf")
    return float("inf")


def plain(reply: dict) -> dict:
    """A reply without what differs from run to run: the time it took and the memory in use."""
    return {key: value for key, value in reply.items() if key not in ("memory", "memory_grows") and not (key == "seconds" and isinstance(value, (int, float)))}


def off_by(theirs: dict, ours: dict, precision: str) -> tuple[float, float, bool]:
    """How far two replies are apart, in their recalls and in their answer
    times, and whether both are within what the state's precision allows."""
    times = ("seconds", "expected")  # of `answer_times`
    a, b = plain(theirs), plain(ours)
    if set(a) != set(b):
        return float("inf"), float("inf"), False
    recall = max((apart(a[key], b[key]) for key in a if key not in times), default=0.0)
    seconds = max((apart(a[key], b[key]) for key in a if key in times), default=0.0)
    return recall, seconds, recall <= TOLERANCE[precision] and seconds <= SECONDS[precision]


# --- what the two engines say they are ------------------------------------------------------


def hello() -> None:
    native, wasm = start(engine.NATIVE), start(engine.WASM)
    theirs, ours = native.hello(), wasm.hello()
    check(theirs is not None and ours is not None and ours["version"] == theirs["version"] and ours["protocol"] == theirs["protocol"], f"the WebAssembly engine says it is the program's version ({ours and ours.get('version')}, {theirs and theirs.get('version')})")
    assert theirs is not None and ours is not None
    missing = set(theirs["operations"]) - set(ours["operations"])
    check(missing == {"checkpoint", "restore", "forecast_instant_workload"} and set(ours["operations"]) <= set(theirs["operations"]), f"and names the requests it answers: the program's, without the three it has not ({sorted(missing)})")
    check(plain(ours) == {**plain(theirs), "operations": ours["operations"]}, "the rest of `hello` is the same")
    for op in sorted(missing):
        why = refused(lambda: wasm._ask({"op": op, "path": os.path.join(WORK, "x")}))
        check("not available in the WebAssembly engine" in why, f"{op}: refused in so many words ({why!r})")
    kept = os.path.join(WORK, "not-a-checkpoint")
    with open(kept, "w") as file:
        file.write("someone's file")
    check("not available" in refused(lambda: wasm.checkpoint(kept)) and "not available" in refused(lambda: wasm.restore(kept)), "`checkpoint` and `restore` by their methods as well")
    with open(kept) as file:
        check(file.read() == "someone's file", "the file named is left as it was")
    check("nonsense" in refused(lambda: wasm._ask({"op": "nonsense"})) and "nonsense" in refused(lambda: native._ask({"op": "nonsense"})), "a request neither knows is refused by both")
    check(wasm.stats()["reviews"] == 0 and wasm.alive(), "and the engine goes on")
    held = wasm.stats().get("memory")
    check(isinstance(held, int) and held > 0 and held % 65_536 == 0, f"`stats` tells the memory the WebAssembly engine holds ({held})")
    why = refused(lambda: start(engine.WASM, precision="float128"))
    check("float128" in why or "precision" in why, f"an engine that cannot start says why ({why!r})")
    native.close()
    wasm.close()
    check(not wasm.alive() and "stopped" in refused(wasm.stats), "closed")


# --- the same answers --------------------------------------------------------------------


def parity(reviews: list[Review]) -> None:
    cards = sorted({r.card for r in reviews})
    now = reviews[-1].id + 3 * DAY * 1000
    for precision in models.PRECISIONS:
        native, wasm = start(engine.NATIVE, precision=precision), start(engine.WASM, precision=precision)
        for one in (native, wasm):
            one.add(reviews, PRESETS)
        theirs, ours = native.stats(), wasm.stats()
        if precision == "f32":
            # (the exact state: megabytes of it. By 64 KiB at a time, as the allocator asks, it would be hundreds of growths.)
            check(0 < ours["memory_grows"] <= 30 and "memory_grows" not in theirs, f"the WebAssembly engine's memory grew in large steps ({ours['memory_grows']} growths to {ours['memory'] >> 20} MiB)")
        check(all(ours[key] == theirs[key] for key in ("reviews", "cards", "last_review", "times_complete")) and ours["reviews"] == len(reviews), f"{precision}: the same history in both")
        asked = [{"card": c, "note": c - 3, "deck": 1, "preset": 1} for c in cards]
        requests = [
            {"op": "query", "cards": cards, "t": now},
            {"op": "predict", "cards": asked[:60], "t": now, "target": 0.9},
            {"op": "after", "cards": asked[:60], "t": now, "offsets": [0, 600]},
            {"op": "answer_times", "cards": asked[:60], "t": now},
            {"op": "answer_time_features", "cards": cards[:60]},
        ]
        worst = worst_seconds = 0.0
        for request in requests:
            off, seconds, within = off_by(native._ask(request), wasm._ask(request), precision)
            check(within, f"{precision}: `{request['op']}` as the program answers it (recall off by {off:.2e}, allowed {TOLERANCE[precision]:.0e}; answer times by {seconds:.2e} s, allowed {SECONDS[precision]})")
            worst, worst_seconds = max(worst, off), max(worst_seconds, seconds)
        recall = native.query(cards, now)
        check(len(recall) == len(cards) and 0.05 < sum(recall.values()) / len(recall) < 0.99, "(recall of every card, neither all forgotten nor all known)")
        measured[precision] = worst
        measured[precision + " answer time, s"] = worst_seconds

        # a state saved by one is read by the other
        ours_path, theirs_path = os.path.join(WORK, f"{precision}.wasm.state"), os.path.join(WORK, f"{precision}.native.state")
        wasm.save(ours_path)
        native.save(theirs_path)
        check(os.path.getsize(ours_path) == os.path.getsize(theirs_path) > 1000, f"{precision}: a saved state of the same size")
        before = wasm.query(cards, now)
        for one, path, whose in ((native, ours_path, "the WebAssembly engine's"), (wasm, theirs_path, "the program's")):
            one.reset()
            loaded = one.load(path)
            check(loaded["reviews"] == len(reviews) and loaded["cards"] == len(cards), f"{precision}: {whose} state read by the other, which says what it holds")
        check(apart(native.query(cards, now), before) <= 1e-6, f"{precision}: the program asked on the WebAssembly engine's state answers as that engine did")
        check(apart(wasm.query(cards, now), recall) <= 1e-6, f"{precision}: and the WebAssembly engine on the program's state as the program did")
        wasm.save(ours_path)
        with open(ours_path, "rb") as mine, open(theirs_path, "rb") as other:
            check(mine.read() == other.read(), f"{precision}: saved again, the program's state is the same file")
        native.close()
        wasm.close()
    # Two models side by side (RWKV-Curve's and RWKV-Instant's): each state
    # holds both models' parts. The WebAssembly engine writes its states out
    # one at a time rather than from the fork's copy of all of them.
    for precision in ("compact_lowrank", "f32"):
        native, wasm = (start(how, model="sm118", precision=precision, instant_model="sm113") for how in (engine.NATIVE, engine.WASM))
        for one in (native, wasm):
            one.add(reviews[:4000], PRESETS)
        some = sorted({r.card for r in reviews[:4000]})
        ours_path, theirs_path = os.path.join(WORK, f"pair.{precision}.wasm.state"), os.path.join(WORK, f"pair.{precision}.native.state")
        wasm.save(ours_path)
        native.save(theirs_path)
        before, recall = wasm.query(some, now), native.query(some, now)
        check(os.path.getsize(ours_path) == os.path.getsize(theirs_path) > 1000 and apart(before, recall) <= TOLERANCE[precision], f"two models, {precision}: a saved state of the same size, the same answers")
        native.reset()
        native.load(ours_path)
        check(apart(native.query(some, now), before) <= 1e-6, f"two models, {precision}: the program asked on the WebAssembly engine's state answers as that engine did")
        wasm.reset()
        wasm.load(theirs_path)
        wasm.save(ours_path)
        with open(ours_path, "rb") as mine, open(theirs_path, "rb") as other:
            check(mine.read() == other.read(), f"two models, {precision}: the program's state, read and saved again by the WebAssembly engine, is the same file")
        native.close()
        wasm.close()
    print("largest difference from the program: " + ", ".join(f"{what} {off:.1e}" for what, off in measured.items()))


# --- the replies in the order of the requests ------------------------------------------------


def ordering(reviews: list[Review]) -> None:
    cards = sorted({r.card for r in reviews})
    card = {"card": cards[0], "note": cards[0] - 3, "deck": 1, "preset": 1}
    now = reviews[-1].id + 3 * DAY * 1000
    said: dict[str, list] = {}
    for how in (engine.NATIVE, engine.WASM):
        one = start(how, precision="compact_lowrank")
        one.add(reviews, PRESETS)
        answer = {"id": now, "card": cards[0], "note": cards[0] - 3, "deck": 1, "preset": 1, "t": now, "rating": 3, "ms": 4000, "kind": "review"}
        # what Card Info asks about a card that was just answered, in one write
        batch = [
            {"op": "answer", "reviews": [answer], "undo": True, "record": "before"},
            {"op": "predict", "cards": [card], "t": now + 1000, "target": 0.9},
            {"op": "after", "cards": [card], "t": now + 1000, "offsets": [0, 600]},
            {"op": "answer_times", "cards": [card], "t": now + 1000},
            {"op": "undo", "ids": [now]},
        ]
        replies = one.ask_together(batch)
        ops = [reply.get("op") if isinstance(reply, dict) else f"error: {reply}" for reply in replies]
        check(ops == ["answer", "predict", "after", "answer_times", "undo"], f"{how}: requests made together are answered in their order ({ops})")
        said[how] = [plain(reply) for reply in replies if isinstance(reply, dict)]
        # after an `add` nothing waited for: a `stats` of the engine's own comes first
        one.add([Review(now + 5000, cards[1], cards[1] - 3, 1, 3, 3000, 2)], PRESETS)
        second = {"card": cards[1], "note": cards[1] - 3, "deck": 1, "preset": 1}
        replies = one.ask_together([{"op": "predict", "cards": [second], "t": now + 9000, "target": 0.9}, {"op": "after", "cards": [second], "t": now + 9000, "offsets": [0, 600]}])
        ops = [reply.get("op") if isinstance(reply, dict) else f"error: {reply}" for reply in replies]
        check(ops == ["predict", "after"] and replies[0]["cards"] == [cards[1]], f"{how}: also right after an `add` ({ops})")
        # an error among them stays in its place, and the long batch of a deck's cards in order
        replies = one.ask_together([{"op": "query", "cards": cards[:5], "t": now}, {"op": "undo", "ids": [1]}, {"op": "nonsense"}, {"op": "query", "cards": cards[5:9], "t": now}])
        shape = ["error" if isinstance(reply, EngineError) else reply["op"] for reply in replies]
        check(shape == ["query", "error", "error", "query"] and replies[3]["cards"] == cards[5:9], f"{how}: a refused request has its error where its reply would be ({shape})")
        many = one.ask_together([{"op": "query", "cards": [c], "t": now} for c in cards[:200]])
        check([reply["cards"] for reply in many] == [[c] for c in cards[:200]], f"{how}: two hundred requests, two hundred replies in order")
        # from several threads at once
        got: dict[int, dict] = {}

        def ask(index: int) -> None:
            for _ in range(20):
                got[index] = one.query([cards[index]], now)

        threads = [threading.Thread(target=ask, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        check(all(list(got[index]) == [cards[index]] for index in range(8)), f"{how}: threads that ask at once each get their own answer")
        one.close()
    check(all(off_by(a, b, "compact_lowrank")[2] for a, b in zip(said[engine.NATIVE], said[engine.WASM])), "and the two engines' answers to the batch agree")


# --- long requests: progress while they run, and stopping them ---------------------------------


def long_requests(reviews: list[Review]) -> None:
    cards = sorted({r.card for r in reviews})
    now = reviews[-1].id + 3 * DAY * 1000
    some = [{"card": c, "note": c - 3, "deck": 1, "preset": 1, "ivl": 20, "factor": 2500, "reps": 6, "lapses": 1, "due_day": index % 9, "group": 1} for index, c in enumerate(cards[:120])]
    settings = dict(min_dr=70, max_dr=95, step=5, days=200, review_limit=200, new_limit=10, max_interval=36_500, grade_seconds=[12.0, 9.0, 7.0, 5.0], bucket_probabilities=[[bucket, 0.0, 0.1, 0.8, 0.1] for bucket in range(0, 101, 10)])
    results = {}
    for how in (engine.NATIVE, engine.WASM):
        # A model with RWKV-Curve's head: the workloads are its. The exact state:
        # a simulation draws its answers from the model's recall, and with a
        # compact state a recall that is off in its third digit now and then
        # draws another answer, after which the simulated learner goes
        # another way (the program's own results differ as much between two
        # precisions). With the exact state the two engines simulate the same.
        one = start(how, model="sm118", precision="f32")
        one.add(reviews, PRESETS)
        one.stats()
        seen: list[tuple[float, int, int]] = []
        started = time.monotonic()
        result = one.simulate_workload(some, now, progress=lambda line: seen.append((time.monotonic() - started, line["current"], line["total"])), **settings)
        took = time.monotonic() - started
        results[how] = result
        check([point[0] for point in result["points"]] == [70, 75, 80, 85, 90, 95], f"{how}: a retention simulation of six targets")
        steps = sorted({current for _, current, _ in seen})
        middle = [at for at, current, total in seen if 0 < current < total]
        # (the engine tells at most ten times a second)
        check(len(steps) >= 3 and steps[0] == 0 and seen[-1][1] == seen[-1][2] == 7, f"{how}: told of its progress, to the end ({steps})")
        check(len(middle) >= 1 and took - middle[0] > 0.1 * took, f"{how}: while it runs, not all at the end ({[round(at, 2) for at in middle]} of {took:.2f} s)")
        print(f"{how}: a simulation of six targets in {took:.2f} s, progress at {[round(at, 2) for at, _, _ in seen]}")

        # stopped on the way: `cancel` is heard where the simulation next tells of its progress
        seen.clear()
        started = time.monotonic()

        def stop(line: dict) -> None:
            seen.append((time.monotonic() - started, line["current"], line["total"]))
            if len(seen) == 2:
                one.cancel()

        why = refused(lambda: one.simulate_workload(some, now, progress=stop, **settings))
        check("cancel" in why.lower(), f"{how}: `cancel` ends the simulation ({why!r} after {time.monotonic() - started:.2f} s)")
        check(len(seen) <= 3 and seen[-1][1] < seen[-1][2], f"{how}: at its next step, not at its end ({[(round(at, 2), current) for at, current, _ in seen]})")
        check(one.alive() and one.stats()["reviews"] == len(reviews), f"{how}: the engine goes on")
        again = one.simulate_workload(some, now, **settings)
        check(again == result, f"{how}: and the next simulation is not stopped by the last one's `cancel`")

        if how == engine.WASM:
            # In the middle of a job. (The program stops a sweep between two
            # jobs and lets those under way end, a few at once; here a job is
            # alone and can take minutes, so it asks at every day it simulates.)
            ended: dict[str, object] = {}

            def long_one() -> None:
                ended["why"] = refused(lambda: one.simulate_workload(some, now, **{**settings, "min_dr": 95, "max_dr": 95, "days": 36_500}))
                ended["at"] = time.monotonic()

            thread = threading.Thread(target=long_one)
            thread.start()
            time.sleep(1.0)
            check(thread.is_alive(), "(a job of a simulation under way)")
            asked = time.monotonic()
            one.cancel()
            thread.join(60)
            check("cancel" in str(ended.get("why")).lower() and float(ended["at"]) - asked < 3.0, f"{how}: `cancel` in the middle of a job ends it there ({ended.get('why')!r}, {float(ended['at']) - asked:.2f} s later)")
            check(one.alive() and one.simulate_workload(some, now, **settings) == result, f"{how}: the engine goes on, and simulates as before")

        # an engine closed in the middle of a request (how the add-on stops a simulation: its engine is a copy)
        out: dict[str, object] = {}

        def run() -> None:
            out["why"] = refused(lambda: one.simulate_workload(some, now, **{**settings, "days": 3650, "step": 1}))
            out["at"] = time.monotonic()

        thread = threading.Thread(target=run)
        thread.start()
        time.sleep(0.5)
        closed = time.monotonic()
        one.close(0)
        thread.join(30)
        check("stopped" in str(out.get("why")) and float(out["at"]) - closed < 2.0 and not one.alive(), f"{how}: closed in the middle of a simulation, the request ends at once ({out.get('why')!r})")
        one = start(how, model="sm118", precision="f32")
        one.add(reviews, PRESETS)

        # the other two sweeps
        forecast = one.forecast_workload(some, now, days=14, paths=6, seed=3, default_review_limit=200, default_new_limit=10, max_interval=36_500, grade_seconds=settings["grade_seconds"], bucket_probabilities=settings["bucket_probabilities"])
        lines: list[int] = []
        compared = one.compare_workloads(some, now, progress=lambda line: lines.append(line["current"]), min_dr=80, max_dr=90, step=10, days=20, review_limit=200.0, new_limit=10.0, max_interval=36_500, learner="rwkv", grade_seconds=settings["grade_seconds"], bucket_probabilities=settings["bucket_probabilities"])
        results[how + " forecast"], results[how + " compared"] = forecast, compared
        check(len(set(lines)) >= 3, f"{how}: the comparison tells of its progress ({sorted(set(lines))})")

        # a replay that is asked for the predictions of part of the history
        tail = reviews[-400:]
        fresh = start(how, model="sm118", precision="f32")
        fresh.add(reviews[:-400], PRESETS)
        told: list[dict] = []
        predicted = fresh.history_predictions(tail, PRESETS, progress=told.append)
        results[how + " history"] = predicted
        check(len(predicted) > 300 and set(predicted) <= {r.id for r in tail}, f"{how}: predictions before each of the last reviews")
        fresh.close()
        one.close()
    theirs, ours = results[engine.NATIVE], results[engine.WASM]
    check([point[4] for point in ours["points"]] == [point[4] for point in theirs["points"]] and apart(plain(theirs), plain(ours)) <= 1e-3 * max(point[3] for point in theirs["points"]), f"the two engines simulate the same: as many reviews for every target ({[point[4] for point in ours['points']]})")
    for what in ("forecast", "compared"):
        theirs, ours = plain(results[f"{engine.NATIVE} {what}"]), plain(results[f"{engine.WASM} {what}"])
        check(apart(theirs, ours) <= 1e-2, f"{what}: the same from both (off by {apart(theirs, ours):.2e})")
    off = apart(results[engine.NATIVE + " history"], results[engine.WASM + " history"])
    check(off <= TOLERANCE["f32"], f"the predictions of the replayed part agree (off by {off:.2e})")


def replays(reviews: list[Review], many: list[Review]) -> None:
    """The two replays of a history in an engine of their own: the memorised
    history of `reviews`, and the predictions before each of `many`
    (more than the engine takes in at once)."""
    day_of = lambda r: (r.id // 1000 - DAY0) // DAY  # noqa: E731
    last_day = day_of(reviews[-1])
    out = {}
    for how in (engine.NATIVE, engine.WASM):
        os.environ["RWKV_USE_WASM"] = "1" if how == engine.WASM else "0"
        handed: list[int] = []
        told: list[dict] = []
        memorised = engine.memorised_history(reviews, PRESETS, "sm113", "compact_lowrank", DAY0, WORK, last_day, progress=handed.append, told=told.append)
        check(memorised.complete and memorised.last_day == last_day and set(memorised.cards) == {r.card for r in reviews}, f"{how}: the memorised history, a value a day for every card")
        out[how] = memorised
        calls = [0]

        def after_a_while() -> bool:
            calls[0] += 1
            return calls[0] > 3

        started = time.monotonic()
        halted = engine.memorised_history(reviews, PRESETS, "sm113", "compact_lowrank", DAY0, WORK, last_day, cancelled=after_a_while)
        check(not halted.complete and halted.completed_through_day < last_day, f"{how}: stopped on the way, it has what was complete and says so (through day {halted.completed_through_day} of {last_day}, {time.monotonic() - started:.2f} s)")
        stop = threading.Event()
        threading.Timer(0.6, stop.set).start()
        halted = engine.memorised_history(reviews, PRESETS, "sm113", "compact_lowrank", DAY0, WORK, last_day + 3000, cancelled=stop.is_set)
        check(not halted.complete, f"{how}: also while it asks about the days after the last review")

        handed.clear()
        replayed = engine.predictions_before_each_review(many, PRESETS, "sm113", "compact_lowrank", DAY0, WORK, progress=handed.append)
        check(len(replayed) > 0.9 * len(many) and set(replayed) <= {r.id for r in many}, f"{how}: the replay's prediction before each review ({len(replayed)} of {len(many)})")
        out[how + " replay"] = replayed
        if how == engine.WASM:
            check(handed == list(range(0, len(many), engine._REPLAY_PART)) and len(handed) >= 2, f"{how}: handed over in parts, each waited for ({handed})")
        calls[0] = 2
        why = ""
        try:
            engine.predictions_before_each_review(many, PRESETS, "sm113", "compact_lowrank", DAY0, WORK, cancelled=after_a_while)
        except InterruptedError as err:
            why = str(err)
        check(why == "stopped", f"{how}: a replay that is stopped ends at once")
        check(not os.path.exists(os.path.join(WORK, "predictions.csv")) and not os.path.exists(os.path.join(WORK, "memorised.bin")), f"{how}: nothing is left in the folder")
    a, b = out[engine.NATIVE], out[engine.WASM]
    days_off = max(max(abs(x - y) for x, y in zip(a.cards[card][2], b.cards[card][2])) for card in a.cards) / 65_535
    check((a.first_day, a.last_day) == (b.first_day, b.last_day) and all(a.cards[card][:2] == b.cards[card][:2] and len(a.cards[card][2]) == len(b.cards[card][2]) for card in a.cards) and days_off <= TOLERANCE["compact_lowrank"], f"the two engines' memorised histories agree (off by {days_off:.2e})")
    off = apart(out[engine.NATIVE + " replay"], out[engine.WASM + " replay"])
    check(off <= TOLERANCE["compact_lowrank"], f"and their replays (off by {off:.2e})")
    print(f"compact_lowrank: the memorised history of {len(reviews)} reviews off by at most {days_off:.1e}, the replay of {len(many)} by {off:.1e}")


# --- an engine that is lost ------------------------------------------------------------------


def lacking() -> None:
    """A web view that cannot run the engine says so in so many words."""
    os.environ["RWKV_USE_WASM"] = "1"
    for lacks, words in (("without-wasm", "has no WebAssembly"), ("without-simd", "no WebAssembly SIMD")):
        wasm_engine._HOST.shutdown()
        without[:] = [lacks]
        try:
            started = time.monotonic()
            why = refused(lambda: engine.Engine("sm113", "f32", DAY0, log_path=os.path.join(WORK, "lacking.log"), run_dir=WORK))
            check(words in why and time.monotonic() - started < 20, f"a web view {lacks.replace('-', ' ')}: the engine does not start and says why ({why[:150]!r})")
        finally:
            without.clear()
            wasm_engine._HOST.shutdown()


def lost(reviews: list[Review]) -> None:
    os.environ["RWKV_USE_WASM"] = "1"
    now = reviews[-1].id + 3 * DAY * 1000
    cards = sorted({r.card for r in reviews})

    def end_worker(one: engine.Engine, waiting: bool = True) -> None:
        """Ends the engine's worker and tells nobody: while it waits for
        work (the server sees its request hung up), or in the middle of a
        piece of work, when it asks for nothing (the server sees its life
        line end)."""
        transport, node = one._wasm, hosts[-1]
        assert transport is not None and node.stdin is not None
        if waiting:
            check(until(lambda: transport._polls == 1, 5.0) is not None, "(the worker waits for work)")
        else:
            check(transport._polls == 0 and transport.life_line, "(the worker is at work, its life line open)")
        node.stdin.write(f"terminate {transport.eid}\n".encode())
        node.stdin.flush()

    def long_request(one: engine.Engine, out: dict[str, object]) -> threading.Thread:
        """A request of some seconds, made on a thread. `out`: how it ended."""

        def ask() -> None:
            started = time.monotonic()
            try:
                some = [{"card": c, "note": c - 3, "deck": 1, "preset": 1, "ivl": 20, "factor": 2500, "reps": 6, "lapses": 1, "due_day": 0, "group": 1} for c in cards[:60]]
                one.simulate_workload(some, now, min_dr=70, max_dr=99, step=1, days=3650, review_limit=9999, new_limit=10, max_interval=36_500, grade_seconds=[12.0, 9.0, 7.0, 5.0], bucket_probabilities=[[bucket, 0.0, 0.1, 0.8, 0.1] for bucket in range(0, 101, 10)])
                out["why"] = ""
            except EngineError as err:
                out["why"] = str(err)
            out["took"] = time.monotonic() - started

        thread = threading.Thread(target=ask)
        thread.start()
        time.sleep(1.0)
        check(thread.is_alive(), "(a long request under way)")
        return thread

    # its worker ended, as a system short of memory ends one: nobody is told
    one, other = start(engine.WASM), start(engine.WASM)
    one.add(reviews[:2000], PRESETS)
    check(one.stats()["reviews"] == 2000, "an engine at rest")
    end_worker(one)
    took = until(lambda: not one.alive(), 15.0)
    check(took is not None and took < 10.0, f"its worker ended: the engine is known to have stopped within seconds ({took} s)")
    started = time.monotonic()
    check("stopped" in refused(one.stats) and time.monotonic() - started < 1.0, "what is asked of it fails at once")
    check(other.stats()["reviews"] == 0 and other.alive(), "another engine of the same page goes on")

    # with a request waiting
    one = start(engine.WASM)
    one.add(reviews[:2000], PRESETS)
    one.stats()
    end_worker(one)
    time.sleep(0.2)
    started = time.monotonic()
    why = refused(lambda: one.query(cards[:5], now, timeout=600.0))
    took = time.monotonic() - started
    check("stopped" in why and took < 10.0 and not one.alive(), f"a request made of an engine whose worker is gone fails within seconds, not after its limit ({why!r} after {took:.1f} s)")

    # in the middle of a piece of work, when the worker asks for nothing
    one = start(engine.WASM, model="sm118")
    one.add(reviews[:2000], PRESETS)
    one.stats()
    out: dict[str, object] = {}
    thread = long_request(one, out)
    end_worker(one, waiting=False)
    thread.join(60)
    check(not thread.is_alive() and "stopped" in str(out.get("why")) and float(out["took"]) < 15.0 and not one.alive(), f"its worker ended in the middle of a long request: the request fails within seconds, not after its limit ({out})")
    check(other.stats()["reviews"] == 0 and other.alive(), "another engine of the same page goes on")

    # the page itself gone (the web view's process ended by the system)
    one = start(engine.WASM, model="sm118")
    one.add(reviews[:2000], PRESETS)
    one.stats()
    out = {}
    thread = long_request(one, out)
    node, pages = hosts[-1], len(hosts)
    node.kill()
    node.wait()
    thread.join(60)
    check(not thread.is_alive() and "stopped" in str(out.get("why")) and float(out["took"]) < 30.0, f"the page gone in the middle of a long request: it fails within seconds ({out})")
    # (the engines are found first, each by its own worker's lines; then the page)
    took = until(lambda: not other.alive() and not wasm_engine.host_active(), 20.0)
    check(not one.alive() and took is not None, f"every engine of the page is known to have stopped, and the server is shut ({took} s later)")

    # and the next engine starts a page of its own
    again = start(engine.WASM)
    again.add(reviews[:2000], PRESETS)
    check(again.stats()["reviews"] == 2000 and len(hosts) == pages + 1 and hosts[-1].poll() is None, "an engine started afterwards works: the web view is made anew")
    again.close()


# --- more than it can hold ---------------------------------------------------------------


def memory() -> None:
    """A collection the WebAssembly engine has no room for: 4 GiB is the most
    it can hold. Not run unless asked for by name: it takes that much memory
    and a minute or two. (The big model with the exact state: about 90 kB a
    card and its note.)"""
    reviews = history(70_000, 3)
    one = start(engine.WASM, model="sm99", precision="f32")
    held = 0
    why = ""
    try:
        for index in range(0, len(reviews), 16_384):
            one.add(reviews[index : index + 16_384], PRESETS)
            held = one.stats(timeout=600.0)["memory"]
    except EngineError as err:
        why = str(err)
    check("stopped: out of memory" in why and "4096 MiB" in why and "smaller model" in why, f"an engine that runs out of memory stops and says so, and what would need less ({why!r})")
    check(held > 3 * 2**30 and not one.alive(), f"at its limit ({held / 2**30:.2f} GiB held when last asked)")
    small = start(engine.WASM)
    check(small.stats()["reviews"] == 0, "another engine starts and works afterwards")
    small.close()


def main() -> None:
    small = history(800, 15)
    parts = {
        "hello": hello,
        "parity": lambda: parity(small),
        "ordering": lambda: ordering(small[:6000]),
        "long": lambda: long_requests(small),
        "replays": lambda: replays(history(300, 15, seed=11), history(1200, 15, seed=12)),
        "lacking": lacking,
        "lost": lambda: lost(small),
        "memory": memory,
    }
    wanted = sys.argv[1:] or [name for name in parts if name != "memory"]  # (`memory` when asked for: see there)
    unknown = [name for name in wanted if name not in parts]
    if unknown:
        sys.exit(f"no part {unknown[0]!r}: one of {' '.join(parts)}")
    for name in wanted:
        started = time.monotonic()
        parts[name]()
        print(f"{name}: {time.monotonic() - started:.1f} s")
    wasm_engine._HOST.shutdown()
    for node in hosts:
        if node.poll() is None and node.stdin is not None:
            node.stdin.close()  # (the web view is closed with the server; Node is told so)
        try:
            node.wait(10)
        except subprocess.TimeoutExpired:
            node.kill()
            node.wait()
    print(f"ok: {checks} checks")


if __name__ == "__main__":
    main()

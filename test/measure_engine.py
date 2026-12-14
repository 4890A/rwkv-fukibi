"""Times the engine's requests on the tests' made-up collection.

    python measure_engine.py [--scale N] [--model sm118] [--pair] [--memorised]

Not a test: it prints what engine/README.md quotes. `--scale N` repeats the
history N times with other card and note ids (15: about 36,000 cards and
526,000 reviews, the size of a large real collection). `--memorised`: the
day-by-day replay as well (a minute). Needs what
test_library.py needs; with an engine of the first protocol it has nothing
to measure.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import common  # noqa: E402
import synthetic  # noqa: E402

WORK = tempfile.mkdtemp(prefix="rwkv-addon-measure-")
sys.path.insert(0, os.path.dirname(common.assemble(WORK)))

from anki.collection import Collection  # noqa: E402

from rwkv_review import engine, history  # noqa: E402
from rwkv_review.session import DEFAULTS  # noqa: E402


def option(name: str, default: str) -> str:
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


def peak_memory(one: engine.Engine) -> int | None:
    """The most memory the engine's process has held, in bytes (Linux)."""
    if one._proc is None:
        return None  # (a WebAssembly engine: no process of its own)
    try:
        with open(f"/proc/{one._proc.pid}/status") as status:
            for line in status:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        pass
    return None


def timed(call, repeat: int = 3) -> float:
    """Seconds, the best of a few runs."""
    best = float("inf")
    for _ in range(repeat):
        started = time.perf_counter()
        call()
        best = min(best, time.perf_counter() - started)
    return best


def megabytes(count: int | None) -> str:
    return "?" if count is None else f"{count / 1e6:,.0f} MB"


def main() -> None:
    scale = int(option("--scale", "1"))
    model = option("--model", "sm118")
    second = "sm113" if "--pair" in sys.argv else None
    precision = DEFAULTS["precision"]
    fork_files = os.environ.get("RWKV_FORK_FILES", "")
    head = os.path.join(fork_files, f"{model}.time_head.f32.bin")
    if fork_files and os.path.exists(head):
        shutil.copy(head, os.path.join(WORK, "rwkv_review", "models"))
    path = os.path.join(WORK, "collection.anki2")
    synthetic.build(path)
    history.day0 = lambda col: synthetic.DAY0
    col = Collection(path)
    reviews = history.reviews(col)
    presets = history.deck_presets(col)
    col.close()
    if scale > 1:
        apart = 10**13  # card and note ids of the copies, far from the real ones
        reviews = [r._replace(id=r.id + k, card=r.card + k * apart, note=r.note + k * apart) for r in reviews for k in range(scale)]
    cards = sorted({r.card for r in reviews})
    latest = {r.card: r for r in reviews}
    now = reviews[-1].id + 3 * 86_400_000

    one = engine.Engine(model, precision, synthetic.DAY0, instant_model=second)
    hello = one.hello()
    if hello is None:
        print("an engine of the first protocol: nothing to measure")
        one.close()
        return
    rows: list[tuple[str, str]] = []
    started = time.perf_counter()
    one.add(reviews, presets)
    one.stats(timeout=7200)
    replay = time.perf_counter() - started
    rows.append(("replay of the history", f"{replay:.1f} s for {len(reviews):,} reviews ({len(reviews) / replay:,.0f} a second)"))
    rows.append(("memory", f"{megabytes(peak_memory(one))} at most during the replay, {megabytes(one.stats().get('memory'))} afterwards"))

    per_thousand = lambda seconds, count: f"{1000 * seconds / count * 1000:.0f} ms"  # noqa: E731
    some = cards[:: max(1, len(cards) // 2000)][:2000]
    few = some[:100]  # (the engine keeps 128 answers for undo)
    rows.append(("query (recall), all cards", f"{per_thousand(timed(lambda: one.query(cards, now)), len(cards))} per 1,000 cards ({len(cards):,} cards)"))
    rows.append(("predict (curve, intervals, S90)", f"{per_thousand(timed(lambda: one.predict(some, now)), len(some))} per 1,000 cards"))
    if engine.PREDICT_FIELDS in one.capabilities():
        rows.append(("predict, curve recall, interval and S90 alone (current)", f"{per_thousand(timed(lambda: one.current(some, now)), len(some))} per 1,000 cards; all cards {per_thousand(timed(lambda: one.current(cards, now)), len(cards))}"))
    rows.append(("after (4 answers, 2 times)", f"{per_thousand(timed(lambda: one.recall_after_answers(some, now)), len(some))} per 1,000 cards"))
    if hello["answer_times"]:
        rows.append(("answer_times", f"{per_thousand(timed(lambda: one.answer_times(some, now)), len(some))} per 1,000 cards"))
    given = [latest[c]._replace(id=now + index * 1000, rating=3, ms=5000, kind=2) for index, c in enumerate(few)]

    def answers() -> None:
        one.answer(given, presets)

    def back() -> None:
        one.undo(count=len(given))

    add = timed(answers, 1)
    undo = timed(back, 1)
    rows.append(("answer, kept for undo", f"{1000 * add / len(given):.2f} ms an answer"))
    rows.append(("undo", f"{1000 * undo / len(given):.3f} ms an answer"))

    whole = os.path.join(WORK, "state.bin")
    store = os.path.join(WORK, "state.db")
    save = timed(lambda: one.save(whole))
    load = timed(lambda: one.load(whole))
    rows.append(("save, whole state", f"{save:.2f} s, {megabytes(os.path.getsize(whole))}; load {load:.2f} s"))
    first = timed(lambda: one.checkpoint(store, full=True), 1)
    size = os.path.getsize(store)
    one.answer(given[:1], presets)
    change = timed(lambda: one.checkpoint(store), 1)
    one.answer(given[1:21], presets)
    twenty = timed(lambda: one.checkpoint(store), 1)
    one.answer(given[21:22], presets)
    unsynced = timed(lambda: one.checkpoint(store, durable=False), 1)
    grown = os.path.getsize(store)
    restore = timed(lambda: one.restore(store))
    rows.append(("checkpoint, everything", f"{first:.2f} s, {megabytes(size)}"))
    rows.append(("checkpoint after 1 answer", f"{change:.3f} s; after 20 more {twenty:.3f} s; after 1 more, not waiting for the disk, {unsynced:.3f} s; the file then {megabytes(grown)}"))
    rows.append(("restore", f"{restore:.2f} s"))
    # what an undo costs with the state on disk only, as the first protocol has it: load, and the answers since again
    one.load(whole)
    one.answer(given[:5], presets)

    def reload() -> None:
        one.load(whole)
        one.add(given[:4], presets)
        one.stats()

    rows.append(("undo by loading the saved state", f"{timed(reload, 1):.2f} s (with the 4 answers given since)"))
    rows.append(("memory in the end", f"{megabytes(peak_memory(one))} at most, {megabytes(one.stats().get('memory'))} now"))
    one.close()

    if "--memorised" in sys.argv:
        day = lambda r: max(0, (r.id // 1000 - synthetic.DAY0) // 86_400)  # noqa: E731
        started = time.perf_counter()
        memorised = engine.memorised_history(reviews, presets, "sm113", precision, synthetic.DAY0, WORK, day(reviews[-1]))
        took = time.perf_counter() - started
        values = sum(len(series) for _, _, series in memorised.cards.values())
        rows.append(("memorised history (sm113)", f"{took:.1f} s for {values:,} values: every card on {memorised.last_day - memorised.first_day + 1} days ({values / took:,.0f} a second, the replay included)"))

    title = f"{model}{' + ' + second if second else ''}, {precision}; {len(cards):,} cards, {len(reviews):,} reviews; {os.cpu_count()} cores, {sys.platform}"
    print(title)
    width = max(len(name) for name, _ in rows)
    for name, value in rows:
        print(f"  {name.ljust(width)}  {value}")


if __name__ == "__main__":
    try:
        main()
    finally:
        shutil.rmtree(WORK, ignore_errors=True)

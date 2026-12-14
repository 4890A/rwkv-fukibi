"""Times the model state's life in a session: first start, later starts,
saving, undo, a sync that brings older reviews.

    python measure_state.py FOLDER [--scale N] [--keep] [--old]

Not a test: it prints the numbers docs/TECHNICAL.md quotes ("Measured").
FOLDER is made for it and removed at the end (unless --keep); it holds a
made-up collection (the tests' one, its cards, notes and history repeated
N times with other ids: 15 gives about 36,000 cards and 526,000 reviews,
the size of a large real collection), the model state and a log. `--old`:
the paths the add-on took before the engine's `undo`, `checkpoint` and
`restore` were used (the fallbacks), for a comparison. Needs what
test_library.py needs.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import common  # noqa: E402
import synthetic  # noqa: E402


def option(name: str, default: str) -> str:
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


FOLDER = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 and not sys.argv[1].startswith("--") else sys.exit(__doc__)
if os.path.exists(FOLDER) and os.listdir(FOLDER):
    sys.exit(f"{FOLDER} is not empty")
os.makedirs(FOLDER, exist_ok=True)
sys.path.insert(0, os.path.dirname(common.assemble(FOLDER)))

from anki.collection import Collection  # noqa: E402
from anki.scheduler.v3 import CardAnswer  # noqa: E402

from rwkv_review import history, patch  # noqa: E402
from rwkv_review.session import Session  # noqa: E402

APART = 10**13  # card and note ids of the copies, far from the real ones


def scaled(path: str, scale: int) -> None:
    """The collection's cards, notes and reviews `scale` times, with other
    ids. A review copied is moved by k milliseconds; the few that would then
    meet another are left out."""
    db = sqlite3.connect(path)
    for k in range(1, scale):
        shift = k * APART
        db.execute("insert into notes select id + ?, guid || ?, mid, mod, usn, tags, flds, sfld, csum, flags, data from notes where id < ?", (shift, f"-{k}", APART))
        db.execute(
            "insert into cards select id + ?, nid + ?, did, ord, mod, usn, type, queue, due, ivl, factor, reps, lapses, left, odue, odid, flags, data from cards where id < ?",
            (shift, shift, APART),
        )
        db.execute("insert or ignore into revlog select id + ?, cid + ?, usn, ease, ivl, lastIvl, factor, time, type from revlog where cid < ?", (k, shift, APART))
    db.commit()
    db.close()


def main() -> None:
    scale = int(option("--scale", "1"))
    old = "--old" in sys.argv
    path = os.path.join(FOLDER, "collection.anki2")
    state_dir = os.path.join(FOLDER, "state")
    info = synthetic.build(path)
    scaled(path, scale)
    history.day0 = lambda col: synthetic.DAY0
    col = Collection(path)
    alpha = info["decks"]["Alpha"]
    from rwkv_review import settings

    settings.write_preset(col, info["presets"]["steps"], enabled=True, min_other_answers=5, min_seconds=30, minimum_per_day=0)
    config: dict = {}

    def new_session() -> Session:
        made = Session(col, state_dir, config)
        made.fast_paths = not old
        return made
    rows: list[tuple[str, str]] = []

    def phases(session: Session) -> str:
        t = session.timings
        parts = [f"{t['start']:.1f} s"]
        for key, name in (("read_history", "reading the log"), ("load_state", "loading the state"), ("replay", "replaying"), ("save_state", "saving"), ("predict", "predicting after that")):
            if key in t:
                parts.append(f"{name} {t[key]:.2f} s")
        return ", ".join(parts)

    session = new_session()
    session.start()
    reviews, cards = session.count, len(session.cards)
    # After the first answers of today the model predicts a recall above 0.9 for most
    # cards of the history repeated: a target that leaves cards due.
    conf = col.decks.get_config(info["presets"]["plain"])
    conf["desiredRetention"] = 0.99
    col.decks.update_config(conf)
    rows.append(("first start", phases(session)))
    rows.append(("memory of the engine", f"{memory(session, 'VmHWM')} at most, {memory(session, 'VmRSS')} now"))
    started = time.perf_counter()
    session.close()
    rows.append(("closing (no answers)", f"{time.perf_counter() - started:.2f} s"))

    for attempt in range(2):
        session = new_session()
        session.start()
        rows.append((f"later start {attempt + 1}", phases(session)))
    rows.append(("state on disk", f"{sum(os.path.getsize(os.path.join(state_dir, name)) for name in os.listdir(state_dir) if name.startswith('model')) / 1e6:,.0f} MB"))

    # answers and undo through Anki's scheduler, as the reviewer gives them
    patch.install(lambda: session)
    col.decks.select(alpha)

    def next_question() -> int:
        out = col.sched.get_queued_cards()
        assert out.cards, f"no card to show ({session.status}, {session.due_count}, active {session.active}, {session.last_error})"
        return out.cards[0].card.id

    def give(rating: int = CardAnswer.GOOD) -> None:
        out = col.sched.get_queued_cards()
        assert out.cards, f"no card to answer ({session.status}, {session.due_count}, active {session.active}, {session.last_error}, scores {len(session.scores)}, cards {len(session.cards)}, due {len(session.due(list(col.decks.deck_and_child_ids(alpha))))}, popped {len(session._popped)}, {col.sched.counts()}, {session.timings})"
        top = out.cards[0]
        card = col.get_card(top.card.id)
        card.start_timer()
        built = col.sched.build_answer(card=card, states=top.states, rating=rating)
        built.milliseconds_taken = 4000
        col.sched.answer_card(built)

    next_question()
    for _ in range(5):
        give()
        next_question()
    session.wait_for_refresh()
    undo_times = []
    for _ in range(3):
        give()
        next_question()
        session.wait_for_refresh()
        started = time.perf_counter()
        col.undo()
        next_question()
        undo_times.append(time.perf_counter() - started)
        session.wait_for_refresh()
    rows.append(("undo, to the next question", ", ".join(f"{s:.2f} s" for s in undo_times) + f" (by loading the state: {session.timings.get('reloads', 0)}, by the engine's undo: {session.timings.get('undone_by_engine', 0)})"))
    for _ in range(3):
        give()
        next_question()
    session.wait_for_refresh()
    started = time.perf_counter()
    col.undo()
    col.undo()
    col.undo()
    next_question()
    rows.append(("three answers undone at once, to the next question", f"{time.perf_counter() - started:.2f} s"))
    session.wait_for_refresh()
    started = time.perf_counter()
    col.redo()
    next_question()
    rows.append(("redo, to the next question", f"{time.perf_counter() - started:.2f} s"))
    session.wait_for_refresh()
    for _ in range(10):
        give()
        next_question()
    session.wait_for_refresh()
    started = time.perf_counter()
    session.close()
    rows.append(("closing after 14 answers", f"{time.perf_counter() - started:.2f} s ({session.timings.get('save_state', 0):.2f} s saving)"))
    patch.uninstall()
    col.close()

    title = f"{session.model}, {session.config['precision']}; {cards:,} cards in the review queue, {reviews:,} reviews; {os.cpu_count()} cores, {sys.platform}{'; the old paths' if old else ''}"
    print(title)
    width = max(len(name) for name, _ in rows)
    for name, value in rows:
        print(f"  {name.ljust(width)}  {value}")


def memory(session: Session, field: str) -> str:
    engine = session.engine
    try:
        assert engine is not None and engine._proc is not None  # (the engine as a program)
        with open(f"/proc/{engine._proc.pid}/status") as status:
            for line in status:
                if line.startswith(field + ":"):
                    return f"{int(line.split()[1]) * 1024 / 1e6:,.0f} MB"
    except (OSError, AssertionError):
        pass
    return "?"


if __name__ == "__main__":
    try:
        main()
    finally:
        if "--keep" not in sys.argv:
            shutil.rmtree(FOLDER, ignore_errors=True)

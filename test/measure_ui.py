"""Times what the user waits for while studying and browsing, on a large made-up collection.

    python measure_ui.py build FOLDER [--small]
    python measure_ui.py measure FOLDER [--addon PARENT] [--answers N] [--profile] [--only a,b] [--full-predict]

Not a test. `build` writes into FOLDER a collection made with the tests'
helpers (`synthetic.py`) at about the shape of a large real one: 40,000
review cards with their history, 6,000 new cards, about 1,030 decks in four
levels and 120 presets (one in six with RWKV-Instant off, some burying
siblings, some with another review order), and the model's saved state for it
(Small). `measure` starts from a fresh copy of that collection each time and
times, in the library: the deck list's counts (`deck_due_tree`) and what the
add-on does to the deck list's page, the overview's counts, the next card after
an answer (both ways of answering), the deck options page's data, the
calibration's freezes of a thread beside it; and, only when `--only` names
`curve`, with RWKV-Curve on in every preset (the pair of models, its history
replayed at the start and no state saved) its searches, its rescheduling's
plan and Card Info's rows (`--full-predict`: as with an engine without
"predict_fields"). `--addon PARENT` names the folder
that holds the `rwkv_review` to measure (by default this checkout's, put
together with the engines as the tests put it together), so that two versions
can be compared on one collection. Needs what test_library.py needs; the
folder takes about 300 MB. With `--small`, `build` writes the tests' own
collection instead (2,400 cards, 5 decks; some 20 MB), and `measure` measures
on that; "Root 0" is then "Alpha".
"""

from __future__ import annotations

import cProfile
import io
import os
import pstats
import random
import shutil
import statistics
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import common  # noqa: E402
import synthetic  # noqa: E402

REVIEW_CARDS = 40_000
NEW_CARDS = 6_000
PRESETS = 120


def option(name: str, default: str) -> str:
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


def addon(folder: str) -> None:
    """Makes `rwkv_review` importable: the one named by --addon, else this checkout's with the engines."""
    parent = option("--addon", "")
    if not parent:
        parent = os.path.join(folder, "addon")
        target = os.path.join(parent, "rwkv_review")
        if not os.path.isdir(target):
            os.makedirs(os.path.join(target, "bin"))
            os.makedirs(os.path.join(target, "models"))
            engines = common.engines_dir()
            for name in os.listdir(engines):
                if name.startswith("rwkv-sim-") or name.endswith(".bin"):
                    os.symlink(os.path.join(engines, name), os.path.join(target, "bin" if name.startswith("rwkv-sim-") else "models", name))
        for name in os.listdir(common.SOURCE):  # linked, so that edits are measured as they are
            link = os.path.join(target, name)
            if name.endswith((".py", ".js", ".json", ".md")) and not os.path.lexists(link):
                os.symlink(os.path.join(common.SOURCE, name), link)
    sys.path.insert(0, os.path.abspath(parent))


def build(folder: str) -> None:
    from anki.collection import Collection

    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "pristine.anki2")
    small = "--small" in sys.argv  # the tests' own collection, as it is
    if not small:
        synthetic.CARDS = REVIEW_CARDS
    started = time.time()
    info = synthetic.build(path)
    print(f"history: {info['cards']} cards, {info['answers']} answers, {time.time() - started:.0f} s")
    if small:
        build_state(folder, path)
        return
    col = Collection(path)
    rng = random.Random(20261127)
    base = col.decks.get_config(info["presets"]["plain"])
    confs = []
    for index in range(PRESETS):
        conf = col.decks.add_config(f"Preset {index:03d}", clone_from=base)
        conf["rev"]["perDay"] = rng.choice((200, 200, 300, 500, 9999))
        conf["new"]["perDay"] = 20
        conf["desiredRetention"] = rng.choice((0.85, 0.9, 0.9, 0.92))
        if index % 6 == 5:
            conf["jschoreels.rwkv"] = {"rwkv_review_instant_order_enabled": False}
        if index % 10 == 3:
            conf["rev"]["bury"] = True
        if index % 15 == 7:
            conf["reviewOrder"] = 0
        col.decks.update_config(conf)
        confs.append(conf)
    names = [f"Root {a}::Top {b}::Sub {c}::Leaf {d}" for a in range(3) for b in range(8) for c in range(8) for d in range(4)]
    names += [f"Extra {index}" for index in range(35)]
    for name in names:
        col.decks.id(name)
    homes = []
    for deck in col.decks.all():
        if deck.get("dyn") or deck["name"] in ("Default",):
            continue
        if deck["name"].startswith(("Root", "Extra")):
            deck["conf"] = confs[rng.randrange(PRESETS)]["id"]
            col.decks.save(deck)
        if deck["name"].startswith("Extra") or "::Leaf" in deck["name"] or (deck["name"].count("::") == 2 and rng.random() < 0.3):
            homes.append(int(deck["id"]))
    homes.sort()
    cards = col.db.list("select id from cards order by id")
    col.db.executemany("update cards set did = ? where id = ?", [(rng.choice(homes), cid) for cid in cards])
    model = col.models.by_name("Basic")
    for index in range(NEW_CARDS):
        note = col.new_note(model)
        note["Front"], note["Back"] = f"new {index}", "x"
        col.add_note(note, rng.choice(homes))
    today = col.sched.today
    # cards in learning steps of a day or more, due, and a few in steps today
    new_ids = col.db.list("select id from cards where queue = 0 order by id")
    col.db.executemany("update cards set type = 1, queue = 3, due = ?, ivl = 0 where id = ?", [(today - rng.randint(0, 2), cid) for cid in new_ids[:150]])
    col.db.executemany("update cards set type = 1, queue = 1, due = ?, ivl = 0 where id = ?", [(int(time.time()) + rng.randint(600, 4 * 3600), cid) for cid in new_ids[150:180]])
    print(f"{len(col.decks.all_names_and_ids())} decks, {len(col.decks.all_config())} presets, {col.card_count()} cards, {time.time() - started:.0f} s")
    col.close()
    build_state(folder, path)


def build_state(folder: str, path: str) -> None:
    """The model's state for the collection, so that a measurement loads it."""
    from anki.collection import Collection

    addon(folder)
    from rwkv_review import history
    from rwkv_review.session import Session

    history.day0 = lambda col: synthetic.DAY0
    col = Collection(path)
    session = Session(col, os.path.join(folder, "state"), {})
    session.start()
    print(f"state: replay {session.timings['replay']:.0f} s, {len(session.cards)} cards in the review queue, {os.path.getsize(session.state_path) / 1e6:.0f} MB")
    session.close(save=False)
    col.close()


def median_range(values: list[float]) -> str:
    values = sorted(values)
    return f"median {statistics.median(values) * 1000:.1f} ms, slowest {values[-1] * 1000:.1f} ms ({len(values)})"


def measure(folder: str) -> None:
    addon(folder)
    from anki.collection import Collection
    from anki.scheduler.v3 import CardAnswer

    from rwkv_review import history, limits, patch, pending, settings
    from rwkv_review.session import Session

    only = set(option("--only", "").split(",")) - {""}
    wanted = lambda name: not only or name in only  # noqa: E731
    history.day0 = lambda col: synthetic.DAY0
    work = os.path.join(folder, "work.anki2")
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(work + suffix):
            os.remove(work + suffix)
    shutil.copy(os.path.join(folder, "pristine.anki2"), work)
    col = Collection(work)
    curve_asked = "curve" in only
    if curve_asked:
        # RWKV-Curve on in every preset, before the start: the session runs
        # the pair of models then, replays the history for it, and saves no
        # state (it would be twice the size of the one kept)
        for conf in col.decks.all_config():
            now = settings.preset_settings(conf, False)
            settings.write_preset(col, int(conf["id"]), enabled=now.enabled, min_other_answers=now.min_other_answers, min_seconds=now.min_seconds, minimum_per_day=now.minimum_per_day, curve=True)
    config = {}
    if curve_asked:
        from rwkv_review import models

        chosen = models.for_session(col, None, {})
        config = {"model": chosen[0], "precision": chosen[1], "instant_model": chosen[2]}
    session = Session(col, os.path.join(folder, "state-curve" if curve_asked else "state"), config)
    if curve_asked:
        session.save = lambda *a, **k: None  # type: ignore[method-assign]
    session.start()
    print(f"start: {session.timings['start']:.1f} s ({session.timings.get('replayed', 0)} reviews replayed), {len(session.cards)} cards in the review queue")
    patch.install(lambda: session)
    profiler = cProfile.Profile() if "--profile" in sys.argv else None
    root = col.decks.id_for_name("Root 0") or col.decks.id_for_name("Alpha")
    col.decks.select(root)
    rng = random.Random(5)

    def answer(entry, rating: int) -> None:
        card = col.get_card(entry.card.id)
        card.start_timer()
        built = col.sched.build_answer(card=card, states=entry.states, rating=rating)
        built.milliseconds_taken = 4000
        col.sched.answer_card(built)

    if wanted("queue"):
        # the session's own parts of a pick, on the predictions at hand
        for name in ("Root 0", "Extra 3", "Alpha", "Beta"):
            did = col.decks.id_for_name(name)
            if not did:
                continue
            deck_ids = list(col.decks.deck_and_child_ids(did))
            session.pick(did, deck_ids)
            decks = session.decks()
            times, built = [], []
            for _ in range(15):
                started = time.perf_counter()
                if profiler is not None:
                    profiler.enable()
                session._queue(did, deck_ids, decks, decks[did].preset, time.time())
                if profiler is not None:
                    profiler.disable()
                times.append(time.perf_counter() - started)
                session._decks = None
                started = time.perf_counter()
                session.decks()
                built.append(time.perf_counter() - started)
            parts = session.timings.pop("parts", [])
            if parts:
                print("   parts (setup?, loop, sort, setup2, walk):", [round(statistics.median(x) * 1000, 2) for x in zip(*parts)])
            print(f"{name} ({len(deck_ids)} decks, {session.due_count} of {session.due_uncapped} due shown): the queue {median_range(times)}; the decks read again {median_range(built)}")

    if wanted("decklist"):
        times = []
        for _ in range(6):
            session._decks = None  # as after an answer or a change
            session._version += 1
            started = time.perf_counter()
            tree = col.sched.deck_due_tree()
            times.append(time.perf_counter() - started)
        print(f"deck list's counts: {median_range(times)}")
        # what the add-on does to the deck list's page
        os.environ["QT_QPA_PLATFORM"] = "offscreen"  # (whatever the shell says: no window on the screen)
        import anki.lang

        anki.lang.set_lang("en_US")
        from aqt.deckbrowser import DeckBrowser, RenderDeckNodeContext

        class Browser:
            def _render_deck_node(self, node, ctx):
                return DeckBrowser._render_deck_node(self, node, ctx)

        ctx = RenderDeckNodeContext(current_deck_id=root)

        def expand(node):
            node.collapsed = False
            for child in node.children:
                expand(child)

        ids = []
        stack = list(tree.children)
        while stack:
            node = stack.pop()
            ids.append(int(node.deck_id))
            stack.extend(node.children)
        for shown in ("as stored (collapsed)", "every deck expanded"):
            page = "".join(Browser()._render_deck_node(child, ctx) for child in tree.children)
            times, ptimes = [], []
            for _ in range(3):
                started = time.perf_counter()
                limits.in_deck_list(page, ids)
                times.append(time.perf_counter() - started)
                started = time.perf_counter()
                waiting = pending.scopes(col, False)
                pending.in_deck_list(page, waiting)
                ptimes.append(time.perf_counter() - started)
            print(f"deck list's page, {shown}, {len(page) // 1000} kB: counts named {median_range(times)}; \"…\" for {len(waiting)} decks {median_range(ptimes)}")
            expand(tree)
        times = []
        for _ in range(4):
            session._decks = None
            session._version += 1
            started = time.perf_counter()
            col.sched.deck_due_tree(root)
            times.append(time.perf_counter() - started)
        print(f"overview's counts (one deck's tree): {median_range(times)}")

    anki_queue: list[float] = []
    original_ask = patch._ask_anki

    def timed_ask(*args, **kwargs):
        started = time.perf_counter()
        try:
            return original_ask(*args, **kwargs)
        finally:
            anki_queue.append(time.perf_counter() - started)

    patch._ask_anki = timed_ask

    def answers(count: int, label: str) -> None:
        picks, answered, kinds, model, parts = [], [], {}, [], []
        del anki_queue[:]
        for index in range(count):
            started = time.perf_counter()
            if profiler is not None:
                profiler.enable()
            out = col.sched.get_queued_cards()
            picked = time.perf_counter()
            if not out.cards:
                break
            kinds[out.cards[0].queue] = kinds.get(out.cards[0].queue, 0) + 1
            answer(out.cards[0], rng.choice((CardAnswer.AGAIN, CardAnswer.GOOD, CardAnswer.GOOD, CardAnswer.GOOD, CardAnswer.EASY)))
            if profiler is not None:
                profiler.disable()
            done = time.perf_counter()
            if index:  # (the first follows the start)
                picks.append(picked - started)
                model.append(session.timings["last_pick"])
                parts.append(session.timings["pick_sync"])
            answered.append(done - picked)
            session.wait_for_refresh()  # (a person takes some seconds to answer)
        print(f"{label}: next card {median_range(picks)}; the answer {median_range(answered)}; queues {kinds}; review count {session.due_count}")
        print(f"    of which the session's pick {median_range(model)} (taking in the answer {median_range(parts)}); Anki's own queue asked {len(anki_queue)} times, {median_range(anki_queue)}")

    count = int(option("--answers", "40"))
    if wanted("answers"):
        answers(count, "answering")
    if wanted("filtered"):
        session.config["answer_method"] = "filtered"
        answers(max(10, count // 2), "answering through the filtered deck")
        session.config["answer_method"] = "auto"
    if wanted("calibration"):
        # Anki's window while a calibration works beside it: how long a small
        # request of the collection, made every 10 ms on this thread, waits
        from rwkv_review import calibration

        work_dir = os.path.join(folder, "calibration")
        os.makedirs(work_dir, exist_ok=True)
        done: list = []
        told: list = []
        worker = threading.Thread(target=lambda: done.append(calibration.compute(col, session.recall_model, session.config["precision"], work_dir, progress=lambda text: told.append((time.perf_counter(), text)))))
        started = time.perf_counter()
        worker.start()
        gaps: list[tuple[float, float]] = []
        while worker.is_alive():
            asked = time.perf_counter()
            col.db.scalar("select 1")
            gaps.append((time.perf_counter() - asked, asked - started))
            time.sleep(0.01)
        worker.join()
        shutil.rmtree(work_dir, ignore_errors=True)
        longest = sorted(gaps, reverse=True)[:8]
        print(f"calibration: {time.perf_counter() - started:.0f} s; a request of the collection beside it waited at most {longest[0][0]:.2f} s; over 0.25 s {sum(gap > 0.25 for gap, _at in gaps)} times, over 1 s {sum(gap > 1 for gap, _at in gaps)} times")
        for gap, at in longest:
            phase = [text for when, text in told if when - started <= at]
            print(f"    {gap:.2f} s at {at:.1f} s ({phase[-1] if phase else 'start'})")
        result = done[0] if done else {}
        print(f"    {result.get('reviews')} reviews, log loss {result.get('log_loss')}")

    if curve_asked:
        # with RWKV-Curve on in every preset: its searches, its rescheduling's
        # plan (nothing written) and Card Info's rows. --full-predict: as
        # with an engine that does not announce "predict_fields".
        from rwkv_review import cardinfo, reschedule, searches

        searches.install(lambda: session)
        if "--full-predict" in sys.argv:
            session.engine._capabilities = frozenset()
        # (an add-on from before `capabilities` asks the full prediction)
        light = "predict_fields" in getattr(session.engine, "capabilities", frozenset)()
        print(f"curve: {config}; the engine {'gives the curve alone' if light else 'is asked the full prediction'}")

        def timed(label: str, call, repeat: int = 3):
            times = []
            for _ in range(repeat):
                started = time.perf_counter()
                if profiler is not None:
                    profiler.enable()
                result = call()
                if profiler is not None:
                    profiler.disable()
                times.append(time.perf_counter() - started)
            print(f"{label}: {median_range(times)}")
            return result

        for text in ("prop:rwkv-curve:r<0.9", "is:rwkv-curve:due"):
            found = timed(text, lambda: col.find_cards(text))
            parts = searches.state.timings
            print(f"    {len(found)} cards found, {parts.get('cards')} asked about: reading the cards {parts.get('read', 0) * 1000:.0f} ms, the engine {parts.get('engine', 0) * 1000:.0f} ms")
        planned_for = reschedule.candidates(col, None)
        planned = timed(f"rescheduling's plan, {len(planned_for)} cards", lambda: reschedule.items(col, session, planned_for))
        print(f"    {len(planned or [])} cards planned")
        shown = col.db.list("select id from cards where type = 2 and queue = 2 order by id limit 20")
        timed(f"Card Info's rows, {len(shown)} cards", lambda: [cardinfo.rows(col, session, cid, fallback="FSRS") for cid in shown], repeat=2)

    if profiler is not None:
        out = io.StringIO()
        stats = pstats.Stats(profiler, stream=out).sort_stats("cumulative")
        stats.print_stats(45)
        print(out.getvalue())
        out = io.StringIO()
        pstats.Stats(profiler, stream=out).sort_stats("tottime").print_stats(25)
        print(out.getvalue())
    session.close(save=False)
    col.close()
    for suffix in ("", "-wal", "-shm"):  # (the copy: only the collection it was made from is kept)
        if os.path.exists(work + suffix):
            os.remove(work + suffix)
    shutil.rmtree(os.path.join(folder, "work.media"), ignore_errors=True)
    if curve_asked:
        shutil.rmtree(os.path.join(folder, "state-curve"), ignore_errors=True)


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("build", "measure"):
        sys.exit(__doc__)
    {"build": build, "measure": measure}[sys.argv[1]](os.path.abspath(sys.argv[2]))

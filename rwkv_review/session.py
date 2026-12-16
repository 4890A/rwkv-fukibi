"""Which review card to show next, by the rules of the fork's RWKV-Instant.

A `Session` keeps the engine in step with the collection's review log and
holds the latest predictions. It reads the collection and never writes to it:
answers are graded and scheduled by Anki itself.

Threads: Anki asks for the next card on its main thread and for the deck
list's counts on another; the model's start and the full prediction passes
run in the background. `_busy` lets one of pick, start-up and close work at a
time; `_lock` guards the predictions, which the background pass updates.

With a WebAssembly engine (wasm_engine.py) the engine's answers are carried
by the Qt main thread. Where that thread waits for another (`_busy`,
`_starting_col`, a thread to end) it therefore keeps Qt's events going
(`PumpLock`, `join_thread`, `wait_event`: plain waits with the engine as a
program). An event delivered in such a wait can ask for the next card while
one is being picked further down the stack: `_busy.reentered()` tells, and
the calls that start on the main thread then leave the model out of it for
that once (`pick` and the counts here, `patch.get_queued_cards`).

The rules are the fork's queue builder's (rslib/src/scheduler/queue/builder:
`gather_cards`, `gather_review_cards_by_rwkv_priority`, `build`; and
`rwkv_review_score_eligibility`), applied to the predictions at hand:
  - candidates are the cards in the review queue of the selected deck and its
    subdecks; the model ranks those of decks whose preset has RWKV-Instant on;
  - a ranked card is due when its predicted recall is at or below the desired
    retention of its deck, whatever its due date; a card without a prediction
    is due by Anki's date and comes after the ranked ones;
  - a card answered today is not shown again that day unless same-day
    reviews are allowed, and then only after some other answers and some
    seconds (the selected deck's preset says how many);
  - cards in learning steps of a day or more are gathered first, then the
    reviews in the preset's review order (by default lowest predicted recall
    first), each within the review limits of its deck and the decks above;
    of the cards of one note only the first where the preset buries siblings;
  - if the preset asks for a minimum number of reviews a day and fewer are
    due, the cards with the lowest predicted recall fill it up;
  - the two kinds are put in one row by "Interday learning/review order",
    and new cards among them by "New/review order", mixed as the fork's
    Intersperser mixes, which remembers how far it has come.

When predictions are made again is the fork's reviewer's doing
(qt/aqt/reviewer.py, `_after_answering`), by the preset's three "Advanced"
values: by default the next card comes from the predictions at hand, the
answered card leaves the queue, and all are predicted again in the
background and installed together.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from array import array
import heapq
from collections import Counter, deque
from typing import Any, Callable, NamedTuple

import random
import struct

from . import history, models, screening, settings
from .engine import WASM, Engine, EngineError, engine_mode
from .wasm_engine import PumpLock, join_thread, wait_event

# What the WebAssembly engine's arithmetic is, in the description of a state
# it saved (`_identity`): Windows x64's (UCRT maths, x86 FMA kernels).
WASM_ARITHMETIC = "wasm-arithmetic:windows-x64-ucrt-fma3-1"

DEFAULTS = {
    "enabled": True,
    # The model, by the engine's name for it (models.py: "sm113" is the fork's Small for
    # RWKV-Instant), and how its state is stored. The application takes both from the
    # profile, where the fork keeps them.
    "model": "sm113",
    "precision": "compact_lowrank",
    # A second model beside the first (the fork's pair, when presets use
    # RWKV-Curve and RWKV-Instant): it gives the recall and RWKV-Instant's
    # order, the first the curve. None: one model for everything.
    "instant_model": None,
    # Presets the fork never saved an RWKV choice for (every preset of a stock collection):
    # FSRS, as the fork reads them. On: RWKV-Instant.
    "presets_without_a_choice_use_rwkv": False,
    # When the predictions at hand are older than this (a review taken up
    # again, another deck opened): the cards nearest their target and the
    # lowest ones are predicted before the first card, all of them behind it.
    # How often they are made again while reviewing is the preset's (the
    # fork's "Update the RWKV queue every", "Precompute next card…").
    "quick_refresh_near_target": 512,
    "quick_refresh_lowest": 256,
    "full_refresh_max_age_secs": 120,
    "full_refresh_slice": 2048,
    # all predictions again before every card, whatever the preset says
    # (the fork's exact mode for every review order; slow on a large collection)
    "always_refresh_before_next_card": False,
    # how a card Anki would not show first is answered: "auto", "switch", "filtered" (patch.py)
    "answer_method": "auto",
    # The WebAssembly engine's full refresh: every card predicted in its fast
    # arithmetic, then exactly those that can decide something (screening.py).
    "fast_queries": True,
    "fast_query_margin": 1e-4,  # ~1,000x the largest difference measured
    "fast_query_lowest": 20,  # beyond the due cards, plus what a daily minimum still takes
    "fast_query_sample": 16,  # other cards predicted exactly each pass, as a check
}


# Answers the session can take back by the engine's `undo`: as many as the
# engine keeps (`--undo-frames`, 128 unless told otherwise).
UNDO_KEPT = 128


class Declined(EngineError):
    """The state would have to be built from the whole history, and whoever
    was asked said no."""



class Card(NamedTuple):
    """A card in the review queue."""

    deck: int  # where it is now
    target: float  # the desired retention of its home deck
    on: bool  # its home deck's preset has RWKV-Instant on
    due: int
    interval: int
    ease: int
    free_same_day: bool = False  # answered again the same day, it does not count against the review limit
    home: int = 0  # its own deck (another than `deck` while it is in a filtered deck)
    note: int = 0
    ord: int = 0
    tie: int = 0  # Anki's tie-break among equal cards: fnvhash(id, mod)
    difficulty: float | None = None  # FSRS difficulty, which Anki sorts by where it says "ease"
    target_f32: float = 0.9  # max(_f32(target), _SMALLEST_TARGET), precomputed for ORDER_OVERDUENESS


class Deck(NamedTuple):
    name: str
    parent: int | None
    preset: settings.PresetSettings
    target: float
    left: int  # what the deck's review limit still allows today
    done: int  # reviews made today, subdecks included
    respect: bool = False  # "Also honor subdeck minimums"
    bury_reviews: bool = False  # the preset's "Bury review siblings"
    bury_interday: bool = False  # and "Bury interday learning siblings"
    new_left: int = 9999  # what the deck's new limit still allows today
    filtered: bool = False  # whether this deck is a filtered deck


_F32 = struct.Struct("f")


def _f32(value: float) -> float:
    """The value as the fork's single-precision arithmetic has it."""
    return _F32.unpack(_F32.pack(value))[0]


_SMALLEST_TARGET = _f32(0.0001)
_OFF = settings.PresetSettings(False, 0, 0, 0, settings.ORDER_DUE, False)  # a filtered deck's


def _digest(ids: list[int] | array) -> str:
    raw = ids.tobytes() if isinstance(ids, array) and ids.typecode == "q" else array("q", ids).tobytes()
    return hashlib.blake2b(raw, digest_size=16).hexdigest()


def forget_saved_state(state_dir: str) -> None:
    """Removes the saved state of whatever session used `state_dir`."""
    for name in ("model.json", "model.state"):
        try:
            os.remove(os.path.join(state_dir, name))
        except OSError:
            pass  # not there, or held; the description goes first, and without it the state is not used


class _LoadAhead:
    """The saved state loaded, and every candidate predicted from it, on a
    thread of its own while the start reads the review log: the engine works
    on the first while Python works on the second. What it did counts only
    if the state proves to be that of the whole log (`Session.start`)."""

    def __init__(self, session: "Session"):
        self.session = session
        self._loaded = threading.Event()
        self._lock = threading.Lock()
        self._ok = False
        self.reviews: int | None = None  # how many reviews the loaded state holds, by the engine
        self._dropped = False
        self._predicted = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        session = self.session
        engine = session.engine
        try:
            assert engine is not None
            started = time.time()
            self.reviews = engine.load(session.state_path).get("reviews")
            session.timings["load_state"] = time.time() - started
            self._ok = True
        except (EngineError, AssertionError):
            self._ok = False
        finally:
            self._loaded.set()
        if not self._ok:
            return
        with self._lock:  # (a drop waits for the pass to be under way, and then stops it)
            if self._dropped or session._closed:
                return
            before = session.full_pass_at
            session.refresh_all()  # (on a thread of its own)
            running = session._pass_thread
        if running is not None:
            running.join()  # (not the main thread)
        self._predicted = session.full_pass_at != before

    def loaded(self) -> bool:
        """Waits until the load is done; whether it worked."""
        wait_event(self._loaded)
        return self._ok

    def predicted(self) -> bool:
        """Waits until every candidate is predicted; whether that worked."""
        join_thread(self._thread)
        return self._predicted and not self.session._pass_cancel.is_set()

    def drop(self) -> None:
        """Stops the predictions, if they are under way, and waits for the thread."""
        wait_event(self._loaded)
        with self._lock:
            self._dropped = True
            self.session._pass_cancel.set()  # (the next pass clears it)
        join_thread(self._thread)


class Session:
    def __init__(self, col: Any, state_dir: str, config: dict[str, Any] | None = None):
        self.col = col
        self.config = {**DEFAULTS, **(config or {})}
        self.state_dir = state_dir
        os.makedirs(state_dir, exist_ok=True)
        self.state_path = os.path.join(state_dir, "model.state")
        self.meta_path = os.path.join(state_dir, "model.json")
        self.engine: Engine | None = None
        self.ready = False
        self.status = "not started"
        self.timings: dict[str, float] = {}
        # the review log as far as the engine has it
        self.ids = array("q")
        self.last_id = 0
        self._seen_max_id = 0
        self.count = 0
        self.saved_last_id = 0
        self.saved_count = 0
        # each card's latest review: (id, rating, type as fed to the model, made up): history.fed_type
        self.previous: dict[int, Any] = {}
        self._previous_undo: list[tuple[int, Any]] = []  # what `previous` held before the answers since the save
        # the answers `sync` gave the engine, newest last: (review id, card, what `previous` held before it)
        self._given: deque[tuple[int, int, Any]] = deque(maxlen=UNDO_KEPT)
        # `_log_mark` right before each entry in `_given` (None when part of a multi-review sync)
        self._given_marks: deque[tuple[int, int, int] | None] = deque(maxlen=UNDO_KEPT)
        self._saved_ids = array("q")  # the reviews the saved state holds
        self._saved_ahead = False  # it holds answers taken back since (by the engine's undo)
        # False: the paths of before the engine's undo was used, for comparisons (the tests, measure_state.py)
        self.fast_paths = True
        self.presets: dict[int, int] = {}
        # predictions
        self._lock = threading.RLock()
        self.scores: dict[int, float] = {}
        self.full_pass_at = 0.0
        self._pass_thread: threading.Thread | None = None
        self._pass_cancel = threading.Event()
        self._foreground = threading.Event()
        self.cards: dict[int, Card] = {}  # every card in the review queue
        self.cards_by_deck: dict[int, dict[int, Card]] = {}  # deck -> {cid: Card}, for O(|scope|) picks
        self._cards_by_deck_for: dict[int, Card] | None = self.cards
        self.last_answer: dict[int, int] = {}  # card -> time of its last answer (ms)
        self._tree_epoch = 0
        self._tree_cache: tuple[Any, dict[int, tuple[int, ...]], dict[int, list[int]], dict[int, int]] | None = None
        self._decks: tuple[Any, dict[int, Deck]] | None = None
        # what `decks` last read: the rows it was made from, and what it took from elsewhere
        self._deck_rows: tuple[Any, dict[int, Any], Any] | None = None
        self._decks_read: dict[int, Deck] = {}
        self._deck_context: Any = None
        self._default_on = False
        self._filtered_waiting: dict[int, int] | None = None
        self.scope: frozenset[int] = frozenset()  # the decks being studied
        self.deck_id = 0  # the deck selected
        self.active = False  # whether the selected deck's preset has RWKV-Instant on
        self._version = 0  # goes up whenever predictions or candidates change
        self._due_by_deck: tuple[Any, dict[int, int]] = (-1, {})
        self.recent: deque[tuple[int, float]] = deque(maxlen=64)
        self._recent_by_deck: dict[int, list[tuple[int, int]]] | None = None  # see _last_answers
        self._recent_k: int = 0
        self._collection_settings: tuple[float, settings.CollectionSettings] | None = None
        self._busy = PumpLock()
        self._starting_col = PumpLock()
        self.new_today: dict[int, int] = {}  # new cards studied today, per deck with its subdecks
        self.last_error = ""
        self._closed = False
        self._presets_stale = False
        self._log_mark = (0, 0, 0)  # (up to this id, rows, sum of ids) of the raw review log: see log_unchanged
        self.model = models.kind(self.config["model"])
        self.instant_model = models.kind(self.config["instant_model"]) if self.config.get("instant_model") else None
        self._pick_cache: tuple[Any, int | None] | None = None
        self.needs_rebuild = False
        self.built = False  # the last start replayed the whole history
        self.due_count = 0  # the reviews the queue will show today (the daily limits applied)
        self.due_uncapped = 0  # the same without the daily limits (with sibling burying)
        self.due_uncapped_raw = 0  # uncapped due reviews without sibling burying (matches deck_due_tree)
        self.new_limit_after_reviews: int | None = None  # remaining review budget for new cards when !new_ignore_review_limit
        self.blocked_interday = 0  # interday learning cards deferred by RWKV repeat spacing
        # called (on the engine's thread) when every card's prediction has been made
        # again and installed: the application draws the review count again then
        self.on_full_pass: Callable[[], None] | None = None
        self._targets_stale = False
        self._after_rollback: list[int] = []
        self._retention: dict[int, float] = {}
        self.failures = 0
        self.undone: int | None = None  # the card whose answer was undone last: shown again first
        # --- the queue, as the fork keeps it between updates of its scores ---
        self.scores_at = 0.0  # when the predictions at hand were installed
        self._popped: set[int] = set()  # answered since: not in the queue until predicted again
        self._answered_in_pass: set[int] = set()  # answered while a pass was running
        self._wanted = False  # an answer came while a pass was running: another one after it
        self._wanted_full = False  # a full refresh was requested while a partial pass ran
        self._wanted_only: Callable[[], list[int]] | None = None
        self.session_answers = 0  # answers since this deck was opened
        self._answered: list[int] = []  # the cards of the answers the last `sync` took in
        self._carried: list[int] = []  # the same for answers a search took in since the last pick
        self._carried_count = 0
        self.salt = 0  # the draw of the random order; a new one with every update
        self.head_kind = "review"  # what `pick` returned: a review card, or one in a learning step of days
        self.head_undone = False  # it is the card whose answer was undone: before anything else
        self.head_score: tuple[int, float | None] = (0, None)  # that card and the prediction it was picked on
        self.queue_ids: list[int] = []
        self.main_left = 0  # reviews and day-learning cards still to come, for the place of new cards
        self.mix = [0, 0, 0, 0]  # deck, day, new cards answered, reviews answered: the fork's NewReviewMixProgress
        self._mix_log: list[int] = []
        self.refreshes = {"exact": 0, "background": 0, "candidates": 0, "single": 0, "quick": 0}
        self.fast_query_failed = False  # a fast pass's check found a difference beyond the margin
        # (I11) told the model's prediction before each answer taken in, as a
        # replay of the history records it: the answer's row of the stored
        # calibration data. None: answers are given without asking.
        self.recorder: Callable[[list[history.Review], list[float | None]], None] | None = None
        self.record_limit = 8  # answers taken in at once that are recorded (the engine adds as many one by one)
        self._records = False  # the engine can (`answer` with `record`, its second protocol)

    # ---- start-up -------------------------------------------------------

    def start(self, progress: Callable[[str], None] | None = None, confirm_build: Callable[[], bool] | None = None, replayed: Callable[[int, int], None] | None = None) -> None:
        """Brings the engine to the state of the whole review log.

        `confirm_build` is asked when there is no saved state to go on from
        and the whole history would have to be replayed (the fork asks its
        user then); if it says no, `Declined` is raised. `replayed` is told
        how far the replay is (reviews done, of how many).

        Where a saved state is described for this model and start of day, it
        is loaded and every card predicted from it while the review log is
        read (`_load_ahead`); those predictions are kept if the state then
        proves to be that of the whole log, else the start goes on as if
        nothing had been loaded."""
        say = progress or (lambda text: None)
        started = time.time()
        self.status = "reading the review log"
        say(self.status)
        with self._starting_col:
            if self._closed:
                raise EngineError("stopped while starting")
            # the raw log as it is now, to tell later whether a sync changed its past
            newest = self.col.db.scalar("select max(id) from revlog") or 0
            mark = (newest, *self.col.db.first("select count(), coalesce(sum(id % 1000003), 0) from revlog where id <= ?", newest))
            self.day0 = history.day0(self.col)
            meta = self._saved_meta() if self.fast_paths else None
            ahead: _LoadAhead | None = None
            if meta is not None:
                self._start_engine()
                # (the predictions need the candidates; read again where they are thrown away)
                self.load_candidates()
                ahead = _LoadAhead(self)
            latest: dict[int, Any] = {}
            # (an answer made meanwhile comes with the first pick)
            reviews = history.reviews(self.col, upto=newest, latest=latest, start_of_day0=self.day0)
            self.presets = history.deck_presets(self.col)
        self.timings["read_history"] = time.time() - started
        if self._closed:
            if ahead is not None:
                ahead.drop()
            raise EngineError("stopped while starting")
        if self.engine is None:
            self._start_engine()
        assert self.engine is not None
        ids = [r.id for r in reviews]
        if ahead is not None:
            # (a state that is not the one its description is of, after a
            # save that was cut short between the two files, does not count)
            assert meta is not None  # (a load ahead is of a state with its description)
            held = self._held(meta, ids) if ahead.loaded() and ahead.reviews == meta["count"] else 0
            if not held or held < len(ids):
                ahead.drop()  # its predictions are not of the whole log
                if not held:
                    self.engine.reset()
                ahead = None
        else:
            held = self._load_saved(ids)
        tail = reviews[held:]
        self.built = bool(tail) and not held  # the whole history is replayed
        if self.built and confirm_build is not None and not confirm_build():
            self.engine.close(wait=0)
            self.engine = None
            self.status = "not built"
            raise Declined("no saved state, and building one was declined")
        if self._closed:
            raise EngineError("stopped while starting")
        self.status = f"replaying {len(tail):,} reviews"
        say(self.status)
        replay_started = time.time()
        if replayed is None:
            if tail:  # (and with none, does not wait for the predictions under way)
                self.engine.add(tail, self.presets)
                self.engine.stats(timeout=7200)  # waits until they are in the state
        else:
            # in parts, to say how far it is: the engine answers when a part is in the state
            for index in range(0, len(tail), 20_000):
                replayed(index, len(tail))
                self.engine.add(tail[index : index + 20_000], self.presets)
                self.engine.stats(timeout=7200)
            replayed(len(tail), len(tail))
        self.timings["replay"] = time.time() - replay_started
        self.timings["replayed"] = len(tail)
        self.previous = latest
        self._previous_undo = []
        self._given.clear()
        self._given_marks.clear()
        self._saved_ahead = False
        self.last_answer = {}
        for r in reviews:
            self.last_answer[r.card] = r.id
        self.ids = array("q", ids)
        self.count = len(reviews)
        self.last_id = ids[-1] if ids else 0
        self._seen_max_id = max(newest, self.last_id)
        self._log_mark = mark
        if tail or not held:
            try:
                self.save()
            except (EngineError, OSError) as err:
                # (a full disk, say) the model works without a saved state;
                # only an undo will then stop it
                self.last_error = f"could not save the state: {err}"
        try:
            hello = self.engine.hello() or {}
            self._records = "answer" in (hello.get("operations") or ())
        except EngineError:
            self._records = False
        self.status = "predicting recall"
        say(self.status)
        predicting = time.time()
        if ahead is None or not ahead.predicted():
            with self._starting_col:
                if self._closed:
                    raise EngineError("stopped while starting")
                self.load_candidates()
            self.refresh_all(block=True)
        self.timings["predict"] = time.time() - predicting
        self.timings["start"] = time.time() - started
        if self._closed:
            raise EngineError("stopped while starting")
        self.ready = True
        self.status = "ready"
        say(self.status)

    def _start_engine(self) -> None:
        self.engine = Engine(
            self.model,
            self.config["precision"],
            self.day0,
            log_path=os.path.join(self.state_dir, "engine.log"),
            run_dir=self.state_dir,
            instant_model=self.instant_model,
        )
        if self._closed:  # closed while the engine was being started
            self.engine.close(wait=0)
            raise EngineError("stopped while starting")

    def _saved_meta(self) -> dict[str, Any] | None:
        """The description of the saved state, if it is one for this model,
        precision and start of day."""
        try:
            with open(self.meta_path) as file:
                meta = json.load(file)
            if meta["model"] == self._identity() and meta.get("day0") == self.day0 and isinstance(meta["count"], int) and isinstance(meta["digest"], str):
                return meta
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def _held(self, meta: dict[str, Any], ids: list[int]) -> int:
        """How many reviews of today's history the loaded state described by
        `meta` stands for: all it holds if they begin today's history, else 0."""
        count = meta["count"]
        if count > len(ids) or _digest(ids[:count]) != meta["digest"]:
            return 0
        self.saved_count = count
        self.saved_last_id = ids[count - 1] if count else 0
        self._saved_ids = array("q", ids[:count])
        return count

    def _load_saved(self, ids: list[int]) -> int:
        """Loads the saved state if it is a prefix of today's history.
        Returns how many reviews the engine then holds."""
        assert self.engine is not None
        try:
            with open(self.meta_path) as file:
                meta = json.load(file)
            count = meta["count"]
            same_model = meta["model"] == self._identity() and meta.get("day0") == self.day0
            if not same_model or count > len(ids) or _digest(ids[:count]) != meta["digest"]:
                return 0
            started = time.time()
            loaded = self.engine.load(self.state_path)
            self.timings["load_state"] = time.time() - started
            if loaded.get("reviews") != count:
                # not the state the description is of (a save cut short
                # between the two files): the history is replayed
                self.engine.reset()
                return 0
            return self._held(meta, ids)
        except (OSError, ValueError, KeyError, EngineError):
            self.engine.reset()
            return 0

    def save(self) -> None:
        """Writes the state, and what history it stands for, to disk."""
        assert self.engine is not None
        started = time.time()
        temporary = self.state_path + ".partial"
        self.engine.save(temporary)
        os.replace(temporary, self.state_path)
        meta_tmp = self.meta_path + ".partial"
        with open(meta_tmp, "w") as file:
            json.dump(
                {
                    "count": self.count,
                    "digest": _digest(self.ids),
                    "model": self._identity(),
                    # the model counts in days: another start of day or time zone is another state
                    "day0": self.day0,
                },
                file,
            )
        os.replace(meta_tmp, self.meta_path)
        self.saved_count = self.count
        self.saved_last_id = self.last_id
        self._saved_ids = array("q", self.ids)
        self._saved_ahead = False
        self._previous_undo = []
        self.timings["save_state"] = time.time() - started

    def _identity(self) -> list[str]:
        """What a saved state is of: the model, its precision, and the model
        beside it, if any (a pair's state holds both). A state the
        WebAssembly engine built says so: that engine computes as Windows x64
        does (engine/wasm/ucrt-math), which earlier ones did not, so a state
        of an earlier one is built again rather than carried on."""
        identity = [self.model, self.config["precision"]] + ([self.instant_model] if self.instant_model else [])
        if engine_mode() == WASM:
            identity.append(WASM_ARITHMETIC)
        return identity

    @property
    def recall_model(self) -> str:
        """The model whose predictions RWKV-Instant uses (of a pair, the second)."""
        return self.instant_model or self.model

    def forget_saved_state(self) -> None:
        """The next start replays the whole history."""
        forget_saved_state(self.state_dir)
        self.saved_count = self.count  # nothing to save on the way out
        self._saved_ahead = False

    def close(self, save: bool = True) -> None:
        """Stops the engine. Also while `start` is still running in another
        thread: that then ends with an EngineError."""
        self._closed = True
        self._pass_cancel.set()
        engine, was_ready = self.engine, self.ready
        self.ready = False
        if not was_ready:
            if engine is not None:
                engine.close(wait=0)  # in the middle of a replay: do not wait for it
            # Wait for any active start() SQLite read to finish before Anki closes col.
            with self._starting_col:
                pass
            return
        if engine is None:
            return
        with self._busy:
            try:
                if self.needs_rebuild:
                    # the state holds history that no longer counts (a card
                    # learned afresh, an undo it could not follow): replay next time
                    self.forget_saved_state()
                elif save and engine.alive() and (self.count != self.saved_count or self._saved_ahead):
                    if self.fast_paths and not self.log_unchanged():
                        # A sync brought reviews older than answers the state
                        # holds: it is no longer one the history begins with,
                        # and saved it would be replayed whole at the next start.
                        # The state saved before may still be one: kept.
                        pass
                    else:
                        self.save()
            except (EngineError, OSError):
                pass
            finally:
                engine.close()
                self.engine = None

    def fail(self, error: Exception) -> None:
        """The engine stopped or does not answer: Anki's own order from here
        on, until the add-on is started again."""
        self.ready = False
        self.failures += 1
        self.status = f"stopped: {error}"
        self._pass_cancel.set()
        engine, self.engine = self.engine, None
        if engine is not None:
            engine.close(wait=0)

    # ---- keeping in step with the review log -----------------------------

    def sync(self) -> int:
        """Gives the engine the answers made since the last call. Returns how
        many. Answers that were undone are taken back (`_rollback`)."""
        assert self.engine is not None
        max_id = self.col.db.scalar("select max(id) from revlog") or 0
        if max_id == self._seen_max_id:
            return 0
        gone = 0
        if self.last_id and (max_id < self.last_id or not self.col.db.scalar("select 1 from revlog where id = ?", self.last_id)):
            gone = self.last_id
            self._rollback()
        new = history.reviews(self.col, after=self.last_id)
        if not new:
            if max_id > self._log_mark[0]:
                self._extend_log_mark(max_id)
            self._seen_max_id = max_id
            return 0
        if any(r.id > gone for r in new):
            self.undone = None  # an answer was given since the undo
        if self._presets_stale or any(r.deck not in self.presets for r in new):
            self.presets = history.deck_presets(self.col)
            self._presets_stale = False
        fixed = []
        prev_mark = self._log_mark
        for idx, r in enumerate(new):
            previous = self.previous.get(r.card)
            # a review card's repeat within a day goes to the model as the fork gives it
            fed, made_up = history.fed_type(r.log, r.id, previous, self.day0)
            if fed == 0:
                # a learning answer starts the card's history only if it is the
                # first row or follows an answer of another type
                is_start = previous is None or previous[2] != 0
                if is_start and previous is not None:
                    self.needs_rebuild = True  # the card's older history no longer counts
                r = r._replace(kind=0 if is_start else 1)
            else:
                r = r._replace(kind=fed + 1)
            self._previous_undo.append((r.card, previous))
            self._given.append((r.id, r.card, previous))
            self._given_marks.append(prev_mark if idx == 0 else None)
            self.previous[r.card] = (r.id, r.rating, fed, made_up and fed == 3)
            fixed.append(r)
        recorder = self.recorder
        if recorder is not None and self._records and len(fixed) <= self.record_limit:
            # The same state as `add` gives (the engine adds up to 8 answers
            # one by one either way), and the prediction before each answer,
            # told when the engine has them in; nothing waits for that.
            given = list(fixed)

            def told(answered: Any) -> None:
                try:
                    recorder(given, list(answered.p_recall or [None] * len(given)))
                except Exception as err:  # a missing row only costs a recompute
                    self.last_error = f"recording an answer's prediction: {err}"

            self.engine.answer_later(fixed, self.presets, told)
        else:
            self.engine.add(fixed, self.presets)  # (does not wait for a pass that is running)
        with self._lock:
            for r in fixed:
                self.recent.append((r.card, r.id / 1000))
                self.last_answer[r.card] = r.id
        self._decks = None  # the decks' counts for today moved
        if self._recent_by_deck is not None:
            home: dict[int, int] = {}
            cids = list({int(r.card) for r in fixed})
            for index in range(0, len(cids), 1000):
                cards = ",".join(str(c) for c in cids[index : index + 1000])
                home.update(self.col.db.all(f"select id, case when odid != 0 then odid else did end from cards where id in ({cards})"))
            for r in fixed:
                h = home.get(int(r.card))
                if h is not None:
                    lst = self._recent_by_deck.setdefault(int(h), [])
                    lst.insert(0, (int(r.id), int(r.card)))
                    if len(lst) > self._recent_k:
                        del lst[self._recent_k :]
        self._recheck_candidates([r.card for r in fixed])
        self._answered = [r.card for r in fixed]
        with self._lock:
            self._answered_in_pass.update(self._answered)
        self.ids.extend(r.id for r in fixed)
        self.count += len(fixed)
        self.last_id = fixed[-1].id
        self._seen_max_id = max(max_id, self.last_id)
        self._extend_log_mark(self._seen_max_id)
        self._pick_cache = None
        return len(fixed)

    def sync_for_search(self) -> None:
        """`sync` outside a pick (a search needs every answer in the engine):
        the next pick still treats the answers as new."""
        count = self.sync()
        if count:
            self._carried.extend(self._answered)
            self._carried_count += count

    def _extend_log_mark(self, upto: int) -> None:
        marked, rows, total = self._log_mark
        if upto <= marked:
            return
        more, more_total, resets = self.col.db.first(
            "select count(), coalesce(sum(id % 1000003), 0), coalesce(sum(type = 4 and ease = 0 and factor = 0), 0) "
            "from revlog where id > ? and id <= ?",
            marked,
            upto,
        )
        if resets:
            self.needs_rebuild = True  # a card was reset: its older reviews no longer count
        self._log_mark = (upto, rows + more, total + more_total)

    def log_unchanged(self) -> bool:
        """Whether the review log up to the last answer taken in is what it
        was: false after a sync brought older reviews from another device,
        or took some away. Newer ones are taken in by the next pick."""
        with self._busy:
            marked, rows, total = self._log_mark
            now = self.col.db.first("select count(), coalesce(sum(id % 1000003), 0) from revlog where id <= ?", marked)
            return (rows, total) == (now[0], now[1])

    def _rollback(self) -> None:
        """Answers the engine has are gone from the review log (an undo, of
        one answer or of several; an undo of something else that took an
        answer with it): the engine takes them back by its `undo` where it
        still can, else the saved state is loaded again."""
        assert self.engine is not None
        self._pass_cancel.set()
        taken = self._take_back() if self.fast_paths else None
        popped_pre_save = False
        if taken is not None:
            undone_cards, restored_mark = taken
            # the card of the answer that is gone: Anki shows it again after an undo
            undone: int | None = undone_cards[-1]
            touched = list(dict.fromkeys(undone_cards))
            reloaded = False
        else:
            undone = next((card for card, at in self.last_answer.items() if at == self.last_id), None)
            # the cards answered since the save: predicted again before the next card
            touched = [card for card, _ in self._previous_undo]
            popped_pre_save = self._reload()
            restored_mark = None
            reloaded = True
        pop_mix = len(undone_cards) if taken is not None else 1
        for _ in range(min(pop_mix, len(self._mix_log))):
            self.mix[self._mix_log.pop()] -= 1
        self.count = len(self.ids)
        self.last_id = self.ids[-1] if self.ids else 0
        self._seen_max_id = self.last_id
        newest = self.last_id
        if popped_pre_save:
            # Refresh `self.previous` for any card whose latest recorded review was popped.
            stale = [cid for cid, prev in self.previous.items() if prev[0] > newest]
            if stale:
                latest_now: dict[int, Any] = {}
                history.reviews(self.col, upto=newest, latest=latest_now, start_of_day0=self.day0)
                for cid in stale:
                    if cid in latest_now:
                        self.previous[cid] = latest_now[cid]
                    else:
                        self.previous.pop(cid, None)
        if restored_mark is not None and restored_mark[0] == newest:
            self._log_mark = restored_mark
        else:
            self._log_mark = (newest, *self.col.db.first("select count(), coalesce(sum(id % 1000003), 0) from revlog where id <= ?", newest))
        if not popped_pre_save:
            with self._lock:
                self._popped.clear()
                self.recent.clear()
                for cid in set(touched):
                    prev = self.previous.get(cid)
                    if prev is None:
                        self.last_answer.pop(cid, None)
                    else:
                        self.last_answer[cid] = prev[0]
                if undone is not None:
                    # its prediction is of after the answer: made again before the next pick
                    self.recent.append((undone, time.time()))
        else:
            with self._lock:
                self._popped.clear()
                self.recent.clear()
                # (history.LATEST_ANSWERS_SQL, read faster)
                self.last_answer = history.latest_answers(self.col)
                if undone is not None:
                    # its prediction is of after the answer: made again before the next pick
                    self.recent.append((undone, time.time()))
        self._decks = None
        self._recent_by_deck = None
        self._recent_k = 0
        self.undone = undone
        if touched:
            self._recheck_candidates(touched)  # they may be back in the review queue
        elif undone is not None:
            self._recheck_candidates([undone])  # it may be back in the review queue
        # the predictions at hand are an answer off: the cards affected are
        # predicted again before the next card, all behind it
        self._after_rollback = touched
        self._pick_cache = None
        self.timings["rollbacks"] = self.timings.get("rollbacks", 0) + 1

    def _take_back(self) -> tuple[list[int], tuple[int, int, int] | None] | None:
        """The answers at the end of `ids` that are gone from the review log,
        taken back by the engine's `undo`: to the last bit the state of
        before them. None, with nothing changed, where it cannot be done:
        they are not all answers `sync` gave the engine one at a time and it
        still keeps (a replay came after them, or a state was loaded, or more
        than it keeps were given since), or the engine has no `undo` (the
        first protocol)."""
        assert self.engine is not None
        given = list(self._given)
        if not given or not self.ids:
            return None
        # which of the last answers given are gone
        reach = min(len(given), len(self.ids))
        low = len(self.ids) - reach
        present = set(self.col.db.list("select id from revlog where id >= ?", self.ids[low]))
        start = len(self.ids)
        while start > low and self.ids[start - 1] not in present:
            start -= 1
        if start == len(self.ids):
            return None
        if start == low and low > 0 and not self.col.db.scalar("select 1 from revlog where id = ?", self.ids[low - 1]):
            return None  # more is gone than was given since
        gone = list(self.ids[start:])
        taken = given[len(given) - len(gone) :]
        if [rid for rid, _, _ in taken] != gone:
            return None
        try:
            undone = self.engine.undo(ids=gone)
        except EngineError:
            if not self.engine.alive():
                raise
            return None  # refused, nothing changed
        if sorted(undone) != sorted(gone):
            raise EngineError(f"the engine took back other answers than those asked for ({len(undone)} of {len(gone)})")
        del self.ids[start:]
        for _rid, card, before in reversed(taken):
            if before is None:
                self.previous.pop(card, None)
            else:
                self.previous[card] = before
        restored_mark: tuple[int, int, int] | None = None
        for _ in taken:
            self._given.pop()
            if self._given_marks:
                restored_mark = self._given_marks.pop()
        since = min(len(gone), len(self._previous_undo))
        del self._previous_undo[len(self._previous_undo) - since :]
        if start < self.saved_count:
            # The saved state holds answers that are gone now. The state
            # here does not: it is saved on the way out, and loaded again
            # (the old way back) it is the one with those answers.
            self._saved_ahead = True
        self.timings["undone_by_engine"] = self.timings.get("undone_by_engine", 0) + 1
        return [card for _rid, card, _before in taken], restored_mark

    def _reload(self) -> bool:
        """Back to the saved state, then on from there with what is left of
        the review log (`sync` gives it again): the way back where the
        engine's `undo` cannot be used. Returns True if an answer from before
        the saved state was also gone."""
        assert self.engine is not None
        self.engine.load(self.state_path)
        if self._saved_ahead:
            self.ids = array("q", self._saved_ids)  # (answers taken back by `undo` since the save, back in it)
            self._saved_ahead = False
        else:
            del self.ids[self.saved_count :]
        # what was known of each card's latest review when the state was saved
        for card, before in reversed(self._previous_undo):
            if before is None:
                self.previous.pop(card, None)
            else:
                self.previous[card] = before
        self._previous_undo = []
        self._given.clear()  # (the engine keeps none after a load)
        self._given_marks.clear()
        # An answer made while the model was starting can be in the saved
        # state and be undone later. The state cannot lose it: go on with it
        # (one answer too many for a session) and replay everything next time.
        popped_pre_save = False
        while self.ids and not self.col.db.scalar("select 1 from revlog where id = ?", self.ids[-1]):
            self.ids.pop()
            self.needs_rebuild = True
            popped_pre_save = True
        self.timings["reloads"] = self.timings.get("reloads", 0) + 1
        return popped_pre_save

    # ---- candidates and decks ------------------------------------------------

    # Every card in the review queue, whatever its type, as the fork's queue
    # builder gathers them (review_cards_in_active_decks.sql: `queue = 2`):
    # with "Skip learning/relearning queues" a lapsed card stays in the review
    # queue as a relearning card (type 3), and the fork ranks it by recall
    # like any other; left out here, it would count as due by its date.
    _CANDIDATES = (
        "select id, did, case when odid != 0 then odid else did end, due, ivl, factor, nid, ord, "
        "fnvhash(id, mod), extract_fsrs_variable(data, 'd') from cards where queue = 2"
    )

    @staticmethod
    def _card(row: Any, deck: Deck) -> Card:
        did, home, due, ivl, factor, nid, ord_, tie, difficulty = row
        return Card(
            did,
            deck.target,
            deck.preset.enabled,
            due,
            ivl,
            factor,
            deck.preset.ignore_limit_same_day,
            home,
            nid,
            ord_,
            tie,
            difficulty,
            max(_f32(deck.target), _SMALLEST_TARGET),
        )

    # The decks and presets as stored, row for row: a deck's dictionary (and
    # so its entry below) is made from its row alone, a preset's likewise.
    _DECK_ROWS = "select id, name, mtime_secs, usn, common, kind from decks"
    _PRESET_ROWS = "select id, name, mtime_secs, usn, config from deck_config"

    def decks(self) -> dict[int, Deck]:
        """Every deck with its preset's RWKV settings and what its review
        limit leaves for today. Read again after each answer and each change:
        the decks whose rows changed (an answer changes the counts of a few),
        or all of them when a preset, a name, the set of decks, the day or a
        setting they depend on changed."""
        today = self.col.sched.today
        key = (self.last_id, today)
        if self._decks is not None and self._decks[0] == key:
            return self._decks[1]
        default_on = bool(self.config["presets_without_a_choice_use_rwkv"])
        count_new = not self.collection_settings().new_ignore_review_limit
        # (read before the dictionaries: what is kept is never newer than the rows it is kept for)
        rows = {row[0]: row for row in self.col.db.all(self._DECK_ROWS)}
        stored = self.col.db.all(self._PRESET_ROWS)
        context = (today, count_new, default_on)
        kept = self._deck_rows
        changed: list[int] | None = None
        if kept is not None and kept[0] == context and kept[2] == stored and kept[1].keys() == rows.keys():
            before = kept[1]
            changed = [did for did, row in rows.items() if before[did] != row]
            if any(before[did][1] != rows[did][1] for did in changed):
                changed = None  # a name: where the decks stand in the tree
        if changed is None:
            out, new_today = self._read_decks(today, count_new, default_on)
            self._tree_epoch += 1
            self._tree_cache = None
        else:
            out, new_today = dict(self._decks_read), dict(self.new_today)
            if changed:
                presets, parsed, ids = self._deck_context
                for did in changed:
                    deck = self.col.decks.get(did, default=False)
                    if deck:
                        out[int(did)], new_today[int(did)] = self._deck_entry(deck, today, count_new, presets, parsed, ids)
        self._deck_rows = (context, rows, stored)
        self._decks_read = out
        # (A review card's second and later answers of a day do not count
        # against the limit where the preset says so: they are not in the
        # decks' counts, patch.py sees to that when they are answered.)
        self.new_today = new_today
        self._decks = (key, out)
        self._filtered_waiting = None
        return out

    def _read_decks(self, today: int, count_new: bool, default_on: bool) -> tuple[dict[int, Deck], dict[int, int]]:
        """`decks` for every deck."""
        presets = {int(conf["id"]): conf for conf in self.col.decks.all_config()}
        parsed: dict[int, settings.PresetSettings] = {}
        rows = self.col.decks.all()
        ids = {deck["name"]: int(deck["id"]) for deck in rows}
        self._deck_context = (presets, parsed, ids)
        self._default_on = default_on
        out: dict[int, Deck] = {}
        new_today: dict[int, int] = {}
        for deck in rows:
            did = int(deck["id"])
            out[did], new_today[did] = self._deck_entry(deck, today, count_new, presets, parsed, ids)
        return out, new_today

    def _deck_entry(self, deck: dict[str, Any], today: int, count_new: bool, presets: dict[int, Any], parsed: dict[int, settings.PresetSettings], ids: dict[str, int]) -> tuple[Deck, int]:
        """A deck's entry in `decks`, and the new cards studied in it today."""
        name = deck["name"]
        parent = ids.get(name.rsplit("::", 1)[0]) if "::" in name else None
        day, done = deck.get("revToday", [today, 0])
        done = int(done) if day == today else 0
        new_day, new_done = deck.get("newToday", [today, 0])
        studied_new = int(new_done) if new_day == today else 0
        new_done = studied_new if count_new else 0
        if deck.get("dyn"):
            return Deck(name, parent, _OFF, 0.9, 1 << 30, done, False, False, False, 9999, True), studied_new
        conf = presets.get(int(deck.get("conf", 1))) or presets.get(1) or {}
        conf_id = int(conf.get("id", 1))
        if conf_id not in parsed:
            parsed[conf_id] = settings.preset_settings(conf, self._default_on)
        own = deck.get("desiredRetention")
        if own:
            # a deck's own value is kept as a percentage, a preset's as a fraction
            target = float(own) / 100 if float(own) > 1 else float(own)
        else:
            target = float(conf.get("desiredRetention", 0.9))
        limit = None
        for_today = deck.get("reviewLimitToday")
        if for_today and for_today.get("today") == today:
            limit = for_today.get("limit")
        if limit is None:
            limit = deck.get("reviewLimit")
        if limit is None:
            limit = conf.get("rev", {}).get("perDay", 200)
        limit = int(limit) - new_done  # (less the new cards that count against it)
        rev_rem = max(0, limit - done)
        new_limit = None
        new_for_today = deck.get("newLimitToday")
        if new_for_today and new_for_today.get("today") == today:
            new_limit = new_for_today.get("limit")
        if new_limit is None:
            new_limit = deck.get("newLimit")
        if new_limit is None:
            new_limit = conf.get("new", {}).get("perDay", 20)
        new_rem = int(new_limit) - studied_new
        if count_new:
            new_rem = min(new_rem, limit - done)
        new_rem = max(0, new_rem)
        respect = bool(deck.get(settings.DECK_SUBDECK_MINIMUMS_KEY, False))
        bury_reviews = bool(conf.get("rev", {}).get("bury", False))
        bury_interday = bool(conf.get("buryInterdayLearning", False))
        return Deck(name, parent, parsed[conf_id], target, rev_rem, done, respect, bury_reviews, bury_interday, new_rem, False), studied_new

    def waiting_in_filtered_decks(self) -> dict[int, int]:
        """How many cards of each deck wait in a filtered deck's review or
        interday-learning queue (read again with the decks)."""
        self.decks()  # (which forgets the counts when it reads the decks again)
        if self._filtered_waiting is None:
            rows = self.col.db.all("select odid, count() from cards where odid != 0 and queue in (2, 3) group by odid")
            self._filtered_waiting = {int(home): int(count) for home, count in rows}
        return self._filtered_waiting

    def load_candidates(self) -> None:
        """Every card in the review queue, with its deck and target."""
        decks = self.decks()
        cards: dict[int, Card] = {}
        by_deck: dict[int, dict[int, Card]] = {}
        for row in self.col.db.all(self._CANDIDATES):
            cid, did, home = row[0], row[1], row[2]
            deck = decks.get(home) or decks.get(did)
            if deck is not None:
                card = self._card(row[1:], deck)
                cards[cid] = card
                by_deck.setdefault(card.deck, {})[cid] = card
        with self._lock:
            before = self.cards
            self.cards = cards
            self.cards_by_deck = by_deck
            self._cards_by_deck_for = cards
            self._version += 1
            # cards the model ranks from now on (RWKV-Instant was turned on
            # for their preset, or they came into such a deck)
            newly = [cid for cid, card in cards.items() if card.on and cid not in self.scores and not (cid in before and before[cid].on)]
        self._targets_stale = False
        self._pick_cache = None
        if newly and self.ready and self.engine is not None:
            # predicted before the first card, as the fork scores its queue
            # anew after a change to decks or presets
            size = int(self.config["full_refresh_slice"])
            for index in range(0, len(newly), size):
                self._score_now(newly[index : index + size])

    def _recheck_candidates(self, changed: list[int]) -> None:
        """An answered card may have left the review queue (into learning
        steps, or suspended as a leech) or have entered it; Anki may have
        buried its siblings."""
        if not changed:
            return
        unique = list({int(c) for c in changed})
        touched: set[int] = set(unique)
        for index in range(0, len(unique), 1000):
            ids = ",".join(str(c) for c in unique[index : index + 1000])
            touched.update(self.col.db.list(f"select id from cards where nid in (select nid from cards where id in ({ids}))"))
        rows: dict[int, tuple] = {}
        touched_list = list(touched)
        for index in range(0, len(touched_list), 1000):
            ids = ",".join(str(c) for c in touched_list[index : index + 1000])
            for row in self.col.db.all(f"{self._CANDIDATES} and id in ({ids})"):
                rows[row[0]] = row[1:]
        decks = self.decks()
        with self._lock:
            by_deck = self._by_deck()
            for cid in touched:
                old = self.cards.get(cid)
                row = rows.get(cid)
                deck = decks.get(row[1]) or decks.get(row[0]) if row else None
                if deck is not None:
                    card = self._card(row, deck)
                    self.cards[cid] = card
                    if old is not None and old.deck != card.deck:
                        prev_bucket = by_deck.get(old.deck)
                        if prev_bucket is not None:
                            prev_bucket.pop(cid, None)
                    by_deck.setdefault(card.deck, {})[cid] = card
                else:
                    if old is not None:
                        prev_bucket = by_deck.get(old.deck)
                        if prev_bucket is not None:
                            prev_bucket.pop(cid, None)
                    self.cards.pop(cid, None)
            self._version += 1

    def _by_deck(self) -> dict[int, dict[int, Card]]:
        """`self.cards` grouped by deck, rebuilt automatically if `self.cards`
        was replaced directly (caller holds `self._lock`)."""
        if self._cards_by_deck_for is not self.cards:
            by_deck: dict[int, dict[int, Card]] = {}
            for cid, card in self.cards.items():
                by_deck.setdefault(card.deck, {})[cid] = card
            self.cards_by_deck = by_deck
            self._cards_by_deck_for = self.cards
        return self.cards_by_deck

    @property
    def targets(self) -> dict[int, float]:
        """The cards the model ranks, with their target retention."""
        return {cid: card.target for cid, card in self.cards.items() if card.on}

    def settings_changed(self, decks: bool = True, queue: bool = True) -> None:
        """Deck options or decks (`decks`), or cards, were changed from
        outside the reviewer: read the candidates and their targets again.
        The predictions at hand stay good. `queue`: the fork builds its
        queue anew after such a change (not when the add-on itself only
        found a card gone)."""
        if queue:
            self.queue_changed()
        self._decks = None
        self._tree_epoch += 1
        self._tree_cache = None
        self._recent_by_deck = None
        self._recent_k = 0
        self._collection_settings = None
        self._targets_stale = True
        self._pick_cache = None
        if decks:
            self._presets_stale = True

    def collection_settings(self) -> settings.CollectionSettings:
        """The collection-wide options, read again after a change and at
        least every half minute."""
        kept = self._collection_settings
        if kept is None or time.time() - kept[0] > 30:
            kept = (time.time(), settings.collection_settings(self.col))
            self._collection_settings = kept
        return kept[1]

    # ---- predictions ------------------------------------------------------

    def _join(self, thread: threading.Thread | None) -> None:
        """Waits for a thread that asks the engine (see the top of this file)."""
        if thread is not None and thread.is_alive():
            join_thread(thread)

    def refresh_all(self, block: bool = False, only: Callable[[], list[int]] | None = None) -> None:
        """Predicts every candidate again and installs the predictions
        together when all are made: the queue is then as the fork rebuilds
        it from fresh scores. A slice at a time, so that an answer never
        waits long for the engine. `only`: these cards instead of all, put in
        among the predictions at hand (the fork's "Use faster, approximate
        queue updates"). While a pass is running another is not started: it
        is made when that one ends."""
        with self._lock:
            existing = self._pass_thread
            if existing is not None and existing.is_alive():
                if not block:
                    self._wanted = True
                    if only is None:
                        self._wanted_full = True
                        self._wanted_only = None
                    elif not self._wanted_full:
                        self._wanted_only = only
                    return
        if existing is not None and existing.is_alive():
            self._join(existing)
        with self._lock:
            self._pass_cancel.clear()
            self._wanted = False
            self._wanted_full = False
            self._wanted_only = None
        engine = self.engine
        size = int(self.config["full_refresh_slice"])

        def one_pass(selector: Callable[[], list[int]] | None) -> bool:
            started = time.time()
            with self._lock:
                cards = selector() if selector is not None else [cid for cid, card in self.cards.items() if card.on]
                self._answered_in_pass = set()
            fast = self._fast_queries()
            fresh: dict[int, float] = {}
            moments: list[tuple[list[int], int]] = []  # each slice and when it was predicted
            for index in range(0, len(cards), size):
                while self._foreground.is_set():  # a pick is waiting for the engine
                    time.sleep(0.002)
                if self._pass_cancel.is_set() or engine is None:
                    return False
                part = cards[index : index + size]
                now = int(time.time() * 1000)
                try:
                    fresh.update(engine.query(part, now, fast=fast))
                except EngineError:
                    return False
                moments.append((part, now))
            if fast and not self._confirm_exactly(fresh, moments):
                return False
            with self._lock:
                if self._pass_cancel.is_set():
                    return False
                if selector is None:
                    scores = fresh
                else:
                    scores = dict(self.scores)
                    for cid in cards:
                        if cid in fresh:
                            scores[cid] = fresh[cid]
                        else:
                            scores.pop(cid, None)
                # A card answered while the pass ran was predicted before its
                # answer or after it: it stays out of the queue until the next
                # pass, unless it was predicted by itself since.
                late = set()
                for cid in self._answered_in_pass:
                    if cid in self.scores and cid not in self._popped:
                        scores[cid] = self.scores[cid]
                    else:
                        scores.pop(cid, None)
                        late.add(cid)
                self.scores = scores
                if selector is None:
                    self._popped = late
                    self.scores_at = self.full_pass_at = time.time()
                else:
                    self._popped = (self._popped - set(cards)) | late
                self.salt = int.from_bytes(os.urandom(8), "little")
                self.timings["full_pass"] = time.time() - started
                self.timings["full_pass_cards"] = len(cards)
                self._version += 1
            self._pick_cache = None
            return True

        def run() -> None:
            current_only = only
            while one_pass(current_only):
                told = self.on_full_pass
                if told is not None:
                    try:
                        told()  # (on this thread: the application moves it to its own)
                    except Exception:
                        pass
                with self._lock:
                    if not self._wanted:
                        self._pass_thread = None
                        break
                    self._wanted = False
                    if self._wanted_full:
                        current_only = None
                    elif self._wanted_only is not None:
                        current_only = self._wanted_only
                    self._wanted_full = False
                    self._wanted_only = None
            else:
                with self._lock:
                    self._pass_thread = None

        thread = threading.Thread(target=run, daemon=True)
        with self._lock:
            self._pass_thread = thread
        thread.start()
        if block:
            self._join(thread)

    def wait_for_refresh(self) -> None:
        """Returns when no pass is running (the tests, and a queue that has run empty)."""
        self._join(self._pass_thread)

    def refresh_if_stale(self) -> None:
        if time.time() - self.scores_at > float(self.config["full_refresh_max_age_secs"]):
            self.refresh_all()

    def refreshing_stale(self) -> bool:
        """Whether the predictions at hand have grown old and are being made
        again: the counts that follow from them are then not shown yet."""
        thread = self._pass_thread
        return time.time() - self.scores_at > float(self.config["full_refresh_max_age_secs"]) and thread is not None and thread.is_alive()

    def _candidates_by_order(self, order: int, limit: int) -> list[int]:
        """The cards most likely to come next, by the predictions at hand:
        the fork's `_rwkv_review_candidate_refresh_card_ids`."""
        scores, cards, by_deck, scope = self.scores, self.cards, self._by_deck(), self.scope
        mine = [cid for did in scope for cid in by_deck.get(did, ()) if cid in scores]
        if order == settings.ORDER_RECALL_DOWN:
            key = lambda cid: (-scores[cid], cid)  # noqa: E731
        elif order == settings.ORDER_OVERDUENESS:
            key = lambda cid: (scores[cid] / cards[cid].target_f32, cid)  # noqa: E731
        else:
            key = lambda cid: (scores[cid], cid)  # noqa: E731
        return heapq.nsmallest(limit, mine, key=key)

    def _refresh_behind(self, rules: settings.PresetSettings) -> None:
        """After an answer, with "Precompute next card before this card
        answer": the next card comes from the predictions at hand, and they
        are made again in the background."""
        if rules.precompute and rules.candidate_refresh and self.scores:
            order, limit = rules.review_order, rules.batch_size
            answered = list(self._answered)

            def only() -> list[int]:
                chosen = self._candidates_by_order(order, limit)
                chosen += [cid for cid in answered if cid in self.cards and self.cards[cid].on]
                chosen += [cid for cid in self._popped if cid in self.cards and self.cards[cid].on]
                return list(dict.fromkeys(chosen))

            self.refreshes["candidates"] += 1
            self.refresh_all(only=only)
        else:
            self.refreshes["background"] += 1
            self.refresh_all()

    def _fast_queries(self) -> bool:
        """Whether a full pass predicts fast and confirms exactly
        (screening.py): only the WebAssembly engine has two arithmetics."""
        engine = self.engine
        return (
            bool(self.config.get("fast_queries", True))
            and not self.fast_query_failed
            and engine is not None
            and getattr(engine, "mode", None) == WASM
        )

    def _confirm_exactly(self, fresh: dict[int, float], moments: list[tuple[list[int], int]]) -> bool:
        """Predicts exactly, each at the moment its slice was predicted, the
        cards of a fast pass that can decide something, and a sample of the
        others as a check; puts the exact predictions in `fresh`. If the
        sample is further from the fast ones than a tenth of the margin, the
        whole pass is predicted exactly instead (and the passes after it).
        False where the engine failed or the pass was cancelled."""
        engine = self.engine
        margin = float(self.config.get("fast_query_margin", 1e-4))
        lowest = int(self.config.get("fast_query_lowest", 200))
        with self._lock:
            targets = {cid: self.cards[cid].target for cid in fresh if cid in self.cards}
            # the decks as the reviewer last read them (this thread must not
            # read the collection); none yet: enough for a usual minimum
            known = self._decks[1] if self._decks is not None else None
        # (a daily minimum not yet met takes that many more beyond the due ones)
        if known is None:
            lowest += 200
        else:
            lowest += max((max(0, deck.preset.minimum_per_day - deck.done) for deck in known.values() if deck.preset.enabled), default=0)
        confirm = screening.cards_to_confirm(fresh, targets, margin, lowest)
        others = [cid for cid in fresh if cid not in confirm]
        sample = set(random.sample(others, min(len(others), int(self.config.get("fast_query_sample", 32)))))
        exact: dict[int, float] = {}
        for part, now in moments:
            ids = [cid for cid in part if cid in confirm or cid in sample]
            if not ids:
                continue
            while self._foreground.is_set():
                time.sleep(0.002)
            if self._pass_cancel.is_set() or engine is None:
                return False
            try:
                exact.update(engine.query(ids, now))
            except EngineError:
                return False
            for cid in ids:
                if cid not in exact:
                    fresh.pop(cid, None)
        worst = screening.worst_difference(fresh, exact, sample)
        self.timings["fast_query_confirmed"] = len(confirm)
        self.timings["fast_query_worst"] = worst
        if worst > margin / 10:
            # the margin no longer holds: exact from now on
            self.fast_query_failed = True
            for part, now in moments:
                try:
                    exact.update(engine.query(part, now))  # type: ignore[union-attr]
                except EngineError:
                    return False
        fresh.update(exact)
        return True

    def _score_now(self, chosen: list[int]) -> None:
        """Predicts these cards and puts them in among the predictions at hand."""
        assert self.engine is not None
        with self._lock:
            chosen = [cid for cid in dict.fromkeys(chosen) if cid in self.cards and self.cards[cid].on]
        if not chosen:
            return
        self._foreground.set()
        try:
            fresh = self.engine.query(chosen, int(time.time() * 1000))
        finally:
            self._foreground.clear()
        with self._lock:
            for cid in chosen:
                if cid in fresh:
                    self.scores[cid] = fresh[cid]
                else:
                    self.scores.pop(cid, None)
                self._popped.discard(cid)
            self._version += 1

    def refresh_quick(self) -> int:
        """Predicts again the cards that decide the next pick: those answered
        lately, and of the decks being studied those nearest their target
        (they change sides) and the lowest ones (they are shown first). For
        predictions that have grown old: a review taken up again."""
        near = int(self.config["quick_refresh_near_target"])
        lowest = int(self.config["quick_refresh_lowest"])
        with self._lock:
            scores, cards, by_deck, scope = self.scores, self.cards, self._by_deck(), self.scope
            mine = [cid for did in scope for cid, card in by_deck.get(did, {}).items() if card.on]
            known = [cid for cid in mine if cid in scores]
            chosen = [cid for cid, _ in self.recent if cid in cards and cards[cid].on]
            chosen += [cid for cid in mine if cid not in scores][:near]
            chosen += heapq.nsmallest(near, known, key=lambda cid: abs(scores[cid] - cards[cid].target))
            chosen += heapq.nsmallest(lowest, known, key=lambda cid: scores[cid])
        self.refreshes["quick"] += 1
        self._score_now(chosen)
        return len(chosen)

    def unscored(self) -> set[int]:
        """Review cards the model does not rank: no prediction, or a deck
        whose preset has RWKV-Instant off. They keep Anki's due dates."""
        with self._lock:
            return {cid for cid, card in self.cards.items() if not card.on or (cid not in self.scores and cid not in self._popped)}

    # ---- counts ---------------------------------------------------------------

    def due_by_deck(self) -> dict[int, int]:
        """How many cards of each deck are at or below their target, or have
        no prediction and are due by date (decks with RWKV-Instant on)."""
        with self._lock:
            today = self.col.sched.today
            key = (self._version, today)
            if self._due_by_deck[0] != key:
                score_of = self.scores.get
                popped = self._popped
                # (every card in the review queue, after every update: one pass, counted by Counter)
                due = [
                    card.deck
                    for cid, card in self.cards.items()
                    if card.on
                    and cid not in popped
                    and (
                        ((p := score_of(cid)) is None or p != p)
                        and card.due <= today
                        or (p is not None and p == p and p <= card.target)
                    )
                ]
                self._due_by_deck = (key, dict(Counter(due)))
            return self._due_by_deck[1]

    def _same_day_exempt_counts(self, decks: dict[int, Deck], today: int, day_start_ms: int) -> tuple[dict[int, int], dict[int, int]]:
        """Direct due review & interday-learning counts exempt from daily limits
        under 'Same-day reviews ignore review limit' (`counts.rs` / `tree.rs`)."""
        if not any(d.preset.ignore_limit_same_day for d in decks.values()):
            return {}, {}
        rev_exempt: dict[int, int] = {}
        interday_exempt: dict[int, int] = {}
        day_start_secs = day_start_ms // 1000
        with self._lock:
            last_of = self.last_answer.get
            for cid, card in self.cards.items():
                if card.due <= today and card.free_same_day and not decks.get(card.deck, Deck("", None, _OFF, 0.9, 0, 0)).filtered:
                    last = last_of(cid)
                    if last is not None and last >= day_start_ms:
                        rev_exempt[card.deck] = rev_exempt.get(card.deck, 0) + 1
        # Interday learning cards due today and reviewed today
        for cid, did, home, lrt in self.col.db.all(
            "select id, did, case when odid != 0 then odid else did end, "
            "coalesce(json_extract(data, '$.lrt'), 0) from cards where queue = 3 and due <= ?",
            today,
        ):
            cur = decks.get(int(did))
            src = decks.get(int(home))
            if cur is None or cur.filtered or src is None or not src.preset.ignore_limit_same_day:
                continue
            last = self.last_answer.get(int(cid))
            reviewed_today = (last is not None and last >= day_start_ms) or (isinstance(lrt, (int, float)) and lrt >= day_start_secs)
            if reviewed_today:
                interday_exempt[int(did)] = interday_exempt.get(int(did), 0) + 1
        return rev_exempt, interday_exempt

    def tree_counts(self, tree: Any) -> dict[int, int]:
        """Exact port of the fork's `rslib/src/decks/{counts,tree,limits}.rs`
        (`rwkv_review_queue_counts` + `sum_counts_and_apply_limits_v3`).

        Mutates `tree` in place (`new_count`, `learn_count`, `review_count`,
        `review_uncapped`) and returns `{deck_id: review_uncapped_including_children}`
        for every deck node in `tree`."""
        with self._busy:
            self.sync()
            if self._targets_stale:
                self.load_candidates()
            decks = self.decks()
            col_settings = self.collection_settings()
            today = self.col.sched.today
            now_ms = int(time.time() * 1000)
            day_start_ms = (self.col.sched.day_cutoff - 86_400) * 1000
            cap_new_to_review = not col_settings.new_ignore_review_limit
            same_day = col_settings.same_day
            filtered_waiting = self.waiting_in_filtered_decks()
            rev_exempt_base, interday_exempt_base = self._same_day_exempt_counts(decks, today, day_start_ms)

            # Collect base direct counts and subtree topology directly from Anki's tree
            base: dict[int, list[int]] = {}  # did -> [new, review, rev_exempt, intraday, interday, interday_exempt]
            subtree_nodes: dict[int, list[Any]] = {}
            node_parent: dict[int, int | None] = {}

            def collect_tree(node: Any, parent_id: int | None) -> list[Any]:
                did = int(node.deck_id)
                node_parent[did] = parent_id
                base[did] = [
                    int(node.new_uncapped),
                    int(node.review_uncapped),
                    rev_exempt_base.get(did, 0) if not node.filtered else 0,
                    int(node.intraday_learning),
                    int(node.interday_learning_uncapped),
                    interday_exempt_base.get(did, 0) if not node.filtered else 0,
                ]
                sub = [node]
                for child in node.children:
                    sub.extend(collect_tree(child, did))
                subtree_nodes[did] = sub
                return sub

            collect_tree(tree, None)

            # RemainingLimits per deck (limits.rs)
            def rem_limits(did: int, is_filtered: bool) -> tuple[int, int, bool]:
                deck = decks.get(did)
                if deck is None or is_filtered or deck.filtered:
                    return (9999, 9999, False)
                return (deck.left, deck.new_left, cap_new_to_review)

            # Precompute per-deck RWKV deltas once across the tree so deep/wide
            # hierarchies never rescan every card per ancestor scope.
            max_min_other = 0
            max_min_secs = 0
            for scope_did in subtree_nodes:
                d_obj = decks.get(scope_did)
                if d_obj is not None and not d_obj.filtered and d_obj.preset.enabled:
                    if d_obj.preset.min_other_answers > max_min_other:
                        max_min_other = d_obj.preset.min_other_answers
                    if d_obj.preset.min_seconds > max_min_secs:
                        max_min_secs = d_obj.preset.min_seconds
            recent_map = self._ensure_recent_by_deck(max_min_other) if max_min_other > 0 else {}
            all_recent_cids = {cid for lst in recent_map.values() for _rid, cid in lst[:max_min_other]} if max_min_other > 0 else set()
            max_secs_cutoff = now_ms - max_min_secs * 1000

            scoped_counts: dict[int, dict[int, list[int]]] = {}
            with self._lock:
                scores = self.scores
                last_answer = self.last_answer
                by_deck = self._by_deck()
                popped = self._popped
                score_of, last_of = scores.get, last_answer.get

                # Single pass over review cards in non-filtered decks in this tree
                rwkv_delta: dict[int, tuple[int, int]] = {}
                recent_due: dict[int, list[tuple[int, int | None, bool]]] = {}
                active_card_decks: set[int] = set()
                for did, sub in subtree_nodes.items():
                    if sub[0].filtered:
                        continue
                    bucket = by_deck.get(did)
                    if not bucket:
                        continue
                    d_rev = 0
                    d_exempt = 0
                    rec: list[tuple[int, int | None, bool]] = []
                    has_scored = False
                    for cid, card in bucket.items():
                        if not card.on or cid in popped:
                            continue
                        p = score_of(cid)
                        if p is None:
                            continue
                        has_scored = True
                        fsrs_due = card.due <= today
                        last = last_of(cid)
                        reviewed_today = last is not None and last >= day_start_ms
                        same_day_exempt = reviewed_today and card.free_same_day
                        not_finite = p != p
                        blocked_same_day = reviewed_today and not same_day
                        if not_finite or p > card.target or blocked_same_day:
                            if fsrs_due:
                                d_rev -= 1
                                if same_day_exempt:
                                    d_exempt -= 1
                        else:
                            if not fsrs_due:
                                d_rev += 1
                                if same_day_exempt:
                                    d_exempt += 1
                            if cid in all_recent_cids or (last is not None and last > max_secs_cutoff):
                                rec.append((cid, last, same_day_exempt))
                    if has_scored:
                        active_card_decks.add(did)
                        rwkv_delta[did] = (d_rev, d_exempt)
                        if rec:
                            recent_due[did] = rec

                # Compute per-scope RWKV counts (`counts.rs:rwkv_score_scope_counts`)
                for scope_did, sub in subtree_nodes.items():
                    root_deck = decks.get(scope_did)
                    if root_deck is None or root_deck.filtered or not root_deck.preset.enabled:
                        continue
                    if not any(int(n.deck_id) in active_card_decks for n in sub):
                        continue
                    rules = root_deck.preset
                    scope_ids = [int(n.deck_id) for n in sub]
                    sc: dict[int, list[int]] = {d: list(base[d]) for d in scope_ids}
                    waiting = set(self._last_answers(scope_ids, rules.min_other_answers)) if rules.min_other_answers > 0 else set()
                    latest = now_ms - rules.min_seconds * 1000

                    for n in sub:
                        did = int(n.deck_id)
                        delta = rwkv_delta.get(did)
                        if delta is None:
                            continue
                        cur_counts = sc[did]
                        d_rev, d_exempt = delta
                        rec = recent_due.get(did)
                        if rec:
                            for cid, last, same_day_exempt in rec:
                                if cid in waiting or (last is not None and last > latest):
                                    d_rev -= 1
                                    if same_day_exempt:
                                        d_exempt -= 1
                        if d_rev:
                            cur_counts[1] = max(0, cur_counts[1] + d_rev)
                        if d_exempt:
                            cur_counts[2] = max(0, cur_counts[2] + d_exempt)

                    # Daily minimums within this scope (counts.rs:230-279)
                    min_floor: dict[int, int] = {}
                    min_depth: dict[int, int] = {}
                    scope_rem: dict[int, int] = {}
                    scope_path: dict[int, list[int]] = {}
                    for n in sub:
                        did = int(n.deck_id)
                        d_obj = decks.get(did)
                        p_id = node_parent.get(did)
                        if did == scope_did:
                            min_depth[did] = 0
                            scope_path[did] = [did]
                            scope_rem[did] = rem_limits(did, n.filtered)[0]
                            min_enabled = True
                        else:
                            min_depth[did] = min_depth[p_id] + 1
                            scope_path[did] = [did] + scope_path[p_id]
                            scope_rem[did] = min(rem_limits(did, n.filtered)[0], scope_rem[p_id])
                            parent_obj = decks.get(p_id)
                            min_enabled = bool(
                                p_id in min_floor
                                and parent_obj is not None
                                and parent_obj.preset.enabled
                                and parent_obj.respect
                            )
                        if min_enabled and d_obj is not None and not n.filtered and d_obj.preset.enabled:
                            min_floor[did] = max(0, d_obj.preset.minimum_per_day - d_obj.done)
                        else:
                            min_floor[did] = 0

                    if any(min_floor.values()):
                        # Only collect pull candidates when a deck in this scope actually has a daily minimum
                        pull_candidates: list[tuple[float, int, int]] = []
                        for n in sub:
                            did = int(n.deck_id)
                            if n.filtered:
                                continue
                            bucket = by_deck.get(did)
                            if not bucket:
                                continue
                            for cid, card in bucket.items():
                                if not card.on or cid in popped:
                                    continue
                                p = score_of(cid)
                                if p is None or p != p or p <= card.target:
                                    continue
                                last = last_of(cid)
                                reviewed_today = last is not None and last >= day_start_ms
                                if (reviewed_today and card.free_same_day) or (reviewed_today and not same_day):
                                    continue
                                if cid in waiting or (last is not None and last > latest):
                                    continue
                                pull_candidates.append((p, cid, did))

                        if pull_candidates:
                            # Reserve cards waiting in filtered decks at their source deck
                            for home, cnt in filtered_waiting.items():
                                if home in scope_path:
                                    for anc in scope_path[home]:
                                        if min_floor.get(anc, 0) > 0:
                                            min_floor[anc] = max(0, min_floor[anc] - cnt)

                            def reserve_counted(did: int, count: int) -> int:
                                path = scope_path[did]
                                avail = count
                                for anc in path:
                                    if scope_rem[anc] < avail:
                                        avail = scope_rem[anc]
                                if avail > 0:
                                    for anc in path:
                                        scope_rem[anc] -= avail
                                        if min_floor.get(anc, 0) > 0:
                                            min_floor[anc] = max(0, min_floor[anc] - avail)
                                return avail

                            # Reserve interday learning first, then ordinary reviews (counts.rs:242-258)
                            for idx_total, idx_exempt in ((4, 5), (1, 2)):
                                for n in sub:
                                    if n.filtered:
                                        continue
                                    did = int(n.deck_id)
                                    c = sc[did]
                                    cnt = max(0, c[idx_total] - c[idx_exempt])
                                    if cnt:
                                        reserve_counted(did, cnt)

                            depths = sorted({min_depth[d] for d, fl in min_floor.items() if fl > 0}, reverse=True)
                            if depths:
                                pull_candidates.sort()
                                selected: set[int] = set()
                                for target_depth in depths:
                                    for _p, cid, did in pull_candidates:
                                        if cid in selected:
                                            continue
                                        if not any(min_depth[anc] == target_depth and min_floor.get(anc, 0) > 0 for anc in scope_path[did]):
                                            continue
                                        if reserve_counted(did, 1) == 0:
                                            continue
                                        sc[did][1] += 1
                                        selected.add(cid)

                    scoped_counts[scope_did] = sc

            # Aggregate and apply limits (`tree.rs:sum_counts_and_apply_limits_v3`)
            def cap_counts(c: list[int], lim: tuple[int, int, bool]) -> list[int]:
                rem_rev, rem_new, cap_new = lim
                lim_interday = min(max(0, c[4] - c[5]), rem_rev)
                interday = lim_interday + c[5]
                rem_rev = max(0, rem_rev - lim_interday)
                lim_rev = min(max(0, c[1] - c[2]), rem_rev)
                rev = lim_rev + c[2]
                new = min(c[0], rem_new)
                if cap_new:
                    rem_rev = max(0, rem_rev - lim_rev)
                    new = min(new, rem_rev)
                return [new, rev, c[2], c[3], interday, c[5]]

            def eval_plain(node: Any, counts_map: dict[int, list[int]], parent_lim: tuple[int, int, bool] | None) -> tuple[list[int], int]:
                did = int(node.deck_id)
                lim = rem_limits(did, node.filtered)
                if parent_lim is not None:
                    lim = (min(lim[0], parent_lim[0]), min(lim[1], parent_lim[1]), lim[2])
                    child_parent_lim: tuple[int, int, bool] | None = lim
                else:
                    child_parent_lim = None
                acc = list(counts_map[did])
                uncapped_incl = counts_map[did][1]
                for child in node.children:
                    ch_cap, ch_unc = eval_plain(child, counts_map, child_parent_lim)
                    for i in range(6):
                        acc[i] += ch_cap[i]
                    uncapped_incl += ch_unc
                return cap_counts(acc, lim), uncapped_incl

            uncapped_by_deck: dict[int, int] = {}

            def sum_v3(node: Any, active_counts: dict[int, list[int]], parent_lim: tuple[int, int, bool] | None) -> tuple[list[int], int]:
                did = int(node.deck_id)
                scope = scoped_counts.get(did)
                use_counts = scope if scope is not None else active_counts
                own_scope = eval_plain(node, scope, parent_lim) if scope is not None else None
                lim = rem_limits(did, node.filtered)
                if parent_lim is not None:
                    lim = (min(lim[0], parent_lim[0]), min(lim[1], parent_lim[1]), lim[2])
                    child_parent_lim: tuple[int, int, bool] | None = lim
                else:
                    child_parent_lim = None
                acc = list(use_counts[did])
                uncapped_incl = use_counts[did][1]
                for child in node.children:
                    ch_cap, ch_unc = sum_v3(child, use_counts, child_parent_lim)
                    for i in range(6):
                        acc[i] += ch_cap[i]
                    uncapped_incl += ch_unc
                if own_scope is not None:
                    capped, uncapped_incl = own_scope
                else:
                    capped = cap_counts(acc, lim)
                if did != 0:
                    node.new_count = capped[0]
                    node.review_count = capped[1]
                    node.learn_count = capped[3] + capped[4]
                    node.review_uncapped = use_counts[did][1]
                    uncapped_by_deck[did] = uncapped_incl
                return capped, uncapped_incl

            # If called on a subtree (e.g., deck_due_tree(child_did)) and ApplyAllParentLimits is on,
            # compute ancestor limits above tree.deck_id (matching tree.rs:320-361).
            initial_parent_lim: tuple[int, int, bool] | None = None
            if col_settings.limits_from_top:
                initial_parent_lim = (9999, 9999, False)
                root_did = int(tree.deck_id)
                if root_did != 0 and root_did in decks:
                    anc = decks[root_did].parent
                    while anc is not None and anc in decks:
                        a_lim = rem_limits(anc, decks[anc].filtered)
                        initial_parent_lim = (min(initial_parent_lim[0], a_lim[0]), min(initial_parent_lim[1], a_lim[1]), a_lim[2])
                        anc = decks[anc].parent

            sum_v3(tree, base, initial_parent_lim)
            return uncapped_by_deck

    def due(self, deck_ids: list[int] | None = None) -> list[tuple[float, int]]:
        """(predicted recall, card) of the cards at or below their target,
        lowest first: of these decks, or of the decks being studied."""
        with self._lock:
            scope = frozenset(deck_ids) if deck_ids is not None else self.scope
            scores, by_deck = self.scores, self._by_deck()
            return sorted(
                (scores[cid], cid)
                for did in scope
                for cid, card in by_deck.get(did, {}).items()
                if card.on and cid in scores and scores[cid] <= card.target
            )

    def within_limits(self, own: dict[int, int], root: int | None = None) -> dict[int, int]:
        """Review counts per deck, subdecks included, as Anki's limits allow:
        each deck passes up at most what its limit leaves for today. `own`:
        the cards of each deck itself. `root`: only this deck's tree."""
        decks = self.decks()
        children: dict[int | None, list[int]] = {}
        for did, deck in decks.items():
            children.setdefault(deck.parent, []).append(did)
        totals: dict[int, int] = {}

        def fold(did: int) -> int:
            total = own.get(did, 0) + sum(fold(child) for child in children.get(did, ()))
            totals[did] = min(total, decks[did].left)
            return totals[did]

        for did in [root] if root is not None else children.get(None, []):
            if did in decks:
                fold(did)
        return totals

    # ---- the pick ---------------------------------------------------------

    def _order_key(self, order: int, fsrs: bool, deck_rank: dict[int, int]) -> Callable[[int, Card], tuple]:
        """Anki's own review orders, as its queue builder sorts
        (`review_order_sql`): applied to the cards the model lets through.
        Equal cards are told apart by Anki's hash of id and modification
        time. With FSRS, "ease" is FSRS difficulty the other way round."""
        if order == settings.ORDER_DUE_THEN_DECK:
            return lambda cid, card: (card.due, deck_rank.get(card.deck, 0), card.tie)
        if order == settings.ORDER_DECK_THEN_DUE:
            return lambda cid, card: (deck_rank.get(card.deck, 0), card.due, card.tie)
        if order == settings.ORDER_INTERVAL_UP:
            return lambda cid, card: (card.interval, card.tie)
        if order == settings.ORDER_INTERVAL_DOWN:
            return lambda cid, card: (-card.interval, card.tie)
        if order == settings.ORDER_EASE_UP:
            if fsrs:  # difficulty, highest first; cards without one last
                return lambda cid, card: (card.difficulty is None, -(card.difficulty or 0.0), card.tie)
            return lambda cid, card: (card.ease, card.tie)
        if order == settings.ORDER_EASE_DOWN:
            if fsrs:  # difficulty, lowest first; cards without one first
                return lambda cid, card: (card.difficulty is not None, card.difficulty or 0.0, card.tie)
            return lambda cid, card: (-card.ease, card.tie)
        if order == settings.ORDER_RANDOM:
            # A new draw over all cards with every update of the queue, as in
            # the fork (`order by random()` at each build); between updates
            # the order stands.
            salt = self.salt
            return lambda cid, card: ((((cid ^ salt) * 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF) >> 11,)
        if order == settings.ORDER_ADDED:
            return lambda cid, card: (card.note, card.ord, card.tie)
        if order == settings.ORDER_ADDED_DOWN:
            return lambda cid, card: (-card.note, card.ord, card.tie)
        return lambda cid, card: (card.due, card.tie)

    def pick(self, deck_id: int, deck_ids: list[int]) -> int | None:
        """The card to show now for the selected deck (`deck_ids`: it and its
        subdecks), or None: the first of the reviews and of the cards in
        learning steps of a day or more, as the fork's queue has them. Sets
        `active` (whether RWKV-Instant orders this deck at all), `due_count`
        (the review count to show), `head_kind` and `main_left`."""
        if self._busy.reentered():
            # asked from inside a pick's wait for the engine (see the top of
            # this file): the card that pick last chose, nothing worked out
            return self._pick_cache[1] if self._pick_cache else None
        with self._busy:
            return self._pick(deck_id, deck_ids)

    def due_counts_for_reviewer(self, deck_id: int, deck_ids: list[int]) -> tuple[int, int] | None:
        """(capped review count, uncapped total due) for the reviewer's bottom bar
        after a background prediction refresh."""
        if self._busy.reentered():
            return None  # (the pick this was asked inside of sets the count)
        with self._busy:
            if not self.ready or self.engine is None:
                return None
            self._pick(deck_id, deck_ids)
            if not self.active:
                return None
            return (self.due_count, self.due_uncapped_raw)

    def due_uncapped_count(self, deck_id: int, deck_ids: list[int]) -> int | None:
        """The uncapped review count for `deck_id` (`deck_ids`: it and its
        subdecks), matching `pick()`'s `due_uncapped` without sorting the
        queue when sibling burying and daily minimums are not in play."""
        if self._busy.reentered():
            return None
        with self._busy:
            if not self.ready or self.engine is None:
                return None
            started = time.time()
            answered = self.sync()
            if answered or self._carried or self._targets_stale:
                self._pick(deck_id, deck_ids)
                return self.due_uncapped if self.active else None
            scope = frozenset(deck_ids)
            cache_key = (self.last_id, deck_id, int(started // 5), self._version)
            if self._pick_cache and self._pick_cache[0] == cache_key and scope == self.scope:
                return self.due_uncapped if self.active else None
            decks = self.decks()
            root = decks.get(deck_id)
            if root is None or not root.preset.enabled:
                self.active = False
                return None
            rules = root.preset
            burying = any(decks[did].bury_reviews or decks[did].bury_interday for did in deck_ids if did in decks)
            wants_min = (root.preset.minimum_per_day - root.done) > 0 or (
                root.respect
                and any(decks[did].preset.enabled and decks[did].preset.minimum_per_day > decks[did].done for did in deck_ids if did in decks)
            )
            if burying or wants_min or started - self.scores_at > float(self.config["full_refresh_max_age_secs"]) or self._after_rollback:
                self._pick(deck_id, deck_ids)
                return self.due_uncapped if self.active else None
            col_settings = self.collection_settings()
            now_ms = int(started * 1000)
            today = self.col.sched.today
            day_start_ms = (self.col.sched.day_cutoff - 86_400) * 1000
            waiting = set(self._last_answers(deck_ids, rules.min_other_answers))
            same_day = col_settings.same_day
            latest = now_ms - rules.min_seconds * 1000
            count = 0
            with self._lock:
                scores, last_answer, by_deck, popped = self.scores, self.last_answer, self._by_deck(), self._popped
                score_of, last_of = scores.get, last_answer.get
                for did in scope:
                    bucket = by_deck.get(did)
                    if not bucket:
                        continue
                    for cid, card in bucket.items():
                        if cid in popped:
                            continue
                        p = score_of(cid) if card.on else None
                        if p is None or p != p:
                            if card.due <= today:
                                count += 1
                            continue
                        last = last_of(cid)
                        if last is None:
                            if cid in waiting:
                                continue
                        else:
                            if cid in waiting or last > latest:
                                continue
                            if last >= day_start_ms and not same_day:
                                continue
                        if p <= card.target:
                            count += 1
                again = self.cards.get(self.undone) if self.undone is not None else None
                if again is not None and again.on and again.deck in scope:
                    count = max(count, 1)
            self.active = True
            self.due_uncapped = count
            return count

    def _pick(self, deck_id: int, deck_ids: list[int]) -> int | None:
        if not self.ready or self.engine is None:
            return None
        started = time.time()
        answered = self.sync()
        if self._carried:
            # taken in by a search since the last pick: they count as new here
            self._answered = self._carried + (self._answered if answered else [])
            answered += self._carried_count
            self._carried, self._carried_count = [], 0
        if self._targets_stale:
            self.load_candidates()
        scope = frozenset(deck_ids)
        if scope != self.scope or deck_id != self.deck_id:
            self.scope, self.deck_id = scope, deck_id
            self._pick_cache = None
            self.session_answers = 0
        cache_key = (self.last_id, deck_id, int(started // 5), self._version)
        if self._pick_cache and self._pick_cache[0] == cache_key and not answered:
            return self._pick_cache[1]
        decks = self.decks()
        root = decks.get(deck_id)
        self.active = bool(root and root.preset.enabled)
        if not self.active:
            if self.mix[0] != deck_id:
                self.mix, self._mix_log = [0, 0, 0, 0], []
            self.due_count = 0
            self.due_uncapped = 0
            self.main_left = 0
            self._pick_cache = (cache_key, None)
            return None
        rules = root.preset
        today = self.col.sched.today
        if self.mix[0] != deck_id or self.mix[1] != today:
            self.mix, self._mix_log = [deck_id, today, 0, 0], []
        self.timings["pick_sync"] = time.time() - started
        quick_started = time.time()

        # When predictions are made again: the fork's reviewer after an answer
        # (qt/aqt/reviewer.py, `_after_answering`). When precompute is off,
        # refresh before the next card for every RWKV-Instant review order;
        # when precompute is on, still refresh the answered card itself before
        # reusing the queue.
        exact = bool(self.config["always_refresh_before_next_card"]) or (not rules.precompute)
        behind = False
        if answered:
            self.session_answers += answered
            with self._lock:
                self._popped.update(self._answered)  # they have left the queue
            if exact:
                # all of them, before the next card
                self.refreshes["exact"] += 1
                self.refresh_all(block=True)
            elif self.session_answers % max(1, rules.refresh_interval) == 0:
                self._score_now(self._answered)
                behind = True  # the next card from the predictions at hand, then all again
            else:
                # between updates the answered card alone is predicted again
                self.refreshes["single"] += 1
                self._score_now(self._answered)
        elif started - self.scores_at > float(self.config["full_refresh_max_age_secs"]):
            self.refresh_quick()
            behind = True
        if self._after_rollback:  # an answer was undone
            touched, self._after_rollback = self._after_rollback, []
            self._score_now(touched)
            behind = True
        self.timings["pick_quick"] = time.time() - quick_started
        choice = self._queue(deck_id, deck_ids, decks, rules, started)
        if behind:
            if answered:
                self._refresh_behind(rules)
            elif self._pass_thread is None or not self._pass_thread.is_alive():
                self.refresh_all()
        if answered and not exact and self.due_count == 0:
            # Skip waiting when the daily review limit is already exhausted and
            # no same-day repeat can bypass it.
            col_s = self.collection_settings()
            can_bypass = col_s.same_day and any(decks[d].preset.ignore_limit_same_day for d in deck_ids if d in decks)
            limit_hit = self.due_uncapped > 0 and not can_bypass
            if not limit_hit:
                # The queue has run out of reviews: the fork waits for the
                # update before it says that nothing is left.
                thread = self._pass_thread
                if thread is not None and thread.is_alive():
                    self._join(thread)
                else:
                    self.refresh_all(block=True)
                choice = self._queue(deck_id, deck_ids, decks, rules, time.time())
        self._pick_cache = ((cache_key[0], cache_key[1], cache_key[2], self._version), choice)
        self.timings["last_pick"] = time.time() - started
        return choice

    def _queue(self, deck_id: int, deck_ids: list[int], decks: dict[int, Deck], rules: settings.PresetSettings, started: float) -> int | None:
        """The fork's queue for the selected deck from the predictions at
        hand (`QueueBuilder`: `gather_cards`, `build`): its first card."""
        root = decks[deck_id]
        scope = self.scope
        col_settings = self.collection_settings()
        now_ms = int(started * 1000)
        today = self.col.sched.today
        day_start_ms = (self.col.sched.day_cutoff - 86_400) * 1000
        # the cards among the last answers made in these decks wait for others
        waiting = set(self._last_answers(deck_ids, rules.min_other_answers))
        # A deck and those above it whose limits count: up to the selected
        # deck, or to the top if Anki is set to start limits from the top.
        tree_key = (deck_id, scope, self._tree_epoch, col_settings.limits_from_top)
        cached_tree = self._tree_cache
        if cached_tree is not None and cached_tree[0] == tree_key:
            chain, below, deck_rank = cached_tree[1], cached_tree[2], cached_tree[3]
        else:
            above: list[int] = []
            if col_settings.limits_from_top:
                node = root.parent
                while node is not None and node in decks:
                    above.append(node)
                    node = decks[node].parent
            chain = {}
            below = {}
            for did in deck_ids:
                path, node = [], did
                while node is not None and node in decks:
                    path.append(node)
                    if node == deck_id:
                        path.extend(above)
                        break
                    node = decks[node].parent
                chain[did] = tuple(path)
                if did != deck_id and did in decks and decks[did].parent is not None:
                    below.setdefault(decks[did].parent, []).append(did)
            names = sorted(deck_ids, key=lambda did: decks[did].name if did in decks else "")
            deck_rank = {did: rank for rank, did in enumerate(names)}
            self._tree_cache = (tree_key, chain, below, deck_rank)

        # The daily minimum: of the selected deck, and of subdecks where the
        # deck above them says "Also honor subdeck minimums". `floor`: how
        # many reviews each such deck still misses today.
        floor: dict[int, int] = {}
        depth = {deck_id: 0}
        stack = [deck_id]
        while stack:
            did = stack.pop()
            deck = decks[did]
            floor[did] = max(0, deck.preset.minimum_per_day - deck.done) if deck.preset.enabled else 0
            if deck.preset.enabled and deck.respect:
                for child in below.get(did, ()):
                    depth[child] = depth[did] + 1
                    stack.append(child)
        if any(floor.values()):
            # A deck's cards that wait in a filtered deck (its review or
            # interday-learning queue) count toward the deck's minimum and
            # those above it, as in the fork (`filtered_review_counts_by_original_deck_in`).
            for home, count in self.waiting_in_filtered_decks().items():
                node = home if home in chain else None
                while node is not None and node in decks:
                    if node in floor:
                        floor[node] = max(0, floor[node] - count)
                    node = decks[node].parent
        wants_more = any(floor.values())

        order = rules.review_order
        by_model = order in (settings.ORDER_RECALL_UP, settings.ORDER_RECALL_DOWN, settings.ORDER_OVERDUENESS)
        other = self._order_key(order, col_settings.fsrs, deck_rank)

        def rank(cid: int, card: Card, p: float | None) -> tuple:
            """A card's place among the reviews."""
            if not by_model:
                return other(cid, card)
            if p is None:
                return (1, card.due, card.tie)  # after the cards the model ranks, by due date
            if order == settings.ORDER_RECALL_DOWN:
                return (0, -p, cid)
            if order == settings.ORDER_OVERDUENESS:
                return (0, _f32(_f32(p) / card.target_f32), cid)
            return (0, p, cid)

        # (This loop sees every card of the decks studied at every pick: it is
        # written for speed. A card answered at or before `latest` has waited
        # its seconds. Under the model's orders a card it ranks has the rank
        # (0, value, cid): such cards go to `ranked` as (value, cid, …), which
        # sorts the same and faster, and all come before the others.)
        ranked: list[tuple[float, int, bool]] = []
        eligible: list[tuple[tuple, int, bool]] = []  # the others, with their ranks
        spares: list[tuple[float, int]] = []  # cards above their target that may be shown, for the minimum
        append, spare = eligible.append, spares.append
        add = ranked.append if by_model else None
        same_day = col_settings.same_day
        latest = now_ms - rules.min_seconds * 1000
        descending, overdueness = order == settings.ORDER_RECALL_DOWN, order == settings.ORDER_OVERDUENESS
        any_unlimited = False
        with self._lock:
            scores, last_answer, cards, by_deck, popped = self.scores, self.last_answer, self.cards, self._by_deck(), self._popped
            score_of, last_of = scores.get, last_answer.get
            for did in scope:
                bucket = by_deck.get(did)
                if not bucket:
                    continue
                is_filtered = did in decks and decks[did].filtered
                for cid, card in bucket.items():
                    if cid in popped:
                        continue
                    p = score_of(cid) if card.on and not is_filtered else None
                    if p is None or p != p:
                        # no prediction, or a preset without RWKV-Instant: Anki's due date decides
                        if card.due <= today:
                            last = last_of(cid)
                            unlimited = last is not None and last >= day_start_ms and card.free_same_day
                            if unlimited:
                                any_unlimited = True
                            append((rank(cid, card, None), cid, unlimited))
                        continue
                    last = last_of(cid)
                    if last is None:
                        if cid in waiting:
                            continue  # it has to wait
                        unlimited = False
                    else:
                        if cid in waiting or last > latest:
                            continue  # it has to wait
                        if last >= day_start_ms:  # answered today
                            if not same_day:
                                continue
                            unlimited = card.free_same_day
                            if unlimited:
                                any_unlimited = True
                        else:
                            unlimited = False
                    if p > card.target:
                        if wants_more and not unlimited:
                            spare((p, cid))
                        continue
                    if add is None:
                        append((other(cid, card), cid, unlimited))
                    elif descending:
                        add((-p, cid, unlimited))
                    elif overdueness:
                        add((_f32(_f32(p) / card.target_f32), cid, unlimited))
                    else:
                        add((p, cid, unlimited))
        ranked.sort()
        eligible.sort()
        first_other = len(ranked)  # where `ordered` goes on with `eligible`
        ordered = ranked + eligible if ranked else eligible

        # Gathered as the fork gathers: cards in learning steps today first
        # (they are never held back), then those in steps of a day or more,
        # then the reviews in their order; each within the review limits of
        # its deck and the decks above, and one card of a note where the
        # preset buries siblings.
        left = {did: decks[did].left for path in chain.values() for did in path}
        counted = dict.fromkeys(left, 0)  # reviews taken that count for a deck's minimum
        burying = any(decks[did].bury_reviews or decks[did].bury_interday for did in deck_ids if did in decks)
        seen: dict[int, tuple[bool, bool]] = {}
        ids = ",".join(str(int(d)) for d in deck_ids)
        if burying:
            for nid, home in self.col.db.all(
                f"select nid, case when odid != 0 then odid else did end from cards where did in ({ids}) and queue in (1, 4) and due < ?",
                self.col.sched.day_cutoff,
            ):
                deck = decks.get(home)
                mode = (deck.bury_reviews, deck.bury_interday) if deck else (False, False)
                before = seen.get(nid, (False, False))
                seen[nid] = (before[0] or mode[0], before[1] or mode[1])

        def admit(note: int, home: int, review: bool) -> bool:
            """Whether no card of the note gathered before buries this one
            (`get_and_update_bury_mode_for_note`)."""
            if not burying:
                return True
            deck = decks.get(home)
            mode = (deck.bury_reviews, deck.bury_interday) if deck else (False, False)
            before = seen.get(note)
            if before is None:
                seen[note] = mode
                return True
            seen[note] = (before[0] or mode[0], before[1] or mode[1])
            return not (before[0] if review else before[1])

        def take(path: tuple[int, ...], own_deck: bool) -> None:
            for did in path:
                left[did] -= 1
                if own_deck:
                    counted[did] += 1

        interday: list[int] = []
        blocked_interday = 0
        for cid, did, home, nid in self._interday(ids, today, order, by_model, other):
            last = last_answer.get(cid)
            if cid in waiting or (last is not None and last > latest):
                blocked_interday += 1
                continue
            path = chain.get(did, ())
            home_deck = decks.get(home)
            unlimited = bool(
                last is not None
                and last >= day_start_ms
                and home_deck is not None
                and home_deck.preset.ignore_limit_same_day
            )
            if (not unlimited and any(left[node] <= 0 for node in path)) or not admit(nid, home, False):
                continue
            if not unlimited:
                take(path, home == did)
            interday.append(cid)
        reviews: list[tuple[tuple, int]] = []
        cut = 0  # due and free to show, but for a daily limit
        cut_seen: set[int] = set()
        # (The walk sees every card due, and is written for speed. Limits only
        # go down: a deck with a limit used up on its way up stays so
        # (`closed`), and once the selected deck's own is, so is every deck
        # whose way up passes it (`through`): from there on only the cards
        # outside the limits can still be taken.)
        closed: set[int] = set()
        through = all(deck_id in path for path in chain.values())
        rest = len(ordered)
        for index, (key, cid, unlimited) in enumerate(ordered):
            card = cards[cid]
            path = chain.get(card.deck, ())
            if not unlimited and (card.deck in closed or any(left[node] <= 0 for node in path)):
                closed.add(card.deck)
                if burying:
                    held = seen.get(card.note)
                    if not (held and held[0]) and card.note not in cut_seen:
                        home_deck = decks.get(card.home or card.deck)
                        if home_deck and home_deck.bury_reviews:
                            cut_seen.add(card.note)
                        cut += 1
                else:
                    cut += 1
                continue
            if not admit(card.note, card.home or card.deck, True):
                continue
            if not unlimited:
                take(path, card.home in (0, card.deck))
            reviews.append(((0, key, cid) if index < first_other else key, cid))
            if through and left.get(deck_id, 1) <= 0:
                rest = index + 1
                break
        if rest < len(ordered):
            if not burying and not any_unlimited:
                cut += len(ordered) - rest
            else:
                for index in range(rest, len(ordered)):
                    key, cid, unlimited = ordered[index]
                    if not unlimited:  # held by a limit, as above
                        if burying:
                            card = cards[cid]
                            held = seen.get(card.note)
                            if not (held and held[0]) and card.note not in cut_seen:
                                home_deck = decks.get(card.home or card.deck)
                                if home_deck and home_deck.bury_reviews:
                                    cut_seen.add(card.note)
                                cut += 1
                        else:
                            cut += 1
                        continue
                    card = cards[cid]
                    if admit(card.note, card.home or card.deck, True):
                        reviews.append(((0, key, cid) if index < first_other else key, cid))
        self.timings["due_now"] = len(reviews)
        pulled_count = 0
        if wants_more:
            for did in floor:
                floor[did] = max(0, floor[did] - counted.get(did, 0))
            if any(floor.values()):
                # the lowest cards fill what is missing, the deepest decks' minimums first
                spares.sort()
                attempted: set[int] = set()
                for level in sorted({depth[did] for did, n in floor.items() if n > 0}, reverse=True):
                    here = {did for did in floor if depth[did] == level}
                    remaining = sum(floor[did] for did in here)
                    for p, cid in spares:
                        if remaining <= 0:
                            break
                        if cid in attempted:
                            continue
                        card = cards[cid]
                        path = chain.get(card.deck, ())
                        if not any(did in here and floor[did] > 0 for did in path):
                            continue
                        attempted.add(cid)
                        if any(left.get(did, 0) <= 0 for did in path) or not admit(card.note, card.home or card.deck, True):
                            continue
                        for did in path:
                            left[did] -= 1
                            if card.home in (0, card.deck) and floor.get(did, 0) > 0:
                                floor[did] -= 1
                                if did in here:
                                    remaining -= 1
                        reviews.append((rank(cid, card, p), cid))
                        pulled_count += 1
                reviews.sort()
        self.due_count = len(reviews)
        self.due_uncapped = len(reviews) + cut
        self.due_uncapped_raw = len(ordered) + pulled_count
        self.blocked_interday = blocked_interday
        self.new_limit_after_reviews = (
            None
            if col_settings.new_ignore_review_limit
            else min((left.get(d, 0) for d in chain.get(deck_id, (deck_id,))), default=0)
        )
        self.queue_ids = [cid for _, cid in reviews]  # the reviews in their order (for the status window and the tests)
        self.main_left = len(reviews) + len(interday)
        # After an undo the card whose answer was taken back comes first, as in
        # Anki and in the fork, until it is answered: whatever the predictions
        # at hand say (most are one answer off just then).
        again = self.cards.get(self.undone) if self.undone is not None else None
        self.head_undone = again is not None and again.on and again.deck in scope
        if self.head_undone:
            self.due_count = max(self.due_count, 1)
            self.due_uncapped = max(self.due_uncapped, self.due_count)
            self.due_uncapped_raw = max(self.due_uncapped_raw, self.due_count)
            self.main_left = max(self.main_left, 1)
            self.head_kind = "review"
            self.head_score = (self.undone, self.scores.get(self.undone))
            return self.undone
        # Reviews and the cards in steps of a day or more become one row
        # ("Interday learning/review order"): one kind after the other, or
        # mixed evenly, which starts with the kind there is more of.
        mix = rules.interday_mix
        if interday and (not reviews or mix == settings.BEFORE_REVIEWS or (mix == settings.MIX_WITH_REVIEWS and len(reviews) < len(interday))):
            self.head_kind = "interday"
            return interday[0]
        self.head_kind = "review"
        head = reviews[0][1] if reviews else None
        self.head_score = (head or 0, self.scores.get(head) if head else None)
        return head

    def _interday(self, ids: str, today: int, order: int, by_model: bool, other: Callable[[int, Card], tuple]) -> list[tuple[int, int, int, int]]:
        """The cards in learning steps of a day or more whose day has come,
        in the order the fork gathers them (`gather_review_order`): by due
        date under the model's orders, else in the preset's review order.
        (id, deck, own deck, note)."""
        rows = self.col.db.all(
            "select id, did, case when odid != 0 then odid else did end, due, ivl, factor, nid, ord, fnvhash(id, mod), "
            f"extract_fsrs_variable(data, 'd') from cards where did in ({ids}) and queue = 3 and due <= ?",
            today,
        )
        if not rows:
            return []
        plain = by_model or order == settings.ORDER_RANDOM

        def key(row: Any) -> tuple:
            if plain:
                return (row[3], row[8])
            return other(row[0], Card(row[1], 0.9, False, row[3], row[4], row[5], False, row[2], row[6], row[7], row[8], row[9]))

        if order == settings.ORDER_RANDOM:
            rows = list(rows)
            random.shuffle(rows)
        else:
            rows = sorted(rows, key=key)
        return [(row[0], row[1], row[2], row[6]) for row in rows]

    def note_answer(self, queue: int) -> None:
        """An answer to a card that was in this queue of Anki's (0 new, 2
        review, 3 in a learning step of a day or more): how far the mixing
        of new cards among the reviews has come. The fork keeps this for the
        deck and day while its queue stands
        (`NewReviewMixProgress`)."""
        index = 2 if queue == 0 else 3 if queue in (2, 3) else 0
        if index:
            self.mix[index] += 1
            self._mix_log.append(index)
            del self._mix_log[:-64]

    def new_card_now(self, new_left: int) -> bool:
        """With new cards mixed among reviews: whether the next card is a new
        one. The fork's `Intersperser`, taken up where the answers given
        have left it: `main_left` reviews and day-learning cards and
        `new_left` new cards are still to come."""
        if new_left <= 0:
            return False
        if self.main_left <= 0:
            return True
        new_done, main_done = self.mix[2], self.mix[3]
        ratio = _f32((self.main_left + main_done + 1) / (new_left + new_done + 1))
        return _f32((new_done + 1) * ratio) < main_done + 1

    def queue_changed(self) -> None:
        """Something other than an answer changed what is to be studied:
        the fork then builds its queue anew and the mixing starts again."""
        self.mix[2] = self.mix[3] = 0
        self._mix_log = []
        self.salt = int.from_bytes(os.urandom(8), "little")  # and draws its random order again
        self._pick_cache = None

    def answered_today(self, card_id: int) -> bool:
        last = self.last_answer.get(card_id)
        return last is not None and last >= (self.col.sched.day_cutoff - 86_400) * 1000

    def must_wait(self, card_id: int, deck_id: int, deck_ids: list[int]) -> bool:
        """Whether a card in learning steps has to wait for other answers or
        seconds, as RWKV-Instant makes it."""
        deck = self.decks().get(deck_id)
        if deck is None or not deck.preset.enabled:
            return False
        rules = deck.preset
        last = self.last_answer.get(card_id)
        if last is not None and time.time() * 1000 - last < rules.min_seconds * 1000:
            return True
        return card_id in self._last_answers(deck_ids, rules.min_other_answers)

    def _ensure_recent_by_deck(self, min_k: int) -> dict[int, list[tuple[int, int]]]:
        """Builds a per-home-deck index of the latest `k` qualifying review-log
        entries `(revlog_id, card_id)` (newest first) using in-memory
        `self.last_answer` and SQLite's `ix_revlog_cid` index, avoiding
        per-deck full revlog scans on large collections."""
        if self._recent_by_deck is not None and self._recent_k >= min_k:
            return self._recent_by_deck
        k = max(int(min_k), 16)
        with self._lock:
            last_of = self.last_answer.get
        by_deck_cards: dict[int, list[tuple[int, int]]] = {}
        for cid, did, odid in self.col.db.all("select id, did, odid from cards where reps > 0"):
            cid_i = int(cid)
            la = last_of(cid_i)
            if la is not None:
                home = int(odid) if odid else int(did)
                by_deck_cards.setdefault(home, []).append((la, cid_i))
        cid_to_home: dict[int, int] = {}
        for home, pairs in by_deck_cards.items():
            for _la, cid_i in heapq.nlargest(k, pairs):
                cid_to_home[cid_i] = home
        recent: dict[int, list[tuple[int, int]]] = {}
        top_cids = list(cid_to_home)
        for index in range(0, len(top_cids), 500):
            chunk = ",".join(str(c) for c in top_cids[index : index + 500])
            for rid, cid in self.col.db.all(
                f"select id, cid from revlog where cid in ({chunk}) "
                "and ease between 1 and 4 and type in (0, 1, 2, 3, 4, 5) and not (type = 3 and factor = 0)"
            ):
                cid_i = int(cid)
                recent.setdefault(cid_to_home[cid_i], []).append((int(rid), cid_i))
        for home, lst in recent.items():
            recent[home] = heapq.nlargest(k, lst)
        self._recent_by_deck = recent
        self._recent_k = k
        return recent

    def _last_answers(self, deck_ids: list[int], count: int) -> Any:
        """The cards of the last `count` answers made in these decks, whenever
        they were made. Uses the per-deck recent-answers cache kept in sync
        across answers and deck tree refreshes."""
        if count <= 0:
            return ()
        recent = self._ensure_recent_by_deck(count)
        lists = [recent[int(d)] for d in deck_ids if int(d) in recent]
        if not lists:
            return ()
        if len(lists) == 1:
            top = lists[0][:count]
        else:
            top = heapq.nlargest(count, (pair for lst in lists for pair in lst[:count]))
        return [cid for _rid, cid in reversed(top)]

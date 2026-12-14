"""Puts the model's pick at the top of Anki's review queue.

Anki's reviewer asks the scheduler for the queue (`get_queued_cards`) and
shows its first card; it then grades and schedules that card itself. Three
calls are wrapped, nothing else:

`get_queued_cards`: the first card of the fork's queue is handed over, with
the scheduling states Anki computes for it: a card in learning steps whose
time has come (Anki says which), else a new card (Anki's choice of card) or
the session's pick, a review card or one in a learning step of a day or more,
as the deck's "New/review order" places them. The states are changed where
the fork's answering rules differ from Anki's (`_adjust_states`), for every
deck, also where no model runs (none is needed, or it is not there): Anki's
own card then, with those rules.

`deck_due_tree`: the review counts of the deck list and the overview become
the model's (cards at or below their target), so that they agree with what the
reviewer will show.

`answer_card`: Anki's backend refuses an answer for a card that is not at the
top of the queue it built ("not at top of queue"); with no queue built it
accepts any card. So before a substituted card is answered, the backend is
made to drop its queue the one way that keeps the undo history: selecting
another deck and the current one again. Those two steps and the answer are
merged into one undo step, so Undo still takes back one answer. Where the
fork would not count the answer as a review of the day (a repeat within the
day, with "Same-day reviews ignore review limit"), it is taken off the decks'
count again inside the same undo step.

That leans on behaviour Anki does not promise. Should an Anki refuse the answer
all the same, there is a second way that uses only what Anki offers its users:
the card is put, alone, into a filtered deck of the add-on's
("RWKV review order (answering)"), where it is the top of the queue Anki builds
itself, and answered there. A rescheduling filtered deck schedules as the home
deck does and the card is back home with the answer; these steps too are one
undo step. `answer_method` in the add-on's configuration: "auto" (the first
way, the second from the first refusal on), "switch" or "filtered".

Whatever fails here, the reviewer gets Anki's own queue.
"""

from __future__ import annotations

import math
import random
import time
from typing import Any, Callable

from anki.scheduler.base import SchedulerBase
from anki.scheduler.v3 import QueuedCards
from anki.scheduler.v3 import Scheduler as V3Scheduler

from . import curve, fsrs, fuzz, settings
from .engine import EngineError

AUTO, SWITCH, FILTERED = "auto", "switch", "filtered"
FALLBACK_DECK = "RWKV review order (answering)"

_original_queue: Callable[..., Any] | None = None
_original_answer: Callable[..., Any] | None = None
_original_tree: Callable[..., Any] | None = None


class _State:
    top: int | None = None  # the card at the top of the backend's own queue
    queue_built = False  # whether the backend holds a queue of its own
    last: Any = None  # what Anki's own queue last said
    last_key: tuple[Any, ...] = ()
    last_at = 0.0
    asked = 0
    skipped = 0
    flips = 0
    refused = 0
    fell_back = False  # the deck-selecting way was refused: the filtered deck from here on
    through_filtered = 0  # answers given through the filtered deck
    deck_name = ""  # the name of that deck, once it has been used
    on_fallback: Callable[[], None] | None = None  # told when that happens first
    # (I11) told of every answer given through the scheduler, after Anki has
    # written it: the collection and the card as it was before the answer
    on_answered: Callable[[Any, Any], None] | None = None
    durations: list[float] = []  # seconds per queue request, for the status window
    # For the states the add-on made itself: per card and answer, the days it
    # set and how far fuzz moved them (fuzz.py; the last few cards only).
    fuzz: dict[int, dict[str, tuple[int, int]]] = {}
    # The selected deck, and how many of its reviews are due with the daily
    # limits left aside, as of the deck tree last counted (limits.py).
    uncapped: tuple[int, int] | None = None
    # Uncapped due reviews including children for every deck in the last deck tree
    # (matching the fork's DeckTreeNode.review_uncapped_including_children).
    uncapped_by_deck: dict[int, int] = {}
    # The review count last handed to the reviewer with a card of the model's
    # queue, and the uncapped total for its "(/N)" label; None where the
    # reviewer was given Anki's own queue.
    shown: tuple[int, int] | None = None
    on_failure: Callable[[Any], None] | None = None  # told when the engine is lost
    # RWKV-Curve: told (once, until the model is ready again) when a card of a
    # preset with RWKV-Curve gets Anki's own FSRS states because the model is
    # not there; `curve_seconds`: what each card's curve took, for the status
    curve_unavailable: Callable[[], None] | None = None
    curve_told = False
    curve_seconds: list[float] = []
    other_deck: tuple[int, int] | None = None  # the deck studied, and a deck selected for a moment to drop Anki's queue


state = _State()


def install(get_session: Callable[[], Any]) -> None:
    global _original_queue, _original_answer, _original_tree
    if _original_queue is not None:
        return
    _original_queue = V3Scheduler.get_queued_cards
    _original_answer = V3Scheduler.answer_card
    _original_tree = SchedulerBase.deck_due_tree

    def failed(session: Any, err: Exception) -> None:
        session.last_error = repr(err)
        if isinstance(err, EngineError) or session.engine is None:
            session.fail(err)  # the engine is gone: Anki's order from here on
            if state.on_failure is not None:
                state.on_failure(session)
        else:
            session.failures += 1

    def deck_due_tree(self: Any, top_deck_id: Any = None) -> Any:
        assert _original_tree is not None
        tree = _original_tree(self, top_deck_id)
        session = get_session()
        state.uncapped = None
        if tree is None:
            return tree
        if session is None or not session.ready or session._busy.reentered():
            # (the last: asked from inside another call's wait for a
            # WebAssembly engine, see session.py: Anki's counts for this once)
            _record_plain_uncapped(self.col, tree)
            return tree
        try:
            with session._busy:
                if session.ready:
                    _model_counts(self.col, session, tree)
                else:
                    _record_plain_uncapped(self.col, tree)
        except Exception as err:
            failed(session, err)
            state.uncapped = None
            tree = _original_tree(self, top_deck_id)  # not one half changed
            if tree is not None:
                _record_plain_uncapped(self.col, tree)
            return tree
        return tree

    def get_queued_cards(self: Any, *, fetch_limit: int = 1, intraday_learning_only: bool = False) -> Any:
        session = get_session()
        if intraday_learning_only or fetch_limit != 1:
            return _ask_anki(self, fetch_limit, intraday_learning_only)
        state.shown = None
        if session is None:
            # No session: nothing uses the model, or it is starting, was
            # declined or failed. Anki's order, and the fork's answering
            # rules, which are for every deck and need no model.
            return _with_rules(self.col, None, _ask_anki(self, fetch_limit, intraday_learning_only))
        if not session.ready:
            # Anki's order while the model is not there; the fork's answering
            # rules need no model
            return _with_rules(self.col, session, _ask_anki(self, fetch_limit, intraday_learning_only))
        if session._busy.reentered():
            # Asked from inside another call's wait for a WebAssembly engine
            # (session.py, at the top): Anki's order for this once, rather
            # than a pick in the middle of a pick.
            return _with_rules(self.col, session, _ask_anki(self, fetch_limit, intraday_learning_only))
        started = time.time()
        try:
            with session._busy:
                return _with_pick(self, session)
        except Exception as err:  # never leave the reviewer without a queue
            failed(session, err)
            state.shown = None
            return _with_rules(self.col, session, _ask_anki(self, fetch_limit, intraday_learning_only))
        finally:
            state.durations.append(time.time() - started)
            del state.durations[:-200]

    def answer_card(self: Any, input: Any) -> Any:
        assert _original_answer is not None
        col = self.col
        session = get_session()
        method = FILTERED if state.fell_back else (session.config.get("answer_method") or AUTO) if session is not None else AUTO
        on_top = state.queue_built and input.card_id == state.top
        before = _card_before(col, input.card_id)
        # (the fork's count of the day's reviews leaves out some repeats: see _repeat_outside_the_count)
        uncount = before is not None and _repeat_outside_the_count(col, before)

        def answered(out: Any) -> Any:
            if before is not None:
                if int(before.queue) == 0:
                    state.last = None
                elif state.last is not None and state.last.new_count > 0:
                    # A review/learning answer can bury a new sibling; drop the cached new_count then.
                    if col.db.scalar("select 1 from cards where nid = ? and id != ? and queue in (0, -2, -3) limit 1", int(before.note_id), int(before.id)):
                        state.last = None
            if session is not None and session.active and before is not None:
                session.note_answer(int(before.queue))
            if state.on_answered is not None and before is not None:
                try:
                    state.on_answered(col, before)
                except Exception:
                    pass  # a missing row of the stored predictions costs nothing else
            return out

        if method == FILTERED and not on_top and session is not None and session.ready:
            return answered(_answer_through_filtered_deck(self, input, uncount))
        substituted = state.queue_built and input.card_id != state.top
        step = None
        if substituted or uncount:
            step = col.add_custom_undo_entry(col.tr.actions_answer_card())
        if substituted:
            _drop_backend_queue(col)
        try:
            out = _original_answer(self, input)
        except Exception as err:
            if "top of queue" not in str(err):
                if step is not None:
                    try:
                        col.merge_undo_entries(step)
                    except Exception:
                        pass
                raise
            # A queue was built behind the add-on's back. The refusal itself
            # empties it (and, sadly, the undo history): answer again.
            state.refused += 1
            state.queue_built = False
            retry_step = col.add_custom_undo_entry(col.tr.actions_answer_card()) if uncount else None
            try:
                out = _original_answer(self, input)
            except Exception as again:
                if "top of queue" not in str(again) or method == SWITCH:
                    raise
                # This Anki takes no answer for a card that is not on top of its
                # queue, whatever is done first. The supported way from here on.
                state.refused += 1
                first = not state.fell_back
                state.fell_back = True
                out = _answer_through_filtered_deck(self, input, uncount)
                if first and state.on_fallback is not None:
                    state.on_fallback()
                return answered(out)
            state.top = None
            if uncount:
                _take_off_the_count(col, int(before.deck_id))
                state.queue_built = False
            answered(out)
            if retry_step is not None:
                return col.merge_undo_entries(retry_step)
            return out
        # Anki has taken the card off its queue: what is at the top now is not
        # known until the queue is asked for again.
        state.top = None
        if uncount:
            _take_off_the_count(col, int(before.deck_id))
            state.queue_built = False  # a change to a deck: Anki drops its queue
        answered(out)
        if step is not None:
            return col.merge_undo_entries(step)
        return out

    V3Scheduler.get_queued_cards = get_queued_cards  # type: ignore[method-assign]
    V3Scheduler.answer_card = answer_card  # type: ignore[method-assign]
    SchedulerBase.deck_due_tree = deck_due_tree  # type: ignore[method-assign]


def uninstall() -> None:
    global _original_queue, _original_answer, _original_tree
    if _original_queue is not None:
        V3Scheduler.get_queued_cards = _original_queue  # type: ignore[method-assign]
        V3Scheduler.answer_card = _original_answer  # type: ignore[method-assign]
        SchedulerBase.deck_due_tree = _original_tree  # type: ignore[method-assign]
        _original_queue = _original_answer = _original_tree = None
    state.last = None
    state.queue_built = False
    state.fell_back = False
    state.fuzz = {}
    state.uncapped = None
    state.uncapped_by_deck = {}
    state.shown = None
    state.other_deck = None


def _card_before(col: Any, card_id: int) -> Any:
    try:
        return col._backend.get_card(card_id)
    except Exception:
        return None


def _reviewed_today(col: Any, card: Any) -> bool:
    """Whether the card's answer before this one was given today: by the time
    Anki keeps in the card, else by the review log (as the fork looks it up)."""
    last = int(card.last_review_time_secs) if card.HasField("last_review_time_secs") else 0
    if not last:
        last = (col.db.scalar("select max(id) from revlog where cid = ? and ease between 1 and 4", int(card.id)) or 0) // 1000
    return last >= col.sched.day_cutoff - 86_400


def _repeat_outside_the_count(col: Any, card: Any) -> bool:
    """The fork does not count an answer as a review of the day when the
    card (a review card, or one in a learning step of a day or more) was
    already answered that day and its preset has "Same-day reviews ignore
    review limit" (rslib/src/scheduler/answering/mod.rs,
    `update_deck_stats_from_answer`). Anki counts every one."""
    if card.queue not in (2, 3) or not _reviewed_today(col, card):
        return False
    home = int(card.original_deck_id) or int(card.deck_id)
    try:
        conf = col.decks.config_dict_for_deck_id(home)
    except Exception:
        return False
    return bool((conf.get(settings.PRESET_FSRS_KEY) or {}).get("same_day_reviews_ignore_review_limit", False))


def _take_off_the_count(col: Any, deck_id: int) -> None:
    """One review less in the day's count of the deck and of the decks above
    it, where Anki has just added one. (A change to decks, saved as Anki
    saves them, so that it joins the answer's undo step; the backend's own
    call for these counts, `update_stats`, would throw the undo history
    away.)"""
    today = col.sched.today
    deck = col.decks.get(deck_id, default=False)
    if not deck:
        return
    for each in [deck, *col.decks.parents(deck_id)]:
        count = each["revToday"][1] if each.get("revToday") and each["revToday"][0] == today else 0
        if count > 0:
            each["revToday"] = [today, count - 1]
            col.decks.save(each)


def _answer_through_filtered_deck(sched: Any, input: Any, uncount: bool = False) -> Any:
    """Answers a card that is not on top of Anki's queue by making it so: alone
    in the add-on's filtered deck, with that deck selected. The answer is the
    reviewer's own (what the card becomes was worked out for it in its home
    deck, and a rescheduling filtered deck applies exactly that and sends the
    card home); only the state Anki finds the card in is now "in a filtered
    deck". One undo step for all of it."""
    assert _original_answer is not None and _original_queue is not None
    col = sched.col
    current = col.decks.get_current_id()
    step = col.add_custom_undo_entry(col.tr.actions_answer_card())
    deck = None
    try:
        deck = _into_fallback_deck(col, input.card_id)
        col._backend.set_current_deck(deck)
        queue = _original_queue(sched, fetch_limit=1, intraday_learning_only=False)
        if not queue.cards or queue.cards[0].card.id != input.card_id:
            raise RuntimeError(f"card {input.card_id} is not on top of the filtered deck's queue")
        answer = type(input)()
        answer.CopyFrom(input)
        answer.current_state.CopyFrom(queue.cards[0].states.current)
        home = int(queue.cards[0].card.original_deck_id)
        studied = _studied_today(col, deck)
        _original_answer(sched, answer)
        # Anki counts the answer as studied in the deck the card was in: the
        # filtered one. The count belongs to the card's own deck, where the
        # daily limits look for it.
        _move_studied(col, deck, home, studied)
        if uncount:
            _take_off_the_count(col, home)
    finally:
        # Whatever happened: no card stays in that deck, and the deck that is
        # being studied is the selected one again.
        if deck is not None and col.db.scalar("select 1 from cards where did = ? limit 1", deck):
            col.sched.empty_filtered_deck(deck)
        col._backend.set_current_deck(current)
        state.queue_built = False
        state.top = None
    state.through_filtered += 1
    return col.merge_undo_entries(step)


_STUDIED = ("newToday", "revToday", "lrnToday", "timeToday")


def _studied_today(col: Any, deck_id: int) -> dict[str, int]:
    deck = col.decks.get(deck_id) or {}
    today = col.sched.today
    return {key: (deck[key][1] if deck.get(key) and deck[key][0] == today else 0) for key in _STUDIED}


def _move_studied(col: Any, source: int, target: int, before: dict[str, int]) -> None:
    """What was studied in `source` since `before` is counted in `target` instead."""
    today = col.sched.today
    after = _studied_today(col, source)
    if after == before or not target:
        return
    here, there = col.decks.get(source), col.decks.get(target)
    if here is None or there is None:
        return
    # (Anki counts an answer in the card's deck and in every deck above it)
    for deck in [there, *col.decks.parents(target)]:
        for key in _STUDIED:
            mine = deck[key][1] if deck.get(key) and deck[key][0] == today else 0
            deck[key] = [today, mine + after[key] - before[key]]
        col.decks.save(deck)
    for key in _STUDIED:
        here[key] = [today, before[key]]
    col.decks.save(here)


def _into_fallback_deck(col: Any, card_id: int) -> int:
    """The add-on's filtered deck, made on first use, rebuilt to hold this
    one card. Returns its id."""
    name, existing = _fallback_deck(col)
    deck = col.sched.get_or_create_filtered_deck(existing)
    deck.name = state.deck_name = name
    deck.config.reschedule = True
    del deck.config.search_terms[:]
    term = deck.config.search_terms.add()
    term.search = f"cid:{int(card_id)}"
    term.limit = 1
    return int(col.sched.add_or_update_filtered_deck(deck).id)


def _fallback_deck(col: Any) -> tuple[str, int]:
    """The name and the id of the add-on's filtered deck (id 0: it is yet to
    be made). Should a deck that is not a filtered one carry the name (Anki
    would refuse every answer), the next free name is taken."""
    for number in range(1, 50):
        name = FALLBACK_DECK if number == 1 else f"{FALLBACK_DECK} {number}"
        found = col.decks.id_for_name(name)
        if not found:
            return name, 0
        deck = col.decks.get(found, default=False)
        if deck and deck.get("dyn"):
            return name, int(found)
    raise RuntimeError(f'no name left for the filtered deck "{FALLBACK_DECK}"')


def _drop_backend_queue(col: Any) -> None:
    if not state.queue_built:
        return
    current = col.decks.get_current_id()
    # Any other deck does. A collection with a single deck has none: an id no
    # deck has does as well (Anki stores the selection without looking it up),
    # and the selection is put back at once. So the one found is kept, for as
    # long as the same deck is studied (finding it reads every deck's name).
    kept = state.other_deck
    if kept is not None and kept[0] == current:
        other = kept[1]
    else:
        other = next((d.id for d in col.decks.all_names_and_ids(include_filtered=False) if d.id != current), current + 1)
        state.other_deck = (current, other)
    col._backend.set_current_deck(other)
    col._backend.set_current_deck(current)
    state.queue_built = False
    state.flips += 1


def _ask_anki(sched: Any, fetch_limit: int = 1, intraday_learning_only: bool = False) -> Any:
    """Anki's own queue. Asking builds it in the backend."""
    assert _original_queue is not None
    out = _original_queue(sched, fetch_limit=fetch_limit, intraday_learning_only=intraday_learning_only)
    state.queue_built = True
    state.top = out.cards[0].card.id if out.cards else None
    state.asked += 1
    return out


def _anki_has_nothing_first(sched: Any, deck_ids: list[int], rules: Any = None, session: Any = None) -> Any:
    """What Anki's queue last said, if that still holds and nothing of
    Anki's comes before the model's card: no new card due to be shown now,
    no card in a learning step whose time has come. Saves building Anki's
    queue (and dropping it again) for every card. None if Anki must be asked."""
    col = sched.col
    current = col.decks.get_current_id()
    max_cid = col.db.scalar("select max(id) from cards") or 0
    key = (current, col.sched.today, rules.new_mix if rules is not None else None, session._tree_epoch if session is not None else 0, max_cid)
    last = state.last
    if last is None or key != state.last_key or time.time() - state.last_at > 60:
        return None
    if session is not None and session.head_undone:
        return None
    if last.new_count:
        if rules is None or session is None or rules.new_mix == settings.BEFORE_REVIEWS:
            return None
        if rules.new_mix == settings.MIX_WITH_REVIEWS and session.new_card_now(last.new_count):
            return None
        if not session.collection_settings().new_ignore_review_limit:
            decks = session.decks()
            if any(decks[did].left <= last.new_count for did in deck_ids if did in decks):
                return None
    ids = ",".join(str(int(d)) for d in deck_ids)
    due_now, waiting = col.db.first(
        f"select coalesce(sum((queue = 1 and due <= ?) or (queue = 3 and due <= ?)), 0), "
        f"coalesce(sum((queue = 1 and due < ?) or (queue = 3 and due <= ?)), 0) "
        f"from cards where did in ({ids}) and queue in (1, 3)",
        int(time.time()),
        col.sched.today,
        col.sched.day_cutoff,
        col.sched.today,
    )
    if due_now:
        return None
    if waiting != last.learning_count:  # a card went into a step, or left one, since Anki was asked
        last = QueuedCards.FromString(last.SerializeToString())
        last.learning_count = waiting
    return last


def _record_plain_uncapped(col: Any, tree: Any) -> None:
    """Computes `review_uncapped_including_children` from stock Anki's tree when
    no RWKV session is active, so `M (/N)` labels still match the fork."""
    out: dict[int, int] = {}

    def walk(node: Any) -> int:
        total = int(node.review_uncapped) + sum(walk(child) for child in node.children)
        if node.deck_id:
            out[int(node.deck_id)] = total
        return total

    walk(tree)
    state.uncapped_by_deck.update(out)
    current = int(col.decks.get_current_id())
    state.uncapped = (current, out[current]) if current in out else None


def _model_counts(col: Any, session: Any, tree: Any) -> None:
    """Exact fork deck-tree counts (`rslib/src/decks/{counts,tree,limits}.rs`):
    per-deck scoped RWKV eligibility, repeat spacing, same-day toggle, daily
    minimums, same-day limit exemptions, filtered subdecks, and capped
    `new_count`, `learn_count`, and `review_count` (with uncapped totals stored
    in `state.uncapped_by_deck` for the fork's `M (/N)` labels)."""
    session.refresh_if_stale()
    uncapped = session.tree_counts(tree)
    state.uncapped_by_deck.update(uncapped)
    current = int(col.decks.get_current_id())
    state.uncapped = (current, uncapped[current]) if current in uncapped else None


def _target_and_preset(col: Any, session: Any, card: Any) -> tuple[float, dict[str, Any]]:
    """The desired retention that holds for a card, and its preset."""
    home = int(card.original_deck_id) or int(card.deck_id)
    conf = col.decks.config_dict_for_deck_id(home)
    deck = col.decks.get(home, default=False) or {}
    own = deck.get("desiredRetention")
    if own:
        target = float(own) / 100 if float(own) > 1 else float(own)
    else:
        target = float(conf.get("desiredRetention", 0.9))
    return target, conf


def _days_for(stability: float, target: float, decay: float) -> float:
    """FSRS's interval: the days after which recall has fallen to the target."""
    factor = math.exp(math.log(0.9) / -decay) - 1.0
    return stability / factor * (target ** (-1.0 / decay) - 1.0)


def _adjust_states(col: Any, session: Any, entry: Any) -> None:
    """The fork's answering rules that an add-on can apply through the
    states it hands to the reviewer (Anki lets them be changed before an
    answer, as custom scheduling does). For every deck, whatever orders it.

    Skip learning/relearning queues (with FSRS): every answer leaves the card
    a review card. One answered Again stays in review with the interval Anki
    computed for after the relearning step; a card in a relearning step goes
    back to review likewise. A new card, or one in learning steps, graduates
    with FSRS's interval for the answer, in whole days, each answer at least a
    day longer than the one before it (Again, Hard, Good, Easy), as the fork
    does (rslib/src/scheduler/states/learning.rs, button_intervals.rs).

    Same-day lapses: only a review card's first answer of the day adds a lapse
    when answered Again; later ones that day do not, and do not make it a leech.

    "Only mark if young again" (`_only_young_leeches`), for a card in a
    filtered deck too.

    RWKV-Curve (`_apply_curve`), where the card's preset uses it: every
    answer's state anew, by the fork's rules, from the model's curve.
    """
    states = entry.states
    known: dict[str, tuple[int, int]] = {}
    state.fuzz.pop(int(entry.card.id), None)
    _only_young_leeches(col, entry)
    normal = states.current.HasField("normal")
    own_current = fuzz.own_state(states.current)
    reviewed_today = False
    if own_current is not None and own_current.HasField("review"):
        reviewed_today = _reviewed_today(col, entry.card)
        if reviewed_today:
            after = _review_after(states.again)
            if after is not None:
                after.lapses = own_current.review.lapses
                after.leeched = False
    if _apply_curve(col, session, entry):
        return  # RWKV-Curve made every state (the fork's rules, the queues skipped or not)
    if not normal:
        return  # a filtered deck's card
    current = states.current.normal
    options = _collection_settings(col, session)
    if options.skip_learning_queues and options.fsrs:
        for name in ("again", "hard", "good", "easy"):
            state_ = getattr(states, name)
            if state_.HasField("normal") and state_.normal.HasField("relearning"):
                # (a copy of its own first: setting `review` discards `relearning`)
                review = type(state_.normal.relearning.review)()
                review.CopyFrom(state_.normal.relearning.review)
                review.scheduled_days = max(1, review.scheduled_days)
                state_.normal.review.CopyFrom(review)
                known[name] = (int(review.scheduled_days), 0)  # the interval Anki kept: no fuzz now
        if current.HasField("new") or current.HasField("learning"):
            _graduate_at_once(col, session, entry, known)
    if known:
        _keep_fuzz(int(entry.card.id), known)


def _collection_settings(col: Any, session: Any) -> settings.CollectionSettings:
    """The collection-wide switches: the session's (kept for a while), else
    read now (no session: nothing else keeps them)."""
    return session.collection_settings() if session is not None else settings.collection_settings(col)


def _keep_fuzz(card_id: int, known: dict[str, tuple[int, int]]) -> None:
    while len(state.fuzz) >= 4:
        state.fuzz.pop(next(iter(state.fuzz)))
    state.fuzz[card_id] = known


_CURVE_KINDS = {"new": "new", "learning": "learning", "review": "review", "relearning": "relearning"}


def _now_ms() -> int:
    """When the curve is asked about (the tests hold it still)."""
    return int(time.time() * 1000)


def _curve_preset(col: Any, card: Any) -> tuple[int, dict[str, Any]] | None:
    """The home deck and its preset, if the preset uses RWKV-Curve (as its
    scheduler or as RWKV-Instant's fallback)."""
    home = int(card.original_deck_id) or int(card.deck_id)
    conf = col.decks.config_dict_for_deck_id(home)
    return (home, conf) if settings.curve_enabled(conf) else None


def _curve_missing(col: Any, entry: Any) -> None:
    """A card of an RWKV-Curve preset shown with Anki's own FSRS states
    because the model is not there: the user is told, once."""
    if state.curve_told or state.curve_unavailable is None:
        return
    if entry.states.current.HasField("filtered") and entry.states.current.filtered.HasField("preview"):
        return
    if _curve_preset(col, entry.card) is not None and bool(col.all_config().get("fsrs", False)):
        state.curve_told = True
        state.curve_unavailable()


def _apply_curve(col: Any, session: Any, entry: Any) -> bool:
    """RWKV-Curve (the fork's `update_reviewer_scheduling_states`): where the
    card's preset uses it, every answer's state is made anew by the fork's
    rules with the interval at which the model's curve after that answer
    falls to the target, and the S90 of that answer as its stability
    (curve.py). Anki writes them when the card is answered. False, and
    Anki's own states stay, for a preview in a filtered deck, without FSRS
    (the fork's curve replaces FSRS's intervals, which are not there then),
    and where the model has no curve for the card."""
    found = _curve_preset(col, entry.card)
    if found is None:
        return False
    home, conf = found
    states = entry.states
    if states.current.HasField("normal"):
        own = states.current.normal
        kind = _CURVE_KINDS.get(own.WhichOneof("kind") or "")
    elif states.current.filtered.HasField("rescheduling"):
        own = states.current.filtered.rescheduling.original_state
        kind = "filtered" if own.WhichOneof("kind") in _CURVE_KINDS else None
    else:
        return False  # a preview: no S90, nothing changed (the fork's preview.rs)
    if kind is None:
        return False
    options = _collection_settings(col, session)
    if not options.fsrs:
        return False
    if session is None or not session.ready or session.engine is None:
        _curve_missing(col, entry)
        return False
    started = time.time()
    card = entry.card
    deck_dict = col.decks.get(home, default=False) or {}
    own_ret = deck_dict.get("desiredRetention")
    if own_ret:
        target = float(own_ret) / 100 if float(own_ret) > 1 else float(own_ret)
    else:
        target = float(conf.get("desiredRetention", 0.9))
    spec = {"card": int(card.id), "note": int(card.note_id), "deck": home, "preset": int(conf.get("id", 1)), "state": kind}
    if session._busy.reentered():
        return False  # (inside another call's wait for the engine: Anki's states for this once)
    with session._busy:
        session.sync()  # the engine has every answer before it is asked
        engine = session.engine
        if engine is None:
            return False
        session._foreground.set()
        try:
            predicted = engine.predict([spec], _now_ms(), target=target, enforce_grade_order=settings.enforce_grade_order(conf)).get(int(card.id))
        finally:
            session._foreground.clear()
    if predicted is None or len(predicted.intervals) != 4 or any(value is None or not value > 0 for value in predicted.intervals):
        return False  # the fork too leaves Anki's states then
    seed = curve.fuzz_seed(int(card.id), int(card.reps))
    balancer = curve.LoadBalancer(col, epoch=session._tree_epoch) if options.load_balancer else None
    bury = bool(conf.get("rev", {}).get("bury", False))
    in_filtered = bool((col.decks.get(int(card.deck_id), default=False) or {}).get("dyn"))
    ctx = curve.Context(
        conf,
        same_day=options.same_day,
        skip_learning_queues=options.skip_learning_queues,
        in_filtered_deck=in_filtered,
        factor=curve.fuzz_factor(seed),
        balancer=balancer,
        seed=seed,
        note_id=int(card.note_id) if bury else None,
        conf_id=int(conf.get("id", 1)),
    )
    count_lapse = not (own.HasField("review") and _reviewed_today(col, card))
    known = curve.build(states, predicted.intervals, predicted.s90s, ctx, count_review_lapse=count_lapse)
    if known is None:
        return False
    _keep_fuzz(int(card.id), known)
    state.curve_seconds.append(time.time() - started)
    del state.curve_seconds[:-200]
    return True


def _review_after(state_: Any) -> Any:
    """The review state inside what an answer leads to: the card's next
    review state, also where it first goes through a relearning step."""
    own = fuzz.own_state(state_)
    if own is None:
        return None
    if own.HasField("review"):
        return own.review
    if own.HasField("relearning"):
        return own.relearning.review
    return None


def _only_young_leeches(col: Any, entry: Any) -> None:
    """The fork's Lapses → "Only mark if young again"
    (rslib/src/scheduler/states/review.rs, `leech_young_enough`): a review
    card that reaches the leech threshold with Again is marked as a leech
    only if that answer leaves it young: stability under 21 days with FSRS,
    else an interval under 21 days. Anki has already decided by the threshold
    (`leeched` in the state for Again); where the preset has the option on
    and the card is not young, the mark is taken off the state, and Anki then
    neither tags the note nor suspends the card. Nothing else is changed: the
    lapse is counted as it would be."""
    states = entry.states
    current = fuzz.own_state(states.current)
    if current is None or not current.HasField("review"):
        return
    after = _review_after(states.again)
    if after is None or not after.leeched:
        return
    home = int(entry.card.original_deck_id) or int(entry.card.deck_id)
    try:
        conf = col.decks.config_dict_for_deck_id(home)
        if not settings.leech_only_if_young(col, conf):
            return
    except Exception:
        return
    if after.HasField("memory_state"):
        young = after.memory_state.stability < settings.YOUNG_LEECH_THRESHOLD_DAYS
    else:
        young = after.scheduled_days < settings.YOUNG_LEECH_THRESHOLD_DAYS
    if not young:
        after.leeched = False


def _graduate_at_once(col: Any, session: Any, entry: Any, known: dict[str, tuple[int, int]] | None = None) -> None:
    """A new or learning card with the learning queues skipped: no step, a
    review interval for every answer. `known`: told, per answer, the days set
    and how far fuzz moved them."""
    states = entry.states
    learning = [name for name in ("again", "hard", "good", "easy") if getattr(states, name).HasField("normal") and getattr(states, name).normal.HasField("learning")]
    if not learning or not all(getattr(states, name).normal.learning.HasField("memory_state") for name in learning):
        return  # no FSRS state to take an interval from
    target, conf = _target_and_preset(col, session, entry.card)
    decay = fuzz.decay_of(conf)
    maximum = max(1, int(conf.get("rev", {}).get("maxIvl", 36500)))
    ease = float(conf.get("new", {}).get("initialFactor", 2500)) / 1000
    before = 0
    for name in ("again", "hard", "good", "easy"):
        state_ = getattr(states, name)
        if not state_.HasField("normal"):
            continue
        floor = min(before + 1, maximum)
        if state_.normal.HasField("learning"):
            memory = state_.normal.learning.memory_state
            plain = days = min(max(int(round(_days_for(memory.stability, target, decay))), floor), maximum)
            try:
                # Anki's fuzz for that interval (its ranges; not the draw the
                # fork would make, and without the load balancer)
                days = min(max(days + int(col.fuzz_delta(entry.card.id, days)), floor), maximum)
            except Exception:
                pass
            review = type(states.easy.normal.review)()
            review.scheduled_days = days
            review.elapsed_days = 0
            review.ease_factor = ease
            review.memory_state.CopyFrom(memory)
            state_.normal.review.CopyFrom(review)
        elif state_.normal.HasField("review"):
            # (Easy: Anki's own interval, kept above the answers before it)
            days = min(max(int(state_.normal.review.scheduled_days), floor), maximum)
            state_.normal.review.scheduled_days = days
            plain = days
            if state_.normal.review.HasField("memory_state"):
                # without fuzz: FSRS's days for the answer, above the answer before
                plain = min(max(int(round(_days_for(state_.normal.review.memory_state.stability, target, decay))), floor), maximum)
        else:
            continue
        if known is not None:
            known[name] = (days, days - plain)
        before = days


def _with_rules(col: Any, session: Any, out: Any) -> Any:
    """Anki's own queue with the answering rules applied to its first card.
    `session` may be None: the rules need no model (RWKV-Curve's states do,
    and are then Anki's: `_apply_curve`)."""
    if out.cards:
        try:
            _adjust_states(col, session, out.cards[0])
        except EngineError:
            if session is not None and session.ready:
                raise
        except Exception as err:
            if session is not None:
                session.last_error = repr(err)
    return out


def _checked_pick(col: Any, session: Any, current: int, deck_ids: list[int]) -> int | None:
    """The session's pick, looked up as it is now: a card suspended, buried,
    moved or deleted a moment ago (Anki refreshes the reviewer before it
    tells add-ons about a change) is not shown."""
    for _ in range(2):
        choice = session.pick(current, deck_ids)
        if choice is None or not session.active:
            return None
        try:
            card = col._backend.get_card(choice)
        except Exception:
            card = None  # deleted
        if card is not None and card.deck_id in deck_ids and ((card.ctype == 2 and card.queue == 2) or (card.queue == 3 and session.head_kind == "interday")):
            return choice
        session.settings_changed(decks=False, queue=False)
    return None


def live_review_count(col: Any, session: Any) -> tuple[int, int] | None:
    """(capped review count, uncapped total due) of the deck being reviewed by
    the predictions at hand: for the reviewer to show when every card has been
    predicted again behind the card on screen. None where the count is not the
    model's (the deck's preset has RWKV-Instant off, or the model is not ready)."""
    if session is None or not session.ready:
        return None
    if not session._busy.acquire(blocking=False):
        return None
    try:
        current = col.decks.get_current_id()
        deck = session.decks().get(current)
        if deck is None or not deck.preset.enabled:
            return None
        counts = session.due_counts_for_reviewer(current, list(col.decks.deck_and_child_ids(current)))
    finally:
        session._busy.release()
    if counts is None:
        return None
    state.shown = counts
    return counts


def _entry(col: Any, queued: Any, card_id: int, kind: Any) -> Any:
    entry = queued.cards.add()
    entry.card.CopyFrom(col._backend.get_card(card_id))
    entry.queue = kind
    entry.states.CopyFrom(col._backend.get_scheduling_states(card_id))
    entry.context.deck_name = col.decks.name(entry.card.deck_id)
    entry.context.seed = random.getrandbits(32)
    return entry


def _counted(out: Any, session: Any, new_count: int, learning_count: int) -> Any:
    """Anki's queue as it is (its own card first), with the model's counts:
    the count must not jump when a new or learning card is on top."""
    shown = QueuedCards()
    shown.CopyFrom(out)
    shown.new_count = new_count
    shown.learning_count = learning_count
    shown.review_count = session.due_count
    return shown


def _blocked_intraday_learning(col: Any, session: Any, deck_ids: list[int], rules: Any) -> int:
    """Intraday learning cards due within learn-ahead that are currently
    deferred by RWKV repeat spacing (`blocked_rwkv_learning_count`)."""
    if rules.min_other_answers <= 0 and rules.min_seconds <= 0:
        return 0
    cutoff = int(time.time()) + int(col.get_preferences().scheduling.learn_ahead_secs)
    ids = ",".join(str(int(d)) for d in deck_ids)
    cids = col.db.list(f"select id from cards where did in ({ids}) and queue in (1, 4) and due <= ?", cutoff)
    if not cids:
        return 0
    waiting = set(session._last_answers(deck_ids, rules.min_other_answers)) if rules.min_other_answers > 0 else set()
    latest = int(time.time() * 1000) - rules.min_seconds * 1000
    blocked = 0
    with session._lock:
        last_of = session.last_answer.get
        for cid in cids:
            last = last_of(int(cid))
            if int(cid) in waiting or (last is not None and last > latest):
                blocked += 1
    return blocked


def _first_new(sched: Any, out: Any) -> Any:
    """Anki's next new card, from further down its queue."""
    whole = out.new_count + out.learning_count + out.review_count + 10
    for limit in (64, 256, 1024, whole):
        fetch = min(limit, whole)
        more = _ask_anki(sched, fetch_limit=fetch)
        for entry in more.cards:
            if entry.queue == QueuedCards.NEW:
                return entry
        if len(more.cards) < fetch or fetch >= whole:
            break
    return None


def _with_pick(sched: Any, session: Any) -> Any:
    col = sched.col
    current = col.decks.get_current_id()
    deck_ids = list(col.decks.deck_and_child_ids(current))
    choice = _checked_pick(col, session, current, deck_ids)
    if not session.active:
        return _with_rules(col, session, _ask_anki(sched))  # this deck's preset does not use RWKV-Instant
    rules = session.decks()[current].preset
    state.shown = (session.due_count, session.due_uncapped_raw)
    # (with nothing of the model's to show, Anki is asked afresh: what it
    # has waiting decides what comes)
    out = _anki_has_nothing_first(sched, deck_ids, rules, session) if choice is not None else None
    if out is None:
        out = _ask_anki(sched)
        state.last = out
        state.last_key = (current, col.sched.today, rules.new_mix, session._tree_epoch, col.db.scalar("select max(id) from cards") or 0)
        state.last_at = time.time()
        top = out.cards[0] if out.cards else None
        effective_new = out.new_count
        if session.new_limit_after_reviews is not None:
            effective_new = min(effective_new, session.new_limit_after_reviews)
        blocked_learn = session.blocked_interday + (_blocked_intraday_learning(col, session, deck_ids, rules) if out.learning_count else 0)
        # Relax blocked learning count if no other card is selectable (rwkv.rs:99-114)
        effective_learning = max(0, out.learning_count - blocked_learn) if (choice is not None or effective_new > 0 or out.learning_count > blocked_learn) else out.learning_count
        # 1. A card in learning steps whose time has come: first, in the fork
        # as in Anki. One answered a moment ago waits, as a review card would,
        # while there is something else to show.
        # (a card whose answer was just undone comes before all of that)
        first = not session.head_undone
        if first and top is not None and top.queue == QueuedCards.LEARNING and top.card.queue in (1, 4) and top.card.due <= time.time():
            if choice is None or not session.must_wait(top.card.id, current, deck_ids):
                _adjust_states(col, session, top)
                return _counted(out, session, effective_new, effective_learning)
        # 2. New cards: before, after or among the reviews and the cards in
        # learning steps of a day or more ("New/review order"). Anki mixes
        # them with the reviews *it* counts as due, which are not the
        # model's, so the place of the next new card is worked out here.
        if first and top is not None and effective_new > 0:
            if choice is None or rules.new_mix == settings.BEFORE_REVIEWS:
                new_now = True
            elif rules.new_mix == settings.AFTER_REVIEWS:
                new_now = False
            else:
                new_now = session.new_card_now(effective_new)
            if new_now:
                found = top if top.queue == QueuedCards.NEW else _first_new(sched, out)
                if found is not None:
                    queued = QueuedCards()
                    queued.CopyFrom(out)
                    del queued.cards[:]
                    queued.new_count = effective_new
                    queued.learning_count = effective_learning
                    queued.review_count = session.due_count
                    shown = queued.cards.add()
                    shown.CopyFrom(found)
                    _adjust_states(col, session, shown)
                    return queued
    else:
        state.skipped += 1
        effective_new = out.new_count
        if session.new_limit_after_reviews is not None:
            effective_new = min(effective_new, session.new_limit_after_reviews)
        blocked_learn = session.blocked_interday + (_blocked_intraday_learning(col, session, deck_ids, rules) if out.learning_count else 0)
        effective_learning = max(0, out.learning_count - blocked_learn) if (choice is not None or effective_new > 0 or out.learning_count > blocked_learn) else out.learning_count
    queued = QueuedCards()
    queued.CopyFrom(out)
    del queued.cards[:]
    queued.new_count = effective_new
    queued.learning_count = effective_learning
    queued.review_count = session.due_count
    if choice is not None:
        # 3. The first of the model's reviews, of the review cards it has no
        # prediction for (by Anki's due date), and of the cards in learning
        # steps of a day or more, in the order of the fork's queue.
        kind = QueuedCards.LEARNING if session.head_kind == "interday" else QueuedCards.REVIEW
        _adjust_states(col, session, _entry(col, queued, choice, kind))
        return queued
    # 4. Nothing of those and no new card: what Anki has left is a card in a
    # learning step that it shows ahead of its time.
    if out.cards and out.learning_count:
        whole = out.new_count + out.learning_count + out.review_count + 10
        more = out if out.cards[0].queue == QueuedCards.LEARNING else _ask_anki(sched, fetch_limit=max(whole, 500))
        for entry in more.cards:
            if entry.queue == QueuedCards.LEARNING and entry.card.queue in (1, 4):
                picked = queued.cards.add()
                picked.CopyFrom(entry)
                _adjust_states(col, session, picked)
                break
    return queued

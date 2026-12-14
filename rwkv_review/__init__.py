"""RWKV review order for stock Anki.

Runs the RWKV recall model of the JSchoreels/anki fork beside unmodified
Anki, orders reviews as the fork's RWKV-Instant does, and gives answers the
intervals of its RWKV-Curve (through the states Anki then applies: patch.py,
curve.py). Anki itself grades every answer and writes it. The add-on never
writes to notes or the review log, and to cards only on the user's command
(RWKV-Curve's rescheduling: reschedule.py) and for the places in a filtered
deck ordered by RWKV recall (filtered_order.py); it writes the fork's settings, selects a deck and the current one
again before an answer (or, where an Anki refuses that, passes the card
through a filtered deck of its own: see patch.py), and takes a repeat of the
day off the decks' count of the day's reviews where the fork would not count
it.

    history.py      the review history as the model sees it (from col.db)
    engine.py       the model, as a process this add-on starts
    models.py       which model runs, kept in the profile where the fork keeps it
    prompts.py      the fork's questions before the state is built, and how far a build is
    settings.py     the fork's RWKV settings, read and written where the fork keeps them
    deckoptions.py  those settings in Anki's deck options screen (deckoptions.js)
    session.py      keeps the model in step with the review log; picks the card
    patch.py        hands the pick to Anki's reviewer; the fork's answering rules
    pending.py      "…" in the deck list and the overview while counts are not known
    limits.py       the deck list's counts, named as the fork names them
    first_run.py    the first start's window: steps and review order to change for RWKV
    timebox.py      the bar and the summary while a timebox runs
    cardinfo.py     the fork's rows in Card Info (cardinfo.js)
    fuzz.py         how far fuzz moved an answer's interval
    curve.py        RWKV-Curve's answer states, its fuzz draw and load balancer
    searches.py     the fork's search terms (prop:rwkv:r, is:rwkv:due) and filtered decks built with them
    stats_graph.py  the fork's two series in Statistics → Card Retrievability (stats_graph.js)
    retrievability_cache.py  stored predictions for calibration, beside the collection, as the fork stores them
    memorised.py    the Memorised history for add-ons (every card's recall on every past day)
    fsrs_api.py     the fork's extra Collection methods (FSRS values of cards)
    scheduler_api.py  aqt.rwkv_scheduler: the fork's functions for other add-ons
    reviewer.py     those three in Anki's reviewer and deck list
    reschedule.py   RWKV-Curve's rescheduling (deck options, the deck list's gear menu)
    filtered_order.py  a filtered deck ordered by RWKV recall
    preferences.py  the fork's box for the fuzz in Anki's Preferences
    calibration.py  predictions against answers, FSRS beside them
    fsrs.py         what FSRS predicts for each past review
    dialog.py       the window under Tools: status and tools
    calibration_window.py  the calibration window

This file is the part that needs Anki's window. The rest runs on the `anki`
library alone, which is how it is tested.
"""

from __future__ import annotations

import os
from typing import Any

try:
    from aqt import gui_hooks, mw
except ImportError:  # the anki library without the app (tests)
    mw = None  # type: ignore[assignment]

if mw is not None:
    import threading
    import time

    from aqt.qt import QAction, QTimer
    from aqt.utils import tooltip

    from . import calibration_window, cardinfo, deckoptions, first_run, fsrs_api, limits, models, patch, pending, preferences, prompts, reschedule, retrievability_cache, reviewer, scheduler_api, searches, settings, stats_graph
    from .engine import WASM, engine_available, engine_mode
    from .session import Declined, Session, forget_saved_state

    _session: Session | None = None  # the one in use
    _pending: Session | None = None  # one that is still starting
    # Building the state was declined: until the profile is opened again
    # nothing starts by itself, and Anki's own order applies (the fork:
    # "RWKV state will be unavailable until you build it").
    _declined = False
    _failed = False  # a start failed: no other is tried by itself (the user is told once)
    _asking: Any = None  # the question that is open, with the session it is about
    # Nothing starts by itself while this is set: another model was saved and
    # the question whether to build its state is open, or the engine is being
    # stopped to be started again. (Anki can report an operation in the
    # middle of either: whatever is waiting to run on the main thread runs
    # when anything else is handed to it.)
    _hold = False
    # The times the engine was started again without being asked to, after
    # one that was lost soon after its own start (`_engine_lost`), and when
    # the one in use was taken into use: by the clock that does not go back.
    _came_back: list[float] = []
    _in_use_since = 0.0
    AGAIN_SOON = 60.0  # lost within so many seconds of its start: counted
    AGAIN_WITHIN, AGAIN_TIMES = 600.0, 3  # so often in so many seconds, and then no more
    _model_question: Any = None  # that question's window, while it is open
    _progress: Any = None  # the window that says how far a build is
    _store: Any = None  # (I11) the stored predictions of the open collection
    _recorder: Any = None  # what an answer records in it

    def _config() -> dict[str, Any]:
        return mw.addonManager.getConfig(__name__) or {}

    def _default_on() -> bool:
        return bool(_config().get("presets_without_a_choice_use_rwkv", False))

    def _state_dir() -> str:
        return os.path.join(mw.pm.profileFolder(), "rwkv_review")

    def _in_use() -> bool:
        """Whether any preset uses RWKV-Instant or RWKV-Curve. As in the
        fork, the model is not loaded otherwise (the answering rules for
        every deck need none: patch.py)."""
        try:
            return settings.in_use(mw.col.decks.all_config(), _default_on())
        except Exception:
            return False

    def _start(*_args: Any, build: str = "ask", explicit: bool = False, then: Any = None) -> None:
        """Starts the engine for the open profile, in the background.

        `build`: what happens when there is no saved state to go on from and
        the whole history has to be replayed. "ask": the fork's question
        first. "build": no question (it was asked, or "Build Cache" was
        pressed). "recover": no question either, with the fork's words for a
        state brought back after a change to decks or presets.
        `explicit`: asked for by the user, also after a build was declined.
        `then`: called with the session when it is ready."""
        global _pending, _declined, _failed
        if _pending is not None or _session is not None or mw.col is None:
            return
        config = _config()
        if not config.get("enabled", True):
            return
        if explicit:
            _declined = _failed = False
        if _declined or _failed or (_hold and not explicit) or not _in_use():
            return
        if not mw.col.v3_scheduler():
            _failed = True
            tooltip("RWKV review order needs the v3 scheduler.")
            return
        if not engine_available():
            _failed = True
            tooltip("RWKV review order: no engine for this computer in the add-on.")
            return
        kind, precision, beside = models.for_session(mw.col, mw.pm.profile, config)
        session = Session(mw.col, _state_dir(), {**config, "model": kind, "precision": precision, "instant_model": beside})
        _pending = session
        wants = {"calibration": False}
        if build == "ask":
            tooltip(prompts.LOADING)
        else:
            _show_progress(session, prompts.RECOVERING if build == "recover" else prompts.BUILDING)

        def replayed(done_: int, total: int) -> None:
            if session.built:  # the whole history: worth a window
                mw.taskman.run_on_main(lambda: _progress_told(session, done_, total))

        def done(future: Any) -> None:
            global _session, _pending, _declined, _failed, _in_use_since
            wanted = _pending is session  # not stopped meanwhile
            if wanted:
                _pending = None
            _close_progress(session)
            try:
                future.result()
            except Declined:
                session.close(save=False)
                if wanted:
                    _declined = True
                    _redraw_counts()  # Anki's own numbers, no longer "…"
                return
            except Exception as err:
                session.close(save=False)
                if wanted:
                    _failed = True
                    tooltip(f"{prompts.NOT_RECOVERED if build == 'recover' else prompts.NOT_BUILT} ({err})", period=8000)
                    _redraw_counts()
                return
            if not wanted or mw.col is None:
                session.close(save=False)
                return
            # decks, options and cards may have been changed while it started
            session.settings_changed()
            if _recorder is not None:
                session.recorder = _recorder.for_session(session)  # (I11) each answer's prediction, stored
            _session = session
            _in_use_since = time.monotonic()
            session.on_full_pass = lambda: mw.taskman.run_on_main(lambda: _full_pass_done(session))
            patch.state.curve_told = False  # (RWKV-Curve has its model again)
            tooltip(prompts.RECOVERED if build == "recover" else prompts.READY)
            cardinfo.refresh_open_pages()  # (the fork: Card Info after rwkv_state_did_prepare)
            # a reviewer that is already open goes on with the model's order,
            # and counts that stood as "…" are filled in
            if mw.state == "review":
                mw.reviewer.nextCard()
            else:
                _redraw_counts()
            if wants["calibration"]:
                calibration_window.start(session.recall_model, session.config["precision"])
            if then is not None:
                then(session)

        confirm = _question_at_start(session, wants) if build == "ask" else None
        # Outside Anki's queue of collection tasks: answers, the deck list and
        # the overview go through that queue one at a time, and would all wait
        # for the start (a minute, the first time, on a large collection). The
        # start only reads.
        mw.taskman.run_in_background(lambda: session.start(confirm_build=confirm, replayed=replayed), done, uses_collection=False)
        _redraw_counts()  # "…" for the decks the model will count

    def _question_at_start(session: Session, wants: dict[str, bool]) -> Any:
        """What the start asks when it finds no saved state (it runs on a
        thread of its own and waits for the answer there)."""

        def confirm() -> bool:
            answered = threading.Event()
            choice = [prompts.CANCEL]

            def chosen(number: int) -> None:
                global _asking
                if _asking is not None and _asking[0] is session:
                    _asking = None
                choice[0] = number
                answered.set()

            def ask() -> None:
                global _asking
                if _pending is not session or mw.col is None:
                    answered.set()
                    return
                _asking = (session, prompts.ask_at_start(chosen))
                _redraw_counts()  # (the fork: counts are not pending while it asks)

            mw.taskman.run_on_main(ask)
            while not answered.wait(0.2):
                if session._closed:
                    return False
            if choice[0] == prompts.CANCEL:
                return False
            wants["calibration"] = choice[0] == prompts.BUILD_AND_CALIBRATE
            mw.taskman.run_on_main(lambda: _show_progress(session, prompts.BUILDING) if _pending is session else None)
            return True

        return confirm

    def _show_progress(session: Session, label: str) -> None:
        global _progress
        _close_progress(None)
        _progress = (session, prompts.BuildProgress(label))

    def _progress_told(session: Session, done: int, total: int) -> None:
        if _progress is not None and _progress[0] is session:
            _progress[1].told(done, total)

    def _close_progress(session: Session | None) -> None:
        global _progress
        if _progress is not None and (session is None or _progress[0] is session):
            window, _progress = _progress[1], None
            try:
                window.close()
            except RuntimeError:
                pass  # gone with Anki's window

    def _redraw_counts() -> None:
        if mw.state == "deckBrowser":
            mw.deckBrowser.refresh()
        elif mw.state == "overview":
            mw.overview.refresh()

    def _counts_pending() -> bool:
        """Whether the model's review counts are not known yet: it is still
        starting, or its predictions have grown old and are being made
        again (the deck list asks for that itself: patch.py, `_model_counts`)."""
        if _pending is not None:
            return _asking is None  # (not while the question whether to build is open)
        session = _session
        return session is not None and session.ready and session.refreshing_stale()

    def _deck_list_will_render(deck_browser: Any, content: Any) -> None:
        if mw.col is None:
            return
        waiting: set[int] = set()
        if _counts_pending():
            try:
                waiting = pending.scopes(mw.col, _default_on())
                content.tree = pending.in_deck_list(content.tree, waiting)
            except Exception:
                waiting = set()  # Anki's numbers as they are
            if _session is not None:  # (a start redraws by itself when it is done)
                _when_refreshed(_session)
        # the counts named as the fork names them, showing actual uncapped counts
        # by default or "M (/N)" when enabled in Preferences → Review
        try:
            tree_root = deck_browser._render_data.tree
            shown_counts = _deck_review_counts(tree_root)
            content.tree = limits.in_deck_list(
                content.tree,
                list(shown_counts),
                shown_counts,
                patch.state.uncapped_by_deck,
                waiting,
                split_limit=settings.show_review_limit_split(mw.col),
            )
        except Exception:
            pass

    def _deck_review_counts(tree: Any) -> dict[int, int]:
        out: dict[int, int] = {}
        stack = list(tree.children)
        while stack:
            node = stack.pop()
            out[int(node.deck_id)] = int(node.review_count)
            stack.extend(node.children)
        return out

    def _full_pass_done(session: Any) -> None:
        """Every card has been predicted again (behind the card on screen,
        after an answer): the reviewer's review count is drawn again."""
        if _session is not session or mw.col is None or mw.state != "review" or getattr(mw.reviewer, "card", None) is None:
            return
        try:
            counts = patch.live_review_count(mw.col, session)
            if counts is not None:
                reviewer.show_review_count(mw.reviewer, counts[0], counts[1])
        except Exception:
            pass  # the count of the next card is right in any case

    def _overview_will_render(overview: Any, content: Any) -> None:
        if mw.col is None:
            return
        # (the fork: pending "…" only while the state loads)
        if _pending is not None and _asking is None:
            try:
                if int(mw.col.decks.get_current_id()) in pending.scopes(mw.col, _default_on()):
                    content.table = pending.in_overview(content.table)
                    return
            except Exception:
                pass
        try:
            found = limits._OVERVIEW_REVIEW.search(content.table)
            if found is None:
                return
            shown = int(found.group(1))
            current = int(mw.col.decks.get_current_id())
            if patch.state.shown is not None and patch.state.shown[0] == shown:
                total = patch.state.shown[1]
            else:
                total = patch.state.uncapped_by_deck.get(current)
            content.table = limits.in_overview(
                content.table,
                shown,
                total,
                split_limit=settings.show_review_limit_split(mw.col),
            )
        except Exception:
            pass

    _refresh_watcher: Any = None

    def _when_refreshed(session: Any) -> None:
        """Draws the deck list again when the predictions have been made."""
        global _refresh_watcher
        if _refresh_watcher is session:
            return
        _refresh_watcher = session

        def look() -> None:
            global _refresh_watcher
            if _session is not session or not session.ready:
                if _refresh_watcher is session:
                    _refresh_watcher = None
                return
            if session.refreshing_stale():
                QTimer.singleShot(150, look)
            else:
                if _refresh_watcher is session:
                    _refresh_watcher = None
                if mw.state == "deckBrowser":
                    mw.deckBrowser.refresh()

        QTimer.singleShot(150, look)

    def _stop(*_args: Any) -> None:
        """Stops the engine: the one in use (its state is saved) and one
        that is still starting (it is dropped, and a question about it
        closed)."""
        global _session, _pending, _asking, _hold
        session, _session = _session, None
        pending, _pending = _pending, None
        asking, _asking = _asking, None
        held, _hold = _hold, True  # (nothing starts by itself in the middle of this)
        try:
            _close_progress(None)
            if pending is not None:
                pending.close(save=False)
            if asking is not None:
                try:
                    asking[1].close()
                except RuntimeError:
                    pass
            if session is not None:
                session.close()
        finally:
            _hold = held

    def _open_store() -> None:
        """(I11) The stored predictions beside the collection, attached to
        Anki's connection as the fork attaches them. Done when nothing is in
        Anki's undo history: the attachment drops it (retrievability_cache.py)."""
        global _store, _recorder
        if mw.col is None:
            return
        try:
            path = retrievability_cache.cache_path(mw.col.path)
            if _store is None or _store.path != path:
                _close_store()
                _store = retrievability_cache.Store(path)
                _recorder = retrievability_cache.Recorder(_store, _state_dir(), lambda col, deck: cardinfo.rwkv_active(col.decks.config_dict_for_deck_id(deck), _default_on()))
            retrievability_cache.attach(mw.col, _store)
            fsrs_api.install_backend(mw.col)
        except Exception as err:
            print(f"rwkv-fukibi: the stored predictions could not be opened: {err}")

    def _close_store(*_args: Any) -> None:
        global _store, _recorder
        scheduler_api.cancel_rwkv_memorised_history()
        store, _store, _recorder = _store, None, None
        if store is not None:
            store.close()

    def _reopened(*_args: Any) -> None:
        if mw.col is not None:
            mw.col._rwkv_fukibi_attached = None  # (Anki's new connection has nothing attached)
        _open_store()
        _start()

    def _model_now(col: Any) -> tuple[str, str]:
        """The model RWKV-Instant predicts recall with, and its precision."""
        session = _session
        if session is not None:
            return session.recall_model, session.config["precision"]
        kind, precision, beside = models.for_session(col, mw.pm.profile, _config())
        return beside or kind, precision

    def _opened(*_args: Any) -> None:
        """A profile was opened: what was declined in the one before does not count."""
        global _declined, _failed, _hold
        _declined = _failed = _hold = False
        _open_store()
        if first_run.due(mw.pm.profile):
            QTimer.singleShot(0, lambda: _first_run(then=_start))
        else:
            _start()

    def _first_run(then: Any = None) -> Any:
        """The first start in this profile: the presets to change for RWKV, once."""
        if mw.col is None:
            return None
        try:
            return first_run.show(mw, mw.col, _default_on(), _presets_changed, on_closed=then)
        except Exception as err:
            print(f"rwkv-fukibi: the first start's window could not be shown: {err}")
            if then is not None:
                then()
            return None

    def _presets_changed() -> None:
        if _session is not None:
            _session.settings_changed()
        _redraw_counts()

    def _restart(*_args: Any) -> None:
        """Asked for by the user ("Start again", the add-on's configuration saved)."""
        _stop()
        _start(explicit=True)

    def _build_cache(calibrate: bool = False) -> None:
        """The fork's "Build Cache": the state is built from the whole
        history, whatever is saved."""
        session = _session or _pending
        if session is not None:
            session.forget_saved_state()
        _stop()
        forget_saved_state(_state_dir())
        after = (lambda session: calibration_window.start(session.recall_model, session.config["precision"])) if calibrate else None
        _start(build="build", explicit=True, then=after)

    def _running_models(session: Session) -> tuple[str, str, str | None]:
        return session.model, session.config["precision"], session.instant_model

    def _models_saved(before: tuple[str, str, str | None]) -> None:
        """Another model was saved in the deck options. As the fork: the
        state of the model before is no longer used, and a question offers
        to build the new one's."""
        global _hold
        running = _session or _pending
        target = models.for_session(mw.col, mw.pm.profile, _config())
        active = _running_models(running) if running is not None else before
        if active == target:
            return
        _hold = True  # until the question is answered
        _stop()
        _redraw_counts()
        if not _in_use() or not _config().get("enabled", True):
            _hold = False
            return

        def chosen(choice: int) -> None:
            global _declined, _hold, _model_question
            _hold = False
            _model_question = None
            if _session is not None or _pending is not None or mw.col is None:
                return  # built meanwhile, by "Build Cache"
            if choice == prompts.CANCEL:
                _declined = True
                return
            _build_cache(calibrate=choice == prompts.BUILD_AND_CALIBRATE)

        def ask() -> None:
            global _hold, _model_question
            if mw.col is None or not _hold:
                _hold = False
                return
            _model_question = prompts.ask_after_model_change(chosen)

        # (the save must have finished closing the deck options first)
        QTimer.singleShot(0, ask)

    def _follow_presets() -> None:
        """A change to the presets can change which model runs (the fork:
        `refresh_rwkv_runtime_models_after_preset_change`), or leave no
        preset with RWKV-Instant, or bring the first one."""
        running = _session or _pending
        if running is None:
            _start(build="recover")  # (not after a build was declined, or a start failed)
            return
        if not _hold and not _in_use():
            _stop()
            return
        if not _hold and _running_models(running) != models.for_session(mw.col, mw.pm.profile, _config()):
            _stop()
            _start(build="recover")

    def _profile_closes(*_args: Any) -> None:
        """A calibration at work would keep Anki's process alive after its
        windows are gone, and go on reading a collection that is closed. A
        question left open is about this profile: it goes with it."""
        calibration_window.close_all()
        question = _model_question
        if question is not None:
            try:
                question.close()
            except RuntimeError:
                pass

    def _collection_closes(*_args: Any) -> None:
        calibration_window.close_all("Stopped: Anki closed the collection (a sync, an import or an export). Calibration… in Tools → RWKV review order… starts it again.")

    def _after_sync(*_args: Any) -> None:
        """A sync may have brought reviews from another device that are
        older than the newest one here, or deck options and cards changed
        there. Newer reviews are taken in by the next pick, and settings are
        read again. Only if the past of the review log changed is the log
        read afresh (the saved state is kept as far as it still holds)."""
        session = _session
        if session is not None and session.ready:
            try:
                if session.log_unchanged():
                    session.settings_changed()
                    _follow_presets()
                    return
            except Exception:
                pass
        # also when a start was under way: it may have read the log mid-sync
        _stop()
        _start()

    def _engine_lost(session: Any) -> None:
        status = session.status

        def told() -> None:
            # The WebAssembly engine lives in a web view, which a phone's
            # system ends or cuts off as it pleases (the app was in the
            # background, memory was short): it is started again, from its
            # saved state and the answers since. Not when it ran out of
            # memory, which it would again. An engine that had run for a
            # while is started again whenever that happens (every return
            # from the background may be one); one lost soon after its
            # start, which may be lost so every time, only a few times.
            now = time.monotonic()
            _came_back[:] = [at for at in _came_back if now - at < AGAIN_WITHIN]
            soon = now - _in_use_since < AGAIN_SOON
            if session is _session and engine_mode() == WASM and "out of memory" not in status.lower() and not (soon and len(_came_back) >= AGAIN_TIMES):
                if soon:
                    _came_back.append(now)
                tooltip("RWKV review order: its engine stopped and is started again.", period=4000)
                _stop()
                _start()
                return
            tooltip(f"RWKV review order stopped ({status}). Anki's own order applies. Tools → RWKV review order… starts it again.", period=8000)

        mw.taskman.run_on_main(told)

    def _curve_unavailable() -> None:
        # (told from the thread that asks for the next card)
        mw.taskman.run_on_main(
            lambda: tooltip("RWKV-Curve: the model is not ready. Anki's own FSRS intervals apply until it is.", period=6000)
        )

    def _fell_back() -> None:
        # (told from the thread that answers)
        mw.taskman.run_on_main(
            lambda: tooltip(
                "RWKV review order: this Anki did not take an answer the usual way. Cards are now answered "
                f'through the filtered deck "{patch.state.deck_name or patch.FALLBACK_DECK}"; nothing else changes.',
                period=8000,
            )
        )

    def _operation_did_execute(changes: Any, handler: Any) -> None:
        if (changes.deck or changes.deck_config or changes.config) and not (handler is mw.reviewer and changes.card):
            cardinfo.refresh_open_pages()  # (the fork's CardInfoManager; Anki shows an answered card again itself)
        # the deck options page's save: what is not in a preset is written now
        saved = deckoptions.operation_did_execute(changes, handler)
        if saved is not None:
            if saved.build:
                _build_cache()
                return
            if saved.reschedule:
                # (as "Build Cache": another model saved with it is brought up without the question)
                if saved.models_changed:
                    _stop()
                deck = saved.deck
                QTimer.singleShot(0, lambda: _reschedule(deck))
            elif saved.models_changed:
                _models_saved(saved.before)
        if _session is None:
            # RWKV-Instant turned on for the first preset: the state is
            # brought up without a question, as the fork does after a change
            # to decks or presets
            if _pending is None and (changes.deck_config or changes.deck) and not (saved is not None and saved.models_changed):
                _follow_presets()
            return
        # An answer in the reviewer also reports a deck change (the deck
        # selection that goes with it: see patch.py); the session follows
        # answers by itself.
        if handler is mw.reviewer and changes.card:
            return
        if changes.deck_config or changes.deck:
            _session.settings_changed()  # deck options or decks were edited
            if changes.deck_config:
                _follow_presets()
        elif changes.card or changes.config:
            _session.settings_changed(decks=False)  # suspended, buried, moved, rescheduled; a setting changed

    def _build_state_then(then: Any) -> None:
        """The fork's "Build RWKV State" before a filtered deck whose search
        needs the model: the state is brought up (loaded, or built from the
        history) with the progress window, then `then`."""
        if _session is not None and _session.ready:
            then()
            return
        if _session is not None:
            _stop()  # (an engine that stopped)
        _start(build="build", explicit=True, then=lambda _session: then())

    def _reschedule(deck_id: int | None = None, waited: float = 0.0) -> None:
        """The fork's rescheduling with RWKV-Curve (`reschedule_rwkv_review_cards_with_progress`):
        the review cards of the deck and its subdecks (None: every deck)
        get the curve's interval, due date and S90, with the fork's progress
        window and its words for the result. The model is brought up first
        where it is not running (the fork's `warm_up_rwkv_state`)."""
        if mw.col is None:
            return
        session = _session
        if session is not None and session.ready:
            _run_reschedule(session, deck_id)
            return
        if _pending is not None or _hold:
            # starting (or about to: a change of model is being followed)
            if waited < 600:
                QTimer.singleShot(200, lambda: _reschedule(deck_id, waited + 0.2))
            else:
                tooltip(reschedule.NOT_STARTED)
            return
        try:
            wanted = bool(reschedule.candidates(mw.col, deck_id))
        except Exception:
            wanted = False
        if not wanted:
            tooltip(reschedule.done_text(0))  # (no card of RWKV-Curve to reschedule: no model needed)
            return
        _build_state_then(lambda: _reschedule(deck_id, waited))

    def _run_reschedule(session: Session, deck_id: int | None) -> None:
        from aqt.operations import on_op_finished

        def progress(label: str, value: int | None, maximum: int | None) -> None:
            mw.taskman.run_on_main(lambda: mw.progress.update(label=label, value=value, max=maximum))

        def done(future: Any) -> None:
            try:
                result = future.result()
            except Exception as err:
                print("RWKV review order: the rescheduling failed:", repr(err))
                reschedule.state.told.append(reschedule.FAILED)
                tooltip(reschedule.FAILED)
                return
            reschedule.state.last = result
            if result.changes is not None:
                on_op_finished(mw, result.changes, None)
            text = reschedule.done_text(result.updated) if result.built else reschedule.NOT_STARTED
            reschedule.state.told.append(text)
            tooltip(text)

        mw.taskman.with_progress(
            lambda: reschedule.reschedule(mw.col, session, deck_id, progress=progress),
            done,
            parent=mw,
            label=reschedule.PREPARING,
            immediate=True,
            uses_collection=True,
            title=reschedule.TITLE,
        )

    def _deck_menu(menu: Any, deck_id: Any) -> None:
        """The fork's "RWKV" in a deck's gear menu, between Options and Export."""
        from aqt.qt import QMenu
        from aqt.utils import tr

        sub = QMenu(reschedule.MENU, menu)
        this_deck = sub.addAction(reschedule.THIS_DECK)
        this_deck.triggered.connect(lambda _checked=False, did=int(deck_id): _reschedule(did))
        every_deck = sub.addAction(reschedule.ALL_DECKS)
        every_deck.triggered.connect(lambda _checked=False: _reschedule(None))
        export = next((action for action in menu.actions() if action.text() == tr.actions_export()), None)
        if export is not None:
            menu.insertMenu(export, sub)
        else:
            menu.addMenu(sub)

    def _show_window() -> None:
        from .dialog import Dialog

        Dialog(lambda: _session, _restart, __name__, _build_cache, _presets_changed, _state_dir).exec()

    patch.install(lambda: _session)
    cardinfo.install(lambda: _session, lambda: _pending is not None, _default_on)
    searches.install(lambda: _session, lambda: _pending, _default_on)
    searches.install_gui(mw, _build_state_then)
    # (I6, I11-I13, A1, A2, A5) statistics, and the fork's calls for other add-ons
    stats_graph.install(mw, lambda: _session, lambda: _pending is not None)
    fsrs_api.install(lambda col: _store if _store is not None and mw.col is not None and searches.same_collection(col, mw.col) else None)
    scheduler_api.configure(
        get_session=lambda: _session,
        get_pending=lambda: _pending,
        get_store=lambda col: _store if mw.col is not None and searches.same_collection(col, mw.col) else None,
        get_model=_model_now,
        get_state_dir=_state_dir,
        get_default_on=_default_on,
    )
    scheduler_api.register()
    calibration_window.storage = lambda: (_store, _state_dir())
    patch.state.on_answered = lambda col, before: _recorder.answered(col, before) if _recorder is not None and mw.col is not None and searches.same_collection(col, mw.col) else None
    deckoptions.install(__name__, lambda: _session, _build_cache, lambda deck_id: _reschedule(deck_id))
    gui_hooks.deck_browser_will_show_options_menu.append(_deck_menu)
    reviewer.install(lambda: _session)
    preferences.install()
    patch.state.on_failure = _engine_lost
    patch.state.on_fallback = _fell_back
    patch.state.curve_unavailable = _curve_unavailable
    gui_hooks.profile_did_open.append(_opened)
    gui_hooks.profile_will_close.append(_stop)
    gui_hooks.profile_will_close.append(_profile_closes)
    gui_hooks.profile_will_close.append(_close_store)
    gui_hooks.collection_will_temporarily_close.append(_collection_closes)
    gui_hooks.sync_did_finish.append(_after_sync)
    gui_hooks.deck_browser_will_render_content.append(_deck_list_will_render)
    gui_hooks.overview_will_render_content.append(_overview_will_render)
    gui_hooks.collection_will_temporarily_close.append(_stop)
    gui_hooks.collection_did_temporarily_close.append(_reopened)
    # Anki's own handler refreshes the screen (and asks for the next card)
    # when an operation has run. This one has to hear of the change first.
    try:
        gui_hooks.operation_did_execute._hooks.insert(0, _operation_did_execute)
    except AttributeError:
        gui_hooks.operation_did_execute.append(_operation_did_execute)
    # the add-on's own configuration edited in Anki's add-on window
    mw.addonManager.setConfigUpdatedAction(__name__, lambda _config: _restart())

    _action = QAction("RWKV review order…", mw)
    _action.triggered.connect(_show_window)
    mw.form.menuTools.addAction(_action)

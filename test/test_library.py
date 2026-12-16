"""The add-on on the anki library alone (no window), on a made-up collection.

    python test_library.py [--write-expected] [--write-expected-models]

Needs `pip install anki` and the engines folder (see common.py). Exits
non-zero on the first failed check.
"""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import sys
import tempfile
import threading
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import common  # noqa: E402
import synthetic  # noqa: E402

WORK = tempfile.mkdtemp(prefix="rwkv-addon-test-")
TIDY = common.keep_logs_on_exit(WORK)  # however the run ends: the logs stay, the rest goes
sys.path.insert(0, os.path.dirname(common.assemble(WORK)))

from anki.collection import Collection  # noqa: E402
from anki.scheduler.v3 import CardAnswer, QueuedCards  # noqa: E402

from rwkv_review import calibration, curve, engine, fsrs, fuzz, history, limits, models, patch, pending, settings, timebox  # noqa: E402
from rwkv_review.engine import EngineError  # noqa: E402
from rwkv_review.session import DEFAULTS, Declined, Session  # noqa: E402
from rwkv_review.session import _f32 as session_f32  # noqa: E402

REAL_DAY0 = history.day0

if engine.engine_mode() != engine.NATIVE:
    sys.exit("test_library.py runs the engine as a program, without Qt (unset RWKV_USE_WASM). The WebAssembly engine's tests are test_wasm.py, and test_app.py with RWKV_USE_WASM=1.")

EXPECTED = os.path.join(HERE, "expected_predictions.json")
EXPECTED_MODELS = os.path.join(HERE, "expected_predictions_models.json")  # the same for every model the add-on carries
checks = 0
# Every card is predicted again before each pick, so that the order can be
# checked exactly against fresh predictions; what the presets' own settings
# make of it (the fork's "Advanced" three) is tried on its own.
EXACT = {"always_refresh_before_next_card": True, "full_refresh_max_age_secs": 1 << 30}


def check(condition: bool, what: str) -> None:
    global checks
    checks += 1
    if not condition:
        print(f"FAILED: {what}")
        sys.exit(1)


def turn_on(col, conf_id):
    """RWKV-Instant for a preset the fork never saw, as its user turns it on in the deck options."""
    settings.write_preset(col, conf_id, enabled=True, min_other_answers=5, min_seconds=30, minimum_per_day=0)


def answer(col, top, rating, taken=4000):
    card = col.get_card(top.card.id)
    card.start_timer()
    built = col.sched.build_answer(card=card, states=top.states, rating=rating)
    built.milliseconds_taken = taken
    col.sched.answer_card(built)


def main() -> None:
    path = os.path.join(WORK, "collection.anki2")
    state_dir = os.path.join(WORK, "état é")  # profile folders have such names
    info = synthetic.build(path)
    untouched = os.path.join(WORK, "untouched.anki2")  # for the FSRS checks: no answers given by the tests
    shutil.copy(path, untouched)
    for_reviewer = os.path.join(WORK, "reviewer.anki2")  # for the reviewer's additions
    shutil.copy(path, for_reviewer)
    history.day0 = lambda col: synthetic.DAY0  # the same day boundaries on every machine
    col = Collection(path)
    decks, presets = info["decks"], info["presets"]
    alpha, one, two, beta, gamma = (decks[name] for name in ("Alpha", "Alpha::one", "Alpha::two", "Beta", "Gamma"))
    print(f"collection: {info['cards']} cards, {info['answers']} answers")

    def top_card():
        out = col.sched.get_queued_cards()
        line = sys._getframe(1).f_lineno
        check(len(out.cards) == 1, f"a card to show (line {line}; count {out.review_count}, active {session.active}, status {session.status})")
        return out, out.cards[0]

    def preset(conf_id, **values):
        current = settings.preset_settings(col.decks.get_config(conf_id), False)
        merged = {"enabled": current.enabled, "min_other_answers": current.min_other_answers, "min_seconds": current.min_seconds, "minimum_per_day": current.minimum_per_day}
        merged.update(values)
        settings.write_preset(col, conf_id, **merged)
        session.settings_changed()

    def last_answered(deck_ids, count):
        ids = ",".join(str(d) for d in deck_ids)
        return set(col.db.list(f"select r.cid from revlog r join cards c on c.id = r.cid where r.ease between 1 and 4 and c.did in ({ids}) order by r.id desc limit ?", count))

    def done_today(did):
        deck = col.decks.get(did)
        return deck["revToday"][1] if deck["revToday"][0] == col.sched.today else 0

    # --- the history rules -------------------------------------------------
    reviews = history.reviews(col)
    by_card: dict[int, list] = {}
    for r in reviews:
        by_card.setdefault(r.card, []).append((r.id, history.KINDS[r.kind]))
    for name, want in info["expected"].items():
        check(by_card.get(info["special"][name], []) == want, f"history of the '{name}' card")
    check([r.id for r in reviews] == sorted(r.id for r in reviews), "history in time order")

    # --- settings as the fork stores them -------------------------------------
    # (T4) a preset with no stored choice is FSRS, as the fork reads it; the
    # add-on's `presets_without_a_choice_use_rwkv` gives the other reading
    check(DEFAULTS["presets_without_a_choice_use_rwkv"] is False, "presets_without_a_choice_use_rwkv is off unless set")
    read = lambda did, default=False: settings.preset_settings(col.decks.config_dict_for_deck_id(did), default)  # noqa: E731
    check(read(alpha) == settings.PresetSettings(True, 5, 0, 0, 7, False), "a preset saved by the fork is read as saved")
    check(not read(beta).enabled and (read(beta).min_other_answers, read(beta).min_seconds, read(beta).minimum_per_day) == (5, 30, 0), "a preset the fork never saw: FSRS, as the fork reads it, and the fork's defaults for repeat spacing (5 reviews, 30 s)")
    check(read(beta, True).enabled and read(alpha, True).enabled, "with presets_without_a_choice_use_rwkv on it is RWKV-Instant")
    check(not read(gamma).enabled and not read(gamma, True).enabled, "a preset with RWKV-Instant off, by either reading")
    check(settings.in_use(col.decks.all_config(), False), "RWKV-Instant is in use: a preset has it on")
    # what the tests below review with: RWKV-Instant turned on for that preset in the deck options
    turn_on(col, presets["steps"])
    check(col.decks.get_config(presets["steps"])["jschoreels.rwkv"] == {"rwkv_review_instant_order_enabled": True, "rwkv_review_min_intervening_reviews": 5, "rwkv_review_min_elapsed_secs": 30} and read(beta).enabled, "turned on for a preset, it is stored as the fork stores it, the repeats' minimums written out")

    # --- settings written as the fork writes them -------------------------------
    # (what the deck options page stores for a preset: deckoptions.js does the same)
    fork_saved = {"rwkv_review_enabled": True, "rwkv_review_batch_size": 256}
    fields = settings.rwkv_fields(fork_saved, enabled=True, min_other_answers=5, min_seconds=30, minimum_per_day=0)
    repeats = {"rwkv_review_min_intervening_reviews": 5, "rwkv_review_min_elapsed_secs": 30}
    check(fields == {**fork_saved, "rwkv_review_instant_order_enabled": True, **repeats}, f"the fork's defaults are not stored but for the repeats' minimums (the add-on's default is none), and what else the fork keeps stays ({fields})")
    fields = settings.rwkv_fields(fields, enabled=False, min_other_answers=0, min_seconds=45, minimum_per_day=12)
    check(
        fields == {**fork_saved, "rwkv_review_min_intervening_reviews": 0, "rwkv_review_min_elapsed_secs": 45, "rwkv_review_minimum_reviews_per_day": 12},
        f"other values are, a wait of 0 too; RWKV-Instant off beside RWKV-Curve is left out, as the fork leaves it out ({fields})",
    )
    check(not settings.instant_enabled(fields, True) and not settings.instant_enabled({**fields, "rwkv_review_instant_order_enabled": False}, True) and settings.instant_enabled({**fields, "rwkv_review_instant_order_enabled": True}, False), "a stored choice for RWKV-Instant decides, also beside RWKV-Curve")
    check(not settings.instant_enabled(fork_saved, False) and not settings.instant_enabled(fork_saved, True) and not settings.instant_enabled({"rwkv_review_batch_size": 256}, False), "without one, a preset the fork saved with RWKV-Curve is RWKV-Curve, as the fork reads it, by either reading")
    check(settings.curve_enabled({"jschoreels.rwkv": fork_saved}) and not settings.curve_enabled({"jschoreels.rwkv": {"rwkv_review_enabled": False}}) and not settings.curve_enabled({}), "RWKV-Curve as the fork stores it: true, else not there")
    check(settings.enforce_grade_order({}) and not settings.enforce_grade_order({"jschoreels.rwkv": {"rwkv_review_enforce_grade_order": False}}), '"Enforce Again ≤ Hard ≤ Good ≤ Easy intervals" is on unless stored as off, the fork\'s default')
    check(settings.rwkv_fields({}, enabled=False, curve=True, enforce_grade_order=False, min_other_answers=5, min_seconds=30, minimum_per_day=0) == {"rwkv_review_enabled": True, "rwkv_review_enforce_grade_order": False, **repeats}, "RWKV-Curve is stored as the fork stores it, and its switch only when off")
    check(settings.rwkv_fields(fork_saved | {"rwkv_review_enforce_grade_order": False}, enabled=False, curve=False, enforce_grade_order=True, min_other_answers=5, min_seconds=30, minimum_per_day=0) == {"rwkv_review_batch_size": 256, **repeats}, "and taken out when off, and on")
    check(settings.in_use([{"jschoreels.rwkv": fork_saved}], False), "a preset with RWKV-Curve alone: the model runs, as in the fork")
    check(settings.rwkv_fields(fields, enabled=False, min_other_answers=5, min_seconds=30, minimum_per_day=0) == {**fork_saved, **repeats}, "a value set back to the fork's default is taken out again, the repeats' minimums written out")
    # RWKV-Instant off is the fork's default: not stored, unless the add-on would read the preset as on without it
    plain = dict(min_other_answers=5, min_seconds=30, minimum_per_day=0)
    check(settings.rwkv_fields({"rwkv_review_instant_order_enabled": True}, enabled=False, **plain) == repeats, "RWKV-Instant turned off is left out, as the fork leaves its default out")
    check(settings.rwkv_fields(None, enabled=False, min_other_answers=5, min_seconds=30, minimum_per_day=3) == {"rwkv_review_minimum_reviews_per_day": 3, **repeats}, "and is not written beside another value")
    check(settings.rwkv_fields(None, enabled=False, enabled_by_default=True, **plain) == {"rwkv_review_instant_order_enabled": False, **repeats}, "with presets_without_a_choice_use_rwkv on it is written out, so that it is read as off")
    check(settings.rwkv_fields({"rwkv_review_enabled": True}, enabled=False, **plain) == {"rwkv_review_enabled": True, **repeats}, "and not beside a stored RWKV-Curve, which is read as RWKV-Curve")
    check(settings.rwkv_fields({"rwkv_review_enabled": True}, enabled=False, enabled_by_default=True, **plain) == {"rwkv_review_enabled": True, **repeats}, "not even with presets_without_a_choice_use_rwkv: such a preset has a choice")
    check(settings.rwkv_fields(None, enabled=True, **plain) == {"rwkv_review_instant_order_enabled": True, **repeats}, "on is written, as the fork writes it")
    check(settings.rwkv_fields(None, enabled=True, min_other_answers=0, min_seconds=0, minimum_per_day=0) == {"rwkv_review_instant_order_enabled": True, "rwkv_review_min_intervening_reviews": 0, "rwkv_review_min_elapsed_secs": 0}, "the add-on's defaults (no minimums) are written out: the fork would read 5 and 30")
    check(settings.fsrs_fields({"fsrs_version": 2}, ignore_limit_same_day=True) == {"fsrs_version": 2, "same_day_reviews_ignore_review_limit": True}, '"Same-day reviews ignore review limit" on, beside the fork\'s FSRS values')
    check(settings.fsrs_fields({"same_day_reviews_ignore_review_limit": True}, ignore_limit_same_day=False) == {}, "and off: nothing is left")
    scratch = col.decks.add_config("scratch")["id"]
    settings.write_preset(col, scratch, enabled=True, min_other_answers=2, min_seconds=30, minimum_per_day=0)
    settings.write_same_day_limit(col, scratch, True)
    conf = col.decks.get_config(scratch)
    check(conf["jschoreels.rwkv"] == {"rwkv_review_instant_order_enabled": True, "rwkv_review_min_intervening_reviews": 2, "rwkv_review_min_elapsed_secs": 30} and conf["jschoreels.fsrs"] == {"same_day_reviews_ignore_review_limit": True}, "a preset is saved in that form")
    check(settings.preset_settings(conf, False) == settings.PresetSettings(True, 2, 30, 0, 0, True), "and read back")
    settings.write_same_day_limit(col, scratch, False)
    check("jschoreels.fsrs" not in col.decks.get_config(scratch), "the fork's FSRS key is removed when empty")

    # what the deck options screen holds that is not in a preset
    subdeck_key = lambda did: bool(col.decks.get(did).get(settings.DECK_SUBDECK_MINIMUMS_KEY))  # noqa: E731
    switches = lambda: (col.get_config("fsrsShortTermWithStepsEnabled", None), col.get_config("fsrsLearningQueuesDisabled", None))  # noqa: E731
    # the add-on's defaults, on a collection that never met the fork: both switches of
    # Lapses on; "Skip learning/relearning queues" is written out on a save, as the fork
    # reads it as off where it is not set ("Allow same day review" it reads as on)
    col.remove_config("fsrsLearningQueuesDisabled")
    now = settings.collection_settings(col)
    check(now.same_day and now.skip_learning_queues and switches() == (None, None), "a collection that never met the fork: both switches of Lapses on")
    check(settings.deck_options_differ(col, alpha, same_day=True, skip_learning_queues=True, respect_subdeck_minimums=False), "a save of the deck options writes the skip out")
    check(settings.write_collection(col, same_day=True, skip_learning_queues=True) and switches() == (None, True), "as on; \"Allow same day review\" gets no key")
    col.set_config("fsrsLearningQueuesDisabled", False)  # (as the tests' collection has it)
    asked = dict(same_day=True, skip_learning_queues=False, respect_subdeck_minimums=False)
    check(not settings.deck_options_differ(col, alpha, **asked, apply_to_subdecks=True) and switches() == (None, False), "values as they are: nothing to write")
    asked = dict(same_day=False, skip_learning_queues=True, respect_subdeck_minimums=True)
    check(settings.deck_options_differ(col, alpha, **asked), "changed values are")
    before = col.undo_status().last_step
    col.set_config("deckOptionsStandIn", 1, undoable=True)  # as the page's own save: an undo step
    label = col.undo_status().undo
    changes = settings.write_deck_options(col, alpha, **asked, apply_to_subdecks=True, step_before=before)
    check(switches() == (False, True) and all(subdeck_key(did) for did in (alpha, one, two)) and not subdeck_key(beta), '"Apply this setting to all subdecks on save" reaches the deck and its subdecks, no other deck')
    check(changes.study_queues and not settings.deck_options_differ(col, alpha, **asked, apply_to_subdecks=True), "and nothing is left to write")
    check(col.undo_status().undo == label, "the changes join the undo step of the page's save")
    col.undo()
    check(switches() == (None, False) and not any(subdeck_key(did) for did in (alpha, one, two)) and col.get_config("deckOptionsStandIn", None) is None, "one undo takes back all of it")
    before = col.undo_status().last_step
    settings.write_deck_options(col, alpha, same_day=True, skip_learning_queues=False, respect_subdeck_minimums=True, step_before=before)
    check(subdeck_key(alpha) and not subdeck_key(one) and switches() == (None, False), "without it only the deck itself; switches as they are are not written again")
    check(col.undo_status().undo == "RWKV options", "where the page's save made no undo step, the changes make one of their own")
    col.undo()
    check(not subdeck_key(alpha), "which undo takes back")

    # --- the first start: presets with steps or another order, and the button that changes them ---
    from rwkv_review import first_run

    listed = settings.steps_or_order_to_change(col, False)
    check([(p["name"], p["change"]) for p in listed] == [("with steps", ["steps", "relearning steps"])], f"the first start lists the presets of decks that use RWKV with steps or another order ({listed})")
    named = {p["name"] for p in settings.steps_or_order_to_change(col, True)}
    check("Default" in named and "no steps" not in named and "off" not in named, f"with presets_without_a_choice_use_rwkv, the presets the fork never saw too; not those with RWKV off ({named})")
    text_ = first_run.text(listed)
    check("with steps: learning steps, relearning steps" in text_ and "Ascending retrievability" in text_ and first_run.APPLY in text_ and "restored" in text_, "its text names them, what is to change, and that previous settings can be restored")
    check(first_run.due({}) and first_run.due(None) and not first_run.due({first_run.PROFILE_KEY: True}), "shown once a profile: kept in the profile")
    trial = col.decks.add_config("first start", clone_from=col.decks.get_config(presets["steps"]))
    trial["reviewOrder"] = settings.ORDER_DUE
    col.decks.update_config(trial)
    orig_new_delays = list(trial["new"]["delays"])
    orig_lapse_delays = list(trial["lapse"]["delays"])
    orig_order = trial["reviewOrder"]
    trial_deck = col.decks.id("First start")
    col.decks.set_config_id_for_deck_dict(col.decks.get(trial_deck), trial["id"])
    found = [p for p in settings.steps_or_order_to_change(col, False) if p["id"] == trial["id"]]
    check(found and found[0]["change"] == ["steps", "relearning steps", "order"], f"another order is listed too ({found})")
    untouched_ = col.decks.get_config(presets["steps"])
    profile_: dict[str, Any] = {}
    saved_calls = [0]
    check(first_run.apply_and_backup(profile_, col, [trial["id"]], lambda: saved_calls.__setitem__(0, saved_calls[0] + 1)) == 1, "the button changes the presets listed and saves a backup")
    trial = col.decks.get_config(trial["id"])
    check(trial["new"]["delays"] == [] and trial["lapse"]["delays"] == [] and trial["reviewOrder"] == settings.ORDER_RECALL_UP and settings.preset_settings(trial, False).enabled, "no learning steps, no relearning steps, ascending retrievability, RWKV-Instant as it was")
    check(col.decks.get_config(presets["steps"]) == untouched_ and not [p for p in settings.steps_or_order_to_change(col, False) if p["id"] == trial["id"]], "no other preset, and it is not listed again")
    check(first_run.has_backup(profile_, col) and "first start" in first_run.backup_summary(profile_, col) and saved_calls[0] == 1, "previous settings are saved in the profile")
    check(first_run.restore_backup(profile_, col, lambda: saved_calls.__setitem__(0, saved_calls[0] + 1)) == 1, "restore puts the saved preset settings back")
    trial = col.decks.get_config(trial["id"])
    check(trial["new"]["delays"] == orig_new_delays and trial["lapse"]["delays"] == orig_lapse_delays and trial["reviewOrder"] == orig_order and settings.preset_settings(trial, False).enabled, "learning steps, relearning steps, and review order are restored exactly")
    check(not first_run.has_backup(profile_, col) and first_run.BACKUP_KEY not in profile_ and saved_calls[0] == 2, "restoring clears the saved backup from the profile")
    stale_profile = {first_run.BACKUP_KEY: {"999999999": {"name": "Deleted", "new_delays": [1.0], "lapse_delays": [10.0], "review_order": 0}}}
    check(not first_run.has_backup(stale_profile, col) and first_run.restore_backup(stale_profile, col) == 0 and first_run.BACKUP_KEY not in stale_profile, "a backup for a deleted preset is skipped cleanly")
    # when FSRS is disabled, first_run must not suggest or set reviewOrder = 7 (Ascending retrievability)
    col.set_config("fsrs", False)
    try:
        found_no_fsrs = [p for p in settings.steps_or_order_to_change(col, False) if p["id"] == trial["id"]]
        check(found_no_fsrs and found_no_fsrs[0]["change"] == ["steps", "relearning steps"], f"without FSRS, review order is not listed ({found_no_fsrs})")
        no_fsrs_text = first_run.text(found_no_fsrs, fsrs=False)
        check("Ascending retrievability" not in no_fsrs_text and "removes the steps for these presets" in no_fsrs_text, "without FSRS, the prompt omits Ascending retrievability")
        settings.remove_steps_and_order_by_recall(col, [trial["id"]])
        trial_no_fsrs = col.decks.get_config(trial["id"])
        check(trial_no_fsrs["new"]["delays"] == [] and trial_no_fsrs["lapse"]["delays"] == [] and trial_no_fsrs["reviewOrder"] == orig_order, "without FSRS, steps are cleared while reviewOrder is left untouched")
    finally:
        col.set_config("fsrs", True)
    col.decks.remove([trial_deck])
    col.decks.remove_config(trial["id"])

    # --- Preferences → Review: the card's recall on the question, on the answer ---
    check(settings.show_recall(col) == (False, False), "the card's recall is not shown unless asked for")
    before = col.undo_status().last_step
    settings.write_show_recall(col, True, False, before)
    check(settings.show_recall(col) == (True, False) and col.get_config(settings.SHOW_RECALL_QUESTION) is True and col.get_config(settings.SHOW_RECALL_ANSWER, None) is None, "on the question alone: one key written")
    check(settings.write_show_recall(col, True, False, before) is None, "the same again writes nothing")
    col.undo()
    check(settings.show_recall(col) == (False, False), "undo takes it back")

    # --- start: replay, save --------------------------------------------------
    col.sched.suspend_cards([info["special"]["imported"]])
    col.sched.unsuspend_cards([info["special"]["imported"]])
    undo_label = col.undo_status().undo
    session = Session(col, state_dir, EXACT)
    session.start()
    check(bool(undo_label) and col.undo_status().undo == undo_label, "starting leaves Anki's undo history alone")
    check(session.ready and session.count == len(reviews), "every review replayed")
    check(session.model == "sm113" and not session.engine.errors, f"the fork's default model, no engine errors: {session.engine.errors[:2]}")
    check(os.path.exists(session.state_path), "state saved")
    check(info["special"]["suspended"] not in session.cards, "a suspended card is not a candidate")
    check(len(session.cards) == col.db.scalar("select count() from cards where queue = 2"), "candidates are the review queue, whatever the card's type (as the fork's)")
    check(all(not card.on for card in session.cards.values() if card.deck == gamma), "cards of a deck with RWKV-Instant off are not ranked")
    print(f"start: {session.timings['replay']:.1f} s for {session.count} reviews, {len(session.cards)} cards in the review queue")

    # --- the same predictions on every machine -------------------------------------
    sample = sorted(session.targets)[::40]
    got = session.engine.query(sample, synthetic.QUERY_AT)
    if "--write-expected" in sys.argv:
        json.dump({str(cid - synthetic.SHIFT_MS): round(p, 6) for cid, p in got.items()}, open(EXPECTED, "w"), indent=0)
        print("wrote", EXPECTED)
    want = {int(k) + synthetic.SHIFT_MS: v for k, v in json.load(open(EXPECTED)).items()}
    check(set(want) == set(got), "the same cards as in expected_predictions.json")
    worst = max(abs(got[cid] - want[cid]) for cid in want)
    # compact_lowrank uses 6-bit low-rank factor solves whose rounding can drift up to ~0.007 across SIMD/FMA targets
    check(worst < 0.01, f"predictions equal the reference (worst difference {worst:.5f})")
    print(f"predictions: {len(want)} cards, worst difference from the reference {worst:.5f}")

    # --- reviewing through Anki's scheduler ---------------------------------------
    col.decks.select(alpha)
    # (new cards after the reviews for now; their place among reviews is tried further down)
    conf = col.decks.get_config(presets["plain"])
    conf["newMix"] = settings.AFTER_REVIEWS
    col.decks.update_config(conf)
    session.settings_changed()
    stock_top = col.sched.get_queued_cards().cards[0].card.id
    patch.install(lambda: session)
    alpha_ids = list(col.decks.deck_and_child_ids(alpha))
    before = {row[0]: tuple(row[1:]) for row in col.db.all("select id, type, queue, due, ivl, reps, lapses, mod from cards")}
    log_before = col.db.scalar("select count() from revlog")
    rng = random.Random(1)
    shown, substituted = [], 0
    for index in range(60):
        out, top = top_card()
        cid = top.card.id
        if index == 30:
            session.config.update(DEFAULTS)  # from here on, refreshing as shipped
        check(top.queue == QueuedCards.REVIEW, f"a review card (answer {index}: queue {top.queue}, card type {top.card.ctype}, queue {top.card.queue}, counts {out.new_count} {out.learning_count} {out.review_count})")
        check(session.cards[cid].deck in alpha_ids, "the card shown is of the selected deck")
        check(cid not in shown[-5:], "a card waits for five other answers")
        p = session.scores[cid]
        if index < 30:
            due = session.due(alpha_ids)
            check(p <= session.cards[cid].target, "the card shown is at or below its target")
            waiting = last_answered(alpha_ids, 5)
            allowed = [c for _, c in due if c not in waiting]
            check(allowed and allowed[0] == cid, f"the card shown has the lowest predicted recall (answer {index})")
            check(out.review_count == len(allowed), "the review count is the cards due and free to show")
        substituted += cid != stock_top
        answer(col, top, CardAnswer.GOOD if rng.random() < p else CardAnswer.AGAIN, rng.randint(2500, 9000))
        shown.append(cid)
        check(col.undo_status().undo == col.tr.actions_answer_card(), "one undo step per answer")
    check(col.db.scalar("select count() from revlog") == log_before + 60, "Anki wrote one review-log row per answer")
    check(substituted > 50, "the model's order is not Anki's")
    changed = {row[0] for row in col.db.all("select id, type, queue, due, ivl, reps, lapses, mod from cards") if before[row[0]] != tuple(row[1:])}
    check(changed <= set(shown), "no card changed that was not shown")
    check(patch.state.refused == 0 and session.failures == 0, f"no refused answers, no failures ({session.status})")
    print(f"reviewing: 60 answers, {len(set(shown))} different cards, {patch.state.flips} deck selections")
    if session._pass_thread is not None:
        session._pass_thread.join()
    session.config.update(EXACT)

    # --- the wait in seconds ----------------------------------------------------------
    preset(presets["plain"], min_other_answers=0, min_seconds=3600)
    again = []
    for _ in range(8):
        out, top = top_card()
        again.append(top.card.id)
        answer(col, top, CardAnswer.AGAIN)  # failed: it would be the lowest card at once
    check(len(set(again)) == 8, "a card just answered waits for the set time")
    preset(presets["plain"], min_other_answers=0, min_seconds=0)

    # --- lapses: only the first Again of a day counts ------------------------------------
    def handed_over(cid):
        """The card as the add-on hands it to the reviewer."""
        queued = QueuedCards()
        entry = queued.cards.add()
        entry.card.CopyFrom(col._backend.get_card(cid))
        entry.queue = QueuedCards.REVIEW
        entry.states.CopyFrom(col._backend.get_scheduling_states(cid))
        patch._adjust_states(col, session, entry)
        return entry

    top_card()
    # (the lowest card may be one failed a moment ago, in the part above)
    repeat = next(c for _, c in session.due() if not session.answered_today(c))
    lapses = col.db.scalar("select lapses from cards where id = ?", repeat)
    patch._drop_backend_queue(col)
    answer(col, handed_over(repeat), CardAnswer.AGAIN)
    top_card()  # the session takes the answer in
    check(col.db.scalar("select lapses from cards where id = ?", repeat) == lapses + 1, "the first Again of the day adds a lapse")
    patch._drop_backend_queue(col)
    answer(col, handed_over(repeat), CardAnswer.AGAIN)
    check(col.db.scalar("select lapses from cards where id = ?", repeat) == lapses + 1, "a second Again the same day adds none")
    check(col.db.scalar("select type from cards where id = ?", repeat) == 2, "and the card is still a review card")
    top_card()

    # --- same-day reviews switched off -----------------------------------------------------
    settings.write_collection(col, same_day=False, skip_learning_queues=False)
    session.settings_changed()
    out, top = top_card()
    today = set(col.db.list("select cid from revlog where id >= ?", (col.sched.day_cutoff - 86_400) * 1000))
    check(top.card.id not in today, "with same-day reviews off, a card answered today is not shown again")
    check(out.review_count == len([c for _, c in session.due(alpha_ids) if c not in today]), "nor counted")
    settings.write_collection(col, same_day=True, skip_learning_queues=False)
    session.settings_changed()
    preset(presets["plain"], min_other_answers=5, min_seconds=0)

    # --- the preset's review order ---------------------------------------------------------
    for order, key, what in (
        (settings.ORDER_RECALL_DOWN, lambda c, p: -p, "descending recall"),
        (settings.ORDER_OVERDUENESS, lambda c, p: p / session.cards[c].target, "relative overdueness"),
        (settings.ORDER_INTERVAL_UP, lambda c, p: session.cards[c].interval, "ascending intervals"),
        (settings.ORDER_ADDED, lambda c, p: (session.cards[c].note, session.cards[c].ord), "order added (by note and card type, as Anki's queue sorts)"),
    ):
        conf = col.decks.get_config(presets["plain"])
        conf["reviewOrder"] = order
        col.decks.update_config(conf)
        session.settings_changed()
        out, top = top_card()
        waiting = last_answered(alpha_ids, 5)
        free = [(key(c, p), c) for p, c in session.due(alpha_ids) if c not in waiting]
        check(min(free)[0] == key(top.card.id, session.scores[top.card.id]), f"review order: {what}")
    conf = col.decks.get_config(presets["plain"])
    conf["reviewOrder"] = settings.ORDER_RECALL_UP
    col.decks.update_config(conf)
    session.settings_changed()

    # --- counts in the deck list -------------------------------------------------------------
    out, top = top_card()
    tree = col.sched.deck_due_tree()
    counts = session.due_by_deck()
    node = col.decks.find_deck_in_tree(tree, alpha)
    check(node.review_count == out.review_count == col.sched.counts()[2], "deck list, overview and reviewer show one count for the selected deck")
    two_waiting = last_answered([two], 5)
    check(col.decks.find_deck_in_tree(tree, two).review_count == len([c for _, c in session.due([two]) if c not in two_waiting]), "a subdeck shows the model's count (with its own repeat spacing, as in the fork)")
    by_date = col.db.scalar("select count() from cards where did = ? and queue = 2 and due <= ?", gamma, col.sched.today)
    check(col.decks.find_deck_in_tree(tree, gamma).review_count == by_date > 0, "a deck with RWKV-Instant off shows Anki's count")

    # --- undo -------------------------------------------------------------------------
    answer(col, top, CardAnswer.GOOD)
    top_card()
    count, rows = session.count, col.db.scalar("select count() from revlog")
    col.undo()
    top_card()
    check(col.db.scalar("select count() from revlog") == rows - 1, "undo removed the review-log row")
    check(session.count == count - 1 and session.timings.get("rollbacks") == 1, "the model lost the undone answer")
    check(session.engine.stats()["reviews"] == session.count, "engine and session agree after undo")
    # In a large collection few cards are predicted again before a pick, and the card
    # just answered is no longer among the lowest. Undo shows it again all the same.
    session.config.update(quick_refresh_near_target=4, quick_refresh_lowest=4)
    out, top = top_card()
    undone = top.card.id
    answer(col, top, CardAnswer.GOOD)
    out, following = top_card()
    check(following.card.id != undone, "another card follows an answer")
    col.undo()
    out, top = top_card()
    check(top.card.id == undone, "after an undo the card whose answer was taken back is shown again")
    out, top = top_card()
    check(top.card.id == undone, "and stays until it is answered")
    answer(col, top, CardAnswer.GOOD)
    out, top = top_card()
    check(top.card.id != undone, "once")
    session.config.update(EXACT)

    # --- daily limits: the selected deck's and a subdeck's own -----------------------------------
    sub = col.decks.get(one)
    sub["reviewLimitToday"] = {"limit": done_today(one) + 2, "today": col.sched.today}
    col.decks.save(sub)
    session.settings_changed()
    out, top = top_card()
    one_waiting = last_answered([one], 5)
    in_one = len([c for _, c in session.due([one]) if c not in one_waiting])
    check(in_one > 2, "the subdeck has more due than its limit")
    tree = col.sched.deck_due_tree()
    node = col.decks.find_deck_in_tree(tree, one)
    check(node.review_count == 2 and patch.state.uncapped_by_deck.get(one, 0) == in_one > 2, f"a subdeck's count is capped by its own limit, with the uncapped total kept ({node.review_count}, {patch.state.uncapped_by_deck.get(one)}, {in_one})")
    picked_from_one = 0
    for _ in range(12):
        out, top = top_card()
        from_one = session.cards[top.card.id].deck == one
        check(not from_one or session.decks()[one].left > 0, "a subdeck's card is shown only while the subdeck has reviews left")
        picked_from_one += from_one
        answer(col, top, CardAnswer.GOOD)
    col.sched.get_queued_cards()
    # (how many of the twelve lowest are the subdeck's varies from run to run)
    check(picked_from_one <= 2 and session.decks()[one].left == 2 - picked_from_one, f"and no more of them than its limit ({picked_from_one})")
    sub = col.decks.get(one)
    sub["reviewLimitToday"] = None
    col.decks.save(sub)
    conf = col.decks.get_config(presets["plain"])
    conf["rev"]["perDay"] = done_today(alpha) + 2
    col.decks.update_config(conf)
    session.settings_changed()
    for left in (2, 1):
        out, top = top_card()
        check(session.due_count == left and out.review_count == left and session.due_uncapped_raw > left, f"{left} reviews left under the selected deck's limit; the count shown is capped as in the fork ({out.review_count}, uncapped {session.due_uncapped_raw})")
        answer(col, top, CardAnswer.GOOD)
    out = col.sched.get_queued_cards()
    check(not [c for c in out.cards if c.queue == QueuedCards.REVIEW] and session.due_count == 0, "no more reviews when the limit is reached")
    conf["rev"]["perDay"] = 9999
    col.decks.update_config(conf)

    # --- the daily minimum -----------------------------------------------------------------------
    delta = col.decks.id("Delta")
    deck = col.decks.get(delta)
    deck["conf"] = presets["plain"]
    col.decks.save(deck)
    col.sched.get_queued_cards()  # fresh predictions
    # two cards the model puts low and six it puts high, and a target between them
    ranked = sorted((session.scores[c], c) for c, card in session.cards.items() if card.deck in alpha_ids and c in session.scores)
    low, high = ranked[:2], ranked[-6:]
    between = min(0.99, max(0.70, (low[1][0] + high[0][0]) / 2))
    check(low[1][0] < between - 0.01 and high[0][0] > between + 0.01, f"predictions spread enough for a target between them ({low[1][0]:.3f}, {high[0][0]:.3f})")
    conf = col.decks.get_config(presets["plain"])
    conf["desiredRetention"] = between
    col.decks.update_config(conf)
    moved = [c for _, c in low + high]
    col.set_deck(moved, delta)
    preset(presets["plain"], min_other_answers=0, min_seconds=0)
    col.decks.select(delta)
    out = col.sched.get_queued_cards()
    due_now = len(session.due([delta]))
    check(out.review_count == due_now <= 6, f"a small deck with {due_now} of 8 cards due")
    minimum = done_today(delta) + due_now + 2
    preset(presets["plain"], min_other_answers=0, min_seconds=0, minimum_per_day=minimum)
    out, top = top_card()
    check(out.review_count == due_now + 2, "the daily minimum adds the reviews that are missing")
    above = 0
    for _ in range(30):
        out = col.sched.get_queued_cards()
        if not out.cards or out.cards[0].queue != QueuedCards.REVIEW:
            break
        top = out.cards[0]
        p, target = session.scores[top.card.id], session.cards[top.card.id].target
        if p > target:
            above += 1
            lowest = min((session.scores[c], c) for c in moved if c in session.cards)
            check(not session.due([delta]) and lowest[1] == top.card.id, "a card above its target is taken only when none is due, lowest first")
        answer(col, top, CardAnswer.GOOD)
    check(done_today(delta) >= minimum, f"the minimum was filled ({done_today(delta)} of {minimum}; {above} cards above their target)")
    check(not session.due([delta]) or done_today(delta) > minimum, "and nothing beyond it but cards that are due")

    # --- a subdeck's minimum; same-day repeats outside the review limit -----------------------
    preset(presets["plain"], min_other_answers=0, min_seconds=0, minimum_per_day=0)
    sub = col.decks.id("Delta::sub")
    sub_conf = col.decks.add_config("sub", clone_from=col.decks.get_config(presets["plain"]))["id"]
    deck = col.decks.get(sub)
    deck["conf"] = sub_conf
    col.decks.save(deck)
    in_sub = moved[:3]
    col.set_deck(in_sub, sub)
    preset(sub_conf, enabled=True, min_other_answers=0, min_seconds=0, minimum_per_day=9999)
    col.decks.select(sub)
    for _ in range(6):
        out, top = top_card()
        check(top.card.id in in_sub, "a subdeck studied alone fills its own minimum from its own cards")
        answer(col, top, CardAnswer.GOOD)
    preset(sub_conf, enabled=True, min_other_answers=0, min_seconds=0, minimum_per_day=done_today(sub) + 2)
    col.decks.select(delta)
    out = col.sched.get_queued_cards()
    due_all = len(session.due([delta, sub]))
    check(out.review_count == due_all, f"a subdeck's minimum does not count unless the deck above asks for it ({out.review_count} shown, {due_all} due)")
    settings.write_subdeck_minimums(col, delta, True)
    session.settings_changed()
    out = col.sched.get_queued_cards()
    due_all, due_sub = len(session.due([delta, sub])), len(session.due([sub]))
    extra = max(0, min(2, 3) - due_sub)
    check(out.review_count == due_all + extra, f"with \"Also honor subdeck minimums\" it does ({out.review_count} shown, {due_all} due, {extra} more)")
    if due_all == 0 and extra:
        lowest = min((session.scores[c], c) for c in in_sub)
        check(bool(out.cards) and out.cards[0].card.id == lowest[1], "and the subdeck's lowest card is shown")
    settings.write_subdeck_minimums(col, delta, False)

    raw = done_today(sub)
    conf = col.decks.get_config(sub_conf)
    conf["desiredRetention"] = 0.99
    conf["rev"]["perDay"] = raw
    col.decks.update_config(conf)
    preset(sub_conf, enabled=True, min_other_answers=0, min_seconds=0, minimum_per_day=0)
    col.decks.select(sub)
    out = col.sched.get_queued_cards()
    check(not out.cards and session.due_count == 0, "at the review limit nothing more is shown, same-day repeats included")
    settings.write_same_day_limit(col, sub_conf, True)
    session.settings_changed()
    out = col.sched.get_queued_cards()
    due_sub = len(session.due([sub]))
    check(session.decks()[sub].left == 0 and session.due_count == due_sub and bool(out.cards) == bool(due_sub), f"with the option, cards answered today that are due are shown past the limit ({due_sub})")
    check(all(session.cards[c].free_same_day for c in in_sub), "the option is read from the card's preset")
    # (S10) the fork does not count such a repeat as a review of the day; Anki
    # does, and the add-on takes it off again inside the answer's undo step
    repeat_card = in_sub[0]
    check(session.answered_today(repeat_card) and col.db.scalar("select queue from cards where id = ?", repeat_card) == 2, "a review card answered today")
    counted = lambda: (done_today(sub), done_today(delta))  # noqa: E731
    was, rows = counted(), col.db.scalar("select count() from revlog")
    patch._drop_backend_queue(col)
    answer(col, handed_over(repeat_card), CardAnswer.GOOD)
    check(col.db.scalar("select count() from revlog") == rows + 1 and counted() == was, f"a repeat of the day is not counted as a review of the day, in its deck or the deck above ({was}, {counted()})")
    check(col.undo_status().undo == col.tr.actions_answer_card(), "and it is one undo step with its answer")
    out = col.sched.get_queued_cards()
    check(session.decks()[sub].left == 0 and session.decks()[sub].done == raw, "so repeats of the day do not count against the limit")
    col.undo()
    check(col.db.scalar("select count() from revlog") == rows and counted() == was, "which undo takes back whole")
    col.sched.get_queued_cards()
    settings.write_same_day_limit(col, sub_conf, False)
    session.settings_changed()
    patch._drop_backend_queue(col)
    answer(col, handed_over(repeat_card), CardAnswer.GOOD)
    check(counted() == (was[0] + 1, was[1] + 1), "without the option Anki's count stands: every answer is a review of the day")
    col.sched.get_queued_cards()
    # From here on the checks are about what is shown, not about how many cards the
    # model finds due: with a target of 99% nearly every card is. (After the hundred
    # answers above, most of them Good, the model expects more of every card; with the
    # presets' own targets a handful of cards were left due, some runs fewer than a
    # check needs.)
    # (Not for the preset with a relearning step: the target is FSRS's too, and with a
    # high one a card that passes its step gets no interval of a day. There a minimum
    # of reviews a day keeps cards coming.)
    for conf_id in (sub_conf, presets["plain"]):
        conf = col.decks.get_config(conf_id)
        conf["desiredRetention"] = 0.99
        conf["rev"]["perDay"] = 9999
        col.decks.update_config(conf)
    preset(presets["plain"], min_other_answers=5, min_seconds=0, minimum_per_day=0)

    # --- a deck with reviews only: Anki's own queue is not built for every card ------------
    col.decks.select(two)
    # (an earlier part may have left a card of this deck in a relearning step)
    col.db.execute("update cards set type = 2, queue = 2, due = ? where did = ? and queue in (1, 3)", col.sched.today, two)
    session.settings_changed(decks=False)
    asked, flips = patch.state.asked, patch.state.flips
    for _ in range(8):
        out, top = top_card()
        check(session.cards[top.card.id].deck == two, "a subdeck is picked from")
        answer(col, top, CardAnswer.GOOD)
    check(patch.state.asked - asked <= 2 and patch.state.flips - flips <= 2, f"Anki's queue is left alone when it has only reviews (asked {patch.state.asked - asked})")
    check(col.undo_status().undo == col.tr.actions_answer_card(), "and answers still undo")

    # --- a deck whose preset has RWKV-Instant off is Anki's ------------------------------------
    col.decks.select(gamma)
    asked = patch.state.asked
    out = col.sched.get_queued_cards()
    stock = patch._original_queue(col.sched, fetch_limit=1, intraday_learning_only=False)
    check(not session.active and out.cards[0].card.id == stock.cards[0].card.id and out.review_count == stock.review_count, "Anki's own order and count")
    answer(col, out.cards[0], CardAnswer.GOOD)
    check(patch.state.flips == flips + (patch.state.flips - flips), "answered the usual way")

    # --- relearning steps -------------------------------------------------------------------------
    col.decks.select(beta)
    preset(presets["steps"], min_other_answers=3, min_seconds=0, minimum_per_day=9999)
    conf = col.decks.get_config(presets["steps"])
    conf["lapse"]["delays"] = [0.02]  # 1.2 seconds
    col.decks.update_config(conf)
    session.settings_changed()
    out, top = top_card()
    check(session.cards[top.card.id].deck == beta, "another deck is picked from at once")
    failed = top.card.id
    answer(col, top, CardAnswer.AGAIN)
    check(col.db.scalar("select queue from cards where id = ?", failed) == 1, "a failed card went into Anki's relearning step")
    time.sleep(1.5)
    stock = patch._original_queue(col.sched, fetch_limit=1, intraday_learning_only=False)
    check(stock.cards[0].card.id == failed, "Anki would show it again now")
    others = []
    for _ in range(3):
        out, top = top_card()
        check(failed not in session.cards and top.card.id != failed, "but it waits for three other answers")
        others.append(top.card.id)
        answer(col, top, CardAnswer.GOOD)
    out, top = top_card()
    check(top.card.id == failed and top.queue == QueuedCards.LEARNING, "then Anki's learning card is shown")
    check(out.review_count == session.due_count > 0, "with the model's review count beside it, not Anki's")
    answer(col, top, CardAnswer.GOOD)
    check(col.db.scalar("select queue from cards where id = ?", failed) == 2, "and goes back to review")

    # a card waiting in a step that is not over yet: Anki's queue need not be built for every card
    conf = col.decks.get_config(presets["steps"])
    conf["lapse"]["delays"] = [10]
    col.decks.update_config(conf)
    session.settings_changed()
    out, top = top_card()
    pending = top.card.id
    answer(col, top, CardAnswer.AGAIN)
    check(col.db.scalar("select queue from cards where id = ?", pending) == 1, "a failed card waits ten minutes in its step")
    out, top = top_card()
    asked = patch.state.asked
    for step in range(4):
        answer(col, top, CardAnswer.GOOD)
        out, top = top_card()
        want_learn = out.learning_count == 0 if step < 2 else out.learning_count >= 1
        check(top.card.id != pending and want_learn, f"meanwhile reviews go on, and the learning count reflects repeat spacing as in the fork (step {step}, learning {out.learning_count})")
    check(out.new_count > 0 or patch.state.asked == asked, f"without asking Anki for its queue each time (asked {patch.state.asked - asked} times)")
    col.db.execute("update cards set due = ? where id = ?", int(time.time()) - 1, pending)  # ten minutes later
    out, top = top_card()
    check(top.card.id == pending and top.queue == QueuedCards.LEARNING, "when its time has come it is shown")
    answer(col, top, CardAnswer.GOOD)

    # --- skip learning/relearning queues ----------------------------------------------------------------
    settings.write_collection(col, same_day=True, skip_learning_queues=True)
    session.settings_changed()
    out, top = top_card()
    stays = top.card.id
    lapses = col.db.scalar("select lapses from cards where id = ?", stays)
    first_today = not session.answered_today(stays)
    after_again = top.states.again.normal.review
    check(top.states.again.normal.HasField("review") and after_again.memory_state.stability > 0 and after_again.ease_factor > 0, "the state handed over for Again is a whole review state")
    answer(col, top, CardAnswer.AGAIN)
    row = col.db.first("select type, queue, ivl, lapses from cards where id = ?", stays)
    check(row[0] == 2 and row[1] == 2 and row[2] >= 1, f"with the queues skipped a failed card stays a review card ({row})")
    check(abs(col.get_card(stays).memory_state.stability - after_again.memory_state.stability) < 1e-3, "with the memory state Anki computed for the lapse")
    check(row[3] == lapses + (1 if first_today else 0), "its lapse is counted once a day")
    settings.write_collection(col, same_day=True, skip_learning_queues=False)
    session.settings_changed()

    # --- a card changed outside the reviewer -------------------------------------------------
    out, top = top_card()
    victim = top.card.id
    col.sched.suspend_cards([victim])
    session.settings_changed(decks=False)
    out, top = top_card()
    check(victim not in session.cards and top.card.id != victim, "a suspended card is dropped")

    # --- the card at the top of Anki's own queue, picked twice running -------------------------
    col.decks.select(alpha)
    preset(presets["plain"], min_other_answers=0, min_seconds=0)
    stock = patch._ask_anki(col.sched)
    twice = stock.cards[0]
    check(twice.queue == QueuedCards.REVIEW, "Anki has a review card of its own at the top")
    refused, rows = patch.state.refused, col.db.scalar("select count() from revlog")
    answer(col, twice, CardAnswer.GOOD)  # at the top: answered without dropping Anki's queue
    again = QueuedCards()
    patch._entry(col, again, twice.card.id, QueuedCards.REVIEW)
    answer(col, again.cards[0], CardAnswer.GOOD)  # Anki has moved on; the add-on must not think it is still the top
    check(patch.state.refused == refused and col.db.scalar("select count() from revlog") == rows + 2, "the second answer is not refused")
    check(col.undo_status().undo == col.tr.actions_answer_card(), "and undo history is kept")

    # --- a card changed and nobody told the add-on -------------------------------------------
    # (Anki refreshes the reviewer before add-ons hear of a change)
    col.decks.select(alpha)
    out, top = top_card()
    victim = top.card.id
    col.sched.suspend_cards([victim])
    out, top = top_card()
    check(top.card.id != victim and victim not in session.cards, "a card suspended behind the add-on's back is not shown")
    col.sched.unsuspend_cards([victim])
    session.settings_changed(decks=False)
    binary = engine.binary_path()
    os.rename(binary, binary + ".moved")  # Anki updating or removing the add-on while the engine runs
    os.rename(binary + ".moved", binary)
    check(session.engine.alive(), "the add-on's engine file is not held while the engine runs")

    # --- new cards before, after or among the model's reviews -------------------------------
    preset(presets["plain"], min_other_answers=0, min_seconds=0)
    model = col.models.by_name("Basic")
    for index in range(30):
        note = col.new_note(model)
        note["Front"], note["Back"] = f"new {index}", "x"
        col.add_note(note, alpha)
    today = col.sched.today

    def new_review_order(mix):
        conf = col.decks.get_config(presets["plain"])
        conf["newMix"] = mix
        col.decks.update_config(conf)
        session.settings_changed()

    new_review_order(settings.AFTER_REVIEWS)
    out, top = top_card()
    check(out.new_count >= 12 and top.queue == QueuedCards.REVIEW, f"new cards after reviews: a review first ({out.new_count} new)")
    reviews_shown = out.review_count
    new_review_order(settings.BEFORE_REVIEWS)
    out, top = top_card()
    check(top.queue == QueuedCards.NEW, "new cards before reviews: a new card first")
    check(abs(out.review_count - reviews_shown) <= 20 and out.review_count == session.due_count, f"and the review count stays the model's ({reviews_shown}, {out.review_count})")
    # (S17) mixed: the fork's Intersperser, which keeps its place across the
    # updates of the queue. First the rule itself, on the fork's own examples
    # (rslib/src/scheduler/queue/builder/intersperser.rs, `interspersing`):
    def interspersed(reviews, new):
        session.queue_changed()
        row = ""
        while reviews or new:
            session.main_left = reviews
            if session.new_card_now(new):
                row, new = row + "N", new - 1
                session.note_answer(0)
            else:
                row, reviews = row + "R", reviews - 1
                session.note_answer(2)
        return row

    for some, fresh, want in ((3, 3, "RNRNRN"), (3, 2, "RNRNR"), (3, 6, "NRNNRNNRN"), (3, 8, "NNRNNRNNRNN"), (3, 0, "RRR"), (0, 2, "NN")):
        got = interspersed(some, fresh)
        check(got == want, f"new cards among reviews as the fork spreads them: {some} reviews and {fresh} new cards ({got})")
    # then in the reviewer: the answers given so far, and what is still to come
    # (with hundreds of reviews to thirty new cards no new card would come for
    # a while: a review limit for today that leaves twenty, which new cards
    # do not count against, or the reviews would leave them no room, in the
    # fork as in Anki)
    col.set_config("newCardsIgnoreReviewLimit", True)
    used = col.decks.get_config(presets["plain"])["rev"]["perDay"] - session.decks()[alpha].left
    deck = col.decks.get(alpha)
    deck["reviewLimitToday"] = {"limit": used + 20, "today": today}
    col.decks.save(deck)
    new_review_order(settings.MIX_WITH_REVIEWS)
    kinds, new_done, main_done = [], 0, 0
    for _ in range(14):
        out, top = top_card()
        left, new_left = session.due_count, out.new_count
        check(session.main_left == left and out.review_count == left, "what is still to come: the model's capped reviews")
        ratio = session_f32((left + main_done + 1) / (new_left + new_done + 1))
        new_now = new_left > 0 and (left == 0 or session_f32((new_done + 1) * ratio) < main_done + 1)
        if top.queue != QueuedCards.LEARNING:
            check((top.queue == QueuedCards.NEW) == new_now, f"mixed: the fork's place for the next new card ({new_done} new and {main_done} reviews answered, {new_left} and {left} to come)")
            new_done, main_done = new_done + (top.queue == QueuedCards.NEW), main_done + (top.queue == QueuedCards.REVIEW)
        kinds.append(top.queue)
        answer(col, top, CardAnswer.GOOD)
        check(col.undo_status().undo == col.tr.actions_answer_card(), "one undo step, new card or review")
    check(QueuedCards.REVIEW in kinds and QueuedCards.NEW in kinds, f"mixed: both kinds come ({kinds})")
    check(session.mix[2:] == [new_done, main_done], f"the session counted the same answers ({session.mix}, {new_done}, {main_done})")
    out, top = top_card()
    col.undo()
    col.sched.get_queued_cards()
    check(session.mix[2] + session.mix[3] == new_done + main_done - 1, "an undone answer no longer counts for the place of new cards")
    session.settings_changed(decks=False)
    check(session.mix[2:] == [0, 0], "and after any other change the mixing starts again, as the fork's does with its queue")
    deck = col.decks.get(alpha)
    deck.pop("reviewLimitToday", None)
    col.decks.save(deck)
    col.set_config("newCardsIgnoreReviewLimit", False)
    session.settings_changed()
    stock = patch._ask_anki(col.sched)
    found = patch._first_new(col.sched, stock)
    check(stock.new_count > 0 and found is not None and found.queue == QueuedCards.NEW, f"Anki's next new card is found further down its queue ({stock.new_count} new)")
    rows, refused = col.db.scalar("select count() from revlog"), patch.state.refused
    answer(col, found, CardAnswer.GOOD)
    check(col.db.scalar("select count() from revlog") == rows + 1 and patch.state.refused == refused == 0, f"and can be answered from there (refused before {refused}, now {patch.state.refused}; top {patch.state.top}, card {found.card.id}, built {patch.state.queue_built})")

    # --- Anki's two limit settings ---------------------------------------------------------
    session.settings_changed()
    col.sched.get_queued_cards()
    deck = col.decks.get(alpha)
    new_done = deck["newToday"][1] if deck["newToday"][0] == today else 0
    limit = col.decks.get_config(presets["plain"])["rev"]["perDay"]
    check(new_done > 0 and session.decks()[alpha].left == limit - done_today(alpha) - new_done, "new cards studied today use up the review limit")
    col.set_config("newCardsIgnoreReviewLimit", True)
    session.settings_changed()
    check(session.decks()[alpha].left == limit - done_today(alpha), "unless Anki is told that they do not")
    col.set_config("newCardsIgnoreReviewLimit", False)
    deck = col.decks.get(alpha)
    deck["reviewLimitToday"] = {"limit": done_today(alpha) + new_done + 3, "today": today}
    col.decks.save(deck)
    col.decks.select(two)
    session.settings_changed()
    out = col.sched.get_queued_cards()
    check(session.due_count > 3, f"a subdeck studied by itself ignores the limit of the deck above ({session.due_count})")
    col.set_config("applyAllParentLimits", True)
    session.settings_changed()
    out = col.sched.get_queued_cards()
    check(session.due_count == 3 and len(out.cards) == 1, f"unless limits start from the top ({session.due_count})")
    col.set_config("applyAllParentLimits", False)
    deck = col.decks.get(alpha)
    deck.pop("reviewLimitToday", None)
    col.decks.save(deck)
    session.settings_changed()

    # --- a card in a learning step of a day or more ------------------------------------------
    col.decks.select(alpha)
    new_review_order(settings.AFTER_REVIEWS)
    out, top = top_card()
    later = top.card.id

    def day_step(*ids: int) -> None:
        # in the last learning step of a day. The memory is made strong, so that Good
        # ends the steps: under a week of stability FSRS's interval at 99% is under half
        # a day, and Anki then keeps the card in learning for today
        for cid in ids:
            data = json.loads(col.db.scalar("select data from cards where id = ?", cid) or "{}")
            data["s"] = max(float(data.get("s", 0.0)), 100.0)
            data.setdefault("d", 5.0)
            col.db.execute("update cards set type = 3, queue = 3, due = ?, left = 1001, data = ? where id = ?", today, json.dumps(data), cid)

    day_step(later)
    conf = col.decks.get_config(presets["plain"])
    conf["interdayLearningMix"] = settings.AFTER_REVIEWS
    col.decks.update_config(conf)
    session.settings_changed()
    out, top = top_card()
    check(top.card.id != later and top.queue == QueuedCards.REVIEW and out.learning_count >= 1, "set to come after reviews, it waits for them")
    many = out.review_count
    # (S20) mixed, the fork spreads the two kinds evenly from a fresh start at
    # every update of its queue: the kind there is more of comes first
    conf["interdayLearningMix"] = settings.MIX_WITH_REVIEWS
    col.decks.update_config(conf)
    session.settings_changed()
    out, top = top_card()
    check(many > 1 and top.card.id != later and top.queue == QueuedCards.REVIEW, f"mixed with more reviews than such cards ({many} to 1), a review comes first")
    conf["interdayLearningMix"] = settings.BEFORE_REVIEWS
    col.decks.update_config(conf)
    session.settings_changed()
    out, top = top_card()
    check(top.card.id == later and top.queue == QueuedCards.LEARNING, "set to come before reviews, it is shown now, not left behind Anki's own reviews")
    # they are gathered before the reviews and use up the review limit first
    more = [c for _, c in session.due(alpha_ids) if c != later and session.cards[c].deck == alpha][:2]
    check(len(more) == 2, "two more cards of the deck itself for learning steps of a day")
    day_step(*more)
    conf["interdayLearningMix"] = settings.MIX_WITH_REVIEWS
    col.decks.update_config(conf)
    deck = col.decks.get(alpha)
    used = col.decks.get_config(presets["plain"])["rev"]["perDay"] - session.decks()[alpha].left  # reviews and new cards done today
    deck["reviewLimitToday"] = {"limit": used + 4, "today": today}
    col.decks.save(deck)
    session.settings_changed()
    out, top = top_card()
    check(session.decks()[alpha].left == 4, f"a review limit that leaves four ({session.decks()[alpha].left})")
    check(session.due_count == 1 and session.main_left == 4, f"three cards in steps of a day take three of them, one review is left ({session.due_count}, {session.main_left})")
    check(top.queue == QueuedCards.LEARNING and top.card.id in (later, *more), "and mixed, with more of them than reviews, one of them comes first")
    deck = col.decks.get(alpha)
    deck.pop("reviewLimitToday", None)
    col.decks.save(deck)
    conf["interdayLearningMix"] = settings.BEFORE_REVIEWS
    col.decks.update_config(conf)
    session.settings_changed()
    for _ in range(3):
        out, top = top_card()
        check(top.queue == QueuedCards.LEARNING and top.card.id in (later, *more), "before reviews: each of them in turn")
        answer(col, top, CardAnswer.GOOD)
    after = col.db.all(f"select queue, type, ivl from cards where id in ({later}, {more[0]}, {more[1]})")
    check(all(queue == 2 for queue, _, _ in after), f"and answered back into review ({after})")
    conf["interdayLearningMix"] = settings.MIX_WITH_REVIEWS
    col.decks.update_config(conf)
    session.settings_changed()
    preset(presets["plain"], min_other_answers=5, min_seconds=0)

    # --- (S21) a review card's repeats within a day, as the fork feeds them to the model ----------
    day0, noon = synthetic.DAY0, synthetic.DAY0 * 1000 + 43_200_000
    fed = lambda kind, previous, at=noon + 60_000: history.fed_type(kind, at, previous, day0)  # noqa: E731
    for previous, want, what in (
        ((noon, 1, 1, False), (2, True), "after a failed review: Relearning"),
        ((noon, 3, 1, False), (3, True), "after a passed review: Filtered"),
        ((noon, 2, 2, False), (2, True), "after Hard in relearning: Relearning"),
        ((noon, 3, 2, True), (3, True), "after Good in relearning: Filtered"),
        ((noon, 3, 0, False), (3, True), "after a learning answer: Filtered"),
        ((noon, 3, 3, True), (3, True), "after such a Filtered repeat: Filtered"),
        ((noon, 3, 3, False), (1, False), "after an answer in a filtered deck: Review, as logged"),
        ((noon - 86_400_000, 1, 1, False), (1, False), "after an answer of the day before: Review"),
        (None, (1, False), "a card's first answer: Review"),
    ):
        check(fed(1, previous) == want, f"a review as the fork feeds it, {what}")
    check(fed(2, (noon, 1, 1, False)) == (2, False) and fed(0, (noon, 1, 1, False)) == (0, False), "answers the log has as learning or relearning are fed as logged")
    # (with the usual target: at 99% Anki's FSRS sends a failed card into a
    # relearning step of minutes, and its answers there are logged as relearning)
    conf = col.decks.get_config(presets["plain"])
    conf["desiredRetention"] = 0.9
    col.decks.update_config(conf)
    preset(presets["plain"], min_other_answers=0, min_seconds=0)
    out, top = top_card()
    twice = next(c for c, card in sorted(session.cards.items()) if card.deck == alpha and card.interval > 20 and not session.answered_today(c))
    patch._drop_backend_queue(col)
    answer(col, handed_over(twice), CardAnswer.AGAIN)
    col.sched.get_queued_cards()
    check(session.previous[twice][1:] == (1, 1, False), "the first answer of the day goes to the model as a review")
    patch._drop_backend_queue(col)
    answer(col, handed_over(twice), CardAnswer.GOOD)
    col.sched.get_queued_cards()
    check(session.previous[twice][1:] == (3, 2, False), f"a repeat after a failed answer goes to the model as Relearning ({session.previous[twice]})")
    patch._drop_backend_queue(col)
    answer(col, handed_over(twice), CardAnswer.GOOD)
    col.sched.get_queued_cards()
    check(session.previous[twice][1:] == (3, 3, True), f"and the next one, after a passed answer, as Filtered ({session.previous[twice]}; {col.db.all('select id, ease, type from revlog where cid = ? order by id desc limit 4', twice)}; {session.timings.get('rollbacks')}; {session.last_error})")
    log_types = col.db.list("select type from revlog where cid = ? order by id desc limit 3", twice)
    check(log_types == [1, 1, 1], f"Anki's review log has them as reviews: the add-on does not write the review log ({log_types})")
    replayed = [history.KINDS[r.kind] for r in history.reviews(col) if r.card == twice][-3:]
    check(replayed == ["review", "relearning", "filtered"], f"a replay of the log feeds them the same way ({replayed})")
    check(session.engine.stats()["reviews"] == session.count and not session.engine.errors, "and the engine took them")
    col.undo()
    col.sched.get_queued_cards()
    check(session.previous[twice][1:] == (3, 2, False), "after an undo the card's answer before is the one that counts again")
    out, top = top_card()
    check(top.card.id == twice and session.head_undone, "and the card is shown again first, as after any undo")
    answer(col, top, CardAnswer.GOOD)
    col.sched.get_queued_cards()
    check(session.previous[twice][1:] == (3, 3, True) and session.undone is None, "answered again, it is fed as before the undo")
    conf = col.decks.get_config(presets["plain"])
    conf["desiredRetention"] = 0.99
    col.decks.update_config(conf)
    session.settings_changed()

    # --- (S6) random order: a new draw with every update of the queue ---------------------------
    conf = col.decks.get_config(presets["plain"])
    conf["reviewOrder"] = settings.ORDER_RANDOM
    col.decks.update_config(conf)
    session.settings_changed()
    out, top = top_card()
    again_top = col.sched.get_queued_cards().cards[0].card.id
    check(top.card.id == again_top, "random order: between two updates of the queue the order stands")
    allowed = {c for _, c in session.due(alpha_ids)} | {c for c in session.unscored() if session.cards[c].deck in alpha_ids}
    drawn = set()
    for _ in range(40):
        session.queue_changed()  # as after any change that makes the fork build its queue anew
        drawn.add(col.sched.get_queued_cards().cards[0].card.id)
    check(len(drawn) >= 15 and drawn <= allowed, f"random order: a fresh draw over all cards that are due at every update, not a fixed order ({len(drawn)} different first cards of 40, {len(allowed)} due)")
    salt = session.salt
    answer(col, top, CardAnswer.GOOD)
    col.sched.get_queued_cards()
    check(session.salt != salt, "and an update of the predictions draws again")
    conf["reviewOrder"] = settings.ORDER_EASE_UP
    col.decks.update_config(conf)
    session.settings_changed()
    out, top = top_card()
    hardest = max(session.cards[c].difficulty or 0.0 for c in session.queue_ids)
    check((session.cards[top.card.id].difficulty or 0.0) == hardest, "\"ascending ease\" with FSRS: the highest difficulty first, as Anki's queue sorts")
    conf["reviewOrder"] = settings.ORDER_RECALL_UP
    col.decks.update_config(conf)
    session.settings_changed()

    # --- (S22) sibling burying: one card of a note in the queue ------------------------------------
    out, top = top_card()
    count_before = out.review_count
    pair = [c for _, c in session.due(alpha_ids) if session.cards[c].deck == alpha][:2]
    own_note = col.db.scalar("select nid from cards where id = ?", pair[1])
    col.db.execute("update cards set nid = (select nid from cards where id = ?) where id = ?", pair[0], pair[1])  # two cards of one note
    session.settings_changed(decks=False)
    out, top = top_card()
    check(out.review_count == count_before and set(pair) <= set(session.queue_ids), "without sibling burying both cards of a note are in the queue")
    conf = col.decks.get_config(presets["plain"])
    conf["rev"]["bury"] = True
    col.decks.update_config(conf)
    session.settings_changed()
    out, top = top_card()
    check(session.decks()[alpha].bury_reviews and out.review_count == count_before - 1 and pair[0] in session.queue_ids and pair[1] not in session.queue_ids, f"with \"Bury review siblings\" one card of a note is in the queue and in the count: the first in the order ({out.review_count}, {count_before})")
    col.db.execute("update cards set type = 3, queue = 1, due = ?, left = 1001 where id = ?", int(time.time()) + 3000, pair[0])  # that one in a learning step today
    session.settings_changed(decks=False)
    out, top = top_card()
    check(out.review_count == count_before - 2 and not set(pair) & set(session.queue_ids), "a card in a learning step today keeps its review sibling out as well")
    col.db.execute("update cards set type = 2, queue = 2, due = ? where id = ?", today, pair[0])
    col.db.execute("update cards set nid = ? where id = ?", own_note, pair[1])
    conf["rev"]["bury"] = False
    col.decks.update_config(conf)
    session.settings_changed()
    check(top_card()[0].review_count == count_before, "and with the option off again, all of them")

    # --- (S11) a review card the model has no prediction for keeps Anki's due date --------------------
    epsilon = col.decks.id("Epsilon")
    own_conf = col.decks.add_config("epsilon", clone_from=col.decks.get_config(presets["plain"]))["id"]
    deck = col.decks.get(epsilon)
    deck["conf"] = own_conf
    col.decks.save(deck)
    ranked_now = [c for _, c in session.due(alpha_ids) if session.cards[c].deck == alpha][:3]
    col.set_deck(ranked_now, epsilon)
    note = col.new_note(model)
    note["Front"], note["Back"] = "never reviewed", "x"
    col.add_note(note, epsilon)
    blank = note.card_ids()[0]
    col.db.execute("update cards set type = 2, queue = 2, ivl = 5, due = ?, factor = 2500 where id = ?", today - 1, blank)  # a review card without a review
    preset(own_conf, enabled=True, min_other_answers=0, min_seconds=0, minimum_per_day=0)
    col.decks.select(epsilon)
    out, top = top_card()
    check(blank in session.cards and blank not in session.scores and blank in session.unscored(), "a review card without a review: the model has no prediction for it")
    ranked_due = len(session.due([epsilon]))
    check(ranked_due == 3 and out.review_count == 4, f"due by Anki's date, it is counted with the cards the model finds due ({out.review_count})")
    check(top.card.id in ranked_now, "and comes after them")
    tree = col.sched.deck_due_tree()
    check(col.decks.find_deck_in_tree(tree, epsilon).review_count == 4, "the deck list counts it too")
    col.set_deck(ranked_now, alpha)  # no card the model ranks is left in the deck
    session.settings_changed()
    out, top = top_card()
    check(not session.due([epsilon]) and out.review_count == 1 and top.card.id == blank and top.queue == QueuedCards.REVIEW, f"with nothing due by the model it is shown, by its due date ({out.review_count})")
    col.db.execute("update cards set due = ? where id = ?", today + 1, blank)
    session.settings_changed(decks=False)
    out = col.sched.get_queued_cards()
    check(out.review_count == 0 and not [c for c in out.cards if c.queue == QueuedCards.REVIEW], "and not before its due date")
    col.db.execute("update cards set due = ? where id = ?", today - 1, blank)
    session.settings_changed(decks=False)
    out, top = top_card()
    answer(col, top, CardAnswer.GOOD)
    col.sched.get_queued_cards()
    check(col.db.scalar("select due from cards where id = ?", blank) > today and blank in session.scores, "answered, it has a review and a prediction")
    col.set_deck([blank], alpha)
    session.settings_changed()

    # --- (S16) when predictions are made again: the preset's three settings ---------------------------
    check(read(alpha).precompute and read(alpha).refresh_interval == 1 and not read(alpha).candidate_refresh and read(alpha).batch_size == 512, "the fork's defaults: precompute, every answer, all cards")
    stored = settings.rwkv_fields({}, enabled=True, min_other_answers=5, min_seconds=30, minimum_per_day=0, precompute=False, refresh_interval=3, candidate_refresh=True)
    check(stored == {"rwkv_review_instant_order_enabled": True, "rwkv_review_min_intervening_reviews": 5, "rwkv_review_min_elapsed_secs": 30, "rwkv_review_precompute_next_card": False, "rwkv_review_refresh_interval": 3, "rwkv_review_candidate_refresh_enabled": True}, f"stored as the fork stores them ({stored})")
    back = settings.rwkv_fields(stored, enabled=True, min_other_answers=5, min_seconds=30, minimum_per_day=0, precompute=True, refresh_interval=1, candidate_refresh=False)
    check(back == {"rwkv_review_instant_order_enabled": True, "rwkv_review_min_intervening_reviews": 5, "rwkv_review_min_elapsed_secs": 30}, "and left out at the fork's defaults")
    odd = settings.preset_settings({"jschoreels.rwkv": {"rwkv_review_refresh_interval": 0, "rwkv_review_precompute_next_card": "no", "rwkv_review_candidate_refresh_enabled": 1, "rwkv_review_batch_size": 9000}}, True)
    check((odd.refresh_interval, odd.precompute, odd.candidate_refresh, odd.batch_size) == (1, True, False, 512), "values the fork would not take are read as its defaults")
    col.decks.select(alpha)
    conf = col.decks.get_config(presets["plain"])
    conf["desiredRetention"] = 0.99
    col.decks.update_config(conf)
    advanced = lambda **values: (settings.write_preset(col, presets["plain"], enabled=True, min_other_answers=0, min_seconds=0, minimum_per_day=0, **values), session.settings_changed())  # noqa: E731
    lowest_by = lambda scores, without: min((p, c) for c, p in scores.items() if c in session.cards and session.cards[c].deck in alpha_ids and session.cards[c].on and p <= session.cards[c].target and c not in without)[1]  # noqa: E731
    session.config["always_refresh_before_next_card"] = False  # from here the preset decides
    told: list[float] = []
    session.on_full_pass = lambda: told.append(time.time())
    advanced(precompute=True, refresh_interval=1, candidate_refresh=False)
    out, top = top_card()
    session.wait_for_refresh()
    for index in range(4):
        out, top = top_card()
        at_hand, runs, heard = dict(session.scores), dict(session.refreshes), len(told)
        answer(col, top, CardAnswer.GOOD)
        out, after = top_card()
        check(after.card.id == lowest_by(at_hand, {top.card.id}), f"precompute: the next card is the lowest by the predictions made before the answer ({index})")
        check(session.refreshes["background"] == runs["background"] + 1 and session.refreshes["exact"] == runs["exact"], "and all are made again behind it")
        session.wait_for_refresh()
        check(session.scores is not at_hand and top.card.id in session.scores and session.scores[top.card.id] != at_hand[top.card.id] and not session._popped, "after which the answered card has its new prediction")
        check(len(told) == heard + 1, "and the application is told when the background pass finishes")
        live = patch.live_review_count(col, session)
        check(live == (session.due_count, session.due_uncapped_raw) and live[0] == col.sched.get_queued_cards().review_count, f"the review count drawn again then is the queue's by the new predictions ({live}, {session.due_count}, {session.due_uncapped_raw})")
    advanced(precompute=True, refresh_interval=3, candidate_refresh=False)
    col.decks.select(beta)
    col.sched.get_queued_cards()
    col.decks.select(alpha)  # the deck opened anew: the answers are counted from here
    out, top = top_card()
    for index in range(3):
        at_hand, runs = dict(session.scores), dict(session.refreshes)
        answer(col, top, CardAnswer.GOOD)
        out, after = top_card()
        if index < 2:
            others = [c for c in at_hand if c != top.card.id][:200]
            check(session.refreshes["single"] == runs["single"] + 1 and session.refreshes["background"] == runs["background"], f"\"Update the RWKV queue every\" 3 answers: after answer {index + 1} the answered card alone is predicted again")
            check(session.scores[top.card.id] != at_hand[top.card.id] and all(session.scores[c] == at_hand[c] for c in others), "the others keep the prediction they had")
        else:
            check(session.refreshes["background"] == runs["background"] + 1, "after the third, all of them")
        top = after
    session.wait_for_refresh()
    conf = col.decks.get_config(presets["plain"])
    conf["jschoreels.rwkv"]["rwkv_review_batch_size"] = 64  # (the fork's hidden bound on how many are rechecked)
    col.decks.update_config(conf)
    advanced(precompute=True, refresh_interval=1, candidate_refresh=True)
    out, top = top_card()
    at_hand, runs = dict(session.scores), dict(session.refreshes)
    answer(col, top, CardAnswer.GOOD)
    out, after = top_card()
    session.wait_for_refresh()
    moved_scores = {c for c in at_hand if session.scores.get(c) != at_hand[c]}
    lowest65 = {c for _, c in sorted((p, c) for c, p in at_hand.items() if c in session.cards and session.cards[c].deck in alpha_ids)[:65]}
    check(session.refreshes["candidates"] == runs["candidates"] + 1 and 0 < len(moved_scores) <= 66 and moved_scores <= lowest65 | {top.card.id}, f"\"Use faster, approximate queue updates\": only the cards most likely to come next are predicted again ({len(moved_scores)} of {len(at_hand)})")
    conf = col.decks.get_config(presets["plain"])
    conf["jschoreels.rwkv"].pop("rwkv_review_batch_size")
    col.decks.update_config(conf)
    advanced(precompute=False, refresh_interval=5, candidate_refresh=True)
    out, top = top_card()
    runs = dict(session.refreshes)
    answer(col, top, CardAnswer.GOOD)
    out, after = top_card()
    check(session.refreshes["exact"] == runs["exact"] + 1 and after.card.id == lowest_by(session.scores, set()), "precompute off, ascending recall: all are predicted again before the next card, which is the lowest by them")
    conf = col.decks.get_config(presets["plain"])
    conf["reviewOrder"] = settings.ORDER_RECALL_DOWN
    col.decks.update_config(conf)
    session.settings_changed()
    out, top = top_card()
    runs = dict(session.refreshes)
    answer(col, top, CardAnswer.GOOD)
    col.sched.get_queued_cards()
    check(session.refreshes["exact"] == runs["exact"] + 1, "with precompute off, every RWKV-Instant review order refreshes before the next card (build.124)")
    session.wait_for_refresh()
    conf["reviewOrder"] = settings.ORDER_RECALL_UP
    col.decks.update_config(conf)
    session.on_full_pass = None
    advanced(precompute=True, refresh_interval=1, candidate_refresh=False)
    session.config["always_refresh_before_next_card"] = True
    preset(presets["plain"], min_other_answers=5, min_seconds=0)

    # --- (S13, F8, F9) the fork's answering rules, for every deck -------------------------------------
    settings.write_collection(col, same_day=True, skip_learning_queues=True)
    session.settings_changed()
    note = col.new_note(model)
    note["Front"], note["Back"] = "skips its steps", "x"
    col.add_note(note, beta)  # a preset with learning steps
    fresh = note.card_ids()[0]
    stock_states = col._backend.get_scheduling_states(fresh)
    check(stock_states.good.normal.HasField("learning") and stock_states.again.normal.HasField("learning"), "Anki would send a new card through its learning steps")
    entry = handed_over(fresh)
    kinds_now = ["review" if getattr(entry.states, name).normal.HasField("review") else "other" for name in ("again", "hard", "good", "easy")]
    days = [getattr(entry.states, name).normal.review.scheduled_days for name in ("again", "hard", "good", "easy")]
    check(kinds_now == ["review"] * 4, f"with the learning queues skipped every answer makes a new card a review card ({kinds_now})")
    check(days[0] >= 1 and all(later > earlier for earlier, later in zip(days, days[1:])), f"each answer at least a day longer than the one before ({days})")
    target, steps_conf = patch._target_and_preset(col, session, entry.card)
    plain_days = [max(1, round(patch._days_for(getattr(stock_states, name).normal.learning.memory_state.stability, target, fsrs.DEFAULT_PARAMETERS[20]))) for name in ("again", "hard", "good")]
    check(days[0] == plain_days[0] or plain_days[0] >= 3, f"the interval is FSRS's for the answer ({days}, {plain_days})")
    check(all(abs(getattr(entry.states, name).normal.review.memory_state.stability - getattr(stock_states, name).normal.learning.memory_state.stability) < 1e-6 for name in ("again", "hard", "good")), "with the memory state Anki computed for it")
    patch._drop_backend_queue(col)
    answer(col, entry, CardAnswer.GOOD)
    row = col.db.first("select type, queue, ivl, due from cards where id = ?", fresh)
    check(tuple(row) == (2, 2, days[2], today + days[2]), f"answered Good, it is a review card with that interval ({row}, {days})")
    check(col.db.scalar("select type from revlog where cid = ? order by id desc limit 1", fresh) == 0, "and the review log has a learning answer, as for any new card")
    col.sched.get_queued_cards()
    # a deck that RWKV-Instant does not order
    col.decks.select(gamma)
    out = col.sched.get_queued_cards()
    check(not session.active and bool(out.cards) and out.cards[0].queue == QueuedCards.REVIEW, "a deck with RWKV-Instant off: Anki's card")
    stays_g = out.cards[0].card.id
    lapses_g = col.db.scalar("select lapses from cards where id = ?", stays_g)
    check(out.cards[0].states.again.normal.HasField("review"), "the learning queues are skipped there too")
    answer(col, out.cards[0], CardAnswer.AGAIN)
    check(col.db.first("select type, queue, lapses from cards where id = ?", stays_g) == [2, 2, lapses_g + 1], "a failed card stays a review card, with one lapse more")
    again_g = handed_over(stays_g)
    patch._drop_backend_queue(col)
    answer(col, again_g, CardAnswer.AGAIN)
    check(col.db.scalar("select lapses from cards where id = ?", stays_g) == lapses_g + 1, "and a second Again the same day adds no lapse, RWKV-Instant or not")
    session.ready = False  # the model not there (starting, or lost): Anki's order, the same rules
    out = col.sched.get_queued_cards()
    check(bool(out.cards) and out.cards[0].states.again.normal.HasField("review") and out.cards[0].card.id == patch._original_queue(col.sched, fetch_limit=1, intraday_learning_only=False).cards[0].card.id, "while the model is not ready: Anki's own card, with the answering rules")
    session.ready = True
    settings.write_collection(col, same_day=True, skip_learning_queues=False)
    session.settings_changed()
    out = col.sched.get_queued_cards()
    # (T4) a preset the fork never saved a choice for
    zeta = col.decks.id("Zeta")
    deck = col.decks.get(zeta)
    deck["conf"] = col.decks.add_config("never seen by the fork")["id"]
    col.decks.save(deck)
    session.settings_changed()
    col.decks.select(zeta)
    col.sched.get_queued_cards()
    check(not session.active and not session.decks()[zeta].preset.enabled and session.decks()[alpha].preset.enabled, "a preset without a stored choice: FSRS, as the fork reads it; a stored choice stands")
    session.config["presets_without_a_choice_use_rwkv"] = True
    session.settings_changed()
    col.sched.get_queued_cards()
    check(session.active and session.decks()[zeta].preset.enabled and not session.decks()[gamma].preset.enabled, "with presets_without_a_choice_use_rwkv on it is RWKV-Instant; a stored choice against it stands")
    session.config["presets_without_a_choice_use_rwkv"] = False
    session.settings_changed()
    col.decks.select(alpha)
    col.sched.get_queued_cards()

    # --- (S19, O13) "Intraday learning/review order": kept where the fork keeps it ----------------------
    for stored, want in (({"intraday_learning_before_reviews": False}, 0), ({"intraday_learning_before_reviews": True}, 2), ({"intraday_learning_mix": 0}, 0), ({"intraday_learning_mix": 1}, 1), ({"intraday_learning_mix": 2}, 2), ({"intraday_learning_mix": 99}, 0), ({"intraday_learning_mix": "before"}, 0), ({"intraday_learning_mix": 1, "intraday_learning_before_reviews": True}, 1)):
        check(settings.intraday_mix({"jschoreels.deckoptions": stored}) == want, f"the intraday order as the fork reads it ({stored})")
    check(settings.intraday_mix({}) == 0 and settings.display_fields(None, intraday_mix=0) is None, "mixed when nothing is stored, and nothing is stored for that")
    check(settings.display_fields({"future_option": "keep", "intraday_learning_before_reviews": True}, intraday_mix=2) == {"future_option": "keep", "intraday_learning_mix": 2}, "the older switch is replaced by the number, what else is there stays")
    settings.write_intraday_mix(col, presets["plain"], settings.AFTER_REVIEWS)
    check(col.decks.get_config(presets["plain"])["jschoreels.deckoptions"] == {"intraday_learning_mix": 1} and read(alpha).intraday_mix == 1, "written to the preset and read back")
    settings.write_intraday_mix(col, presets["plain"], settings.MIX_WITH_REVIEWS)
    session.settings_changed()

    # --- (S24) counts that are not known yet are shown as "…" ----------------------------------------
    from rwkv_review import pending

    scope = pending.scopes(col, False)
    check({alpha, one, two, beta} <= scope and gamma not in scope and zeta not in scope, "the decks the model counts: RWKV-Instant on, and the decks below them")
    check(zeta in pending.scopes(col, True), "with presets_without_a_choice_use_rwkv on, those of a preset without a choice too")
    row = lambda did, n: f"<tr class='deck' id='{did}' onclick='x'><td class=decktd colspan=5><a class=\"deck \" href=#>d</a></td><td align=end><span class=\"new-count\">3</span></td><td align=end><span class=\"zero-count\">0</span></td><td align=end><span class=\"review-count\">{n}</span></td><td align=center class=opts>o</td></tr>"  # noqa: E731
    drawn = pending.in_deck_list(row(alpha, 41) + row(gamma, 17), [alpha])
    check(drawn == row(alpha, "…") + row(gamma, 17), "the deck list: an ellipsis for their review count, Anki's number for the others, new and learning counts as they are")
    check(pending.in_deck_list("<tr id='1'><td>other</td></tr>", [1]) == "<tr id='1'><td>other</td></tr>", "a row built in another way is left alone")
    table = "<tr><td>New:</td><td><b><span class=new-count>3</span></b></td></tr><tr><td>To Review:</td><td><b><span class=review-count>41</span><span class=bury-count title=\"x\"></span></b></td></tr>"
    check(pending.in_overview(table) == table.replace(">41<", ">…<"), "the overview: an ellipsis for the review count")

    # --- calibration ---------------------------------------------------------------------------------
    col.sched.unsuspend_cards([info["special"]["suspended"]])
    col.sched.suspend_cards([info["special"]["suspended"]])
    undo_label = col.undo_status().undo
    written = lambda: (col.db.scalar("select mod from col"), col.db.all("select count(), sum(mod), sum(usn) from cards"), col.db.all("select count(), max(id) from revlog"), col.db.scalar("select sum(mtime_secs) from deck_config"))  # noqa: E731
    before = written()
    told: list[str] = []
    result = calibration.compute(col, "sm113", "compact_lowrank", WORK, progress=told.append)
    check(bool(undo_label) and col.undo_status().undo == undo_label, "calibration leaves Anki's undo history alone")
    check(written() == before, "and writes nothing to the collection")
    rows = len(history.reviews(col))
    check(result["reviews"] == rows == sum(row["reviews"] for row in result["bins"]), "calibration covers every review of the history")
    check(0.2 < result["log_loss"] < 0.8 and abs(result["predicted"] - result["recalled"]) < 0.1, f"with sensible numbers (log loss {result['log_loss']:.3f})")
    check("<table" in calibration.as_html(result, "sm113"), "and a table to show")
    print(f"calibration: {result['reviews']} reviews, predicted {result['predicted']:.3f}, recalled {result['recalled']:.3f}, log loss {result['log_loss']:.4f}")
    # FSRS beside it, on the reviews both predict
    beside = result["fsrs"]
    check("error" not in beside, f"FSRS is worked out beside the model ({beside.get('error')})")
    both, held = beside["current"], beside["held_out"]
    check(both["reviews"] + beside["same_day_or_first"] + beside["no_fsrs_history"] == rows, "every review of the model is either scored for both or counted as one FSRS does not predict")
    # (the imported card, and the review card without a review of the part on cards the model cannot rank)
    imported = sum(r.card in (info["special"]["imported"], blank) for r in history.reviews(col))
    check(beside["same_day_or_first"] > 2_000 and beside["no_fsrs_history"] == imported > 0, f"those are first answers, same-day answers ({beside['same_day_or_first']}) and the cards without a first learning answer ({imported})")
    for side in (both, held):
        check(side["rwkv"]["reviews"] == side["fsrs"]["reviews"] == side["reviews"] and side["rwkv"]["recalled"] == side["fsrs"]["recalled"], "the two are scored on the same reviews")
        check(all(0.2 < side[name]["log_loss"] < 0.8 and 0.3 < side[name]["auc"] < 0.7 and 0 <= side["um_plus"][name] < 0.2 for name in ("rwkv", "fsrs")), "log loss, AUC and UM+ for both")
    check(0.8 * both["reviews"] < held["reviews"] < both["reviews"], f"held out: all but the first part of each preset's history ({held['reviews']} of {both['reviews']})")
    check(sum(p["reviews"] for p in beside["presets"]) == both["reviews"] and all(p["parts_fitted"] == 5 and not p["optimised"] for p in beside["presets"]), "by preset, each with five parts fitted on the ones before")
    check(beside["fitted_on_these"] == 0, "no preset has parameters of its own here: nothing was fitted on the reviews scored")
    check(any(text.startswith("RWKV:") for text in told) and sum(text.startswith("FSRS: fitting") for text in told) == 5 * len(beside["presets"]) >= 15, "and the caller is told how far it is")
    page = calibration.as_html(result, "sm113")
    check("FSRS held out" in page and "like-for-like" in page and "Anki's default parameters" in page and "UM+" in page, "the page says which comparison is like for like")
    stop = iter([False] * 3 + [True] * 100)
    try:
        calibration.compute(col, "sm113", "compact_lowrank", WORK, cancelled=lambda: next(stop))
        stopped = False
    except InterruptedError:
        stopped = True
    check(stopped and written() == before, "a calibration that is stopped stops")
    late = iter([False] * (rows // 2_000 + 1) + [True] * 100)  # when the engine has been given everything
    try:
        calibration.compute(col, "sm113", "compact_lowrank", WORK, cancelled=lambda: next(late))
        stopped = False
    except InterruptedError:
        stopped = True
    check(stopped and not any(name.startswith("predictions") for name in os.listdir(WORK)), "also once the engine has the whole history")
    print(f"beside FSRS: {both['reviews']} reviews; held out {held['reviews']}: log loss RWKV {held['rwkv']['log_loss']:.4f}, FSRS {held['fsrs']['log_loss']:.4f}; FSRS took {beside['seconds']:.1f} s")

    # --- stop and start again; another model -------------------------------------------------------
    total = session.count
    session.close()
    session = Session(col, state_dir, EXACT)
    session.start()
    check(session.count >= total and session.timings["replayed"] <= 1, f"a restart loads the saved state (replayed {session.timings['replayed']})")
    # the review log's past: unchanged by answers, changed by an older row
    col.decks.select(alpha)
    check(session.log_unchanged(), "after a start the review log is as it was read")
    out, top = top_card()
    answer(col, top, CardAnswer.GOOD)
    top_card()
    check(session.log_unchanged() and not session.needs_rebuild, "answers do not change its past")
    # an answer that is in the saved state and is undone afterwards
    session.save()
    count, rollbacks = session.count, session.timings.get("rollbacks", 0)
    col.undo()
    top_card()
    check(session.count == count - 1 and session.timings["rollbacks"] == rollbacks + 1 and not session.needs_rebuild, "an undone answer the saved state holds: gone from the count, taken back by the engine (the old way: undo_by_the_engine)")
    top_card()
    check(session.timings["rollbacks"] == rollbacks + 1 and session.failures == 0, "and once")
    session.save()
    # a card reset ("Forget") from elsewhere
    col.db.execute("insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type) values (?,?,?,?,?,?,?,?,?)", int(time.time() * 1000), reviews[0].card, -1, 0, 0, 5, 0, 0, 4)
    time.sleep(0.01)
    out, top = top_card()
    answer(col, top, CardAnswer.GOOD)
    top_card()
    check(session.needs_rebuild, "a card reset since the start: the history is replayed next time")
    middle = reviews[len(reviews) // 2]
    col.db.execute("insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type) values (?,?,?,?,?,?,?,?,?)", middle.id + 1, middle.card, -1, 3, 5, 3, 2500, 5000, 1)
    check(not session.log_unchanged(), "a review from another device, older than the newest here, is noticed")
    session.close()
    check(not os.path.exists(session.state_path), "the state that no longer fits is not kept")
    session = Session(col, state_dir, EXACT)
    session.start()
    check(session.timings["replayed"] == session.count, "a history changed in the middle is replayed whole")
    session.close()
    # another start of day (or time zone): the model counts in days
    history.day0 = lambda col: synthetic.DAY0 + 3600
    session = Session(col, state_dir, EXACT)
    session.start()
    check(session.timings["replayed"] == session.count, "another start of day: the state is rebuilt")
    session.close()
    history.day0 = lambda col: synthetic.DAY0
    # stopped while it is starting (Anki closed, a sync finished)
    session = Session(col, state_dir, EXACT)
    session.forget_saved_state()
    outcome = []

    def start_in_background(starting=session):
        try:
            starting.start()
            outcome.append("started")
        except EngineError as err:
            outcome.append(str(err))

    thread = threading.Thread(target=start_in_background)
    thread.start()
    time.sleep(0.6)
    stopped = time.time()
    session.close(save=False)
    thread.join(30)
    check(not thread.is_alive() and outcome and outcome[0] != "started" and time.time() - stopped < 10 and not session.ready, f"a start is given up at once when the add-on is stopped ({outcome})")
    for model, kind in (("tiny", "sm130io"), ("sm92", "sm92")):
        session = Session(col, state_dir, {**EXACT, "model": model, "precision": "int8"})
        session.start()
        check(session.model == kind and session.timings["replayed"] == session.count and not session.engine.errors, f"model {model}: state rebuilt for it")
        col.decks.select(alpha)
        check(session.pick(alpha, alpha_ids) is not None, f"model {model} picks a card")
        session.close()
    # --- the engine is lost ----------------------------------------------------------------------
    session = Session(col, state_dir, EXACT)
    session.start()
    col.decks.select(alpha)
    out, top = top_card()
    told = []
    patch.state.on_failure = told.append
    session.engine._proc.kill()
    session.engine._proc.wait()
    answer(col, top, CardAnswer.GOOD)  # the card on screen can still be answered
    out = col.sched.get_queued_cards()
    check(len(out.cards) == 1 and not session.ready and session.status.startswith("stopped") and told == [session], f"without the engine Anki's own queue is shown, and the user is told ({session.status})")
    rows = col.db.scalar("select count() from revlog")
    answer(col, out.cards[0], CardAnswer.GOOD)
    out = col.sched.get_queued_cards()
    check(col.db.scalar("select count() from revlog") == rows + 1 and len(out.cards) == 1, "and reviewing goes on in Anki's order")
    tree = col.sched.deck_due_tree()
    check(col.decks.find_deck_in_tree(tree, alpha) is not None, "the deck list too")
    session.close()
    patch.state.on_failure = None
    patch.uninstall()
    col.close()

    models_and_their_place(untouched, info)
    single_deck()
    filtered_deck_answers()
    searches_and_filtered_decks()
    reviewer_and_deck_list(for_reviewer, info)
    fsrs_tools_in_deck_options(untouched, info)
    curve_when_answering(untouched, info)
    without_rwkv_instant(untouched, info)
    load_balancer_counts(untouched)
    faster_paths_same(untouched)
    fsrs_beside_the_model(untouched, info)
    engine_protocol(untouched)
    engine_predict_fields(untouched)
    card_info(untouched, info)
    rescheduling_with_curve(untouched, info)
    workload_simulations(untouched, info)
    undo_by_the_engine(untouched, info)
    start_with_the_log_read_meanwhile(untouched, info)
    statistics(untouched, info)
    tests_clean_up()
    package()
    TIDY()  # (the collections, model states and engines: some 150 MB)
    print(f"ok: {checks} checks")


def reviewer_and_deck_list(path: str, info: dict) -> None:
    """(WP7) What the fork adds to the reviewer and the deck list, and the
    settings that go with it: R2 and P1 (the fuzz beside an interval), R3 (the
    timebox), R4 (what the daily limits cut), F14 (the load balancer as a
    switch), F11 (leeches only when young again)."""
    import subprocess

    alpha, one, gamma = (info["decks"][name] for name in ("Alpha", "Alpha::one", "Gamma"))
    plain, steps = info["presets"]["plain"], info["presets"]["steps"]

    # --- R2: the interval without fuzz, worked out again -------------------------------------
    # Where Anki applies no fuzz (ANKI_TEST_MODE), every interval is the one without it: 0 for each
    unfuzzed = os.path.join(WORK, "unfuzzed.anki2")
    shutil.copy(path, unfuzzed)
    ran = subprocess.run([sys.executable, os.path.join(HERE, "unfuzzed.py"), WORK, unfuzzed], env=dict(os.environ, ANKI_TEST_MODE="1"), capture_output=True, text=True, timeout=600)
    check(ran.returncode == 0, f"the check without fuzz ran ({ran.stderr[-500:]})")
    found = json.loads(ran.stdout)
    kinds = set(found["seen"])
    for want in ("fsrs review hard", "fsrs review good", "fsrs review easy", "fsrs review again", "fsrs new good", "fsrs relearning good", "sm2 review again", "sm2 review hard", "sm2 review good", "sm2 review easy", "sm2 new good", "sm2 new easy", "sm2 relearning good"):
        check(want in kinds, f"the fuzz is worked out for {want}")
    seen = sum(found["seen"].values())
    check(not found["wrong"], f"without Anki's fuzz, every interval it makes is the one worked out without fuzz: {seen} answers, up to {found['days']} days ({found['wrong'][:3]})")
    check(sum(found["unknown"].values()) <= 2 and set(found["unknown"]) <= {"fsrs relearning easy", "fsrs learning easy", "fsrs new easy"}, f"and it is known for all but Easy on a card in steps, where Good's fuzz can decide it ({found['unknown']})")
    os.remove(unfuzzed)
    check(fuzz.label(2) == " (+2d)" and fuzz.label(-1) == " (-1d)" and fuzz.label(0) == "" and fuzz.label(None) == "", "the fork's text beside an interval: \"4d (+1d)\", \"5d (-1d)\", nothing for none")

    col = Collection(path)
    session = Session(col, os.path.join(WORK, "reviewer-state"), EXACT)
    session.start()
    patch.install(lambda: session)
    col.decks.select(alpha)
    # with Anki's fuzz: each review's fuzz within Anki's range, and days less fuzz the interval without it
    moved, inside = 0, True
    for cid in col.db.list("select id from cards where did = ? and type = 2 and queue = 2 limit 80", one):
        states = col._backend.get_scheduling_states(cid)
        target, conf = patch._target_and_preset(col, session, col._backend.get_card(cid))
        found = fuzz.deltas(states, conf, target, True)
        for name, delta in zip(fuzz.BUTTONS[1:], found[1:]):
            days = fuzz.review_of(getattr(states, name)).scheduled_days
            inside = inside and delta is not None and abs(delta) <= fuzz.fuzz_span(days - delta) + 1
            moved += bool(delta)
    check(inside and moved > 80, f"with Anki's fuzz each passed review's delta is known and within Anki's range ({moved} of 240 moved)")
    # the states the add-on makes itself ("Skip learning/relearning queues"): the fuzz it applied
    settings.write_collection(col, same_day=True, skip_learning_queues=True)
    session.settings_changed()
    model = col.models.by_name("Basic")
    note = col.new_note(model)
    note["Front"], note["Back"] = "fuzz of a new card", "a"
    col.add_note(note, alpha)
    queued = QueuedCards()
    entry = queued.cards.add()
    entry.card.CopyFrom(col._backend.get_card(note.cards()[0].id))
    entry.queue = QueuedCards.NEW
    entry.states.CopyFrom(col._backend.get_scheduling_states(entry.card.id))
    patch._adjust_states(col, session, entry)
    known = patch.state.fuzz.get(int(entry.card.id))
    target, conf = patch._target_and_preset(col, session, entry.card)
    found = fuzz.deltas(entry.states, conf, target, True, known)
    graduated = [fuzz.review_of(getattr(entry.states, name)).scheduled_days for name in fuzz.BUTTONS]
    check(known is not None and set(known) == set(fuzz.BUTTONS) and found == [known[name][1] for name in fuzz.BUTTONS] and [known[name][0] for name in fuzz.BUTTONS] == graduated, f"a new card the add-on graduates at once: the fuzz the add-on applied is shown ({found}, {graduated})")
    entry.states.good.normal.review.scheduled_days += 50
    check(fuzz.deltas(entry.states, conf, target, True, known)[2] is None, "and none where something changed the state after the add-on")
    col.remove_notes([note.id])
    settings.write_collection(col, same_day=True, skip_learning_queues=False)
    session.settings_changed()

    # --- P1: the preference, where the fork keeps it -----------------------------------------
    check(not settings.show_fuzz_delta(col) and col.get_config(settings.SHOW_FUZZ_DELTA, None) is None, "Show fuzz delta: off in a collection that never met the fork, and no key for it")
    before = col.undo_status().last_step
    settings.write_show_fuzz_delta(col, True, before)
    check(settings.show_fuzz_delta(col) and col.get_config("showFuzzDeltaAboveAnswerButtons") is True and col.undo_status().undo == "Preferences", "turned on: the fork's key, in an undo step of the preferences")
    check(settings.write_show_fuzz_delta(col, True) is None, "nothing written when it does not change")
    col.undo()
    check(not settings.show_fuzz_delta(col), "undo takes it back")

    # --- R3: the timebox ----------------------------------------------------------------------
    bottom = """
<center id=outer>
<table id=innertable width=100% cellspacing=0 cellpadding=0>
<tr>
<td align=start valign=top class=stat>
<button title="Shortcut key: E" onclick="pycmd('edit');">Edit</button></td>
<td align=center valign=top id=middle>
</td>
</tr>
</table>
</center>
"""
    drawn = timebox.bottom_bar(bottom, 600)
    check('Edit<span id=timebox-summary class=stattxt></span></button></td>' in drawn and "</table>\n<div id=timebox-progress><div></div></div>\n</center>" in drawn and "setTimeboxProgress" in drawn, "the reviewer's bottom bar gets the fork's summary in the Edit button and its bar under the buttons")
    check("<div id=timebox-progress hidden>" in timebox.bottom_bar(bottom, 0), "hidden without a timebox")
    col.set_config("timeLim", 0)
    check(timebox.standing(col) == (0, 0, 0), "no timebox: nothing to show")
    col.set_config("timeLim", 600)
    col.startTimebox()
    col._startTime -= 42
    col._startReps = col.sched.reps - 3
    check(timebox.standing(col) == (42, 600, 3) and timebox.call(col).endswith("setTimeboxProgress(42, 600, 3); }"), f"a timebox at work: seconds, length, answers ({timebox.standing(col)})")
    col.set_config("timeLim", 0)

    # --- R4: daily limits cap review counts and render "M (/N)" as in the fork ----------------
    out = col.sched.get_queued_cards()
    free = out.review_count
    check(free > 6 and session.due_uncapped_raw == free and session.due_count == free and patch.state.shown == (free, free), f"no limit reached: the count is all that is due ({free})")
    done = col.decks.get(alpha)["revToday"][1] if col.decks.get(alpha)["revToday"][0] == col.sched.today else 0
    conf = col.decks.get_config(plain)
    conf["rev"]["perDay"] = done + 4
    col.decks.update_config(conf)
    session.settings_changed()
    out = col.sched.get_queued_cards()
    check(out.review_count == 4 and session.due_count == 4 and session.due_uncapped_raw == free and patch.state.shown == (4, free), f"a daily limit: the queue and reviewer show the capped count with the uncapped total ({out.review_count}, {patch.state.shown})")
    tree = col.sched.deck_due_tree()
    node = col.decks.find_deck_in_tree(tree, alpha)
    check(node.review_count == 4 and patch.state.uncapped == (alpha, free) and patch.state.uncapped_by_deck[alpha] == free, f"the deck list: the selected deck's count is capped at 4, uncapped {free} ({node.review_count}, {patch.state.uncapped})")
    sub = col.decks.find_deck_in_tree(tree, one)
    sub_uncapped = patch.state.uncapped_by_deck[one]
    check(sub.review_count == min(sub_uncapped, session.decks()[one].left) and sub_uncapped > 0, f"a subdeck: capped by its own limit, with uncapped total ({sub.review_count}, {sub_uncapped})")
    # Review count display when capped: default shows actual due count N directly
    # (with tooltip); split_limit=True restores the fork's M (/N) format.
    check(settings.show_review_limit_split(col) is False, "review limit split display is off by default")
    before_split = col.undo_status().last_step
    settings.write_show_review_limit_split(col, True, before_split)
    check(settings.show_review_limit_split(col) is True, "review limit split preference can be turned on")
    col.undo()
    check(settings.show_review_limit_split(col) is False, "and undone")
    row_capped = "<tr class='deck' id='%d' onclick=''><td class=decktd colspan=5>x</td><td align=end><span class=\"new-count\">2</span></td><td align=end><span class=\"zero-count\">0</span></td><td align=end><span class=\"review-count\">4</span></td><td align=center class=opts></td></tr>" % alpha
    expected_tip = limits.tooltip(free, 4)
    drawn_actual = limits.in_deck_list(row_capped, [alpha], {alpha: 4}, {alpha: free})
    check(
        f'<span title="{expected_tip}" id="deck-{alpha}-review-count" class="review-count">{free}</span></td>' in drawn_actual
        and "review-limit" not in drawn_actual
        and "(/" not in drawn_actual
        and f'id="deck-{alpha}-new-count"' in drawn_actual,
        f"by default a capped deck shows the actual due count N directly with tooltip ({drawn_actual})",
    )
    row_zero = row_capped.replace('<span class="review-count">4</span>', '<span class="zero-count">0</span>')
    drawn_zero = limits.in_deck_list(row_zero, [alpha], {alpha: 0}, {alpha: free})
    check(f'>{0}</span>' in drawn_zero and limits.tooltip(free, 0) in drawn_zero and "review-limit" not in drawn_zero, f"when the daily limit is exhausted, actual-count mode keeps 0 with tooltip ({drawn_zero})")
    drawn_split = limits.in_deck_list(row_capped, [alpha], {alpha: 4}, {alpha: free}, split_limit=True)
    check(
        f'<span id="deck-{alpha}-review-count" class="review-count">4</span><span id="deck-{alpha}-review-limit" class="review-limit" title="{expected_tip}"> (/{free})</span></td>' in drawn_split,
        f"with split_limit=True a capped deck shows the fork's M (/N) with tooltip ({drawn_split})",
    )
    ov_html = "<table><tr><td>To review:</td><td><b><span class=review-count>4</span></b></td></tr></table>"
    check(f'<span class=review-count title="{expected_tip}">{free}</span>' in limits.in_overview(ov_html, 4, free), "overview shows actual due count by default")
    check(f'<span class=review-count>4</span><span class=review-limit title="{expected_tip}"> (/{free})</span>' in limits.in_overview(ov_html, 4, free, split_limit=True), "overview shows M (/N) when split_limit=True")
    drawn_uncapped = limits.in_deck_list(row_capped, [alpha], {alpha: free}, {alpha: free}, split_limit=True)
    check("review-limit" not in drawn_uncapped and "(/" not in drawn_uncapped, "without a limit reducing the count, no (/N) label is added")
    drawn_pending = limits.in_deck_list(row_capped, [alpha], {alpha: 4}, {alpha: free}, {alpha}, split_limit=True)
    check("review-limit" not in drawn_pending, "while pending, no (/N) label is added")
    # new_count capped by RWKV review limit when newCardsIgnoreReviewLimit is off
    col.set_config("newCardsIgnoreReviewLimit", False)
    session.settings_changed()
    tree_cap_new = col.sched.deck_due_tree()
    node_cap_new = col.decks.find_deck_in_tree(tree_cap_new, alpha)
    out_cap_new = col.sched.get_queued_cards()
    check(node_cap_new.new_count == 0 and out_cap_new.new_count == 0, f"when RWKV reviews fill the review limit and newCardsIgnoreReviewLimit is off, new_count is 0 ({node_cap_new.new_count}, {out_cap_new.new_count})")
    conf = col.decks.get_config(plain)
    conf["rev"]["perDay"] = 9999
    col.decks.update_config(conf)
    session.settings_changed()
    # deck_due_tree does not bury siblings, matching Overview's buried_review = tree.review_count - queued.review_count
    conf = col.decks.get_config(plain)
    prev_bury = conf["rev"].get("bury", False)
    conf["rev"]["bury"] = True
    col.decks.update_config(conf)
    session.settings_changed()
    tree_bury = col.sched.deck_due_tree()
    node_bury = col.decks.find_deck_in_tree(tree_bury, alpha)
    out_bury = col.sched.get_queued_cards()
    check(node_bury.review_count >= out_bury.review_count and node_bury.review_count == session.due_uncapped_raw, f"deck_due_tree stays unburied so Overview buried count matches fork ({node_bury.review_count}, {out_bury.review_count})")
    conf["rev"]["bury"] = prev_bury
    col.decks.update_config(conf)
    session.settings_changed()
    # where the reviewer has Anki's own queue: Anki's count, as it is
    col.decks.select(gamma)
    out = col.sched.get_queued_cards()
    check(patch.state.shown is None, "a deck with RWKV-Instant off: Anki's own queue and count")
    col.decks.select(alpha)

    # --- the score snapshot for statistics (Search Stats Extended's "FSRS vs RWKV current") ---
    from rwkv_review import scheduler_api

    scheduler_api.configure(get_session=lambda: session, get_col=lambda mw: col, get_pending=lambda: None)
    check(scheduler_api.prepare_stats_retrievability_scores(None, "cid:1").value == "ready", "the model is ready to score cards for the statistics")
    token = scheduler_api._capture_reviewer_backend_prediction_state_token(None)
    sample = [cid for cid, card in session.cards.items() if card.on][:40]
    got = scheduler_api._rwkv_stats_graph_scores_for_search(reviewer=None, search="cid:" + ",".join(map(str, sample)), state_token=token)
    direct = session.engine.query(sample, int(time.time() * 1000))
    check(token is not None and got is not None and len(got.scores) == len(sample) and all(abs(p - direct[cid]) < 1e-3 for cid, p in got.scores), f"the recall now of the cards asked for, as the engine has it ({len(got.scores) if got else None} of {len(sample)})")
    check(scheduler_api._reviewer_backend_prediction_state_token_is_current(token), "and the snapshot is current")
    check(scheduler_api._rwkv_stats_graph_scores_for_search(search="deck:Alpha", state_token=token) is None, "only the card ids the statistics send are taken")
    top = col.sched.get_queued_cards().cards[0]
    answer(col, top, CardAnswer.GOOD)
    col.sched.get_queued_cards()
    check(not scheduler_api._reviewer_backend_prediction_state_token_is_current(token) and scheduler_api._rwkv_stats_graph_scores_for_search(search="cid:" + str(sample[0]), state_token=token) is None, "after an answer the snapshot before it is not current, and its scores are not given")
    scheduler_api.configure(get_session=lambda: None, get_col=lambda mw: None, get_pending=lambda: None)
    check(scheduler_api.prepare_stats_retrievability_scores(None, "").value == "unavailable" and scheduler_api._capture_reviewer_backend_prediction_state_token(None) is None, "without a model: unavailable")

    # --- F14: Anki's load balancer as the fork's switch ----------------------------------------
    check(settings.load_balancer_enabled(col) and col.get_config(settings.LOAD_BALANCER, None) is None, "the load balancer is on unless turned off, as in Anki")
    asked = dict(same_day=True, skip_learning_queues=False, respect_subdeck_minimums=False)
    check(not settings.deck_options_differ(col, alpha, **asked, load_balancer=True) and settings.deck_options_differ(col, alpha, **asked, load_balancer=False), "turning it off is a change to write; leaving it on is not")
    before = col.undo_status().last_step
    col.set_config("deckOptionsStandIn", 2, undoable=True)
    settings.write_deck_options(col, alpha, **asked, load_balancer=False, step_before=before)
    check(not col.load_balancer_enabled and col.get_config("loadBalancerEnabled") is False, "written with the page's save, under Anki's own key")
    col.undo()
    check(col.load_balancer_enabled and col.get_config("deckOptionsStandIn", None) is None, "in the undo step of the save")

    # --- F11: "Only mark if young again" ------------------------------------------------------
    conf = col.decks.get_config(steps)
    check(not settings.leech_only_if_young(col, conf) and not settings.presets_with_the_forks_field(col), "off unless set")
    settings.write_leech_only_if_young(col, steps, True)
    conf = col.decks.get_config(steps)
    check(conf["lapse"]["leechOnlyIfYoung"] is True and settings.leech_only_if_young(col, conf), "kept as the fork names it among the lapse settings")
    settings.write_leech_only_if_young(col, steps, False)
    check("leechOnlyIfYoung" not in col.decks.get_config(steps)["lapse"], "off is left out, as the fork leaves its default out")
    # a preset the fork saved with it on: its own field (66), which stock Anki does not know
    stored = bytes(col.db.scalar("select config from deck_config where id = ?", steps))
    col.db.execute("update deck_config set config = ? where id = ?", list(stored + bytes([0x90, 0x04, 0x01])), steps)
    conf = col.decks.get_config(steps)
    check(settings.leech_only_if_young(col, conf) and settings.presets_with_the_forks_field(col) == {steps: "with steps"}, "a preset the fork saved with it on is read as on")
    settings.write_same_day_limit(col, steps, False)  # any write of the add-on's own to that preset
    conf = col.decks.get_config(steps)
    check(conf["lapse"].get("leechOnlyIfYoung") is True and not settings.fork_leech_only_if_young(col, steps), "a save of the add-on's own keeps it, in the form Anki keeps (Anki drops the fork's field)")
    settings.write_leech_only_if_young(col, steps, False)

    def leech_case(preset_id, fsrs_on, lapse_mult, only_young):
        """A review card one lapse short of the leech threshold, answered Again in the reviewer."""
        col.set_config("fsrs", fsrs_on)
        conf = col.decks.get_config(preset_id)
        conf["lapse"]["leechFails"] = 3
        conf["lapse"]["leechAction"] = 0  # suspend
        conf["lapse"]["mult"] = lapse_mult
        conf["lapse"]["minInt"] = 1
        conf["lapse"]["delays"] = []
        col.decks.update_config(conf)
        settings.write_leech_only_if_young(col, preset_id, only_young)
        session.settings_changed()
        did = {plain: alpha, steps: info["decks"]["Beta"]}[preset_id]
        cid = col.db.scalar("select id from cards where did = ? and type = 2 and queue = 2 and ivl >= 60 and lapses < 2 and id not in (select cid from revlog where id > ?) order by ivl desc limit 1", did, (col.sched.day_cutoff - 86_400) * 1000)
        col.db.execute("update cards set lapses = 2 where id = ?", cid)
        col.decks.select(did)
        queued = QueuedCards()
        entry = queued.cards.add()
        entry.card.CopyFrom(col._backend.get_card(cid))
        entry.queue = QueuedCards.REVIEW
        entry.states.CopyFrom(col._backend.get_scheduling_states(cid))
        patch._adjust_states(col, session, entry)
        patch._drop_backend_queue(col)
        answer(col, entry, CardAnswer.AGAIN)
        card = col.get_card(cid)
        again = patch._review_after(entry.states.again)
        young = (again.memory_state.stability if fsrs_on else again.scheduled_days) < 21
        return card.queue == -1, card.note().has_tag("leech"), young, card.lapses

    check(leech_case(steps, False, 0.0, False)[:2] == (True, True), "at the threshold Anki marks a leech and suspends it")
    suspended, tagged, young, lapses = leech_case(steps, False, 0.5, True)
    check(not young and not suspended and not tagged and lapses == 3, f"with \"Only mark if young again\", without FSRS: an interval of 21 days or more after Again is not a leech, and the lapse is counted ({lapses})")
    suspended, tagged, young, _ = leech_case(steps, False, 0.0, True)
    check(young and suspended and tagged, "an interval under 21 days is")
    # with FSRS: by the stability Again leaves, as in the fork's own example (21.0 against 20.99)
    queued = QueuedCards()
    entry = queued.cards.add()
    cid = col.db.scalar("select id from cards where did = ? and type = 2 and queue = 2 limit 1", info["decks"]["Beta"])
    entry.card.CopyFrom(col._backend.get_card(cid))
    entry.states.current.normal.review.scheduled_days = 100
    entry.states.again.normal.review.leeched = True
    entry.states.again.normal.review.scheduled_days = 1
    marks = []
    settings.write_leech_only_if_young(col, steps, True)
    for stability in (21.0, 20.99):
        entry.states.again.normal.review.leeched = True
        entry.states.again.normal.review.memory_state.stability = stability
        patch._only_young_leeches(col, entry)
        marks.append(entry.states.again.normal.review.leeched)
    check(marks == [False, True], f"with FSRS: stability 21 after Again is not young, 20.99 is ({marks})")
    entry.states.again.normal.review.memory_state.stability = 30.0
    entry.states.again.normal.review.leeched = True
    settings.write_leech_only_if_young(col, steps, False)
    patch._only_young_leeches(col, entry)
    check(entry.states.again.normal.review.leeched, "the option off: Anki's mark stands")
    col.set_config("fsrs", True)
    # and without any preset using RWKV-Instant (no model running), the rule applies as well
    patch.uninstall()
    patch.install(lambda: None)
    settings.write_leech_only_if_young(col, steps, True)
    conf = col.decks.get_config(steps)
    conf["lapse"]["mult"] = 0.5
    col.decks.update_config(conf)
    col.set_config("fsrs", False)
    beta = info["decks"]["Beta"]
    cid = col.db.scalar("select id from cards where did = ? and type = 2 and queue = 2 and ivl >= 60 and lapses < 2 and due <= ? order by ivl desc limit 1", beta, col.sched.today)
    col.db.execute("update cards set lapses = 2 where id = ?", cid)
    col.decks.select(beta)
    col.sched.bury_cards([c for c in col.db.list("select id from cards where did = ? and queue = 2 and due <= ? and id != ?", beta, col.sched.today, cid)])
    out = col.sched.get_queued_cards()
    check(out.cards and out.cards[0].card.id == cid and not patch._review_after(out.cards[0].states.again).leeched, "without the model too: the state for Again carries no leech mark for a card that is not young")
    col.set_config("fsrs", True)
    session.close()
    patch.uninstall()
    patch.state.fuzz.clear()
    col.close()


def without_rwkv_instant(path: str, info: dict) -> None:
    """(F8, F9, S10, F11, C1) A collection where no preset uses RWKV-Instant:
    the add-on runs no session (the application starts none: nothing needs the
    model), and the fork's answering rules for every deck apply all the same, as
    they do with a session. Then RWKV-Curve alone, which does need the model:
    with it, and while it is not there (starting, or declined)."""
    work = os.path.join(WORK, "no-instant.anki2")
    shutil.copy(path, work)
    col = Collection(work)
    history.day0 = lambda col: synthetic.DAY0
    beta, gamma = info["decks"]["Beta"], info["decks"]["Gamma"]
    plain, steps, off = (info["presets"][name] for name in ("plain", "steps", "off"))
    for conf_id in (plain, steps, off):
        settings.write_preset(col, conf_id, enabled=False, min_other_answers=5, min_seconds=30, minimum_per_day=0)
    check(not settings.in_use(col.decks.all_config(), False), "no preset uses RWKV-Instant or RWKV-Curve: the model is not started (the fork does not load it either)")
    patch.install(lambda: None)  # what the add-on runs with then
    reviewed = lambda did: (col.decks.get(did)["revToday"][1] if col.decks.get(did)["revToday"][0] == col.sched.today else 0)  # noqa: E731

    # F8: "Skip learning/relearning queues with FSRS/RWKV"
    settings.write_collection(col, same_day=True, skip_learning_queues=True)
    col.decks.select(beta)  # a preset with a relearning step
    out = col.sched.get_queued_cards()
    stock = patch._original_queue(col.sched, fetch_limit=1, intraday_learning_only=False)
    check(bool(out.cards) and out.cards[0].card.id == stock.cards[0].card.id and stock.cards[0].states.again.normal.HasField("relearning"), "no session: Anki's own card, which Anki would send into a relearning step")
    check(out.cards[0].states.again.normal.HasField("review"), "no session: with the learning queues skipped a failed card stays a review card, as with a session (F8)")
    lapses = out.cards[0].card.lapses
    first = out.cards[0].card.id
    answer(col, out.cards[0], CardAnswer.AGAIN)
    check(col.db.first("select type, queue, lapses from cards where id = ?", first) == [2, 2, lapses + 1], "answered Again: a review card, with one lapse more")
    note = col.new_note(col.models.by_name("Basic"))
    note["Front"], note["Back"] = "no session, no steps", "x"
    col.add_note(note, beta)
    fresh = note.card_ids()[0]
    conf = col.decks.get_config(steps)
    conf["newMix"] = settings.BEFORE_REVIEWS
    col.decks.update_config(conf)
    out = col.sched.get_queued_cards()
    check(bool(out.cards) and out.cards[0].card.id == fresh, "the new card comes first")
    kinds = ["review" if getattr(out.cards[0].states, name).normal.HasField("review") else "other" for name in ("again", "hard", "good", "easy")]
    days = [getattr(out.cards[0].states, name).normal.review.scheduled_days for name in ("again", "hard", "good", "easy")]
    check(kinds == ["review"] * 4 and days[0] >= 1 and all(b > a for a, b in zip(days, days[1:])), f"no session: every answer makes a new card a review card, each a day longer than the one before ({kinds}, {days})")
    answer(col, out.cards[0], CardAnswer.GOOD)
    check(tuple(col.db.first("select type, queue, ivl from cards where id = ?", fresh)) == (2, 2, days[2]), "answered Good, it is a review card with that interval")
    settings.write_collection(col, same_day=True, skip_learning_queues=False)

    # F9 and S10: a second Again the same day adds no lapse; with "Same-day reviews ignore
    # review limit" such a repeat is not counted as a review of the day
    solo = col.decks.id("Beta::Solo")
    deck = col.decks.get(solo)
    deck["conf"] = steps
    col.decks.save(deck)
    settings.write_same_day_limit(col, steps, True)
    card_id = col.db.scalar("select id from cards where did = ? and type = 2 and queue = 2 and reps > 3 and id not in (?, ?) order by id limit 1", beta, first, fresh)
    col.set_deck([card_id], solo)
    col.decks.select(solo)
    out = col.sched.get_queued_cards()
    check(bool(out.cards) and out.cards[0].card.id == card_id, "the card alone in its deck")
    lapses = out.cards[0].card.lapses
    counted = reviewed(solo)
    answer(col, out.cards[0], CardAnswer.AGAIN)
    check(col.db.scalar("select lapses from cards where id = ?", card_id) == lapses + 1 and reviewed(solo) == counted + 1, "the first Again of the day adds a lapse and is counted")
    col.sched.set_due_date([card_id], "0")  # a review card again, due today, answered today
    out = col.sched.get_queued_cards()
    check(bool(out.cards) and out.cards[0].card.id == card_id and out.cards[0].card.queue == 2, "shown again the same day, as a review card")
    stock = col._backend.get_scheduling_states(card_id)
    check(stock.again.normal.relearning.review.lapses == lapses + 2, "Anki would count a second lapse")
    check(out.cards[0].states.again.normal.relearning.review.lapses == lapses + 1, "no session: the state for a second Again the same day adds none (F9)")
    counted, parent_counted = reviewed(solo), reviewed(beta)
    answer(col, out.cards[0], CardAnswer.AGAIN)
    check(col.db.scalar("select lapses from cards where id = ?", card_id) == lapses + 1, "answered: no lapse more, as with a session")
    check(reviewed(solo) == counted and reviewed(beta) == parent_counted, "no session: a repeat of the day is not counted as a review of the day, in its deck or the deck above, as with a session (S10)")
    check(col.undo_status().undo == col.tr.actions_answer_card(), "and that is one undo step with its answer")
    col.undo()
    check(col.db.first("select queue, lapses from cards where id = ?", card_id) == [2, lapses + 1] and reviewed(solo) == counted and reviewed(beta) == parent_counted, "which undo takes back whole")
    settings.write_same_day_limit(col, steps, False)

    # RWKV-Curve alone: the model is needed, and runs (the fork's question first, as in the fork)
    settings.write_preset(col, steps, enabled=False, curve=True, min_other_answers=5, min_seconds=30, minimum_per_day=0)
    check(settings.in_use(col.decks.all_config(), False) and models.for_session(col, {}, {})[0] == "sm118" and models.for_session(col, {}, {})[2] is None, "RWKV-Curve alone: the model runs, Small's two-head model alone")
    told = []
    patch.state.curve_unavailable = lambda: told.append(1)
    patch.state.curve_told = False
    col.decks.select(beta)
    out = col.sched.get_queued_cards()  # while it is not there yet (starting; or the build declined)
    check(bool(out.cards) and told == [1], "RWKV-Curve while the model is not there: Anki's states, and the user is told")
    settings.write_collection(col, same_day=True, skip_learning_queues=True)
    out = col.sched.get_queued_cards()
    check(out.cards[0].states.again.normal.HasField("review"), "and the answering rules apply meanwhile (F8)")
    session = Session(col, os.path.join(WORK, "no-instant-state"), {**EXACT, "model": "sm118", "instant_model": None})
    session.start()
    patch.uninstall()
    patch.install(lambda: session)
    patch.state.curve_told = False
    patch.state.curve_seconds = []
    out = col.sched.get_queued_cards()
    stock = col._backend.get_scheduling_states(out.cards[0].card.id)
    check(session.ready and not session.active and bool(out.cards) and len(patch.state.curve_seconds) == 1 and told == [1], "with the model: the card's states are RWKV-Curve's (Anki's order: no preset uses RWKV-Instant)")
    check(out.cards[0].states.good != stock.good, "not Anki's own")
    col.decks.select(gamma)
    out = col.sched.get_queued_cards()
    check(bool(out.cards) and len(patch.state.curve_seconds) == 1 and out.cards[0].states.again.normal.HasField("review"), "a deck without RWKV-Curve: Anki's states, with the answering rules (F8)")
    settings.write_collection(col, same_day=True, skip_learning_queues=False)
    session.close()
    patch.state.curve_unavailable = None
    patch.uninstall()
    col.close()


class BalancerCountedInFull:
    """RWKV-Curve's load balancer as it was until the counts were taken through
    Anki's indexes: every card due on the coming days read from the whole cards
    table for each card shown (some 140 ms a card on 50,000 cards). Kept as the
    reference the counts are checked against."""

    def __init__(self, col):
        today = int(col.sched.today)
        self.next_day_at = int(col.sched.day_cutoff)
        configs = {int(conf["id"]): conf for conf in col.decks.all_config()}
        days = max((fuzz.fuzz_bounds(float(curve.MAX_LOAD_BALANCE_INTERVAL), 1, int(conf.get("rev", {}).get("maxIvl", 36500)))[1] + 1 for conf in configs.values()), default=curve.MAX_LOAD_BALANCE_INTERVAL + 1)
        did_to_conf = {int(deck["id"]): int(deck.get("conf", 1)) for deck in col.decks.all() if not deck.get("dyn")}
        self.days = {}
        for cid, nid, did, due in col.db.all("select id, nid, did, due from cards where due >= ? and due < ?", today, today + days):
            conf = did_to_conf.get(int(did))
            if conf is None:
                continue
            self.days.setdefault(conf, [[] for _ in range(days)])[int(due) - today].append((int(cid), int(nid)))
        self.easy_days = {conf_id: ([float(p) for p in conf.get("easyDaysPercentages") or []] if len(conf.get("easyDaysPercentages") or []) == 7 else [1.0] * 7) for conf_id, conf in configs.items()}

    def find_interval(self, interval, minimum, maximum, conf_id, seed, note_id):
        if interval > curve.MAX_LOAD_BALANCE_INTERVAL or minimum > curve.MAX_LOAD_BALANCE_INTERVAL:
            return None
        before, after = fuzz.fuzz_bounds(interval, minimum, maximum)
        days, easy = self.days.get(conf_id), self.easy_days.get(conf_id)
        if days is None or easy is None:
            return None
        counts = [len(days[i]) for i in range(before, after + 1)]
        weekdays = [curve.datetime.datetime.fromtimestamp(self.next_day_at + (i + before - 1) * 86_400).weekday() for i in range(len(counts))]
        easy_mods = curve._easy_days_modifiers(easy, weekdays, counts)
        sibling = [1.0] * len(counts)
        if note_id is not None:
            sibling_days = {i for per_day in self.days.values() for i, day in enumerate(per_day) if any(nid == note_id for _, nid in day)}
            for day in sorted(sibling_days):
                for step, value in zip(range(-5, 6), (1.0, 0.8, 0.6, 0.4, 0.2, 0.000001, 0.2, 0.4, 0.6, 0.8, 1.0)):
                    if 0 <= day + step - before < len(sibling):
                        sibling[day + step - before] = curve.f32(sibling[day + step - before] * curve.f32(value))
        weights = []
        for index, count in enumerate(counts):
            target = index + before
            if count == 0:
                weights.append(1.0)
                continue
            base = curve.f32(1.0 / curve.f32(target)) if target else curve.math.inf
            weights.append(curve.f32(curve.f32(curve.f32(curve.f32(curve.f32(1.0 / curve.f32(count)) ** curve.COUNT_POWER) * curve.f32(base * curve.f32(base * base))) * sibling[index]) * easy_mods[index]))
        if seed is None:
            return None
        chosen = curve.weighted_index(weights, seed)
        return None if chosen is None else before + chosen


def load_balancer_counts(path: str) -> None:
    """(C5) RWKV-Curve's load balancer counts the days it needs through Anki's
    indexes, for each card shown, and chooses what it chose when it counted
    every card due on the coming days: on many cards and days, with Easy Days,
    a small maximum interval, siblings in two presets, a filtered deck, and
    suspended, buried and new cards whose due numbers fall on those days."""
    import types

    work = os.path.join(WORK, "balancer.anki2")
    shutil.copy(path, work)
    col = Collection(work)
    today = col.sched.today
    rng = random.Random(11)
    confs = {conf["name"]: conf for conf in col.decks.all_config()}
    confs["no steps"]["easyDaysPercentages"] = [1.0, 0.5, 1.0, 0.0, 1.0, 0.5, 1.0]
    confs["with steps"]["rev"]["maxIvl"] = 40
    for conf in confs.values():
        col.decks.update_config(conf)
    # due on the coming days, as in a collection in use (the made-up one is mostly overdue)
    reviews = col.db.list("select id from cards where queue = 2 order by id")
    col.db.executemany("update cards set due = ? where id = ?", [(today + min(int(rng.expovariate(1 / 40)), 400) - 2, cid) for cid in reviews])
    reversed_ = col.models.by_name("Basic (and reversed card)")
    homes = [col.decks.id(name) for name in ("Alpha::one", "Beta", "Gamma")]
    for index in range(150):
        note = col.new_note(reversed_)
        note["Front"], note["Back"] = f"both ways {index}", "x"
        col.add_note(note, homes[index % 3])
        first, second = note.card_ids()
        col.set_deck([second], homes[(index + 1) % 3])  # siblings in two presets
        col.db.execute("update cards set type = 2, queue = 2, ivl = 5, due = ? where id = ?", today + rng.randint(0, 30), first)
        col.db.execute("update cards set type = 2, queue = ?, ivl = 5, due = ? where id = ?", rng.choice((2, 2, -1, -2, -3)), today + rng.randint(0, 30), second)
    col.db.executemany("update cards set due = ? where id = ?", [(today + rng.randint(0, 60), cid) for cid in col.db.list("select id from cards where queue = 0 limit 30")])
    filtered = col.sched.get_or_create_filtered_deck(0)
    filtered.name = "Some reviews"
    filtered.config.search_terms[0].search = "deck:Gamma prop:due>=0"
    filtered.config.search_terms[0].limit = 40
    col.sched.add_or_update_filtered_deck(filtered)
    col.close()
    col = Collection(work)
    check(col.db.scalar("select count() from cards where odid != 0") > 20, "a filtered deck holds some of the cards due")

    class Recorded:
        def __init__(self, db):
            self.db, self.asked = db, []

        def scalar(self, sql, *args):
            self.asked.append((sql, args))
            return self.db.scalar(sql, *args)

        def all(self, sql, *args):
            self.asked.append((sql, args))
            return self.db.all(sql, *args)

    def on_day(offset, db=None):
        return types.SimpleNamespace(db=db or col.db, decks=col.decks, sched=types.SimpleNamespace(today=today + offset, day_cutoff=col.sched.day_cutoff + offset * 86_400))

    homes_of = {int(deck["id"]): int(deck.get("conf", 1)) for deck in col.decks.all() if not deck.get("dyn")}
    cards = col.db.all("select id, nid, case when odid != 0 then odid else did end, reps from cards where queue in (2, -1, -2, -3) order by id")
    picked = cards[::9] + [row for row in cards if col.db.scalar("select count() from cards where nid = ?", row[1]) > 1][:80]
    same = total = chosen = 0
    differ = []
    for offset in range(0, 40, 4):
        counted, recorded = BalancerCountedInFull(on_day(offset)), Recorded(col.db)
        indexed = curve.LoadBalancer(on_day(offset, recorded))
        for cid, nid, home, reps in picked[offset * 4 : offset * 4 + 120]:
            conf = homes_of.get(int(home), 1)
            seed = curve.fuzz_seed(cid, reps) or cid + reps  # (ANKI_TEST_MODE: no fuzz seed; a seed all the same)
            maximum = int(col.decks.get_config(conf)["rev"]["maxIvl"])
            for interval in (1.0, 2.6, 3.0, 4.4, 7.5, 13.0, 21.7, 38.0, 64.2, 89.9, 90.5):
                for minimum in (1, 4):
                    for note in (None, nid):
                        want = counted.find_interval(interval, minimum, maximum, conf, seed, note)
                        got = indexed.find_interval(interval, minimum, maximum, conf, seed, note)
                        total += 1
                        same += want == got
                        chosen += want is not None
                        if want != got and len(differ) < 3:
                            differ.append((offset, cid, interval, minimum, note, want, got))
        if offset == 0:
            plans = [" ".join(str(row[3]) for row in col.db.all("explain query plan " + sql, *args)) for sql, args in recorded.asked]
            check(plans and not any("SCAN cards" in plan for plan in plans), f"the counts are taken through Anki's indexes, not a scan of the cards table ({sorted(set(plans))[:3]})")
    check(same == total and chosen > total // 3, f"the load balancer chooses what it chose when it counted every card due on the coming days: {same} of {total} ({chosen} balanced; {differ})")
    col.close()


class OnDay:
    """A collection seen on another day: `sched.today` and `day_cutoff` moved
    on by `offset` days, everything else the collection's own."""

    def __init__(self, col, offset):
        self._col = col
        self.sched = types.SimpleNamespace(today=col.sched.today + offset, day_cutoff=col.sched.day_cutoff + offset * 86_400)

    def __getattr__(self, name):
        return getattr(self._col, name)


def deck_list_rows(tree, current: int, collapsed=()) -> str:
    """A deck list's rows as Anki 26.09 writes them (aqt/deckbrowser.py, `_render_deck_node`)."""
    import html as html_

    def node_html(node):
        klass = "deck current" if node.deck_id == current else "deck"
        out = "<tr class='%s' id='%d' onclick='if(event.shiftKey) return pycmd(\"select:%d\")'>" % (klass, node.deck_id, node.deck_id)
        collapse = "<a class=collapse href=# onclick='return pycmd(\"collapse:%d\")'>%s</a>" % (node.deck_id, "+" if node.deck_id in collapsed else "−") if node.children else "<span class=collapse></span>"
        out += """

        <td class=decktd colspan=5>%s%s<a class="deck %s"
        href=# onclick="return pycmd('open:%d')">%s</a></td>""" % ("&nbsp;" * 6 * (node.level - 1), collapse, "filtered" if node.filtered else "", node.deck_id, html_.escape(node.name))

        def coloured(count, klass):
            return f'<span class="{"zero-count" if not count else klass}">{count}</span>'

        out += ("<td align=end>%s</td>" * 3) % (coloured(node.new_count, "new-count"), coloured(node.learn_count, "learn-count"), coloured(node.review_count, "review-count"))
        out += "<td align=center class=opts><a onclick='return pycmd(\"opts:%d\");'><img src='/_anki/imgs/gears.svg' class=gears></a></td></tr>" % node.deck_id
        if node.deck_id not in collapsed:
            for child in node.children:
                out += node_html(child)
        return out

    return "".join(node_html(child) for child in tree.children)


def faster_paths_same(path: str) -> None:
    """(P1) The paths made faster give what they gave before: the session's
    queue (`_queue`: the card shown, the counts, the order of the reviews),
    the decks' limits and settings it reads (`decks`), the deck list's counts
    (`due_by_deck`), and what the deck list's page gets (" (/N)", "…" and the
    decks they are for). Each against the code as it was (test/reference.py),
    on the same state: many decks selected, every review order, limits, waits,
    siblings, minimums, answers of the day, predictions missing or not a
    number, cards in a filtered deck and in learning steps of days, other
    days, and pages of other shapes."""
    import dataclasses

    import reference

    work = os.path.join(WORK, "faster.anki2")
    shutil.copy(path, work)
    col = Collection(work)
    rng = random.Random(27)
    today = col.sched.today
    confs = {conf["name"]: conf for conf in col.decks.all_config()}
    # more decks, at more levels, with limits and presets of their own; siblings; cards in learning steps of days
    for name in ("Alpha::one::deep", "Alpha::one::deep::deeper", "Alpha::two::low", "Beta::b1", "Beta::b2", "Delta", "Delta::d1", "Delta::d1::d2"):
        col.decks.id(name)
    homes = {deck["name"]: int(deck["id"]) for deck in col.decks.all()}
    moved = col.db.list("select id from cards where queue = 2 order by id")
    targets = [homes[name] for name in ("Alpha::one::deep", "Alpha::one::deep::deeper", "Alpha::two::low", "Beta::b1", "Beta::b2", "Delta", "Delta::d1", "Delta::d1::d2")]
    col.db.executemany("update cards set did = ? where id = ?", [(rng.choice(targets), cid) for cid in moved[::4]])
    buried = col.decks.add_config("burying", clone_from=confs["no steps"])
    buried["rev"]["bury"] = True
    buried["buryInterdayLearning"] = True
    col.decks.update_config(buried)
    for name, conf in (("Delta", buried), ("Delta::d1", confs["with steps"]), ("Delta::d1::d2", buried), ("Beta::b2", buried)):
        deck = col.decks.get(homes[name])
        deck["conf"] = conf["id"]
        col.decks.save(deck)
    reversed_ = col.models.by_name("Basic (and reversed card)")
    for index in range(60):
        note = col.new_note(reversed_)
        note["Front"], note["Back"] = f"two ways {index}", "x"
        col.add_note(note, homes[("Delta", "Delta::d1::d2", "Beta::b2", "Alpha::one")[index % 4]])
        first, second = note.card_ids()
        col.db.execute("update cards set type = 2, queue = 2, ivl = 5, due = ? where id = ?", today - rng.randint(0, 9), first)
        col.db.execute("update cards set type = ?, queue = ?, ivl = 3, due = ? where id = ?", *((1, 3, today - rng.randint(0, 2)) if index % 3 else (2, 2, today - 1)), second)
    for cid in col.db.list("select id from cards where queue = 0 limit 25"):
        col.db.execute("update cards set type = 1, queue = 3, due = ? where id = ?", today - rng.randint(0, 3), cid)
    for name, limit in (("Alpha::one", 40), ("Alpha::two::low", 3), ("Delta::d1", 7)):
        deck = col.decks.get(homes[name])
        deck["reviewLimit"] = limit
        col.decks.save(deck)
    deck = col.decks.get(homes["Beta::b1"])
    deck["desiredRetention"] = 0.8
    col.decks.save(deck)
    col.close()
    col = Collection(work)
    turn_on(col, col.decks.config_dict_for_deck_id(homes["Beta"])["id"])
    filtered = col.sched.get_or_create_filtered_deck(0)
    filtered.name = "Some reviews"
    filtered.config.search_terms[0].search = "deck:Alpha::one is:review"
    filtered.config.search_terms[0].limit = 60
    filtered.config.reschedule = True
    homes["Some reviews"] = int(col.sched.add_or_update_filtered_deck(filtered).id)
    check(col.db.scalar("select count() from cards where odid != 0") > 20 and col.db.scalar("select count() from cards where queue = 3") > 40, "cards wait in a filtered deck and in learning steps of days")
    session = Session(col, os.path.join(WORK, "faster-state"), {"full_refresh_max_age_secs": 1 << 30})
    session.start()

    def shadow(on_col):
        return types.SimpleNamespace(last_id=session.last_id, col=on_col, config=session.config, _decks=None, new_today=None, _filtered_waiting=None, collection_settings=session.collection_settings)

    def same_decks(what: str, on_col=None) -> None:
        on_col = on_col or col
        session.col, session._decks = on_col, None
        try:
            mine = session.decks()
            theirs_of = shadow(on_col)
            theirs = reference.decks(theirs_of)
            check(mine == theirs and session.new_today == theirs_of.new_today, f"the decks read as before: {what} ({[did for did in theirs if mine.get(did) != theirs[did]][:3]})")
        finally:
            session.col, session._decks = col, None

    # --- (P1a) the decks: after answers, and after changes nobody was told of ---
    same_decks("at the start")
    alpha = homes["Alpha"]
    col.decks.select(alpha)
    patch.install(lambda: session)
    read_all = []
    every_deck = col.decks.all
    col.decks.all = lambda *args, **kwargs: (read_all.append(1), every_deck(*args, **kwargs))[1]
    try:
        for index in range(6):
            out = col.sched.get_queued_cards()
            answer(col, out.cards[0], (CardAnswer.AGAIN, CardAnswer.GOOD, CardAnswer.EASY)[index % 3])
            before = len(read_all)
            session.pick(alpha, list(col.decks.deck_and_child_ids(alpha)))
            check(len(read_all) == before, f"after an answer the decks are not all read again: only those whose rows changed (answer {index + 1})")
            same_decks(f"after answer {index + 1}")
    finally:
        del col.decks.all
    # the deck selected for a moment before a substituted answer is found once for the deck studied
    for _ in range(2):
        for _ in range(5):
            patch.state.last = None  # (Anki's own queue asked for, and so built: the answer drops it)
            out = col.sched.get_queued_cards()
            if patch.state.queue_built and out.cards[0].card.id != patch.state.top:
                break
            answer(col, out.cards[0], CardAnswer.GOOD)
        check(patch.state.queue_built and out.cards[0].card.id != patch.state.top, "a card other than the top of Anki's queue")
        answer(col, out.cards[0], CardAnswer.GOOD)
    check(patch.state.other_deck is not None and patch.state.other_deck[0] == alpha and patch.state.flips >= 2, "the other deck that drops Anki's queue is kept")
    patch.state.other_deck = (alpha, max(homes.values()) + 12345)  # one that is gone meanwhile does as well
    session.pick(alpha, list(col.decks.deck_and_child_ids(alpha)))
    session.wait_for_refresh()
    for _ in range(5):
        flips, rows = patch.state.flips, col.db.scalar("select count() from revlog")
        patch.state.last = None
        out = col.sched.get_queued_cards()
        shown, top, built = out.cards[0].card.id, patch.state.top, patch.state.queue_built
        if built and shown != top:
            break
        answer(col, out.cards[0], CardAnswer.GOOD)
    check(built and shown != top, f"a card other than the top of Anki's queue (shown {shown}, top {top}, built {built})")
    answer(col, out.cards[0], CardAnswer.GOOD)
    check(
        patch.state.flips == flips + 1 and col.db.scalar("select count() from revlog") == rows + 1 and col.decks.get_current_id() == alpha,
        f"a kept deck that is gone does as well: the answer is taken, the deck studied stays selected (flips {patch.state.flips}/{flips + 1}, rows {col.db.scalar('select count() from revlog')}/{rows + 1}, deck {col.decks.get_current_id()}/{alpha}, shown {shown}, top {top}, built {built})",
    )
    col.undo()
    check(col.db.scalar("select count() from revlog") == rows and col.sched.get_queued_cards().cards[0].card.id == shown, "and one undo takes the answer back")
    session.pick(alpha, list(col.decks.deck_and_child_ids(alpha)))
    changes = [
        ("a deck's limit", lambda: col.decks.save({**col.decks.get(homes["Alpha::two"]), "reviewLimit": 2})),
        ("a deck's limit for today", lambda: col.decks.save({**col.decks.get(homes["Alpha::two"]), "reviewLimitToday": {"limit": 1, "today": today}})),
        ("a deck's own retention", lambda: col.decks.save({**col.decks.get(homes["Delta::d1"]), "desiredRetention": 0.95})),
        ("another preset for a deck", lambda: col.decks.save({**col.decks.get(homes["Alpha::two::low"]), "conf": buried["id"]})),
        ("a preset's limit", lambda: col.decks.update_config({**col.decks.get_config(buried["id"]), "rev": {**col.decks.get_config(buried["id"])["rev"], "perDay": 11}})),
        ("a preset's RWKV settings", lambda: settings.write_preset(col, buried["id"], enabled=True, min_other_answers=2, min_seconds=7, minimum_per_day=30)),
        ("the minimums of subdecks", lambda: settings.write_subdeck_minimums(col, homes["Delta"], True, subdecks=True)),
        ("a deck renamed", lambda: col.decks.rename(homes["Beta::b2"], "Beta::b3")),
        ("a deck added", lambda: col.decks.id("Delta::d1::new")),
        ("a deck removed", lambda: col.decks.remove([homes["Alpha::two::low"]])),
        ("new cards studied", lambda: col.decks.save({**col.decks.get(homes["Alpha::one"]), "newToday": [today, 5]})),
        ("reviews of another day", lambda: col.decks.save({**col.decks.get(homes["Alpha::one"]), "revToday": [today - 1, 9]})),
    ]
    for what, change in changes:
        change()
        same_decks(what)
        same_decks(what + ", the day after", OnDay(col, 1))
    col.set_config("newCardsIgnoreReviewLimit", True)
    session.settings_changed()
    same_decks("new cards ignore the review limit")
    col.set_config("newCardsIgnoreReviewLimit", False)
    session.settings_changed()
    same_decks("and again not")
    session.settings_changed()

    # --- (P1b) the queue and the deck list's counts: many states, the same as before ---
    session.wait_for_refresh()  # (no update of the predictions comes in between from here on)
    homes = {deck["name"]: int(deck["id"]) for deck in col.decks.all()}
    decks = session.decks()
    chosen_decks = [did for name, did in homes.items() if not col.decks.get(did).get("dyn")]
    orders = [settings.ORDER_RECALL_UP, settings.ORDER_RECALL_DOWN, settings.ORDER_OVERDUENESS, *range(0, 7), settings.ORDER_RANDOM, settings.ORDER_ADDED, settings.ORDER_ADDED_DOWN]
    cards, scores, last_answer = dict(session.cards), dict(session.scores), dict(session.last_answer)
    ids = list(cards)
    now = time.time()
    outcomes = differ = heads = taken = cut = 0
    for scenario in range(240):
        offset = rng.choice((0, 0, 0, 1, 3, -1))
        on_col = OnDay(col, offset)
        day_start_ms = (on_col.sched.day_cutoff - 86_400) * 1000
        deck_id = rng.choice(chosen_decks)
        deck_ids = list(col.decks.deck_and_child_ids(deck_id))
        mine = {}
        for did, deck in decks.items():
            rules = dataclasses.replace(
                deck.preset,
                enabled=deck.preset.enabled if did != deck_id else True,
                review_order=rng.choice(orders) if rng.random() < 0.7 else deck.preset.review_order,
                minimum_per_day=rng.choice((0, 0, 0, 5, 40, 400)),
                min_seconds=rng.choice((0, 0, 30, 600)),
                min_other_answers=rng.choice((0, 2, 5)),
                interday_mix=rng.choice((0, 1, 2)),
            )
            mine[did] = deck._replace(preset=rules, left=rng.choice((0, 1, 3, 25, 200, 1 << 30)) if rng.random() < 0.5 else deck.left, done=rng.choice((0, 0, 4, 30)), respect=rng.random() < 0.3, bury_reviews=deck.bury_reviews or rng.random() < 0.1, bury_interday=deck.bury_interday or rng.random() < 0.1)
        session.cards = {cid: card._replace(due=card.due + rng.choice((0, 0, -20, 2, 30)), free_same_day=rng.random() < 0.3) if rng.random() < 0.3 else card for cid, card in cards.items()}
        session.scores = {cid: (float("nan") if rng.random() < 0.01 else min(1.0, max(0.0, p + rng.uniform(-0.1, 0.1)))) for cid, p in scores.items() if rng.random() > 0.05}
        session.last_answer = dict(last_answer)
        for cid in rng.sample(ids, 300):
            session.last_answer[cid] = rng.choice((day_start_ms + rng.randint(0, 20 * 3600_000), int(now * 1000) - rng.randint(0, 900_000), day_start_ms - rng.randint(1, 86_400_000)))
        session._popped = set(rng.sample(ids, rng.choice((0, 5, 50))))
        session.undone = rng.choice(ids) if rng.random() < 0.05 else None
        session.salt = rng.getrandbits(64)
        session._version += 1
        session._collection_settings = (time.time(), settings.CollectionSettings(same_day=rng.random() < 0.7, skip_learning_queues=False, fsrs=rng.random() < 0.8, new_ignore_review_limit=False, limits_from_top=rng.random() < 0.3))
        session.scope, session.col, session._tail = frozenset(deck_ids), on_col, None
        started = now + rng.choice((0, 5, 400, 4000))
        seed = rng.getrandbits(32)
        try:
            random.seed(seed)
            theirs = reference._queue(session, deck_id, deck_ids, mine, mine[deck_id].preset, started)
            theirs = (theirs, session.due_count, session.due_uncapped, list(session.queue_ids), session.main_left, session.head_kind, session.head_undone, session.head_score)
            random.seed(seed)
            ours = session._queue(deck_id, deck_ids, mine, mine[deck_id].preset, started)
            ours = (ours, session.due_count, session.due_uncapped, list(session.queue_ids), session.main_left, session.head_kind, session.head_undone, session.head_score)
            counts = session.due_by_deck()
            shadow_counts = types.SimpleNamespace(_lock=session._lock, _due_by_deck=(-1, {}), _version=session._version, scores=session.scores, col=on_col, _popped=session._popped, cards=session.cards)
            same_counts = counts == reference.due_by_deck(shadow_counts)
        finally:
            session.col = col
        outcomes += 1
        differ += ours != theirs or not same_counts
        heads += ours[0] is not None
        taken += ours[1]
        cut += ours[2] - ours[1]
        if ours != theirs or not same_counts:
            print(f"scenario {scenario}: deck {deck_id}, order {mine[deck_id].preset.review_order}: {ours[:3]} {len(ours[3])} against {theirs[:3]} {len(theirs[3])}; counts the same: {same_counts}")
            break
    check(differ == 0 and heads > outcomes // 2 and cut > 1000, f"the queue is what it was, card for card, and the deck list's counts too: {outcomes - differ} of {outcomes} states ({heads} with a card to show, {taken} reviews in the queues, {cut} held by limits)")
    session.cards, session.scores, session.last_answer, session._popped, session.undone = cards, scores, last_answer, set(), None
    session.settings_changed()

    # --- (P1c) the deck list's page ---
    tree = col.sched.deck_due_tree()
    nodes = []

    def walk(node):
        nodes.append(node)
        for child in node.children:
            walk(child)

    walk(tree)
    all_ids = [int(node.deck_id) for node in nodes[1:]]
    pages = 0
    for variant in range(60):
        collapsed = set(rng.sample(all_ids, rng.randint(0, len(all_ids) // 2)))
        page = deck_list_rows(tree, alpha, collapsed)
        if variant % 6 == 1:
            page = page.replace("<td align=end>", "<td align=center>", 1)  # a row of another shape: its counts run into the next row's
        elif variant % 6 == 2:
            page += page[: len(page) // 3]  # rows twice
        elif variant % 6 == 3:
            page = page.replace(f"id='{all_ids[1]}'", f"id='0{all_ids[1]}'")  # another way of writing a number
        elif variant % 6 == 4:
            cells = page.rfind("<td align=end>")
            page = page[:cells] + "<td>" + page[cells + len("<td align=end>"):]  # the last row without its counts
        named = rng.sample(all_ids, rng.randint(0, len(all_ids)))
        waiting = set(rng.sample(all_ids, rng.randint(0, len(all_ids)))) | {rng.randint(1, 9)}
        # the counts named as before; the " (/N)" that stood after the review count is gone
        before = re.sub(r'<span id="deck-\d+-review-limit" class="review-limit" title=""></span>', "", reference.in_deck_list(page, {did: ("", "") for did in named}))
        check(limits.in_deck_list(page, named) == before, f"the deck list's counts named as before (page {variant})")
        check(pending.in_deck_list(page, waiting) == reference.pending_in_deck_list(page, waiting), f"and its \"…\" (page {variant})")
        pages += 1
    for enabled_by_default in (False, True):
        check(pending.scopes(col, enabled_by_default) == reference.scopes(col, enabled_by_default), "the decks whose counts are the model's, as before")

    # --- (P1d) a calibration reads the whole log in parts: the same rows ---
    class Counted:
        """col.db, with the rows of each query counted; `change` runs once, after the query numbered `at`."""

        def __init__(self, db, change=None, at=0):
            self.db, self.largest, self.queries, self.change, self.at, self.joined = db, 0, 0, change, at, 0

        def __getattr__(self, name):
            return getattr(self.db, name)

        def all(self, sql, *args):
            rows = self.db.all(sql, *args)
            self.queries += 1
            self.joined += "left join" in sql
            self.largest = max(self.largest, len(rows))
            if self.change is not None and self.queries == self.at:
                change, self.change = self.change, None
                change()
            return rows

    # cards reset ("Forget") and answered as review cards since: what they had before is not their history
    reset = history.reviews(col)[:: 997][:12]
    for index, r in enumerate(reset):
        at = r.id + 1 + index
        col.db.execute("insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type) values (?,?,?,?,?,?,?,?,?)", at, r.card, -1, 0, 0, 5, 0, 0, 4)
        col.db.execute("insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type) values (?,?,?,?,?,?,?,?,?)", at + 5000, r.card, -1, 3, 5, 3, 2500, 5000, 1)
    whole_history = history.reviews(col)
    check(all(not any(other.card == r.card and other.id <= r.id for other in whole_history) for r in reset), "cards reset since: the reviews before are left out")
    known = fsrs.presets(col)
    whole_fsrs = fsrs.histories(col, history.deck_presets(col), known)
    rows = col.db.scalar("select count() from revlog")
    for part in (calibration.PART, 5_000, 777, 1):
        if part == 1:
            parted = calibration.InParts(col, 997)
            parted.db._db = Counted(col.db, lambda: col.db.execute("insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type) values (?,?,?,?,?,?,?,?,?)", int(time.time() * 1000), whole_history[0].card, -1, 3, 5, 3, 2500, 5000, 1), at=4)
        else:
            parted = calibration.InParts(col, part)
            parted.db._db = Counted(col.db)
        mine = history.reviews(parted)
        theirs = history.reviews(col) if part == 1 else whole_history
        check(mine == theirs and parted.db.parts == 1, f"the model's history read in parts of {parted.db._part} rows is the history read in one go ({len(mine)} reviews)")
        check(fsrs.histories(parted, history.deck_presets(col), known) == (fsrs.histories(col, history.deck_presets(col), known) if part == 1 else whole_fsrs) and parted.db.parts == 3, f"and FSRS's, with every card's home deck")
        if part != 1:
            per_card = col.db.scalar("select max(n) from (select count() as n from revlog group by cid)")  # (a part of the log in card order ends with a card)
            check(parted.db._db.joined == 0, "the cards' resets are found once, not in every part")
            check(parted.db._db.largest <= part + per_card and parted.db._db.queries > min(rows, len(session.cards)) // part, f"no query of more than {part} rows and a card's ({parted.db._db.largest}, {parted.db._db.queries} queries)")
        else:
            check(len(mine) == len(whole_history) + 1, "an answer given while the parts were read: they are read again, and it is there")
    print(f"faster paths: {outcomes} states of the queue, {pages} deck list pages, the same as before")
    session.close(save=False)
    patch.uninstall()
    col.close()


def curve_when_answering(path: str, info: dict) -> None:
    """(WP4) RWKV-Curve when answering: C1 (each answer's interval from the
    curve), C2 (the grade order), C3 (S90 as the stability), C4 (under 12
    hours), C5 (fuzz and the load balancer), C6 (as RWKV-Instant's
    fallback), C9 (previews left alone), R1 (the buttons)."""
    ten = lambda x: curve.f32(x)  # noqa: E731
    # --- the fork's own examples for its button intervals (button_intervals.rs, tests) ---
    base = {"new": {"delays": [1.0, 10.0]}, "lapse": {"delays": [10.0], "minInt": 1}, "rev": {"maxIvl": 36500}}

    def ctx(conf=base, **more):
        values = dict(same_day=True, skip_learning_queues=False, in_filtered_deck=False, factor=None, balancer=None, seed=None, note_id=None, conf_id=1)
        values.update(more)
        return curve.Context(conf, **values)

    days = lambda n: ("days", n, 0)  # noqa: E731
    secs = lambda n: ("secs", n, 0)  # noqa: E731
    for previous in (None, 0):
        check(curve.button_intervals(ctx(), [3.0, 3.0, 3.0, 3.0], previous) == [days(3), days(4), days(5), days(6)], f"the fork's example: day buttons form a strict chain ({previous})")
    check(curve.button_intervals(ctx(), [0.01, 0.005, 0.25, 0.4], None) == [secs(864), secs(864), secs(21_600), secs(34_560)], "the fork's example: under 12 hours, seconds, unrounded and in order")
    check(curve.button_intervals(ctx(), [0.1, 0.2, 1.2, 1.4], None) == [secs(8_640), secs(17_280), days(1), days(2)], "the fork's example: each kind chains on its own")
    for previous in (None, 1):
        check(curve.button_intervals(ctx(), [0.25, 0.5, 0.75, 0.99], previous) == [secs(21_600), days(1), days(2), days(3)], f"the fork's example: 12 hours or more is whole days ({previous})")
    check(curve.button_intervals(ctx(), [None, None, 2.0, 2.0], None) == [None, None, days(2), days(3)], "the fork's example: configured steps do not floor later buttons")
    check(curve.button_intervals(ctx(skip_learning_queues=True), [0.2, 0.3, 0.4, 0.6], None) == [days(1), days(2), days(3), days(4)], "the fork's example: with the learning queues skipped, under a day becomes days")
    for previous in (None, 1):
        check(curve.button_intervals(ctx(same_day=False), [0.1, 0.2, 0.3, 0.4], previous) == [days(1), days(2), days(3), days(4)], f"the fork's example: without same-day reviews, days ({previous})")
    for minimum in (1, 5, 60, 600):
        conf = {**base, "jschoreels.fsrs": {"fsrs_minimum_interval_secs": minimum}}
        check(curve.button_intervals(ctx(conf), [1.0 / 86_400.0, None, None, None], None) == [secs(minimum), None, None, None], f"the fork's example: its minimum interval in seconds ({minimum})")
    out = curve.button_intervals(ctx({**base, "lapse": {"delays": [10.0], "minInt": 3}}, factor=0.99), [1.5, 2.0, 30.0, 40.0], 10)
    check(out[0] == days(3) and out[1][0] == "days" and out[1][1] >= 4, f"the fork's example: Again on a review is clamped, without fuzz ({out})")
    check(curve.button_intervals(ctx({**base, "rev": {"maxIvl": 5}}), [10.0, 11.0, 12.0, 13.0], 30) == [days(5)] * 4, "the fork's example: the maximum interval caps every day button")
    check(curve.hard_delay([1.0, 10.0], 2) == 330 and curve.good_delay([1.0, 10.0], 2) == 600 and curve.hard_delay([10.0], 1) == 900 and curve.hard_delay([1.0, 10.0], 0) is None and curve.good_delay([10.0], 1) is None, "learning steps as the fork reads them (no step at 0 left)")

    # --- the fork's draws: its fuzz, and its load balancer's weighted choice ---
    work = os.path.join(WORK, "curve.anki2")
    shutil.copy(path, work)
    col = Collection(work)
    history.day0 = lambda col: synthetic.DAY0
    alpha, one, beta, gamma = (info["decks"][name] for name in ("Alpha", "Alpha::one", "Beta", "Gamma"))
    plain, steps, off = (info["presets"][name] for name in ("plain", "steps", "off"))
    wrong = total = 0
    for cid, reps in col.db.all("select id, reps from cards where reps > 1 limit 60"):
        factor = curve.fuzz_factor(curve.fuzz_seed(cid, reps - 1))
        for interval in (3, 6, 11, 24, 75, 400):
            lower, upper = fuzz.fuzz_bounds(float(interval), 1, 36500)
            mine = int(curve.math.floor(ten(lower + ten(factor * (1 + upper - lower))))) - interval
            total += 1
            wrong += mine != col.fuzz_delta(cid, interval)
    check(not wrong and total == 360, f"the fork's fuzz draw (StdRng from the card's id and answers) is Anki's own: {total - wrong} of {total} as Anki's fuzz_delta has them")
    # Anki's load balancer is the same code as the fork's but for two details (see curve.py):
    # Anki's own states for its FSRS reviews, with the balancer on, are what it gives
    gamma_conf = col.decks.get_config(off)
    gamma_conf["easyDaysPercentages"] = [1.0, 1.0, 0.5, 1.0, 1.0, 0.0, 1.0]
    gamma_conf["rev"]["bury"] = True
    col.decks.update_config(gamma_conf)
    col.set_config("loadBalancerEnabled", True)
    col.decks.select(gamma)
    col.sched.get_queued_cards()  # the backend builds its queue, and its load balancer with it
    balancer = curve.LoadBalancer(col)
    target = float(gamma_conf.get("desiredRetention", 0.9))
    decay = fuzz.decay_of(gamma_conf)
    same = balanced = 0
    tried = 0
    for cid in col.db.list("select id from cards where did = ? and type = 2 and queue = 2 limit 120", gamma):
        states = col._backend.get_scheduling_states(cid)
        card = col._backend.get_card(cid)
        current = states.current.normal.review
        seed = curve.fuzz_seed(cid, card.reps)
        c = ctx(gamma_conf, factor=curve.fuzz_factor(seed), balancer=balancer, seed=seed, note_id=int(card.note_id), conf_id=off)
        floor = 1
        for name in ("hard", "good", "easy"):
            review = getattr(states, name).normal.review
            interval = fuzz.days_for(review.memory_state.stability, target, decay)
            if 90 < interval < 91:
                break  # (Anki cuts the interval to whole days before it compares with 90: the fork does not)
            low, high = c.limits(max(fuzz.minimum_after_review(interval, int(current.scheduled_days), c.maximum), floor))
            mine, _delta = c.with_fuzz(interval, low, high)
            tried += 1
            same += mine == review.scheduled_days
            balanced += interval <= 90 and low <= 90
            floor = review.scheduled_days + 1
    check(same == tried and balanced > 100, f"the load balancer as the fork's: Anki's own balanced intervals, Easy Days and siblings included, come out the same ({same} of {tried}, {balanced} balanced)")
    col.set_config("loadBalancerEnabled", False)

    # --- a collection with RWKV-Curve: Beta's preset alone, and Alpha's as RWKV-Instant's fallback ---
    settings.write_preset(col, steps, enabled=False, curve=True, min_other_answers=5, min_seconds=30, minimum_per_day=0)
    conf = col.decks.get_config(plain)
    conf["jschoreels.rwkv"] = {**conf["jschoreels.rwkv"], "rwkv_review_enabled": True}
    col.decks.update_config(conf)
    check(col.decks.get_config(steps)["jschoreels.rwkv"] == {"rwkv_review_enabled": True, "rwkv_review_min_intervening_reviews": 5, "rwkv_review_min_elapsed_secs": 30}, "RWKV-Curve as a preset's scheduler, stored as the fork stores it")
    chosen = models.for_session(col, {}, {})
    check(chosen == ("sm118", "compact_lowrank", "sm113"), f"the fork's pair runs: Small's two-head model for the curve, its Instant model beside it ({chosen})")
    session = Session(col, os.path.join(WORK, "curve-state"), {**EXACT, "model": chosen[0], "instant_model": chosen[2]})
    session.start()
    patch.install(lambda: session)
    check(session.ready and session.recall_model == "sm113" and not settings.preset_settings(col.decks.get_config(steps), False).enabled, "the session runs both; Beta's preset is not RWKV-Instant (Anki's order)")
    frozen = int(time.time() * 1000)
    patch._now_ms = lambda: frozen  # the curve asked about at one moment, by the add-on and here

    def predicted(cid, kind="review", deck=beta, conf_id=steps, enforce=True):
        card = col._backend.get_card(cid)
        target = patch._target_and_preset(col, session, card)[0]
        spec = {"card": cid, "note": int(card.note_id), "deck": deck, "preset": conf_id, "state": kind}
        return session.engine.predict([spec], frozen, target=target, enforce_grade_order=enforce)[cid]

    def adjusted(cid):
        queued = QueuedCards()
        entry = queued.cards.add()
        entry.card.CopyFrom(col._backend.get_card(cid))
        entry.states.CopyFrom(col._backend.get_scheduling_states(cid))
        before = type(entry.states)()
        before.CopyFrom(entry.states)
        patch._adjust_states(col, session, entry)
        return before, entry

    # C1, C3: each answer's days are where the curve after it falls to the target, its stability the S90
    real_seed = curve.fuzz_seed
    curve.fuzz_seed = lambda cid, reps: None  # without fuzz first: the days themselves
    plain_days = by_rounding = held = 0
    s90_ok = True
    beta_reviews = col.db.list("select id from cards where did = ? and type = 2 and queue = 2 limit 60", beta)
    for cid in beta_reviews:
        p = predicted(cid)
        _before, entry = adjusted(cid)
        st = entry.states
        previous = st.current.normal.review.scheduled_days
        floor = 1
        for index, name in enumerate(fuzz.BUTTONS):
            state = getattr(st, name).normal
            part = state.review if state.HasField("review") else state.relearning.review if state.HasField("relearning") else None
            memory = part.memory_state if part is not None else state.learning.memory_state
            s90_ok = s90_ok and abs(memory.stability - ten(p.s90s[index])) <= 1e-6 * max(1.0, p.s90s[index])
            if index == 0:
                # a relearning step (the preset has one), with the curve's days for after it
                check(state.HasField("relearning") and part.scheduled_days == max(1, curve._round(ten(p.intervals[0]))) and state.relearning.learning.scheduled_secs == 600, f"Again: the preset's relearning step, then the curve's days ({p.intervals[0]:.3f})")
                continue
            x = ten(p.intervals[index])
            if state.HasField("review"):
                plain_days += 1
                want = max(curve._round(x), floor, fuzz.minimum_after_review(x, previous, 36500))
                by_rounding += curve._round(x) == part.scheduled_days
                held += part.scheduled_days == want
                floor = part.scheduled_days + 1
    check(s90_ok, "each answer's stability is the S90 of the curve after it, as the fork stores it")
    check(plain_days >= 150 and held == plain_days and by_rounding > plain_days // 2, f"each passed review's days are the curve's, rounded, kept above the answer before and the interval before ({held} of {plain_days}; {by_rounding} by rounding alone)")
    # (the order the engine gives the answers: with the rule on, it is kept)
    ordered = all((lambda q: q.intervals[0] <= q.intervals[1] + 1e-4 <= q.intervals[2] + 2e-4 <= q.intervals[3] + 3e-4)(predicted(cid)) for cid in beta_reviews[:20])
    check(ordered, "C2: with \"Enforce Again ≤ Hard ≤ Good ≤ Easy intervals\" the curve's intervals are in order")
    asked = []
    real_predict = session.engine.predict
    session.engine.predict = lambda *a, **k: asked.append(k.get("enforce_grade_order")) or real_predict(*a, **k)
    adjusted(beta_reviews[0])
    settings.write_preset(col, steps, enabled=False, curve=True, enforce_grade_order=False, min_other_answers=5, min_seconds=30, minimum_per_day=0)
    check(col.decks.get_config(steps)["jschoreels.rwkv"] == {"rwkv_review_enabled": True, "rwkv_review_enforce_grade_order": False, "rwkv_review_min_intervening_reviews": 5, "rwkv_review_min_elapsed_secs": 30}, "the switch turned off is stored as the fork stores it")
    _before, entry = adjusted(beta_reviews[0])
    session.engine.predict = real_predict
    p = predicted(beta_reviews[0], enforce=False)
    check(asked == [True, False] and entry.states.good.normal.review.memory_state.stability == ten(p.s90s[2]), "and the engine is asked without the rule then, as the fork asks it")
    session.engine.predict = real_predict
    settings.write_preset(col, steps, enabled=False, curve=True, enforce_grade_order=True, min_other_answers=5, min_seconds=30, minimum_per_day=0)

    # C4: under 12 hours, a learning step of that many seconds; a new card of a preset without steps
    alpha_ids = ",".join(str(int(d)) for d in col.decks.deck_and_child_ids(alpha))
    new_card, new_deck = col.db.first(f"select id, did from cards where did in ({alpha_ids}) and type = 0 and queue = 0 limit 1")
    p = predicted(new_card, "new", new_deck, plain)
    _before, entry = adjusted(new_card)
    short = [(name, x) for name, x in zip(fuzz.BUTTONS, p.intervals) if x < 0.5]
    check(short, f"a new card has answers under 12 hours ({[round(x, 3) for x in p.intervals]})")
    for name, x in short:
        state = getattr(entry.states, name).normal
        check(state.HasField("learning") and state.learning.scheduled_secs == max(int(ten(ten(x) * 86400.0)), 1), f"{name}: a learning step of the curve's seconds ({x * 86400:.0f} s)")
    settings.write_collection(col, same_day=False, skip_learning_queues=False)
    session.settings_changed()
    _before, entry = adjusted(new_card)
    check(all(getattr(entry.states, name).normal.HasField("review") for name, _x in short), "without same-day reviews they are whole days, as in the fork")
    settings.write_collection(col, same_day=True, skip_learning_queues=True)
    session.settings_changed()
    _before, entry = adjusted(new_card)
    days_now = [getattr(entry.states, name).normal.review.scheduled_days for name in fuzz.BUTTONS]
    check(days_now == sorted(days_now) and len(set(days_now)) == 4 and days_now[0] >= 1, f"with the learning queues skipped too, each a day above the one before ({days_now})")
    settings.write_collection(col, same_day=True, skip_learning_queues=False)
    session.settings_changed()

    # C5: with fuzz, the fork's draw; each day within Anki's range; the delta beside it known (R2)
    curve.fuzz_seed = real_seed
    inside = moved = days_seen = 0
    for cid in beta_reviews[:40]:
        p = predicted(cid)
        _before, entry = adjusted(cid)
        known = patch.state.fuzz.get(cid, {})
        floor = 1
        previous = entry.states.current.normal.review.scheduled_days
        for index, name in enumerate(fuzz.BUTTONS[1:], 1):
            state = getattr(entry.states, name).normal
            if not state.HasField("review"):
                continue  # under 12 hours: a learning step (C4)
            review = state.review
            x = ten(p.intervals[index])
            low = max(fuzz.minimum_after_review(x, previous, 36500), floor, 1)
            lower, upper = fuzz.fuzz_bounds(x, low, 36500)
            plain_days = min(max(curve._round(x), low), 36500)
            days_seen += 1
            inside += known.get(name, (None,))[0] == review.scheduled_days and lower <= review.scheduled_days <= upper and known[name][1] == review.scheduled_days - plain_days
            moved += bool(known.get(name, (0, 0))[1])
            floor = review.scheduled_days + 1
    check(inside == days_seen >= 90 and moved > 30, f"with fuzz each day lies in Anki's range of the curve's interval (above the answer before), and the fuzz beside the button is the days less those without fuzz ({inside} of {days_seen}, {moved} moved)")
    # the draw itself: a new card's first day button graduates by Anki's fuzz of that many days;
    # after the answer Anki's own fuzz_delta uses the same draw (its seed is then the card's id and answers before)
    settings.write_collection(col, same_day=False, skip_learning_queues=False)
    session.settings_changed()
    agreed = tried = 0
    basic = col.models.by_name("Basic")
    for number in range(12):
        note = col.new_note(basic)
        note["Front"] = f"curve {number}"
        col.add_note(note, one)
    session.settings_changed()
    for cid, did in col.db.all(f"select id, did from cards where did = {one} and type = 0 and queue = 0 order by id desc limit 12"):
        p = predicted(cid, "new", did, plain)
        _before, entry = adjusted(cid)
        again = entry.states.again.normal.review
        plain_again = max(curve._round(ten(p.intervals[0])), 1)
        card = col.get_card(cid)
        card.start_timer()
        col.sched.answer_card(col.sched.build_answer(card=card, states=entry.states, rating=CardAnswer.AGAIN))
        tried += 1
        agreed += again.scheduled_days - plain_again == col.fuzz_delta(cid, plain_again)
    check(agreed == tried == 12, f"the fuzz of a graduating answer is the draw Anki makes for that card and its answers ({agreed} of {tried})")
    settings.write_collection(col, same_day=True, skip_learning_queues=False)
    session.settings_changed()

    # what an answer writes: the card and the review log, and undo takes it back (Beta: Anki's order)
    # R1: the buttons show what the states hold, which are the curve's
    differ = shown = 0
    plainly = lambda text: text.replace("\u2068", "").replace("\u2069", "")  # noqa: E731  (Anki isolates the numbers)
    for cid in beta_reviews[:20]:
        before, entry = adjusted(cid)
        labels, own = col.sched.describe_next_states(entry.states), col.sched.describe_next_states(before)
        differ += labels != own
        good = entry.states.good.normal
        if good.HasField("review"):
            shown += good.review.scheduled_days >= 28 or plainly(labels[2]) == f"{good.review.scheduled_days}d"
        else:
            secs = good.relearning.learning.scheduled_secs
            shown += plainly(labels[2]).startswith("<") == (secs < col.get_config("collapseTime", 1200))  # (a step Anki may show early: "<")
    check(differ > 10 and shown == 20, f"R1: the answer buttons show RWKV-Curve's intervals, not FSRS's ({differ} of 20 differ)")
    col.decks.select(beta)
    top = col.sched.get_queued_cards().cards[0]
    for _ in range(60):  # (a review card on top)
        if top.queue == QueuedCards.REVIEW:
            break
        answer(col, top, CardAnswer.GOOD)
        top = col.sched.get_queued_cards().cards[0]
    check(top.queue == QueuedCards.REVIEW, "Beta: a review card on top, in Anki's order")
    cid = top.card.id
    p = predicted(cid)
    good_state = top.states.good.normal
    good = good_state.review if good_state.HasField("review") else good_state.relearning.review
    before = col.get_card(cid)
    rows = col.db.scalar("select count() from revlog where cid = ?", cid)
    answered_at = time.time()
    answer(col, top, CardAnswer.GOOD)
    after = col.get_card(cid)
    ivl, kind, factor = col.db.first("select ivl, type, factor from revlog where cid = ? order by id desc limit 1", cid)
    if good_state.HasField("review"):
        check(after.ivl == good.scheduled_days and after.due == col.sched.today + good.scheduled_days and after.type == 2 and after.queue == 2 and ivl == good.scheduled_days, f"Anki stores the curve's interval and due date in the card and the review log ({after.ivl} days)")
    else:
        secs = good_state.relearning.learning.scheduled_secs
        check(after.type == 3 and after.queue == 1 and answered_at + secs - 2 <= after.due <= answered_at + secs * 1.25 + 300 and ivl == -secs, f"under 12 hours: Anki stores a learning step of the curve's {secs} s in the card and the review log ({after.due - answered_at:.0f} s, {ivl})")
    check(abs(after.memory_state.stability - ten(p.s90s[2])) <= 1e-4 * max(1.0, p.s90s[2]) and abs(after.memory_state.difficulty - good.memory_state.difficulty) < 1e-3, f"and the S90 as its stability, FSRS's difficulty beside it ({after.memory_state.stability:.6f} against {p.s90s[2]:.6f})")
    check(kind == 1 and col.db.scalar("select count() from revlog where cid = ?", cid) == rows + 1, "and the review log has the answer, as a review")
    col.undo()
    restored = col.get_card(cid)
    stability = lambda card: card.memory_state.stability if card.memory_state else None  # noqa: E731
    check((restored.ivl, restored.due, restored.reps, restored.type, stability(restored)) == (before.ivl, before.due, before.reps, before.type, stability(before)) and col.db.scalar("select count() from revlog where cid = ?", cid) == rows, "undo restores the card and takes the review-log row away")

    # C6: RWKV-Curve as RWKV-Instant's fallback: the Instant pick, with the curve's intervals
    col.decks.select(alpha)
    top = col.sched.get_queued_cards().cards[0]
    for _ in range(60):
        if top.queue == QueuedCards.REVIEW:
            break
        answer(col, top, CardAnswer.GOOD)
        top = col.sched.get_queued_cards().cards[0]
    check(session.active and top.queue == QueuedCards.REVIEW, "Alpha: RWKV-Instant picks the card")
    p = predicted(top.card.id, deck=int(top.card.deck_id), conf_id=plain)
    good = top.states.good.normal
    part = good.review if good.HasField("review") else good.relearning.review
    x = ten(p.intervals[2])
    days_ok = part.scheduled_days >= max(1, curve._round(x)) - fuzz.fuzz_span(x) - 1 if good.HasField("review") else good.relearning.learning.scheduled_secs == max(int(ten(x * 86400.0)), 1)
    check(days_ok and abs(part.memory_state.stability - ten(p.s90s[2])) < 1e-6 * max(1.0, p.s90s[2]), "and RWKV-Curve, its fallback, sets the intervals and the S90")

    # C9: a preview in a filtered deck that does not reschedule: Anki's states as they are
    filtered = col.sched.get_or_create_filtered_deck(0)
    filtered.name = "curve preview"
    filtered.config.reschedule = False
    del filtered.config.search_terms[:]
    term = filtered.config.search_terms.add()
    term.search = f"cid:{beta_reviews[5]}"
    term.limit = 1
    preview = int(col.sched.add_or_update_filtered_deck(filtered).id)
    before, entry = adjusted(beta_reviews[5])
    check(entry.states.SerializeToString() == before.SerializeToString() and entry.states.current.filtered.HasField("preview"), "C9: a preview's states are left alone (no S90)")
    col.sched.empty_filtered_deck(preview)
    # a rescheduling filtered deck: the curve, the card's home deck's
    filtered = col.sched.get_or_create_filtered_deck(preview)
    filtered.config.reschedule = True
    preview = int(col.sched.add_or_update_filtered_deck(filtered).id)
    p = predicted(beta_reviews[5], "filtered")
    before, entry = adjusted(beta_reviews[5])
    good = entry.states.good
    check(good.HasField("normal") and good.normal.review.memory_state.stability == ten(p.s90s[2]) and entry.states.again.HasField("filtered"), "in a rescheduling filtered deck the curve's states, a review back home, a relearning step kept in the deck")
    col.sched.empty_filtered_deck(preview)

    # without the model: Anki's own FSRS states, and the user is told once
    told = []
    patch.state.curve_unavailable = lambda: told.append(1)
    patch.state.curve_told = False
    session.ready = False
    before, entry = adjusted(beta_reviews[6])
    adjusted(beta_reviews[7])
    check(entry.states.SerializeToString() == before.SerializeToString() and told == [1], "without the model a card of RWKV-Curve gets Anki's FSRS states, and the user is told, once")
    session.ready = True
    patch.state.curve_unavailable = None
    seconds = sorted(patch.state.curve_seconds)
    print(f"RWKV-Curve: {len(seconds)} cards, {1000 * seconds[len(seconds) // 2]:.1f} ms median for the curve's states, slowest {1000 * seconds[-1]:.1f} ms")
    session.close()
    patch.uninstall()
    col.close()


def models_and_their_place(path: str, info: dict) -> None:
    """(M1, M2, O7, T9, D2) Which model runs for a choice, as the fork
    decides it; where the choice is kept; what the deck options say a size
    costs; that every model the add-on carries loads and predicts as a stored
    reference says; and that a start with no saved state asks first."""
    BIG, SMALL, TINY = models.BIG, models.SMALL, models.TINY
    check((BIG, SMALL, TINY) == ("legacy", "sm72e25", "tiny") and (models.MODEL_KEY, models.SINGLE_KEY, models.PRECISION_KEY) == ("rwkvModel", "rwkvSingleModel", "rwkvStatePrecision"), "the fork's profile values and keys")
    # --- the fork's rule for the models of a size (qt/aqt/rwkv_model.py, runtime_models) ---
    pair = {BIG: ("legacy", "sm99"), SMALL: ("sm118", "sm113"), TINY: ("sm130th", "sm130io")}
    for size, (two_head, instant) in pair.items():
        run = lambda **how: models.runtime_models(size, **how)  # noqa: E731
        check(run(instant_used=True, curve_used=False, single_model=False) == (instant, None) == run(instant_used=True, curve_used=False, single_model=True), f"{size}: RWKV-Instant alone runs its Instant model, {instant}, with or without \"Use one model\"")
        check(run(instant_used=True, curve_used=True, single_model=False) == (two_head, instant), f"{size}: with RWKV-Curve as well, {two_head} and {instant} beside it")
        check(run(instant_used=True, curve_used=True, single_model=True) == (two_head, None), f"{size}: with \"Use one model for RWKV\", {two_head} for both")
        check(run(instant_used=False, curve_used=True, single_model=False) == (two_head, None) == run(instant_used=False, curve_used=False, single_model=False), f"{size}: without RWKV-Instant, {two_head}")
        check(models.instant_model(size, curve_used=False, single_model=False) == instant == models.instant_model(size, curve_used=True, single_model=False), f"{size}: RWKV-Instant's predictions come from {instant}")
        check(models.instant_model(size, curve_used=True, single_model=True) == two_head, f"{size}: and from {two_head} where the fork uses one model for both")
    check(models.runtime_models("sm92", instant_used=True, curve_used=False, single_model=False) == ("sm92", None), "SM92, kept from an earlier version, runs alone")
    check(models.runtime_models("sm63", instant_used=True, curve_used=True, single_model=False) == ("sm72e25", None) and models.runtime_models("sm40", instant_used=True, curve_used=False, single_model=False) == ("sm40", None), "an older small model runs alone in the fork")
    check(all(models.instant_model(value, curve_used=False, single_model=False) == "sm113" for value in models.OLDER_SMALL), "here it is Small, which the fork's page shows for it and stores at the next save")
    check({models.instant_model(value, curve_used=curve, single_model=single) for value in models.VALUES for curve in (False, True) for single in (False, True)} == set(models.ENGINE_KINDS), "the add-on carries every model a choice can lead to, and no other")
    check(models.kind("small") == "sm113" and models.kind("tiny") == "sm130io" and models.kind("sm99") == "sm99" and models.kind("nothing") == "sm113", "a session takes the engine's name for a model")

    # --- the choice is the profile's, where the fork keeps it (T9) ---
    check(models.model_for_profile(None) == SMALL == models.model_for_profile({}) == models.model_for_profile({"rwkvModel": "unknown"}) == models.model_for_profile({"rwkvModel": 3}), "no choice, or one this version does not know: Small, the fork's default")
    check(models.model_for_profile({"rwkvModel": "legacy"}) == BIG and models.model_for_profile({"rwkvModel": "sm40"}) == "sm40" and models.shown_choice("sm40") == SMALL and models.shown_choice("sm92") == "sm92", "a stored choice is read as the fork reads it")
    check(models.single_model_for_profile({"rwkvSingleModel": True}) and not models.single_model_for_profile({"rwkvSingleModel": 1}) and not models.single_model_for_profile({}), '"Use one model for RWKV" is off unless stored as true')
    check(models.precision_for_profile({}) == "compact_lowrank" == models.precision_for_profile({"rwkvStatePrecision": "int2"}) and models.precision_for_profile({"rwkvStatePrecision": "f32"}) == "f32", "the state precision likewise, the fork's default")
    # what versions before this one kept in the add-on's configuration
    old = {"model": "tiny", "precision": "int8"}
    check(models.model_for_profile({}, old) == TINY and models.precision_for_profile({}, old) == "int8", "a model chosen in an earlier version of the add-on is still read")
    check(models.model_for_profile({}, {"model": "sm92"}) == "sm92" and models.model_for_profile({}, {"model": "small"}) == SMALL and models.model_for_profile({}, {"model": "?"}) == SMALL, "under each of its old names")
    check(models.model_for_profile({"rwkvModel": "legacy", "rwkvStatePrecision": "f32"}, old) == BIG and models.precision_for_profile({"rwkvModel": "legacy", "rwkvStatePrecision": "f32"}, old) == "f32", "the profile's own choice comes first")
    profile = {"rwkvSpecializedInstantModel": True, "other": 1}
    check(not models.write_profile(profile, model=SMALL, single_model=False, precision="compact_lowrank"), "saving the default over no choice is no change of model")
    check(profile == {"other": 1, "rwkvModel": "sm72e25", "rwkvStatePrecision": "compact_lowrank", "rwkvSingleModel": False}, f"a save writes the fork's three keys and drops the one of its earlier builds ({profile})")
    check(models.write_profile(profile, model=BIG, single_model=False, precision="compact_lowrank") and profile["rwkvModel"] == "legacy", "another size is a change")
    check(models.write_profile(profile, model=BIG, single_model=True, precision="compact_lowrank") and profile["rwkvSingleModel"] is True, '"Use one model for RWKV" too')
    check(not models.write_profile(profile, model=BIG, single_model=True, precision="int8") and profile["rwkvStatePrecision"] == "int8", "the precision alone is not, as in the fork")
    profile = {"rwkvModel": "sm56"}
    check(models.write_profile(profile, model="sm56", single_model=False, precision="int8") and profile["rwkvModel"] == SMALL, "an older small model is stored as Small at a save, as the fork's page stores it")
    for bad in (dict(model="sm999", precision="int8"), dict(model=SMALL, precision="int2")):
        try:
            models.write_profile({}, single_model=False, **bad)
            refused = False
        except ValueError:
            refused = True
        check(refused, f"a value the fork would refuse is refused ({bad})")

    # --- what a size costs: the fork's own examples (ts/routes/deck-options/rwkv-model-estimates.test.ts) ---
    field = lambda rows, name: [row[name] for row in rows]  # noqa: E731
    paired = models.estimates(True, True, False, "compact_lowrank", (1_000, 500))
    check(field(paired, "size") == [BIG, SMALL, TINY] and field(paired, "perCardAndNote") == [7_192, 2_256, 1_902], f"estimates, both schedulers with separate models: bytes per card and note ({field(paired, 'perCardAndNote')})")
    check(field(paired, "totalStateBytes") == [5_733_500, 1_844_500, 1_422_500] and field(paired, "replaySaving") == [0, 72, 84], f"the total for 1,000 cards and 500 notes, and the replay time saved ({field(paired, 'totalStateBytes')})")
    shared = models.estimates(True, True, True, "compact_lowrank", (1_000, 500))
    check(field(shared, "totalStateBytes") == [2_852_500, 908_000, 697_000] and field(shared, "curveLoss") == field(paired, "curveLoss") and field(shared, "instantLoss") == [0, 0.15, 0.68], "one shared model: half the state, and the Instant loss of the two-head model")
    curve_only = models.estimates(True, False, False, "f32", None)
    check(field(curve_only, "perCardAndNote") == [87_136, 13_640, 9_276], "the precision chosen: f32")
    int8 = models.estimates(True, False, False, "int8", None)
    check(field(int8, "perCardAndNote") == [25_698, 4_554, 3_134] and field(int8, "totalStateBytes") == [None] * 3 == field(int8, "instantLoss") == field(int8, "replaySaving"), "int8; no total without counts, no Instant loss without Instant, no replay figure but at the default precision")
    check(models.layout(False, True, True) == "instant" and models.estimates(False, True, True, "int8", (0, 0)) == models.estimates(False, True, False, "int8", (0, 0)), 'with one scheduler "Use one model" changes nothing')
    instant_only = models.estimates(False, True, True, "int8", (0, 0))
    check(field(instant_only, "curveLoss") == [None] * 3 and field(instant_only, "totalStateBytes") == [0, 0, 0], "Instant only: no Curve loss")
    check([models.layout(True, True, False), models.layout(True, True, True), models.layout(True, False, False), models.layout(False, True, False)] == ["paired", "shared", "curve", "instant"], "the four layouts")
    default = models.estimates(False, True, False, "compact_lowrank", (2_408, 2_408))
    check(field(default, "perCardAndNote") == [3_577, 1_109, 932] and field(default, "instantLoss") == [0, 0.01, 0.58] and field(default, "replaySaving") == [0, 70, 83], f"what the add-on shows: Instant only, at the default precision ({field(default, 'perCardAndNote')})")

    # --- on a collection: which model a session gets, what the page is given, whether anything runs ---
    work = os.path.join(WORK, "models.anki2")
    shutil.copy(path, work)
    col = Collection(work)
    history.day0 = lambda col: synthetic.DAY0
    check(models.for_session(col, {}, {}) == ("sm113", "compact_lowrank", None), "no choice anywhere: the fork's default model and precision")
    check(models.for_session(col, {"rwkvModel": "legacy"}, {}) == ("sm99", "compact_lowrank", None) and models.for_session(col, {"rwkvModel": "tiny", "rwkvSingleModel": True}, {"precision": "int8"}) == ("sm130io", "int8", None), "Big is SM99, Tiny SM130io: the sizes' Instant models")
    check(models.usage(col.decks.all_config(), False) == (True, False) and settings.in_use(col.decks.all_config(), False), "RWKV-Instant is in use, RWKV-Curve is not stored")
    data = models.page_data(col, {"rwkvModel": "sm40", "rwkvSingleModel": True}, {})
    cards, notes = col.card_count(), col.note_count()
    check((data["model"], data["singleModel"], data["cards"], data["notes"]) == (SMALL, True, cards, notes) and data["layouts"] == ["instant", "instant"], f"the page is given the choice as the fork's page shows it, and the collection's cards and notes ({data['cards']}, {data['notes']})")
    check(data["estimates"][0] == data["estimates"][1] == models.estimates(False, True, False, "compact_lowrank", (cards, notes)), "and the fork's estimates for one Instant model")
    # a preset the fork saved with RWKV-Curve as RWKV-Instant's fallback
    conf = col.decks.get_config(info["presets"]["plain"])
    conf["jschoreels.rwkv"] = {**conf["jschoreels.rwkv"], "rwkv_review_enabled": True}
    col.decks.update_config(conf)
    check(models.usage(col.decks.all_config(), False) == (True, True), "a preset the fork saved with RWKV-Curve as well")
    check(models.for_session(col, {"rwkvModel": "legacy"}, {}) == ("legacy", "compact_lowrank", "sm99") and models.for_session(col, {"rwkvModel": "legacy", "rwkvSingleModel": True}, {}) == ("legacy", "compact_lowrank", None), 'then the fork\'s pair runs: the two-head model for the curve, SM99 beside it for RWKV-Instant; with "Use one model for RWKV" the two-head model alone')
    data = models.page_data(col, {"rwkvSingleModel": True}, {})
    check(data["layouts"] == ["paired", "shared"] and field(data["estimates"][1], "instantLoss") == [0, 0.15, 0.68] and field(data["estimates"][0], "instantLoss") == [0, 0.01, 0.53] and field(data["estimates"][0], "curveLoss") == [0, 0.20, 0.67], "and the page shows the fork's figures for both schedulers")
    conf["jschoreels.rwkv"] = {"rwkv_review_enabled": True}
    col.decks.update_config(conf)
    others = [c for c in col.decks.all_config() if int(c["id"]) != int(conf["id"]) and isinstance(c.get("jschoreels.rwkv"), dict)]
    kept = {int(c["id"]): dict(c["jschoreels.rwkv"]) for c in others}
    for other in others:  # for a moment, RWKV-Instant nowhere
        other["jschoreels.rwkv"] = {}
        col.decks.update_config(other)
    check(models.usage(col.decks.all_config(), False) == (False, True) and models.for_session(col, {"rwkvModel": "tiny"}, {}) == ("sm130th", "compact_lowrank", None) and models.page_data(col, {}, {})["layouts"] == ["curve", "curve"], "RWKV-Curve alone: the size's two-head model alone, \"Curve only\"")
    for other in others:
        other["jschoreels.rwkv"] = kept[int(other["id"])]
        col.decks.update_config(other)
    conf["jschoreels.rwkv"] = {"rwkv_review_instant_order_enabled": False}
    col.decks.update_config(conf)
    check(not settings.in_use(col.decks.all_config(), False) and settings.in_use(col.decks.all_config(), True), "no preset with RWKV-Instant or RWKV-Curve: nothing to run, unless presets without a choice count")
    conf["jschoreels.rwkv"] = {"rwkv_review_instant_order_enabled": True, "rwkv_review_min_elapsed_secs": 0}
    col.decks.update_config(conf)

    # --- (D2) no saved state: asked before the whole history is replayed ---
    state_dir = os.path.join(WORK, "models-state")
    asked = []
    session = Session(col, state_dir, EXACT)
    try:
        session.start(confirm_build=lambda: asked.append(1) or False)
        declined = False
    except Declined:
        declined = True
    check(declined and asked == [1] and not session.ready and session.engine is None, "a start with no saved state asks first, and does not build when the answer is no")
    check(not os.path.exists(session.state_path) and not os.path.exists(session.meta_path), "nothing is saved then")
    session.close(save=False)
    told = []
    session = Session(col, state_dir, EXACT)
    session.start(confirm_build=lambda: asked.append(2) or True, replayed=lambda done, total: told.append((done, total)))
    check(session.ready and session.built and asked == [1, 2] and session.timings["replayed"] == session.count, "with yes the state is built from the whole history")
    check(told[0] == (0, session.count) and told[-1] == (session.count, session.count) and [done for done, _ in told] == sorted(done for done, _ in told) and len(told) >= 3, f"and the start says how far the replay is ({told})")
    reference_cards = sorted(session.cards)[::40]
    session.close()
    session = Session(col, state_dir, EXACT)
    session.start(confirm_build=lambda: asked.append(3) or False)
    check(session.ready and not session.built and asked == [1, 2] and session.timings["replayed"] == 0, "a start from a saved state does not ask")
    session.close()

    # --- (M1) every model the add-on carries loads, predicts, and predicts what the reference says ---
    write = "--write-expected-models" in sys.argv
    stored = {} if write or not os.path.exists(EXPECTED_MODELS) else json.load(open(EXPECTED_MODELS))
    for kind in reversed(models.ENGINE_KINDS):  # (the state saved last is always another model's)
        session = Session(col, state_dir, {**EXACT, "model": kind})
        session.start()
        check(session.model == kind and session.built and session.timings["replayed"] == session.count and not session.engine.errors, f"model {kind}: loaded, and its state built from the history (the state saved for another model is not used) ({session.engine.errors[:2]})")
        got = session.engine.query(reference_cards, synthetic.QUERY_AT)
        check(len(got) >= 50 and all(0.0 < p < 1.0 for p in got.values()), f"model {kind}: predicts ({len(got)} cards)")
        if write:
            stored[kind] = {str(cid - synthetic.SHIFT_MS): round(p, 6) for cid, p in got.items()}
        want = {int(k) + synthetic.SHIFT_MS: v for k, v in stored.get(kind, {}).items()}
        check(set(want) == set(got), f"model {kind}: the same cards as in expected_predictions_models.json")
        worst = max(abs(got[cid] - want[cid]) for cid in want)
        # compact_lowrank 6-bit low-rank solves (notably big models like sm99) vary up to ~0.007 across CPUs/BLAS
        check(worst < 0.01, f"model {kind}: predictions equal the reference (worst difference {worst:.5f})")
        print(f"model {kind}: replay {session.timings['replay']:.1f} s, {len(want)} cards compared, worst difference from the reference {worst:.5f}")
        session.close()
    if write:
        json.dump(stored, open(EXPECTED_MODELS, "w"), indent=0)
        print("wrote", EXPECTED_MODELS)
    small, tiny, big = (stored[kind] for kind in ("sm113", "sm130io", "sm99"))
    check(small != tiny and small != big and stored["sm99"] != stored["legacy"] and stored["sm113"] != stored["sm118"] and stored["sm130io"] != stored["sm130th"], "and the models differ from one another")
    col.close()


def undo_by_the_engine(path: str, info: dict) -> None:
    """Answers taken back by the engine's `undo` (session.py, `_take_back`)
    against the way before it, which stays as the fallback (`_reload`: the
    saved state loaded again, what is left of the log given again): the same
    state to the byte, the same predictions as a replay of the review log as
    it is, the same bookkeeping and queue. For one answer, three at once, an
    undo with another step between, redo, an answer the saved state holds, an
    answer made while the model was starting, and where `undo` cannot be used."""
    work = os.path.join(WORK, "undo")
    os.makedirs(work)
    target = os.path.join(work, "collection.anki2")
    shutil.copy(path, target)
    col = Collection(target)
    col.decks.select(info["decks"]["Alpha"])
    later = int(time.time() * 1000) + 3 * 86_400_000  # a time after every answer the test gives
    state_file = os.path.join(work, "compare.state")
    # every prediction for one moment, so that the two ways can be compared by their queues as well
    with still_clock():
        _undo_by_the_engine(col, info, work, later, state_file)
    col.close()
    shutil.rmtree(work)


class still_clock:
    """The session's clock standing still at an hour from now: every
    prediction it makes is for that moment, made twice the same."""

    def __init__(self):
        self.at = time.time() + 3600

    def time(self):
        return self.at

    def sleep(self, seconds):
        time.sleep(seconds)

    def __enter__(self):
        from rwkv_review import session as session_module

        self.module = session_module
        session_module.time = self
        return self

    def __exit__(self, *_exc):
        self.module.time = time


def start_with_the_log_read_meanwhile(path: str, info: dict) -> None:
    """A later start that loads the saved state and predicts every card from
    it while the review log is read (session.py, `_LoadAhead`), against the
    start of before, one step after the other (`fast_paths` off): the same
    state to the byte, the same predictions, bookkeeping and candidates.
    With the saved state that of the whole log, with answers since it, with
    a history changed in the middle, with its file gone, of another model."""
    work = os.path.join(WORK, "starts")
    os.makedirs(work)
    target = os.path.join(work, "collection.anki2")
    shutil.copy(path, target)
    col = Collection(target)
    state_dir = os.path.join(work, "state")
    state_file = os.path.join(work, "compare.state")
    later = int(time.time() * 1000) + 3 * 86_400_000
    cards = sorted(col.db.list("select id from cards where type = 2"))

    def started(fast, **config):
        session = Session(col, state_dir, {**EXACT, **config})
        session.fast_paths = fast
        session.start()
        session.engine.save(state_file)
        with open(state_file, "rb") as file:
            state = file.read()
        os.remove(state_file)
        out = {
            "state": state,
            "recall": session.engine.query(cards, later),
            "scores": dict(session.scores),
            "ids": list(session.ids),
            "count": (session.count, session.last_id, session.saved_count, list(session._saved_ids), session.timings["replayed"]),
            "previous": dict(session.previous),
            "last_answer": dict(session.last_answer),
            "log_mark": session._log_mark,
            "cards": dict(session.cards),
            "presets": dict(session.presets),
            "built": session.built,
        }
        return session, out

    def both(label, prepare=lambda: None, ahead=True, **config):
        prepare()
        saved = {name: open(os.path.join(state_dir, name), "rb").read() for name in os.listdir(state_dir) if name.startswith("model.")}
        session, new = started(True, **config)
        check(("load_state" in session.timings) == ahead, f"{label}: the state loaded while the log is read" if ahead else f"{label}: nothing loaded")
        session.close(save=False)
        for name in os.listdir(state_dir):  # as it was before the first of the two starts
            if name.startswith("model."):
                os.remove(os.path.join(state_dir, name))
        for name, data in saved.items():
            open(os.path.join(state_dir, name), "wb").write(data)
        session, old = started(False, **config)
        session.close(save=False)
        differ = [key for key in new if new[key] != old[key]]
        check(not differ, f"{label}: the same state to the byte, predictions, bookkeeping and candidates as the start of before ({differ})")
        return new

    with still_clock():
        first = Session(col, state_dir, EXACT)
        first.start()
        first.close()
        new = both("the saved state is that of the whole log")
        check(new["count"][4] == 0, "nothing replayed")

        def answers_since():
            some = cards[:5]
            now = int(time.time() * 1000)
            col.db.executemany(
                "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type) values (?,?,?,?,?,?,?,?,?)",
                [(now + index, cid, -1, 3, 10, 5, 2500, 4000, 1) for index, cid in enumerate(some)],
            )

        new = both("answers since the save (from another device, say)", answers_since)
        check(new["count"][4] == 5, "they are replayed")

        def changed_in_the_middle():
            middle = col.db.first("select id, cid from revlog where ease between 1 and 4 order by id limit 1 offset 9000")
            col.db.execute("insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type) values (?,?,?,?,?,?,?,?,?)", middle[0] + 1, middle[1], -1, 3, 5, 3, 2500, 5000, 1)

        new = both("a history changed in the middle", changed_in_the_middle)
        check(new["count"][4] == new["count"][0] and new["built"], "it is replayed whole")

        def file_gone():
            os.remove(os.path.join(state_dir, "model.state"))

        new = both("the state's file gone", file_gone, ahead=False)
        check(new["count"][4] == new["count"][0], "it is replayed whole")
        both("a state of another model", ahead=False, model="tiny", precision="int8")
        first = Session(col, state_dir, EXACT)
        first.start()  # (a state of the whole log again)
        first.close()
        col.close()

        # A sync brought a review older than answers the engine has: the state is no
        # longer one the history begins with. Closed (the add-on is started again after
        # such a sync), it was saved all the same and the next start replayed the whole
        # history; now the state saved before is kept, and the start goes on from it.
        def after_a_sync(fast):
            here = os.path.join(work, f"sync-{fast}")
            os.makedirs(here)
            shutil.copy(target, os.path.join(here, "collection.anki2"))
            shutil.copytree(state_dir, os.path.join(here, "state"))
            other = Collection(os.path.join(here, "collection.anki2"))
            session = Session(other, os.path.join(here, "state"), EXACT)
            session.fast_paths = fast
            session.start()
            base = other.db.scalar("select max(id) from revlog") + 1000
            rows = [(base + 10 * index, cid, -1, 3, 10, 5, 2500, 4000, 1) for index, cid in enumerate(cards[10:13], start=1)]
            other.db.executemany("insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type) values (?,?,?,?,?,?,?,?,?)", rows)
            session.sync()
            meta = open(session.meta_path, "rb").read()
            other.db.execute("insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type) values (?,?,?,?,?,?,?,?,?)", base + 15, cards[20], -1, 2, 10, 5, 2500, 4000, 1)
            check(not session.log_unchanged(), "a review older than the newest the engine has is noticed")
            session.close()
            kept = open(session.meta_path, "rb").read() == meta
            session = Session(other, os.path.join(here, "state"), EXACT)
            session.fast_paths = fast
            session.start()
            out = (kept, session.timings["replayed"], session.count, session.engine.query(cards, later), dict(session.previous), list(session.ids))
            session.close(save=False)
            other.close()
            return out

        new, old = after_a_sync(True), after_a_sync(False)
        check(new[0] and new[1] == 4 and not old[0] and old[1] == old[2], f"the saved state kept, four reviews replayed at the next start, where it was the whole history ({new[:3]}, {old[:3]})")
        check(new[2:] == old[2:], "and the same predictions and bookkeeping as after the replay of the whole history")
    shutil.rmtree(work)




def _undo_by_the_engine(col, info, work, later, state_file):
    alpha = info["decks"]["Alpha"]
    alpha_ids = list(col.decks.deck_and_child_ids(alpha))
    target = col.path

    # history.latest_answers against the query it stands for, with rows without a rating last
    check(history.latest_answers(col) == dict(col.db.all(history.LATEST_ANSWERS_SQL)), "each card's latest answer, read through the index: what the query over every row gives")
    scratch = os.path.join(work, "scratch.anki2")
    shutil.copy(target, scratch)
    other = Collection(scratch)
    newest = other.db.scalar("select max(id) from revlog")
    some = other.db.list("select distinct cid from revlog order by cid")
    rows = [(newest + 10 * index + 1, cid, -1, 0, 5, 3, 2500, 0, 5) for index, cid in enumerate(some[::3])]  # rescheduled
    rows += [(newest + 10 * index + 2, cid, -1, 0, 0, 3, 0, 0, 4) for index, cid in enumerate(some[::9])]  # and a Forget after it
    rows.append((newest + 10**7, 777, -1, 0, 0, 0, 0, 0, 4))  # a card with no answer at all
    other.db.executemany("insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type) values (?,?,?,?,?,?,?,?,?)", rows)
    check(history.latest_answers(other) == dict(other.db.all(history.LATEST_ANSWERS_SQL)), "also where a card's latest rows have no rating, one or two of them, and for a card with no answer")
    other.close()

    session = Session(col, os.path.join(work, "state"), EXACT)
    session.start()
    cards = sorted(c for c, card in session.cards.items() if card.on and card.deck in alpha_ids)
    rng = random.Random(7)
    chosen = iter(rng.sample(cards, 60))

    def give(rating=CardAnswer.GOOD):
        """An answer to a card the test chooses (no queue built: Anki takes any card)."""
        cid = next(chosen)
        card = col.get_card(cid)
        card.start_timer()
        built = col.sched.build_answer(card=card, states=col._backend.get_scheduling_states(cid), rating=rating)
        built.milliseconds_taken = 5000
        col.sched.answer_card(built)
        time.sleep(0.002)  # (review ids are times)
        return cid

    def pick():
        return session.pick(alpha, alpha_ids)

    def snapshot():
        """What the session holds and the engine predicts."""
        session.wait_for_refresh()
        session.engine.save(state_file)
        with open(state_file, "rb") as file:
            state = file.read()
        os.remove(state_file)
        return {
            "state": state,
            "recall": session.engine.query(cards, later),
            "ids": list(session.ids),
            "count": (session.count, session.engine.stats()["reviews"], session.last_id),
            "previous": dict(session.previous),
            "previous_undo": list(session._previous_undo),
            "last_answer": dict(session.last_answer),
            "log_mark": session._log_mark,
            "undone": session.undone,
            "after_rollback": sorted(session._after_rollback),
            "needs_rebuild": session.needs_rebuild,
            "mix": list(session.mix),
            "cards": dict(session.cards),
        }

    def differing(one, two, leave=()):
        return [key for key in one if key not in leave and one[key] != two[key]]

    def replayed_recall():
        """The model's predictions after a replay of the review log as it is, in an engine of its own."""
        fresh = engine.Engine(session.model, session.config["precision"], synthetic.DAY0)
        try:
            fresh.add(history.reviews(col), history.deck_presets(col))
            fresh.stats(timeout=600)
            return fresh.query(cards, later)
        finally:
            fresh.close()

    def both_ways(label, undo, redo, leave=()):
        """`undo` taken back by the engine, then (after `redo`) by loading the saved state."""
        session.fast_paths = True
        by_engine, reloads = session.timings.get("undone_by_engine", 0), session.timings.get("reloads", 0)
        undo()
        head = pick()
        new = snapshot()
        new["head"], new["queue"], new["due"] = head, list(session.queue_ids), session.due_count
        check(session.timings.get("undone_by_engine", 0) == by_engine + 1 and session.timings.get("reloads", 0) == reloads, f"{label}: taken back by the engine's undo")
        redo()
        pick()
        session.fast_paths = False
        undo()
        head = pick()
        old = snapshot()
        old["head"], old["queue"], old["due"] = head, list(session.queue_ids), session.due_count
        check(session.timings.get("reloads", 0) == reloads + 1, f"{label}: and the old way, for the comparison")
        session.fast_paths = True
        check(not differing(new, old, leave), f"{label}: the same state to the byte, predictions, bookkeeping and queue either way ({differing(new, old, leave)})")
        return new

    # one answer, the one given since the save
    pick()
    session.save()
    before = snapshot()
    give()
    pick()
    answered = snapshot()
    new = both_ways("one answer", col.undo, col.redo)
    check(new["state"] == before["state"] and new["ids"] == before["ids"] and new["previous"] == before["previous"], "the state is the one saved before the answer, byte for byte")
    check(new["recall"] == replayed_recall(), "and predicts what a replay of the review log as it is predicts")
    col.redo()
    pick()
    check(snapshot()["state"] == answered["state"], "redo: the answer given again, the state as it was after it")

    # three answers undone at once; an undo with another step between
    session.save()
    before = snapshot()
    for _ in range(3):
        give(CardAnswer.AGAIN if rng.random() < 0.3 else CardAnswer.GOOD)
        pick()

    def undo_three():
        for _ in range(3):
            col.undo()

    def redo_three():
        for _ in range(3):
            col.redo()

    new = both_ways("three answers at once", undo_three, redo_three)
    check(new["state"] == before["state"] and new["count"] == before["count"], "the state of before the three, byte for byte")
    redo_three()
    pick()
    session.save()
    give()
    pick()
    suspended = cards[0]

    def suspend_then_undo_both():
        col.sched.suspend_cards([suspended])
        col.undo()
        col.undo()

    both_ways("an undo with another step between", suspend_then_undo_both, col.redo)
    col.redo()
    pick()

    # One answer of several since the save. The old way gives the others again, and the
    # pick then counts them as answers just made: here (every card predicted again before
    # the next) it predicts all before the queue, where the engine's undo, as the old way
    # with nothing given again, predicts again the cards answered since the save. The
    # card shown, the state and the predictions are the same.
    session.save()
    for _ in range(3):
        give()
        pick()
    new = both_ways("the last of three answers", col.undo, col.redo, leave=("queue", "due"))
    check(new["recall"] == replayed_recall(), "and predicts what a replay of the review log as it is predicts")
    col.redo()
    pick()

    # an answer the saved state holds: taken back all the same; the saved state is then
    # written again on the way out, where the old way asked for a replay at the next start
    give()
    pick()
    session.save()
    col.undo()
    pick()
    held = snapshot()
    check(session.timings["undone_by_engine"] >= 5 and not session.needs_rebuild and session._saved_ahead, "an answer the saved state holds: taken back by the engine, no replay asked for")
    check(held["recall"] == replayed_recall(), "and the predictions are those of a replay")
    session.close()
    session = Session(col, os.path.join(work, "state"), EXACT)
    session.start()
    check(session.timings["replayed"] == 0 and session.engine.query(cards, later) == held["recall"], "the state saved on the way out is loaded at the next start, with the same predictions")
    # the old way, as before: the saved state loaded again holds the answer, a replay next time
    give()
    pick()
    session.save()
    session.fast_paths = False
    col.undo()
    pick()
    check(session.needs_rebuild and session.timings["reloads"] == 1 and session.count == session.engine.stats()["reviews"] - 1, "the old way: the saved state with the answer in it, one answer too many, a replay asked for")
    session.fast_paths = True
    session.close()
    check(not os.path.exists(session.meta_path), "and the saved state is not kept")

    # an answer made while the model was starting: given at the first pick, taken back by the engine
    session = Session(col, os.path.join(work, "state"), EXACT)
    meanwhile = []
    session.start(replayed=lambda done, total: meanwhile.append(give()) if not meanwhile else None)
    check(meanwhile and session.count == len(history.reviews(col)) - 1, "an answer made while the model was starting is not in the start's state")
    pick()
    check(session.count == len(history.reviews(col)) and session.engine.stats()["frames"] >= 1, "the first pick gives it, so that it can be taken back")
    col.undo()
    pick()
    check(session.timings.get("undone_by_engine") == 1 and session.engine.query(cards, later) == replayed_recall(), "undone: taken back by the engine, the predictions those of a replay")

    # where undo cannot be used: answers given to the engine all at once (a replay), more than
    # the engine keeps, an engine without undo; the old way then, with the same result
    for _ in range(9):
        give()
    pick()
    col.undo()
    pick()
    check(session.timings.get("reloads") == 1 and session.engine.query(cards, later) == replayed_recall(), "nine answers given together: the engine cannot take one back, the saved state is loaded")
    give()
    pick()
    refused = session.engine.undo
    session.engine.undo = lambda **_: (_ for _ in ()).throw(EngineError("unknown op: undo"))
    col.undo()
    pick()
    check(session.timings.get("reloads") == 2 and session.failures == 0, "an engine that refuses undo: the saved state is loaded")
    session.engine.undo = refused
    session.close()


def single_deck() -> None:
    """A collection with one deck: nothing else to select before an answer."""
    path = os.path.join(WORK, "single.anki2")
    col = Collection(path)
    model = col.models.by_name("Basic")
    for index in range(40):
        note = col.new_note(model)
        note["Front"], note["Back"] = f"q{index}", "a"
        col.add_note(note, 1)
    today = col.sched.today
    now = int(time.time() * 1000)
    rows = []
    for index, cid in enumerate(col.db.list("select id from cards order by id")):
        for back in (40, 20 + index % 7):  # two reviews, days ago
            rows.append((now - back * 86_400_000 + index * 1000, cid, -1, 3, 10, 5, 2500, 6000, 1))
        col.db.execute("update cards set type = 2, queue = 2, due = ?, ivl = 30, factor = 2500, reps = 2 where id = ?", today + 5 + index % 3, cid)
    col.db.executemany("insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type) values (?,?,?,?,?,?,?,?,?)", rows)
    check(len(col.decks.all_names_and_ids()) == 1, "a collection with a single deck")
    session = Session(col, os.path.join(WORK, "single-state"), EXACT)
    session.start()
    conf = col.decks.get_config(1)
    conf["desiredRetention"] = 0.99
    col.decks.update_config(conf)
    check(not session.targets and not session.scores and not settings.in_use(col.decks.all_config(), False), "a collection that never met the fork: no preset uses RWKV-Instant, no card is ranked")
    settings.write_preset(col, 1, enabled=True, min_other_answers=0, min_seconds=0, minimum_per_day=10)
    session.settings_changed()
    patch.install(lambda: session)
    col.decks.select(1)
    check(session.pick(1, [1]) is not None and len(session.targets) == 40 == len(session.scores), f"RWKV-Instant turned on for a preset while the model runs: its cards are predicted before the first of them is shown ({len(session.scores)} of {len(session.targets)})")
    flips = patch.state.flips
    for _ in range(4):
        out = col.sched.get_queued_cards()
        check(len(out.cards) == 1 and out.cards[0].queue == QueuedCards.REVIEW, f"the model's card, though Anki has none due by date (count {out.review_count}, {session.status})")
        patch._original_queue(col.sched, fetch_limit=1, intraday_learning_only=False)  # as if Anki had built a queue of its own
        patch.state.queue_built, patch.state.top = True, 0
        answer(col, out.cards[0], CardAnswer.GOOD)
        check(col.undo_status().undo == col.tr.actions_answer_card(), "answered as one undo step")
    check(patch.state.flips == flips + 4 and patch.state.refused == 0 and col.decks.get_current_id() == 1, "the queue is dropped without another deck, and the deck stays selected")
    count = col.db.scalar("select count() from revlog")
    col.undo()
    check(col.db.scalar("select count() from revlog") == count - 1 and col.decks.get_current_id() == 1, "undo takes back one answer")
    check(session.failures == 0, f"no failures ({session.last_error})")
    session.close()
    patch.uninstall()
    col.close()


def filtered_deck_answers() -> None:
    """The second way of answering a card Anki would not have shown first:
    alone in the add-on's filtered deck (patch.py). It must leave the card,
    the review log and the day's counts exactly as the first way does, be one
    undo step, and take over by itself when an Anki refuses the first way."""
    path = os.path.join(WORK, "filtered.anki2")
    info = synthetic.build(path)
    col = Collection(path)
    alpha, beta = info["decks"]["Alpha"], info["decks"]["Beta"]
    turn_on(col, info["presets"]["steps"])
    # Anki spreads due dates over days by what is already due on each; an undone answer
    # is not taken out of that count, so the same answer given twice would differ by a day.
    col.set_config("loadBalancerEnabled", False)
    session = Session(col, os.path.join(WORK, "filtered-state"), EXACT)
    session.start()
    patch.install(lambda: session)
    card_columns = "did, odid, odue, type, queue, due, ivl, factor, reps, lapses, left, flags, data"

    def snapshot(cid):
        row = list(col.db.first(f"select {card_columns} from cards where id = ?", cid))
        data = json.loads(row[-1] or "{}")
        data.pop("lrt", None)  # the second the answer was given
        row[-1] = json.dumps(data, sort_keys=True)
        if row[4] == 1:  # in a step: due at a time of day, a few seconds apart between two answers
            row[5] = "a time"
        log = col.db.all("select ease, ivl, lastIvl, factor, time, type from revlog where cid = ? order by id", cid)
        counts = {}
        for deck in col.decks.all():
            if not deck.get("dyn"):
                counts[deck["id"]] = (deck["revToday"], deck["newToday"], deck["lrnToday"])
        return row, log, counts

    def shown(method, want=None, queue=None):
        """The card the add-on shows, to be answered `method`'s way, and as
        if Anki had built a queue of its own with another card on top."""
        session.config["answer_method"] = method
        out = col.sched.get_queued_cards()
        check(len(out.cards) == 1, f"a card to show ({method}; {session.status})")
        top = out.cards[0]
        if want is not None:
            check(top.card.id == want, "after the undo the same card is shown")
        if queue is not None:
            check(top.queue == queue, f"the kind of card wanted ({top.queue}, not {queue})")
        patch._original_queue(col.sched, fetch_limit=1, intraday_learning_only=False)
        patch.state.queue_built, patch.state.top = True, 0
        return top

    def in_fallback_deck():
        did = col.decks.id_for_name(patch.FALLBACK_DECK)
        return col.db.scalar("select count() from cards where did = ?", did) if did else 0

    def both_ways(deck, rating, what, queue=None):
        col.decks.select(deck)
        rows = col.db.scalar("select count() from revlog")
        top = shown(patch.SWITCH, queue=queue)
        cid = top.card.id
        before = snapshot(cid)
        answer(col, top, rating)
        first = snapshot(cid)
        col.undo()
        check(snapshot(cid) == before, f"{what}: undone")
        through = patch.state.through_filtered
        top = shown(patch.FILTERED, want=cid)
        answer(col, top, rating)
        check(patch.state.through_filtered == through + 1, f"{what}: answered through the filtered deck")
        second = snapshot(cid)
        check(second[0] == first[0], f"{what}: the card is as after an answer the first way ({first[0]} / {second[0]})")
        check(second[1] == first[1], f"{what}: the review log too ({first[1][-1]} / {second[1][-1]})")
        check(second[2] == first[2], f"{what}: and what was studied today, per deck")
        check(col.decks.get_current_id() == deck and in_fallback_deck() == 0, f"{what}: the deck studied is selected again, the filtered deck is empty")
        check(col.undo_status().undo == col.tr.actions_answer_card(), f"{what}: one undo step")
        col.undo()
        check(snapshot(cid) == before and col.db.scalar("select count() from revlog") == rows and col.decks.get_current_id() == deck, f"{what}: undo takes all of it back")
        answer(col, shown(patch.FILTERED, want=cid), rating)
        return cid

    # Beta's preset has a relearning step, Alpha's none.
    seen = set()
    for deck, name in ((beta, "with steps"), (alpha, "no steps")):
        for rating, button in ((CardAnswer.GOOD, "Good"), (CardAnswer.AGAIN, "Again"), (CardAnswer.HARD, "Hard"), (CardAnswer.EASY, "Easy")):
            seen.add(both_ways(deck, rating, f"{button}, preset {name}", QueuedCards.REVIEW))
    check(len(seen) == 8, "eight different review cards were answered both ways")
    # (S10) a repeat of the day answered through the filtered deck is taken off the day's count too
    settings.write_same_day_limit(col, col.decks.config_dict_for_deck_id(alpha)["id"], True)
    session.settings_changed()
    col.decks.select(alpha)
    shown(patch.FILTERED)
    tree_ids = set(col.decks.deck_and_child_ids(alpha))
    repeat, home = next((c, row[0]) for c in sorted(seen) for row in [col.db.first("select did, queue from cards where id = ?", c)] if row[1] == 2 and row[0] in tree_ids)
    entry = QueuedCards().cards.add()
    entry.card.CopyFrom(col._backend.get_card(repeat))
    entry.states.CopyFrom(col._backend.get_scheduling_states(repeat))
    studied = lambda: (col.decks.get(home)["revToday"][1], col.decks.get(alpha)["revToday"][1])  # noqa: E731
    was, through, rows = studied(), patch.state.through_filtered, col.db.scalar("select count() from revlog")
    answer(col, entry, CardAnswer.GOOD)
    check(patch.state.through_filtered == through + 1 and col.db.scalar("select count() from revlog") == rows + 1 and studied() == was, f"a repeat of the day through the filtered deck: answered, and not counted as a review of the day, in its deck or the deck above ({was}, {studied()})")
    check(col.undo_status().undo == col.tr.actions_answer_card() and in_fallback_deck() == 0, "in one undo step")
    col.undo()
    check(col.db.scalar("select count() from revlog") == rows and studied() == was, "which undo takes back")
    settings.write_same_day_limit(col, col.decks.config_dict_for_deck_id(alpha)["id"], False)
    session.settings_changed()
    # a new card, shown before the reviews
    for deck, name in ((beta, "with steps"), (alpha, "no steps")):
        for index in range(3):
            note = col.new_note(col.models.by_name("Basic"))
            note["Front"], note["Back"] = f"new {name} {index}", "x"
            col.add_note(note, deck)
        conf = col.decks.config_dict_for_deck_id(deck)
        conf["newMix"] = settings.BEFORE_REVIEWS
        conf["new"]["perDay"] = 50
        col.decks.update_config(conf)
        session.settings_changed()
        both_ways(deck, CardAnswer.GOOD, f"a new card, preset {name}", QueuedCards.NEW)
    check(session.failures == 0 and patch.state.refused == 0, f"no failures, nothing refused ({session.last_error})")

    # An Anki that builds its queue before it takes an answer: the first way
    # is refused there whatever is done before.
    real_answer = patch._original_answer

    def strict(sched, input):
        patch._original_queue(sched, fetch_limit=1, intraday_learning_only=False)
        return real_answer(sched, input)

    patch._original_answer = strict
    conf = col.decks.config_dict_for_deck_id(alpha)
    conf["newMix"] = settings.AFTER_REVIEWS
    col.decks.update_config(conf)
    session.settings_changed()
    col.decks.select(alpha)
    rows, through, told = col.db.scalar("select count() from revlog"), patch.state.through_filtered, []
    patch.state.on_fallback = lambda: told.append(1)
    top = shown(patch.SWITCH)
    try:
        answer(col, top, CardAnswer.GOOD)
        refused = False
    except Exception as err:
        refused = "top of queue" in str(err)
    check(refused and col.db.scalar("select count() from revlog") == rows and not patch.state.fell_back, '"switch" never uses the filtered deck: such an Anki refuses the answer')
    for index in range(6):
        top = shown(patch.AUTO)
        answer(col, top, CardAnswer.GOOD)
        check(col.decks.get_current_id() == alpha and in_fallback_deck() == 0, "the deck studied stays selected")
    check(patch.state.fell_back and told == [1], "the first refusal turns the filtered deck on, and the user is told once")
    check(col.db.scalar("select count() from revlog") == rows + 6 and patch.state.through_filtered == through + 6, "and every answer went through, the first one too")
    check(col.undo_status().undo == col.tr.actions_answer_card(), "one undo step per answer there too")
    col.undo()
    check(col.db.scalar("select count() from revlog") == rows + 5, "undo takes back one answer")
    check(session.failures == 0, f"no failures ({session.last_error})")
    patch._original_answer = real_answer
    patch.state.on_fallback = None
    # A deck that is not a filtered one has the add-on's deck name (the add-on's own
    # was renamed, say): answers must not fail for that.
    own = col.decks.get(col.decks.id_for_name(patch.FALLBACK_DECK))
    own["name"] = "kept by the user"
    col.decks.save(own)
    taken = col.decks.id(patch.FALLBACK_DECK)
    rows, through = col.db.scalar("select count() from revlog"), patch.state.through_filtered
    try:
        answer(col, shown(patch.FILTERED), CardAnswer.GOOD)
        failed = ""
    except Exception as err:
        failed = str(err)
    check(not failed and col.db.scalar("select count() from revlog") == rows + 1 and patch.state.through_filtered == through + 1, f"a normal deck with the filtered deck's name does not stop the answers ({failed})")
    check(not col.decks.get(taken)["dyn"] and col.db.scalar("select count() from cards where did = ?", taken) == 0 and col.decks.get_current_id() == alpha, "and is left alone")
    answer(col, shown(patch.FILTERED), CardAnswer.GOOD)
    filtered = [deck for deck in col.decks.all() if deck["dyn"] and deck["name"].startswith(patch.FALLBACK_DECK)]
    check(len(filtered) == 1 and patch.state.through_filtered == through + 2, "the add-on's deck gets the next free name, once")
    print(f"filtered deck: {patch.state.through_filtered} answers through it")
    session.close()
    patch.uninstall()
    col.close()


def searches_and_filtered_decks() -> None:
    """(WP8) The fork's search terms in Anki's searches (B1 prop:rwkv:r,
    prop:rwkv-curve:r; B2 is:rwkv:due, is:rwkv-curve:due) and filtered decks
    built with them (S23, without the order). Expected results are worked
    out here from the engine and the fork's rules, not by the add-on's code."""
    from anki import stats_pb2
    from anki.collection import SearchNode
    from anki.decks import FilteredDeckConfig
    from anki.errors import SearchError
    from rwkv_review import searches

    path = os.path.join(WORK, "searches.anki2")
    info = synthetic.build(path)
    col = Collection(path)
    decks, presets = info["decks"], info["presets"]
    alpha, one, two, beta, gamma = (decks[name] for name in ("Alpha", "Alpha::one", "Alpha::two", "Beta", "Gamma"))
    plain, steps = presets["plain"], presets["steps"]
    tr = col.tr
    searches.install(lambda: None)

    def refusal(call) -> str | None:
        try:
            call()
        except SearchError as err:
            return str(err)
        return None

    # --- the fork's syntax: written back as its normalize_search writes it (its own examples first) ---
    for given, written in (
        ("prop:rwkv:r<0.80", "prop:rwkv:r<0.8"),
        ("prop:rwkv-curve:r=0.70", "prop:rwkv-curve:r=0.7"),
        ("prop:rwkv:r>=0.8", "prop:rwkv:r>=0.8"),
        ("is:rwkv:due", "is:rwkv:due"),
        ("is:rwkv-curve:due", "is:rwkv-curve:due"),
        ('-PROP:rwkv:r!=.5   (deck:Alpha or "is:rwkv:due")', "-prop:rwkv:r!=0.5 (deck:Alpha OR is:rwkv:due)"),
        ("prop:rwkv:r<=1e-3 IS:rwkv-curve:due", "prop:rwkv:r<=0.001 is:rwkv-curve:due"),
        ('prop:"rwkv-curve:r>0.25"', "prop:rwkv-curve:r>0.25"),
        ("prop:rwkv:r>+0.9000000001", "prop:rwkv:r>0.9"),
    ):
        check(col.build_search_string(given) == written, f"the fork's terms normalised as the fork writes them: {given!r} → {col.build_search_string(given)!r}")
    # and refused as the fork refuses them, in its words
    bad_number = tr.search_invalid_search(reason=tr.search_invalid_number(context="rwkv:r<abc", provided="abc"))
    check(refusal(lambda: col.build_search_string("deck:Alpha prop:rwkv:r<abc")) == bad_number, "a number the fork cannot read: its message")
    check(refusal(lambda: col.find_cards("prop:rwkv-curve:r~0.5")) == tr.search_invalid_search(reason=tr.search_invalid_prop_operator(val="rwkv-curve:r")), "no comparison: the fork's message")
    stock_flag = refusal(lambda: col.build_search_string("flag:9"))
    check(stock_flag is not None and refusal(lambda: col.build_search_string("flag:9 prop:rwkv:r<abc")) == stock_flag and refusal(lambda: col.build_search_string("prop:rwkv:r<abc flag:9")) == bad_number, "the first fault in the search is the one reported, as by the fork's parser")
    unclosed = refusal(lambda: col.build_search_string("deck:x (deck:Alpha"))
    check(unclosed is not None and refusal(lambda: col.find_cards("prop:rwkv:r<0.9 (deck:Alpha")) == unclosed, "a search that is not well formed: Anki's own message for it")
    check(refusal(lambda: col.find_cards("is:RWKV:due")) == refusal(lambda: col._backend.build_search_string(SearchNode(parsable_text="is:RWKV:due"))) is not None, "the values are case-sensitive, as in the fork; a key is not")
    # where the add-on does not see the search, the backend refuses the term as it refuses any it does not know
    outside = refusal(lambda: col._backend.build_search_string(SearchNode(parsable_text="prop:rwkv:r<0.9")))
    check(outside == refusal(lambda: col._backend.build_search_string(SearchNode(parsable_text="prop:rx<0.9"))) is not None, f"the backend alone: stock Anki's refusal of a property it does not know ({outside})")
    check(col.build_search_string(col.group_searches("prop:rwkv:r<0.9", SearchNode(parsable_text="is:rwkv:due"), joiner="OR"), SearchNode(card_state=SearchNode.CARD_STATE_SUSPENDED)) == "(prop:rwkv:r<0.9 OR is:rwkv:due) is:suspended", "search nodes joined as the filtered deck window joins them")
    check(col.join_searches(SearchNode(parsable_text="-prop:rwkv:r<0.9"), SearchNode(deck="Beta"), "AND") == "-prop:rwkv:r<0.9 deck:Beta", "and as the Browser's sidebar joins them")
    check(col.replace_in_search_node(SearchNode(parsable_text="deck:Alpha is:rwkv-curve:due"), SearchNode(deck="Beta")) == "deck:Beta is:rwkv-curve:due", "and replaces a part")

    # --- without the model: no card has a score ---
    everything = set(col.find_cards(""))
    check(not col.find_cards("prop:rwkv:r<2") and not col.find_cards("-prop:rwkv:r<2") and set(col.find_cards("-is:rwkv:due")) == everything, "without the model no card has a score: a prop: term matches none, negated or not; -is:rwkv:due every card")

    def filtered(name, *terms, deck_id=0):
        fd = col.sched.get_or_create_filtered_deck(deck_id)
        fd.name = name
        del fd.config.search_terms[:]
        for text, limit in terms:
            fd.config.search_terms.append(FilteredDeckConfig.SearchTerm(search=text, limit=limit, order=FilteredDeckConfig.SearchTerm.Order.RANDOM))
        return col.sched.add_or_update_filtered_deck(fd)

    try:
        filtered("RWKV low", ("deck:Alpha prop:rwkv:r<0.9", 9999))
        failed = None
    except RuntimeError as err:
        failed = str(err)
    check(failed == searches.PREPARATION_FAILED and not col.decks.by_name("RWKV low"), f"a filtered deck that needs the model while it is not there: the fork's message, nothing built ({failed})")

    # --- the model running: RWKV-Curve for Beta's preset, and as Alpha's fallback ---
    model = col.models.by_name("Basic")
    fresh = []
    for index, home in enumerate((one, one, one, beta)):
        note = col.new_note(model)
        note["Front"], note["Back"] = f"search {index}", "b"
        col.add_note(note, home)
        fresh.append(note.cards()[0].id)
    settings.write_preset(col, steps, enabled=False, curve=True, min_other_answers=5, min_seconds=30, minimum_per_day=0)
    conf = col.decks.get_config(plain)
    conf["jschoreels.rwkv"] = {**conf["jschoreels.rwkv"], "rwkv_review_enabled": True}
    col.decks.update_config(conf)
    chosen = models.for_session(col, {}, {})
    session = Session(col, os.path.join(WORK, "searches-state"), {**EXACT, "model": chosen[0], "instant_model": chosen[2]})
    session.start()
    searches.install(lambda: session)
    frozen = int(time.time() * 1000)
    searches._now_ms = lambda: frozen

    def answer_card(cid, rating):
        card = col.get_card(cid)
        card.start_timer()
        built = col.sched.build_answer(card=card, states=col._backend.get_scheduling_states(cid), rating=rating)
        built.milliseconds_taken = 4000
        col.sched.answer_card(built)

    learning = fresh[3]
    answer_card(learning, CardAnswer.AGAIN)  # a new card of Beta into its learning steps
    relearning = col.db.scalar("select id from cards where did = ? and type = 2 and queue = 2 order by id limit 1", beta)
    answer_card(relearning, CardAnswer.AGAIN)  # a review card of Beta into its relearning step
    suspended = info["special"]["suspended"]
    check(col.db.first("select type, queue from cards where id = ?", learning) == [1, 1] and col.db.first("select type, queue from cards where id = ?", relearning) == [3, 1] and col.db.scalar("select queue from cards where id = ?", suspended) == -1, "a card in learning steps, one in relearning steps, a suspended one")

    def expected():
        """Every card's scores now, as the fork prepares them for a search."""
        with session._busy:
            session.sync_for_search()  # the answers given since are in the engine
        configs = {int(c["id"]): c for c in col.decks.all_config()}
        home_conf = {int(d["id"]): configs[int(d["conf"])] for d in col.decks.all() if not d.get("dyn")}
        own = {int(d["id"]): d.get("desiredRetention") for d in col.decks.all() if not d.get("dyn")}
        target = {did: (float(own[did]) / 100 if float(own[did]) > 1 else float(own[did])) if own[did] else float(c.get("desiredRetention", 0.9)) for did, c in home_conf.items()}
        instant_on = {did for did, c in home_conf.items() if settings.preset_settings(c, False).enabled}
        curve_on = {did for did, c in home_conf.items() if settings.curve_enabled(c)}
        rows = col.db.all("select id, nid, type, queue, case when odid != 0 then odid else did end, data from cards")
        kinds = {0: "new", 1: "learning", 2: "review", 3: "relearning"}
        cands = [r for r in rows if r[4] in instant_on | curve_on and ((r[2] == 2 and r[3] in (2, -1)) or (r[2] in (1, 3) and r[3] in (1, 3)) or (r[2] == 0 and r[3] == 0))]
        specs = [{"card": r[0], "note": r[1], "deck": r[4], "preset": int(home_conf[r[4]]["id"]), "state": kinds[r[2]]} for r in cands]
        recall = session.engine.query(specs, frozen)
        curve_specs = [{**s, "target": target[s["deck"]], "enforce_grade_order": settings.enforce_grade_order(home_conf[s["deck"]])} for s in specs if s["deck"] in curve_on]
        predicted = session.engine.predict(curve_specs, frozen)
        return {
            "rows": {r[0]: r for r in rows}, "recall": recall, "predicted": predicted, "target": target, "home_conf": home_conf,
            "instant_on": instant_on, "curve_on": curve_on, "new": {r[0] for r in cands if r[2] == 0},
        }

    e = expected()
    recall, predicted, rows = e["recall"], e["predicted"], e["rows"]
    in_gamma = {cid for cid, r in rows.items() if r[4] == gamma}
    scored = {cid for cid in recall if cid not in e["new"]}
    check(all(abs(predicted[cid].p_recall - recall[cid]) < 1e-6 for cid in predicted if cid in recall) and len(predicted) > 1000, "the engine's predict gives the recall its query gives, card for card (so either can score RWKV-Instant)")
    # (the made-up collection is old: thresholds from its own spread of recall)
    spread = sorted(recall[cid] for cid in scored)
    mid, quarter, high = (f"{spread[int(len(spread) * q)]:.3f}" for q in (0.5, 0.25, 0.75))
    want = {cid for cid in scored if recall[cid] < float(mid)}
    before = (col.db.scalar("select mod from col"), col.db.scalar("select sum(mod) from cards"), col.db.scalar("select count() from revlog"), col.undo_status().last_step)
    started = time.time()
    got = set(col.find_cards(f"prop:rwkv:r<{mid}"))
    took = time.time() - started
    scoring_ms = searches.state.last_ms
    parts = dict(searches.state.timings)
    ids_started = time.time()
    session.engine.query(sorted(scored), frozen)
    by_ids = time.time() - ids_started
    check(got == want and 100 < len(want) < len(scored) and not got & in_gamma, f"prop:rwkv:r<{mid}: the cards whose recall now is below it, of presets with RWKV ({len(got)} of {len(scored)} scored; {len(got ^ want)} differ)")
    check({learning, relearning, suspended} <= scored and set(col.find_cards("prop:rwkv:r<=1")) == scored, "cards in learning and relearning steps and suspended review cards have a score, as in the fork")
    check(not set(col.find_cards("prop:rwkv:r<=1")) & e["new"] and set(col.find_cards("is:new prop:rwkv:r<=1")) == e["new"] and set(fresh[:3]) <= e["new"], "new cards only where the search asks for is:new, as the fork's search_explicitly_includes_new_cards")
    print(f"searches: prop:rwkv:r<{mid} over {len(rows):,} cards ({len(scored) + len(e['new']):,} scored): {took * 1000:.0f} ms, of it {scoring_ms:.0f} ms for the scores and the rewritten search ({parts.get('read', 0) * 1000:.0f} ms reading the cards, {parts.get('engine', 0) * 1000:.0f} ms in the engine; the same cards asked for by id alone: {by_ids * 1000:.0f} ms)")
    v = float(quarter)
    for operator, holds in (("<", lambda p: p < v), (">", lambda p: p > v), ("<=", lambda p: p <= v), (">=", lambda p: p >= v), ("=", lambda p: p == v), ("!=", lambda p: p != v)):
        check(set(col.find_cards(f"prop:rwkv:r{operator}{quarter}")) == {cid for cid in scored if holds(recall[cid])}, f"prop:rwkv:r{operator}{quarter} compares as the fork's SQL does")
    # "=": the fork compares the stored f32 with the number it writes, read as a double
    shown = searches.rust_display(recall[min(scored)])
    check(set(col.find_cards(f"prop:rwkv:r={shown}")) == {cid for cid in scored if recall[cid] == float(shown)}, f"prop:rwkv:r={shown}: equal only where the double of that text is the card's score")
    check(set(col.find_cards(f"-prop:rwkv:r<{mid}")) == scored - want, "negated: the scored cards that do not satisfy it; cards without a score match neither (NULL in the fork's SQL)")
    check(set(col.find_cards(f"-(prop:rwkv:r<{mid} OR deck:Gamma)")) == scored - want, "-(a OR b): as the fork's SQL evaluates it, unknown for cards without a score")
    check(set(col.find_cards(f"-(prop:rwkv:r<{mid} deck:Gamma)")) == everything - in_gamma | set(fresh), "-(a b): true where b is false, whether or not a is known")
    beta_cards = {cid for cid, r in rows.items() if r[4] == beta}
    check(set(col.find_cards(f"deck:Beta prop:rwkv:r<{mid} OR deck:Gamma")) == (want & beta_cards) | in_gamma, "\"and\" before \"or\", as in Anki")
    check(list(col.find_cards(f"prop:rwkv:r<{mid}", order="c.id desc")) == sorted(want, reverse=True), "Anki's order applies")
    check(set(col.find_notes(f"prop:rwkv:r<{mid}")) == {rows[cid][1] for cid in want}, "and notes mode: the notes of those cards")
    curve_scored = {cid for cid, p in predicted.items() if cid not in e["new"] and p.curve_recall is not None}
    curve_spread = sorted(predicted[cid].curve_recall for cid in curve_scored)
    curve_mid = f"{curve_spread[len(curve_spread) // 2]:.3f}"
    curve_want = {cid for cid in curve_scored if predicted[cid].curve_recall < float(curve_mid)}
    started = time.time()
    curve_got = set(col.find_cards(f"prop:rwkv-curve:r<{curve_mid}"))
    print(f"searches: prop:rwkv-curve:r<{curve_mid}: {(time.time() - started) * 1000:.0f} ms ({searches.state.timings.get('engine', 0) * 1000:.0f} ms in the engine, {len(curve_scored):,} cards of RWKV-Curve's presets predicted)")
    check(curve_got == curve_want and 0 < len(curve_want) < len(curve_scored) and all(rows[cid][4] in e["curve_on"] for cid in curve_scored), f"prop:rwkv-curve:r<{curve_mid}: recall by the forgetting curve, cards of RWKV-Curve's presets only ({len(curve_want)} of {len(curve_scored)})")
    check(set(col.find_cards(f"-prop:rwkv-curve:r<{curve_mid}")) == curve_scored - curve_want, "negated likewise")
    check(before == (col.db.scalar("select mod from col"), col.db.scalar("select sum(mod) from cards"), col.db.scalar("select count() from revlog"), col.undo_status().last_step), "a search writes nothing")
    sent = stats_pb2.GraphsRequest.FromString(searches.graphs_request(col, stats_pb2.GraphsRequest(search=f"deck:Beta prop:rwkv:r<{mid}", days=30).SerializeToString()))
    graphs = stats_pb2.GraphsResponse.FromString(col._backend.graphs_raw(sent.SerializeToString()))
    check(sent.days == 30 and set(col.find_cards(sent.search)) == want & beta_cards and sum(getattr(graphs.card_counts.including_inactive, f) for f in ("newCards", "learn", "relearn", "young", "mature", "suspended", "buried")) == len(want & beta_cards), "the statistics page's search: the same cards, and the backend draws them")

    # --- is:rwkv:due, is:rwkv-curve:due: the fork's rules, worked out here ---
    def last_review(cid):
        data = rows[cid][5]
        lrt = json.loads(data).get("lrt") if data and data.startswith("{") else None
        if lrt:
            return int(lrt)
        found = col.db.scalar("select max(id) / 1000 from revlog where cid = ? and ease between 1 and 4 and type in (0, 1, 2, 3, 4, 5) and not (type = 3 and factor = 0)", cid)
        return int(found) if found is not None else None

    def fork_due():
        cut = col.sched.day_cutoff
        same_day = col.all_config().get("fsrsShortTermWithStepsEnabled", True) is not False
        due, curve_due = set(), set()
        recent = {}
        for cid, r in rows.items():
            if not (r[2] == 2 and r[3] == 2):
                continue
            home = r[4]
            last = last_review(cid)
            if home in e["curve_on"] and cid in predicted and predicted[cid].interval is not None and last is not None and (cut - last) // 86_400 >= predicted[cid].interval:
                curve_due.add(cid)
            if home not in e["instant_on"] or cid not in recall or recall[cid] > session_f32(e["target"][home]):
                continue
            if last is not None and last >= cut - 86_400 and not same_day:
                continue
            rules = settings.preset_settings(e["home_conf"][home], False)
            if last is not None and max(0, frozen // 1000 - last) < rules.min_seconds:
                continue
            if rules.min_other_answers > 0:
                if home not in recent:
                    tree = ",".join(str(int(d)) for d in col.decks.deck_and_child_ids(home))
                    recent[home] = set(col.db.list(f"select r.cid from revlog r join cards c on c.id = r.cid where r.ease between 1 and 4 and r.type in (0, 1, 2, 3, 4, 5) and not (r.type = 3 and r.factor = 0) and (case when c.odid != 0 then c.odid else c.did end) in ({tree}) order by r.id desc, r.cid desc limit ?", rules.min_other_answers))
                if cid in recent[home]:
                    continue
            due.add(cid)
        return due, curve_due

    due, curve_due = fork_due()
    check(set(col.find_cards("is:rwkv:due")) == due and 50 < len(due) and not due & in_gamma, f"is:rwkv:due: review cards of RWKV-Instant's presets at or below their target, past the repeat spacing ({len(due)})")
    check(set(col.find_cards("-is:rwkv:due")) == (everything | set(fresh)) - due, "-is:rwkv:due: every other card (true or false for every card)")
    check(set(col.find_cards("is:rwkv-curve:due")) == curve_due and curve_due and all(rows[cid][4] in e["curve_on"] for cid in curve_due), f"is:rwkv-curve:due: whole days since the last answer have reached the curve's interval ({len(curve_due)})")
    # the curve alone (`predict` with "fields"), or, from an engine that does
    # not announce it, the full prediction: the same cards either way
    curve_searches = (f"prop:rwkv-curve:r<{curve_mid}", f"-prop:rwkv-curve:r<{curve_mid}", "is:rwkv-curve:due", "-is:rwkv-curve:due", f"is:rwkv-curve:due OR prop:rwkv-curve:r>{curve_mid}", f"prop:rwkv-curve:r<{curve_mid} OR is:rwkv:due", f"prop:rwkv-curve:r<{curve_mid} prop:rwkv:r<{mid}")
    real_ask = session.engine._ask
    sent = []
    session.engine._ask = lambda request, *a, **k: (request.get("op") == "predict" and sent.append(request.get("fields"))) or real_ask(request, *a, **k)
    lighter, light_ms = {}, {}
    for text in curve_searches:
        started = time.time()
        lighter[text] = set(col.find_cards(text))
        light_ms[text] = (time.time() - started) * 1000
    light_sent, sent[:] = list(sent), []
    session.engine._capabilities = frozenset()  # as an engine without it
    fallback, fallback_ms = {}, {}
    for text in curve_searches:
        started = time.time()
        fallback[text] = set(col.find_cards(text))
        fallback_ms[text] = (time.time() - started) * 1000
    session.engine._capabilities = None
    session.engine._ask = real_ask
    has_fields = engine.PREDICT_FIELDS in session.engine.capabilities()
    check(lighter == fallback and lighter[curve_searches[2]] == curve_due and lighter[curve_searches[0]] == curve_want, "RWKV-Curve's searches: the same cards with the curve alone and with the full prediction")
    check(light_sent == ([["curve_recall", "interval", "s90"]] * 5 + [None, None] if has_fields else [None] * 7) and sent == [None] * 7, f"the curve alone where only it is searched for and the engine has it; the full prediction where recall is searched for too, or the engine lacks it ({light_sent})")
    print("searches: " + "; ".join(f"{text}: {light_ms[text]:.0f} ms, {fallback_ms[text]:.0f} ms by the full prediction" for text in curve_searches[:3]))
    # beside the add-on's own queue for a deck (the predictions there made a moment later)
    session.pick(one, [one])
    queued = {cid for cid in session.queue_ids if cid in session.scores}
    mine = due & {cid for cid, r in rows.items() if r[4] == one and r[0] in session.scores}
    near = {cid for cid in queued ^ mine if abs(session.scores[cid] - e["target"][one]) < 1e-3}
    check(queued ^ mine == near and len(mine) > 20, f"is:rwkv:due holds for the cards the add-on's own queue for the deck has ({len(mine)}; {len(near)} within 0.001 of the target)")

    # the repeat spacing: cards just answered wait for other answers in their own deck
    answered = col.db.list("select id from cards where did = ? and type = 2 and queue = 2 order by id limit 3", one)
    session.pick(one, [one])
    answers_before = session.session_answers
    for cid in answered:
        answer_card(cid, CardAnswer.AGAIN)
    check(all(col.db.first("select type, queue from cards where id = ?", cid) == [2, 2] for cid in answered), "three review cards answered Again, still review cards (the preset has no relearning steps)")
    deck_one = col.decks.get(one)
    deck_one["desiredRetention"] = 99  # (a deck keeps its own as a percentage)
    col.decks.save(deck_one)
    session.settings_changed()
    e = expected()
    recall, predicted, rows = e["recall"], e["predicted"], e["rows"]
    low = [cid for cid in answered if recall[cid] <= session_f32(0.99)]
    check(len(low) >= 2, f"cards just answered Again are at or below a target of 0.99 ({[round(recall[c], 4) for c in answered]})")
    found = set(col.find_cards("is:rwkv:due"))
    check(not found & set(low) and found == fork_due()[0], "is:rwkv:due: a card among the last five answers of its deck waits, as in the fork")
    check(session._carried == answered and session.pick(one, [one]) is not None and session.session_answers == answers_before + 3 and not session._carried, "the search gave the engine the answers, and the next pick still takes them as new")
    for cid in col.db.list("select id from cards where did = ? and type = 2 and queue = 2 order by id desc limit 5", two):
        answer_card(cid, CardAnswer.GOOD)
    e = expected()
    recall, predicted, rows = e["recall"], e["predicted"], e["rows"]
    check(not set(col.find_cards("is:rwkv:due")) & set(low), "answers in another deck do not count for it (the card's own deck and its subdecks)")
    settings.write_preset(col, plain, enabled=True, curve=True, min_other_answers=0, min_seconds=0, minimum_per_day=0)
    session.settings_changed()
    e = expected()
    recall, predicted, rows = e["recall"], e["predicted"], e["rows"]
    found = set(col.find_cards("is:rwkv:due"))
    check(set(low) <= found and found == fork_due()[0], f"without the spacing they are due ({[(c in found, round(recall[c], 4)) for c in low]}, {len(found ^ fork_due()[0])} differ)")
    col.set_config("fsrsShortTermWithStepsEnabled", False)
    session.settings_changed()
    found = set(col.find_cards("is:rwkv:due"))
    check(not found & set(answered) and found == fork_due()[0], "and with \"Allow same day review\" off, a card answered today is not")
    col.set_config("fsrsShortTermWithStepsEnabled", True)
    deck_one["desiredRetention"] = 0
    col.decks.save(deck_one)
    settings.write_preset(col, plain, enabled=True, curve=True, min_other_answers=5, min_seconds=0, minimum_per_day=0)
    session.settings_changed()

    # --- filtered decks (S23) ---
    e = expected()
    recall, predicted, rows = e["recall"], e["predicted"], e["rows"]
    alpha_tree = set(col.decks.deck_and_child_ids(alpha))
    scored = {cid for cid in recall if cid not in e["new"]}
    takes = {cid for cid in scored if recall[cid] < float(mid) and rows[cid][4] in alpha_tree and rows[cid][3] != -1}
    out = filtered("RWKV low", (f"deck:Alpha   prop:rwkv:r<{mid}0", 9999), ("prop:rwkv-curve:r<0.1", 0))
    low_deck = int(out.id)
    inside = set(col.db.list("select id from cards where did = ?", low_deck))
    stored = col.decks.get(low_deck)["terms"]
    check(inside == takes and len(takes) > 50, f"a filtered deck built with prop:rwkv:r takes the cards the search finds ({len(inside)} of {len(takes)})")
    written = f"deck:Alpha prop:rwkv:r<{searches.rust_display(session_f32(float(mid)))}"
    check([term[0] for term in stored] == [written, "prop:rwkv-curve:r<0.1"] and col.sched.get_or_create_filtered_deck(low_deck).config.search_terms[0].search == written, f"and keeps the fork's search text in its options, as the fork stores it ({stored})")
    check(col.undo_status().undo == tr.actions_build_filtered_deck(), "one undo step, Anki's own")
    col.undo()
    check(not col.decks.by_name("RWKV low") and not col.db.scalar("select count() from cards where odid != 0"), "which undo takes back whole")
    out = filtered("RWKV low", (f"deck:Alpha prop:rwkv:r<{mid}", 9999))
    low_deck = int(out.id)
    check(set(col.db.list("select id from cards where did = ?", low_deck)) == takes, "built again")
    # a rebuild, after the search was changed as the fork's window stores it
    kept = col.decks.get(low_deck)
    kept["terms"][0][0] = f"deck:Alpha prop:rwkv:r<{quarter}"
    col.decks.save(kept)
    rebuilt = col.sched.rebuild_filtered_deck(low_deck)
    takes_now = {cid for cid in takes if recall[cid] < float(quarter)}
    check(set(col.db.list("select id from cards where did = ?", low_deck)) == takes_now and rebuilt.count == len(takes_now), f"a rebuild scores again and takes what the search finds now ({rebuilt.count})")
    check(col.decks.get(low_deck)["terms"][0][0] == f"deck:Alpha prop:rwkv:r<{quarter}" and col.undo_status().undo == tr.actions_rebuild(), "and leaves the fork's text in place, in one undo step named as Anki's")
    col.undo()
    check(set(col.db.list("select id from cards where did = ?", low_deck)) == takes and col.decks.get(low_deck)["terms"][0][0] == f"deck:Alpha prop:rwkv:r<{quarter}", "undo puts the cards back as they were")
    rebuilt = col.sched.rebuild_filtered_deck(low_deck)
    due, _curve_due = fork_due()
    out = filtered("RWKV due", ("deck:Alpha is:rwkv:due", 9999))
    due_deck = int(out.id)
    in_low = set(col.db.list("select id from cards where did = ?", low_deck))
    check(set(col.db.list("select id from cards where did = ?", due_deck)) == {cid for cid in due if rows[cid][4] in alpha_tree} - in_low, "a filtered deck built with is:rwkv:due takes the cards due by RWKV-Instant (not those in another filtered deck)")
    try:
        filtered("RWKV bad", ("prop:rwkv:r<abc", 10))
        refused = None
    except SearchError as err:
        refused = str(err)
    check(refused == bad_number and not col.decks.by_name("RWKV bad"), "a search the fork cannot read: its message, nothing built")
    # its cards are all due: Anki's own order and count there
    tree = col.sched.deck_due_tree()
    node = col.decks.find_deck_in_tree(tree, low_deck)
    reviews_inside = col.db.scalar("select count() from cards where did = ? and queue = 2", low_deck)
    check(node.review_count == reviews_inside > 0 and session.pick(low_deck, [low_deck]) is None and not session.active, f"its review cards are all due, in Anki's order ({node.review_count} of {reviews_inside})")
    # (S23) cards waiting in filtered decks count toward their own deck's minimum
    col.sched.empty_filtered_deck(due_deck)
    filtered("RWKV low", (f"deck:Alpha prop:rwkv:r<{mid}", 20), deck_id=low_deck)
    for did in alpha_tree:
        d = col.decks.get(did)
        d["desiredRetention"] = 5  # 5%: nothing is due by its target: the minimum alone fills the day
        col.decks.save(d)
    waiting = col.db.scalar(f"select count() from cards where odid in ({','.join(map(str, alpha_tree))}) and queue in (2, 3)")
    done = session.decks()[alpha].done
    settings.write_preset(col, plain, enabled=True, curve=True, min_other_answers=5, min_seconds=0, minimum_per_day=done + waiting + 7)
    session.settings_changed()
    session.pick(alpha, list(col.decks.deck_and_child_ids(alpha)))
    with_filtered = session.due_count
    for did in (low_deck, due_deck):
        col.sched.empty_filtered_deck(did)
    session.settings_changed()
    session.pick(alpha, list(col.decks.deck_and_child_ids(alpha)))
    check(waiting == 20 and with_filtered == 7 and session.due_count == waiting + 7, f"cards of a deck that wait in a filtered deck count toward its daily minimum, as in the fork ({with_filtered} with {waiting} waiting, {session.due_count} without)")
    for did in alpha_tree:
        d = col.decks.get(did)
        d["desiredRetention"] = 0
        col.decks.save(d)
    settings.write_preset(col, plain, enabled=True, curve=True, min_other_answers=5, min_seconds=0, minimum_per_day=0)
    session.close()
    searches.uninstall()
    check(refusal(lambda: col.find_cards("prop:rwkv:r<0.9")) == outside, "without the add-on, stock Anki refuses the term")
    searches._now_ms = lambda: int(time.time() * 1000)
    col.close()


def engine_predict_fields(path: str) -> None:
    """`predict` asked for some of its values (engine/README.md, "fields"):
    curve recall, interval and S90 alone come from the question alone
    (engine/patches/0001), bit for bit the full prediction's, for many cards,
    targets and times, one model and a pair, two precisions; other fields are
    the full prediction's. The add-on's `Engine.current` gives the same
    with an engine that does not announce `predict_fields` (it asks the full
    `predict` then). With $RWKV_REQUIRE_CAPABILITIES naming it, the engine
    must have it."""
    precision = DEFAULTS["precision"]
    day0 = synthetic.DAY0
    col = Collection(path)
    reviews = history.reviews(col)
    presets = history.deck_presets(col)
    col.close()
    cards = sorted({r.card for r in reviews})
    latest = {r.card: r for r in reviews}
    now = reviews[-1].id + 3 * 86_400_000
    light = ["curve_recall", "interval", "s90"]
    required = engine.PREDICT_FIELDS in os.environ.get("RWKV_REQUIRE_CAPABILITIES", "").split(",")

    def started(model: str = "sm118", precision: str = precision, **more) -> engine.Engine:
        one = engine.Engine(model, precision, day0, **more)
        one.add(reviews, presets)
        one.stats()
        return one

    first = started()
    hello = first.hello() or {}
    has = engine.PREDICT_FIELDS in first.capabilities()
    check(has or not required, f"the engine announces {engine.PREDICT_FIELDS} ({hello.get('capabilities')})")
    check(first.capabilities() == frozenset(hello.get("capabilities") or ()), "the add-on reads what the engine announces")

    rng = random.Random(7)
    some = cards[::7]
    questions = [
        ({"cards": cards, "t": now}, "every card now"),
        ({"cards": cards, "t": now + 40 * 86_400_000, "target": 0.8, "enforce_grade_order": False}, "40 days on, at 80%, without the rule"),
        ({"cards": some, "t": now + 400 * 86_400_000, "targets": [0.97, 0.85, 0.7, 0.6]}, "400 days on, a target for each answer"),
        ({"cards": some, "t": reviews[len(reviews) // 2].id}, "in the middle of the history"),
        ({"cards": [{"card": c, "target": round(rng.uniform(0.7, 0.97), 3), "enforce_grade_order": bool(i % 2)} for i, c in enumerate(some)], "t": now}, "each card its own target and rule"),
        ({"cards": [{"card": c, "state": rng.choice(["learning", "relearning", "review"]), "elapsed_seconds": rng.randrange(0, 90 * 86_400), "elapsed_days": rng.choice([None, rng.randrange(0, 90)])} for c in some], "t": now}, "states and elapsed times given"),
        ({"cards": [{"card": now - 86_400_000, "note": 7, "deck": latest[cards[0]].deck}, cards[0], 5, cards[0], {"card": cards[1], "day": 3}], "t": now}, "a new card, an unknown one, one twice, a day given"),
    ]
    if not has:
        reply = first._ask({"op": "predict", "cards": some, "t": now, "fields": light})
        check("buttons" in reply and "placed" not in reply, "an engine without it ignores \"fields\" and gives the full prediction")
    else:

        def field_match(name: str, got_vals: list, want_vals: list) -> bool:
            if sys.platform != "darwin":
                return got_vals == want_vals
            if len(got_vals) != len(want_vals):
                return False
            for a, b in zip(got_vals, want_vals):
                if a is None or b is None:
                    if a is not b:
                        return False
                elif name == "interval":
                    if abs(a - b) > 1:
                        return False
                elif abs(a - b) > 1e-5 * max(1.0, abs(b)):
                    return False
            return True

        def same(one: engine.Engine, name: str) -> None:
            worst = []
            for question, what in questions:
                full = one._ask({"op": "predict", **question})
                lighter = one._ask({"op": "predict", **question, "fields": light})
                if not (lighter["cards"] == full["cards"] and all(field_match(f, lighter[f], full[f]) for f in light) and lighter["placed"] == [b is not None for b in full["buttons"]] and not {"p_recall", "buttons", "intervals", "s90s"} & set(lighter)):
                    worst.append(what)
            check(not worst, f"{name}: curve recall, interval and S90 by themselves are the full prediction's ({len(questions)} questions; differ: {worst})")

        same(first, f"sm118 ({precision})")
        q = {"op": "predict", "cards": cards, "t": now}
        full = first._ask(q)
        one_field = first._ask({**q, "fields": ["s90"]})
        mixed = first._ask({**q, "fields": ["p_recall", "s90s", "interval"]})
        check(field_match("s90", one_field["s90"], full["s90"]) and "curve_recall" not in one_field and "interval" not in one_field, "one field: that one alone")
        check(all(mixed[f] == full[f] for f in ("p_recall", "s90s", "interval")) and not {"buttons", "curve_recall", "s90", "intervals"} & set(mixed) and mixed["placed"] == [b is not None for b in full["buttons"]], "fields beyond these: the full prediction's, only those")
        check(_refused(lambda: first._ask({**q, "fields": ["nonsense"]})), "an unknown field is refused")
        # what it costs, per 1,000 cards
        timings = {}
        for name, fields in (("full", None), ("light", light)):
            started_at = time.time()
            for _ in range(3):
                first._ask({**q, **({"fields": fields} if fields else {})})
            timings[name] = (time.time() - started_at) / 3 / len(cards) * 1000
        print(f"predict fields: per 1,000 cards, sm118 ({precision}): the full prediction {timings['full'] * 1000:.0f} ms, curve recall, interval and S90 alone {timings['light'] * 1000:.0f} ms")
        for model, more, label in (("sm118", {"precision": "int8"}, "sm118 (int8)"), ("sm118", {"precision": "f32"}, "sm118 (f32)"), ("sm130th", {}, f"sm130th ({precision})"), ("sm118", {"instant_model": "sm113"}, f"a pair, sm118 with sm113 ({precision})"), ("sm118", {"instant_model": "sm113", "precision": "int8"}, "a pair, sm118 with sm113 (int8)"), ("sm113", {}, f"sm113 alone, no curve ({precision})")):
            other = started(model, **more)
            same(other, label)
            if "instant_model" in more and not more.get("precision"):
                started_at = time.time()
                other._ask(q)
                paired_full = time.time() - started_at
                started_at = time.time()
                other._ask({**q, "fields": light})
                paired_light = time.time() - started_at
                print(f"predict fields: per 1,000 cards, {label}: the full prediction {paired_full / len(cards) * 1e6:.0f} ms, the curve alone {paired_light / len(cards) * 1e6:.0f} ms")
            if model == "sm113":
                check(all(v is None for f in light for v in other._ask({**q, "fields": light})[f]), "an Instant model alone: no curve, as in the full prediction")
            other.close()

    # the add-on's request, and its fallback for an engine without it
    def via_add_on(one: engine.Engine) -> tuple[dict, dict, dict]:
        asked = [{"card": c, "target": 0.75 + (c % 5) * 0.05, "enforce_grade_order": bool(c % 3)} for c in cards] + [5]
        lighter = one.current(asked, now)
        one._capabilities = frozenset()  # as if it did not announce it
        fallback = one.current(asked, now)
        one._capabilities = None
        derived = {c: engine.Current(p.curve_recall, p.interval, p.s90) for c, p in one.predict(asked, now).items()}
        return lighter, fallback, derived

    lighter, fallback, derived = via_add_on(first)

    def current_match(a: dict, b: dict) -> bool:
        if sys.platform != "darwin":
            return a == b
        if a.keys() != b.keys():
            return False
        for cid in a:
            ca, cb = a[cid], b[cid]
            for name, va, vb in (("curve_recall", ca.curve_recall, cb.curve_recall), ("interval", ca.interval, cb.interval), ("s90", ca.s90, cb.s90)):
                if va is None or vb is None:
                    if va is not vb:
                        return False
                elif name == "interval":
                    if abs(va - vb) > 1:
                        return False
                elif abs(va - vb) > 1e-5 * max(1.0, abs(vb)):
                    return False
        return True

    check(fallback == derived and current_match(lighter, derived) and len(lighter) == len(cards) and 5 not in lighter, f"Engine.current: the same with the lighter request and with the full prediction ({len(lighter)} cards)")
    check(first.current([], now) == {} and current_match(first.current(cards[:3], now, target=0.8), {c: engine.Current(p.curve_recall, p.interval, p.s90) for c, p in first.predict(cards[:3], now, target=0.8).items()}), "no cards, and a target for all")
    first.close()
    print(f"predict fields: {'the engine has them' if has else 'an engine without them: the add-on asks the full prediction'}")


def _refused(call) -> bool:
    try:
        call()
    except EngineError:
        return True
    return False


def engine_protocol(path: str) -> None:
    """The engine's second protocol (engine/README.md): every request against
    values obtained another way. With an engine of the first protocol there is
    nothing to check, unless $RWKV_REQUIRE_PROTOCOL says the engine must have
    it. Files of the fork that are not among the engines yet are looked for in
    $RWKV_FORK_FILES (sm92.time_head.f32.bin, sm92-time-vectors.json.gz), the
    engines shipped before in $RWKV_SHIPPED_ENGINES."""
    import gzip
    import hashlib
    import math
    import subprocess

    PROTOCOL_EXPECTED = os.path.join(HERE, "expected_protocol.json")
    precision = DEFAULTS["precision"]
    day0 = synthetic.DAY0
    col = Collection(path)
    reviews = history.reviews(col)
    presets = history.deck_presets(col)
    facts = {cid: (ivl, factor, reps, lapses, due) for cid, ivl, factor, reps, lapses, due in col.db.all("select id, ivl, factor, reps, lapses, due from cards")}
    today = col.sched.today
    deck_ids = [deck.id for deck in col.decks.all_names_and_ids()]
    alpha = next(deck.id for deck in col.decks.all_names_and_ids() if deck.name == "Alpha")
    deck_messages = [col._backend.get_deck(did).SerializeToString().hex() for did in deck_ids]
    preset_messages = [conf.config.SerializeToString().hex() for conf in col._backend.get_deck_configs_for_update(alpha).all_config]
    col.close()
    folder = os.path.join(WORK, "protocole é")  # state files lie in a profile folder
    os.makedirs(folder)
    models = os.path.join(WORK, "rwkv_review", "models")
    fork_files = os.environ.get("RWKV_FORK_FILES", "")
    # (the head is in the package, from the engines folder, or among the fork's files)
    packaged = os.path.join(common.engines_dir(), "sm118.time_head.f32.bin")
    head = packaged if os.path.exists(packaged) else os.path.join(fork_files, "sm118.time_head.f32.bin")
    with_head = os.path.exists(head) and (head == packaged or bool(fork_files))

    def started(model: str = "sm118", upto: int | None = None, **more) -> engine.Engine:
        one = engine.Engine(model, precision, day0, **more)
        one.add(reviews if upto is None else reviews[:upto], presets)
        one.stats()
        return one

    def as_f32(value: float) -> float:
        return float(session_f32(value))

    def digest(file: str) -> str:
        with open(file, "rb") as data:
            return hashlib.sha256(data.read()).hexdigest()

    def refused(call) -> str:
        try:
            call()
        except EngineError as err:
            return str(err)
        return ""

    probe = engine.Engine("sm113", precision, day0)
    hello = probe.hello()
    probe.close()
    required = os.environ.get("RWKV_REQUIRE_PROTOCOL")
    if hello is None or hello["protocol"] < 2:
        check(not required, "the engine has the second protocol")
        print("engine protocol: an engine of the first protocol, nothing checked")
        return
    check(hello["protocol"] == 2 and not hello["curve"] and not hello["paired"], "an Instant model alone: no curve, no second model")
    if required and os.environ.get("RWKV_FORK_FILES"):
        check(with_head, "the fork's answer-time head for the checks")
    if with_head:
        shutil.copy(head, os.path.join(models, "sm118.time_head.f32.bin"))

    cards = sorted({r.card for r in reviews})
    sample = cards[::20]
    latest = {r.card: r for r in reviews}
    now = reviews[-1].id + 3 * 86_400_000
    day_of = lambda r: max(0, (r.id // 1000 - day0) // 86_400)  # noqa: E731

    # --- the full prediction ---------------------------------------------------
    full = started("sm118")
    hello = full.hello()
    check(hello["curve"] and hello["answer_times"] == with_head and "predict" in hello["operations"], "a two-head model: a curve, and answer times with its head")
    recall = full.query(cards, now)
    all_cards = full.predict(cards, now)
    check(set(all_cards) == set(cards), "a prediction for every card with a review")
    check(all(abs(all_cards[c].p_recall - recall[c]) < 1e-6 for c in cards), "the full prediction's recall is the recall-only request's")
    check(all(abs(sum(p.buttons) - 1) < 1e-5 and abs(p.p_recall - (1 - p.buttons[0])) < 1e-6 for p in all_cards.values()), "the four answers' probabilities add up to one, and recall is all but Again")
    check(all(p.interval == min(36_500, max(1, math.ceil(p.s90))) for p in all_cards.values()), "at 90% the interval is the S90 in whole days")
    check(all(p.intervals == p.s90s for p in all_cards.values()), "and each answer's interval is its S90")
    # (answers the rule pools get the same curve; where it crosses the target is found for each to about a second)
    ordered = lambda days: all(a <= b * 1.01 + 2e-5 for a, b in zip(days, days[1:]))  # noqa: E731
    check(all(ordered(p.intervals) for p in all_cards.values()), "Again <= Hard <= Good <= Easy")
    loose = full.predict(sample, now, enforce_grade_order=False)
    check(any(not ordered(p.intervals) for p in loose.values()) and any(loose[c].intervals == all_cards[c].intervals for c in sample), "without the rule some cards' intervals are out of order, others the same")
    lower = full.predict(sample, now, target=0.8)
    check(all(lower[c].interval >= all_cards[c].interval and lower[c].intervals[2] >= all_cards[c].intervals[2] for c in sample) and any(lower[c].interval > all_cards[c].interval for c in sample), "a lower target: longer intervals")
    check(all(lower[c].s90 == all_cards[c].s90 and lower[c].s90s == all_cards[c].s90s and lower[c].p_recall == all_cards[c].p_recall for c in sample), "S90 and recall do not depend on the target")
    each = full.predict(sample, now, targets=[0.95, 0.9, 0.8, 0.7], enforce_grade_order=False)
    plain = {target: full.predict(sample, now, target=target, enforce_grade_order=False) for target in (0.95, 0.7)}
    check(all(each[c].intervals[0] == plain[0.95][c].intervals[0] and each[c].intervals[3] == plain[0.7][c].intervals[3] and each[c].interval == lower[c].interval for c in sample), "a target for each answer; the third is the one for the card's interval now")
    mixed = full.predict([{"card": sample[0], "target": 0.8}, sample[1], sample[0], 5], now)
    check(mixed[sample[0]] == lower[sample[0]] and mixed[sample[1]] == all_cards[sample[1]] and 5 not in mixed, "a card can carry its own target; an unknown card has no prediction")
    # The forgetting curve of a question is found for the time it is asked at,
    # so asking again at the S90 gives a curve of its own: 90% there, nearly.
    inside = [c for c in sample if 1e-4 < all_cards[c].s90 < 36_000]
    at_s90 = full.predict([{"card": c, "elapsed_seconds": round(all_cards[c].s90 * 86_400), "elapsed_days": round(all_cards[c].s90 * 86_400) // 86_400} for c in inside], now)
    gaps = sorted(abs(at_s90[c].curve_recall - 0.9) for c in inside)
    check(len(inside) > 50 and gaps[len(gaps) // 2] < 0.01 and gaps[-1] < 0.06, f"asked at its S90 a card's curve recall is 90% (median gap {gaps[len(gaps) // 2]:.4f}, largest {gaps[-1]:.4f})")
    new_card = {"card": now - 86_400_000, "note": 7, "deck": latest[sample[0]].deck}
    fresh = full.predict([new_card], now)
    check(abs(fresh[new_card["card"]].p_recall - full.query([new_card], now)[new_card["card"]]) < 1e-6 and fresh[new_card["card"]].intervals[2] > 0, "a card without a review, given its note and deck")

    # --- recall after an answer -------------------------------------------------
    after = full.recall_after_answers(sample, now)
    check(set(after) == set(sample) and all(len(rows) == 4 and all(len(row) == 2 for row in rows) for rows in after.values()), "for each card, four answers at two times")
    worst = 0.0
    for card in sample[:12]:
        for rating in (1, 2, 3, 4):
            # really given: the same answer, without an answer time as the model tries it
            full._ask({"op": "answer", "reviews": [{"id": now, "card": card, "t": now, "rating": rating, "timed": False, "kind": "review"}]})
            really = [full.query([card], now + seconds * 1000)[card] for seconds in (0, 600)]
            check(full.undo(ids=[now]) == [now], "an answer taken back")
            worst = max(worst, max(abs(a - b) for a, b in zip(really, after[card][rating - 1])))
    check(worst < 1e-6, f"recall after an answer is the recall after really giving it (largest gap {worst})")
    check(full.query(cards, now) == recall and full.predict(cards, now) == all_cards, "and taking the answers back left every prediction as it was")

    # --- answers that can be taken back -----------------------------------------
    state = lambda name: os.path.join(folder, name)  # noqa: E731
    full.save(state("before.bin"))
    given = [latest[c]._replace(id=now + index * 1000, rating=3 - 2 * (index % 2), ms=5000, kind=2) for index, c in enumerate(sample[:6])]
    answered = full.answer(given, presets, record="before")
    check(answered.ids == [r.id for r in given] and answered.frames >= 6 and abs(answered.p_recall[0] - recall[given[0].card]) < 1e-6, "an answer comes back with what the model predicted for it")
    moved = full.query(cards, now)
    check(moved != recall, "answers change predictions")
    check(refused(lambda: full.undo(ids=[given[0].id])) != "" and full.query(cards, now) == moved, "only the last answers can be taken back; a refusal changes nothing")
    check(full.undo(ids=[r.id for r in given[3:]]) == [r.id for r in reversed(given[3:])] and full.undo(count=3) == [r.id for r in reversed(given[:3])], "by review id or by number, last first")
    check(full.query(cards, now) == recall and full.predict(cards, now) == all_cards, "undo restores every prediction exactly")
    full.save(state("after.bin"))
    check(digest(state("before.bin")) == digest(state("after.bin")), "and the whole state, byte for byte")
    full.add(given[:2], presets)  # as the add-on sends answers: lines, no reply
    check(full.stats()["frames"] >= 2 and full.undo(count=2) == [given[1].id, given[0].id] and full.query(cards, now) == recall, "an answer or two sent as review lines can be taken back as well")
    check("kept 0" in refused(lambda: (full.add(reviews[-9:], presets), full.undo(count=1))), "a replay of many reviews cannot")
    full.load(state("before.bin"))

    # --- predictions recorded while replaying --------------------------------------
    replayed = engine.predictions_before_each_review(reviews, presets, "sm118", precision, day0, folder)
    tail = started("sm118", upto=len(reviews) - 300)
    in_bulk = tail.answer(reviews[-300:-100], presets, undo=False, record="before")
    one_by_one = tail.answer(reviews[-100:], presets, record="before")
    check(all(abs(p - replayed[i]) < 1e-6 for p, i in zip(in_bulk.p_recall + one_by_one.p_recall, in_bulk.ids + one_by_one.ids)), "recorded before each answer: what a replay of the history records")
    check(tail.predict(sample, now) == full.predict(sample, now), "and the state is the one a replay ends in")
    check(tail.undo(count=100) and tail.stats()["reviews"] == len(reviews) - 100, "a hundred answers taken back")
    last = reviews[-100]
    spot = tail.recall_after_answers([last.card], last.id)[last.card][last.rating - 1]
    right_after = tail.answer([last], presets, record="after").p_recall[0]
    check(abs(right_after - tail.query([last.card], last.id)[last.card]) < 1e-6 and abs(right_after - spot[0]) < 0.02, "recorded after an answer: the card's recall at that moment")
    later = tail.answer([reviews[-99]], presets, record="query_after", queries=[{"elapsed_days": 0, "elapsed_seconds": 600}]).p_recall[0]
    check(abs(later - tail.query([reviews[-99].card], reviews[-99].id + 600_000)[reviews[-99].card]) < 1e-6, "or a question of its own, asked after it")
    tail.close()
    elsewhere = full.history_predictions(reviews[:3000], presets)
    check(len(elsewhere) == 3000 and all(abs(elsewhere[r.id] - replayed[r.id]) < 1e-6 for r in reviews[:3000]), "a history replayed beside the state held gives the same predictions")
    check(full.predict(sample, now) == {c: all_cards[c] for c in sample}, "and leaves the state alone")
    stopped: list[str] = []

    def stop_at_first(line: dict) -> None:
        if line["current"] > 0 and not stopped:
            stopped.append("sent")
            full.cancel()

    message = refused(lambda: full.history_predictions(reviews, presets, progress=stop_at_first))
    check(stopped == ["sent"] and "cancelled" in message, f"a long request can be cancelled ({message})")
    check(full.predict(sample, now) == {c: all_cards[c] for c in sample} and len(full.history_predictions(reviews[:10], presets)) == 10, "the engine goes on as before, and the next request is not cancelled")

    # --- checkpoints --------------------------------------------------------------
    store = state("state.db")
    first = full.checkpoint(store)
    check(first["full"] and first["reviews"] == len(reviews) and first["cards"] == len(cards), "the first checkpoint holds everything")
    full.answer(given[:3], presets)
    second = full.checkpoint(store)
    check(not second["full"] and second["bytes"] - first["bytes"] < first["bytes"] // 5, f"the next one what changed ({first['bytes']} bytes, then {second['bytes']})")
    live = (full.query(cards, now + 1_000_000), full.predict(sample, now + 1_000_000))
    full.save(state("live.bin"))
    other = engine.Engine("sm118", precision, day0)
    back = other.restore(store)
    check(back["reviews"] == len(reviews) + 3 and back["last_review"] == given[2].id, "a checkpoint read by another engine")
    check((other.query(cards, now + 1_000_000), other.predict(sample, now + 1_000_000)) == live, "gives the same predictions")
    other.save(state("restored.bin"))
    check(digest(state("live.bin")) == digest(state("restored.bin")), "the same state, byte for byte, as the one written whole")
    check(refused(lambda: other.undo(count=1)) != "", "answers given before a state was read cannot be taken back")
    # on from there: answers, an undo, checkpoints in between
    for one in (full, other):
        one.answer(given[3:6], presets)
    other.checkpoint(store)
    for one in (full, other):
        one.undo(count=2)
    third = other.checkpoint(store)
    check(not third["full"] and third["chain"] == 4, "checkpoints continue from the one read")
    again = engine.Engine("sm118", precision, day0)
    again.restore(store)
    check(again.query(cards, now + 2_000_000) == full.query(cards, now + 2_000_000) and again.stats()["reviews"] == len(reviews) + 4, "an answer taken back between two checkpoints is gone from the file too")
    whole = full.checkpoint(state("whole.db"), full=True)
    check(whole["full"] and abs(whole["bytes"] - third["bytes"]) < first["bytes"] // 4, "the file of several checkpoints is not much larger than one written whole")
    again.close()
    # what cannot be read says why
    check("no state" in refused(lambda: other.restore(state("nothing.db"))), "no file")
    check("not a state" in refused(lambda: other.restore(state("live.bin"))), "a file of the other kind")
    instant = started("sm113")
    check("sm118" in (message := refused(lambda: instant.restore(store))) and "build it again" in message, f"a state of another model ({message})")
    later_day = engine.Engine("sm118", precision, day0 + 3600)
    check("day0" in refused(lambda: later_day.restore(store)), "or of another start of day")
    later_day.close()
    check(other.query(cards, now + 2_000_000) == full.query(cards, now + 2_000_000), "a refusal leaves the state as it was")
    shutil.copy(store, state("cut.db"))
    with open(state("cut.db"), "r+b") as cut:
        cut.truncate(os.path.getsize(store) // 2)
    check(refused(lambda: other.restore(state("cut.db"))) != "" and other.alive(), "half a file is refused")
    replaced = instant.checkpoint(state("cut.db"))
    check(replaced["full"] and instant.restore(state("cut.db"))["reviews"] == len(reviews), "and a checkpoint written over what cannot be read replaces it")
    other.close()

    # --- state files of the first protocol ------------------------------------------
    instant_recall = instant.query(cards, now)
    instant.save(state("second.bin"))
    old = engine.Engine("sm113", precision, day0)
    old.load(state("second.bin"))
    check(old.query(cards, now) == instant_recall and old.stats()["reviews"] == len(reviews), "a state saved whole is read back")
    old.close()
    shipped = os.environ.get("RWKV_SHIPPED_ENGINES", "")
    shipped_engine = os.path.join(shipped, os.path.basename(engine.binary_path() or "none"))
    if shipped and os.path.exists(shipped_engine):
        runnable = os.path.join(folder, os.path.basename(shipped_engine))
        shutil.copy(shipped_engine, runnable)
        os.chmod(runnable, 0o755)

        def shipped_run(lines: list[str]) -> tuple[int, list[dict]]:
            done = subprocess.run([runnable, "run", "--model", os.path.join(models, "sm113.bin"), "--kind", "sm113", "--precision", precision, "--day0", str(day0)], input="".join(lines).encode(), capture_output=True)
            return done.returncode, [json.loads(line) for line in done.stdout.splitlines()]

        ask = json.dumps({"op": "query", "cards": cards, "t": now}) + "\n"
        rc, replies = shipped_run([engine._line(r, presets) for r in reviews] + [json.dumps({"op": "save", "path": state("first.bin")}) + "\n", ask])
        if rc == 0 and replies:
            theirs = replies[-1]
            check(dict(zip(theirs["cards"], theirs["p_recall"])) == instant_recall, "the engine shipped before predicts the same")
            old = engine.Engine("sm113", precision, day0)
            old.load(state("first.bin"))
            check(old.query(cards, now) == instant_recall and old.stats()["reviews"] == len(reviews), "a state file it wrote is read by this one")
            old.close()
            _, replies = shipped_run([json.dumps({"op": "load", "path": state("second.bin")}) + "\n", ask])
            theirs = replies[-1]
            check(dict(zip(theirs["cards"], theirs.get("p_recall", []))) == instant_recall, "and it reads one this engine saved")
            print("engine protocol: state files go both ways between this engine and the one shipped before")
        else:
            print("engine protocol: shipped engine predates sm113/compact_lowrank; skipping cross-version state check")
    else:
        check(not (required and shipped), "the engine shipped before, for the state files")
        print("engine protocol: no engine shipped before to try state files with")

    # --- two models side by side ----------------------------------------------------
    pair = started("sm118", instant_model="sm113")
    check(pair.hello()["paired"], "a pair")
    both = pair.predict(sample, now)
    alone = instant.predict(sample, now)
    full.load(state("before.bin"))  # (without the answers of the checkpoints above)
    curve = full.predict(sample, now)
    check(all(alone[c].curve_recall is None and alone[c].interval is None and alone[c].intervals == (None,) * 4 for c in sample), "an Instant model has recall and answer probabilities, no curve")
    check(all(both[c].p_recall == alone[c].p_recall and both[c].buttons == alone[c].buttons for c in sample), "of a pair, recall and answer probabilities are the Instant model's")
    check(all(both[c][1] == curve[c][1] and both[c][3:] == curve[c][3:] for c in sample), "curve, intervals and S90 the two-head model's")
    check(pair.query(cards, now) == instant_recall and pair.recall_after_answers(sample[:10], now) == instant.recall_after_answers(sample[:10], now), "recall alone, and after an answer, the Instant model's")
    pair.checkpoint(state("pair.db"))
    pair.answer(given[:2], presets)
    pair.undo(count=2)
    check(pair.predict(sample, now) == both, "a pair takes answers back")
    pair.close()
    pair = engine.Engine("sm118", precision, day0, instant_model="sm113")
    pair.restore(state("pair.db"))
    check(pair.predict(sample, now) == both, "and reads its checkpoint")
    check("sm113" in refused(lambda: full.restore(state("pair.db"))), "which one model alone does not take for its own")
    pair.close()
    instant.close()

    # --- answer times ------------------------------------------------------------------
    if with_head:
        times = full.answer_times(sample, now)
        check(set(times) == set(sample), "an answer time for cards last answered on an earlier day")
        check(all(min(t.seconds) > 0.2 and min(t.seconds) <= t.expected <= max(t.seconds) and all(0 <= f <= 1 for f in t.fast) for t in times.values()), "seconds for each answer, the expected time among them, chances of a fast answer")
        check(all(max(abs(a - b) for a, b in zip(times[c].buttons, curve[c].buttons)) < 1e-6 for c in sample), "weighted by the same answer probabilities")
        same_day_times = full.answer_times([sample[0]], latest[sample[0]].id + 60_000)
        check(sample[0] in same_day_times, "format-v2 head predicts same-day answer times too")
        # a state from a file without answer times: the history can be given
        full.checkpoint(state("times.db"))
        reader = engine.Engine("sm118", precision, day0)
        reader.restore(state("times.db"))
        check(reader.answer_times(sample, now) == times, "a checkpoint keeps the answer times")
        os.remove(os.path.join(models, "sm118.time_head.f32.bin"))
        headless = started("sm118")
        shutil.copy(head, os.path.join(models, "sm118.time_head.f32.bin"))
        check(not headless.hello()["answer_times"] and "answer-time head" in refused(lambda: headless.answer_times(sample, now)) and headless.predict(sample, now) == curve, "without its head: no answer times, and the head changes no prediction")
        headless.save(state("headless.bin"))
        headless.close()
        reader.load(state("headless.bin"))
        check(not reader.stats()["times_complete"] and "answer_history" in refused(lambda: reader.answer_times(sample, now)), "a state without them: the engine asks for the history")
        reader.set_answer_history([(r.card, r.rating, r.ms) for r in reviews])
        check(reader.stats()["times_complete"] and reader.answer_times(sample, now) == times, "and with it predicts the same times")
        # the fork's published history features, from its own test data
        vectors = os.path.join(fork_files, "sm92-time-vectors.json.gz")
        if os.path.exists(vectors):
            with gzip.open(vectors) as file:
                users = json.load(file)
            compared, gap = 0, 0.0
            for user in users:
                reader.reset()
                log_cards, grades, durations, elapsed = user["time"]["revlog"]
                wanted = {number: index for index, number in enumerate(user["time"]["review_th"])}
                lines: list[str] = []
                for number, card in enumerate(log_cards, start=1):
                    if number in wanted:
                        reader._send(lines)
                        lines = []
                        ours = reader.answer_time_features([card])[card]
                        theirs = user["time"]["explicit"][wanted[number]]
                        # (22 and 23 are the question's own days, which the engine leaves to the model)
                        gap = max(gap, max(abs(a - b) for index, (a, b) in enumerate(zip(ours, theirs)) if index not in (23, 24)))
                        days = elapsed[number - 1]
                        gap = max(gap, abs(as_f32(math.log1p(max(days, 0)) / 3) - theirs[23]), abs((1.0 if days < 0 else 0.0) - theirs[24]))
                        compared += 1
                    lines.append(json.dumps({"op": "review", "card": card, "note": card, "deck": 1, "t": 1_700_000_000_000 + number * 60_000, "rating": grades[number - 1], "ms": durations[number - 1], "kind": "review"}) + "\n")
            check(compared > 300 and gap < 1e-6, f"the fork's published history features are reproduced ({compared} rows, largest gap {gap})")
            print(f"engine protocol: {compared} rows of the fork's answer-time vectors, largest gap {gap}")
        else:
            check(not required, "the fork's answer-time vectors for the checks")
        reader.close()
    else:
        check("answer-time head" in refused(lambda: full.answer_times(sample, now)), "without its head a model has no answer times")
        print("engine protocol: no answer-time head to try ($RWKV_FORK_FILES)")

    # --- the same numbers on every machine ----------------------------------------------
    few = sample[::10]
    got = {
        str(c - synthetic.SHIFT_MS): {
            "curve": curve[c].curve_recall,
            "interval": curve[c].interval,
            "s90": curve[c].s90,
            "intervals": list(curve[c].intervals),
            "buttons": list(curve[c].buttons),
            "after": after[c],
            **({"seconds": list(times[c].seconds), "expected": times[c].expected} if with_head else {}),
        }
        for c in few
    }
    if "--write-expected" in sys.argv:
        json.dump(got, open(PROTOCOL_EXPECTED, "w"), indent=0)
        print("wrote", PROTOCOL_EXPECTED)
    want = json.load(open(PROTOCOL_EXPECTED))
    check(set(want) == set(got), "the same cards as in expected_protocol.json")
    near = lambda a, b: abs(a - b) < 0.01  # noqa: E731 (compact_lowrank cross-CPU rounding spread)
    days = lambda a, b: abs(a - b) <= 0.15 * max(abs(b), 0.01)  # noqa: E731 (compact_lowrank cross-CPU spread; 0.0015 d floor for sub-hour intervals)
    for key, mine in got.items():
        theirs = want[key]
        check(near(mine["curve"], theirs["curve"]) and all(near(a, b) for a, b in zip(mine["buttons"], theirs["buttons"])) and all(near(a, b) for row, their_row in zip(mine["after"], theirs["after"]) for a, b in zip(row, their_row)), f"curve recall, answer probabilities and recall after an answer equal the reference (card {key})")
        check(abs(mine["interval"] - theirs["interval"]) <= max(1, theirs["interval"] // 10) and days(mine["s90"], theirs["s90"]) and all(days(a, b) for a, b in zip(mine["intervals"], theirs["intervals"])), f"intervals and S90 equal the reference within 15% (card {key}: {mine['intervals']} against {theirs['intervals']})")
        if with_head and "seconds" in theirs:
            check(all(days(a, b) for a, b in zip(mine["seconds"] + [mine["expected"]], theirs["seconds"] + [theirs["expected"]])), f"answer times equal the reference within a tenth (card {key})")

    # --- every card on every day ---------------------------------------------------------
    first_day = day_of(reviews[0])
    cut = first_day + 12
    early = [r for r in reviews if day_of(r) <= cut]
    memorised = engine.memorised_history(early, presets, "sm113", precision, day0, folder, cut + 2)
    check(memorised.complete and (memorised.first_day, memorised.last_day, memorised.completed_through_day) == (first_day, cut + 2, cut + 2), "from the first review's day to the day asked for")
    check(set(memorised.cards) == {r.card for r in early} and all(len(values) == cut + 2 - start + 1 for _, start, values in memorised.cards.values()), "a value a day for every card, from its first review")
    for day in (first_day + 5, cut, cut + 2):
        by_hand = engine.Engine("sm113", precision, day0)
        so_far = [r for r in early if day_of(r) <= day]
        by_hand.add(so_far, presets)
        seen = {r.card: day_of(r) for r in so_far}
        # the fork's question for a past day: that day, whole days since the card's last review
        asked = by_hand.query([{"card": c, "day": day, "elapsed_days": day - at, "elapsed_seconds": (day - at) * 86_400} for c, at in sorted(seen.items())], 0)
        by_hand.close()
        check({c: round(min(max(p, 0.0), 1.0) * 65_535) for c, p in asked.items()} == {c: values[day - start] for c, (_, start, values) in memorised.cards.items() if start <= day}, f"day {day}: what the engine is asked by hand after that day's reviews")
    resumed = engine.memorised_history(early, presets, "sm113", precision, day0, folder, cut + 2, skip_through=cut - 3)
    check(all(start >= cut - 2 and list(values) == list(memorised.cards[c][2][start - memorised.cards[c][1] :]) for c, (_, start, values) in resumed.cards.items()) and len(resumed.cards) == len(memorised.cards), "a run that continues after a day has the same values for the days after it")
    halted = engine.memorised_history(early, presets, "sm113", precision, day0, folder, cut + 2, cancelled=lambda: True)
    check(not halted.complete and not halted.cards, "a run stopped at once has nothing, and says it is not complete")

    # --- workloads --------------------------------------------------------------------------
    some = [{"card": c, "ivl": facts[c][0], "factor": facts[c][1], "reps": facts[c][2], "lapses": facts[c][3], "due_day": facts[c][4] - today, "group": alpha} for c in sample[:40]]
    costs = dict(grade_seconds=[12.0, 9.0, 7.0, 5.0], bucket_probabilities=[[bucket, 0.0, 0.1, 0.8, 0.1] for bucket in range(0, 101, 10)])
    limits = dict(review_limit=200, new_limit=10, max_interval=36_500)
    lines_seen: list[dict] = []
    simulated = full.simulate_workload(some, now, progress=lines_seen.append, min_dr=80, max_dr=90, step=5, days=20, **limits, **costs)
    points = simulated["points"]
    check([point[0] for point in points] == [80, 85, 90] and points[0][4] < points[2][4] and points[0][3] < points[2][3], f"the retention simulation: more reviews and more time for a higher retention ({points})")
    check(0 < simulated["reviewless_end_memorized"] <= len(some) and all(0 < point[1] <= len(some) for point in points) and bool(lines_seen), f"cards remembered at the end, with reviews and without; progress is reported ({simulated['reviewless_end_memorized']}, {points})")
    check(full.simulate_workload(some, now, min_dr=80, max_dr=90, step=5, days=20, **limits, **costs) == simulated, "twice the same")
    forecast = full.forecast_workload(some, now, days=7, paths=4, seed=3, default_review_limit=200, default_new_limit=10, max_interval=36_500, **costs)
    check(forecast["paths"] == 4 and [day["day"] for day in forecast["days"]] == list(range(7)) and forecast["days"][0]["due"][0] > 0 and len(forecast["groups"]) == 1, "a forecast of a week: cards due on each day")
    check(full.forecast_workload(some, now, days=7, paths=4, seed=3, default_review_limit=200, default_new_limit=10, max_interval=36_500, **costs) == forecast, "the same for the same seed")
    compared_runs = full.compare_workloads(some, now, min_dr=80, max_dr=90, step=10, days=20, review_limit=200.0, new_limit=10.0, max_interval=36_500, learner="rwkv", **costs)
    check(all(len(compared_runs[name]["points"]) == 2 for name in ("fsrs_scored_by_fsrs", "rwkv_scored_by_fsrs", "fsrs_scored_by_rwkv", "rwkv_scored_by_rwkv")) and compared_runs["estimated_fsrs_states"] == len(some), "the comparison with FSRS: both schedulers scored by both models")
    instant_forecast = full.forecast_instant_workload(
        [dict(card, desired_retention=0.9) for card in some],
        now,
        decks=deck_messages,
        deck_configs=preset_messages,
        study_deck_id=alpha,
        days=2,
        paths=2,
        seed=1,
        today=today,
        same_day_allowed=True,
        min_intervening_reviews=5,
        min_elapsed_secs=30,
        timing_patterns=[[(3_600_000 + index * 20_000, 6000) for index in range(100)]],
        timing_pattern_success_shares=[(0.1, 0.8, 0.1)],
        review_order=7,
        **costs,
    )
    check(len(instant_forecast["days"]) == 2 and instant_forecast["days"][0]["done"][0] > 0, "the forecast for RWKV-Instant, with the collection's decks and presets")
    check("note" in refused(lambda: full.simulate_workload([{"card": 5}], now, min_dr=80, max_dr=90, days=5, **limits, **costs)), "a card the engine cannot place is named")
    check(full.predict(sample, now) == curve and full.alive(), "none of it changes the state held")
    full.close()
    print(f"engine protocol: predictions, answers taken back, checkpoints, a pair, {'answer times, ' if with_head else ''}days and workloads checked")


def workload_simulations(path: str, info: dict) -> None:
    """(WP10: I14, O9) The fork's workload simulations: the fork's own
    numbers for its Python's parts on fixed inputs (expected_workload.json,
    made with fork_reference.py from the fork's functions); the cards and
    their inputs, worked out here a second way; a simulation, a comparison
    and a forecast in a copy of the engine, nothing written, the running
    state untouched; one job at a time, its progress and Cancel; and the
    fork's calls in aqt.rwkv_scheduler."""
    import math as m

    from rwkv_review import scheduler_api, workload, workload_messages

    want = json.load(open(os.path.join(HERE, "expected_workload.json")))
    # (the fork's responses are messages of single precision; the add-on's become the same messages)
    near = lambda a, b: a is not None and b is not None and abs(a - b) <= 1e-6 * max(1.0, abs(b))  # noqa: E731

    def same(a, b) -> bool:
        if isinstance(a, dict) and isinstance(b, dict):
            return set(map(str, a)) == set(map(str, b)) and all(same(a[k], b[str(k)] if str(k) in b else b[k]) for k in a)
        if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
            return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
        if isinstance(a, float) or isinstance(b, float):
            return (m.isnan(a) and m.isnan(b)) if (isinstance(a, float) and m.isnan(a)) else near(float(a), float(b))
        return a == b

    # --- the fork's own numbers for fixed inputs -------------------------------------------
    rows = [tuple(row) for row in want["rows"]]
    model = workload.review_model(rows)
    check(same(list(model.grade_seconds), want["model"]["grade_seconds"]) and same({str(k): list(v) for k, v in model.bucket_probabilities.items()}, want["model"]["bucket_probabilities"]), "(I14) the answer model of the simulations: the fork's seconds per grade and answers by recall, for the same answers")
    check(all(same(value, want["model"][name]) for name, value in model.fields.items()), "and the fork's answer-time fields of its response")
    check(all(same(list(workload.fallback_grade_probabilities(float(r))), v) for r, v in want["fallback"].items()), "the fork's answers by recall where there are none to count")
    items = [workload.Input(card, {}, 512, False, 2, 0, 1) for card in reversed(want["ids"])]
    check(all([item.card for item in workload.sample(items, int(limit))] == cards for limit, cards in want["sample"].items()), "cards sampled as the fork samples them: evenly by card id")
    check(all(workload.target_drs(*map(int, key.split(","))) == drs for key, drs in want["target_drs"].items()), "the retentions simulated, 30% to 99% in the fork's steps")
    check(all(workload.sampled_limit(int(key.split(",")[0]), float(key.split(",")[1])) == v for key, v in want["sampled_limit"].items()) and all(workload.review_count_cap(*map(int, key.split(","))) == v for key, v in want["cap"].items()), "daily limits shared out over the sample, and the cap on reviews, as the fork's")
    scaled = workload.empty_response()
    workload.apply_output(scaled, want["scaled"]["output"])
    workload.scale_response(scaled, want["scaled"]["scale"], want["scaled"]["cap"])
    check(same({k: v for k, v in scaled.items()}, want["scaled"]["response"]), "an output scaled from the sample to all the cards as the fork scales it")

    # --- the collection ---------------------------------------------------------------------
    work = os.path.join(WORK, "workload.anki2")
    shutil.copy(path, work)
    col = Collection(work)
    history.day0 = lambda col: synthetic.DAY0
    alpha, one, beta, gamma = (info["decks"][name] for name in ("Alpha", "Alpha::one", "Beta", "Gamma"))
    plain, steps = info["presets"]["plain"], info["presets"]["steps"]
    check(scheduler_api.rwkv_workload_simulation_available() is False, "no model running: no simulation")
    # RWKV-Curve beside RWKV-Instant for Alpha's preset (its fallback), so that the model has a curve
    conf = col.decks.get_config(plain)
    conf["jschoreels.rwkv"] = {**conf["jschoreels.rwkv"], "rwkv_review_enabled": True}
    col.decks.update_config(conf)
    deck = col.decks.get(one)
    deck["desiredRetention"] = 85  # (as Anki keeps a deck's own: a percentage)
    col.decks.save(deck)
    frozen_s = int(time.time())
    timing = col.sched._timing_today()
    found = workload.inputs(col, "", include_new=True, comparison=True, now=frozen_s)
    by_card = {item.card: item for item in found}
    # a second way: Anki's Card objects
    homes = {}
    for did in (alpha, *col.decks.deck_and_child_ids(alpha), beta, gamma):
        homes[did] = col.decks.config_dict_for_deck_id(did)
    rwkv_decks = {did for did, c in homes.items() if settings.preset_settings(c, False).enabled or settings.curve_enabled(c)}
    expected_cards = []
    for cid in col.db.list("select id from cards where (type = 2 and queue = 2) or (type = 0 and queue = 0) order by id"):
        card = col.get_card(cid)
        home = card.odid or card.did
        if home not in rwkv_decks:
            continue
        lrt = card.last_review_time or col.db.scalar("select max(id) / 1000 from revlog where cid = ? and ease between 1 and 4", cid)
        if card.type == 2 and not lrt:
            continue
        expected_cards.append(cid)
        spec = by_card.get(cid)
        if spec is None:
            break
        spec = spec.spec
        if card.type == 0:
            ok = spec["state"] == "new" and spec["elapsed_seconds"] == max(0, frozen_s - cid // 1000) and spec["fsrs_memory"] is None
        else:
            ok = spec["state"] == "review" and spec["elapsed_days"] == (timing.next_day_at - lrt) // 86_400 and spec["elapsed_seconds"] == frozen_s - lrt
        conf_home = homes[home]
        own = col.decks.get(home).get("desiredRetention")
        deck_target = own / 100 if own else conf_home["desiredRetention"]
        ok = ok and spec["day"] == timing.days_elapsed and spec["deck"] == home and spec["preset"] == conf_home["id"] and m.isclose(spec["target"], deck_target) and (spec["ivl"], spec["factor"], spec["reps"], spec["lapses"]) == (card.ivl, card.factor, card.reps, card.lapses) and spec["due_day"] == card.due - timing.days_elapsed
        if not ok:
            check(False, f"card {cid}: the fork's inputs ({spec})")
    check([item.card for item in found] == expected_cards and len(found) > 1000, f"the cards simulated: the new cards and the answered review cards of the decks whose preset uses RWKV, in the fork's order ({len(found)})")
    check(any(m.isclose(item.spec["target"], 0.85) for item in found) and {item.home for item in found} <= rwkv_decks and gamma not in {item.home for item in found}, "each with its deck's own desired retention where it has one; none of a deck without RWKV")
    check(all(not item.new for item in workload.inputs(col, "", include_new=False, now=frozen_s)), "new cards only where new cards are simulated")
    suspended = info["special"]["suspended"]
    check(suspended not in by_card, "no suspended card")
    requests = workload.preset_requests(col, alpha, workload.Request(review_limit=9999, new_limit=5))
    names = sorted(str(col.decks.get_config(c)["name"]) for c in {int(col.decks.get(d)["conf"]) for d in col.decks.deck_and_child_ids(alpha)})
    check([name for name, _r in requests] == [f"{n} (RWKV)" for n in names] and all(r.search == f'deck:"{col.decks.get(alpha)["name"]}" preset:"{n}" -is:suspended' and r.review_limit == 9999 for (_name, r), n in zip(requests, names)), f"(O9) one simulation for each preset of the deck's tree, by name, with the fork's search ({[r.search for _n, r in requests]})")

    # --- in a copy of the engine ------------------------------------------------------------------
    chosen = models.for_session(col, {}, {})
    session = Session(col, os.path.join(WORK, "workload-state"), {**EXACT, "model": chosen[0], "instant_model": chosen[2]})
    session.start()
    scheduler_api.configure(get_session=lambda: session, get_col=lambda mw: col, get_pending=lambda: None, get_default_on=lambda: False)
    check(scheduler_api.rwkv_workload_simulation_available() and workload.curve_available(session), "with RWKV-Curve's model running, simulations can run")
    before_cards = col.db.all("select id, mod, usn, type, queue, due, ivl, factor, reps, lapses, data from cards order by id")
    before_log = col.db.scalar("select count(), max(id) from revlog")
    sample_cards = sorted(found, key=lambda item: item.card)[::97][:12]
    held = session.engine.predict([item.card for item in sample_cards], synthetic.QUERY_AT)
    request = workload.Request(search=f'deck:"{col.decks.get(alpha)["name"]}" -is:suspended', days_to_simulate=15, review_limit=9999, new_limit=3, rwkv_workload_sample_limit=30, rwkv_workload_target_step=35)
    told: list[tuple[int, int]] = []
    copy = workload.copy_engine(session)
    started = time.time()
    simulated = workload.simulate(col, copy, request, progress=lambda c, t: told.append((c, t)))
    seconds = time.time() - started
    points = sorted(simulated["memorized"])
    check(points == [30, 65, 99] and simulated["inputs"]["sampled"] == 30 and simulated["inputs"]["total"] > 30, f"a simulation of 15 days for 30 sampled cards: retentions 30%, 65%, 99% ({points}, {simulated['inputs']})")
    check(simulated["review_count"][99] >= simulated["review_count"][30] and simulated["cost"][99] >= simulated["cost"][30] and simulated["memorized"][99] >= simulated["reviewless_end_memorized"] * 0.99, f"more reviews and time for a higher retention, and no less remembered than without reviews ({simulated['review_count']}, {simulated['reviewless_end_memorized']:.1f})")
    check(told and told[-1][0] == told[-1][1] == workload.progress_total(35) and simulated["review_time_r_bucket_count"] == 20, f"its progress told as the fork tells it, and the fork's answer-time fields ({told[-3:]})")
    check(workload.simulate(col, copy, request) == {**simulated}, "the same twice")
    request.comparison = (workload.LEARNER_RWKV, 1, 1, True)
    request.rwkv_workload_target_step = 70
    started_compare = time.time()
    compared = workload.compare(col, copy, request, progress=lambda c, t: told.append((c, t)))
    compare_seconds = time.time() - started_compare
    check(sorted(compared["rwkv"]["memorized"]) == [30, 99] and all(sorted(compared[name]["memorized"]) == [30, 99] for name in workload.SCORES) and compared["fsrs"] == compared["fsrs_scored_by_rwkv"], f"(O9) the comparison: both schedulers scored by both models, the learner's shown (RWKV's)")
    check(compared["sampled_cards"] == 30 and compared["background_reviews"] > 1000 and compared["estimated_fsrs_states"] >= 0 and "other_learner" in compared and compared["other_learner"]["fsrs"] == compared["other_learner"]["fsrs_scored_by_fsrs"], f"with a year of other cards' answers as background, and the other answer model too ({compared['background_reviews']} answers)")
    copy.close()
    check(not [name for name in os.listdir(session.state_dir) if name.startswith("workload-") and name.endswith(".state")], "the copied state is not left behind")
    check(col.db.all("select id, mod, usn, type, queue, due, ivl, factor, reps, lapses, data from cards order by id") == before_cards and col.db.scalar("select count(), max(id) from revlog") == before_log, "nothing is written to the collection")
    check(session.engine.predict([item.card for item in sample_cards], synthetic.QUERY_AT) == held and session.ready, "and the running model's state is as it was")

    # --- one job at a time, in the background; Cancel -----------------------------------------
    long = workload.Request(search="", days_to_simulate=365, review_limit=9999, new_limit=0, rwkv_workload_sample_limit=400, rwkv_workload_target_step=1)
    job = scheduler_api.start_workload(long)
    waited = time.time()
    while job.total == 0 and time.time() - waited < 60:
        time.sleep(0.05)
    check(scheduler_api.rwkv_workload_result() is None and job.total == workload.progress_total(1) and not job.done, f"a simulation started in the background reports how far it is ({job.current}/{job.total})")
    cancelled_at = time.time()
    scheduler_api.cancel_rwkv_workload()
    while not job.done and time.time() - cancelled_at < 30:
        time.sleep(0.05)
    check(job.done and job.error == workload.INTERRUPTED and time.time() - cancelled_at < 10, f"Cancel stops it at once, with the fork's words ({job.error}, {time.time() - cancelled_at:.1f} s)")
    check(refused_value(lambda: scheduler_api.rwkv_workload_result()) == workload.INTERRUPTED and job.engine is None, "and its engine is gone")
    # what the deck options' Cancel stops when it comes in the middle of the fork's function:
    # a comparison of every card over a year, a retention at a time, whose progress comes
    # seconds apart (on a loaded 2-core machine about ten)
    whole = workload.Request(search="", days_to_simulate=365, review_limit=9999, new_limit=0, rwkv_workload_sample_limit=0, rwkv_workload_target_step=1, comparison=(workload.LEARNER_FSRS, 0, 1, False))
    job = scheduler_api.start_workload(whole)
    waited = time.time()
    while (job.total == 0 or job.engine is None) and time.time() - waited < 120:
        time.sleep(0.05)
    time.sleep(2.0)  # (the engine at work in the fork's function by now)
    copy_engine = job.engine
    check(job.total > 0 and not job.done and copy_engine is not None and copy_engine.alive(), f"(a comparison of every card under way in its engine: {job.current}/{job.total})")
    cancelled_at = time.time()
    scheduler_api.cancel_rwkv_workload()
    while not job.done and time.time() - cancelled_at < 60:
        time.sleep(0.02)
    cancel_seconds = time.time() - cancelled_at
    check(job.done and job.error == workload.INTERRUPTED and cancel_seconds < 3.0, f"Cancel in the middle of the fork's function stops it within 3 s, its engine stopped outright ({job.error}, {cancel_seconds:.2f} s)")
    check(not copy_engine.alive() and job.engine is None and not [name for name in os.listdir(session.state_dir) if name.startswith("workload-") and name.endswith(".state")], "the copy's process is gone, and no copied state is left")
    check(session.ready and session.engine.alive() and session.engine.predict([item.card for item in sample_cards], synthetic.QUERY_AT) == held, "the running model is not touched by it")
    quick = workload.Request(search=f'deck:"{col.decks.get(alpha)["name"]}"', days_to_simulate=10, review_limit=100, rwkv_workload_sample_limit=10, rwkv_workload_target_step=70)
    first = scheduler_api.start_workload(long)
    second = scheduler_api.start_workload(quick)
    while not second.done and time.time() - cancelled_at < 120:
        time.sleep(0.05)
    check(first.cancel.is_set() and second.error is None and sorted(scheduler_api.rwkv_workload_result()["memorized"]) == [30, 99], "a new one cancels the one running, as in the fork")
    data = scheduler_api.rwkv_workload_result_bytes()
    message = workload_messages.messages()["SimulateFsrsWorkloadResponse"].FromString(data)
    check(sorted(message.memorized) == [30, 99] and len(message.review_time_again_seconds) == 20, "its result as the fork's message")
    progress_message = __import__("anki.collection_pb2", fromlist=["x"]).ComputeRetentionProgress.FromString(scheduler_api.rwkv_workload_progress_bytes())
    check(progress_message.current == progress_message.total == workload.progress_total(70), "and its progress as the fork's")
    # the fork's calls with the fork's messages
    fork_request = scheduler_api.SimulateFsrsReviewRequest(search=quick.search, days_to_simulate=10, review_limit=100, rwkv_workload_sample_limit=10, rwkv_workload_target_step=70)
    fork_request.rwkv_comparison.learner = 0
    reply = scheduler_api.RwkvComparisonResponse.FromString(scheduler_api.simulate_rwkv_workload_bytes(fork_request.SerializeToString()))
    check(reply.sampled_cards == 10 and sorted(reply.fsrs.memorized) == [30, 99] and reply.fsrs == reply.fsrs_scored_by_fsrs, "(A5) aqt.rwkv_scheduler: the fork's request with a comparison, answered with the fork's comparison")
    stock = __import__("anki.scheduler_pb2", fromlist=["x"]).SimulateFsrsReviewRequest(search=quick.search, days_to_simulate=10, review_limit=100)
    check(sorted(scheduler_api.simulate_rwkv_workload(stock).memorized) == list(range(30, 100)), "stock Anki's request too (without the fork's fields: every retention, every card)")
    stop = threading.Event()
    set_at: list[float] = []
    threading.Timer(3.0, lambda: (set_at.append(time.time()), stop.set())).start()
    try:
        scheduler_api.compare_rwkv_and_fsrs_workload(whole, cancel_event=stop)
        outcome = "finished"
    except InterruptedError as err:
        outcome = str(err)
    event_seconds = time.time() - set_at[0] if set_at else -1.0
    check(outcome == workload.INTERRUPTED and 0 <= event_seconds < 3.0, f"a blocking call stops within 3 s of its event being set ({outcome}, {event_seconds:.2f} s)")
    # the forecast: the fork's Curve forecast; with RWKV-Instant in use, the fork's Instant one, not here
    check(not scheduler_api.rwkv_workload_forecast_available(), "with RWKV-Instant in use there is no forecast (its own is not here)")
    check("Instant" in refused_value(lambda: scheduler_api.forecast_rwkv_workload(days=3, paths=2)), "and asking for one says so")
    for conf_id in {int(c["id"]) for c in col.decks.all_config()}:
        c = col.decks.get_config(conf_id)
        if (c.get("jschoreels.rwkv") or {}).get("rwkv_review_instant_order_enabled"):
            c["jschoreels.rwkv"] = {**c["jschoreels.rwkv"], "rwkv_review_instant_order_enabled": False}
            col.decks.update_config(c)
    check(scheduler_api.rwkv_workload_forecast_available(), "without it there is")
    started_forecast = time.time()
    forecast = scheduler_api.forecast_rwkv_workload(days=4, paths=3, seed=5)
    forecast_seconds = time.time() - started_forecast
    check(forecast["model"] == "curve" and [d["day"] for d in forecast["daily"]] == [0, 1, 2, 3] and forecast["cards"] > 1000 and set(forecast["cards_by_scheduler"]) <= {"rwkv", "fsrs", "sm2"} and forecast["daily"][0]["due"]["mean"] > 0, f"a forecast of four days: reviews due on each, each card by its preset's scheduler ({forecast['cards_by_scheduler']})")
    progress_job = scheduler_api.start_rwkv_workload_forecast(days=2, paths=2)
    while scheduler_api.rwkv_workload_forecast_progress(progress_job["job_id"])["phase"] == "running":
        time.sleep(0.05)
    check(scheduler_api.rwkv_workload_forecast_progress(progress_job["job_id"])["phase"] == "complete", "and in the background, as a job to ask about")
    # a model without a curve: the fork's words
    session.close()
    instant_only = Session(col, os.path.join(WORK, "workload-instant"), {**EXACT, "model": "sm113"})
    instant_only.start()
    scheduler_api.configure(get_session=lambda: instant_only)
    check(not scheduler_api.rwkv_workload_simulation_available() and refused_value(lambda: scheduler_api.start_workload(quick)) == workload.NEEDS_CURVE, "(O9) RWKV-Instant's model alone: no simulation, with the fork's words")
    instant_only.close()
    scheduler_api.configure(get_session=lambda: None, get_col=lambda mw: getattr(mw, "col", None))
    col.close()
    print(f"workload: a simulation of 15 days, 30 cards, 3 retentions {seconds:.1f} s; a comparison (both answer models, 2 retentions) {compare_seconds:.1f} s; a forecast of 4 days, 3 paths {forecast_seconds:.1f} s; Cancel in the middle of a comparison of every card {cancel_seconds:.2f} s, a blocking call {event_seconds:.2f} s after its event")


def refused_value(call) -> str:
    try:
        call()
    except Exception as err:
        return str(err)
    return ""


def fsrs_tools_in_deck_options(path: str, info: dict) -> None:
    """(WP11) The fork's FSRS-6 tools in the deck options, worked out without
    its backend: O18's table, O3's copy, F12's text form."""
    from anki import deck_config_pb2

    from rwkv_review import fsrs_tools as ft

    # --- F12: "Maximum interval" as the fork writes and reads it (minimum-interval.test.ts) ---
    check([ft.string_to_maximum_interval(t) for t in ("1s", "1d", "1w", "1m", "1y")] == [1, 1, 7, 30, 365], "maximum interval: 1s, 1d, 1w, 1m, 1y read as the fork reads them")
    check([ft.maximum_interval_to_string(d) for d in (1, 7, 30, 365, 36500, 400)] == ["1d", "1w", "1m", "1y", "100y", "400d"], "maximum interval: written with the largest whole unit, as the fork writes it")
    check(ft.string_to_maximum_interval("0d") is None and ft.string_to_maximum_interval("3x") is None and ft.string_to_maximum_interval("999y") == 36500, "maximum interval: anything else refused, and no more than 36,500 days")

    # --- O18: the fork's answer intervals (button_intervals.rs, its own unit tests) ----------
    def ctx(**changes):
        values = dict(w=ft.model_parameters(ft.selected_parameters([])), desired_retention=0.9, learn_steps=ft.Steps([1.0, 10.0]), relearn_steps=ft.Steps([10.0]), maximum_interval=36500, minimum_lapse_interval=1, minimum_interval_secs=1, short_term_with_steps=True, learning_queues_disabled=False, allow_short_term=True, fuzz=ft.FuzzConfig())
        values.update(changes)
        return ft.Context(**values)

    days = lambda n: ("days", n)  # noqa: E731
    secs = lambda n: ("secs", n)  # noqa: E731
    vectors = [
        ("day buttons form a strict chain", ctx(), [3.0, 3.0, 3.0, 3.0], None, [days(3), days(4), days(5), days(6)]),
        ("and for a review", ctx(), [3.0, 3.0, 3.0, 3.0], 0, [days(3), days(4), days(5), days(6)]),
        ("sub-day buttons stay unrounded and ordered", ctx(), [0.01, 0.005, 0.25, 0.4], None, [secs(864), secs(864), secs(21_600), secs(34_560)]),
        ("mixed buttons chain within each queue", ctx(), [0.1, 0.2, 1.2, 1.4], None, [secs(8_640), secs(17_280), days(1), days(2)]),
        ("twelve hours or more uses whole days", ctx(), [0.25, 0.5, 0.75, 0.99], None, [secs(21_600), days(1), days(2), days(3)]),
        ("and for a review", ctx(), [0.25, 0.5, 0.75, 0.99], 1, [secs(21_600), days(1), days(2), days(3)]),
        ("configured steps do not floor later buttons", ctx(), [None, None, 2.0, 2.0], None, [None, None, days(2), days(3)]),
        ("disabled learning queues round sub-day intervals up", ctx(learning_queues_disabled=True), [0.2, 0.3, 0.4, 0.6], None, [days(1), days(2), days(3), days(4)]),
        ("disabled same-day reviews round fractional intervals up", ctx(short_term_with_steps=False), [0.1, 0.2, 0.3, 0.4], None, [days(1), days(2), days(3), days(4)]),
        ("and for a review", ctx(short_term_with_steps=False), [0.1, 0.2, 0.3, 0.4], 1, [days(1), days(2), days(3), days(4)]),
        ("maximum interval caps every day button", ctx(maximum_interval=5), [10.0, 11.0, 12.0, 13.0], 30, [days(5), days(5), days(5), days(5)]),
    ] + [(f"minimum seconds {m} floors sub-day buttons", ctx(minimum_interval_secs=m), [1.0 / 86_400.0, None, None, None], None, [secs(m), None, None, None]) for m in (1, 5, 60, 600)]
    for what, context, unrounded, previous, want in vectors:
        got = ft._button_intervals(context, [None if x is None else ft.f32(x) for x in unrounded], previous)
        check(got == want, f"the fork's answer intervals, its own example: {what} ({got})")
    lapse = ft._button_intervals(ctx(minimum_lapse_interval=3), [ft.f32(x) for x in (1.5, 2.0, 30.0, 40.0)], 10)
    check(lapse[0] == days(3) and lapse[1][1] >= 4, f"the fork's answer intervals, its own example: review Again is clamped to the minimum interval ({lapse})")

    # FSRS-6 in single precision against the add-on's FSRS (checked against Anki's own in fsrs_beside_the_model)
    rng = random.Random(11)
    worst = 0.0
    for _ in range(300):
        ratings = [rng.choice((1, 2, 3, 3, 3, 4)) for _ in range(8)]
        gaps = [0] + [rng.choice((0, 1, 2, 5, 13, 40)) for _ in range(7)]
        want = fsrs.states(list(fsrs.DEFAULT_PARAMETERS), ratings, gaps)
        memory = None
        w = ft.model_parameters(ft.selected_parameters([]))
        for (s, d), rating, gap in zip(want, ratings, gaps):
            memory = ft.next_states(w, memory, 0.9, float(gap))[rating - 1].memory
            worst = max(worst, abs(memory.stability - s) / s, abs(memory.difficulty - d) / d)
    check(worst < 1e-5, f"FSRS-6 of the table: the memory states of FSRS as the add-on computes it (largest relative gap {worst:.1e})")
    filled = ft.model_parameters([0.4, 0.6, 2.4, 5.8, 4.93, 0.94, 0.86, 0.01, 1.49, 0.14, 0.94, 2.18, 0.05, 0.34, 1.26, 0.29, 2.61])
    check(len(filled) == 21 and filled[17:] == [0.0, 0.0, ft.f32(0.01), 0.5] and abs(filled[4] - (4.93 + 2 * 0.94)) < 1e-5, "FSRS 4.5's parameters are filled in as the fork's fsrs-rs fills them (and w19 kept at its floor)")

    col = Collection(os.path.join(WORK, "fsrs-tools.anki2"))
    try:
        # Keep the day rollover ~12h away so sub-day labels ("5.1h", "5.9h") don't
        # cross next_day_at and round to "1d" when tests run late at night.
        col.set_config("rollover", (time.localtime().tm_hour + 12) % 24)
        conf = col.decks.get_config(1)
        fuzz = ft.review_fuzz_config(None)

        def table(**changes):
            values = dict(params=None, desired_retention=0.9, short_term_with_steps=True, learning_queues_disabled=False, fuzz=fuzz)
            values.update(changes)
            return [label.replace("⁨", "").replace("⁩", "") for label in ft.labels(col, ft.context(conf, **values))]

        # The default parameters: Again's stability is 0.212 days, 5.1 hours, under twelve: in
        # seconds; Hard, Good and Easy round to 1, 2, 8 days (each a day longer than the one
        # before); Good again 0.212 days later, the same day for FSRS: short-term stability
        # 0.212 x exp(w17 (w18)) x 0.212^-w19 = 0.247 days, 5.9 hours; Again then, 2 hours.
        check(table(learn_steps=[], relearn_steps=[]) == ["5.1h", "1d", "2d", "8d", "5.9h", "2h", "1d", "11d"], f"new card intervals, no learning steps: the fork's rows ({table(learn_steps=[], relearn_steps=[])})")
        with_steps = table(learn_steps=[1.0, 10.0], relearn_steps=[10.0])
        check(with_steps == ["<1m", "<10m", "2d", "8d", "<10m", "<1m", "<10m", "11d"], f"new card intervals, steps 1m 10m and 10m: the card at its last step, Again goes back to the first, Good after Again to the second ({with_steps})")
        check(table(learn_steps=[], relearn_steps=[], short_term_with_steps=False)[:4] == ["1d", "2d", "3d", "8d"], "with \"Allow same day review\" off, intervals under twelve hours become a day, each button a day longer")
        check(table(learn_steps=[1.0, 10.0], relearn_steps=[10.0], learning_queues_disabled=True)[:4] == ["1d", "2d", "3d", "8d"], "with the learning queues skipped, every answer a review in days")
        check(table(learn_steps=[], relearn_steps=[], desired_retention=0.8)[3] != "8d" and table(learn_steps=[], relearn_steps=[], maximum_interval=5)[3] == "5d", "another desired retention gives other intervals; the maximum interval caps them")
        # (two numbers are not a set of parameters: the fork falls back to the preset's or the defaults)
        check(ft.selected_parameters([1.0, 2.0]) == [ft.f32(x) for x in ft.FSRS6_DEFAULT_PARAMETERS] and table(params=[1.0, 2.0], learn_steps=[], relearn_steps=[])[0] == "5.1h", "parameters that are not a set fall back as the fork's fsrs_params() does")

        # --- O3: "Apply Schedule to All Presets" (apply-schedule.test.ts, its own examples) -----
        def preset(other=None, **fields):
            config = deck_config_pb2.DeckConfig.Config(**fields)
            config.other = json.dumps(other or {}).encode()
            return config

        def aux(config):
            return json.loads(config.other or b"{}")

        def schedulers(config):
            other = aux(config)
            rwkv, fsrs_ = other.get("jschoreels.rwkv", {}), other.get("jschoreels.fsrs", {})
            # DeckConfig.Config.FsrsVersion: Seven=0 (omitted), Six=1, Five=2, Four=3
            ver = {0: 7, 1: 6, 2: 5, 3: 4}.get(fsrs_.get("fsrs_version", 0), 7)
            due = "rwkv-curve" if rwkv.get("rwkv_review_enabled") else f"fsrs-{ver}"
            return ("rwkv-instant" if rwkv.get("rwkv_review_instant_order_enabled") else due), due

        source_other = {"jschoreels.rwkv": {"rwkv_review_instant_order_enabled": True, "rwkv_review_min_elapsed_secs": 60, "rwkv_review_precompute_next_card": False}, "jschoreels.fsrs": {"fsrs_params_7": [2.0] * 34}}
        target_other = {"jschoreels.rwkv": {"rwkv_review_enabled": True, "rwkv_review_min_elapsed_secs": 10}, "jschoreels.fsrs": {"fsrs_params_7": [1.0] * 34}}
        source = preset(source_other, desired_retention=0.9, maximum_review_interval=1000, new_per_day=50)
        every = True
        for scheduler in (False, True):
            for fallback in (False, True):
                for settings_ in (False, True):
                    for retention in (False, True):
                        target = preset(target_other, desired_retention=0.8, maximum_review_interval=500, new_per_day=20)
                        ft.copy_schedule(target, source, ft.CopyOptions(scheduler, fallback, settings_, retention))
                        rwkv = aux(target).get("jschoreels.rwkv", {})
                        every &= schedulers(target) == (("rwkv-instant", "fsrs-7") if scheduler and fallback else ("rwkv-instant", "rwkv-curve") if scheduler else ("rwkv-curve", "rwkv-curve"))
                        every &= abs(target.desired_retention - (0.9 if retention else 0.8)) < 1e-6
                        every &= aux(target)["jschoreels.fsrs"]["fsrs_params_7"] == [2.0 if settings_ else 1.0] * 34
                        every &= rwkv.get("rwkv_review_min_elapsed_secs") == (60 if settings_ else 10)
                        every &= rwkv.get("rwkv_review_precompute_next_card", True) is (not settings_)
                        every &= target.maximum_review_interval == (1000 if settings_ else 500) and target.new_per_day == 20
        check(every, "Apply Schedule: each of the four can be copied alone, as in the fork's own example")
        six = preset({"jschoreels.fsrs": {"fsrs_version": 1}})
        instant = preset({"jschoreels.rwkv": {"rwkv_review_instant_order_enabled": True, "rwkv_review_enabled": True}})
        ft.copy_schedule(instant, six, ft.CopyOptions(False, True, False, False))
        curve = preset({"jschoreels.rwkv": {"rwkv_review_enabled": True}})
        curve_before = curve.SerializeToString()
        ft.copy_schedule(curve, six, ft.CopyOptions(False, True, False, False))
        seven = preset({})
        ft.copy_schedule(seven, six, ft.CopyOptions(False, True, False, False))
        check(schedulers(instant) == ("rwkv-instant", "fsrs-6") and curve.SerializeToString() == curve_before and seven.SerializeToString() == preset({}).SerializeToString(), "Apply Schedule: \"Fallback\" alone changes the due dates of RWKV-Instant presets only")
        both = preset({"jschoreels.rwkv": {"rwkv_review_instant_order_enabled": True, "rwkv_review_enabled": True}})
        ft.copy_schedule(both, six, ft.CopyOptions(True, False, False, False))
        both_curve = preset({"jschoreels.rwkv": {"rwkv_review_instant_order_enabled": True, "rwkv_review_enabled": True}})
        ft.copy_schedule(both_curve, preset({"jschoreels.rwkv": {"rwkv_review_instant_order_enabled": False, "rwkv_review_enabled": True}}), ft.CopyOptions(True, False, False, False))
        check(schedulers(both) == ("fsrs-6", "fsrs-6") and "rwkv_review_instant_order_enabled" not in aux(both).get("jschoreels.rwkv", {}), f"Apply Schedule: copying FSRS turns RWKV-Instant off, left out as the fork leaves it out ({aux(both)})")
        check(schedulers(both_curve) == ("rwkv-curve", "rwkv-curve") and aux(both_curve)["jschoreels.rwkv"].get("rwkv_review_instant_order_enabled") is False, f"and copying RWKV-Curve writes RWKV-Instant off out, so that the add-on reads it as the fork does ({aux(both_curve)})")
        kept = preset({"fsrs7IncludeSameDayEvaluate": False, "fsrs7EnableSchedulingPenalties": True, "fsrsEvaluationSearch": "deck:Old", "addon": {"enabled": True}})
        ft.copy_schedule(kept, preset({}), ft.CopyOptions(False, False, True, False))
        given = preset({})
        ft.copy_schedule(given, preset({"fsrs7IncludeSameDayOptimize": False, "fsrs7EnableSchedulingPenalties": True, "fsrsEvaluationSearch": "tag:study", "addon": {"enabled": False}}), ft.CopyOptions(False, False, True, False))
        check(aux(kept) == {"fsrs7IncludeSameDayOptimize": True, "fsrs7EnableSchedulingPenalties": False, "fsrsEvaluationSearch": "", "addon": {"enabled": True}}, f"Apply Schedule: what another add-on keeps in a preset stays, and absent options go back to their defaults ({aux(kept)})")
        check(aux(given) == {"fsrs7IncludeSameDayOptimize": False, "fsrs7EnableSchedulingPenalties": True, "fsrsEvaluationSearch": "tag:study"}, f"and they are copied as the fork copies them ({aux(given)})")
        old = preset({"jschoreels.fsrs": {"rwkv_review_min_elapsed_secs": 99}})
        ft.copy_schedule(old, preset({}), ft.CopyOptions(False, False, True, False))
        check("rwkv_review_min_elapsed_secs" not in json.dumps(aux(old)), "Apply Schedule: a value an earlier build of the fork kept under jschoreels.fsrs does not outlive the copy")

        # on a save of the page: every other preset, the ones the page did not send too, the deck's preset last
        a = col.decks.add_config("A")
        a["desiredRetention"] = 0.83
        a["jschoreels.rwkv"] = {"rwkv_review_instant_order_enabled": True, "rwkv_review_minimum_reviews_per_day": 7}
        col.decks.update_config(a)
        b = col.decks.add_config("B")
        b["new"]["perDay"] = 33
        col.decks.update_config(b)
        did = col.decks.id("Deck with B")
        deck = col.decks.get(did)
        deck["conf"] = b["id"]
        col.decks.save(deck)
        everything = col._backend.get_deck_configs_for_update(did)
        request = deck_config_pb2.UpdateDeckConfigsRequest(target_deck_id=did)
        for entry in everything.all_config:
            if entry.config.id == b["id"]:
                request.configs.add().CopyFrom(entry.config)
        changed = ft.apply_to_request(request, everything, "A", ft.CopyOptions())
        sent = {config.name: config for config in request.configs}
        check(changed == 2 and [config.name for config in request.configs][-1] == "B" and set(sent) == {"Default", "B"}, f"Apply Schedule on a save: every other preset, also one the page did not send, the deck's own last ({[c.name for c in request.configs]})")
        check(all(abs(sent[name].config.desired_retention - 0.83) < 1e-6 and aux(sent[name].config)["jschoreels.rwkv"] == {"rwkv_review_instant_order_enabled": True, "rwkv_review_minimum_reviews_per_day": 7} for name in sent) and sent["B"].config.new_per_day == 33, "each with the source's schedule, and the rest of it as it was")
        col.decks.update_deck_configs(request)
        check(abs(col.decks.get_config(1)["desiredRetention"] - 0.83) < 1e-6 and col.decks.get_config(b["id"])["jschoreels.rwkv"]["rwkv_review_minimum_reviews_per_day"] == 7 and col.decks.get(did)["conf"] == b["id"], "Anki saves them, and the deck keeps its preset")
        check(col.undo_status().undo != "" and ft.apply_to_request(request, everything, "nobody", ft.CopyOptions()) == 0, "one undo step for the save; a source that is gone copies nothing")
        col.undo()
        check(abs(col.decks.get_config(1)["desiredRetention"] - 0.9) < 1e-6 and "jschoreels.rwkv" not in col.decks.get_config(b["id"]), "and one undo takes all of it back")
    finally:
        col.close()
    print("FSRS tools: answer intervals, the table, Apply Schedule and the maximum interval checked")


def card_info(path: str, info: dict) -> None:
    """(WP5, I1-I5) The fork's rows in Card Info: its formats on its own
    examples, the rows of each kind of card against what the engine says for
    the fork's inputs, and that nothing is written."""
    from rwkv_review import cardinfo as ci
    from rwkv_review.engine import AnswerTimes

    # --- the fork's formats, on the examples of its own tests ---------------------------
    check(ci.format_buttons(ci.buttons_with_recall((0.6, 0.08, 0.16, 0.12), 0.45)) == "Again:55% Hard:10% Good:20% Easy:15%", "button probabilities: Again is what the recall leaves, the others share the recall (test_rwkv_scheduler.py)")
    check(ci.format_s90s((4, 5, 7, 10)) == "Again:4d Hard:5d Good:7d Easy:10d" and ci.format_s90s((1.25, 2.5, 3.75, None)) == "Again:1.25d Hard:2.5d Good:3.75d Easy:Unavailable", "S90 in days, two decimals at most, \"Unavailable\" where there is none")
    native = AnswerTimes((14.2, 9.84, 6.12, 4.03), (0.05, 0.12, 0.31, 0.45), 6.4, (0.1, 0.1, 0.7, 0.1))
    check(ci.answer_time_rows(native) == [("RWKV : Answer Time by Button", "Again:14s Hard:9.8s Good:6.1s Easy:4.0s"), ("RWKV : Expected Answer Time", "6.4s (Good under 3.9s: 31%)")], "answer times as the fork writes them (test_rwkv_answer_time.py)")
    check([ci.format_answer_seconds(v) for v in (0.36, 9.94, 12.6, 60.0)] == ["0.4s", "9.9s", "13s", "60s+"], "seconds as the fork rounds them")
    check(ci.answer_time_rows(None) == [] and ci.answer_time_rows(native._replace(seconds=(0.0, 1.0, 1.0, 1.0))) == [] and ci.answer_time_rows(native._replace(fast=(0.5, 0.5, 1.5, 0.5))) == [], "no answer-time rows for none, or for times out of bounds")
    check(ci.after_rows(None) == [("RWKV : R After Review", "Again:Unavailable Hard:Unavailable Good:Unavailable Easy:Unavailable"), ("RWKV : R After 10min", "Again:Unavailable Hard:Unavailable Good:Unavailable Easy:Unavailable")], "recall after an answer, unavailable")
    check(ci.after_rows([[0.65, 0.66], [0.7, 0.71], [0.75, 0.76], [0.8, 0.81]]) == [("RWKV : R After Review", "Again:65% Hard:70% Good:75% Easy:80%"), ("RWKV : R After 10min", "Again:66% Hard:71% Good:76% Easy:81%")], "and as the fork writes it")
    check(ci.format_recall(0.454) == "45%" and ci.format_recall(None) == "Unavailable", "recall in whole percent")

    work = os.path.join(WORK, "card-info.anki2")
    shutil.copy(path, work)
    col = Collection(work)
    alpha, one, beta, gamma = (info["decks"][name] for name in ("Alpha", "Alpha::one", "Beta", "Gamma"))
    plain = info["presets"]["plain"]
    # a card in relearning steps, of a preset with RWKV-Instant
    turn_on(col, info["presets"]["steps"])
    col.decks.select(beta)
    top = col.sched.get_queued_cards().cards[0]
    answer(col, top, CardAnswer.AGAIN)
    learning_card = top.card.id
    written = lambda: [col.db.first("select count(), max(mod), sum(ivl), sum(due), sum(queue), sum(length(data)) from cards"), col.db.first("select count(), max(mod) from notes"), col.db.first("select count(), max(id) from revlog"), col.mod]  # noqa: E731
    review_card = col.db.scalar("select id from cards where did = ? and type = 2 order by id limit 1", one)
    off_card = col.db.scalar("select id from cards where did = ? and type = 2 order by id limit 1", gamma)
    new_card = col.db.scalar("select id from cards where did = ? and type = 0 order by id limit 1", one)
    check(col.get_card(learning_card).type == 3 and new_card is not None, "(a card in relearning steps, and a new card)")
    labels = lambda found: [label for label, _value in found]  # noqa: E731
    value = lambda found, label: dict(found).get(label)  # noqa: E731

    # without the model
    found, retry = ci.rows(col, None, review_card, fallback="FSRS")
    check(found == [(ci.RECALL, "Unavailable"), (ci.SOURCE, "FSRS (RWKV backend unavailable)"), *ci.after_rows(None)] and not retry, "(I1) no model: \"Unavailable\", and why, as the fork says it")
    found, retry = ci.rows(col, None, review_card, fallback="SM2", starting=True)
    check(value(found, ci.SOURCE) == "SM2 (RWKV unavailable)" and retry, "while it starts: unavailable for now, and the page asks again")
    check(ci.rows(col, None, off_card, fallback="FSRS") == ([], False), "a preset without RWKV: no rows")

    session = Session(col, os.path.join(WORK, "card-info-state"), EXACT)
    session.start()
    before = written()
    now = int(time.time() * 1000)

    def asked(cid):
        card = col.get_card(cid)
        conf = col.decks.config_dict_for_deck_id(card.odid or card.did)
        return ci.card_input(card, conf, ci.state_kind(col._backend.get_scheduling_states(cid), card.type))

    def expected(cid, curve=False, times=False):
        """The rows from the engine's own answers to the fork's inputs, asked one by one."""
        question = asked(cid)
        p = session.engine.predict([question], now).get(cid)
        after = session.engine.recall_after_answers([question], now).get(cid)
        out = [(ci.RECALL, ci.format_recall(p.p_recall))]
        out.append((ci.BUTTONS, ci.format_buttons(ci.buttons_with_recall(p.buttons, p.p_recall))))
        out.append((ci.SOURCE, "RWKV"))
        if times:
            out += ci.answer_time_rows(session.engine.answer_times([question], now).get(cid))
        if curve:
            states = col._backend.get_scheduling_states(cid)
            out += [(ci.CURVE_S90, ci.format_s90s(p.s90s)), (ci.FSRS_S90, ci.format_s90s([ci.fsrs_s90(getattr(states, f)) for f in ci.RATING_FIELDS]))]
        return out + ci.after_rows(after)

    instant_has_head = bool((session.engine.hello() or {}).get("answer_times"))
    found, retry = ci.rows(col, session, review_card, fallback="FSRS", now_ms=now)
    want_instant = [ci.RECALL, ci.BUTTONS, ci.SOURCE] + ([ci.TIME_BY_BUTTON, ci.EXPECTED_TIME] if instant_has_head else []) + [ci.AFTER_REVIEW, ci.AFTER_TEN_MINUTES]
    check(labels(found) == want_instant and not retry, f"(I1-I3) a review card of RWKV-Instant with an Instant model: the fork's rows, in its order ({labels(found)})")
    check(found == expected(review_card, times=instant_has_head), f"their values are the engine's for the fork's inputs ({found})")
    check(value(found, ci.SOURCE) == "RWKV" and value(found, ci.RECALL) == ci.format_recall(session.engine.query([review_card], now)[review_card]), "the recall is the one the queue is ordered by")
    check(ci.CURVE_S90 not in labels(found) and (ci.TIME_BY_BUTTON in labels(found)) == instant_has_head, "(I4, I5) no curve from an Instant model, answer times when its head is present")
    for name, cid in (("a new card", new_card), ("a card in learning steps", learning_card)):
        found, _retry = ci.rows(col, session, cid, fallback="FSRS", now_ms=now)
        check(found == expected(cid, times=instant_has_head), f"{name}: the engine's values for the fork's inputs ({asked(cid)['state']}: {found[:1]})")
    check(asked(learning_card)["state"] in ("learning", "relearning") and asked(new_card)["state"] == "new", "the state the card would be answered in, as the fork asks")
    check(ci.rows(col, session, off_card, fallback="FSRS", now_ms=now) == ([], False), "a card of a preset without RWKV: no rows")
    found, _retry = ci.rows(col, session, off_card, fallback="FSRS", now_ms=now, reviewer_card_id=off_card)
    check(found == [(ci.RECALL, ci.format_recall(session.engine.query([asked(off_card)], now)[off_card])), (ci.SOURCE, "FSRS (RWKV disabled)")], "unless the reviewer shows it: its recall, \"RWKV disabled\" (the fork's reviewer predicts every card it shows)")
    check(written() == before, "nothing is written")

    # an answer the session has not taken in yet (the next pick does)
    queued = col.sched.get_queued_cards()
    answered = queued.cards[0].card.id
    answer(col, queued.cards[0], CardAnswer.GOOD)
    count, held = session.count, session.engine.stats()["reviews"]
    sample = sorted(session.cards)[:40]
    recall_before = session.engine.query(sample, now)
    later = now + 60_000
    found, retry = ci.rows(col, session, answered, fallback="FSRS", now_ms=later)
    check(session.count == count and session.engine.stats()["reviews"] == held and session.engine.query(sample, now) == recall_before, "an answer not yet taken in: the engine is left as the session knows it")
    session.sync()
    now = later
    check(found == expected(answered, times=instant_has_head) and not retry, "and the rows are those after the answer")
    session.close()

    # --- Small's two-head model, with RWKV-Curve and its answer-time head -----------------------
    conf = col.decks.get_config(plain)
    conf["jschoreels.rwkv"] = {**conf["jschoreels.rwkv"], "rwkv_review_enabled": True}
    col.decks.update_config(conf)
    models_dir = os.path.join(WORK, "rwkv_review", "models")
    head = os.path.join(models_dir, "sm118.time_head.f32.bin")
    has_head = os.path.exists(head)
    state_dir = os.path.join(WORK, "card-info-sm118")
    if has_head:  # a state saved without the head: no answer times in it
        os.rename(head, head + ".away")
        session = Session(col, state_dir, {**EXACT, "model": "sm118"})
        session.start()
        session.close()
        os.rename(head + ".away", head)
    session = Session(col, state_dir, {**EXACT, "model": "sm118"})
    session.start()
    now = int(time.time() * 1000)
    before = written()
    started = time.time()
    found, retry = ci.rows(col, session, review_card, fallback="FSRS", now_ms=now)
    took = time.time() - started
    want = [ci.RECALL, ci.BUTTONS, ci.SOURCE] + ([ci.TIME_BY_BUTTON, ci.EXPECTED_TIME] if has_head else []) + [ci.CURVE_S90, ci.FSRS_S90, ci.AFTER_REVIEW, ci.AFTER_TEN_MINUTES]
    check(labels(found) == want, f"(I4, I5) RWKV-Curve and the two-head model: S90 rows{', answer times' if has_head else ''} too, in the fork's order ({labels(found)})")
    check(found == expected(review_card, curve=True, times=has_head), f"and the engine's values ({found})")
    check(all(part.endswith("d") for part in value(found, ci.FSRS_S90).split()) and value(found, ci.FSRS_S90) == ci.format_s90s([ci.fsrs_s90(getattr(col._backend.get_scheduling_states(review_card), f)) for f in ci.RATING_FIELDS]), "FSRS's S90: the stability of each answer's state, as Anki makes it")
    if has_head:
        check(session.engine.stats()["times_complete"], "(I5) a state saved without answer times is given them from the review log")
        fresh = engine.Engine("sm118", session.config["precision"], session.day0)
        fresh.add(history.reviews(col), history.deck_presets(col))
        check(fresh.answer_times([asked(review_card)], now) == session.engine.answer_times([asked(review_card)], now), "and predicts the times of a replay of the whole history")
        fresh.close()
    session.close()
    # the fork's pair: the curve and S90 from SM118, the recall and answer times from SM113 beside it
    session = Session(col, os.path.join(WORK, "card-info-pair"), {**EXACT, "model": "sm118", "instant_model": "sm113"})
    session.start()
    found, _retry = ci.rows(col, session, review_card, fallback="FSRS", now_ms=now)
    alone = engine.Engine("sm113", session.config["precision"], session.day0)
    alone.add(history.reviews(col), history.deck_presets(col))
    check(session.engine.hello()["paired"] and labels(found) == want and found == expected(review_card, curve=True, times=has_head), f"with the pair of models: the same rows, the engine's values ({found[:1]})")
    check(value(found, ci.RECALL) == ci.format_recall(alone.query([asked(review_card)], now)[review_card]), "the recall that of the Instant model beside the two-head one, as in the fork")
    alone.close()
    conf["jschoreels.rwkv"] = {k: v for k, v in conf["jschoreels.rwkv"].items() if k != "rwkv_review_enabled"}
    col.decks.update_config(conf)
    found, _retry = ci.rows(col, session, review_card, fallback="FSRS", now_ms=now)
    check(ci.CURVE_S90 not in labels(found) and (ci.TIME_BY_BUTTON in labels(found)) == has_head, "without RWKV-Curve for the preset no S90 rows; the answer times stay with the model (the fork's rule)")
    check(written()[:3] == before[:3], "nothing is written")
    session.close()
    col.close()
    print(f"card info: rows checked{' with the answer-time head' if has_head else ' (no answer-time head among the engines)'}; {took * 1000:.0f} ms for one card's rows with the two-head model")


def rescheduling_with_curve(path: str, info: dict) -> None:
    """(WP6) RWKV-Curve's rescheduling (C7, O5's button, D1): which cards, what
    each gets (worked out here from the engine's curve), one undo step, no
    review-log row, nothing written when the engine fails; and (S23) a
    filtered deck ordered by retrievability gets the fork's order by RWKV
    recall."""
    import math as m

    from anki.decks import FilteredDeckConfig
    from rwkv_review import filtered_order, reschedule, searches

    work = os.path.join(WORK, "reschedule.anki2")
    shutil.copy(path, work)
    col = Collection(work)
    history.day0 = lambda col: synthetic.DAY0
    alpha, one, beta, gamma = (info["decks"][name] for name in ("Alpha", "Alpha::one", "Beta", "Gamma"))
    plain, steps, off = (info["presets"][name] for name in ("plain", "steps", "off"))
    f32 = curve.f32

    # nothing uses RWKV-Curve yet: nothing to reschedule, and no model needed for that
    check(reschedule.candidates(col) == [] and reschedule.reschedule(col, None) == reschedule.Result(True, None, 0, 0, 0), "no preset with RWKV-Curve: no card to reschedule, nothing written, no model asked")
    # RWKV-Curve for Beta's preset alone, and as the fallback of Alpha's (RWKV-Instant); Gamma's without RWKV
    settings.write_preset(col, steps, enabled=False, curve=True, min_other_answers=5, min_seconds=30, minimum_per_day=0)
    conf = col.decks.get_config(plain)
    conf["jschoreels.rwkv"] = {**conf["jschoreels.rwkv"], "rwkv_review_enabled": True}
    col.decks.update_config(conf)
    # cards that are not to change: one suspended, one buried, one in relearning steps, one in a filtered deck
    reviews = col.db.list("select id from cards where did = ? and type = 2 and queue = 2 order by id", beta)
    suspended, buried, relearning, in_filtered = reviews[:4]
    col.sched.suspend_cards([suspended])
    card = col.get_card(relearning)
    card.start_timer()
    col.sched.answer_card(col.sched.build_answer(card=card, states=col._backend.get_scheduling_states(relearning), rating=CardAnswer.AGAIN))
    fd = col.sched.get_or_create_filtered_deck(0)
    fd.name = "Beta filtered"
    fd.config.reschedule = True
    del fd.config.search_terms[:]
    fd.config.search_terms.append(FilteredDeckConfig.SearchTerm(search=f"cid:{in_filtered}", limit=1, order=FilteredDeckConfig.SearchTerm.Order.RANDOM))
    filtered_id = int(col.sched.add_or_update_filtered_deck(fd).id)
    check(col.db.first("select type, queue from cards where id = ?", relearning) == [3, 1] and col.db.first("select did, odid, queue from cards where id = ?", in_filtered) == [filtered_id, beta, 2], "(a card in relearning steps, and a review card in a rescheduling filtered deck)")

    chosen = models.for_session(col, {}, {})
    session = Session(col, os.path.join(WORK, "reschedule-state"), {**EXACT, "model": chosen[0], "instant_model": chosen[2]})
    session.start()
    col.sched.bury_cards([buried])  # (after the start: Anki's start of the day, which the start asks for, unburies)
    check(col.db.first("select type, queue from cards where id = ?", buried) == [2, -3], "(a buried review card)")
    frozen = int(time.time() * 1000)
    reschedule._now_ms = lambda: frozen

    def snapshot():
        return {row[0]: row[1:] for row in col.db.all("select id, nid, did, ord, mod, usn, type, queue, due, ivl, factor, reps, lapses, left, odue, odid, flags, data from cards")}

    def expected(deck_id=None):
        """What the fork gives each card, worked out here: the cards of
        RWKV-Curve's presets in the review queue, of the deck tree (their own
        deck in it) or of every deck, with the engine's curve for their
        deck's target."""
        configs = {int(c["id"]): c for c in col.decks.all_config()}
        home_conf = {int(d["id"]): configs[int(d["conf"])] for d in col.decks.all() if not d.get("dyn")}
        own = {int(d["id"]): d.get("desiredRetention") for d in col.decks.all() if not d.get("dyn")}
        target = {did: (float(own[did]) / 100 if float(own[did]) > 1 else float(own[did])) if own[did] else float(c.get("desiredRetention", 0.9)) for did, c in home_conf.items()}
        tree = set(col.decks.deck_and_child_ids(deck_id)) if deck_id is not None else None
        rows = col.db.all("select id, nid, did, case when odid != 0 then odid else did end, data from cards where type = 2 and queue = 2")
        cards = [r for r in rows if r[3] in home_conf and settings.curve_enabled(home_conf[r[3]]) and (tree is None or r[2] in tree)]
        last = {}
        for r in cards:
            lrt = json.loads(r[4]).get("lrt") if r[4] and r[4].startswith("{") else None
            if not lrt:
                lrt = col.db.scalar("select max(id) / 1000 from revlog where cid = ? and ease between 1 and 4 and type in (0, 1, 2, 3, 4, 5) and not (type = 3 and factor = 0)", r[0])
            if lrt:
                last[r[0]] = int(lrt)
        specs = [{"card": r[0], "note": r[1], "deck": r[3], "preset": int(home_conf[r[3]]["id"]), "state": "review", "target": target[r[3]], "enforce_grade_order": settings.enforce_grade_order(home_conf[r[3]])} for r in cards if r[0] in last]
        with session._busy:
            session.sync_for_search()
        predicted = session.engine.predict(specs, frozen)
        today, cut = col.sched.today, col.sched.day_cutoff
        out = {}
        for s in specs:
            p = predicted.get(s["card"])
            if p is None or p.interval is None or p.s90 is None:
                continue
            elapsed = max(0, cut - last[s["card"]]) // 86_400
            out[s["card"]] = {"ivl": int(p.interval), "due": max(0, today - elapsed + int(p.interval)), "s90": f32(p.s90), "target": s["target"]}
        return out

    want = expected(beta)
    before = snapshot()
    revlog_rows = col.db.scalar("select count() from revlog")
    calls = {"predict": 0, "update_cards": 0}
    real_predict, real_current, real_update, real_ask = session.engine.predict, session.engine.current, col.update_cards, session.engine._ask
    session.engine._ask = lambda request, *a, **k: (request.get("op") == "predict" and calls.__setitem__("predict", calls["predict"] + 1)) or real_ask(request, *a, **k)
    col.update_cards = lambda *a, **k: calls.__setitem__("update_cards", calls["update_cards"] + 1) or real_update(*a, **k)
    told = []
    result = reschedule.reschedule(col, session, beta, progress=lambda label, value, maximum: told.append(label))
    after = snapshot()
    changed = {cid for cid in before if before[cid] != after[cid]}
    check(result.built and result.updated == len(want) == len(changed) and changed == set(want) and len(want) > 100, f"Beta: the review cards of its RWKV-Curve preset are rescheduled, and no other card ({len(changed)} changed, {len(before) - len(changed)} unchanged)")
    check(not {suspended, buried, relearning, in_filtered} & changed, "not a suspended, a buried, a relearning card, nor one now in a filtered deck (its deck is that deck)")
    check(calls == {"predict": 1, "update_cards": 1}, f"one engine request for all the cards, one write ({calls})")
    check(told == [reschedule.PREPARING_STATE, reschedule.FINDING, reschedule.PREDICTING, reschedule.SAVING], f"the fork's words for how far it is ({told})")
    session.engine._ask = real_ask
    # the curve alone (`predict` with "fields"), or from an engine that does not announce it the full prediction: the same plan
    found = reschedule.candidates(col, None)
    planned = reschedule.items(col, session, found)
    session.engine._capabilities = frozenset()
    planned_by_full = reschedule.items(col, session, found)
    session.engine._capabilities = None
    check(planned == planned_by_full and len(planned) > 100, f"the intervals and S90s planned are the same with the curve alone and with the full prediction ({len(planned)} cards)")
    good = fields = 0
    for cid in want:
        card = col.get_card(cid)
        w = want[cid]
        b = before[cid]
        good += card.ivl == w["ivl"] and card.due == w["due"] and abs(card.memory_state.stability - w["s90"]) <= 1e-4 * max(1.0, w["s90"]) and abs(card.desired_retention - w["target"]) < 1e-6
        a = after[cid]
        # (nid, did, ord, type, queue, factor, reps, lapses, left, odue, odid, flags) as they were
        fields += [a[i] for i in (0, 1, 2, 5, 6, 9, 10, 11, 12, 13, 14, 15)] == [b[i] for i in (0, 1, 2, 5, 6, 9, 10, 11, 12, 13, 14, 15)]
    check(good == len(want), f"each gets the curve's interval for its deck's target, its due date that many days after its last answer, the S90 as its stability (the engine's, compared here: {good} of {len(want)})")
    w6 = fsrs.filled(col.decks.get_config(steps).get("fsrsParams6") or []) or fsrs.DEFAULT_PARAMETERS
    sm2_difficulty = lambda s90: min(max(11 - 1.5 / (m.exp(w6[8]) * s90 ** -w6[9] * m.expm1(0.1 * w6[10])), 1.0), 10.0)  # noqa: E731  (fsrs-rs memory_state_from_sm2, ease 2.5, 90%)
    had = {cid for cid in want if "d" in json.loads(before[cid][16] or "{}")}
    stayed = sum(abs(col.get_card(cid).memory_state.difficulty - json.loads(before[cid][16])["d"]) < 1e-3 for cid in had)
    made = sum(abs(col.get_card(cid).memory_state.difficulty - sm2_difficulty(want[cid]["s90"])) < 1e-3 for cid in set(want) - had)
    check(fields == len(want) and stayed == len(had) and made == len(want) - len(had), f"and nothing else: type, queue, ease, answers, lapses, deck, flags as they were, FSRS's difficulty kept ({len(had)}); a card without a memory state gets FSRS-6's for the S90 with the preset's parameters, as the fork's fsrs_memory_state_for_s90 ({len(want) - len(had)})")
    check(sum(after[cid][8] != before[cid][8] for cid in want) > len(want) // 4, f"(the intervals before were FSRS's: {sum(after[cid][8] != before[cid][8] for cid in want)} of {len(want)} differ now)")
    check(col.db.scalar("select count() from revlog") == revlog_rows, "no review-log row")
    check(col.undo_status().undo == reschedule.UNDO_NAME, f"one undo step, named as the fork names it ({col.undo_status().undo})")
    col.undo()
    restored = snapshot()
    check(restored == before, f"one undo restores every card ({sum(restored[c] != before[c] for c in before)} differ)")
    session.engine.predict, col.update_cards = real_predict, real_update

    # every deck: Alpha's cards (RWKV-Curve as RWKV-Instant's fallback) too, and the card in the filtered deck
    want = expected(None)
    before = snapshot()
    started = time.time()
    result = reschedule.reschedule(col, session, None)
    took = time.time() - started
    after = snapshot()
    changed = {cid for cid in before if before[cid] != after[cid]}
    homes = {cid: col.db.scalar("select case when odid != 0 then odid else did end from cards where id = ?", cid) for cid in changed}
    check(changed == set(want) and result.updated == len(want) and {homes[c] for c in changed} - {beta} and not {homes[c] for c in changed} & {gamma}, f"every deck: the review cards of every RWKV-Curve preset, none of Gamma's ({len(changed)} changed, {len(before) - len(changed)} unchanged)")
    card = col.get_card(in_filtered)
    check(in_filtered in changed and card.odue == want[in_filtered]["due"] and card.due == before[in_filtered][7] and card.did == filtered_id, "a card in a filtered deck: its due date at home is written, its place in the filtered deck kept")
    check(all(col.db.first("select type, queue from cards where id = ?", c) == [2, 2] for c in changed), "only review cards change")
    parts = reschedule.state.timings
    print(f"rescheduling: {len(want):,} cards in {took * 1000:.0f} ms: {parts['find'] * 1000:.0f} ms finding them, {parts['engine'] * 1000:.0f} ms for the curves (one request), {parts['write'] * 1000:.0f} ms writing them (one update_cards)")
    col.undo()
    check(snapshot() == before, "and undone")

    # the engine fails: nothing is written
    before = snapshot()
    steps_before = col.undo_status()

    def broken(*_a, **_k):
        raise EngineError("the engine stopped")

    session.engine.predict = session.engine.current = broken
    try:
        reschedule.reschedule(col, session, beta)
        raised = False
    except EngineError:
        raised = True
    session.engine.predict, session.engine.current = real_predict, real_current
    check(raised and snapshot() == before and col.undo_status().undo == steps_before.undo, "the engine fails: an error for the user, nothing written")
    session.ready = False
    result = reschedule.reschedule(col, session, beta)
    session.ready = True
    check(not result.built and result.changes is None and snapshot() == before, "without the model: \"could not be started\", nothing written")

    # a card without an FSRS memory state: the state FSRS-6 makes of the S90 with the preset's parameters
    bare = next(cid for cid in want if col.get_card(cid).did == beta)
    card = col.get_card(bare)
    card.memory_state = None
    col.update_card(card)
    check(col.get_card(bare).memory_state is None, "(a card without a memory state)")
    reschedule.reschedule(col, session, beta)
    card = col.get_card(bare)
    w = fsrs.filled(col.decks.get_config(steps).get("fsrsParams6") or []) or fsrs.DEFAULT_PARAMETERS
    s90 = want[bare]["s90"]
    difficulty = min(max(11 - 1.5 / (m.exp(w[8]) * s90 ** -w[9] * m.expm1(0.1 * w[10])), 1.0), 10.0)
    check(card.memory_state is not None and abs(card.memory_state.stability - s90) <= 1e-4 * max(1.0, s90) and abs(card.memory_state.difficulty - difficulty) < 1e-3, f"a card without a memory state: the S90, and FSRS-6's difficulty for it (fsrs_memory_state_for_s90: {card.memory_state.difficulty:.5f} against {difficulty:.5f})")
    col.undo()
    col.undo()

    # --- (S23) a filtered deck ordered by retrievability: the fork's order by RWKV recall ---
    searches.install(lambda: session)
    searches._now_ms = lambda: frozen
    col.sched.empty_filtered_deck(filtered_id)

    def keys_here(ids):
        """The fork's key for each card, worked out here: RWKV-Instant's recall
        for the cards of presets with RWKV, else FSRS's retrievability."""
        configs = {int(c["id"]): c for c in col.decks.all_config()}
        home_conf = {int(d["id"]): configs[int(d["conf"])] for d in col.decks.all() if not d.get("dyn")}
        active = {did for did, c in home_conf.items() if settings.preset_settings(c, False).enabled or settings.curve_enabled(c)}
        rows = {r[0]: r for r in col.db.all(f"select id, nid, type, case when odid != 0 then odid else did end, data, due, ivl from cards where id in ({','.join(map(str, ids))})")}
        kinds = {0: "new", 1: "learning", 2: "review", 3: "relearning"}
        specs = [{"card": c, "note": r[1], "deck": r[3], "preset": int(home_conf[r[3]]["id"]), "state": kinds[r[2]]} for c, r in rows.items() if r[3] in active and r[2] != 0]
        with session._busy:
            session.sync_for_search()
        recall = session.engine.query(specs, frozen)
        out = {}
        now = time.time()
        for c, r in rows.items():
            if c in recall:
                out[c] = recall[c]
                continue
            data = json.loads(r[4]) if r[4] and r[4].startswith("{") else {}
            decay = fuzz.decay_of(home_conf[r[3]])
            elapsed = max(0.0, now - data["lrt"]) / 86_400 if data.get("lrt") else max(0, col.sched.today - (r[5] - r[6])) * 1.0
            factor = 0.9 ** (-1 / decay) - 1
            if data.get("s"):
                out[c] = (1 + factor * elapsed / data["s"]) ** -decay
            else:  # the fork's SM-2 overdueness
                due = r[5]
                out[c] = -(max(0, col.sched.today - (due - r[6])) + 0.001) / max(r[6], 1)
        return out

    def ordered_deck(name, *terms, deck_id=0):
        fd = col.sched.get_or_create_filtered_deck(deck_id)
        fd.name = name
        del fd.config.search_terms[:]
        for text, limit, order in terms:
            fd.config.search_terms.append(FilteredDeckConfig.SearchTerm(search=text, limit=limit, order=order))
        return int(col.sched.add_or_update_filtered_deck(fd).id)

    # Gamma's cards (no RWKV) with FSRS memory states of all kinds, so that their retrievability lies among Beta's recall
    from anki.cards import FSRSMemoryState

    rng = random.Random(7)
    gamma_cards = [col.get_card(c) for c in col.db.list("select id from cards where did = ? and type = 2", gamma)]
    for card in gamma_cards:
        card.memory_state = FSRSMemoryState(stability=rng.uniform(2.0, 400.0), difficulty=5.0)
    col.update_cards(gamma_cards)
    asc, desc, rnd = FilteredDeckConfig.SearchTerm.Order.RETRIEVABILITY_ASCENDING, FilteredDeckConfig.SearchTerm.Order.RETRIEVABILITY_DESCENDING, FilteredDeckConfig.SearchTerm.Order.RANDOM
    search = "(deck:Beta OR deck:Gamma) is:review"
    pool = list(col.find_cards(f"({search}) -is:suspended -is:buried -deck:filtered"))
    key = keys_here(pool)
    in_order = lambda ids, reverse=False: all((key[a] >= key[b] - 1e-6) if reverse else (key[a] <= key[b] + 1e-6) for a, b in zip(ids, ids[1:]))  # noqa: E731
    revlog_rows = col.db.scalar("select count() from revlog")
    deck_id = ordered_deck("RWKV order", (search, 40, asc))
    inside = col.db.list("select id from cards where did = ? order by due, id", deck_id)
    left = [c for c in pool if c not in inside]
    rwkv_inside = sum(col.db.scalar("select case when odid != 0 then odid else did end from cards where id = ?", c) == beta for c in inside)
    check(len(inside) == 40 and in_order(inside) and min(key[c] for c in left) >= key[inside[-1]] - 1e-6, f"ordered by retrievability: the 40 lowest by the fork's key, in its order (RWKV recall for Beta's cards, FSRS's retrievability for Gamma's; {rwkv_inside} of Beta)")
    check(0 < rwkv_inside < 40, "both kinds of card in the deck")
    dues = col.db.list("select due from cards where did = ? order by due", deck_id)
    check(dues == list(range(filtered_order.START, filtered_order.START + 40)), "at the places Anki numbers them from, one after the other")
    check(col.decks.get(deck_id)["terms"][0][0] == col.build_search_string(search) and col.undo_status().undo == col.tr.actions_build_filtered_deck() and col.db.scalar("select count() from revlog") == revlog_rows, "the search kept as Anki writes it; one undo step, Anki's name; no review-log row")
    # Anki's own order for the same deck ("Build Deck Now in FSRS Order")
    col.undo()
    check(not col.decks.by_name("RWKV order") and not col.db.scalar("select count() from cards where odid != 0"), "undo takes it back whole")
    filtered_order.state.fsrs_order_once = True
    deck_id = ordered_deck("RWKV order", (search, 40, asc))
    anki_inside = col.db.list("select id from cards where did = ? order by due, id", deck_id)
    check(set(anki_inside) != set(inside) and not filtered_order.state.fsrs_order_once, f"Anki's own order (FSRS alone) takes other cards: the order by RWKV recall is the add-on's ({len(set(anki_inside) - set(inside))} differ)")
    col.undo()
    deck_id = ordered_deck("RWKV order", (search, 25, desc))
    inside = col.db.list("select id from cards where did = ? order by due, id", deck_id)
    left = [c for c in pool if c not in inside]
    check(len(inside) == 25 and in_order(inside, reverse=True) and max(key[c] for c in left) <= key[inside[-1]] + 1e-6, "descending: the 25 highest, highest first")
    rebuilt = col.sched.rebuild_filtered_deck(deck_id)
    again = col.db.list("select id from cards where did = ? order by due, id", deck_id)
    check(rebuilt.count == 25 and set(again) == set(inside) and in_order(again, reverse=True) and col.undo_status().undo == col.tr.actions_rebuild() and col.decks.get(deck_id)["terms"][0][0] == col.build_search_string(search), "rebuilt: the same, in one undo step named as Anki's, the search kept")
    col.sched.empty_filtered_deck(deck_id)
    # a first search Anki fills by its own order, a second ordered by retrievability from the cards left
    deck_id = ordered_deck("RWKV two", (search, 10, rnd), (search, 15, asc), deck_id=deck_id)
    rows = col.db.all("select id, due from cards where did = ? order by due, id", deck_id)
    first, second = [c for c, _d in rows[:10]], [c for c, _d in rows[10:]]
    rest = [c for c in pool if c not in first and c not in second]
    check(len(rows) == 25 and [d for _c, d in rows] == list(range(filtered_order.START, filtered_order.START + 25)) and in_order(second) and min(key[c] for c in rest) >= key[second[-1]] - 1e-6, "two searches: the first Anki's, the second the 15 lowest of the cards left, after it")
    col.sched.empty_filtered_deck(deck_id)
    # with an RWKV term in the search as well: scored together
    beta_keys = sorted(key[c] for c in pool if col.db.scalar("select did from cards where id = ?", c) == beta)
    mid = f"{beta_keys[len(beta_keys) // 2]:.3f}"
    deck_id = ordered_deck("RWKV two", (f"deck:Beta prop:rwkv:r<{mid}", 20, asc), deck_id=deck_id)
    inside = col.db.list("select id from cards where did = ? order by due, id", deck_id)
    written = f"deck:Beta prop:rwkv:r<{searches.rust_display(searches.f32(float(mid)))}"
    check(len(inside) == 20 and in_order(inside) and all(key[c] < float(mid) + 1e-6 for c in inside) and col.decks.get(deck_id)["terms"][0][0] == written, f"with prop:rwkv:r in the search too: its cards, in the fork's order, the fork's text kept ({col.decks.get(deck_id)['terms'][0][0]})")
    col.sched.empty_filtered_deck(deck_id)
    # without FSRS, or with no preset using RWKV, Anki's own order applies
    check(not filtered_order.wanted(col, [FilteredDeckConfig.SearchTerm(search=search, limit=5, order=rnd)], False) and filtered_order.wanted(col, [FilteredDeckConfig.SearchTerm(search=search, limit=5, order=asc)], False), "only a search with a limit ordered by retrievability")
    col.set_config("fsrs", False)
    check(not filtered_order.wanted(col, [FilteredDeckConfig.SearchTerm(search=search, limit=5, order=asc)], False), "and with FSRS on, as in the fork")
    col.set_config("fsrs", True)
    session.close()
    session.ready = False
    try:
        ordered_deck("RWKV cold", (search, 10, asc))
        failed = None
    except RuntimeError as err:
        failed = str(err)
    check(failed == searches.PREPARATION_FAILED and not col.decks.by_name("RWKV cold"), f"ordered by retrievability while the model is not there: the fork's message, nothing built ({failed})")
    terms = lambda text, order: [FilteredDeckConfig.SearchTerm(search=text, limit=10, order=order)]  # noqa: E731
    check(searches.deck_needs_state(col, terms(search, asc)) == "order" and searches.deck_needs_state(col, terms("deck:Beta prop:rwkv:r<0.5", asc)) == "search" and searches.deck_needs_state(col, terms(search, rnd)) is None, "the fork's question before it, by what the deck needs the model for: its order (with \"Build Deck Now in FSRS Order\"), or its search")
    check(searches.ORDER_COLD_FSRS == "Build Deck Now in FSRS Order" and searches.ORDER_COLD_TEXT.startswith("This filtered deck is sorted by retrievability, but the RWKV state is not ready."), "in the fork's words")
    searches.uninstall()
    searches._now_ms = lambda: int(time.time() * 1000)
    reschedule._now_ms = lambda: int(time.time() * 1000)
    col.close()


def statistics(path: str, info: dict) -> None:
    """(WP9) What the fork offers statistics and other add-ons, on stock Anki:
    the stored predictions beside the collection (I11) and what Search Stats
    Extended reads of them, the Memorised history (I12), the recall
    projection (I13), the fork's Collection methods (A1, A2), the module
    `aqt.rwkv_scheduler` (A5) and the numbers of the fork's two-series graph
    (I6). Search Stats Extended is not installed: its statements and calls
    are those of its source (sse_contract.py)."""
    import base64
    import math
    import sqlite3

    import sse_contract as sse
    from rwkv_review import fsrs_api, fsrs_tools, memorised, scheduler_api, searches, stats_graph
    from rwkv_review import retrievability_cache as cache

    folder = os.path.join(WORK, "statistics")
    os.makedirs(folder)
    col_path = os.path.join(folder, "collection.anki2")
    shutil.copy(path, col_path)
    state_dir = os.path.join(folder, "state")
    os.makedirs(state_dir)
    col = Collection(col_path)
    precision = "compact_lowrank"
    content = lambda: [col.db.all(f"select count(), {total} from {table}") for table, total in (("cards", "sum(mod)"), ("notes", "sum(mod)"), ("revlog", "sum(id)"), ("deck_config", "sum(mtime_secs)"), ("decks", "sum(mtime_secs)"), ("config", "sum(mtime_secs)"))] + [col.mod]  # noqa: E731

    # --- the file beside the collection, the fork's tables (rslib/src/storage/sqlite.rs, revlog/mod.rs) ---
    where = cache.cache_path(col_path)
    check(where == os.path.join(folder, "rwkv-state-cache", "collection.retrievability-cache.sqlite"), f"(I11) the stored predictions where the fork keeps them ({os.path.relpath(where, folder)})")
    store = cache.Store(where)
    for table, roles in ((sse.FSRS_TABLE, "('final_fit', 'validation_fold', 'post_optimization')"), (sse.RWKV_TABLE, "('final_fit', 'test_fold', 'validation_fold', 'post_optimization')")):
        shape = [(row[1], row[2], row[3], row[4], row[5]) for row in store.all(f"pragma table_info({table})")]
        sql = store.all("select sql from sqlite_master where name = ?", table)[0][0]
        check(shape == [("revlog_id", "INTEGER", 1, None, 1), ("prediction", "REAL", 1, None, 0), ("source", "TEXT", 1, None, 4), ("updated_at", "INTEGER", 1, None, 0), ("sample_role", "TEXT", 1, "'final_fit'", 2), ("fold_index", "INTEGER", 1, "-1", 3)] and roles in sql and "CHECK(prediction >= 0 AND prediction <= 1)" in sql, f"{table}: the fork's columns, key and checks")
    check({row[0] for row in store.all("select name from sqlite_master where type = 'index'")} >= {"ix_fsrs_review_retrievability_role_revlog", "ix_rwkv_review_retrievability_role_revlog"}, "and its indexes")
    col.sched.suspend_cards([info["special"]["suspended"]])  # (something in the undo history)
    check(cache.attach(col, store) and sse.attached(col), "attached to Anki's connection as retrievability_cache, locked normally there")
    check(col.db.scalar(f"pragma {cache.SCHEMA}.journal_mode") == "wal", "in WAL mode: Anki reads while the add-on writes")
    store.set_rwkv([(1, 0.5, cache.POST_OPTIMIZATION, -1)], "test")
    check(col.db.scalar(f"select prediction from {cache.SCHEMA}.{sse.RWKV_TABLE} where source = 'test'") == 0.5, "what the add-on's connection writes, Anki's reads at once")
    sse.ensure_own_tables(col)  # Search Stats Extended's own tables, through col.db
    col.db.execute(f"insert into {cache.SCHEMA}.search_stats_rwkv_memorised_meta values (1, 'x', 1, 2, 3)")
    check(store.all("select identity from search_stats_rwkv_memorised_meta") == [("x",)], "and what another add-on writes there through Anki's, the add-on's reads")
    store._transaction(lambda db: db.execute(f"delete from {sse.RWKV_TABLE} where source = 'test'"))
    before = content()

    # --- (I11) the fork's "Prepare Calibration Data" -------------------------------------------
    col.sched.unsuspend_cards([info["special"]["suspended"]])
    undo = col.undo_status().undo
    reviews = history.reviews(col)
    col._backend.sched_timing_today()  # as when a profile opens: Anki notes the day it last unburied cards
    unprepared = content()
    started = time.time()
    prepared = cache.prepare(col, store, state_dir, "sm113", precision, folder)
    took = time.time() - started
    check(bool(undo) and col.undo_status().undo == undo and content() == unprepared, "preparing leaves Anki's undo history alone and writes nothing to the collection")
    known = fsrs.presets(col)
    cards = fsrs.histories(col, history.deck_presets(col), known)
    current = fsrs.predictions(cards, lambda preset: known[preset].parameters)
    held = fsrs.held_out(col, cards)
    rows = dict(((rid, role, fold), p) for rid, p, role, fold in store.all(f"select revlog_id, prediction, sample_role, fold_index from {sse.FSRS_TABLE}"))
    check(sum(1 for key in rows if key[1] == "final_fit") == len(current) and all(abs(rows[(rid, "final_fit", -1)] - p) < 1e-6 for rid, p in current.items()), f"FSRS with the deck options' parameters: one final_fit row for each review it predicts ({len(current)})")
    check(sum(1 for key in rows if key[1] == "validation_fold") == len(held.recall) and all(abs(rows[(rid, "validation_fold", held.fold_of[rid])] - p) < 1e-6 for rid, p in held.recall.items()), f"held out: validation_fold, in the part it was predicted in ({len(held.recall)})")
    check(sorted({key[2] for key in rows if key[1] == "validation_fold"}) == [0, 1, 2, 3, 4], "the fork's five parts, numbered from 0")
    replay = engine.predictions_before_each_review(reviews, history.deck_presets(col), "sm113", precision, synthetic.DAY0, folder)
    ours = {(rid, role, fold): (p, source) for rid, p, role, fold, source in store.all(f"select revlog_id, prediction, sample_role, fold_index, source from {sse.RWKV_TABLE}")}
    validation = store.fsrs_validation_folds(reviews[-1].id)
    check(len(ours) == len(reviews) == prepared["rwkv_rows"] and all(source == cache.RWKV_RECOMPUTE for _p, source in ours.values()), f"RWKV: one row for each review of the model's history, source rwkv_calibration_recompute ({len(ours)})")
    by_id = {key[0]: (key, value) for key, value in ours.items()}
    check(all(abs(by_id[r.id][1][0] - replay[r.id]) < 1e-6 for r in reviews), "each the prediction before the answer, as a replay of the history records it")
    tests = {key[0]: key[2] for key in ours if key[1] == "test_fold"}
    check(tests == {rid: fold for rid, fold in validation.items() if rid in by_id} and all(key[1] == "final_fit" and key[2] == -1 for key in ours if key[0] not in tests), f"test_fold where FSRS has a held-out prediction, in FSRS's part; final_fit elsewhere ({len(tests)} test reviews)")
    check(cache.available(col, store, state_dir, "sm113", precision), "the data is then available, as the fork's rwkv_calibration_data_available says")
    cids = list(col.find_cards(""))
    fsrs_read = sse.read_fsrs(col, cids)
    rwkv_read = sse.read_rwkv(col, cids, fsrs_read)
    missing = sse.missing_validation(fsrs_read, rwkv_read)
    new_again = info["special"]["new_again"]
    check(len(rwkv_read) == len(tests) and len(fsrs_read) == len(validation) and {col.db.scalar("select cid from revlog where id = ?", rid) for rid in missing} <= {new_again}, f"Search Stats Extended's reads: the held-out reviews of both, paired; FSRS's alone only for a card the model does not see (a card made new again: {len(missing)})")
    print(f"stored predictions: prepared in {took:.1f} s ({prepared['fsrs_rows']} FSRS rows, {prepared['rwkv_rows']} RWKV rows), file {store.size() / 1e6:.1f} MB")

    # the add-on's own calibration: the same figures, and the same rows, with the store
    plain_figures = calibration.compute(col, "sm113", precision, folder)
    with_store = calibration.compute(col, "sm113", precision, folder, store=store, state_dir=state_dir)
    for key in ("stored_fsrs", "stored_rwkv"):
        check(key in with_store, f"the calibration window stores the predictions too ({key}: {with_store.get(key)}, {with_store.get('stored_error')})")
        with_store.pop(key)
    with_store["fsrs"].pop("seconds")
    plain_figures["fsrs"].pop("seconds")
    check(with_store == plain_figures, "and its figures are what they are without storing")
    check({key: value[0] for key, value in ours.items()} == {(rid, role, fold): p for rid, p, role, fold in store.all(f"select revlog_id, prediction, sample_role, fold_index from {sse.RWKV_TABLE}")}, "the rows it stores are those of the preparation")

    # --- answers record their predictions, as the fork's backend does with each answer ----------
    session = Session(col, os.path.join(folder, "session"), EXACT)
    session.start()
    recorder = cache.Recorder(store, state_dir, lambda c, deck: settings.preset_settings(c.decks.config_dict_for_deck_id(deck), False).enabled)
    session.recorder = recorder.for_session(session)
    check(session._records, "the engine records the prediction before an answer (its second protocol)")
    alpha = info["decks"]["Alpha"]
    col.decks.select(alpha)
    answered = []
    from anki.cards_pb2 import FsrsMemoryState

    with_state = 0
    for deck_id in col.decks.deck_and_child_ids(alpha):  # (reviews, not new cards, come first)
        conf = col.decks.config_dict_for_deck_id(deck_id)
        conf["new"]["perDay"] = 0
        col.decks.update_config(conf)
    # (the made-up log has no memory states: Anki's own, for the review cards of the deck)
    with_memory = []
    for cid in col.db.list(f"select id from cards where type = 2 and did in ({','.join(map(str, col.decks.deck_and_child_ids(alpha)))})"):
        card = col.get_card(cid)
        computed = col._backend.compute_memory_state(cid)
        card.memory_state = FsrsMemoryState(stability=computed.state.stability, difficulty=computed.state.difficulty)
        card.decay = computed.decay
        with_memory.append(card)
    col.update_cards(with_memory)
    for rating in [CardAnswer.GOOD, CardAnswer.AGAIN, CardAnswer.GOOD] * 6:
        top = col.sched.get_queued_cards().cards[0]
        card_before = col._backend.get_card(top.card.id)
        answer(col, top, rating)
        recorder.answered(col, card_before)
        answered.append((top.card.id, card_before))
        check(session.sync() == 1, "the session takes the answer in")
        with_state += card_before.HasField("memory_state")
        if with_state >= 3:
            break
    check(with_state == 3, f"(review cards with a memory state among the answers: {with_state} of {len(answered)})")
    session.engine.stats()  # (the engine has replied to the answers, which nothing waited for)
    store.flush()
    some_cards = sorted(session.cards)[:200]
    at = int(time.time() * 1000)
    fresh_engine = engine.Engine("sm113", precision, synthetic.DAY0)
    fresh_engine.add(history.reviews(col), history.deck_presets(col))
    check(session.engine.query(some_cards, at) == fresh_engine.query(some_cards, at), "answers given with their predictions recorded leave the state a replay of the log gives")
    fresh_engine.close()
    session.refresh_all()  # a background update running meanwhile
    top = col.sched.get_queued_cards().cards[0]
    answer(col, top, CardAnswer.GOOD)
    synced = time.time()
    session.sync()
    check(time.time() - synced < 0.05, f"taking an answer in does not wait for the engine ({(time.time() - synced) * 1000:.1f} ms)")
    session.wait_for_refresh()
    session.engine.stats()
    store.flush()
    new_ids = [col.db.scalar("select max(id) from revlog where cid = ?", cid) for cid, _b in answered]
    rows = {(rid, source): (p, role, fold) for rid, p, source, role, fold in store.all(f"select revlog_id, prediction, source, sample_role, fold_index from {sse.RWKV_TABLE} where revlog_id in ({','.join(map(str, new_ids))})")}
    again = engine.predictions_before_each_review(history.reviews(col), history.deck_presets(col), "sm113", precision, synthetic.DAY0, folder)
    check(all(abs(rows[(rid, cache.RWKV_REVIEW)][0] - again[rid]) < 1e-6 and rows[(rid, cache.RWKV_REVIEW)][1:] == (cache.POST_OPTIMIZATION, -1) for rid in new_ids), "each answer's prediction: rwkv_review, post_optimization, what a replay records before it")
    check(all(rows[(rid, cache.RWKV_RECOMPUTE)] == (rows[(rid, cache.RWKV_REVIEW)][0], cache.FINAL_FIT, -1) for rid in new_ids), "and, the data being current, rwkv_calibration_recompute (final_fit), as the fork's answer does")
    fsrs_new = dict(store.all(f"select revlog_id, prediction from {sse.FSRS_TABLE} where source = 'fsrs_review' and sample_role = 'post_optimization'"))
    for (cid, card_before), rid in zip(answered, new_ids):
        w = cache.preset_parameters(col.decks.config_dict_for_deck_id(card_before.original_deck_id or card_before.deck_id))
        if card_before.HasField("memory_state"):
            last = card_before.last_review_time_secs if card_before.HasField("last_review_time_secs") else col.db.scalar("select max(id) / 1000 from revlog where cid = ? and id < ?", cid, rid)
            days = max(0, col.sched.day_cutoff - last) // 86_400
            check(rid in fsrs_new and abs(fsrs_new[rid] - fsrs.recall_after(w, card_before.memory_state.stability, days)) < 1e-5, f"FSRS's recall at the answer: fsrs_review, post_optimization, whole days since the last review ({fsrs_new.get(rid)})")
    check(cache.available(col, store, state_dir, "sm113", precision), "the stored data stays complete as answers are given")
    fsrs_read = sse.read_fsrs(col, cids)
    rwkv_read = sse.read_rwkv(col, cids, fsrs_read)
    posts = {row[0] for row in fsrs_read if row[2] == "post_optimization"}
    paired = {row[0] for row in rwkv_read if row[2] == "post_optimization"}
    check(len(posts & set(new_ids)) == 3 and not sse.missing_post(fsrs_read, rwkv_read) and posts <= paired, f"Search Stats Extended pairs the answers' FSRS and RWKV predictions (post_optimization: {len(posts)})")

    # FSRS's folds changed: the roles are written anew, with no replay
    some = next(iter(validation))
    store.set_fsrs([(some, 0.5, cache.VALIDATION_FOLD, (validation[some] + 1) % 5)], "elsewhere")
    check(not cache.available(col, store, state_dir, "sm113", precision), "other FSRS folds: the RWKV data no longer matches")
    started = time.time()
    check(cache.ensure(col, store, state_dir, "sm113", precision, folder) and time.time() - started < 3, f"ensure gives the reviews their new roles without a replay ({time.time() - started:.2f} s)")
    check(store.all(f"select fold_index from {sse.RWKV_TABLE} where revlog_id = ? and sample_role = 'test_fold'", some) == [((validation[some] + 1) % 5,)], "and the review is in FSRS's new part, the old row pruned")
    cache.forget_epoch(state_dir)
    check(not cache.available(col, store, state_dir, "sm113", precision) and cache.ensure(col, store, state_dir, "sm113", precision, folder), "without the record of the last replay: replayed again")
    check(not cache.epoch_current(state_dir, "sm130io", precision, synthetic.DAY0), "another model: not current")

    # --- (A1, A2) the fork's Collection methods ----------------------------------------------
    fsrs_api.install(lambda c: store)
    reviewed = col.db.list("select id from cards where type = 2 and queue = 2 order by id limit 40")
    for cid in reviewed:
        computed = col._backend.compute_memory_state(cid)
        card = col.get_card(cid)
        card.memory_state = FsrsMemoryState(stability=computed.state.stability, difficulty=computed.state.difficulty)
        card.decay = computed.decay
        col.update_card(card)
    for cid in reviewed:
        col._backend.card_stats(cid)  # (which writes the time of the last review into the card, where it has none)
    stock = {cid: col._backend.card_stats(cid).fsrs_retrievability for cid in reviewed}
    entries = col.card_memory_metrics([reviewed[0], 999, reviewed[1], reviewed[0]], include_retrievability=True)
    check([e.card_id for e in entries] == [reviewed[0], reviewed[1], reviewed[0]] and all(e.HasField("memory_state") and e.HasField("fsrs_retrievability") for e in entries), "(A1) card_memory_metrics: the fork's message, order and repeats kept, a missing card left out")
    metrics_now = col.card_memory_metrics(reviewed)
    asked_at = time.time()
    worst = max(abs(e.fsrs_retrievability - stock[e.card_id]) for e in metrics_now)
    gap = 0.0
    for e in metrics_now:
        stored = col._backend.get_card(e.card_id)
        w = cache.preset_parameters(col.decks.config_dict_for_deck_id(stored.original_deck_id or stored.deck_id))
        gap = max(gap, abs(e.fsrs_retrievability - fsrs.recall_after(w, stored.memory_state.stability, (asked_at - stored.last_review_time_secs) / 86_400)))
    check(gap < 2e-5, f"FSRS's recall now: the preset's forgetting curve, seconds since the last review, as the fork's backend has it (largest gap {gap:.1e})")
    check(worst < 1e-3, f"close to Anki's own Card Info, which takes the decay kept in the card (largest gap {worst:.1e})")
    bare = col.card_memory_metrics([reviewed[0]], include_retrievability=False)[0]
    new_card = col.db.scalar("select id from cards where type = 0 limit 1")
    check(not bare.HasField("fsrs_retrievability") and not col.card_memory_metrics([new_card])[0].HasField("memory_state"), "without retrievability when not asked for; no state where the card has none")
    details = col.card_details([reviewed[2], reviewed[2]], include_retrievability=True, note_fields=["Back", "Front", "Nope"])
    note = col.get_card(reviewed[2]).note()
    check(len(details) == 2 and details[0].ctype == 2 and details[0].queue == 2 and [(f.name, f.value, f.order) for f in details[0].note_fields.fields] == [("Front", note["Front"], 0), ("Back", note["Back"], 1)] and details[0].metrics.HasField("fsrs_retrievability"), "card_details: scheduling fields, the chosen fields in the note type's order, raw, and the metrics")
    check(not col.card_details([reviewed[2]])[0].HasField("note_fields") and not col.card_details([reviewed[2]])[0].HasField("metrics"), "nothing of the note or metrics unless asked for")
    s = col.get_card(reviewed[3]).memory_state.stability
    w = cache.preset_parameters(col.decks.config_dict_for_deck_id(col.get_card(reviewed[3]).did))
    check(abs(col.fsrs_current_retrievability(reviewed[3], s, 12.5) - fsrs.recall_after(w, s, 12.5)) < 1e-6, "(A2) fsrs_current_retrievability: the card's preset's forgetting curve")
    check(abs(col.fsrs_interval_at_retrievability(reviewed[3], s, 0.9) - s) < 1e-3 * s and abs(col.fsrs_next_interval(reviewed[3], s, 0.9) - s) < 1e-3 * s, "at 90% the interval is the stability (S90)")
    for target in (0.8, 0.95):
        days = col.fsrs_interval_at_retrievability(reviewed[3], s, target)
        check(abs(col.fsrs_current_retrievability(reviewed[3], s, days) - target) < 1e-4 and abs(col.fsrs_next_interval(reviewed[3], s, target) - days) < 1e-3 * days, f"at {target:.0%}: the day the curve reaches it")
    batch = col.fsrs_interval_at_retrievability_batch([(reviewed[3], s), (reviewed[4], 2 * s)], 0.85)
    check(batch == {reviewed[3]: col.fsrs_interval_at_retrievability(reviewed[3], s, 0.85), reviewed[4]: col.fsrs_interval_at_retrievability(reviewed[4], 2 * s, 0.85)}, "the batch forms are the single ones")
    check(col.fsrs_interval_at_retrievability_variable_batch([(reviewed[3], s, 0.85), (reviewed[3], s, 0.7)]) == [col.fsrs_interval_at_retrievability(reviewed[3], s, 0.85), col.fsrs_interval_at_retrievability(reviewed[3], s, 0.7)], "also with a target each")
    conf_id = int(col.decks.config_dict_for_deck_id(col.get_card(reviewed[3]).did)["id"])
    check(col.fsrs_interval_at_retrievability_by_config_batch([(conf_id, s)], 0.85) == [col.fsrs_interval_at_retrievability(reviewed[3], s, 0.85)], "and by preset")
    targets = col.fsrs_desired_retention_for_intervals_batch([(reviewed[3], 0.9), (reviewed[4], 0.8)])
    check([round(t.interval_target_desired_retention, 4) for t in targets] == [0.9, 0.8] and not any(t.dynamic_desired_retention_enabled for t in targets), "desired retention for intervals: the one given (no Dynamic DR)")
    preset = col.fsrs_preset_for_card(reviewed[3])
    conf = col.decks.get_config(conf_id)
    check(preset.id == str(conf_id) and preset.name == conf["name"] and preset.fsrs_version == "six" and len(preset.params) == 21 and abs(preset.desired_retention - conf["desiredRetention"]) < 1e-6, f"fsrs_preset_for_card: the home deck's preset, FSRS-6 ({preset.name}, {preset.desired_retention:.2f})")
    data = sse.fsrs_preset_data(col, reviewed[:5])
    check(len(data["retrievability"]) == 5 and all(entry["fsrsVersion"] == "six" for entry in data["presets"].values()), "Search Stats Extended's fsrsPresetData works with them")

    # Search Stats Extended's FSRS calibration through the fork's backend call
    fsrs_api.install_backend(col)
    preset_ids = col._backend.get_fsrs_preset_ids_for_cards(reviewed[:5])
    check([(item.card_id, item.preset_id) for item in preset_ids] == [(cid, col.fsrs_preset_for_card(cid).id) for cid in reviewed[:5]], "get_fsrs_preset_ids_for_cards routes each card to its home deck's preset id")
    request = sse.calibration_request(col, reviewed[0])
    stored = col._backend.compute_fsrs_review_retrievability_calibration(request).val
    group = set(col.find_cards(request.search))
    of_group = [card for card in cards if card.card in group]
    expected = fsrs.predictions(of_group, lambda _preset: fsrs.filled(list(request.params)))
    check(stored > len(expected) > 1000, f"compute_fsrs_review_retrievability_calibration stores FSRS's rows for the group's reviews ({stored})")
    got = dict(store.all(f"select revlog_id, prediction from {sse.FSRS_TABLE} where source = ? and sample_role = 'final_fit' and revlog_id in ({','.join(str(r) for r in expected)})", cache.FSRS_RECOMPUTE))
    check(max(abs(got[rid] - p) for rid, p in expected.items()) < 1e-6, "with the parameters asked for")

    # --- (A5) aqt.rwkv_scheduler --------------------------------------------------------------
    module = scheduler_api.register()
    import aqt

    check(module is not None and aqt.rwkv_scheduler is module and sse.memorised_scheduler() is module and all(callable(getattr(module, name)) for name in sse.CALIBRATION_NAMES + ("project_rwkv_recall", "rwkv_recall_projection_available")), "(A5) aqt.rwkv_scheduler, with the fork's names Search Stats Extended looks for")
    stub = type("MainWindow", (), {"col": col})()
    scheduler_api.configure(get_session=lambda: session, get_pending=lambda: None, get_col=lambda mw: mw.col, get_store=lambda c: store if c is col else None, get_model=lambda c: ("sm113", precision), get_state_dir=lambda: state_dir)
    check(not module.rwkv_calibration_data_available(stub), "rwkv_calibration_data_available: no longer, the group's FSRS calibration having made other folds")
    started = time.time()
    check(module.ensure_rwkv_calibration_data(stub) and module.rwkv_calibration_data_available(stub), f"ensure_rwkv_calibration_data aligns RWKV's rows with them, as Search Stats Extended calls it ({time.time() - started:.2f} s)")
    fsrs_read = sse.read_fsrs(col, cids)
    check(not sse.missing_validation(fsrs_read, sse.read_rwkv(col, cids, fsrs_read)) - {rid for rid in sse.missing_validation(fsrs_read, sse.read_rwkv(col, cids, fsrs_read)) if col.db.scalar("select cid from revlog where id = ?", rid) == new_again}, "and every FSRS validation review it reads has RWKV's beside it")

    # --- (I13) the recall projection ----------------------------------------------------------
    try:
        module.project_rwkv_recall(stub)
        raised = False
    except RuntimeError:
        raised = True
    check(raised, "(I13) project_rwkv_recall refuses the main thread, as the fork's does")
    for wrong in ((), (-1,), (1.5,), tuple(range(17))):
        try:
            scheduler_api._offsets(wrong)
            bad = False
        except ValueError:
            bad = True
        check(bad, f"offsets {wrong[:3]}…: refused")
    out = {}
    suspended_card = col.db.scalar("select id from cards where did = ? and type = 2 and queue = 2 limit 1", alpha)
    col.sched.suspend_cards([suspended_card])
    thread = threading.Thread(target=lambda: out.update(module.project_rwkv_recall(stub, search=f"deck:Alpha", offsets_seconds=(0, 86_400 * 30, None))))
    thread.start()
    thread.join(120)
    check(out.get("status") == "ready" and len(out["offsets_seconds"]) == 3 and out["offsets_seconds"][2] == max(1, math.ceil(col.sched.day_cutoff - out["taken"])), f"ready, the next rollover resolved to seconds ({out.get('status')}, {out.get('offsets_seconds')})")
    projected = {card["card_id"]: card for card in out["cards"]}
    alpha_ids = set(col.decks.deck_and_child_ids(alpha))
    expected_cards = set(col.db.list(f"select id from cards where type = 2 and queue = 2 and did in ({','.join(map(str, alpha_ids))})"))
    check(set(projected) <= expected_cards | set(col.db.list(f"select id from cards where type in (1, 3) and queue in (1, 3)")) and suspended_card not in projected and len(projected) > 100, f"the search's cards, not suspended, of presets with RWKV ({len(projected)})")
    now_scores = session.engine.query(sorted(projected), int(out["taken"] * 1000))
    check(max(abs(card["recall"][0] - now_scores[cid]) for cid, card in projected.items()) < 1e-6, "offset 0: the recall now")
    later = session.engine.query(sorted(projected), int((out["taken"] + 86_400 * 30) * 1000))
    check(max(abs(card["recall"][1] - later[cid]) for cid, card in projected.items()) < 1e-6 and sum(card["recall"][1] < card["recall"][0] for card in projected.values()) > 0.9 * len(projected), "in 30 days: what the model says then, lower for nearly all")
    check(all(abs(card["target_retention"] - session.decks()[card["deck_id"]].target) < 1e-9 for card in projected.values()), "with each card's home deck and target")
    col.sched.unsuspend_cards([suspended_card])
    stop = threading.Event()
    stop.set()
    out.clear()
    thread = threading.Thread(target=lambda: out.update(module.project_rwkv_recall(stub, offsets_seconds=(0,), cancel_event=stop)))
    thread.start()
    thread.join(60)
    check(out["status"] == "cancelled", "cancelled when asked")
    scheduler_api.configure(get_session=lambda: None)
    out.clear()
    thread = threading.Thread(target=lambda: out.update(module.project_rwkv_recall(stub)))
    thread.start()
    thread.join(60)
    check(out == {"status": "unavailable", "reason": "backend_unavailable"} and not module.rwkv_recall_projection_available(), "without the model: unavailable")
    scheduler_api.configure(get_session=lambda: session)

    # --- (I6) the fork's series of the Card Retrievability graph -------------------------------------
    check([stats_graph.percent_to_bin(x) for x in (0.0, 4.99, 5.0, 99.99, 100.0)] == [0, 4, 5, 99, 99], "percent_to_bin as the fork's backend bins (100% in the last bin)")
    example = stats_graph.series({1: 0.905, 2: 0.5, 3: None, 4: 1.0}, {1: 10, 2: 10, 3: 11, 4: 12})
    check(example["retrievability"] == {"50": 1, "90": 1, "99": 1} and abs(example["average"] - (0.905 + 0.5 + 1.0) / 3 * 100) < 1e-4 and abs(example["sumByCard"] - 2.405) < 1e-6 and abs(example["sumByNote"] - (1.405 / 2 + 0 + 1.0)) < 1e-6, "RetrievabilitySeries: a note's cards counted together, a card without a value in its note's count")
    check(stats_graph.series({1: None}, {1: 1}) is None, "no value for any card: no RWKV series (Anki's own graph stays)")
    found = stats_graph.rwkv_recall(col, session, "deck:Alpha")
    recall, notes = found
    scored = {cid: p for cid, p in recall.items() if p is not None}
    asked_now = session.engine.query(sorted(scored), int(time.time() * 1000))
    check(len(scored) > 100 and max(abs(p - asked_now[cid]) for cid, p in scored.items()) < 1e-3 and set(recall) == set(col.find_cards("deck:Alpha")), f"RWKV's series: the model's recall now for the search's cards ({len(scored)} of {len(recall)})")
    reply = col._backend.graphs_raw(__import__("anki.stats_pb2", fromlist=["x"]).GraphsRequest(search="deck:Alpha", days=30).SerializeToString())
    anki_side = stats_graph.anki_series(reply)
    theirs = __import__("anki.stats_pb2", fromlist=["x"]).GraphsResponse.FromString(reply).retrievability
    check(anki_side is not None and anki_side["average"] == theirs.average and sum(anki_side["retrievability"].values()) == sum(theirs.retrievability.values()) > 0, "FSRS's series is Anki's own reply")
    # standalone Search Stats Extended passes bytes (request.data) to col.find_cards()
    searches.install(lambda: session)
    try:
        check(list(col.find_cards(b"deck:Alpha prop:rwkv:r<1.0")) == list(col.find_cards("deck:Alpha prop:rwkv:r<1.0")), "find_cards accepts UTF-8 bytes queries with RWKV terms (Search Stats Extended cardSearch)")
    finally:
        searches.uninstall()
    # standalone Search Stats Extended streams application/x-ndjson through post_handlers
    import aqt.mediasrv as mediasrv
    import flask

    prev_mw = getattr(aqt, "mw", None)
    aqt.mw = stub
    try:
        stats_graph._preserve_ndjson_post_response(mediasrv)
        mediasrv.post_handlers["_testNdjson"] = lambda: flask.Response('{"format":"prediction-pages-v1"}\n{"done":true}\n', mimetype="application/x-ndjson")
        mediasrv.post_handlers["_testBinary"] = lambda: flask.Response(b'{"ok":true}')
        try:
            with mediasrv.app.test_request_context():
                ndjson_resp = mediasrv._extract_collection_post_request("_testNdjson")()
                bin_resp = mediasrv._extract_collection_post_request("_testBinary")()
            check(ndjson_resp.headers["Content-Type"].startswith("application/x-ndjson") and bin_resp.headers["Content-Type"] == "application/binary", f"post_handlers preserves application/x-ndjson for standalone Search Stats Extended while keeping default replies application/binary ({ndjson_resp.headers['Content-Type']}, {bin_resp.headers['Content-Type']})")
        finally:
            mediasrv.post_handlers.pop("_testNdjson", None)
            mediasrv.post_handlers.pop("_testBinary", None)
    finally:
        aqt.mw = prev_mw
    session.close()

    # --- (I12) the Memorised history ------------------------------------------------------------
    # on a smaller copy: the run asks about every card on every day
    small_path = os.path.join(folder, "small.anki2")
    col.close()
    shutil.copy(col_path, small_path)
    small = Collection(small_path)
    keep = set(small.db.list("select id from cards where did in (select id from decks where name like 'Beta%') order by id limit 150"))
    small.remove_cards_and_orphaned_notes([cid for cid in small.db.list("select id from cards") if cid not in keep])
    # Use the collection's real day0 here: answer() below writes a revlog row at
    # wall-clock time while memorised.compute() asks up to small.sched.today.
    # Between 20:00 and 04:00 UTC synthetic.DAY0 is a day ahead of sched.today.
    saved_day0 = history.day0
    history.day0 = REAL_DAY0
    try:
        small_day0 = history.day0(small)
        context = memorised.Context(small, "sm113", precision, folder)
        scheduler_api.configure(get_col=lambda mw: small, get_model=lambda c: ("sm113", precision), get_state_dir=lambda: folder)
        small_stub = type("MainWindow", (), {"col": small})()
        ident = module.rwkv_memorised_history_identity(small_stub)
        check(json.loads(ident)["reviewCount"] == len(history.reviews(small)) and module.rwkv_memorised_history_identity(small_stub) == ident, "(I12) the identity of the history, the same while nothing changes")
        shown = sorted(keep)[:60]
        started = time.time()
        module.start_rwkv_memorised_history(small_stub, shown)
        check(scheduler_api.jobs.wait(600), "a run in the background")
        full_seconds = time.time() - started
        progress = module.rwkv_memorised_history_progress()
        result = module.rwkv_memorised_history_result()
        small_reviews = history.reviews(small)
        first = {}
        for r in small_reviews:
            first.setdefault(r.card, (r.id // 1000 - small_day0) // 86_400)
        today = small.sched.today
        check(progress["phase"] == "complete" and progress["done"] and result.complete and result.identity == ident and result.last_day == today and result.first_day == min(first.values()), f"complete, from the first review's day to today ({progress['phase']}, {result.first_day}–{result.last_day})")
        check(sorted(c.card_id for c in result.cards) == sorted(first) and all(c.start_day == first[c.card_id] and len(c.values) == 2 * (today - c.start_day + 1) for c in result.cards) and result.total == sum(today - d + 1 for d in first.values()) == progress["total"] == progress["current"], "a value for every card on every day from its first review")
        direct = engine.memorised_history(small_reviews, history.deck_presets(small), "sm113", precision, small_day0, folder, today)
        check(all(c.values == direct.cards[c.card_id][2].tobytes() for c in result.cards), "the engine's day-by-day replay, as it is checked against the fork's inputs")
        sums, by_note, counts = memorised.aggregate(result, frozenset(shown))
        check(progress["retrievabilityByDay"] == sums and progress["cardCountByDay"] == counts and len(sums) == today - result.first_day + 1 and counts[-1] == len([c for c in shown if c in first]), "the shown cards' sums by day, as the fork's progress has them")
        check(sse.keep_and_load(module, result) == result, "a result kept as Search Stats Extended keeps it reads back the same")
        # stopped and continued
        module.start_rwkv_memorised_history(small_stub, shown[:30])
        waited = time.time()
        while module.rwkv_memorised_history_progress().get("completedThroughDay") is None and time.time() - waited < 60:
            time.sleep(0.005)
        module.cancel_rwkv_memorised_history()
        check(scheduler_api.jobs.wait(120), "a run stops when cancelled")
        stopped = module.rwkv_memorised_history_result()
        progress = module.rwkv_memorised_history_progress()
        check(progress["phase"] == "cancelled" and stopped is not None and not stopped.complete and stopped.completed_through_day is not None and stopped.completed_through_day < today and module.rwkv_memorised_history_checkpoint() == stopped, f"cancelled: what is done is a checkpoint ({stopped.completed_through_day if stopped else None})")
        module.start_rwkv_memorised_history(small_stub, shown[:30], sse.keep_and_load(module, stopped))
        check(scheduler_api.jobs.wait(600), "continued from the checkpoint")
        resumed = module.rwkv_memorised_history_result()
        check(scheduler_api.jobs.timings.get("continued_after") == stopped.completed_through_day, "the days done are not asked about again")
        check(resumed.complete and resumed.cards == result.cards, "and the values are those of a run without a stop")
        # a new answer: the complete result is gone on from the day before
        small.decks.select(info["decks"]["Beta"])
        top = small.sched.get_queued_cards().cards[0]
        answer(small, top, CardAnswer.GOOD)
        new_ident = module.rwkv_memorised_history_identity(small_stub)
        check(new_ident != ident, "an answer changes the identity: the kept result is not current")
        module.start_rwkv_memorised_history(small_stub, shown, result)
        check(scheduler_api.jobs.wait(600), "a run that goes on from the kept result")
        grown = module.rwkv_memorised_history_result()
        fresh = engine.memorised_history(history.reviews(small), history.deck_presets(small), "sm113", precision, small_day0, folder, today)
        check(scheduler_api.jobs.timings.get("continued_after") == today - 1, f"the days before today's answer are kept, not asked about again ({scheduler_api.jobs.timings.get('continued_after')}, today {today})")
        check(grown.complete and all(c.values == fresh.cards[c.card_id][2].tobytes() for c in grown.cards) and len(grown.cards) == len(fresh.cards), "and gives the values of a full run")
    finally:
        history.day0 = saved_day0
        small.close()
        store.close()
    print(f"memorised history: {len(first)} cards, {result.total} values in {full_seconds:.1f} s; stored predictions checked")


def tests_clean_up() -> None:
    """The tests' folders in the temporary directory: whatever way a test ends
    (a failed check, an error, stopped), what is large goes (collections, media,
    model states, Anki's backups, the add-on with its engines) and the logs and
    the driver's report stay, their folder named in the output."""
    import signal
    import subprocess

    body = (
        "import os, sys, time\n"
        f"sys.path.insert(0, {HERE!r})\n"
        "import common\n"
        "folder = sys.argv[1]\n"
        "common.keep_logs_on_exit(folder, keep=('driver.json',))\n"
        "for name in ('collection.anki2', 'collection.media/a.jpg', 'profile/rwkv_review/model.state', 'profile/backups/backup-1.colpkg', 'addons21/rwkv_review/bin/rwkv-sim'):\n"
        "    os.makedirs(os.path.dirname(os.path.join(folder, name)), exist_ok=True)\n"
        "    open(os.path.join(folder, name), 'wb').write(b'x' * 1000)\n"
        "for name in ('anki.log', 'driver.json', 'profile/rwkv_review/engine.log'):\n"
        "    open(os.path.join(folder, name), 'w').write('kept')\n"
        "print('ready', flush=True)\n"
        "how = sys.argv[2]\n"
        "if how == 'failed': print('FAILED: something'); sys.exit(1)\n"
        "if how == 'error': raise RuntimeError('an error')\n"
        "if how == 'stopped': time.sleep(60)\n"
    )
    ways = ["failed", "error", "ok"] + ([] if os.name == "nt" else ["stopped"])
    for how in ways:
        folder = os.path.join(WORK, f"ending-{how}")
        os.makedirs(folder)
        child = subprocess.Popen([sys.executable, "-c", body, folder, how], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if how == "stopped":
            child.stdout.readline()
            child.send_signal(signal.SIGTERM)
        said = child.communicate(timeout=60)[0]
        left = sorted(os.path.relpath(os.path.join(root, name), folder).replace(os.sep, "/") for root, _dirs, names in os.walk(folder) for name in names)
        check(left == ["anki.log", "driver.json", "profile/rwkv_review/engine.log"], f"a test that ends {how}: only its logs and report are left ({left})")
        check(folder in said, f"and it names their folder ({said[-200:]!r})")
        shutil.rmtree(folder)


def package() -> None:
    """package.sh: what goes into the file Anki installs, and that it leaves
    nothing behind. Where there is a shell and zip (not on Windows)."""
    import subprocess
    import zipfile

    if os.name == "nt" or not shutil.which("bash") or not shutil.which("zip"):
        return
    temporary = os.path.join(WORK, "package-tmp")
    os.makedirs(temporary)
    out = os.path.join(WORK, "packed.ankiaddon")
    script = os.path.join(os.path.dirname(HERE), "package.sh")
    done = subprocess.run(["bash", script, common.engines_dir(), out], env={**os.environ, "TMPDIR": temporary}, capture_output=True, text=True)
    check(done.returncode == 0 and os.path.exists(out), f"package.sh writes the package ({done.stderr[-300:]})")
    with zipfile.ZipFile(out) as packed:
        names = {name for name in packed.namelist() if not name.endswith("/")}
        manifest = json.loads(packed.read("manifest.json"))
    source = {"LICENSE", "WEIGHTS-NOTICE.md"} | {name for name in os.listdir(common.SOURCE) if name.endswith((".py", ".js")) or name in ("config.json", "config.md", "manifest.json")}
    engines = {f"bin/{name}" for name in os.listdir(common.engines_dir()) if name.startswith("rwkv-sim-")}
    packed_models = {f"models/{name}" for name in os.listdir(common.engines_dir()) if name.endswith(".bin")}
    check(names == source | engines | packed_models, f"with the add-on's files, the engines and the weights, and nothing else ({sorted(names ^ (source | engines | packed_models))})")
    check(not any(name.startswith("sse/") for name in names), "embedded Search Stats Extended is not packaged")
    seven = {f"models/{kind}.bin" for kind in models.ENGINE_KINDS}
    check(len(engines) >= 1 and packed_models - {f"models/{name}" for name in models.TIME_HEADS.values()} == seven and manifest.get("package") and manifest.get("name"), f"the seven models, their answer-time heads where the engines have them, and a manifest Anki can install from ({sorted(packed_models)})")
    check(os.listdir(temporary) == [], f"and leaves no working folder behind ({os.listdir(temporary)})")


def fsrs_beside_the_model(path: str, info: dict) -> None:
    """What fsrs.py says FSRS predicted, against what stock Anki itself
    reports: the reviews Anki's FSRS counts, the memory state after each
    answer, Anki's log loss, the retrievability it shows now. And that the
    held-out predictions come from parameters fitted on earlier reviews only."""
    import math

    from anki import scheduler_pb2
    from anki.cards_pb2 import FsrsMemoryState

    col = Collection(path)
    col._backend.sched_timing_today()  # as when a profile opens: Anki notes the day it last unburied cards
    special, expected = info["special"], info["expected"]
    content = lambda: [col.db.all(f"select * from {table}") for table in ("cards", "notes", "revlog", "deck_config", "decks", "config", "col")]  # noqa: E731
    before = content()
    known = fsrs.presets(col)
    cards = fsrs.histories(col, history.deck_presets(col), known)
    current = fsrs.predictions(cards, lambda preset: known[preset].parameters)
    held = fsrs.held_out(col, cards)
    check(content() == before, "FSRS's predictions are worked out without writing anything")
    names = {preset.name: preset.id for preset in known.values()}
    plain = names["no steps"]

    # which reviews FSRS predicts: Anki's rules
    by_card = {card.card: card for card in cards}
    for name in ("forgotten", "cram", "relearned", "steps", "suspended"):
        check(by_card[special[name]].ids == [rid for rid, _kind in expected[name]], f"FSRS's history of the '{name}' card is the model's")
    check(special["imported"] not in by_card, "a card whose log starts with a review has no FSRS history, as in Anki's own evaluation")
    steps = by_card[special["steps"]]
    check(steps.days == [0, 0, 0, 2, 0] and [rid in current for rid in steps.ids] == [False, False, False, True, False], "only a card's first answer of a day is predicted, and not its first answer ever")
    targets = sorted((card.ids[k], index, k) for index, card in enumerate(cards) for k in range(1, len(card.ids)) if card.days[k] > 0)
    check([rid for rid, _i, _k in targets] == sorted(current), "one prediction for each such review")
    optimiser = lambda search, before_ms=0: col._backend.compute_fsrs_params(search=search, current_params=[], ignore_revlogs_before_ms=before_ms, num_of_relearning_steps=0, health_check=False)  # noqa: E731
    counted = optimiser("").fsrs_items
    check(len(current) == counted > 30_000, f"they are the reviews Anki's optimiser counts ({len(current)}, Anki {counted})")

    hit = {rid: rating > 1 for card in cards for rid, rating in zip(card.ids, card.ratings)}

    def anki_log_loss(recall: dict[int, float]) -> float:
        """Log loss as Anki's evaluation weights it: later reviews count more."""
        ids = sorted(recall)
        weights = [0.25 + 0.75 * (index / (len(ids) - 1)) ** 3 for index in range(len(ids))]
        return -sum(weight * math.log(recall[rid] if hit[rid] else 1 - recall[rid]) for weight, rid in zip(weights, ids)) / sum(weights)

    def log_loss(recall: dict[int, float]) -> float:
        return -sum(math.log(p if hit[rid] else 1 - p) for rid, p in recall.items()) / len(recall)

    def state_gap(some: list) -> tuple[int, float]:
        """The largest relative gap between the memory states here and those
        Anki's card info gives after each answer."""
        presets_now = fsrs.presets(col)
        compared, worst = 0, 0.0
        for card in some:
            rows = [e for e in reversed(col._backend.card_stats(card.card).revlog) if e.button_chosen > 0 and not (e.review_kind == 3 and e.ease == 0)]
            rows = rows[len(rows) - len(card.ids) :]
            for (s, d), row in zip(fsrs.states(presets_now[card.preset].parameters, card.ratings, card.days), rows, strict=True):
                theirs = row.memory_state
                worst = max(worst, abs(s - theirs.stability) / theirs.stability, abs(d - theirs.difficulty) / theirs.difficulty)
                compared += 1
        return compared, worst

    # Anki's default parameters (no preset has its own yet)
    compared, worst = state_gap(cards)
    check(compared == sum(len(card.ids) for card in cards) > 35_000 and worst < 1e-4, f"stability and difficulty after every answer are Anki's ({compared} states, largest gap {worst:.1e})")
    theirs = col._backend.evaluate_params_legacy(params=[], search="", ignore_revlogs_before_ms=0).log_loss
    mine = anki_log_loss(current)
    check(abs(mine - theirs) < 2e-5, f"and so is the log loss over all of them, weighted as Anki weights it ({mine:.6f}, Anki {theirs:.6f})")
    print(f"FSRS, Anki's default parameters: log loss {log_loss(current):.4f}; weighted as Anki does {mine:.6f}, Anki's own {theirs:.6f}; {compared} memory states, largest gap {worst:.1e}")

    # a preset with parameters of its own, as the Optimize button leaves them
    fitted = list(optimiser('preset:"no steps"').params)
    conf = col.decks.get_config(plain)
    conf["fsrsParams6"] = fitted
    col.decks.update_config(conf)
    known = fsrs.presets(col)
    check(known[plain].optimised and max(abs(a - b) for a, b in zip(known[plain].parameters, fitted, strict=True)) < 1e-3 and not known[names["with steps"]].optimised, "a preset's own parameters are used, Anki's defaults for the others")
    fitted = known[plain].parameters  # as the deck options hold them
    of_plain = [card for card in cards if card.preset == plain]
    compared, worst = state_gap(of_plain[:400])
    check(compared > 4_000 and worst < 1e-4, f"memory states with optimised parameters are Anki's ({compared} states, largest gap {worst:.1e})")
    recall = fsrs.predictions(of_plain, lambda preset: known[preset].parameters)
    theirs = col._backend.evaluate_params_legacy(params=fitted, search='preset:"no steps"', ignore_revlogs_before_ms=0).log_loss
    check(abs(anki_log_loss(recall) - theirs) < 2e-5, f"and the log loss too ({anki_log_loss(recall):.6f}, Anki {theirs:.6f})")
    check(log_loss(recall) < log_loss({rid: current[rid] for rid in recall}), "parameters fitted on these reviews score better on them than the defaults")
    # the state and the retrievability Anki shows now
    card = of_plain[10]
    now_state = col._backend.compute_memory_state(card.card)
    s, d = fsrs.states(fitted, card.ratings, card.days)[-1]
    check(abs(s - now_state.state.stability) / s < 1e-4 and abs(d - now_state.state.difficulty) / d < 1e-4, "the memory state Anki computes for a card now is the one after its last answer here")
    stored = col.get_card(card.card)
    stored.memory_state = FsrsMemoryState(stability=now_state.state.stability, difficulty=now_state.state.difficulty)
    stored.decay = now_state.decay
    col.update_card(stored)
    shown = col._backend.card_stats(card.card).fsrs_retrievability
    mine = fsrs.recall_after(fitted, s, (time.time() - card.ids[-1] // 1000) / 86_400)
    check(0.05 < shown < 0.999 and abs(mine - shown) < 1e-4, f"the retrievability Anki shows for it now is the forgetting curve's ({mine:.5f}, Anki {shown:.5f})")
    # parameters of FSRS 5 and 4.5, which Anki still reads
    for key, count in (("fsrsParams5", 19), ("fsrsWeights", 17)):
        conf = col.decks.get_config(plain)
        conf["fsrsParams6"], conf["fsrsParams5"], conf["fsrsWeights"] = [], [], []
        conf[key] = fitted[:count]
        col.decks.update_config(conf)
        check(len(col._backend.card_stats(of_plain[0].card).fsrs_params) == count, f"a preset with {count} parameters")
        compared, worst = state_gap(of_plain[:60])
        check(compared > 500 and worst < 1e-4, f"is read as Anki reads it (largest gap {worst:.1e})")
    # the preset's date before which cards are ignored
    conf = col.decks.get_config(plain)
    conf["fsrsParams6"], conf["fsrsParams5"], conf["fsrsWeights"] = fitted, [], []
    conf["ignoreRevlogsBeforeDate"] = time.strftime("%Y-%m-%d", time.gmtime(synthetic.CREATED + 90 * synthetic.DAY))
    col.decks.update_config(conf)
    known = fsrs.presets(col)
    later = fsrs.predictions([card for card in fsrs.histories(col, history.deck_presets(col), known) if card.preset == plain], lambda preset: fitted)
    counted = optimiser('preset:"no steps"', known[plain].ignore_before_ms).fsrs_items
    check(0 < len(later) == counted < 100, f"cards that start before the preset's date are left out, as Anki leaves them out ({len(later)})")
    conf = col.decks.get_config(plain)
    conf["ignoreRevlogsBeforeDate"] = ""
    col.decks.update_config(conf)

    # held out: parameters fitted on the reviews before, by Anki's optimiser
    check(fsrs.fold_ranges(32) == [(5, 10), (10, 15), (15, 20), (20, 25), (25, 32)] and fsrs.fold_ranges(5) == [], "the history is cut into six parts; each but the first is predicted")
    of_preset = [target for target in targets if cards[target[1]].preset == plain]
    request = fsrs.training_request(cards, of_preset[:700])
    items = scheduler_pb2.ComputeFsrsParamsFromItemsRequest.FromString(request).items
    check(
        len(items) == 700 and all([(r.rating, r.delta_t) for r in item.reviews] == list(zip(cards[i].ratings[: k + 1], cards[i].days[: k + 1])) for item, (_rid, i, k) in zip(items, of_preset)),
        "the optimiser is given each review with the card's answers up to it",
    )
    ranges = fsrs.fold_ranges(len(of_preset))
    predicted = sorted(rid for rid in held.recall if rid in {t[0] for t in of_preset})
    check(predicted == [rid for rid, _i, _k in of_preset[ranges[0][0] :]], "every review after the first part has a held-out prediction, the first part none")
    for part in (0, 4):
        start, end = ranges[part]
        earlier = [scheduler_pb2.FsrsItem(reviews=[scheduler_pb2.FsrsReview(rating=r, delta_t=t) for r, t in zip(cards[i].ratings[: k + 1], cards[i].days[: k + 1])]) for _rid, i, k in of_preset[:start]]
        check(max(rid for rid, _i, _k in of_preset[:start]) < of_preset[start][0], "the reviews a part's parameters are fitted on are all older than the part")
        w = list(col._backend.compute_fsrs_params_from_items(earlier).params)
        again = fsrs.predictions([cards[i] for i in {i for _rid, i, _k in of_preset[start:end]}], lambda preset: w)
        gap = max(abs(again[rid] - held.recall[rid]) for rid, _i, _k in of_preset[start:end])
        check(gap < 1e-9, f"part {part + 1} is predicted with what Anki's optimiser makes of the parts before it (gap {gap:.1e})")
    check(max(abs(held.recall[rid] - current[rid]) for rid, _i, _k in of_preset[ranges[0][0] :]) > 0.01, "which is not what the parameters in the deck options predict")
    of_held = {rid: held.recall[rid] for rid in predicted}
    theirs = col._backend.evaluate_params(search='preset:"no steps"', ignore_revlogs_before_ms=0, num_of_relearning_steps=0).log_loss
    check(abs(log_loss(of_held) - theirs) < 0.005, f"Anki's own held-out log loss for the preset is close ({log_loss(of_held):.4f}, Anki {theirs:.4f}: it trains longer)")
    print(f"FSRS held out, preset 'no steps': log loss {log_loss(of_held):.4f}, Anki's evaluation {theirs:.4f}; in sample with optimised parameters {log_loss(recall):.4f}")

    # the comparison says what was fitted on the reviews it scores
    reviews = history.reviews(col)
    stand_in = {r.id: 0.85 for r in reviews}  # any prediction will do for the model's side here
    beside = calibration.fsrs_comparison(col, reviews, stand_in)
    row = {preset["name"]: preset for preset in beside["presets"]}
    check(row["no steps"]["optimised"] and beside["fitted_on_these"] == row["no steps"]["reviews"] > 20_000, "reviews scored with parameters that were fitted on them are counted")
    page = calibration.fsrs_html(beside)
    check("Not like for like" in page and f"{beside['fitted_on_these']:,} of them" in page, "and the page says that this is not like for like")
    since = reviews[len(reviews) // 2].id
    recent = calibration.fsrs_comparison(col, reviews, stand_in, since_ms=since)
    check(0 < recent["current"]["reviews"] < beside["current"]["reviews"] and recent["model_reviews"] == sum(r.id >= since for r in reviews), "a start date holds for both")
    # an optimiser that fails: the comparison with the current parameters is still made
    real = col._backend.compute_fsrs_params_from_items_raw

    def failing(_request: bytes) -> bytes:
        raise RuntimeError("no optimiser")

    col._backend.compute_fsrs_params_from_items_raw = failing
    without = calibration.fsrs_comparison(col, reviews, stand_in)
    col._backend.compute_fsrs_params_from_items_raw = real
    check(without["held_out"] is None and without["current"]["reviews"] == beside["current"]["reviews"] and all(p["problem"] == "no optimiser" for p in without["presets"]), "without the optimiser there is no held-out comparison, and the page says so")
    check("too few reviews" in calibration.fsrs_html(without) or "no optimiser" in calibration.fsrs_html(without), "in words")
    col.close()

    # the scores themselves
    one = calibration.summary([0.9, 0.9, 0.6, 0.6], [True, True, True, False])
    check(abs(one["log_loss"] - (-2 * math.log(0.9) - math.log(0.6) - math.log(0.4)) / 4) < 1e-12 and abs(one["rmse_bins"] - 0.1) < 1e-9, "log loss and the gap over the steps of predicted recall")
    check(calibration.auc([0.1, 0.4, 0.35, 0.8], [False, False, True, True]) == 0.75 and calibration.auc([0.5, 0.5], [True, False]) == 0.5 and calibration.auc([0.5, 0.6], [True, True]) is None, "AUC, with ties, and none when all answers are alike")
    # UM+: the example the fork checks its own with (qt/tests/test_rwkv_um_plus.py)
    pair = calibration.um_plus([0.875, 0.5, 0.625, 0.375], [0.75, 0.5, 0.75, 0.5], [True, False, True, False])
    check([(row["index"], row["reviews"]) for row in pair["bins"]] == [(18, 2), (20, 1), (23, 1)], "UM+ groups the reviews by how far the predictions are apart")
    check(pair["first"] == math.sqrt((0.125**2 + 0.5**2) / 4) and pair["second"] == math.sqrt((0.25**2 + 0.5**2 + 2 * 0.125**2) / 4), "and scores each model's mean error in the groups")


if __name__ == "__main__":
    main()

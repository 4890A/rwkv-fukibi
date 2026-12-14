"""The add-on in the real Anki application, without a display, on a made-up collection.

    python test_app.py
    RWKV_USE_WASM=1 python test_app.py     the same on the WebAssembly engine

Needs `pip install aqt` and the engines folder (see common.py). Anki is
started on a profile of its own in a temporary folder, with the add-on and a
driver add-on (driver/) that goes through the deck list, the overview and the
reviewer, restarts the add-on as after a sync, undoes an answer, reloads the
collection, changes the fork's settings in Anki's deck options screen, and
opens the calibration window. Exits non-zero on the first failed check.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
# Without a display, whatever the shell says: a desktop session exports
# QT_QPA_PLATFORM (wayland, xcb), and Anki would open its windows on the
# screen and take the keyboard. RWKV_TEST_DISPLAY=1 leaves it, to watch a run.
if os.environ.get("RWKV_TEST_DISPLAY") != "1":
    os.environ["QT_QPA_PLATFORM"] = "offscreen"

import common  # noqa: E402
import synthetic  # noqa: E402

checks = 0


def check(condition: bool, what: str) -> None:
    global checks
    checks += 1
    if not condition:
        print(f"FAILED: {what}")
        sys.exit(1)


def titled(box: dict) -> bool:
    """The fork's window title on the question. Not on macOS: there Qt shows
    no title on a message box and keeps none (QMessageBox::setWindowTitle does
    nothing), the fork's question included."""
    if os.environ.get("RWKV_DRIVER_AS_ON_MACOS"):
        return box["title"] == ""  # (the driver makes it so: see driver/__init__.py)
    return box["title"] == "RWKV State Cache" or sys.platform == "darwin"


MOVED = ("RWKV computed R", "RWKV : Answer Button Probability", "RWKV Curve Next S90", "FSRS Next S90", "RWKV : R After Review", "RWKV : R After 10min", "Retrievability source")


def card_info_placed(table: dict, payload: dict, labels: dict) -> str:
    """Where the fork's page (ts/routes/card-info/lib.ts) puts the rows; what is wrong, or ""."""
    shown = [label for label, _ in table["rows"]]
    extra = [tuple(row) for row in payload["rows"]]
    if labels["retrievability"] in shown:
        return "Anki's \"Retrievability\" is still there"
    values = dict(tuple(row) for row in table["rows"])
    if any(values.get(label) != value for label, value in extra):
        return "a value is not the add-on's"
    rest = extra
    if "FSRS computed R" in shown and any(label == MOVED[0] for label, _ in extra):
        moved = [label for label in MOVED if label in dict(extra)]
        at = shown.index("FSRS computed R")
        if shown[at + 1 : at + 1 + len(moved)] != moved:
            return f"after \"FSRS computed R\": {shown[at + 1 : at + 1 + len(moved)]}, not {moved}"
        rest = [row for row in extra if row[0] not in MOVED]
    at = shown.index(labels["preset"])
    after = shown[at + 1 : at + 1 + len(rest)]
    if after != [label for label, _ in rest] or shown[at + 1 + len(rest)] != labels["card_id"]:
        return f"after \"Preset\": {shown[at + 1 : at + 2 + len(rest)]}"
    return ""


def card_info_checks(events: dict) -> None:
    """(WP5) The fork's rows in Card Info, as the pages show them."""
    seen = events["card_info"]
    labels = seen["labels"]
    for name, what in (("current", "the reviewer's card"), ("previous", "the card answered before")):
        shown = seen["cards"][name]
        table, kept = shown["table"], shown["kept"]
        check(kept is not None and table["shown"] and not table["stockShown"], f"(I1) Card Info of {what}: the page shows the fork's table, Anki's own is hidden")
        got = [label for label, _ in kept["rows"]]
        times = ["RWKV : Answer Time by Button", "RWKV : Expected Answer Time"] if "RWKV : Answer Time by Button" in got else []
        check(got == ["RWKV computed R", "RWKV : Answer Button Probability", "Retrievability source", *times, "RWKV : R After Review", "RWKV : R After 10min"] and dict(kept["rows"])["Retrievability source"] == "RWKV", f"with the fork's rows for RWKV-Instant and an Instant model ({kept['rows']})")
        problem = card_info_placed(table, kept, labels)
        check(not problem, f"in the fork's places ({problem}; {[label for label, _ in table['rows']]})")
        percent = int(dict(kept["rows"])["RWKV computed R"].rstrip("%"))
        check(abs(percent - shown["recall"] * 100) <= 1, f"the recall is the engine's ({percent}% against {shown['recall']:.4f})")
    previous = [label for label, _ in seen["cards"]["previous"]["table"]["rows"]]
    check("FSRS computed R" in previous and previous.index("RWKV computed R") == previous.index("FSRS computed R") + 1, f"a card with Anki's retrievability: \"FSRS computed R\", the RWKV rows right after it ({previous})")
    current = [label for label, _ in seen["cards"]["current"]["table"]["rows"]]
    if "FSRS computed R" not in current:
        check(current.index("RWKV computed R") == current.index(labels["preset"]) + 1, "a card without it: the RWKV rows after \"Preset\", as in the fork")
    check(seen["scheduling"], "Card Info writes nothing")
    late = [shown["table"]["rowsAt"] - shown["table"]["tableAt"] for shown in seen["cards"].values()]
    check(all(gap < 300 for gap in late), f"the rows come with the page's own table, or soon after ({late} ms)")
    slowest = max(shown["seconds"] for shown in seen["cards"].values())
    check(slowest < 5, f"the rows are there soon after the window opens ({slowest} s)")

    curve = events["card_info_curve"]
    head = curve["hello"]["answer_times"]
    check(curve["model"] == "sm118" and curve["hello"]["curve"], "(I4) with RWKV-Curve and one model for both, Small's two-head model runs")
    for name in ("answered", "earlier"):
        shown = curve["cards"][name]
        table, kept = shown["table"], shown["kept"]
        got = [label for label, _ in kept["rows"]]
        times = ["RWKV : Answer Time by Button", "RWKV : Expected Answer Time"] if head else []
        check(got == ["RWKV computed R", "RWKV : Answer Button Probability", "Retrievability source", *times, "RWKV Curve Next S90", "FSRS Next S90", "RWKV : R After Review", "RWKV : R After 10min"], f"(I4, I5) the Browser's Card Info, a card answered {'today' if name == 'answered' else 'on an earlier day'}: the fork's rows{', answer times among them' if times else ''} ({got})")
        problem = card_info_placed(table, kept, labels)
        check(not problem and table["shown"] and not table["stockShown"], f"in the fork's places ({problem}; {[label for label, _ in table['rows']]})")
        check(all(part.split(":")[1].endswith("d") for part in dict(kept["rows"])["RWKV Curve Next S90"].split()[1:]), f"S90 of the curve in days ({dict(kept['rows'])['RWKV Curve Next S90']})")
    if head:
        check(curve["times_complete_before"] is not None, "the engine has the answer times")
    other = curve["cards"]["other"]
    check(other["kept"]["rows"] == [] and not any(label in MOVED for label, _ in other["table"]["rows"]), "a card of a preset without RWKV: no RWKV rows")
    check(labels["retrievability"] not in [label for label, _ in other["table"]["rows"]], "and no \"Retrievability\" either: the fork's page names it \"FSRS computed R\"")
    check(curve["scheduling"], "Card Info writes nothing")
    print(f"Card Info: the page's table {[shown['table']['tableAt'] for shown in seen['cards'].values()]} ms after the page was opened, the fork's rows in it {[shown['table']['rowsAt'] for shown in seen['cards'].values()]} ms; in the Browser {[curve['cards'][n]['table']['rowsAt'] - curve['cards'][n]['table']['tableAt'] for n in ('answered', 'earlier')]} ms after the table")
    print(f"Card Info: rows shown {seen['cards']['current']['seconds']:.2f} and {seen['cards']['previous']['seconds']:.2f} s after the reviewer's windows opened, {curve['cards']['answered']['seconds']:.2f} s in the Browser; worked out in {sorted(seen['timings'])[len(seen['timings']) // 2]} ms (median of {len(seen['timings'])}){', with answer times' if head else ', no answer-time head'}")


def main() -> None:
    work = tempfile.mkdtemp(prefix="rwkv-addon-app-")
    # however the run ends: Anki's log, the engine's and the driver's report stay, the
    # profile (collection, media, model state, backups) and the add-on with its engines go
    tidy = common.keep_logs_on_exit(work, keep=("driver.json",))
    base = os.path.join(work, "base")
    os.makedirs(os.path.join(base, "addons21"))
    from aqt.profiles import ProfileManager

    pm = ProfileManager(base)
    pm.setupMeta()
    pm.create("test")
    pm.openProfile("test")
    pm.meta["defaultLang"] = "en_US"
    pm.meta["firstRun"] = False
    pm.save()
    profile = pm.profileFolder()
    info = synthetic.build(os.path.join(profile, "collection.anki2"))
    addons = os.path.join(base, "addons21")
    os.makedirs(addons, exist_ok=True)
    added = common.assemble(addons)
    # The scenario was written for presets the fork never saw being FSRS (the fork's
    # reading); the add-on's default (RWKV-Instant for them) is tried in the library.
    with open(os.path.join(added, "config.json")) as handle:
        addon_config = json.load(handle)
    addon_config["presets_without_a_choice_use_rwkv"] = False
    with open(os.path.join(added, "config.json"), "w") as handle:
        json.dump(addon_config, handle, indent=4)
    shutil.copytree(os.path.join(HERE, "driver"), os.path.join(addons, "zz_driver"))
    out = os.path.join(work, "driver.json")
    temporary = os.path.join(work, "tmp")  # Anki's temporary files, to see what is left of them
    os.makedirs(temporary)
    env = dict(os.environ)
    env.update(
        TMPDIR=temporary,
        TEMP=temporary,
        TMP=temporary,
        RWKV_DRIVER_OUT=out,
        QTWEBENGINE_CHROMIUM_FLAGS="--no-sandbox --disable-gpu",
        QTWEBENGINE_DISABLE_SANDBOX="1",
        ANKI_NOHIGHDPI="1",
    )
    log_path = os.path.join(work, "anki.log")
    with open(log_path, "w") as log_file:
        try:
            code = subprocess.run(
                [sys.executable, "-c", "import aqt; aqt.run()", "-b", base, "-p", "test"],
                env=env, stdout=log_file, stderr=subprocess.STDOUT, timeout=540,
            ).returncode
        except subprocess.TimeoutExpired:
            code = "timeout"
    ended = time.time()
    anki_log = open(log_path, errors="replace").read()
    print(f"anki exit {code}; log {log_path}")
    keep = os.environ.get("RWKV_TEST_OUT")  # where CI collects what to look at afterwards
    if keep:
        os.makedirs(keep, exist_ok=True)
        for name in (log_path, out, os.path.join(profile, "rwkv_review", "engine.log")):
            if os.path.exists(name):
                shutil.copy(name, keep)
    if not os.path.exists(out):
        print(anki_log[-3000:])
    check(os.path.exists(out), "the driver wrote its report")
    report = json.load(open(out))
    events, answers = report["events"], report["answers"]
    for error in report["errors"]:
        print(error)
    check(not report["errors"], "no error in the driver")
    check("Traceback" not in anki_log, "no traceback in Anki's output")

    # (D2) RWKV-Instant is on for a preset and nothing is saved: the fork's question, declined at first
    asked = events["start_prompt"]
    check(titled(asked) and asked["text"].startswith("RWKV review is enabled, but the local RWKV state cache is not ready.\n\nBuild the state cache only to start reviewing sooner."), f"at the start, with RWKV-Instant on and no saved state, the fork's question ({asked['text'][:60]})")
    check(sorted(asked["buttons"]) == ["Build State + Calibration Data", "Build State Only", "Cancel"] and asked["default"] == "Build State + Calibration Data", f"with the fork's buttons, the second chosen by Enter ({asked['buttons']}, {asked['default']})")
    check(asked["starting"] and not asked["session"], "nothing is built before the answer")
    declined = events["declined"]
    check(declined["declined"] and not declined["session"] and not declined["saved"] and not declined["progress"], "Cancel: no state is built, and none is saved")
    check(declined["status"].startswith("RWKV review order is starting, or not running"), f"the add-on's window says that the model is not running ({declined['status'][:50]})")
    check(not events["still_declined"]["pending"] and events["still_declined"]["declined"], "and a change to a deck does not start it behind the user's back")
    lists = report["deck_lists"]
    refused = [drawn for drawn in lists if drawn["declined"] and not drawn["starting"]]
    check(bool(refused) and all((drawn["cells"][name] or "").isdigit() for drawn in refused for name in ("Alpha", "Beta", "Gamma")), f"Anki's own counts in the deck list meanwhile ({refused[:1]})")
    # (O6) the fork's "Build Cache" in the deck options
    pressed = events["build_cache"]
    check(pressed["heading"] == "Maintenance" and pressed["button"] == ["Build Cache", "Rebuild RWKV review state from history.", True], f"deck options: \"Build Cache\" under \"Maintenance\", with the fork's tooltip ({pressed})")

    ready = events["ready"]
    check(ready["options_closed"] and ready["saves"] == 1 and ready["built"] and not ready["declined"], "pressed, it saves the page with the page's own Save and builds the state from the whole history")
    building = ready["progress"]
    check(bool(building) and all(shown["title"] == "RWKV State Cache" and not shown["modal"] for shown in building) and building[0]["label"] in ("Building RWKV state cache...", f"Building RWKV state cache: 0/{ready['reviews']:,} reviews | elapsed: 0s"), f"a window with the fork's title says how far the build is, and does not hold Anki up ({building[:2]})")
    counted = [shown["label"] for shown in building if shown["label"].startswith("Building RWKV state cache: ")]
    check(bool(counted) and all(f"/{ready['reviews']:,} reviews | elapsed: " in label for label in counted), f"in the fork's words ({counted[-1:]})")
    check(ready["profile"] == {"rwkvModel": "sm72e25", "rwkvSingleModel": False, "rwkvStatePrecision": "compact_lowrank"}, f"the save wrote the model into the profile, where the fork keeps it: Small, the default ({ready['profile']})")
    check(ready["reviews"] == info["answers"] - 9, f"the whole history replayed ({ready['reviews']})")
    check(ready["deck_list_count"] == ready["model_count"] > 0, "the deck list shows the model's count")
    check(ready["model"] == "sm113", "the fork's default model")
    waited, start = ready["queue_waited"], ready["timings"]["start"]
    check(waited is not None and waited < max(0.5, start / 3), f"Anki's own work (answers, the deck list) does not wait for the model to start ({waited if waited is None else round(waited, 2)} s of a start of {start:.1f} s)")
    check(not events["overview"]["finished"] and events["overview"]["counts"][2] == events["overview"]["model_count"] > 0, "the overview shows the reviewer's count")

    # (P1) Preferences → Review: the fork's box, after "Show next review time above answer buttons"
    prefs = events["preferences"]
    check(prefs["label"] == "Show fuzz delta next to answer button intervals" and prefs["checked"] is False and prefs["stored"] is None, f"Preferences has the fork's box, off ({prefs['label']})")
    place = prefs["place"]
    check("showFuzzDelta" in place and place.index("showFuzzDelta") == place.index("showEstimates") + 1, f"in the fork's place ({place})")
    prefs = events["preferences_saved"]
    check(prefs["stored"] is True and prefs["timebox"] == 3600, f"saved by the window's own Save, under the fork's key ({prefs})")
    check(prefs["undo"] == "Preferences", f"in the undo step of the preferences ({prefs['undo']})")
    check(prefs["same_day"] in (None, True), f"a save of the preferences leaves \"Allow same day review\" on, as the fork reads it; stock Anki's save would turn it off ({prefs['same_day']})")

    # (S24) counts that are not known yet
    waiting = [drawn for drawn in lists if drawn["starting"] and not drawn["asking"]]
    check(bool(waiting) and all(drawn["cells"]["Alpha"] == "…" and drawn["cells"]["Alpha::one"] in ("…", None) for drawn in waiting), f"while the model starts, the deck list shows \"…\" for the decks it counts ({waiting[:1]})")
    check(all((drawn["cells"]["Gamma"] or "").isdigit() for drawn in waiting), "and Anki's number for a deck with RWKV-Instant off")
    check(all((drawn["cells"]["Beta"] or "").isdigit() for drawn in waiting), "and for a deck whose preset has no stored choice: FSRS, as the fork reads it")
    check(all((drawn["cells"]["Alpha"] or "").isdigit() for drawn in lists if drawn["asking"]), "not while the question whether to build is open")
    known = [drawn for drawn in lists if drawn["ready"]]
    check(bool(known) and all((known[0]["cells"][name] or "").isdigit() for name in ("Alpha", "Beta", "Gamma")), f"when it is ready the deck list is drawn again with the model's counts ({known[:1]})")

    check(len(answers) >= 33, f"32 answers and the last question ({len(answers)})")
    model_cards = [a for a in answers if a["model"] and a["queue"] == 2]
    check(len(model_cards) >= 20, f"review cards came from the model ({len(model_cards)})")
    check(all(a["p"] is not None and a["p"] <= 0.9 + 1e-6 for a in model_cards), "each at or below its target when shown")
    rated = [a for a in answers if "ease" in a]
    pair = events["pair_undo"]  # (answers in the RWKV-Instant deck with the pair running: see below)
    check(report["revlog"] == ready["revlog"] + len(rated) - 1 + pair["rows"] - pair["revlog"], "one review-log row per answer, less the undone one")

    # (R3) the timebox in the bottom bar, as the fork draws it
    import math
    import re

    bottom = events["bottom"]
    box, (reps, elapsed, limit) = bottom["timebox"], bottom["at"]
    check(box["inEdit"] and box["afterTable"] and box["hidden"] is False and box["height"] == "3px", f"a timebox: the fork's bar under the buttons and its summary in the Edit button ({box})")
    found = re.fullmatch(r"(\d+):(\d\d) \((\d+) revs\., Avg: (\d+) s/card, Exp: (\d+)\)", box["summary"] or "")
    check(found is not None and int(found.group(3)) == reps == 12, f"in the fork's words: time left, answers, seconds a card, answers expected ({box['summary']}, {reps} answers)")
    left = int(found.group(1)) * 60 + int(found.group(2))
    gone = limit - left  # as the bar counted it
    pace = gone / reps
    check(abs(gone - elapsed) <= 3 and int(found.group(4)) == int(pace + 0.5) and int(found.group(5)) == math.floor(limit / pace), f"its figures from Anki's timebox ({left} s left, {elapsed} s gone)")
    width = float(box["width"].rstrip("%"))
    check(abs(width - 100 * left / limit) < 1.0, f"the bar as long as the time left ({box['width']})")
    check(box["colors"][0] == box["colors"][1] == box["colors"][2], f"in the colour of the learning count ({box['colors']})")
    # (R2) the fuzz beside the interval
    deltas, buttons, labels = bottom["deltas"], bottom["buttons"], bottom["labels"]
    check(bottom["queue"] == 2 and len(buttons) == 4 and any(delta is not None for delta in deltas), f"a review card: the fuzz of its answers is known ({deltas})")
    shown = [f"{label} ({delta:+d}d)" if delta else label for label, delta in zip(labels, deltas)]
    check([due for due, _, _ in buttons] == shown, f"each interval with its fuzz beside it, as the fork writes it ({[due for due, _, _ in buttons]})")
    styled = [(delta, style) for (_, delta, style) in buttons if delta]
    check(all(style[0] == "italic" and style[1] != style[2] for _, style in styled), f"in grey italics ({styled[:1]})")
    check(events["restarted"]["reviews"] == ready["reviews"] + 12, "after a restart the model has every review")
    check(events["restarted"]["replayed"] <= 1, "and loaded its saved state")
    before, after = events["before_undo"], events["after_undo"]
    check(before["undo"] == "Answer Card" and after["revlog"] == before["revlog"] - 1, "undo took back one answer")
    check(after["rollbacks"] == 1, "and the model lost it")
    check(after["question"] == before["last_answered"], "the card whose answer was undone is shown again")
    card_info_checks(events)
    check(not events["closed"]["session"], "the engine stops when the collection is closed")
    check(events["reloaded"]["reviews"] == after["reviews"], "and comes back with the same history")
    gone = events["suspend"]
    check(gone["queue"] == -1 and gone["next"] != gone["card"] and not gone["candidate"], "a card suspended in the reviewer is not shown again")
    check(all(a["card"] != gone["card"] for a in answers[gone["entries"] - 1 :]), "not later either")
    check(events["sync"]["same_session"] and events["sync"]["ready"], "a sync that changed nothing in the past leaves the model running")
    lost = events["engine_lost"]
    if os.environ.get("RWKV_USE_WASM") == "1":
        worker = events["worker_ended"]
        check(worker["found_after"] < 15 and "stopped" in worker["error"], f"the WebAssembly engine's worker ended in the web view: the add-on finds out within seconds ({worker})")
        check(worker["life_line"], "and the web view's worker had its life line open (what tells of a worker that ends in the middle of a request)")
        back = events["came_back"]
        again = events["started_again"]
        check(back["times"] <= 1 and back["replayed"] is not None and back["replayed"] <= 40 and again["reviews"] - back["reviews"] == lost["revlog"] - back["revlog"], f"and starts the WebAssembly engine again by itself, from its saved state and the answers since ({back})")
    check(not lost["ready"] and lost["status"].startswith("stopped"), f"when the engine is lost the add-on stops ({lost['status']})")
    stock = [a for a in answers if not a["model"]]
    check(sum("ease" in a for a in stock) >= 2, f"and reviewing goes on in Anki's order ({len(stock)} cards)")
    check(events["started_again"]["replayed"] <= 40, f"Start again brings the model back from its saved state ({events['started_again']['replayed']} replayed)")
    check(events["deck_list"]["state"] == "deckBrowser" and events["deck_list"]["count"] == events["deck_list"]["reviewer"], "the deck list after reviewing shows the reviewer's count")
    window = events["window"]
    check("ready" in window["status"] and window["session"], "the add-on's window shows the model's status")
    check(not window["settings"] and "deck options" in window["pointer"], "it holds no settings any more, and says where they are")
    check(not window["model_choice"], "the model is no longer chosen there: it is in the deck options, where the fork has it")
    check(window["build_cache"] == ["Build Cache", "Rebuild RWKV review state from history."], "the fork's button for replaying the history is there as well")

    # the fork's settings in Anki's deck options screen
    page = events["options"]
    check(page["placement"] == "fork" and page["sections"] == ["Daily Limits", "New Cards", "Lapses", "Display Order", "FSRS", "RWKV"], f"deck options: an RWKV section after FSRS ({page['sections']})")
    check(page["fsrs"] == ["FSRS", "Review scheduler", "Fallback"], f"the scheduler choice where the fork has it ({page['fsrs']})")
    check("Recommended: RWKV-Instant" in page["scheduler"] and page["schedulers"] == [["FSRS", False], ["RWKV-Curve", False], ["RWKV-Instant", True]], f"with what the add-on has, and the preset's choice ({page['schedulers']})")
    check(page["fallbacks"] == [["FSRS", True], ["RWKV-Curve", False]], "the fallback: FSRS (Anki's), or RWKV-Curve")
    check("FSRS-7" not in json.dumps(page["schedulers"] + page["fallbacks"]) and "FSRS-7" not in page["scheduler"], "FSRS-7 is not offered")
    for label in (
        "RWKV-Instant Recommended Review queue",
        "Instant replaces FSRS and Curve for review selection; scheduled due dates are ignored.",
        "Minimum reviews per day",
        "Also honor subdeck minimums",
        "Apply this setting to all subdecks on save",
        "Same-Day Repeats",
        "Minimum spacing between repeats",
        "Maintenance",
    ):
        check(label in page["rwkv"], f"the RWKV section says \"{label}\"")
    order = [page["rwkv"].index(label) for label in ("Review queue", "Minimum reviews per day", "Also honor subdeck minimums", "Same-Day Repeats", "between repeats", "Maintenance")]
    check(order == sorted(order), "in the fork's order")
    check(page["limits"] == ["New cards/day", "Maximum reviews/day", "Same-day reviews ignore review limit", "New cards ignore review limit", "Limits start from top"], f"Daily Limits has the fork's switch in the fork's place ({page['limits']})")
    check(page["lapses"][:3] == ["Relearning steps", "Allow same day review for (re)learning steps", "Skip learning/relearning queues with FSRS/RWKV"], f"Lapses has the two collection-wide switches ({page['lapses']})")
    check(page["global"] == ["Affects the entire collection."] * 2, "marked as collection-wide")
    check(page["values"] == ["0", "5", "0", False, True, False, False] and page["units"] == ["reviews", "seconds"], f"the preset's values and the fork's defaults are shown ({page['values']})")
    check(page["changed"] == ["7", "3", "45", True, False, True, True] and (page["help"] or "").startswith("Minimum reviews per day If RWKV-Instant finds fewer reviews"), f"values change in the page, and a title opens the fork's help window at its entry ({(page['help'] or '')[:60]})")
    check(
        page["presets"]
        == [
            ["off", [[True, False, False], False, False, "0", "30", False, True]],
            ["with steps", [[True, False, False], False, False, "0", "30", False, True]],
            ["no steps", [[False, False, True], True, True, "7", "45", True, True]],
        ],
        f"another preset chosen in the page: its own values, RWKV-Instant's settings hidden where it is off, and FSRS for a preset without a stored choice ({page['presets']})",
    )
    check(page["maintenance"] == ["Maintenance", "Build Cache", "Rebuild RWKV review state from history.", "btn btn-outline-primary", True, False], f"\"Maintenance\" has the fork's button, before \"Advanced\" ({page['maintenance']})")
    # (O7) "Advanced" → "Model size", as the fork's page shows it
    shown = page["model"]
    check(shown["place"][:3] == ["summary", "model", "RWKV-Instant"] and shown["aria"] == "Prediction model", f"\"Advanced\" begins with the model's size, before RWKV-Instant's settings ({shown['place']})")
    cards, notes = ready["cards"], ready["notes"]
    check(shown["heading"] == ["Model size", f"Estimated model state for {cards:,} cards and {notes:,} notes.", "Instant only"], f"under the fork's heading, for the collection's cards and notes ({shown['heading']})")
    # the fork's state sizes for the default precision: bytes per card and per note (rwkv-model-estimates.ts)
    megabytes = lambda card, note: f"≈ {(card * cards + note * notes) / 1e6:.1f} MB"  # noqa: E731
    check(
        [card["lines"] for card in shown["cards"]]
        == [
            ["Big", "3.6 KB per card + note", megabytes(2_128, 1_449), "Estimated state RAM / disk", "LogLoss", "Curve: Not used", "Instant: Baseline", "Model replay time: baseline"],
            ["Small", "Default", "1.1 KB per card + note", megabytes(707, 402), "Estimated state RAM / disk", "LogLoss", "Curve: Not used", "Instant: +0.01%", "About 70% less model replay time"],
            ["Tiny", "932 B per card + note", megabytes(462, 470), "Estimated state RAM / disk", "LogLoss", "Curve: Not used", "Instant: +0.58%", "About 83% less model replay time"],
        ],
        f"three cards with the fork's wording and estimates ({[card['lines'] for card in shown['cards']]})",
    )
    check([(card["size"], card["selected"], card["checked"]) for card in shown["cards"]] == [("legacy", False, False), ("sm72e25", True, True), ("tiny", False, False)] and shown["columns"] == 3, f"side by side, Small chosen ({shown['columns']} columns)")
    check(shown["legend"] == "LogLoss is relative to Big with the same scheduler settings; lower is better." and shown["about"] == ["About these estimates", False, 6, ["Model Factory results", "Matched backup comparison"]], f"the fork's legend, and \"About these estimates\" closed ({shown['about']})")
    check(shown["single"][:3] == ["Use one model for RWKV", False, True] and shown["single"][3].startswith("When your presets use both RWKV-Instant and RWKV-Curve"), f"\"Use one model for RWKV\", off ({shown['single'][:3]})")
    check(shown["scope"] == "Applies to all decks in this profile on this computer. These settings do not sync. Saving a different model prompts you to rebuild RWKV state when needed.", "and the fork's note that the choice is the profile's")
    check(page["modelBig"] == [[["legacy", True, True], ["sm72e25", False, False], ["tiny", False, False]], True, "Instant only"], f"a click chooses Big; \"Use one model\" turns on, and with RWKV-Instant alone changes nothing shown ({page['modelBig']})")
    check(page["modelTiny"] == [[["legacy", False, False], ["sm72e25", False, False], ["tiny", True, True]], False], f"then Tiny ({page['modelTiny']})")
    # the fork's "Advanced" (O8) and its one more row under Display Order (O13)
    check(page["advanced"]["inSection"] and not page["advanced"]["open"] and page["advanced"]["summary"] == "Advanced" and page["advanced"]["heading"] == "RWKV-Instant", f"the RWKV section ends with the fork's \"Advanced\", closed at first ({page['advanced']})")
    check(
        page["advanced"]["titles"] == ["Precompute next card before this card answer", "Use faster, approximate queue updates", "Update the RWKV queue every"],
        f"with the fork's three settings for the queue's updates, in its order ({page['advanced']['titles']})",
    )
    check(page["advancedValues"] == [True, False, "1", "0"] and page["advancedOpened"] == [True, True], f"at the fork's defaults; a click opens it ({page['advancedValues']})")
    check(
        page["order"] == ["New card gather order", "New card sort order", "New/review order", "Interday learning/review order", "Intraday learning/review order", "Review sort order"],
        f"Display Order has the fork's \"Intraday learning/review order\" in the fork's place ({page['order']})",
    )
    check(page["mixChoices"] == ["Mix with reviews", "Show after reviews", "Show before reviews"], f"with Anki's three choices ({page['mixChoices']})")
    check((page["mixHelp"] or "").startswith("Intraday learning/review order With FSRS retrievability or Relative Overdueness sorting") and "does not act on it" in page["mixHelp"], "its help is the fork's, and says that the add-on only keeps the value")
    check(page["advancedChanged"] == [False, True, "3", "2"], f"they change in the page ({page['advancedChanged']})")
    # (T9, D3) saved: the choice is in the profile, the model before is stopped, and the fork's question follows
    changed = events["model_prompt"]
    check(changed["profile"] == {"rwkvModel": "tiny", "rwkvSingleModel": False, "rwkvStatePrecision": "compact_lowrank"}, f"the page's Save stores the model in the profile, under the fork's keys ({changed['profile']})")
    check(titled(changed) and changed["text"] == "The RWKV model has changed. Build its state from review history now?\n\nIf you cancel, RWKV state will be unavailable until you build it, for example with Build Cache in Deck Options.", f"another model saved: the fork's question ({changed['text'][:50]})")
    check(sorted(changed["buttons"]) == ["Build State + Calibration Data", "Build State Only", "Cancel"] and changed["default"] == "Build State Only", f"the first button chosen by Enter ({changed['default']})")
    check(not changed["session"] and not changed["pending"], "the model before is stopped, and nothing is built before the answer")
    rebuilt = events["model_changed"]
    check(rebuilt["model"] == "sm130io" and rebuilt["built"] and rebuilt["replayed"] == rebuilt["reviews"] and not rebuilt["calibrating"], f"\"Build State Only\": the state of Tiny's Instant model is built from the whole history ({rebuilt['model']}, {rebuilt['replayed']})")
    check(any(shown["label"].startswith("Building RWKV state cache") for shown in rebuilt["progress"]), "with the window that says how far it is")
    saved = events["options_saved"]
    check(
        saved["rwkv"]
        == {
            "rwkv_review_instant_order_enabled": True,
            "rwkv_review_min_intervening_reviews": 3,
            "rwkv_review_min_elapsed_secs": 45,
            "rwkv_review_minimum_reviews_per_day": 7,
            "rwkv_review_precompute_next_card": False,
            "rwkv_review_candidate_refresh_enabled": True,
            "rwkv_review_refresh_interval": 3,
        },
        f"the page's Save stores the preset's values in the fork's form ({saved['rwkv']})",
    )
    check(saved["display"] == {"intraday_learning_mix": 2} == saved["display_as_python"], f"the intraday order under the fork's key for display options ({saved['display']})")
    check(saved["advanced"] == [False, True, 3, 2], f"and the running session reads all four ({saved['advanced']})")
    check(saved["rwkv"] == saved["as_python"] and saved["fsrs"] == {"same_day_reviews_ignore_review_limit": True}, "the same as settings.py writes")
    check(saved["other_preset"] == {"rwkv_review_minimum_reviews_per_day": 4} and saved["deck_preset"] == "no steps", f"a change made to another preset is saved in that preset; RWKV-Instant, off there, is left out as the fork leaves it out ({saved['other_preset']})")
    check(saved["config"] == [False, True], f"the two collection-wide switches are written when the page has saved ({saved['config']})")
    check(len(saved["decks"]) == 3 and all(saved["decks"]), "and the deck's subdeck switch, for its subdecks too")
    check(saved["session"] == [True, 3, 45, 7, True] and saved["session_collection"] == [False, True] and all(saved["session_decks"]) and saved["same_session"], f"the running session uses the new values ({saved['session']})")
    check(saved["untouched"], "no card, note or review-log row changed")
    undone = events["options_undone"]
    # (F11, F14) Lapses → "Only mark if young again", Easy Days → "Enable load balancer"
    check(page["easy"] == ["Enable load balancer", "Affects the entire collection.", True, True], f"Easy Days begins with the fork's switch, collection-wide, on as Anki has it ({page['easy']})")
    check(page["leech"] == [["Leech threshold", "Leech action", "Only mark if young again"], False, False], f"Lapses ends with \"Only mark if young again\", hidden while the leech action only tags ({page['leech']})")
    check(page["leechShown"] == ["Suspend Card", True] and (page["leechHelp"] or "").startswith("Only mark if young again If enabled, cards are only marked as leeches at the configured threshold"), f"shown when it is to suspend, with the fork's help ({page['leechShown']})")
    check(page["leechChanged"] == [True, False], "both change in the page")
    check(saved["lapse"] == [0, True] and saved["load_balancer"] == [False, False], f"saved: in the preset where the fork names it, and Anki's own key for the load balancer ({saved['lapse']}, {saved['load_balancer']})")
    check(saved["new_step"] and saved["undo"] != "RWKV options", f"one undo step for the save ({saved['undo']})")
    check(undone["rwkv"].get("rwkv_review_min_elapsed_secs") == 0 and not undone["skip"] and not undone["deck"] and undone["lapse"] == [1, None] and undone["load_balancer"] is True, f"and one undo takes back all of it ({undone})")
    check(events["options_redone"]["rwkv"] == saved["rwkv"] and events["options_redone"]["skip"] is True, "redo brings it back")
    other = events["options_addons"]
    check(other["placement"] == "addons" and other["section"] == "Add-ons" and "RWKV" not in other["sections"], f"with deck_options_placement \"addons\" the settings are in the page's Add-ons section ({other['section']})")
    # (T4) a preset the fork never saw: FSRS until RWKV-Instant is turned on for it
    check(other["schedulers"] == [["FSRS", True], ["RWKV-Curve", False], ["RWKV-Instant", False]] and other["values"] == ["4", "5", "30"] and other["shown"] == [False, True, True], f"a preset without a stored choice is shown as FSRS, as the fork reads it; its values as saved before, with the fork's defaults (5 reviews, 30 s) ({other['schedulers']}, {other['values']})")
    check(other["on"] == [[["FSRS", False], ["RWKV-Curve", False], ["RWKV-Instant", True]], True, True], f"choosing RWKV-Instant shows its settings ({other['on']})")
    check(all(label in other["labels"] for label in ("Review scheduler", "Minimum reviews per day", "Same-day reviews ignore review limit", "Skip learning/relearning queues with FSRS/RWKV", "Build Cache")), "the same settings there")
    check(other["inside"] == [True, True, True, "tiny"], f"\"Build Cache\" and the model's size too, with the size saved before ({other['inside']})")
    check(other["young"] == [True, True], f"a preset the fork saved with \"Only mark if young again\" on: shown on; and the load balancer there too ({other['young']})")
    on = events["options_on"]
    check(on["rwkv"] == {"rwkv_review_instant_order_enabled": True, "rwkv_review_minimum_reviews_per_day": 4, "rwkv_review_min_intervening_reviews": 5, "rwkv_review_min_elapsed_secs": 30} and on["session"] is True, f"saved, it is stored as the fork stores it, the repeats' minimums written out (5 reviews, 30 s); the session follows ({on['rwkv']})")
    check(on["young"] is True, "saved by the page, it keeps it, where stock Anki alone would have dropped it")
    check(on["same_session"] and not on["prompt"] and on["ranked"] > 100 and on["predicted"] > 0.9 * on["ranked"], f"the model goes on running, and the preset's cards are predicted before the first of them is shown ({on['predicted']} of {on['ranked']})")
    back = events["options_turned_off"]
    check(back["before"] == [[["FSRS", False], ["RWKV-Curve", False], ["RWKV-Instant", True]], True, "4"], f"opened again, the page shows RWKV-Instant for it ({back['before']})")
    check(back["after"] == [[["FSRS", True], ["RWKV-Curve", False], ["RWKV-Instant", False]], False, True, True], f"choosing FSRS hides what belongs to RWKV-Instant; the switch that acts on every preset stays ({back['after']})")
    off = events["options_off"]
    check(off["rwkv"] == {"rwkv_review_minimum_reviews_per_day": 4, "rwkv_review_min_intervening_reviews": 5, "rwkv_review_min_elapsed_secs": 30} and off["session"] is False and off["written"] == 1 and off["running"], f"and is stored as the fork stores it: off is left out; the session follows ({off['rwkv']})")
    dropped, after = events["options_discard"], events["options_discarded"]
    check(dropped["placement"] == "addons", "a page built in another way than expected: the settings go to its Add-ons section by themselves")
    check(dropped["before"] == [False, True, "7"] and dropped["after"] == [True, False], f"opened again, the page shows what was saved ({dropped['before']})")
    check(after["config"] == [False, True] and after["pending"] is None and after["written"] == 1 and after["saves"] == 4 and after["profile"] == "tiny", "closed without saving, nothing is written")
    check(not after["errors"] and after["untouched"], f"no error in the page ({after['errors']})")

    # (WP4) RWKV-Curve: chosen in the deck options, stored as the fork stores it, and a card answered with it
    page = events["curve_options"]
    check(page["before"] == [["FSRS", True], ["RWKV-Curve", False], ["RWKV-Instant", False]] and page["schedulers"] == [["FSRS", False], ["RWKV-Curve", True], ["RWKV-Instant", False]], f"RWKV-Curve chosen as the review scheduler ({page['schedulers']})")
    check(page["shown"] == [True, True, False, False, True] and page["heading"] == "RWKV-Curve Answer intervals", f"the RWKV section shows RWKV-Curve's part, \"Answer intervals\", not RWKV-Instant's, and no fallback ({page['shown']}, {page['heading']})")
    check(page["description"].startswith("Curve replaces FSRS due dates with RWKV dates") and page["enforce"] == ["Enforce Again ≤ Hard ≤ Good ≤ Easy intervals", True], f"with the fork's wording and its switch, on ({page['enforce']})")
    check(page["help"] is not None and "Keep Again, Hard, Good, and Easy in a sensible interval order" in page["help"] and page["after"] is False, f"the switch's help is the fork's, and it turns off ({page['help']})")
    check(page["fallback"] == [[["FSRS", False], ["RWKV-Curve", True]], True, True] and page["again"] == [["FSRS", False], ["RWKV-Curve", True], ["RWKV-Instant", False]], f"RWKV-Instant chosen: RWKV-Curve stays as its fallback, both parts shown ({page['fallback']})")
    stored = events["curve_stored"]
    repeats_ = ("rwkv_review_min_intervening_reviews", "rwkv_review_min_elapsed_secs")
    check({k: v for k, v in (stored["rwkv"] or {}).items() if k not in repeats_} == {"rwkv_review_enabled": True, "rwkv_review_enforce_grade_order": False} | ({"rwkv_review_minimum_reviews_per_day": 4} if "rwkv_review_minimum_reviews_per_day" in (stored["rwkv"] or {}) else {}) and all(k in stored["rwkv"] for k in repeats_) and stored["instant"] is False, f"saved as the fork stores it ({stored['rwkv']})")
    check(stored["models"] == ["sm130th", "sm130io"], f"the fork's pair runs then: Tiny's two-head model beside its Instant model ({stored['models']})")
    done = events["curve_answer"]
    check(done["made"] and done["labels"] != done["anki"], f"the reviewer's card has RWKV-Curve's states, not Anki's ({done['labels']} against {done['anki']})")
    buttons = " ".join(done["buttons"]).replace("\u2068", "").replace("\u2069", "")
    check(len(done["buttons"]) == 4 and all(label in buttons for label in done["labels"]), f"R1: the answer buttons show RWKV-Curve's intervals, the fuzz beside them ({done['buttons']})")
    after = done["after"]
    check(after["rows"] == done["rows"] + 1 and abs((after["stability"] or 0) - done["stability"]) <= 1e-4 * max(1.0, done["stability"]), f"answered Good: one review-log row, the S90 of Good as the card's stability ({after['stability']} against {done['stability']})")
    check(not done["review"] or (after["ivl"] == done["days"] and after["due"] == after["today"] + done["days"]), f"and the curve's interval and due date ({after['ivl']}, {done['days']})")
    check(done["undone"] == [done["before"], done["rows"]], "one undo takes it back")
    # the pair running and each answer's prediction recorded: answers in the reviewer, then an undo
    pair = events["pair_undo"]
    check(pair["n"] == 24 and not pair.get("ran_out") and pair["models"] == ["sm130th", "sm130io"] and pair["recorder"] and pair["records"], f"24 answers in the RWKV-Instant deck with the pair running and the answers' predictions recorded ({pair})")
    check(pair["shown"] == pair["last"] and pair["rows"] == pair["before"] - 1 and pair["after_s"] < 5, f"an undo then: its row gone, the card shown again within 5 s ({pair['after_s']} s, shown {pair['shown']}, last {pair['last']})")
    check(pair["by_engine"] == 1 and pair["reloads"] == 0 and pair["failures"] == 0, f"taken back by the engine's undo ({pair['by_engine']}, reloads {pair['reloads']}, frames {pair['frames']})")

    # (WP11) the fork's FSRS tools
    tools, reference = events["fsrs_tools"], events["fsrs_reference"]
    shown, title, rows = tools["table"]
    check(shown and title == "New card intervals at graduation" and tools["tablePlace"], "the FSRS section: the fork's \"New card intervals at graduation\", before the parameters")
    check([row[0] for row in rows] == ["", "Again", "Hard", "Good", "Easy", "Again -> Good", "Again -> Again", "Good -> Again", "Good -> Good"] and rows[0][1:] == ["Current DR (90.00%)", "Selected DR (90.00%)"], f"with the fork's rows and columns ({rows[:2]})")
    # preset "no steps": no learning or relearning steps, Anki's default parameters, and
    # "Skip learning/relearning queues" on (turned on further up): every answer a review in
    # days, each button a day longer than the one before (see test_library.py)
    plain_rows = [row[1].replace("\u2068", "").replace("\u2069", "") for row in rows[1:]]
    check(plain_rows == ["1d", "2d", "3d", "8d", "3d", "1d", "1d", "14d"], f"the fork's intervals for the preset, the learning queues skipped ({plain_rows})")
    other = tools["otherRetention"]
    check(other[0][1:] == ["Current DR (90.00%)", "Selected DR (85.00%)"] and [row[1] for row in other[1:]] == [row[1] for row in rows[1:]] and [row[2] for row in other[1:]] != [row[2] for row in rows[1:]], "another desired retention typed in: the selected column follows, the current one stays")
    check(tools["apply"] == ["Apply Schedule to All Presets", True, True], f"\"Apply Schedule to All Presets\" in the section's header, after its title, with the fork's icon ({tools['apply']})")
    check(tools["searches"][:4] == ["Optimize Search Filter", "Evaluation Search Filter", True, True] and tools["searches"][4] == "", f"\"Optimize Search Filter\" over Anki's search, \"Evaluation Search Filter\" after it, empty ({tools['searches']})")
    check(tools["health"] == ["Check Health", True, True], "\"Check Health\" as a button, after \"Optimize\"")
    check(tools["maximum"] == ["100y", False, "36500", "Maximum interval"], f"Advanced: \"Maximum interval\" as the fork's text, 36,500 days as 100y ({tools['maximum']})")
    check(tools["maximumChanged"] == ["2y", "730"] and tools["maximumRefused"] == ["2y", "730"], f"2y typed: 730 days in the page's own field; something else is refused ({tools['maximumChanged']}, {tools['maximumRefused']})")
    help_ = tools["help"]
    limits_help = help_["limits"][0] if help_["limits"] else {}
    check(len(help_["limits"]) == 1 and limits_help["title"] == "Daily Limits" and limits_help["entries"] == ["New cards/day", "Maximum reviews/day", "Same-day reviews ignore review limit", "New cards ignore review limit", "Limits start from top"], f"(O2) a title opens the section's help window, the fork's entry in the fork's place ({limits_help.get('entries')})")
    check(limits_help["active"] == "Same-day reviews ignore review limit" and limits_help["chosen"] == ["Same-day reviews ignore review limit"] and "Cards already answered during the current scheduler day" in limits_help["body"], "at that entry, with the fork's text")
    fsrs_help = help_["scheduler"][0] if help_["scheduler"] else {}
    check(fsrs_help.get("entries") == ["FSRS", "Review scheduler", "Fallback", "Desired retention", "FSRS parameters", "Reschedule cards on change", "Check health when optimizing"] and fsrs_help["active"] == "Review scheduler" and "RWKV is a neural network" in fsrs_help["body"] and "Read more about FSRS" in fsrs_help["body"], f"the question mark beside \"Review scheduler\" opens the FSRS window there ({fsrs_help.get('active')})")
    check(help_["pageEntry"][0]["active"] == "Desired retention" and help_["pageEntry"][0]["chosen"] == ["Desired retention"] and help_["back"][0]["active"] == "Fallback" and help_["back"][0]["chosen"] == ["Fallback"], "the page's own entries and the fork's go on working beside each other")
    check(len(help_["questionMarks"]) == 4 and help_["questionMarks"][1:3] == ["Help: Review scheduler", "Help: Fallback"], f"question marks beside the four settings of the fork's Scheduler card ({help_['questionMarks']})")
    rwkv_help = help_["rwkv"][0] if help_["rwkv"] else {}
    check(rwkv_help.get("title") == "RWKV" and rwkv_help["entries"] == ["Enforce Again ≤ Hard ≤ Good ≤ Easy intervals", "Minimum reviews per day", "Also honor subdeck minimums", "Use faster, approximate queue updates", "Precompute next card before this card answer", "Update the RWKV queue every", "Predict R for new cards based on creation time", "Minimum spacing between repeats"], f"the RWKV section has the fork's help window, from a badge in its header, with RWKV-Curve's switch first as in the fork ({rwkv_help.get('entries')})")
    check(help_["spacing"][0]["active"] == "Minimum spacing between repeats" and help_["easy"][0]["title"] == "Easy Days" and help_["easy"][0]["entries"] == ["Enable load balancer"], "\"Same-Day Repeats\" and Easy Days open theirs")
    check(help_["lapses"][0]["entries"][-1] == "Only mark if young again" and help_["lapses"][0]["active"] == "Only mark if young again" and help_["after"] == 0, "Lapses ends with the fork's entry; every window closes")
    first, second, third = tools["optimizations"]
    scores, optimised = reference["scores"], reference["optimised"]
    check(first["popup"] is not None and first["popup"].startswith("Optimization Result Metric Current Optimized Delta Log loss"), f"(O19) after Optimize, the fork's \"Optimization Result\" ({(first['popup'] or '')[:60]})")
    shown_scores = [round(first["comparison"][which][name], 4) for which in ("current", "optimized") for name in ("logLoss", "rmseBins")]
    check(shown_scores == scores[0] + scores[1] and f"Log loss {scores[0][0]:.4f} {scores[1][0]:.4f}" in first["popup"] and f"RMSE (bins) {scores[0][1]:.4f} {scores[1][1]:.4f}" in first["popup"], f"current and optimised parameters scored on the evaluation search as Anki scores them ({shown_scores}, {scores})")
    check([round(x, 4) for x in first["comparison"]["optimizedParams"]] == optimised, "the optimised parameters are Anki's optimiser's")
    check(first["params"] == "" and first["after"] == ["", False] and not any(alert.startswith("The FSRS parameters are currently optimal") for alert in first["alerts"]), f"the parameters stay as they were until chosen; \"Keep Current\" keeps them, and the page's own message is not shown ({first['alerts']})")
    decay = second.get("decay") or []
    check([row[0] for row in decay][1:] == ["0.10", "0.15", "0.20", "0.25", "0.35", "0.40"] and decay[0][0].endswith("(optimized)") and decay[0][2] == "0.0000 (0.00%)", f"\"Load Custom Decay Table\": the fork's six decays against the optimised one ({[row[0] for row in decay]})")
    used = [round(float(x), 4) for x in second["after"][0].split(",")] if second["after"][0] else []
    check(used == optimised and not second["after"][1], f"\"Use Optimized\": the page's parameters are the optimised ones ({second['after'][0][:40]})")
    check(third["popup"] is None and any(alert.startswith("The FSRS parameters are currently optimal") for alert in third["alerts"]), f"optimised again: the page's own message, as in the fork ({third['alerts']})")
    check(len(tools["checkHealth"]) == 1 and tools["checkHealth"][0].startswith(reference["health"]) and tools["checkHealth"][0].endswith("Smaller numbers indicate a better fit to your review history."), f"\"Check Health\": Anki's held-out evaluation on the evaluation search ({tools['checkHealth']}, {reference['health']})")
    check(tools["compared"] == 2, "two optimisations compared, the third already optimal")
    apply_ = events["fsrs_apply"]
    check(apply_["modal"][:3] == [True, "Apply Schedule to All Presets", "Choose what to copy from the current preset. Click Save in Deck Options to save the changes."] and [option[0] for option in apply_["modal"][3]] == ["Scheduler", "Desired Retention", "Fallback", "Settings"] and apply_["modal"][4] == [True] * 4 and apply_["modal"][5] == ["Cancel", "Apply"], f"(O3) the fork's window, its four groups ticked ({apply_['modal'][:2]})")
    check(apply_["noneChosen"] and apply_["allChosen"] and apply_["closed"], "\"Apply\" only with something chosen; the window closes")
    check(apply_["asked"] == ["Discard changes?"], f"closing now asks, as for any change not saved ({apply_['asked']})")
    saved_ = events["fsrs_saved"]
    presets_ = saved_["presets"]
    source_ = presets_[saved_["source"]]
    check(saved_["open"] and apply_["item"], "(O23) \"Save to All Subdecks\" saves and leaves the window open, as in the fork")
    check(saved_["applied"] == len(presets_) - 1 and all(conf["dr"] == source_["dr"] and conf["rwkv"] == source_["rwkv"] and conf["maxIvl"] == 730 and conf["params"] == source_["params"] and conf["search"] == "deck:Alpha" for conf in presets_.values()), f"the schedule copied to every other preset with the page's save ({saved_['applied']})")
    check(all(presets_[name]["newPerDay"] == saved_["before"][name]["newPerDay"] for name in presets_) and source_["params"] and len(source_["params"]) == len(optimised) and all(abs(x - y) < 6e-5 for x, y in zip(source_["params"], optimised)), "the rest of each preset as it was; the optimised parameters saved (to the four decimals the page shows)")
    check(all(saved_["subdecks"]) and saved_["undo"] == "Deck Options" and saved_["one_step"] and not saved_["errors"], f"the subdecks got the preset, in one undo step, that of the page's save ({saved_['undo']}, {saved_['errors']})")
    check(saved_["scheduling"], "no card rescheduled, no note or review-log row changed (Anki only works out the memory states again, as after its own Optimize)")
    undone_ = events["fsrs_undone"]
    check(undone_["presets"] == {name: conf["dr"] for name, conf in saved_["before"].items()} and undone_["maxIvl"] == 36500, f"one undo takes all of it back ({undone_['presets']})")

    # (B1, B2, S23) the fork's search terms in the Browser and in a filtered deck made in Anki's window
    found = events["searches"]
    check(found["text"] == f"prop:rwkv:r<{found['written']}", f"the Browser's search box: the fork's term, written back as the fork writes it ({found['text']})")
    check(found["background"] == 1 and found["shown"] > 100 and found["only_review_queue_differ"], f"scored in the background before the table is searched, as in the fork; the cards below the threshold shown ({found['shown']}, {found['expected']} in the review queue, {found['outside_review_queue']} in steps or suspended)")
    check(len(found["warnings"]) == 1 and "expected a number in" in found["warnings"][0] and "rwkv:r&lt;abc" in found["warnings"][0].replace("<", "&lt;"), f"a term the fork cannot read: its message, shown as Anki shows a search error ({found['warnings']})")
    not_due = found["not_due"]
    check(not_due["shown"] == not_due["found"] == not_due["all"] - not_due["due"] and 0 < not_due["due"], f"-is:rwkv:due in the Browser: every card but those due by RWKV-Instant ({not_due})")
    asked_ = found["prompts"]
    check(len(asked_) == 2 and all(box["title"] == "RWKV State" and box["text"].startswith("This filtered deck's search uses RWKV values, so the RWKV state is needed to choose its cards, but it is not ready.") and sorted(box["buttons"]) == ["Build RWKV State", "Cancel"] and box["default"] == "Build RWKV State" for box in asked_), f"a filtered deck whose search needs the model while it is not running: the fork's question ({asked_[:1]})")
    check(found["after_cancel"] == {"deck": False, "session": False, "pending": False}, "Cancel: no deck, nothing started")
    built_ = found["built"]
    check(built_["terms"][0] == f"deck:Alpha prop:rwkv:r<{found['written']}" and built_["inside"] > 50 and built_["same"] and built_["undo"] == "Build Deck", f"\"Build RWKV State\": the state, then the deck, with the cards the search finds and the fork's text kept ({built_})")
    rebuilt_ = found["rebuilt"]
    check(rebuilt_["terms"][0] == "deck:Alpha prop:rwkv:r<1" and rebuilt_["same"] and rebuilt_["inside"] > built_["inside"] and rebuilt_["undo"] == rebuilt_["rebuild"], f"rebuilt from the overview: the cards the search finds now, the text kept, one undo step ({rebuilt_})")

    # (C7, O5, D1) RWKV-Curve's rescheduling: the deck list's gear menu and the deck options' button
    done_ = events["reschedule"]
    menu_ = done_["menu"]
    names_ = [entry[0] for entry in menu_]
    check("RWKV" in names_ and names_[names_.index("RWKV") - 1] == done_["labels"]["options"] and names_[names_.index("RWKV") + 1] == done_["labels"]["export"], f"(D1) the gear menu has the fork's \"RWKV\", between Options and Export ({names_})")
    check(menu_[names_.index("RWKV")][1] == ["Reschedule With RWKV-Curve", "Reschedule All Decks"], f"with the fork's two entries ({menu_[names_.index('RWKV')][1]})")
    for name_, what_ in (("deck", "\"Reschedule With RWKV-Curve\": the deck's review cards of RWKV-Curve"), ("all", "\"Reschedule All Decks\": every RWKV-Curve preset's review cards"), ("options", "(C7, O5) the deck options' button: the page saved, then the deck's review cards")):
        r_ = done_[name_]
        check(r_["as_expected"] and r_["changed"] == r_["expected"] > 50 and r_["only_reviews"] and r_["same_as_curve"] == r_["expected"], f"{what_}: those cards change, each to the engine's curve, no other card ({r_['changed']} changed, {r_['unchanged']} unchanged; {r_['same_as_curve']} as the curve)")
        check(r_["told"] == [f"RWKV rescheduled {r_['changed']} cards."] and r_["undo"] == "RWKV reschedule" and r_["undo_action"].replace("&", "") == done_["labels"]["undo"], f"the fork's result in a tooltip, one undo step of the fork's name ({r_['told']}, {r_['undo_action']})")
        shown_ = [entry for entry in r_["progress"] if entry != ["start", None, None]]  # (the page's own save has a progress window of Anki's)
        check(shown_ == [["start", "RWKV Reschedule", "Preparing RWKV reschedule..."], ["update", "Preparing RWKV state..."], ["update", "Finding RWKV review cards..."], ["update", "Predicting RWKV reschedule intervals..."], ["update", "Saving RWKV reschedule..."]], f"the fork's progress window, its title and words ({r_['progress']})")
        check(r_["restored"], "Anki's Undo restores every card")
    check(done_["all"]["changed"] > done_["deck"]["changed"] == done_["options"]["changed"], f"every deck: more than the deck ({done_['all']['changed']}, {done_['deck']['changed']})")
    button_ = done_["button"]
    check(button_["text"] == "Reschedule Cards with RWKV-Curve Intervals" and button_["shown"] and button_["after_enforce"] and button_["pressed"] == "Rescheduling Cards with RWKV-Curve Intervals...", f"(O5) the fork's button after \"Enforce Again ≤ Hard ≤ Good ≤ Easy intervals\", in RWKV-Curve's part ({button_})")

    # (WP10: O9, I14) the fork's comparison of RWKV with FSRS, RWKV-Curve on
    w_ = events["workload"]
    opened_ = w_["opened"]
    check(opened_["heading"] == "Compare" and opened_["button"] == "Compare RWKV with FSRS" and opened_["inAdvanced"] and opened_["last"] and opened_["afterInstant"] and "btn-outline-primary" in opened_["buttonClass"], f"(O9) RWKV → Advanced ends with the fork's \"Compare\" and its button ({opened_['heading']}, {opened_['button']})")
    check(opened_["shown"] and opened_["title"] == "FSRS / RWKV Efficiency Comparison (Experimental)" and "modal-xl" in opened_["dialogClass"], f"which opens the fork's window ({opened_['title']})")
    rows_ = ["Days to simulate", "New cards/day", "Maximum reviews/day", "Compare both answer models", "Simulated learner", "Estimate memorized with", "Performance scenario", "Sampled cards (0 for all)", "Retention step (percentage points)", "Paired simulation runs", "p", "Advanced Settings", "buttons"]
    check([row for row in opened_["rows"] if row != "DIV"] == rows_, f"with the fork's settings in the fork's order ({opened_['rows']})")
    check(opened_["values"][0] == "365" and opened_["values"][2] == "9999" and opened_["values"][3:] == ["250", "10", "1"], f"at the fork's defaults: 365 days, 9999 reviews a day, 250 cards, a 10-point step, one run ({opened_['values']})")
    check(opened_["selects"] == [["FSRS-based learner", "RWKV-based learner"], ["FSRS", "RWKV"], ["Steady", "Temporary drop: −15 points in the middle third", "Persistent drop: −15 points after the first third", "Temporary improvement: +10 points in the middle third"]], f"the fork's learners, scorers and scenarios ({opened_['selects']})")
    check(opened_["advanced"][:3] == ["Maximum interval", "Review sort order", "New cards ignore review limit"] and opened_["advanced"][3:5] == ["Smooth graph", "Suspend leeches"], f"its \"Advanced Settings\" ({opened_['advanced']})")
    check(opened_["buttons"] == ["Simulate", "Clear Last Simulation", "Save Changes to Preset"] and opened_["simulateEnabled"] and not opened_["warning"], f"its buttons, Simulate open to press ({opened_['buttons']})")
    check(opened_["radios"] == ["Net efficiency", "Reviews", "Time", "Memorized", "R*f(S)", "Net R*f(S)/t"] and opened_["checked"] == 0 and opened_["noData"], f"the fork's six views of the chart, \"Net efficiency\" first; nothing drawn yet ({opened_['radios']})")
    check(opened_["assumptions"].startswith("Both schedulers use the same cards"), "and the fork's assumptions")
    ran_ = w_["ran"]
    check(ran_["runs"] == 1 and not ran_["alerts"] and ran_["processing"] and not ran_["processingAfter"], f"Simulate: a comparison of 10 days on 20 cards runs in the background ({ran_['seconds']:.1f} s; {ran_['alerts']})")
    check(any(text_.startswith("RWKV workload: ") and text_.endswith(")") for text_ in ran_["progress"]), f"with the fork's progress line ({ran_['progress'][:3]})")
    check(len(ran_["notes"]) >= 1 and ran_["notes"][0].startswith("Run 1, ") and "20 of " in ran_["notes"][0] and "10 days, 1 paired runs, 70-point retention step." in ran_["notes"][0], f"a line for each preset in the fork's words ({ran_['notes'][:1]})")
    check(ran_["lines"] and set(ran_["lines"]) == {"#1f77b4", "#ff7f0e"} and len(ran_["legend"]) == len(ran_["lines"]) and all(t.endswith("(run 1)") for t in ran_["legend"]) and any("(Fixed DR)" in t for t in ran_["legend"]) and any("(RWKV)" in t for t in ran_["legend"]), f"the fork's chart: FSRS in blue, RWKV in orange, labelled as the fork labels them ({ran_['legend']})")
    check(ran_["xTicks"][0] == "30%" and ran_["xTicks"][-1].endswith("%") and ran_["yTicks"] > 1 and ran_["hover"] >= 2 and ran_["matched"], f"axes in percent and the matched-memory help ({ran_['xTicks']})")
    check((ran_["savings"] and ran_["savings"][0].endswith(": RWKV time saving")) or ran_["noMatch"] == "No tested points matched in simulated memory.", f"the time saving at the same memory, or the fork's words where none matched ({ran_['savings'][:2]}, {ran_['noMatch']})")
    check(ran_["baseline"] and "Desired retention" in ran_["tooltip"] and "RWKV vs FSRS" in ran_["tooltip"], f"\"Memorized\" with the dashed line of no reviews, and the fork's tooltip ({ran_['tooltip'][:120]})")
    both_ = w_["both"]
    check(both_["runs"] == 2 and not both_["alerts"] and both_["graphLabel"] == "Answer model for graph" and both_["minimumShown"] and both_["answerNote"], f"\"Compare both answer models\": a second run ({both_['seconds']:.1f} s; {both_['alerts']})")
    check(both_["agreementTitle"] == "Scheduler agreement on net efficiency" and both_["agreementHead"][0] == "Requested retention" and both_["agreementRows"] and both_["agreementRows"][0].startswith("Run 2: ") and both_["agreementRows"][0].endswith(", 10 days"), f"the fork's agreement table ({both_['agreementHead']}, {both_['agreementRows'][:1]})")
    check(any(cell in (both_["agreementCell"] or "") for cell in ("FSRS scheduler higher", "RWKV scheduler higher", "Mixed / tied", "Unavailable")) and "FSRS answers" in both_["agreementCell"] and "both answer models" in both_["notes"][-1], f"its cells in the fork's words ({both_['agreementCell']})")
    cleared_ = both_["cleared"]
    check(cleared_["runs"] == 1 and not cleared_["agreement"] and cleared_["legend"] == ran_["legend"], "\"Clear Last Simulation\" takes the last run away")
    long_ = w_["long"]
    check(long_["progressShown"] and long_["progressText"].startswith("RWKV workload: ") and long_["cancel"] == "Cancel", f"a long comparison shows its progress, with Cancel beside it ({long_['progressText']})")
    check(long_["stoppedIn"] < 3 and not long_["processing"] and not long_["alerts"] and long_["runs"] == long_["before"], f"Cancel stops it within 3 s, without a message, and adds nothing ({long_['stoppedIn']:.2f} s)")
    check(w_["ticks"] > 10 and w_["longest_gap"] is not None and w_["longest_gap"] < 1.5, f"Anki's window goes on meanwhile ({w_['ticks']} timer ticks, the longest gap {w_['longest_gap']} s)")
    save_ = w_["save"]
    check(save_["after"]["newPerDay"] == "7" and save_["after"]["reviewsPerDay"] == str(save_["reviews"]) and save_["saved"].get("newPerDay") and save_["saved"].get("reviewsPerDay"), f"\"Save Changes to Preset\": the page's own fields take the simulator's values ({save_['before']} → {save_['after']}; {save_['saved']})")
    check(all(save_["saved"].values()) and save_["order"][0] != save_["order"][1] and save_["leech"][0] != save_["leech"][1], f"its lists too: the review order and the leech action ({save_['order']}, {save_['leech']}; {save_['saved']})")
    check(save_["restored"] == save_["before"] and save_["order"][2] == save_["order"][0] and save_["leech"][2] == save_["leech"][0] and save_["closed"], "and back again")
    check(w_["untouched"] and w_["session"] and not w_["state_files"] and w_["engine_left"] is False and not w_["errors"], f"nothing written, the model left running, no copied state or engine left ({w_['errors']}, {w_['state_files']})")
    print(f"the comparison in the deck options: {ran_['seconds']:.1f} s (20 cards, 10 days, 2 retentions), {both_['seconds']:.1f} s with both answer models; Cancel {long_['stoppedIn']:.2f} s")

    # the first start: no window where no preset needs a change; for one that does, the
    # window lists it, does not hold Anki, and its button changes it, once
    first = events["first_run"]
    check(first["at_start"] == {"kept": True, "shown": 0}, f"the first start in the profile: nothing to change, no window, kept as done ({first['at_start']})")
    box_ = first["box"]
    check(box_ is not None and box_["title"] == "RWKV review: recommended settings" and box_["buttons"] == ["Turn them on", "Not now"] and box_["default"] == "Turn them on" and "First start: learning steps, relearning steps, review order" in box_["text"] and not first["modal"], f"a preset with steps and another order: the window names it, with the button to change it, and does not hold Anki ({box_})")
    check(first["sequential"] == [False, True], f"state-build prompt waits until the recommended-settings window closes ({first['sequential']})")
    check(first["changed"][:3] == [[], [], 7] and first["changed"][3].get("rwkv_review_instant_order_enabled") is True, f"the button: no steps, ascending retrievability ({first['changed']})")
    check(bool(first["backup_before"]) and first["restore_ui"][0] is True and first["restore_ui"][1] == "Restore previous settings" and "First start" in first["restore_ui"][2] and first["restore_ui"][3] is True, f"previous settings are saved and can be restored from the add-on's window ({first['restore_ui']})")
    check(first["restored"][:3] == [[1.0, 10.0], [10.0], 0] and first["restored"][3].get("rwkv_review_instant_order_enabled") is True and not first["backup_after"], f"restoring puts the original steps and review order back and clears the backup ({first['restored']}, {first['backup_after']})")
    check(not first["again"] and first["kept"] is True, "not shown again in the profile")

    # Preferences → Review: the card's recall on the question and the answer
    recall = events["recall"]
    check(recall["want"] is not None and recall["want"].startswith("R ") and recall["want"].endswith("%"), f"the model's recall of the card on screen ({recall['want']})")
    check(recall["question"] == recall["want"] and recall["answer"] == recall["want"] and recall["same_card"], f"shown on the question and on the answer when asked for ({recall})")
    check(recall["off"] is None, "and not when not")

    # (R4) a daily limit below what is due: actual due total N by default, or M (/N) when split preference is enabled
    limited = events["limits"]
    listed, shown = limited["deck_list"], limited["reviewer"]
    total = limited["uncapped"]
    check(limited["queued"] == 1 and limited["shown"] == [1, total] and total > 1, f"one review left today: the queue holds 1, with uncapped total {total} ({limited['shown']}, {limited['queued']})")
    check(listed["count"] == str(total) and listed["limit"] is None and listed["cell"] == str(total) and f"{total} review cards are due" in (listed["countTitle"] or ""), f"default deck list shows actual due total {total} with tooltip ({listed})")
    check(shown["count"].strip() == str(total) and shown["limit"] == "" and f"{total} review cards are due" in (shown["countTitle"] or ""), f"default reviewer shows actual due total {total} with tooltip ({shown})")
    live_ = limited["live"] or {}
    check(live_.get("count") is not None and live_["count"].strip() == str(limited["live_uncapped"]) and live_.get("limit") == "" and limited["same_card"] and limited["kept"] == limited["live_expected"], f"every card predicted again behind the card on screen: actual review count drawn again, queue cap kept ({live_}, {limited['live_expected']}, {limited['live_uncapped']}, {limited['kept']})")
    split_list, split_rev = limited["split_deck_list"], limited["split_reviewer"]
    check(split_list["count"] == "1" and split_list["limit"] == f" (/{total})" and split_list["cell"] == f"1 (/{total})" and f"{total} review cards are due" in (split_list["title"] or ""), f"with split preference on, deck list shows 1 (/{total}) ({split_list})")
    check(split_rev["count"].strip() == "1" and split_rev["limit"] == f" (/{total})" and f"{total} review cards are due" in (split_rev["title"] or ""), f"and reviewer shows 1 (/{total}) ({split_rev})")

    # the calibration window, with FSRS beside the model
    # (D2) no saved state at the next start: asked again, and answered with the button Enter chooses
    # (WP9) the stored predictions, the calls for other add-ons, the fork's two series in the statistics
    api = events["stats_api"]
    check(api["registered"] and len(api["names"]) == 6 and len(api["collection_methods"]) == 6 and api["backend_call"], f"(A5, A1, A2) aqt.rwkv_scheduler, the fork's Collection methods and its calibration call are there ({api['names']}, {api['collection_methods']})")
    check(api["path"].endswith(os.path.join("rwkv-state-cache", "collection.retrievability-cache.sqlite")) and api["seen_by_anki"] == api["rows"], f"(I11) the stored predictions beside the collection, attached to Anki's connection ({api['rows']} rows, {api['size']} bytes)")
    check(api["recorder"] and api["rwkv_review"] > 20 and not api["errors"], f"each answer in the reviewer stored the model's prediction before it, as the fork does (rwkv_review: {api['rwkv_review']} of {api['answered_today']} answers today; {api['errors']})")
    check(api["fsrs_review"] <= api["recorded"]["fsrs"] and (api["fsrs_review"] > 0 or api["with_state_cards"] == 0), f"and FSRS's recall at the answer where the card had a memory state (fsrs_review: {api['fsrs_review']}; cards with a state: {api['with_state_cards']})")
    graph = events["stats_graph"]
    first, ranged = graph["first"], graph["ranged"]
    check(first["script"] and first["copy"] and first["copyVisible"] and first["originalHidden"] and first["copyAfterOriginal"] and first["headings"] == 2, f"(I6) Statistics: the fork's Card Retrievability graph in place of Anki's, Anki's own hidden ({ {k: first[k] for k in ('copy', 'originalHidden', 'headings')} })")
    check([item["text"] for item in first["legend"]] == ["FSRS", "RWKV"] and [item["colour"] for item in first["legend"]] == ["rgb(47, 158, 68)", "rgb(214, 162, 29)"], f"with the fork's legend and colours ({first['legend']})")
    series = {name: [bar for bar in first["bars"] if bar["series"] == name] for name in ("fsrs", "rwkv")}
    totals = {name: sum(bar["count"] for bar in bars) for name, bars in series.items()}
    check(totals["fsrs"] == sum(first["fsrs"]["retrievability"].values()) and totals["rwkv"] == sum(first["rwkv"]["retrievability"].values()) > 100, f"two series over each other, every card counted ({totals})")
    check(len(series["rwkv"]) == len(series["fsrs"]) == 21 and all(bar["opacity"] == "0.65" for bar in first["bars"]) and [bar["from"] for bar in series["rwkv"][:3]] == [0, 5, 10], "in the fork's 5% steps (\"all\"), half see-through")
    check(first["xTicks"][0] == "0%" and first["xTicks"][-1] == "100%" and first["radios"] == 4 and first["zones"] > 0, f"Anki's axes, range buttons and clickable bars ({first['xTicks']})")
    labels = [row[0] for row in first["rows"]]
    check(len(labels) == 4 and labels[0].endswith("(FSRS):") and labels[2].endswith("(RWKV):") and first["rows"][2][1].endswith("%"), f"the table with each series' average and total knowledge, as the fork labels them ({first['rows']})")
    check(ranged["bars"] and ranged["bars"] != first["bars"] and sum(bar["count"] for bar in ranged["bars"] if bar["series"] == "rwkv") <= totals["rwkv"], "\"50%\": the graph drawn again for the middle half of the cards")
    again = events["second_prompt"]
    check(again["text"] == asked["text"] and again["default"] == "Build State + Calibration Data", "opened again without a saved state, the profile gets the question again")
    both = events["built_with_calibration"]
    check(both["built"] and both["model"] == "sm130io" and not both["declined"] and any(shown["label"].startswith("Building RWKV state cache") for shown in both["progress"]), f"\"Build State + Calibration Data\": the state is built ({both['model']})")
    shown = events["calibration"]
    check(not shown["failed"] and not shown["error"] and shown["reviews"] > 30_000, f"and the calibration window opens by itself and gets its result ({shown['failed'] or shown['error']}; {shown['seconds']} s)")
    check(shown["session"], "the model left running")
    check({"RWKV", "FSRS"} <= set(shown["told"]), f"and is told how far the work is ({shown['told']})")
    check(shown["ticks"] >= shown["seconds"] / 0.12 * 0.4, f"Anki's window is not held up meanwhile ({shown['ticks']} timer ticks in {shown['seconds']} s)")
    check(shown["both"] + sum(shown["left_out"]) == shown["reviews"] and 0 < shown["held_out"] < shown["both"], f"FSRS is scored on the reviews it predicts ({shown['both']}; held out {shown['held_out']})")
    check("FSRS held out" in shown["text"] and "Not like for like" not in shown["text"] and "Anki's default parameters" in shown["text"], "the window says which comparison is like for like, and what the presets' parameters are")
    check(shown["charts"] == 2 and shown["chart_shown"], "with both calibration curves drawn")
    check(shown["unchanged"], "and nothing written to the collection")
    stored_ = shown["stored"]
    check(stored_.get("rwkv", {}).get("rwkv_calibration_recompute/test_fold", 0) > 1000 and stored_.get("fsrs", {}).get("fsrs_calibration_recompute/validation_fold", 0) > 1000 and stored_.get("available"), f"(I11) \"+ Calibration Data\" stores the predictions as the fork's does: FSRS's held out, RWKV's in FSRS's folds ({stored_})")
    second = events["second_calibration"]
    check(second["settings_closed"] and second["opened"] == 1 and second["session"], "\"Calibration…\" in the add-on's window: a window of its own, the add-on's window closed")
    # Anki was closed while a second calibration was at work
    check("Window should have been closed" not in anki_log, "a calibration window closes with Anki")
    left = [name for name in os.listdir(temporary) if name.startswith("rwkv-calibration-")]
    check(not left, f"and leaves no folder of its own behind ({left})")
    print(f"Anki closed while calibrating: gone after {ended - report['closed_at']:.1f} s")

    session, patch = report["session"], report["patch"]
    check(session["failures"] == 0 and not session["engine_errors"] and session["status"] == "ready", f"no failures ({session['status']})")
    check(patch["refused"] == 0, "no answer was refused")
    waits = sorted(a["ms_since_answer"] for a in answers if a["ms_since_answer"] is not None and a["model"])
    print(f"answer to next question: median {waits[len(waits) // 2]} ms, slowest {waits[-1]} ms; start {ready['timings']['start']:.1f} s")
    tidy()
    print(f"ok: {checks} checks")


if __name__ == "__main__":
    main()

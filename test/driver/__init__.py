"""A second add-on, for the tests only: uses Anki's own windows as a person
would (deck list, overview, reviewer, undo, deck options) and writes down what
happened.

Does nothing unless RWKV_DRIVER_OUT is set.
"""

import json
import os
import random
import time
import traceback

from aqt import gui_hooks, mw
from aqt.qt import QTimer

OUT = os.environ.get("RWKV_DRIVER_OUT")
DECK = os.environ.get("RWKV_DRIVER_DECK", "Alpha")
PICTURES = os.environ.get("RWKV_DRIVER_PICTURES")
rng = random.Random(3)
if OUT:
    # Anki's startup update check opens a modal dialog when a newer patch release
    # exists, which gets deleted mid-wait when the headless test exits.
    import aqt.update

    aqt.update.check_for_update = lambda: None
if os.environ.get("RWKV_DRIVER_AS_ON_MACOS"):
    # Qt on macOS: a message box keeps no title (QMessageBox::setWindowTitle does
    # nothing there). To try on another system what the driver meets there.
    from aqt.qt import QMessageBox

    QMessageBox.setWindowTitle = lambda self, title: None
log = {"events": {}, "answers": [], "errors": [], "deck_lists": []}
state = {"phase": "wait_prompt", "t0": time.time(), "question": None, "answered_at": 0.0, "n": 0, "since": time.time(), "progress": []}


def addon():
    import rwkv_review

    return rwkv_review


def session_ready() -> bool:
    session = addon()._session
    return session is not None and session.ready


def event(name, **values):
    log["events"][name] = {"at": round(time.time() - state["t0"], 2), **values}


def revlog() -> int:
    return mw.col.db.scalar("select count() from revlog")


def go(phase: str) -> None:
    state["phase"] = phase
    state["since"] = time.time()


def on_deck_list(deck_browser, content) -> None:
    """The review count of every deck as the deck list is about to show it."""
    import re

    cells = {}
    for deck in mw.col.decks.all_names_and_ids():
        found = re.search(r"<tr class='[^']*' id='%d'.*?(?:<td align=end>.*?</td>){2}<td align=end>(.*?)</td>" % deck.id, content.tree, re.S)
        cells[deck.name] = re.sub(r"<[^>]+>", "", found.group(1)).strip() if found else None
    log["deck_lists"].append({"starting": addon()._pending is not None, "asking": addon()._asking is not None, "declined": addon()._declined, "ready": session_ready(), "cells": cells})


def prompt_box():
    """The add-on's question whether to build the state, if it is open. Found
    by its text: on macOS a message box has no title (Qt's
    QMessageBox::setWindowTitle does nothing there), and the one looked for
    was never found there."""
    from aqt.qt import QApplication, QMessageBox
    from rwkv_review import prompts

    for widget in QApplication.topLevelWidgets():
        if isinstance(widget, QMessageBox) and widget.isVisible() and widget.text() in (prompts.START, prompts.MODEL_CHANGED):
            return widget
    return None


def describe(box) -> dict:
    name = lambda button: button.text().replace("&", "")  # noqa: E731
    return {"title": box.windowTitle(), "text": box.text(), "buttons": [name(button) for button in box.buttons()], "default": name(box.defaultButton()), "modal": box.isModal()}


def press(box, label: str) -> None:
    next(button for button in box.buttons() if button.text().replace("&", "") == label).click()


def watch_progress() -> None:
    """What the window that says how far a build is shows, while it is there."""
    shown = addon()._progress
    if shown is not None:
        window = shown[1]
        entry = {"title": window.windowTitle(), "label": window.label.text(), "modal": window.isModal(), "visible": window.isVisible()}
        if not state["progress"] or state["progress"][-1] != entry:
            state["progress"].append(entry)


def take_progress() -> list:
    seen, state["progress"] = state["progress"], []
    return seen


def on_question(card) -> None:
    state["question"] = card.id
    if state.get("curve_review"):
        return  # (WP4's look at one card: not one of the answers counted above)
    session = addon()._session
    _, counts = mw.reviewer._v3.counts()
    log["answers"].append(
        {
            "n": state["n"],
            "card": card.id,
            "queue": int(mw.reviewer._v3.top_card().queue),
            # (the prediction the card was picked on: those at hand are made again behind it)
            "p": None if session is None else session.head_score[1] if session.head_score[0] == card.id else session.scores.get(card.id),
            "review_count": counts[2],
            "model": session is not None and session.ready,
            "ms_since_answer": round((time.time() - state["answered_at"]) * 1000) if state["answered_at"] else None,
        }
    )


def answer_question() -> None:
    entry = log["answers"][-1]
    mw.reviewer._showAnswer()
    mw.reviewer.card.timer_started -= rng.uniform(2.5, 9.0)  # as if looked at for some seconds
    p = entry["p"]
    ease = 3 if rng.random() < (p if p is not None else 0.9) else 1
    entry["ease"] = ease
    state["question"] = None
    state["n"] += 1
    state["answered_at"] = time.time()
    mw.reviewer._answerCard(ease)


def review_until(count: int, then: str) -> None:
    if state["n"] >= count:
        go(then)
    elif state["question"] is not None and mw.state == "review":
        answer_question()


OTHER = "Beta"  # a deck whose preset the fork never saw


def deck_options():
    from rwkv_review import deckoptions

    return deckoptions


def untouched():
    """Cards, notes and the review log, as far as a change would show."""
    return [mw.col.db.first("select count(), max(mod), sum(ivl), sum(due), sum(queue) from cards"), mw.col.db.first("select count(), max(mod) from notes"), mw.col.db.first("select count(), max(id) from revlog")]


def open_options(deck: str) -> None:
    from aqt.deckoptions import display_options_for_deck_id

    state["options"] = None
    deck_options().state.placement = ""
    display_options_for_deck_id(mw.col.decks.id_for_name(deck))


def options_ready() -> bool:
    """The page has loaded and the add-on has put its settings into it."""
    return state.get("options") is not None and bool(deck_options().state.placement) and time.time() - state["since"] > 1.0


def options_closed() -> bool:
    from aqt.deckoptions import DeckOptionsDialog

    return deck_options().state.closed and not isinstance(mw.app.activeModalWidget(), DeckOptionsDialog)


def in_page(script: str, then, tries: int = 60) -> None:
    """Runs a script in the deck options page; `then` gets what it leaves in window.rwkvDriver."""
    web = state["options"].web

    def got(value) -> None:
        try:
            if isinstance(value, str) and value.startswith("error"):
                raise RuntimeError(value)
            then(value)
        except Exception:
            log["errors"].append(traceback.format_exc())
            finish()

    def ask(tries: int = tries) -> None:
        web.evalWithCallback("window.rwkvDriver === undefined ? null : window.rwkvDriver", lambda value: got(value) if value is not None or tries == 0 else QTimer.singleShot(150, lambda: ask(tries - 1)))

    web.eval("window.rwkvDriver = undefined; (async () => {" + PAGE + script + "})().catch((e) => { window.rwkvDriver = 'error ' + e + e.stack; });")
    QTimer.singleShot(300, ask)


# What the driver does in the page, as a person would with mouse and keyboard.
PAGE = r"""
const $ = (id) => document.getElementById(id);
const text = (node) => (node ? node.innerText.replace(/\s+/g, " ").trim() : null);
const titles = (holder) => Array.from(holder.querySelectorAll(":scope > .item")).map((item) => text(item.querySelector(".setting-title"))).filter(Boolean);
const type = (id, value) => { const e = $(id); e.focus(); e.value = String(value); e.dispatchEvent(new Event("input", { bubbles: true })); e.dispatchEvent(new Event("change", { bubbles: true })); e.blur(); };
const shown = (node) => !!node && node.getClientRects().length > 0;
const column = document.querySelector(".deck-options-page .container-columns > div");
const sections = Array.from(column.children);
const slot = (section) => section.querySelector(".dynamically-slottable");
const wait = (ms) => new Promise((done) => setTimeout(done, ms));
const preset = async (name) => {
    // the page's own list of presets
    const list = document.querySelector(".button-bar .select-container");
    if (list.getAttribute("aria-expanded") !== "true") {
        list.click();
        await wait(300);
    }
    Array.from(document.querySelectorAll("#popover [role=option]")).find((option) => option.innerText.trim().startsWith(name + " (")).click();
    await wait(300);
    return text(list.querySelector(".label")).split(" (")[0];
};
const choice = (name) => Array.from(document.querySelectorAll(`input[name=${name}]`)).map((e) => [text(e.parentElement), e.checked]);
// the fork's help window: what it shows of the entry chosen, and closing it
const helpShown = () => { const modal = document.querySelector(".modal.show"); return modal ? text(modal.querySelector(".carousel-item.active")) : null; };
const helpClose = async () => { for (const modal of document.querySelectorAll(".modal.show")) { (modal.querySelector(".modal-footer .btn") || modal.querySelector(".btn-close")).click(); } await wait(600); };
"""
LOOK = r"""
const seen = {
    placement: window.rwkvReviewDeckOptionsPlacement,
    sections: sections.map((section) => text(section.querySelector("h1"))),
    limits: titles(slot(sections[0])),
    lapses: titles(slot(sections[2])),
    fsrs: Array.from(slot(sections[4]).children).slice(0, 3).map((item) => text(item.querySelector(".setting-title"))),
    scheduler: text($("rwkv-review-scheduler")),
    schedulers: choice("rwkv-review-scheduler"),
    fallbacks: choice("rwkv-due-date-scheduler"),
    rwkv: text($("rwkv-section")),
    global: ["rwkv-allow-same-day", "rwkv-skip-queues"].map((id) => { const icon = $(id).closest(".item").querySelector(".inline-icon"); return icon ? icon.title : null; }),
    values: [$("rwkv-minimum-reviews").value, $("rwkv-repeat-reviews").value, $("rwkv-repeat-seconds").value, $("rwkv-same-day-limit").checked, $("rwkv-allow-same-day").checked, $("rwkv-skip-queues").checked, $("rwkv-respect-subdeck-minimums").checked],
    units: Array.from(document.querySelectorAll(".rwkv-repeat-unit")).map(text),
    order: titles(slot(sections[3])),
    advanced: {
        open: $("rwkv-advanced").open,
        inSection: $("rwkv-section").contains($("rwkv-advanced")),
        summary: text($("rwkv-advanced").querySelector("summary")),
        heading: $("rwkv-advanced").querySelector("h2").textContent,
        titles: Array.from($("rwkv-advanced").querySelectorAll(".setting-title")).map((t) => t.textContent.replace(/\s+/g, " ").trim()),
    },
    advancedValues: [$("rwkv-precompute-next-card").checked, $("rwkv-candidate-refresh").checked, $("rwkv-refresh-interval").value, $("rwkv-intraday-learning-mix").value],
    mixChoices: Array.from($("rwkv-intraday-learning-mix").options).map((o) => o.textContent),
    maintenance: (() => { const b = $("rwkv-build-cache"); const h = b.parentElement.previousElementSibling; return [h.textContent, b.textContent, b.title, b.className, $("rwkv-section").contains(b), !!$("rwkv-advanced").contains(b)]; })(),
};
// (F14) Easy Days, the second column's fifth section; (F11) the end of Lapses
const second = Array.from(document.querySelectorAll(".deck-options-page .container-columns > div")[1].children);
const easySection = second.find((section) => text(section.querySelector("h1")) === "Easy Days");
const young = () => $("rwkv-leech-only-if-young");
seen.easy = [titles(slot(easySection))[0], (() => { const icon = $("rwkv-load-balancer").closest(".item").querySelector(".inline-icon"); return icon ? icon.title : null; })(), $("rwkv-load-balancer").checked, slot(easySection).firstElementChild === $("rwkv-load-balancer").closest(".item")];
seen.leech = [titles(slot(sections[2])).slice(-3), shown(young()), young().checked];
"""
# "Model size" as the fork's page shows it: read once "Advanced" is open
MODEL = r"""
const plain = (node) => (node ? node.textContent.replace(/\s+/g, " ").trim() : null);
const modelCards = () => Array.from(document.querySelectorAll("#rwkv-model .rwkv-model-size")).filter(shown).map((box) => ({
    size: box.dataset.size,
    selected: box.classList.contains("selected"),
    checked: box.querySelector("input").checked,
    lines: Array.from(box.querySelectorAll(".rwkv-size-label, .rwkv-default-badge, .rwkv-per-card, .rwkv-state-size, .rwkv-stat-caption, .rwkv-loss-row, .rwkv-rebuild-baseline, .rwkv-rebuild-saving")).map((node) => node.classList.contains("rwkv-loss-row") ? Array.from(node.children).map(plain).join(": ") : plain(node)),
}));
const model = () => ({
    aria: $("rwkv-model").getAttribute("aria-label"),
    place: Array.from($("rwkv-advanced").children).map((node) => node.tagName === "SECTION" ? "model" : node.tagName === "H2" ? plain(node) : node.tagName === "SUMMARY" ? "summary" : "row"),
    heading: Array.from($("rwkv-model").querySelector(".rwkv-model-heading").children).map(plain),
    cards: modelCards(),
    columns: getComputedStyle($("rwkv-model").querySelector(".rwkv-model-sizes")).gridTemplateColumns.split(" ").length,
    legend: plain($("rwkv-model").querySelector(".rwkv-model-legend")),
    about: [plain($("rwkv-model-estimates-help").querySelector("summary")), $("rwkv-model-estimates-help").open, $("rwkv-model-estimates-help").querySelectorAll("p").length, Array.from($("rwkv-model-estimates-help").querySelectorAll("a")).map((a) => a.textContent)],
    single: [plain($("rwkv-model").querySelector(".rwkv-single-model-label")), $("rwkv-single-model").checked, shown($("rwkv-single-model")), plain($("rwkv-model").querySelector(".rwkv-model-sharing p"))],
    scope: plain($("rwkv-model").querySelector(".rwkv-model-profile-scope")),
});
"""
CHANGE = r"""
type("rwkv-minimum-reviews", 7);
type("rwkv-repeat-reviews", 3);
type("rwkv-repeat-seconds", 45);
$("rwkv-same-day-limit").click();
$("rwkv-allow-same-day").click();
$("rwkv-skip-queues").click();
$("rwkv-respect-subdeck-minimums").click();
$("rwkv-apply-to-subdecks").click();
// the fork's "Advanced": opened, then changed
$("rwkv-advanced").querySelector("summary").click();
await wait(200);
seen.advancedOpened = [$("rwkv-advanced").open, shown($("rwkv-refresh-interval"))];
// the fork's "Model size": what it shows, then another size chosen and "Use one model for RWKV" tried
seen.model = model();
document.querySelector("input[name=rwkv-model-size][value=legacy]").click();
$("rwkv-single-model").click();
seen.modelBig = [modelCards().map((card) => [card.size, card.selected, card.checked]), $("rwkv-single-model").checked, plain($("rwkv-model-layout"))];
$("rwkv-single-model").click();
document.querySelector("input[name=rwkv-model-size][value=tiny]").click();
seen.modelTiny = [modelCards().map((card) => [card.size, card.selected, card.checked]), $("rwkv-single-model").checked];
$("rwkv-precompute-next-card").click();
$("rwkv-candidate-refresh").click();
type("rwkv-refresh-interval", 3);
const mix = $("rwkv-intraday-learning-mix");
mix.value = "2";
mix.dispatchEvent(new Event("change", { bubbles: true }));
seen.advancedChanged = [$("rwkv-precompute-next-card").checked, $("rwkv-candidate-refresh").checked, $("rwkv-refresh-interval").value, $("rwkv-intraday-learning-mix").value];
mix.closest(".item").querySelector(".setting-title").click();
await wait(600);
seen.mixHelp = helpShown();
await helpClose();
// "Leech action" set to suspend: "Only mark if young again" shows, and is turned on; the load balancer off
const action = Array.from(slot(sections[2]).querySelectorAll(":scope > .item")).find((item) => text(item.querySelector(".setting-title")) === "Leech action");
action.querySelector(".select-container").click();
await wait(300);
Array.from(document.querySelectorAll("#popover [role=option]")).find((option) => option.innerText.trim() === "Suspend Card").click();
await wait(400);
seen.leechShown = [text(action.querySelector(".select-container .label")), shown(young())];
young().click();
$("rwkv-load-balancer").click();
young().closest(".item").querySelector(".setting-title").click();
await wait(600);
seen.leechHelp = helpShown();
await helpClose();
seen.leechChanged = [young().checked, $("rwkv-load-balancer").checked];
// the help of a setting: the fork's help window
const title = $("rwkv-minimum-reviews").closest(".item").querySelector(".setting-title");
title.click();
await wait(600);
seen.help = helpShown();
await helpClose();
seen.changed = [$("rwkv-minimum-reviews").value, $("rwkv-repeat-reviews").value, $("rwkv-repeat-seconds").value, $("rwkv-same-day-limit").checked, $("rwkv-allow-same-day").checked, $("rwkv-skip-queues").checked, $("rwkv-respect-subdeck-minimums").checked];
// each preset has its own: one with RWKV-Instant off, one the fork never saw (changed too), and back
const state = () => [choice("rwkv-review-scheduler").map((c) => c[1]), shown($("rwkv-section").querySelector("h1")), shown($("rwkv-same-day-limit")), $("rwkv-minimum-reviews").value, $("rwkv-repeat-seconds").value, $("rwkv-same-day-limit").checked, $("rwkv-skip-queues").checked];
seen.presets = [[await preset("off"), state()], [await preset("with steps"), state()]];
type("rwkv-minimum-reviews", 4);
seen.presets.push([await preset("no steps"), state()]);
window.rwkvDriver = seen;
"""
LOOK_ADDONS = r"""
const holder = $("rwkv-section");
const seen = {
    placement: window.rwkvReviewDeckOptionsPlacement,
    section: text(holder.closest(".container").querySelector("h1")),
    sections: sections.map((section) => text(section.querySelector("h1"))),
    schedulers: choice("rwkv-review-scheduler"),
    values: [$("rwkv-minimum-reviews").value, $("rwkv-repeat-reviews").value, $("rwkv-repeat-seconds").value],
    shown: [shown($("rwkv-minimum-reviews")), shown($("rwkv-skip-queues")), shown($("rwkv-review-scheduler-label"))],
    // a preset the fork saved with "Only mark if young again" on in its own field
    young: [$("rwkv-leech-only-if-young").checked, holder.contains($("rwkv-load-balancer"))],
};
// a preset the fork never saw is FSRS: RWKV-Instant is turned on here
document.querySelector("input[name=rwkv-review-scheduler][value=rwkv-instant]").click();
seen.on = [choice("rwkv-review-scheduler"), shown($("rwkv-minimum-reviews")), shown($("rwkv-skip-queues"))];
seen.labels = text(holder);
seen.inside = [holder.contains($("rwkv-build-cache")), holder.contains($("rwkv-model")), shown($("rwkv-build-cache")), document.querySelector("input[name=rwkv-model-size]:checked").value];
window.rwkvDriver = seen;
"""
TURN_OFF = r"""
const seen = { before: [choice("rwkv-review-scheduler"), shown($("rwkv-minimum-reviews")), $("rwkv-minimum-reviews").value] };
// this preset: FSRS instead of RWKV-Instant
document.querySelector("input[name=rwkv-review-scheduler][value=fsrs]").click();
seen.after = [choice("rwkv-review-scheduler"), shown($("rwkv-minimum-reviews")), shown($("rwkv-skip-queues")), shown($("rwkv-review-scheduler-label"))];
window.rwkvDriver = seen;
"""
BUILD_CACHE = r"""
const button = $("rwkv-build-cache");
window.rwkvDriver = { button: [button.textContent, button.title, shown(button)], heading: button.parentElement.previousElementSibling.textContent };
"""
CURVE_ON = r"""
// (WP4) this preset: RWKV-Curve as its scheduler
const seen = { before: choice("rwkv-review-scheduler") };
document.querySelector("input[name=rwkv-review-scheduler][value=rwkv-curve]").click();
await wait(300);
const enforce = $("rwkv-enforce-grade-order");
seen.schedulers = choice("rwkv-review-scheduler");
seen.shown = [shown($("rwkv-section")), shown($("rwkv-curve-heading")), shown($("rwkv-minimum-reviews")), shown($("rwkv-due-date-scheduler")), shown(enforce)];
seen.heading = text($("rwkv-curve-heading"));
seen.description = text(document.querySelector(".rwkv-curve-description"));
seen.enforce = [text(enforce.closest(".item").querySelector(".setting-title")), enforce.checked];
seen.order = Array.from($("rwkv-section").querySelectorAll("h2")).filter(shown).map(text);
enforce.closest(".item").querySelector(".setting-title").click();
await wait(600);
seen.help = helpShown();
await helpClose();
enforce.click();
seen.after = enforce.checked;
// back to RWKV-Instant: RWKV-Curve stays as its fallback; and back again
document.querySelector("input[name=rwkv-review-scheduler][value=rwkv-instant]").click();
await wait(200);
seen.fallback = [choice("rwkv-due-date-scheduler"), shown($("rwkv-curve-heading")), shown($("rwkv-minimum-reviews"))];
document.querySelector("input[name=rwkv-review-scheduler][value=rwkv-curve]").click();
await wait(200);
seen.again = choice("rwkv-review-scheduler");
window.rwkvDriver = seen;
"""
DISCARD = r"""
const before = [$("rwkv-allow-same-day").checked, $("rwkv-skip-queues").checked, $("rwkv-minimum-reviews").value];
$("rwkv-allow-same-day").click();
$("rwkv-skip-queues").click();
window.rwkvDriver = { before, after: [$("rwkv-allow-same-day").checked, $("rwkv-skip-queues").checked] };
"""

# (WP11) the fork's FSRS tools: what they show, and a person's use of them
FSRS_TOOLS = r"""
const young = () => $("rwkv-leech-only-if-young");
const alerts = [];
window.alert.page = (message) => alerts.push(String(message));
const seen = {};
const fsrsSection = sections[4];
const fsrsSlot = slot(fsrsSection);
const until = async (test, ms = 60000) => { const end = Date.now() + ms; while (!test() && Date.now() < end) { await wait(150); } return test(); };
const table = () => Array.from($("rwkv-new-card-intervals").querySelectorAll("tr")).map((row) => Array.from(row.children).map(text));
seen.table = [shown($("rwkv-new-card-intervals")), text($("rwkv-new-card-intervals").querySelector(".rwkv-interval-preview-title")), table()];
const params = fsrsSection.querySelector("textarea");
seen.tablePlace = $("rwkv-new-card-intervals").nextElementSibling === params.closest(".ms-1");
const header = fsrsSection.querySelector(".position-relative");
seen.apply = [text($("rwkv-apply-schedule")), $("rwkv-apply-schedule").previousElementSibling === header.querySelector("h1"), !!$("rwkv-apply-schedule").querySelector("svg")];
const pageSearch = Array.from(fsrsSection.querySelectorAll("input[type=text]")).find((input) => input !== $("rwkv-evaluation-search") && (input.placeholder || "").startsWith("preset:"));
const box = pageSearch.closest(".config-input");
seen.searches = [text(box.previousElementSibling), text(box.nextElementSibling), box.nextElementSibling.nextElementSibling.contains($("rwkv-evaluation-search")), $("rwkv-evaluation-search").placeholder === pageSearch.placeholder, $("rwkv-evaluation-search").value];
const optimize = Array.from(fsrsSection.querySelectorAll("button.btn")).find((button) => button.textContent.trim() === "Optimize Current Preset");
seen.health = [text($("rwkv-check-health")), optimize.nextElementSibling === $("rwkv-check-health"), $("rwkv-check-health").className === optimize.className];
const advanced = Array.from(document.querySelectorAll(".deck-options-page .container-columns > div")[1].children).find((section) => text(section.querySelector("h1")) === "Advanced");
const pageMaximum = advanced.querySelector(".spin-box input");
seen.maximum = [$("rwkv-maximum-interval").value, shown(pageMaximum), pageMaximum.value, titles(slot(advanced))[0]];
// (O2) help: the fork's windows
const modalShown = () => Array.from(document.querySelectorAll(".modal.show"));
const look = () => modalShown().map((modal) => ({ title: text(modal.querySelector(".modal-title")), entries: Array.from(modal.querySelectorAll("nav li button")).filter(shown).map(text), active: text(modal.querySelector(".carousel-item.active h2")), body: text(modal.querySelector(".carousel-item.active")), chosen: Array.from(modal.querySelectorAll("nav li button.active")).map(text) }));
const closeAll = async () => { for (const modal of modalShown()) { (modal.querySelector(".modal-footer .btn") || modal.querySelector(".btn-close")).click(); } await wait(600); };
seen.help = {};
$("rwkv-same-day-limit").closest(".item").querySelector(".setting-title").click();
await wait(700);
seen.help.limits = look();
await closeAll();
$("rwkv-review-scheduler").querySelector(".rwkv-scheduler-help").click();
await wait(700);
seen.help.scheduler = look();
// the page's own entry, chosen in the same window, then the add-on's again
const fsrsModal = modalShown()[0];
Array.from(fsrsModal.querySelectorAll("nav li button")).find((button) => text(button) === "Desired retention").click();
await wait(900);
seen.help.pageEntry = look();
Array.from(fsrsModal.querySelectorAll("nav li button")).find((button) => text(button) === "Fallback").click();
await wait(300);
seen.help.back = look();
await closeAll();
seen.help.questionMarks = Array.from(fsrsSection.querySelectorAll(".rwkv-scheduler-help")).map((button) => button.getAttribute("aria-label"));
$("rwkv-section").querySelector(".help-badge button").click();
await wait(500);
seen.help.rwkv = look();
await closeAll();
$("rwkv-repeat-spacing").querySelector(".setting-title").click();
await wait(500);
seen.help.spacing = look();
await closeAll();
$("rwkv-load-balancer").closest(".item").querySelector(".setting-title").click();
await wait(500);
seen.help.easy = look();
await closeAll();
young().closest(".item").querySelector(".setting-title").click();
await wait(700);
seen.help.lapses = look();
await closeAll();
seen.help.after = modalShown().length;
// (O21) the evaluation search, (F12) the maximum interval as text
type("rwkv-evaluation-search", "deck:Alpha");
const maximum = $("rwkv-maximum-interval");
maximum.value = "2y";
maximum.dispatchEvent(new Event("change", { bubbles: true }));
await wait(500);
seen.maximumChanged = [maximum.value, pageMaximum.value];
maximum.value = "nonsense";
maximum.dispatchEvent(new Event("change", { bubbles: true }));
await wait(300);
seen.maximumRefused = [maximum.value, pageMaximum.value];
// (O18) another desired retention: the table follows; and back
const retention = Array.from(fsrsSection.querySelectorAll(".spin-box input")).find((input) => !input.closest(".modal"));
const before = retention.value;
retention.value = "85";
retention.dispatchEvent(new Event("change", { bubbles: true }));
await until(() => text($("rwkv-new-card-intervals").querySelector("thead")).includes("85.00%"), 5000);
seen.otherRetention = table();
retention.value = before;
retention.dispatchEvent(new Event("change", { bubbles: true }));
await until(() => text($("rwkv-new-card-intervals").querySelector("thead")).includes("Selected DR (90.00%)"), 5000);
// (O19) Optimize, as the page has it; the fork's result; "Keep Current"
seen.optimizations = [];
for (const choice of ["keep", "decay-use", "again"]) {
    const result = $("rwkv-optimization-result");
    const asked = alerts.length;
    optimize.click();
    await until(() => !!$("rwkv-optimization-result") || alerts.length > asked && optimize.textContent.trim() === "Optimize Current Preset");
    await wait(400);
    const popup = $("rwkv-optimization-result");
    const entry = { choice, popup: popup ? text(popup) : null, alerts: alerts.slice(asked), params: params.value, comparison: popup ? window.rwkvReviewFsrsLast : null };
    if (popup && choice === "keep") {
        $("rwkv-keep-current").click();
    } else if (popup) {
        $("rwkv-decay-table").click();
        await until(() => !$("rwkv-decay-table").disabled && popup.querySelectorAll("table").length > 1);
        entry.decay = Array.from(popup.querySelectorAll("table")[1].querySelectorAll("tbody tr")).map((row) => Array.from(row.children).map(text));
        $("rwkv-use-optimized").click();
    }
    await wait(500);
    entry.after = [params.value, !!$("rwkv-optimization-result")];
    seen.optimizations.push(entry);
}
// "Check Health"
const asked = alerts.length;
$("rwkv-check-health").click();
await until(() => alerts.length > asked);
seen.checkHealth = alerts.slice(asked);
seen.search = [$("rwkv-evaluation-search").value, pageSearch.value || pageSearch.placeholder];
window.rwkvDriver = seen;
"""
FSRS_APPLY = r"""
const seen = {};
$("rwkv-apply-schedule").click();
await wait(500);
const modal = $("rwkv-apply-schedule-modal");
const boxes = Array.from(modal.querySelectorAll("input[type=checkbox]"));
seen.modal = [shown(modal), text(modal.querySelector(".modal-title")), text(modal.querySelector(".modal-body p")), Array.from(modal.querySelectorAll(".rwkv-copy-option")).map((option) => [text(option.querySelector("label")), text(option.querySelector("p"))]), boxes.map((box) => box.checked), Array.from(modal.querySelectorAll(".modal-footer button")).map(text)];
for (const box of boxes) { box.click(); }
seen.noneChosen = $("rwkv-apply-schedule-apply").disabled;
for (const box of boxes) { box.click(); }
seen.allChosen = !$("rwkv-apply-schedule-apply").disabled;
$("rwkv-apply-schedule-apply").click();
await wait(500);
seen.closed = !shown(modal);
// closing the window now asks, as for any change not saved; "no" keeps it open
const asked = [];
const pageConfirm = window.confirm;
window.confirm = (message) => { asked.push(String(message)); return false; };
await globalThis.anki.deckOptionsPendingChanges();
window.confirm = pageConfirm;
seen.asked = asked;
// "Save to All Subdecks", from the menu beside Save
document.querySelector(".button-bar button.icon-button.chevron").click();
await wait(400);
const item = Array.from(document.querySelectorAll(".dropdown-item, button")).find((node) => text(node) === "Save to All Subdecks");
seen.item = !!item;
window.rwkvDriver = seen;
setTimeout(() => item.click(), 400);
"""


def fsrs_health_reference(seen) -> None:
    """Anki's own figures for what the page showed: the comparison and "Check Health"."""
    from anki import scheduler_pb2

    col = mw.col
    did = mw.col.decks.id_for_name(DECK)
    conf = col.decks.config_dict_for_deck_id(did)
    steps = sum(1 for total in __import__("itertools").accumulate(conf["lapse"]["delays"]) if total < 1440)
    health = col._backend.evaluate_params(search="deck:Alpha", ignore_revlogs_before_ms=0, num_of_relearning_steps=steps)
    reference = {"health": f"Log loss: {health.log_loss:.4f}, RMSE(bins): {health.rmse_bins * 100:.2f}%."}
    first = next((entry for entry in seen["optimizations"] if entry["comparison"]), None)
    if first:
        scores = []
        for params in ([], first["comparison"]["optimizedParams"]):
            reply = col._backend.evaluate_params_legacy(params=params, search="deck:Alpha", ignore_revlogs_before_ms=0)
            scores.append([round(reply.log_loss, 4), round(reply.rmse_bins, 4)])
        optimised = col._backend.compute_fsrs_params(search=f'preset:"{conf["name"]}" -is:suspended', current_params=[], ignore_revlogs_before_ms=0, num_of_relearning_steps=steps, health_check=False)
        reference.update(scores=scores, optimised=[round(x, 4) for x in optimised.params])
    event("fsrs_reference", **reference)


def calibration_windows() -> list:
    from rwkv_review.calibration_window import CalibrationWindow

    return [window for window in mw.findChildren(CalibrationWindow) if window.isVisible()]


def picture(name: str) -> None:
    """A picture of the deck options window, where RWKV_DRIVER_PICTURES names a folder."""
    os.makedirs(PICTURES, exist_ok=True)
    state["options"].grab().save(os.path.join(PICTURES, name + ".png"))


def save_options(then: str) -> None:
    """The page's own Save button. Anki closes the window when it has saved."""
    state["options"].web.eval('document.querySelector(".button-bar button.primary").click();')
    go(then)


CARD_INFO_LOOK = "window.rwkvFukibiCardInfo ? JSON.stringify(window.rwkvFukibiCardInfo.rows()) : null"


def scheduling():
    """What Card Info must leave as it is (stock Anki's own Card Info may note
    a card's time of last review in its data, so not that)."""
    return [mw.col.db.first("select count(), sum(ivl), sum(due), sum(queue), sum(type), sum(lapses), sum(reps) from cards"), mw.col.db.first("select count(), max(mod) from notes"), mw.col.db.first("select count(), max(id) from revlog")]


def look_at_card_info(name: str, web) -> None:
    """What the Card Info page shows now, into state["card_info_seen"][name]."""
    web.evalWithCallback(CARD_INFO_LOOK, lambda value: state["card_info_seen"].__setitem__(name, json.loads(value) if value else None))


def card_info_table(name: str, card_id: int, rows: bool = True):
    """The table shown for the card, once the add-on's rows are in it
    (`rows`: RWKV rows are expected; else the add-on has been told of the card)."""
    for table in state["card_info_seen"].get(name) or []:
        if table["card"] == str(card_id) and table["known"] and (not rows or any(label == "RWKV computed R" for label, _ in table["rows"])):
            return table
    return None


def card_info_report(ci, names) -> dict:
    """What the page showed for each card, what the add-on worked out for it,
    and the engine's recall for the card now."""
    from rwkv_review import cardinfo

    session = addon()._session
    now = int(time.time() * 1000)
    out = {}
    for name in names:
        cid = ci[name]
        kept = cardinfo.kept.get(cid)
        card = mw.col.get_card(cid)
        conf = mw.col.decks.config_dict_for_deck_id(card.odid or card.did)
        asked = cardinfo.card_input(card, conf, cardinfo.state_kind(mw.col._backend.get_scheduling_states(cid), card.type))
        out[name] = {
            "card": cid,
            "table": ci["found"][name]["table"],
            "seconds": ci["found"][name]["after"],
            "kept": kept[2] if kept else None,
            "recall": session.engine.query([asked], kept[2]["t"] if kept else now).get(cid),  # at the time the rows were worked out
        }
    return {"cards": out, "timings": [round(t * 1000, 1) for t in cardinfo.timings], "labels": {"retrievability": aqt_tr().card_stats_fsrs_retrievability(), "preset": aqt_tr().card_stats_preset(), "card_id": aqt_tr().card_stats_card_id()}}


def aqt_tr():
    from aqt.utils import tr

    return tr


def step() -> None:
    phase = state["phase"]
    if time.time() - state["since"] > 150:
        from aqt.qt import QApplication, QMessageBox
        boxes = [w.text() for w in QApplication.topLevelWidgets() if isinstance(w, QMessageBox) and w.isVisible()]
        session = addon()._session
        from aqt.utils import current_window

        about = {"state": mw.state, "modal": type(mw.app.activeModalWidget()).__name__, "focus": type(current_window()).__name__, "pending": addon()._pending is not None, "declined": addon()._declined, "session": None if session is None else [session.status, session.ready, session.last_error, session.timings.get("rollbacks")]}
        raise RuntimeError(f"stuck in phase {phase}; message boxes: {boxes}; {about}; deck options: {vars(deck_options().state)}")
    watch_progress()
    if phase.startswith("searches_"):  # (WP8) searches_phases.py
        import sys

        from . import searches_phases

        if searches_phases.step(sys.modules[__name__], phase):
            QTimer.singleShot(120, tick)
            return
    if phase.startswith("reschedule_"):  # (WP6) reschedule_phases.py
        import sys

        from . import reschedule_phases

        if reschedule_phases.step(sys.modules[__name__], phase):
            QTimer.singleShot(120, tick)
            return
    if phase.startswith("workload_"):  # (WP10) workload_phases.py
        import sys

        from . import workload_phases

        if workload_phases.step(sys.modules[__name__], phase):
            QTimer.singleShot(120, tick)
            return
    if phase.startswith("stats_"):  # (WP9) statistics_phases.py
        import sys

        from . import statistics_phases

        if statistics_phases.step(sys.modules[__name__], phase):
            QTimer.singleShot(120, tick)
            return
    if phase == "wait_prompt":
        # (D2) RWKV-Instant is on for a preset and no state is saved: the fork's question
        box = prompt_box()
        if box is not None:
            # and the first start in this profile, which came before it: no preset to change
            # (the deck studied has no steps and ascending retrievability), so no window
            from aqt.qt import QApplication, QMessageBox
            from rwkv_review import first_run

            shown = [w for w in QApplication.topLevelWidgets() if isinstance(w, QMessageBox) and w.isVisible() and first_run.APPLY in [b.text().replace("&", "") for b in w.buttons()]]
            state["first_run_at_start"] = dict(kept=mw.pm.profile.get(first_run.PROFILE_KEY), shown=len(shown))
            event("start_prompt", **describe(box), starting=addon()._pending is not None, session=addon()._session is not None)
            press(box, "Cancel")
            go("declined")
    elif phase == "declined":
        if addon()._pending is None and time.time() - state["since"] > 1.0:
            from rwkv_review.dialog import Dialog

            mw.deckBrowser.refresh()
            dialog = Dialog(lambda: addon()._session, addon()._restart, "rwkv_review", addon()._build_cache)
            event("declined", declined=addon()._declined, session=addon()._session is not None, saved=os.path.exists(os.path.join(mw.pm.profileFolder(), "rwkv_review", "model.state")), status=dialog.status.text(), progress=take_progress())
            # a deck change does not start it behind the user's back
            for collapsed in (True, False):
                gui_hooks.operation_did_execute(mw.col.decks.set_collapsed(mw.col.decks.id_for_name(DECK), collapsed, 0), None)
            open_options(DECK)
            go("options_0")
    elif phase == "options_0":
        # (O6) the fork's "Build Cache" in the deck options: saves the page, then builds
        if options_ready():
            event("still_declined", pending=addon()._pending is not None, declined=addon()._declined)
            # (pressed after the look: the page saves and its window closes at once)
            in_page(BUILD_CACHE, lambda seen: (event("build_cache", **seen), state["options"].web.eval('document.getElementById("rwkv-build-cache").click();'), go("wait_ready")))
            go("in_page")
    elif phase == "wait_ready":
        if session_ready():
            session = addon()._session
            did = mw.col.decks.id_for_name(DECK)
            tree = mw.col.sched.deck_due_tree()
            node = mw.col.decks.find_deck_in_tree(tree, did)
            session.pick(did, list(mw.col.decks.deck_and_child_ids(did)))
            model_count = session.due_count
            event("ready", reviews=session.count, model=session.model, timings=dict(session.timings), deck_list_count=node.review_count, model_count=model_count, revlog=revlog(), queue_waited=state.get("queue_waited"), cards=mw.col.card_count(), notes=mw.col.note_count(), built=session.built, options_closed=options_closed(), saves=deck_options().state.saves, progress=take_progress(), profile={key: mw.pm.profile.get(key) for key in ("rwkvModel", "rwkvSingleModel", "rwkvStatePrecision")}, declined=addon()._declined)
            mw.col.decks.select(did)
            # (P1) Preferences → Review, as a person would: the fork's box turned on, and a timebox of an hour
            import aqt

            state["preferences"] = aqt.dialogs.open("Preferences", mw)
            go("preferences")
    elif phase == "preferences":
        dialog = state["preferences"]
        if time.time() - state["since"] > 0.8:
            form = dialog.form
            box = getattr(form, "showFuzzDelta", None)
            layout = form.showEstimates.parentWidget().layout()
            place = [layout.itemAt(i).widget().objectName() for i in range(layout.count()) if layout.itemAt(i).widget() is not None]
            event("preferences", label=box.text() if box else None, checked=box.isChecked() if box else None, place=place, stored=mw.col.get_config("showFuzzDeltaAboveAnswerButtons", None))
            box.setChecked(True)
            form.timeLimit.setValue(60)
            state["preferences_step"] = mw.col.undo_status().last_step
            dialog.accept()
            go("preferences_saved")
    elif phase == "preferences_saved":
        from aqt.preferences import Preferences

        if mw.col.get_config("showFuzzDeltaAboveAnswerButtons", None) is not None and not any(isinstance(w, Preferences) and w.isVisible() for w in mw.app.topLevelWidgets()):
            event("preferences_saved", stored=mw.col.get_config("showFuzzDeltaAboveAnswerButtons"), timebox=mw.col.conf["timeLim"], undo=mw.col.undo_status().undo, same_day=mw.col.get_config("fsrsShortTermWithStepsEnabled", None))
            mw.moveToState("overview")
            go("overview")
    elif phase == "overview":
        counts = list(mw.col.sched.counts())
        event("overview", counts=counts, finished=mw.col.sched._is_finished(), model_count=addon()._session.due_count)
        gui_hooks.reviewer_did_show_question.append(on_question)
        mw.col.startTimebox()  # as the Study Now button does
        mw.moveToState("review")
        go("review_1")
    elif phase == "review_1":
        review_until(12, "bottom")
    elif phase == "bottom":
        # (R3) the timebox, as the bottom bar shows it at a question
        if state["question"] is not None and mw.state == "review" and time.time() - state["since"] > 1.2:
            look = r"""(() => {
                const box = document.getElementById("timebox-progress");
                const summary = document.getElementById("timebox-summary");
                return {
                    summary: summary ? summary.textContent : null,
                    inEdit: !!summary && summary.parentElement.getAttribute("onclick") === "pycmd('edit');",
                    hidden: box ? box.hasAttribute("hidden") : null,
                    width: box ? box.firstElementChild.style.width : null,
                    height: box ? getComputedStyle(box).height : null,
                    afterTable: !!box && box.previousElementSibling && box.previousElementSibling.id === "innertable",
                    colors: summary ? [getComputedStyle(summary).color, getComputedStyle(box.firstElementChild).backgroundColor, getComputedStyle(document.querySelector("#ansbut .learn-count")).color] : null,
                };
            })()"""
            mw.reviewer.bottom.web.evalWithCallback(look, lambda value: (state.update(bottom=value), state.update(timebox_seen=time.time())))
            state["timebox_at"] = (mw.col.sched.reps - mw.col._startReps, int(time.time() - mw.col._startTime), mw.col.conf["timeLim"])
            go("bottom_wait")
    elif phase == "bottom_wait":
        if state.get("bottom") is not None:
            mw.reviewer._showAnswer()
            go("bottom_answer")
    elif phase == "bottom_answer":
        # (R2) the fuzz beside the interval on each answer button
        if time.time() - state["since"] > 0.8:
            from rwkv_review import reviewer

            look = r"""Array.from(document.querySelectorAll("#middle button[data-ease]")).map((button) => {
                const due = button.querySelector(".nobold");
                const delta = due ? due.querySelector(".fuzz-delta") : null;
                return [due ? due.textContent : null, delta ? delta.textContent : null, delta ? [getComputedStyle(delta).fontStyle, getComputedStyle(delta).color, getComputedStyle(due).color] : null];
            })"""
            deltas = reviewer.fuzz_deltas(mw.reviewer)
            labels = mw.col.sched.describe_next_states(mw.reviewer._v3.states)
            mw.reviewer.bottom.web.evalWithCallback(look, lambda value: (event("bottom", timebox=state["bottom"], at=state["timebox_at"], buttons=value, deltas=deltas, labels=list(labels), queue=int(mw.reviewer._v3.top_card().queue)), go("restart")))
            go("bottom_read")
    elif phase == "bottom_read":
        pass
    elif phase == "restart":
        # what the add-on does after a sync
        event("restart", revlog=revlog(), reviews=addon()._session.count)
        addon()._restart()
        go("wait_restart")
    elif phase == "wait_restart":
        if session_ready():
            event("restarted", reviews=addon()._session.count, replayed=addon()._session.timings.get("replayed"))
            go("review_2")
    elif phase == "review_2":
        review_until(20, "card_info")
    elif phase == "card_info":
        # (I1-I3) Card Info from the reviewer: the card shown and the one before
        if state["question"] is not None and mw.state == "review" and mw.reviewer.previous_card is not None and time.time() - state["since"] > 0.5:
            state["ci"] = {"current": mw.reviewer.card.id, "previous": mw.reviewer.previous_card.id, "opened": time.time(), "scheduling": scheduling(), "found": {}}
            state["card_info_seen"] = {}
            mw.reviewer.on_card_info()
            mw.reviewer.on_previous_card_info()
            go("card_info_wait")
    elif phase == "card_info_wait":
        ci = state["ci"]
        dialogs = {"current": mw.reviewer._card_info._dialog, "previous": mw.reviewer._previous_card_info._dialog}
        for name, dialog in dialogs.items():
            if name not in ci["found"] and dialog is not None and dialog.web is not None:
                table = card_info_table(name, ci[name])
                if table is not None:
                    ci["found"][name] = {"table": table, "after": round(time.time() - ci["opened"], 3)}
                else:
                    look_at_card_info(name, dialog.web)
        if len(ci["found"]) == 2:
            event("card_info", **card_info_report(ci, ("current", "previous")), scheduling=scheduling() == ci["scheduling"])
            for dialog in dialogs.values():
                dialog.reject()
            mw.activateWindow()
            go("undo")
    elif phase == "undo":
        if state["question"] is not None:
            from aqt.utils import current_window

            # Anki refreshes the reviewer after an undo only while its own
            # window is the one in use. Without a display nothing gives the
            # main window the focus back when another window has closed.
            focus = type(current_window()).__name__
            mw.activateWindow()
            mw.web.setFocus()
            event("before_undo", revlog=revlog(), question=state["question"], undo=mw.col.undo_status().undo, last_answered=log["answers"][-2]["card"], focus=[focus, type(current_window()).__name__])
            state["question"] = None
            mw.undo()
            go("after_undo")
    elif phase == "after_undo":
        if state["question"] is not None and time.time() - state["since"] > 1.0:
            session = addon()._session
            event("after_undo", revlog=revlog(), question=state["question"], reviews=session.count, rollbacks=session.timings.get("rollbacks"))
            go("reload")
    elif phase == "reload":
        # what Anki does around an export, a restore or a full sync
        gui_hooks.collection_will_temporarily_close(mw.col)
        event("closed", session=addon()._session is not None)
        mw.col.close()
        mw.reopen(after_full_sync=False)
        go("wait_reload")
    elif phase == "wait_reload":
        if session_ready():
            event("reloaded", reviews=addon()._session.count)
            go("review_3")
    elif phase == "review_3":
        review_until(26, "suspend")
    elif phase == "suspend":
        # from the reviewer's own menu: Anki shows the next card before add-ons hear of it
        if state["question"] is not None:
            state["suspended"] = state["question"]
            state["question"] = None
            mw.reviewer.suspend_current_card()
            go("after_suspend")
    elif phase == "after_suspend":
        if state["question"] is not None and time.time() - state["since"] > 1.0:
            card = state["suspended"]
            event("suspend", card=card, next=state["question"], queue=mw.col.db.scalar("select queue from cards where id = ?", card), candidate=card in addon()._session.cards, entries=len(log["answers"]))
            go("sync")
    elif phase == "sync":
        # a sync that brought nothing older than the newest review here
        before = addon()._session
        gui_hooks.sync_did_finish()
        event("sync", same_session=addon()._session is before, ready=session_ready())
        go("review_4")
    elif phase == "review_4":
        review_until(29, "engine_lost")
    elif phase == "engine_lost":
        if state["question"] is not None:
            eng = addon()._session.engine
            if eng._proc is not None:
                eng._proc.kill()
                go("review_5")
            else:
                # The WebAssembly engine: its worker is ended in the page, and
                # nobody is told (as when the system ends it): the add-on must
                # find out by itself, within seconds. Here while the worker
                # waits for work; one ended in the middle of a request is
                # test_wasm.py's. That the web view's worker has opened its
                # life line, which is what tells of the latter, is noted.
                from rwkv_review import wasm_engine

                ended = state.get("worker_ended")
                if ended is None:
                    # (not in the middle of a request: idle for some steps)
                    state["worker_idle"] = state.get("worker_idle", 0) + 1 if eng._wasm._polls == 1 else 0
                    if state["worker_idle"] >= 3:
                        state["worker_ended"] = False
                        state["worker_life_line"] = eng._wasm.life_line
                        wasm_engine._HOST._view.page().runJavaScript(f"rwkvWorkers[{json.dumps(eng._wasm.eid)}].terminate(); true", lambda _done: state.update(worker_ended=time.time()))
                elif ended is not False and not eng.alive():
                    if "came_back" not in log["events"]:
                        event("worker_ended", found_after=round(time.time() - ended, 2), error=eng._wasm.last_error, life_line=state["worker_life_line"])
                        # The add-on finds out when it next asks its engine
                        # (with the answer to a card), and starts the
                        # WebAssembly engine again by itself.
                        state["lost_session"] = addon()._session
                        go("came_back")
                    else:
                        go("review_5")
    elif phase == "came_back":
        session = addon()._session
        if session is state["lost_session"]:
            if session.ready and state["question"] is not None and mw.state == "review":
                answer_question()
        elif session is not None and session.ready and state["question"] is not None:
            state["more_answers"] = state["n"] - 29
            event("came_back", times=len(addon()._came_back), replayed=session.timings.get("replayed"), reviews=session.count, revlog=revlog())
            # Not time after time: an engine lost soon after its start, with
            # the tries for that used up, stays stopped, which is what the
            # next steps are about.
            addon()._came_back[:] = [time.monotonic()] * addon().AGAIN_TIMES
            state["worker_ended"] = None
            state["worker_idle"] = 0
            go("engine_lost")
    elif phase == "review_5":
        review_until(32 + state.get("more_answers", 0), "lost_check")
    elif phase == "lost_check":
        from rwkv_review.dialog import Dialog

        session = addon()._session
        event("engine_lost", ready=session_ready(), status=session.status, revlog=revlog())
        Dialog(lambda: addon()._session, addon()._restart, "rwkv_review", addon()._build_cache).start_again()
        go("wait_again")
    elif phase == "wait_again":
        if session_ready():
            event("started_again", reviews=addon()._session.count, replayed=addon()._session.timings.get("replayed"))
            go("deck_list")
    elif phase == "deck_list":
        mw.moveToState("deckBrowser")
        go("window")
    elif phase == "window":
        # the add-on's window: what the deck options screen cannot hold
        from rwkv_review.dialog import Dialog, show_calibration

        session = addon()._session
        tree = mw.col.sched.deck_due_tree()
        did = mw.col.decks.id_for_name(DECK)
        event("deck_list", state=mw.state, count=mw.col.decks.find_deck_in_tree(tree, did).review_count, reviewer=session.due_count)
        dialog = Dialog(lambda: addon()._session, addon()._restart, "rwkv_review", addon()._build_cache)
        window = show_calibration({"reviews": 1, "recalled": 1.0, "predicted": 0.9, "log_loss": 0.1, "rmse_bins": 0.1, "bins": [{"from": 0.9, "to": 0.95, "reviews": 1, "predicted": 0.9, "recalled": 1.0}]}, session.model)
        window.close()
        event(
            "window",
            status=dialog.status.text()[:60],
            model_choice=hasattr(dialog, "model"),
            build_cache=[dialog.build_cache.text(), dialog.build_cache.toolTip()],
            pointer=dialog.pointer.text(),
            settings=hasattr(dialog, "rows") or hasattr(dialog, "table"),
            session=addon()._session is not None,
        )
        state["untouched"] = untouched()
        state["options"] = None
        deck_options().state.placement = ""
        dialog.deck_options()  # its button: the options of the deck selected
        go("options_1")
    elif phase == "options_1":
        # Anki's deck options with the fork's settings: look, change, save
        if options_ready():
            did = mw.col.decks.id_for_name(DECK)
            state["before"] = dict(mw.col.decks.config_dict_for_deck_id(did).get("jschoreels.rwkv") or {})
            state["undo_step"] = mw.col.undo_status().last_step
            state["profile_before"] = dict(mw.pm.profile)
            in_page(LOOK + MODEL + CHANGE, lambda seen: (event("options", deck=did, **seen), go("options_1_pictures") if PICTURES else save_options("options_1_prompt")))
            go("in_page")
    elif phase == "options_1_pictures":
        # (only where pictures are asked for: the RWKV section, to look at by eye)
        shots = state.setdefault("shots", ["rwkv-section", "rwkv-build-cache", "rwkv-model", "rwkv-model-estimates-help"])
        if time.time() - state["since"] > 0.8:
            if state.get("shot"):
                picture(state["shot"])
            if shots:
                state["shot"] = shots.pop(0)
                state["options"].web.eval('document.body.click(); document.getElementById("rwkv-model-estimates-help").open = true; document.getElementById("%s").scrollIntoView();' % state["shot"])
                go("options_1_pictures")
            else:
                state["options"].web.eval('document.getElementById("rwkv-model-estimates-help").open = false;')
                save_options("options_1_prompt")
    elif phase == "options_1_prompt":
        # (D3) another model was saved: the profile holds it, the model before is stopped, the fork's question
        box = prompt_box()
        if box is not None and options_closed():
            event("model_prompt", **describe(box), profile={key: mw.pm.profile.get(key) for key in ("rwkvModel", "rwkvSingleModel", "rwkvStatePrecision")}, session=addon()._session is not None, pending=addon()._pending is not None)
            press(box, "Build State Only")
            go("options_1_rebuild")
    elif phase == "options_1_rebuild":
        if session_ready():
            session = addon()._session
            event("model_changed", model=session.model, built=session.built, replayed=session.timings.get("replayed"), reviews=session.count, progress=take_progress(), calibrating=bool(calibration_windows()))
            go("options_1_saved")
    elif phase == "options_1_saved":
        if options_closed() and deck_options().state.written == 1:
            from rwkv_review import settings

            did = mw.col.decks.id_for_name(DECK)
            conf = mw.col.decks.config_dict_for_deck_id(did)
            session = addon()._session
            decks = session.decks()
            preset = decks[did].preset
            below = [int(d) for d in mw.col.decks.deck_and_child_ids(did)]
            event(
                "options_saved",
                rwkv=conf.get("jschoreels.rwkv"),
                as_python=settings.rwkv_fields(state["before"], enabled=True, min_other_answers=3, min_seconds=45, minimum_per_day=7, precompute=False, candidate_refresh=True, refresh_interval=3),
                display=conf.get("jschoreels.deckoptions"),
                display_as_python=settings.display_fields(None, intraday_mix=2),
                advanced=[preset.precompute, preset.candidate_refresh, preset.refresh_interval, preset.intraday_mix],
                fsrs=conf.get("jschoreels.fsrs"),
                config=[mw.col.get_config("fsrsShortTermWithStepsEnabled", None), mw.col.get_config("fsrsLearningQueuesDisabled", None)],
                decks=[bool(mw.col.decks.get(d).get("jschoreels.rwkv.respect_subdeck_minimums")) for d in below],
                session=[preset.enabled, preset.min_other_answers, preset.min_seconds, preset.minimum_per_day, preset.ignore_limit_same_day],
                session_collection=[session.collection_settings().same_day, session.collection_settings().skip_learning_queues],
                session_decks=[decks[d].respect for d in below],
                same_session=session.ready,
                other_preset=mw.col.decks.config_dict_for_deck_id(mw.col.decks.id_for_name(OTHER)).get("jschoreels.rwkv"),
                deck_preset=conf["name"],
                undo=mw.col.undo_status().undo,
                lapse=[conf["lapse"].get("leechAction"), conf["lapse"].get("leechOnlyIfYoung")],
                load_balancer=[mw.col.get_config("loadBalancerEnabled", None), mw.col.load_balancer_enabled],
                new_step=mw.col.undo_status().last_step != state["undo_step"],
                untouched=untouched() == state["untouched"],
            )
            # one undo takes back all of it, and redo brings it back
            mw.col.undo()
            conf = mw.col.decks.config_dict_for_deck_id(did)
            event("options_undone", rwkv=conf.get("jschoreels.rwkv"), skip=mw.col.get_config("fsrsLearningQueuesDisabled", None), deck=bool(mw.col.decks.get(did).get("jschoreels.rwkv.respect_subdeck_minimums")), lapse=[conf["lapse"].get("leechAction"), conf["lapse"].get("leechOnlyIfYoung")], load_balancer=mw.col.load_balancer_enabled)
            mw.col.redo()
            session.settings_changed()
            event("options_redone", rwkv=mw.col.decks.config_dict_for_deck_id(did).get("jschoreels.rwkv"), skip=mw.col.get_config("fsrsLearningQueuesDisabled", None))
            # the same in the page's "Add-ons" section, for a preset the fork never saw
            config = mw.addonManager.getConfig("rwkv_review")
            config["deck_options_placement"] = "addons"
            mw.addonManager.writeConfig("rwkv_review", config)
            # (F11) the preset of that deck as the fork saves it with "Only mark if young again" on:
            # its own field 66, which stock Anki does not know (a write to this test's own collection)
            conf_id = mw.col.decks.config_dict_for_deck_id(mw.col.decks.id_for_name(OTHER))["id"]
            stored = bytes(mw.col.db.scalar("select config from deck_config where id = ?", conf_id))
            mw.col.db.execute("update deck_config set config = ? where id = ?", list(stored + bytes([0x90, 0x04, 0x01])), conf_id)
            open_options(OTHER)
            go("options_2")
    elif phase == "options_2":
        if options_ready():
            in_page(LOOK_ADDONS, lambda seen: (event("options_addons", **seen), save_options("options_2_saved")))
            go("in_page")
    elif phase == "options_2_saved":
        if options_closed() and time.time() - state["since"] > 1.0:
            did = mw.col.decks.id_for_name(OTHER)
            session = addon()._session
            mw.col.decks.select(did)
            mw.col.sched.get_queued_cards()
            ranked = [cid for cid, card in session.cards.items() if card.home == did and card.on]
            event(
                "options_on",
                young=mw.col.decks.config_dict_for_deck_id(did)["lapse"].get("leechOnlyIfYoung"),
                rwkv=mw.col.decks.config_dict_for_deck_id(did).get("jschoreels.rwkv"),
                session=session.decks()[did].preset.enabled,
                same_session=session.ready and session.model == "sm130io",
                ranked=len(ranked),
                predicted=sum(cid in session.scores for cid in ranked),
                prompt=prompt_box() is not None,
            )
            mw.col.decks.select(mw.col.decks.id_for_name(DECK))
            open_options(OTHER)
            go("options_2b")
    elif phase == "options_2b":
        if options_ready():
            in_page(TURN_OFF, lambda seen: (event("options_turned_off", **seen), save_options("options_2b_saved")))
            go("in_page")
    elif phase == "options_2b_saved":
        if options_closed() and time.time() - state["since"] > 1.0:
            did = mw.col.decks.id_for_name(OTHER)
            session = addon()._session
            event("options_off", rwkv=mw.col.decks.config_dict_for_deck_id(did).get("jschoreels.rwkv"), session=session.decks()[did].preset.enabled, written=deck_options().state.written, running=session_ready())
            config = mw.addonManager.getConfig("rwkv_review")
            config["deck_options_placement"] = "fork"
            mw.addonManager.writeConfig("rwkv_review", config)
            # as if a later Anki built the page differently: one section more in the first column
            script = state["script"] = deck_options()._script
            deck_options()._script = lambda: 'document.querySelector(".deck-options-page .container-columns > div").append(Object.assign(document.createElement("div"), { className: "row row-columns" }));\n' + script()
            open_options(DECK)
            go("options_3")
    elif phase == "options_3":
        # closed without saving: nothing is written
        if options_ready():
            in_page(DISCARD, lambda seen: (event("options_discard", placement=deck_options().state.placement, **seen), state["options"].close(), go("options_3_closed")))
            go("in_page")
    elif phase == "options_3_closed":
        if options_closed() and time.time() - state["since"] > 1.0:
            # an operation after it must not bring the dropped change back
            gui_hooks.operation_did_execute(mw.col.set_config("rwkvDriver", 1, undoable=True), None)
            go("options_3_after")
    elif phase == "options_3_after":
        if time.time() - state["since"] > 1.0:
            event("options_discarded", config=[mw.col.get_config("fsrsShortTermWithStepsEnabled", None), mw.col.get_config("fsrsLearningQueuesDisabled", None)], pending=deck_options().state.pending, written=deck_options().state.written, saves=deck_options().state.saves, errors=list(deck_options().state.errors), untouched=untouched() == state["untouched"], profile=mw.pm.profile.get("rwkvModel"))
            # (WP11) the fork's FSRS tools, in the deck options of the same deck
            deck_options()._script = state["script"]
            open_options(DECK)
            go("fsrs_1")
    elif phase == "fsrs_1":
        if options_ready():
            did = mw.col.decks.id_for_name(DECK)
            state["fsrs_step"] = mw.col.undo_status().last_step
            state["fsrs_before"] = {conf["name"]: dict(conf) for conf in mw.col.decks.all_config()}
            state["fsrs_scheduling"] = [mw.col.db.first("select count(), sum(ivl), sum(due), sum(queue), sum(type) from cards"), untouched()[1:]]
            in_page(FSRS_TOOLS, lambda seen: (event("fsrs_tools", **seen, compared=deck_options().state.compared), fsrs_health_reference(seen), go("fsrs_2")), tries=800)
            go("in_page")
    elif phase == "fsrs_2":
        # "Apply Schedule to All Presets", then "Save to All Subdecks": the window stays open
        state["saves_before"] = deck_options().state.saves
        deck_options().state.placement = ""
        state["since_save"] = time.time()
        in_page(FSRS_APPLY, lambda seen: (event("fsrs_apply", **seen), go("fsrs_saved")))
        go("in_page")
    elif phase == "fsrs_saved":
        from aqt.deckoptions import DeckOptionsDialog

        if deck_options().state.saves > state["saves_before"] and options_ready():
            did = mw.col.decks.id_for_name(DECK)
            source = mw.col.decks.config_dict_for_deck_id(did)
            confs = {conf["name"]: conf for conf in mw.col.decks.all_config()}
            event(
                "fsrs_saved",
                open=isinstance(mw.app.activeModalWidget(), DeckOptionsDialog) and not deck_options().state.closed,
                applied=deck_options().state.applied,
                source=source["name"],
                presets={name: {"dr": round(conf["desiredRetention"], 4), "rwkv": conf.get("jschoreels.rwkv"), "maxIvl": conf["rev"]["maxIvl"], "params": conf.get("fsrsParams6"), "search": conf.get("fsrsEvaluationSearch"), "newPerDay": conf["new"]["perDay"]} for name, conf in confs.items()},
                before={name: {"newPerDay": conf["new"]["perDay"], "dr": round(conf["desiredRetention"], 4)} for name, conf in state["fsrs_before"].items()},
                subdecks=[mw.col.decks.get(d)["conf"] == source["id"] for d in mw.col.decks.deck_and_child_ids(did)],
                undo=mw.col.undo_status().undo,
                one_step=mw.col.undo_status().last_step == state["fsrs_step"] + 1,
                # (Anki works the cards' memory states out again when a preset's parameters change,
                # as it does after its own Optimize: the cards' data and modification time change)
                scheduling=[mw.col.db.first("select count(), sum(ivl), sum(due), sum(queue), sum(type) from cards"), untouched()[1:]] == state["fsrs_scheduling"],
                errors=list(deck_options().state.errors),
            )
            # one undo takes back the whole save, the copies of the schedule with it
            mw.col.undo()
            addon()._session.settings_changed()
            event("fsrs_undone", presets={conf["name"]: round(conf["desiredRetention"], 4) for conf in mw.col.decks.all_config()}, rwkv={conf["name"]: conf.get("jschoreels.rwkv") for conf in mw.col.decks.all_config()}, maxIvl=mw.col.decks.config_dict_for_deck_id(did)["rev"]["maxIvl"])
            state["options"].close()
            go("fsrs_closed")
    elif phase == "fsrs_closed":
        if options_closed() and time.time() - state["since"] > 1.0:
            state["curve_before"] = mw.col.decks.config_dict_for_deck_id(mw.col.decks.id_for_name(OTHER)).get("jschoreels.rwkv")
            open_options(OTHER)
            go("curve_options")
    elif phase == "curve_options":
        # (WP4) RWKV-Curve chosen in the deck options, then a card of that preset in the reviewer
        if options_ready():
            in_page(CURVE_ON, lambda seen: (event("curve_options", **seen), save_options("curve_saved")))
            go("in_page")
    elif phase == "curve_saved":
        session = addon()._session
        if options_closed() and time.time() - state["since"] > 1.0 and session is not None and session.ready:
            did = mw.col.decks.id_for_name(OTHER)
            event("curve_stored", rwkv=mw.col.decks.config_dict_for_deck_id(did).get("jschoreels.rwkv"), models=[session.model, session.instant_model], instant=session.decks()[did].preset.enabled)
            state["curve_review"] = True
            state["question"] = None
            mw.col.decks.select(did)
            mw.moveToState("review")
            go("curve_review")
    elif phase == "curve_review":
        if mw.state == "review" and state["question"] is not None and time.time() - state["since"] > 1.0:
            from rwkv_review import patch

            cid = state["question"]
            states = mw.reviewer._v3.states
            own = mw.col._backend.get_scheduling_states(cid)
            labels = [label.replace("\u2068", "").replace("\u2069", "") for label in mw.col.sched.describe_next_states(states)]
            anki = [label.replace("\u2068", "").replace("\u2069", "") for label in mw.col.sched.describe_next_states(own)]
            good = states.good
            normal = good.normal if good.HasField("normal") else good.filtered.rescheduling.original_state
            part = normal.review if normal.HasField("review") else normal.relearning.review if normal.HasField("relearning") else normal.learning
            state["curve_card"] = dict(card=cid, labels=labels, anki=anki, made=cid in patch.state.fuzz or bool(patch.state.curve_seconds), stability=part.memory_state.stability, review=normal.HasField("review"), days=normal.review.scheduled_days if normal.HasField("review") else None, before=list(mw.col.db.first("select ivl, due, reps, type from cards where id = ?", cid)), rows=mw.col.db.scalar("select count() from revlog where cid = ?", cid))
            mw.reviewer._showAnswer()

            # what the reviewer puts into its bottom bar for the answer buttons
            import re

            html = mw.reviewer._answerButtons()
            state["curve_card"]["buttons"] = [re.sub(r"<[^>]+>", " ", cell).strip() for cell in re.findall(r"<td[^>]*>(.*?)</td>", html, re.S)]
            mw.reviewer._answerCard(3)
            go("curve_answered")
    elif phase == "curve_answered":
        if time.time() - state["since"] > 0.5:
            seen = state["curve_card"]
            cid = seen["card"]
            card = mw.col.get_card(cid)
            seen["after"] = dict(ivl=card.ivl, due=card.due, type=card.type, stability=card.memory_state.stability if card.memory_state else None, rows=mw.col.db.scalar("select count() from revlog where cid = ?", cid), today=mw.col.sched.today)
            mw.col.undo()
            seen["undone"] = [list(mw.col.db.first("select ivl, due, reps, type from cards where id = ?", cid)), mw.col.db.scalar("select count() from revlog where cid = ?", cid)]
            event("curve_answer", **seen)
            state["question"] = None  # (curve_review stays on: these answers are not those counted above)
            # (the fork's pair runs: answers in the RWKV-Instant deck, then an undo)
            state["pair"] = {"n": 0, "revlog": revlog()}
            mw.col.decks.select(mw.col.decks.id_for_name(DECK))
            mw.moveToState("review")
            go("pair_review")
    elif phase == "pair_review":
        pair = state["pair"]
        if mw.state != "review" or pair["n"] >= 24:
            if state["question"] is not None and mw.state == "review" and time.time() - state["since"] > 0.3:
                session = addon()._session
                pair.update(timings=dict(session.timings), before=revlog(), recorder=session.recorder is not None, records=session._records, models=[session.model, session.instant_model], frames=session.engine.stats().get("frames"))
                # (as a click in the window would: Anki refreshes the reviewer after an
                # undo only while its window has the focus, and without a display
                # nothing gives it back after the question at the start)
                mw.activateWindow()
                mw.web.setFocus()
                state["question"] = None
                pair["undone_at"] = time.time()
                mw.undo()
                go("pair_undone")
            elif mw.state != "review":
                pair["ran_out"] = True
                go("pair_undone")
        elif state["question"] is not None and time.time() - state["since"] > 0.1:
            # (answers of both kinds: after only passed ones the model's recall of the
            # repeated history rises above the target for every card)
            mw.reviewer._showAnswer()
            state["question"] = None
            rating = 3 if pair["n"] % 3 == 0 else 1
            pair["last"] = mw.reviewer.card.id
            pair["n"] += 1
            state["since"] = time.time()
            mw.reviewer._answerCard(rating)
    elif phase == "pair_undone":
        pair = state["pair"]
        if state["question"] is not None or time.time() - state["since"] > 30:
            session = addon()._session
            before = pair.pop("timings")
            event(
                "pair_undo",
                **pair,
                shown=state["question"],
                after_s=round(time.time() - pair.get("undone_at", time.time()), 3),
                rows=revlog(),
                by_engine=session.timings.get("undone_by_engine", 0) - before.get("undone_by_engine", 0),
                reloads=session.timings.get("reloads", 0) - before.get("reloads", 0),
                failures=session.failures,
            )
            state["question"] = None
            state["curve_review"] = False
            go("curve_restore")
    elif phase == "curve_restore":
        if True:
            mw.moveToState("deckBrowser")
            # the preset as it was, and the model with it
            did = mw.col.decks.id_for_name(OTHER)
            conf = mw.col.decks.config_dict_for_deck_id(did)
            if state["curve_before"] is None:
                conf.pop("jschoreels.rwkv", None)
            else:
                conf["jschoreels.rwkv"] = state["curve_before"]
            mw.col.decks.update_config(conf)
            addon()._session.settings_changed()
            addon()._follow_presets()
            go("curve_restored")
    elif phase == "curve_restored":
        session = addon()._session
        if time.time() - state["since"] > 1.0 and session is not None and session.ready:
            go("curve_card_info")
    elif phase == "curve_card_info":
        # (I4, I5) a preset the fork saved with RWKV-Curve, and "Use one model for RWKV":
        # Small's two-head model runs, and Card Info in the Browser shows its rows
        did = mw.col.decks.id_for_name(DECK)
        conf = mw.col.decks.config_dict_for_deck_id(did)
        state["ci_before"] = (dict(conf.get("jschoreels.rwkv") or {}), {key: mw.pm.profile.get(key) for key in ("rwkvModel", "rwkvSingleModel")}, addon()._session.model)
        conf["jschoreels.rwkv"] = {**state["ci_before"][0], "rwkv_review_enabled": True}
        mw.col.decks.update_config(conf)
        mw.pm.profile.update(rwkvModel="sm72e25", rwkvSingleModel=True)  # Small, one model for both
        addon()._follow_presets()
        go("curve_wait")
    elif phase == "curve_wait":
        session = addon()._session
        if session is not None and session.ready and session.model == "sm118" and time.time() - state["since"] > 0.5:
            import aqt

            ids = mw.col.decks.deck_and_child_ids(mw.col.decks.id_for_name(DECK))
            home = ",".join(str(i) for i in ids)
            today = (mw.col.sched.day_cutoff - 86_400) * 1000
            answered = [mw.col.db.scalar(f"select r.cid from revlog r join cards c on c.id = r.cid where c.did in ({home}) and c.type = 2 and c.queue = 2 and r.id > ? order by r.id desc limit 1", today)]
            earlier = mw.col.db.scalar(f"select c.id from cards c where c.did in ({home}) and c.type = 2 and c.queue = 2 and not exists (select 1 from revlog r where r.cid = c.id and r.id > ?) order by c.id limit 1", today)
            other = mw.col.db.scalar("select id from cards where did = ? and type = 2 order by id limit 1", mw.col.decks.id_for_name("Gamma"))
            state["ci"] = {"answered": answered[-1], "earlier": earlier, "other": other, "found": {}, "order": ["answered", "earlier", "other"], "scheduling": scheduling(), "times_complete": session.engine.stats().get("times_complete")}
            state["card_info_seen"] = {}
            browser = state["browser"] = aqt.dialogs.open("Browser", mw)
            browser.search_for(f"cid:{answered[-1]}")
            browser.table.select_single_card(answered[-1])
            state["ci"]["opened"] = time.time()
            browser.showCardInfo()
            go("curve_look")
    elif phase == "curve_look":
        ci, browser = state["ci"], state["browser"]
        dialog = browser._card_info._dialog
        name = next(name for name in ci["order"] if name not in ci["found"])
        if dialog is not None and dialog.web is not None:
            table = card_info_table(name, ci[name], rows=name != "other")
            if table is not None:
                ci["found"][name] = {"table": table, "after": round(time.time() - ci["opened"], 3)}
                following = next((other for other in ci["order"] if other not in ci["found"]), None)
                if following is None:
                    session = addon()._session
                    event("card_info_curve", **card_info_report(ci, tuple(ci["order"])), model=session.model, hello=session.engine.hello(), times_complete_before=ci["times_complete"], scheduling=scheduling() == ci["scheduling"])
                    browser.close()
                    # back as it was
                    did = mw.col.decks.id_for_name(DECK)
                    conf = mw.col.decks.config_dict_for_deck_id(did)
                    conf["jschoreels.rwkv"] = state["ci_before"][0]
                    mw.col.decks.update_config(conf)
                    mw.pm.profile.update(state["ci_before"][1])
                    addon()._follow_presets()
                    go("curve_back")
                else:
                    # the next card in the Browser: its Card Info follows, as Anki has it
                    browser.search_for(f"cid:{ci[following]}")
                    browser.table.select_single_card(ci[following])
                    ci["opened"] = time.time()
            else:
                look_at_card_info(name, dialog.web)
    elif phase == "curve_back":
        session = addon()._session
        if session is not None and session.ready and session.model == state["ci_before"][2] and time.time() - state["since"] > 0.5:
            mw.activateWindow()
            go("searches_start")
    elif phase == "first_run_start":
        # the first start's window: a deck whose preset uses RWKV-Instant with steps and
        # another order, in a profile that never had the add-on
        from rwkv_review import first_run

        col = mw.col
        conf = col.decks.add_config("First start")
        conf["new"]["delays"], conf["lapse"]["delays"], conf["reviewOrder"] = [1.0, 10.0], [10.0], 0
        conf["jschoreels.rwkv"] = {"rwkv_review_instant_order_enabled": True, "rwkv_review_min_intervening_reviews": 0, "rwkv_review_min_elapsed_secs": 0}
        col.decks.update_config(conf)
        did = col.decks.id("First start")
        deck = col.decks.get(did)
        deck["conf"] = conf["id"]
        col.decks.save(deck)
        mw.pm.profile.pop(first_run.PROFILE_KEY, None)
        state["first_run_closed"] = False
        box = addon()._first_run(then=lambda: state.update(first_run_closed=True))
        closed_while_open = state["first_run_closed"]
        state["first_run"] = dict(ids=(conf["id"], did), box=describe(box) if box is not None else None, modal=None if box is None else box.isModal(), closed_while_open=closed_while_open)
        if box is not None:
            press(box, first_run.APPLY)
        go("first_run_after")
    elif phase == "first_run_after":
        if time.time() - state["since"] > 0.5:
            from rwkv_review import first_run
            from rwkv_review.dialog import Dialog

            col = mw.col
            conf_id, did = state["first_run"]["ids"]
            conf = col.decks.get_config(conf_id)
            changed_state = [list(conf["new"]["delays"]), list(conf["lapse"]["delays"]), conf["reviewOrder"], dict(conf["jschoreels.rwkv"])]
            backup_before = first_run.saved_backup(mw.pm.profile)
            dialog = Dialog(lambda: addon()._session, addon()._restart, "rwkv_review", addon()._build_cache, addon()._presets_changed)
            restore_shown = not dialog.restore_bar.isHidden()
            restore_label = dialog.restore_label.text()
            restore_button = dialog.restore_settings.text()
            dialog.restore_settings.click()
            restore_hidden_after = dialog.restore_bar.isHidden()
            dialog.close()
            restored_conf = col.decks.get_config(conf_id)
            restored_state = [list(restored_conf["new"]["delays"]), list(restored_conf["lapse"]["delays"]), restored_conf["reviewOrder"], dict(restored_conf["jschoreels.rwkv"])]
            backup_after = first_run.saved_backup(mw.pm.profile)
            again = addon()._first_run()
            event(
                "first_run",
                at_start=state.get("first_run_at_start"),
                box=state["first_run"]["box"],
                modal=state["first_run"]["modal"],
                sequential=[state["first_run"]["closed_while_open"], state.get("first_run_closed")],
                changed=changed_state,
                backup_before=backup_before,
                restore_ui=[restore_shown, restore_button, restore_label, restore_hidden_after],
                restored=restored_state,
                backup_after=backup_after,
                again=again is not None,
                kept=mw.pm.profile.get(first_run.PROFILE_KEY),
            )
            col.decks.remove([did])
            col.decks.remove_config(conf_id)
            addon()._session.settings_changed()
            go("recall_start")
    elif phase == "recall_start":
        # Preferences → Review: the card's recall on the question and the answer
        from rwkv_review import settings

        settings.write_show_recall(mw.col, True, True)
        mw.col.decks.select(mw.col.decks.id_for_name(DECK))
        state.update(question=None, recall={}, answered_at=0.0)  # (no answer to time the questions from)
        mw.moveToState("review")
        go("recall_question")
    elif phase == "recall_question":
        session = addon()._session
        if mw.state == "review" and state["question"] is not None and mw.reviewer.card is not None and time.time() - state["since"] > 1.0 and (session._pass_thread is None or not session._pass_thread.is_alive()):
            # (drawn again once no update is under way, so that what is read is what is drawn)
            mw.reviewer._showQuestion()
            go("recall_read")
    elif phase == "recall_read":
        if mw.reviewer.state == "question" and time.time() - state["since"] > 0.8:
            from rwkv_review import reviewer as addon_reviewer

            card_id = mw.reviewer.card.id
            want = addon_reviewer.recall_label(addon()._session, card_id)

            def got(value) -> None:
                state["recall"].update(card=card_id, want=want, question=value)
                mw.reviewer._showAnswer()
                go("recall_answer")

            mw.reviewer.web.evalWithCallback("(() => { const r = document.getElementById('rwkv-recall'); return r ? r.textContent : null; })()", got)
            go("limits_wait")
    elif phase == "recall_answer":
        if mw.reviewer.state == "answer" and time.time() - state["since"] > 0.8:

            def got(value) -> None:
                from rwkv_review import settings

                state["recall"]["answer"] = value
                state["recall"]["same_card"] = mw.reviewer.card is not None and mw.reviewer.card.id == state["recall"]["card"]
                settings.write_show_recall(mw.col, False, False)
                mw.reviewer._showQuestion()
                go("recall_off")

            mw.reviewer.web.evalWithCallback("(() => { const r = document.getElementById('rwkv-recall'); return r ? r.textContent : null; })()", got)
            go("limits_wait")
    elif phase == "recall_off":
        if mw.reviewer.state == "question" and time.time() - state["since"] > 0.8:

            def got(value) -> None:
                event("recall", **state["recall"], off=value)
                mw.moveToState("deckBrowser")
                go("limits_start")

            mw.reviewer.web.evalWithCallback("(() => { const r = document.getElementById('rwkv-recall'); return r ? r.textContent : null; })()", got)
            go("limits_wait")
    elif phase == "limits_start":
        # (R4) a daily limit below what is due: one review left today
        did = mw.col.decks.id_for_name(DECK)
        deck = mw.col.decks.get(did)
        done = deck["revToday"][1] if deck["revToday"][0] == mw.col.sched.today else 0
        conf = mw.col.decks.config_dict_for_deck_id(did)
        state["per_day"] = conf["rev"]["perDay"]
        conf["rev"]["perDay"] = done + 1
        mw.col.decks.update_config(conf)
        addon()._session.settings_changed()
        mw.col.decks.select(did)
        mw.moveToState("deckBrowser")
        go("limits_list")
    elif phase == "limits_list":
        if mw.state == "deckBrowser" and time.time() - state["since"] > 1.5:
            did = mw.col.decks.id_for_name(DECK)
            look = r"""(() => {
                const count = document.getElementById("deck-%d-review-count");
                const limit = document.getElementById("deck-%d-review-limit");
                const cell = count ? count.parentElement : null;
                return {
                    count: count ? count.textContent : null,
                    countTitle: count ? count.title : null,
                    limit: limit ? limit.textContent : null,
                    title: limit ? limit.title : null,
                    cell: cell ? cell.textContent : null,
                    labels: document.querySelectorAll(".review-limit").length,
                };
            })()""" % (did, did)
            mw.web.evalWithCallback(look, lambda value: (state.update(limits_list=value, question=None, answered_at=0.0), mw.moveToState("overview"), go("limits_overview")))
            go("limits_wait")
    elif phase == "limits_overview":
        # (as a person would: the overview drawn, then Study Now)
        if mw.state == "overview" and time.time() - state["since"] > 1.0:
            mw.moveToState("review")
            go("limits_review")
    elif phase == "limits_wait":
        pass
    elif phase == "limits_review":
        if mw.state == "review" and state["question"] is not None and time.time() - state["since"] > 1.2:
            from rwkv_review import patch

            look = r"""(() => {
                const count = document.querySelector("#ansbut .review-count");
                const limit = document.querySelector("#ansbut .review-limit");
                return {
                    count: count ? count.textContent : null,
                    countTitle: count ? count.title : null,
                    limit: limit ? limit.textContent : null,
                    title: limit ? limit.title : null,
                    labels: document.querySelectorAll(".review-limit").length,
                };
            })()"""
            shown = patch.state.shown
            session = addon()._session
            uncapped, queued = session.due_uncapped_raw, session.due_count

            def got(value) -> None:
                state["limits_seen"] = dict(deck_list=state["limits_list"], reviewer=value, shown=list(shown) if shown else None, uncapped=uncapped, queued=queued)
                # the count drawn again when every card has been predicted again: a
                # made-up number on the page first, then a full update behind the card
                state["limits_card"] = mw.reviewer.card.id
                mw.reviewer.bottom.web.eval("document.querySelectorAll('#ansbut .review-count').forEach(function (s) { (s.querySelector('u') || s).textContent = '-7'; });")
                session.refresh_all()
                go("limits_live")

            mw.reviewer.bottom.web.evalWithCallback(look, got)
            go("limits_wait")
    elif phase == "limits_live":
        session = addon()._session
        if time.time() - state["since"] > 1.0 and (session._pass_thread is None or not session._pass_thread.is_alive()):
            look = r"""(() => {
                const count = document.querySelector("#ansbut .review-count");
                const limit = document.querySelector("#ansbut .review-limit");
                return { count: count ? count.textContent : null, limit: limit ? limit.textContent : null };
            })()"""

            def got_live(value) -> None:
                from rwkv_review import settings

                state["limits_live_seen"] = dict(live=value, live_expected=session.due_count, live_uncapped=session.due_uncapped_raw, same_card=mw.reviewer.card is not None and mw.reviewer.card.id == state["limits_card"], kept=int(mw.reviewer._v3.queued_cards.review_count))
                # Now enable Preferences -> Review -> split M (/N) display and verify fork format
                settings.write_show_review_limit_split(mw.col, True)
                mw.moveToState("deckBrowser")
                go("limits_split_list")

            mw.reviewer.bottom.web.evalWithCallback(look, got_live)
            go("limits_wait")
    elif phase == "limits_split_list":
        if mw.state == "deckBrowser" and time.time() - state["since"] > 1.2:
            did = mw.col.decks.id_for_name(DECK)
            look = r"""(() => {
                const count = document.getElementById("deck-%d-review-count");
                const limit = document.getElementById("deck-%d-review-limit");
                const cell = count ? count.parentElement : null;
                return {
                    count: count ? count.textContent : null,
                    limit: limit ? limit.textContent : null,
                    title: limit ? limit.title : null,
                    cell: cell ? cell.textContent : null,
                };
            })()""" % (did, did)
            mw.web.evalWithCallback(look, lambda value: (state.update(limits_split_list=value, question=None, answered_at=0.0), mw.moveToState("review"), go("limits_split_review")))
            go("limits_wait")
    elif phase == "limits_split_review":
        if mw.state == "review" and state["question"] is not None and time.time() - state["since"] > 1.0:
            look = r"""(() => {
                const count = document.querySelector("#ansbut .review-count");
                const limit = document.querySelector("#ansbut .review-limit");
                return {
                    count: count ? count.textContent : null,
                    limit: limit ? limit.textContent : null,
                    title: limit ? limit.title : null,
                };
            })()"""

            def got_split(value) -> None:
                from rwkv_review import settings

                event("limits", **state["limits_seen"], **state["limits_live_seen"], split_deck_list=state["limits_split_list"], split_reviewer=value)
                settings.write_show_review_limit_split(mw.col, False)
                did = mw.col.decks.id_for_name(DECK)
                conf = mw.col.decks.config_dict_for_deck_id(did)
                conf["rev"]["perDay"] = state["per_day"]
                mw.col.decks.update_config(conf)
                addon()._session.settings_changed()
                mw.moveToState("deckBrowser")
                go("stats_start")

            mw.reviewer.bottom.web.evalWithCallback(look, got_split)
            go("limits_wait")
    elif phase == "no_state":
        # (D2) the next time the profile is opened there is no saved state: the
        # fork's question again, answered this time with the button Enter chooses
        if not session_ready():
            raise RuntimeError("the model is not running before the second start")
        addon()._session.forget_saved_state()
        addon()._stop()
        state["before_calibration"] = (revlog(), mw.col.db.scalar("select mod from col"), mw.col.db.scalar("select sum(mod) from cards"))
        state["calibration_windows"] = set(calibration_windows())
        addon()._opened()
        go("second_prompt")
    elif phase == "second_prompt":
        box = prompt_box()
        if box is not None:
            event("second_prompt", **describe(box))
            press(box, describe(box)["default"])
            state["ticks"] = 0
            go("built_with_calibration")
    elif phase == "built_with_calibration":
        # the state is built, and then the calibration window opens by itself
        # and works in the background, told how far it is
        state["ticks"] += 1
        new = [w for w in calibration_windows() if w not in state["calibration_windows"]]
        if new and session_ready():
            window = new[0]
            session = addon()._session
            event("built_with_calibration", built=session.built, model=session.model, progress=take_progress(), declined=addon()._declined)
            told = state["told"] = [window.status.text()]
            set_status = window.set_status
            window.set_status = lambda text: (told.append(text), set_status(text))
            state["calibration"], state["ticks"] = window, 0
            go("calibration_wait")
    elif phase == "calibration_wait":
        window = state["calibration"]
        state["ticks"] += 1
        failed = window.status.text().startswith("Calibration failed")
        if window.result is not None or failed:
            result = window.result or {}
            comparison = result.get("fsrs") or {}
            took = time.time() - state["since"]
            window.choice.setCurrentIndex(window.choice.count() - 1)
            image = window.chart.grab().toImage()
            event(
                "calibration",
                failed=window.status.text() if failed else "",
                seconds=round(took, 1),
                ticks=state["ticks"],
                told=sorted({text.split(":")[0] for text in state["told"]}),
                reviews=result.get("reviews"),
                error=comparison.get("error"),
                both=(comparison.get("current") or {}).get("reviews"),
                held_out=(comparison.get("held_out") or {}).get("reviews"),
                left_out=[comparison.get("same_day_or_first"), comparison.get("no_fsrs_history")],
                charts=window.choice.count(),
                chart_shown=window.chart.isVisible() and not image.isNull() and len(window.chart._marks) > 0,
                text=window.text.toPlainText()[:4000],
                unchanged=state["before_calibration"] == (revlog(), mw.col.db.scalar("select mod from col"), mw.col.db.scalar("select sum(mod) from cards")),
                session=session_ready(),
                stored=stored_after_calibration(),
            )
            window.close()
            go("quit_calibrating")
    elif phase == "quit_calibrating":
        # Anki is closed while a calibration is at work: the work stops with it
        from rwkv_review.dialog import Dialog

        dialog = Dialog(lambda: addon()._session, addon()._restart, "rwkv_review", addon()._build_cache)
        dialog.show()
        before = set(calibration_windows())
        dialog.calibrate()  # its button "Calibration…"
        event("second_calibration", settings_closed=not dialog.isVisible(), opened=len(set(calibration_windows()) - before), session=session_ready())
        go("quit")
    elif phase == "quit":
        if time.time() - state["since"] > 0.5:
            finish()
            return
    QTimer.singleShot(120, tick)


def stored_after_calibration() -> dict:
    """(I11) What the calibration stored beside the collection."""
    from rwkv_review import history
    from rwkv_review import retrievability_cache as cache

    store = addon()._store
    if store is None:
        return {}
    counts = dict(((source, role), n) for source, role, n in store.all(f"select source, sample_role, count() from {cache.RWKV_TABLE} group by source, sample_role"))
    fsrs = dict(((source, role), n) for source, role, n in store.all(f"select source, sample_role, count() from {cache.FSRS_TABLE} group by source, sample_role"))
    session = addon()._session
    model = (session.recall_model, session.config["precision"]) if session is not None else ("", "")
    return {
        "rwkv": {f"{a}/{b}": n for (a, b), n in counts.items()},
        "fsrs": {f"{a}/{b}": n for (a, b), n in fsrs.items()},
        "reviews": len(history.reviews(mw.col)),
        "available": cache.available(mw.col, store, addon()._state_dir(), *model) if session is not None else None,
        "size": store.size(),
    }


def tick() -> None:
    try:
        step()
    except Exception:
        log["errors"].append(traceback.format_exc())
        finish()


def finish() -> None:
    if state["phase"] == "closed":
        return
    state["phase"] = "closed"
    try:
        from rwkv_review import patch

        session = addon()._session
        log["session"] = None if session is None else {"reviews": session.count, "status": session.status, "failures": session.failures, "engine_errors": session.engine.errors[:3] if session.engine else None, "timings": session.timings}
        log["patch"] = {"asked": patch.state.asked, "skipped": patch.state.skipped, "flips": patch.state.flips, "refused": patch.state.refused, "queue_ms": [round(x * 1000) for x in patch.state.durations]}
        log["revlog"] = revlog()
    except Exception:
        log["errors"].append(traceback.format_exc())
    log["closed_at"] = time.time()
    with open(OUT, "w") as file:
        json.dump(log, file, indent=1)
    mw.close()


def opened() -> None:
    # Answers, the deck list and the overview go through Anki's queue of collection
    # tasks: one given now, while the model starts, must not wait for the start.
    asked = time.time()
    mw.taskman.run_in_background(lambda: None, lambda _future: state.update(queue_waited=time.time() - asked))
    QTimer.singleShot(500, tick)


if OUT:
    gui_hooks.deck_options_did_load.append(lambda window: state.update(options=window))
    gui_hooks.deck_browser_will_render_content.append(on_deck_list)
    gui_hooks.profile_did_open.append(opened)
    QTimer.singleShot(int(os.environ.get("RWKV_DRIVER_LIMIT", "420")) * 1000, finish)

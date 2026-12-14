"""The add-on's window: the model's status, and tools.

The fork's RWKV settings, the model's size and "Build Cache" are in Anki's
deck options, where the fork has them (deckoptions.py). The fork has no window
like this one; it holds what has no place there: what the model is doing,
"Start again" after the engine was lost, and the calibration.
"""

from __future__ import annotations

import html
from typing import Any, Callable

from aqt import mw
from aqt.qt import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFontDatabase,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    Qt,
    QVBoxLayout,
    QWidget,
)
from aqt.utils import showInfo, tooltip

from . import calibration_window, deckoptions, diagnostics, engine, first_run, patch, settings

SETTINGS_ARE = {
    "fork": (
        "The RWKV settings are in Anki's deck options, where the fork has them: \u201cReview scheduler\u201d under FSRS, "
        "the \u201cRWKV\u201d section below it with \u201cBuild Cache\u201d and, under \u201cAdvanced\u201d, the model's size, "
        "\u201cSame-day reviews ignore review limit\u201d under Daily Limits, and the two collection-wide switches under Lapses."
    ),
    "addons": "The RWKV settings, \u201cBuild Cache\u201d and the model's size are in Anki's deck options, in the \u201cAdd-ons\u201d section.",
}
NOT_RUNNING = "RWKV review order is starting, or not running. Anki's own order applies meanwhile."
NOT_IN_USE = (
    "No preset uses RWKV-Instant, so the model is not loaded. Turn it on for a preset in the deck options: "
    "\u201cReview scheduler\u201d under FSRS."
)


class Dialog(QDialog):
    def __init__(
        self,
        get_session: Callable[[], Any],
        restart: Callable[[], None],
        addon: str,
        build_cache: Callable[[], None] | None = None,
        on_presets_changed: Callable[[], None] | None = None,
        get_state_dir: Callable[[], str | None] | None = None,
    ) -> None:
        super().__init__(mw)
        self.get_session, self.restart, self.addon, self._build_cache, self._on_presets_changed, self._get_state_dir = (
            get_session,
            restart,
            addon,
            build_cache,
            on_presets_changed,
            get_state_dir,
        )
        self.setWindowTitle("RWKV review order")
        self.resize(640, 360)
        layout = QVBoxLayout(self)

        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.status)

        config = mw.addonManager.getConfig(addon) or {}
        # (where the deck options page last put them, if it has been open)
        placement = deckoptions.state.placement or str(config.get("deck_options_placement", "fork")).lower()
        self.pointer = QLabel(SETTINGS_ARE.get(placement, SETTINGS_ARE["fork"]))
        self.pointer.setWordWrap(True)
        layout.addWidget(self.pointer)

        self.restore_bar = QWidget(self)
        restore_layout = QHBoxLayout(self.restore_bar)
        restore_layout.setContentsMargins(0, 8, 0, 0)
        self.restore_label = QLabel()
        self.restore_label.setWordWrap(True)
        restore_layout.addWidget(self.restore_label, 1)
        self.restore_settings = QPushButton(first_run.RESTORE)
        self.restore_settings.setToolTip(
            "Restores the learning steps, relearning steps, and review sort order saved before applying recommended RWKV settings."
        )
        self.restore_settings.clicked.connect(self.restore_previous_settings)
        restore_layout.addWidget(self.restore_settings)
        layout.addWidget(self.restore_bar)
        layout.addStretch(1)

        buttons = QDialogButtonBox()
        again = QPushButton("Start again")
        again.setToolTip("Stops the model and starts it from its saved state.")
        again.clicked.connect(self.start_again)
        buttons.addButton(again, QDialogButtonBox.ButtonRole.ActionRole)
        self.build_cache = QPushButton("Build Cache")  # the fork's button, and its tooltip
        self.build_cache.setToolTip("Rebuild RWKV review state from history.")
        self.build_cache.clicked.connect(self.rebuild)
        buttons.addButton(self.build_cache, QDialogButtonBox.ButtonRole.ActionRole)
        calibrate = QPushButton("Calibration\u2026")
        calibrate.setToolTip("The model's predictions against your answers, next to FSRS. Opens a window of its own; this one closes without saving.")
        calibrate.clicked.connect(self.calibrate)
        buttons.addButton(calibrate, QDialogButtonBox.ButtonRole.ActionRole)
        options = QPushButton("Deck Options\u2026")
        options.setToolTip("Opens the options of the deck selected, with the RWKV settings.")
        options.clicked.connect(self.deck_options)
        buttons.addButton(options, QDialogButtonBox.ButtonRole.ActionRole)
        diag = QPushButton("Diagnostics\u2026")
        diag.setToolTip("Shows a privacy-safe diagnostic summary (no card text or deck names) that can be copied for bug reports.")
        diag.clicked.connect(self.show_diagnostics)
        buttons.addButton(diag, QDialogButtonBox.ButtonRole.ActionRole)
        close = buttons.addButton(QDialogButtonBox.StandardButton.Close)
        close.clicked.connect(self.reject)
        layout.addWidget(buttons)
        self._refresh_restore()
        self.refresh_status()

    def _refresh_restore(self) -> None:
        has = mw.col is not None and first_run.has_backup(mw.pm.profile, mw.col)
        self.restore_bar.setVisible(has)
        if has:
            self.restore_label.setText(first_run.backup_summary(mw.pm.profile, mw.col))

    def restore_previous_settings(self) -> None:
        if mw.col is None:
            return

        def changed() -> None:
            if self._on_presets_changed is not None:
                self._on_presets_changed()
            else:
                session = self.get_session()
                if session is not None:
                    session.settings_changed()
                if mw.state == "deckBrowser":
                    mw.deckBrowser.refresh()
                elif mw.state == "overview":
                    mw.overview.refresh()

        first_run.restore(mw, mw.col, changed)
        self._refresh_restore()
        self.refresh_status()

    def refresh_status(self) -> None:
        session = self.get_session()
        if session is None:
            config = mw.addonManager.getConfig(self.addon) or {}
            in_use = mw.col is not None and settings.in_use(mw.col.decks.all_config(), bool(config.get("presets_without_a_choice_use_rwkv", False)))
            self.status.setText(NOT_RUNNING if in_use else NOT_IN_USE)
            return
        due = sum(session.due_by_deck().values())
        ranked = sum(1 for card in session.cards.values() if card.on)
        seconds = ", ".join(f"{name} {value:.2f}" for name, value in session.timings.items())
        err = f" ({html.escape(str(session.last_error))})" if session.last_error else ""
        running = session.engine
        how = ""
        if running is not None and running.mode == engine.WASM:
            # (several times slower than the program: said, and why it is so here)
            why = engine.fallback_reason()
            how = " The engine runs as WebAssembly" + (f": its program could not be started ({html.escape(why)})." if why else ".")
        self.status.setText(
            f"<b>{html.escape(str(session.status))}</b>: model {html.escape(str(session.model))}{' with ' + html.escape(str(session.instant_model)) if session.instant_model else ''}, {html.escape(str(session.config['precision']))} state, {session.count:,} reviews in it.{how}<br>"
            f"{ranked:,} of {len(session.cards):,} cards in the review queue are ranked by the model; {due:,} are at or below their target or, without a prediction, due by date.<br>"
            f"Anki's own queue asked {patch.state.asked} times, left alone {patch.state.skipped}; failures {session.failures}"
            f"{err}.<br>"
            f"{self._answering()}"
            f"<small>{html.escape(seconds)}</small>"
        )

    def _answering(self) -> str:
        """A line about the filtered deck, once it is in use."""
        if not (patch.state.fell_back or patch.state.through_filtered):
            return ""
        why = "this Anki refused the usual way" if patch.state.fell_back else "as configured"
        name = html.escape(str(patch.state.deck_name or patch.FALLBACK_DECK))
        return f'Answers go through the filtered deck "{name}" ({why}): {patch.state.through_filtered} so far.<br>'

    def deck_options(self) -> None:
        from aqt.deckoptions import display_options_for_deck

        self.accept()
        if mw.col is not None:
            display_options_for_deck(mw.col.decks.current())

    def start_again(self) -> None:
        self.restart()
        tooltip("RWKV review order: starting.")
        self.accept()

    def rebuild(self) -> None:
        """The fork's "Build Cache", which is also in the deck options."""
        if self._build_cache is not None:
            self._build_cache()
        else:
            session = self.get_session()
            if session is not None:
                session.forget_saved_state()
            self.restart()
        self.accept()

    def calibrate(self) -> None:
        """Opens the calibration window, which works in the background, and
        closes this one, which would keep Anki's window from being used."""
        session = self.get_session()
        if session is None:
            showInfo("RWKV review order is not running.")
            return
        calibration_window.start(session.recall_model, session.config["precision"])
        self.reject()

    def show_diagnostics(self) -> None:
        """Shows a privacy-safe diagnostic report with a Copy button."""
        config = mw.addonManager.getConfig(self.addon) or {}
        profile = mw.pm.profile if getattr(mw, "pm", None) is not None else None
        state_dir = self._get_state_dir() if self._get_state_dir is not None else None
        text = diagnostics.collect(
            col=mw.col,
            profile=profile,
            session=self.get_session(),
            config=config,
            state_dir=state_dir,
        )
        box = QDialog(self)
        box.setWindowTitle("RWKV review order — Diagnostics")
        box.resize(700, 480)
        lay = QVBoxLayout(box)
        note = QLabel("Privacy-safe summary (no card contents, deck names, or preset names). Copy and paste when reporting issues.")
        note.setWordWrap(True)
        lay.addWidget(note)
        view = QPlainTextEdit(box)
        view.setReadOnly(True)
        view.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        view.setPlainText(text)
        lay.addWidget(view, 1)
        btns = QDialogButtonBox(box)
        copy_btn = QPushButton("Copy to clipboard", box)

        def copy_text() -> None:
            cb = QApplication.clipboard()
            if cb is not None:
                cb.setText(text)
            tooltip("RWKV diagnostics copied to clipboard.", parent=box)

        copy_btn.clicked.connect(copy_text)
        btns.addButton(copy_btn, QDialogButtonBox.ButtonRole.ActionRole)
        close_btn = btns.addButton(QDialogButtonBox.StandardButton.Close)
        close_btn.clicked.connect(box.accept)
        lay.addWidget(btns)
        box.exec()


show_calibration = calibration_window.show_calibration

# Technical Reference

This document describes the architecture, data-safety contract, fork compatibility details, performance characteristics, testing, and packaging of **rwkv-fukibi** (packaged for Anki as `rwkv_fukibi`; source directory `rwkv_review/`).

For user-facing installation and usage instructions, see [README.md](../README.md). For the feature-by-feature comparison against `JSchoreels/anki`, see [FORK_PARITY.md](FORK_PARITY.md). For the standalone Rust inference binary and NDJSON protocol, see [engine/README.md](../engine/README.md).

---

## Repository Layout

| Path | Role |
|---|---|
| `rwkv_review/` | Desktop Anki add-on source (Python + injected JS for Deck Options, Reviewer, Card Info, and Statistics). |
| `engine/` | Standalone Rust engine (`rwkv-sim`) wrapping `JSchoreels/anki`'s `rslib/src/rwkv` at the commit pinned in `engine/CORE_COMMIT` plus additive patches in `engine/patches/`. |
| `test/` | Automated test suites (`test_library.py` headless, `test_app.py` full Qt/Anki GUI, `test_engine.py` engine selection and transport, `test_wasm.py` WebAssembly engine against the native one) and benchmark scripts (`measure_*.py`), all running on generated synthetic data. |
| `package.sh` | Builds a distributable `rwkv_fukibi.ankiaddon` archive from `rwkv_review/` and an engines directory. |
| `.github/workflows/` | CI pipelines: `engines.yml` (cross-platform Rust builds, the WebAssembly build in a job of its own, full tests), `test.yml` (Linux/Windows add-on tests), `package.yml` (packaging + GitHub Release on `v*` tags). |

### Add-on Module Map

| Module | Responsibility |
|---|---|
| `__init__.py` | Add-on lifecycle, Anki GUI hooks, background startup, sync handling, Tools menu, and startup orchestration. |
| `engine.py` | Engine selection (`engine_mode()`: native subprocess or WebAssembly), subprocess manager and NDJSON Protocol v2 client for `rwkv-sim` (pipelined queries, per-request reply routing, marker barriers only after fire-and-forget writes). |
| `wasm_engine.py` | The WebAssembly engine's transport: localhost HTTP bridge, hidden web view, worker script with an in-memory WASI shim, and the Qt-main-thread wait helpers (`PumpLock`, `wait_queue`, `wait_event`, `join_thread`). See [The WebAssembly Engine](#5-the-webassembly-engine-wasm_enginepy). |
| `session.py` | Live model session: history replay, state persistence, O(1) steady-state `sync()`, fast rollback via engine `undo`, deck-indexed candidate tracking (`cards_by_deck`), cached deck-tree topology, queue builder (`_queue`), and background refresh worker. |
| `patch.py` | Wraps `V3Scheduler.get_queued_cards`, `V3Scheduler.answer_card`, and `SchedulerBase.deck_due_tree`; applies RWKV-Curve states, skip-learning-queues graduation, same-day lapse suppression, young-leech filtering, and queue-drop / filtered-deck answering. |
| `curve.py` | Exact Python implementation of the fork's RWKV-Curve button interval builder, ChaCha12/PCG32 fuzz draw (`StdRng::seed_from_u64`), and index-backed `LoadBalancer` with cached deck/preset metadata. |
| `history.py` | Reads Anki's `revlog` using the fork's review-selection rules (learning starts, Forget resets, non-rescheduling cram exclusion, selective `rwkv_reset_after` filtering, and same-day repeat `fed_type` mapping). |
| `models.py` | Model selection (`Big`, `Small`, `Tiny`, paired vs. single-model mode), profile preference keys, and per-collection RAM/disk/speed estimates. |
| `settings.py` | Reads/writes preset (`jschoreels.rwkv`, `jschoreels.fsrs`, `jschoreels.deckoptions`, `lapse.leechOnlyIfYoung`), deck, and collection settings under the fork's exact keys and defaults. |
| `deckoptions.py`, `deckoptions*.js` | Injects RWKV, Daily Limits, Lapses, Easy Days, Display Order, FSRS-6 tools, and Efficiency Comparison UI into Anki's Deck Options dialog. |
| `reviewer.py`, `fuzz.py`, `timebox.py`, `limits.py`, `pending.py` | Reviewer recall overlay, fuzz-delta recomputation, timebox progress bar, deck-list count IDs, and pending `…` indicators. |
| `cardinfo.py`, `cardinfo.js` | Intercepts Card Info (`cardStats`) and injects RWKV recall, button probabilities, post-review/+10 min recall, S90, and answer-time rows. |
| `searches.py`, `filtered_order.py` | Parses and translates `prop:rwkv:r`, `prop:rwkv-curve:r`, `is:rwkv:due`, `is:rwkv-curve:due`, `is:fsrs:due`, and `is:due` (on RWKV-Instant presets) into backend card-ID filters; sorts retrievability-ordered filtered decks by the fork's key. |
| `reschedule.py` | Bulk RWKV-Curve rescheduling via a single `predict` (`fields`) request and a single undoable `Collection.update_cards` call. |
| `workload.py`, `workload_messages.py` | Drives `simulate_workload`, `compare_workloads`, and `forecast_workload` on a cloned engine process with cancellation and protobuf message compatibility. |
| `calibration.py`, `calibration_window.py`, `fsrs.py`, `fsrs_tools.py` | Chunked history reader (`InParts`), FSRS-6 replay and 5-fold held-out calibration via Anki's optimizer, UM+, AUC, log loss, and Deck Options FSRS-6 preview/optimization tools. |
| `retrievability_cache.py`, `memorised.py`, `stats_graph.py`, `stats_graph.js`, `fsrs_api.py`, `scheduler_api.py` | Local SQLite retrievability cache (`rwkv-state-cache/collection.retrievability-cache.sqlite`), day-by-day memorised history, native *Card Retrievability* RWKV series, and fork-compatible `Collection` / `aqt.rwkv_scheduler` APIs for Search Stats Extended and other add-ons. |
| `first_run.py`, `prompts.py`, `preferences.py`, `dialog.py` | One-time first-run preset helper, fork-compatible build/rebuild prompts, Preferences → Review checkboxes, and the Tools status/calibration window. |

---

## Architecture

### 1. Subprocess Inference & State Lifecycle

Rather than patching Anki's compiled Rust backend, `rwkv-fukibi` runs `JSchoreels/anki`'s own `rslib/src/rwkv` inference crate as a standalone binary (`rwkv-sim`) communicating over line-delimited JSON on stdin/stdout:

- **Startup (`Session.start`)**: While reading the review log from SQLite, a saved state snapshot (`<profile>/rwkv_review/model.state`, described by `model.json`) is loaded ahead of time in parallel once `model.json`'s model identity, precision, and `day0` match; after the review log is read, its BLAKE2b review-ID digest is verified as a prefix of today's history (dropping the loaded state on mismatch), and only trailing reviews since the saved snapshot are replayed.
- **Steady-state sync (`Session.sync`)**: Checks `select max(id) from revlog` (an O(1) primary-key lookup). When unchanged, `sync()` returns immediately with no further queries. When new answers appear, only rows with `id > last_id` are fetched and streamed to the engine; when `last_id` disappears (undo), `_rollback()` restores the engine state.
- **Undo rollback**: The engine keeps up to 128 rollback frames (`--undo-frames 128`). Undo calls `{"op":"undo","ids":[…]}` to restore model state bit-for-bit in < 1 ms, restores `_log_mark` from `_given_marks` and `last_answer` from `self.previous` in O(1) with zero SQL queries, and falls back to reloading the saved snapshot only if the undo predates the rollback window.
- **Background refreshes**: After an answer, queue scoring honors the preset's `precompute`, `refresh_interval`, and `candidate_refresh` settings. Background full passes query `full_refresh_slice` (default `2048`) cards per batch, yielding between slices whenever a foreground `pick()`, `predict()`, search, or reschedule sets `session._foreground`. When a background pass installs fresh scores, `on_full_pass` updates the reviewer's review count via `due_uncapped_count()` without disturbing the card on screen.

### 2. Scheduler Integration (`patch.py`)

`patch.py` wraps three Anki methods:

1. **`V3Scheduler.get_queued_cards`**:
   - Calls `session.pick(current, deck_ids)` to select the next review or interday-learning card from `cards_by_deck` in `O(|scope|)` time, respecting desired retention, limits, daily/subdeck minimums, repeat spacing, sibling burying, and sort order.
   - Bypasses Anki's backend queue build (`_anki_has_nothing_first`) whenever no intraday learning card is due and no new card is scheduled ahead of the current review (including when `new_count > 0` under `AFTER_REVIEWS` or non-due `MIX_WITH_REVIEWS`, invalidated automatically on new-card answers, sibling burial, card additions, or `settings_changed()`).
   - Builds the `QueuedCards` entry from Anki's card and scheduling states and applies `_adjust_states()` (RWKV-Curve intervals/S90, skip-learning-queues graduation, same-day lapse suppression, and young-leech filtering).
2. **`V3Scheduler.answer_card`**:
   - Stock Anki's backend rejects an answer if a backend queue is currently built and the answered card is not at its top. When `state.queue_built` is true for a different card, `_drop_backend_queue()` drops the backend queue by toggling the current deck selection and merges the toggle + answer into a single undo entry (`add_custom_undo_entry` / `merge_undo_entries`).
   - If any future Anki version refuses that path, `answer_method="auto"` permanently switches to a supported fallback: moving the card alone into a rescheduling filtered deck (`RWKV review order (answering)`), answering it there, transferring deck counts back to the home deck, and emptying the deck—all inside one undo step.
   - When *Same-day reviews ignore review limit* applies, subtracts the repeat from `revToday` on the card's deck and ancestors inside the same undo step.
3. **`SchedulerBase.deck_due_tree`**:
   - Computes per-deck scoped RWKV counts (`session.tree_counts()`) matching the fork's `counts.rs` / `tree.rs` / `limits.rs` (capped `new_count`, `learn_count`, `review_count`, plus uncapped totals for `M (/N)` deck-list and reviewer labels) while preserving Anki's counts on non-RWKV decks.

### 3. RWKV-Curve (`curve.py`)

For cards in RWKV-Curve presets (including RWKV-Instant with RWKV-Curve fallback):

- Queries `engine.predict()` once for the card shown (yielding 4-button intervals and S90 stabilities with PAVA monotonicity when `enforce_grade_order` is enabled).
- Reconstructs all four `SchedulingStates` matching the fork's `button_intervals.rs` / `review.rs` / `learning.rs` / `relearning.rs` / `rescheduling_filter.rs` rules: sub-day intervals (< 12 h) as learning steps in seconds when enabled, whole-day intervals with button monotonicity, exact ChaCha12/PCG32 fuzz draw (`StdRng::seed_from_u64(card_id + reps)`), and load balancing up to 90 days via `LoadBalancer` (querying Anki's `(did, queue, due)` and `(nid)` indexes and caching static deck/preset metadata).

### 4. Collection Write Contract

The add-on enforces a strict write boundary:

- **Notes**: Never modified.
- **Revlog**: Never modified directly (only written by Anki's own `answer_card`).
- **Cards**: Modified outside `answer_card` **only** via `Collection.update_cards` inside a single undo step, with no revlog row, in two places:
  1. `reschedule.apply()` — on explicit user command (*Reschedule With RWKV-Curve* / *Reschedule All Decks* / Deck Options button).
  2. `filtered_order.build()` — setting `due` order positions for cards just placed into a retrievability-ordered filtered deck, merged into that build's undo step.
- **SQL safety**: Every read query sent through `col.db` in the add-on starts with `select` (never `with …` or `pragma …`), ensuring Anki never invalidates undo history or the active queue. Only the one-time `attach database` on profile open (`retrievability_cache.py`) executes a non-`select` statement.

### 5. The WebAssembly Engine (`wasm_engine.py`)

Where Anki's process cannot start a program, the add-on runs the same engine code built as WebAssembly (`engine/wasm/`, `bin/rwkv-sim-wasm.wasm`) inside a hidden web view. It takes the same JSON lines as the program, so everything above `engine.py` is unchanged. **It has not been run on an iOS or Android device**; it is exercised on desktop Qt (`RWKV_USE_WASM=1`) and in Node. It was also run by hand, once, in WebKit on the development desktop (Playwright's WPE build, WebKit 27.2, standing in for the hidden web view): the engine started, and the checks of `test/test_wasm.py` on its answers against the program's, the order of its replies, long requests and their cancelling, replays and a lost worker passed there. That is JavaScriptCore and WebKit's loader, not an iPhone's web view; it is not part of the tests.

**Which engine runs** (`engine.engine_mode()`, used by `Engine`, `predictions_before_each_review` and `engine_available()`):

| Situation | Engine |
|---|---|
| `RWKV_USE_WASM=1` | WebAssembly (an error if the add-on carries no `rwkv-sim-wasm.wasm`) |
| `RWKV_USE_WASM=0` | The native program only; never WebAssembly, also not as a fallback |
| `sys.platform` is `ios` or `android` | WebAssembly |
| Desktop with a program for this machine | The program. If starting it fails with an `OSError` (a system that starts no programs, a folder nothing may be run from), WebAssembly takes over for this and later engines |
| Desktop without a program for this machine (e.g. Linux on ARM) | None: WebAssembly is not chosen unasked, because it is several times slower |

`RWKV_WASM_PATH` names another `.wasm` file to use (for development). The add-on's window (**Tools → RWKV…**) says when the engine runs as WebAssembly, and why if that is a fallback.

**How it is put together:**

- One HTTP server per process on `127.0.0.1` with a system-chosen port, behind a random 128-bit token in the path (compared in constant time; responses are `Cache-Control: no-store`). It serves a small page, the worker script, the `.wasm` file and the model weights, and carries the protocol lines.
- The page is loaded in a hidden 1×1 `QWebEngineView` without focus (0×0 on iOS: the size at which, by Kioku's own notes, its web view keeps a page running). It starts one Web Worker per engine and terminates it when the engine is closed, which is what returns the engine's memory.
- Before it loads the engine, the worker checks that the web view has WebAssembly and its SIMD instructions, and otherwise fails with a message that says which is missing (no WebAssembly at all: Lockdown Mode on iOS; no SIMD: Android System WebView before 91, iOS before 16.4).
- The worker runs the engine and asks the server for its next piece of work with a synchronous request that waits (long poll). The server answers after 5 s at the latest and the worker asks again, so that no request is held open for long. Files the engine reads and writes (weights, a saved state, a replay's predictions, the memorised history) live in the worker's memory through a small WASI preview 1 shim; `save`/`load` copy the state file between that memory and the profile folder.
- Every piece of work carries a sequence number. The server keeps a piece until the worker asks for the one after it, file transfers are answered under their own number, and a file operation that is not answered in time ends the engine, so a late answer can never be taken for a later request's. The page's commands are numbered the same way, and each load of the page has an id, so a reloaded page cannot be confused with the previous load.

**The Qt main thread.** On desktop QtWebEngine the web view's requests are carried by the Qt main thread. A wait on that thread for a WebAssembly engine (a reply, `session._busy`, `_starting_col`, a thread to end) therefore keeps Qt's events going, without user input. Because an event delivered inside such a wait can ask for the next card while one is being picked further down the stack, `PumpLock.reentered()` detects that and the main-thread entry points (`Session.pick`, the due counts, `get_queued_cards`, `deck_due_tree`, the RWKV-Curve states) fall back to Anki's own result for that one call. With the native engine these waits are plain blocking waits.

**Finding out that the engine is gone.** A worker or page that hangs up on its waiting request and does not ask again is reported to its engines within seconds (3 s for a worker, 8 s for the page; a page that stops asking without hanging up, after 60 s). Each worker also opens a WebSocket to the server when it starts and never reads it (its *life line*; the server pings it every 20 s): the server sees that socket close when the worker ends, also in the middle of a computation, when the worker asks for nothing. The worker begins its work when that socket has opened (or failed, or after a second): once at work it never returns to its event loop, and WebKit, unlike Chromium, opens a worker's socket only from there. A worker whose life line closed and that is not heard from for 3 s is reported as gone (measured in QtWebEngine: 3.2 s after a worker was terminated mid-replay). Qt's `renderProcessTerminated`, a page that loads again, a worker that fails to start and an error inside the worker are reported at once. The engine then reports "stopped" with the reason (`the engine stopped: …`), as a killed program does without one, and the add-on's *engine lost* handling applies; the next engine starts a fresh server and page.

**A server nothing can reach.** A phone's system takes the listening sockets of an app that was in the background, after which every connection to the server is refused while its thread goes on as if nothing had happened. The server therefore connects to itself every 3 s, and whenever an engine is started: a refused connection ends the server, its page and its engines, and the next engine makes new ones.

**Coming back.** A WebAssembly engine that is lost while reviewing is started again by the add-on itself, from its saved state and the answers given since (as **Start again** does), with a tooltip. Not after it ran out of memory. An engine that had run for a minute or more is started again whenever it is lost (on a phone every return from the background can be such a loss); one lost within a minute of its start, at most three times in ten minutes, after which Anki's own order applies until the user starts it again. A lost native program is not restarted unasked, as before. Where a web view opens no WebSocket from a worker, a worker that disappears alone in the middle of a computation is found by the request's own time limit, as before.

**What it does not have:**

- `checkpoint`, `restore` (they need SQLite) and `forecast_instant_workload` (needs Anki's queue builder) are not built. `hello` leaves them out of `operations`, and each fails with "… is not available in the WebAssembly engine" before touching any file. The add-on persists state with `save`/`load`, and reports the RWKV-Instant forecast as unavailable.
- One thread. Workload sweeps run their targets one after another instead of in parallel; progress is reported after each. Because a single target can then take minutes, the simulation and forecast jobs ask at every simulated day whether to stop (the program only stops between two jobs): a `cancel` sent 6 s and 20 s into a 30-target simulation of 3,000 cards ended it within 0.35 s, where the program's own longest silence on the same request was 37 s. The add-on stops its own simulations by closing their engine copy, which ends the worker at once.
- A 32-bit address space: one engine holds at most 4 GiB, and a system may give it less (not measured on a phone; reports about iOS speak of a few hundred MiB being reliably had). Its memory never shrinks, so what a replay needs at its peak stays held: the WebAssembly build therefore adds reviews to the model 1,024 at a time, where the program takes 16,384 (`REVIEW_BATCH`), which for 20,000 cards brought it from 318 MiB down to 72 MiB in the same time. `stats` reports what the engine holds (`memory`; it never shrinks). An engine that runs out stops with `the engine stopped: out of memory: the WebAssembly engine holds … MiB and got no more …`, and the add-on falls back to Anki's order as for any lost engine. Measured in Node on made-up collections (one note per card, 8 reviews per card):

  | Model, precision | Cards | Engine memory after the replay | After a save | State file | Extrapolated to 4 GiB |
  |---|---:|---:|---:|---:|---:|
  | Small (`sm113`), `compact_lowrank` (default) | 20,000 / 60,000 | 76 / 183 MiB | 88 / 214 MiB | 30 / 90 MiB | about 1,200,000 cards |
  | Big (`sm99`), `compact_lowrank` | 10,000 / 30,000 | 158 / 320 MiB | 158 / 372 MiB | 48 / 142 MiB | about 350,000 cards |
  | Small (`sm113`), `f32` | 20,000 | 316 MiB | 316 MiB | 270 MiB | not extrapolated (one point) |
  | Big (`sm99`), `f32` | 41,848 | 3,692 MiB, out of memory shortly after (measured with batches of 16,384) | – | – | about 45,000 cards (reached) |

  These figures are the size of the module's memory, which includes what the engine holds ahead (below) and has not touched yet.

  **Growing in large steps.** The allocator the engine is built with asks for more memory 64 KiB at a time: 444 times on the way to the 20,000-card state above, 798 times to the 60,000-card one. A browser engine that has reserved the memory's whole address range grows it in place. JavaScriptCore (WebKit) does so only for its "fast" memories; for the others, `Memory::grow` in its `WasmMemory.cpp` allocates the new size and copies the whole memory into it, every time, with nothing held in reserve. By WebKit's source (its main branch, December 2026: `maxNumWasmFastMemories` in `OptionsList.h`, `hasCapacityToUseLargeGigacage` in bmalloc's `Gigacage.h`), a web process on iOS may have three fast memories at once, eight elsewhere, each a reservation of 4 GiB of address space; a fourth engine alive at the same time, or a web view whose signal handlers are off (no JIT), gets the copying kind. None of this was observed on a device. In WebKit on the development desktop (below), with its fast memories turned off (`JSC_useWasmFastMemory=0`), a replay of the 60,000-card collection took 65 s with these steps and 86 s with the allocator's own, against 50 s with a fast memory; for 20,000 cards 21 s and 27 s against 17 s. The engine therefore takes as much again as an eighth of its memory (8 MiB at least) from its allocator whenever it finds the memory grown, and gives it straight back, which leaves it with the allocator for what comes next (`InLargeSteps` in `engine/wasm/src/lib.rs`): the same two states are reached in 20 and 34 growths. `stats` reports the count as `memory_grows`.

  The program saves from the fork's copy of all states (`warm_up_snapshot`). In an engine whose memory is never given back that copy would be held for good (the small model's `f32` state of 20,000 cards: 566 MiB after a save instead of 310), so the WebAssembly build writes its states to the file one at a time (`write_warm_up_states`, put into the fork's source by `engine/wasm/stubs/anki/build.rs`); the file is the same, byte for byte. Outside the engine, the worker holds the state file in its own memory until it has been handed to Python. It holds it in pieces of 1 MiB, so that the file is never copied to a larger place as it grows, and hands it over piece by piece, letting go of each that has arrived. Measured as the peak of the whole Node process, a save of a 90 MiB state then added 119 MiB (626 MiB before these two changes), one of a 270 MiB state 382 MiB (1,598 MiB before). On a system that gives a web view a few hundred MiB, the state file held once beside the engine is what a large collection would run into first. Two models side by side (RWKV-Instant and RWKV-Curve without "Use one model") each hold their own state. The program held 238 MiB and 393 MiB on the 60,000- and 30,000-card collections.

**How close its numbers are to the program's.** Both run the same model, but the program's kernels are written for the CPU's vector instructions and fused multiply-add, and the WebAssembly build runs the portable ones, so sums differ in their last bits. With the exact state (`f32`) that difference stays where it is. A compact state rounds its numbers to a few bits after every review, and a last bit occasionally decides which way, which is then carried forward. Largest differences measured between the two engines (`sm113`, made-up histories of 12,000 and 40,500 reviews, `test/test_wasm.py`):

| State precision | Recall (0–1) | Predicted answer time |
|---|---:|---:|
| `f32` | 6e-7 | 1e-5 s |
| `int8` | 6e-4 | 7e-3 s |
| `compact_lowrank` (default) | 9e-3 (99th percentile 4e-3, median below 1e-3) | 0.14 s |
| `compact_cards_int4` | 6e-3 | 0.11 s |

A state file saved by one engine loads in the other and gives the saving engine's numbers (to 1e-6). Workload simulations draw simulated answers from the model's recall: with the `f32` state the two engines simulate identically (same review counts for every target); with a compact state a recall that differs in its third digit sometimes draws a different answer, after which the simulated learner goes another way, so individual points differ as they do between two precisions of the program itself.

**Speed.** On the development desktop (x86-64, Chromium of QtWebEngine): a replay of 3,000 reviews took 0.30 s against 0.07 s for the program; a six-target retention simulation 4.9 s against 1.5 s (the program runs its targets on all cores); the full GUI suite 146 s against 113 s. A replay of a made-up history of 1,050,000 reviews for calibration (`predictions_before_each_review`, in Node) took 189 s, reported its progress every 16,384 reviews and returned every prediction.

---

## Key Behavioral Differences from the Fork

- **Same-day repeat review-log types**: Stock Anki writes all review answers as `type = 1`. Rather than mutating `revlog`, `history.fed_type()` derives the fork's Relearning/Filtered repeat kinds deterministically when reading history and syncing live answers, so the model receives the same inputs as in the fork.
- **Fuzz delta display**: Recomputed in `fuzz.py` from stock Anki's post-answer stability/interval (and directly recorded for states built by `curve.py` or `_graduate_at_once`). Omitted where stock Anki's states make it ambiguous (e.g., Easy on a learning card when Good's fuzz overlaps).
- **`Only mark if young again`**: Stored in `lapse.leechOnlyIfYoung` (stock Anki drops unknown protobuf field 66 when saving presets). Syncing via AnkiWeb preserves it bidirectionally with the fork; opening the same SQLite file directly in the fork without syncing reads only field 66.
- **No FSRS-7 / Dynamic DR**: All FSRS fallbacks, optimizations, and held-out calibrations use stock Anki's FSRS-6 engine.

---

## FSRS-6 Calibration & Comparison Methodology

The built-in calibration window (`Tools → RWKV review order…`) and standalone Search Stats Extended graphs compare RWKV predictions against FSRS-6 on the exact same set of reviews:

- **Chunked reads (`calibration.InParts`)**: Reads `revlog` and `cards` via single-pass keyset pagination (`id > ? limit ?` and `(cid, id) > (?, ?) limit ?`) so long reads do not stall Anki, verifying consistency via table checksums.
- **Held-out FSRS-6 (`fsrs.held_out`)**: Splits each preset's time-ordered reviews into 6 chronological parts (part 0 for initial fitting + 5 forward held-out folds), fits FSRS-6 parameters strictly on reviews prior to each fold using Anki's own `compute_fsrs_params_from_items_raw` (reusing a shared per-card protobuf prefix cache across folds), and evaluates forward recall on the held-out slice.
- **Metrics**: Log loss, binned RMSE (20 bins), ROC AUC, and UM+ (root mean square error grouped by prediction disagreement in 0.05 steps).
- **Local cache (`retrievability_cache.py`)**: Persists RWKV and FSRS predictions in `<profile>/rwkv-state-cache/collection.retrievability-cache.sqlite` (`synchronous = normal`, batched transactions) for instant graph rendering.

---

## Performance & Benchmarks

Measured on Linux x86-64 against the synthetic benchmark collection (2,400 cards, 35,086 reviews, `sm92` + `sm98` pair, `cards_int4_notes_int8`):

| Operation | Measured Result |
|---|---|
| Cold start (35,086-review replay + save + initial predict) | `0.6–0.9 s` |
| Warm start (load saved state + initial predict) | `~94 ms` |
| Engine RSS after replay (mimalloc `mi_collect(true)`) | `255.6 MiB` |
| Answer → next question (desktop Anki `test_app.py` median) | `7 ms` |
| `get_queued_cards()` (library median / p95, `new_count > 0`) | `3.6 ms / 3.9 ms` (`0` Anki queue rebuilds) |
| Undo rollback (`session.sync()` median) | `0.24 ms` |
| RWKV-Curve scheduling states (median per card) | `0.6–0.9 ms` |
| Full background refresh (2,400 cards) | `22.5 ms` |
| `prop:rwkv:r<0.74` search (2,211 scored cards) | `34 ms` |
| RWKV-Curve bulk reschedule (2,202 cards, end-to-end) | `111 ms` (`45 ms` engine, `64 ms` `update_cards`) |
| Card Info rows (two-head model + answer-time head, median) | `1.9 ms` |
| Deck Options workload comparison (20 cards, 10 days, 2 retentions) | `0.7 s` (Cancel `0.10 s`) |

---

## Testing, Building & Packaging

### Running the Test Suites

Requires Python 3.11+ with `anki==26.09.4` and `aqt==26.09.4`, plus a folder of engine binaries and `.bin` model weights pointed to by `RWKV_ENGINES` (or checked out as `./engines` from the `engines` branch). The WebAssembly tests also need `rwkv-sim-wasm.wasm` in that folder (`engine/build.sh wasm32-wasip1`, then copy `engine/wasm/target/wasm32-wasip1/release/rwkv_sim_wasm.wasm` there under that name), and `test_wasm.py` needs Node 22 or later:

```bash
# Headless library suite (history, queue parity across 240 randomized states,
# RWKV-Curve, fuzz/load balancer, searches, filtered decks, reschedule, FSRS calibration,
# engine protocol v2, workload simulations, retrievability cache, memorised history, packaging)
RWKV_ENGINES=./engines python test/test_library.py

# Full desktop Anki GUI suite (offscreen Qt: deck list, overview, reviewer,
# undo, sync, Deck Options, FSRS tools, RWKV-Curve, Card Info, Browser search, Statistics,
# Efficiency Comparison, calibration window)
RWKV_ENGINES=./engines python test/test_app.py

# Engine selection (RWKV_USE_WASM, mobile platforms, fallback when the program cannot be
# started), failed `add` propagation, per-request time limits, and the WebAssembly bridge's
# server against a scripted page (repeats, late answers, hang-ups, reloads). No Qt, no Node.
RWKV_ENGINES=./engines python test/test_engine.py

# The WebAssembly engine against the native one, without Qt: Node runs the bridge's own page
# and worker scripts (test/wasm_node_host.mjs). `hello`, numeric parity per precision, reply
# order, save/load both ways, progress and cancel, replays, a lost worker (idle and in the
# middle of a request) and a lost page.
RWKV_ENGINES=./engines python test/test_wasm.py
# Only when named, as it fills 4 GiB: an engine that runs out of memory says so.
RWKV_ENGINES=./engines python test/test_wasm.py memory

# The full GUI suite on the WebAssembly engine (also ends the engine's worker inside the
# web view and checks that the add-on notices)
RWKV_ENGINES=./engines RWKV_USE_WASM=1 python test/test_app.py
```

`test_app.py` always runs Qt without a display (`QT_QPA_PLATFORM=offscreen`), whatever the shell exports; `RWKV_TEST_DISPLAY=1` leaves the platform alone to watch a run. `test_library.py` runs the native engine only.

### Building the Engine

```bash
# Native build for the current host
./engine/build.sh

# Cross-compile (requires ziglang==0.13.0 and cargo-zigbuild on Linux)
./engine/build.sh x86_64-unknown-linux-musl
./engine/build.sh x86_64-pc-windows-gnu

# WebAssembly engine (needs Rust only)
./engine/build.sh wasm32-wasip1
```

CI builds the four native targets (`linux-x86_64`, `windows-x86_64`, `macos-aarch64`, `macos-x86_64`) and, in a job of its own, the WebAssembly engine via `.github/workflows/engines.yml`; a failure of the WebAssembly build or its tests does not hold back the native builds and their tests.

**Publishing engines is a manual step.** No workflow writes to the `engines` branch. After an `Engines` run whose tests passed, download its artifacts (`engines-linux-windows`, `engines-macos`, `engines-wasm`) and commit the files to that branch. `package.sh` packs every `rwkv-sim-*` file it finds there, so a packaged add-on contains the WebAssembly engine only once `rwkv-sim-wasm.wasm` is on the branch; until then the add-on behaves as before on desktop and has no engine on systems that cannot start programs. `test.yml` runs the WebAssembly tests when the branch carries the file and prints a warning when it does not.

### Packaging for Anki

```bash
./package.sh ./engines rwkv_fukibi.ankiaddon
```

Pushing a `v*` tag triggers `.github/workflows/package.yml` to build and attach `rwkv_fukibi.ankiaddon` to the corresponding GitHub Release.

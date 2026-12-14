"""Privacy-safe diagnostic report for troubleshooting count, recall, and engine issues.

Contains no card/note text, no deck or preset names, and no home/profile paths:
only versions, platform/timezone, engine/Wasm status, collection & preset RWKV
settings, per-deck numeric counts (stock vs patched vs model), recall summary
with a few numeric sample card IDs, and the sanitized tail of `engine.log`.
"""

from __future__ import annotations

import json
import math
import os
import platform
import statistics
import sys
import time
from typing import Any, Callable, Mapping

from . import engine, history, models, patch, settings

HERE = os.path.dirname(os.path.abspath(__file__))
_LOG_TAIL_BYTES = 4096
_LOG_TAIL_LINES = 40


def _addon_version() -> str:
    try:
        with open(os.path.join(HERE, "manifest.json"), encoding="utf8") as fh:
            data = json.load(fh)
        return str(data.get("human_version") or "unknown")
    except Exception:
        return "unknown"


def _anki_version() -> str:
    try:
        import anki.buildinfo

        return str(getattr(anki.buildinfo, "version", "unknown"))
    except Exception:
        return "unknown"


def _safe_scalar(val: Any) -> Any:
    """Keep scalars and short lists/dicts of scalars; drop arbitrary strings."""
    if val is None or isinstance(val, (bool, int, float)):
        return val
    if isinstance(val, str):
        return val if len(val) <= 64 else f"<str len={len(val)}>"
    if isinstance(val, list):
        return [_safe_scalar(v) for v in val[:16]]
    if isinstance(val, dict):
        return {str(k): _safe_scalar(v) for k, v in list(val.items())[:32]}
    return type(val).__name__


def _sanitize_log(raw: str, state_dir: str | None) -> list[str]:
    replacements: list[tuple[str, str]] = []
    if state_dir:
        replacements.append((os.path.abspath(state_dir), "<state_dir>"))
        parent = os.path.dirname(os.path.abspath(state_dir))
        if parent and parent != os.path.sep:
            replacements.append((parent, "<profile>"))
    home = os.path.expanduser("~")
    if home and home != "~" and home != os.path.sep:
        replacements.append((home, "<home>"))
    lines = raw.splitlines()[-_LOG_TAIL_LINES:]
    out: list[str] = []
    for line in lines:
        for old, new in replacements:
            if old in line:
                line = line.replace(old, new)
        out.append(line)
    return out


def _read_engine_log(state_dir: str | None) -> list[str]:
    if not state_dir:
        return []
    path = os.path.join(state_dir, "engine.log")
    if not os.path.exists(path):
        return []
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > _LOG_TAIL_BYTES:
                fh.seek(size - _LOG_TAIL_BYTES)
            raw = fh.read().decode("utf8", errors="replace")
        return _sanitize_log(raw, state_dir)
    except Exception as err:
        return [f"<could not read engine.log: {err}>"]


def _tree_map(tree: Any) -> dict[int, tuple[int, int, int, int, bool]]:
    """Map deck_id -> (new, learn, review, review_uncapped, filtered)."""
    out: dict[int, tuple[int, int, int, int, bool]] = {}

    def walk(node: Any) -> None:
        did = int(getattr(node, "deck_id", 0))
        if did:
            out[did] = (
                int(getattr(node, "new_count", 0)),
                int(getattr(node, "learn_count", 0)),
                int(getattr(node, "review_count", 0)),
                int(getattr(node, "review_uncapped", 0)),
                bool(getattr(node, "filtered", False)),
            )
        for child in getattr(node, "children", ()):
            walk(child)

    if tree is not None:
        walk(tree)
    return out


def collect(
    col: Any = None,
    profile: Mapping[str, Any] | None = None,
    session: Any = None,
    config: Mapping[str, Any] | None = None,
    state_dir: str | None = None,
) -> str:
    """Builds a plain-text, privacy-safe diagnostic snapshot."""
    lines: list[str] = []
    now = time.time()

    lines.append("=== rwkv-fukibi diagnostics ===")
    lines.append(
        f"addon={_addon_version()} anki={_anki_version()} python={platform.python_version()} "
        f"platform={sys.platform}/{platform.machine()}"
    )
    lines.append(
        f"time={int(now)} tz={time.strftime('%z')} ({'/'.join(t for t in time.tzname if t)})"
    )
    env_wasm = os.environ.get("RWKV_USE_WASM")
    lines.append(
        f"engine_mode={engine.engine_mode()} fallback_reason={engine.fallback_reason()!r} "
        f"RWKV_USE_WASM={env_wasm!r}"
    )

    if profile is not None:
        lines.append(
            f"profile: model={profile.get(models.MODEL_KEY)!r} "
            f"single={profile.get(models.SINGLE_KEY)!r} "
            f"precision={profile.get(models.PRECISION_KEY)!r}"
        )
    if config:
        lines.append(
            f"addon_config: default_on={config.get('presets_without_a_choice_use_rwkv')!r} "
            f"answer_method={config.get('answer_method')!r} "
            f"placement={config.get('deck_options_placement')!r}"
        )

    # --- Session & engine ---
    lines.append("")
    lines.append("--- session ---")
    if session is None:
        lines.append("session=None")
    else:
        running = session.engine
        scores_age = (now - session.scores_at) if getattr(session, "scores_at", 0) else None
        lines.append(
            f"status={session.status!r} ready={session.ready} active={session.active} "
            f"model={session.model!r} instant_model={session.instant_model!r} "
            f"precision={session.config.get('precision')!r} count={session.count} "
            f"day0={session.day0} failures={session.failures}"
        )
        if session.last_error:
            lines.append(f"last_error={session.last_error}")
        if scores_age is not None:
            lines.append(f"scores_age_secs={scores_age:.1f}")
        if session.timings:
            timings = ", ".join(f"{k}={v:.2f}" for k, v in session.timings.items())
            lines.append(f"timings: {timings}")
        if running is not None:
            hello = getattr(running, "_hello", None)
            if isinstance(hello, dict):
                lines.append(
                    f"engine_hello: mode={running.mode} version={hello.get('version')!r} "
                    f"protocol={hello.get('protocol')!r} model={hello.get('model')!r} "
                    f"curve={hello.get('curve')!r}"
                )
            else:
                lines.append(f"engine_mode_live={running.mode}")
            if session.ready and session._busy.acquire(blocking=False):
                try:
                    st = running.stats()
                    lines.append("engine_stats: " + json.dumps(_safe_scalar(st), sort_keys=True))
                except Exception as err:
                    lines.append(f"engine_stats_error={err!r}")
                finally:
                    session._busy.release()
            elif session.ready:
                lines.append("engine_stats=(busy)")

    # --- Collection & presets ---
    lines.append("")
    lines.append("--- collection ---")
    if col is None:
        lines.append("col=None")
    else:
        try:
            cs = settings.collection_settings(col)
            raw_conf = col.all_config()
            col_day0 = history.day0(col)
            today = int(col.sched.today)
            day_cutoff = int(col.sched.day_cutoff)
            lines.append(
                f"today={today} day_cutoff={day_cutoff} day0={col_day0} "
                f"rollover={raw_conf.get('rollover')!r} crt={getattr(col, 'crt', None)}"
            )
            lines.append(
                f"flags: fsrs={cs.fsrs} same_day={cs.same_day} "
                f"skip_learning_queues={cs.skip_learning_queues} "
                f"new_ignore_review_limit={cs.new_ignore_review_limit} "
                f"limits_from_top={cs.limits_from_top} load_balancer={cs.load_balancer} "
                f"split_limit={settings.show_review_limit_split(col)}"
            )
            # Flag any fork-specific top-level config keys (e.g. Dynamic DR) without dumping unrelated keys
            fork_keys = {
                k: _safe_scalar(v)
                for k, v in raw_conf.items()
                if any(tok in k.lower() for tok in ("rwkv", "fsrs", "dynamic", "retention"))
            }
            if fork_keys:
                lines.append("col_rwkv_fsrs_keys: " + json.dumps(fork_keys, sort_keys=True))

            rev_total, rev_min, rev_max = col.db.first("select count(), min(id), max(id) from revlog")
            rev_rated = col.db.scalar("select count() from revlog where ease between 1 and 4")
            queues = dict(col.db.all("select queue, count() from cards group by queue order by queue"))
            lines.append(
                f"revlog: total={rev_total} rated={rev_rated} min_id={rev_min} max_id={rev_max}"
            )
            lines.append(f"cards_by_queue: {queues}")

            # Presets (numeric IDs only, no names)
            lines.append("")
            lines.append("--- presets ---")
            default_on = bool((config or {}).get("presets_without_a_choice_use_rwkv", False))
            for conf in col.decks.all_config():
                cid = int(conf.get("id", 0))
                ps = settings.preset_settings(conf, default_on)
                rwkv_raw = conf.get(settings.PRESET_KEY)
                fsrs_raw = conf.get(settings.PRESET_FSRS_KEY)
                rev_cfg = conf.get("rev") or {}
                new_cfg = conf.get("new") or {}
                lines.append(
                    f"preset {cid}: rwkv_instant={ps.enabled} rwkv_curve={isinstance(rwkv_raw, dict) and rwkv_raw.get('rwkv_review_enabled') is True} "
                    f"dr={conf.get('desiredRetention')!r} rev_order={ps.review_order} "
                    f"rev_per_day={rev_cfg.get('perDay')!r} new_per_day={new_cfg.get('perDay')!r} "
                    f"min_per_day={ps.minimum_per_day} min_other={ps.min_other_answers} min_secs={ps.min_seconds} "
                    f"ignore_same_day_limit={ps.ignore_limit_same_day} bury_rev={rev_cfg.get('bury')!r}"
                )
                if isinstance(rwkv_raw, dict) and rwkv_raw:
                    lines.append(f"  jschoreels.rwkv: {json.dumps(_safe_scalar(rwkv_raw), sort_keys=True)}")
                if isinstance(fsrs_raw, dict) and fsrs_raw:
                    lines.append(f"  jschoreels.fsrs: {json.dumps(_safe_scalar(fsrs_raw), sort_keys=True)}")

            # Per-deck counts: stock unpatched vs patched vs model due_by_deck
            lines.append("")
            lines.append("--- decks ---")
            stock_tree_fn: Callable[..., Any] = patch._original_tree or col.sched.deck_due_tree
            stock_map = _tree_map(stock_tree_fn(col.sched) if patch._original_tree else col.sched.deck_due_tree())
            patched_map = _tree_map(col.sched.deck_due_tree()) if patch._original_tree else stock_map
            model_due = session.due_by_deck() if session is not None and session.ready else {}
            sess_decks = session.decks() if session is not None and session.ready else {}
            uncapped = dict(patch.state.uncapped_by_deck)
            raw_decks = {int(d["id"]): d for d in col.decks.all()}
            for did in sorted(raw_decks):
                d = raw_decks[did]
                st = stock_map.get(did)
                pt = patched_map.get(did)
                sd = sess_decks.get(did)
                # Keep output focused: include decks with any due/cards/limit activity or RWKV enabled
                if not any((
                    st and (st[0] or st[1] or st[2] or st[3]),
                    pt and (pt[0] or pt[1] or pt[2] or pt[3]),
                    model_due.get(did, 0),
                    uncapped.get(did, 0),
                    sd and sd.preset.enabled,
                )):
                    continue
                own_dr = d.get("desiredRetention")
                rev_today = d.get("revToday")
                rev_lim = d.get("reviewLimit")
                rev_lim_today = d.get("reviewLimitToday")
                lines.append(
                    f"deck {did}: parent={sd.parent if sd else None} conf={d.get('conf')} dyn={bool(d.get('dyn'))} "
                    f"rwkv={sd.preset.enabled if sd else None} target={sd.target if sd else None} own_dr={own_dr!r} "
                    f"stock_rev={st[2] if st else None}(unc={st[3] if st else None}) "
                    f"patched_rev={pt[2] if pt else None}(new={pt[0] if pt else None},lrn={pt[1] if pt else None}) "
                    f"rwkv_direct_due={model_due.get(did, 0)} uncapped_incl={uncapped.get(did)} "
                    f"left={sd.left if sd else None} done={sd.done if sd else None} "
                    f"revToday={rev_today!r} revLim={rev_lim!r} revLimToday={rev_lim_today!r}"
                )

            # Recall distribution & sample due cards (numeric IDs only)
            if session is not None and session.ready:
                lines.append("")
                lines.append("--- recall summary ---")
                day_start_ms = (day_cutoff - 86_400) * 1000
                total_cards = on_cards = scored = unscored_due = unscored_future = not_finite = 0
                due_total = pulled_in = pushed_out = near_boundary = answered_today_due = 0
                samples: list[tuple[float, int, int, int, int, float, bool]] = []
                with session._lock:
                    scores = dict(session.scores)
                    cards = dict(session.cards)
                    popped = set(session._popped)
                    last_answer = dict(session.last_answer)
                total_cards = len(cards)
                for cid, card in cards.items():
                    if not card.on or cid in popped:
                        continue
                    on_cards += 1
                    p = scores.get(cid)
                    fsrs_due = card.due <= today
                    if p is None:
                        if fsrs_due:
                            unscored_due += 1
                        else:
                            unscored_future += 1
                        continue
                    scored += 1
                    if not math.isfinite(p):
                        not_finite += 1
                        continue
                    if abs(p - card.target) <= 0.02:
                        near_boundary += 1
                    last = last_answer.get(cid)
                    ans_today = last is not None and last >= day_start_ms
                    if p <= card.target:
                        due_total += 1
                        if ans_today:
                            answered_today_due += 1
                        if not fsrs_due:
                            pulled_in += 1
                        samples.append((p, cid, card.deck, card.due - today, card.interval, card.target, ans_today))
                    elif fsrs_due:
                        pushed_out += 1
                lines.append(
                    f"review_cards={total_cards} rwkv_on={on_cards} popped={len(popped)} "
                    f"scored={scored} unscored_due={unscored_due} unscored_future={unscored_future} "
                    f"not_finite={not_finite}"
                )
                lines.append(
                    f"p<=target={due_total} (answered_today={answered_today_due}, pulled_in_before_due={pulled_in}) "
                    f"p>target_but_anki_due={pushed_out} within_0.02_of_target={near_boundary}"
                )
                if samples:
                    samples.sort()
                    pick = samples[:3] + (samples[-2:] if len(samples) > 3 else [])
                    seen: set[int] = set()
                    lines.append("sample_due_cards (lowest & highest recall among due):")
                    for p, cid, did, due_delta, ivl, target, ans_today in pick:
                        if cid in seen:
                            continue
                        seen.add(cid)
                        lines.append(
                            f"  cid:{cid} deck={did} recall={p:.4f} target={target:.4f} "
                            f"due_delta={due_delta} ivl={ivl} answered_today={ans_today}"
                        )
        except Exception as err:
            lines.append(f"collection_diagnostics_error={err!r}")

    # --- Patch state ---
    lines.append("")
    lines.append("--- patch ---")
    med_ms = f"{statistics.median(patch.state.durations) * 1000:.1f}ms" if patch.state.durations else "n/a"
    lines.append(
        f"asked={patch.state.asked} skipped={patch.state.skipped} flips={patch.state.flips} "
        f"refused={patch.state.refused} fell_back={patch.state.fell_back} "
        f"through_filtered={patch.state.through_filtered} shown={patch.state.shown} "
        f"uncapped={patch.state.uncapped} queue_med={med_ms} (n={len(patch.state.durations)})"
    )

    # --- Engine log tail ---
    log_lines = _read_engine_log(state_dir)
    if log_lines:
        lines.append("")
        lines.append(f"--- engine.log (last {len(log_lines)} lines) ---")
        lines.extend(log_lines)

    return "\n".join(lines) + "\n"

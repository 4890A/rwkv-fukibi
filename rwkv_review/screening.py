"""Which cards a fast query must be confirmed for.

The WebAssembly engine computes its state exactly as the fork does on
Windows (engine/wasm/ucrt-math), which makes a query of every card several
times slower than it was. A query does not carry anything forward, so from
that exact state a query in the engine's fast arithmetic (`fast` in
`Engine.query`) differs from the exact one by a unit in the last place
(measured: at most 1.2e-7). The full refresh therefore predicts every card
fast and predicts again exactly, at the same moment, the cards whose exact
value can decide something:

- every card within `margin` of its target, or below it: which cards are
  due, and their order;
- of the others, the `lowest` with the lowest predictions and those within
  `margin` of the last of them: the cards a daily minimum still takes beyond
  the due ones, in their order (session.py adds what each deck's minimum
  still needs to a slack).

A sample of the other cards is predicted exactly too, as a running check of
the margin (`session.py`).
"""

from __future__ import annotations

from typing import Iterable, Mapping


def cards_to_confirm(fast: Mapping[int, float], targets: Mapping[int, float], margin: float, lowest: int) -> set[int]:
    """The cards of `fast` (card -> fast prediction) to predict exactly."""
    chosen = {cid for cid, p in fast.items() if p <= targets.get(cid, 0.0) + margin}
    # beyond those: the lowest of the rest, as a daily minimum takes them
    rest = sorted(((p, cid) for cid, p in fast.items() if cid not in chosen))
    if lowest > 0 and rest:
        last = rest[min(lowest, len(rest)) - 1][0]
        for p, cid in rest:
            if p > last + margin:
                break
            chosen.add(cid)
    return chosen


def worst_difference(fast: Mapping[int, float], exact: Mapping[int, float], cards: Iterable[int]) -> float:
    """The largest difference between the fast and the exact prediction of
    `cards` (where both have one)."""
    worst = 0.0
    for cid in cards:
        if cid in fast and cid in exact:
            worst = max(worst, abs(fast[cid] - exact[cid]))
    return worst

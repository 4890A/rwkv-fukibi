"""Compares two engine runs of the same input.

    python compare.py <out A> <out B> [--target 0.85]
        the last line of each: a query's reply; how many cards are equal bit
        for bit, how far apart the rest are, and how many are at or below the
        target in each
    python compare.py --predictions <predictions A> <predictions B>
        the files of the `predictions` option: the first review whose
        prediction differs (where two engines part)
"""

from __future__ import annotations

import json
import sys


def query(path: str) -> dict[int, float]:
    with open(path, encoding="utf8") as f:
        reply = json.loads(f.read().strip().splitlines()[-1])
    return {card: p for card, p in zip(reply["cards"], reply["p_recall"]) if p is not None}


def predictions(path: str) -> list[str]:
    with open(path, encoding="utf8") as f:
        return [line.strip() for line in f if line[:1].isdigit()]


def main() -> None:
    args = sys.argv[1:]
    if args and args[0] == "--predictions":
        a, b = predictions(args[1]), predictions(args[2])
        first = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), None)
        print(f"{len(a)} and {len(b)} predictions; differing: {sum(x != y for x, y in zip(a, b))}")
        if first is not None:
            print(f"first difference at review {first}: {a[first]}  vs  {b[first]}")
        return
    target = 0.85
    if "--target" in args:
        i = args.index("--target")
        target = float(args[i + 1])
        del args[i : i + 2]
    a, b = query(args[0]), query(args[1])
    common = [c for c in a if c in b]
    diffs = [abs(a[c] - b[c]) for c in common]
    print(f"cards {len(common)}; equal bit for bit {sum(d == 0 for d in diffs)}")
    if diffs:
        print(f"difference: mean {sum(diffs) / len(diffs):.6f}, max {max(diffs):.6f}")
    print(f"at or below {target}: {sum(p <= target for p in a.values())} and {sum(p <= target for p in b.values())}")


if __name__ == "__main__":
    main()

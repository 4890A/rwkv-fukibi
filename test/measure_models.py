"""What each model costs in the add-on, on the tests' made-up collection.

    python measure_models.py [kind ...]

For every model the add-on carries: the time to replay the whole history, the
time to predict every card in the review queue, the size of the saved state,
the time to load it again, and (on Linux) the engine's memory. Not a test:
it prints a table. Needs what test_library.py needs (see common.py).
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import common  # noqa: E402
import synthetic  # noqa: E402

WORK = tempfile.mkdtemp(prefix="rwkv-addon-measure-")
sys.path.insert(0, os.path.dirname(common.assemble(WORK)))

from anki.collection import Collection  # noqa: E402

from rwkv_review import history, models  # noqa: E402
from rwkv_review.session import Session  # noqa: E402


def memory(pid: int) -> tuple[float, float]:
    """(peak, now) of a process in MB, where /proc says."""
    try:
        fields = dict(line.split(":", 1) for line in open(f"/proc/{pid}/status"))
        return int(fields["VmHWM"].split()[0]) / 1024, int(fields["VmRSS"].split()[0]) / 1024
    except (OSError, KeyError, ValueError):
        return float("nan"), float("nan")


def main() -> None:
    path = os.path.join(WORK, "collection.anki2")
    info = synthetic.build(path)
    history.day0 = lambda col: synthetic.DAY0
    col = Collection(path)
    kinds = sys.argv[1:] or list(models.ENGINE_KINDS)
    print(f"{info['cards']} cards, {info['answers']} answers; state precision {models.DEFAULT_PRECISION}")
    print("| Model | Replay | Reviews/s | Predict all | Per card | State file | Load | Engine peak | Engine at rest |")
    print("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for kind in kinds:
        state_dir = os.path.join(WORK, "state-" + kind)
        session = Session(col, state_dir, {"model": kind})
        session.start()
        pid = session.engine._proc.pid if session.engine._proc is not None else 0  # (0: a WebAssembly engine, which has no process of its own)
        cards = sorted(session.cards)  # every card in the review queue
        times = []
        for _ in range(5):
            started = time.time()
            session.engine.query(cards, int(time.time() * 1000))
            times.append(time.time() - started)
        predict = sorted(times)[len(times) // 2]
        peak, rest = memory(pid)
        size = os.path.getsize(session.state_path)
        replay, count = session.timings["replay"], session.count
        session.close()
        again = Session(col, state_dir, {"model": kind})
        again.start()
        loaded = again.timings.get("load_state", float("nan"))
        assert again.timings["replayed"] == 0, "the saved state was not used"
        again.close()
        print(
            f"| {kind} | {replay:.1f} s | {count / replay:,.0f} | {predict * 1000:.0f} ms ({len(cards):,} cards) | {predict / len(cards) * 1e6:.0f} µs | "
            f"{size / 1e6:.1f} MB | {loaded:.2f} s | {peak:.0f} MB | {rest:.0f} MB |"
        )
    col.close()
    shutil.rmtree(WORK, ignore_errors=True)


if __name__ == "__main__":
    main()

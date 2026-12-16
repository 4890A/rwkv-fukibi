"""Writes the engine's input for a collection as the add-on sends it: every review
the model sees (rwkv_review/history.py, the add-on's own reading of the review
log), then one query of the review cards of a deck and its subdecks.

    python make_input.py <collection.anki2 or unzipped .colpkg's database> <out.ndjson>
        [--deck NAME] [--now MS] [--day0 SECONDS] [--raw]

--now: the query's time in milliseconds (default: now). Give the same value to
compare runs made at different times.
--day0: the start of the collection's day 0 as Anki's scheduler gives it
(`timing.next_day_at - (timing.days_elapsed + 1) * 86400`); by default worked
out from the collection's creation, its "rollover" and this machine's time zone.
--raw: the review log's own types for same-day repeats (as the fork reads a log
that stock Anki wrote), not the types the add-on gives them (history.fed_type).

Reads the database only (sqlite3, read-only).
"""

from __future__ import annotations

import argparse
import datetime
import importlib.util
import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def history_module():
    spec = importlib.util.spec_from_file_location("history", ROOT / "rwkv_review" / "history.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def varint(data: bytes, i: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        byte = data[i]
        i += 1
        result |= (byte & 0x7F) << shift
        shift += 7
        if byte < 0x80:
            return result, i


def deck_presets(db: sqlite3.Connection) -> dict[int, int]:
    """Each normal deck's preset, from the deck's `kind` (DeckKind.normal.config_id)."""
    out: dict[int, int] = {}
    for did, kind in db.execute("select id, kind from decks"):
        if not kind or kind[0] != 0x0A:  # field 1, normal
            continue
        length, i = varint(kind, 1)
        inner, j, conf = kind[i : i + length], 0, 1
        while j < len(inner):
            key, j = varint(inner, j)
            if key & 7 == 0:
                value, j = varint(inner, j)
                if key >> 3 == 1:
                    conf = value
            elif key & 7 == 2:
                skip, j = varint(inner, j)
                j += skip
            else:
                j += 4 if key & 7 == 5 else 8
        out[did] = conf
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("collection")
    parser.add_argument("out")
    parser.add_argument("--deck", default=None)
    parser.add_argument("--now", type=int, default=None)
    parser.add_argument("--day0", type=int, default=None)
    parser.add_argument("--raw", action="store_true")
    args = parser.parse_args()

    history = history_module()
    db = sqlite3.connect(f"file:{args.collection}?mode=ro", uri=True)
    db.create_collation("unicase", lambda a, b: (a.lower() > b.lower()) - (a.lower() < b.lower()))

    class Col:
        class db:  # noqa: N801 (as history.py calls it)
            @staticmethod
            def all(sql, *params):
                return db.execute(sql, params).fetchall()

    day0 = args.day0
    if day0 is None:
        config = dict(db.execute("select key, cast(val as text) from config").fetchall())
        rollover = int(json.loads(config.get("rollover", "4")))
        crt = db.execute("select crt from col").fetchone()[0]
        local = datetime.datetime.now().astimezone().tzinfo
        created = datetime.datetime.fromtimestamp(crt - rollover * 3600, local).date()
        day0 = int(datetime.datetime(created.year, created.month, created.day, rollover, tzinfo=local).timestamp())

    reviews = history.reviews(Col(), start_of_day0=day0)
    if args.raw:
        reviews = [r._replace(kind=0 if r.kind == 0 else r.log + 1) for r in reviews]
    presets = deck_presets(db)
    if args.deck:
        rows = db.execute(
            "select id from cards where queue = 2 and did in "
            "(select id from decks where name = ? or name like ? || char(31) || '%')",
            (args.deck, args.deck),
        )
    else:
        rows = db.execute("select id from cards where queue = 2")
    cards = [cid for (cid,) in rows]
    now = args.now if args.now is not None else int(time.time() * 1000)
    with open(args.out, "w", encoding="utf8", newline="\n") as f:
        for r in reviews:
            f.write(
                '{"op":"review","id":%d,"card":%d,"note":%d,"deck":%d,"preset":%d,"t":%d,"rating":%d,"ms":%d,"kind":"%s"}\n'
                % (r.id, r.card, r.note, r.deck, presets.get(r.deck, 1), r.id, r.rating, r.ms, history.KINDS[r.kind])
            )
        f.write(json.dumps({"op": "query", "cards": cards, "t": now}) + "\n")
    print(f"{len(reviews)} reviews, {len(cards)} cards, day0 {day0}, now {now}", file=sys.stderr)


if __name__ == "__main__":
    main()

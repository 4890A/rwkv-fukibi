"""The fork's RWKV search terms (B1, B2) and filtered decks built with them (S23).

The fork's search grammar (rslib/src/search/parser.rs) has four terms that
stock Anki does not know:

    prop:rwkv:r<0.9        RWKV-Instant's recall now ("<=", ">=", "!=", "=", "<", ">")
    prop:rwkv-curve:r<0.9  RWKV-Curve's recall now, by its forgetting curve
    is:rwkv:due            due by RWKV-Instant's rules
    is:rwkv-curve:due      due by RWKV-Curve's interval

The fork answers them from scores made just before the search
(qt/aqt/rwkv_scheduler.py `prepare_stats_retrievability_scores`,
`_rwkv_stats_graph_scores_for_search`; rslib/src/search/mod.rs,
`setup_exact_retrievability_table`, `setup_rwkv_due_table`). Stock Anki's
backend rejects them, so wherever the add-on gets to see a search before the
backend does, it parses the search as the fork's parser does, scores the
cards that could match (one engine request for all of them), and hands the
backend the same search with each RWKV term replaced by the card ids that
satisfy it (`cid:`). Everything else in the search, its order and the notes
mode stay the backend's.

A card without a score does not match a `prop:` term, negated or not (in the
fork's SQL the score is NULL there); `is:` terms are true or false for every
card. To keep that through negations, the search is rewritten with the
negations pushed down to the terms: a negated `prop:` term becomes the ids of
the scored cards that do not satisfy it.

Where the add-on sees a search: `Collection.find_cards` and `find_notes`
(the Browser, and any add-on), `Collection.build_search_string`,
`join_searches` and `replace_in_search_node` (normalising a search, as the
Browser and the filtered deck window do), the statistics page's search, and
filtered decks (`add_or_update_filtered_deck`, `rebuild_filtered_deck`).
Anywhere else the backend sees the term and fails as it fails for any term it
does not know.

A filtered deck keeps the fork's search text in its options: it is built from
the rewritten search, and the text is put back right after, in the same undo
step.

A filtered deck ordered by retrievability is built by filtered_order.py,
with the fork's order by RWKV recall. Nothing here writes to cards, notes or
the review log (filtered_order.py gives the cards it moved their places in
the deck).
"""

from __future__ import annotations

import json
import re
import struct
import threading
import time
from decimal import Decimal
from typing import Any, Callable, Iterable, NamedTuple, Sequence

from . import filtered_order, settings

_SPACE = " \u3000"
_F32 = struct.Struct("f")
INSTANT, CURVE = "rwkv:r", "rwkv-curve:r"
DUE, CURVE_DUE = "rwkv:due", "rwkv-curve:due"
FSRS_DUE, PLAIN_DUE = "fsrs:due", "due"
INSTANT_PRESET = "rwkv:instant_preset"
_OPERATORS = ("<=", ">=", "!=", "=", "<", ">")  # in the order the fork's parser tries them
# Rust's `str::parse::<f32>`
_RUST_FLOAT = re.compile(r"[+-]?(?:(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?|inf|infinity|nan)", re.IGNORECASE)
_ANSWER = "r.ease between 1 and 4 and r.type in (0, 1, 2, 3, 4, 5) and not (r.type = 3 and r.factor = 0)"
_STATES = {0: "new", 1: "learning", 2: "review", 3: "relearning"}
# what the fork says when a filtered deck cannot be built (ftl/qt/qt-misc.ftl)
PREPARATION_FAILED = "RWKV retrievability scores could not be prepared, so the filtered deck was not rebuilt."
# the fork's question before a filtered deck whose search needs the state (qt/aqt/rwkv_filtered_deck.py)
COLD_TITLE = "RWKV State"
COLD_TEXT = (
    "This filtered deck's search uses RWKV values, so the RWKV state "
    "is needed to choose its cards, but it is not ready. Building it "
    "replays your whole review history and can take several minutes.\n\n"
    "Build the RWKV state first (with progress) and then the deck?"
)
COLD_BUILD = "Build RWKV State"
# and before one sorted by retrievability (the same place)
ORDER_COLD_TEXT = (
    "This filtered deck is sorted by retrievability, but the RWKV state "
    "is not ready. Building it replays your whole review history and "
    "can take several minutes.\n\n"
    "Build the RWKV state first (with progress) and then the deck, or "
    "build the deck now in FSRS retrievability order."
)
ORDER_COLD_FSRS = "Build Deck Now in FSRS Order"
WAIT_FOR_START_SECS = 120.0  # the fork's _RWKV_STATS_WARMUP_WAIT_TIMEOUT_SECS


def _now_ms() -> int:
    """When cards are scored (the tests hold it still)."""
    return int(time.time() * 1000)


def f32(value: float) -> float:
    try:
        return _F32.unpack(_F32.pack(value))[0]
    except OverflowError:
        return float("inf") if value > 0 else float("-inf")


def rust_display(value: float) -> str:
    """An f32 as Rust's `{}` writes it: the shortest digits that read back as
    the same f32, never with an exponent."""
    if value != value:
        return "NaN"
    if value in (float("inf"), float("-inf")):
        return "inf" if value > 0 else "-inf"
    for digits in range(1, 18):
        text = "%.*g" % (digits, value)
        if f32(float(text)) == value:
            break
    out = format(Decimal(text), "f")
    if "." in out:
        out = out.rstrip("0").rstrip(".")
    if out in ("-0", "0") and str(value).startswith("-"):
        return "-0"
    return out or "0"


# ---- the fork's grammar, as far as structure goes --------------------------------


class Leaf(NamedTuple):
    """One search term, as written (`source`, at `start` of the search)."""

    source: str
    start: int
    kind: str = "other"  # "prop", "due", "fsrs_due", "plain_due", "new", "other"
    term: str = ""  # INSTANT, CURVE, DUE, CURVE_DUE, FSRS_DUE or PLAIN_DUE
    operator: str = ""
    value: float = 0.0  # the number as the fork's SQL compares with it
    text: str = ""  # the term as the fork writes it back (normalize_search)

    @property
    def rwkv(self) -> bool:
        return self.kind in ("prop", "due", "fsrs_due")

    @property
    def needs_rewrite(self) -> bool:
        return self.kind in ("prop", "due", "fsrs_due", "plain_due")


class _Error(Exception):
    """Where the fork's parser would not go on (nom's recoverable `Error`)."""


class Unparsed(Exception):
    """The search is not well formed: the backend says why. `leaves`: the
    terms read before the place."""

    def __init__(self, leaves: list[Leaf]):
        super().__init__("unparsed")
        self.leaves = leaves


class BadTerm(Exception):
    """A prop:rwkv… term the fork's parser refuses: `message` is the fork's.
    `before`: the terms written before it."""

    def __init__(self, message: str, before: list[Leaf]):
        super().__init__(message)
        self.message = message
        self.before = before


def _ascii_lower(text: str) -> str:
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in text)


class _Parser:
    """The fork's `parse` (rslib/src/search/parser.rs: `group_inner`, `node`,
    `negated_node`, `group`, `text`, `quoted_term`, `partially_quoted_term`,
    `unquoted_term`), which is stock Anki's but for the terms. A node is
    ("leaf", Leaf), ("not", node), ("group", [node, "and"/"or", node, …])."""

    def __init__(self, text: str, tr: Any):
        self.s = re.sub(r"\s", " ", text)
        self.tr = tr
        self.leaves: list[Leaf] = []

    def parse(self) -> list[Any]:
        s = self.s
        start = len(s) - len(s.lstrip())
        end = len(s.rstrip())
        self.s = s = s[:end]
        if start >= end:
            return []
        try:
            pos, items = self.group_inner(start)
        except _Error:
            raise Unparsed(self.leaves)
        if pos != len(s):
            raise Unparsed(self.leaves)  # an unmatched ")"
        return items

    def skip(self, pos: int) -> int:
        while pos < len(self.s) and self.s[pos] in _SPACE:
            pos += 1
        return pos

    def group_inner(self, pos: int) -> tuple[int, list[Any]]:
        items: list[Any] = []
        while True:
            try:
                pos, node = self.node(pos)
            except _Error:
                break
            if len(items) % 2 == 0:
                if node in ("and", "or"):
                    raise Unparsed(self.leaves)  # MisplacedAnd / MisplacedOr
            elif node not in ("and", "or"):
                items.append("and")
            items.append(node)
        if items and items[-1] in ("and", "or"):
            raise Unparsed(self.leaves)
        return self.skip(pos), items

    def node(self, pos: int) -> tuple[int, Any]:
        pos = self.skip(pos)
        try:
            return self.negated(pos)
        except _Error:
            pass
        try:
            return self.group(pos)
        except _Error:
            pass
        return self.text(pos)

    def negated(self, pos: int) -> tuple[int, Any]:
        if pos >= len(self.s) or self.s[pos] != "-":
            raise _Error
        try:
            end, inner = self.group(pos + 1)
        except _Error:
            end, inner = self.text(pos + 1)
        if inner in ("and", "or"):
            raise Unparsed(self.leaves)  # "-and": the backend's to judge
        return end, ("not", inner)

    def group(self, pos: int) -> tuple[int, Any]:
        if pos >= len(self.s) or self.s[pos] != "(":
            raise _Error
        end, items = self.group_inner(pos + 1)
        if end < len(self.s) and self.s[end] == ")":
            if not items:
                raise Unparsed(self.leaves)  # EmptyGroup
            return end + 1, ("group", items)
        raise Unparsed(self.leaves)  # UnclosedGroup

    def quoted(self, pos: int) -> tuple[int, str]:
        """`quoted_term_str`: (end, inside)."""
        s = self.s
        if pos >= len(s) or s[pos] != '"':
            raise _Error
        i = pos + 1
        while i < len(s) and s[i] != '"':
            if s[i] == "\\":
                if i + 1 >= len(s):
                    raise Unparsed(self.leaves)  # UnclosedQuote
                i += 2
            else:
                i += 1
        if i == pos + 1 or i >= len(s):
            raise Unparsed(self.leaves)  # EmptyQuote, UnclosedQuote
        return i + 1, s[pos + 1 : i]

    def text(self, pos: int) -> tuple[int, Any]:
        s = self.s
        if pos < len(s) and s[pos] == '"':
            end, inside = self.quoted(pos)
            return end, self.leaf(pos, end, inside)
        # partially quoted: key:"…"
        i = pos
        escaped = False
        while i < len(s):
            c = s[i]
            if c == "\\":
                if i + 1 < len(s) and s[i + 1] not in _SPACE:
                    i += 2
                    continue
                escaped = True
                break
            if c in '"(): \u3000':
                break
            i += 1
        if not escaped and i > pos and i + 1 < len(s) and s[i] == ":" and s[i + 1] == '"':
            end, inside = self.quoted(i + 1)
            return end, self.leaf(pos, end, None, key=s[pos:i], value=inside)
        # unquoted, up to a space or an unescaped ", ( or )
        i = pos
        while i < len(s):
            c = s[i]
            if c == "\\":
                if i + 1 < len(s) and s[i + 1] not in _SPACE:
                    i += 2
                    continue
                raise Unparsed(self.leaves)  # UnknownEscape
            if c in '"() \u3000':
                break
            i += 1
        if i == pos:
            raise _Error
        term = s[pos:i]
        if _ascii_lower(term) == "and":
            return i, "and"
        if _ascii_lower(term) == "or":
            return i, "or"
        return i, self.leaf(pos, i, term)

    def leaf(self, start: int, end: int, inside: str | None, key: str | None = None, value: str | None = None) -> Any:
        source = self.s[start:end]
        if inside is not None:
            # `search_node_for_text`: the key is what comes before the first unescaped ":"
            i = 0
            while i < len(inside) and inside[i] != ":":
                i += 2 if inside[i] == "\\" else 1
            if i == 0:
                raise Unparsed(self.leaves)  # MissingKey
            if i >= len(inside):
                found = Leaf(source, start)
                self.leaves.append(found)
                return ("leaf", found)
            key, value = inside[:i], inside[i + 1 :]
        assert key is not None and value is not None
        found = self.classify(source, start, _ascii_lower(key), value)
        self.leaves.append(found)
        return ("leaf", found)

    def classify(self, source: str, start: int, key: str, value: str) -> Leaf:
        if key == "is":
            if value in (DUE, CURVE_DUE):
                return Leaf(source, start, "due", value, text=f"is:{value}")
            if value == FSRS_DUE:
                return Leaf(source, start, "fsrs_due", value, text=f"is:{value}")
            if value == PLAIN_DUE:
                return Leaf(source, start, "plain_due", value, text="is:due")
            if value == "new":
                return Leaf(source, start, "new")
            return Leaf(source, start)
        if key != "prop" or not value.startswith(("rwkv:r", "rwkv-curve:r")):
            return Leaf(source, start)
        term = CURVE if value.startswith(CURVE) else INSTANT
        tail = value[len(term) :]
        operator = next((op for op in _OPERATORS if tail.startswith(op)), None)
        tr = self.tr
        if operator is None:
            raise BadTerm(tr.search_invalid_search(reason=tr.search_invalid_prop_operator(val=term)), list(self.leaves))
        number = tail[len(operator) :]
        if not _RUST_FLOAT.fullmatch(number):
            reason = tr.search_invalid_number(context=value.replace("`", "'"), provided=number.replace("`", "'"))
            raise BadTerm(tr.search_invalid_search(reason=reason), list(self.leaves))
        parsed = f32(float(number))
        shown = rust_display(parsed)
        # the fork's SQL compares the stored score with the number it wrote, read as a double
        compared = float(shown) if parsed == parsed and abs(parsed) != float("inf") else float("nan")
        return Leaf(source, start, "prop", term, operator, compared, f"prop:{term}{operator}{shown}")


def parse(text: str, tr: Any) -> tuple[list[Any], list[Leaf]]:
    """The search's nodes and its terms in order. Unparsed or BadTerm."""
    parser = _Parser(text, tr)
    items = parser.parse()
    return items, parser.leaves


def mentions_rwkv(text: str) -> bool:
    """Whether the search could hold one of the fork's RWKV/FSRS-due terms (a quick look)."""
    return isinstance(text, str) and ("rwkv" in text or "fsrs:due" in text)


def mentions_plain_due(text: str) -> bool:
    """Whether the search could hold `is:due` (which follows RWKV-Instant when active)."""
    return isinstance(text, str) and "due" in text.lower()


def _walk(items: list[Any], positive: bool = True) -> Iterable[tuple[Leaf, bool]]:
    for item in items:
        if isinstance(item, str):
            continue
        yield from _walk_node(item, positive)


def _walk_node(node: Any, positive: bool) -> Iterable[tuple[Leaf, bool]]:
    if node[0] == "leaf":
        yield node[1], positive
    elif node[0] == "not":
        yield from _walk_node(node[1], not positive)
    else:
        yield from _walk(node[1], positive)


# ---- writing the search out again -------------------------------------------------


def _ids(found: Iterable[int]) -> str:
    ids = sorted(set(found))
    return "cid:" + (",".join(str(int(i)) for i in ids) if ids else "0")


class Matches(NamedTuple):
    """What each term means for the cards: `scores` the cards with a score of
    each kind (INSTANT, CURVE), `due` the cards due by each kind (DUE,
    CURVE_DUE)."""

    scores: dict[str, dict[int, float]]
    due: dict[str, set[int]]


def _compare(score: float, operator: str, value: float) -> bool:
    if operator == "<":
        return score < value
    if operator == ">":
        return score > value
    if operator == "<=":
        return score <= value
    if operator == ">=":
        return score >= value
    if operator == "=":
        return score == value
    return score != value


def _leaf_text(leaf: Leaf, positive: bool, matches: Matches | None) -> str:
    if not leaf.needs_rewrite:
        return leaf.source if positive else "-" + leaf.source
    if leaf.kind == "fsrs_due":
        return "is:due" if positive else "-is:due"
    if matches is None:  # the widest search: every card could match
        return "deck:*"
    if leaf.kind == "plain_due":
        preset_ids = matches.due.get(INSTANT_PRESET, ())
        if not preset_ids:
            return "is:due" if positive else "-is:due"
        due_ids = _ids(matches.due.get(DUE, ()))
        in_preset = _ids(preset_ids)
        if positive:
            return f"({due_ids} OR (-{in_preset} is:due))"
        return f"(-{due_ids} (-is:due OR {in_preset}))"
    if leaf.kind == "due":
        found = _ids(matches.due.get(leaf.term, ()))
        return found if positive else "-" + found
    if leaf.value != leaf.value:
        return "cid:0"  # inf or NaN: the fork's SQL fails there; nothing matches here
    scores = matches.scores.get(leaf.term, {})
    # NULL for a card without a score: neither the term nor its negation holds
    return _ids(cid for cid, score in scores.items() if _compare(score, leaf.operator, leaf.value) == positive)


def _node_text(node: Any, positive: bool, matches: Matches | None) -> str:
    if node[0] == "leaf":
        return _leaf_text(node[1], positive, matches)
    if node[0] == "not":
        return _node_text(node[1], not positive, matches)
    return _items_text(node[1], positive, matches)


def _items_text(items: list[Any], positive: bool, matches: Matches | None) -> str:
    """A group: "and" binds before "or", as in the backend's SQL. Written with
    the negation pushed inside (De Morgan), each part in brackets."""
    parts: list[list[Any]] = [[]]
    for item in items:
        if item == "or":
            parts.append([])
        elif item != "and":
            parts[-1].append(item)
    if positive:
        return "(" + " OR ".join("(" + " ".join(_node_text(n, True, matches) for n in part) + ")" for part in parts) + ")"
    return "(" + " ".join("(" + " OR ".join(_node_text(n, False, matches) for n in part) + ")" for part in parts) + ")"


def rewritten(items: list[Any], matches: Matches | None) -> str:
    """The search with every RWKV term replaced by the cards it holds for
    (`matches`), or by every card (None: what could match at all, the
    fork's `broaden_retrievability_properties`)."""
    return _items_text(items, True, matches) if items else ""


def _with_placeholders(text: str, leaves: list[Leaf], base: int) -> tuple[str, dict[str, str]]:
    """The search with each RWKV term replaced by a term stock Anki accepts
    and writes back as it is."""
    out, at, back = [], 0, {}
    s = re.sub(r"\s", " ", text)
    for leaf in leaves:
        if not leaf.rwkv:
            continue
        stand_in = f"cid:{base + len(back)}"
        back[stand_in] = leaf.text
        out.append(s[at : leaf.start])
        out.append(stand_in)
        at = leaf.start + len(leaf.source)
    out.append(s[at:])
    return "".join(out), back


_PLACEHOLDER_BASE = 917_351_000_000_000_000
_PLACEHOLDER = re.compile(r"cid:(9173510000000\d{5})(?![\d,])")


def _restore(text: str, back: dict[str, str]) -> str:
    return _PLACEHOLDER.sub(lambda m: back.get(m.group(0), m.group(0)), text)


# ---- scoring --------------------------------------------------------------------


class _Need(NamedTuple):
    terms: frozenset[str]
    include_new: bool


def needs(items: list[Any]) -> _Need:
    terms, new = set(), False
    for leaf, positive in _walk(items):
        if leaf.kind in ("prop", "due", "plain_due"):
            terms.add(leaf.term)
        elif leaf.kind == "new" and positive:
            new = True  # the fork's `search_explicitly_includes_new_cards`
    return _Need(frozenset(terms), new)


def includes_new(search: str) -> bool:
    """Whether `search` positively asks for `is:new` (ignoring negated `-is:new`)."""
    if "is:new" not in search.lower():
        return False
    try:
        return needs(parse(search)).include_new
    except Unparsed:
        return True


def _parents(col: Any) -> dict[int, int | None]:
    rows = col.decks.all_names_and_ids()
    ids = {row.name: int(row.id) for row in rows}
    return {int(row.id): ids.get(row.name.rsplit("::", 1)[0]) if "::" in row.name else None for row in rows}


def _last_review_secs(col: Any, rows: list[tuple], known_ms: dict[int, int] | None = None) -> dict[int, int]:
    """When each card was last answered: the time Anki keeps in the card,
    else the session's known last answer time, else the review log's last
    answer (the fork's `rwkv_last_review_time`)."""
    out: dict[int, int] = {}
    missing = []
    for cid, data in rows:
        lrt = None
        if data and "lrt" in data:
            try:
                lrt = json.loads(data).get("lrt")
            except ValueError:
                lrt = None
        if isinstance(lrt, int) and lrt > 0:
            out[cid] = lrt
        elif known_ms is not None and cid in known_ms:
            out[cid] = known_ms[cid] // 1000
        else:
            missing.append(cid)
    for index in range(0, len(missing), 20_000):
        part = ",".join(str(int(c)) for c in missing[index : index + 20_000])
        for cid, last in col.db.all(f"select r.cid, max(r.id) / 1000 from revlog r where r.cid in ({part}) and {_ANSWER} group by r.cid"):
            out[cid] = int(last)
    return out


def _recent_answers(col: Any, wanted: dict[int, int], parents: dict[int, int | None]) -> dict[int, set[int]]:
    """For each deck in `wanted` (deck -> N): the cards of the last N answers
    made in it and its subdecks, as the fork's `_revlog_intervening_reviews_by_card_id`
    reads them (a card counts where its own deck is). One walk back through
    the review log for all of them."""
    out: dict[int, set[int]] = {deck: set() for deck in wanted}
    counts = dict.fromkeys(wanted, 0)
    open_ = {deck for deck, n in wanted.items() if n > 0}
    if open_:
        # Drop any deck subtree with zero reviewed cards so we don't scan the full revlog.
        reviewed_homes = set(
            col.db.list("select distinct case when odid != 0 then odid else did end from cards where reps > 0")
        )
        has_any: set[int] = set()
        for home in reviewed_homes:
            node: int | None = home
            seen_nodes = 0
            while node is not None and seen_nodes < 64:
                has_any.add(node)
                node = parents.get(node)
                seen_nodes += 1
        open_ &= has_any
    before = None
    while open_:
        rows = col.db.all(
            "select r.id, r.cid, case when c.odid != 0 then c.odid else c.did end from revlog r cross join cards c on c.id = r.cid "
            f"where {_ANSWER} " + ("and r.id < ? " if before is not None else "") + "order by r.id desc limit 5000",
            *([before] if before is not None else []),
        )
        if not rows:
            break
        for _rid, cid, home in rows:
            node: int | None = home
            seen_nodes = 0
            while node is not None and seen_nodes < 64:
                if node in open_:
                    out[node].add(cid)
                    counts[node] += 1
                    if counts[node] >= wanted[node]:
                        open_.discard(node)
                node = parents.get(node)
                seen_nodes += 1
        before = rows[-1][0]
    return out


def score(col: Any, session: Any, candidates: Callable[[], set[int] | None], need: _Need, now_ms: int | None = None) -> Matches:
    """The scores and due cards the terms in `need` ask for, of the cards
    that could match (`candidates()`: their ids, or None for all), as the
    fork prepares them: review cards (suspended ones too), cards in learning
    and relearning steps, and new cards only where the search asks for
    `is:new`, of decks whose preset uses RWKV-Instant or RWKV-Curve (the
    card's own deck, also in a filtered deck). One engine request for the
    recall of all of them, and where RWKV-Curve is asked about, one for the
    curve of those of RWKV-Curve's presets. Cards the engine cannot place
    have no score."""
    empty = Matches({INSTANT: {}, CURVE: {}}, {DUE: set(), CURVE_DUE: set(), INSTANT_PRESET: set()})
    if not need.terms or session is None:
        return empty
    with session._busy:
        if not session.ready or session.engine is None or not same_collection(session.col, col):
            return empty
        session.sync_for_search()  # every answer is in the engine before it is asked
        engine = session.engine
        decks = session.decks()
        options = session.collection_settings()
    started = time.time()
    now_ms = _now_ms() if now_ms is None else now_ms
    configs = {int(conf["id"]): conf for conf in col.decks.all_config()}
    conf_of = {int(deck["id"]): configs.get(int(deck.get("conf", 1))) or configs.get(1) or {} for deck in col.decks.all() if not deck.get("dyn")}
    curve_on = {did for did, conf in conf_of.items() if settings.curve_enabled(conf)}
    active = {did for did, deck in decks.items() if did in conf_of and (deck.preset.enabled or did in curve_on)}
    if not active:
        return empty
    wanted = candidates()
    if wanted is not None and not wanted:
        return empty
    # (the review queue whatever the card's type, as the fork's queue has it:
    # relearning cards kept there by "Skip learning/relearning queues")
    queues = "queue = 2 or (type = 2 and queue = -1) or (type in (1, 3) and queue in (1, 3))" + (" or (type = 0 and queue = 0)" if need.include_new else "")
    needs_data = bool(need.terms & {DUE, CURVE_DUE, PLAIN_DUE})
    cols = "id, nid, type, queue, case when odid != 0 then odid else did end" + (", data" if needs_data else "")
    rows = []
    if wanted is not None and len(wanted) <= 5000:
        id_list = ",".join(str(int(c)) for c in wanted)
        sql = f"select {cols} from cards where id in ({id_list}) and ({queues})"
        for row in col.db.all(sql):
            if row[4] in active:
                rows.append(row if needs_data else (*row, None))
    else:
        for row in col.db.all(f"select {cols} from cards where {queues}"):
            if row[4] in active and (wanted is None or row[0] in wanted):
                rows.append(row if needs_data else (*row, None))
    if not rows:
        return empty

    # (each deck's preset id and grade-order rule read once, not once a card)
    preset_of = {home: int(conf_of[home].get("id", 1)) for home in active}
    grade_order = {home: settings.enforce_grade_order(conf_of[home]) for home in active & curve_on}

    def spec(row: tuple) -> dict[str, Any]:
        cid, nid, ctype, _queue, home, _data = row
        return {"card": cid, "note": nid, "deck": home, "preset": preset_of[home], "state": _STATES[ctype]}

    instant: dict[int, float] = {}
    curve_scores: dict[int, float] = {}
    intervals: dict[int, int] = {}
    state.timings = {"cards": len(rows), "read": time.time() - started}
    asked = time.time()
    session._foreground.set()  # a background update of the predictions waits meanwhile
    try:
        wants_curve = bool(need.terms & {CURVE, CURVE_DUE})
        by_curve = [row for row in rows if row[4] in curve_on] if wants_curve else []
        if by_curve:
            cards = []
            for row in by_curve:
                item = spec(row)
                item["target"] = decks[row[4]].target
                item["enforce_grade_order"] = grade_order[row[4]]
                cards.append(item)
            # Where the search also asks for recall, the full prediction
            # gives it with the curve; otherwise the curve alone is asked for.
            wants_recall = bool(need.terms & {INSTANT, DUE, PLAIN_DUE})
            predicted = engine.predict(cards, now_ms) if wants_recall else engine.current(cards, now_ms)
            for cid, p in predicted.items():
                if wants_recall and p.p_recall is not None and 0.0 <= p.p_recall <= 1.0:
                    instant[cid] = p.p_recall
                if p.curve_recall is not None and 0.0 <= p.curve_recall <= 1.0:
                    curve_scores[cid] = p.curve_recall
                if p.interval is not None:
                    intervals[cid] = int(p.interval)
        rest = [spec(row) for row in rows if row[0] not in instant and (INSTANT in need.terms or DUE in need.terms or PLAIN_DUE in need.terms)]
        if rest:
            for cid, p in engine.query(rest, now_ms).items():  # type: ignore[arg-type]
                if p is not None and 0.0 <= p <= 1.0:
                    instant[cid] = p
    finally:
        session._foreground.clear()
    state.timings["engine"] = time.time() - asked
    matches = Matches({INSTANT: instant, CURVE: curve_scores}, {DUE: set(), CURVE_DUE: set(), INSTANT_PRESET: set()})
    if not need.terms & {DUE, CURVE_DUE, PLAIN_DUE}:
        return matches
    in_review = [row for row in rows if row[2] == 2 and row[3] == 2]
    last = _last_review_secs(col, [(row[0], row[5]) for row in in_review if row[0] in instant or row[0] in intervals], known_ms=session.last_answer)
    day_cutoff = int(col.sched.day_cutoff)
    if CURVE_DUE in need.terms:
        for row in in_review:
            cid = row[0]
            if cid in intervals and cid in last and row[4] in curve_on:
                # whole days from the last answer to the end of today (the fork's `current_elapsed_days`)
                if max(0, day_cutoff - last[cid]) // 86_400 >= intervals[cid]:
                    matches.due[CURVE_DUE].add(cid)
    if DUE in need.terms or PLAIN_DUE in need.terms:
        # the fork's `rwkv_review_score_eligibility`: at or below the target,
        # not answered today unless same-day reviews are allowed, and past the
        # repeat spacing (other answers in the card's deck, seconds)
        start_of_day = day_cutoff - 86_400
        now = now_ms // 1000
        due = []
        for row in in_review:
            cid, home = row[0], row[4]
            deck = decks[home]
            if cid not in instant or not deck.preset.enabled:
                continue
            matches.due[INSTANT_PRESET].add(cid)
            if instant[cid] > f32(deck.target):
                continue
            answered = last.get(cid)
            if answered is not None and answered >= start_of_day and not options.same_day:
                continue
            if answered is not None and max(0, now - answered) < deck.preset.min_seconds:
                continue
            due.append((cid, home))
        spacing = {home: decks[home].preset.min_other_answers for _cid, home in due if decks[home].preset.min_other_answers > 0}
        recent = _recent_answers(col, spacing, _parents(col)) if spacing else {}
        matches.due[DUE].update(cid for cid, home in due if cid not in recent.get(home, ()))
    return matches


# ---- the whole search --------------------------------------------------------------


def _raise_bad(col: Any, bad: BadTerm, build: Callable[..., str]) -> None:
    """The fork stops at the first term it cannot read: a term of stock
    Anki's before the RWKV term is judged first."""
    for leaf in bad.before:
        if not leaf.rwkv:
            build(leaf.source)  # raises stock Anki's error for it
    from anki.errors import SearchError

    raise SearchError(bad.message, None, None, None)


def _has_instant_preset(col: Any, session: Any) -> bool:
    if session is None or not session.ready or not same_collection(session.col, col):
        return False
    return any(deck.preset.enabled for deck in session.decks().values())


def prepare(col: Any, text: str, build: Callable[..., str], *, include_plain_due: bool = False) -> tuple[list[Any], list[Leaf]] | str | None:
    """The search parsed, if it holds an RWKV term (or `is:due` when
    `include_plain_due` is set); None if it does not; a text for the backend
    if it is not well formed (the RWKV terms read so far replaced, so that the
    backend reports the fault as the fork's parser would). A term the fork
    refuses raises its SearchError."""
    if not mentions_rwkv(text) and not (include_plain_due and mentions_plain_due(text)):
        return None
    try:
        items, leaves = parse(text, col.tr)
    except BadTerm as bad:
        _raise_bad(col, bad, build)
        raise AssertionError("unreachable")
    except Unparsed as fault:
        if not any(leaf.rwkv for leaf in fault.leaves):
            return None
        return _with_placeholders(text, fault.leaves, _PLACEHOLDER_BASE)[0]
    if not any(leaf.needs_rewrite if include_plain_due else leaf.rwkv for leaf in leaves):
        return None
    return items, leaves


def normalize(col: Any, text: str, build: Callable[..., str]) -> str:
    """The search as the fork's `normalize_search` writes it: stock Anki's
    normalisation, with each RWKV term written the fork's way."""
    prepared = prepare(col, text, build)
    if prepared is None or isinstance(prepared, str):
        return build(prepared if prepared is not None else text)
    _items, leaves = prepared
    stand_in, back = _with_placeholders(text, leaves, _PLACEHOLDER_BASE)
    return _restore(build(stand_in), back)


def translate(col: Any, session: Any, text: str, find: Callable[[str], Sequence[int]], build: Callable[..., str], now_ms: int | None = None) -> str | None:
    """The search for the backend (`find`: stock Anki's card search), or None
    if it holds no RWKV term (nor `is:due` while RWKV-Instant is active)."""
    plain_due_active = _has_instant_preset(col, session)
    prepared = prepare(col, text, build, include_plain_due=plain_due_active)
    if prepared is None or isinstance(prepared, str):
        return prepared
    items, leaves = prepared
    need = needs(items)
    plain = any(not leaf.needs_rewrite for leaf in leaves)

    def candidates() -> set[int] | None:
        return set(find(rewritten(items, None))) if plain else None

    return rewritten(items, score(col, session, candidates, need, now_ms))


# ---- filtered decks -----------------------------------------------------------------


def filtered_terms(searches: Sequence[tuple[str, int]], col: Any, session: Any, find: Callable[[str], Sequence[int]], build: Callable[..., str], now_ms: int | None = None) -> list[str | None]:
    """The searches (with their limits) of a filtered deck for the backend:
    each with RWKV terms rewritten, None for one without. The cards that
    could match are scored together, as the fork scores the deck's searches
    (those with a limit) joined with OR, suspended cards left out."""
    return filtered_terms_scored(searches, col, session, find, build, now_ms)[0]


def _asks_for_new(text: str, col: Any) -> bool:
    """Whether a search asks for `is:new` (the fork's `search_explicitly_includes_new_cards`)."""
    if "new" not in text:
        return False
    try:
        items, _leaves = parse(text, col.tr)
    except (Unparsed, BadTerm):
        return False
    return needs(items).include_new


def filtered_terms_scored(
    searches: Sequence[tuple[str, int]], col: Any, session: Any, find: Callable[[str], Sequence[int]], build: Callable[..., str], now_ms: int | None = None, order: bool = False
) -> tuple[list[str | None], dict[int, float]]:
    """`filtered_terms`, and with `order` (the deck is ordered by
    retrievability: filtered_order.py) also RWKV-Instant's recall of every
    card the deck's searches could take, in the same engine request as the
    scores the RWKV terms need (the fork prepares them together)."""
    plain_due_active = _has_instant_preset(col, session)
    parsed: list[Any] = []
    for text, limit in searches:
        prepared = prepare(col, text, build, include_plain_due=plain_due_active) if (mentions_rwkv(text) or (plain_due_active and mentions_plain_due(text))) else None
        if isinstance(prepared, str):
            build(prepared)  # (not well formed: the backend says why)
            prepared = None
        parsed.append(prepared if prepared is None else (prepared, limit))
    used = [(items, leaves) for (items, leaves), limit in (p for p in parsed if p is not None) if limit > 0]
    terms: set[str] = set()
    new = False
    for items, _leaves in used:
        need = needs(items)
        terms |= need.terms
        new = new or need.include_new
    plain = all(any(not leaf.rwkv for leaf in leaves) for _items, leaves in used)
    others = [text for (text, limit), entry in zip(searches, parsed) if entry is None and limit > 0]
    if order:
        terms.add(INSTANT)
        new = new or any(_asks_for_new(text, col) for text in others)

    def candidates() -> set[int] | None:
        if not plain:
            return None
        parts = [rewritten(items, None) for items, _leaves in used]
        if order:
            parts += [f"({text})" if text.strip() else "deck:*" for text in others]
        return set(find(f"({' OR '.join(parts)}) -is:suspended"))

    matches = score(col, session, candidates, _Need(frozenset(terms), new), now_ms) if used or order else None
    nothing = Matches({}, {})
    out: list[str | None] = []
    for entry in parsed:
        if entry is None:
            out.append(None)
            continue
        (items, _leaves), limit = entry
        out.append(rewritten(items, matches if limit > 0 and matches is not None else nothing))
    return out, dict(matches.scores.get(INSTANT, {})) if matches is not None and order else {}


def _store_searches(col: Any, deck_id: int, searches: dict[int, str]) -> None:
    """Puts the fork's search text back into the deck's options (Anki's own
    save of a deck: an undo step of its own, merged by the caller)."""
    deck = col.decks.get(deck_id, default=False)
    if not deck or not deck.get("dyn"):
        return
    terms = deck.get("terms") or []
    for index, text in searches.items():
        if index < len(terms):
            terms[index][0] = text
    deck["terms"] = terms
    col.decks.save(deck)


# ---- installed into Anki -----------------------------------------------------------

_originals: dict[str, Any] = {}
_prepared: dict[tuple[int, str], tuple[float, str]] = {}  # (collection, search) -> (when, the backend's search)
_prepared_lock = threading.Lock()


class _State:
    get_session: Callable[[], Any] = staticmethod(lambda: None)
    get_pending: Callable[[], Any] = staticmethod(lambda: None)
    get_default_on: Callable[[], bool] = staticmethod(lambda: False)  # the add-on's presets_without_a_choice_use_rwkv
    last_question: Any = None
    last_ms: float = 0.0  # how long the last translation took (for the tests and the measurements)
    timings: dict[str, float] = {}  # of the last scoring: cards scored, seconds reading them and in the engine
    # (request, Anki's reply) -> what the statistics page is given (stats_graph.py)
    graphs_reply: Callable[[bytes, bytes], Any] | None = None
    translations = 0
    background = 0  # searches scored in the background before they ran (the Browser's)


state = _State()


def _build(col: Any) -> Callable[..., str]:
    original = _originals.get("build_search_string")
    return (lambda *nodes: original(col, *nodes)) if original else col.build_search_string


def _find(col: Any) -> Callable[[str], Sequence[int]]:
    original = _originals.get("find_cards")
    return (lambda query: original(col, query)) if original else col.find_cards


def same_collection(a: Any, b: Any) -> bool:
    """(the scheduler holds its collection through a weak reference)"""
    return a is b or getattr(a, "_backend", None) is getattr(b, "_backend", object())


def _session_for(col: Any, wait: bool) -> Any:
    """The session of this collection; with `wait`, also one that is still
    starting (up to two minutes, as the fork waits before a search)."""
    session = state.get_session()
    if session is not None and same_collection(session.col, col) and session.ready:
        return session
    if wait and threading.current_thread() is not threading.main_thread():
        waited = time.time()
        while time.time() - waited < WAIT_FOR_START_SECS:
            pending = state.get_pending()
            session = state.get_session()
            if session is not None and same_collection(session.col, col) and session.ready:
                return session
            if pending is None:
                break
            time.sleep(0.05)
    return None


def translated(col: Any, text: str, wait: bool = False) -> str | None:
    """The search for the backend, or None if it is stock Anki's own."""
    if not mentions_rwkv(text) and not mentions_plain_due(text):
        return None
    with _prepared_lock:
        for key, (at, ready) in list(_prepared.items()):
            if time.time() - at > 60:
                del _prepared[key]
        found = _prepared.pop((id(col._backend), text), None)
    if found is not None:
        return found[1]
    session = _session_for(col, wait if mentions_rwkv(text) else False)
    if not mentions_rwkv(text) and not _has_instant_preset(col, session):
        return None
    started = time.time()
    out = translate(col, session, text, _find(col), _build(col))
    if out is not None:
        state.last_ms = (time.time() - started) * 1000
        state.translations += 1
    return out


def prepare_in_background(col: Any, text: str) -> None:
    """Scores for a search that is about to run (the Browser does this in
    the background, as the fork's does, and the search then finds them)."""
    out = translated(col, text, wait=True)
    if out is not None:
        state.background += 1
        with _prepared_lock:
            _prepared[(id(col._backend), text)] = (time.time(), out)


def _swap_nodes(col: Any, nodes: Sequence[Any], back: dict[str, str]) -> list[Any]:
    """Search nodes (texts or SearchNode) with their RWKV terms replaced by
    stand-ins stock Anki accepts."""
    from anki.collection import SearchNode

    def swap_text(text: str) -> str:
        prepared = prepare(col, text, _build(col))
        if prepared is None:
            return text
        if isinstance(prepared, str):
            return prepared
        stand_in, more = _with_placeholders(text, prepared[1], _PLACEHOLDER_BASE + len(back))
        back.update(more)
        return stand_in

    def swap(node: Any) -> Any:
        if isinstance(node, str):
            return swap_text(node)
        kind = node.WhichOneof("filter")
        if kind == "parsable_text" and mentions_rwkv(node.parsable_text):
            copy = SearchNode()
            copy.CopyFrom(node)
            copy.parsable_text = swap_text(node.parsable_text)
            return copy
        if kind == "group" and any(mentions_rwkv(str(n)) for n in node.group.nodes):
            copy = SearchNode()
            copy.CopyFrom(node)
            del copy.group.nodes[:]
            copy.group.nodes.extend(swap(n) for n in node.group.nodes)
            return copy
        if kind == "negated" and mentions_rwkv(str(node.negated)):
            copy = SearchNode()
            copy.CopyFrom(node)
            copy.negated.CopyFrom(swap(node.negated))
            return copy
        return node

    return [swap(node) for node in nodes]


def install(get_session: Callable[[], Any], get_pending: Callable[[], Any] | None = None, get_default_on: Callable[[], bool] | None = None) -> None:
    """Wraps the library's calls (the application's are in `install_gui`).
    `get_pending`: a session that is still starting; `get_default_on`: the
    add-on's `presets_without_a_choice_use_rwkv`."""
    from anki.collection import Collection
    from anki.scheduler.base import SchedulerBase

    state.get_session = get_session
    state.get_pending = get_pending or (lambda: None)
    state.get_default_on = get_default_on or (lambda: False)
    if _originals:
        return
    for name in ("find_cards", "find_notes", "build_search_string", "join_searches", "replace_in_search_node"):
        _originals[name] = getattr(Collection, name)
    for name in ("add_or_update_filtered_deck", "rebuild_filtered_deck"):
        _originals[name] = getattr(SchedulerBase, name)

    def _query_text(query: Any) -> Any:
        if isinstance(query, (bytes, bytearray)):
            try:
                return query.decode("utf-8")
            except UnicodeDecodeError:
                return query
        return query

    def find_cards(self: Any, query: str, order: Any = False, reverse: bool = False) -> Sequence[int]:
        out = translated(self, _query_text(query))
        return _originals["find_cards"](self, out if out is not None else query, order, reverse)

    def find_notes(self: Any, query: str, order: Any = False, reverse: bool = False) -> Sequence[int]:
        out = translated(self, _query_text(query))
        return _originals["find_notes"](self, out if out is not None else query, order, reverse)

    def build_search_string(self: Any, *nodes: Any, joiner: Any = "AND") -> str:
        if not any(mentions_rwkv(str(node)) for node in nodes):
            return _originals["build_search_string"](self, *nodes, joiner=joiner)
        back: dict[str, str] = {}
        swapped = _swap_nodes(self, nodes, back)
        return _restore(_originals["build_search_string"](self, *swapped, joiner=joiner), back)

    def join_searches(self: Any, existing_node: Any, additional_node: Any, operator: Any) -> str:
        if not (mentions_rwkv(str(existing_node)) or mentions_rwkv(str(additional_node))):
            return _originals["join_searches"](self, existing_node, additional_node, operator)
        back: dict[str, str] = {}
        first, second = _swap_nodes(self, [existing_node, additional_node], back)
        return _restore(_originals["join_searches"](self, first, second, operator), back)

    def replace_in_search_node(self: Any, existing_node: Any, replacement_node: Any) -> str:
        if not (mentions_rwkv(str(existing_node)) or mentions_rwkv(str(replacement_node))):
            return _originals["replace_in_search_node"](self, existing_node, replacement_node)
        back: dict[str, str] = {}
        first, second = _swap_nodes(self, [existing_node, replacement_node], back)
        return _restore(_originals["replace_in_search_node"](self, first, second), back)

    def deck_searches(col: Any, terms: Sequence[Any], order: bool = False) -> tuple[list[str | None] | None, dict[int, float]]:
        """The deck's searches for the backend (None: none has an RWKV term),
        and with `order` RWKV-Instant's recall of the cards it could take."""
        has_rwkv = any(mentions_rwkv(term.search) for term in terms)
        has_due = any(mentions_plain_due(term.search) for term in terms)
        if not order and not has_rwkv and not has_due:
            return None, {}
        session = _session_for(col, wait=order or has_rwkv)
        if not order and not has_rwkv and not _has_instant_preset(col, session):
            return None, {}
        in_use = settings.in_use(col.decks.all_config(), state.get_default_on())
        if (order or has_rwkv) and in_use and session is None:
            raise RuntimeError(PREPARATION_FAILED)
        texts, scores = filtered_terms_scored([(term.search, int(term.limit)) for term in terms], col, session, _find(col), _build(col), order=order)
        return (texts if any(text is not None for text in texts) else None), scores

    def fork_order(col: Any, terms: Sequence[Any]) -> bool:
        """Whether the deck gets the fork's order by RWKV recall (filtered_order.py)."""
        if filtered_order.state.fsrs_order_once:
            filtered_order.state.fsrs_order_once = False  # ("Build Deck Now in FSRS Order": this build is Anki's)
            return False
        return filtered_order.wanted(col, terms, state.get_default_on())

    def add_or_update_filtered_deck(self: Any, deck: Any) -> Any:
        col = self.col
        searches = list(deck.config.search_terms)
        order = fork_order(col, searches)
        has_rwkv = any(mentions_rwkv(term.search) for term in searches)
        has_due = any(mentions_plain_due(term.search) for term in searches)
        if not order and not has_rwkv and not has_due:
            return _originals["add_or_update_filtered_deck"](self, deck)
        # the fork stores each search as its `normalize_search` writes it
        forks = {
            index: (normalize(col, term.search, _build(col)) if mentions_rwkv(term.search) else _build(col)(term.search))
            for index, term in enumerate(searches)
            if mentions_rwkv(term.search) or mentions_plain_due(term.search)
        }
        found, scores = deck_searches(col, searches, order)
        if order:
            kept = {index: forks.get(index) or _build(col)(term.search) for index, term in enumerate(searches[:2])}
            return filtered_order.build(col, self, deck, found or [], scores, _originals["add_or_update_filtered_deck"], _find(col), kept, col.tr.actions_build_filtered_deck(), rebuild=False)
        if found is None:
            return _originals["add_or_update_filtered_deck"](self, deck)
        copy = type(deck)()
        copy.CopyFrom(deck)
        for index, text in enumerate(found):
            if text is not None:
                copy.config.search_terms[index].search = text
        out = _originals["add_or_update_filtered_deck"](self, copy)
        step = col.undo_status().last_step
        _store_searches(col, int(out.id), {i: t for i, t in forks.items() if found[i] is not None})
        col.merge_undo_entries(step)
        return out

    def rebuild_filtered_deck(self: Any, deck_id: Any) -> Any:
        col = self.col
        deck = self.get_or_create_filtered_deck(deck_id)
        searches = list(deck.config.search_terms)
        order = fork_order(col, searches)
        found, scores = deck_searches(col, searches, order)
        if order:
            kept = {index: term.search for index, term in enumerate(searches[:2])}
            return filtered_order.build(col, self, deck, found or [], scores, _originals["add_or_update_filtered_deck"], _find(col), kept, col.tr.actions_rebuild(), rebuild=True)
        if found is None:
            return _originals["rebuild_filtered_deck"](self, deck_id)
        forks = {index: term.search for index, term in enumerate(searches) if found[index] is not None}
        step = col.add_custom_undo_entry(col.tr.actions_rebuild())
        ok = False
        try:
            _store_searches(col, int(deck_id), {i: t for i, t in enumerate(found) if t is not None})
            out = _originals["rebuild_filtered_deck"](self, deck_id)
            ok = True
        finally:
            _store_searches(col, int(deck_id), forks)
            col.merge_undo_entries(step)
            if not ok:
                try:
                    col.undo()
                except Exception:
                    pass
        return out

    Collection.find_cards = find_cards  # type: ignore[method-assign]
    Collection.find_notes = find_notes  # type: ignore[method-assign]
    Collection.build_search_string = build_search_string  # type: ignore[method-assign]
    Collection.join_searches = join_searches  # type: ignore[method-assign]
    Collection.replace_in_search_node = replace_in_search_node  # type: ignore[method-assign]
    SchedulerBase.add_or_update_filtered_deck = add_or_update_filtered_deck  # type: ignore[method-assign]
    SchedulerBase.rebuild_filtered_deck = rebuild_filtered_deck  # type: ignore[method-assign]


def uninstall() -> None:
    from anki.collection import Collection
    from anki.scheduler.base import SchedulerBase

    for name in ("find_cards", "find_notes", "build_search_string", "join_searches", "replace_in_search_node"):
        if name in _originals:
            setattr(Collection, name, _originals.pop(name))
    for name in ("add_or_update_filtered_deck", "rebuild_filtered_deck"):
        if name in _originals:
            setattr(SchedulerBase, name, _originals.pop(name))
    _originals.clear()
    with _prepared_lock:
        _prepared.clear()


def graphs_request(col: Any, data: bytes) -> bytes:
    """The statistics page's request (`GraphsRequest`) with its search for
    the backend."""
    from anki import stats_pb2

    request = stats_pb2.GraphsRequest.FromString(data)
    out = translated(col, request.search, wait=True)
    if out is None:
        return data
    request.search = out
    return request.SerializeToString()


def search_needs_state(col: Any, searches: Sequence[str]) -> bool:
    """Whether a filtered deck with these searches needs the model while
    none is running or starting (the fork's `filtered_deck_rwkv_state_cold`
    for a search with RWKV terms)."""
    if not any(prepare_quietly(col, text) for text in searches):
        return False
    return state_cold(col)


def state_cold(col: Any) -> bool:
    """The model is in use but neither running nor starting."""
    session = state.get_session()
    if session is not None and session.ready:
        return False
    if state.get_pending() is not None:
        return False
    return settings.in_use(col.decks.all_config(), state.get_default_on())


def deck_needs_state(col: Any, terms: Sequence[Any]) -> str | None:
    """What a filtered deck with these searches (SearchTerm) needs the model
    for while it is cold, as the fork's `filtered_deck_rwkv_need` says it:
    "search" (its RWKV terms choose the cards), "order" (it is ordered by
    retrievability: filtered_order.py), or None."""
    used = [term for term in list(terms)[:2] if int(term.limit) > 0]
    if search_needs_state(col, [term.search for term in used]):
        return "search"
    if filtered_order.wanted(col, used, state.get_default_on()) and state_cold(col):
        return "order"
    return None


def prepare_quietly(col: Any, text: str) -> bool:
    """Whether the search holds an RWKV term (a search that cannot be read
    counts as not: the backend says what is wrong with it)."""
    try:
        prepared = prepare(col, text, _build(col))
    except Exception:
        return False
    return prepared is not None and not isinstance(prepared, str)


def install_gui(mw: Any, build_state: Callable[[Callable[[], None]], None]) -> None:
    """The Browser, the statistics page and the filtered deck window.
    `build_state(then)`: builds the model's state with the fork's progress
    window and calls `then` when it is ready."""
    from aqt import mediasrv
    from aqt.browser.browser import Browser
    from aqt.filtered_deck import FilteredDeckConfigDialog
    from aqt.operations import QueryOp
    from aqt.overview import Overview
    from aqt.utils import ask_user_dialog

    if "Browser.search" in _originals:
        return
    _originals["Browser.search"] = Browser.search

    def search(self: Any) -> None:
        text = self._lastSearchTxt
        if not prepare_quietly(self.col, text):
            return _originals["Browser.search"](self)
        # as the fork: the scores are made in the background, with Anki's
        # progress window, and the table is searched when they are there
        generation = getattr(self, "_rwkv_search_generation", 0) + 1
        self._rwkv_search_generation = generation

        def prepared(_: Any) -> None:
            if not self._closeEventHasCleanedUp and generation == self._rwkv_search_generation and text == self._lastSearchTxt:
                _originals["Browser.search"](self)

        QueryOp(parent=self, op=lambda col: prepare_in_background(col, text), success=prepared).with_progress().run_in_background()

    Browser.search = search  # type: ignore[method-assign]

    if "graphs" in mediasrv.post_handlers and "graphs" not in _originals:
        _originals["graphs"] = mediasrv.post_handlers["graphs"]

        def graphs() -> bytes:
            import flask

            data = graphs_request(mw.col, flask.request.data)
            reply = mw.col._backend.graphs_raw(data)
            if state.graphs_reply is not None:
                # (I6) stats_graph.py: Anki's reply with what the fork's graph adds to it
                return state.graphs_reply(flask.request.data, reply)
            return reply

        mediasrv.post_handlers["graphs"] = graphs

    def ask_first(parent: Any, terms: list[Any], go: Callable[[], None]) -> None:
        """The fork's question when a filtered deck needs the state and it is
        not there (`run_filtered_deck_op_with_rwkv_check`): for its search,
        or for its order by retrievability, with the choice of Anki's FSRS
        order then."""
        need = deck_needs_state(mw.col, terms)
        if need is None:
            go()
            return

        def chosen(choice: int) -> None:
            if choice == 0:
                build_state(go)
            elif choice == 1 and need == "order":
                filtered_order.state.fsrs_order_once = True
                try:
                    go()
                finally:
                    filtered_order.state.fsrs_order_once = False

        buttons: list[Any] = [COLD_BUILD] + ([ORDER_COLD_FSRS] if need == "order" else []) + [_cancel()]
        text = ORDER_COLD_TEXT if need == "order" else COLD_TEXT
        state.last_question = ask_user_dialog(text, callback=chosen, buttons=buttons, default_button=0, parent=parent, title=COLD_TITLE)

    _originals["FilteredDeckConfigDialog.accept"] = FilteredDeckConfigDialog.accept

    def accept(self: Any) -> None:
        from anki.decks import FilteredDeckConfig

        form = self.form
        values = getattr(self, "_order_values", None)

        def order_of(combo: Any) -> int:
            index = combo.currentIndex()
            return int(values[index]) if values and 0 <= index < len(values) else index

        terms = [FilteredDeckConfig.SearchTerm(search=form.search.text(), limit=form.limit.value(), order=order_of(form.order))]  # type: ignore[arg-type]
        if form.secondFilter.isChecked():
            terms.append(FilteredDeckConfig.SearchTerm(search=form.search_2.text(), limit=form.limit_2.value(), order=order_of(form.order_2)))  # type: ignore[arg-type]
        ask_first(self, terms, lambda: _originals["FilteredDeckConfigDialog.accept"](self))

    FilteredDeckConfigDialog.accept = accept  # type: ignore[method-assign]

    _originals["Overview.rebuild_current_filtered_deck"] = Overview.rebuild_current_filtered_deck

    def rebuild_current_filtered_deck(self: Any) -> None:
        go = lambda: _originals["Overview.rebuild_current_filtered_deck"](self)  # noqa: E731
        deck_id = self.mw.col.decks.selected()
        if not self.mw.col.decks.is_filtered(deck_id):
            go()
            return
        config = self.mw.col.sched.get_or_create_filtered_deck(deck_id=deck_id).config
        ask_first(self.mw, list(config.search_terms), go)

    Overview.rebuild_current_filtered_deck = rebuild_current_filtered_deck  # type: ignore[method-assign]


def _cancel() -> Any:
    from aqt.qt import QMessageBox

    return QMessageBox.StandardButton.Cancel

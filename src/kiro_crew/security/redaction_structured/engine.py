"""Compose the detectors, resolve overlaps and replace Secret spans.

    text --> classify tokens (B) --+
         \\-> armour markers (C) ---+--> resolve --> replace --> spans
          \\-> known-key inputs (A) +
           \\-> structural Identifiers

Resolve keeps one hit per character, in this order:

1. A structural Identifier (ARN, URL scheme/host/path, commit permalink, public
   OAuth parameter, git object name) that fully contains a label or pairing Secret
   hit wins; the Secret hit is dropped. It never overrides a checksum,
   fixed-format, armour, JOSE or URL-parameter hit. Exception (1a): the git
   object-name row does not override an exact AWS label hit (Detector A); it still
   overrides key-ID pairing.
2. Higher tier (Secret over Identifier) for any other overlap.
3. Overlapping Secret hits are replaced as one span (their union), named by the
   longest member, then the more certain detector, then the lower rule id.

Cost: the text is lowered once per scan and shared by every case-insensitive reader.
Each detector first tests its literal anchors (a two-character prefix head for format
rows, a key word for known keys, a row's own literals for Identifier values) and does
no other work when none is present; every lookup derived from the rows is built once
per rows tuple (``charsets.cached``).
"""

from __future__ import annotations

import bisect
from collections.abc import Callable
from dataclasses import dataclass, replace

from .armour import detect_armour
from .charsets import _even_run_before, ascii_lower, cached, open_json_escape
from .encoded import detect_encoded
from .headers import _HOLD_MAX, RAW_OFFSETS, detect_headers
from .identifier_values import detect_identifier_values
from .identifiers import (
    ObjectNamePlan,
    detect_arns,
    detect_object_names,
    detect_urls,
    object_name_plan,
)
from .known_key import detect_known_keys
from .model import (
    CONTAINABLE_DETECTORS,
    IDENTIFIER,
    LABEL_BEATS_RULES,
    PLAN_TAGS,
    SECRET,
    TAG,
    Hit,
    Span,
)
from .readings import json_reading
from .table import TABLE, StructureRow, Table
from .tokens import detect_formats, detect_jose, detect_pairs

_NONE: tuple[list[Hit], list[int]] = ([], [])


@dataclass(frozen=True, slots=True)
class ScanResult:
    hits: list[Hit]
    open_from: int | None
    # The earliest undecided unit that can change what is replaced: ``open_from``
    # without the units only an Identifier-value row reads (a data URI payload, a
    # request id), whose hits replace nothing and override no Secret hit.
    replace_open_from: int | None = None
    # ``(BEGIN, END line end)`` of each private-key block that ended in the text.
    armour_blocks: tuple[tuple[int, int], ...] = ()


def scan(
    text: str,
    final: bool = True,
    origin: int = 0,
    table: Table = TABLE,
    depth: int = 0,
    armour_from: int = 0,
) -> ScanResult:
    """Every detector's raw hits, and the earliest undecided unit at or after ``origin``.

    ``depth`` counts the decodes the encoded detector went through to reach ``text``.
    ``armour_from`` is where the private-key scan starts (:func:`.armour.detect_armour`).

    A text holding a backslash is also read as its JSON strings decode
    (:func:`.readings.json_reading`), each hit there moved back onto the text. A stream
    window (not *final*) that ends in what may still become an escape is read that way
    only up to its backslash, so a value read up to there is held, not ended there.
    """
    result = _scan(text, final, origin, table, depth, armour_from)
    if "\\" not in text:
        return result
    cut = len(text) if final else open_json_escape(text)
    view, to_text, struck = json_reading(text[:cut])
    if view == text:
        return result

    def at(offset: int) -> int:
        # The first view offset at or after a text offset.
        return bisect.bisect_left(range(len(view)), offset, key=to_text)

    def start(offset: int) -> int:
        offset = to_text(offset)
        return struck.get(offset, offset)

    def end(offset: int, begin: int) -> int:
        # A value read in the view stops at a quote that ends a JSON string.
        # One that runs to the end of a view cut before an open escape runs to the end,
        # but after a lone backslash, which may still end it (``\\"``), only once it is
        # held past twice the hold bound.
        stop = to_text(offset - 1) + 1 if offset else 0
        if offset == len(view) and (text[-1] != "\\" or len(text) - begin > 2 * _HOLD_MAX):
            stop = len(text)
        quote = text.find('"', begin, stop)
        while quote != -1 and not _even_run_before(text, quote):
            quote = text.find('"', quote + 1, stop)
        return stop if quote == -1 else quote

    outer = RAW_OFFSETS.get()

    def to_raw(offset: int) -> int:
        # A view offset in the raw text: this text's, or the one it is a view of.
        offset = start(offset) if offset < len(view) else cut
        return outer[1](offset) if outer is not None and outer[0] == text else offset

    token = RAW_OFFSETS.set((view, to_raw))
    try:
        more = _scan(view, final, at(origin), table, depth, at(armour_from) if armour_from else 0)
    finally:
        RAW_OFFSETS.reset(token)
    slashes = []
    slash = text.find("\\")
    while slash != -1:
        slashes.append(slash)
        slash = text.find("\\", slash + 1)
    breaks = []
    brk = view.find("\n")
    while brk != -1:
        breaks.append(brk)
        brk = view.find("\n", brk + 1)

    def on_a_quote_only(h: Hit, end: int) -> bool:
        # A hit on a line the reading starts at a quote (a JSON string's), with no escape
        # from that quote to the hit's end: there the reading differs from the text only
        # by that quote, which a stream that has seen no escape yet reads as written.
        i = bisect.bisect_left(breaks, h.start)
        line = breaks[i - 1] if i else -1
        if line == -1 or text[start(line)] != '"':
            return False
        i = bisect.bisect_left(slashes, start(line))
        return i == len(slashes) or slashes[i] >= end

    moved = [
        replace(
            h,
            start=begin,
            end=stop,
            anchor=start(h.anchor) if h.anchor >= 0 else -1,
            quoted=h.tier == SECRET and _member_number(text, begin, stop),
        )
        for h in more.hits
        for begin in (start(h.start),)
        for stop in (end(h.end, begin),)
        if begin < stop and not (h.tier == SECRET and on_a_quote_only(h, stop))
    ]
    # An Identifier the reading reads (a URL whose ``\\/`` it decodes) drops a Secret of
    # that reading, never one the text as written reads.
    raw = sorted((h.start, h.end) for h in result.hits if h.tier == SECRET)
    starts = [s for s, _ in raw]

    def over_raw(h: Hit) -> bool:
        i = bisect.bisect_left(starts, h.start)
        while i < len(raw) and raw[i][0] < h.end:
            if raw[i][1] <= h.end:
                return True
            i += 1
        return False

    hits = list(result.hits) + [
        h for h in moved if not (h.tier == IDENTIFIER and h.structural and over_raw(h))
    ]

    def first(a: int | None, b: int | None) -> int | None:
        b = None if b is None else max(start(b), origin)
        return b if a is None else a if b is None else min(a, b)

    blocks = tuple(
        sorted(
            {
                *result.armour_blocks,
                *((start(b), to_text(e - 1) + 1) for b, e in more.armour_blocks),
            }
        )
    )
    return ScanResult(
        hits,
        first(result.open_from, more.open_from),
        first(result.replace_open_from, more.replace_open_from),
        blocks,
    )


#: The characters of a JSON number, the ones it starts with, and the blanks JSON allows.
_DIGITS = frozenset("0123456789")
_JSON_BLANKS = " \t\r\n"


def _digits_end(text: str, at: int, stop: int) -> int:
    while at < stop and text[at] in _DIGITS:
        at += 1
    return at


def _json_number(text: str, begin: int, stop: int) -> bool:
    """Whether ``text[begin:stop]`` is a number by JSON's grammar: an optional ``-``,
    ``0`` or digits not led by ``0``, an optional fraction and an optional exponent."""
    at = begin + (begin < stop and text[begin] == "-")
    if at >= stop or text[at] not in _DIGITS:
        return False
    at = at + 1 if text[at] == "0" else _digits_end(text, at, stop)
    if at < stop and text[at] == ".":
        at, start = _digits_end(text, at + 1, stop), at + 1
        if at == start:
            return False
    if at < stop and text[at] in "eE":
        at += 1 + (at + 1 < stop and text[at + 1] in "+-")
        start = at
        at = _digits_end(text, at, stop)
        if at == start:
            return False
    return at == stop


def _member_number(text: str, begin: int, stop: int) -> bool:
    """Whether ``text[begin:stop]`` is a whole unquoted JSON number that is a member's
    value: a number by JSON's grammar, after a ``:`` that follows a quote ending a JSON
    string, and before the end of the text, a blank or one of ``,}]``. A number inside
    a string has no such quote before its ``:``."""
    if not _json_number(text, begin, stop):
        return False
    if stop < len(text) and text[stop] not in ",}]" + _JSON_BLANKS:
        return False
    at = begin - 1
    while at >= 0 and text[at] in _JSON_BLANKS:
        at -= 1
    if at < 0 or text[at] != ":":
        return False
    at -= 1
    while at >= 0 and text[at] in _JSON_BLANKS:
        at -= 1
    return at >= 0 and text[at] == '"' and _even_run_before(text, at)


def _scan(
    text: str,
    final: bool,
    origin: int,
    table: Table,
    depth: int,
    armour_from: int,
) -> ScanResult:
    """:func:`scan` of *text* as written."""
    hits: list[Hit] = []
    opens: list[int] = []
    # One lowered copy, shared by every case-insensitive reader.
    low = ascii_lower(text)
    value_hits, value_opens = detect_identifier_values(text, table.structures, final, low)
    hits += value_hits

    found, op = detect_formats(text, table.formats, final, origin, table.jose)
    hits += found
    opens += op
    key_ids = [(h.start, h.end) for h in found if h.rule_id == "aws.access_key_id"]
    armour_hits, armour_opens, blocks = detect_armour(text, table.armour, final, armour_from)

    for detected in (
        (
            detect_pairs(text, table.pairs, key_ids, final, table.formats)
            if key_ids or not final
            else _NONE
        ),
        detect_jose(text, table.jose, final, origin, table.formats),
        (armour_hits, armour_opens),
        detect_known_keys(text, table.known_keys, final, low),
        detect_urls(
            text, table.structures, final, table.url_params, table.userinfo, table.path_secrets
        ),
        detect_headers(text, table.headers, final, low),
        detect_encoded(text, table.encoded, final, depth, _holds_secret(table), origin),
    ):
        if detected[0]:
            hits += detected[0]
        if detected[1]:
            opens += detected[1]
    for row in cached(table.structures, _arn_rows):
        found, op = detect_arns(text, row, final)
        hits += found
        opens += op
    for plan in cached(table.structures, _object_name_plans):
        found, op = detect_object_names(text, plan, final)
        hits += found
        opens += op

    # An open unit runs to the end of the text, so one that started before
    # ``origin`` (its label already streamed) still holds the text after it.
    live = [max(o, origin) for o in opens]
    replace_from = min(live) if live else None
    live += [max(o, origin) for o in value_opens]
    return ScanResult(
        _outside_tags(text, hits), min(live) if live else None, replace_from, tuple(blocks)
    )


def _outside_tags(text: str, hits: list[Hit]) -> list[Hit]:
    """*hits* without each Secret hit that reads only the text of a placeholder.

    A placeholder holds no value, so a hit inside one is a reader taking the tag
    for a value; replacing it would write a second tag into the first. Dropping it
    keeps masked text a fixed point: redacting it again is a byte-for-byte no-op.
    """
    if "[REDACTED" not in text or not hits:
        return hits
    tags: list[tuple[int, int]] = []
    for tag in PLAN_TAGS:
        at = text.find(tag)
        while at != -1:
            tags.append((at, at + len(tag)))
            at = text.find(tag, at + len(tag))
    if not tags:
        return hits
    tags.sort()
    starts = [start for start, _end in tags]

    def inside(h: Hit) -> bool:
        k = bisect.bisect_right(starts, h.start) - 1
        return k >= 0 and h.end <= tags[k][1]

    return [h for h in hits if h.tier != SECRET or not inside(h)]


def _holds_secret(table: Table) -> Callable[[str, int], bool]:
    """A reader for the encoded detector: does *decoded*, read at *depth*, hold a Secret?

    It reads the decoded text with the table, as the plan reads plain text, so an
    encoded copy of any credential a row reads is masked as its plain form is.
    """

    def holds(decoded: str, depth: int) -> bool:
        hits = scan(decoded, final=True, table=table, depth=depth).hits
        return any(h.tier == SECRET for h in resolve(hits))

    return holds


def _arn_rows(rows: tuple[StructureRow, ...]) -> tuple[StructureRow, ...]:
    return tuple(row for row in rows if row.kind == "arn")


def _object_name_plans(rows: tuple[StructureRow, ...]) -> tuple[ObjectNamePlan, ...]:
    return tuple(object_name_plan(row) for row in rows if row.kind == "object_name")


def resolve(hits: list[Hit]) -> list[Hit]:
    """Resolve overlaps; returns the kept hits in text order."""
    if len(hits) < 2:
        return list(hits)
    structural = sorted(
        (h for h in hits if h.tier == IDENTIFIER and h.structural), key=lambda h: h.start
    )
    # Rule 1a: an exact AWS label (Detector A) beats the git object-name row; only the
    # other structural rows contain a label hit. Pairing still loses to every row.
    container = _containment(structural)
    label_container: list[Callable[[Hit], bool]] = []  # built on the first label hit

    def dropped(h: Hit) -> bool:
        if h.detector not in CONTAINABLE_DETECTORS:
            return False
        if h.detector != "known_key":
            return container(h)
        if not label_container:
            others = [s for s in structural if s.rule_id not in LABEL_BEATS_RULES]
            label_container.append(
                container if len(others) == len(structural) else _containment(others)
            )
        return label_container[0](h)

    secrets = sorted(
        (h for h in hits if h.tier == SECRET and not dropped(h)),
        key=lambda h: (h.start, -h.end),
    )
    merged: list[Hit] = []
    cluster: list[Hit] = []
    end = -1
    for h in secrets:
        if cluster and h.start < end:
            cluster.append(h)
            end = max(end, h.end)
            continue
        if cluster:
            merged.append(_merge(cluster, end))
        cluster, end = [h], h.end
    if cluster:
        merged.append(_merge(cluster, end))

    covered_starts = [h.start for h in merged]

    def overlaps_secret(h: Hit) -> bool:
        i = bisect.bisect_right(covered_starts, h.end - 1) - 1
        return i >= 0 and merged[i].end > h.start

    kept_ids: list[Hit] = []
    last_end = -1
    for h in sorted((h for h in hits if h.tier == IDENTIFIER), key=lambda h: (h.start, -h.end)):
        if h.start < last_end or overlaps_secret(h):
            continue
        kept_ids.append(h)
        last_end = h.end
    return sorted(merged + kept_ids, key=lambda h: (h.start, h.end))


def _containment(structural: list[Hit]) -> Callable[[Hit], bool]:
    """A test: is a hit fully inside one of ``structural`` (sorted by start)?"""
    if not structural:
        return lambda h: False
    starts = [h.start for h in structural]
    reach: list[int] = []
    for h in structural:
        reach.append(max(reach[-1], h.end) if reach else h.end)

    def contained(h: Hit) -> bool:
        i = bisect.bisect_right(starts, h.start) - 1
        return i >= 0 and reach[i] >= h.end

    return contained


def _merge(cluster: list[Hit], end: int) -> Hit:
    if len(cluster) == 1:
        return cluster[0]
    # The member covering the most characters names the span; on a tie the more
    # certain detector, then the lower rule id.
    best = min(cluster, key=lambda h: (-(h.end - h.start), h.rank_key()))
    start = min(h.start for h in cluster)
    tail = next((h.tail for h in cluster if h.tail and h.end == end), "")
    anchors = [h.anchor for h in cluster if h.anchor >= 0]
    # Quoted only when every member is: each covers the same whole number, and a hit the
    # text as written reads keeps the bare mask.
    quoted = all(h.quoted for h in cluster)
    return replace(
        best, start=start, end=end, tail=tail, anchor=min(anchors, default=-1), quoted=quoted
    )


def render(text: str, resolved: list[Hit], lo: int, hi: int) -> str:
    """``text[lo:hi]`` with every Secret hit inside it replaced by the tag, written as
    a JSON string for a quoted hit (:attr:`.model.Hit.quoted`)."""
    out: list[str] = []
    pos = lo
    for h in resolved:
        if h.tier != SECRET or h.start < lo or h.end > hi:
            continue
        out.append(text[pos : h.start])
        out.append(f'"{TAG}"' if h.quoted else TAG)
        pos = h.end
    out.append(text[pos:hi])
    return "".join(out)


def to_spans(resolved: list[Hit], offset: int = 0) -> list[Span]:
    return [(h.start + offset, h.end + offset, h.rule_id, h.tier) for h in resolved]


def redact_hits(text: str) -> tuple[str, list[Hit]]:
    """Whole-text redaction, returning the resolved hits (with detector)."""
    hits = scan(text, final=True).hits
    if not hits:
        return text, []
    resolved = resolve(hits)
    return render(text, resolved, 0, len(text)), resolved


def redact(text: str) -> tuple[str, list[Span]]:
    """Redact ``text``; spans are ``(start, end, rule_id, tier)`` over the INPUT text.

    Only ``tier == "secret"`` spans are replaced; Identifier spans are reported so a
    caller can check what was kept on purpose.
    """
    out, resolved = redact_hits(text)
    return out, to_spans(resolved)

"""The cleaned transcript (T2) as the review screen's source evidence.

A reviewed field points at its evidence by time, on the raw transcript (T1):
``FieldProvenance.source_span`` is ``{recording_id, t_start, t_end}``. T2 is
what the reviewer reads, and it carries no times: it is the model-cleaned text
of the same conversation, one ``Speaker: text`` turn per line.

So the turn a field came from is found by text. The raw segments inside the
span are read here, on the server, to pick the cleaned turn that shares the
most of their words. Raw text is never returned: T1 is kept as the legal
record and is not what the review screen shows.
"""

from __future__ import annotations

import re
from typing import Any

# Spans and segments come from the same STT timestamps; allow float noise.
SPAN_EPSILON = 0.05

# A turn is the source only when it holds this share of the span's words...
MIN_SCORE = 0.4
# ...and is this far ahead of the next best. Below either, no turn is marked:
# pointing the reviewer at the wrong passage is worse than pointing at none.
MIN_MARGIN = 0.1

# Longest prefix before ": " that can be a speaker label.
MAX_SPEAKER_CHARS = 80

# A long turn is scored on its best stretch of this many words (or four times
# the span's distinctive words, if that is more), not on the whole turn. See
# ``_score``.
MIN_WINDOW_WORDS = 40
# Upper bound on that stretch, so a span covering the whole meeting (the times
# come from the query string) cannot make the stretch grow without limit.
MAX_WINDOW_WORDS = 400

# Up to the first colon that is followed by a space. A mic's device name can
# hold a colon of its own ("USB Audio (8087:1024): ..."), so the label is not
# simply "everything before the first colon".
_SPEAKER = re.compile(
    r"^(?P<speaker>.{1,%d}?):\s+(?P<text>\S.*)$" % MAX_SPEAKER_CHARS,
    re.DOTALL,
)
_GENERIC_SPEAKER = re.compile(r"^speaker\s*\d+$", re.IGNORECASE)
_WORD = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> list[str]:
    return _WORD.findall(text.lower())


def _words(text: str) -> set[str]:
    """Lower-cased words longer than three letters.

    Short words are dropped because they are in every turn, and the cleaner
    removes many of them (fillers) anyway.
    """
    return {w for w in _tokens(text) if len(w) > 3}


def _is_label(prefix: str, seen: dict[str, int], known: list[str]) -> bool:
    """Whether the text before a line's first ``": "`` names a speaker.

    Prose has colons too ("Our mission is simple: ..."), so a prefix counts
    only when there is a reason to read it as a label: it names an attendee,
    it is the generic "Speaker N", or the same prefix opens another line.
    """
    lowered = prefix.lower()
    if _GENERIC_SPEAKER.match(prefix):
        return True
    if any(name and name in lowered for name in known):
        return True
    return seen.get(prefix, 0) >= 2


def _split_text(text: str, known: list[str]) -> list[dict[str, str]]:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    matches = [_SPEAKER.match(ln) for ln in lines]
    seen: dict[str, int] = {}
    for match in matches:
        if match:
            prefix = match.group("speaker").strip()
            seen[prefix] = seen.get(prefix, 0) + 1

    turns = []
    for line, match in zip(lines, matches):
        prefix = match.group("speaker").strip() if match else ""
        if match and _is_label(prefix, seen, known):
            turns.append({"speaker": prefix, "text": match.group("text").strip()})
        else:
            turns.append({"speaker": "", "text": line})
    return turns


def split_turns(
    transcript_clean: Any, known_speakers: Any = ()
) -> list[dict[str, str]]:
    """T2 as ``[{speaker, text}]``, one per statement.

    One statement per non-blank line, as ``records.snapshot.transcript_lines``
    numbers them for the signed meeting record, so the two show the same text.

    PROCESS mode stores a string, where the speaker is a ``Name: `` prefix;
    ``known_speakers`` (attendee names) helps tell that prefix from prose.
    A list of segments carries its speaker in its own fields, so its text is
    never parsed for one.
    """
    known = [
        name.strip().lower()
        for name in known_speakers or ()
        if isinstance(name, str) and name.strip()
    ]

    if isinstance(transcript_clean, str):
        return _split_text(transcript_clean, known)

    turns: list[dict[str, str]] = []
    if isinstance(transcript_clean, list):
        for segment in transcript_clean:
            if isinstance(segment, str):
                turns.extend(_split_text(segment, known))
                continue
            if not isinstance(segment, dict):
                continue
            text = str(segment.get("text") or "").strip()
            if not text:
                continue
            speaker = segment.get("speaker_name")
            if not isinstance(speaker, str) or not speaker.strip():
                speaker = segment.get("speaker")
            if isinstance(speaker, bool) or speaker is None:
                label = ""
            elif isinstance(speaker, int):
                label = f"Speaker {speaker}"
            else:
                label = str(speaker).strip()
            turns.append({"speaker": label, "text": text})
    return turns


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _span_words(raw_segments: Any, t_start: float, t_end: float) -> set[str]:
    """Words of the raw segments the span refers to.

    Segments lying inside the span; when there are none (a span cut finer
    than the segments), those that overlap it.
    """
    inside: set[str] = set()
    overlapping: set[str] = set()
    for segment in raw_segments if isinstance(raw_segments, list) else []:
        if not isinstance(segment, dict):
            continue
        start = _num(segment.get("t_start"))
        end = _num(segment.get("t_end"))
        text = segment.get("text")
        if start is None or end is None or not isinstance(text, str):
            continue
        if start >= t_start - SPAN_EPSILON and end <= t_end + SPAN_EPSILON:
            inside |= _words(text)
        elif start < t_end and end > t_start:
            overlapping |= _words(text)
    return inside or overlapping


def _score(wanted: set[str], text: str) -> float:
    """Share of the span's words found close together in a turn.

    Counting over a whole turn favours long ones: a recap that happens to
    mention most of the span's words, scattered across it, would outscore the
    short turn where the thing was actually said. So a long turn is scored on
    its best stretch of ``window`` consecutive words. The stretch is generous
    enough that a span quoted from inside a long turn still scores in full.
    """
    tokens = _tokens(text)
    window = min(MAX_WINDOW_WORDS, max(MIN_WINDOW_WORDS, 4 * len(wanted)))
    if len(tokens) <= window:
        return len(wanted & set(tokens)) / len(wanted)

    # Slide the window one word at a time, keeping a count of each wanted
    # word inside it: linear in the turn's length, whatever the span's size.
    inside: dict[str, int] = {}
    best = 0
    for index, token in enumerate(tokens):
        if token in wanted:
            inside[token] = inside.get(token, 0) + 1
        leaving = index - window
        if leaving >= 0:
            gone = tokens[leaving]
            if gone in wanted:
                if inside[gone] == 1:
                    del inside[gone]
                else:
                    inside[gone] -= 1
        if len(inside) > best:
            best = len(inside)
    return best / len(wanted)


def find_source_turn(
    turns: list[dict[str, str]],
    raw_segments: Any,
    t_start: float,
    t_end: float,
) -> int | None:
    """Index of the cleaned turn the span's speech became, or ``None``."""
    wanted = _span_words(raw_segments, t_start, t_end)
    if not wanted or not turns:
        return None

    scores = [_score(wanted, turn["text"]) for turn in turns]
    best = max(range(len(scores)), key=scores.__getitem__)
    runner_up = max((s for i, s in enumerate(scores) if i != best), default=0.0)

    if scores[best] < MIN_SCORE or scores[best] - runner_up < MIN_MARGIN:
        return None
    return best

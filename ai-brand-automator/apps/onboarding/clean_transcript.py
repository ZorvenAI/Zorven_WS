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

from apps.onboarding.records.snapshot import transcript_lines

# Spans and segments come from the same STT timestamps; allow float noise.
SPAN_EPSILON = 0.05

# A turn is the source only when it holds this share of the span's words...
MIN_SCORE = 0.4
# ...and is this far ahead of the next best. Below either, no turn is marked:
# pointing the reviewer at the wrong passage is worse than pointing at none.
MIN_MARGIN = 0.1

# Longest prefix before ": " that is read as a speaker label.
MAX_SPEAKER_CHARS = 80

_SPEAKER = re.compile(
    r"^(?P<speaker>[^:]{1,%d}):\s+(?P<text>\S.*)$" % MAX_SPEAKER_CHARS,
    re.DOTALL,
)
_WORD = re.compile(r"[a-z0-9]+")


def _words(text: str) -> set[str]:
    """Lower-cased words longer than three letters.

    Short words are dropped because they are in every turn, and the cleaner
    removes many of them (fillers) anyway.
    """
    return {w for w in _WORD.findall(text.lower()) if len(w) > 3}


def split_turns(transcript_clean: Any) -> list[dict[str, str]]:
    """T2 as ``[{speaker, text}]``, one per statement.

    The statements are ``transcript_lines``' — the same lines the signed
    meeting record numbers — so the review screen and the record show the
    same text, whether T2 was stored as a string or as segments.
    """
    turns = []
    for line in transcript_lines(transcript_clean):
        line = line.strip()
        match = _SPEAKER.match(line)
        if match:
            turns.append(
                {
                    "speaker": match.group("speaker").strip(),
                    "text": match.group("text").strip(),
                }
            )
        else:
            turns.append({"speaker": "", "text": line})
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

    scores = [len(wanted & _words(turn["text"])) / len(wanted) for turn in turns]
    best = max(range(len(scores)), key=scores.__getitem__)
    runner_up = max((s for i, s in enumerate(scores) if i != best), default=0.0)

    if scores[best] < MIN_SCORE or scores[best] - runner_up < MIN_MARGIN:
        return None
    return best

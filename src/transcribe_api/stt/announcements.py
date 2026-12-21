"""Automated announcements in a hearing recording's transcript (DIAAT-458).

A conferencing platform plays a recorded message while people wait for a hearing to start, and the
transcription writes it down every time as if someone had said it. A recognised phrase is an
announcement when it says one of ``KNOWN_WORDINGS`` and nothing else, however many times it says
it. Nothing is inferred from repetition alone, so a person who repeats themselves stays speech, and
a phrase that mixes an announcement with speech stays speech.

``classify`` marks such sections (``DialogueEntry.kind``) and divides a section that mixes
announcements with speech at its phrase boundaries, which a stored section still records: one
``alternatives`` group for each recognised phrase, with its range of ``words``. It runs when a
transcript is read; nothing is rewritten until the next edit saves the result. A section a person
has corrected, accepted, combined or marked either way is left as it is.

Entries are handled as stored (dicts from the JSON column) so that reading a long transcript does
not build a model for every section; the functions also accept models.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from itertools import groupby

from transcribe_api.domain.models_recording import DialogueEntry, new_segment_id

ANNOUNCEMENT = "announcement"
SPEECH = "speech"

# The transcription can split the message in two, each half a phrase of its own.
KNOWN_WORDINGS: tuple[str, ...] = (
    "Waiting for the conference host to join",
    "Waiting for the conference",
    "Host to join",
)

_APOSTROPHES = re.compile(r"['’]")
_NOT_A_WORD = re.compile(r"[^\w\s]")


def _spoken_words(text: str) -> list[str]:
    return _NOT_A_WORD.sub(" ", _APOSTROPHES.sub("", text.lower())).split()


_KNOWN = tuple(_spoken_words(wording) for wording in KNOWN_WORDINGS)


def repeats(text: str) -> int:
    """How many times ``text`` says one known wording, if that is all it says; otherwise 0."""
    words = _spoken_words(text)
    for wording in _KNOWN:
        times, left_over = divmod(len(words), len(wording))
        if times and not left_over and words == wording * times:
            return times
    return 0


@dataclass(frozen=True)
class Phrase:
    text: str
    start_time: float
    end_time: float
    first_word: int
    last_word: int
    confidence: float | None

    @property
    def known(self) -> bool:
        """Whether it says a known wording; if not, it is an announcement because a person marked it."""
        return repeats(self.text) > 0


def _field(item, name: str, default=None):
    return item.get(name, default) if isinstance(item, dict) else getattr(item, name, default)


def phrases(entry) -> list[Phrase] | None:
    """The phrases ``entry`` was grouped from, in order; None unless they account for every word.

    None for a section without word-level detail, and for one whose groups lost their word ranges
    when it was grouped: such a section cannot be divided.
    """
    words = _field(entry, "words") or []
    groups = _field(entry, "alternatives") or []
    if not words or not groups:
        return None
    found: list[Phrase] = []
    next_word = 0
    for group in groups:
        first = _field(group, "start_word_index")
        last = _field(group, "end_word_index")
        candidates = _field(group, "candidates") or []
        if first != next_word or last is None or not first <= last < len(words) or not candidates:
            return None
        found.append(
            Phrase(
                text=_field(candidates[0], "text", ""),
                start_time=_field(words[first], "start_time"),
                end_time=_field(words[last], "end_time"),
                first_word=first,
                last_word=last,
                confidence=_field(candidates[0], "confidence"),
            )
        )
        next_word = last + 1
    return found if next_word == len(words) else None


def _edited(entry) -> bool:
    return bool(
        _field(entry, "corrected_text") is not None
        or _field(entry, "word_corrections")
        or _field(entry, "correction_history")
        or _field(entry, "accepted")
        or _field(entry, "merged")
    )


def _current_text(entry) -> str:
    if isinstance(entry, DialogueEntry):
        return entry.effective_text()
    return DialogueEntry(
        speaker=_field(entry, "speaker", ""),
        text=_field(entry, "text", ""),
        start_time=_field(entry, "start_time", 0.0),
        end_time=_field(entry, "end_time", 0.0),
        corrected_text=_field(entry, "corrected_text"),
        word_corrections=_field(entry, "word_corrections"),
        words=_field(entry, "words"),
    ).effective_text()


def _known_phrases(entry) -> list[Phrase] | None:
    """The section's phrases if every one says a known wording, as transcribed; otherwise None.

    None, then, for a passage that is an announcement only because a person marked it: that is one
    thing, shown, counted and unmarked as a whole.
    """
    found = None if _edited(entry) else phrases(entry)
    return found if found and all(phrase.known for phrase in found) else None


def heard(entry) -> list[Phrase]:
    """Each time an announcement section's message was heard, for showing it line by line: its
    phrases, or the whole section as one line where they are not all known wordings.

    The first starts where the section starts, and the one that ends last ends where the section
    ends: a phrase's own times can be wider than its words', and the section's are all that is
    left of them.
    """
    start = _field(entry, "start_time", 0.0)
    end = _field(entry, "end_time", 0.0)
    found = _known_phrases(entry)
    if not found:
        return [
            Phrase(
                text=_current_text(entry),
                start_time=start,
                end_time=end,
                first_word=0,
                last_word=0,
                confidence=_field(entry, "confidence"),
            )
        ]
    found[0] = replace(found[0], start_time=min(found[0].start_time, start))
    last = _last_to_end(found)
    found[last] = replace(found[last], end_time=max(found[last].end_time, end))
    return found


def _last_to_end(found: list[Phrase]) -> int:
    """The position of the phrase that ends last; of two that end together, the later, so that the
    parts of a divided section end in order."""
    return max(range(len(found)), key=lambda position: (found[position].end_time, position))


def _times_heard(entry) -> int:
    found = _known_phrases(entry)
    if found:
        return sum(repeats(phrase.text) for phrase in found)
    return repeats(_current_text(entry)) or 1


def _taken_for_an_announcement(entry) -> bool:
    """Whether ``classify`` would mark or divide ``entry`` if nobody had marked it."""
    if _edited(entry):
        return False
    found = phrases(entry)
    if found is None:
        return repeats(_field(entry, "text", "")) > 0
    return any(phrase.known for phrase in found)


def _as_dict(entry) -> dict:
    return entry if isinstance(entry, dict) else entry.model_dump()


def _confidence(run: list[Phrase]) -> float | None:
    """Weighted by word count, as grouping a speaker's phrases does (stt/speakers_recording.py)."""
    scored = [(phrase.confidence, len(phrase.text.split())) for phrase in run if phrase.confidence is not None]
    weight = sum(count for _, count in scored)
    return sum(confidence * count for confidence, count in scored) / weight if weight else None


def _section(entry: dict, found: list[Phrase], first: int, last: int, kind: str | None, last_to_end: int) -> dict:
    """The phrases ``first`` to ``last`` (inclusive) of ``entry`` as a section of their own, without an id.

    ``last_to_end`` is ``_last_to_end(found)``, worked out once for all the parts.
    """
    run = found[first : last + 1]
    offset = run[0].first_word
    # Phrases can overlap, so a part ends with its latest phrase, which need not be its last; the
    # part that holds the one that ends last of them all ends where the section does.
    latest = max(phrase.end_time for phrase in run)
    section = {
        **{key: value for key, value in entry.items() if key not in ("id", "kind", "repeat_count")},
        "text": " ".join(phrase.text.strip() for phrase in run),
        "start_time": entry["start_time"] if first == 0 else run[0].start_time,
        "end_time": max(entry["end_time"], latest) if first <= last_to_end <= last else latest,
        "confidence": _confidence(run),
        "words": entry["words"][offset : run[-1].last_word + 1],
        "alternatives": [
            {
                **_as_dict(group),
                "start_word_index": _field(group, "start_word_index") - offset,
                "end_word_index": _field(group, "end_word_index") - offset,
            }
            for group in entry["alternatives"][first : last + 1]
        ],
    }
    if kind is not None:
        section["kind"] = kind
    if kind == ANNOUNCEMENT:
        section["repeat_count"] = sum(repeats(phrase.text) for phrase in run)
    return section


def _classified(entry) -> list:
    if _field(entry, "kind") or _edited(entry):
        return [entry]
    found = phrases(entry)
    if found is None:
        times = repeats(_field(entry, "text", ""))
        return [{**_as_dict(entry), "kind": ANNOUNCEMENT, "repeat_count": times}] if times else [entry]
    counts = [repeats(phrase.text) for phrase in found]
    if not any(counts):
        return [entry]
    if all(counts):
        return [{**_as_dict(entry), "kind": ANNOUNCEMENT, "repeat_count": sum(counts)}]
    stored = _as_dict(entry)
    last_to_end = _last_to_end(found)
    sections = []
    position = 0
    for is_announcement, run in groupby(counts, key=bool):
        length = len(list(run))
        kind = ANNOUNCEMENT if is_announcement else None
        sections.append(_section(stored, found, position, position + length - 1, kind, last_to_end))
        position += length
    return sections


def classify(entries: list) -> list:
    """``entries`` with announcements marked, and sections that mix them with speech divided.

    A divided section's parts have no id: the caller derives one from their content, as for any
    section stored without one. An entry that needs no change is returned as it was given.
    """
    return [section for entry in entries for section in _classified(entry)]


def as_announcement(entry) -> dict:
    stored = _as_dict(entry)
    return {**stored, "kind": ANNOUNCEMENT, "repeat_count": _times_heard(stored)}


class NoSuchPhraseError(ValueError):
    """Raised by ``as_speech`` alone, so that a caller can refuse it without catching every ValueError."""


def as_speech(entry, phrase_index: int | None = None) -> list[dict]:
    """An announcement section marked as speech by a person: all of it, or one time it was heard.

    ``phrase_index`` is a position in ``heard(entry)``. That phrase becomes a speech section between
    what was heard before it and after it, which stay announcements; the first of them keeps the
    section's id. Raises NoSuchPhraseError if there is no such phrase.

    The speech is marked as such only where the rule would otherwise take it for an announcement
    again: a passage a person had marked goes back to being an ordinary section.
    """
    stored = _as_dict(entry)
    lines = heard(stored)
    if phrase_index is not None and not 0 <= phrase_index < len(lines):
        raise NoSuchPhraseError("No such phrase in this section")
    if phrase_index is None or len(lines) == 1:
        kind = SPEECH if _taken_for_an_announcement(stored) else None
        return [{**stored, "kind": kind, "repeat_count": None}]
    last_to_end = _last_to_end(lines)
    sections = []
    if phrase_index > 0:
        sections.append(_section(stored, lines, 0, phrase_index - 1, ANNOUNCEMENT, last_to_end))
    sections.append(_section(stored, lines, phrase_index, phrase_index, SPEECH, last_to_end))
    if phrase_index < len(lines) - 1:
        sections.append(_section(stored, lines, phrase_index + 1, len(lines) - 1, ANNOUNCEMENT, last_to_end))
    return [
        {**section, "id": stored.get("id") if position == 0 else new_segment_id()}
        for position, section in enumerate(sections)
    ]

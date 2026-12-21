"""A transcript section as the hearing page shows it: its text, and the words underlined as unsure (DIAAT-531).

Azure scores the words it heard ("ten o'clock"); the page shows them as written ("10:00") and scores each shown word by
the ones it was heard as. A correction is stored against the words heard, and replaces the shown words that stand for
them. These are the page's own rules, in transcribe-web's lib/recording/word-alignment.ts and display-runs.ts, so that
Ask quotes and names what a judge sees: change them together.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import reduce
from itertools import groupby
from operator import add, attrgetter, itemgetter

from transcribe_api.domain.models_recording import DialogueEntry

_SPOKEN_ONE_BY_ONE = re.compile(r"[0-9/.:-]")
_CAPITAL = re.compile(r"[A-Z]")


@dataclass(frozen=True)
class Run:
    text: str
    unsure: bool


def shown_runs(entry: DialogueEntry, threshold: float) -> list[Run]:
    """The section's text, cut where the underlining starts and stops: joined by spaces, the runs are all of it."""
    return [
        Run(" ".join(" ".join(text for text, _ in pieces).split()), unsure)
        for unsure, pieces in groupby(_shown_pieces(entry, threshold), key=itemgetter(1))
    ]


def _shown_pieces(entry: DialogueEntry, threshold: float) -> Iterable[tuple[str, bool]]:
    if entry.corrected_text is not None:
        return [(entry.corrected_text, False)]
    heard = entry.words
    if not heard:
        return [(entry.text, False)]
    shown = entry.text.split()
    if len(shown) > len(heard):
        shown[len(heard) - 1 :] = [" ".join(shown[len(heard) - 1 :])]
    unsure: list[bool] = []
    shown_as: list[int] = []
    for i, count in enumerate(_heard_for_each(shown, len(heard))):
        heard_as = heard[len(shown_as) : len(shown_as) + count]
        # Not sum(): it corrects the rounding that the page's own loop keeps, which decides a score at the threshold.
        confidence = reduce(add, (word.confidence for word in heard_as)) / count
        unsure.append(confidence < threshold and not entry.accepted)
        shown_as += [i] * count
    corrections = sorted(entry.word_corrections or (), key=attrgetter("start_word_index"))
    replaced = [shown_as[each.start_word_index : each.end_word_index + 1] for each in corrections]
    for i in set().union(*replaced):
        shown[i], unsure[i] = "", False
    for each, places in zip(corrections, replaced, strict=True):
        if places:
            shown[places[0]] += f" {each.text}"
    return zip(shown, unsure, strict=True)


def _heard_for_each(shown: list[str], heard: int) -> list[int]:
    weights = [_spoken_as(word) for word in shown]
    total = sum(weights)
    shares = [weight / total * (heard - len(shown)) for weight in weights]
    counts = [1 + int(share) for share in shares]
    by_remainder = sorted(range(len(shown)), key=lambda i: (int(shares[i]) - shares[i], i))
    for i in by_remainder[: heard - sum(counts)]:
        counts[i] += 1
    return counts


def _spoken_as(word: str) -> int:
    capitals = len(_CAPITAL.findall(word))
    return max(1, len(_SPOKEN_ONE_BY_ONE.findall(word)) + (capitals if capitals > 1 else 0))

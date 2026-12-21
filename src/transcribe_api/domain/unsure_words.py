"""The words of a transcript section that the hearing page underlines as unsure (DIAAT-531).

Azure scores the words it heard ("ten o'clock"); the page shows them as written ("10:00") and scores each shown word by
the ones it was heard as. These are the page's own rules, in transcribe-web's lib/recording/word-alignment.ts and
display-runs.ts, so that Ask names what a judge sees underlined: change them together.
"""

from __future__ import annotations

import re
from functools import reduce
from itertools import groupby
from operator import add, itemgetter

from transcribe_api.domain.models_recording import DialogueEntry

_SPOKEN_ONE_BY_ONE = re.compile(r"[0-9/.:-]")
_CAPITAL = re.compile(r"[A-Z]")


def unsure_words(entry: DialogueEntry, threshold: float) -> list[str]:
    """Each run of words underlined together is one."""
    heard = entry.words or []
    if not heard or entry.accepted or entry.corrected_text is not None:
        return []
    corrected = {
        i for each in entry.word_corrections or () for i in range(each.start_word_index, each.end_word_index + 1)
    }
    shown = entry.text.split()
    if len(shown) > len(heard):
        shown[len(heard) - 1 :] = [" ".join(shown[len(heard) - 1 :])]
    marked: list[tuple[bool, str]] = []
    start = 0
    for word, count in zip(shown, _heard_for_each(shown, len(heard)), strict=True):
        heard_as = range(start, start + count)
        # Not sum(): it corrects the rounding that the page's own loop keeps, which decides a score at the threshold.
        confidence = reduce(add, (heard[i].confidence for i in heard_as)) / count
        marked.append((confidence < threshold and corrected.isdisjoint(heard_as), word))
        start += count
    return [" ".join(word for _, word in run) for unsure, run in groupby(marked, key=itemgetter(0)) if unsure]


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

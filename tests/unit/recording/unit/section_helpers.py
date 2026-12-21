from __future__ import annotations

import json
from pathlib import Path

from transcribe_api.domain.models_recording import DialogueEntry, WordCorrection, WordInfo

# ``shown`` and ``underlined`` are transcribe-web's own: its shownPieces and buildRuns, run on each ``section``.
ON_THE_PAGE = json.loads((Path(__file__).parent / "shown_on_the_page.json").read_text())


def section(text: str, heard: str = "", corrections: tuple[tuple[int, int, str], ...] = (), **fields) -> DialogueEntry:
    """``heard``: the words as recognised, each with its confidence after a colon where that isn't high."""
    words = [
        WordInfo(text=word, start_time=n, end_time=n + 1, confidence=float(confidence or 0.95))
        for n, (word, _, confidence) in enumerate(each.partition(":") for each in heard.split())
    ]
    corrected = [
        WordCorrection(start_word_index=first, end_word_index=last, text=instead)
        for first, last, instead in corrections
    ]
    fields = {"id": "seg_1", "speaker": "Judge", "start_time": 0, "end_time": 9, **fields}
    return DialogueEntry(text=text, words=words or None, word_corrections=corrected or None, **fields)

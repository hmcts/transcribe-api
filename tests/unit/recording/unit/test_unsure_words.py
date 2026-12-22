"""Ask names the words the hearing page underlines. The page's own tests of this rule are transcribe-web's
tests/recording/unit/lib/word-alignment.test.ts and display-runs.test.ts."""

from __future__ import annotations

import pytest

from transcribe_api.domain.models_recording import DialogueEntry, WordCorrection, WordInfo
from transcribe_api.domain.unsure_words import unsure_words


def _section(text: str, heard: str, **fields) -> DialogueEntry:
    """``heard``: the words as recognised, each with its confidence after a colon where that isn't high."""
    words = [
        WordInfo(text=word, start_time=n, end_time=n + 1, confidence=float(confidence or 0.95))
        for n, (word, _, confidence) in enumerate(each.partition(":") for each in heard.split())
    ]
    return DialogueEntry(id="seg_1", speaker="Judge", text=text, start_time=0, end_time=9, words=words, **fields)


@pytest.mark.parametrize(
    ("text", "heard", "underlined"),
    [
        pytest.param(
            "Ms Rowan is here.", "ms rowan:0.38 is:0.65 here:0.6", ["Rowan", "here."], id="below-the-threshold"
        ),
        pytest.param(
            "The first date weekend offer is in March.",
            "the first date:0.5 weekend:0.6 offer is in march:0.6",
            ["date weekend", "March."],
            id="side-by-side-are-one",
        ),
        pytest.param("At 10:00 by video.", "at ten o'clock:0.5 by video", [], id="a-time-sure-on-average"),
        pytest.param("At 10:00 by video.", "at ten:0.6 o'clock:0.5 by video", ["10:00"], id="a-time-unsure-on-average"),
        pytest.param(
            "Claim PA/0521 was struck out.",
            "claim p a slash zero five two one was struck:0.4 out",
            ["struck"],
            id="after-a-case-reference",
        ),
        pytest.param(
            "10:30 by video.", "half:0.6 past:0.7 ten:0.65 by video", ["10:30"], id="a-time-unsure-by-rounding-alone"
        ),
        pytest.param("Rule 1.2.3 applies.", "rule one point two point three:0.1 applies", [], id="points-are-spoken"),
        pytest.param("Good morning, Hale.", "good morning mister:0.4 hale", ["morning,"], id="one-capital-is-not"),
        pytest.param("The van. It was his.", "the van:0.4 his", ["van."], id="more-shown-than-heard"),
        pytest.param("The van. It was his.", "the van his:0.4", ["It was his."], id="the-rest-go-with-the-last-heard"),
        pytest.param("", "the:0.4", [], id="nothing-shown"),
    ],
)
def test_the_words_named_are_those_the_page_underlines(text, heard, underlined):
    assert unsure_words(_section(text, heard), 0.65) == underlined


def test_a_corrected_word_is_no_longer_unsure_and_parts_those_either_side_of_it():
    section = _section("The kestrel lane depot closed.", "the kestrel:0.4 lane:0.4 depot:0.4 closed")
    section.word_corrections = [WordCorrection(start_word_index=2, end_word_index=2, text="Lane")]

    assert unsure_words(section, 0.65) == ["kestrel", "depot"]


@pytest.mark.parametrize("reviewed", [{"accepted": True}, {"corrected_text": "The Kessel depot."}])
def test_a_section_accepted_or_retyped_has_none(reviewed):
    assert unsure_words(_section("The kestrel depot.", "the kestrel:0.4 depot", **reviewed), 0.65) == []


def test_a_section_without_word_times_has_none():
    section = DialogueEntry(id="seg_1", speaker="Judge", text="The depot.", start_time=0, end_time=1, confidence=0.4)

    assert unsure_words(section, 0.65) == []

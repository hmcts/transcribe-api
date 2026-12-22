"""Ask reads a section, and names the words underlined in it, as the hearing page shows them. The page's own tests of
these rules are transcribe-web's tests/recording/unit/lib/word-alignment.test.ts and display-runs.test.ts."""

from __future__ import annotations

import pytest

from tests.unit.recording.unit.section_helpers import ON_THE_PAGE, section
from transcribe_api.domain.models_recording import DialogueEntry
from transcribe_api.domain.unsure_words import shown_runs


def _underlined(entry: DialogueEntry) -> list[str]:
    return [run.text for run in shown_runs(entry, 0.65) if run.unsure]


@pytest.mark.parametrize("page", ON_THE_PAGE, ids=lambda page: page["case"])
def test_a_section_reads_as_the_page_shows_it(page):
    entry = section(**page["section"])

    assert " ".join(run.text for run in shown_runs(entry, 0.65)) == page["shown"]
    assert _underlined(entry) == page["underlined"]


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
    assert _underlined(section(text, heard)) == underlined


def test_a_corrected_word_is_no_longer_unsure_and_parts_those_either_side_of_it():
    entry = section("The kestrel lane depot closed.", "the kestrel:0.4 lane:0.4 depot:0.4 closed", ((2, 2, "Lane"),))

    assert _underlined(entry) == ["kestrel", "depot"]


@pytest.mark.parametrize("reviewed", [{"accepted": True}, {"corrected_text": "The Kessel depot."}])
def test_a_section_accepted_or_retyped_has_none(reviewed):
    assert _underlined(section("The kestrel depot.", "the kestrel:0.4 depot", **reviewed)) == []


def test_a_section_with_nothing_shown_has_no_place_for_a_correction():
    assert shown_runs(section("", "um", ((0, 0, "Yes."),)), 0.65) == []


def test_a_section_without_word_times_has_none():
    assert _underlined(section("The depot.", confidence=0.4)) == []

"""DIAAT-547 backend-19 spike: the numbered-prefix detector of ``conditions_spike`` (D6).

The first tests build Word templates with ``template_docx`` fixtures and read their tags with the live
``find_boxes``, so the detector is checked on what an uploaded file gives. The rest list the cases the
heuristic does not group: they are the "fails on" list of ``decisions/backend-19-conditions-spike.md``.
The real AAT templates are not available (a person must supply them), so nothing here claims the heuristic
matches them.
"""

from __future__ import annotations

import pytest

from tests.unit.conditions_spike import numbered_prefix_groups, split_numbered
from tests.unit.template_docx import JUDGMENT, Sdt, make_template
from transcribe_api.documents.uploaded_templates import find_boxes

PARTY_TITLES = ["Claimant", "Respondent"]


def tags_of(paragraphs: list[list[str | Sdt]]) -> list[str]:
    return [box.key for box in find_boxes(make_template(paragraphs))]


def party_paragraphs(count: int) -> list[list[str | Sdt]]:
    return [
        [
            Sdt(f"Party{n}Name"),
            " (",
            Sdt(f"Party{n}Title", kind="dropdown", options=PARTY_TITLES),
            "), represented by ",
            Sdt(f"Party{n}Rep"),
        ]
        for n in range(1, count + 1)
    ]


def test_five_numbered_parties_of_an_uploaded_template_are_one_group() -> None:
    tags = tags_of(
        [
            ["Case: ", Sdt("Reference")],
            *party_paragraphs(5),
            [Sdt("JudgmentText", "Judgment text")],
        ]
    )
    assert numbered_prefix_groups(tags) == [
        (
            "Party",
            [f"Party{n}{part}" for n in range(1, 6) for part in ("Name", "Title", "Rep")],
        )
    ]


def test_groups_come_in_the_order_of_their_first_box_and_tags_by_number_then_template_order() -> None:
    tags = [
        "Respondent1Name",
        "Reference",
        "Party1Name",
        "Party1Rep",
        "Respondent1Rep",
        "Party2Rep",
        "Party2Name",
        "Respondent2Name",
        "Respondent2Rep",
    ]
    assert numbered_prefix_groups(tags) == [
        ("Respondent", ["Respondent1Name", "Respondent1Rep", "Respondent2Name", "Respondent2Rep"]),
        ("Party", ["Party1Name", "Party1Rep", "Party2Rep", "Party2Name"]),
    ]


def test_ten_instances_are_ordered_as_numbers_not_as_text() -> None:
    tags = [f"Party{n}{part}" for n in range(10, 0, -1) for part in ("Name", "Rep")]
    ((prefix, grouped),) = numbered_prefix_groups(tags)
    assert prefix == "Party"
    assert grouped[:4] == ["Party1Name", "Party1Rep", "Party2Name", "Party2Rep"]
    assert grouped[-2:] == ["Party10Name", "Party10Rep"]
    assert len(grouped) == 20


def test_a_separator_belongs_to_the_prefix_and_the_suffix() -> None:
    tags = ["Party_1_Name", "Party_1_Rep", "Party_2_Name", "Party_2_Rep"]
    assert numbered_prefix_groups(tags) == [("Party_", tags)]


def test_a_tag_with_a_second_number_is_numbered_by_the_first() -> None:
    tags = ["Party1Line1", "Party1Line2", "Party2Line1", "Party2Line2"]
    assert numbered_prefix_groups(tags) == [("Party", tags)]


def test_a_tag_repeated_in_the_input_counts_once() -> None:
    tags = ["Party1Name", "Party1Rep", "Party2Name", "Party2Rep", "Party2Name"]
    assert numbered_prefix_groups(tags) == [("Party", tags[:4])]


def test_no_tags_and_no_numbers_have_no_groups() -> None:
    assert numbered_prefix_groups([]) == []
    assert numbered_prefix_groups(["Reference", "HearingDate", "JudgmentText"]) == []


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("Party1Name", ("Party", 1, "Name")),
        ("Party12", ("Party", 12, "")),
        ("Party_3_Rep", ("Party_", 3, "_Rep")),
        ("Party1Line2", ("Party", 1, "Line2")),
        ("Party", None),
        ("1Party", None),
        ("Party01Name", None),
        ("Party0Name", None),
        ("Form100Part", None),
    ],
)
def test_split_numbered(tag: str, expected: tuple[str, int, str] | None) -> None:
    assert split_numbered(tag) == expected


# The cases the heuristic does not group. Each one shows its boxes one by one, as today (D6).


def test_fails_on_the_live_judgment_fixture_because_party_1_lacks_a_representative() -> None:
    """The generic fixture of the live tests: Party1 and Party2 have a name and a title, but only
    Party 2 has a representative (and the name boxes are tagged ``Party1`` and ``Party2``). The
    instances do not have the same boxes, so it is not a repeat."""
    tags = tags_of(JUDGMENT)
    assert "Party1" in tags
    assert "Party2Rep" in tags
    assert numbered_prefix_groups(tags) == []


def test_fails_when_one_instance_has_a_box_the_others_lack() -> None:
    tags = ["Party1Name", "Party1Title", "Party2Name", "Party2Title", "Party2Rep"]
    assert numbered_prefix_groups(tags) == []


def test_fails_when_the_numbers_have_a_gap_or_do_not_start_at_one() -> None:
    assert (
        numbered_prefix_groups(["Party1Name", "Party1Rep", "Party2Name", "Party2Rep", "Party4Name", "Party4Rep"]) == []
    )
    assert numbered_prefix_groups(["Party2Name", "Party2Rep", "Party3Name", "Party3Rep"]) == []
    assert numbered_prefix_groups(["Party0Name", "Party0Rep", "Party1Name", "Party1Rep"]) == []


def test_fails_for_one_numbered_instance() -> None:
    assert numbered_prefix_groups(["Party1Name", "Party1Rep"]) == []


def test_fails_when_the_first_instance_has_no_number() -> None:
    """Appellant, Appellant2: a copy of one box (the Same as another box pattern), not a repeat."""
    assert numbered_prefix_groups(["AppellantName", "AppellantName2", "AppellantName3"]) == []
    assert numbered_prefix_groups(["Party", "PartyRep", "Party2", "Party2Rep"]) == []


def test_fails_when_the_case_or_the_prefix_differs() -> None:
    assert numbered_prefix_groups(["Party1Name", "Party1Rep", "party2Name", "party2Rep"]) == []
    assert numbered_prefix_groups(["Appellant1Name", "Appellant1Rep", "Respondent2Name", "Respondent2Rep"]) == []


def test_fails_when_the_separators_are_mixed() -> None:
    assert numbered_prefix_groups(["Party1Name", "Party1Rep", "Party_2_Name", "Party_2_Rep"]) == []


def test_fails_on_three_digit_or_zero_padded_numbers() -> None:
    assert numbered_prefix_groups(["Party001Name", "Party001Rep", "Party002Name", "Party002Rep"]) == []
    assert numbered_prefix_groups(["Form100Name", "Form100Rep", "Form101Name", "Form101Rep"]) == []


def test_fails_on_a_tag_that_starts_with_the_number() -> None:
    assert numbered_prefix_groups(["1Name", "1Rep", "2Name", "2Rep"]) == []


def test_a_numbered_list_of_single_lines_is_not_a_repeat_by_default() -> None:
    lines = ["Address1", "Address2", "Address3"]
    assert numbered_prefix_groups(lines) == []
    # The web owner can allow it, knowing it then groups lines that are not parties.
    assert numbered_prefix_groups(lines, min_fields=1) == [("Address", lines)]


def test_cannot_tell_a_repeat_from_numbered_sections_with_the_same_shape() -> None:
    """The known false positive: any numbered set of the same boxes looks like parties. The UI
    must therefore offer the repeater as the template's setting, not only by detection (D31 `repeat`)."""
    tags = ["Schedule1Title", "Schedule1Text", "Schedule2Title", "Schedule2Text"]
    assert numbered_prefix_groups(tags) == [("Schedule", tags)]

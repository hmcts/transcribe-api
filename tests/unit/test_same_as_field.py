"""Same as another box: a box that prints what another box of the template prints, for
a value the Word template has under several tags (an appellant's name in ten places, as
AppellantName, AppellantName2...). One repeating a question is on the judge's form too,
starting with the answer to that question, which they can change; left empty, it prints
what that question's box prints. One repeating a box BenchNotes fills is not on it."""

from __future__ import annotations

from tests.unit.template_docx import Sdt, document_text, make_template
from transcribe_api.documents import content_lists as cl
from transcribe_api.documents import uploaded_templates as t

TEMPLATE = [
    ["Appeal number: ", Sdt("AppealNumber")],
    ["Appellant: ", Sdt("AppellantName", "Appellant name")],
    ["Hearing type: ", Sdt("HearingType")],
    [Sdt("HearingDescription")],
    [Sdt("Directions")],
    [Sdt("JudgmentText", "Judgment text")],
    ["The appeal of ", Sdt("AppellantName2"), " is decided as follows."],
    ["Signed for ", Sdt("NameAgain"), " (", Sdt("TypeAgain"), ")"],
    [Sdt("DescriptionAgain")],
    [Sdt("DirectionsAgain")],
]

HEARING_TYPES = cl.by_id(
    cl.content_lists(
        {
            "lists": [
                {
                    "id": "hearings",
                    "name": "Hearing types",
                    "parts": [{"id": "description", "name": "Hearing description", "tag": "HD", "kind": "long_text"}],
                    "items": [
                        {"id": "cvp", "title": "Video (CVP)", "values": {"description": "By **video**."}},
                        {"id": "paper", "title": "On the papers", "values": {"description": "On the papers."}},
                        {"id": "none", "title": "No hearing", "values": {}},
                    ],
                }
            ]
        }
    )
)


def _same_as(tag: str, source: str | None) -> t.TemplateField:
    return t.TemplateField(tag=tag, label=tag, type="same_as", same_as=source)


def _fields() -> list[t.TemplateField]:
    return [
        t.TemplateField(tag="AppealNumber", label="Appeal number"),
        t.TemplateField(tag="AppellantName", label="Appellant name"),
        t.TemplateField(tag="HearingType", label="Hearing type", type="dropdown", content_list="hearings"),
        t.TemplateField(
            tag="HearingDescription", label="Description", type="from_list", question="HearingType", part="description"
        ),
        t.TemplateField(tag="Directions", label="Directions", type="long_text", required=False),
        t.TemplateField(tag="JudgmentText", label="Judgment text", type="dictated"),
        _same_as("AppellantName2", "AppellantName"),
        _same_as("NameAgain", "AppellantName"),
        _same_as("TypeAgain", "HearingType"),
        _same_as("DescriptionAgain", "HearingDescription"),
        _same_as("DirectionsAgain", "Directions"),
    ]


def _texts(values: dict[str, t.Value]) -> dict[str, t.BoxContent]:
    fields = _fields()
    kept, problems = t.check_values(fields, values, HEARING_TYPES)
    assert problems == []
    return t.box_text(
        fields,
        kept,
        t.FillContext(
            jurisdiction_name="IAC test",
            year=2026,
            dictated_texts=t.dictated_texts(fields, None, ["The appeal is allowed."], ""),
            lists=HEARING_TYPES,
        ),
    )


ANSWERS = {
    "AppealNumber": "PA/12345/2026",
    "AppellantName": "A B C",
    "HearingType": "cvp",
    "Directions": "File a skeleton argument within 14 days.\nThe respondent is to file a review.",
}


def test_a_same_as_box_prints_what_its_box_prints_wherever_it_is(tmp_path):
    output = t.fill_template(make_template(TEMPLATE), _texts(ANSWERS), tmp_path / "out.docx")

    assert document_text(output.read_bytes()) == [
        "Appeal number: PA/12345/2026",
        "Appellant: A B C",
        "Hearing type: Video (CVP)",
        "By video.",
        "File a skeleton argument within 14 days.",
        "The respondent is to file a review.",
        "The appeal is allowed.",
        "The appeal of A B C is decided as follows.",
        "Signed for A B C (Video (CVP))",
        "By video.",
        "File a skeleton argument within 14 days.",
        "The respondent is to file a review.",
    ]


def test_a_same_as_box_copies_formatted_content_as_its_own():
    texts = _texts(ANSWERS)
    assert texts["DescriptionAgain"] == texts["HearingDescription"]  # bold kept
    assert texts["DescriptionAgain"] is not texts["HearingDescription"]  # a copy: changing one leaves the other
    assert texts["DirectionsAgain"] == texts["Directions"]


def test_a_same_as_box_is_empty_when_its_box_is():
    texts = _texts({**ANSWERS, "Directions": ""})
    assert "Directions" not in texts
    assert "DirectionsAgain" not in texts


def test_a_copy_of_a_question_is_on_the_judges_form_as_that_question():
    asked = {f.tag: f for f in t.asked_fields(_fields())}

    assert list(asked) == [
        "AppealNumber",
        "AppellantName",
        "HearingType",
        "Directions",
        "AppellantName2",
        "NameAgain",
        "TypeAgain",
        "DirectionsAgain",
    ]  # not DescriptionAgain: BenchNotes fills the box it repeats
    again = asked["TypeAgain"]
    assert (again.label, again.type, again.content_list, again.same_as) == (
        "TypeAgain",
        "dropdown",
        "hearings",
        "HearingType",
    )
    assert again.required is False  # left empty, it prints what HearingType prints
    assert asked["DirectionsAgain"].type == "long_text"


def test_a_copy_of_a_question_prints_the_judges_own_answer_to_it():
    texts = _texts(
        {
            **ANSWERS,
            "AppellantName2": "Someone else",
            "TypeAgain": "paper",
            "DirectionsAgain": "No directions.",
        }
    )

    assert texts["AppellantName"] == "A B C"
    assert texts["AppellantName2"] == "Someone else"
    assert texts["NameAgain"] == "A B C"  # not answered: the same as its question
    assert (texts["HearingType"], texts["TypeAgain"]) == ("Video (CVP)", "On the papers")
    assert texts["DirectionsAgain"] == [t.BoxParagraph(text="No directions.")]


def test_a_copy_of_a_question_is_checked_as_that_question():
    _, problems = t.check_values(_fields(), {**ANSWERS, "TypeAgain": "gone", "DescriptionAgain": "x"}, HEARING_TYPES)
    assert problems == [
        "“DescriptionAgain” is not a field of this template.",
        "“TypeAgain” has a choice that is not one of its options.",
    ]


def _fill(fields: list[t.TemplateField], values: dict[str, t.Value]) -> dict[str, t.BoxContent]:
    kept, problems = t.check_values(fields, values, HEARING_TYPES)
    assert problems == []
    return t.box_text(
        fields,
        kept,
        t.FillContext(
            jurisdiction_name="IAC test",
            year=2026,
            dictated_texts=t.dictated_texts(fields, None, ["The appeal is allowed."], ""),
            lists=HEARING_TYPES,
        ),
    )


def _lines(content: t.BoxContent | None) -> list[str]:
    assert isinstance(content, list)
    return [p.text for p in content]


def test_a_copy_answered_with_nothing_to_print_does_not_print_its_questions_answer():
    fields = [
        t.TemplateField(tag="Type", label="Type", type="dropdown", content_list="hearings", part="description"),
        _same_as("TypeAgain", "Type"),
        t.TemplateField(tag="JudgmentText", label="Judgment text", type="dictated"),
    ]

    texts = _fill(fields, {"Type": "cvp", "TypeAgain": "none"})

    assert _lines(texts["Type"]) == ["By video."]
    assert "TypeAgain" not in texts  # "No hearing" has no description: nothing, not "By video."


def test_a_box_printing_every_question_on_a_list_counts_a_copys_choice():
    fields = [
        t.TemplateField(tag="Type", label="Type", type="dropdown", content_list="hearings"),
        _same_as("TypeAgain", "Type"),
        t.TemplateField(
            tag="Descriptions",
            label="Descriptions",
            type="from_list",
            question="Type",
            part="description",
            every_question=True,
        ),
        t.TemplateField(tag="JudgmentText", label="Judgment text", type="dictated"),
    ]

    texts = _fill(fields, {"Type": "cvp", "TypeAgain": "paper"})

    assert _lines(texts["Descriptions"]) == ["By video.", "On the papers."]


def _problems(*fields: t.TemplateField) -> list[str]:
    tags = [f.tag for f in fields]
    boxes = [t.Box(key=tag, label=tag, kind="text") for tag in [*tags, "JudgmentText"]]
    dictated = t.TemplateField(tag="JudgmentText", label="Judgment text", type="dictated")
    return t.field_problems(boxes, [*fields, dictated])


def test_saving_says_what_a_same_as_box_is_missing():
    name = t.TemplateField(tag="AppellantName", label="Appellant name")
    assert _problems(name, _same_as("AppellantName2", "AppellantName")) == []
    assert _problems(name, _same_as("AppellantName2", None)) == [
        "Choose the box whose content “AppellantName2” prints."
    ]
    assert _problems(name, _same_as("AppellantName2", "AppellantName2")) == [
        "“AppellantName2” cannot print the same as itself: choose another box."
    ]
    assert _problems(name, _same_as("AppellantName2", "Gone")) == [
        "“AppellantName2” prints the same as Gone, which is not a box of this template: choose another."
    ]
    chained = _problems(name, _same_as("AppellantName2", "AppellantName"), _same_as("Name3", "AppellantName2"))
    assert chained == [
        (
            "“Name3” prints the same as “AppellantName2”, which is itself a copy:"
            " choose the box “AppellantName2” prints the same as."
        )
    ]


def test_same_as_is_kept_only_for_its_type_and_stored_only_when_set():
    copy_box, text_box = t.normalise_fields(
        [
            t.TemplateField(tag="Again", label="Again", type="same_as", same_as="Name", required=True),
            t.TemplateField(tag="Name", label="Name", same_as="Again"),
        ]
    )
    assert copy_box.stored()["same_as"] == "Name"
    assert copy_box.required is False  # BenchNotes fills it
    assert text_box.same_as is None
    assert "same_as" not in text_box.stored()  # templates without it read as before

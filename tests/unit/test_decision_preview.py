"""DIAAT-562 part A, DIAAT-539, DIAAT-540, DIAAT-541 (D10, DA-8, DA-9, DA-14): the decision document built from a template and
the judge's inputs without storing anything and without failing on missing answers
(``documents/decision_preview.py``, ``POST /api/decisions/preview``).

The first half tries the engine on templates made in code; the second the route through the application on SQLite, with
a real uploaded template. The parity guard is the point of the unit: the text of the page (the flattened document) equals,
paragraph for paragraph, the text of the .docx ``fill_template`` writes from the same texts.
"""

from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from sqlmodel import Session, select

from tests.unit.jurisdiction_fixtures import add_jurisdiction, add_member, add_user, client_as
from tests.unit.template_docx import JUDGMENT, document_text, make_template

# The fixtures of the template tests: an admin who uploads and enables a template, a judge, and the stored documents.
from tests.unit.test_jurisdiction_templates_api import (  # noqa: F401
    VALUES,
    _enabled_template,
    _submission,
    admin_app,
    as_admin,
    as_et_judge,
    et,
    judge_app,
    stored,
)
from tests.unit.test_template_layout import block_box, box, docx_of, p, r, tbl, tc, tr
from tests.unit.test_uploaded_templates import DOCUMENTS
from transcribe_api import jurisdiction_templates
from transcribe_api.documents import content_lists as cl
from transcribe_api.documents import decision_preview, template_layout
from transcribe_api.documents import uploaded_templates as t
from transcribe_api.documents.decision_model import DRAFT_NOTICE, DecisionDocument, DecisionInputs, Gap, Paragraph
from transcribe_api.domain.models_dictation import AuditLog, JurisdictionTemplate, SettingVersion
from transcribe_api.runtime import settings_dictation

pytestmark = pytest.mark.real_jurisdictions

TODAY = date(2026, 12, 20)


@pytest.fixture(autouse=True)
def _fresh_layout_cache():
    template_layout.clear_cache()
    yield
    template_layout.clear_cache()


# --- templates made in code -------------------------------------------------------------------------------------------


def field(tag: str, type_: str = "text", label: str | None = None, *, required: bool = True, **more) -> t.TemplateField:
    # A dictated box is stored with required false whatever the admin wrote (spec 2.0.4 item 1): the fixtures do the same.
    return t.TemplateField(tag=tag, label=label or tag, type=type_, required=required and type_ != "dictated", **more)


def version_of(fields: list[t.TemplateField], content: bytes) -> jurisdiction_templates.TemplateVersion:
    return jurisdiction_templates.TemplateVersion(
        id=uuid4(),
        name="Test template",
        service=None,
        sha256="0" * 64,
        fields=fields,
        revision="rev-1",
        content=content,
    )


def inputs(values=None, *, sections=None, transcript=None, notes=None) -> DecisionInputs:
    return DecisionInputs(
        template_id=uuid4(), values=values or {}, sections=sections, transcript=transcript or [], notes=notes
    )


def build(fields, content, values=None, *, lists=None, **more) -> decision_preview.Built:
    return decision_preview.build(
        version_of(fields, content),
        inputs(values, **{k: more.pop(k) for k in ("sections", "transcript", "notes") if k in more}),
        lists or {},
        "ET name",
        "Ivy Judge",
        today=TODAY,
        **more,
    )


JUDGMENT_FIELDS = [
    field("Jurisdiction", "written", required=False, rules=[t.AnswerRule(text="{{Jurisdiction}}")]),
    field("Reference", label="Case number"),
    field("HearingDate", "date", "Hearing date"),
    field("Party1", label="Party 1 name"),
    field("Party1Title", "dropdown", "Party 1 title", options=["Claimant", "Respondent"]),
    field("Party2", label="Party 2 name", required=False),
    field("Party2Title", "dropdown", "Party 2 title", required=False, options=["Claimant", "Respondent"]),
    field("Party2Rep", label="Party 2 representative", required=False),
    field("JudgmentText", "dictated", "Judgment text"),
    field("Year", "written", required=False, rules=[t.AnswerRule(text="{{Year}}")]),
]
JUDGMENT_FILE = make_template(JUDGMENT)
COMPLETE = {
    "Reference": "1234/2026",
    "HearingDate": "2026-02-12",
    "Party1": "A Smith",
    "Party1Title": "Claimant",
    "Party2": "B Jones",
    "Party2Title": "Respondent",
    "Party2Rep": "C Brown",
}
JUDGMENT_DICTATION = {"transcript": ["The claim succeeds."], "notes": "<p>Costs are reserved.</p>"}

# One template using every kind of box, the way an admin links them.
(DOCS,) = DOCUMENTS.values()
BUNDLE, SKELETON = (i.id for i in DOCS.items if i.title in ("Bundle", "Skeleton"))
EVERYTHING_FILE = docx_of(
    p(r("Name: "), box("Name")),
    p(box("Facts")),
    p(r("Heard on "), box("Date")),
    p(r("Pages: "), box("Pages")),
    p(r("Attended: "), box("Attended")),
    p(r("Outcome: "), box("Outcome")),
    p(box("Docs")),
    p(box("DocsText")),
    p(box("Rule28")),
    p(r("Counsel: "), box("Counsel")),
    p(r("Written for "), box("NameAgain"), r(".")),
    p(r("Rule again: "), box("Rule28Again")),
    p(r("The same outcome: "), box("OutcomeAgain")),
    p(box("Evidence")),
    p(box("Findings")),
)
EVERYTHING_FIELDS = [
    field("Name", label="Full name"),
    field("Facts", "long_text", "Facts"),
    field("Date", "date"),
    field("Pages", "number"),
    field("Attended", "yes_no", "Appellant attended"),
    field("Outcome", "dropdown", options=["Allowed", "Dismissed"]),
    field("Docs", "multi_select", "Documents", required=False, content_list=DOCS.id),
    field("DocsText", "from_list", "Documents wording", question="Docs", empty_text="No documents."),
    field(
        "Rule28",
        "written",
        "Rule 28",
        rules=[t.AnswerRule(field="Attended", answer="no", text="The appellant did not attend; I applied rule 28.")],
    ),
    field("Counsel", required=False),
    field("NameAgain", "same_as", "Name again", same_as="Name"),
    field("Rule28Again", "same_as", "Rule 28 again", same_as="Rule28"),
    field("OutcomeAgain", "same_as", "Outcome again", same_as="Outcome"),
    field("Evidence", "dictated", "Evidence"),
    field("Findings", "dictated", "Findings"),
]
EVERYTHING = {
    "Name": "Ana Smith",
    "Facts": "She arrived in 2019.\nShe worked as a nurse.",
    "Date": "2026-03-01",
    "Pages": "42",
    "Attended": False,
    "Outcome": "Dismissed",
    "Docs": [BUNDLE, SKELETON],
    "Counsel": "Mr Green",
}
EVERYTHING_DICTATION = {
    "sections": {"Evidence": ["He gave evidence.", "He was cross-examined."], "Findings": ["The claim fails."]},
    "transcript": ["He gave evidence.", "He was cross-examined.", "The claim fails."],
    "notes": "<p>Costs are reserved.</p>",
}

# A table, with boxes in its cells and in the paragraphs around it.
TABLE_FILE = docx_of(
    p(r("Case: "), box("Reference")),
    tbl(
        tr(tc(p(r("Appellant"))), tc(p(box("Party1"))), header=True),
        tr(tc(p(r("Representative"))), tc(p(box("Party2Rep")))),
        tr(tc(p(r("Notes"))), tc(block_box("JudgmentText"))),
    ),
    p(r("End of the document")),
)
TABLE_FIELDS = [
    field("Reference", label="Case number"),
    field("Party1", label="Appellant name"),
    field("Party2Rep", label="Representative", required=False),
    field("JudgmentText", "dictated", "Judgment text"),
]

# A template whose box repeats a question the judge answers, and one that repeats a box BenchNotes fills.
SAME_AS_FILE = docx_of(
    p(r("Appellant: "), box("Appellant")),
    p(r("Order for "), box("AppellantAgain"), r(" is made.")),
    p(box("Statement")),
    p(r("Repeated statement: "), box("StatementAgain")),
    p(box("JudgmentText")),
)
SAME_AS_FIELDS = [
    field("Appellant"),
    field("AppellantAgain", "same_as", "Appellant again", same_as="Appellant"),
    field("Statement", "written", required=False, rules=[t.AnswerRule(text="Heard in {{Jurisdiction}}.")]),
    field("StatementAgain", "same_as", "Statement again", same_as="Statement"),
    field("JudgmentText", "dictated", "Judgment text"),
]

TEMPLATES = {
    "judgment": (JUDGMENT_FIELDS, JUDGMENT_FILE, COMPLETE, JUDGMENT_DICTATION, {}),
    "every field type": (EVERYTHING_FIELDS, EVERYTHING_FILE, EVERYTHING, EVERYTHING_DICTATION, DOCUMENTS),
    "with a table": (
        TABLE_FIELDS,
        TABLE_FILE,
        {"Reference": "99/2026", "Party1": "A Smith", "Party2Rep": "C Brown"},
        {"transcript": ["Dictated."]},
        {},
    ),
    "same as": (
        SAME_AS_FIELDS,
        SAME_AS_FILE,
        {"Appellant": "A Smith"},
        {"transcript": ["Dictated words."]},
        {},
    ),
}


# --- flattening, and the file ------------------------------------------------------------------------------------------


def flatten(document: DecisionDocument) -> list[str]:
    """The text of the page, paragraph by paragraph: the layout in order, each box replaced by its block's paragraphs
    (a paragraph that holds only a box gives one line for each of the box's paragraphs)."""
    lines: list[str] = []

    def walk(nodes):
        for node in nodes:
            if node.rows is not None:
                for row in node.rows:
                    for cell in row:
                        walk(cell)
                continue
            only_box = len(node.runs) == 1 and node.runs[0].box is not None
            if only_box:
                block = document.blocks.get(node.runs[0].box)
                lines.extend(paragraph.shown_text for paragraph in (block.paragraphs if block else []))
                continue
            line = ""
            for run in node.runs:
                if run.text is not None:
                    line += run.text
                else:
                    block = document.blocks.get(run.box)
                    line += "\n".join(p_.shown_text for p_ in (block.paragraphs if block else []))
            lines.append(line)

    walk(document.layout)
    return [line for line in lines if line.strip()]


def file_text(content: bytes, texts, tmp_path: Path) -> list[str]:
    """The paragraphs of the .docx ``fill_template`` writes. A box inside a line that holds several paragraphs is written
    as one Word paragraph with a blank line between them (``_set_inline_blocks``), which the layout cannot tell from a
    box of its own paragraphs: the page shows paragraphs, so the file's blank lines are split here (BD-decision-3-5)."""
    path = t.fill_template(content, texts, tmp_path / "decision.docx")
    lines = [part for line in document_text(path.read_bytes()) for part in line.split("\n\n")]
    return [line for line in lines if line.strip()]


def _kept_texts(fields, content, values, lists, dictation):
    """What the submission route makes: ``check_values`` then ``box_text`` (``jurisdiction_templates.template_texts``)."""
    kept, problems = t.check_values(fields, values, lists)
    assert problems == []
    fields_ = t.modernise(fields)
    dictated = t.dictated_texts(
        fields_, dictation.get("sections"), dictation.get("transcript", []), dictation.get("notes")
    )
    context = t.FillContext(
        jurisdiction_name="ET name",
        year=TODAY.year,
        dictated_texts=dictated,
        lists=lists,
        judge_name="Ivy Judge",
        today=TODAY,
    )
    return t.box_text(fields, kept, context)


# --- the parity guard -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", list(TEMPLATES))
def test_a_complete_draft_has_the_text_of_the_file_the_live_renderer_writes(name, tmp_path):
    fields, content, values, dictation, lists = TEMPLATES[name]

    built = build(fields, content, values, lists=lists, **dictation)

    assert built.document.gaps == []
    assert built.document.incomplete is False
    assert built.document.notice is None
    expected = file_text(content, _kept_texts(fields, content, values, lists, dictation), tmp_path)
    assert flatten(built.document) == expected
    assert len(expected) > 3  # not vacuous
    # The texts the file is made from are the ones the live renderer makes.
    assert built.texts == _kept_texts(fields, content, values, lists, dictation)


def test_the_judgment_template_prints_what_the_submission_route_prints(tmp_path):
    """With the real ``template_texts`` the route uses, not a copy of its steps."""
    fields, content, values, dictation, _ = TEMPLATES["judgment"]
    document = decision_preview.build_document(
        version_of(fields, content), inputs(values, **dictation), {}, "ET name", "Ivy Judge"
    )

    _, texts = jurisdiction_templates.template_texts(
        fields,
        values,
        jurisdiction_id=uuid4(),
        jurisdiction_name="ET name",
        dictated=t.dictated_texts(fields, None, dictation["transcript"], dictation["notes"]),
        judge_name="Ivy Judge",
    )

    assert flatten(document) == file_text(content, texts, tmp_path)
    assert flatten(document)[:3] == ["Jurisdiction: ET name", "Case Number: 1234/2026", "Heard on 12 February 2026"]


@pytest.mark.parametrize(
    "left_out",
    [
        ("Party2", "Party2Title", "Party2Rep"),
        ("Party2Title",),
        ("Party2Rep",),
        ("Party2", "Party2Rep"),
    ],
    ids=["no second party", "no title", "no representative", "no name or representative"],
)
def test_a_paragraph_whose_boxes_are_all_empty_goes_and_one_with_some_filled_stays(left_out, tmp_path):
    fields, content, values, dictation, _ = TEMPLATES["judgment"]
    values = {k: v for k, v in values.items() if k not in left_out}

    built = build(fields, content, values, **dictation)

    lines = flatten(built.document)
    assert lines == file_text(content, _kept_texts(fields, content, values, {}, dictation), tmp_path)
    assert built.document.gaps == []
    # The rule itself, by name: "For the : C Brown" keeps its text when only the title is empty.
    assert any(line.startswith("For the") for line in lines) == (left_out != ("Party2", "Party2Title", "Party2Rep"))


def test_a_complete_draft_with_the_optional_answers_left_out_has_no_gaps_and_the_files_text(tmp_path):
    fields, content, _, dictation, lists = TEMPLATES["every field type"]
    values = {k: v for k, v in EVERYTHING.items() if k not in ("Counsel", "Docs")}

    built = build(fields, content, values, lists=lists, **dictation)

    assert built.document.gaps == []
    assert flatten(built.document) == file_text(
        content, _kept_texts(fields, content, values, lists, dictation), tmp_path
    )
    # A from-a-list box with nothing chosen prints its "nothing to print" text, and the box of a question never
    # answered, and the copy of it, are gone.
    assert "No documents." in flatten(built.document)
    assert not any(line.startswith("Counsel:") for line in flatten(built.document))


@pytest.mark.parametrize("name", list(TEMPLATES))
def test_with_gaps_the_page_has_the_notice_then_what_the_file_will_hold(name, tmp_path):
    fields, content, values, _dictation, lists = TEMPLATES[name]
    # The first required question unanswered, and nothing dictated.
    first = next(f for f in fields if f.required and f.type not in t.NOT_ASKED)
    values = {k: v for k, v in values.items() if k != first.tag}

    built = build(fields, content, values, lists=lists)

    document = built.document
    assert document.incomplete is True
    assert document.notice == DRAFT_NOTICE == "DRAFT – incomplete"
    assert document.layout[0].kind == "notice"
    assert document.layout[0].text == DRAFT_NOTICE
    assert next(g.tag for g in document.gaps) == first.tag
    assert {g.kind for g in document.gaps} >= {"question", "dictated"}
    lines = flatten(document)
    assert lines[0] == DRAFT_NOTICE
    # The markers are in the texts the file is made from: the page and the file cannot differ (the notice line is
    # added to the file by decision-4).
    assert lines[1:] == file_text(content, built.texts, tmp_path)
    assert any(line.endswith(f"[{first.label}]") for line in lines[1:])
    for f in fields:
        if f.type == "dictated":
            assert f"[{f.label}: nothing dictated yet]" in lines[1:]


def test_the_notice_goes_when_nothing_is_left():
    fields, content, values, dictation, _ = TEMPLATES["judgment"]
    incomplete = build(fields, content, {k: v for k, v in values.items() if k != "Reference"}, **dictation)
    complete = build(fields, content, values, **dictation)

    assert incomplete.document.layout[0].kind == "notice"
    assert all(node.kind != "notice" for node in complete.document.layout)
    assert (complete.document.notice, complete.document.incomplete) == (None, False)


# --- the states of a block --------------------------------------------------------------------------------------------

STATES_FILE = docx_of(
    p(r("Required: "), box("Req")),
    p(r("Optional: "), box("Opt")),
    p(r("Choice: "), box("Choice")),
    p(box("Dict")),
    p(box("Pick")),
    p(box("ListEmptyText")),
    p(box("ListNothing")),
    p(r("Copy: "), box("Copy")),
    p(r("Written copy: "), box("WrittenCopy")),
    p(r("Dependent: "), box("Dependent")),
)
STATES_FIELDS = [
    field("Req", label="Required thing"),
    field("Opt", label="Optional thing", required=False),
    field("Choice", "dropdown", "Choice", required=False, options=["A", "B"]),
    field("Dict", "dictated", "Evidence"),
    field("Pick", "multi_select", "Pick documents", required=False, content_list=DOCS.id),
    field("ListEmptyText", "from_list", "Documents wording", question="Pick", empty_text="Nothing chosen."),
    field("ListNothing", "from_list", "Documents silent", question="Pick"),
    field("Copy", "same_as", "Copy of required", same_as="Req"),
    field("WrittenCopy", "same_as", "Copy of the written text", same_as="Dependent"),
    field(
        "Dependent",
        "written",
        "Dependent text",
        rules=[t.AnswerRule(field="Pick", answer=BUNDLE, text="The bundle was agreed.")],
    ),
]


@pytest.mark.parametrize(
    ("tag", "values", "dictation", "state", "gap", "printed"),
    [
        ("Req", {}, {}, "gap", ("question", None), ["[Required thing]"]),
        ("Req", {"Req": "yes"}, {}, "filled", None, ["yes"]),
        ("Opt", {}, {}, "empty_optional", None, []),
        ("Opt", {"Opt": "x"}, {}, "filled", None, ["x"]),
        (
            "Choice",
            {"Choice": "C"},
            {},
            "gap",
            ("invalid", "“Choice” has a choice that is not one of its options."),
            ["[Choice]"],
        ),
        ("Choice", {"Choice": "B"}, {}, "filled", None, ["B"]),
        ("Dict", {}, {}, "empty_dictated", ("dictated", None), ["[Evidence: nothing dictated yet]"]),
        (
            "Dict",
            {},
            {"transcript": ["  "]},
            "empty_dictated",
            ("dictated", None),
            ["[Evidence: nothing dictated yet]"],
        ),
        ("Dict", {}, {"transcript": ["Heard."]}, "filled", None, ["Heard."]),
        ("Dict", {}, {"notes": "<p>Only notes.</p>"}, "filled", None, ["Only notes."]),
        ("ListEmptyText", {}, {}, "filled", None, ["Nothing chosen."]),
        ("ListNothing", {}, {}, "empty_optional", None, []),
        ("Copy", {}, {}, "empty_optional", None, []),
        ("Copy", {"Req": "yes"}, {}, "filled", None, ["yes"]),
        ("Copy", {"Req": "yes", "Copy": "no"}, {}, "filled", None, ["no"]),
        ("WrittenCopy", {}, {}, "empty_optional", None, []),
        ("WrittenCopy", {"Pick": [BUNDLE]}, {}, "filled", None, ["The bundle was agreed."]),
        ("Dependent", {}, {}, "empty_optional", None, []),
    ],
    ids=lambda v: v if isinstance(v, str) else "",
)
def test_a_table_of_states(tag, values, dictation, state, gap, printed):
    built = build(STATES_FIELDS, STATES_FILE, values, lists=DOCUMENTS, **dictation)

    block = built.document.blocks[tag]
    assert block.state == state
    assert [paragraph.text for paragraph in block.paragraphs] == printed
    label = next(f.label for f in STATES_FIELDS if f.tag == tag)
    expected_gap = [] if gap is None else [Gap(tag=tag, label=label, kind=gap[0], message=gap[1])]
    assert [g for g in built.document.gaps if g.tag == tag] == expected_gap
    # What goes in the file is what the block shows.
    if printed:
        assert [paragraph.shown_text for paragraph in block.paragraphs] == printed
        assert tag in built.texts
    else:
        assert tag not in built.texts


def test_an_answer_that_does_not_fit_is_a_gap_and_its_value_is_left_out():
    built = build(STATES_FIELDS, STATES_FILE, {"Req": "ok", "Choice": "C", "Copy": "keep me"}, lists=DOCUMENTS)

    assert built.document.model_dump(mode="json")["blocks"]["Choice"]["paragraphs"] == [{"text": "[Choice]"}]
    assert built.texts["Choice"] == "[Choice]"


def test_a_missing_required_answer_is_not_an_error_and_a_copy_of_it_never_is_a_gap():
    built = build(STATES_FIELDS, STATES_FILE, {})

    assert [(g.tag, g.kind) for g in built.document.gaps] == [("Req", "question"), ("Dict", "dictated")]
    assert built.document.blocks["Copy"].state == "empty_optional"


def test_a_dictated_box_is_a_gap_by_its_type_not_by_its_required_flag():
    fields = [f.model_copy(update={"required": False}) for f in STATES_FIELDS]

    built = build(fields, STATES_FILE, {"Req": "x"})

    assert [(g.tag, g.kind) for g in built.document.gaps] == [("Dict", "dictated")]
    assert all(f.required is False for f in fields if f.type == "dictated")


def test_gaps_are_in_template_order_and_progress_counts_required_questions_and_dictated_boxes():
    fields = [
        field("Dict", "dictated", "Dictation"),
        field("A", label="Question A"),
        field("Optional", required=False),
        field("B", label="Question B"),
    ]
    content = docx_of(p(box("Dict")), p(box("A")), p(box("Optional")), p(box("B")))

    none = build(fields, content).document
    some = build(fields, content, {"A": "x", "Optional": "y"}, transcript=["Words."]).document

    assert [g.tag for g in none.gaps] == ["Dict", "A", "B"]
    assert (none.progress.done, none.progress.total) == (0, 3)  # the optional question does not count
    assert [g.tag for g in some.gaps] == ["B"]
    assert (some.progress.done, some.progress.total) == (2, 3)


# --- sources, kinds, editable ------------------------------------------------------------------------------------------


def test_each_block_says_where_it_comes_from_what_it_depends_on_and_whether_it_can_be_edited():
    document = build(EVERYTHING_FIELDS, EVERYTHING_FILE, EVERYTHING, lists=DOCUMENTS, **EVERYTHING_DICTATION).document

    summary = {
        tag: (b.kind, b.source.kind, b.source.text, b.source.section_index, b.depends_on, b.editable)
        for tag, b in document.blocks.items()
    }
    assert summary == {
        "Name": ("question", "details", "Full name", None, None, False),
        "Facts": ("question", "details", "Facts", None, None, False),
        "Date": ("question", "details", "Date", None, None, False),
        "Pages": ("question", "details", "Pages", None, None, False),
        "Attended": ("question", "details", "Appellant attended", None, None, False),
        "Outcome": ("question", "details", "Outcome", None, None, False),
        "Docs": ("question", "details", "Documents", None, None, False),
        "DocsText": (
            "from_list",
            "benchnotes",
            "From “Documents”, as chosen in “Documents”",
            None,
            "Documents",
            True,
        ),
        "Rule28": (
            "written",
            "benchnotes",
            "Written here, depends on “Appellant attended”",
            None,
            "Appellant attended",
            True,
        ),
        "Counsel": ("question", "details", "Counsel", None, None, False),
        # A Same as box that repeats a question is a question block: Details, not editable (DA-10).
        "NameAgain": ("question", "details", "Name again", None, None, False),
        "OutcomeAgain": ("question", "details", "Outcome again", None, None, False),
        # One that repeats a box BenchNotes fills is BenchNotes', and editable.
        "Rule28Again": ("same_as", "benchnotes", "Same as “Rule 28”", None, "Rule 28", True),
        "Evidence": ("dictated", "notes", "Evidence", 0, None, True),
        "Findings": ("dictated", "notes", "Findings", 1, None, True),
    }
    assert list(document.blocks) == [f.tag for f in EVERYTHING_FIELDS]  # the template's field order
    # The labels of the boxes BenchNotes filled with something, in template order.
    assert document.benchnotes_filled == ["Documents wording", "Rule 28", "Rule 28 again"]


def test_legal_issues_is_a_choose_several_question_and_a_from_list_box():
    """ "Existing capability": the Choose-several question on the legal frameworks plus the box that prints their text."""
    frameworks = cl.by_id(
        cl.content_lists(
            {
                "lists": [
                    {
                        "id": cl.LEGAL_FRAMEWORKS,
                        "name": "Legal frameworks",
                        "parts": [{"id": "content", "name": "Content", "tag": "LegalFramework", "kind": "long_text"}],
                        "items": [{"id": "rule28", "title": "Rule 28", "values": {"content": "Rule 28 applies."}}],
                    }
                ]
            }
        )
    )
    fields = [
        t.TemplateField(tag="Issues", label="Legal issues", type="legal_issues", required=True),
        t.TemplateField(tag="Framework", label="Legal framework", type="benchnotes", source="legal_framework"),
    ]
    content = docx_of(p(box("Issues")), p(box("Framework")))

    document = build(fields, content, {"Issues": ["rule28"]}, lists=frameworks).document

    assert [(b.kind, b.source.kind) for b in document.blocks.values()] == [
        ("question", "details"),
        ("from_list", "benchnotes"),
    ]
    assert [p_.text for p_ in document.blocks["Framework"].paragraphs] == ["Rule 28 applies."]
    assert document.benchnotes_filled == ["Legal framework"]


# --- the layout rule --------------------------------------------------------------------------------------------------


def test_apply_layout_drops_a_node_whose_boxes_are_all_empty_and_keeps_the_others():
    layout = template_layout.layout_of(
        docx_of(
            p(r("Text only")),
            p(box("A")),
            p(r("Both: "), box("A"), r(" and "), box("B")),
            p(r("Neither: "), box("C")),
            tbl(tr(tc(p(r("Cell label"))), tc(p(box("C"))))),
        )
    )

    only_a = decision_preview.apply_layout(layout, {"A": "x"}, [])
    nothing = decision_preview.apply_layout(layout, {}, [])

    assert [n.text for n in only_a if n.kind != "table"] == ["Text only", "{A}", "Both: {A} and {B}"]
    assert [n.text for n in nothing if n.kind != "table"] == ["Text only"]
    (table,) = [n for n in nothing if n.kind == "table"]
    assert [[[n.text for n in cell] for cell in row] for row in table.rows] == [[["Cell label"], []]]
    assert all(n.kind != "notice" for n in only_a)


def test_apply_layout_counts_a_gap_marker_as_filled_and_puts_the_notice_first():
    layout = template_layout.layout_of(docx_of(p(r("Case: "), box("A")), p(box("B"))))
    gaps = [Gap(tag="A", label="A", kind="question")]

    nodes = decision_preview.apply_layout(layout, {"A": "[A]"}, gaps)

    assert [(n.kind, n.text) for n in nodes] == [("notice", DRAFT_NOTICE), ("paragraph", "Case: {A}")]
    assert nodes[0].id == "notice"


def test_apply_layout_does_not_change_the_nodes_it_is_given():
    layout = template_layout.layout_of(docx_of(p(box("A")), tbl(tr(tc(p(box("A"))), tc(p(box("B")))))))
    before = [n.model_dump_json() for n in layout]

    decision_preview.apply_layout(layout, {"B": "x"}, [])

    assert [n.model_dump_json() for n in layout] == before


# --- edits and the stored state ---------------------------------------------------------------------------------------


def test_an_edit_replaces_a_boxes_paragraphs_and_is_marked_edited_only_for_boxes_that_can_be_edited():
    edits = {
        "Dict": [Paragraph(text="The judge's own words.")],
        "Req": [Paragraph(text="not allowed")],  # the answer to a question is not edited in place
        "Nowhere": [Paragraph(text="no such box")],
    }

    built = build(STATES_FIELDS, STATES_FILE, {"Req": "yes"}, edits=edits, transcript=["Dictated."])

    evidence = built.document.blocks["Dict"]
    assert (evidence.edited, evidence.state, [p_.text for p_ in evidence.paragraphs]) == (
        True,
        "filled",
        ["The judge's own words."],
    )
    assert built.document.blocks["Req"].edited is False
    assert [p_.text for p_ in built.document.blocks["Req"].paragraphs] == ["yes"]
    assert "Nowhere" not in built.document.blocks
    assert [p_.text for p_ in built.texts["Dict"]] == ["The judge's own words."]


def test_an_edit_with_no_words_empties_the_box_and_a_dictated_box_is_a_gap_again():
    built = build(
        STATES_FIELDS, STATES_FILE, {"Req": "yes"}, edits={"Dict": [Paragraph(text=" ")]}, transcript=["Words."]
    )

    assert built.document.blocks["Dict"].state == "empty_dictated"
    assert built.document.blocks["Dict"].edited is True
    assert [g.tag for g in built.document.gaps] == ["Dict"]


def test_the_stored_state_and_quotes_are_passed_through_and_a_preview_has_none():
    preview = build(JUDGMENT_FIELDS, JUDGMENT_FILE, COMPLETE, **JUDGMENT_DICTATION).document
    stored_ = build(
        JUDGMENT_FIELDS,
        JUDGMENT_FILE,
        COMPLETE,
        state="draft",
        version=3,
        saved_at="2026-12-20T10:00:00Z",
        version_number=4,
        **JUDGMENT_DICTATION,
    ).document

    assert (preview.state, preview.version, preview.saved_at, preview.issued_at, preview.quotes) == (
        "none",
        None,
        None,
        None,
        [],
    )
    assert (stored_.state, stored_.version, stored_.saved_at, stored_.template.version_number) == (
        "draft",
        3,
        "2026-12-20T10:00:00Z",
        4,
    )
    assert preview.template.name == "Test template"
    assert preview.template.revision == "rev-1"
    assert preview.template.version_number is None


# --- refusals ---------------------------------------------------------------------------------------------------------


def test_a_tag_that_is_not_a_field_is_refused_and_so_is_the_tag_of_a_box_benchnotes_fills():
    for tag in ("Nonsense", "Dict", "Dependent"):
        with pytest.raises(decision_preview.InputsRefused) as refused:
            build(STATES_FIELDS, STATES_FILE, {tag: "x"}, lists=DOCUMENTS)
        assert refused.value.code == "template_values_invalid"
        assert refused.value.problems == [f"“{tag}” is not a field of this template."]


def test_dictation_sections_must_be_the_templates_and_must_hold_what_was_dictated():
    fields, content, values, _, _ = TEMPLATES["every field type"]

    with pytest.raises(decision_preview.InputsRefused) as changed:
        build(fields, content, values, lists=DOCUMENTS, sections={"Gone": ["x"]}, transcript=["x"])
    with pytest.raises(decision_preview.InputsRefused) as mismatch:
        build(fields, content, values, lists=DOCUMENTS, sections={"Evidence": ["x"]}, transcript=["y"])

    assert changed.value.code == "template_sections_changed"
    assert changed.value.problems == ["No dictation section “Gone” in this template."]
    assert mismatch.value.code == "template_sections_mismatch"


def test_each_dictated_box_gets_its_own_sections_words_and_the_notes_follow_the_last():
    built = build(EVERYTHING_FIELDS, EVERYTHING_FILE, EVERYTHING, lists=DOCUMENTS, **EVERYTHING_DICTATION).document

    assert [p_.text for p_ in built.blocks["Evidence"].paragraphs] == ["He gave evidence.", "He was cross-examined."]
    assert [p_.text for p_ in built.blocks["Findings"].paragraphs] == ["The claim fails.", "Costs are reserved."]


# --- check_values is exactly what it was ------------------------------------------------------------------------------


def _check_values_before(fields, values, lists):
    """``check_values`` as it was before ``check_values_detailed`` (copied from the live code, master)."""
    asked = {f.tag: f for f in t.asked_fields(fields)}
    problems = [f"“{tag}” is not a field of this template." for tag in values if tag not in asked]
    kept = {}
    for tag, f in asked.items():
        value = values.get(tag)
        if t._empty(value):
            if f.required:
                problems.append(f"“{f.label}” is required.")
            continue
        problem = t._value_problem(f, value, lists)
        if problem:
            problems.append(problem)
        else:
            kept[tag] = value.strip() if isinstance(value, str) else value
    return kept, problems


CHECK_CASES = [
    {},
    COMPLETE,
    {**COMPLETE, "Party1Title": "Judge"},
    {**COMPLETE, "HearingDate": "not a date", "Party2Title": "Nobody", "Extra": "x", "AlsoExtra": "y"},
    {"Reference": "  1234  ", "Party1": "", "Party1Title": None},
    {"Reference": 5, "HearingDate": ["2026-01-01"], "Party1": True},
]


@pytest.mark.parametrize("values", CHECK_CASES)
@pytest.mark.parametrize("which", ["judgment", "every"])
def test_check_values_gives_exactly_what_it_gave_before(values, which):
    fields = JUDGMENT_FIELDS if which == "judgment" else EVERYTHING_FIELDS
    lists = {} if which == "judgment" else DOCUMENTS
    values = (
        values
        if which == "judgment"
        else {**EVERYTHING, "Outcome": "Nope", "Attended": "maybe", "Docs": ["x"], **values}
    )

    assert t.check_values(fields, values, lists) == _check_values_before(fields, values, lists)


def test_check_values_detailed_tells_the_problems_apart_and_names_the_missing_fields():
    kept, missing, problems = t.check_values_detailed(
        JUDGMENT_FIELDS, {"Reference": "1", "Party1Title": "Judge", "Extra": "x"}, {}
    )

    assert kept == {"Reference": "1"}
    assert [f.tag for f in missing] == ["HearingDate", "Party1"]
    assert [(p_.tag, p_.kind) for p_ in problems] == [
        ("Extra", "unknown"),
        ("HearingDate", "required"),
        ("Party1", "required"),
        ("Party1Title", "invalid"),
    ]


def test_source_text_in_the_prototypes_words():
    by_tag = {f.tag: f for f in EVERYTHING_FIELDS}
    source = {tag: t.source_text(by_tag[tag], EVERYTHING_FIELDS, DOCUMENTS) for tag in by_tag}

    assert source["Rule28"] == "Written here, depends on “Appellant attended”"
    assert source["DocsText"] == "From “Documents”, as chosen in “Documents”"
    assert source["Rule28Again"] == "Same as “Rule 28”"
    assert source["Name"] == source["Evidence"] == ""
    always = field("Always", "written", rules=[t.AnswerRule(text="x")])
    assert t.source_text(always, [always], {}) == "Written here"
    unlinked = field("Loose", "from_list", question="")
    assert t.source_text(unlinked, [unlinked], {}) == "From a list, not linked yet"
    nobox = field("Same", "same_as", same_as="")
    assert t.source_text(nobox, [nobox], {}) == "Same as another box, not chosen yet"
    unnamed = field("Pick", "multi_select", content_list="gone")
    listed = field("Print", "from_list", question="Pick")
    assert t.source_text(listed, [unnamed, listed], {}) == "From “a list”, as chosen in “Pick”"


# --- the wire shape ----------------------------------------------------------------------------------------------------


def test_the_json_leaves_out_what_has_no_value_and_keeps_the_nulls_that_mean_something():
    built = build(JUDGMENT_FIELDS, JUDGMENT_FILE, {"Reference": "1"}, **JUDGMENT_DICTATION)

    wire = json.loads(built.document.model_dump_json())

    assert set(wire) == {
        "template",
        "layout",
        "blocks",
        "quotes",
        "gaps",
        "benchnotes_filled",
        "incomplete",
        "notice",
        "state",
        "version",
        "saved_at",
        "issued_at",
        "has_issued_version",
        "progress",
    }
    assert (wire["state"], wire["version"], wire["saved_at"], wire["issued_at"]) == ("none", None, None, None)
    assert wire["has_issued_version"] is False
    assert wire["template"]["version_number"] is None
    assert wire["blocks"]["Reference"] == {
        "tag": "Reference",
        "label": "Case number",
        "kind": "question",
        "source": {"kind": "details", "text": "Case number"},
        "state": "filled",
        "paragraphs": [{"text": "1"}],
        "editable": False,
        "edited": False,
        "source_changed": False,
    }
    assert wire["gaps"][0] == {"tag": "HearingDate", "label": "Hearing date", "kind": "question"}
    assert wire["layout"][0] == {"id": "notice", "kind": "notice", "runs": [{"text": DRAFT_NOTICE}]}
    assert wire["blocks"]["JudgmentText"]["source"] == {"kind": "notes", "text": "Judgment text", "section_index": 0}


# --- the route --------------------------------------------------------------------------------------------------------

OCTET = {"Content-Type": "application/octet-stream"}
SEEDED = "Seeded sentence: the appellant is credible, SSN-123-45-6789 {{Tag}} <u>secret</u>"


@pytest.fixture
def decisions_on(monkeypatch):
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("DECISION_TAB", "true")
    settings_dictation.get_settings.cache_clear()
    yield
    settings_dictation.get_settings.cache_clear()


@pytest.fixture
def decisions_off(monkeypatch):
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("DECISION_TAB", "false")
    settings_dictation.get_settings.cache_clear()
    yield
    settings_dictation.get_settings.cache_clear()


@pytest.fixture
def judge(judge_app, as_et_judge):  # noqa: F811
    """The judge's client, on an application that also mounts the decision routes."""
    from transcribe_api.api import routes_decision

    judge_app.include_router(routes_decision.router, prefix="/api")
    return as_et_judge


@pytest.fixture
def template(jurisdiction_db, as_admin, et, monkeypatch):  # noqa: F811
    from transcribe_api.api import routes_decision

    monkeypatch.setattr(routes_decision, "get_engine", lambda: jurisdiction_db)
    return _enabled_template(as_admin)


def preview(client, template, values=None, *, headers=OCTET, **body):
    body = {"template_id": template["id"], "values": values if values is not None else {}, **body}
    return client.post("/api/decisions/preview", content=json.dumps(body), headers=headers)


def test_with_the_flag_off_the_route_does_not_exist_and_reads_nothing(judge, template, decisions_off):
    response = preview(judge, template, VALUES)
    unknown = preview(judge, {"id": str(uuid4())}, VALUES)
    not_json = judge.post("/api/decisions/preview", content=b"not json", headers=OCTET)

    for refused in (response, unknown, not_json):
        assert (refused.status_code, refused.json()["detail"]["code"]) == (404, "decision_tab_off")
    assert response.json() == unknown.json() == not_json.json()


def test_a_complete_draft_comes_back_as_a_document_with_no_gaps_and_nothing_stored(
    judge, template, decisions_on, jurisdiction_db
):
    response = preview(judge, template, VALUES, notes="<p>Costs are reserved.</p>", transcript=["The claim succeeds."])

    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    document = response.json()
    assert (document["state"], document["version"], document["incomplete"], document["notice"]) == (
        "none",
        None,
        False,
        None,
    )
    assert document["gaps"] == []
    assert document["template"]["id"] == template["id"]
    assert document["template"]["name"] == template["name"]
    with Session(jurisdiction_db) as session:
        newest = max(v.number for v in session.exec(select(SettingVersion)).all())
        assert document["template"]["version_number"] == newest
    assert [b["state"] for b in document["blocks"].values() if b["kind"] == "dictated"] == ["filled"]
    assert document["layout"][0]["kind"] == "paragraph"
    # Nothing is stored and nothing is audited by a preview.
    with Session(jurisdiction_db) as session:
        assert not [r_ for r_ in session.exec(select(AuditLog)).all() if "decision" in r_.event_type]


def test_a_draft_with_missing_answers_and_nothing_dictated_renders_with_placeholders_and_no_error(
    judge, template, decisions_on
):
    response = preview(judge, template, {})

    assert response.status_code == 200, response.text
    document = response.json()
    assert document["incomplete"] is True
    assert document["notice"] == "DRAFT – incomplete"
    assert document["layout"][0] == {"id": "notice", "kind": "notice", "runs": [{"text": "DRAFT – incomplete"}]}
    kinds = {g["tag"]: g["kind"] for g in document["gaps"]}
    assert kinds["Reference"] == "question"
    assert kinds["JudgmentText"] == "dictated"
    assert (
        document["blocks"]["Reference"]["paragraphs"] == [{"text": "[Case number]"}]
        or document["blocks"]["Reference"]["state"] == "gap"
    )
    assert document["blocks"]["JudgmentText"]["state"] == "empty_dictated"
    assert document["progress"]["done"] < document["progress"]["total"]


def test_the_page_of_a_complete_preview_is_the_text_of_the_document_the_submission_stores(
    judge,
    template,
    decisions_on,
    stored,  # noqa: F811
):
    submitted = judge.post("/api/live-transcription/submission", json=_submission(template["id"], VALUES))
    assert submitted.status_code == 200, submitted.text
    filed = [
        part
        for line in document_text(stored[submitted.json()["document_blob_path"]])
        for part in line.split("\n\n")  # see file_text
    ]

    response = preview(judge, template, VALUES, notes="<p>Costs are reserved.</p>", transcript=["The claim succeeds."])

    document = DecisionDocument.model_validate(response.json())
    assert flatten(document) == filed
    assert len(filed) > 4


def test_an_answer_that_does_not_fit_is_a_gap_with_the_apis_message(judge, template, decisions_on):
    response = preview(judge, template, {**VALUES, "Party1Title": "Judge"})

    assert response.status_code == 200
    (gap,) = [g for g in response.json()["gaps"] if g["kind"] == "invalid"]
    assert gap["tag"] == "Party1Title"
    assert "not one of its options" in gap["message"]


def test_a_tag_that_is_not_a_field_is_400_and_a_client_bug(judge, template, decisions_on):
    response = preview(judge, template, {**VALUES, "Nonsense": "x"})

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail["code"] == "template_values_invalid"
    assert detail["problems"] == ["“Nonsense” is not a field of this template."]


def test_sections_that_are_not_the_templates_are_refused_as_the_submission_refuses_them(judge, template, decisions_on):
    changed = preview(judge, template, VALUES, sections={"Gone": ["x"]}, transcript=["x"])
    mismatch = preview(judge, template, VALUES, sections={"JudgmentText": ["x"]}, transcript=["y"])

    assert (changed.status_code, changed.json()["detail"]["code"]) == (400, "template_sections_changed")
    assert (mismatch.status_code, mismatch.json()["detail"]["code"]) == (400, "template_sections_mismatch")


def test_a_template_that_is_not_available_is_404_and_a_pinned_revision_that_is_gone_is_too(
    judge, template, decisions_on, jurisdiction_db
):
    unknown = preview(judge, {"id": str(uuid4())}, VALUES)
    pinned_away = preview(judge, template, VALUES, template_revision="0" * 32)
    pinned = preview(judge, template, VALUES, template_revision=_revision_of(jurisdiction_db, template))

    for refused in (unknown, pinned_away):
        assert (refused.status_code, refused.json()["detail"]["code"]) == (404, "template_not_available")
    assert pinned.status_code == 200
    assert pinned.json()["template"]["revision"] == _revision_of(jurisdiction_db, template)


def _revision_of(engine, template: dict) -> str:
    with Session(engine) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        return jurisdiction_templates.revision_of(row.sha256, row.fields)


def test_another_jurisdictions_template_is_not_available(jurisdiction_db, judge, template, decisions_on):
    iac = add_jurisdiction(jurisdiction_db, "IAC")
    other = add_user(jurisdiction_db, "other-judge@example.test")
    add_member(jurisdiction_db, other, iac)
    app = judge.app
    client = client_as(app, jurisdiction_db, other)

    response = client.post(
        "/api/decisions/preview",
        content=json.dumps({"template_id": template["id"], "values": VALUES}),
        headers={**OCTET, "X-Jurisdiction": "IAC"},
    )

    assert (response.status_code, response.json()["detail"]["code"]) == (404, "template_not_available")


def test_only_a_judge_may_ask(jurisdiction_db, template, et, decisions_on):  # noqa: F811
    from transcribe_api.api import routes_decision

    app = FastAPI()
    app.include_router(routes_decision.router, prefix="/api")
    admin = add_user(jurisdiction_db, "admin2@example.test")
    add_member(jurisdiction_db, admin, et, role="admin")
    client = client_as(app, jurisdiction_db, admin, ctx=("ET", "JurisdictionAdministrator"))
    client.headers["X-Jurisdiction"] = "ET"

    response = client.post(
        "/api/decisions/preview", content=json.dumps({"template_id": template["id"], "values": {}}), headers=OCTET
    )

    assert response.status_code == 403


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Content-Type": "application/octet-stream"}, 200),
        ({"Content-Type": "application/json"}, 200),
        ({"Content-Type": "text/plain"}, 415),
        ({}, 415),
    ],
    ids=["octet-stream", "json", "text", "none"],
)
def test_the_body_is_read_as_octet_stream_and_as_json_and_not_as_anything_else(
    judge, template, decisions_on, headers, status
):
    response = judge.post(
        "/api/decisions/preview", content=json.dumps({"template_id": template["id"], "values": VALUES}), headers=headers
    )

    assert response.status_code == status


def test_an_invalid_body_is_422_without_the_text_that_was_sent(judge, template, decisions_on):
    bodies = [
        {"template_id": template["id"], "values": {"Reference": SEEDED}, "unknown_key": SEEDED},
        {"template_id": "not-a-uuid", "values": {"Reference": SEEDED}},
        {"template_id": template["id"], "values": {"Reference": {"nested": SEEDED}}},
        {"template_id": template["id"], "transcript": SEEDED},
    ]

    for body in bodies:
        response = judge.post("/api/decisions/preview", content=json.dumps(body), headers=OCTET)
        assert response.status_code == 422
        assert "Seeded sentence" not in response.text and "SSN-" not in response.text


def test_the_logs_and_the_audit_rows_hold_none_of_the_text_sent(judge, template, decisions_on, jurisdiction_db, caplog):
    body = {
        "template_id": template["id"],
        "values": {**VALUES, "Reference": SEEDED, "Party1": SEEDED},
        "transcript": [SEEDED],
        "notes": f"<p>{SEEDED}</p>",
    }
    with caplog.at_level(logging.DEBUG):
        ok = judge.post("/api/decisions/preview", content=json.dumps(body), headers=OCTET)
        bad = judge.post(
            "/api/decisions/preview",
            content=json.dumps({**body, "values": {"Nonsense": SEEDED}}),
            headers=OCTET,
        )

    assert ok.status_code == 200
    assert SEEDED in ok.text  # the document is the judge's own text, returned to them
    assert bad.status_code == 400
    assert "Seeded sentence" not in bad.text and "SSN-" not in bad.text
    assert "Seeded sentence" not in caplog.text and "SSN-" not in caplog.text
    with Session(jurisdiction_db) as session:
        rows = session.exec(select(AuditLog)).all()
    assert "Seeded sentence" not in json.dumps([str(row.detail) + str(row.event_type) for row in rows])


def test_the_route_is_declared_with_the_judges_permission_and_the_gate():
    from tests.unit.test_permission_matrix import routes_of
    from transcribe_api.api.app import create_app

    found, _plain = routes_of(create_app())
    (route,) = [r_ for r_ in found if r_.key == ("POST", "/api/decisions/preview")]
    assert route.permission_sets() == {frozenset({"hearing.own"})}
    assert [c.__name__ for c in route.calls() if getattr(c, "__name__", "") == "require_decision_tab"] == [
        "require_decision_tab"
    ]

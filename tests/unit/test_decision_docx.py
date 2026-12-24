"""DIAAT-544, DIAAT-562 (D10, D40, DA-9): the Word file made from the decision document's block contents
(``documents/decision_docx.py``, ``POST /api/decisions/document``).

The first half tries the renderer on templates made in code. The point of the unit is the parity guard: for a complete,
unedited draft the file made from the blocks is the file today's renderer (``box_text`` then ``fill_template``) writes,
paragraph for paragraph and, here, down to the body's XML. The rest: an incomplete draft's markers and ``DRAFT –
incomplete`` first line, an edit reaching the file, the file name, a failed or cancelled render leaving no file, and the
route (headers, the two permissions, the audit row, no judge text anywhere it must not be).
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import threading
import time
import zipfile
from pathlib import Path
from uuid import uuid4

import pytest
from docx import Document
from sqlmodel import Session, select

from tests.unit import test_decision_preview as preview_tests
from tests.unit import test_jurisdiction_templates_api as templates_api
from tests.unit.template_docx import JUDGMENT, document_text, make_template  # noqa: F401
from tests.unit.test_decision_preview import (
    COMPLETE,
    JUDGMENT_DICTATION,
    JUDGMENT_FIELDS,
    JUDGMENT_FILE,
    OCTET,
    SEEDED,
    TABLE_FIELDS,
    TABLE_FILE,
    TEMPLATES,
    _kept_texts,
    build,
    field,
)
from tests.unit.test_jurisdiction_templates_api import VALUES, _submission, document_year
from tests.unit.test_template_layout import box, docx_of, p, r, tbl, tc, tr
from transcribe_api.api import routes_decision
from transcribe_api.documents import decision_docx, template_layout
from transcribe_api.documents import uploaded_templates as t
from transcribe_api.documents.decision_docx import (
    case_reference_of,
    content_disposition,
    decision_file_name,
    render_decision_docx,
    texts_of,
)
from transcribe_api.documents.decision_model import (
    DRAFT_NOTICE,
    Block,
    DecisionDocument,
    Paragraph,
    Source,
    TemplateInfo,
)
from transcribe_api.domain.models_dictation import AuditLog

pytestmark = pytest.mark.real_jurisdictions

# The fixtures of the preview's tests and of the template tests (a judge on an application that mounts the decision
# routes, an enabled template, the flag on or off, the documents the submission stores), shared by name.
_fresh_layout_cache = preview_tests._fresh_layout_cache
decisions_on = preview_tests.decisions_on
decisions_off = preview_tests.decisions_off
judge = preview_tests.judge
template = preview_tests.template
admin_app = templates_api.admin_app
as_admin = templates_api.as_admin
as_et_judge = templates_api.as_et_judge
et = templates_api.et
judge_app = templates_api.judge_app
stored = templates_api.stored

NOTICE = "DRAFT – incomplete"


# --- helpers ----------------------------------------------------------------------------------------------------------


def body_xml(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        return package.read("word/document.xml").decode("utf-8")


def made(built, content: bytes, tmp_path: Path) -> bytes:
    return render_decision_docx(content, built.document, tmp_path / "out").read_bytes()


def today(fields, content, values, lists, dictation, tmp_path: Path) -> bytes:
    """The file today's renderer writes: the submission route's texts, ``fill_template``."""
    texts = _kept_texts(fields, content, values, lists, dictation)
    return t.fill_template(content, texts, tmp_path / "today.docx").read_bytes()


def block_of(state="filled", *paragraphs: Paragraph, tag="Box", kind="dictated") -> Block:
    return Block(
        tag=tag,
        label=tag,
        kind=kind,
        source=Source(kind="notes", text=tag),
        state=state,
        paragraphs=list(paragraphs),
        editable=True,
        edited=False,
    )


def document_of(**blocks: Block) -> DecisionDocument:
    return DecisionDocument(
        template=TemplateInfo(id="t", name="T", revision="r", version_number=None), layout=[], blocks=blocks
    )


# --- texts_of ---------------------------------------------------------------------------------------------------------


def test_a_block_of_one_plain_paragraph_is_a_string_and_anything_else_is_a_list_of_paragraphs():
    document = document_of(
        One=block_of("filled", Paragraph(text="Plain words."), tag="One"),
        Two=block_of("filled", Paragraph(text="First."), Paragraph(text="Second."), tag="Two", kind="written"),
        Lettered=block_of("filled", Paragraph(text="Item", label="(a)", left_indent_pt=18), tag="Lettered"),
        Bold=block_of("filled", Paragraph(text="Strong", bold=True), tag="Bold"),
        InRun=block_of(
            "filled",
            Paragraph(text="Some bold", runs=[{"text": "Some ", "bold": None}, {"text": "bold", "bold": True}]),
            tag="InRun",
        ),
    )

    texts = texts_of(document)

    assert texts["One"] == "Plain words."
    assert texts["Two"] == [t.BoxParagraph(text="First."), t.BoxParagraph(text="Second.")]
    assert texts["Lettered"] == [t.BoxParagraph(text="Item", label="(a)", left_indent_pt=18)]
    assert texts["Bold"] == [t.BoxParagraph(text="Strong", bold=True)]
    assert texts["InRun"][0].runs == (t.BoxRun(text="Some "), t.BoxRun(text="bold", bold=True))


def test_the_words_of_a_dictated_box_are_one_string_with_a_blank_line_between_paragraphs_as_today():
    document = document_of(
        Dictated=block_of("filled", Paragraph(text="First."), Paragraph(text="Second."), tag="Dictated"),
        Formatted=block_of("filled", Paragraph(text="First."), Paragraph(text="Bold", bold=True), tag="Formatted"),
        Source=block_of("filled", Paragraph(text="One."), Paragraph(text="Two."), tag="Source"),
        Copy=Block(
            tag="Copy",
            label="Copy",
            kind="same_as",
            source=Source(kind="benchnotes", text="Same as “Source”"),
            depends_on="Source",
            state="filled",
            paragraphs=[Paragraph(text="One."), Paragraph(text="Two.")],
            editable=True,
            edited=False,
        ),
        Long=block_of("filled", Paragraph(text="Line one."), Paragraph(text="Line two."), tag="Long", kind="question"),
    )

    texts = texts_of(document)

    assert texts["Dictated"] == "First.\n\nSecond."
    assert texts["Formatted"] == [t.BoxParagraph(text="First."), t.BoxParagraph(text="Bold", bold=True)]
    assert texts["Source"] == "One.\n\nTwo."
    assert texts["Copy"] == "One.\n\nTwo."  # a Same as box that repeats a dictated box prints as it does
    assert texts["Long"] == [t.BoxParagraph(text="Line one."), t.BoxParagraph(text="Line two.")]  # typed lines: a list


def test_an_optional_box_with_nothing_is_absent_and_a_gap_prints_its_marker():
    document = document_of(
        Gone=block_of("empty_optional", tag="Gone", kind="written"),
        Blank=block_of("filled", Paragraph(text="  "), tag="Blank"),
        Asked=block_of("gap", Paragraph(text="[Case number]"), tag="Asked", kind="question"),
        Dictated=block_of("empty_dictated", Paragraph(text="[Evidence: nothing dictated yet]"), tag="Dictated"),
    )

    assert texts_of(document) == {"Asked": "[Case number]", "Dictated": "[Evidence: nothing dictated yet]"}


# --- parity with today's renderer (D10) -------------------------------------------------------------------------------


@pytest.mark.parametrize("name", list(TEMPLATES))
def test_a_complete_unedited_draft_is_the_file_todays_renderer_writes(name, tmp_path):
    fields, content, values, dictation, lists = TEMPLATES[name]
    built = build(fields, content, values, lists=lists, **dictation)
    assert built.document.incomplete is False

    ours = made(built, content, tmp_path)
    theirs = today(fields, content, values, lists, dictation, tmp_path)

    assert document_text(ours) == document_text(theirs)
    assert len(document_text(theirs)) > 3  # not vacuous
    # Not only the words: the body's markup is the same, so the layout, the styles and the formatting are.
    assert body_xml(ours) == body_xml(theirs)


def test_the_parity_covers_a_dictated_box_of_several_paragraphs_and_a_box_in_a_table(tmp_path):
    fields, content, values, dictation, lists = TEMPLATES["every field type"]
    built = build(fields, content, values, lists=lists, **dictation)
    assert texts_of(built.document)["Evidence"] == "He gave evidence.\n\nHe was cross-examined."
    assert len(built.document.blocks["Evidence"].paragraphs) == 2
    assert isinstance(texts_of(built.document)["Facts"], list)  # a long answer typed on two lines: two paragraphs

    ours = made(built, content, tmp_path)
    assert "He gave evidence." in "\n".join(document_text(ours))
    assert body_xml(ours) == body_xml(today(fields, content, values, lists, dictation, tmp_path))

    fields, content, values, dictation, lists = TEMPLATES["with a table"]
    built = build(fields, content, values, lists=lists, **dictation)
    assert document_text(made(built, content, tmp_path)) == document_text(
        today(fields, content, values, lists, dictation, tmp_path)
    )


def test_the_judgment_template_with_the_optional_answers_left_out_is_todays_file_too(tmp_path):
    values = {k: v for k, v in COMPLETE.items() if k in ("Reference", "HearingDate", "Party1", "Party1Title")}
    built = build(JUDGMENT_FIELDS, JUDGMENT_FILE, values, **JUDGMENT_DICTATION)
    assert built.document.gaps == []

    ours = made(built, JUDGMENT_FILE, tmp_path)
    theirs = today(JUDGMENT_FIELDS, JUDGMENT_FILE, values, {}, JUDGMENT_DICTATION, tmp_path)

    assert document_text(ours) == document_text(theirs)
    assert body_xml(ours) == body_xml(theirs)


# --- an incomplete draft ----------------------------------------------------------------------------------------------


def test_an_incomplete_draft_starts_with_the_notice_and_every_gap_has_its_marker(tmp_path):
    built = build(JUDGMENT_FIELDS, JUDGMENT_FILE, {"Reference": "1234/2026"})
    assert built.document.incomplete is True

    lines = document_text(made(built, JUDGMENT_FILE, tmp_path))

    assert lines[0] == NOTICE == DRAFT_NOTICE
    for gap in built.document.gaps:
        marker = f"[{gap.label}: nothing dictated yet]" if gap.kind == "dictated" else f"[{gap.label}]"
        assert any(marker in line for line in lines), marker
    assert {g.kind for g in built.document.gaps} == {"question", "dictated"}
    assert len([line for line in lines if line == NOTICE]) == 1
    # Nothing was silently left out: the answered question is there too.
    assert any("1234/2026" in line for line in lines)


def test_the_notice_is_bold_centred_and_the_first_paragraph_of_the_body(tmp_path):
    built = build(JUDGMENT_FIELDS, JUDGMENT_FILE, {})

    document = Document(io.BytesIO(made(built, JUDGMENT_FILE, tmp_path)))

    first = document.paragraphs[0]
    assert first.text == NOTICE
    assert first.alignment == 1  # centred
    assert [(run.text, run.bold) for run in first.runs] == [(NOTICE, True)]
    # Inserted as the body's first element, the body's last element still its section properties.
    assert document.element.body[0] is first._p
    assert document.element.body[-1].tag.endswith("}sectPr")


def test_the_notice_goes_before_a_table_that_starts_the_document(tmp_path):
    content = docx_of(
        tbl(tr(tc(p(r("Appellant"))), tc(p(box("Party1"))), header=True)),
        p(box("JudgmentText")),
    )
    fields = [field("Party1", label="Appellant name"), field("JudgmentText", "dictated", "Judgment text")]
    built = build(fields, content, {})

    document = Document(io.BytesIO(made(built, content, tmp_path)))

    assert [child.tag.rsplit("}", 1)[1] for child in document.element.body][:3] == ["p", "tbl", "p"]
    assert document.paragraphs[0].text == NOTICE
    assert document.element.body[1].tag.endswith("}tbl")
    assert "[Appellant name]" in "\n".join(cell.text for cell in document.tables[0]._cells)


def test_a_complete_draft_has_neither_notice_nor_markers_and_the_notice_goes_with_the_last_gap(tmp_path):
    incomplete = build(JUDGMENT_FIELDS, JUDGMENT_FILE, {**COMPLETE, "Party1": ""}, **JUDGMENT_DICTATION)
    assert [g.tag for g in incomplete.document.gaps] == ["Party1"]
    assert document_text(made(incomplete, JUDGMENT_FILE, tmp_path))[0] == NOTICE

    complete = build(JUDGMENT_FIELDS, JUDGMENT_FILE, COMPLETE, **JUDGMENT_DICTATION)
    lines = document_text(made(complete, JUDGMENT_FILE, tmp_path))

    assert complete.document.gaps == [] and complete.document.notice is None
    assert not [line for line in lines if NOTICE in line or "[" in line or "nothing dictated yet" in line]
    assert lines[0] != NOTICE


def test_a_gap_in_a_table_cell_prints_its_marker_there(tmp_path):
    built = build(TABLE_FIELDS, TABLE_FILE, {"Reference": "99/2026"})

    lines = document_text(made(built, TABLE_FILE, tmp_path))

    assert lines[0] == NOTICE
    assert "[Appellant name]" in lines
    assert "[Judgment text: nothing dictated yet]" in lines


# --- an edit reaches the file, the screen-only parts do not -----------------------------------------------------------


def test_an_edited_block_reaches_the_file_and_the_margin_labels_and_chips_do_not(tmp_path):
    fields, content, values, dictation, lists = TEMPLATES["every field type"]
    edit = [Paragraph(text="The judge rewrote this."), Paragraph(text="And added this.", bold=True)]
    built = build(fields, content, values, lists=lists, edits={"Findings": edit}, **dictation)
    assert built.document.blocks["Findings"].edited is True

    document = Document(io.BytesIO(made(built, content, tmp_path)))
    lines = [paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()]

    assert "The judge rewrote this." in lines and "And added this." in lines
    assert "The claim fails." not in "\n".join(lines)  # the dictated words it replaced
    assert [run.bold for run in next(p_ for p_ in document.paragraphs if p_.text == "And added this.").runs] == [True]
    everything = "\n".join(lines)
    # Margin labels (where each box comes from), chips and highlights are screen-only (DIAAT-544 AC 6.1.2).
    for block in built.document.blocks.values():
        if block.source.kind == "benchnotes":
            assert block.source.text not in everything
    assert not [
        word for word in ("Edited", "Filled by", "From Details", "From Notes", "Optional") if word in everything
    ]
    assert b"w:highlight" not in zipfile.ZipFile(io.BytesIO(made(built, content, tmp_path))).read("word/document.xml")


def test_an_edit_that_empties_a_dictated_box_prints_its_marker_and_the_notice(tmp_path):
    built = build(
        JUDGMENT_FIELDS,
        JUDGMENT_FILE,
        COMPLETE,
        edits={"JudgmentText": [Paragraph(text=" ")]},
        **JUDGMENT_DICTATION,
    )

    lines = document_text(made(built, JUDGMENT_FILE, tmp_path))

    assert lines[0] == NOTICE
    assert "[Judgment text: nothing dictated yet]" in lines


def test_a_quote_inside_a_dictated_block_prints_as_its_paragraph_without_the_time(tmp_path):
    quoted = Paragraph(text="The appellant said: “I was not told.”")
    built = build(
        JUDGMENT_FIELDS,
        JUDGMENT_FILE,
        COMPLETE,
        edits={"JudgmentText": [Paragraph(text="Findings."), quoted]},
        **JUDGMENT_DICTATION,
    )

    lines = document_text(made(built, JUDGMENT_FILE, tmp_path))

    assert any(line.endswith("Findings.\n\nThe appellant said: “I was not told.”") for line in lines)
    assert not [line for line in lines if "0:" in line or "00:" in line]  # no time


# --- the file name (DA-9, DIAAT-544 AC 6.1.3) -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reference", "incomplete", "expected"),
    [
        ("1234/2026", False, "1234-2026 decision.docx"),
        ("1234/2026", True, "1234-2026 decision (draft).docx"),
        ("EA/00123/2025", False, "EA-00123-2025 decision.docx"),
        ('a\\b:c*d?e"f<g>h|i', False, "a-b-c-d-e-f-g-h-i decision.docx"),
        ("tab\there\nnew\x00nul\x7fdel", False, "tab-here-new-nul-del decision.docx"),
        ("  spaced   out  ", False, "spaced out decision.docx"),
        ("trailing dots...", False, "trailing dots decision.docx"),
        ("", False, "decision.docx"),
        (None, False, "decision.docx"),
        ("   ", True, "decision (draft).docx"),
        ("///", False, "--- decision.docx"),
        ("Ñoño Müller 2026", False, "Ñoño Müller 2026 decision.docx"),
    ],
)
def test_the_file_name_is_the_case_reference_made_safe(reference, incomplete, expected):
    assert decision_file_name(reference, incomplete) == expected


@pytest.mark.parametrize("incomplete", [False, True])
def test_the_file_name_never_exceeds_100_characters(incomplete):
    name = decision_file_name("X" * 500, incomplete)

    assert len(name) == 100
    assert name.endswith("decision (draft).docx" if incomplete else "decision.docx")
    assert name.startswith("XXXX")
    # A reference that ends in a character the cut leaves at the end does not leave a dot or space before the suffix.
    assert " ." not in decision_file_name("Y" * 79 + ".", False)
    assert len(decision_file_name("Y" * 79 + ".", False)) <= 100


def test_the_content_disposition_has_an_ascii_fallback_and_the_real_name_percent_encoded():
    header = content_disposition("Ñoño O'Brien; 50%.docx")

    assert header.startswith('attachment; filename="')
    fallback = header.split('filename="')[1].split('"')[0]
    assert fallback.isascii() and not any(c in fallback for c in "\"';%\\")
    assert header.endswith("filename*=UTF-8''%C3%91o%C3%B1o%20O%27Brien%3B%2050%25.docx")
    assert content_disposition("1234-2026 decision.docx") == (
        "attachment; filename=\"1234-2026 decision.docx\"; filename*=UTF-8''1234-2026%20decision.docx"
    )


def test_the_case_reference_is_the_first_text_answer_in_the_templates_order():
    fields = t.modernise(JUDGMENT_FIELDS)

    assert case_reference_of(fields, {"Party1": "A Smith", "Reference": " 12/2026 "}) == "12/2026"
    assert case_reference_of(fields, {"Reference": "   ", "Party1": "A Smith"}) == "A Smith"
    assert case_reference_of(fields, {"HearingDate": "2026-02-12"}) is None
    assert case_reference_of(fields, {"Reference": ["not text"]}) is None


# --- a render that fails or is cancelled leaves no file ---------------------------------------------------------------


def test_a_render_that_raises_leaves_no_file_in_the_output_directory(tmp_path, monkeypatch):
    built = build(JUDGMENT_FIELDS, JUDGMENT_FILE, COMPLETE, **JUDGMENT_DICTATION)
    out = tmp_path / "out"

    def boom(content, texts, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"half a file of judge text")
        raise RuntimeError("disk full")

    monkeypatch.setattr(decision_docx, "fill_template", boom)

    with pytest.raises(RuntimeError, match="disk full"):
        render_decision_docx(JUDGMENT_FILE, built.document, out)

    assert list(out.iterdir()) == []


def test_a_render_that_fails_after_the_file_is_made_leaves_none_either(tmp_path, monkeypatch):
    built = build(JUDGMENT_FIELDS, JUDGMENT_FILE, {})  # incomplete: the notice is inserted after the fill
    out = tmp_path / "out"

    def no_notice(path, notice):
        raise OSError("cannot reopen")

    monkeypatch.setattr(decision_docx, "_put_notice_first", no_notice)

    with pytest.raises(OSError):
        render_decision_docx(JUDGMENT_FILE, built.document, out)

    assert list(out.iterdir()) == []


async def test_a_cancelled_request_leaves_no_file(tmp_path, monkeypatch):
    built = build(JUDGMENT_FIELDS, JUDGMENT_FILE, COMPLETE, **JUDGMENT_DICTATION)
    loaded = routes_decision._Loaded(document=built.document, template_file=JUDGMENT_FILE, case_reference=None)
    monkeypatch.setattr(routes_decision, "_DECISION_DOCUMENTS_DIR", tmp_path / "out")
    started, release, written = threading.Event(), threading.Event(), threading.Event()
    real_fill = t.fill_template

    def slow_fill(content, texts, path):
        started.set()
        release.wait(timeout=5)
        real_fill(content, texts, path)
        written.set()
        return path

    monkeypatch.setattr(decision_docx, "fill_template", slow_fill)

    task = asyncio.create_task(routes_decision._render_to_bytes(loaded))
    assert await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()  # the worker thread cannot be stopped: it writes, finds it was abandoned and deletes
    assert await asyncio.to_thread(written.wait, 5)

    deadline = time.monotonic() + 5
    while list((tmp_path / "out").glob("*")):
        assert time.monotonic() < deadline, "a half-made file was left behind"
        await asyncio.sleep(0.01)


# --- the route --------------------------------------------------------------------------------------------------------

DOCX = decision_docx.DOCX_MEDIA_TYPE


@pytest.fixture
def made_in(tmp_path, monkeypatch) -> Path:
    out = tmp_path / "decision-out"
    monkeypatch.setattr(routes_decision, "_DECISION_DOCUMENTS_DIR", out)
    return out


def download(client, template, values=None, *, headers=OCTET, **body):
    body = {"template_id": template["id"], "values": values if values is not None else {}, **body}
    return client.post("/api/decisions/document", content=json.dumps(body), headers=headers)


def exports(engine) -> list[AuditLog]:
    with Session(engine) as session:
        return [row for row in session.exec(select(AuditLog)).all() if row.event_type == "decision.export"]


def test_with_the_flag_off_the_route_does_not_exist_and_makes_nothing(judge, template, decisions_off, made_in):
    response = download(judge, template, VALUES)
    unknown = download(judge, {"id": str(uuid4())}, VALUES)

    for refused in (response, unknown):
        assert (refused.status_code, refused.json()["detail"]["code"]) == (404, "decision_tab_off")
    assert response.json() == unknown.json()
    assert not made_in.exists() or list(made_in.iterdir()) == []


def test_a_complete_draft_downloads_as_a_word_file_named_from_the_case_reference(
    judge, template, decisions_on, made_in, jurisdiction_db
):
    response = download(judge, template, VALUES, notes="<p>Costs are reserved.</p>", transcript=["The claim succeeds."])

    assert response.status_code == 200, response.text
    assert response.headers["Content-Type"] == DOCX
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Content-Disposition"] == (
        "attachment; filename=\"1234-2026 decision.docx\"; filename*=UTF-8''1234-2026%20decision.docx"
    )
    lines = document_text(response.content)
    assert NOTICE not in lines
    assert "A Smith (Claimant)" in lines
    assert "The claim succeeds.\n\nCosts are reserved." in lines
    assert list(made_in.iterdir()) == []  # the file it was made in is gone
    (row,) = exports(jurisdiction_db)
    assert (row.outcome, row.object_type, row.object_id, row.detail) == (
        "success",
        "hearing",
        None,
        {"incomplete": False},
    )


def test_the_file_of_a_complete_stateless_draft_is_the_file_the_submission_stores(
    judge, template, decisions_on, made_in, stored
):
    submitted = judge.post("/api/live-transcription/submission", json=_submission(template["id"], VALUES))
    assert submitted.status_code == 200, submitted.text
    filed = stored[submitted.json()["document_blob_path"]]

    response = download(judge, template, VALUES, notes="<p>Costs are reserved.</p>", transcript=["The claim succeeds."])

    assert response.status_code == 200
    assert document_text(response.content) == document_text(filed)
    assert body_xml(response.content) == body_xml(filed)
    assert len(document_text(filed)) == 6  # not vacuous


def test_an_incomplete_draft_downloads_with_its_markers_the_notice_and_a_draft_name(
    judge, template, decisions_on, made_in, jurisdiction_db
):
    response = download(judge, template, {"Reference": "EA/1/2026"})

    assert response.status_code == 200, response.text  # always available (DIAAT-544 AC 6.1.1)
    assert response.headers["Content-Disposition"].startswith('attachment; filename="EA-1-2026 decision (draft).docx"')
    lines = document_text(response.content)
    assert lines[0] == NOTICE
    assert lines == [
        NOTICE,
        "Jurisdiction: ET name",
        "Case Number: EA/1/2026",
        "Heard on [Hearing date]",
        "[Party1Name] ([Party1Title])",
        "[Judgment text: nothing dictated yet]",
        f"© Crown copyright {document_year()}",
    ]
    (row,) = exports(jurisdiction_db)
    assert row.detail == {"incomplete": True}


def test_a_file_with_no_case_reference_is_named_decision(judge, template, decisions_on, made_in):
    response = download(judge, template, {})

    assert response.status_code == 200
    assert 'filename="decision (draft).docx"' in response.headers["Content-Disposition"]


def test_a_template_too_large_to_show_can_still_be_downloaded(judge, template, decisions_on, made_in, monkeypatch):
    def too_large(content):
        raise template_layout.LayoutTooLarge("too many nodes")

    monkeypatch.setattr(template_layout, "layout_of", too_large)
    monkeypatch.setattr("transcribe_api.documents.decision_preview.layout_of", too_large)

    shown = judge.post(
        "/api/decisions/preview", content=json.dumps({"template_id": template["id"], "values": VALUES}), headers=OCTET
    )
    file = download(judge, template, VALUES)

    assert (shown.status_code, shown.json()["detail"]["code"]) == (422, "template_too_large_to_show")
    assert file.status_code == 200
    assert "A Smith (Claimant)" in document_text(file.content)


def test_the_errors_of_the_preview_are_the_errors_of_the_download(
    judge, template, decisions_on, made_in, jurisdiction_db
):
    bad_tag = download(judge, template, {"NoSuchTag": "x"})
    sections = download(judge, template, VALUES, sections={"NoSuchSection": ["x"]}, transcript=["x"])
    gone = download(judge, {"id": str(uuid4())}, VALUES)
    wrong_type = judge.post("/api/decisions/document", content=b"{}", headers={"Content-Type": "text/plain"})

    assert (bad_tag.status_code, bad_tag.json()["detail"]["code"]) == (400, "template_values_invalid")
    assert (sections.status_code, sections.json()["detail"]["code"]) == (400, "template_sections_changed")
    assert (gone.status_code, gone.json()["detail"]["code"]) == (404, "template_not_available")
    assert wrong_type.status_code == 415
    assert not made_in.exists() or list(made_in.iterdir()) == []


def test_a_failed_render_is_an_error_and_no_file_and_nothing_of_the_text_is_logged_or_audited(
    judge, template, decisions_on, made_in, jurisdiction_db, monkeypatch, caplog
):
    def boom(content, texts, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"half a file")
        raise RuntimeError(f"cannot write {SEEDED}")

    monkeypatch.setattr(decision_docx, "fill_template", boom)
    caplog.set_level(logging.DEBUG)

    response = download(judge, template, VALUES, notes=f"<p>{SEEDED}</p>", transcript=[SEEDED])

    assert response.status_code == 500
    assert response.json() == {
        "detail": {"code": "document_render_failed", "message": "The document could not be made. Try again."}
    }
    assert "Content-Disposition" not in response.headers
    assert response.headers.get("Content-Type", "").startswith("application/json")
    assert list(made_in.iterdir()) == []
    assert "Seeded sentence" not in response.text and "Seeded sentence" not in caplog.text
    assert "SSN-" not in caplog.text
    (row,) = exports(jurisdiction_db)
    assert row.outcome == "failed"
    assert "Seeded sentence" not in json.dumps([str(r_.detail) for r_ in _all_audit(jurisdiction_db)])


def _all_audit(engine) -> list[AuditLog]:
    with Session(engine) as session:
        return list(session.exec(select(AuditLog)).all())


def test_the_audit_row_and_the_logs_hold_no_text_a_name_or_a_case_reference(
    judge, template, decisions_on, made_in, jurisdiction_db, caplog
):
    caplog.set_level(logging.DEBUG)
    values = {**VALUES, "Reference": "SEEDED-REF/777", "Party1": "Seeded Party Name"}

    response = download(judge, template, values, notes=f"<p>{SEEDED}</p>", transcript=[SEEDED])

    assert response.status_code == 200
    assert "Seeded sentence" in "\n".join(document_text(response.content))  # it is in the file, and only there
    rows = _all_audit(jurisdiction_db)
    blob = json.dumps([[str(r_.detail), str(r_.event_type), str(r_.object_type), str(r_.object_id)] for r_ in rows])
    for seeded in ("Seeded sentence", "SSN-", "SEEDED-REF", "Seeded Party", "777"):
        assert seeded not in blob
        assert seeded not in caplog.text
    (row,) = exports(jurisdiction_db)
    assert row.detail == {"incomplete": False}


def test_nothing_is_stored_by_a_download(judge, template, decisions_on, made_in, jurisdiction_db):
    before = len(_all_audit(jurisdiction_db))

    download(judge, template, VALUES)

    assert [r_.event_type for r_ in _all_audit(jurisdiction_db)][before:] == ["decision.export"]


def test_the_route_declares_hearing_own_checks_documents_export_and_needs_the_flag():
    from tests.unit.test_permission_matrix import routes_of
    from transcribe_api.api.app import create_app

    found, _plain = routes_of(create_app())
    (route,) = [r_ for r_ in found if r_.key == ("POST", "/api/decisions/document")]

    # One declaration, as the matrix requires; the export permission is a check beside it that adds no second one.
    assert route.permission_sets() == {frozenset({"hearing.own"})}
    assert "require_document_export" in [getattr(c, "__name__", "") for c in route.calls()]
    assert [c.__name__ for c in route.calls() if getattr(c, "__name__", "") == "require_decision_tab"] == [
        "require_decision_tab"
    ]


def test_a_judge_who_may_not_export_documents_is_refused_even_with_hearing_own(
    judge, template, decisions_on, made_in, monkeypatch
):
    from transcribe_api.domain.auth import permissions as perms

    judge_permissions = perms.ROLE_PERMISSIONS[perms.ROLE_JUDGE]
    monkeypatch.setitem(perms.ROLE_PERMISSIONS, perms.ROLE_JUDGE, judge_permissions - {"documents.export"})

    response = download(judge, template, VALUES)

    assert response.status_code == 403
    assert not made_in.exists() or list(made_in.iterdir()) == []

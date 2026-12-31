"""DIAAT-539, DIAAT-562, DIAAT-543 (DA-10, DA-11, DA-12): saving and resetting a box's paragraph edits
(``PUT /api/decisions/{hearing_id}/blocks/{tag}``, ``DELETE /{hearing_id}/blocks/{tag}/edit``, ``domain/decisions.save_edit``
and ``reset_edit``) and the plain-words lines of a version (``domain/decision_changes.summary_lines``).

On SQLite through the real application with a real uploaded template: unchanged paragraphs keep their runs, label and indent
byte for byte and a changed one is plain text that keeps its label and indent; the first edit makes the stored decision;
questions, issued decisions and bad text are refused and write nothing; saves are written into the working version until
the judge creates one (saving never makes a version by itself); a stale ``version`` is 409 with the current document; a reset follows the sources again; ``source_changed``
follows the sources; nothing the judge wrote is in the logs, the audit rows or the version lines.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlmodel import Session, select

from tests.unit import test_decision_status as status_tests
from tests.unit import test_decision_store as store
from tests.unit.test_decision_status import _version_dump
from tests.unit.test_decision_store import (
    OCTET,
    SAID,
    _all_audit,
    dictated_tag,
    get,
    is_durable,
    make_hearing,
    put,
    rows,
    set_workspace,
    stored_row,
)
from tests.unit.test_jurisdiction_templates_api import VALUES
from transcribe_api.documents import decision_preview
from transcribe_api.documents.content_lists import ContentList, Item
from transcribe_api.documents.decision_model import DecisionDocument, Paragraph, ParagraphRun
from transcribe_api.documents.uploaded_templates import TemplateField
from transcribe_api.domain import decision_changes, decisions, feature_flags
from transcribe_api.domain.models_recording import HearingDecision, HearingDecisionVersion, HearingWorkspace
from transcribe_api.runtime import settings_dictation

pytestmark = pytest.mark.real_jurisdictions

# The fixtures of the store's and the status tests, shared by name.
_fresh_layout_cache = store._fresh_layout_cache
stored_decisions_on = store.stored_decisions_on
judge = store.judge
template = store.template
admin_app = store.admin_app
as_admin = store.as_admin
as_et_judge = store.as_et_judge
et = store.et
judge_app = store.judge_app
stored = store.stored
complete_hearing = status_tests.complete_hearing
versions = status_tests.versions
status = status_tests.status
decision_audit = status_tests.decision_audit


def edit(client, hearing_id, tag: str, paragraphs: list[str], version: int | None):
    body = json.dumps({"paragraphs": paragraphs, "version": version})
    return client.put(f"/api/decisions/{hearing_id}/blocks/{tag}", content=body, headers=OCTET)


def create(client, hearing_id):
    """ "Create version" (``POST /{h}/versions``): the working version is kept, and the next save starts a new one."""
    response = client.post(f"/api/decisions/{hearing_id}/versions")
    assert response.status_code == 200, response.text
    return response


def reset(client, hearing_id, tag: str, version: int | None = None):
    query = f"?version={version}" if version is not None else ""
    return client.delete(f"/api/decisions/{hearing_id}/blocks/{tag}/edit{query}")


def texts(document: dict, tag: str) -> list[str]:
    return [p["text"] for p in document["blocks"][tag]["paragraphs"]]


@pytest.fixture
def fresh_hearing(judge, template, jurisdiction_db, et):
    """A complete hearing with no stored decision (the first edit makes it)."""
    return make_hearing(jurisdiction_db, et, template)


class Clock:
    """The clock ``decisions._now`` reads, moved by the test."""

    def __init__(self) -> None:
        self.now = datetime(2026, 12, 18, 10, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(decisions, "_now", clock)
    return clock


# --- the first edit creates the decision ---------------------------------------------------------------------------------------


def test_the_first_edit_starts_the_decision_and_is_its_second_version(judge, template, jurisdiction_db, fresh_hearing):
    tag = dictated_tag(template)

    response = edit(judge, fresh_hearing, tag, ["The claim fails.", "Costs are reserved."], None)

    assert response.status_code == 200, response.text
    document = response.json()
    assert (document["state"], document["version"]) == ("draft", 2)
    assert texts(document, tag) == ["The claim fails.", "Costs are reserved."]
    block = document["blocks"][tag]
    assert (block["edited"], block["source_changed"], block["editable"]) == (True, False, True)
    assert response.headers["Cache-Control"] == "no-store"
    assert rows(jurisdiction_db) == (1, 2)
    assert is_durable(jurisdiction_db, fresh_hearing) is True
    first, second = versions(jurisdiction_db)
    assert (first.number, first.kind, second.number, second.kind) == (1, "started", 2, "edit")
    assert second.summary == [f"Edited “{block['label']}”"]
    row = stored_row(jurisdiction_db, fresh_hearing)
    assert row.version == 2 and set(row.edits) == {tag}
    saved = row.edits[tag]
    assert [p["text"] for p in saved["paragraphs"]] == ["The claim fails.", "Costs are reserved."]
    assert saved["base_hash"] == decisions.derived_hash([SAID, "Costs are reserved."])
    assert saved["edited_at"]
    assert get(judge, fresh_hearing).json() == document  # a reload shows the edit


def test_saving_the_words_a_box_already_has_writes_nothing(judge, template, jurisdiction_db, fresh_hearing):
    tag = dictated_tag(template)

    response = edit(judge, fresh_hearing, tag, [SAID, "Costs are reserved."], None)

    assert response.status_code == 200
    assert (response.json()["state"], response.json()["version"]) == ("none", None)
    assert response.json()["blocks"][tag]["edited"] is False
    assert rows(jurisdiction_db) == (0, 0)
    assert is_durable(jurisdiction_db, fresh_hearing) is False


def test_a_written_box_can_be_edited_too(judge, jurisdiction_db, fresh_hearing):
    response = edit(judge, fresh_hearing, "Jurisdiction", ["ET (Employment Tribunals)"], None)

    assert response.status_code == 200, response.text
    assert texts(response.json(), "Jurisdiction") == ["ET (Employment Tribunals)"]
    assert response.json()["blocks"]["Jurisdiction"]["edited"] is True


def test_a_save_with_no_version_for_a_decision_that_exists_is_409_with_the_document(
    judge, template, jurisdiction_db, fresh_hearing
):
    put(judge, fresh_hearing)

    response = edit(judge, fresh_hearing, dictated_tag(template), ["Mine."], None)

    assert (response.status_code, response.json()["detail"]["code"]) == (409, "decision_changed")
    assert response.json()["detail"]["document"]["version"] == 1
    assert versions(jurisdiction_db)[-1].number == 1


def test_a_version_for_a_decision_that_does_not_exist_is_404(judge, template, jurisdiction_db, fresh_hearing):
    response = edit(judge, fresh_hearing, dictated_tag(template), ["Mine."], 3)

    assert (response.status_code, response.json()["detail"]["code"]) == (404, "no_decision")
    assert rows(jurisdiction_db) == (0, 0)


def test_two_first_edits_at_once_make_one_decision_and_the_loser_is_409(
    judge, template, jurisdiction_db, fresh_hearing, monkeypatch
):
    """Both read no row; the second meets the unique ``hearing_id`` at the flush and gets the decision that is there."""
    tag = dictated_tag(template)
    assert edit(judge, fresh_hearing, tag, ["First."], None).status_code == 200
    real = decisions.decision_row
    calls = []

    def blind_the_first_time(*args, **kwargs):
        calls.append(True)
        return None if len(calls) == 1 else real(*args, **kwargs)

    monkeypatch.setattr(decisions, "decision_row", blind_the_first_time)

    loser = edit(judge, fresh_hearing, tag, ["Second."], None)

    assert (loser.status_code, loser.json()["detail"]["code"]) == (409, "decision_changed")
    assert texts(loser.json()["detail"]["document"], tag) == ["First."]
    assert rows(jurisdiction_db) == (1, 2)


# --- what is editable, and what is refused --------------------------------------------------------------------------------------


@pytest.mark.parametrize("tag", ["Party1", "Reference", "HearingDate", "Party1Title", "NoSuchBox"])
def test_a_question_box_and_an_unknown_box_are_409_not_editable_and_nothing_is_written(
    judge, jurisdiction_db, fresh_hearing, tag
):
    response = edit(judge, fresh_hearing, tag, ["Changed."], None)

    assert (response.status_code, response.json()["detail"]["code"]) == (409, "not_editable")
    assert rows(jurisdiction_db) == (0, 0)
    assert is_durable(jurisdiction_db, fresh_hearing) is False


def test_an_issued_decision_refuses_an_edit_and_is_not_changed(judge, template, jurisdiction_db, complete_hearing):
    issued = status_tests.issue(judge, complete_hearing)
    before = versions(jurisdiction_db)

    response = edit(judge, complete_hearing, dictated_tag(template), ["Changed."], issued["version"])
    stale = edit(judge, complete_hearing, dictated_tag(template), ["Changed."], 1)
    gone = reset(judge, complete_hearing, dictated_tag(template), issued["version"])

    for refused in (response, stale, gone):
        assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "decision_issued")
    assert [(v.number, v.summary, v.snapshot) for v in versions(jurisdiction_db)] == [
        (v.number, v.summary, v.snapshot) for v in before
    ]
    assert stored_row(jurisdiction_db, complete_hearing).edits == {}


def test_a_hearing_with_no_template_is_409_no_template(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template, pinned=False)

    response = edit(judge, hearing_id, dictated_tag(template), ["Mine."], None)

    assert (response.status_code, response.json()["detail"]["code"]) == (409, "no_template")
    assert rows(jurisdiction_db) == (0, 0)


def test_another_judges_hearing_is_404_and_nothing_is_written(judge, template, jurisdiction_db, complete_hearing, et):
    from tests.unit.jurisdiction_fixtures import add_member, add_user, client_as

    other = add_user(jurisdiction_db, "someone-else@example.test")
    add_member(jurisdiction_db, other, et)
    stranger = client_as(judge.app, jurisdiction_db, other)
    stranger.headers["X-Jurisdiction"] = "ET"
    tag = dictated_tag(template)

    saved = edit(stranger, complete_hearing, tag, ["Mine."], 1)
    removed = reset(stranger, complete_hearing, tag, 1)

    for refused in (saved, removed):
        assert (refused.status_code, refused.json()["detail"]["code"]) == (404, "hearing_not_found")
    assert stored_row(jurisdiction_db, complete_hearing).edits == {}
    assert len(versions(jurisdiction_db)) == 1


@pytest.mark.parametrize(
    "paragraphs, code",
    [
        (["x"] * 501, "too_long"),
        (["x" * 50_001], "too_long"),
        (["x" * 50_000] * 5, "too_long"),  # 250,000 in all
        (["fine", "has a nul \x00 in it"], "invalid_text"),
    ],
)
def test_the_limits_and_text_that_cannot_be_stored_are_422_and_write_nothing(
    judge, template, jurisdiction_db, fresh_hearing, paragraphs, code
):
    response = edit(judge, fresh_hearing, dictated_tag(template), paragraphs, None)

    assert (response.status_code, response.json()["detail"]["code"]) == (422, code)
    assert "x" * 100 not in response.text
    assert rows(jurisdiction_db) == (0, 0)


def test_a_lone_surrogate_is_refused_by_the_body_and_by_the_domain(judge, template, jurisdiction_db, fresh_hearing):
    """The JSON reader refuses it before the domain sees it (a 422 with no text); the domain refuses it too, because a hash of
    such text cannot be made."""
    response = edit(judge, fresh_hearing, dictated_tag(template), ["a lone surrogate \ud800"], None)

    assert response.status_code == 422
    assert "surrogate" not in response.text
    assert rows(jurisdiction_db) == (0, 0)
    with pytest.raises(decisions.Refused) as refused:
        decisions.check_paragraphs(["a lone surrogate \ud800"])
    assert (refused.value.status, refused.value.code) == (422, "invalid_text")


def test_the_limits_are_inclusive(judge, template, jurisdiction_db, fresh_hearing):
    tag = dictated_tag(template)

    many = edit(judge, fresh_hearing, tag, ["y"] * 500, None)
    long = edit(judge, fresh_hearing, tag, ["z" * 50_000] * 4, many.json()["version"])

    assert (many.status_code, long.status_code) == (200, 200), (many.text[:200], long.text[:200])
    assert len(texts(long.json(), tag)) == 4


def test_a_body_that_does_not_fit_is_422_without_the_text(judge, template, fresh_hearing, jurisdiction_db):
    tag = dictated_tag(template)

    not_strings = judge.put(
        f"/api/decisions/{fresh_hearing}/blocks/{tag}",
        content=json.dumps({"paragraphs": ["SEEDEDTEXT", 5], "version": None}),
        headers=OCTET,
    )
    extra = judge.put(
        f"/api/decisions/{fresh_hearing}/blocks/{tag}",
        content=json.dumps({"paragraphs": ["SEEDEDTEXT"], "version": None, "html": "<b>"}),
        headers=OCTET,
    )
    as_json = judge.put(
        f"/api/decisions/{fresh_hearing}/blocks/{tag}", content=b"{}", headers={"Content-Type": "text/plain"}
    )

    assert (not_strings.status_code, extra.status_code, as_json.status_code) == (422, 422, 415)
    assert "SEEDEDTEXT" not in not_strings.text + extra.text
    assert rows(jurisdiction_db) == (0, 0)


def test_the_text_is_plain_it_is_stored_and_returned_as_typed(judge, template, jurisdiction_db, fresh_hearing):
    tag = dictated_tag(template)
    typed = ["<script>alert('x')</script> & <b>bold</b>", "{{Judge}} {{Party1}} \\n"]

    response = edit(judge, fresh_hearing, tag, typed, None)

    assert texts(response.json(), tag) == typed
    assert [p["text"] for p in stored_row(jurisdiction_db, fresh_hearing).edits[tag]["paragraphs"]] == typed


def test_line_endings_and_blank_paragraphs_at_the_end_are_tidied(judge, template, jurisdiction_db, fresh_hearing):
    tag = dictated_tag(template)

    response = edit(judge, fresh_hearing, tag, ["One\r\ntwo", "Three", "", "  "], None)

    assert texts(response.json(), tag) == ["One\ntwo", "Three"]


# --- paragraph mapping (DA-10) ----------------------------------------------------------------------------------------------------


FORMATTED = [
    Paragraph(
        text="First paragraph.",
        label="(a)",
        left_indent_pt=36.0,
        bold=True,
        runs=[ParagraphRun(text="First ", bold=True), ParagraphRun(text="paragraph.", italic=True)],
    ),
    Paragraph(text="Second paragraph.", label="(b)", left_indent_pt=36.0),
    Paragraph(text="Third paragraph.", italic=True),
]


@pytest.fixture
def formatted(monkeypatch):
    """The dictated box prints three formatted paragraphs (runs, labels, an indent): the fixture template has none, so the
    step that makes a box's paragraphs from its text is told to."""
    real = decision_preview.paragraphs_of

    def paragraphs_of(content):
        if isinstance(content, str) and content.startswith(SAID):
            return list(FORMATTED)
        return real(content)

    monkeypatch.setattr(decision_preview, "paragraphs_of", paragraphs_of)


def test_unchanged_paragraphs_keep_runs_label_and_indent_and_a_changed_one_is_plain_text_with_label_and_indent(
    judge, template, jurisdiction_db, fresh_hearing, formatted
):
    tag = dictated_tag(template)
    shown = get(judge, fresh_hearing).json()["blocks"][tag]["paragraphs"]
    assert shown == [p.model_dump(mode="json") for p in FORMATTED]  # the fixture does what it says

    response = edit(judge, fresh_hearing, tag, ["First paragraph.", "Second one, reworded.", "Third paragraph."], None)

    paragraphs = response.json()["blocks"][tag]["paragraphs"]
    assert paragraphs[0] == shown[0]  # runs, label, indent, bold: byte for byte
    assert paragraphs[2] == shown[2]
    assert paragraphs[1] == {"text": "Second one, reworded.", "label": "(b)", "left_indent_pt": 36.0}
    stored = stored_row(jurisdiction_db, fresh_hearing).edits[tag]["paragraphs"]
    assert stored == paragraphs


def test_a_paragraph_added_at_the_end_is_plain_with_no_label_and_one_removed_takes_its_label_with_it(
    judge, template, jurisdiction_db, fresh_hearing, formatted
):
    tag = dictated_tag(template)

    longer = edit(
        judge, fresh_hearing, tag, ["First paragraph.", "Second paragraph.", "Third paragraph.", "Fourth."], None
    )
    shorter = edit(judge, fresh_hearing, tag, ["First paragraph."], longer.json()["version"])

    assert longer.json()["blocks"][tag]["paragraphs"][3] == {"text": "Fourth."}
    assert [p["text"] for p in shorter.json()["blocks"][tag]["paragraphs"]] == ["First paragraph."]
    assert shorter.json()["blocks"][tag]["paragraphs"][0]["label"] == "(a)"


def test_a_paragraph_inserted_in_the_middle_shifts_the_labels_of_those_after_it(
    judge, template, jurisdiction_db, fresh_hearing, formatted
):
    """Accepted (BD-decision-6-3): paragraph ``i`` is compared with paragraph ``i``, so everything after the insert is a
    changed paragraph that keeps the label that was at its place."""
    tag = dictated_tag(template)

    response = edit(
        judge, fresh_hearing, tag, ["First paragraph.", "A new one.", "Second paragraph.", "Third paragraph."], None
    )

    paragraphs = response.json()["blocks"][tag]["paragraphs"]
    assert [(p["text"], p.get("label")) for p in paragraphs] == [
        ("First paragraph.", "(a)"),
        ("A new one.", "(b)"),
        ("Second paragraph.", None),
        ("Third paragraph.", None),
    ]


def test_edited_paragraphs_directly():
    current = [Paragraph(text="a", label="(i)", left_indent_pt=10.0, runs=[ParagraphRun(text="a", bold=True)])]

    kept = decisions._edited_paragraphs(current, ["a"])
    changed = decisions._edited_paragraphs(current, ["b", "c"])

    assert kept == current
    assert changed == [Paragraph(text="b", label="(i)", left_indent_pt=10.0), Paragraph(text="c")]
    assert decisions._edited_paragraphs(current, []) == []


def test_an_empty_list_is_allowed_and_makes_a_dictated_box_a_gap_again(judge, template, jurisdiction_db, fresh_hearing):
    tag = dictated_tag(template)

    response = edit(judge, fresh_hearing, tag, [], None)

    document = response.json()
    assert response.status_code == 200
    assert document["blocks"][tag]["state"] == "empty_dictated" and document["blocks"][tag]["edited"] is True
    assert {(g["tag"], g["kind"]) for g in document["gaps"]} == {(tag, "dictated")}
    assert document["incomplete"] is True and document["notice"] == "DRAFT – incomplete"
    assert stored_row(jurisdiction_db, fresh_hearing).gap_count == 1
    assert stored_row(jurisdiction_db, fresh_hearing).edits[tag]["paragraphs"] == []


def test_the_marker_of_a_gap_sent_back_is_not_stored_as_the_judges_words(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template, said=None, notes=None)
    tag = dictated_tag(template)
    shown = get(judge, hearing_id).json()["blocks"][tag]
    assert shown["state"] == "empty_dictated" and shown["paragraphs"][0]["text"].startswith("[")

    unchanged = edit(judge, hearing_id, tag, [shown["paragraphs"][0]["text"]], None)
    typed = edit(judge, hearing_id, tag, [shown["paragraphs"][0]["text"], "My words."], None)

    assert unchanged.status_code == 200 and rows(jurisdiction_db) == (1, 2)
    assert texts(typed.json(), tag) == ["My words."]
    assert typed.json()["gaps"] == []


def test_the_gap_count_is_stored_at_every_write(judge, template, jurisdiction_db, fresh_hearing):
    tag = dictated_tag(template)

    edit(judge, fresh_hearing, tag, [], None)
    assert stored_row(jurisdiction_db, fresh_hearing).gap_count == 1
    again = edit(judge, fresh_hearing, tag, ["Words."], 2)

    assert again.json()["gaps"] == []
    assert stored_row(jurisdiction_db, fresh_hearing).gap_count == 0


# --- the version token (optimistic concurrency) -----------------------------------------------------------------------------------


def test_a_stale_version_is_409_with_the_current_document_and_the_other_tabs_edit_is_not_overwritten(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    tag = dictated_tag(template)
    tab_a = tab_b = get(judge, complete_hearing).json()["version"]
    assert tab_a == 1
    clock.advance(1)
    assert edit(judge, complete_hearing, tag, ["From tab A."], tab_a).status_code == 200
    clock.advance(1)

    refused = edit(judge, complete_hearing, tag, ["From tab B."], tab_b)

    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "decision_changed")
    detail = refused.json()["detail"]
    assert texts(detail["document"], tag) == ["From tab A."]
    assert detail["document"]["version"] == 2
    assert texts(get(judge, complete_hearing).json(), tag) == ["From tab A."]
    assert [v.number for v in versions(jurisdiction_db)] == [1, 2]
    assert stored_row(jurisdiction_db, complete_hearing).edits[tag]["paragraphs"] == [{"text": "From tab A."}]
    # Keep my version: sent again against the version the 409 carried, it is the next edit.
    kept = edit(judge, complete_hearing, tag, ["From tab B."], detail["document"]["version"])
    assert (kept.status_code, texts(kept.json(), tag)) == (200, ["From tab B."])


def test_a_save_that_loses_the_compare_and_set_is_409_and_writes_nothing(
    judge, template, jurisdiction_db, complete_hearing, monkeypatch
):
    """Another request wrote between this one's read and its write: the update matches no row."""
    tag = dictated_tag(template)
    real = decisions._version_row
    done: list[bool] = []

    def another_write_got_in(session, decision_id, number):
        if not done:  # once, after the read and before the compare-and-set
            done.append(True)
            with Session(jurisdiction_db) as other:
                current = other.get(HearingDecision, decision_id)
                current.revision += 1
                other.add(current)
                other.commit()
        return real(session, decision_id, number)

    monkeypatch.setattr(decisions, "_version_row", another_write_got_in)

    response = edit(judge, complete_hearing, tag, ["Mine."], 1)

    assert (response.status_code, response.json()["detail"]["code"]) == (409, "decision_changed")
    assert stored_row(jurisdiction_db, complete_hearing).edits == {}
    assert [v.number for v in versions(jurisdiction_db)] == [1]


def test_a_tab_that_read_before_a_save_into_the_working_version_is_refused_and_does_not_overwrite_it(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    """DIAAT-562: two tabs, the second save with a stale token is rejected, never silently overwritten, also after a save
    that was written into the working version (which adds no version row, DIAAT-543)."""
    tag = dictated_tag(template)
    first = edit(judge, complete_hearing, tag, ["From tab A."], 1).json()["version"]
    tab_b = get(judge, complete_hearing).json()["version"]  # tab B reads here
    assert tab_b == first
    clock.advance(2)
    joined = edit(judge, complete_hearing, tag, ["From tab A, going on."], first)  # tab A's autosave, into version 2
    assert [v.number for v in versions(jurisdiction_db)] == [1, 2]
    assert joined.json()["version"] != tab_b
    clock.advance(2)

    same_box = edit(judge, complete_hearing, tag, ["From tab B."], tab_b)
    other_box = edit(judge, complete_hearing, "Jurisdiction", ["Tab B, another box."], tab_b)

    for refused in (same_box, other_box):
        assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "decision_changed")
    assert texts(same_box.json()["detail"]["document"], tag) == ["From tab A, going on."]
    assert stored_row(jurisdiction_db, complete_hearing).edits[tag]["paragraphs"] == [{"text": "From tab A, going on."}]
    assert "Jurisdiction" not in stored_row(jurisdiction_db, complete_hearing).edits
    assert [v.number for v in versions(jurisdiction_db)] == [1, 2]
    # Keep my version: sent again against the token the 409 carried, it is the next save.
    kept = edit(judge, complete_hearing, tag, ["From tab B."], same_box.json()["detail"]["document"]["version"])
    assert (kept.status_code, texts(kept.json(), tag)) == (200, ["From tab B."])


def test_a_reset_with_the_token_read_before_a_save_into_the_working_version_is_refused(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    tag = dictated_tag(template)
    first = edit(judge, complete_hearing, tag, ["One."], 1).json()["version"]
    clock.advance(2)
    edit(judge, complete_hearing, tag, ["One. Two."], first)

    refused = reset(judge, complete_hearing, tag, first)

    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "decision_changed")
    assert stored_row(jurisdiction_db, complete_hearing).edits != {}


def test_the_status_token_is_the_same_token(judge, template, jurisdiction_db, complete_hearing, clock):
    tag = dictated_tag(template)
    first = edit(judge, complete_hearing, tag, ["One."], 1).json()["version"]
    clock.advance(2)
    joined = edit(judge, complete_hearing, tag, ["One. Two."], first).json()["version"]

    stale = status(judge, complete_hearing, "draft", first)
    current = status(judge, complete_hearing, "draft", joined)

    assert (stale.status_code, stale.json()["detail"]["code"]) == (409, "decision_changed")
    assert current.status_code == 200


def test_a_save_whose_version_number_was_taken_meanwhile_is_409_and_rolls_back_whole(
    judge, template, jurisdiction_db, complete_hearing
):
    """The unique ``(decision_id, number)`` is the last guard: a version row with the next number is already there."""
    row = stored_row(jurisdiction_db, complete_hearing)
    with Session(jurisdiction_db) as session:
        session.add(
            HearingDecisionVersion(
                decision_id=row.id,
                number=2,
                user_id=row.user_id,
                kind="edit",
                summary=[],
                snapshot={},
                content_hash="0",
            )
        )
        session.commit()

    response = edit(judge, complete_hearing, dictated_tag(template), ["Mine."], 1)

    assert (response.status_code, response.json()["detail"]["code"]) == (409, "decision_changed")
    after = stored_row(jurisdiction_db, complete_hearing)
    assert (after.version, after.edits) == (1, {})


# --- the working version (DIAAT-543: saving never makes a version; the judge makes one) -----------------------------------------


def test_saves_are_written_into_the_working_version_until_the_judge_creates_one(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    tag = dictated_tag(template)

    first = edit(judge, complete_hearing, tag, ["One."], 1)
    clock.advance(30)
    second = edit(judge, complete_hearing, tag, ["One. Two."], first.json()["version"])
    clock.advance(3600)  # however long after: time alone never makes a version
    third = edit(judge, complete_hearing, tag, ["One. Two. Three."], second.json()["version"])

    # the token goes up at every write; the number of the newest version only when one is added
    assert (first.json()["version"], second.json()["version"], third.json()["version"]) == (2, 3, 4)
    label = first.json()["blocks"][tag]["label"]
    started, working = versions(jurisdiction_db)
    assert (started.number, started.kind, started.summary) == (
        1,
        "started",
        [f"Draft started from “{template['name']}”"],
    )
    assert (working.number, working.kind, working.summary) == (2, "edit", [f"Edited “{label}”"])
    # the working version holds the latest words, hash and time
    assert [p["text"] for p in working.snapshot["edits"][tag]["paragraphs"]] == ["One. Two. Three."]
    assert texts(working.snapshot["document"], tag) == ["One. Two. Three."]
    assert working.content_hash == decisions.content_hash(DecisionDocument.model_validate(working.snapshot["document"]))
    assert working.created_datetime.replace(tzinfo=UTC) == clock.now
    row = stored_row(jurisdiction_db, complete_hearing)
    assert (row.version, row.revision) == (2, 4)

    create(judge, complete_hearing)
    clock.advance(1)
    fourth = edit(judge, complete_hearing, tag, ["One. Two. Three. Four."], third.json()["version"])

    assert fourth.status_code == 200, fourth.text
    assert [(v.number, v.kind) for v in versions(jurisdiction_db)] == [(1, "started"), (2, "saved"), (3, "edit")]
    kept, newest = versions(jurisdiction_db)[1:]
    assert [p["text"] for p in kept.snapshot["edits"][tag]["paragraphs"]] == ["One. Two. Three."]  # kept as it was
    assert [p["text"] for p in newest.snapshot["edits"][tag]["paragraphs"]] == ["One. Two. Three. Four."]
    assert kept.content_hash != newest.content_hash
    # "Create version" writes only the version's kind, not the decision row: the token the judge holds still holds
    assert (stored_row(jurisdiction_db, complete_hearing).version, fourth.json()["version"]) == (3, 5)


def test_steady_typing_is_one_working_version(judge, template, jurisdiction_db, complete_hearing, clock):
    tag = dictated_tag(template)
    version = 1
    for words in ("a", "a b", "a b c", "a b c d", "a b c d e"):
        version = edit(judge, complete_hearing, tag, [words], version).json()["version"]
        clock.advance(45)

    assert version == 6  # five saves, five tokens
    assert [v.number for v in versions(jurisdiction_db)] == [1, 2]
    assert stored_row(jurisdiction_db, complete_hearing).version == 2


def test_edits_to_two_boxes_join_one_working_version_with_a_line_for_each(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    tag = dictated_tag(template)
    first = edit(judge, complete_hearing, tag, ["One."], 1)
    clock.advance(5)

    second = edit(judge, complete_hearing, "Jurisdiction", ["Edited."], first.json()["version"])

    assert second.json()["version"] == 3
    assert [v.number for v in versions(jurisdiction_db)] == [1, 2]
    labels = {t: second.json()["blocks"][t]["label"] for t in (tag, "Jurisdiction")}
    # The working version's lines are what was done in it, in order.
    assert versions(jurisdiction_db)[1].summary == [f"Edited “{labels[tag]}”", f"Edited “{labels['Jurisdiction']}”"]


@pytest.mark.parametrize("event", ["reset", "ready", "draft"])
def test_a_reset_ready_or_back_to_draft_is_written_into_the_working_version_and_so_is_the_next_save(
    judge, template, jurisdiction_db, complete_hearing, clock, event
):
    tag = dictated_tag(template)
    version = edit(judge, complete_hearing, tag, ["One."], 1).json()["version"]
    clock.advance(1)
    if event == "reset":
        version = reset(judge, complete_hearing, tag, version).json()["version"]
    else:
        version = status(judge, complete_hearing, "ready", version).json()["version"]
        if event == "draft":
            version = status(judge, complete_hearing, "draft", version).json()["version"]
    clock.advance(1)

    saved = edit(judge, complete_hearing, tag, ["Two."], version)

    assert saved.json()["version"] == version + 1
    assert [(v.number, v.kind) for v in versions(jurisdiction_db)] == [(1, "started"), (2, "edit")]
    assert stored_row(jurisdiction_db, complete_hearing).version == 2
    working = versions(jurisdiction_db)[-1]
    assert [p["text"] for p in working.snapshot["edits"][tag]["paragraphs"]] == ["Two."]
    if event != "reset":
        assert "Marked as ready" in working.summary
    if event == "draft":
        assert "Back to draft" in working.summary


def test_a_save_joins_the_working_version_whoever_made_it(judge, template, jurisdiction_db, complete_hearing, clock):
    tag = dictated_tag(template)
    edit(judge, complete_hearing, tag, ["One."], 1)
    with Session(jurisdiction_db) as session:
        newest = session.exec(select(HearingDecisionVersion).where(HearingDecisionVersion.number == 2)).one()
        newest.user_id = newest.decision_id  # some other person made it
        session.add(newest)
        session.commit()
    clock.advance(1)

    saved = edit(judge, complete_hearing, tag, ["Two."], 2)

    assert saved.json()["version"] == 3
    assert [v.number for v in versions(jurisdiction_db)] == [1, 2]


def test_an_edit_after_a_reopen_joins_the_reopened_version_and_the_issued_one_is_untouched(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    status_tests.issue(judge, complete_hearing)
    issued_before = _version_dump(jurisdiction_db, 2)
    reopened = status(judge, complete_hearing, "draft", 3)
    clock.advance(1)

    saved = edit(judge, complete_hearing, dictated_tag(template), ["After reopening."], reopened.json()["version"])

    assert saved.status_code == 200
    assert saved.json()["version"] == 5
    assert [(v.number, v.kind, v.locked) for v in versions(jurisdiction_db)] == [
        (1, "started", False),
        (2, "issued", True),
        (3, "reopened", False),
    ]
    assert _version_dump(jurisdiction_db, 2) == issued_before


def test_words_that_are_the_sources_own_end_the_edit_instead_of_keeping_an_edit_with_nothing_different(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    tag = dictated_tag(template)
    version = edit(judge, complete_hearing, tag, ["Mine."], 1).json()["version"]
    clock.advance(2)

    back = edit(judge, complete_hearing, tag, [SAID, "Costs are reserved."], version)

    assert back.status_code == 200, back.text
    block = back.json()["blocks"][tag]
    assert (block["edited"], block["source_changed"]) == (False, False)
    assert stored_row(jurisdiction_db, complete_hearing).edits == {}
    assert versions(jurisdiction_db)[-1].summary == [f"Edited “{block['label']}”", f"Reset “{block['label']}”"]
    assert versions(jurisdiction_db)[-1].snapshot["edits"] == {}


# --- reset ----------------------------------------------------------------------------------------------------------------------------


def test_a_reset_after_a_created_version_removes_the_edit_and_starts_a_new_working_version(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    tag = dictated_tag(template)
    version = edit(judge, complete_hearing, tag, ["Mine."], 1).json()["version"]
    create(judge, complete_hearing)
    clock.advance(1)

    response = reset(judge, complete_hearing, tag, version)

    assert response.status_code == 200, response.text
    document = response.json()
    assert texts(document, tag) == [SAID, "Costs are reserved."]
    assert (document["blocks"][tag]["edited"], document["blocks"][tag]["source_changed"]) == (False, False)
    assert document["version"] == 3
    assert stored_row(jurisdiction_db, complete_hearing).edits == {}
    assert [(v.number, v.kind) for v in versions(jurisdiction_db)] == [(1, "started"), (2, "saved"), (3, "reset")]
    last = versions(jurisdiction_db)[-1]
    assert last.summary == [f"Reset “{document['blocks'][tag]['label']}” to the filled-in text"]
    assert versions(jurisdiction_db)[1].snapshot["edits"][tag]["paragraphs"] == [{"text": "Mine."}]  # kept
    assert response.headers["Cache-Control"] == "no-store"


def test_a_reset_is_written_into_the_working_version_of_the_edit_before_it(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    tag = dictated_tag(template)
    edit(judge, complete_hearing, tag, ["Mine."], 1)

    response = reset(judge, complete_hearing, tag)  # no version sent: acts on the current one

    assert (response.status_code, response.json()["version"]) == (200, 3)
    assert [v.kind for v in versions(jurisdiction_db)] == ["started", "edit"]
    assert versions(jurisdiction_db)[-1].snapshot["edits"] == {}
    label = response.json()["blocks"][tag]["label"]
    assert versions(jurisdiction_db)[-1].summary == [f"Edited “{label}”", f"Reset “{label}” to the filled-in text"]
    assert stored_row(jurisdiction_db, complete_hearing).edits == {}


def test_after_a_reset_the_box_follows_its_source_again(judge, template, jurisdiction_db, complete_hearing):
    tag = dictated_tag(template)
    edit(judge, complete_hearing, tag, ["Mine."], 1)
    reset(judge, complete_hearing, tag, 2)

    set_workspace(jurisdiction_db, complete_hearing, said="A new dictation.")

    assert texts(get(judge, complete_hearing).json(), tag) == ["A new dictation.", "Costs are reserved."]


def test_a_reset_of_a_box_with_no_edit_writes_nothing(judge, template, jurisdiction_db, complete_hearing):
    response = reset(judge, complete_hearing, dictated_tag(template), 1)

    assert response.status_code == 200
    assert (response.json()["version"], response.json()["state"]) == (1, "draft")
    assert [v.number for v in versions(jurisdiction_db)] == [1]


def test_a_reset_with_no_stored_decision_is_404_and_a_question_box_is_409(
    judge, template, jurisdiction_db, fresh_hearing, complete_hearing
):
    none = reset(judge, fresh_hearing, dictated_tag(template))
    question = reset(judge, complete_hearing, "Party1", 1)
    unknown = reset(judge, complete_hearing, "NoSuchBox", 1)

    assert (none.status_code, none.json()["detail"]["code"]) == (404, "no_decision")
    for refused in (question, unknown):
        assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "not_editable")
    assert rows(jurisdiction_db)[1] == 1


def test_a_reset_with_a_stale_version_is_409_with_the_document(judge, template, jurisdiction_db, complete_hearing):
    tag = dictated_tag(template)
    edit(judge, complete_hearing, tag, ["Mine."], 1)

    refused = reset(judge, complete_hearing, tag, 1)

    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "decision_changed")
    assert texts(refused.json()["detail"]["document"], tag) == ["Mine."]
    assert stored_row(jurisdiction_db, complete_hearing).edits != {}


def test_a_reset_with_a_version_that_is_not_a_number_is_422(judge, template, complete_hearing):
    assert (
        judge.delete(f"/api/decisions/{complete_hearing}/blocks/{dictated_tag(template)}/edit?version=x").status_code
        == 422
    )


def test_an_edit_that_is_no_longer_a_box_of_the_template_can_still_be_reset(
    judge, template, jurisdiction_db, complete_hearing
):
    """A stored edit for a tag the pinned template does not have is ignored when the document is built; the judge can still
    remove it."""
    with Session(jurisdiction_db) as session:
        row = stored_row(jurisdiction_db, complete_hearing)
        row = session.get(type(row), row.id)
        row.edits = {"GoneBox": {"paragraphs": [{"text": "old"}], "base_hash": "0" * 64, "edited_at": "x"}}
        session.add(row)
        session.commit()

    response = reset(judge, complete_hearing, "GoneBox", 1)

    assert response.status_code == 200
    assert stored_row(jurisdiction_db, complete_hearing).edits == {}
    assert versions(jurisdiction_db)[-1].summary == ["Reset “GoneBox” to the filled-in text"]


# --- the source changes after an edit (DA-11) ------------------------------------------------------------------------------------------


def test_source_changed_is_false_until_the_source_changes_and_true_after_and_false_again_after_a_reset(
    judge, template, jurisdiction_db, complete_hearing
):
    tag = dictated_tag(template)
    edited = edit(judge, complete_hearing, tag, ["Mine."], 1)
    assert edited.json()["blocks"][tag]["source_changed"] is False

    set_workspace(jurisdiction_db, complete_hearing, said="Something else was dictated.")
    after = get(judge, complete_hearing).json()
    block = after["blocks"][tag]

    assert (block["edited"], block["source_changed"]) == (True, True)
    assert texts(after, tag) == ["Mine."]  # the edit wins and is flagged; it is never lost silently
    again = edit(judge, complete_hearing, tag, ["Mine, again."], 2)
    assert again.json()["blocks"][tag]["source_changed"] is True  # the notice stays until the box is reset
    cleared = reset(judge, complete_hearing, tag, again.json()["version"])
    assert cleared.json()["blocks"][tag]["source_changed"] is False
    assert texts(cleared.json(), tag) == ["Something else was dictated.", "Costs are reserved."]


def test_source_changed_when_the_box_was_edited_while_nothing_was_dictated(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template, said=None)
    tag = dictated_tag(template)
    edit(judge, hearing_id, tag, ["Typed instead."], None)
    assert get(judge, hearing_id).json()["blocks"][tag]["source_changed"] is False

    with Session(jurisdiction_db) as session:
        workspace = session.get(HearingWorkspace, hearing_id)
        workspace.transcript = {f"box:{tag}": [{"speaker": "Judge", "text": "Now dictated.", "timestamp": "10:02:03"}]}
        session.add(workspace)
        session.commit()

    block = get(judge, hearing_id).json()["blocks"][tag]
    assert (block["edited"], block["source_changed"]) == (True, True)


def test_source_changed_follows_a_written_box_whose_answer_changes(judge, template, jurisdiction_db, complete_hearing):
    edit(judge, complete_hearing, "Jurisdiction", ["Mine."], 1)
    assert get(judge, complete_hearing).json()["blocks"]["Jurisdiction"]["source_changed"] is False

    # the box's words do not depend on an answer in this template; its source does not change
    set_workspace(jurisdiction_db, complete_hearing, values={**VALUES, "Party1": "Someone Else"})

    assert get(judge, complete_hearing).json()["blocks"]["Jurisdiction"]["source_changed"] is False


def test_the_edited_and_source_changed_flags_are_in_the_snapshot_of_the_version(
    judge, template, jurisdiction_db, complete_hearing
):
    tag = dictated_tag(template)
    edit(judge, complete_hearing, tag, ["Mine."], 1)

    snapshot = versions(jurisdiction_db)[-1].snapshot

    assert snapshot["document"]["blocks"][tag]["edited"] is True
    assert snapshot["edits"][tag]["base_hash"]
    assert "choices" in snapshot and "dictation" in snapshot


# --- ready goes back to draft -----------------------------------------------------------------------------------------------------------


def test_an_edit_takes_a_ready_decision_back_to_draft_and_it_must_be_marked_again(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    tag = dictated_tag(template)
    status(judge, complete_hearing, "ready", 1)
    clock.advance(1)

    edited = edit(judge, complete_hearing, tag, ["Changed my mind."], 2)

    assert (edited.json()["state"], edited.json()["version"]) == ("draft", 3)
    row = stored_row(jurisdiction_db, complete_hearing)
    assert (row.status, row.ready_hash) == ("draft", None)
    refused = status(judge, complete_hearing, "issued", 3)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "decision_not_ready")
    ready = status(judge, complete_hearing, "ready", 3)
    assert ready.json()["state"] == "ready"


def test_a_reset_takes_a_ready_decision_back_to_draft(judge, template, jurisdiction_db, complete_hearing, clock):
    tag = dictated_tag(template)
    version = edit(judge, complete_hearing, tag, ["Mine."], 1).json()["version"]
    version = status(judge, complete_hearing, "ready", version).json()["version"]
    clock.advance(1)

    response = reset(judge, complete_hearing, tag, version)

    assert response.json()["state"] == "draft"
    assert stored_row(jurisdiction_db, complete_hearing).status == "draft"


# --- the template moved (BD-decision-5-11) -------------------------------------------------------------------------------------------------


def test_an_edit_after_the_template_moved_moves_the_pin_and_is_409_and_the_retry_is_the_edit(
    judge, template, jurisdiction_db, complete_hearing, as_admin
):
    tag = dictated_tag(template)
    _original, new = status_tests._hearing_on_a_new_template_version(
        judge, template, jurisdiction_db, as_admin, complete_hearing
    )

    refused = edit(judge, complete_hearing, tag, ["Mine."], 1)

    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "decision_changed")
    document = refused.json()["detail"]["document"]
    assert (document["template"]["revision"], document["version"]) == (new, 2)
    assert document["blocks"][tag]["edited"] is False
    row = stored_row(jurisdiction_db, complete_hearing)
    assert (row.template_revision, row.edits) == (new, {})
    assert versions(jurisdiction_db)[-1].summary[0].startswith("Changed template")
    assert versions(jurisdiction_db)[-1].kind == "draft"

    kept = edit(judge, complete_hearing, tag, ["Mine."], 2)

    assert (kept.status_code, kept.json()["version"]) == (200, 3)
    assert kept.json()["template"]["revision"] == new


def test_a_reset_after_the_template_moved_is_the_same(judge, template, jurisdiction_db, complete_hearing, as_admin):
    tag = dictated_tag(template)
    edit(judge, complete_hearing, tag, ["Mine."], 1)
    status_tests._hearing_on_a_new_template_version(judge, template, jurisdiction_db, as_admin, complete_hearing)

    refused = reset(judge, complete_hearing, tag, 2)

    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "decision_changed")
    assert stored_row(jurisdiction_db, complete_hearing).edits != {}  # not reset


def test_a_request_that_would_write_nothing_does_not_follow_the_template_pin(
    judge, template, jurisdiction_db, complete_hearing, as_admin
):
    """A refusal or a no-op writes no version, though the hearing's template has moved (BD-decision-6-7)."""
    tag = dictated_tag(template)
    status_tests._hearing_on_a_new_template_version(judge, template, jurisdiction_db, as_admin, complete_hearing)
    before = [(v.number, v.kind) for v in versions(jurisdiction_db)]
    row = stored_row(jurisdiction_db, complete_hearing)

    question = edit(judge, complete_hearing, "Party1", ["Changed."], 1)
    unknown = edit(judge, complete_hearing, "NoSuchBox", ["Changed."], 1)
    same_words = edit(judge, complete_hearing, tag, [SAID, "Costs are reserved."], 1)
    nothing_to_reset = reset(judge, complete_hearing, tag, 1)
    reset_question = reset(judge, complete_hearing, "Party1", 1)

    for refused in (question, unknown, reset_question):
        assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "not_editable")
    assert (same_words.status_code, nothing_to_reset.status_code) == (200, 200)
    assert [(v.number, v.kind) for v in versions(jurisdiction_db)] == before
    after = stored_row(jurisdiction_db, complete_hearing)
    assert (after.template_revision, after.version, after.revision) == (row.template_revision, 1, 1)


def test_a_save_after_the_template_moved_is_409_not_404_when_the_old_template_is_gone(
    judge, template, jurisdiction_db, complete_hearing, as_admin, monkeypatch
):
    tag = dictated_tag(template)
    original, new = status_tests._hearing_on_a_new_template_version(
        judge, template, jurisdiction_db, as_admin, complete_hearing
    )
    real = decisions._template_of

    def old_one_is_gone(session, jurisdiction, user, template_id, revision):
        if revision == original:
            raise decisions.Refused(404, decisions.TEMPLATE_NOT_AVAILABLE, "gone")
        return real(session, jurisdiction, user, template_id, revision)

    monkeypatch.setattr(decisions, "_template_of", old_one_is_gone)

    refused = edit(judge, complete_hearing, tag, ["Mine."], 1)

    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "decision_changed")
    assert stored_row(jurisdiction_db, complete_hearing).template_revision == new


def test_an_edit_can_be_reset_when_its_template_cannot_be_loaded(
    judge, template, jurisdiction_db, complete_hearing, clock, monkeypatch
):
    """As ``set_status`` draft works without a template (BD-decision-5-6): the edit is removed without a rebuild."""
    tag = dictated_tag(template)
    version = edit(judge, complete_hearing, tag, ["Mine."], 1).json()["version"]
    label = get(judge, complete_hearing).json()["blocks"][tag]["label"]
    create(judge, complete_hearing)  # version 2 kept, so the reset is a version of its own
    clock.advance(1)

    def gone(*_args, **_kwargs):
        raise decisions.Refused(404, decisions.TEMPLATE_NOT_AVAILABLE, "gone")

    monkeypatch.setattr(decisions, "_template_of", gone)

    response = reset(judge, complete_hearing, tag, version)

    assert response.status_code == 200, response.text
    assert response.json()["version"] == version + 1
    row = stored_row(jurisdiction_db, complete_hearing)
    assert (row.edits, row.version) == ({}, 3)
    last = versions(jurisdiction_db)[-1]
    assert (last.number, last.kind, last.summary) == (3, "reset", [f"Reset “{label}” to the filled-in text"])
    assert last.snapshot["edits"] == {}
    # a box with no edit still needs its template: nothing to remove, nothing to say
    assert reset(judge, complete_hearing, tag, version + 1).status_code == 404


# --- the plain-words lines -------------------------------------------------------------------------------------------------------------------


def snapshot_of(
    *,
    blocks: dict | None = None,
    answers: dict | None = None,
    choices: dict | None = None,
    dictation: dict | None = None,
    edits: dict | None = None,
    template: dict | None = None,
    name: str = "Decision and reasons",
    number: int | None = 3,
) -> dict:
    default_blocks = {
        "Ref": {"label": "Case reference", "kind": "question"},
        "Issues": {"label": "Legal issues", "kind": "question"},
        "Evidence": {"label": "The evidence", "kind": "dictated"},
        "Background": {"label": "Background", "kind": "written"},
    }
    return {
        "document": {
            "blocks": blocks or default_blocks,
            "template": {"name": name, "version_number": number, "revision": "r"},
        },
        "template": template or {"revision": "r"},
        "answers": answers or {},
        "choices": choices or {},
        "dictation": dictation if dictation is not None else {},
        "edits": edits or {},
    }


def edit_of(*words: str) -> dict:
    return {"paragraphs": [{"text": w} for w in words]}


def test_summary_lines_name_each_kind_of_change_in_plain_words():
    before = snapshot_of(
        answers={"Issues": ["Asylum"], "Ref": "A/1"},
        dictation={"Evidence": {"words": 0, "sha256": "x"}},
        edits={"Background": edit_of("old")},
    )
    after = snapshot_of(
        answers={"Issues": ["Asylum Post-NABA", "Article 3 – Deliberate Harm"], "Ref": "A/1"},
        choices={"Issues": "Asylum Post-NABA, Article 3 – Deliberate Harm"},
        dictation={"Evidence": {"words": 64, "sha256": "y"}},
        edits={"Background": edit_of("new")},
    )

    assert decision_changes.summary_lines(before, after) == [
        "Changed the answer to “Legal issues”: Asylum Post-NABA, Article 3 – Deliberate Harm",
        "Dictated “The evidence” (64 words)",
        "Edited “Background”",
    ]


def test_an_answer_is_answered_the_first_time_and_changed_after_and_cleared_when_removed():
    empty, answered = snapshot_of(), snapshot_of(answers={"Issues": ["A"]}, choices={"Issues": "A"})
    changed = snapshot_of(answers={"Issues": ["B"]}, choices={"Issues": "B"})

    assert decision_changes.summary_lines(empty, answered) == ["Answered “Legal issues”: A"]
    assert decision_changes.summary_lines(answered, changed) == ["Changed the answer to “Legal issues”: B"]
    assert decision_changes.summary_lines(changed, empty) == ["Cleared the answer to “Legal issues”"]
    assert decision_changes.summary_lines(answered, answered) == []


def test_a_free_text_answer_never_puts_the_answer_in_the_line():
    before = snapshot_of(answers={"Ref": "SECRET-1"})
    after = snapshot_of(answers={"Ref": "SECRET-2"})
    first = snapshot_of(answers={"Ref": "SECRET-3"})

    lines = decision_changes.summary_lines(snapshot_of(), first) + decision_changes.summary_lines(before, after)

    assert lines == ["Answered “Case reference”", "Changed the answer to “Case reference”"]
    assert "SECRET" not in " ".join(lines)


def test_the_choices_of_a_version_name_what_was_offered_and_never_what_the_judge_typed_under_other():
    fields = [
        TemplateField(tag="One", label="One", type="dropdown", options=["Allowed", "Dismissed"], other=True),
        TemplateField(tag="Several", label="Several", type="multi_select", options=["A", "B"], other=True),
        TemplateField(tag="Listed", label="Listed", type="multi_select", content_list="law"),
        TemplateField(tag="Sure", label="Sure", type="yes_no"),
    ]
    law = ContentList(id="law", name="Law", parts=(), items=(Item("i1", "Asylum"), Item("i2", "Old", retired=True)))

    def choices(**values):
        blocks = {f.tag: SimpleNamespace(kind="question", state="filled") for f in fields}
        built = SimpleNamespace(
            fields=fields,
            document=SimpleNamespace(blocks=blocks),
            inputs=SimpleNamespace(values=values),
            lists={"law": law},
        )
        return decisions._choices_of(built)

    assert choices(One="Allowed", Several=["B", "A"], Listed=["i1", "i2"], Sure=False) == {
        "One": "Allowed",
        "Several": "B, A",
        "Listed": "Asylum, Old",
        "Sure": "No",
    }
    assert choices(One="SECRET words", Several=["A", " SECRET "]) == {
        "One": "an answer of your own",
        "Several": "A, an answer of your own",
    }
    assert choices(One=" ", Several=[]) == {}


def test_blank_and_missing_answers_are_the_same_and_a_no_is_an_answer():
    assert decision_changes.summary_lines(snapshot_of(answers={"Ref": "  "}), snapshot_of()) == []
    assert decision_changes.summary_lines(snapshot_of(answers={"Ref": ""}), snapshot_of(answers={"Ref": None})) == []
    no = snapshot_of(answers={"Ref": False}, choices={"Ref": "No"})
    assert decision_changes.summary_lines(snapshot_of(), no) == ["Answered “Case reference”: No"]


def test_dictation_lines_count_words_and_a_removed_dictation_is_cleared():
    none = snapshot_of(dictation={"Evidence": {"words": 0, "sha256": "e"}})
    one = snapshot_of(dictation={"Evidence": {"words": 1, "sha256": "o"}})
    many = snapshot_of(dictation={"Evidence": {"words": 64, "sha256": "m"}})

    assert decision_changes.summary_lines(none, one) == ["Dictated “The evidence” (1 word)"]
    assert decision_changes.summary_lines(one, many) == ["Dictated “The evidence” (64 words)"]
    assert decision_changes.summary_lines(many, none) == ["Cleared the dictation for “The evidence”"]
    assert decision_changes.summary_lines(many, many) == []


def test_an_edit_line_is_made_when_the_words_change_and_a_reset_line_when_the_edit_goes():
    plain = snapshot_of()
    edited = snapshot_of(edits={"Background": edit_of("one")})
    again = snapshot_of(edits={"Background": edit_of("one", "two")})

    assert decision_changes.summary_lines(plain, edited) == ["Edited “Background”"]
    assert decision_changes.summary_lines(edited, again) == ["Edited “Background”"]
    assert decision_changes.summary_lines(edited, edited) == []
    assert decision_changes.summary_lines(edited, plain) == ["Reset “Background”"]


def test_a_template_change_names_both_templates_or_both_versions():
    a = snapshot_of(template={"revision": "a"}, name="Decision and reasons", number=3)
    other = snapshot_of(template={"revision": "b"}, name="Tribunal decision", number=1)
    newer = snapshot_of(template={"revision": "c"}, name="Decision and reasons", number=4)
    nameless = snapshot_of(template={"revision": "d"}, name="Decision and reasons", number=None)

    assert decision_changes.summary_lines(a, other) == ["Changed template: Decision and reasons to Tribunal decision"]
    assert decision_changes.summary_lines(a, newer) == [
        "Changed template: version 3 to version 4 of “Decision and reasons”"
    ]
    assert decision_changes.summary_lines(a, nameless) == ["Changed template"]
    assert decision_changes.summary_lines(a, a) == []


def test_a_change_to_another_template_with_the_same_file_and_fields_is_a_template_change():
    """The revision is of the file and the fields alone, so the two templates share it."""
    one = snapshot_of(template={"id": "1", "revision": "same"}, name="Decision and reasons", number=1)
    two = snapshot_of(template={"id": "2", "revision": "same"}, name="Decision (copy)", number=1)

    assert decision_changes.summary_lines(one, two) == ["Changed template: Decision and reasons to Decision (copy)"]
    assert decision_changes.summary_lines(one, one) == []


def test_lines_follow_the_order_of_the_template_after_the_template_line():
    before = snapshot_of(template={"revision": "a"}, name="One")
    after = snapshot_of(
        template={"revision": "b"},
        name="Two",
        answers={"Issues": ["X"], "Ref": "1"},
        edits={"Background": edit_of("b")},
        dictation={"Evidence": {"words": 2, "sha256": "e"}},
    )
    before["dictation"] = {"Evidence": {"words": 0, "sha256": "z"}}

    assert decision_changes.summary_lines(before, after) == [
        "Changed template: One to Two",
        "Answered “Case reference”",
        "Answered “Legal issues”",
        "Dictated “The evidence” (2 words)",
        "Edited “Background”",
    ]


def test_a_box_that_has_gone_from_the_template_still_gets_its_line_and_a_missing_key_gives_none():
    gone = {"Background": {"label": "Background", "kind": "written"}}
    before = snapshot_of(blocks=gone, edits={"Background": edit_of("x")})
    after = snapshot_of(blocks={}, edits={})
    old_shape = {"document": {"blocks": gone}, "template": {"revision": "r"}}

    assert decision_changes.summary_lines(before, after) == ["Reset “Background”"]
    assert decision_changes.summary_lines(old_shape, snapshot_of(edits={"Background": edit_of("x")})) == []
    assert decision_changes.summary_lines(None, snapshot_of()) == []
    assert decision_changes.summary_lines({}, snapshot_of()) == []


def test_the_lines_of_a_saved_edit_say_what_else_changed_since_the_last_version(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    """DA-12: the lines are made by comparing snapshots, so an answer or a dictation changed on another tab shows in the next
    version's lines, in words, with the choice (a template option) but never the free text."""
    tag = dictated_tag(template)
    set_workspace(
        jurisdiction_db,
        complete_hearing,
        values={**VALUES, "Party1Title": "Respondent", "Party1": "SEEDEDNAME Jones"},
        said="Many more words were dictated here today.",
    )

    response = edit(judge, complete_hearing, "Jurisdiction", ["Edited."], 1)

    assert response.status_code == 200
    labels = {t: b["label"] for t, b in response.json()["blocks"].items()}
    lines = versions(jurisdiction_db)[-1].summary
    assert f"Changed the answer to “{labels['Party1Title']}”: Respondent" in lines
    assert f"Changed the answer to “{labels['Party1']}”" in lines
    assert f"Dictated “{labels[tag]}” (7 words)" in lines
    assert f"Edited “{labels['Jurisdiction']}”" in lines
    assert "SEEDEDNAME" not in " ".join(lines)


# --- nothing the judge wrote is kept in a log, an audit row or a line ----------------------------------------------------------------------------


SEEDED_EDIT = "SEEDEDEDIT the appellant said something"


def test_nothing_the_judge_wrote_is_in_the_logs_the_audit_rows_or_the_version_lines(
    judge, template, jurisdiction_db, complete_hearing, caplog, clock
):
    tag = dictated_tag(template)
    before = len(_all_audit(jurisdiction_db))

    with caplog.at_level(logging.DEBUG):
        version = edit(judge, complete_hearing, tag, [SEEDED_EDIT, "SEEDEDSECOND"], 1).json()["version"]
        clock.advance(100)
        edit(judge, complete_hearing, "Jurisdiction", ["SEEDEDWRITTEN"], version)
        edit(judge, complete_hearing, tag, [SEEDED_EDIT], 1)  # stale
        edit(judge, complete_hearing, tag, ["x" * 60_000], 3)  # too long
        reset(judge, complete_hearing, tag, 3)

    audit = json.dumps([[r.event_type, r.object_id, r.detail] for r in _all_audit(jurisdiction_db)], default=str)
    lines = json.dumps([v.summary for v in versions(jurisdiction_db)])
    for word in ("SEEDEDEDIT", "SEEDEDSECOND", "SEEDEDWRITTEN"):
        assert word not in caplog.text
        assert word not in audit
        assert word not in lines
    assert len(_all_audit(jurisdiction_db)) == before  # a save or a reset writes no audit row
    assert decision_audit(jurisdiction_db) == []


def test_the_edit_is_in_the_version_snapshot_so_a_version_can_be_shown_and_restored(
    judge, template, jurisdiction_db, complete_hearing
):
    tag = dictated_tag(template)
    edit(judge, complete_hearing, tag, ["Mine."], 1)

    snapshot = versions(jurisdiction_db)[-1].snapshot

    assert [p["text"] for p in snapshot["edits"][tag]["paragraphs"]] == ["Mine."]
    assert texts(snapshot["document"], tag) == ["Mine."]
    assert snapshot["template"]["sha256"]
    assert snapshot["word_counts"][tag] == 1
    assert snapshot["dictation"][tag]["words"] == 3  # "The claim succeeds.": the dictation, not the edit


# --- the gates ------------------------------------------------------------------------------------------------------------------------------------------


def test_with_the_flag_off_or_in_a_simulated_production_the_edit_routes_are_404_and_write_nothing(
    judge, template, jurisdiction_db, fresh_hearing, monkeypatch
):
    tag = dictated_tag(template)
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("DECISION_TAB", "false")
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()
    off = [edit(judge, fresh_hearing, tag, ["Mine."], None), reset(judge, fresh_hearing, tag)]
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("DECISION_TAB", "true")
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("HEARING_RETENTION_AGREED", "false")
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()
    production = [edit(judge, fresh_hearing, tag, ["Mine."], None), reset(judge, fresh_hearing, tag)]

    for refused in (*off, *production):
        assert (refused.status_code, refused.json()["detail"]["code"]) == (404, "decision_tab_off")
    assert rows(jurisdiction_db) == (0, 0)
    assert is_durable(jurisdiction_db, fresh_hearing) is False

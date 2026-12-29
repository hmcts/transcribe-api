"""DIAAT-549b, D3: the one status function (domain/hearing_status.py) and its documented mapping.

Every combination of inputs gets exactly one of the seven statuses; Issued always wins; a failed day beats
everything else but Issued; the prototype's cases come out as the prototype shows them; and
docs/hearing-status.md names every job status and every progress stage.
"""

from __future__ import annotations

import itertools
import json
import re
from pathlib import Path
from typing import get_args
from uuid import uuid4

import pytest
from sqlmodel import Session, select

from tests.unit.recording.unit.async_upload_helpers import USER_ID, add_job, new_engine
from transcribe_api.domain import hearing_status
from transcribe_api.domain.hearing_status import (
    STATUS_LABELS,
    STATUSES,
    DecisionState,
    DictationState,
    Status,
    StatusInputs,
    inputs_of,
    status_of,
)
from transcribe_api.domain.job_progress import Stage
from transcribe_api.domain.models_dictation import Tag, Transcription, TranscriptionTagAssociation
from transcribe_api.domain.models_recording import Hearing, JobStatus, SpeechBatchJob

DOC = Path(__file__).resolve().parents[2] / "docs" / "hearing-status.md"
CHECKLIST = DOC.parent / "release-checklist-diaat-547.md"
IAC = uuid4()

# Recording shapes: the day states of a hearing, as (complete, failed, processing).
RECORDINGS = {
    "none": (0, 0, 0),
    "1 complete": (1, 0, 0),
    "1 failed": (0, 1, 0),
    "1 processing": (0, 0, 1),
    "2 complete": (2, 0, 0),
    "complete + failed": (1, 1, 0),
    "complete + processing": (1, 0, 1),
    "failed + processing": (0, 1, 1),
}
PASSAGES = (None, 0, 6)
DECISIONS: tuple[DecisionState, ...] = get_args(DecisionState)
DICTATIONS: tuple[DictationState, ...] = get_args(DictationState)


def _inputs(recording: str = "none", **fields) -> StatusInputs:
    complete, failed, processing = RECORDINGS[recording]
    return StatusInputs(
        days_total=complete + failed + processing,
        days_complete=complete,
        days_failed=failed,
        days_processing=processing,
        **fields,
    )


ALL_COMBINATIONS = [
    (recording, passages, decision, dictation, content)
    for recording, passages, decision, dictation, content in itertools.product(
        RECORDINGS, PASSAGES, DECISIONS, DICTATIONS, (False, True)
    )
]


def _status(combination) -> Status:
    recording, passages, decision, dictation, content = combination
    return status_of(
        _inputs(
            recording,
            passages_to_check=passages,
            decision_state=decision,
            dictation=dictation,
            workspace_has_content=content,
        )
    )


# The vocabulary.


def test_the_seven_statuses_and_their_labels():
    assert STATUSES == ("draft", "transcribing", "review", "drafting", "ready", "issued", "attention")
    assert STATUS_LABELS == {
        "draft": "Draft",
        "transcribing": "Transcribing",
        "review": "Needs review",
        "drafting": "Drafting decision",
        "ready": "Ready to issue",
        "issued": "Issued",
        "attention": "Needs attention",
    }


def test_every_status_the_rule_returns_has_a_label():
    assert STATUS_LABELS[status_of(_inputs("1 failed"))] == "Needs attention"
    assert STATUS_LABELS[status_of(StatusInputs())] == "Draft"


def test_the_module_keeps_no_second_status_type_and_its_docstring_names_its_caller():
    assert not hasattr(hearing_status, "StatusView")
    assert not hasattr(hearing_status, "status_view")
    assert "Nothing calls it" not in (hearing_status.__doc__ or "")
    assert "hearing_summary" in (hearing_status.__doc__ or "")


# The whole truth table.


def test_the_table_covers_every_shape_and_there_are_576_combinations():
    assert len(ALL_COMBINATIONS) == 8 * 3 * 4 * 3 * 2 == 576


@pytest.mark.parametrize("combination", ALL_COMBINATIONS, ids=lambda c: "|".join(map(str, c)))
def test_every_combination_has_exactly_one_of_the_seven(combination):
    status = _status(combination)
    assert status in STATUSES
    assert STATUS_LABELS[status]


@pytest.mark.parametrize("combination", ALL_COMBINATIONS, ids=lambda c: "|".join(map(str, c)))
def test_precedence_holds_for_every_combination(combination):
    recording, passages, decision, dictation, content = combination
    status = _status(combination)
    complete, failed, processing = RECORDINGS[recording]
    issued = decision == "issued" or (decision == "none" and dictation == "done")

    if issued:
        assert status == "issued"
    elif failed:
        assert status == "attention"  # a failed day beats everything but Issued
    elif decision == "ready":
        assert status == "ready"
    elif decision == "draft" or (decision == "none" and (dictation == "submitted" or content)):
        assert status == "drafting"
    elif complete and not processing and passages:
        assert status == "review"
    elif processing:
        assert status == "transcribing"
    else:
        assert status == "draft"


def test_issued_always_wins_and_a_failed_day_beats_everything_else():
    issuing = [c for c in ALL_COMBINATIONS if c[2] == "issued"]
    assert issuing and all(_status(c) == "issued" for c in issuing)
    failing = [
        c
        for c in ALL_COMBINATIONS
        if RECORDINGS[c[0]][1] > 0 and c[2] != "issued" and not (c[2] == "none" and c[3] == "done")
    ]
    assert failing and all(_status(c) == "attention" for c in failing)


def test_every_status_is_reachable():
    assert {_status(c) for c in ALL_COMBINATIONS} == set(STATUSES)


# The precedence, one pair at a time.


def test_a_stored_decision_wins_over_the_live_done_tag():
    assert status_of(StatusInputs(dictation="done")) == "issued"
    assert status_of(StatusInputs(dictation="done", decision_state="draft")) == "drafting"  # reopened
    assert status_of(StatusInputs(dictation="done", decision_state="ready")) == "ready"
    assert status_of(StatusInputs(dictation="submitted", decision_state="issued")) == "issued"


def test_an_old_failed_day_never_hides_an_issued_decision():
    assert status_of(_inputs("complete + failed", decision_state="issued")) == "issued"
    assert status_of(_inputs("1 failed", dictation="done")) == "issued"


def test_a_failed_day_beats_transcribing_ready_and_drafting():
    assert status_of(_inputs("failed + processing")) == "attention"
    assert status_of(_inputs("complete + failed", decision_state="ready")) == "attention"
    assert status_of(_inputs("complete + failed", decision_state="draft", passages_to_check=6)) == "attention"
    assert status_of(_inputs("1 failed", workspace_has_content=True)) == "attention"


def test_ready_is_an_explicit_decision_state_and_never_inferred():
    assert status_of(_inputs("1 complete", passages_to_check=0)) == "draft"
    assert status_of(_inputs("1 complete", passages_to_check=0, workspace_has_content=True)) == "drafting"
    assert status_of(_inputs("1 complete", passages_to_check=0, decision_state="ready")) == "ready"
    assert status_of(_inputs("1 processing", decision_state="ready")) == "ready"


def test_drafting_beats_needs_review_and_transcribing():
    assert status_of(_inputs("1 complete", passages_to_check=6, decision_state="draft")) == "drafting"
    assert status_of(_inputs("complete + processing", dictation="submitted")) == "drafting"
    assert status_of(_inputs("1 processing", workspace_has_content=True)) == "drafting"


def test_a_stored_decision_ignores_the_workspace_and_the_dictation():
    # With a stored decision "none" is the only state that looks at them: a stored draft or ready one decides alone.
    assert status_of(StatusInputs(decision_state="ready", dictation="submitted", workspace_has_content=True)) == "ready"


# Draft, Transcribing and Needs review.


def test_needs_review_needs_every_day_complete_and_a_count_above_zero():
    assert status_of(_inputs("1 complete", passages_to_check=21)) == "review"
    assert status_of(_inputs("2 complete", passages_to_check=1)) == "review"
    assert status_of(_inputs("complete + processing", passages_to_check=6)) == "transcribing"
    assert status_of(_inputs("1 complete", passages_to_check=0)) == "draft"
    assert status_of(StatusInputs(days_total=0, passages_to_check=6)) == "draft"


def test_an_unknown_count_is_never_needs_review():
    assert status_of(_inputs("1 complete", passages_to_check=None)) == "draft"
    assert status_of(_inputs("2 complete", passages_to_check=None)) == "draft"


def test_a_completed_recording_with_no_decision_and_nothing_to_check_is_draft():
    assert status_of(_inputs("1 complete", passages_to_check=0)) == "draft"  # D3 Phase 1


def test_a_hearing_with_no_recording_and_no_work_is_draft():
    assert status_of(StatusInputs()) == "draft"
    assert status_of(_inputs("none", passages_to_check=0)) == "draft"


def test_any_processing_day_is_transcribing_when_nothing_ranks_above():
    assert status_of(_inputs("1 processing")) == "transcribing"
    assert status_of(_inputs("complete + processing", passages_to_check=0)) == "transcribing"


# The prototype's cases (P:1062, P:1079, P:1095).


def test_the_prototype_cases():
    # A ready recording of two days with 6 passages and a draft decision: Drafting decision.
    assert status_of(_inputs("2 complete", passages_to_check=6, decision_state="draft")) == "drafting"
    # 21 passages to check and no decision: Needs review.
    assert status_of(_inputs("1 complete", passages_to_check=21)) == "review"
    # No recording, with notes and no decision: Drafting decision; without notes: Draft.
    assert status_of(_inputs("none", workspace_has_content=True)) == "drafting"
    assert status_of(_inputs("none")) == "draft"
    # No recording and a draft decision (the Cardiff row): Drafting decision.
    assert status_of(_inputs("none", decision_state="draft")) == "drafting"
    # dc-00077: a failed recording with 230 words of notes and no decision: Needs attention.
    assert status_of(_inputs("1 failed", workspace_has_content=True)) == "attention"
    # A failed recording and nothing else: Needs attention.
    assert status_of(_inputs("1 failed")) == "attention"


# The inputs from the data.


def test_inputs_of_counts_the_days_from_the_one_day_state_function():
    jobs = [SpeechBatchJob(audio_url="", status=status) for status in JobStatus]
    inputs = inputs_of(jobs, passages_to_check=3)
    assert (inputs.days_total, inputs.days_complete, inputs.days_failed, inputs.days_processing) == (5, 1, 1, 3)
    assert inputs.passages_to_check == 3
    by_state = inputs_of(["processing", "processing", "processing", "complete", "failed"], passages_to_check=3)
    assert by_state == inputs
    assert inputs_of(list(JobStatus), passages_to_check=3) == inputs  # job statuses work as well as jobs
    assert inputs_of([]) == StatusInputs()


@pytest.mark.parametrize(
    ("job_status", "expected"),
    [
        (JobStatus.PENDING, "transcribing"),
        (JobStatus.SUBMITTED, "transcribing"),
        (JobStatus.RUNNING, "transcribing"),
        (JobStatus.SUCCEEDED, "draft"),
        (JobStatus.FAILED, "attention"),
    ],
)
def test_every_job_status_has_a_status_for_a_one_day_hearing(job_status, expected):
    assert status_of(inputs_of([job_status], passages_to_check=0)) == expected


def test_a_succeeded_day_with_passages_to_check_is_needs_review():
    assert status_of(inputs_of([JobStatus.SUCCEEDED], passages_to_check=2)) == "review"


# The documented mapping.


def _doc() -> str:
    return DOC.read_text(encoding="utf-8")


def test_the_doc_names_every_job_status():
    doc = _doc()
    missing = [status.value for status in JobStatus if f"`{status.value}`" not in doc]
    assert not missing, f"docs/hearing-status.md does not list the job status {missing}"


def test_the_doc_names_every_progress_stage():
    doc = _doc()
    missing = [stage for stage in get_args(Stage) if f"`{stage}`" not in doc]
    assert not missing, f"docs/hearing-status.md does not list the progress stage {missing}"


def test_the_doc_names_every_status_key_and_label():
    doc = _doc()
    for key, label in STATUS_LABELS.items():
        assert f"| `{key}` | {label} |" in doc


def test_the_doc_covers_the_roll_up_and_the_done_tag_and_the_retired_words():
    doc = _doc()
    for word in ("processing", "completed", "failed", "partial"):
        assert f"`{word}`" in doc
    assert "`Done` tag" in doc
    assert "statusLabel" in doc
    assert "TODO(owner)" in doc  # the sign-off is a person's, not written here


# The report.


@pytest.fixture
def engine(tmp_path):
    engine = new_engine(tmp_path / "status.db")
    yield engine
    engine.dispose()


def _day(engine, hearing_id, status: JobStatus) -> None:
    add_job(engine, hearing_id=hearing_id, status=status, source_blob_path=None, jurisdiction_id=IAC)


def _dictation(engine, *tags: str) -> None:
    with Session(engine) as session:
        transcription = Transcription(user_id=USER_ID, jurisdiction_id=None, title="Decision: A")
        session.add(transcription)
        session.flush()
        for name in tags:
            tag = session.exec(select(Tag).where(Tag.name == name)).first() or Tag(name=name)
            session.add(tag)
            session.flush()
            session.add(TranscriptionTagAssociation(transcription_id=transcription.id, tag_id=tag.id))
        session.commit()


def _snapshot(engine) -> list:
    with Session(engine) as session:
        return [
            session.exec(select(table)).all()
            for table in (SpeechBatchJob, Hearing, Transcription, Tag, TranscriptionTagAssociation)
        ]


def _populate(engine) -> None:
    two_days, failing, empty = uuid4(), uuid4(), uuid4()
    _day(engine, two_days, JobStatus.SUCCEEDED)
    _day(engine, two_days, JobStatus.RUNNING)  # Transcribing
    _day(engine, failing, JobStatus.SUCCEEDED)
    _day(engine, failing, JobStatus.FAILED)  # Needs attention
    _day(engine, None, JobStatus.PENDING)  # a job from before hearings: a one-day Transcribing hearing
    _day(engine, None, JobStatus.SUCCEEDED)  # Draft (no count known)
    with Session(engine) as session:
        session.add(Hearing(id=empty, user_id=USER_ID, jurisdiction_id=IAC, metadata_={}))  # no day yet: Draft
        session.commit()
    _dictation(engine)  # submitted: Drafting decision
    _dictation(engine, "Done")  # Issued
    _dictation(engine, "dONE", "Other")  # Issued, tag compared case-insensitively
    _dictation(engine, "Other")  # Drafting decision


def test_the_report_counts_per_status_and_writes_nothing(engine):
    _populate(engine)
    before = _snapshot(engine)

    with Session(engine) as session:
        report = hearing_status.status_report(session)

    assert report.hearings == {
        "draft": 2,
        "transcribing": 2,
        "review": 0,
        "drafting": 0,
        "ready": 0,
        "issued": 0,
        "attention": 1,
    }
    assert report.dictations == {
        "draft": 0,
        "transcribing": 0,
        "review": 0,
        "drafting": 2,
        "ready": 0,
        "issued": 2,
        "attention": 0,
    }
    assert report.total["drafting"] == 2 and report.total["issued"] == 2 and report.total["draft"] == 2
    assert sum(report.total.values()) == 9
    assert report.blank == 0
    assert _snapshot(engine) == before


def test_the_report_is_empty_on_an_empty_database(engine):
    with Session(engine) as session:
        report = hearing_status.status_report(session)
    assert set(report.total) == set(STATUSES)
    assert sum(report.total.values()) == 0


def test_the_command_prints_text_and_json(engine):
    _populate(engine)
    with Session(engine) as session:
        text = hearing_status.run(["report"], session)
        as_json = json.loads(hearing_status.run(["report", "--json"], session))

    assert "read-only; nothing was written" in text
    for label in STATUS_LABELS.values():
        assert label in text
    assert "Items with a blank or unknown status: 0" in text
    assert as_json["blank"] == 0
    assert as_json["total"]["attention"] == 1
    assert sum(as_json["total"].values()) == 9


def test_the_command_needs_a_command(engine):
    with Session(engine) as session, pytest.raises(SystemExit):
        hearing_status.run([], session)


def test_the_report_never_names_a_case(engine):
    _day(engine, uuid4(), JobStatus.SUCCEEDED)
    with Session(engine) as session:
        report = hearing_status.status_report(session)
    assert set(report.__dict__) == {"hearings", "dictations", "total", "blank"}


def test_the_doc_names_tickets_not_build_unit_numbers():
    found = sorted(set(re.findall(r"backend-\d+", _doc())))
    assert not found, f"docs/hearing-status.md names build units {found}; name the ticket (DIAAT-5xx) instead"


def test_the_doc_and_the_webs_mapping_point_at_each_other_and_the_owner_is_a_todo():
    doc = _doc()
    assert "docs/hearing-status-mapping.md" in doc
    assert "TODO(owner)" in doc
    for stale in ("has no link to a hearing yet", "are not in the data yet"):
        assert stale not in doc, f"docs/hearing-status.md still says {stale!r}"


def test_the_release_checklist_has_the_warm_command_the_migration_order_and_the_flags_that_stay_off():
    text = CHECKLIST.read_text(encoding="utf-8")
    assert "python -m transcribe_api.domain.review_counts warm" in text
    assert "0028 to 0032" in text and "before the new pods" in text
    assert "`hearing_records` stays off" in text and "`backend-18`" in text
    assert "`union_roles` stays off" in text and "security" in text
    assert "release-checklist-diaat-547.md" in (DOC.parents[1] / "README.md").read_text(encoding="utf-8")

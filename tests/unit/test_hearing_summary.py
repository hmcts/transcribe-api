"""DIAAT-549b, DIAAT-548, DIAAT-552, DIAAT-556, D29: ``GET /api/hearing-summary``, through the real application on SQLite.

One list of the caller's hearings and dictations, as separate rows (D20), each with its recording, notes, decision and
its one status. Every branch of the mapping (Appendix A of the spec, ``docs/hearing-status.md``) is one test through the
real route; then the page (pagination, filters, sorts), isolation (only the caller's own rows), the dictation switch
(R4), the query count (it does not grow with the page), that no transcript and no workspace body is read for a row, that
a dictation is a row only if the live list shows it (one rule), the cold cache, the sign-off report and the latency
target. Every transcript is made up.
"""

from __future__ import annotations

import dataclasses
import json
import statistics
import time
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.exc import InvalidRequestError
from sqlmodel import Session, select

from tests.unit.jurisdiction_fixtures import IAC_JURISDICTION_ID
from tests.unit.recording.blob_stores import install_memory_blob_storage
from tests.unit.recording.unit.async_upload_helpers import USER_ID, add_job, new_engine
from transcribe_api.domain import audit, audit_recording, hearing_summary, interface_dictation, review_counts
from transcribe_api.domain.auth import dependencies_dictation, dependencies_recording
from transcribe_api.domain.auth.app_token import Context
from transcribe_api.domain.auth.auth_models_dictation import AuthenticatedUser as DictationUser
from transcribe_api.domain.auth.auth_models_recording import AuthenticatedUser as RecordingUser
from transcribe_api.domain.hearing_status import STATUS_LABELS, STATUSES
from transcribe_api.domain.models_dictation import (
    Jurisdiction,
    JurisdictionTemplate,
    MinuteVersion,
    Tag,
    Transcription,
    TranscriptionJob,
    TranscriptionTagAssociation,
)
from transcribe_api.domain.models_recording import (
    Hearing,
    HearingWorkspace,
    JobStatus,
    SpeechBatchJob,
    TranscriptionJobPart,
    User,
)
from transcribe_api.runtime import settings_dictation
from transcribe_api.runtime.db_recording import get_session

OTHER_USER = UUID("00000000-0000-4000-8000-0000000000b2")
OTHER_JURISDICTION = UUID("00000000-0000-4000-8000-0000000000c3")
NOW = datetime.now(UTC).replace(microsecond=0)


def _now() -> datetime:
    """The time at the call. ``NOW`` is the time the module was imported, which in a long run (the whole
    suite is about twenty minutes) is long before the test: a submission made "a minute ago" against it is
    older than the five minutes after which the dictation list shows it, and the tests of the young ones fail."""
    return datetime.now(UTC).replace(microsecond=0)


URL = "/api/hearing-summary"


# --- the application, a database and what is in it ---------------------------------------------------------------


@pytest.fixture
def engine(tmp_path):
    engine = new_engine(tmp_path / "hearing-summary.db")
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def _settings():
    settings_dictation.get_settings.cache_clear()
    yield
    settings_dictation.get_settings.cache_clear()


@pytest.fixture
def app(engine, monkeypatch):
    from transcribe_api.api import routes_hearing_records
    from transcribe_api.api.app import create_app
    from transcribe_api.api.routes_recording import limiter
    from transcribe_api.runtime import db_connection

    install_memory_blob_storage(monkeypatch)
    limiter.reset()
    monkeypatch.setattr(audit, "get_engine", lambda: engine)
    monkeypatch.setattr(audit_recording, "_insert", lambda rows: None)
    monkeypatch.setattr(routes_hearing_records, "get_engine", lambda: engine)
    monkeypatch.setattr(db_connection, "get_engine", lambda: engine)
    monkeypatch.setattr(interface_dictation, "engine", engine)

    def session():
        with Session(engine) as s:
            yield s

    application = create_app()
    application.dependency_overrides[get_session] = session
    _act_as(application)
    return application


def _act_as(application, role: str = "Judge") -> None:
    db_user = User(id=USER_ID, azure_user_id=f"oid-{USER_ID}", email="judge@example.test", role=role, name="Ivy Judge")
    ctx = Context("IAC", role)
    application.dependency_overrides[dependencies_dictation.get_current_user] = lambda: DictationUser(
        db_user=db_user, ctx=ctx
    )
    application.dependency_overrides[dependencies_recording.get_current_user] = lambda: RecordingUser(
        db_user=db_user, ctx=ctx
    )


@pytest.fixture
def client(app) -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


def _dictation_off(monkeypatch) -> None:
    monkeypatch.setenv("DICTATION_ENABLED", "false")
    settings_dictation.get_settings.cache_clear()


def _recordings_off(monkeypatch) -> None:
    """The IAC without ``hearing_recordings``: the switch that makes the recording area (/api/v1) answer 404."""
    from tests.unit.jurisdiction_fixtures import iac_membership
    from transcribe_api.domain import jurisdictions
    from transcribe_api.domain.jurisdictions import JurisdictionFeatures, JurisdictionSettings

    def membership(code, role):
        if code != "IAC":
            return None
        on = iac_membership(role)
        settings = JurisdictionSettings(
            template="iac_decision", features=JurisdictionFeatures(hearing_recordings=False)
        )
        return dataclasses.replace(on, settings=settings)

    monkeypatch.setattr(jurisdictions, "_load_membership", membership)


def _iac_row(engine, *, recordings: bool = True) -> None:
    """The IAC's row, which the report reads the ``hearing_recordings`` switch from."""
    with Session(engine) as session:
        session.add(
            Jurisdiction(
                id=IAC_JURISDICTION_ID,
                code="IAC",
                name="IAC",
                settings={"features": {"hearing_recordings": recordings}},
            )
        )
        session.commit()


def _get(client, **params) -> dict:
    response = client.get(URL, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _by_id(body: dict) -> dict:
    return {item["id"]: item for item in body["items"]}


def _hearing(
    engine,
    *,
    user_id: UUID = USER_ID,
    jurisdiction_id: UUID = IAC_JURISDICTION_ID,
    reference: str | None = "PA/01234/2026",
    created: datetime | None = None,
    activity: datetime | None = None,
    **columns,
) -> UUID:
    created = created or NOW - timedelta(days=3)
    metadata = {"case_reference": reference} if reference else {}
    hearing = Hearing(
        user_id=user_id,
        jurisdiction_id=jurisdiction_id,
        metadata_=metadata,
        created_datetime=created,
        updated_datetime=created,
        last_activity_at=activity or created,
        **columns,
    )
    with Session(engine) as session:
        session.add(hearing)
        session.commit()
        return hearing.id


def _day(
    engine,
    hearing_id: UUID | None,
    status: JobStatus = JobStatus.SUCCEEDED,
    *,
    low: int = 2,
    high: int = 1,
    user_id: UUID = USER_ID,
    jurisdiction_id: UUID = IAC_JURISDICTION_ID,
    **fields,
) -> SpeechBatchJob:
    """One recording day. A succeeded one has a transcript of ``low`` passages to check and ``high`` that are fine."""
    if status == JobStatus.SUCCEEDED and "dialogue_entries" not in fields:
        fields["dialogue_entries"] = [
            {
                "id": f"seg_{uuid4().hex}",
                "speaker": "Judge",
                "text": f"passage {n}",
                "start_time": n * 3.0,
                "end_time": n * 3.0 + 2,
                "confidence": 0.4 if n < low else 0.95,
            }
            for n in range(low + high)
        ]
    fields.setdefault("created_datetime", NOW - timedelta(days=3))
    fields.setdefault("updated_datetime", fields["created_datetime"])
    fields.setdefault("source_blob_path", None)
    return add_job(
        engine,
        hearing_id=hearing_id,
        status=status,
        user_id=user_id,
        jurisdiction_id=jurisdiction_id,
        **fields,
    )


def _dictation(
    engine,
    *,
    user_id: UUID = USER_ID,
    jurisdiction_id: UUID | None = IAC_JURISDICTION_ID,
    hearing_id: UUID | None = None,
    created: datetime | None = None,
    title: str | None = "Decision: PA/01234/2026",
    tags: tuple[str, ...] = (),
    reference_key: str | None = None,
) -> UUID:
    created = created or NOW - timedelta(days=2)
    row = Transcription(
        user_id=user_id,
        jurisdiction_id=jurisdiction_id,
        title=title,
        hearing_id=hearing_id,
        reference_key=reference_key,
        created_datetime=created,
        updated_datetime=created,
    )
    with Session(engine) as session:
        session.add(row)
        session.flush()
        for name in tags:
            tag = session.exec(select(Tag).where(Tag.name == name)).first() or Tag(name=name)
            session.add(tag)
            session.flush()
            session.add(TranscriptionTagAssociation(transcription_id=row.id, tag_id=tag.id))
        session.commit()
        return row.id


def _warm(engine) -> None:
    """The cache of passage counts a judge's earlier visits would have filled."""
    with Session(engine) as session:
        review_counts.warm(session, announcements=False)


def _workspace(engine, hearing_id: UUID, *, words: int = 0, sections: int = 0, has_content: bool = False) -> None:
    with Session(engine) as session:
        session.add(
            HearingWorkspace(
                hearing_id=hearing_id,
                transcript={"s": [{"text": "x " * words}]} if words else {},
                form_data={},
                revision=0,
                notes_words=words,
                notes_sections=sections,
                has_content=has_content,
                updated_by=USER_ID,
            )
        )
        session.commit()


def _template(engine, name: str = "Judgment") -> UUID:
    row = JurisdictionTemplate(
        jurisdiction_id=IAC_JURISDICTION_ID,
        name=name,
        file_name="template.docx",
        content=b"x",
        sha256="a" * 64,
        boxes=[],
        fields=[],
        stage="live",
        enabled=True,
    )
    with Session(engine) as session:
        session.add(row)
        session.commit()
        return row.id


# --- the mapping: one hearing of each shape, through the real route ----------------------------------------------


def test_a_one_day_complete_hearing_needs_review_when_it_has_passages_to_check(client, engine):
    hearing_id = _hearing(engine)
    day = _day(engine, hearing_id, low=3, high=2, audio_duration_seconds=1800.0)
    _warm(engine)

    body = _get(client)

    assert body["total"] == 1 and body["limit"] == 20 and body["offset"] == 0
    (item,) = body["items"]
    assert item["id"] == str(hearing_id) and item["kind"] == "hearing"
    assert item["case_reference"] == "PA/01234/2026"
    assert item["status"] == "review" and item["status_label"] == "Needs review"
    assert item["recording"] == {
        "state": "ready",
        "days": 1,
        "days_complete": 1,
        "days_failed": 0,
        "days_processing": 0,
        "failed_day_ids": [],
        "progress_percent": None,
        "duration_seconds": 1800.0,
        "passages_to_check": 3,
    }
    assert item["notes"] is None and item["dictation_ids"] == []
    assert item["decision"] == {"state": "none", "missing": None, "source": None, "has_issued_version": False}
    assert item["template"] is None
    assert day.id  # the day is not a row of its own


def test_a_complete_hearing_with_nothing_to_check_is_a_draft(client, engine):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, low=0, high=4)
    _warm(engine)

    (item,) = _get(client)["items"]

    assert (item["status"], item["status_label"]) == ("draft", "Draft")
    assert item["recording"]["passages_to_check"] == 0 and item["recording"]["state"] == "ready"


def test_a_multi_day_complete_hearing_adds_the_passages_of_its_days(client, engine):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, low=2, hearing_date=date(2026, 11, 2), audio_duration_seconds=600.0)
    _day(engine, hearing_id, low=1, hearing_date=date(2026, 11, 3), audio_duration_seconds=900.0)
    _warm(engine)

    (item,) = _get(client)["items"]

    assert item["recording"]["days"] == 2 and item["recording"]["days_complete"] == 2
    assert item["recording"]["passages_to_check"] == 3 and item["recording"]["duration_seconds"] == 1500.0
    assert item["recording"]["state"] == "ready" and item["status"] == "review"


def test_a_complete_hearing_with_a_failed_day_needs_attention_and_names_the_failed_day(client, engine):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, hearing_date=date(2026, 11, 2))
    failed = _day(engine, hearing_id, JobStatus.FAILED, hearing_date=date(2026, 11, 3))
    _warm(engine)

    (item,) = _get(client)["items"]

    assert item["status"] == "attention" and item["status_label"] == "Needs attention"
    assert item["recording"]["state"] == "partial"
    assert item["recording"]["days_failed"] == 1 and item["recording"]["days_complete"] == 1
    assert item["recording"]["failed_day_ids"] == [str(failed.id)]


def test_a_failed_day_beside_a_processing_one_is_attention_not_transcribing(client, engine):
    """The live roll-up says ``processing`` here; D3 puts a current failure first, and the failed day stays visible."""
    hearing_id = _hearing(engine)
    failed = _day(engine, hearing_id, JobStatus.FAILED, hearing_date=date(2026, 11, 2))
    _day(engine, hearing_id, JobStatus.RUNNING, hearing_date=date(2026, 11, 3))

    (item,) = _get(client)["items"]

    assert item["status"] == "attention"
    assert item["recording"]["state"] == "partial"
    assert item["recording"]["days_failed"] == 1 and item["recording"]["days_processing"] == 1
    assert item["recording"]["failed_day_ids"] == [str(failed.id)]


def test_a_hearing_whose_every_day_failed_has_the_state_failed(client, engine):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, JobStatus.FAILED)

    (item,) = _get(client)["items"]

    assert (item["recording"]["state"], item["status"]) == ("failed", "attention")


def test_a_processing_hearing_is_transcribing_and_says_how_far_it_has_got(client, engine):
    hearing_id = _hearing(engine)
    running = _day(engine, hearing_id, JobStatus.RUNNING, source_blob_path="uploads/x.wav")
    _day(engine, hearing_id, JobStatus.SUCCEEDED, hearing_date=date(2026, 11, 3))
    with Session(engine) as session:
        for index, status in (
            (1, JobStatus.SUCCEEDED),
            (2, JobStatus.RUNNING),
            (3, JobStatus.RUNNING),
            (4, JobStatus.PENDING),
        ):
            session.add(
                TranscriptionJobPart(
                    job_id=running.id,
                    part_index=index,
                    part_count=4,
                    offset_seconds=0.0,
                    duration_seconds=10.0,
                    cut_kind="start",
                    status=status.value,
                )
            )
        session.commit()

    (item,) = _get(client)["items"]

    assert item["status"] == "transcribing" and item["recording"]["state"] == "processing"
    assert item["recording"]["days_processing"] == 1 and item["recording"]["days_complete"] == 1
    assert item["recording"]["progress_percent"] == 25  # one of four parts of the day still going
    # Summed over the complete days (Appendix A): the day that is still going has none yet, and the status says why
    # this is not Needs review.
    assert item["recording"]["passages_to_check"] == 2


def test_a_job_from_before_hearings_is_a_one_day_hearing_with_the_jobs_id(client, engine):
    job = _day(engine, None, JobStatus.RUNNING, metadata_={"case_reference": "HU/00001/2026"})

    body = _get(client)

    (item,) = body["items"]
    assert item["id"] == str(job.id) and item["kind"] == "hearing" and body["total"] == 1
    assert item["case_reference"] == "HU/00001/2026" and item["status"] == "transcribing"
    assert item["recording"]["days"] == 1 and item["template"] is None


def test_a_job_from_before_hearings_that_has_since_been_stored_is_one_row(client, engine):
    job = _day(engine, None)
    with Session(engine) as session:
        session.add(
            Hearing(
                id=job.id, user_id=USER_ID, jurisdiction_id=IAC_JURISDICTION_ID, metadata_={"case_reference": "A/1"}
            )
        )
        stored = session.get(SpeechBatchJob, job.id)
        stored.hearing_id = job.id
        session.add(stored)
        session.commit()

    body = _get(client)

    assert [item["id"] for item in body["items"]] == [str(job.id)] and body["total"] == 1


def test_a_durable_hearing_with_no_day_is_a_draft_with_its_template_and_date(client, engine):
    template_id = _template(engine, "Judgment")
    hearing_id = _hearing(engine, durable=True, hearing_date=date(2026, 12, 1), template_id=template_id)

    (item,) = _get(client)["items"]

    assert item["id"] == str(hearing_id) and item["status"] == "draft"
    assert item["recording"]["state"] == "none" and item["recording"]["days"] == 0
    assert item["hearing_date"] == "2026-12-01"
    assert item["template"] == {"id": str(template_id), "name": "Judgment"}


def test_a_hearing_with_a_date_of_its_own_and_one_without(client, engine):
    own = _hearing(engine, hearing_date=date(2026, 12, 1), reference="own date")
    without = _hearing(engine, reference="no date")
    _day(engine, without, hearing_date=date(2026, 11, 5))
    _day(engine, without, hearing_date=date(2026, 11, 4))

    items = _by_id(_get(client))

    assert items[str(own)]["hearing_date"] == "2026-12-01"
    assert items[str(without)]["hearing_date"] == "2026-11-04"  # the date of its first day


def test_a_template_that_was_deleted_is_still_named_by_its_id(client, engine):
    gone = uuid4()
    _hearing(engine, template_id=gone)

    (item,) = _get(client)["items"]

    assert item["template"] == {"id": str(gone), "name": None}


def test_an_unlinked_dictation_that_is_not_done_is_a_row_in_drafting_decision(client, engine):
    transcription_id = _dictation(engine, title="Judgment: PA/55555/2026")

    body = _get(client)

    (item,) = body["items"]
    assert item["id"] == str(transcription_id) and item["kind"] == "dictation" and body["total"] == 1
    assert item["case_reference"] == "PA/55555/2026"
    assert item["template"] == {"id": None, "name": "Judgment"}
    assert item["hearing_date"] is None and item["notes"] is None and item["dictation_ids"] == []
    assert item["recording"]["state"] == "none" and item["recording"]["days"] == 0
    assert item["decision"] == {"state": "draft", "missing": None, "source": "dictation", "has_issued_version": False}
    assert (item["status"], item["status_label"]) == ("drafting", "Drafting decision")


def test_an_unlinked_dictation_tagged_done_is_issued(client, engine):
    _dictation(engine, tags=("dONE", "Other"))

    (item,) = _get(client)["items"]

    assert item["decision"] == {"state": "issued", "missing": None, "source": "dictation", "has_issued_version": False}
    assert (item["status"], item["status_label"]) == ("issued", "Issued")


def test_a_dictation_with_no_reference_in_its_title_has_none(client, engine):
    _dictation(engine, title="Judgment")
    _dictation(engine, title=None)

    items = _get(client)["items"]

    assert sorted(item["case_reference"] is None for item in items) == [True, True]
    assert sorted(str(item["template"]) for item in items) == ["None", str({"id": None, "name": "Judgment"})]


def test_a_linked_dictation_is_folded_into_its_hearing_and_is_not_a_row(client, engine):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, low=0, high=2)
    older = _dictation(engine, hearing_id=hearing_id, created=NOW - timedelta(days=2), tags=("Done",))
    newer = _dictation(engine, hearing_id=hearing_id, created=NOW - timedelta(days=1))
    _warm(engine)

    body = _get(client)

    (item,) = body["items"]
    assert body["total"] == 1 and item["id"] == str(hearing_id) and item["kind"] == "hearing"
    assert item["dictation_ids"] == [str(newer), str(older)]  # newest first
    # "The decision" is the most recent (BD-G): not done, so Drafting decision, whatever an older one says.
    assert item["decision"] == {"state": "draft", "missing": None, "source": "dictation", "has_issued_version": False}
    assert item["status"] == "drafting"


def test_a_hearing_whose_linked_dictation_is_done_is_issued(client, engine):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, low=2)
    _dictation(engine, hearing_id=hearing_id, tags=("Done",))
    _warm(engine)

    (item,) = _get(client)["items"]

    assert item["decision"]["state"] == "issued" and item["status"] == "issued"


def test_a_hearing_with_workspace_notes_is_drafting_decision(client, engine):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, low=2)
    _workspace(engine, hearing_id, words=120, sections=2, has_content=True)
    _warm(engine)

    (item,) = _get(client)["items"]

    assert item["notes"] == {"words": 120, "sections": 2}
    assert item["status"] == "drafting"  # before Needs review: the judge has started the decision
    assert item["recording"]["passages_to_check"] == 2


def test_a_workspace_with_nothing_in_it_does_not_change_the_status(client, engine):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, low=2)
    _workspace(engine, hearing_id, words=0, sections=0, has_content=False)
    _warm(engine)

    (item,) = _get(client)["items"]

    assert item["notes"] == {"words": 0, "sections": 0} and item["status"] == "review"


def _decision_flags(monkeypatch, *, on: bool = True, environment: str = "test") -> None:
    """``decision_tab`` and ``hearing_records`` (the two the stored decision needs), in an environment the retention guard allows."""
    from transcribe_api.domain import feature_flags

    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("DECISION_TAB", str(on).lower())
    monkeypatch.setenv("HEARING_RECORDS", str(on).lower())
    monkeypatch.setenv("ENVIRONMENT", environment)
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()


def _stored_decision(engine, hearing_id: UUID, status: str, gap_count: int | None = 0) -> None:
    from transcribe_api.domain.models_recording import HearingDecision

    with Session(engine) as session:
        session.add(
            HearingDecision(
                hearing_id=hearing_id,
                user_id=USER_ID,
                jurisdiction_id=IAC_JURISDICTION_ID,
                template_id=uuid4(),
                template_revision="r1",
                status=status,
                gap_count=gap_count,
            )
        )
        session.commit()


def test_a_hearing_with_a_stored_ready_decision_is_ready_to_issue_and_says_how_many_are_missing(
    client, engine, monkeypatch
):
    _decision_flags(monkeypatch)
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, low=2)  # passages to check would say Needs review without the decision
    _stored_decision(engine, hearing_id, "ready", 0)
    _warm(engine)

    (item,) = _get(client)["items"]

    assert item["decision"] == {"state": "ready", "missing": 0, "source": "decision", "has_issued_version": False}
    assert item["status"] == "ready" and item["status_label"] == "Ready to issue"


def test_a_stored_draft_decision_is_drafting_with_its_gap_count(client, engine, monkeypatch):
    _decision_flags(monkeypatch)
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, low=0)
    _stored_decision(engine, hearing_id, "draft", 4)
    _warm(engine)

    (item,) = _get(client)["items"]

    assert item["decision"] == {"state": "draft", "missing": 4, "source": "decision", "has_issued_version": False}
    assert item["status"] == "drafting"


def test_a_stored_issued_decision_is_issued(client, engine, monkeypatch):
    _decision_flags(monkeypatch)
    hearing_id = _hearing(engine)
    _day(engine, hearing_id)
    _stored_decision(engine, hearing_id, "issued", 0)
    _warm(engine)

    (item,) = _get(client)["items"]

    assert item["decision"]["state"] == "issued" and item["decision"]["source"] == "decision"
    assert item["status"] == "issued"


def test_a_stored_decision_wins_over_the_done_tag_of_a_linked_dictation(client, engine, monkeypatch):
    """A reopened decision (stored draft) is not Issued because an old dictation of the hearing is tagged Done."""
    _decision_flags(monkeypatch)
    hearing_id = _hearing(engine)
    _day(engine, hearing_id)
    _dictation(engine, hearing_id=hearing_id, tags=("Done",))
    _stored_decision(engine, hearing_id, "draft", 1)
    _warm(engine)

    (item,) = _get(client)["items"]

    assert item["decision"] == {"state": "draft", "missing": 1, "source": "decision", "has_issued_version": False}
    assert item["status"] == "drafting"


def test_a_hearing_with_no_stored_decision_keeps_the_dictation_and_the_done_tag_with_the_flags_on(
    client, engine, monkeypatch
):
    _decision_flags(monkeypatch)
    done, bare = _hearing(engine, reference="A/1"), _hearing(engine, reference="A/2")
    for hearing_id in (done, bare):
        _day(engine, hearing_id)
    _dictation(engine, hearing_id=done, tags=("Done",))
    _warm(engine)

    items = _by_id(_get(client))

    assert items[str(done)]["decision"] == {
        "state": "issued",
        "missing": None,
        "source": "dictation",
        "has_issued_version": False,
    }
    assert items[str(done)]["status"] == "issued"
    assert items[str(bare)]["decision"] == {
        "state": "none",
        "missing": None,
        "source": None,
        "has_issued_version": False,
    }


@pytest.mark.parametrize(
    "flags",
    [{"on": False}, {"environment": "production"}],
    ids=["flags off", "hearing_records held off by the retention guard"],
)
def test_with_the_flags_off_a_stored_decision_is_not_shown_and_the_done_tag_still_decides(
    client, engine, monkeypatch, flags
):
    _decision_flags(monkeypatch, **flags)
    stored, done = _hearing(engine, reference="A/1"), _hearing(engine, reference="A/2")
    for hearing_id in (stored, done):
        _day(engine, hearing_id, low=2)
    _stored_decision(engine, stored, "ready", 0)
    _dictation(engine, hearing_id=done, tags=("Done",))
    _warm(engine)

    items = _by_id(_get(client))

    assert items[str(stored)]["decision"] == {
        "state": "none",
        "missing": None,
        "source": None,
        "has_issued_version": False,
    }
    assert items[str(stored)]["status"] == "review"
    assert items[str(done)]["decision"]["source"] == "dictation" and items[str(done)]["status"] == "issued"


def test_the_decision_of_a_job_from_before_hearings_and_of_a_dictation_row_is_unchanged_with_the_flags_on(
    client, engine, monkeypatch
):
    _decision_flags(monkeypatch)
    legacy = _day(engine, None, low=2)
    dictation = _dictation(engine, tags=("Done",))
    _warm(engine)

    items = _by_id(_get(client))

    assert items[str(legacy.id)]["decision"] == {
        "state": "none",
        "missing": None,
        "source": None,
        "has_issued_version": False,
    }
    assert items[str(dictation)]["decision"] == {
        "state": "issued",
        "missing": None,
        "source": "dictation",
        "has_issued_version": False,
    }


def test_the_number_of_queries_does_not_grow_with_stored_decisions_on_the_page(client, engine, monkeypatch):
    _decision_flags(monkeypatch)
    _seed_hearings(engine, 30)
    with Session(engine) as session:
        ids = [hearing.id for hearing in session.exec(select(Hearing)).all()]
    for number, hearing_id in enumerate(ids):
        if number % 2 == 0:
            _stored_decision(engine, hearing_id, ("draft", "ready", "issued")[number % 3], number)

    counts = {}
    for size in (1, 5, 20, 30):
        with _Statements(engine) as statements:
            body = _get(client, limit=size, kind="hearing")
        assert len(body["items"]) == size
        counts[size] = len(statements.sql)

    print(f"hearing-summary statements per request by page size, stored decisions on: {counts}")
    assert counts[5] == counts[20] == counts[30], counts
    assert counts[30] <= 13, counts  # the 12 of a page without decisions, and the one query for the decisions

    one_by_one = [
        sql for sql in statements.sql if "hearing_decision" in sql.lower() and sql.lstrip().upper().startswith("SELECT")
    ]
    assert len(one_by_one) == 1, one_by_one


def test_every_item_has_one_of_the_seven_statuses_with_its_label(client, engine):
    _populate(engine)
    _warm(engine)

    items = _get(client, limit=100)["items"]

    assert len(items) == 10
    assert {item["status"] for item in items} <= set(STATUSES)
    assert all(item["status_label"] == STATUS_LABELS[item["status"]] for item in items)


def _populate(engine) -> None:
    """Hearings and dictations of every shape; ten rows."""
    complete = _hearing(engine, reference="a")
    _day(engine, complete, low=2)
    two_days = _hearing(engine, reference="b")
    _day(engine, two_days, low=0, hearing_date=date(2026, 11, 2))
    _day(engine, two_days, JobStatus.RUNNING, hearing_date=date(2026, 11, 3))
    failing = _hearing(engine, reference="c")
    _day(engine, failing, JobStatus.FAILED)
    _hearing(engine, reference="d", durable=True)
    notes = _hearing(engine, reference="e")
    _workspace(engine, notes, words=10, sections=1, has_content=True)
    _day(engine, None, JobStatus.PENDING)
    _day(engine, None, JobStatus.SUCCEEDED, low=0)
    _dictation(engine, title="Decision: x")
    _dictation(engine, title="Decision: y", tags=("Done",))
    linked = _hearing(engine, reference="f")
    _dictation(engine, hearing_id=linked)


# --- the page: pagination, filters and sorts ---------------------------------------------------------------------


def _many(engine, count: int) -> list[UUID]:
    """``count`` hearings, the first the oldest by activity."""
    return [
        _hearing(
            engine,
            reference=f"PA/{n:05d}/2026",
            created=NOW - timedelta(days=100 - n),
            activity=NOW - timedelta(days=100 - n),
        )
        for n in range(count)
    ]


def test_pages_and_total(client, engine):
    ids = _many(engine, 7)

    first = _get(client, limit=3, offset=0)
    second = _get(client, limit=3, offset=3)
    last = _get(client, limit=3, offset=6)
    beyond = _get(client, limit=3, offset=9)

    newest_first = [str(i) for i in reversed(ids)]
    assert [item["id"] for item in first["items"]] == newest_first[:3]
    assert [item["id"] for item in second["items"]] == newest_first[3:6]
    assert [item["id"] for item in last["items"]] == newest_first[6:]
    assert beyond["items"] == [] and beyond["total"] == 7
    assert {first["total"], second["total"], last["total"]} == {7}
    assert (second["limit"], second["offset"]) == (3, 3)


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 101},
        {"offset": -1},
        {"kind": "other"},
        {"sort": "status"},
        {"direction": "up"},
        {"created_from": "x"},
    ],
)
def test_a_value_out_of_range_is_422(client, params):
    assert client.get(URL, params=params).status_code == 422


def test_created_from_after_created_to_is_422(client):
    assert client.get(URL, params={"created_from": "2026-02-01", "created_to": "2026-01-01"}).status_code == 422


def test_the_kind_filter(client, engine):
    hearing_id = _hearing(engine)
    _day(engine, None)
    dictation_id = _dictation(engine)

    both = _get(client)
    hearings_only = _get(client, kind="hearing")
    dictations_only = _get(client, kind="dictation")

    assert both["total"] == 3 and hearings_only["total"] == 2 and dictations_only["total"] == 1
    assert [item["id"] for item in dictations_only["items"]] == [str(dictation_id)]
    assert str(hearing_id) in {item["id"] for item in hearings_only["items"]}
    assert {item["kind"] for item in hearings_only["items"]} == {"hearing"}


def test_the_created_range_uses_london_dates_and_both_ends_are_inclusive(client, engine):
    # 2026-06-30 23:30 UTC is 00:30 on 1 July in London (BST); 2026-07-01 22:59 UTC is 23:59 on 1 July.
    late_june = _hearing(engine, reference="a", created=datetime(2026, 6, 30, 23, 30, tzinfo=UTC))
    last_minute = _hearing(engine, reference="b", created=datetime(2026, 7, 1, 22, 59, tzinfo=UTC))
    next_day = _hearing(engine, reference="c", created=datetime(2026, 7, 1, 23, 0, tzinfo=UTC))
    before = _hearing(engine, reference="d", created=datetime(2026, 6, 30, 22, 59, tzinfo=UTC))
    dictation = _dictation(engine, created=datetime(2026, 7, 1, 12, 0, tzinfo=UTC))
    job = _day(engine, None, created_datetime=datetime(2026, 7, 1, 8, 0, tzinfo=UTC))

    on_the_day = {i["id"] for i in _get(client, created_from="2026-07-01", created_to="2026-07-01")["items"]}
    from_only = {i["id"] for i in _get(client, created_from="2026-07-02")["items"]}
    to_only = {i["id"] for i in _get(client, created_to="2026-06-30")["items"]}

    assert on_the_day == {str(late_june), str(last_minute), str(dictation), str(job.id)}
    assert from_only == {str(next_day)}
    assert to_only == {str(before)}


def test_sorting_by_activity_created_reference_and_hearing_date_in_both_directions(client, engine):
    a = _hearing(
        engine,
        reference="B/2",
        created=NOW - timedelta(days=30),
        activity=NOW - timedelta(days=1),
        hearing_date=date(2026, 1, 3),
    )
    b = _hearing(
        engine,
        reference="A/3",
        created=NOW - timedelta(days=20),
        activity=NOW - timedelta(days=3),
        hearing_date=date(2026, 1, 1),
    )
    c = _hearing(
        engine,
        reference="c/1",
        created=NOW - timedelta(days=10),
        activity=NOW - timedelta(days=2),
        hearing_date=date(2026, 1, 2),
    )

    def order(**params) -> list[str]:
        return [item["id"] for item in _get(client, **params)["items"]]

    assert order() == [str(a), str(c), str(b)]  # activity, newest first: the default
    assert order(sort="activity", direction="asc") == [str(b), str(c), str(a)]
    assert order(sort="created") == [str(c), str(b), str(a)]
    assert order(sort="created", direction="asc") == [str(a), str(b), str(c)]
    assert order(sort="reference", direction="asc") == [str(b), str(a), str(c)]  # a/3, b/2, c/1
    assert order(sort="reference") == [str(c), str(a), str(b)]
    assert order(sort="hearing_date", direction="asc") == [str(b), str(c), str(a)]
    assert order(sort="hearing_date") == [str(a), str(c), str(b)]


def test_rows_with_nothing_to_sort_by_come_last_in_either_direction(client, engine):
    dated = _hearing(engine, reference="x", hearing_date=date(2026, 1, 1))
    dictation = _dictation(engine, title="Decision: z")

    for direction in ("asc", "desc"):
        items = _get(client, sort="hearing_date", direction=direction)["items"]
        assert [item["id"] for item in items] == [str(dated), str(dictation)]


def test_the_date_of_a_hearing_with_no_own_date_sorts_by_its_first_day_and_a_legacy_job_by_its_day(client, engine):
    own = _hearing(engine, reference="own", hearing_date=date(2026, 3, 1))
    first_day = _hearing(engine, reference="days")
    _day(engine, first_day, hearing_date=date(2026, 2, 1))
    _day(engine, first_day, hearing_date=date(2026, 4, 1))
    legacy = _day(engine, None, hearing_date=date(2026, 1, 1))

    order = [item["id"] for item in _get(client, sort="hearing_date", direction="asc")["items"]]

    assert order == [str(legacy.id), str(first_day), str(own)]


def test_activity_ties_are_broken_by_id(client, engine):
    same = NOW - timedelta(days=1)
    ids = [_hearing(engine, reference=f"t{n}", activity=same) for n in range(4)]

    descending = [item["id"] for item in _get(client)["items"]]
    ascending = [item["id"] for item in _get(client, direction="asc")["items"]]

    assert descending == [str(i) for i in sorted(ids, reverse=True)]
    assert ascending == [str(i) for i in sorted(ids)]


def test_a_search_by_reference_ignores_punctuation_and_case(client, engine):
    target = _hearing(engine, reference="PA/01234/2026", reference_key="pa012342026")
    _hearing(engine, reference="HU/99999/2026", reference_key="hu999992026")

    for text in ("pa 01234 2026", "PA_01234_2026", "pa/01234", "01234", "pa-01234-2026"):
        assert [item["id"] for item in _get(client, q=text)["items"]] == [str(target)], text
    assert _get(client, q="no such case")["items"] == []
    assert _get(client, q="no such case")["total"] == 0


def test_a_search_finds_a_reference_not_yet_keyed_and_a_legacy_job_and_a_dictations_title(client, engine):
    unkeyed = _hearing(engine, reference="Judicial Review 77")  # reference_key not backfilled yet
    legacy = _day(engine, None, metadata_={"case_reference": "Judicial Review 78"})
    dictation = _dictation(engine, title="Judgment: Judicial Review 79", reference_key="judicialreview79")
    _hearing(engine, reference="Something else")

    found = {item["id"] for item in _get(client, q="judicial review")["items"]}
    only_dictations = {item["id"] for item in _get(client, q="judicial review", kind="dictation")["items"]}

    assert found == {str(unkeyed), str(legacy.id), str(dictation)}
    assert only_dictations == {str(dictation)}


def test_a_search_takes_percent_and_underscore_literally(client, engine):
    _hearing(engine, reference="PA/01234/2026")
    percent = _hearing(engine, reference="100% sure")

    assert [item["id"] for item in _get(client, q="%")["items"]] == [str(percent)]
    assert _get(client, q="_")["items"] == []


def test_a_search_counts_what_it_finds(client, engine):
    for n in range(5):
        _hearing(engine, reference=f"PA/{n}")
    _hearing(engine, reference="HU/1")

    body = _get(client, q="pa", limit=2)

    assert body["total"] == 5 and len(body["items"]) == 2


# --- only the caller's own rows ----------------------------------------------------------------------------------


def test_nobody_elses_rows_and_no_other_jurisdictions_are_present(client, engine):
    mine = _hearing(engine)
    _day(engine, mine)
    _hearing(engine, user_id=OTHER_USER)
    _hearing(engine, jurisdiction_id=OTHER_JURISDICTION)
    _day(engine, None, user_id=OTHER_USER)
    _day(engine, None, jurisdiction_id=OTHER_JURISDICTION)
    own_dictation = _dictation(engine)
    _dictation(engine, user_id=OTHER_USER)
    _dictation(engine, jurisdiction_id=OTHER_JURISDICTION)
    _dictation(engine, jurisdiction_id=None)
    someone_elses_hearing = _hearing(engine, user_id=OTHER_USER, reference="theirs")
    _dictation(engine, user_id=OTHER_USER, hearing_id=someone_elses_hearing, tags=("Done",))

    body = _get(client, limit=100)

    assert {item["id"] for item in body["items"]} == {str(mine), str(own_dictation)} and body["total"] == 2


def test_a_job_with_no_owner_is_nobodys_row(client, engine):
    add_job(engine, status=JobStatus.SUCCEEDED, user_id=None, jurisdiction_id=IAC_JURISDICTION_ID)

    assert _get(client)["total"] == 0


@pytest.mark.parametrize("role", ["SystemAdministrator", "JurisdictionAdministrator"])
def test_an_administrator_reads_nothing_through_it(client, app, engine, role):
    """DIAAT-389: no recording or hearing permission, no list, whoever the rows belong to."""
    _hearing(engine)
    _act_as(app, role)

    response = client.get(URL)

    assert response.status_code == 403 and response.json()["detail"]["code"] == "permission_denied"


# --- the dictation switch (R4) -----------------------------------------------------------------------------------


def test_dictation_rows_and_linked_dictations_are_left_out_while_dictation_is_off(client, engine, monkeypatch):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, low=2)
    _dictation(engine, hearing_id=hearing_id, tags=("Done",))
    _dictation(engine)
    _warm(engine)

    on = _get(client)
    _dictation_off(monkeypatch)
    off = _get(client)
    off_dictations = _get(client, kind="dictation")

    assert on["total"] == 2 and {item["kind"] for item in on["items"]} == {"hearing", "dictation"}
    assert off["total"] == 1 and [item["kind"] for item in off["items"]] == ["hearing"]
    (item,) = off["items"]
    # Not a way round the switch: the linked dictation is not in the row either, and the status is of the recording.
    assert item["dictation_ids"] == [] and item["decision"]["state"] == "none" and item["status"] == "review"
    assert off_dictations == {"items": [], "total": 0, "limit": 20, "offset": 0}


# --- the recording area's switch: hearing_recordings (gate B5) ---------------------------------------------------


def _recording_things(engine) -> dict[str, UUID]:
    """One of everything the recording area adds to a list, and what it does not."""
    ids = {}
    ids["one_day"] = _hearing(engine, reference="DAY/1")
    _day(engine, ids["one_day"], low=2)
    ids["many_days"] = _hearing(engine, reference="DAY/2")
    _day(engine, ids["many_days"], low=0, high=2)
    _day(engine, ids["many_days"], low=1)
    ids["failed_day"] = _hearing(engine, reference="FAIL/1")
    _day(engine, ids["failed_day"], JobStatus.FAILED)
    ids["processing_day"] = _hearing(engine, reference="RUN/1")
    _day(engine, ids["processing_day"], JobStatus.RUNNING)
    ids["legacy_job"] = _day(engine, None, metadata_={"case_reference": "OLD/1"}).id
    ids["legacy_failed_job"] = _day(engine, None, JobStatus.FAILED, metadata_={"case_reference": "OLD/2"}).id
    stored = _day(engine, None, metadata_={"case_reference": "OLD/3"})  # a legacy job since stored: its own hearing
    with Session(engine) as session:
        session.add(
            Hearing(
                id=stored.id,
                user_id=USER_ID,
                jurisdiction_id=IAC_JURISDICTION_ID,
                metadata_={"case_reference": "OLD/3"},
            )
        )
        job = session.get(SpeechBatchJob, stored.id)
        job.hearing_id = stored.id
        session.add(job)
        session.commit()
    ids["stored_legacy"] = stored.id
    # What is not a recording: a hearing made without one, with a linked dictation, and a dictation.
    ids["no_recording"] = _hearing(engine, reference="NEW/1")
    ids["linked"] = _dictation(engine, hearing_id=ids["no_recording"])
    ids["dictation"] = _dictation(engine)
    # Nobody else's, and no other jurisdiction's, whatever the switch.
    _day(engine, _hearing(engine, user_id=OTHER_USER), user_id=OTHER_USER)
    _warm(engine)
    return ids


def test_with_recordings_on_every_recording_is_a_row(client, engine):
    ids = _recording_things(engine)

    body = _get(client, limit=100)

    assert {item["id"] for item in body["items"]} == {
        str(ids[key])
        for key in (
            "one_day",
            "many_days",
            "failed_day",
            "processing_day",
            "legacy_job",
            "legacy_failed_job",
            "stored_legacy",
            "no_recording",
            "dictation",
        )
    }
    assert body["total"] == 9


def test_with_recordings_off_no_hearing_with_a_day_and_no_legacy_job_is_a_row(client, engine, monkeypatch):
    ids = _recording_things(engine)
    _recordings_off(monkeypatch)

    body = _get(client, limit=100)

    # Day rows, a failed day, a processing day, legacy jobs and a stored legacy job are all gone; the hearing made
    # without a recording and the dictation stay, and the count says the same as the page.
    assert {item["id"] for item in body["items"]} == {str(ids["no_recording"]), str(ids["dictation"])}
    assert body["total"] == 2
    (hearing,) = [item for item in body["items"] if item["kind"] == "hearing"]
    assert hearing["recording"]["state"] == "none" and hearing["recording"]["days"] == 0
    assert hearing["dictation_ids"] == [str(ids["linked"])] and hearing["status"] == "drafting"


@pytest.mark.parametrize(
    "params", [{}, {"kind": "hearing"}, {"q": "DAY"}, {"q": "OLD"}, {"sort": "hearing_date"}, {"sort": "reference"}]
)
def test_with_recordings_off_filters_and_sorts_leave_the_same_rows_out(client, engine, monkeypatch, params):
    ids = _recording_things(engine)
    _recordings_off(monkeypatch)

    body = _get(client, limit=100, **params)

    shown = {item["id"] for item in body["items"]}
    recording = {
        str(ids[key])
        for key in (
            "one_day",
            "many_days",
            "failed_day",
            "processing_day",
            "legacy_job",
            "legacy_failed_job",
            "stored_legacy",
        )
    }
    assert not shown & recording
    assert body["total"] == len(body["items"])


def test_with_recordings_off_a_failed_day_is_not_attention_it_is_not_there(client, engine, monkeypatch):
    failed = _hearing(engine, reference="FAIL/2")
    _day(engine, failed, JobStatus.FAILED)
    _recordings_off(monkeypatch)

    assert _get(client) == {"items": [], "total": 0, "limit": 20, "offset": 0}
    assert _get(client, q="FAIL")["total"] == 0


def test_the_report_counts_by_each_jurisdictions_own_switch(engine):
    _iac_row(engine, recordings=False)
    _day(engine, _hearing(engine))
    _day(engine, None)
    _hearing(engine, reference="NEW/2")
    with Session(engine) as session:
        off = hearing_summary.summary_report(session)
        session.get(Jurisdiction, IAC_JURISDICTION_ID).settings = {"features": {"hearing_recordings": True}}
        session.commit()
    with Session(engine) as session:
        on = hearing_summary.summary_report(session)

    assert sum(off.hearings.values()) == 1 and sum(on.hearings.values()) == 3


def test_a_hearing_record_with_a_day_is_not_found_while_recordings_are_off(client, engine, monkeypatch):
    ids = _recording_things(engine)
    _recordings_off(monkeypatch)

    for key in (
        "one_day",
        "many_days",
        "failed_day",
        "processing_day",
        "legacy_job",
        "legacy_failed_job",
        "stored_legacy",
    ):
        assert client.get(f"/api/hearing-records/{ids[key]}").status_code == 404, key
    made = client.get(f"/api/hearing-records/{ids['no_recording']}")
    assert made.status_code == 200 and made.json()["day_count"] == 0
    # The 404 is the one of an unknown hearing.
    unknown = client.get(f"/api/hearing-records/{uuid4()}").json()["detail"]
    assert client.get(f"/api/hearing-records/{ids['one_day']}").json()["detail"] == unknown


def test_a_hearing_record_with_a_day_is_there_while_recordings_are_on(client, engine):
    ids = _recording_things(engine)

    for key in ("one_day", "failed_day", "legacy_job", "stored_legacy"):
        response = client.get(f"/api/hearing-records/{ids[key]}")
        assert response.status_code == 200 and response.json()["day_count"] >= 1, key


def test_a_hearing_records_dictation_ids_are_empty_while_dictation_is_off(client, engine, monkeypatch):
    hearing_id = _hearing(engine)
    linked = _dictation(engine, hearing_id=hearing_id)

    assert client.get(f"/api/hearing-records/{hearing_id}").json()["dictation_ids"] == [str(linked)]
    _dictation_off(monkeypatch)
    off = client.get(f"/api/hearing-records/{hearing_id}")

    assert off.status_code == 200 and off.json()["dictation_ids"] == []
    assert _get(client)["items"][0]["dictation_ids"] == []  # as the summary's


def test_every_read_of_a_hearing_says_no_store(client, engine, monkeypatch):
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("HEARING_RECORDS", "true")
    settings_dictation.get_settings.cache_clear()
    hearing_id = _hearing(engine)
    _workspace(engine, hearing_id, words=3, has_content=True)

    paths = [
        URL,
        f"/api/hearing-records/{hearing_id}",
        "/api/hearing-records/last-template",
        f"/api/hearing-records/{hearing_id}/workspace",
    ]
    for path in paths:
        response = client.get(path)
        assert response.status_code in (200, 404), (path, response.text)
        assert response.headers["cache-control"] == "no-store", path


# --- a dictation is a row only if the live list shows it ---------------------------------------------------------


def _live_list_shows(transcription_id: UUID) -> bool:
    import pytz

    items = interface_dictation.fetch_transcriptions_metadata(USER_ID, pytz.utc, IAC_JURISDICTION_ID)
    return {item.id: item.is_showable_in_ui for item in items}[transcription_id]


def test_a_dictation_that_is_not_yet_showable_is_not_a_row_and_the_live_list_does_not_show_it_either(client, engine):
    just_now = _dictation(engine, created=_now() - timedelta(minutes=1))  # no error, no document: still being made

    assert _live_list_shows(just_now) is False
    assert _get(client)["total"] == 0


def test_a_dictation_older_than_five_minutes_is_a_row_and_the_live_list_shows_it(client, engine):
    old = _dictation(engine, created=_now() - timedelta(minutes=6))

    assert _live_list_shows(old) is True
    assert [item["id"] for item in _get(client)["items"]] == [str(old)]


def test_a_young_submission_with_a_document_is_a_row_and_the_live_list_shows_it(client, engine):
    young = _dictation(engine, created=_now() - timedelta(minutes=1))
    with Session(engine) as session:
        session.add(TranscriptionJob(transcription_id=young, dialogue_entries=[], s3_audio_url="x/decision.docx"))
        session.commit()

    assert _live_list_shows(young) is True
    assert [item["id"] for item in _get(client)["items"]] == [str(young)]


def test_a_young_submission_with_an_error_is_a_row_and_the_live_list_shows_it(client, engine):
    young = _dictation(engine, created=_now() - timedelta(minutes=1))
    with Session(engine) as session:
        session.add(
            MinuteVersion(
                transcription_id=young,
                html_content="",
                template={"name": "General", "description": "", "category": "common"},
                error_message="failed",
            )
        )
        session.commit()

    assert _live_list_shows(young) is True
    assert [item["id"] for item in _get(client)["items"]] == [str(young)]


def test_the_one_rule_is_public_and_the_old_private_name_is_the_same_function():
    assert interface_dictation._is_transcription_showable is interface_dictation.is_transcription_showable
    assert interface_dictation.SHOWABLE_AFTER_SECONDS == 300


def test_a_young_submission_that_is_not_showable_does_not_count_in_the_total_or_the_page(client, engine):
    old = _dictation(engine, created=_now() - timedelta(minutes=10))
    _dictation(engine, created=_now() - timedelta(minutes=2))

    body = _get(client, kind="dictation")

    assert body["total"] == 1 and [item["id"] for item in body["items"]] == [str(old)]


# --- no transcript, and a fixed number of queries ----------------------------------------------------------------


class _Statements:
    def __init__(self, engine):
        self.engine = engine
        self.sql: list[str] = []

    def _record(self, _connection, _cursor, statement, _parameters, _context, _many):
        self.sql.append(statement)

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self._record)
        return self

    def __exit__(self, *_):
        event.remove(self.engine, "before_cursor_execute", self._record)


def _seed_hearings(engine, count: int, days: int = 3) -> None:
    for n in range(count):
        hearing_id = _hearing(
            engine,
            reference=f"PA/{n:05d}/2026",
            created=NOW - timedelta(hours=n),
            activity=NOW - timedelta(hours=n),
            template_id=None,
        )
        for day in range(days):
            _day(
                engine,
                hearing_id,
                hearing_date=date(2026, 11, 1) + timedelta(days=day),
                created_datetime=NOW - timedelta(days=10, hours=n),
                audio_duration_seconds=100.0,
            )
        if n % 3 == 0:
            _workspace(engine, hearing_id, words=5, sections=1, has_content=True)
    _warm(engine)


def test_the_number_of_queries_does_not_grow_with_the_page(client, engine):
    _seed_hearings(engine, 30)
    _dictation(engine)
    # A template and a linked dictation on the page too: each is one query for the whole page.
    with Session(engine) as session:
        first = session.exec(select(Hearing)).first()
        first.template_id = _template(engine)
        session.add(first)
        session.commit()

    counts = {}
    for size in (1, 5, 20, 30):
        with _Statements(engine) as statements:
            body = _get(client, limit=size, kind="hearing")
        assert len(body["items"]) == size
        counts[size] = len(statements.sql)

    # Recorded in decisions/backend-17-summary-endpoint.md: a page of hearings with their days is a fixed number of
    # statements (count, page, hearings, days, parts, passages, workspaces, dictations, templates), not one per row.
    print(f"hearing-summary statements per request by page size: {counts}")
    assert counts[5] == counts[20] == counts[30], counts
    assert counts[30] <= 12, counts


def test_no_transcript_and_no_workspace_body_is_read_for_a_row(client, engine):
    _seed_hearings(engine, 6)
    _dictation(engine)

    with _Statements(engine) as statements:
        body = _get(client, limit=20)

    assert body["total"] == 7
    selected = "\n".join(
        statement.split(" FROM ")[0] for statement in statements.sql if statement.lstrip().startswith("SELECT")
    )
    for column in (
        "dialogue_entries",
        "baseline_transcript",
        "hearing_workspace.transcript",
        "hearing_workspace.form_data",
    ):
        assert column not in selected, column


def test_a_job_of_the_page_raises_if_its_transcript_is_read(client, engine, monkeypatch):
    """The days are loaded with ``without_transcripts(raiseload=True)``: a later read of a transcript raises."""
    hearing_id = _hearing(engine)
    _day(engine, hearing_id)
    _day(engine, None)
    outcomes = []
    real = review_counts.passages_to_check

    def spy(session, jobs, **kwargs):
        jobs = list(jobs)
        for job in jobs:  # while the page's session is open: a deferred read would load, a raiseload one raises
            for column in ("dialogue_entries", "baseline_transcript"):
                try:
                    getattr(job, column)
                except InvalidRequestError:
                    outcomes.append("raised")
                else:
                    outcomes.append("loaded")
        return real(session, jobs, **kwargs)

    monkeypatch.setattr(review_counts, "passages_to_check", spy)

    _get(client)

    assert outcomes == ["raised"] * 4  # two jobs, two transcript columns each


def test_only_the_cache_column_is_written_when_a_count_is_worked_out(client, engine):
    hearing_id = _hearing(engine)
    day = _day(engine, hearing_id, low=2)
    with Session(engine) as session:
        before = session.get(SpeechBatchJob, day.id)
        assert before.review_counts is None
        updated_before = before.updated_datetime

    (item,) = _get(client)["items"]

    with Session(engine) as session:
        after = session.get(SpeechBatchJob, day.id)
    assert item["recording"]["passages_to_check"] == 2 and item["status"] == "review"
    assert after.review_counts["passages_to_check"] == 2
    assert after.updated_datetime == updated_before  # a read of the list is not an edit of the recording


# --- the cold cache ----------------------------------------------------------------------------------------------


def test_a_cold_cache_gives_a_few_counts_a_call_and_never_needs_review_for_the_rest(client, engine):
    """``MAX_REPAIRS`` (10) counts are worked out in one call; the others are not known yet, and unknown is never Needs
    review (D3): the next call works out more."""
    for n in range(12):
        _day(engine, None, low=2, created_datetime=NOW - timedelta(hours=n))

    first = _get(client, limit=12)
    statuses = [item["status"] for item in first["items"]]
    unknown = [item for item in first["items"] if item["recording"]["passages_to_check"] is None]

    assert statuses.count("review") == review_counts.MAX_REPAIRS
    assert len(unknown) == 2 and all(item["status"] == "draft" for item in unknown)

    second = _get(client, limit=12)
    assert [item["status"] for item in second["items"]] == ["review"] * 12


def test_a_correction_changes_the_count_the_list_shows(client, engine):
    """P-8: an edit moves ``updated_datetime``, which is the cache's basis, so the list never serves a stale count."""
    hearing_id = _hearing(engine)
    day = _day(engine, hearing_id, low=2)
    assert _get(client)["items"][0]["recording"]["passages_to_check"] == 2

    with Session(engine) as session:
        job = session.get(SpeechBatchJob, day.id)
        entries = [{**entry, "confidence": 0.95} for entry in job.dialogue_entries]
        job.dialogue_entries = entries
        job.updated_datetime = NOW
        session.add(job)
        session.commit()

    (item,) = _get(client)["items"]
    assert item["recording"]["passages_to_check"] == 0 and item["status"] == "draft"


def test_editing_a_segment_moves_the_hearing_to_the_top_of_the_activity_sort(client, engine):
    """A transcript correction is activity in the hearing: its ``last_activity_at`` moves, so the default sort
    (activity, newest first) and Today's resume ordering put it first. A job with no hearing changes nothing."""
    edited = _hearing(engine, reference="E/1", activity=NOW - timedelta(days=5))
    other = _hearing(engine, reference="O/2", activity=NOW - timedelta(days=1))
    day = _day(engine, edited)
    _day(engine, other)
    assert [item["id"] for item in _get(client)["items"]] == [str(other), str(edited)]
    segment = day.dialogue_entries[0]["id"]

    response = client.patch(f"/api/v1/jobs/{day.id}/segments/{segment}", json={"corrected_text": "fixed"})

    assert response.status_code == 200, response.text
    assert [item["id"] for item in _get(client)["items"]] == [str(edited), str(other)]
    with Session(engine) as session:
        moved = session.get(Hearing, edited).last_activity_at
    assert moved.replace(tzinfo=UTC) >= NOW


def test_a_second_edit_within_30_seconds_does_not_rewrite_the_hearing(client, engine):
    hearing_id = _hearing(engine, activity=NOW - timedelta(days=5))
    day = _day(engine, hearing_id)
    ids = [entry["id"] for entry in day.dialogue_entries]

    assert client.patch(f"/api/v1/jobs/{day.id}/segments/{ids[0]}", json={"corrected_text": "one"}).status_code == 200
    with Session(engine) as session:
        first = session.get(Hearing, hearing_id).last_activity_at
    assert client.patch(f"/api/v1/jobs/{day.id}/segments/{ids[1]}", json={"corrected_text": "two"}).status_code == 200
    with Session(engine) as session:
        assert session.get(Hearing, hearing_id).last_activity_at == first


# --- the module's own helpers ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("counts", "state"),
    [
        ((0, 0, 0, 0), "none"),
        ((1, 1, 0, 0), "ready"),
        ((3, 3, 0, 0), "ready"),
        ((1, 0, 1, 0), "failed"),
        ((2, 0, 2, 0), "failed"),
        ((2, 1, 1, 0), "partial"),
        ((2, 0, 1, 1), "partial"),
        ((3, 1, 1, 1), "partial"),
        ((2, 1, 0, 1), "processing"),
        ((1, 0, 0, 1), "processing"),
    ],
)
def test_the_recording_state_by_counts(counts, state):
    total, complete, failed, processing = counts
    assert hearing_summary.recording_state(total, complete, failed, processing) == state


@pytest.mark.parametrize(
    ("title", "parts"),
    [
        ("Judgment: PA/1", ("Judgment", "PA/1")),
        ("A: B: C", ("A", "B: C")),
        ("Judgment", ("Judgment", None)),
        ("Judgment: ", ("Judgment", None)),
        ("", (None, None)),
        (None, (None, None)),
    ],
)
def test_the_parts_of_a_dictations_title(title, parts):
    assert hearing_summary.title_parts(title) == parts


def test_party_names_are_visible_until_the_redaction_is_built():
    assert hearing_summary.party_names_visible(IAC_JURISDICTION_ID) is True


def test_when_names_are_hidden_no_reference_is_shown_and_a_search_finds_nothing(client, engine, monkeypatch):
    """D12's hook: the field and ``q`` both follow ``party_names_visible``."""
    _hearing(engine)
    _dictation(engine)
    monkeypatch.setattr(hearing_summary, "party_names_visible", lambda _jurisdiction_id: False)

    body = _get(client)
    searched = _get(client, q="PA")

    assert {item["case_reference"] for item in body["items"]} == {None} and body["total"] == 2
    assert searched["items"] == [] and searched["total"] == 0


def test_the_route_needs_no_flag_and_writes_nothing(client, engine, monkeypatch):
    """Read-only: no flag, no audit row, nothing stored (the only write is the passage-count cache, and a warm cache has none)."""
    from transcribe_api.domain.models_dictation import AuditLog

    hearing_id = _hearing(engine)
    _day(engine, hearing_id)
    _warm(engine)
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("HEARING_RECORDS", "false")
    settings_dictation.get_settings.cache_clear()

    def snapshot():
        with Session(engine) as session:
            return [
                [
                    json.dumps(row.model_dump(mode="json"), sort_keys=True, default=str)
                    for row in session.exec(select(table)).all()
                ]
                for table in (Hearing, SpeechBatchJob, HearingWorkspace, Transcription, AuditLog)
            ]

    before = snapshot()
    assert _get(client)["total"] == 1
    assert snapshot() == before


# --- the sign-off report -----------------------------------------------------------------------------------------


def test_the_report_gives_every_item_a_status_and_the_counts_add_up_to_the_total(client, engine):
    _iac_row(engine)
    _populate(engine)
    _warm(engine)
    # Someone else's rows are counted too (the report is over everyone), and the page total is per caller.
    _hearing(engine, user_id=OTHER_USER)
    caller_total = _get(client, limit=100)["total"]

    with Session(engine) as session:
        report = hearing_summary.summary_report(session, dictation_enabled=True)

    assert report.blank == 0
    assert set(report.total) == set(STATUSES)
    assert sum(report.total.values()) == caller_total + 1
    assert sum(report.hearings.values()) + sum(report.dictations.values()) == sum(report.total.values())
    assert sum(report.dictations.values()) == 2  # the linked dictation is folded into its hearing's row
    assert report.hearings["attention"] == 1 and report.hearings["review"] >= 1 and report.dictations["issued"] == 1
    assert report.passages_unknown == 0


def test_the_report_reads_the_cache_only_and_says_how_many_counts_it_could_not_see(engine):
    _iac_row(engine)
    for _ in range(3):
        _day(engine, None, low=2)
    with Session(engine) as session:
        cold = hearing_summary.summary_report(session)
    assert cold.passages_unknown == 3 and cold.total["review"] == 0  # nothing was worked out, nothing was written

    _warm(engine)
    with Session(engine) as session:
        warm = hearing_summary.summary_report(session)
    assert warm.passages_unknown == 0 and warm.total["review"] == 3


def test_the_report_command_prints_counts_and_json_and_names_no_case(engine):
    _iac_row(engine)
    _populate(engine)
    _warm(engine)

    with Session(engine) as session:
        text = hearing_summary.run(["report"], session)
        as_json = json.loads(hearing_summary.run(["report", "--json"], session))

    assert "Needs review" in text and "Items with a blank or unknown status: 0" in text
    assert set(as_json) == {"hearings", "dictations", "total", "blank", "passages_unknown"}
    assert "PA/" not in text and "PA/" not in json.dumps(as_json)


def test_the_report_is_empty_on_an_empty_database(engine):
    with Session(engine) as session:
        report = hearing_summary.summary_report(session)

    assert sum(report.total.values()) == 0 and report.blank == 0


# --- the latency target ------------------------------------------------------------------------------------------


def test_a_page_of_twenty_in_five_hundred_hearings_of_three_days_is_under_half_a_second(client, engine):
    """The agreed target (section 6 item 8: a number to record, not a promise for production): p95 under 500 ms for a
    page of 20, warm cache, 500 hearings of 3 days each, on SQLite."""
    created = NOW - timedelta(days=30)
    entries = [
        {"id": f"seg_{n}", "speaker": "Judge", "text": "t", "start_time": n, "end_time": n + 1, "confidence": 0.4}
        for n in range(3)
    ]
    hearings_rows, job_rows = [], []
    for n in range(500):
        hearing = Hearing(
            user_id=USER_ID,
            jurisdiction_id=IAC_JURISDICTION_ID,
            metadata_={"case_reference": f"PA/{n:05d}/2026"},
            reference_key=f"pa{n:05d}2026",
            created_datetime=created + timedelta(minutes=n),
            updated_datetime=created + timedelta(minutes=n),
            last_activity_at=created + timedelta(minutes=n),
        )
        hearings_rows.append(hearing)
        for day in range(3):
            job_rows.append(
                SpeechBatchJob(
                    audio_url="https://client.example/ignored.wav",
                    status=JobStatus.SUCCEEDED,
                    user_id=USER_ID,
                    jurisdiction_id=IAC_JURISDICTION_ID,
                    hearing_id=hearing.id,
                    hearing_date=date(2026, 11, 1) + timedelta(days=day),
                    created_datetime=created,
                    updated_datetime=created,
                    dialogue_entries=entries,
                    audio_duration_seconds=60.0,
                )
            )
    with Session(engine) as session:
        session.add_all(hearings_rows)
        session.add_all(job_rows)
        session.commit()
    _warm(engine)

    client.get(URL)  # the first request builds the application's own caches
    timings = []
    for offset in range(0, 400, 20):
        started = time.perf_counter()
        body = client.get(URL, params={"limit": 20, "offset": offset}).json()
        timings.append(time.perf_counter() - started)
        assert len(body["items"]) == 20 and body["total"] == 500
    timings.sort()
    p95 = timings[int(len(timings) * 0.95) - 1]

    print(
        f"hearing-summary page of 20 over 500 hearings x 3 days: median {statistics.median(timings) * 1000:.0f} ms, p95 {p95 * 1000:.0f} ms"
    )
    assert p95 < 0.5

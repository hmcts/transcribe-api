"""DIAAT-554 part c (D2, D41): ``POST /api/live-transcription/submission`` with a ``hearing_id``.

The submission links the dictation it makes to a hearing the judge names, and always gives it the normalised case
reference it was made with. The hearing is checked **before anything is rendered or stored**: with
``hearing_records`` off, any body with a ``hearing_id`` is refused at once (404 ``hearing_records_off``), so the
route cannot be used to link a dictation or make a hearing durable while that storage is off; with it on, the
hearing must be the caller's, in the jurisdiction they work in (404 as R3 otherwise). A submission with no
``hearing_id`` is as it was, with its key set.

Real SQLite for the hearing, the transcription and its job; the blob store, the settings and the template are
the doubles of the other submission tests. "Nothing rendered" is the renderer not being called and no blob written.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from tests.unit.dictation.unit.api.test_live_transcription_submission_logging import (
    _MINIMAL_BODY,
    _make_blob_manager_mock,
    _make_user,
    _template_plan,
)
from tests.unit.jurisdiction_fixtures import IAC_JURISDICTION_ID
from tests.unit.recording.unit.async_upload_helpers import add_job, new_engine
from transcribe_api.domain import audit, hearings, interface_dictation
from transcribe_api.domain.models_dictation import AuditLog, Transcription, TranscriptionJob
from transcribe_api.domain.models_recording import Hearing, JobStatus, SpeechBatchJob
from transcribe_api.runtime import settings_dictation

URL = "/api/live-transcription/submission"
OTHER_USER = UUID("00000000-0000-4000-8000-0000000000b2")
OTHER_JURISDICTION = UUID("00000000-0000-4000-8000-0000000000c3")
T0 = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
REFERENCE = "PA/01234/2026"


@pytest.fixture
def engine(tmp_path, monkeypatch):
    from transcribe_api.api import routes_dictation
    from transcribe_api.runtime import db_connection

    engine = new_engine(tmp_path / "submission-link.db")
    monkeypatch.setattr(interface_dictation, "engine", engine)
    monkeypatch.setattr(routes_dictation, "get_engine", lambda: engine)
    monkeypatch.setattr(db_connection, "get_engine", lambda: engine)
    monkeypatch.setattr(audit, "get_engine", lambda: engine)
    yield engine
    engine.dispose()


@pytest.fixture
def records_on(monkeypatch):
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("HEARING_RECORDS", "true")
    settings_dictation.get_settings.cache_clear()


@pytest.fixture
def judge(as_user):
    user = _make_user(roles=["Judge"])
    as_user(user)
    return user


class Submission:
    """What a submission stores and renders: ``renderer`` and the blob store are doubles; the database is real."""

    def __init__(self, mocker, case_reference: str | None = REFERENCE):
        self.renderer = MagicMock(return_value=MagicMock(exists=MagicMock(return_value=False)))
        plan = dataclasses.replace(
            _template_plan(self.renderer), case_reference=case_reference, title=f"Decision: {case_reference}"
        )
        mocker.patch("transcribe_api.api.routes_dictation._uploaded_template_plan", return_value=plan)
        self.blob_manager = AsyncMock()
        self.blob_manager.create_blob_from_file = AsyncMock(return_value=True)
        self.blob_manager.set_blob_metadata = AsyncMock(return_value=True)
        context = _make_blob_manager_mock()
        context.__aenter__ = AsyncMock(return_value=self.blob_manager)
        mocker.patch("transcribe_api.api.routes_dictation.AsyncAzureBlobManager", return_value=context)
        settings = MagicMock(DIRECT_SDK_ACCESS=False, APP_URL="https://benchnotes.test")
        mocker.patch("transcribe_api.api.routes_dictation.get_settings", return_value=settings)

    @property
    def rendered(self) -> bool:
        return self.renderer.called

    @property
    def stored(self) -> bool:
        return self.blob_manager.create_blob_from_file.await_count > 0


@pytest.fixture
def submission(mocker):
    return Submission(mocker)


def _post(client, **extra):
    return client.post(URL, json={**_MINIMAL_BODY, **extra})


def _hearing(engine, *, user_id: UUID, jurisdiction_id: UUID = IAC_JURISDICTION_ID, **columns) -> UUID:
    hearing = Hearing(
        user_id=user_id,
        jurisdiction_id=jurisdiction_id,
        metadata_={"case_reference": REFERENCE},
        created_datetime=T0,
        updated_datetime=T0,
        last_activity_at=T0,
        **columns,
    )
    with Session(engine) as session:
        session.add(hearing)
        session.commit()
        return hearing.id


def _transcriptions(engine) -> list[Transcription]:
    with Session(engine) as session:
        return list(session.exec(select(Transcription)).all())


def _nothing_was_made(engine, submission) -> None:
    assert not submission.rendered and not submission.stored
    assert _transcriptions(engine) == []
    with Session(engine) as session:
        assert session.exec(select(TranscriptionJob)).all() == []


# --- with a hearing_id --------------------------------------------------------------------------------------------


def test_a_submission_into_the_judges_hearing_links_the_dictation_and_makes_it_durable(
    client, engine, records_on, judge, submission
):
    hearing_id = _hearing(engine, user_id=judge.id)

    response = _post(client, hearing_id=str(hearing_id))

    assert response.status_code == 200, response.text
    (row,) = _transcriptions(engine)
    assert str(row.id) == response.json()["transcription_id"]
    assert (row.hearing_id, row.reference_key, row.user_id, row.jurisdiction_id) == (
        hearing_id,
        "pa012342026",
        judge.id,
        IAC_JURISDICTION_ID,
    )
    with Session(engine) as session:
        hearing = session.get(Hearing, hearing_id)
        assert hearing.durable is True
        assert hearing.last_activity_at.replace(tzinfo=UTC) > T0 + timedelta(days=30)  # bumped (touch_activity)
        assert session.exec(select(TranscriptionJob)).one().transcription_id == row.id  # the document is made as ever
    assert submission.rendered and submission.stored


def test_a_hearing_of_another_judge_is_refused_before_anything_is_rendered_or_stored(
    client, engine, records_on, judge, submission
):
    theirs = _hearing(engine, user_id=OTHER_USER)

    response = _post(client, hearing_id=str(theirs))

    assert (response.status_code, response.json()["detail"]) == (404, "Hearing not found")
    _nothing_was_made(engine, submission)
    with Session(engine) as session:
        assert session.get(Hearing, theirs).durable is False  # not made durable, not touched
        (refusal,) = session.exec(select(AuditLog).where(AuditLog.event_type == "ACCESS_DENIED")).all()
    assert (refusal.outcome, refusal.object_id, refusal.user_id) == ("denied", str(theirs), str(judge.id))


def test_a_hearing_of_another_jurisdiction_is_refused_before_anything_is_rendered_or_stored(
    client, engine, records_on, judge, submission
):
    elsewhere = _hearing(engine, user_id=judge.id, jurisdiction_id=OTHER_JURISDICTION)

    response = _post(client, hearing_id=str(elsewhere))

    assert (response.status_code, response.json()["detail"]) == (404, "Hearing not found")
    _nothing_was_made(engine, submission)
    with Session(engine) as session:
        assert session.get(Hearing, elsewhere).durable is False
        (refusal,) = session.exec(select(AuditLog).where(AuditLog.event_type == "ACCESS_DENIED")).all()
    assert refusal.detail["jurisdiction_blocked"] is True


def test_an_unknown_hearing_is_the_same_404(client, engine, records_on, judge, submission):
    mine = _hearing(engine, user_id=OTHER_USER)
    answers = {_post(client, hearing_id=str(hearing_id)).json()["detail"] for hearing_id in (mine, uuid4())}

    assert answers == {"Hearing not found"}  # nobody can tell another's from none
    _nothing_was_made(engine, submission)


def test_with_the_flag_off_a_hearing_id_is_refused_at_once_and_nothing_is_rendered_stored_or_touched(
    client, engine, judge, submission
):
    hearing_id = _hearing(engine, user_id=judge.id)  # the judge's own: the flag is what refuses it

    response = _post(client, hearing_id=str(hearing_id))

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "hearing_records_off"
    _nothing_was_made(engine, submission)
    with Session(engine) as session:
        hearing = session.get(Hearing, hearing_id)
        assert (hearing.durable, hearing.last_activity_at.replace(tzinfo=UTC)) == (False, T0)
        assert session.exec(select(AuditLog).where(AuditLog.event_type == "ACCESS_DENIED")).all() == []


def test_the_flag_is_checked_before_the_hearing_so_it_says_nothing_about_whose_it_is(client, engine, judge, submission):
    theirs = _hearing(engine, user_id=OTHER_USER)

    response = _post(client, hearing_id=str(theirs))

    assert response.json()["detail"]["code"] == "hearing_records_off"
    _nothing_was_made(engine, submission)


def test_in_production_without_the_retention_agreement_a_hearing_id_is_refused_too(
    client, engine, judge, submission, monkeypatch
):
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("HEARING_RECORDS", "true")
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.delenv("HEARING_RETENTION_AGREED", raising=False)
    settings_dictation.get_settings.cache_clear()
    hearing_id = _hearing(engine, user_id=judge.id)

    response = _post(client, hearing_id=str(hearing_id))

    assert (response.status_code, response.json()["detail"]["code"]) == (404, "hearing_records_off")
    _nothing_was_made(engine, submission)


def test_a_submission_into_a_one_day_hearing_with_no_hearing_row_stores_it_first(
    client, engine, records_on, judge, submission
):
    day = add_job(
        engine,
        user_id=judge.id,
        hearing_id=None,
        hearing_date=None,
        status=JobStatus.SUCCEEDED,
        created_datetime=T0,
        source_blob_path=None,
        jurisdiction_id=IAC_JURISDICTION_ID,
        metadata_={"case_reference": REFERENCE},
    )

    response = _post(client, hearing_id=str(day.id))

    assert response.status_code == 200, response.text
    (row,) = _transcriptions(engine)
    assert row.hearing_id == day.id
    with Session(engine) as session:
        hearing = session.get(Hearing, day.id)
        assert (hearing.user_id, hearing.durable) == (judge.id, True)
        assert session.get(SpeechBatchJob, day.id).hearing_id == day.id


def test_a_hearing_deleted_after_the_check_does_not_lose_the_dictation(
    client, engine, records_on, judge, submission, mocker
):
    """The hearing went between the check and the save: the dictation is saved unlinked, and is its own row (D20)."""
    hearing_id = _hearing(engine, user_id=judge.id)
    mocker.patch.object(hearings, "store_for_dictation", return_value=None)

    response = _post(client, hearing_id=str(hearing_id))

    assert response.status_code == 200, response.text
    (row,) = _transcriptions(engine)
    assert (row.hearing_id, row.reference_key) == (None, "pa012342026")
    with Session(engine) as session:
        assert session.get(Hearing, hearing_id).durable is False


def test_a_link_the_database_refuses_saves_the_dictation_unlinked(
    client, engine, records_on, judge, submission, mocker
):
    """The foreign key refused the link (the hearing was deleted between the lock and the insert)."""
    hearing_id = _hearing(engine, user_id=judge.id)
    real_save = interface_dictation.save_transcription
    calls: list[UUID | None] = []

    def save(transcription, user_id, jurisdiction_id=None):
        calls.append(transcription.hearing_id)
        if transcription.hearing_id is not None:
            raise IntegrityError("INSERT", {}, Exception("foreign key"))
        return real_save(transcription, user_id, jurisdiction_id)

    mocker.patch("transcribe_api.api.routes_dictation.save_transcription", side_effect=save)

    response = _post(client, hearing_id=str(hearing_id))

    assert response.status_code == 200, response.text
    assert calls == [hearing_id, None]
    (row,) = _transcriptions(engine)
    assert (row.hearing_id, row.reference_key) == (None, "pa012342026")


# --- with no hearing_id: as it was, with the key set ---------------------------------------------------------------


def test_a_submission_with_no_hearing_id_is_unlinked_and_has_its_key(client, engine, records_on, judge, submission):
    hearing_id = _hearing(engine, user_id=judge.id)  # the same reference: nothing links it (D2)

    response = _post(client)

    assert response.status_code == 200, response.text
    (row,) = _transcriptions(engine)
    assert (row.hearing_id, row.reference_key, row.title) == (None, "pa012342026", f"Decision: {REFERENCE}")
    with Session(engine) as session:
        hearing = session.get(Hearing, hearing_id)
        assert (hearing.durable, hearing.last_activity_at.replace(tzinfo=UTC)) == (False, T0)


def test_the_key_is_set_with_the_flag_off_too(client, engine, judge, submission):
    assert _post(client).status_code == 200
    (row,) = _transcriptions(engine)
    assert (row.hearing_id, row.reference_key) == (None, "pa012342026")


def test_a_submission_with_a_null_hearing_id_is_the_same_as_none(client, engine, judge, submission):
    response = _post(client, hearing_id=None)

    assert response.status_code == 200, response.text
    assert [(t.hearing_id, t.reference_key) for t in _transcriptions(engine)] == [(None, "pa012342026")]


def test_a_submission_with_no_case_reference_has_no_key(client, engine, judge, mocker):
    Submission(mocker, case_reference=None)

    assert _post(client).status_code == 200
    (row,) = _transcriptions(engine)
    assert (row.hearing_id, row.reference_key) == (None, None)


def test_a_reference_that_normalises_to_nothing_has_no_key(client, engine, judge, mocker):
    Submission(mocker, case_reference=" / - ")

    assert _post(client).status_code == 200
    assert [t.reference_key for t in _transcriptions(engine)] == [None]


def test_the_title_is_what_the_plan_says_and_the_response_is_as_it_was(client, engine, judge, submission):
    response = _post(client)

    assert set(response.json()) == {
        "blob_path",
        "document_blob_path",
        "document_download_url",
        "transcription_id",
        "message",
    }
    (row,) = _transcriptions(engine)
    assert row.title == f"Decision: {REFERENCE}"


# --- the body ---------------------------------------------------------------------------------------------------


def test_a_hearing_id_that_is_not_a_uuid_is_422_and_nothing_is_made(client, engine, records_on, judge, submission):
    response = _post(client, hearing_id="not-a-uuid")

    assert response.status_code == 422
    _nothing_was_made(engine, submission)


def test_the_body_still_refuses_keys_it_does_not_know(client, engine, judge, submission):
    """The model is ``extra="forbid"``: a pod from before this release answers 422 to ``hearing_id`` the same way, which
    is why the web sends it only behind ``hearing_records`` (R1)."""
    response = _post(client, hearing_idd=str(uuid4()))

    assert response.status_code == 422
    _nothing_was_made(engine, submission)


def test_the_hearing_id_is_declared_optional_in_the_openapi(app):
    schema = app.openapi()["components"]["schemas"]["LiveTranscriptionSubmissionRequest"]
    assert "hearing_id" in schema["properties"] and "hearing_id" not in schema.get("required", [])

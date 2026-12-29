"""DIAAT-428: hearings with several recording days, through the real recording routes on SQLite.

POST /jobs makes a new one-day hearing (its id is the job's) or, with ``hearing_id`` and the
``multi_day_hearings`` flag on, adds a day to the caller's own hearing in the jurisdiction they work in
(anyone else's, or another jurisdiction's, is the 404 of an unknown hearing, and the refusal is audited).
GET /hearings lists one summary per hearing, without transcripts; GET /hearings/{id} returns every day's
transcript in order. A day's date can be changed (audited); deleting a day deletes its recording, and the
hearing with its last day; DELETE /hearings/{id} deletes every day and says so if one could not be.
DIAAT-459: a hearing's case reference can be changed, with the flag on or off (audited without it), and one
made from a recorder's file name before it could be typed shows the case number in the name.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlmodel import Session

from tests.unit.jurisdiction_fixtures import IAC_JURISDICTION_ID
from tests.unit.recording.blob_stores import install_memory_blob_storage, installed_memory_blob_storage
from tests.unit.recording.unit.async_upload_helpers import USER_ID, add_job, new_engine
from transcribe_api.api.app import create_app
from transcribe_api.domain.auth.app_token import Context
from transcribe_api.domain.auth.auth_models_recording import AuthenticatedUser
from transcribe_api.domain.auth.dependencies_recording import get_current_user
from transcribe_api.domain.hearings import find_hearing, name_hearing, store_unstored_hearing
from transcribe_api.domain.models_dictation import Transcription
from transcribe_api.domain.models_recording import (
    Hearing,
    HearingWorkspace,
    JobStatus,
    SpeechBatchJob,
    TranscriptionJobPart,
    User,
)
from transcribe_api.runtime import settings_dictation
from transcribe_api.runtime.blob_recording import AsyncAzureBlobManager
from transcribe_api.runtime.db_recording import get_session

OTHER_USER = UUID("00000000-0000-4000-8000-0000000000b2")
OTHER_JURISDICTION = UUID("00000000-0000-4000-8000-0000000000c3")
T0 = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
SPOKEN = "the appellant said something confidential"


@pytest.fixture
def engine(tmp_path):
    engine = new_engine(tmp_path / "hearings.db")
    yield engine
    engine.dispose()


@pytest.fixture
def multi_day(monkeypatch):
    monkeypatch.setenv("MULTI_DAY_HEARINGS", "true")
    settings_dictation.get_settings.cache_clear()


@pytest.fixture
def client(engine, monkeypatch, mocker):
    install_memory_blob_storage(monkeypatch)

    async def submitted(session, job, *, created=False):
        job.status = JobStatus.SUBMITTED
        session.add(job)
        session.commit()
        session.refresh(job)
        return job

    mocker.patch("transcribe_api.stt.submission.submit_existing_job", new=submitted)
    from transcribe_api.api.routes_recording import limiter

    limiter.reset()
    app = create_app()
    user = AuthenticatedUser(
        db_user=User(id=USER_ID, azure_user_id="oid", email="judge@example.test", role="Judge", name="Ivy Judge"),
        ctx=Context("IAC", "Judge"),
    )
    app.dependency_overrides[get_current_user] = lambda: user

    def session():
        with Session(engine) as s:
            yield s

    app.dependency_overrides[get_session] = session
    return TestClient(app, raise_server_exceptions=False)


def _hearing(engine, *, user_id: UUID = USER_ID, jurisdiction_id: UUID = IAC_JURISDICTION_ID, **metadata) -> UUID:
    hearing = Hearing(user_id=user_id, jurisdiction_id=jurisdiction_id, metadata_=metadata)
    with Session(engine) as session:
        session.add(hearing)
        session.commit()
        return hearing.id


def _day(
    engine, hearing_id: UUID | None, *, day: date | None = None, created: datetime = T0, **fields
) -> SpeechBatchJob:
    fields.setdefault("status", JobStatus.SUCCEEDED)
    if fields["status"] == JobStatus.SUCCEEDED:
        fields.setdefault(
            "dialogue_entries",
            [
                {
                    "id": "seg_1",
                    "speaker": "Speaker 1",
                    "text": SPOKEN,
                    "start_time": 0.0,
                    "end_time": 1.0,
                    "confidence": 0.5,
                }
            ],
        )
    return add_job(
        engine,
        hearing_id=hearing_id,
        hearing_date=day,
        created_datetime=created,
        source_blob_path=fields.pop("source_blob_path", None),
        jurisdiction_id=fields.pop("jurisdiction_id", IAC_JURISDICTION_ID),
        **fields,
    )


def _submit(client, **body):
    return client.post("/api/v1/jobs", json={"audio_url": "https://storage.example.com/a.wav", **body})


def _rows(audit_capture, action: str) -> list[dict]:
    return [row for row in audit_capture.rows if row["action"] == action]


def _job(engine, job_id) -> SpeechBatchJob | None:
    with Session(engine) as session:
        return session.get(SpeechBatchJob, UUID(str(job_id)))


# POST /jobs --------------------------------------------------------------------------------------------


def test_a_job_submitted_without_a_hearing_is_a_new_one_day_hearing_with_the_jobs_id(client, engine, audit_capture):
    response = _submit(
        client, metadata={"case_reference": "PA/1", "tribunal": "Taylor House", "audio_file_name": "day1.mp3"}
    )

    assert response.status_code == 201
    body = response.json()
    assert body["hearing_id"] == body["job_id"]
    with Session(engine) as session:
        hearing = session.get(Hearing, UUID(body["job_id"]))
        assert (hearing.user_id, hearing.jurisdiction_id) == (USER_ID, IAC_JURISDICTION_ID)
        assert hearing.metadata_ == {"case_reference": "PA/1", "tribunal": "Taylor House"}
    (submit,) = _rows(audit_capture, "job.submit")
    assert submit["detail"] == {"hearing_id": body["job_id"]}
    assert _rows(audit_capture, "hearing.add_recording") == []


def test_the_hearing_date_defaults_to_the_day_of_the_upload_in_london(client, engine, mocker):
    mocker.patch("transcribe_api.domain.hearings._now", return_value=datetime(2026, 7, 1, 23, 30, tzinfo=UTC))
    body = _submit(client).json()
    assert body["hearing_date"] == "2026-07-02"
    assert _job(engine, body["job_id"]).hearing_date == date(2026, 7, 2)


def test_the_hearing_date_can_be_given_and_any_date_is_accepted(client, engine):
    body = _submit(client, hearing_date="2019-02-28").json()
    assert body["hearing_date"] == "2019-02-28"


def test_an_old_submission_without_the_new_fields_works_as_before_with_the_flag_off(client, engine):
    response = _submit(client, locale="en-GB", metadata={"audio_file_name": "a.mp3"})
    assert response.status_code == 201
    assert response.json()["status"] == "submitted"


def test_a_recording_is_added_to_the_callers_own_hearing(client, engine, audit_capture, multi_day):
    hearing_id = _hearing(engine, case_reference="PA/1")
    _day(engine, hearing_id, day=date(2026, 11, 2))

    response = _submit(
        client, hearing_id=str(hearing_id), hearing_date="2026-11-03", metadata={"audio_file_name": "day2.mp3"}
    )

    assert response.status_code == 201
    body = response.json()
    assert (body["hearing_id"], body["hearing_date"]) == (str(hearing_id), "2026-11-03")
    assert _job(engine, body["job_id"]).hearing_id == hearing_id
    (added,) = _rows(audit_capture, "hearing.add_recording")
    assert (added["outcome"], added["object_type"], added["object_id"]) == ("success", "hearing", hearing_id)
    assert added["detail"] == {"job_id": body["job_id"]}
    (submit,) = _rows(audit_capture, "job.submit")
    assert submit["detail"] == {"hearing_id": str(hearing_id)}


def test_a_recording_can_be_added_while_another_day_is_still_processing(client, engine, multi_day):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, status=JobStatus.RUNNING)
    assert _submit(client, hearing_id=str(hearing_id)).status_code == 201


def test_a_recording_is_added_to_a_job_from_before_hearings_which_becomes_a_stored_hearing(client, engine, multi_day):
    legacy = _day(engine, None, created=datetime(2026, 7, 1, 23, 30, tzinfo=UTC))

    response = _submit(client, hearing_id=str(legacy.id))

    assert response.status_code == 201
    with Session(engine) as session:
        assert session.get(Hearing, legacy.id) is not None
        first = session.get(SpeechBatchJob, legacy.id)
        assert (first.hearing_id, first.hearing_date) == (legacy.id, date(2026, 7, 2))


@pytest.mark.parametrize("owner", ["another user", "another jurisdiction", "nobody"])
def test_a_recording_cannot_be_added_to_a_hearing_that_is_not_the_callers_here(
    client, engine, audit_capture, multi_day, owner
):
    if owner == "another user":
        hearing_id = _hearing(engine, user_id=OTHER_USER)
    elif owner == "another jurisdiction":
        hearing_id = _hearing(engine, jurisdiction_id=OTHER_JURISDICTION)
    else:
        hearing_id = uuid4()

    response = _submit(client, hearing_id=str(hearing_id))

    assert response.status_code == 404
    assert response.json()["detail"] == "Hearing not found"
    with Session(engine) as session:
        assert session.query(SpeechBatchJob).count() == 0
    assert _rows(audit_capture, "job.submit") == []
    if owner == "another user":
        (refused,) = _rows(audit_capture, "hearing.add_recording")
        assert (refused["outcome"], refused["object_type"], refused["object_id"], refused["detail"]) == (
            "denied", "hearing", hearing_id, {"reason": "not_owner"},
        )  # fmt: skip


def test_adding_a_recording_to_a_hearing_is_refused_while_the_flag_is_off(client, engine):
    hearing_id = _hearing(engine)
    response = _submit(client, hearing_id=str(hearing_id))
    assert response.status_code == 403
    with Session(engine) as session:
        assert session.query(SpeechBatchJob).count() == 0


# GET /hearings -----------------------------------------------------------------------------------------


def test_the_list_has_one_summary_per_hearing_with_its_days_and_no_transcript(client, engine):
    hearing_id = _hearing(engine, case_reference="PA/1", tribunal="Taylor House")
    day_2 = _day(
        engine,
        hearing_id,
        day=date(2026, 11, 3),
        created=T0,
        status=JobStatus.RUNNING,
        metadata_={"audio_file_name": "b.mp3"},
    )
    day_1 = _day(
        engine,
        hearing_id,
        day=date(2026, 11, 2),
        created=T0 - timedelta(hours=1),
        audio_duration_seconds=60.0,
        metadata_={"audio_file_name": "a.mp3"},
    )
    failed = _day(
        engine,
        hearing_id,
        day=date(2026, 11, 4),
        created=T0 - timedelta(hours=2),
        status=JobStatus.FAILED,
        error_message="Speech failed",
    )
    _day(engine, _hearing(engine, user_id=OTHER_USER), user_id=OTHER_USER)

    response = client.get("/api/v1/hearings")

    assert response.status_code == 200
    body = response.json()
    assert (body["total"], body["limit"], body["offset"]) == (1, 20, 0)
    (summary,) = body["hearings"]
    assert {k: summary[k] for k in ("hearing_id", "case_reference", "tribunal", "status", "day_count", "days_complete", "days_failed")} == {
        "hearing_id": str(hearing_id), "case_reference": "PA/1", "tribunal": "Taylor House", "status": "processing",
        "day_count": 3, "days_complete": 1, "days_failed": 1,
    }  # fmt: skip
    assert [(d["job_id"], d["day_number"], d["hearing_date"], d["status"]) for d in summary["days"]] == [
        (str(day_1.id), 1, "2026-11-02", "succeeded"),
        (str(day_2.id), 2, "2026-11-03", "running"),
        (str(failed.id), 3, "2026-11-04", "failed"),
    ]
    assert summary["days"][0]["audio_file_name"] == "a.mp3"
    assert summary["days"][0]["audio_duration_seconds"] == 60.0
    assert summary["days"][2]["error_message"] == "Speech failed"
    assert SPOKEN not in response.text and "dialogue_entries" not in response.text


def test_the_list_pages_and_includes_jobs_from_before_hearings(client, engine):
    _day(engine, None, created=T0 - timedelta(days=1))
    newest = _day(engine, _hearing(engine), created=T0)
    body = client.get("/api/v1/hearings", params={"limit": 1, "offset": 0}).json()
    assert body["total"] == 2
    assert [h["hearing_id"] for h in body["hearings"]] == [str(newest.hearing_id)]


def test_listing_is_not_a_view(client, engine, audit_capture):
    _day(engine, _hearing(engine))
    client.get("/api/v1/hearings")
    assert audit_capture.rows == []


# GET /hearings/{id} ------------------------------------------------------------------------------------


def test_a_hearing_has_every_days_transcript_in_order_and_one_view_is_audited(client, engine, audit_capture):
    hearing_id = _hearing(engine, case_reference="PA/1")
    day_2 = _day(engine, hearing_id, day=date(2026, 11, 3))
    day_1 = _day(engine, hearing_id, day=date(2026, 11, 2))

    response = client.get(f"/api/v1/hearings/{hearing_id}")

    assert response.status_code == 200
    body = response.json()
    assert (body["hearing_id"], body["status"], body["case_reference"], body["day_count"]) == (
        str(hearing_id),
        "completed",
        "PA/1",
        2,
    )
    assert [(d["job_id"], d["day_number"], d["hearing_date"], d["hearing_id"]) for d in body["days"]] == [
        (str(day_1.id), 1, "2026-11-02", str(hearing_id)),
        (str(day_2.id), 2, "2026-11-03", str(hearing_id)),
    ]
    assert body["days"][0]["dialogue_entries"][0]["text"] == SPOKEN
    assert body["days"][0]["needs_review"][0]["job_id"] == str(day_1.id)
    (view,) = audit_capture.rows
    assert (view["action"], view["object_type"], view["object_id"]) == ("transcript.view", "hearing", hearing_id)
    assert view["detail"] == {"job_ids": [str(day_1.id), str(day_2.id)]}


def test_one_day_of_a_hearing_can_be_asked_for(client, engine, audit_capture):
    hearing_id = _hearing(engine)
    day_1 = _day(engine, hearing_id, day=date(2026, 11, 2))
    day_2 = _day(engine, hearing_id, day=date(2026, 11, 3))

    body = client.get(f"/api/v1/hearings/{hearing_id}", params={"day": str(day_2.id)}).json()

    assert [(d["job_id"], d["day_number"], d["dialogue_entries"] is None) for d in body["days"]] == [
        (str(day_1.id), 1, True),
        (str(day_2.id), 2, False),
    ]
    (view,) = audit_capture.rows
    assert view["detail"] == {"job_ids": [str(day_2.id)]}
    assert client.get(f"/api/v1/hearings/{hearing_id}", params={"day": str(uuid4())}).status_code == 404


def test_a_hearing_with_nothing_transcribed_yet_is_not_a_view(client, engine, audit_capture):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, status=JobStatus.RUNNING)
    assert client.get(f"/api/v1/hearings/{hearing_id}").json()["status"] == "processing"
    assert audit_capture.rows == []


def test_a_job_from_before_hearings_is_a_hearing_with_its_id(client, engine):
    legacy = _day(engine, None, metadata_={"case_reference": "OLD/1"})
    body = client.get(f"/api/v1/hearings/{legacy.id}").json()
    assert (body["hearing_id"], body["case_reference"], [d["job_id"] for d in body["days"]]) == (
        str(legacy.id),
        "OLD/1",
        [str(legacy.id)],
    )


@pytest.mark.parametrize("owner", ["another user", "another jurisdiction"])
def test_someone_elses_hearing_is_not_found(client, engine, audit_capture, owner):
    if owner == "another user":
        hearing_id = _hearing(engine, user_id=OTHER_USER)
        _day(engine, hearing_id, user_id=OTHER_USER)
    else:
        hearing_id = _hearing(engine, jurisdiction_id=OTHER_JURISDICTION)
        _day(engine, hearing_id, jurisdiction_id=OTHER_JURISDICTION)

    response = client.get(f"/api/v1/hearings/{hearing_id}")

    assert response.status_code == 404
    assert SPOKEN not in response.text
    if owner == "another user":
        (refused,) = _rows(audit_capture, "transcript.view")
        assert (refused["outcome"], refused["object_type"], refused["object_id"]) == ("denied", "hearing", hearing_id)


# PATCH /jobs/{id}/hearing-date -------------------------------------------------------------------------


def test_a_days_date_is_changed_and_the_days_are_reordered(client, engine, audit_capture, multi_day):
    hearing_id = _hearing(engine)
    day_1 = _day(engine, hearing_id, day=date(2026, 11, 2))
    day_2 = _day(engine, hearing_id, day=date(2026, 11, 3))

    response = client.patch(f"/api/v1/jobs/{day_1.id}/hearing-date", json={"hearing_date": "2026-11-04"})

    assert response.status_code == 200
    assert [(d["job_id"], d["hearing_date"]) for d in response.json()["days"]] == [
        (str(day_2.id), "2026-11-03"),
        (str(day_1.id), "2026-11-04"),
    ]
    (edit,) = audit_capture.rows
    assert (edit["action"], edit["outcome"], edit["object_type"], edit["object_id"]) == (
        "hearing.edit",
        "success",
        "hearing",
        hearing_id,
    )
    assert edit["detail"] == {"kind": "hearing_date", "job_id": str(day_1.id)}


def test_changing_a_date_is_refused_while_the_flag_is_off(client, engine):
    day = _day(engine, _hearing(engine), day=date(2026, 11, 2))
    assert client.patch(f"/api/v1/jobs/{day.id}/hearing-date", json={"hearing_date": "2026-11-04"}).status_code == 403
    assert _job(engine, day.id).hearing_date == date(2026, 11, 2)


def test_someone_elses_day_cannot_be_redated(client, engine, multi_day):
    day = _day(engine, _hearing(engine, user_id=OTHER_USER), user_id=OTHER_USER, day=date(2026, 11, 2))
    assert client.patch(f"/api/v1/jobs/{day.id}/hearing-date", json={"hearing_date": "2026-11-04"}).status_code == 404
    assert _job(engine, day.id).hearing_date == date(2026, 11, 2)


# DELETE /jobs/{id} -------------------------------------------------------------------------------------


def test_deleting_a_day_deletes_its_recording_and_keeps_the_hearing(client, engine, audit_capture, multi_day):
    hearing_id = _hearing(engine)
    day_1 = _day(engine, hearing_id, day=date(2026, 11, 2))
    day_2 = _day(engine, hearing_id, day=date(2026, 11, 3))
    installed_memory_blob_storage().put(day_1.audio_blob_path, b"wav")

    assert client.delete(f"/api/v1/jobs/{day_1.id}").status_code == 204

    assert _job(engine, day_1.id) is None and _job(engine, day_2.id) is not None
    assert day_1.audio_blob_path not in installed_memory_blob_storage()
    with Session(engine) as session:
        assert session.get(Hearing, hearing_id) is not None
    (deleted,) = audit_capture.rows
    assert (deleted["action"], deleted["object_id"], deleted["detail"]) == (
        "job.delete",
        day_1.id,
        {"hearing_id": str(hearing_id)},
    )


def test_deleting_the_last_day_deletes_the_hearing(client, engine, multi_day):
    hearing_id = _hearing(engine)
    day = _day(engine, hearing_id)
    assert client.delete(f"/api/v1/jobs/{day.id}").status_code == 204
    with Session(engine) as session:
        assert session.get(Hearing, hearing_id) is None


def test_deleting_the_last_day_keeps_a_durable_hearing_with_its_workspace_and_dictation(client, engine, multi_day):
    hearing_id = _hearing(engine)
    day = _day(engine, hearing_id)
    with Session(engine) as session:
        session.get(Hearing, hearing_id).durable = True
        session.add(HearingWorkspace(hearing_id=hearing_id, transcript={}, form_data={}, updated_by=USER_ID))
        dictation = Transcription(user_id=USER_ID, jurisdiction_id=IAC_JURISDICTION_ID, hearing_id=hearing_id)
        session.add(dictation)
        session.commit()
        dictation_id = dictation.id

    assert client.delete(f"/api/v1/jobs/{day.id}").status_code == 204

    assert _job(engine, day.id) is None
    with Session(engine) as session:
        assert session.get(Hearing, hearing_id) is not None
        assert session.get(HearingWorkspace, hearing_id) is not None
        assert session.get(Transcription, dictation_id).hearing_id == hearing_id


def test_an_explicit_hearing_delete_removes_a_durable_hearing_with_a_workspace(client, engine, multi_day):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id)
    with Session(engine) as session:
        session.get(Hearing, hearing_id).durable = True
        session.add(HearingWorkspace(hearing_id=hearing_id, transcript={}, form_data={}, updated_by=USER_ID))
        session.commit()

    assert client.delete(f"/api/v1/hearings/{hearing_id}").status_code == 204

    with Session(engine) as session:
        assert session.get(Hearing, hearing_id) is None


def test_a_one_day_hearing_is_deleted_with_the_flag_off(client, engine):
    hearing_id = _hearing(engine)
    day = _day(engine, hearing_id)
    assert client.delete(f"/api/v1/jobs/{day.id}").status_code == 204
    with Session(engine) as session:
        assert session.get(Hearing, hearing_id) is None


def test_deleting_one_day_of_several_is_refused_while_the_flag_is_off(client, engine):
    hearing_id = _hearing(engine)
    day = _day(engine, hearing_id)
    _day(engine, hearing_id)
    assert client.delete(f"/api/v1/jobs/{day.id}").status_code == 403
    assert _job(engine, day.id) is not None


# DELETE /hearings/{id} ---------------------------------------------------------------------------------


def test_deleting_a_hearing_deletes_every_day(client, engine, audit_capture):
    hearing_id = _hearing(engine)
    days = [_day(engine, hearing_id, day=date(2026, 11, d)) for d in (2, 3)]
    for day in days:
        installed_memory_blob_storage().put(day.audio_blob_path, b"wav")

    assert client.delete(f"/api/v1/hearings/{hearing_id}").status_code == 204

    assert all(_job(engine, d.id) is None for d in days)
    with Session(engine) as session:
        assert session.get(Hearing, hearing_id) is None
    (deleted,) = _rows(audit_capture, "hearing.delete")
    assert (deleted["outcome"], deleted["object_type"], deleted["object_id"]) == ("success", "hearing", hearing_id)
    assert sorted(r["object_id"] for r in _rows(audit_capture, "job.delete")) == sorted(d.id for d in days)


def test_a_day_that_cannot_be_deleted_keeps_it_and_the_hearing_and_the_delete_can_be_repeated(
    client, engine, mocker, audit_capture
):
    hearing_id = _hearing(engine)
    day_1 = _day(engine, hearing_id, day=date(2026, 11, 2))
    day_2 = _day(engine, hearing_id, day=date(2026, 11, 3))
    real_delete = AsyncAzureBlobManager.delete_blob

    async def refuse_day_2(manager, name, *args, **kwargs):
        if name == day_2.audio_blob_path:
            raise OSError("storage down")
        return await real_delete(manager, name, *args, **kwargs)

    mocker.patch.object(AsyncAzureBlobManager, "delete_blob", new=refuse_day_2)
    response = client.delete(f"/api/v1/hearings/{hearing_id}")

    assert response.status_code == 502
    assert _job(engine, day_1.id) is None and _job(engine, day_2.id) is not None
    with Session(engine) as session:
        assert session.get(Hearing, hearing_id) is not None
    (failed,) = _rows(audit_capture, "hearing.delete")
    assert failed["outcome"] == "failed"

    mocker.patch.object(AsyncAzureBlobManager, "delete_blob", new=real_delete)
    assert client.delete(f"/api/v1/hearings/{hearing_id}").status_code == 204
    with Session(engine) as session:
        assert session.get(Hearing, hearing_id) is None


def test_someone_elses_hearing_cannot_be_deleted(client, engine):
    hearing_id = _hearing(engine, user_id=OTHER_USER)
    day = _day(engine, hearing_id, user_id=OTHER_USER)
    assert client.delete(f"/api/v1/hearings/{hearing_id}").status_code == 404
    assert _job(engine, day.id) is not None


# GET /hearings/{id}/history ----------------------------------------------------------------------------


def test_the_history_of_a_hearing_covers_the_hearing_its_days_and_the_days_deleted_from_it(client, engine):
    from transcribe_api.domain.models_dictation import AuditLog

    hearing_id = _hearing(engine)
    day = _day(engine, hearing_id)
    deleted_day, unrelated = uuid4(), _day(engine, _hearing(engine))
    rows = [
        ("job.submit", deleted_day, "job", {"hearing_id": str(hearing_id)}),
        ("transcript.view", deleted_day, "job", None),
        ("hearing.add_recording", hearing_id, "hearing", {"job_id": str(day.id)}),
        ("job.submit", day.id, "job", {"hearing_id": str(hearing_id)}),
        ("transcript.edit", day.id, "job", {"kind": "segment", "segment": "seg_1"}),
        ("job.delete", deleted_day, "job", {"hearing_id": str(hearing_id)}),
        ("hearing.edit", hearing_id, "hearing", {"kind": "hearing_date", "job_id": str(day.id)}),
        ("transcript.view", unrelated.id, "job", None),
    ]
    with Session(engine) as session:
        for i, (action, object_id, object_type, detail) in enumerate(rows):
            session.add(
                AuditLog(
                    timestamp=T0 + timedelta(minutes=i), event_type=action, user_id=str(USER_ID), outcome="success",
                    object_type=object_type, object_id=str(object_id), detail=detail, active_role="Judge",
                )
            )  # fmt: skip
        session.commit()

    response = client.get(f"/api/v1/hearings/{hearing_id}/history")

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 7
    assert [(item["action"], item["job_id"]) for item in body["items"]] == [
        ("hearing.edit", str(day.id)),
        ("job.delete", str(deleted_day)),
        ("transcript.edit", str(day.id)),
        ("job.submit", str(day.id)),
        ("hearing.add_recording", str(day.id)),
        ("transcript.view", str(deleted_day)),
        ("job.submit", str(deleted_day)),
    ]
    assert body["items"][0]["actor_label"] == "Ivy Judge"


def test_someone_elses_hearing_has_no_history_here(client, engine):
    hearing_id = _hearing(engine, user_id=OTHER_USER)
    _day(engine, hearing_id, user_id=OTHER_USER)
    assert client.get(f"/api/v1/hearings/{hearing_id}/history").status_code == 404


def _audit_row(engine, action: str, object_id: UUID, object_type: str, *, user_id: UUID = USER_ID, minute: int = 0):
    from transcribe_api.domain.models_dictation import AuditLog

    with Session(engine) as session:
        session.add(
            AuditLog(
                timestamp=T0 + timedelta(minutes=minute), event_type=action, user_id=str(user_id), outcome="success",
                object_type=object_type, object_id=str(object_id), detail={"format": "docx", "scope": "all"},
                active_role="Judge",
            )
        )  # fmt: skip
        session.commit()


def test_a_transcript_export_is_in_the_history_of_its_hearing_and_dictation_s_download_is_not(client, engine):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id)
    _audit_row(engine, "transcript.export", hearing_id, "hearing", minute=1)
    # Dictation's /download writes the same action name for a document: not a recording's history.
    _audit_row(engine, "transcript.export", hearing_id, "document", minute=2)

    body = client.get(f"/api/v1/hearings/{hearing_id}/history").json()

    assert [(item["action"], item["actor_label"], item["outcome"]) for item in body["items"]] == [
        ("transcript.export", "Ivy Judge", "success")
    ]
    assert body["total"] == 1


def test_a_transcript_export_of_someone_elses_hearing_is_not_listed_to_anyone_else(client, engine):
    hearing_id = _hearing(engine, user_id=OTHER_USER)
    _day(engine, hearing_id, user_id=OTHER_USER)
    _audit_row(engine, "transcript.export", hearing_id, "hearing", user_id=OTHER_USER)

    assert client.get(f"/api/v1/hearings/{hearing_id}/history").status_code == 404


def test_the_hearing_actions_are_in_the_audit_vocabulary_and_the_history():
    from typing import get_args

    from transcribe_api.domain.audit_recording import AuditAction, AuditObjectType
    from transcribe_api.domain.job_history import HISTORY_ACTIONS, HISTORY_OBJECT_TYPES
    from transcribe_api.runtime.telemetry_schema import AUDIT_ACTIONS_APP

    actions = {"hearing.add_recording", "hearing.edit", "hearing.delete", "transcript.export"}
    assert actions <= set(get_args(AuditAction)) & set(AUDIT_ACTIONS_APP) & set(HISTORY_ACTIONS)
    assert "hearing" in set(get_args(AuditObjectType)) & set(HISTORY_OBJECT_TYPES)


def test_an_idempotent_replay_adds_nothing_to_the_hearing_it_names(client, engine, audit_capture, multi_day):
    first = _submit(client, idempotency_key="k1").json()
    other = _hearing(engine)
    audit_capture.inserts.clear()

    replay = _submit(client, idempotency_key="k1", hearing_id=str(other))

    assert replay.status_code == 201 and replay.json()["job_id"] == first["job_id"]
    assert _rows(audit_capture, "hearing.add_recording") == []
    (submit,) = _rows(audit_capture, "job.submit")
    assert submit["detail"] == {"replayed": True}


def test_a_hearing_that_gained_a_day_while_it_was_deleted_is_kept_and_the_delete_says_so(client, engine, mocker):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id)
    mocker.patch("transcribe_api.api.routes_recording.delete_hearing_records", return_value=None)
    assert client.delete(f"/api/v1/hearings/{hearing_id}").status_code == 502


def test_asking_for_one_day_loads_only_that_days_transcript(client, engine):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, day=date(2026, 11, 2))
    day_2 = _day(engine, hearing_id, day=date(2026, 11, 3))
    body = client.get(f"/api/v1/hearings/{hearing_id}", params={"day": str(day_2.id)}).json()
    assert body["days"][1]["dialogue_entries"][0]["text"] == SPOKEN


# Progress (DIAAT-435) ----------------------------------------------------------------------------------


def _parts(engine, job_id: UUID, statuses: list[JobStatus]) -> None:
    with Session(engine) as session:
        for index, status in enumerate(statuses, start=1):
            session.add(
                TranscriptionJobPart(
                    job_id=job_id,
                    part_index=index,
                    part_count=len(statuses),
                    offset_seconds=0.0,
                    duration_seconds=1.0,
                    cut_kind="start",
                    status=status.value,
                )
            )
        session.commit()


def _progress_days(engine, hearing_id: UUID) -> tuple[SpeechBatchJob, SpeechBatchJob, SpeechBatchJob]:
    """A day transcribed in parts (2 of 3 done), a day being prepared by the worker, and a finished day."""
    submitted_at = T0 + timedelta(minutes=5)
    in_parts = _day(engine, hearing_id, day=date(2026, 11, 2), status=JobStatus.RUNNING, submitted_at=submitted_at)
    _parts(engine, in_parts.id, [JobStatus.SUCCEEDED, JobStatus.RUNNING, JobStatus.SUCCEEDED])
    preparing = _day(
        engine,
        hearing_id,
        day=date(2026, 11, 3),
        status=JobStatus.PENDING,
        source_blob_path=f"incoming/{USER_ID}/x.mp3",
        preparation_attempts=1,
    )
    done = _day(engine, hearing_id, day=date(2026, 11, 4), batch_job_id="b", submitted_at=submitted_at)
    return in_parts, preparing, done


IN_PARTS = {"stage": "transcribing", "parts_total": 3, "parts_done": 2, "submitted_at": "2026-11-02T09:05:00"}
PREPARING = {"stage": "preparing", "parts_total": None, "parts_done": 0, "submitted_at": None}
DONE = {"stage": "completed", "parts_total": 1, "parts_done": 1, "submitted_at": "2026-11-02T09:05:00"}


def _without_zone(progress: dict) -> dict:
    # SQLite gives back naive timestamps; Postgres gives them with their offset.
    at = progress["submitted_at"]
    return {**progress, "submitted_at": at and at.removesuffix("+00:00")}


def test_a_job_says_its_stage_and_how_many_of_its_parts_are_done(client, engine):
    in_parts, preparing, done = _progress_days(engine, _hearing(engine))
    assert _without_zone(client.get(f"/api/v1/jobs/{in_parts.id}").json()["progress"]) == IN_PARTS
    assert _without_zone(client.get(f"/api/v1/jobs/{preparing.id}").json()["progress"]) == PREPARING
    assert _without_zone(client.get(f"/api/v1/jobs/{done.id}").json()["progress"]) == DONE


def test_every_job_of_the_list_says_its_progress(client, engine):
    in_parts, preparing, done = _progress_days(engine, _hearing(engine))
    jobs = {j["job_id"]: _without_zone(j["progress"]) for j in client.get("/api/v1/jobs").json()["jobs"]}
    assert jobs == {str(in_parts.id): IN_PARTS, str(preparing.id): PREPARING, str(done.id): DONE}


def test_every_day_of_a_hearing_and_of_the_hearing_list_says_its_progress(client, engine):
    hearing_id = _hearing(engine)
    _progress_days(engine, hearing_id)
    detail = client.get(f"/api/v1/hearings/{hearing_id}").json()
    assert [_without_zone(d["progress"]) for d in detail["days"]] == [IN_PARTS, PREPARING, DONE]
    (summary,) = client.get("/api/v1/hearings").json()["hearings"]
    assert [_without_zone(d["progress"]) for d in summary["days"]] == [IN_PARTS, PREPARING, DONE]


def test_the_parts_of_every_day_listed_are_read_in_one_query(client, engine):
    for _ in range(3):
        _progress_days(engine, _hearing(engine))
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        assert client.get("/api/v1/hearings").status_code == 200
        hearings_reads = sum("transcription_job_part" in s for s in statements)
        statements.clear()
        assert client.get("/api/v1/jobs").status_code == 200
        jobs_reads = sum("transcription_job_part" in s for s in statements)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert (hearings_reads, jobs_reads) == (1, 1)


# No transcripts in lists (DIAAT-457) -------------------------------------------------------------------

TRANSCRIPT_COLUMNS = ("transcription_job.dialogue_entries", "transcription_job.baseline_transcript")
LIST_ONLY_FIELDS = ("dialogue_entries", "accuracy", "needs_review")


def _statements(engine, request) -> list[str]:
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        assert request().status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", record)
    return statements


def _reads_a_transcript(statements: list[str]) -> bool:
    return any(column in s for s in statements for column in TRANSCRIPT_COLUMNS)


def _transcribed_day(engine, hearing_id: UUID | None, **fields) -> SpeechBatchJob:
    return _day(engine, hearing_id, baseline_transcript=SPOKEN, **fields)


def test_the_job_list_has_no_transcript_nor_anything_worked_out_from_one(client, engine):
    done = _transcribed_day(
        engine, _hearing(engine), metadata_={"audio_file_name": "a.mp3"}, audio_duration_seconds=60.0
    )
    running = _day(engine, _hearing(engine), status=JobStatus.RUNNING)

    response = client.get("/api/v1/jobs")

    jobs = {job["job_id"]: job for job in response.json()["jobs"]}
    assert set(jobs) == {str(done.id), str(running.id)}
    assert SPOKEN not in response.text
    assert not any(field in job for job in jobs.values() for field in LIST_ONLY_FIELDS)
    listed = jobs[str(done.id)]
    assert (listed["status"], listed["metadata"]["audio_file_name"], listed["audio_duration_seconds"]) == (
        "succeeded",
        "a.mp3",
        60.0,
    )


def test_listing_jobs_or_hearings_does_not_read_a_transcript_from_the_database(client, engine):
    hearing_id = _hearing(engine)
    _transcribed_day(engine, hearing_id, day=date(2026, 11, 2))
    _transcribed_day(engine, hearing_id, day=date(2026, 11, 3))
    _transcribed_day(engine, None)

    assert not _reads_a_transcript(_statements(engine, lambda: client.get("/api/v1/jobs")))
    assert not _reads_a_transcript(_statements(engine, lambda: client.get("/api/v1/hearings")))


def test_a_job_still_has_its_transcript_and_what_is_worked_out_from_it(client, engine):
    job = _transcribed_day(engine, _hearing(engine))

    body = client.get(f"/api/v1/jobs/{job.id}").json()

    assert body["dialogue_entries"][0]["text"] == SPOKEN
    assert body["accuracy"]["words_transcribed"] == len(SPOKEN.split())
    assert body["accuracy"]["has_baseline"] is True
    assert body["accuracy"]["baseline_word_error_rate"] == 0.0
    assert [(item["start_time"], item["job_id"]) for item in body["needs_review"]] == [(0.0, str(job.id))]


def test_a_hearing_can_be_asked_for_without_any_transcript_and_that_is_not_a_view(client, engine, audit_capture):
    hearing_id = _hearing(engine, case_reference="PA/1")
    day_1 = _transcribed_day(engine, hearing_id, day=date(2026, 11, 2))
    day_2 = _transcribed_day(engine, hearing_id, day=date(2026, 11, 3))

    url = f"/api/v1/hearings/{hearing_id}"
    statements = _statements(engine, lambda: client.get(url, params={"transcripts": "false"}))
    body = client.get(url, params={"transcripts": "false"}).json()

    assert not _reads_a_transcript(statements)
    assert (body["case_reference"], body["status"], body["days_complete"]) == ("PA/1", "completed", 2)
    assert [(d["job_id"], d["status"], d["dialogue_entries"], d["accuracy"]) for d in body["days"]] == [
        (str(day_1.id), "succeeded", None, None),
        (str(day_2.id), "succeeded", None, None),
    ]
    assert audit_capture.rows == []


def test_one_day_of_a_hearing_reads_only_that_days_transcript_with_its_accuracy(client, engine):
    hearing_id = _hearing(engine)
    other = {"id": "seg_x", "speaker": "S", "text": "other day", "start_time": 0.0, "end_time": 1.0}
    _transcribed_day(engine, hearing_id, day=date(2026, 11, 2), dialogue_entries=[other])
    day_2 = _transcribed_day(engine, hearing_id, day=date(2026, 11, 3))

    url = f"/api/v1/hearings/{hearing_id}"
    statements = _statements(engine, lambda: client.get(url, params={"day": str(day_2.id)}))
    body = client.get(url, params={"day": str(day_2.id)}).json()

    assert sum("transcription_job.dialogue_entries" in s for s in statements) == 1
    assert body["days"][0]["dialogue_entries"] is None
    assert body["days"][1]["dialogue_entries"][0]["text"] == SPOKEN
    assert body["days"][1]["accuracy"]["words_transcribed"] == len(SPOKEN.split())


# DIAAT-459: what a recording's file name says, and where each day is in its hearing. Made-up names only.

AFTERNOON = "ABC1-000-1234567-2024_2026-12-01-14.05.30.000-UTC_0.mp4"
MORNING_FILE_2 = "ABC1-000-1234567-2024_2026-12-01-10.02.11.000-UTC_1.mp4"


def test_a_recording_with_no_date_given_is_dated_as_its_name_says_in_london(client, engine):
    body = _submit(
        client, metadata={"audio_file_name": "ABC1-000-1234567-2024_2026-07-01-23.30.00.000-UTC_0.mp4"}
    ).json()
    assert body["hearing_date"] == "2026-07-02"
    assert _job(engine, body["job_id"]).hearing_date == date(2026, 7, 2)


def test_a_date_given_is_kept_whatever_the_name_says(client, engine):
    body = _submit(client, hearing_date="2026-12-03", metadata={"audio_file_name": AFTERNOON}).json()
    assert body["hearing_date"] == "2026-12-03"


def test_a_recording_added_to_a_hearing_with_no_date_given_is_dated_as_its_name_says(client, engine, multi_day):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, day=date(2026, 11, 30))
    body = _submit(client, hearing_id=str(hearing_id), metadata={"audio_file_name": AFTERNOON}).json()
    assert body["hearing_date"] == "2026-12-01"


@pytest.mark.parametrize("route", ["submit", "job", "job list", "accept"])
def test_every_job_says_what_its_name_says(client, engine, route):
    if route == "submit":
        body = _submit(client, metadata={"audio_file_name": AFTERNOON}).json()
    else:
        job = _day(engine, _hearing(engine), day=date(2026, 12, 1), metadata_={"audio_file_name": AFTERNOON})
        if route == "job":
            body = client.get(f"/api/v1/jobs/{job.id}").json()
        elif route == "job list":
            (body,) = client.get("/api/v1/jobs").json()["jobs"]
        else:
            body = client.post(f"/api/v1/jobs/{job.id}/segments/seg_1/accept").json()
    assert (body["recording_started_at"], body["recording_file_index"]) == ("2026-12-01T14:05:30+00:00", 0)


def test_a_job_whose_name_says_nothing_says_nothing(client, engine):
    plain = _day(engine, _hearing(engine), metadata_={"audio_file_name": "a.mp3"})
    unnamed = _day(engine, _hearing(engine), metadata_={})
    for job in (plain, unnamed):
        body = client.get(f"/api/v1/jobs/{job.id}").json()
        assert (body["recording_started_at"], body["recording_file_index"]) == (None, None)


@pytest.mark.parametrize("route", ["list", "hearing", "one day", "no transcripts", "date change"])
def test_every_day_of_a_hearing_says_where_it_is_and_what_its_name_says(client, engine, request, route):
    hearing_id = _hearing(engine)
    on = date(2026, 12, 1)
    afternoon = _day(engine, hearing_id, day=on, created=T0, metadata_={"audio_file_name": AFTERNOON})
    morning = _day(
        engine, hearing_id, day=on, created=T0 + timedelta(hours=1), metadata_={"audio_file_name": MORNING_FILE_2}
    )
    unnamed = _day(engine, hearing_id, day=date(2026, 12, 2), created=T0, metadata_={"audio_file_name": "b.mp3"})

    if route == "list":
        days = client.get("/api/v1/hearings").json()["hearings"][0]["days"]
    elif route == "hearing":
        days = client.get(f"/api/v1/hearings/{hearing_id}").json()["days"]
    elif route == "one day":
        days = client.get(f"/api/v1/hearings/{hearing_id}", params={"day": str(morning.id)}).json()["days"]
    elif route == "no transcripts":
        days = client.get(f"/api/v1/hearings/{hearing_id}", params={"transcripts": "false"}).json()["days"]
    else:
        request.getfixturevalue("multi_day")
        answer = client.patch(f"/api/v1/jobs/{unnamed.id}/hearing-date", json={"hearing_date": "2026-12-02"})
        days = answer.json()["days"]

    fields = ("day_number", "hearing_day_number", "recording_number", "recordings_on_day")
    assert [(d["job_id"], *(d[f] for f in fields)) for d in days] == [
        (str(morning.id), 1, 1, 1, 2),
        (str(afternoon.id), 2, 1, 2, 2),
        (str(unnamed.id), 3, 2, 1, 1),
    ]
    assert [(d["recording_started_at"], d["recording_file_index"]) for d in days] == [
        ("2026-12-01T10:02:11+00:00", 1),
        ("2026-12-01T14:05:30+00:00", 0),
        (None, None),
    ]


def test_a_day_moved_to_another_date_takes_its_place_among_that_dates_recordings(client, engine, multi_day):
    hearing_id = _hearing(engine)
    on = date(2026, 12, 1)
    afternoon = _day(engine, hearing_id, day=on, created=T0, metadata_={"audio_file_name": AFTERNOON})
    morning = _day(engine, hearing_id, day=on, created=T0, metadata_={"audio_file_name": MORNING_FILE_2})
    moved = _day(
        engine,
        hearing_id,
        day=date(2026, 12, 2),
        created=datetime(2026, 12, 2, 12, 0, tzinfo=UTC),
        metadata_={"audio_file_name": "b.mp3"},
    )

    days = client.patch(f"/api/v1/jobs/{moved.id}/hearing-date", json={"hearing_date": "2026-12-01"}).json()["days"]

    places = [(d["job_id"], d["hearing_day_number"], d["recording_number"], d["recordings_on_day"]) for d in days]
    assert places == [
        (str(morning.id), 1, 1, 3),
        (str(afternoon.id), 1, 2, 3),
        (str(moved.id), 1, 3, 3),
    ]


# PATCH /hearings/{id}/case-reference (DIAAT-459) -------------------------------------------------------

MADE_FROM_AFTERNOON = "ABC1-000-1234567-2024/2026-12-01-14.05.30.000-UTC/0"


def _stored_reference(engine, hearing_id: UUID) -> object:
    with Session(engine) as session:
        return session.get(Hearing, hearing_id).metadata_.get("case_reference")


def _rename(client, hearing_id, case_reference):
    return client.patch(f"/api/v1/hearings/{hearing_id}/case-reference", json={"case_reference": case_reference})


@pytest.mark.parametrize("flag", ["on", "off"])
def test_a_hearings_case_reference_is_changed_and_audited_without_it(client, engine, audit_capture, request, flag):
    if flag == "on":
        request.getfixturevalue("multi_day")
    hearing_id = _hearing(engine, case_reference=MADE_FROM_AFTERNOON, tribunal="Taylor House")
    _day(engine, hearing_id, metadata_={"case_reference": MADE_FROM_AFTERNOON, "audio_file_name": AFTERNOON})

    response = _rename(client, hearing_id, "  PA/12345/2026 ")

    assert response.status_code == 200
    assert (response.json()["case_reference"], response.json()["tribunal"]) == ("PA/12345/2026", "Taylor House")
    (listed,) = client.get("/api/v1/hearings").json()["hearings"]
    assert listed["case_reference"] == _stored_reference(engine, hearing_id) == "PA/12345/2026"
    (edit,) = _rows(audit_capture, "hearing.edit")
    assert (edit["outcome"], edit["object_type"], edit["object_id"], edit["detail"]) == (
        "success",
        "hearing",
        hearing_id,
        {"kind": "case_reference"},
    )
    assert "PA/12345/2026" not in repr(audit_capture.rows)


@pytest.mark.parametrize(
    ("typed", "kept"),
    [
        ("x" * 200, "x" * 200),
        ("  " + "x" * 200 + "\u00a0", "x" * 200),
        ("Llys Cyflogaeth – 1234567/2024 (Ail)", "Llys Cyflogaeth – 1234567/2024 (Ail)"),
        ("1", "1"),
    ],
)
def test_a_case_reference_is_kept_as_typed_less_the_spaces_at_its_ends(client, engine, typed, kept):
    hearing_id = _hearing(engine, case_reference="PA/1/2026")
    _day(engine, hearing_id)
    assert _rename(client, hearing_id, typed).status_code == 200
    assert _stored_reference(engine, hearing_id) == kept


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"case_reference": None},
        {"case_reference": 12},
        {"case_reference": ""},
        {"case_reference": " \t "},
        {"case_reference": "x" * 201},
        {"case_reference": "PA/1\n2026"},
        {"case_reference": "PA/1\t2026"},
        {"case_reference": "PA/1\x002026"},
        {"case_reference": "PA/1\u20282026"},
        {"case_reference": "PA/1\u202e2026"},
    ],
)
def test_a_case_reference_that_is_not_one_line_of_1_to_200_characters_is_refused(client, engine, audit_capture, body):
    hearing_id = _hearing(engine, case_reference="PA/1/2026")
    _day(engine, hearing_id)

    response = client.patch(f"/api/v1/hearings/{hearing_id}/case-reference", json=body)

    assert response.status_code == 422
    assert _stored_reference(engine, hearing_id) == "PA/1/2026"
    assert _rows(audit_capture, "hearing.edit") == []


def test_a_case_reference_with_half_of_a_character_is_refused(client, engine):
    hearing_id = _hearing(engine, case_reference="PA/1/2026")
    _day(engine, hearing_id)

    response = client.patch(
        f"/api/v1/hearings/{hearing_id}/case-reference",
        content=b'{"case_reference": "PA/1\\ud8002026"}',
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 422
    assert _stored_reference(engine, hearing_id) == "PA/1/2026"


@pytest.mark.parametrize("owner", ["another user", "another jurisdiction"])
def test_someone_elses_hearing_cannot_be_renamed(client, engine, audit_capture, owner):
    if owner == "another user":
        hearing_id = _hearing(engine, user_id=OTHER_USER, case_reference="PA/1/2026")
        _day(engine, hearing_id, user_id=OTHER_USER)
    else:
        hearing_id = _hearing(engine, jurisdiction_id=OTHER_JURISDICTION, case_reference="PA/1/2026")
        _day(engine, hearing_id, jurisdiction_id=OTHER_JURISDICTION)

    response = _rename(client, hearing_id, "PA/2/2026")

    assert response.status_code == 404
    assert _stored_reference(engine, hearing_id) == "PA/1/2026"
    refusals = [
        (row["outcome"], row["object_type"], row["object_id"], row["detail"])
        for row in _rows(audit_capture, "hearing.edit")
    ]
    refused = ("denied", "hearing", hearing_id, {"kind": "case_reference", "reason": "not_owner"})
    assert refusals == ([refused] if owner == "another user" else [])


def test_an_unknown_hearing_cannot_be_renamed(client, audit_capture):
    assert _rename(client, uuid4(), "PA/2/2026").status_code == 404
    assert audit_capture.rows == []


def test_a_hearing_deleted_while_it_is_renamed_is_not_found(client, engine, monkeypatch):
    hearing_id = _hearing(engine, case_reference="PA/1/2026")
    _day(engine, hearing_id)
    monkeypatch.setattr("transcribe_api.api.routes_recording.name_hearing", lambda *args: False)
    assert _rename(client, hearing_id, "PA/2/2026").status_code == 404


def test_a_rename_waits_for_its_lock_off_the_event_loop(client, engine, monkeypatch):
    hearing_id = _hearing(engine, case_reference="PA/1/2026")
    _day(engine, hearing_id)
    seen = []

    def naming(*args):
        try:
            asyncio.get_running_loop()
            seen.append("on the event loop")
        except RuntimeError:
            seen.append("in a thread")
        return name_hearing(*args)

    monkeypatch.setattr("transcribe_api.api.routes_recording.name_hearing", naming)

    assert _rename(client, hearing_id, "PA/2/2026").status_code == 200
    assert seen == ["in a thread"]


def test_a_hearing_deleted_once_its_reference_is_changed_is_not_found(client, engine, monkeypatch):
    hearing_id = _hearing(engine, case_reference="PA/1/2026")
    day = _day(engine, hearing_id)

    def named_then_deleted(session, record, case_reference):
        assert name_hearing(session, record, case_reference)
        with Session(engine) as other:
            other.delete(other.get(SpeechBatchJob, day.id))
            other.commit()
            other.delete(other.get(Hearing, hearing_id))
            other.commit()
        return True

    monkeypatch.setattr("transcribe_api.api.routes_recording.name_hearing", named_then_deleted)

    assert _rename(client, hearing_id, "PA/2/2026").status_code == 404


def test_a_hearing_deleted_once_a_days_date_is_changed_is_not_found(client, engine, monkeypatch, multi_day):
    day = _day(engine, _hearing(engine))
    monkeypatch.setattr("transcribe_api.api.routes_recording.find_hearing", lambda *args, **kwargs: None)

    response = client.patch(f"/api/v1/jobs/{day.id}/hearing-date", json={"hearing_date": "2026-12-02"})

    assert response.status_code == 404
    assert _job(engine, day.id).hearing_date == date(2026, 12, 2)


def test_a_job_from_before_hearings_renamed_as_it_is_deleted_leaves_no_hearing(client, engine, monkeypatch):
    from transcribe_api.api import routes_recording

    legacy = _day(engine, None, metadata_={"case_reference": MADE_FROM_AFTERNOON, "audio_file_name": AFTERNOON})
    deleting = routes_recording._delete_job

    async def renamed_meanwhile(session, job):
        with Session(engine) as other:
            assert name_hearing(other, find_hearing(other, legacy.id), "PA/1/2026")
        await deleting(session, job)

    monkeypatch.setattr(routes_recording, "_delete_job", renamed_meanwhile)

    assert client.delete(f"/api/v1/jobs/{legacy.id}").status_code == 204
    assert _job(engine, legacy.id) is None
    with Session(engine) as session:
        assert session.get(Hearing, legacy.id) is None


def test_a_job_from_before_hearings_is_stored_as_its_hearing_when_renamed(client, engine):
    legacy = _day(
        engine,
        None,
        metadata_={"case_reference": MADE_FROM_AFTERNOON, "tribunal": "Taylor House", "audio_file_name": AFTERNOON},
    )
    assert client.get(f"/api/v1/hearings/{legacy.id}").json()["case_reference"] == "1234567/2024"

    assert _rename(client, legacy.id, "PA/1/2026").status_code == 200

    body = client.get(f"/api/v1/hearings/{legacy.id}").json()
    assert (body["case_reference"], body["tribunal"], [d["job_id"] for d in body["days"]]) == (
        "PA/1/2026",
        "Taylor House",
        [str(legacy.id)],
    )
    assert (_stored_reference(engine, legacy.id), _job(engine, legacy.id).hearing_id) == ("PA/1/2026", legacy.id)


@pytest.mark.parametrize("stored_by", ["adding a recording", "renaming"])
def test_a_job_from_before_hearings_keeps_the_date_it_was_given_once_stored(client, engine, multi_day, stored_by):
    legacy = _day(engine, None, created=datetime(2026, 7, 1, 23, 30, tzinfo=UTC))
    moved = client.patch(f"/api/v1/jobs/{legacy.id}/hearing-date", json={"hearing_date": "2026-06-30"})
    assert moved.status_code == 200

    if stored_by == "adding a recording":
        assert _submit(client, hearing_id=str(legacy.id)).status_code == 201
    else:
        assert _rename(client, legacy.id, "PA/1/2026").status_code == 200

    stored = _job(engine, legacy.id)
    assert (stored.hearing_id, stored.hearing_date) == (legacy.id, date(2026, 6, 30))


def test_a_job_from_before_hearings_deleted_as_it_is_renamed_is_not_found_and_leaves_no_hearing(
    client, engine, monkeypatch
):
    legacy = _day(engine, None)

    def deleted_first(session, record, case_reference):
        with Session(engine) as other:
            other.delete(other.get(SpeechBatchJob, legacy.id))
            other.commit()
        return name_hearing(session, record, case_reference)

    monkeypatch.setattr("transcribe_api.api.routes_recording.name_hearing", deleted_first)

    assert _rename(client, legacy.id, "PA/1/2026").status_code == 404
    with Session(engine) as session:
        assert session.get(Hearing, legacy.id) is None


def test_a_job_from_before_hearings_given_a_day_and_deleted_as_it_is_renamed_names_the_hearing_left(
    client, engine, multi_day, monkeypatch
):
    legacy = _day(engine, None)
    added = []

    def given_a_day_and_deleted_first(session, record, case_reference):
        with Session(engine) as other:
            store_unstored_hearing(other, record)
        added.append(_day(engine, legacy.id, day=date(2026, 12, 2)))
        with Session(engine) as other:
            other.delete(other.get(SpeechBatchJob, legacy.id))
            other.commit()
        return name_hearing(session, record, case_reference)

    monkeypatch.setattr("transcribe_api.api.routes_recording.name_hearing", given_a_day_and_deleted_first)

    response = _rename(client, legacy.id, "PA/1/2026")

    assert response.status_code == 200
    assert [day["job_id"] for day in response.json()["days"]] == [str(added[0].id)]
    with Session(engine) as session:
        assert session.get(Hearing, legacy.id).metadata_["case_reference"] == "PA/1/2026"


@pytest.mark.parametrize(
    ("stored", "file_name", "shown"),
    [
        (MADE_FROM_AFTERNOON, AFTERNOON, "1234567/2024"),
        ("ABC1-000-1234567-2024", AFTERNOON, "ABC1-000-1234567-2024"),
        ("PA/50123/2024/hearing", "PA_50123_2024_hearing.mp3", "PA/50123/2024/hearing"),
    ],
)
def test_a_reference_made_from_a_recorders_name_shows_its_case_number_wherever_it_is_read(
    client, engine, multi_day, stored, file_name, shown
):
    hearing_id = _hearing(engine, case_reference=stored)
    day = _day(
        engine, hearing_id, day=date(2026, 12, 1), metadata_={"case_reference": stored, "audio_file_name": file_name}
    )

    read = [
        client.get(f"/api/v1/hearings/{hearing_id}").json()["case_reference"],
        client.get("/api/v1/hearings").json()["hearings"][0]["case_reference"],
        client.get(f"/api/v1/jobs/{day.id}").json()["metadata"]["case_reference"],
        client.get("/api/v1/jobs").json()["jobs"][0]["metadata"]["case_reference"],
        client.patch(f"/api/v1/jobs/{day.id}/hearing-date", json={"hearing_date": "2026-12-02"}).json()[
            "case_reference"
        ],
    ]

    assert read == [shown] * 5
    assert (_stored_reference(engine, hearing_id), _job(engine, day.id).metadata_["case_reference"]) == (stored, stored)


def test_the_history_says_what_an_edit_changed_and_nothing_else_of_its_detail(client, engine):
    from transcribe_api.domain.models_dictation import AuditLog

    hearing_id = _hearing(engine)
    day = _day(engine, hearing_id)
    rows = [
        ("hearing.edit", hearing_id, "hearing", {"kind": "hearing_date", "job_id": str(day.id)}),
        ("hearing.edit", hearing_id, "hearing", {"kind": "case_reference"}),
        ("hearing.edit", hearing_id, "hearing", {"kind": "anything else"}),
        ("hearing.edit", hearing_id, "hearing", None),
        ("transcript.edit", day.id, "job", {"kind": "segment", "segment": "seg_1"}),
    ]
    with Session(engine) as session:
        for i, (action, object_id, object_type, detail) in enumerate(rows):
            session.add(
                AuditLog(
                    timestamp=T0 + timedelta(minutes=i), event_type=action, user_id=str(USER_ID), outcome="success",
                    object_type=object_type, object_id=str(object_id), detail=detail, active_role="Judge",
                )
            )  # fmt: skip
        session.commit()

    items = client.get(f"/api/v1/hearings/{hearing_id}/history").json()["items"]

    assert [(item["action"], item["kind"]) for item in items] == [
        ("transcript.edit", None),
        ("hearing.edit", None),
        ("hearing.edit", None),
        ("hearing.edit", "case_reference"),
        ("hearing.edit", "hearing_date"),
    ]

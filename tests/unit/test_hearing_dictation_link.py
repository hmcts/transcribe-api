"""DIAAT-554 part c (D2, D20, BD-G): a dictation is linked to a hearing by its judge, never automatically.

``PUT`` and ``DELETE /api/hearing-records/{id}/dictations/{transcription_id}`` through the real application on
SQLite: the link needs the flag and both records to be the caller's, in the jurisdiction they work in (404 and a
recorded refusal otherwise, R3); a dictation linked to another hearing is never moved (409); linking again is a
no-op with no audit row; unlinking leaves the dictation as its own row; the audit rows carry UUIDs only. A hearing
may have several dictations, newest first (BD-G). ``GET /api/transcriptions-metadata`` carries the ``hearing_id``;
a client's body can neither link nor unlink through ``save_transcription``; a hearing's deletion unlinks and never
deletes a dictation; the title's reference key and the backfill for old dictations write only a key and link
nothing.

The submission with a ``hearing_id`` is tests/unit/dictation/unit/api/test_submission_hearing_link.py.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlmodel import Session, select

from tests.unit.jurisdiction_fixtures import IAC_JURISDICTION_ID
from tests.unit.recording.blob_stores import install_memory_blob_storage
from tests.unit.recording.unit.async_upload_helpers import USER_ID, add_job, new_engine
from transcribe_api.domain import audit, audit_recording, hearings, interface_dictation
from transcribe_api.domain.auth import dependencies_dictation, dependencies_recording
from transcribe_api.domain.auth.app_token import Context
from transcribe_api.domain.auth.auth_models_dictation import AuthenticatedUser as DictationUser
from transcribe_api.domain.auth.auth_models_recording import AuthenticatedUser as RecordingUser
from transcribe_api.domain.models_dictation import AuditLog, Jurisdiction, Transcription
from transcribe_api.domain.models_recording import Hearing, JobStatus, SpeechBatchJob, User
from transcribe_api.runtime import settings_dictation
from transcribe_api.runtime.db_recording import get_session

OTHER_USER = UUID("00000000-0000-4000-8000-0000000000b2")
OTHER_JURISDICTION = UUID("00000000-0000-4000-8000-0000000000c3")
T0 = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)


# --- the application, a database and what is in it (as test_hearing_records_api) ---------------------------------


@pytest.fixture
def engine(tmp_path):
    engine = new_engine(tmp_path / "dictation-link.db")
    yield engine
    engine.dispose()


@pytest.fixture
def records_on(monkeypatch):
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("HEARING_RECORDS", "true")
    settings_dictation.get_settings.cache_clear()


@pytest.fixture
def app(engine, monkeypatch, mocker, records_on):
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

    def session():
        with Session(engine) as s:
            yield s

    application = create_app()
    application.dependency_overrides[get_session] = session
    db_user = User(
        id=USER_ID, azure_user_id=f"oid-{USER_ID}", email="judge@example.test", role="Judge", name="Ivy Judge"
    )
    ctx = Context("IAC", "Judge")
    application.dependency_overrides[dependencies_dictation.get_current_user] = lambda: DictationUser(
        db_user=db_user, ctx=ctx
    )
    application.dependency_overrides[dependencies_recording.get_current_user] = lambda: RecordingUser(
        db_user=db_user, ctx=ctx
    )
    return application


@pytest.fixture
def client(app) -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


def _hearing(engine, *, user_id: UUID = USER_ID, jurisdiction_id: UUID = IAC_JURISDICTION_ID, **columns) -> UUID:
    hearing = Hearing(
        user_id=user_id,
        jurisdiction_id=jurisdiction_id,
        metadata_={"case_reference": "PA/01234/2026"},
        created_datetime=T0,
        last_activity_at=T0,
        updated_datetime=T0,
        **columns,
    )
    with Session(engine) as session:
        session.add(hearing)
        session.commit()
        return hearing.id


def _dictation(
    engine,
    *,
    user_id: UUID = USER_ID,
    jurisdiction_id: UUID | None = IAC_JURISDICTION_ID,
    hearing_id: UUID | None = None,
    created: datetime = T0,
    title: str | None = "Decision: PA/01234/2026",
    **columns,
) -> UUID:
    row = Transcription(
        user_id=user_id,
        jurisdiction_id=jurisdiction_id,
        title=title,
        hearing_id=hearing_id,
        created_datetime=created,
        updated_datetime=created,
        **columns,
    )
    with Session(engine) as session:
        session.add(row)
        session.commit()
        return row.id


def _transcription(engine, transcription_id: UUID) -> Transcription:
    with Session(engine) as session:
        return session.get(Transcription, transcription_id)


def _hearing_row(engine, hearing_id: UUID) -> Hearing | None:
    with Session(engine) as session:
        return session.get(Hearing, hearing_id)


def _audit(engine, *events: str) -> list[AuditLog]:
    with Session(engine) as session:
        rows = session.exec(select(AuditLog).order_by(AuditLog.timestamp)).all()
    return [row for row in rows if not events or row.event_type in events]


def _url(hearing_id, transcription_id) -> str:
    return f"/api/hearing-records/{hearing_id}/dictations/{transcription_id}"


def _everything(engine) -> list:
    """Every hearing and dictation row, for 'nothing was written'."""
    with Session(engine) as session:
        return [
            *sorted(
                (str(h.id), h.durable, h.last_activity_at, h.updated_datetime)
                for h in session.exec(select(Hearing)).all()
            ),
            *sorted((str(t.id), str(t.hearing_id), t.reference_key) for t in session.exec(select(Transcription)).all()),
        ]


# --- PUT: the judge links a dictation ----------------------------------------------------------------------------


def test_a_judge_links_their_dictation_to_their_hearing(client, engine):
    hearing_id = _hearing(engine)
    dictation_id = _dictation(engine)

    response = client.put(_url(hearing_id, dictation_id))

    assert response.status_code == 200, response.text
    assert response.json() == {"hearing_id": str(hearing_id), "transcription_id": str(dictation_id)}
    assert _transcription(engine, dictation_id).hearing_id == hearing_id
    hearing = _hearing_row(engine, hearing_id)
    assert hearing.durable is True  # it holds more than its recordings now
    assert hearing.last_activity_at.replace(tzinfo=UTC) > T0 + timedelta(days=30)


def test_the_link_is_audited_with_uuids_only(client, engine):
    hearing_id = _hearing(engine)
    dictation_id = _dictation(engine, title="Decision: PA/secret/2026")

    client.put(_url(hearing_id, dictation_id))

    (row,) = _audit(engine, "hearing.link")
    assert (row.outcome, row.user_id, row.object_type, row.object_id) == (
        "success",
        str(USER_ID),
        "hearing",
        str(hearing_id),
    )
    assert row.detail == {
        "kind": "dictation",
        "transcription_id": str(dictation_id),
        "from_hearing": None,
        "to_hearing": str(hearing_id),
    }
    assert "secret" not in json.dumps(row.detail)  # a title, a reference: never
    assert _audit(engine, "hearing.unlink") == []


def test_nothing_is_linked_by_having_the_same_case_reference(client, engine):
    """D2: a match is a suggestion for the judge to confirm. A dictation and a hearing with the same reference stay
    apart until the judge links them, and listing a hearing does not link anything."""
    hearing_id = _hearing(engine)
    dictation_id = _dictation(engine, reference_key="pa012342026")

    assert client.get(f"/api/hearing-records/{hearing_id}").json()["dictation_ids"] == []
    assert _transcription(engine, dictation_id).hearing_id is None


def test_linking_again_to_the_same_hearing_is_ok_and_changes_nothing_and_writes_no_audit_row(client, engine):
    hearing_id = _hearing(engine)
    dictation_id = _dictation(engine)
    assert client.put(_url(hearing_id, dictation_id)).status_code == 200
    before = _everything(engine)
    rows = len(_audit(engine))

    again = client.put(_url(hearing_id, dictation_id))

    assert again.status_code == 200
    assert _everything(engine) == before
    assert len(_audit(engine)) == rows == 1


def test_a_dictation_linked_to_another_hearing_is_never_moved(client, engine):
    first, second = _hearing(engine), _hearing(engine)
    dictation_id = _dictation(engine, hearing_id=first)
    before = _everything(engine)

    response = client.put(_url(second, dictation_id))

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert (detail["code"], detail["hearing_id"]) == ("already_linked", str(first))
    assert _transcription(engine, dictation_id).hearing_id == first
    assert _everything(engine) == before
    assert _audit(engine, "hearing.link") == []
    # Unlink it first, then it can be linked to the other.
    assert client.delete(_url(first, dictation_id)).status_code == 204
    assert client.put(_url(second, dictation_id)).status_code == 200
    assert _transcription(engine, dictation_id).hearing_id == second


def test_with_the_flag_off_nothing_is_linked_but_what_is_linked_can_be_unlinked(client, engine, monkeypatch):
    hearing_id = _hearing(engine)
    dictation_id = _dictation(engine)
    linked = _dictation(engine, hearing_id=hearing_id)
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("HEARING_RECORDS", "false")
    settings_dictation.get_settings.cache_clear()
    before = _everything(engine)

    refused = client.put(_url(hearing_id, dictation_id))

    assert (refused.status_code, refused.json()["detail"]["code"]) == (404, "hearing_records_off")
    assert _everything(engine) == before
    assert client.delete(_url(hearing_id, linked)).status_code == 204  # undoing is always possible
    assert _transcription(engine, linked).hearing_id is None


def test_the_retention_guard_keeps_it_off_in_production(client, engine, monkeypatch):
    """D38: the flag is on but the environment counts as production with no agreement: no link is made."""
    hearing_id = _hearing(engine)
    dictation_id = _dictation(engine)
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.delenv("HEARING_RETENTION_AGREED", raising=False)
    settings_dictation.get_settings.cache_clear()

    response = client.put(_url(hearing_id, dictation_id))

    assert (response.status_code, response.json()["detail"]["code"]) == (404, "hearing_records_off")
    assert _transcription(engine, dictation_id).hearing_id is None


# --- whose records (R3) ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["put", "delete"])
@pytest.mark.parametrize("whose", ["another_user", "another_jurisdiction", "unknown"])
def test_someone_elses_hearing_is_not_found_and_the_refusal_is_recorded(client, engine, method, whose):
    mine = _dictation(engine)
    hearing_id = {
        "another_user": lambda: _hearing(engine, user_id=OTHER_USER),
        "another_jurisdiction": lambda: _hearing(engine, jurisdiction_id=OTHER_JURISDICTION),
        "unknown": uuid4,
    }[whose]()
    before = _everything(engine)

    response = getattr(client, method)(_url(hearing_id, mine))

    assert response.status_code == 404
    assert _everything(engine) == before
    refusals = _audit(engine, "ACCESS_DENIED")
    assert len(refusals) == (0 if whose == "unknown" else 1)
    assert _audit(engine, "hearing.link", "hearing.unlink") == []
    answers = {client.put(_url(uuid4(), mine)).json()["detail"], response.json()["detail"]}
    assert len(answers) == 1  # the same answer, to the word, for all three


@pytest.mark.parametrize("method", ["put", "delete"])
def test_a_job_from_before_owners_is_not_a_hearing_to_link_to(client, engine, method):
    legacy = add_job(engine, hearing_id=None, user_id=None, source_blob_path=None, jurisdiction_id=IAC_JURISDICTION_ID)
    mine = _dictation(engine)

    assert getattr(client, method)(_url(legacy.id, mine)).status_code == 404
    assert _transcription(engine, mine).hearing_id is None
    assert _hearing_row(engine, legacy.id) is None


@pytest.mark.parametrize("method", ["put", "delete"])
def test_someone_elses_dictation_is_not_found_and_the_ownership_violation_is_recorded(client, engine, method):
    hearing_id = _hearing(engine)
    theirs = _dictation(engine, user_id=OTHER_USER)
    before = _everything(engine)

    response = getattr(client, method)(_url(hearing_id, theirs))

    assert response.status_code == 404
    assert _everything(engine) == before
    (refusal,) = _audit(engine, "ACCESS_DENIED")
    assert (refusal.outcome, refusal.user_id, refusal.object_type, refusal.object_id) == (
        "denied",
        str(USER_ID),
        "transcription",
        str(theirs),
    )
    assert refusal.detail["action"] == "write" and refusal.detail["ownership_violation"]
    assert _audit(engine, "hearing.link", "hearing.unlink") == []
    assert _transcription(engine, theirs).hearing_id is None


@pytest.mark.parametrize("method", ["put", "delete"])
def test_a_dictation_of_another_jurisdiction_is_not_found_and_recorded(client, engine, method):
    hearing_id = _hearing(engine)
    elsewhere = _dictation(engine, jurisdiction_id=OTHER_JURISDICTION)
    nowhere = _dictation(engine, jurisdiction_id=None)  # made in no jurisdiction: counts as another's
    before = _everything(engine)

    for dictation_id in (elsewhere, nowhere):
        assert getattr(client, method)(_url(hearing_id, dictation_id)).status_code == 404

    assert _everything(engine) == before
    refusals = _audit(engine, "ACCESS_DENIED")
    assert [(r.object_type, r.object_id, r.detail) for r in refusals] == [
        ("transcription", str(elsewhere), {"action": "write", "jurisdiction_blocked": True}),
        ("transcription", str(nowhere), {"action": "write", "jurisdiction_blocked": True}),
    ]


@pytest.mark.parametrize("method", ["put", "delete"])
def test_an_unknown_dictation_is_a_404_and_nothing_else(client, engine, method):
    hearing_id = _hearing(engine)

    response = getattr(client, method)(_url(hearing_id, uuid4()))

    assert (response.status_code, response.json()["detail"]) == (404, "Transcription not found")
    assert _audit(engine) == []


def test_the_permission_is_hearing_own(client, engine, app):
    hearing_id, dictation_id = _hearing(engine), _dictation(engine)
    db_user = User(id=USER_ID, azure_user_id="oid", email="admin@example.test", role="JurisdictionAdministrator")
    ctx = Context("IAC", "JurisdictionAdministrator")
    app.dependency_overrides[dependencies_dictation.get_current_user] = lambda: DictationUser(db_user=db_user, ctx=ctx)

    assert client.put(_url(hearing_id, dictation_id)).status_code == 403
    assert client.delete(_url(hearing_id, dictation_id)).status_code == 403
    assert _transcription(engine, dictation_id).hearing_id is None


def test_a_malformed_id_is_422(client):
    assert client.put(f"/api/hearing-records/not-a-uuid/dictations/{uuid4()}").status_code == 422
    assert client.delete(f"/api/hearing-records/{uuid4()}/dictations/not-a-uuid").status_code == 422


# --- a job from before hearings (P-5) -----------------------------------------------------------------------------


def test_a_one_day_hearing_with_no_hearing_row_is_stored_when_a_dictation_is_linked_to_it(client, engine):
    day = add_job(
        engine,
        hearing_id=None,
        hearing_date=None,
        status=JobStatus.SUCCEEDED,
        created_datetime=T0,
        source_blob_path=None,
        jurisdiction_id=IAC_JURISDICTION_ID,
        metadata_={"case_reference": "PA/legacy"},
    )
    dictation_id = _dictation(engine)

    response = client.put(_url(day.id, dictation_id))

    assert response.status_code == 200, response.text
    hearing = _hearing_row(engine, day.id)
    assert (hearing.user_id, hearing.jurisdiction_id, hearing.metadata_, hearing.durable) == (
        USER_ID,
        IAC_JURISDICTION_ID,
        {"case_reference": "PA/legacy"},
        True,
    )
    with Session(engine) as session:
        assert session.get(SpeechBatchJob, day.id).hearing_id == day.id  # the day belongs to the stored hearing
    assert _transcription(engine, dictation_id).hearing_id == day.id
    assert client.get(f"/api/hearing-records/{day.id}").json()["dictation_ids"] == [str(dictation_id)]


def test_a_job_from_before_hearings_with_nothing_linked_is_not_stored_by_an_unlink(client, engine):
    day = add_job(engine, hearing_id=None, source_blob_path=None, jurisdiction_id=IAC_JURISDICTION_ID)
    dictation_id = _dictation(engine)

    response = client.delete(_url(day.id, dictation_id))

    assert (response.status_code, response.json()["detail"]["code"]) == (404, "not_linked")
    assert _hearing_row(engine, day.id) is None


# --- DELETE: unlink ----------------------------------------------------------------------------------------------


def test_unlinking_leaves_the_dictation_as_its_own_row_and_is_audited(client, engine):
    hearing_id = _hearing(engine)
    dictation_id = _dictation(engine, hearing_id=hearing_id, reference_key="pa012342026")
    before = _transcription(engine, dictation_id)

    response = client.delete(_url(hearing_id, dictation_id))

    assert response.status_code == 204 and response.content == b""
    after = _transcription(engine, dictation_id)
    assert after.hearing_id is None
    assert (after.title, after.reference_key, after.user_id, after.jurisdiction_id) == (
        before.title,
        before.reference_key,
        before.user_id,
        before.jurisdiction_id,
    )  # a dictation with no link stays its own row (D20), whole
    (row,) = _audit(engine, "hearing.unlink")
    assert (row.outcome, row.object_type, row.object_id) == ("success", "hearing", str(hearing_id))
    assert row.detail == {
        "kind": "dictation",
        "transcription_id": str(dictation_id),
        "from_hearing": str(hearing_id),
        "to_hearing": None,
    }
    assert _hearing_row(engine, hearing_id).last_activity_at.replace(tzinfo=UTC) > T0 + timedelta(days=30)


def test_a_dictation_that_is_not_linked_to_this_hearing_cannot_be_unlinked_from_it(client, engine):
    here, there = _hearing(engine), _hearing(engine)
    free = _dictation(engine)
    linked_there = _dictation(engine, hearing_id=there)
    before = _everything(engine)

    for dictation_id in (free, linked_there):
        response = client.delete(_url(here, dictation_id))
        assert (response.status_code, response.json()["detail"]["code"]) == (404, "not_linked")

    assert _everything(engine) == before
    assert _transcription(engine, linked_there).hearing_id == there
    assert _audit(engine, "hearing.unlink") == []


def test_unlinking_twice_is_404_the_second_time(client, engine):
    hearing_id = _hearing(engine)
    dictation_id = _dictation(engine, hearing_id=hearing_id)

    assert client.delete(_url(hearing_id, dictation_id)).status_code == 204
    assert client.delete(_url(hearing_id, dictation_id)).status_code == 404
    assert len(_audit(engine, "hearing.unlink")) == 1


# --- several dictations (BD-G) and the read -----------------------------------------------------------------------


def test_a_hearing_lists_its_dictations_newest_first_and_only_the_callers(client, engine):
    hearing_id = _hearing(engine)
    oldest = _dictation(engine, hearing_id=hearing_id, created=T0)
    newest = _dictation(engine, hearing_id=hearing_id, created=T0 + timedelta(days=2))
    middle = _dictation(engine, hearing_id=hearing_id, created=T0 + timedelta(days=1))
    _dictation(engine)  # not linked
    _dictation(engine, hearing_id=_hearing(engine))  # linked to another hearing
    _dictation(engine, user_id=OTHER_USER, hearing_id=hearing_id)  # a row that is not the caller's is never listed

    body = client.get(f"/api/hearing-records/{hearing_id}").json()

    assert body["dictation_ids"] == [str(newest), str(middle), str(oldest)]


def test_linking_several_dictations_to_one_hearing_is_allowed(client, engine):
    hearing_id = _hearing(engine)
    first = _dictation(engine, created=T0)
    second = _dictation(engine, created=T0 + timedelta(hours=1))

    assert client.put(_url(hearing_id, first)).status_code == 200
    assert client.put(_url(hearing_id, second)).status_code == 200

    assert client.get(f"/api/hearing-records/{hearing_id}").json()["dictation_ids"] == [str(second), str(first)]
    assert len(_audit(engine, "hearing.link")) == 2


def test_the_hearing_is_read_the_same_whatever_the_flag_says(client, engine, monkeypatch):
    hearing_id = _hearing(engine)
    dictation_id = _dictation(engine, hearing_id=hearing_id)
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("HEARING_RECORDS", "false")
    settings_dictation.get_settings.cache_clear()

    assert client.get(f"/api/hearing-records/{hearing_id}").json()["dictation_ids"] == [str(dictation_id)]


# --- GET /transcriptions-metadata --------------------------------------------------------------------------------


def test_the_metadata_list_carries_the_hearing_id_and_nothing_else_changes(engine, monkeypatch):
    import pytz

    monkeypatch.setattr(interface_dictation, "engine", engine)
    hearing_id = _hearing(engine)
    linked = _dictation(engine, hearing_id=hearing_id, title="Decision: PA/1", created=T0)
    free = _dictation(engine, title="Decision: PA/2", created=T0)

    items = {
        item.id: item
        for item in interface_dictation.fetch_transcriptions_metadata(USER_ID, pytz.utc, IAC_JURISDICTION_ID)
    }

    assert items[linked].hearing_id == hearing_id and items[free].hearing_id is None
    dumped = items[linked].model_dump(mode="json")
    assert set(dumped) == {
        "id",
        "title",
        "created_datetime",
        "updated_datetime",
        "is_showable_in_ui",
        "hearing_id",
        "speakers",
        "tags",
        "document_blob_path",
    }
    assert dumped["hearing_id"] == str(hearing_id) and dumped["title"] == "Decision: PA/1"


def test_the_metadata_route_declares_hearing_id_and_keeps_its_permission(app):
    from tests.unit.test_permission_matrix import guarded, routes_of

    schema = app.openapi()["components"]["schemas"]["TranscriptionMetadata"]
    assert "hearing_id" in schema["properties"] and "hearing_id" not in schema.get("required", [])
    (route,) = [r for r in guarded(routes_of(app)[0]) if r.path == "/api/transcriptions-metadata"]
    assert route.permission_sets() == {frozenset({"dictation.use"})}


# --- save_transcription: the link is the server's ---------------------------------------------------------------


def test_a_clients_body_can_neither_link_nor_unlink_a_dictation(client, engine, monkeypatch):
    """``POST /api/transcriptions`` takes a ``Transcription`` as its body, columns and all: the hearing and the key are
    the server's, so what the body says of them is ignored for a new dictation, and an existing one keeps its own."""
    monkeypatch.setattr(interface_dictation, "engine", engine)
    theirs = _hearing(engine, user_id=OTHER_USER)
    mine = _hearing(engine)
    linked = _dictation(engine, hearing_id=mine, reference_key="kept")

    created = client.post(
        "/api/transcriptions", json={"title": "Decision: x", "hearing_id": str(theirs), "reference_key": "forged"}
    )
    assert created.status_code == 200, created.text
    row = _transcription(engine, UUID(created.json()["id"]))
    assert (row.hearing_id, row.reference_key, row.title) == (None, None, "Decision: x")

    for sent in (None, str(theirs), str(uuid4())):
        saved = client.post(
            "/api/transcriptions",
            json={"id": str(linked), "title": "Renamed", "hearing_id": sent, "reference_key": "forged"},
        )
        assert saved.status_code == 200, saved.text
        after = _transcription(engine, linked)
        assert (after.hearing_id, after.reference_key, after.title) == (mine, "kept", "Renamed")
        assert saved.json()["hearing_id"] == str(mine)  # the response says where it is linked (analyst 8)


def test_a_dictation_saved_again_keeps_its_link_and_key(engine, monkeypatch):
    """Whatever object a caller hands ``save_transcription`` for an existing dictation (a bare one, as an upload's
    retry would), the stored link and key are not reset."""
    monkeypatch.setattr(interface_dictation, "engine", engine)
    mine = _hearing(engine)
    linked = _dictation(engine, hearing_id=mine, reference_key="kept")

    interface_dictation.save_transcription(
        Transcription(id=linked, user_id=USER_ID, title="Renamed"), USER_ID, IAC_JURISDICTION_ID
    )

    after = _transcription(engine, linked)
    assert (after.hearing_id, after.reference_key, after.title) == (mine, "kept", "Renamed")


def test_the_submission_gives_a_new_dictation_its_hearing_and_key(engine, monkeypatch):
    monkeypatch.setattr(interface_dictation, "engine", engine)
    hearing_id = _hearing(engine)

    saved = interface_dictation.save_transcription(
        Transcription(user_id=USER_ID, title="Decision: PA/1", hearing_id=hearing_id, reference_key="pa1"),
        USER_ID,
        IAC_JURISDICTION_ID,
    )

    row = _transcription(engine, saved.id)
    assert (row.hearing_id, row.reference_key) == (hearing_id, "pa1")


# --- a hearing's deletion unlinks and never deletes a dictation ---------------------------------------------------


def test_deleting_a_hearing_unlinks_its_dictations_and_keeps_them(tmp_path):
    engine = new_engine(tmp_path / "fk.db", foreign_keys=True)
    try:
        with Session(engine) as session:
            session.add(Jurisdiction(id=IAC_JURISDICTION_ID, code="IAC", name="IAC", settings={}))
            session.commit()
        hearing_id = _hearing(engine)
        dictation_id = _dictation(engine, hearing_id=hearing_id)
        with Session(engine) as session:
            session.execute(text("DELETE FROM hearing WHERE id = :id"), {"id": hearing_id.hex})
            session.commit()

        assert _hearing_row(engine, hearing_id) is None
        kept = _transcription(engine, dictation_id)
        assert kept is not None and kept.hearing_id is None and kept.title == "Decision: PA/01234/2026"
    finally:
        engine.dispose()


def test_a_dictation_cannot_be_linked_to_a_hearing_that_is_not_there(tmp_path):
    from sqlalchemy.exc import IntegrityError

    engine = new_engine(tmp_path / "fk2.db", foreign_keys=True)
    try:
        with Session(engine) as session:
            session.add(Jurisdiction(id=IAC_JURISDICTION_ID, code="IAC", name="IAC", settings={}))
            session.commit()
        with pytest.raises(IntegrityError):
            _dictation(engine, hearing_id=uuid4())
    finally:
        engine.dispose()


# --- the link and unlink functions ------------------------------------------------------------------------------


def test_two_requests_linking_one_dictation_together_link_it_once(engine):
    """The write is conditional on the dictation being unlinked: the loser is told where it went, not overwritten."""
    first, second = _hearing(engine), _hearing(engine)
    dictation_id = _dictation(engine)
    with Session(engine) as session_a, Session(engine) as session_b:
        record_a = hearings.find_hearing(session_a, first)
        record_b = hearings.find_hearing(session_b, second)
        won = hearings.link_dictation(session_a, record_a, dictation_id, USER_ID, IAC_JURISDICTION_ID)
        lost = hearings.link_dictation(session_b, record_b, dictation_id, USER_ID, IAC_JURISDICTION_ID)

    assert won == hearings.LinkOutcome("linked")
    assert lost == hearings.LinkOutcome("elsewhere", first)
    assert _transcription(engine, dictation_id).hearing_id == first


def test_the_link_function_writes_nothing_for_a_dictation_that_is_not_the_callers(engine):
    hearing_id = _hearing(engine)
    theirs = _dictation(engine, user_id=OTHER_USER)
    elsewhere = _dictation(engine, jurisdiction_id=OTHER_JURISDICTION)
    before = _everything(engine)

    with Session(engine) as session:
        record = hearings.find_hearing(session, hearing_id)
        outcomes = [
            hearings.link_dictation(session, record, dictation_id, USER_ID, IAC_JURISDICTION_ID)
            for dictation_id in (theirs, elsewhere, uuid4())
        ]

    assert outcomes == [hearings.LinkOutcome("gone")] * 3
    assert _everything(engine) == before


def test_the_link_function_reports_a_hearing_that_has_gone(engine):
    hearing_id = _hearing(engine)
    dictation_id = _dictation(engine)
    with Session(engine) as session:
        record = hearings.find_hearing(session, hearing_id)
        session.execute(text("DELETE FROM hearing WHERE id = :id"), {"id": hearing_id.hex})
        session.commit()
        assert hearings.link_dictation(session, record, dictation_id, USER_ID, IAC_JURISDICTION_ID) == (
            hearings.LinkOutcome("gone")
        )
    assert _transcription(engine, dictation_id).hearing_id is None


def test_nothing_is_written_to_the_database_by_the_link_lookups(engine):
    hearing_id = _hearing(engine)
    dictation_id = _dictation(engine, hearing_id=hearing_id)
    before = _everything(engine)

    with Session(engine) as session:
        assert hearings.dictation_ids_of(session, hearing_id, USER_ID) == [dictation_id]
        assert hearings.transcription_access(session, dictation_id, USER_ID, IAC_JURISDICTION_ID) == "ok"
        assert hearings.transcription_access(session, dictation_id, OTHER_USER, IAC_JURISDICTION_ID) == "not_owner"
        assert hearings.transcription_access(session, dictation_id, USER_ID, OTHER_JURISDICTION) == "other_jurisdiction"
        assert hearings.transcription_access(session, uuid4(), USER_ID, IAC_JURISDICTION_ID) == "missing"

    assert _everything(engine) == before


# --- the key of a title (D5) and the backfill for old dictations --------------------------------------------------


@pytest.mark.parametrize(
    ("title", "key"),
    [
        ("Decision: PA/01234/2026", "pa012342026"),
        ("Decision: pa 01234 2026", "pa012342026"),
        ("Judgment: PA_01234_2026", "pa012342026"),
        ("Decision", None),  # no text answer: the title is the template's name alone
        ("Decision:PA/1", None),  # no ": "
        ("Decision: ", None),
        ("Decision: / - /", None),  # nothing left to compare
        ("A: B: C/1", "bc1"),  # after the first ": " only
        ("", None),
        (None, None),
        (7, None),
    ],
)
def test_the_key_of_a_title_is_the_normalised_text_after_the_first_colon_and_space(title, key):
    assert hearings.reference_key_of_title(title) == key


def _keys(engine) -> dict[UUID, str | None]:
    with Session(engine) as session:
        return {t.id: t.reference_key for t in session.exec(select(Transcription)).all()}


def _backfill_snapshot(engine) -> list:
    with Session(engine) as session:
        return sorted(
            (str(t.id), t.title, str(t.hearing_id), t.reference_key, t.updated_datetime)
            for t in session.exec(select(Transcription)).all()
        )


def _old_dictations(engine) -> dict[str, UUID]:
    return {
        "a": _dictation(engine, title="Decision: PA/1/2026"),
        "same": _dictation(engine, title="Judgment: pa 1 2026"),  # the same key as a: suggested, never merged
        "b": _dictation(engine, title="Decision: PA/2/2026"),
        "none": _dictation(engine, title="Decision"),
        "empty": _dictation(engine, title=None),
        "kept": _dictation(engine, title="Decision: PA/9/2026", reference_key="chosen"),
    }


def test_the_backfill_dry_run_counts_dictations_and_writes_nothing(engine):
    _old_dictations(engine)
    before = _backfill_snapshot(engine)

    with Session(engine) as session:
        report = hearings.backfill_reference_keys(session, dry_run=True)

    assert _backfill_snapshot(engine) == before
    assert (
        report.dictations,
        report.dictations_with_reference,
        report.dictations_without_reference,
        report.dictations_written,
    ) == (5, 3, 2, 0)  # the one that has a key is not looked at


def test_the_backfill_writes_only_the_key_of_a_dictation_and_links_nothing(engine):
    ids = _old_dictations(engine)
    before = {row[0]: row for row in _backfill_snapshot(engine)}

    with Session(engine) as session:
        report = hearings.backfill_reference_keys(session)

    assert report.dictations_written == 3
    keys = _keys(engine)
    assert {name: keys[i] for name, i in ids.items()} == {
        "a": "pa12026",
        "same": "pa12026",
        "b": "pa22026",
        "none": None,
        "empty": None,
        "kept": "chosen",  # never overwritten
    }
    after = {row[0]: row for row in _backfill_snapshot(engine)}
    for transcription_id, row in before.items():  # the title, the link and the dates are as they were
        assert (after[transcription_id][1], after[transcription_id][2], after[transcription_id][4]) == (
            row[1],
            row[2],
            row[4],
        )
    assert all(row[2] == "None" for row in after.values())  # nothing linked, even the two with one key


def test_the_backfill_of_dictations_is_idempotent_and_resumable(engine):
    ids = _old_dictations(engine)

    with Session(engine) as session:
        first = hearings.backfill_reference_keys(session, limit=2, batch_size=1)
    assert first.dictations == 2 and first.dictations_written <= 2  # the first two by id, whichever they are
    with Session(engine) as session:
        rest = hearings.backfill_reference_keys(session, batch_size=2)
        again = hearings.backfill_reference_keys(session)

    keys = _keys(engine)
    assert sum(keys[i] is not None for i in ids.values()) == 4  # a, same, b and the one that was already chosen
    assert (first.dictations_written + rest.dictations_written, again.dictations_written) == (3, 0)
    assert again.dictations == 2  # only the two with no reference are looked at again


def test_the_command_reports_dictations_as_counts_only(engine):
    _dictation(engine, title="Decision: PA/secret/1")
    _dictation(engine, title="Decision")
    before = _backfill_snapshot(engine)

    with Session(engine) as session:
        text_report = hearings.run(["backfill-reference-keys", "--dry-run"], session)
        as_json = json.loads(hearings.run(["backfill-reference-keys", "--dry-run", "--json"], session))

    assert "Dictations without a key looked at: 2" in text_report
    assert "  with a reference in the title: 1" in text_report
    assert "  with no reference in the title (left empty): 1" in text_report
    assert "nothing is linked" in text_report
    assert (as_json["dictations"], as_json["dictations_with_reference"], as_json["dictations_without_reference"]) == (
        2,
        1,
        1,
    )
    assert "secret" not in text_report and "pasecret1" not in text_report  # counts only, never a reference
    assert _backfill_snapshot(engine) == before


def test_the_backfill_reads_nothing_but_the_id_and_the_title_of_a_dictation(engine):
    _old_dictations(engine)
    statements: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _record(_conn, _cursor, statement, *_rest):
        statements.append(statement)

    with Session(engine) as session:
        hearings.backfill_dictation_keys(session, dry_run=True)

    selects = [s for s in statements if "FROM transcription" in s]
    assert selects and all("transcription.title" in s and "transcription.jurisdiction_id" not in s for s in selects)


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="needs TEST_POSTGRES_URL (a throwaway Postgres)")
def test_on_postgres_a_link_made_during_a_save_waits_for_it_and_is_kept(monkeypatch):
    """``save_transcription`` holds the row (``_ensure_owner_unchanged``) from before it reads the link until its commit,
    so a link confirmed meanwhile comes after the save and the save cannot put the old value back."""
    from sqlalchemy import create_engine

    from alembic import command
    from transcribe_api.runtime import migrations

    engine = create_engine(os.environ["TEST_POSTGRES_URL"], pool_size=4)
    with engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    try:
        with engine.begin() as connection:
            config = migrations.alembic_config()
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
        with Session(engine) as session:
            judge = User(email="judge@example.test", azure_user_id="oid-judge")
            jurisdiction = Jurisdiction(code="PG", name="Postgres test", settings={})
            session.add_all([judge, jurisdiction])
            session.commit()
            judge_id, place_id = judge.id, jurisdiction.id
            hearing = Hearing(user_id=judge_id, jurisdiction_id=place_id, metadata_={})
            dictation = Transcription(user_id=judge_id, jurisdiction_id=place_id, title="Before")
            session.add_all([hearing, dictation])
            session.commit()
            hearing_id, dictation_id = hearing.id, dictation.id

        read, may_write = threading.Event(), threading.Event()

        class PausedBeforeTheMerge(Session):
            def merge(self, *args, **kwargs):
                read.set()
                assert may_write.wait(20)
                return super().merge(*args, **kwargs)

        monkeypatch.setattr(interface_dictation, "engine", engine)
        monkeypatch.setattr(interface_dictation, "Session", PausedBeforeTheMerge)
        outcomes = []

        def save():
            interface_dictation.save_transcription(Transcription(id=dictation_id, title="After"), judge_id, place_id)

        def link():
            with Session(engine) as session:
                record = hearings.find_hearing(session, hearing_id)
                outcomes.append(hearings.link_dictation(session, record, dictation_id, judge_id, place_id).status)

        saving, linking = threading.Thread(target=save), threading.Thread(target=link)
        saving.start()
        assert read.wait(20)
        linking.start()
        linking.join(0.5)
        waited = linking.is_alive()
        may_write.set()
        saving.join(20)
        linking.join(20)

        assert (waited, outcomes) == (True, ["linked"])
        with Session(engine) as session:
            row = session.get(Transcription, dictation_id)
            assert (row.title, row.hearing_id) == ("After", hearing_id)
    finally:
        engine.dispose()

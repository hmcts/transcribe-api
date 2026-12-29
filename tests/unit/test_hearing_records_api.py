"""DIAAT-554 part b (D30, D41, S-2.6): ``/api/hearing-records``, through the real application on SQLite.

A judge makes a hearing before it has a recording (POST: durable, idempotent, pinned to the template version it
starts with), reads it (GET), changes its case reference, date or template (PATCH: one stored reference, D41, the
same ``name_hearing`` as the live route) and asks which template New hearing preselects (GET last-template).
POST and PATCH need the flag ``hearing_records``; GET works without it. Someone else's hearing, or another
jurisdiction's, is the 404 of an unknown one and is recorded. A hearing made this way takes its first recording
with ``multi_day_hearings`` off.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from tests.unit.jurisdiction_fixtures import IAC_JURISDICTION_ID
from tests.unit.recording.blob_stores import install_memory_blob_storage, installed_memory_blob_storage
from tests.unit.recording.unit.async_upload_helpers import USER_ID, add_job, new_engine
from transcribe_api import jurisdiction_templates, setting_history
from transcribe_api.domain import audit, audit_recording, hearings
from transcribe_api.domain.auth import dependencies_dictation, dependencies_recording
from transcribe_api.domain.auth.app_token import Context
from transcribe_api.domain.auth.auth_models_dictation import AuthenticatedUser as DictationUser
from transcribe_api.domain.auth.auth_models_recording import AuthenticatedUser as RecordingUser
from transcribe_api.domain.models_dictation import AuditLog, JurisdictionTemplate, RoleAssignment, Transcription
from transcribe_api.domain.models_recording import Hearing, HearingWorkspace, JobStatus, SpeechBatchJob, User
from transcribe_api.runtime import settings_dictation
from transcribe_api.runtime.db_recording import get_session

OTHER_USER = UUID("00000000-0000-4000-8000-0000000000b2")
OTHER_JURISDICTION = UUID("00000000-0000-4000-8000-0000000000c3")
T0 = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
OCTET = {"Content-Type": "application/octet-stream"}
REFERENCE = "PA/01234/2026"


# --- the application, a database and what is in it ---------------------------------------------------------


@pytest.fixture
def engine(tmp_path):
    engine = new_engine(tmp_path / "hearing-records.db")
    yield engine
    engine.dispose()


@pytest.fixture
def records_on(monkeypatch):
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("HEARING_RECORDS", "true")
    settings_dictation.get_settings.cache_clear()


@pytest.fixture
def multi_day(monkeypatch):
    monkeypatch.setenv("MULTI_DAY_HEARINGS", "true")
    settings_dictation.get_settings.cache_clear()


class Judge:
    """Who the application thinks is signed in; ``acting_as`` changes it."""

    def __init__(self, app):
        self.app = app

    def acting_as(self, user_id: UUID = USER_ID, role: str = "Judge") -> None:
        db_user = User(
            id=user_id, azure_user_id=f"oid-{user_id}", email="judge@example.test", role=role, name="Ivy Judge"
        )
        ctx = Context("IAC", role)
        self.app.dependency_overrides[dependencies_dictation.get_current_user] = lambda: DictationUser(
            db_user=db_user, ctx=ctx
        )
        self.app.dependency_overrides[dependencies_recording.get_current_user] = lambda: RecordingUser(
            db_user=db_user, ctx=ctx
        )


@pytest.fixture
def app(engine, monkeypatch, mocker):
    from transcribe_api.api import routes_hearing_records
    from transcribe_api.api.app import create_app
    from transcribe_api.api.routes_recording import limiter
    from transcribe_api.runtime import db_connection

    install_memory_blob_storage(monkeypatch)

    async def submitted(session, job, *, created=False):
        job.status = JobStatus.SUBMITTED
        session.add(job)
        session.commit()
        session.refresh(job)
        return job

    mocker.patch("transcribe_api.stt.submission.submit_existing_job", new=submitted)
    limiter.reset()
    monkeypatch.setattr(audit, "get_engine", lambda: engine)  # audit rows of this area land here
    # The recording area's writer hands its rows to a worker thread that may run after the test: captured, never
    # sent to whatever database is configured (these tests read this area's rows only).
    monkeypatch.setattr(audit_recording, "_insert", lambda rows: None)
    monkeypatch.setattr(routes_hearing_records, "get_engine", lambda: engine)
    monkeypatch.setattr(db_connection, "get_engine", lambda: engine)

    def session():
        with Session(engine) as s:
            yield s

    application = create_app()
    application.dependency_overrides[get_session] = session
    Judge(application).acting_as()
    application.state.judge = Judge(application)
    return application


@pytest.fixture
def client(app) -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def acting_as(app):
    return app.state.judge.acting_as


def _text(body: dict) -> str:
    """The body as JSON text with every non-ASCII character escaped, so a lone surrogate can be sent."""
    return json.dumps(body)


def _create(client, *, headers=OCTET, **body):
    body.setdefault("case_reference", REFERENCE)
    return client.post("/api/hearing-records", content=_text(body), headers=headers)


def _patch(client, hearing_id, *, headers=OCTET, **body):
    return client.patch(f"/api/hearing-records/{hearing_id}", content=_text(body), headers=headers)


def _row(engine, hearing_id) -> Hearing | None:
    with Session(engine) as session:
        return session.get(Hearing, UUID(str(hearing_id)))


def _count(engine) -> int:
    with Session(engine) as session:
        return len(session.exec(select(Hearing)).all())


def _audit(engine, *events: str) -> list[AuditLog]:
    with Session(engine) as session:
        rows = session.exec(select(AuditLog).order_by(AuditLog.timestamp)).all()
    return [row for row in rows if not events or row.event_type in events]


def _stored_hearing(
    engine,
    *,
    user_id: UUID = USER_ID,
    jurisdiction_id: UUID = IAC_JURISDICTION_ID,
    created: datetime = T0,
    **columns,
) -> UUID:
    metadata = columns.pop("metadata", {"case_reference": "Earlier"})
    hearing = Hearing(
        user_id=user_id,
        jurisdiction_id=jurisdiction_id,
        metadata_=metadata,
        created_datetime=created,
        last_activity_at=created,
        **columns,
    )
    with Session(engine) as session:
        session.add(hearing)
        session.commit()
        return hearing.id


def _day(engine, hearing_id: UUID | None, *, day: date | None = None, **fields) -> SpeechBatchJob:
    return add_job(
        engine,
        hearing_id=hearing_id,
        hearing_date=day,
        created_datetime=fields.pop("created_datetime", T0),
        source_blob_path=None,
        jurisdiction_id=fields.pop("jurisdiction_id", IAC_JURISDICTION_ID),
        **fields,
    )


# --- templates ---------------------------------------------------------------------------------------------


# One box, linked to the one field a template needs: the dictated text. It is complete, so judges are offered it.
FIELDS = [{"tag": "Text", "label": "Text", "type": "dictated", "required": True}]


def _revision(sha: str) -> str:
    return jurisdiction_templates.revision_of(sha, FIELDS)


def _template(engine, *, name="Judgment", stage="live", sha="a" * 64, jurisdiction_id=IAC_JURISDICTION_ID) -> UUID:
    """A template saved once (version 1), complete."""
    row = JurisdictionTemplate(
        jurisdiction_id=jurisdiction_id,
        name=name,
        file_name="template.docx",
        content=sha.encode(),
        sha256=sha,
        boxes=[{"key": "Text", "label": "Text", "kind": "text", "options": [], "count": 1}],
        fields=FIELDS,
        stage=stage,
        enabled=stage == "live",
    )
    with Session(engine) as session:
        session.add(row)
        session.flush()
        setting_history.record(session, row, None)
        session.commit()
        return row.id


def _resave(engine, template_id: UUID, *, sha: str | None = None, stage: str | None = None, name: str | None = None):
    """A later save of the template: a new file (a new revision), another stage, or only another name."""
    with Session(engine) as session:
        row = session.get(JurisdictionTemplate, template_id)
        if sha is not None:
            row.sha256, row.content = sha, sha.encode()
        if stage is not None:
            row.stage, row.enabled = stage, stage == "live"
        if name is not None:
            row.name = name
        session.add(row)
        setting_history.record(session, row, None)
        session.commit()


def _delete_template(engine, template_id: UUID) -> None:
    with Session(engine) as session:
        session.delete(session.get(JurisdictionTemplate, template_id))
        session.commit()


def _tester(engine, user_id: UUID = USER_ID) -> None:
    with Session(engine) as session:
        session.add(RoleAssignment(user_id=user_id, jurisdiction_id=IAC_JURISDICTION_ID, role="Judge", tester=True))
        session.commit()


# --- POST: create ------------------------------------------------------------------------------------------


def test_a_hearing_is_made_with_a_reference_and_nothing_else(client, engine, records_on):
    response = _create(client, case_reference=f"  {REFERENCE} ")

    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["case_reference"], body["hearing_date"], body["template"], body["template_state"]) == (
        REFERENCE,
        None,
        None,
        None,
    )
    assert (body["durable"], body["day_count"], body["dictation_ids"], body["has_workspace"], body["decision"]) == (
        True,
        0,
        [],
        False,
        None,
    )
    row = _row(engine, body["hearing_id"])
    assert (row.user_id, row.jurisdiction_id, row.durable) == (USER_ID, IAC_JURISDICTION_ID, True)
    assert (row.metadata_, row.reference_key, row.create_key) == ({"case_reference": REFERENCE}, "pa012342026", None)
    assert row.last_activity_at is not None and row.template_id is None and row.template_revision is None
    (created,) = _audit(engine, "hearing.create")
    assert (created.outcome, created.object_type, created.object_id, created.detail) == (
        "success",
        "hearing",
        body["hearing_id"],
        {"source": "new_hearing"},
    )
    assert REFERENCE not in repr(created.detail)


def test_the_body_may_be_octet_stream_or_json_and_nothing_else(client, records_on):
    assert _create(client, headers={"Content-Type": "application/octet-stream"}).status_code == 201
    assert _create(client, headers={"Content-Type": "application/json"}, case_reference="PA/2").status_code == 201
    refused = client.post("/api/hearing-records", content=b"{}", headers={"Content-Type": "text/plain"})
    assert (refused.status_code, refused.json()["detail"]) == (415, "Send the hearing as application/octet-stream.")


def test_a_date_is_kept_and_shown(client, engine, records_on):
    body = _create(client, hearing_date="2026-12-01").json()
    assert body["hearing_date"] == "2026-12-01"
    assert _row(engine, body["hearing_id"]).hearing_date == date(2026, 12, 1)


@pytest.mark.parametrize(
    "body",
    [
        {"case_reference": ""},
        {"case_reference": "   "},
        {"case_reference": "x" * 201},
        {"case_reference": "two\nlines"},
        {"case_reference": "tab\there"},
        {"case_reference": "zero\u200bwidth"},
        {"case_reference": "line\u2028separator"},
        {"case_reference": "half\ud83d"},
        {"case_reference": 12},
        {},
        {"case_reference": "PA/1", "template_revision": "abc"},
        {"case_reference": "PA/1", "hearing_date": "not a date"},
        {"case_reference": "PA/1", "title": "extra"},
        {"case_reference": "PA/1", "idempotency_key": ""},
        {"case_reference": "PA/1", "idempotency_key": "k" * 65},
        {"case_reference": "PA/1", "idempotency_key": "nul\u0000"},
    ],
)
def test_an_invalid_body_is_422_and_makes_nothing(client, engine, records_on, body):
    response = client.post("/api/hearing-records", content=_text(body), headers=OCTET)
    assert response.status_code == 422
    assert all(error["loc"][0] == "body" and "input" not in error for error in response.json()["detail"])
    assert _count(engine) == 0


def test_a_case_reference_is_judged_exactly_as_the_live_route_judges_it(client, engine, records_on):
    """One validator (domain/hearings.py): the same message for the same text, whichever route is asked."""
    existing = _stored_hearing(engine)
    texts = ["", "   ", "x" * 201, "two\nlines", "zero\u200bwidth", "\u2029"]
    for text in texts:
        new = client.post("/api/hearing-records", content=_text({"case_reference": text}), headers=OCTET)
        live = client.patch(
            f"/api/v1/hearings/{existing}/case-reference",
            content=_text({"case_reference": text}),
            headers={"Content-Type": "application/json"},
        )
        assert new.status_code == live.status_code == 422, text
        assert [e["msg"] for e in new.json()["detail"]] == [e["msg"] for e in live.json()["detail"]], text
    assert _count(engine) == 1


def test_half_of_a_character_is_refused_too(client, engine, records_on):
    """(The live route's JSON parser lets it through to its own check; this one's refuses it first.)"""
    response = client.post("/api/hearing-records", content='{"case_reference": "half\\ud83d"}', headers=OCTET)
    assert response.status_code == 422
    assert _count(engine) == 0


def test_a_body_that_is_far_too_large_is_413(client, engine, records_on):
    response = _create(client, case_reference="x" * 20_000)
    assert response.status_code == 413
    assert _count(engine) == 0


def test_a_user_who_is_not_a_judge_is_refused(client, engine, records_on, acting_as):
    acting_as(role="LegalTextManager")
    response = _create(client)
    assert (response.status_code, response.json()["detail"]["code"]) == (403, "permission_denied")
    assert _count(engine) == 0


def test_with_the_flag_off_a_hearing_cannot_be_made(client, engine):
    response = _create(client)
    assert (response.status_code, response.json()["detail"]["code"]) == (404, "hearing_records_off")
    assert _count(engine) == 0 and _audit(engine, "hearing.create") == []


def test_the_retention_guard_holds_it_off_in_production_even_with_the_flag_on(client, engine, records_on, monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    settings_dictation.get_settings.cache_clear()
    assert _create(client).json()["detail"]["code"] == "hearing_records_off"
    monkeypatch.setenv("HEARING_RETENTION_AGREED", "true")
    settings_dictation.get_settings.cache_clear()
    assert _create(client).status_code == 201


# --- POST: the template pin --------------------------------------------------------------------------------


def test_a_hearing_with_a_template_is_pinned_to_its_current_version(client, engine, records_on):
    template_id = _template(engine)

    body = _create(client, template_id=str(template_id)).json()

    row = _row(engine, body["hearing_id"])
    assert (row.template_id, row.template_revision) == (template_id, _revision("a" * 64))
    assert body["template"] == {
        "id": str(template_id),
        "name": "Judgment",
        "revision": _revision("a" * 64),
        "version": 1,
    }
    assert body["template_state"] == "current"


def test_a_hearing_can_start_with_no_template(client, engine, records_on):
    body = _create(client).json()
    assert body["template"] is None and body["template_state"] is None
    assert _row(engine, body["hearing_id"]).template_id is None


@pytest.mark.parametrize("stage", ["draft", "test"])
def test_a_template_not_live_is_not_available_to_a_judge(client, engine, records_on, stage):
    template_id = _template(engine, stage=stage)
    response = _create(client, template_id=str(template_id))
    assert (response.status_code, response.json()["detail"]["code"]) == (400, "template_not_available")
    assert _count(engine) == 0


def test_an_unknown_template_or_another_jurisdictions_is_not_available(client, engine, records_on):
    elsewhere = _template(engine, jurisdiction_id=OTHER_JURISDICTION)
    for template_id in (uuid4(), elsewhere):
        response = _create(client, template_id=str(template_id))
        assert (response.status_code, response.json()["detail"]["code"]) == (400, "template_not_available")
    assert _count(engine) == 0


def test_a_template_in_test_is_available_to_the_test_group_only(client, engine, records_on, acting_as):
    template_id = _template(engine, stage="test")
    acting_as(OTHER_USER)
    assert _create(client, template_id=str(template_id)).status_code == 400  # not in the test group

    _tester(engine)
    acting_as(USER_ID)
    response = _create(client, template_id=str(template_id))
    assert response.status_code == 201
    assert response.json()["template"]["name"] == "Judgment"


def test_a_version_of_the_template_the_judge_may_use_can_be_pinned(client, engine, records_on):
    template_id = _template(engine, sha="a" * 64)
    _resave(engine, template_id, sha="b" * 64)  # a later save: version 2, the current one

    old = _create(client, template_id=str(template_id), template_revision=_revision("a" * 64)).json()
    assert (old["template"]["revision"], old["template"]["version"]) == (_revision("a" * 64), 1)
    assert old["template_state"] == "newer_available"

    now = _create(client, template_id=str(template_id), template_revision=_revision("b" * 64)).json()
    assert (now["template"]["version"], now["template_state"]) == (2, "current")


def test_a_revision_the_judge_cannot_use_is_refused(client, engine, records_on):
    template_id = _template(engine)
    response = _create(client, template_id=str(template_id), template_revision=_revision("f" * 64))
    assert (response.status_code, response.json()["detail"]["code"]) == (400, "template_revision_not_available")
    assert _count(engine) == 0


def test_a_version_that_was_only_ever_a_draft_cannot_be_pinned(client, engine, records_on):
    template_id = _template(engine, stage="draft", sha="d" * 64)
    _resave(engine, template_id, stage="live", sha="e" * 64)
    response = _create(client, template_id=str(template_id), template_revision=_revision("d" * 64))
    assert response.status_code == 400


# --- POST: idempotent --------------------------------------------------------------------------------------


def test_the_same_key_gives_the_hearing_already_made(client, engine, records_on):
    first = _create(client, idempotency_key="new-hearing-1")
    again = _create(client, idempotency_key="new-hearing-1")

    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json() == first.json()
    assert _count(engine) == 1
    created = _audit(engine, "hearing.create")
    assert [r.detail for r in created] == [
        {"source": "new_hearing"},
        {"source": "new_hearing", "replayed": True},
    ]
    assert {r.object_id for r in created} == {first.json()["hearing_id"]}


def test_a_retry_gets_the_hearing_whatever_else_it_says_and_even_if_the_template_has_gone(client, engine, records_on):
    template_id = _template(engine)
    first = _create(client, idempotency_key="k", template_id=str(template_id)).json()
    _resave(engine, template_id, stage="draft")  # switched off since

    again = _create(client, idempotency_key="k", case_reference="Another", template_id=str(template_id))

    assert again.status_code == 200
    assert again.json()["hearing_id"] == first["hearing_id"] and again.json()["case_reference"] == REFERENCE


def test_a_key_is_the_users_own(client, engine, records_on, acting_as):
    mine = _create(client, idempotency_key="shared").json()
    acting_as(OTHER_USER)
    theirs = _create(client, idempotency_key="shared")
    assert theirs.status_code == 201 and theirs.json()["hearing_id"] != mine["hearing_id"]


def test_a_key_already_used_in_another_jurisdiction_is_409_and_hands_back_nothing(client, engine, records_on):
    elsewhere = _stored_hearing(engine, jurisdiction_id=OTHER_JURISDICTION, create_key="used")

    response = _create(client, idempotency_key="used")

    assert (response.status_code, response.json()["detail"]["code"]) == (409, "idempotency_key_used")
    assert str(elsewhere) not in response.text
    assert _count(engine) == 1
    (refused,) = _audit(engine, "hearing.create")
    assert refused.outcome == "denied" and refused.detail == {"jurisdiction_blocked": True}


def test_two_requests_with_one_key_together_make_one_hearing(engine, monkeypatch):
    """The second passes the lookup before the first has committed: the unique key refuses its insert, and it
    gets the first's hearing."""
    user = USER_ID
    with Session(engine) as one, Session(engine) as two:
        real = hearings.hearing_for_create_key
        calls = {"n": 0}

        def blind_the_first_time(session, user_id, jurisdiction_id, create_key):
            calls["n"] += 1
            return None if calls["n"] == 1 else real(session, user_id, jurisdiction_id, create_key)

        first, created_first = hearings.create_hearing(
            one, user_id=user, jurisdiction_id=IAC_JURISDICTION_ID, case_reference="A", create_key="race"
        )
        monkeypatch.setattr(hearings, "hearing_for_create_key", blind_the_first_time)
        second, created_second = hearings.create_hearing(
            two, user_id=user, jurisdiction_id=IAC_JURISDICTION_ID, case_reference="B", create_key="race"
        )

    assert (created_first, created_second) == (True, False)
    assert second.id == first.id and _count(engine) == 1


def test_the_race_in_another_jurisdiction_is_the_same_409(engine, monkeypatch):
    _stored_hearing(engine, jurisdiction_id=OTHER_JURISDICTION, create_key="race")
    with Session(engine) as session:
        # The first lookup misses it (the other request has not committed yet); the insert then meets it.
        monkeypatch.setattr(hearings, "_by_create_key", _first_none_then(hearings._by_create_key))
        with pytest.raises(hearings.IdempotencyKeyUsed):
            hearings.create_hearing(
                session, user_id=USER_ID, jurisdiction_id=IAC_JURISDICTION_ID, case_reference="A", create_key="race"
            )


def _first_none_then(real):
    calls = {"n": 0}

    def lookup(*args):
        calls["n"] += 1
        return None if calls["n"] == 1 else real(*args)

    return lookup


# --- GET ---------------------------------------------------------------------------------------------------


def test_a_hearing_is_read_by_its_owner(client, engine, records_on):
    created = _create(client, hearing_date="2026-12-01").json()
    response = client.get(f"/api/hearing-records/{created['hearing_id']}")
    assert response.status_code == 200
    body = response.json()
    assert body == created
    assert set(body) == {
        "hearing_id",
        "case_reference",
        "hearing_date",
        "template",
        "template_state",
        "durable",
        "created_at",
        "updated_at",
        "last_activity_at",
        "day_count",
        "dictation_ids",
        "has_workspace",
        "decision",
    }


def test_reading_works_with_the_flag_off(client, engine):
    hearing_id = _stored_hearing(engine, durable=True)
    assert client.get(f"/api/hearing-records/{hearing_id}").status_code == 200


def test_the_reference_a_judge_sees_and_the_days_it_has(client, engine):
    hearing_id = _stored_hearing(engine, metadata={"case_reference": "PA/9"})
    _day(engine, hearing_id, day=date(2026, 11, 3), status=JobStatus.SUCCEEDED)
    _day(engine, hearing_id, day=date(2026, 11, 2), status=JobStatus.SUCCEEDED)

    body = client.get(f"/api/hearing-records/{hearing_id}").json()

    assert (body["case_reference"], body["day_count"], body["durable"]) == ("PA/9", 2, False)
    assert body["hearing_date"] == "2026-11-02"  # no date of its own: the first day's


def test_the_hearings_own_date_wins_over_a_days(client, engine):
    hearing_id = _stored_hearing(engine, hearing_date=date(2026, 10, 1))
    _day(engine, hearing_id, day=date(2026, 11, 2))
    assert client.get(f"/api/hearing-records/{hearing_id}").json()["hearing_date"] == "2026-10-01"


def test_a_job_from_before_hearings_is_a_hearing_with_its_own_id(client, engine):
    legacy = _day(engine, None, metadata_={"case_reference": "PA/legacy", "audio_file_name": "a.mp3"})

    response = client.get(f"/api/hearing-records/{legacy.id}")

    assert response.status_code == 200
    body = response.json()
    assert (body["hearing_id"], body["case_reference"], body["day_count"], body["durable"]) == (
        str(legacy.id),
        "PA/legacy",
        1,
        False,
    )
    assert body["template"] is None and _count(engine) == 0  # read, not stored


@pytest.mark.parametrize("whose", ["another_user", "another_jurisdiction"])
def test_someone_elses_hearing_is_not_found_and_the_refusal_is_recorded(client, engine, whose):
    hearing_id = _stored_hearing(
        engine,
        user_id=OTHER_USER if whose == "another_user" else USER_ID,
        jurisdiction_id=IAC_JURISDICTION_ID if whose == "another_user" else OTHER_JURISDICTION,
        metadata={"case_reference": "PA/secret"},
    )

    response = client.get(f"/api/hearing-records/{hearing_id}")

    assert response.status_code == 404 and "PA/secret" not in response.text
    unknown = client.get(f"/api/hearing-records/{uuid4()}")
    assert (unknown.status_code, unknown.json()["detail"]) == (
        404,
        response.json()["detail"],
    )  # the same answer, to the word
    (refusal,) = _audit(engine, "ACCESS_DENIED")
    assert (refusal.outcome, refusal.object_id, refusal.user_id) == ("denied", str(hearing_id), str(USER_ID))
    assert "PA/secret" not in repr(refusal.detail)


def test_someone_elses_job_from_before_hearings_is_not_found_either(client, engine):
    legacy = _day(engine, None, user_id=OTHER_USER)
    assert client.get(f"/api/hearing-records/{legacy.id}").status_code == 404
    unowned = _day(engine, None, user_id=None)
    assert client.get(f"/api/hearing-records/{unowned.id}").status_code == 404


def test_a_malformed_id_is_422_and_a_user_without_the_permission_is_refused(client, engine, acting_as):
    assert client.get("/api/hearing-records/not-a-uuid").status_code == 422
    acting_as(role="JurisdictionAdministrator")
    assert client.get(f"/api/hearing-records/{uuid4()}").status_code == 403


# --- GET: the template's state -----------------------------------------------------------------------------


def test_the_template_state_is_current_while_the_pin_is_the_live_version(client, engine, records_on):
    template_id = _template(engine)
    hearing_id = _create(client, template_id=str(template_id)).json()["hearing_id"]
    _resave(engine, template_id, name="Judgment (renamed)")  # a name alone does not change the revision

    body = client.get(f"/api/hearing-records/{hearing_id}").json()

    assert body["template_state"] == "current"
    assert (body["template"]["name"], body["template"]["version"]) == ("Judgment (renamed)", 2)


def test_the_template_state_is_newer_available_once_the_template_changed(client, engine, records_on):
    template_id = _template(engine, sha="a" * 64)
    hearing_id = _create(client, template_id=str(template_id)).json()["hearing_id"]
    _resave(engine, template_id, sha="b" * 64)

    body = client.get(f"/api/hearing-records/{hearing_id}").json()

    assert body["template_state"] == "newer_available"
    # The hearing keeps what it started with: that version, by its number, and its name then.
    assert body["template"] == {
        "id": str(template_id),
        "name": "Judgment",
        "revision": _revision("a" * 64),
        "version": 1,
    }
    assert _row(engine, hearing_id).template_revision == _revision("a" * 64)


def test_the_template_state_is_no_longer_offered_once_it_is_switched_off(client, engine, records_on):
    template_id = _template(engine, sha="a" * 64)
    hearing_id = _create(client, template_id=str(template_id)).json()["hearing_id"]
    _resave(engine, template_id, stage="draft")

    body = client.get(f"/api/hearing-records/{hearing_id}").json()

    assert body["template_state"] == "no_longer_offered"
    # The version it started with is still read from the history.
    assert (body["template"]["name"], body["template"]["revision"]) == ("Judgment", _revision("a" * 64))


def test_the_template_state_is_no_longer_offered_once_it_is_deleted_and_the_pin_stays(client, engine, records_on):
    template_id = _template(engine)
    hearing_id = _create(client, template_id=str(template_id)).json()["hearing_id"]
    _delete_template(engine, template_id)

    body = client.get(f"/api/hearing-records/{hearing_id}").json()

    assert body["template_state"] == "no_longer_offered"
    assert body["template"]["id"] == str(template_id) and body["template"]["revision"] == _revision("a" * 64)
    assert _row(engine, hearing_id).template_id == template_id


def test_a_hearing_pinned_to_a_template_in_test_is_no_longer_offered_to_someone_who_left_the_test_group(
    client, engine, records_on, acting_as
):
    template_id = _template(engine, stage="test")
    _tester(engine)
    hearing_id = _create(client, template_id=str(template_id)).json()["hearing_id"]
    with Session(engine) as session:
        for assignment in session.exec(select(RoleAssignment)).all():
            session.delete(assignment)
        session.commit()

    assert client.get(f"/api/hearing-records/{hearing_id}").json()["template_state"] == "no_longer_offered"


# --- PATCH -------------------------------------------------------------------------------------------------


def test_the_case_reference_is_changed_through_the_one_stored_field(client, engine, records_on):
    hearing_id = _create(client).json()["hearing_id"]
    _day(engine, UUID(hearing_id), status=JobStatus.SUCCEEDED, metadata_={"case_reference": "From the job"})

    response = _patch(client, hearing_id, case_reference="  PA/55555/2026  ")

    assert response.status_code == 200, response.text
    assert response.json()["case_reference"] == "PA/55555/2026"
    row = _row(engine, hearing_id)
    assert (row.metadata_["case_reference"], row.reference_key) == ("PA/55555/2026", "pa555552026")
    # D41: the live hearing page, the list and this record read the one field.
    live = client.get(f"/api/v1/hearings/{hearing_id}").json()
    assert live["case_reference"] == "PA/55555/2026"
    (listed,) = client.get("/api/v1/hearings").json()["hearings"]
    assert listed["case_reference"] == "PA/55555/2026"
    (edit,) = _audit(engine, "hearing.edit")
    assert (edit.outcome, edit.object_id, edit.detail) == ("success", hearing_id, {"kind": "case_reference"})
    assert "PA/55555" not in repr([r.detail for r in _audit(engine)])


def test_the_live_route_still_changes_the_same_field_with_the_flag_off(client, engine):
    hearing_id = _stored_hearing(engine)
    _day(engine, hearing_id, status=JobStatus.SUCCEEDED)

    response = client.patch(f"/api/v1/hearings/{hearing_id}/case-reference", json={"case_reference": "PA/live/1"})

    assert response.status_code == 200
    assert client.get(f"/api/hearing-records/{hearing_id}").json()["case_reference"] == "PA/live/1"
    assert _row(engine, hearing_id).reference_key == "palive1"


def test_the_date_is_set_changed_and_cleared_one_audit_row_each_time_it_changes(client, engine, records_on):
    hearing_id = _create(client).json()["hearing_id"]

    assert _patch(client, hearing_id, hearing_date="2026-12-01").json()["hearing_date"] == "2026-12-01"
    assert _patch(client, hearing_id, hearing_date="2026-12-01").status_code == 200  # nothing to change
    assert _patch(client, hearing_id, hearing_date="2026-12-02").json()["hearing_date"] == "2026-12-02"
    assert _patch(client, hearing_id, hearing_date=None).json()["hearing_date"] is None
    assert _row(engine, hearing_id).hearing_date is None

    assert [r.detail for r in _audit(engine, "hearing.edit")] == [{"kind": "hearing_date"}] * 3


def test_the_template_is_pointed_elsewhere_and_nothing_else_is_touched(client, engine, records_on):
    first = _template(engine, name="First", sha="a" * 64)
    second = _template(engine, name="Second", sha="c" * 64)
    hearing_id = _create(client, template_id=str(first), hearing_date="2026-12-01").json()["hearing_id"]
    before = _row(engine, hearing_id)

    response = _patch(client, hearing_id, template_id=str(second))

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["template"]["id"], body["template"]["name"], body["template_state"]) == (
        str(second),
        "Second",
        "current",
    )
    row = _row(engine, hearing_id)
    assert (row.template_id, row.template_revision) == (second, _revision("c" * 64))
    assert (row.metadata_, row.reference_key, row.hearing_date, row.durable, row.created_datetime) == (
        before.metadata_,
        before.reference_key,
        before.hearing_date,
        before.durable,
        before.created_datetime,
    )
    (edit,) = _audit(engine, "hearing.edit")
    assert edit.detail == {"kind": "template"}


def test_choosing_the_same_template_again_moves_the_pin_to_its_current_version(client, engine, records_on):
    template_id = _template(engine, sha="a" * 64)
    hearing_id = _create(client, template_id=str(template_id)).json()["hearing_id"]
    _resave(engine, template_id, sha="b" * 64)

    body = _patch(client, hearing_id, template_id=str(template_id)).json()

    assert (body["template"]["revision"], body["template_state"]) == (_revision("b" * 64), "current")


def test_a_version_of_the_pinned_template_can_be_chosen_without_naming_the_template(client, engine, records_on):
    template_id = _template(engine, sha="a" * 64)
    _resave(engine, template_id, sha="b" * 64)
    hearing_id = _create(client, template_id=str(template_id)).json()["hearing_id"]  # the current one

    body = _patch(client, hearing_id, template_revision=_revision("a" * 64)).json()

    assert (body["template"]["version"], body["template_state"]) == (1, "newer_available")


def test_a_revision_with_no_template_to_apply_it_to_is_400(client, engine, records_on):
    hearing_id = _create(client).json()["hearing_id"]
    response = _patch(client, hearing_id, template_revision=_revision("a" * 64))
    assert (response.status_code, response.json()["detail"]["code"]) == (400, "template_required")


def test_the_template_can_be_taken_off(client, engine, records_on):
    template_id = _template(engine)
    hearing_id = _create(client, template_id=str(template_id)).json()["hearing_id"]

    body = _patch(client, hearing_id, template_id=None).json()

    assert (body["template"], body["template_state"]) == (None, None)
    row = _row(engine, hearing_id)
    assert (row.template_id, row.template_revision) == (None, None)
    assert [r.detail for r in _audit(engine, "hearing.edit")] == [{"kind": "template"}]


def test_a_template_the_judge_cannot_choose_changes_nothing_not_even_the_rest_of_the_body(client, engine, records_on):
    hearing_id = _create(client).json()["hearing_id"]
    draft = _template(engine, stage="draft")

    response = _patch(client, hearing_id, case_reference="PA/other", hearing_date="2026-12-01", template_id=str(draft))

    assert (response.status_code, response.json()["detail"]["code"]) == (400, "template_not_available")
    row = _row(engine, hearing_id)
    assert (row.metadata_["case_reference"], row.hearing_date, row.template_id) == (REFERENCE, None, None)
    assert _audit(engine, "hearing.edit") == []


def test_each_kind_changed_is_its_own_audit_row_with_no_reference_in_it(client, engine, records_on):
    template_id = _template(engine)
    hearing_id = _create(client).json()["hearing_id"]

    response = _patch(
        client, hearing_id, case_reference="PA/77777/2026", hearing_date="2026-12-01", template_id=str(template_id)
    )

    assert response.status_code == 200, response.text
    edits = _audit(engine, "hearing.edit")
    assert sorted(r.detail["kind"] for r in edits) == ["case_reference", "hearing_date", "template"]
    assert all(r.object_id == hearing_id and r.object_type == "hearing" and r.outcome == "success" for r in edits)
    assert all(set(r.detail) == {"kind"} for r in edits)
    assert "77777" not in repr([r.detail for r in edits])


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"case_reference": None},
        {"case_reference": ""},
        {"hearing_date": "soon"},
        {"template_id": "x"},
        {"title": "extra"},
        {"template_revision": None},
    ],
)
def test_an_empty_or_invalid_change_is_422(client, engine, records_on, body):
    hearing_id = _create(client).json()["hearing_id"]
    response = _patch(client, hearing_id, **body)
    assert response.status_code == 422
    assert all("input" not in e for e in response.json()["detail"])
    assert _audit(engine, "hearing.edit") == []


def test_a_revision_with_the_template_taken_off_is_422(client, engine, records_on):
    hearing_id = _create(client).json()["hearing_id"]
    assert _patch(client, hearing_id, template_id=None, template_revision="abc").status_code == 422


def test_with_the_flag_off_a_hearing_cannot_be_changed(client, engine):
    hearing_id = _stored_hearing(engine, durable=True)
    response = _patch(client, hearing_id, case_reference="PA/changed")
    assert (response.status_code, response.json()["detail"]["code"]) == (404, "hearing_records_off")
    assert _row(engine, hearing_id).metadata_ == {"case_reference": "Earlier"}


def test_someone_elses_hearing_cannot_be_changed(client, engine, records_on):
    theirs = _stored_hearing(engine, user_id=OTHER_USER)
    elsewhere = _stored_hearing(engine, jurisdiction_id=OTHER_JURISDICTION)
    for hearing_id in (theirs, elsewhere, uuid4()):
        response = _patch(client, hearing_id, case_reference="PA/mine", hearing_date="2026-12-01")
        assert response.status_code == 404
    assert _row(engine, theirs).metadata_ == {"case_reference": "Earlier"}
    assert _row(engine, elsewhere).hearing_date is None
    assert len(_audit(engine, "ACCESS_DENIED")) == 2 and _audit(engine, "hearing.edit") == []


def test_a_job_from_before_hearings_is_stored_as_a_hearing_when_it_is_changed(client, engine, records_on):
    legacy = _day(engine, None, status=JobStatus.SUCCEEDED, metadata_={"case_reference": "PA/legacy"})

    response = _patch(client, legacy.id, hearing_date="2026-12-01")

    assert response.status_code == 200, response.text
    row = _row(engine, legacy.id)
    assert row is not None and row.hearing_date == date(2026, 12, 1) and row.user_id == USER_ID
    assert response.json()["day_count"] == 1 and response.json()["case_reference"] == "PA/legacy"


def test_a_hearing_deleted_meanwhile_is_not_found(client, engine, records_on, monkeypatch):
    hearing_id = _create(client).json()["hearing_id"]
    monkeypatch.setattr(hearings, "edit_hearing", lambda *args, **kwargs: None)
    assert _patch(client, hearing_id, hearing_date="2026-12-01").status_code == 404


# --- GET last-template -------------------------------------------------------------------------------------


def test_last_template_is_null_for_a_judge_with_none(client, engine, records_on):
    _create(client)  # a hearing with no template
    response = client.get("/api/hearing-records/last-template")
    assert (response.status_code, response.json()) == (200, {"template_id": None})


def test_last_template_is_the_one_of_the_most_recent_hearing_that_has_one(client, engine, records_on):
    older, newer = _template(engine, name="Older", sha="a" * 64), _template(engine, name="Newer", sha="b" * 64)
    _stored_hearing(engine, template_id=older, template_revision="x", created=T0)
    _stored_hearing(engine, template_id=newer, template_revision="y", created=T0 + timedelta(days=1))
    _stored_hearing(engine, created=T0 + timedelta(days=2))  # more recent, but no template

    assert client.get("/api/hearing-records/last-template").json() == {"template_id": str(newer)}


def test_last_template_is_the_callers_own_in_this_jurisdiction_only(client, engine, records_on):
    mine = _template(engine)
    _stored_hearing(engine, template_id=mine, template_revision="x", created=T0)
    _stored_hearing(
        engine, user_id=OTHER_USER, template_id=uuid4(), template_revision="x", created=T0 + timedelta(days=1)
    )
    _stored_hearing(
        engine,
        jurisdiction_id=OTHER_JURISDICTION,
        template_id=uuid4(),
        template_revision="x",
        created=T0 + timedelta(days=2),
    )

    assert client.get("/api/hearing-records/last-template").json() == {"template_id": str(mine)}


def test_last_template_follows_the_hearings_a_judge_makes(client, engine, records_on):
    first, second = _template(engine, name="One", sha="a" * 64), _template(engine, name="Two", sha="b" * 64)
    _create(client, template_id=str(first))
    assert client.get("/api/hearing-records/last-template").json() == {"template_id": str(first)}
    _create(client, template_id=str(second))
    assert client.get("/api/hearing-records/last-template").json() == {"template_id": str(second)}


def test_last_template_needs_the_flag_as_new_hearing_does(client, engine):
    _stored_hearing(engine, template_id=uuid4(), template_revision="x")
    response = client.get("/api/hearing-records/last-template")
    assert (response.status_code, response.json()["detail"]["code"]) == (404, "hearing_records_off")


def test_last_template_is_not_taken_for_a_hearing_id(client, engine, records_on):
    """It is declared before ``/{hearing_id}``: it is not a malformed UUID."""
    assert client.get("/api/hearing-records/last-template").status_code == 200


# --- the first recording of a hearing made here ------------------------------------------------------------


def _record(client, hearing_id, **body):
    return client.post(
        "/api/v1/jobs", json={"audio_url": "https://storage.example.com/a.wav", "hearing_id": str(hearing_id), **body}
    )


def test_the_first_recording_of_a_hearing_made_here_needs_no_multi_day_flag(client, engine, records_on):
    hearing_id = UUID(_create(client, case_reference="PA/typed/1").json()["hearing_id"])

    first = _record(client, hearing_id, metadata={"case_reference": "PA/from/the/job", "audio_file_name": "a.mp3"})

    assert first.status_code == 201, first.text
    assert first.json()["hearing_id"] == str(hearing_id)
    # The job's reference does not overwrite the hearing's.
    read = client.get(f"/api/hearing-records/{hearing_id}").json()
    assert (read["case_reference"], read["day_count"]) == ("PA/typed/1", 1)
    assert _row(engine, hearing_id).metadata_ == {"case_reference": "PA/typed/1"}


def test_a_second_recording_needs_the_flag_as_it_always_did(client, engine, records_on):
    hearing_id = UUID(_create(client).json()["hearing_id"])
    assert _record(client, hearing_id).status_code == 201

    second = _record(client, hearing_id)

    assert second.status_code == 403
    assert second.json()["detail"] == "Hearings with recordings of several days are not switched on"
    assert client.get(f"/api/hearing-records/{hearing_id}").json()["day_count"] == 1


def test_with_the_flag_on_a_second_recording_is_added_as_before(client, engine, records_on, multi_day):
    hearing_id = UUID(_create(client).json()["hearing_id"])
    assert _record(client, hearing_id).status_code == 201
    assert _record(client, hearing_id).status_code == 201
    assert client.get(f"/api/hearing-records/{hearing_id}").json()["day_count"] == 2


def test_a_hearing_that_was_not_made_here_still_needs_the_flag_for_a_recording(client, engine):
    """A hearing from a recording (not durable, and with a day): 403, exactly as before."""
    recorded = _stored_hearing(engine)
    empty_but_not_durable = _stored_hearing(engine, durable=False)
    for hearing_id in (recorded, empty_but_not_durable, uuid4()):
        assert _record(client, hearing_id).status_code == 403
    with Session(engine) as session:
        assert session.exec(select(SpeechBatchJob)).all() == []


def test_someone_elses_empty_hearing_is_refused_as_before_and_attached_to_nothing(client, engine):
    theirs = _stored_hearing(engine, user_id=OTHER_USER, durable=True)
    elsewhere = _stored_hearing(engine, jurisdiction_id=OTHER_JURISDICTION, durable=True)
    for hearing_id in (theirs, elsewhere):
        assert _record(client, hearing_id).status_code == 403
    with Session(engine) as session:
        assert session.exec(select(SpeechBatchJob)).all() == []


def test_the_first_recording_works_with_hearing_records_off_for_a_hearing_that_exists(client, engine):
    """The route guards creating; the record is read and attached to whatever the flag says (D30: a judge can
    always use what is there)."""
    hearing_id = _stored_hearing(engine, durable=True)
    assert _record(client, hearing_id).status_code == 201


# --- the routes and their permission ------------------------------------------------------------------------


def test_every_route_declares_hearing_own_and_the_literal_path_comes_before_the_id(app):
    from tests.unit.test_permission_matrix import guarded, routes_of

    routes = [r for r in guarded(routes_of(app)[0]) if r.path.startswith("/api/hearing-records")]
    assert [(r.method, r.path) for r in routes] == [
        ("POST", "/api/hearing-records"),
        ("GET", "/api/hearing-records/last-template"),
        ("POST", "/api/hearing-records/matches"),  # DIAAT-554 part e, a body (DIAAT-547 gate B1)
        ("GET", "/api/hearing-records/{hearing_id}"),
        ("PATCH", "/api/hearing-records/{hearing_id}"),
        ("PUT", "/api/hearing-records/{hearing_id}/dictations/{transcription_id}"),  # DIAAT-554 part c
        ("DELETE", "/api/hearing-records/{hearing_id}/dictations/{transcription_id}"),
        ("DELETE", "/api/hearing-records/{hearing_id}"),  # DIAAT-554 part f, backend-18
        ("GET", "/api/hearing-records/{hearing_id}/workspace"),  # DIAAT-554 part d
        ("PUT", "/api/hearing-records/{hearing_id}/workspace"),
        ("DELETE", "/api/hearing-records/{hearing_id}/workspace"),
    ]  # the literal path is declared before the id, or it would be taken for a malformed UUID
    assert all(r.permission_sets() == {frozenset({"hearing.own"})} for r in routes)


def test_the_openapi_describes_both_body_types_of_post_and_patch(app):
    paths = app.openapi()["paths"]
    for method, path in (("post", "/api/hearing-records"), ("patch", "/api/hearing-records/{hearing_id}")):
        content = paths[path][method]["requestBody"]["content"]
        assert set(content) == {"application/octet-stream", "application/json"}


# --- DELETE /api/hearing-records/{id}: a hearing and what belongs to it (backend-18, D4) ------------------------------


def _workspace(engine, hearing_id: UUID) -> None:
    with Session(engine) as session:
        session.add(
            HearingWorkspace(
                hearing_id=hearing_id, transcript={"a": []}, form_data={"notes": "mine"}, revision=1, updated_by=USER_ID
            )
        )
        session.commit()


def _dictation(engine, hearing_id: UUID, *, user_id: UUID = USER_ID) -> UUID:
    row = Transcription(
        user_id=user_id, jurisdiction_id=IAC_JURISDICTION_ID, title="Decision: PA/1", hearing_id=hearing_id
    )
    with Session(engine) as session:
        session.add(row)
        session.commit()
        return row.id


def _kept(engine, model, key: UUID):
    with Session(engine) as session:
        return session.get(model, key)


def _recordings_off(monkeypatch) -> None:
    """The IAC without ``hearing_recordings``: the switch that makes the recording area (/api/v1) answer 404."""
    import dataclasses

    from tests.unit.jurisdiction_fixtures import iac_membership
    from transcribe_api.domain import jurisdictions
    from transcribe_api.domain.jurisdictions import JurisdictionFeatures, JurisdictionSettings

    def membership(code, role):
        if code != "IAC":
            return None
        settings = JurisdictionSettings(template="iac_decision", features=JurisdictionFeatures(hearing_recordings=False))
        return dataclasses.replace(iac_membership(role), settings=settings)

    monkeypatch.setattr(jurisdictions, "_load_membership", membership)


def _delete(client, hearing_id) -> int:
    return client.delete(f"/api/hearing-records/{hearing_id}").status_code


def test_deleting_a_hearing_deletes_its_days_then_its_workspace_and_unlinks_its_dictation(client, engine):
    hearing_id = _stored_hearing(engine, durable=True)
    days = [_day(engine, hearing_id, day=date(2026, 11, d)) for d in (2, 3)]
    for day in days:
        installed_memory_blob_storage().put(day.audio_blob_path, b"wav")
    _workspace(engine, hearing_id)
    dictation_id = _dictation(engine, hearing_id)

    response = client.delete(f"/api/hearing-records/{hearing_id}")

    assert response.status_code == 204 and response.content == b""
    assert all(_kept(engine, SpeechBatchJob, d.id) is None for d in days)
    assert all(d.audio_blob_path not in installed_memory_blob_storage() for d in days)
    assert _row(engine, hearing_id) is None
    with Session(engine) as session:
        assert session.exec(select(HearingWorkspace)).all() == []
    kept = _kept(engine, Transcription, dictation_id)
    assert kept is not None and kept.hearing_id is None and kept.title == "Decision: PA/1"
    (deleted,) = _audit(engine, "hearing.delete")
    assert (deleted.outcome, deleted.object_type, deleted.object_id) == ("success", "hearing", str(hearing_id))
    assert deleted.detail == {"workspace": True, "decision": False, "dictations_unlinked": 1}
    assert "PA/01234/2026" not in repr(deleted.detail)


def test_a_hearing_with_no_days_is_deleted_and_the_audit_says_what_it_had(client, engine):
    plain = _stored_hearing(engine, durable=True)
    assert _delete(client, plain) == 204
    assert _row(engine, plain) is None
    (deleted,) = _audit(engine, "hearing.delete")
    assert deleted.detail == {"workspace": False, "decision": False, "dictations_unlinked": 0}


def test_a_day_that_cannot_be_deleted_is_a_502_and_the_workspace_dictation_and_hearing_are_untouched(
    client, engine, monkeypatch
):
    from fastapi import HTTPException

    from transcribe_api.api import routes_recording

    hearing_id = _stored_hearing(engine, durable=True)
    day_1 = _day(engine, hearing_id, day=date(2026, 11, 2))
    day_2 = _day(engine, hearing_id, day=date(2026, 11, 3))
    _workspace(engine, hearing_id)
    dictation_id = _dictation(engine, hearing_id)
    real_delete = routes_recording._delete_job

    async def refuse_day_2(session, job):
        if job.id == day_2.id:
            raise HTTPException(status_code=502, detail="Failed to delete the audio file; job not deleted")
        await real_delete(session, job)

    monkeypatch.setattr(routes_recording, "_delete_job", refuse_day_2)
    response = client.delete(f"/api/hearing-records/{hearing_id}")

    assert response.status_code == 502
    assert response.json()["detail"] == "Not every recording of this hearing could be deleted. Please try again."
    assert _kept(engine, SpeechBatchJob, day_1.id) is None and _kept(engine, SpeechBatchJob, day_2.id) is not None
    assert _row(engine, hearing_id) is not None
    with Session(engine) as session:
        (workspace,) = session.exec(select(HearingWorkspace)).all()
    assert (workspace.hearing_id, workspace.form_data) == (hearing_id, {"notes": "mine"})
    assert _kept(engine, Transcription, dictation_id).hearing_id == hearing_id
    (failed,) = _audit(engine, "hearing.delete")
    assert (failed.outcome, failed.detail) == ("failed", {"reason": "http_502", "days_kept": 1})

    monkeypatch.setattr(routes_recording, "_delete_job", real_delete)  # repeated: what is left goes
    assert _delete(client, hearing_id) == 204
    assert _row(engine, hearing_id) is None and _kept(engine, SpeechBatchJob, day_2.id) is None
    assert _kept(engine, Transcription, dictation_id).hearing_id is None


def test_a_day_added_while_the_hearing_is_deleted_keeps_it_and_says_so(client, engine, monkeypatch):
    hearing_id = _stored_hearing(engine, durable=True)
    _workspace(engine, hearing_id)
    real = hearings.delete_hearing_records

    def with_a_new_day(session, key):
        _day(engine, key, day=date(2026, 11, 9))
        return real(session, key)

    monkeypatch.setattr(hearings, "delete_hearing_records", with_a_new_day)
    assert _delete(client, hearing_id) == 502
    assert _row(engine, hearing_id) is not None
    with Session(engine) as session:
        assert len(session.exec(select(HearingWorkspace)).all()) == 1


def test_someone_elses_or_another_jurisdictions_hearing_is_the_404_of_an_unknown_one_and_nothing_goes(client, engine):
    theirs = _stored_hearing(engine, user_id=OTHER_USER)
    elsewhere = _stored_hearing(engine, jurisdiction_id=OTHER_JURISDICTION)
    their_day = _day(engine, theirs, user_id=OTHER_USER)
    _workspace(engine, theirs)

    assert [_delete(client, key) for key in (theirs, elsewhere, uuid4())] == [404, 404, 404]

    assert _row(engine, theirs) is not None and _row(engine, elsewhere) is not None
    assert _kept(engine, SpeechBatchJob, their_day.id) is not None
    with Session(engine) as session:
        assert len(session.exec(select(HearingWorkspace)).all()) == 1
    assert len(_audit(engine, "ACCESS_DENIED")) == 2 and _audit(engine, "hearing.delete") == []


def test_a_recording_from_before_hearings_is_a_one_day_hearing_that_can_be_deleted(client, engine):
    job = _day(engine, None)
    installed_memory_blob_storage().put(job.audio_blob_path, b"wav")
    assert _delete(client, job.id) == 204
    assert _kept(engine, SpeechBatchJob, job.id) is None


def test_it_works_whatever_the_flag_says_and_in_a_jurisdiction_without_recordings(client, engine, monkeypatch):
    _recordings_off(monkeypatch)
    plain = _stored_hearing(engine, durable=True)
    _workspace(engine, plain)
    assert _delete(client, plain) == 204  # no hearing_records flag, no recording area
    assert _row(engine, plain) is None


def test_with_recordings_off_a_hearing_that_has_a_day_is_not_there_and_nothing_goes(client, engine, monkeypatch):
    _recordings_off(monkeypatch)
    hearing_id = _stored_hearing(engine, durable=True)
    day = _day(engine, hearing_id)
    assert _delete(client, hearing_id) == 404
    assert _row(engine, hearing_id) is not None and _kept(engine, SpeechBatchJob, day.id) is not None


def test_a_bulk_delete_is_one_call_per_hearing_and_each_answers_for_itself(client, engine, monkeypatch):
    """The web deletes several hearings by calling this route once for each and reading each 204 or 502: a failure
    of one does not stop or undo the others, so the judge is told which were deleted and which were not."""
    from fastapi import HTTPException

    from transcribe_api.api import routes_recording

    keys = [_stored_hearing(engine, durable=True) for _ in range(3)]
    days = [_day(engine, key) for key in keys]
    real_delete = routes_recording._delete_job

    async def refuse_the_second(session, job):
        if job.id == days[1].id:
            raise HTTPException(status_code=502, detail="Failed to delete the audio file; job not deleted")
        await real_delete(session, job)

    monkeypatch.setattr(routes_recording, "_delete_job", refuse_the_second)

    assert [_delete(client, key) for key in keys] == [204, 502, 204]
    assert [_row(engine, key) is None for key in keys] == [True, False, True]


def test_the_delete_does_not_touch_another_hearings_workspace_or_dictation(client, engine):
    mine, other = _stored_hearing(engine, durable=True), _stored_hearing(engine, durable=True)
    _workspace(engine, other)
    kept = _dictation(engine, other)

    assert _delete(client, mine) == 204

    assert _row(engine, other) is not None
    with Session(engine) as session:
        assert [w.hearing_id for w in session.exec(select(HearingWorkspace)).all()] == [other]
    assert _kept(engine, Transcription, kept).hearing_id == other

"""hmcts.jurisdiction (DIAAT-205): telemetry says which jurisdiction the work belongs to, so
dashboards can be filtered and alerts split by it.

A request carries its token's jurisdiction (domain/auth/token_auth.py), browser events
relayed by it included; a poller's job carries the jurisdiction its row was made in
(runtime/telemetry.job_journey, work_jurisdiction). A global role, and shared work such as
the health checks, carry none.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from hmcts_otel import conventions as c
from hmcts_otel import current_jurisdiction, jurisdiction, record_event
from hmcts_otel.testing import capture_telemetry

from tests.unit.jurisdiction_fixtures import add_jurisdiction, add_member, add_user
from transcribe_api.domain import jurisdictions
from transcribe_api.domain.auth.app_token import AppPrincipal, Context
from transcribe_api.domain.models_dictation import User
from transcribe_api.runtime.telemetry import JOURNEY_JOB, job_journey, work_jurisdiction

UPLOAD_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"


@pytest.fixture
def tel():
    from transcribe_api.runtime.telemetry import configure_telemetry

    with capture_telemetry() as capture:
        configure_telemetry()
        yield capture


def _principal(user_id: uuid.UUID, ctx: Context) -> AppPrincipal:
    now = datetime.now(UTC)
    return AppPrincipal(
        user_id=user_id,
        sysadmin=False,
        assignments=(ctx,),
        ctx=ctx,
        issued_at=now,
        expires_at=now + timedelta(minutes=5),
    )


def _relay_as(engine, ctx: Context) -> tuple[TestClient, User]:
    """The real app, signed in by a BenchNotes token acting in ``ctx``: only the token's
    verification is replaced, so the auth dependency that stamps the jurisdiction runs."""
    from transcribe_api.api.app import create_app
    from transcribe_api.domain.auth.token_auth import get_token_auth_user

    user = add_user(engine)
    app = create_app()
    app.dependency_overrides[get_token_auth_user] = lambda: _principal(user.id, ctx)
    return TestClient(app), user


@pytest.mark.real_jurisdictions
def test_a_requests_telemetry_carries_its_tokens_jurisdiction(tel, jurisdiction_db):
    et = add_jurisdiction(jurisdiction_db, "ET")
    client, user = _relay_as(jurisdiction_db, Context("ET", "Judge"))
    add_member(jurisdiction_db, user, et)

    response = client.post("/api/telemetry", json={"events": [{"name": "dictation.paused"}]})

    assert response.json() == {"accepted": 1, "rejected": 0}
    (event,) = tel.events("dictation.paused")
    assert event[c.JURISDICTION] == "ET"


@pytest.mark.real_jurisdictions
def test_the_browser_cannot_name_another_jurisdiction(tel, jurisdiction_db):
    et = add_jurisdiction(jurisdiction_db, "ET")
    client, user = _relay_as(jurisdiction_db, Context("ET", "Judge"))
    add_member(jurisdiction_db, user, et)

    client.post(
        "/api/telemetry",
        json={"events": [{"name": "dictation.paused", "attributes": {c.JURISDICTION: "IAC"}}]},
    )

    (event,) = tel.events("dictation.paused")
    assert event[c.JURISDICTION] == "ET"  # the token's, not the browser's


def test_a_global_role_carries_none():
    from transcribe_api.domain.auth.token_auth import _stamp_telemetry_jurisdiction

    _stamp_telemetry_jurisdiction(_principal(uuid.uuid4(), Context(None, "JurisdictionSuperAdministrator")))
    assert current_jurisdiction() is None


def test_a_job_carries_its_jurisdiction(tel):
    job_id = uuid.uuid4()

    with job_journey(job_id, f"uploads/user/{UPLOAD_ID}-hearing.wav", "ET"):
        record_event("job.queued")

    (event,) = tel.events("job.queued")
    assert event[c.JURISDICTION] == "ET"
    assert (event[c.JOURNEY_TYPE], event[c.JOURNEY_ID], event[c.JOURNEY_PARENT_ID]) == (
        JOURNEY_JOB,
        str(job_id),
        UPLOAD_ID,
    )
    assert current_jurisdiction() is None


def test_a_job_with_no_jurisdiction_carries_none(tel):
    with job_journey(uuid.uuid4(), None, None):
        record_event("job.none")
    assert c.JURISDICTION not in tel.events("job.none")[0]


def test_work_with_no_jurisdiction_of_its_own_keeps_the_one_in_force(tel):
    """Inside a request (a background task, a job submitted by a route) the request's stays."""
    with jurisdiction("ET"), work_jurisdiction(None):
        record_event("job.created")
    assert tel.events("job.created")[0][c.JURISDICTION] == "ET"


@pytest.mark.real_jurisdictions
def test_the_code_is_looked_up_by_id_once(jurisdiction_db, monkeypatch):
    et = add_jurisdiction(jurisdiction_db, "ET")
    assert jurisdictions.jurisdiction_code_for_id(et.id) == "ET"
    assert jurisdictions.jurisdiction_code_for_id(uuid.uuid4()) is None  # no such jurisdiction
    assert jurisdictions.jurisdiction_code_for_id(None) is None

    def unavailable():
        raise AssertionError("looked up again")

    monkeypatch.setattr(jurisdictions, "get_engine", unavailable)
    assert jurisdictions.jurisdiction_code_for_id(et.id) == "ET"


@pytest.mark.real_jurisdictions
def test_a_failed_lookup_gives_no_code_and_never_raises(jurisdiction_db, monkeypatch):
    def unavailable():
        raise RuntimeError("database down")

    monkeypatch.setattr(jurisdictions, "get_engine", unavailable)
    assert jurisdictions.jurisdiction_code_for_id(uuid.uuid4()) is None


def test_a_claimed_job_carries_its_jurisdictions_code(monkeypatch):
    """Looked up when the job is claimed (in a thread), not on the event loop."""
    from transcribe_api.domain.models_recording import SpeechBatchJob
    from transcribe_api.stt import preparation_service

    jurisdiction_id = uuid.uuid4()
    monkeypatch.setattr(
        preparation_service, "jurisdiction_code_for_id", lambda jid: "ET" if jid == jurisdiction_id else None
    )
    job = SpeechBatchJob(
        id=uuid.uuid4(),
        source_blob_path="sources/u/x.mp3",
        audio_blob_path=f"uploads/u/{UPLOAD_ID}-x.wav",
        jurisdiction_id=jurisdiction_id,
    )
    claimed = preparation_service._claimed(job)
    assert claimed is not None
    assert claimed.jurisdiction == "ET"


def test_a_failed_assembly_is_reported_in_the_jobs_jurisdiction(tel):
    """The multipart poller reports an assembly failure inside the job's journey, not after it."""
    from transcribe_api.stt.polling_service import _PartPolling

    job_id = uuid.uuid4()
    with job_journey(job_id, None, "ET"), _PartPolling()._poll_failures_reported(job_id):
        raise RuntimeError("transcript not saved")

    (event,) = tel.events("job.poll_failed")
    assert event[c.JURISDICTION] == "ET"
    assert event[c.JOURNEY_ID] == str(job_id)


def test_a_refused_request_is_in_its_tokens_jurisdiction():
    """The jurisdiction is set before the context checks, so a refusal (and its logs) carry it."""
    import asyncio

    from fastapi import HTTPException
    from starlette.requests import Request

    from transcribe_api.domain.auth.token_auth import build_token_user_dep

    dep = build_token_user_dep(lambda principal: principal)
    request = Request({"type": "http", "headers": [(b"x-jurisdiction", b"IAC")]})  # a stale tab

    async def call() -> str | None:
        with pytest.raises(HTTPException) as refused:
            await dep(request, _principal(uuid.uuid4(), Context("ET", "Judge")))
        assert refused.value.status_code == 409  # context_changed
        return current_jurisdiction()

    assert asyncio.run(call()) == "ET"

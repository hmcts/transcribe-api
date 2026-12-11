"""DIAAT-460: the browser's upload reference on a real Postgres (TEST_POSTGRES_URL, a throwaway database; skipped
without one). The web sends it as X-Request-Id on both API calls and as the job's idempotency key, so a retried
upload whose first answer never reached the browser makes one job, GET /jobs?idempotency_key= finds it, and the
audit rows of every attempt carry it."""

from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from tests.unit.recording.unit.async_upload_helpers import USER_ID, tone
from transcribe_api.api.app import create_app
from transcribe_api.domain import audit, audit_recording
from transcribe_api.domain.audit_recording import _insert as real_insert
from transcribe_api.domain.auth.app_token import Context
from transcribe_api.domain.auth.auth_models_recording import AuthenticatedUser
from transcribe_api.domain.auth.dependencies_recording import get_current_user
from transcribe_api.domain.models_dictation import AuditLog
from transcribe_api.domain.models_recording import SpeechBatchJob, User
from transcribe_api.runtime import settings_dictation, settings_recording
from transcribe_api.runtime.db_recording import get_session
from transcribe_api.stt import submission


@pytest.fixture(autouse=True)
def _no_rate_limit():
    from transcribe_api.api.routes_recording import limiter

    limiter.reset()
    yield
    limiter.reset()


@pytest.fixture
def engine(fresh_postgres, azurite_blob_storage, monkeypatch):
    monkeypatch.setenv("ASYNC_UPLOAD_PREPARATION", "false")  # converted in the request, as in production today
    settings_recording.get_settings.cache_clear()
    settings_dictation.get_settings.cache_clear()
    monkeypatch.setattr(audit_recording, "_insert", real_insert)  # the real insert, not the capture
    monkeypatch.setattr(audit, "get_engine", lambda: fresh_postgres)
    with Session(fresh_postgres) as session:
        session.add(User(id=USER_ID, azure_user_id="oid", email="judge@example.test", role="Judge"))
        session.commit()
    return fresh_postgres


@pytest.fixture
def client(engine, monkeypatch):
    async def submit(audio_sas_url, display_name, locale, enable_diarization):
        return f"fake://speech-jobs/{uuid4()}"

    monkeypatch.setattr(submission, "submit_batch_job", submit)
    user = AuthenticatedUser(
        db_user=User(id=USER_ID, azure_user_id="oid", email="judge@example.test", role="Judge"),
        ctx=Context("IAC", "Judge"),
    )
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: user

    def session():
        with Session(engine) as s:
            yield s

    app.dependency_overrides[get_session] = session
    return TestClient(app, raise_server_exceptions=False)


def _attempt(client, mocker, reference: str) -> str:
    """One try of the web's upload route: the recording, then its job, both carrying the reference."""

    async def convert(input_path, wav_path):
        wav_path.write_bytes(b"WAV")

    mocker.patch("transcribe_api.api.routes_recording.normalize_to_wav", side_effect=convert)
    headers = {"X-Request-Id": reference}
    upload = client.post(
        "/api/v1/uploads", files={"file": ("hearing.mp3", tone(".mp3", 1.0), "audio/mpeg")}, headers=headers
    )
    assert upload.status_code == 201, upload.text
    stored = upload.json()
    job = client.post(
        "/api/v1/jobs",
        json={
            "audio_url": stored["audio_url"],
            "blob_name": stored["blob_name"],
            "metadata": {},
            "idempotency_key": reference,
        },
        headers=headers,
    )
    assert job.status_code == 201, job.text
    return job.json()["job_id"]


def test_a_retry_with_the_same_reference_makes_one_job_which_the_reference_finds(client, engine, mocker):
    another_upload = _attempt(client, mocker, str(uuid4()))
    reference = str(uuid4())

    first = _attempt(client, mocker, reference)
    retried = _attempt(client, mocker, reference)

    assert retried == first != another_upload
    found = client.get("/api/v1/jobs", params={"idempotency_key": reference}).json()
    listed = [(job["job_id"], job["idempotency_key"]) for job in found["jobs"]]
    assert (found["total"], listed) == (1, [(first, reference)])
    with Session(engine) as session:
        assert len(session.exec(select(SpeechBatchJob)).all()) == 2


def test_the_audit_rows_of_every_attempt_carry_the_reference(client, engine, mocker):
    reference = str(uuid4())

    _attempt(client, mocker, reference)
    _attempt(client, mocker, reference)

    with Session(engine) as session:
        rows = session.exec(select(AuditLog).where(AuditLog.request_id == reference).order_by(AuditLog.timestamp)).all()
    submits = [bool((row.detail or {}).get("replayed")) for row in rows if row.event_type == "job.submit"]
    assert submits == [False, True]

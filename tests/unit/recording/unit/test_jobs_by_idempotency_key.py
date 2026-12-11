"""DIAAT-460: GET /api/v1/jobs?idempotency_key= finds the job an upload made when its answer never reached
the browser: the caller's own, in the jurisdiction they act in, and nobody else's."""

from uuid import UUID, uuid4

import pytest
from sqlmodel import Session

from tests.unit.recording.unit.async_upload_helpers import USER_ID, add_job, new_engine
from transcribe_api.domain.interface_recording import list_jobs_paginated

IAC = UUID("6a1c0f3e-3b7d-4c2a-9e51-1ac000000001")
ANOTHER_JURISDICTION = UUID("00000000-0000-0000-0000-0000000000e7")
ANOTHER_USER = UUID("00000000-0000-0000-0000-000000000003")


@pytest.fixture
def engine(tmp_path):
    return new_engine(tmp_path / "jobs.db")


def _listed(engine, key: str) -> tuple[list[UUID], int]:
    with Session(engine) as session:
        jobs, total = list_jobs_paginated(session, USER_ID, jurisdiction_id=IAC, idempotency_key=key)
        return [job.id for job in jobs], total


def test_lists_only_the_job_submitted_with_the_key(engine):
    key = str(uuid4())
    made = add_job(engine, idempotency_key=key, jurisdiction_id=IAC)
    add_job(engine, idempotency_key=str(uuid4()), jurisdiction_id=IAC)
    add_job(engine, jurisdiction_id=IAC)

    assert _listed(engine, key) == ([made.id], 1)


def test_lists_nothing_for_a_key_no_job_was_submitted_with(engine):
    add_job(engine, idempotency_key=str(uuid4()), jurisdiction_id=IAC)

    assert _listed(engine, str(uuid4())) == ([], 0)


def test_never_lists_another_users_job(engine):
    key = str(uuid4())
    add_job(engine, idempotency_key=key, jurisdiction_id=IAC, user_id=ANOTHER_USER)

    assert _listed(engine, key) == ([], 0)


def test_never_lists_the_callers_job_of_another_jurisdiction(engine):
    key = str(uuid4())
    add_job(engine, idempotency_key=key, jurisdiction_id=ANOTHER_JURISDICTION)

    assert _listed(engine, key) == ([], 0)

"""How long feedback reports are kept (DIAAT-461): FEEDBACK_RETENTION_DAYS, then the worker's hourly sweep
deletes a report and its recording, and any recording under ``feedback/`` left behind by a report that could
not be kept. Nothing else in the audio container is touched.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from tests.unit.feedback_fixtures import fake_recordings
from tests.unit.recording.unit import async_upload_helpers  # noqa: F401 -- stores JSONB as JSON on SQLite
from transcribe_api.domain import feedback_store
from transcribe_api.domain.models_dictation import StoredFeedbackReport, User
from transcribe_api.runtime import db_connection, settings_dictation

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
SENDER = UUID(int=1)


@pytest.fixture
def engine(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine, tables=[User.__table__, StoredFeedbackReport.__table__])
    monkeypatch.setattr(db_connection, "get_engine", lambda: engine)
    yield engine
    engine.dispose()


@pytest.fixture
def recordings(monkeypatch):
    return fake_recordings(monkeypatch)


@pytest.fixture
def retention(monkeypatch):
    def keep_for(days: int) -> None:
        monkeypatch.setenv("FEEDBACK_RETENTION_DAYS", str(days))
        settings_dictation.get_settings.cache_clear()

    yield keep_for
    settings_dictation.get_settings.cache_clear()


def keep(engine, recordings, *, age: timedelta, recording: bool = False) -> UUID:
    report_id = uuid4()
    blob = f"feedback/{report_id}.webm" if recording else None
    if blob:
        recordings.add(blob, b"\x1a\x45\xdf\xa3", last_modified=NOW - age)
    with Session(engine) as session:
        session.add(
            StoredFeedbackReport(
                id=report_id,
                received_at=NOW - age,
                sender_id=SENDER,
                may_contact=True,
                kind="problem",
                description="The page froze",
                recording_blob=blob,
                api_version="0.0.999",
            )
        )
        session.commit()
    return report_id


def kept_ids(engine) -> set[UUID]:
    with Session(engine) as session:
        return set(session.exec(select(StoredFeedbackReport.id)).all())


def test_reports_and_recordings_past_the_retention_period_go_and_nothing_else_does(engine, recordings, retention):
    retention(30)
    expired = keep(engine, recordings, age=timedelta(days=30, minutes=1), recording=True)
    kept = keep(engine, recordings, age=timedelta(days=29, hours=23), recording=True)
    recordings.add("feedback/left-behind.webm", b"", last_modified=NOW - timedelta(days=40))
    recordings.add("feedback/left-behind-today.webm", b"", last_modified=NOW - timedelta(hours=1))
    recordings.add("uploads/someone/recording.wav", b"", last_modified=NOW - timedelta(days=400))

    assert asyncio.run(feedback_store.delete_expired(NOW)) == (1, 2)

    assert kept_ids(engine) == {kept}
    assert set(recordings.blobs) == {
        f"feedback/{kept}.webm",
        "feedback/left-behind-today.webm",
        "uploads/someone/recording.wav",
    }
    assert expired not in kept_ids(engine)


def test_the_retention_period_is_the_setting(engine, recordings, retention):
    retention(7)
    keep(engine, recordings, age=timedelta(days=8))
    kept = keep(engine, recordings, age=timedelta(days=6))

    assert asyncio.run(feedback_store.delete_expired(NOW)) == (1, 0)
    assert kept_ids(engine) == {kept}


def test_a_recording_that_cannot_be_deleted_is_left_for_next_time_and_its_report_still_goes(
    engine, recordings, retention, caplog
):
    retention(30)
    keep(engine, recordings, age=timedelta(days=31), recording=True)
    recordings.refuse_deletes = True

    assert asyncio.run(feedback_store.delete_expired(NOW)) == (1, 0)

    assert kept_ids(engine) == set() and len(recordings.blobs) == 1
    assert "An expired feedback recording was not deleted: OSError" in caplog.text

    recordings.refuse_deletes = False
    assert asyncio.run(feedback_store.delete_expired(NOW)) == (0, 1)
    assert recordings.blobs == {}


def test_the_sweep_runs_every_hour_and_goes_on_after_a_failure(monkeypatch, caplog):
    swept: list[datetime] = []
    slept: list[float] = []

    async def delete_expired(now):
        swept.append(now)
        if len(swept) == 1:
            raise RuntimeError("The database is away")
        return 0, 0

    async def sleep(seconds):
        slept.append(seconds)
        if len(slept) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(feedback_store, "delete_expired", delete_expired)
    monkeypatch.setattr(feedback_store.asyncio, "sleep", sleep)
    caplog.set_level(logging.ERROR)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(feedback_store.RetentionSweep().run_polling_loop())

    assert len(swept) == 2 and slept == [3600, 3600]
    assert "Expired feedback reports were not deleted: RuntimeError" in caplog.text
    assert "The database is away" not in caplog.text

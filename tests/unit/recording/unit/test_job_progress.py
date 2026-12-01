"""DIAAT-435: the stage and part progress of a recording job (domain/job_progress.py), derived from the
job's status, its preparation state and its part rows, and the rule for correcting a stored length."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlmodel import Session

from tests.unit.recording.unit.async_upload_helpers import add_job, new_engine
from transcribe_api.domain.job_progress import PartCounts, corrected_duration, job_progress, part_counts
from transcribe_api.domain.models_recording import JobStatus, SpeechBatchJob, TranscriptionJobPart

SUBMITTED_AT = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def _job(**fields) -> SpeechBatchJob:
    defaults = {"audio_url": "https://x/a.wav", "status": JobStatus.PENDING, "source_blob_path": None}
    return SpeechBatchJob(**{**defaults, **fields})


@pytest.mark.parametrize(
    ("fields", "parts", "expected"),
    [
        # Submitted by its request: never cut, so one part, queued until Azure has it.
        ({}, None, ("queued", 1, 0)),
        # Waiting for the worker: whether it is cut is not known until the worker measures it.
        ({"source_blob_path": "incoming/u/x.mp3"}, None, ("queued", None, 0)),
        ({"source_blob_path": "incoming/u/x.mp3", "preparation_attempts": 1}, None, ("preparing", None, 0)),
        ({"source_blob_path": "incoming/u/x.mp3", "preparation_attempts": 1}, PartCounts(3, 0), ("preparing", 3, 0)),
        ({"status": JobStatus.SUBMITTED, "batch_job_id": "b"}, None, ("transcribing", 1, 0)),
        ({"status": JobStatus.RUNNING, "batch_job_id": "b"}, None, ("transcribing", 1, 0)),
        ({"status": JobStatus.SUBMITTED}, PartCounts(3, 0), ("transcribing", 3, 0)),
        ({"status": JobStatus.RUNNING}, PartCounts(3, 2), ("transcribing", 3, 2)),
        ({"status": JobStatus.RUNNING}, PartCounts(3, 3), ("assembling", 3, 3)),
        ({"status": JobStatus.SUCCEEDED, "batch_job_id": "b"}, None, ("completed", 1, 1)),
        ({"status": JobStatus.SUCCEEDED}, PartCounts(3, 3), ("completed", 3, 3)),
        ({"status": JobStatus.FAILED, "batch_job_id": "b"}, None, ("failed", 1, 0)),
        # Submitted by its request and refused by Azure: no Azure job, still one file.
        ({"status": JobStatus.FAILED}, None, ("failed", 1, 0)),
        ({"status": JobStatus.FAILED}, PartCounts(3, 1), ("failed", 3, 1)),
        # Failed before the worker measured it (not decodable, too long).
        ({"status": JobStatus.FAILED, "source_blob_path": "incoming/u/x.mp3"}, None, ("failed", None, 0)),
    ],
)
def test_the_stage_and_parts_follow_the_jobs_state(fields, parts, expected):
    progress = job_progress(_job(**fields), parts)
    assert (progress.stage, progress.parts_total, progress.parts_done) == expected


def test_submitted_at_is_the_jobs():
    assert job_progress(_job(status=JobStatus.RUNNING, submitted_at=SUBMITTED_AT), None).submitted_at == SUBMITTED_AT
    assert job_progress(_job(status=JobStatus.RUNNING), None).submitted_at is None


def test_part_counts_are_read_for_many_jobs_at_once(tmp_path):
    engine = new_engine(tmp_path / "jobs.db")
    in_parts, single = add_job(engine, status=JobStatus.RUNNING), add_job(engine, status=JobStatus.RUNNING)
    statuses = [JobStatus.SUCCEEDED, JobStatus.RUNNING, JobStatus.SUCCEEDED]
    with Session(engine) as session:
        for index, status in enumerate(statuses, start=1):
            session.add(
                TranscriptionJobPart(
                    job_id=in_parts.id,
                    part_index=index,
                    part_count=3,
                    offset_seconds=0.0,
                    duration_seconds=1.0,
                    cut_kind="start",
                    status=status.value,
                )
            )
        session.commit()
        assert part_counts(session, [in_parts.id, single.id, uuid4()]) == {in_parts.id: PartCounts(3, 2)}
        assert part_counts(session, []) == {}
    engine.dispose()


@pytest.mark.parametrize(
    ("stored", "measured", "expected"),
    [
        (None, 3600.0, 3600.0),  # nothing stored: the measurement
        (3600.0, None, None),  # nothing measured: kept
        (3600.0, 3610.0, None),  # 10 s and 0.3 %: kept
        (3600.0, 3631.0, 3631.0),  # over 30 s
        (60.0, 62.0, 62.0),  # over 2 %
        (60.0, 61.0, None),  # 1 s and 1.6 %
        (36000.0, 35900.0, 35900.0),  # 100 s: over 30 s although under 2 %
    ],
)
def test_a_measured_length_replaces_the_stored_one_when_they_differ_by_more_than_2_percent_or_30_s(
    stored, measured, expected
):
    assert corrected_duration(stored, measured) == expected

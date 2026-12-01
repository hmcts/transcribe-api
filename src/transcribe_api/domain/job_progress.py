"""How far a recording job has got (DIAAT-435), derived from the state the job already has.

A recording over 240 minutes stays PENDING while the worker converts it, cuts it into parts and submits
them (stt/preparation_service.py), then SUBMITTED and RUNNING while its parts are transcribed, and
SUCCEEDED only once every part has succeeded and the transcript is assembled (stt/polling_service.py).
The stage says which of these a job is in; the part counts say how much of the transcription is done.

- ``queued``: PENDING and not yet taken by the worker (a job submitted by its request, or one waiting
  for preparation whose first attempt has not started).
- ``preparing``: PENDING with a preparation attempt started, or with its parts recorded.
- ``transcribing``: SUBMITTED or RUNNING, with some part not yet succeeded.
- ``assembling``: SUBMITTED or RUNNING with every part succeeded: the poller is putting the transcript
  together (a job in parts only; it is SUCCEEDED in the same write that saves the transcript).
- ``completed`` and ``failed``: SUCCEEDED and FAILED.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import case, func
from sqlalchemy.orm import Session
from sqlmodel import col, select

from transcribe_api.domain.models_recording import JobStatus, SpeechBatchJob, TranscriptionJobPart

Stage = Literal["queued", "preparing", "transcribing", "assembling", "completed", "failed"]

# A measured length replaces the stored one when they differ by more than either of these: the stored
# one may be what the browser reported, which can be wrong for some formats.
DURATION_TOLERANCE_SECONDS = 30.0
DURATION_TOLERANCE_RATIO = 0.02


@dataclass(frozen=True)
class PartCounts:
    total: int
    done: int


@dataclass(frozen=True)
class JobProgress:
    stage: Stage
    parts_total: int | None
    parts_done: int
    submitted_at: datetime | None


def part_counts(session: Session, job_ids: list[UUID]) -> dict[UUID, PartCounts]:
    """The parts of each of the jobs and how many have succeeded, in one query. A job with no parts
    (one of 240 minutes or less) is not in the result."""
    if not job_ids:
        return {}
    done = func.sum(case((col(TranscriptionJobPart.status) == JobStatus.SUCCEEDED.value, 1), else_=0))
    rows = session.execute(
        select(TranscriptionJobPart.job_id, func.count(), done)
        .where(col(TranscriptionJobPart.job_id).in_(job_ids))
        .group_by(TranscriptionJobPart.job_id)
    ).all()
    return {job_id: PartCounts(int(total), int(succeeded or 0)) for job_id, total, succeeded in rows}


def job_progress(job: SpeechBatchJob, parts: PartCounts | None) -> JobProgress:
    status = job.status
    if parts is not None:
        total: int | None = parts.total
        done = parts.done
    elif status == JobStatus.SUCCEEDED:
        total, done = 1, 1
    elif job.batch_job_id is not None or status in (JobStatus.SUBMITTED, JobStatus.RUNNING):
        total, done = 1, 0
    elif status == JobStatus.PENDING and job.source_blob_path is None:
        total, done = 1, 0  # submitted by its request, which never cuts a recording
    else:
        total, done = None, 0  # the worker has not measured it yet, or it failed before it did
    return JobProgress(_stage(job, parts), total, done, job.submitted_at)


def _stage(job: SpeechBatchJob, parts: PartCounts | None) -> Stage:
    status = job.status
    if status == JobStatus.SUCCEEDED:
        return "completed"
    if status == JobStatus.FAILED:
        return "failed"
    if status in (JobStatus.SUBMITTED, JobStatus.RUNNING):
        if parts is not None and parts.total and parts.done == parts.total:
            return "assembling"
        return "transcribing"
    if parts is not None or (job.source_blob_path is not None and job.preparation_attempts > 0):
        return "preparing"
    return "queued"


def corrected_duration(stored: float | None, measured: float | None) -> float | None:
    """The length to store instead of ``stored`` now that ``measured`` is known, or None to keep it."""
    if measured is None:
        return None
    if stored is None:
        return measured
    difference = abs(measured - stored)
    if difference > DURATION_TOLERANCE_SECONDS or difference > DURATION_TOLERANCE_RATIO * measured:
        return measured
    return None

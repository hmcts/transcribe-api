from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import and_, case, exists, func, or_, text
from sqlalchemy import delete as sa_delete
from sqlalchemy import update as sa_update
from sqlalchemy.orm import defer
from sqlmodel import Session, col, select

from transcribe_api.domain.models_recording import (
    BatchJobStatus,
    Caller,
    CorrectionDatasetEntry,
    DialogueEntry,
    JobStatus,
    SpeechBatchJob,
    TranscriptionJobPart,
)
from transcribe_api.runtime.settings_recording import get_settings

if TYPE_CHECKING:
    from transcribe_api.domain.provenance_recording import TranscriptProvenance

_POLL_BATCH_SIZE = 10


def save_job(session: Session, job: SpeechBatchJob) -> SpeechBatchJob:
    job.updated_datetime = datetime.now(UTC)
    merged = session.merge(job)
    session.commit()
    session.refresh(merged)
    return merged


def without_transcripts(*, raiseload: bool = False) -> tuple:
    """Load options leaving out a job's transcript columns, which are megabytes for a long recording.
    ``raiseload``: reading one then raises instead of loading it."""
    return tuple(
        defer(column, raiseload=raiseload)  # type: ignore[arg-type]
        for column in (SpeechBatchJob.dialogue_entries, SpeechBatchJob.baseline_transcript)
    )


def get_job_by_id(session: Session, job_id: UUID) -> SpeechBatchJob | None:
    return session.get(SpeechBatchJob, job_id)


def list_jobs_paginated(
    session: Session,
    user_id: UUID,
    status: JobStatus | None = None,
    limit: int = 20,
    offset: int = 0,
    *,
    jurisdiction_id: UUID,
    idempotency_key: str | None = None,
) -> tuple[list[SpeechBatchJob], int]:
    """List one user's jobs in one jurisdiction (DIAAT-334), without their transcripts. The owner is
    required: nobody lists another's jobs or the ownerless pre-migration ones (DIAAT-389, DIAAT-397)."""
    conditions = [SpeechBatchJob.jurisdiction_id == jurisdiction_id, SpeechBatchJob.user_id == user_id]
    if status is not None:
        conditions.append(SpeechBatchJob.status == status)
    if idempotency_key is not None:
        conditions.append(SpeechBatchJob.idempotency_key == idempotency_key)

    count_stmt = select(func.count(SpeechBatchJob.id))
    if conditions:
        count_stmt = count_stmt.where(*conditions)
    total: int = session.execute(count_stmt).scalar_one()

    jobs_stmt = (
        select(SpeechBatchJob)
        .options(*without_transcripts(raiseload=True))
        .order_by(col(SpeechBatchJob.created_datetime).desc())
        .limit(limit)
        .offset(offset)
    )
    if conditions:
        jobs_stmt = jobs_stmt.where(*conditions)
    return list(session.exec(jobs_stmt).all()), total


def get_job_by_idempotency_key(
    session: Session, key: str, caller_id: UUID
) -> SpeechBatchJob | None:
    stmt = select(SpeechBatchJob).where(
        SpeechBatchJob.idempotency_key == key,
        SpeechBatchJob.caller_id == caller_id,
    )
    return session.exec(stmt).first()


def get_job_by_idempotency_key_for_user(
    session: Session, key: str, user_id: UUID
) -> SpeechBatchJob | None:
    """Idempotency lookup for JWT-authenticated callers (keyed by user_id)."""
    stmt = select(SpeechBatchJob).where(
        SpeechBatchJob.idempotency_key == key,
        SpeechBatchJob.user_id == user_id,
    )
    return session.exec(stmt).first()


def fetch_pending_batch_jobs(session: Session) -> list[SpeechBatchJob]:
    stmt = (
        select(SpeechBatchJob)
        .where(
            col(SpeechBatchJob.batch_job_status).in_(
                [BatchJobStatus.NOT_STARTED, BatchJobStatus.RUNNING]
            ),
            SpeechBatchJob.status != JobStatus.FAILED,
        )
        .with_for_update(skip_locked=True)
        .limit(_POLL_BATCH_SIZE)
    )
    return list(session.exec(stmt).all())


def _touch_hearing_activity(session: Session, hearing_id: UUID | None) -> None:
    """A day finished or failed: the hearing was active just now (``hearings.touch_activity``, 30 s guard).
    Not committed here: the caller's commit carries it. A job from before hearings has no ``hearing_id``."""
    if hearing_id is None:
        return
    from transcribe_api.domain.hearings import touch_activity  # hearings imports this module

    touch_activity(session, hearing_id)


def _hearing_id_of(session: Session, job_id: UUID) -> UUID | None:
    return session.exec(select(SpeechBatchJob.hearing_id).where(SpeechBatchJob.id == job_id)).first()


def update_job_batch_status(
    session: Session,
    job_id: UUID,
    batch_status: BatchJobStatus,
    processing_started: datetime | None = None,
) -> None:
    job = session.get(SpeechBatchJob, job_id)
    if job:
        job.batch_job_status = batch_status
        if batch_status == BatchJobStatus.RUNNING:
            job.status = JobStatus.RUNNING
            if job.processing_started_datetime is None:
                job.processing_started_datetime = processing_started or datetime.now(UTC)
        job.updated_datetime = datetime.now(UTC)
        session.add(job)
        session.commit()


def save_job_results(
    session: Session,
    job_id: UUID,
    entries: list[DialogueEntry],
    batch_status: BatchJobStatus,
    transcription_duration_seconds: float | None = None,
    model_identifier: str | None = None,
    model_display_name: str | None = None,
    provenance: TranscriptProvenance | None = None,
) -> None:
    """Save the transcript and, in the same transaction, its provenance (DIAAT-286).

    The provenance's generated_at is the time the results are saved.
    """
    job = session.get(SpeechBatchJob, job_id)
    if job:
        now = datetime.now(UTC)
        job.dialogue_entries = [e.model_dump() if hasattr(e, "model_dump") else e for e in entries]
        job.batch_job_status = batch_status
        job.status = (
            JobStatus.SUCCEEDED if batch_status == BatchJobStatus.SUCCEEDED else JobStatus.FAILED
        )
        job.transcription_duration_seconds = transcription_duration_seconds
        job.model_identifier = model_identifier
        job.model_display_name = model_display_name
        if provenance is not None:
            job.provenance = provenance.model_copy(update={"generated_at": now}).model_dump(
                mode="json"
            )
        job.updated_datetime = now
        session.add(job)
        _touch_hearing_activity(session, job.hearing_id)
        session.commit()


def mark_job_error(
    session: Session,
    job_id: UUID,
    error_message: str,
    batch_status: BatchJobStatus = BatchJobStatus.FAILED,
) -> None:
    job = session.get(SpeechBatchJob, job_id)
    if job:
        job.batch_job_status = batch_status
        job.status = JobStatus.FAILED
        job.error_message = error_message
        job.updated_datetime = datetime.now(UTC)
        session.add(job)
        _touch_hearing_activity(session, job.hearing_id)
        session.commit()


def mark_needs_cleanup(session: Session, job_id: UUID, reason: str) -> None:
    job = session.get(SpeechBatchJob, job_id)
    if job:
        job.needs_cleanup = True
        job.cleanup_failure_reason = reason[:500]
        job.updated_datetime = datetime.now(UTC)
        session.add(job)
        session.commit()


# DIAAT-281: a job is waiting until Azure Speech starts processing it (our row exists,
# Azure may or may not have accepted it), running while Azure processes it.
WAITING_STATUSES = (JobStatus.PENDING, JobStatus.SUBMITTED)


@dataclass(frozen=True)
class JobStateCounts:
    waiting: int
    running: int
    # Creation time of the oldest waiting job not yet reported stuck (see count_job_states).
    oldest_waiting_created: datetime | None
    stuck_waiting: int
    stuck_running: int
    # DIAAT-205: the same stuck jobs as (state, jurisdiction ID, count): waiting and running per
    # jurisdiction the recording was uploaded in (None: no jurisdiction recorded).
    stuck_by_jurisdiction: tuple[tuple[str, UUID | None, int], ...] = ()


def _waiting():
    return col(SpeechBatchJob.status).in_(WAITING_STATUSES)


def _running():
    return SpeechBatchJob.status == JobStatus.RUNNING


def _stuck_waiting(cutoff: datetime):
    return and_(_waiting(), col(SpeechBatchJob.created_datetime) < cutoff)


def _has_parts():
    return exists().where(TranscriptionJobPart.job_id == SpeechBatchJob.id)


def _stuck_running(cutoff: datetime):
    # Running jobs without a processing start (rows from before revision 0003) are
    # measured from their creation. DIAAT-408: a job in parts is measured against its longest
    # part instead (multipart_stuck_running), not against the single-file threshold.
    running_since = func.coalesce(
        SpeechBatchJob.processing_started_datetime, SpeechBatchJob.created_datetime
    )
    return and_(_running(), ~_has_parts(), running_since < cutoff)


@dataclass(frozen=True)
class RunningMultipartJob:
    id: UUID
    running_since: datetime
    longest_part_seconds: float
    reported: bool
    jurisdiction_id: UUID | None = None


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def multipart_stuck_running(session: Session, now: datetime) -> list[RunningMultipartJob]:
    """DIAAT-408: the RUNNING jobs in parts that have run longer than ``JOB_STUCK_PART_FACTOR`` (1.5)
    times their longest part. The parts run in parallel, so a job takes about as long as its longest
    part; the single-file threshold (a fixed 6 hours) would be far too slow for a 2-hour part and is
    not applied to a job in parts. Reported or not: the caller picks."""
    factor = get_settings().JOB_STUCK_PART_FACTOR
    rows = session.execute(
        select(
            SpeechBatchJob.id,
            func.coalesce(SpeechBatchJob.processing_started_datetime, SpeechBatchJob.created_datetime),
            func.max(TranscriptionJobPart.duration_seconds),
            SpeechBatchJob.stuck_reported_at,
            SpeechBatchJob.jurisdiction_id,
        )
        .join(TranscriptionJobPart, TranscriptionJobPart.job_id == SpeechBatchJob.id)
        .where(_running())
        .group_by(SpeechBatchJob.id)
    ).all()
    stuck = []
    for job_id, since, longest, reported_at, jurisdiction_id in rows:
        if since is None or longest is None:
            continue
        since = _as_utc(since)
        if (now - since).total_seconds() > factor * float(longest):
            stuck.append(RunningMultipartJob(job_id, since, float(longest), reported_at is not None, jurisdiction_id))
    return stuck


def _waiting_unreported():
    # A job already reported stuck may never finish (e.g. a PENDING orphan that is never
    # polled); it stays in the stuck counts until someone clears it, but must not hold
    # the oldest-waiting age up for good.
    return and_(_waiting(), col(SpeechBatchJob.stuck_reported_at).is_(None))


def _count(condition):
    return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)


def count_job_states(
    session: Session, *, waiting_cutoff: datetime, running_cutoff: datetime, now: datetime | None = None
) -> JobStateCounts:
    """Database-wide waiting/running/stuck counts and the oldest waiting job, in one query.

    The waiting, running and stuck counts include every job in those states, including
    jobs already reported stuck (they really are stuck until someone clears them). The
    oldest waiting job excludes jobs already reported stuck (stuck_reported_at set): they
    are covered by the stuck counts and ``job.stuck``, and one that can never finish
    would otherwise keep the oldest-waiting age, and its early-warning alert, high for
    good, hiding a real backlog behind it.
    """
    stmt = select(
        _count(_waiting()),
        _count(_running()),
        func.min(case((_waiting_unreported(), SpeechBatchJob.created_datetime), else_=None)),
        _count(_stuck_waiting(waiting_cutoff)),
        _count(_stuck_running(running_cutoff)),
    ).where(col(SpeechBatchJob.status).in_([*WAITING_STATUSES, JobStatus.RUNNING]))
    row = session.execute(stmt).one()
    in_parts = multipart_stuck_running(session, now or datetime.now(UTC))
    return JobStateCounts(
        int(row[0]),
        int(row[1]),
        row[2],
        int(row[3]),
        int(row[4]) + len(in_parts),
        _stuck_by_jurisdiction(session, waiting_cutoff, running_cutoff, in_parts),
    )


def _stuck_by_jurisdiction(
    session: Session, waiting_cutoff: datetime, running_cutoff: datetime, in_parts: list[RunningMultipartJob]
) -> tuple[tuple[str, UUID | None, int], ...]:
    """DIAAT-205: the stuck counts of count_job_states per jurisdiction, one grouped query per state
    (a GROUP BY on a CASE of bound cutoffs is not portable), the jobs in parts added to running."""
    counts: dict[tuple[str, UUID | None], int] = {}
    for state, condition in (("waiting", _stuck_waiting(waiting_cutoff)), ("running", _stuck_running(running_cutoff))):
        rows = session.execute(
            select(SpeechBatchJob.jurisdiction_id, func.count()).where(condition).group_by(SpeechBatchJob.jurisdiction_id)
        ).all()
        for jurisdiction_id, count in rows:
            counts[(state, jurisdiction_id)] = int(count)
    for job in in_parts:
        counts[("running", job.jurisdiction_id)] = counts.get(("running", job.jurisdiction_id), 0) + 1
    return tuple((state, jurisdiction_id, count) for (state, jurisdiction_id), count in counts.items())


@dataclass(frozen=True)
class StuckJob:
    id: UUID
    status: JobStatus
    audio_blob_path: str | None
    batch_job_id: str | None
    created_datetime: datetime
    processing_started_datetime: datetime | None
    # The jurisdiction the recording was uploaded in, for the job.stuck event's telemetry.
    jurisdiction_id: UUID | None = None


# The columns of a StuckJob, in its fields' order.
_STUCK_JOB_COLUMNS = (
    SpeechBatchJob.id,
    SpeechBatchJob.status,
    SpeechBatchJob.audio_blob_path,
    SpeechBatchJob.batch_job_id,
    SpeechBatchJob.created_datetime,
    SpeechBatchJob.processing_started_datetime,
    SpeechBatchJob.jurisdiction_id,
)


def claim_stuck_jobs(
    session: Session, *, waiting_cutoff: datetime, running_cutoff: datetime, now: datetime | None = None
) -> list[StuckJob]:
    """Mark newly stuck jobs as reported and return them. Each job is returned once.

    A conditional UPDATE (stuck_reported_at IS NULL), like claim_webhook_dispatch, so
    only one replica reports a given job even when several scan at the same time.
    """
    stmt = (
        sa_update(SpeechBatchJob)
        .where(
            col(SpeechBatchJob.stuck_reported_at).is_(None),
            or_(_stuck_waiting(waiting_cutoff), _stuck_running(running_cutoff)),
        )
        .values(stuck_reported_at=datetime.now(UTC))
        .returning(*_STUCK_JOB_COLUMNS)
    )
    rows = session.execute(stmt).all()
    session.commit()
    claimed = [StuckJob(*row) for row in rows]
    # DIAAT-408: jobs in parts are stuck against their longest part, claimed the same way.
    for job in multipart_stuck_running(session, now or datetime.now(UTC)):
        if job.reported:
            continue
        done = session.execute(
            sa_update(SpeechBatchJob)
            .where(SpeechBatchJob.id == job.id, col(SpeechBatchJob.stuck_reported_at).is_(None))
            .values(stuck_reported_at=datetime.now(UTC))
            .returning(*_STUCK_JOB_COLUMNS)
        ).first()
        session.commit()
        if done is not None:
            claimed.append(StuckJob(*done))
    return claimed


def claim_webhook_dispatch(session: Session, job_id: UUID) -> bool:
    """Atomically mark a job's webhook as dispatched. Returns True only for the first caller.

    Uses a conditional UPDATE (WHERE webhook_dispatched_at IS NULL) so only one
    replica wins the race even if multiple pick up the same job simultaneously.
    """
    stmt = (
        sa_update(SpeechBatchJob)
        .where(
            SpeechBatchJob.id == job_id,
            SpeechBatchJob.webhook_dispatched_at.is_(None),
        )
        .values(webhook_dispatched_at=datetime.now(UTC))
        .returning(SpeechBatchJob.id)
    )
    claimed = session.execute(stmt).first() is not None  # read before the commit: SQLite refuses otherwise
    session.commit()
    return claimed


def record_correction_dataset_entry(
    session: Session,
    *,
    job: SpeechBatchJob,
    segment_index: int,
    correction_kind: str,
    original_text: str,
    corrected_text: str,
    confidence: float | None,
    speaker: str,
    start_word_index: int | None = None,
    end_word_index: int | None = None,
) -> None:
    """Stage a row for the corrections training dataset (DIAAT-231).

    A no-op unless `Settings.CORRECTIONS_DATASET_EXPORT_ENABLED` is True —
    see CorrectionDatasetEntry's docstring for why this is off by default
    (retention/anonymisation sign-off for real hearing content is pending).

    Only stages the row via `session.add` — it's the caller's responsibility
    to commit (typically alongside the job update it accompanies), so the
    correction and its dataset copy are persisted atomically.
    """
    if not get_settings().CORRECTIONS_DATASET_EXPORT_ENABLED:
        return

    session.add(
        CorrectionDatasetEntry(
            job_id=job.id,
            caller_id=job.caller_id,
            segment_index=segment_index,
            correction_kind=correction_kind,
            start_word_index=start_word_index,
            end_word_index=end_word_index,
            speaker=speaker,
            locale=job.locale,
            original_text=original_text,
            corrected_text=corrected_text,
            confidence=confidence,
        )
    )


def get_caller_by_id(session: Session, caller_id: UUID) -> Caller | None:
    return session.get(Caller, caller_id)


def get_caller_by_lookup_hash(session: Session, lookup_hash: str) -> Caller | None:
    stmt = select(Caller).where(
        Caller.key_lookup_hash == lookup_hash,
        Caller.is_active == True,  # noqa: E712
    )
    return session.exec(stmt).first()


def get_all_active_callers(session: Session) -> list[Caller]:
    stmt = select(Caller).where(Caller.is_active == True)  # noqa: E712
    return list(session.exec(stmt).all())


# DIAAT-408: jobs whose audio is prepared by the worker (stt/preparation_service.py) -------------
#
# A job with ``source_blob_path`` set, ``PENDING`` and with no Azure job yet is waiting for
# preparation. Claiming one adds 1 to ``preparation_attempts`` and stamps ``updated_datetime``
# (the lease). While the worker prepares it the stamp is renewed; a job with attempts is claimed
# again only once the stamp is older than the lease.


def _awaiting_preparation():
    return and_(
        SpeechBatchJob.status == JobStatus.PENDING,
        col(SpeechBatchJob.source_blob_path).is_not(None),
        col(SpeechBatchJob.batch_job_id).is_(None),
    )


def _lease_free(cutoff: datetime):
    """Never claimed, or claimed and not renewed since ``cutoff``."""
    return or_(
        SpeechBatchJob.preparation_attempts == 0,
        col(SpeechBatchJob.updated_datetime) <= cutoff,
    )


def claim_job_for_preparation(
    session: Session, *, max_attempts: int, lease_seconds: float, now: datetime | None = None
) -> SpeechBatchJob | None:
    """Claim the oldest job waiting for preparation whose lease is free and whose attempts are not
    used up, or None. One conditional UPDATE per candidate (compare-and-swap on the attempt count),
    so two workers never claim the same job. The job is returned with the attempt just started in
    ``preparation_attempts``."""
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(seconds=lease_seconds)
    candidates = session.exec(
        select(SpeechBatchJob.id, SpeechBatchJob.preparation_attempts)
        .where(_awaiting_preparation(), SpeechBatchJob.preparation_attempts < max_attempts, _lease_free(cutoff))
        .order_by(col(SpeechBatchJob.created_datetime))
        .limit(_POLL_BATCH_SIZE)
    ).all()
    for job_id, attempts in candidates:
        claimed = session.execute(
            sa_update(SpeechBatchJob)
            .where(
                SpeechBatchJob.id == job_id,
                _awaiting_preparation(),
                SpeechBatchJob.preparation_attempts == attempts,
                _lease_free(cutoff),
            )
            .values(preparation_attempts=attempts + 1, updated_datetime=now)
        )
        session.commit()
        if claimed.rowcount == 1:
            session.expire_all()
            return session.get(SpeechBatchJob, job_id)
    return None


def renew_preparation(session: Session, job_id: UUID) -> bool:
    """Stamp a job being prepared as alive, so its lease does not run out. False if it is no longer
    waiting for preparation (deleted, or already submitted)."""
    renewed = session.execute(
        sa_update(SpeechBatchJob)
        .where(SpeechBatchJob.id == job_id, _awaiting_preparation())
        .values(updated_datetime=datetime.now(UTC))
    )
    session.commit()
    return renewed.rowcount == 1


def release_preparation(session: Session, job_id: UUID, *, retry_after_seconds: float, lease_seconds: float) -> None:
    """Give a job back after a failed attempt: it is claimed again ``retry_after_seconds`` from now
    (its lease is made to run out then; the attempt stays counted)."""
    stamp = datetime.now(UTC) - timedelta(seconds=lease_seconds) + timedelta(seconds=retry_after_seconds)
    session.execute(
        sa_update(SpeechBatchJob)
        .where(SpeechBatchJob.id == job_id, _awaiting_preparation())
        .values(updated_datetime=stamp)
    )
    session.commit()


def mark_preparation_failed(session: Session, job_id: UUID, message: str) -> bool:
    """End a job that could not be prepared: FAILED with ``message``, its idempotency key released
    (as for a submission Azure Speech refused: a retry with the key makes a new job). False if the
    job is gone or is no longer waiting for preparation."""
    job = session.get(SpeechBatchJob, job_id)
    if job is None or job.status != JobStatus.PENDING or job.batch_job_id is not None:
        return False
    job.status = JobStatus.FAILED
    job.error_message = message
    job.idempotency_key = None
    job.updated_datetime = datetime.now(UTC)
    session.add(job)
    _touch_hearing_activity(session, job.hearing_id)
    session.commit()
    return True


@dataclass(frozen=True)
class FailedPreparation:
    """A job ``fail_exhausted_preparations`` ended, as it was (its row has since changed)."""

    id: UUID
    audio_blob_path: str | None
    created_datetime: datetime
    preparation_attempts: int
    # The jurisdiction the recording was uploaded in, for the job.finished event's telemetry.
    jurisdiction_id: UUID | None = None


def fail_exhausted_preparations(
    session: Session, *, max_attempts: int, lease_seconds: float, message: str, now: datetime | None = None
) -> list[FailedPreparation]:
    """Fail the jobs that used up their attempts without being prepared and are not being worked on
    (their lease has run out): the last attempt crashed. Returns them, once each."""
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(seconds=lease_seconds)
    rows = session.exec(
        select(SpeechBatchJob)
        .where(
            _awaiting_preparation(),
            SpeechBatchJob.preparation_attempts >= max_attempts,
            col(SpeechBatchJob.updated_datetime) <= cutoff,
        )
        .limit(_POLL_BATCH_SIZE)
    ).all()
    seen = [
        FailedPreparation(
            row.id, row.audio_blob_path, row.created_datetime, row.preparation_attempts, row.jurisdiction_id
        )
        for row in rows
    ]
    return [job for job in seen if mark_preparation_failed(session, job.id, message)]


# DIAAT-408: the parts of a split recording (stt/preparation_service.py) ---------------------------


@dataclass(frozen=True)
class PartPlan:
    """A part as the worker has cut it, to be recorded."""

    part_index: int
    part_count: int
    offset_seconds: float
    duration_seconds: float
    cut_kind: str
    blob_path: str


# How long a submission waits for another submission of the same upload before it is refused (409).
UPLOAD_LOCK_TIMEOUT = "15s"


def lock_upload_for_submission(session: Session, user_id: UUID, upload_id: UUID) -> None:
    """Take a lock on (user, upload) that is held until this session's transaction ends (commit or rollback).

    Two requests for one upload that both look for a live job (``has_live_job_for_upload``) before either has
    inserted its own would both find none and both create one, and both be submitted to Azure and billed. With
    this lock taken first, the second request waits until the first one has committed its job row, and then
    finds it. PostgreSQL only (``pg_advisory_xact_lock``): any other database (the SQLite of the unit tests)
    does nothing here, and a unique index is not an option, since production may already hold several jobs
    for one upload. The key is hashed to the 64 bits the lock takes, so unrelated uploads may share a lock
    (they wait for each other, nothing worse). Raises ``sqlalchemy.exc.OperationalError`` (SQLSTATE 55P03)
    after ``UPLOAD_LOCK_TIMEOUT``.

    The caller must not commit this session between this call and the insert of the job."""
    if session.get_bind().dialect.name != "postgresql":
        return
    session.execute(text(f"SET LOCAL lock_timeout = '{UPLOAD_LOCK_TIMEOUT}'"))
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"{user_id}:{upload_id}"}
    )


def has_live_job_for_upload(session: Session, user_id: UUID, upload_id: UUID) -> bool:
    """Whether the user already has a job made from this upload that has not failed (it is waiting,
    running or done). The blobs of an upload are named from it, so a second job from it would share them;
    a failed job does not count: submitting the upload again is how it is retried."""
    prefix = f"uploads/{user_id}/{upload_id}-"
    stmt = select(
        exists().where(
            col(SpeechBatchJob.user_id) == user_id,
            col(SpeechBatchJob.audio_blob_path).startswith(prefix),
            col(SpeechBatchJob.status) != JobStatus.FAILED,
        )
    )
    return bool(session.exec(stmt).one())


def blob_used_by_another_job(
    session: Session, job_id: UUID, *, audio_blob_path: str | None = None, source_blob_path: str | None = None
) -> bool:
    """Whether another job still needs this blob: its WAV (any other job recording the same
    ``audio_blob_path``: a failed job and its retry from one converted upload share it), or its original (a
    job still PENDING with the same ``source_blob_path``). Nothing a job deletes may be another job's."""
    conditions = []
    if audio_blob_path:
        conditions.append(col(SpeechBatchJob.audio_blob_path) == audio_blob_path)
    if source_blob_path:
        conditions.append(
            and_(
                col(SpeechBatchJob.source_blob_path) == source_blob_path,
                col(SpeechBatchJob.status) == JobStatus.PENDING,
            )
        )
    if not conditions:
        return False
    stmt = select(exists().where(col(SpeechBatchJob.id) != job_id, or_(*conditions)))
    return bool(session.exec(stmt).one())


def get_job_parts(session: Session, job_id: UUID) -> list[TranscriptionJobPart]:
    """The job's parts, in order (empty for a job that was not split)."""
    return list(
        session.exec(
            select(TranscriptionJobPart)
            .where(TranscriptionJobPart.job_id == job_id)
            .order_by(col(TranscriptionJobPart.part_index))
        ).all()
    )


def create_job_parts(session: Session, job_id: UUID, plans: list[PartPlan]) -> list[TranscriptionJobPart]:
    """Record the job's parts (one transaction). If it already has parts (an attempt that was
    interrupted after recording them) they are kept and returned: the plan the first attempt made is
    the one the parts already submitted belong to."""
    existing = get_job_parts(session, job_id)
    if existing:
        return existing
    now = datetime.now(UTC)
    for plan in plans:
        session.add(
            TranscriptionJobPart(
                job_id=job_id,
                part_index=plan.part_index,
                part_count=plan.part_count,
                offset_seconds=plan.offset_seconds,
                duration_seconds=plan.duration_seconds,
                cut_kind=plan.cut_kind,
                blob_path=plan.blob_path,
                updated_datetime=now,
            )
        )
    session.commit()
    return get_job_parts(session, job_id)


@dataclass(frozen=True)
class PartRefs:
    """What a part row still records of its resources: its blob and its Azure job."""

    part_id: UUID
    part_index: int
    blob_path: str | None
    batch_job_url: str | None

    @property
    def released(self) -> bool:
        return self.blob_path is None and self.batch_job_url is None


def get_part_refs(session: Session, job_id: UUID) -> list[PartRefs]:
    """The job's parts and what each still records (nothing is changed)."""
    return [PartRefs(p.id, p.part_index, p.blob_path, p.batch_job_url) for p in get_job_parts(session, job_id)]


def release_part_refs(session: Session, observed: list[PartRefs]) -> None:
    """The blob and Azure job these parts were seen to record have been deleted: forget them. Each field
    is cleared only if it still holds what was observed (compare and clear, in the UPDATE's WHERE): the
    worker may have recorded another blob or Azure job on the part while the deletes were awaited, and
    that one is not deleted, so it must stay recorded for the next pass."""
    for ref in observed:
        for name, seen in (("blob_path", ref.blob_path), ("batch_job_url", ref.batch_job_url)):
            if seen is None:
                continue
            column = getattr(TranscriptionJobPart, name)
            session.execute(
                sa_update(TranscriptionJobPart)
                .where(col(TranscriptionJobPart.id) == ref.part_id, column == seen)
                .values({name: None, "updated_datetime": datetime.now(UTC)})
            )
    session.commit()


def delete_job_unless_parts_unreleased(session: Session, job_id: UUID) -> list[PartRefs]:
    """The last step of deleting a job, in ONE transaction: lock the job row (``FOR UPDATE``: a part
    inserted by the worker needs a key-share lock on it, so it waits), remove the part rows and look at
    what they recorded. If every part had released its resources, delete the job and commit: returns
    ``[]``. If a part still records a blob or an Azure job (one the worker made after the resources
    were released), roll everything back, so nothing is lost, and return those parts: the caller deletes
    what they name and tries again. A worker that records a part after the commit finds its row gone."""
    try:
        session.execute(select(SpeechBatchJob.id).where(SpeechBatchJob.id == job_id).with_for_update())
        rows = session.execute(
            sa_delete(TranscriptionJobPart)
            .where(col(TranscriptionJobPart.job_id) == job_id)
            .returning(
                TranscriptionJobPart.id,
                TranscriptionJobPart.part_index,
                TranscriptionJobPart.blob_path,
                TranscriptionJobPart.batch_job_url,
            )
        ).all()
        refs = [PartRefs(r[0], r[1], r[2], r[3]) for r in rows]
        unreleased = [r for r in refs if not r.released]
        if unreleased:
            session.rollback()
            return unreleased
        session.execute(sa_delete(SpeechBatchJob).where(col(SpeechBatchJob.id) == job_id))
        session.commit()
        return []
    except BaseException:
        session.rollback()
        raise


def start_part_attempt(session: Session, part_id: UUID) -> int | None:
    """Count another submission attempt of a part that has not been submitted; returns the attempt
    number, or None if the part is gone (its job was deleted) or is already submitted."""
    stmt = (
        sa_update(TranscriptionJobPart)
        .where(TranscriptionJobPart.id == part_id, col(TranscriptionJobPart.batch_job_id).is_(None))
        .values(attempts=TranscriptionJobPart.attempts + 1, updated_datetime=datetime.now(UTC))
        .returning(TranscriptionJobPart.attempts)
    )
    row = session.execute(stmt).first()
    session.commit()
    return None if row is None else int(row[0])


def mark_part_submitted(session: Session, part_id: UUID, batch_job_id: str, batch_job_url: str) -> bool:
    """Record the Azure job of a part. False if the part is gone (the job was deleted meanwhile)."""
    stmt = (
        sa_update(TranscriptionJobPart)
        .where(TranscriptionJobPart.id == part_id)
        .values(
            batch_job_id=batch_job_id,
            batch_job_url=batch_job_url,
            batch_job_status=BatchJobStatus.NOT_STARTED.value,
            status=JobStatus.SUBMITTED.value,
            error_message=None,
            updated_datetime=datetime.now(UTC),
        )
    )
    done = session.execute(stmt).rowcount == 1
    session.commit()
    return done


def mark_part_failed(session: Session, part_id: UUID, message: str) -> None:
    stmt = (
        sa_update(TranscriptionJobPart)
        .where(TranscriptionJobPart.id == part_id)
        .values(status=JobStatus.FAILED.value, error_message=message[:500], updated_datetime=datetime.now(UTC))
    )
    session.execute(stmt)
    session.commit()


def clear_needs_cleanup(session: Session, job_id: UUID) -> None:
    """The job's leftovers have been deleted after all: forget the failure that was recorded."""
    session.execute(
        sa_update(SpeechBatchJob)
        .where(SpeechBatchJob.id == job_id, SpeechBatchJob.needs_cleanup.is_(True))  # type: ignore[attr-defined]
        .values(needs_cleanup=False, cleanup_failure_reason=None)
    )
    session.commit()


def settle_parts_submitted(session: Session, job_id: UUID) -> bool:
    """Every part of the job is with Azure Speech: the job is SUBMITTED. Only a job still waiting for
    preparation changes (False if it is gone or was settled already)."""
    job = session.get(SpeechBatchJob, job_id)
    if job is None or job.status != JobStatus.PENDING or job.batch_job_id is not None:
        return False
    job.status = JobStatus.SUBMITTED
    job.updated_datetime = job.submitted_at = datetime.now(UTC)
    session.add(job)
    session.commit()
    return True


# DIAAT-408: polling and assembling a recording in parts (stt/polling_service.py) ------------------
#
# A job in parts has no Azure job of its own: it is selected through its part rows. Every write that
# moves the job on is conditional on the job still being SUBMITTED or RUNNING, so a part result that
# arrives after the job failed (or was completed) changes nothing.

_IN_FLIGHT_JOB = (JobStatus.SUBMITTED, JobStatus.RUNNING)
_PART_IN_FLIGHT = (JobStatus.SUBMITTED.value, JobStatus.RUNNING.value)


def fetch_pending_parts(session: Session, limit: int | None = None) -> list[TranscriptionJobPart]:
    """The parts to poll: submitted or running parts of jobs still in flight, the one polled longest
    ago first (every poll stamps ``updated_datetime``), so many jobs in parts share the polling
    fairly and none starves the single-file jobs, which are fetched by their own query. Locked with
    SKIP LOCKED, as fetch_pending_batch_jobs does, so two pollers take different parts."""
    in_flight_jobs = select(SpeechBatchJob.id).where(col(SpeechBatchJob.status).in_(_IN_FLIGHT_JOB))
    stmt = (
        select(TranscriptionJobPart)
        .where(
            col(TranscriptionJobPart.status).in_(_PART_IN_FLIGHT),
            col(TranscriptionJobPart.batch_job_url).is_not(None),
            col(TranscriptionJobPart.job_id).in_(in_flight_jobs),
        )
        .order_by(col(TranscriptionJobPart.updated_datetime).asc().nulls_first())
        .with_for_update(skip_locked=True)
        .limit(limit or get_settings().PART_POLL_BATCH_SIZE)
    )
    return list(session.exec(stmt).all())


def record_part_polled(
    session: Session, part_id: UUID, *, status: str | None = None, batch_status: BatchJobStatus | None = None
) -> bool:
    """Stamp a part as polled, and record its new state if it has one. Only a part of a job still in
    flight changes (False otherwise: the job has failed, finished or gone, and a late answer is
    ignored)."""
    values: dict[str, object] = {"updated_datetime": datetime.now(UTC)}
    if status is not None:
        values["status"] = status
    if batch_status is not None:
        values["batch_job_status"] = batch_status.value
    in_flight_jobs = select(SpeechBatchJob.id).where(col(SpeechBatchJob.status).in_(_IN_FLIGHT_JOB))
    changed = session.execute(
        sa_update(TranscriptionJobPart)
        .where(TranscriptionJobPart.id == part_id, col(TranscriptionJobPart.job_id).in_(in_flight_jobs))
        .values(**values)
    )
    session.commit()
    return changed.rowcount == 1


def mark_job_running(session: Session, job_id: UUID, started: datetime) -> bool:
    """The first part has started processing: SUBMITTED -> RUNNING, with the processing start (the
    end of the queue wait). True only for the call that made the change."""
    changed = session.execute(
        sa_update(SpeechBatchJob)
        .where(SpeechBatchJob.id == job_id, SpeechBatchJob.status == JobStatus.SUBMITTED)
        .values(status=JobStatus.RUNNING, processing_started_datetime=started, updated_datetime=datetime.now(UTC))
    )
    session.commit()
    return changed.rowcount == 1


def fetch_jobs_ready_to_assemble(session: Session, limit: int = _POLL_BATCH_SIZE) -> list[UUID]:
    """Jobs in flight whose parts have all succeeded: ready to be assembled. Selected by state, not by
    the poll that saw the last part succeed, so a poller that died between the two is picked up again."""
    not_succeeded = exists().where(
        TranscriptionJobPart.job_id == SpeechBatchJob.id,
        TranscriptionJobPart.status != JobStatus.SUCCEEDED.value,
    )
    stmt = (
        select(SpeechBatchJob.id)
        .where(col(SpeechBatchJob.status).in_(_IN_FLIGHT_JOB), _has_parts(), ~not_succeeded)
        .order_by(col(SpeechBatchJob.updated_datetime).asc().nulls_first())
        .limit(limit)
    )
    return list(session.exec(stmt).all())


def complete_multipart_job(
    session: Session,
    job_id: UUID,
    entries: list[DialogueEntry],
    *,
    transcription_duration_seconds: float | None,
    model_identifier: str | None,
    model_display_name: str | None,
    provenance: TranscriptProvenance | None,
    audio_duration_seconds: float | None = None,
) -> bool:
    """Save the assembled transcript and finish the job, in **one** UPDATE: either the whole
    transcript is there with the job SUCCEEDED or nothing changed, so no half-assembled transcript is
    ever visible. Conditional on the job still being SUBMITTED or RUNNING: when two pollers assemble
    the same job (or the worker restarts and assembles it again) exactly one UPDATE changes a row and
    only that caller returns True; the others did the same work for nothing and must do nothing more
    (no telemetry, no webhook, no cleanup)."""
    now = datetime.now(UTC)
    values: dict[str, object] = {
        "dialogue_entries": [e.model_dump() if hasattr(e, "model_dump") else e for e in entries],
        "batch_job_status": BatchJobStatus.SUCCEEDED,
        "status": JobStatus.SUCCEEDED,
        "transcription_duration_seconds": transcription_duration_seconds,
        "model_identifier": model_identifier,
        "model_display_name": model_display_name,
        "updated_datetime": now,
    }
    if provenance is not None:
        values["provenance"] = provenance.model_copy(update={"generated_at": now}).model_dump(mode="json")
    if audio_duration_seconds is not None:
        values["audio_duration_seconds"] = audio_duration_seconds
    changed = session.execute(
        sa_update(SpeechBatchJob)
        .where(SpeechBatchJob.id == job_id, col(SpeechBatchJob.status).in_(_IN_FLIGHT_JOB))
        .values(**values)
    )
    if changed.rowcount == 1:
        _touch_hearing_activity(session, _hearing_id_of(session, job_id))
    session.commit()
    return changed.rowcount == 1


def fail_multipart_job(session: Session, job_id: UUID, error_message: str) -> bool:
    """A part failed: the job FAILED, with ``error_message``. Conditional like complete_multipart_job
    (a job already finished or failed is left as it is), True only for the call that changed it."""
    changed = session.execute(
        sa_update(SpeechBatchJob)
        .where(SpeechBatchJob.id == job_id, col(SpeechBatchJob.status).in_(_IN_FLIGHT_JOB))
        .values(
            status=JobStatus.FAILED,
            batch_job_status=BatchJobStatus.FAILED,
            error_message=error_message,
            updated_datetime=datetime.now(UTC),
        )
    )
    if changed.rowcount == 1:
        _touch_hearing_activity(session, _hearing_id_of(session, job_id))
    session.commit()
    return changed.rowcount == 1


def fetch_jobs_with_part_leftovers(session: Session, limit: int = 5) -> list[UUID]:
    """Finished or failed jobs in parts whose part blobs or Azure jobs are still recorded: their
    cleanup did not finish (a crash, or a delete that failed): tried again."""
    leftover = exists().where(
        TranscriptionJobPart.job_id == SpeechBatchJob.id,
        or_(col(TranscriptionJobPart.blob_path).is_not(None), col(TranscriptionJobPart.batch_job_url).is_not(None)),
    )
    stmt = (
        select(SpeechBatchJob.id)
        .where(col(SpeechBatchJob.status).in_([JobStatus.SUCCEEDED, JobStatus.FAILED]), leftover)
        .order_by(col(SpeechBatchJob.updated_datetime).asc().nulls_first())
        .limit(limit)
    )
    return list(session.exec(stmt).all())

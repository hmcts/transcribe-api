"""Batch transcription submission pipeline."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from uuid import UUID, uuid4

from hmcts_otel import (
    Outcome,
    StageHandle,
    capture_trace_context,
    client_failure_code,
    record_event,
    stage,
)
from hmcts_otel import conventions as c
from sqlalchemy import inspect as sa_inspect
from sqlmodel import Session

from transcribe_api.domain.interface_recording import save_job
from transcribe_api.domain.models_recording import BatchJobStatus, JobStatus, SpeechBatchJob
from transcribe_api.runtime.telemetry import (
    EVENT_JOB_CREATED,
    EVENT_JOB_QUEUED,
    batch_job_id_from_url,
    job_journey,
)
from transcribe_api.stt import job_telemetry
from transcribe_api.stt.audio_storage import job_wav_name
from transcribe_api.stt.batch_client import BatchSubmissionError, submit_batch_job
from transcribe_api.stt.job_telemetry import record_job_finished, seconds_between
from transcribe_api.stt.speech_auth import SpeechAuthError
from transcribe_api.stt.speech_telemetry import speech_config_attributes

logger = logging.getLogger(__name__)


def create_job(
    session: Session,
    audio_url: str,
    caller_id: UUID | None = None,
    locale: str = "en-GB",
    enable_diarization: bool = True,
    callback_url: str | None = None,
    idempotency_key: str | None = None,
    metadata: dict | None = None,
    audio_duration_seconds: float | None = None,
    audio_blob_path: str | None = None,
    user_id: UUID | None = None,
    jurisdiction_id: UUID | None = None,
    source_blob_path: str | None = None,
    job_id: UUID | None = None,
    hearing_id: UUID | None = None,
    hearing_date: date | None = None,
) -> SpeechBatchJob:
    """Create and store the job record, PENDING, and nothing else.

    ``source_blob_path`` is set for a job whose audio the worker still has to prepare
    (stt/preparation_service.py); the submission to Azure Speech is a separate step.
    """
    job = SpeechBatchJob(
        **({"id": job_id} if job_id else {}),
        caller_id=caller_id,
        user_id=user_id,
        jurisdiction_id=jurisdiction_id,
        audio_url=audio_url,
        locale=locale,
        enable_diarization=enable_diarization,
        callback_url=callback_url,
        idempotency_key=idempotency_key,
        metadata_=metadata or {},
        audio_duration_seconds=audio_duration_seconds,
        audio_blob_path=audio_blob_path,
        source_blob_path=source_blob_path,
        hearing_id=hearing_id,
        hearing_date=hearing_date,
        status=JobStatus.PENDING,
        # DIAAT-276: the poller links the job's later processing to this request.
        trace_parent=capture_trace_context(),
    )
    return save_job(session, job)


def _job_journey(job: SpeechBatchJob):
    # No jurisdiction of its own: a job is submitted in the request that made it or by the
    # preparation worker, whose journey has the job's already (and its lookup must not run here,
    # on the event loop).
    return job_journey(job.id, job.audio_blob_path, None)


async def submit_and_queue_batch_job(
    session: Session,
    audio_url: str,
    caller_id: UUID | None = None,
    locale: str = "en-GB",
    enable_diarization: bool = True,
    callback_url: str | None = None,
    idempotency_key: str | None = None,
    metadata: dict | None = None,
    audio_duration_seconds: float | None = None,
    audio_blob_path: str | None = None,
    user_id: UUID | None = None,
    jurisdiction_id: UUID | None = None,
    job_id: UUID | None = None,
    hearing_id: UUID | None = None,
    hearing_date: date | None = None,
) -> SpeechBatchJob:
    """Submit audio to Azure Batch Transcription and persist the initial job record.

    Creates a SpeechBatchJob with status PENDING, submits to Azure,
    then updates the record to SUBMITTED. On failure, saves error state.

    When Speech rejects the submission or cannot be authenticated to, the job
    never reached Speech, so its idempotency key is released: a retry with the
    same key creates a new job instead of getting this failed one back. The
    upload blob stays on the failed job (audio_blob_path), as it does for a
    batch job that fails later, because a retry may resubmit the same blob.
    """
    job = create_job(
        session,
        audio_url,
        caller_id=caller_id,
        locale=locale,
        enable_diarization=enable_diarization,
        callback_url=callback_url,
        idempotency_key=idempotency_key,
        metadata=metadata,
        audio_duration_seconds=audio_duration_seconds,
        audio_blob_path=audio_blob_path,
        user_id=user_id,
        jurisdiction_id=jurisdiction_id,
        job_id=job_id,
        hearing_id=hearing_id,
        hearing_date=hearing_date,
    )
    return await submit_existing_job(session, job, created=True)


def defer_batch_job(session: Session, audio_url: str, source_blob_path: str, **fields) -> SpeechBatchJob:
    """DIAAT-408: create the job for an upload whose audio is not prepared yet, and do not submit it.

    The job is PENDING with ``source_blob_path`` set and no Azure job; the worker converts the
    original and submits it (stt/preparation_service.py, through ``submit_existing_job``).
    ``job.created`` is recorded here, once, as for a job submitted at once.
    """
    # The WAV the worker stores (and the parts cut from it) is named from this job as well as the upload, so
    # that two jobs made from one upload never share a blob (stt/audio_storage.py, job_wav_name).
    job_id = fields.pop("job_id", None) or uuid4()
    if fields.get("audio_blob_path"):
        fields["audio_blob_path"] = job_wav_name(fields["audio_blob_path"], job_id)
    job = create_job(session, audio_url, source_blob_path=source_blob_path, job_id=job_id, **fields)
    with _job_journey(job):
        record_event(EVENT_JOB_CREATED)
    return job


def record_parts_queued(job: SpeechBatchJob, part_count: int) -> None:
    """DIAAT-408: every part of a recording split into parts is with Azure Speech: the job is queued.
    ``job.queued`` once, with the number of parts; each part's own submission is a
    ``speech_submission`` stage."""
    accepted = seconds_between(job.created_datetime, datetime.now(UTC))
    with _job_journey(job):
        record_event(
            EVENT_JOB_QUEUED,
            {**speech_config_attributes(job.locale, job.enable_diarization), "job.part_count": part_count},
            duration_ms=accepted * 1000.0 if accepted is not None else None,
        )


async def submit_existing_job(session: Session, job: SpeechBatchJob, *, created: bool = False) -> SpeechBatchJob:
    """Submit a stored PENDING job to Azure Speech and record it as SUBMITTED.

    ``created=True`` records ``job.created`` first (a job submitted in the request that created it);
    a job created earlier by ``defer_batch_job`` has already recorded it. The events, the
    ``speech_submission`` stage and the failure handling are the same for both.
    """
    with _job_journey(job):
        if created:
            record_event(EVENT_JOB_CREATED)
        job = await _submit(session, job, job.audio_url, job.locale, job.enable_diarization)
        # DIAAT-281: Azure accepted the job; it now waits for Azure to start it.
        accepted = seconds_between(job.created_datetime, datetime.now(UTC))
        # DIAAT-282: with the configuration reference the job was sent with.
        record_event(
            EVENT_JOB_QUEUED,
            {
                **speech_config_attributes(job.locale, job.enable_diarization),
                c.DEPENDENCY_REF: job.batch_job_id,
            },
            duration_ms=accepted * 1000.0 if accepted is not None else None,
        )
        return job


async def _submit(
    session: Session, job: SpeechBatchJob, audio_url: str, locale: str, enable_diarization: bool
) -> SpeechBatchJob:
    config = speech_config_attributes(locale, enable_diarization)
    with stage("speech_submission") as submission:
        try:
            return await _submit_to_speech(session, job, audio_url, locale, enable_diarization, submission)
        except BatchSubmissionError as exc:
            # Azure Speech refused the job: a dependency failure, counted as an error.
            submission.error("speech.submission_rejected")
            _store_failed(session, job, submission, exc)
            record_job_finished(
                "error",
                "speech.submission_rejected",
                created_at=job.created_datetime,
                exc=exc,
                attributes=config,
            )
            raise
        except SpeechAuthError as exc:
            # The pod's workload identity got no token: our configuration, an error.
            submission.error("speech.auth_failed")
            _store_failed(session, job, submission, exc)
            record_job_finished(
                "error",
                "speech.auth_failed",
                created_at=job.created_datetime,
                exc=exc,
                attributes=config,
            )
            raise
        except Exception as exc:
            # Same rule as the stage: a client error is a failure, anything else an error.
            # DIAAT-282: the cause says whether Azure Speech or our code/database failed.
            outcome = "failure" if client_failure_code(exc) else "error"
            if job.batch_job_id:  # Azure accepted the job before we failed
                config[c.DEPENDENCY_REF] = job.batch_job_id
            _store_failed(session, job, submission, exc)
            record_job_finished(
                outcome,
                "job.submission_error",
                created_at=job.created_datetime,
                exc=exc,
                attributes=config,
            )
            raise


def _store_failed(session: Session, job: SpeechBatchJob, submission: StageHandle, exc: BaseException) -> None:
    """Store the FAILED state _submit_to_speech set on ``job``.

    DIAAT-281: job.finished and its counter come only once this is stored. If storing
    it fails, the row can stay PENDING: that write failure is job.storage_failed, the
    job is not counted as finished, and the storage exception propagates (as before).
    The speech_submission stage keeps the submission's own outcome, not the write's.
    """
    try:
        with job_telemetry.storage_write("job.mark_failed"):
            _recover_session(session, job)
            save_job(session, job)
    except Exception:
        if submission.outcome is Outcome.SUCCESS:  # not already marked by the caller
            client_code = client_failure_code(exc)
            if client_code is not None:
                submission.fail(client_code)
            else:
                submission.error(f"unhandled.{type(exc).__name__}"[:64])
        raise


def _recover_session(session: Session, job: SpeechBatchJob) -> None:
    """Roll back a session that a failed commit (e.g. the SUBMITTED write) left inactive.

    Without it the FAILED write raises PendingRollbackError and the job stays PENDING.
    The rollback expires the job, so the values set on it since it was last loaded
    (FAILED, the error message, the Azure job reference) are put back afterwards.
    """
    if session.is_active:
        return
    columns = {attribute.key for attribute in sa_inspect(SpeechBatchJob).column_attrs}
    pending = {key: value for key, value in sa_inspect(job).dict.items() if key in columns}
    session.rollback()
    for key, value in pending.items():
        setattr(job, key, value)


async def _submit_to_speech(
    session: Session,
    job: SpeechBatchJob,
    audio_url: str,
    locale: str,
    enable_diarization: bool,
    submission,
) -> SpeechBatchJob:
    """Submit to Azure Speech and store SUBMITTED.

    On failure, ``job`` is set to FAILED (not stored: _submit stores it) and the
    exception is re-raised.
    """
    try:
        job_url = await submit_batch_job(
            audio_sas_url=audio_url,
            display_name=f"batch-{job.id}",
            locale=locale,
            enable_diarization=enable_diarization,
        )

        batch_job_id = batch_job_id_from_url(job_url)
        # Relates our job ID to the Azure Speech job ID in every later query.
        submission.set_dependency_ref(batch_job_id)

        job.batch_job_id = batch_job_id
        job.batch_job_url = job_url
        job.batch_job_status = BatchJobStatus.NOT_STARTED
        job.status = JobStatus.SUBMITTED
        job.submitted_at = datetime.now(UTC)
        job = save_job(session, job)

        logger.info("Batch job submitted: job_id=%s azure_job_id=%s", job.id, batch_job_id)

    except BatchSubmissionError as exc:
        # Type and stack only: the Azure error text can echo request content (DIAAT-274 P7).
        logger.error("Batch submission failed for job %s (%s)", job.id, type(exc).__name__, exc_info=exc)
        job.status = JobStatus.FAILED
        # Store only the high-level message — full Azure error detail (which
        # may contain endpoint URLs or subscription IDs) is never stored or logged.
        job.error_message = "Azure batch transcription submission failed"
        job.idempotency_key = None
        raise
    except SpeechAuthError as exc:
        # The pod's workload identity could not get a token (federation or
        # role assignment missing); the type and redacted stack are in the log.
        logger.error("Batch submission failed for job %s (%s)", job.id, type(exc).__name__, exc_info=exc)
        job.status = JobStatus.FAILED
        job.error_message = "Could not authenticate to Azure Speech"
        job.idempotency_key = None
        raise
    except Exception as exc:
        # The key is kept: after a timeout, or a failure once Speech accepted
        # the job, Speech may be transcribing, and a same-key retry must not
        # start a second transcription.
        logger.error("Unexpected error submitting job %s (%s)", job.id, type(exc).__name__, exc_info=exc)
        job.status = JobStatus.FAILED
        job.error_message = "Job submission failed due to an internal error"
        raise

    return job

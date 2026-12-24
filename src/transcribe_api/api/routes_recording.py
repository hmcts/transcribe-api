import asyncio
import ipaddress
import json
import logging
import math
import mimetypes
import re
import socket
import tempfile
import threading
import time
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from contextlib import aclosing, asynccontextmanager, nullcontext
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal
from urllib.parse import urlparse
from uuid import UUID, uuid4

import aiofiles
import anyio
from fastapi import (
    APIRouter,
    Body,
    Depends,
    File,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from hmcts_otel import Journey, StageHandle, journey, record_event, stage
from hmcts_otel import conventions as c
from pydantic import BaseModel, Field, StringConstraints, ValidationError, field_validator
from slowapi import Limiter
from slowapi.util import get_remote_address
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import object_session
from sqlmodel import Session
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect
from starlette.types import Receive, Scope, Send

from transcribe_api.api.routes_dictation import get_speech_token
from transcribe_api.documents import transcript_export
from transcribe_api.domain import feature_flags, hearing_assistant
from transcribe_api.domain.audit_recording import (
    AuditAction,
    AuditRecord,
    AuditScope,
    DenialReason,
    action_for_violation,
    audited,
    denied,
    write_audit,
)
from transcribe_api.domain.auth import app_token
from transcribe_api.domain.auth.app_token import AppTokenError
from transcribe_api.domain.auth.auth_models_recording import AuthenticatedUser
from transcribe_api.domain.auth.authorisation import public_endpoint
from transcribe_api.domain.auth.context import authorising_role
from transcribe_api.domain.auth.dependencies_recording import get_active_jurisdiction, require_permission
from transcribe_api.domain.hearings import (
    DayPlace,
    HearingRecord,
    date_named_in,
    day_count,
    day_date,
    days_of,
    delete_hearing_if_empty,
    delete_hearing_records,
    find_hearing,
    hearing_access,
    hearing_case_reference,
    hearing_of,
    hearing_status,
    job_metadata_shown,
    list_hearings_paginated,
    name_hearing,
    new_hearing,
    places_of,
    recording_name,
    store_unstored_hearing,
    today_in_london,
    touch_activity,
    touch_hearing,
    validate_case_reference,
)
from transcribe_api.domain.interface_recording import (
    blob_used_by_another_job,
    get_job_by_id,
    get_job_by_idempotency_key_for_user,
    has_live_job_for_upload,
    list_jobs_paginated,
    lock_upload_for_submission,
    record_correction_dataset_entry,
)
from transcribe_api.domain.job_history import hearing_history, job_history
from transcribe_api.domain.job_progress import PartCounts, Stage, job_progress, part_counts
from transcribe_api.domain.jurisdictions import (
    ActiveJurisdiction,
    job_owner_and_jurisdiction,
    record_upload_jurisdiction,
    recorded_upload_jurisdiction,
)
from transcribe_api.domain.models_recording import (
    CorrectionEntry,
    DialogueEntry,
    JobStatus,
    SpeechBatchJob,
    WordCorrection,
    merge_dialogue_entries,
)
from transcribe_api.domain.rate_limits import RateLimit, limit_reached
from transcribe_api.domain.review_counts import low_confidence_threshold
from transcribe_api.domain.transcript_entries import (
    entries_with_ids as _entries_with_ids,
)
from transcribe_api.domain.transcript_entries import (
    entry_field as _entry_field,
)
from transcribe_api.domain.transcript_entries import (
    to_dialogue_entries as _to_dialogue_entries,
)
from transcribe_api.domain.transcript_entries import (
    to_dialogue_entry as _to_dialogue_entry,
)
from transcribe_api.domain.unsure_words import shown_runs
from transcribe_api.runtime.blob_recording import AsyncAzureBlobManager
from transcribe_api.runtime.db_recording import get_engine, get_session
from transcribe_api.runtime.security_events import (
    AUDIO,
    DELETE,
    JOB,
    READ,
    SUBMIT,
    TRANSCRIPT,
    UPLOAD,
    WRITE,
    action_for_method,
    record_jurisdiction_blocked,
    record_ownership_violation,
)
from transcribe_api.runtime.settings_recording import AZURE_BATCH_FILE_LIMIT_SECONDS, get_settings
from transcribe_api.runtime.telemetry import (
    EVENT_UPLOAD_VALIDATION_FAILED,
    JOURNEY_JOB,
    JOURNEY_UPLOAD,
    upload_id_from_blob,
)
from transcribe_api.runtime.version import APP_VERSION
from transcribe_api.stt.accuracy import compute_accuracy
from transcribe_api.stt.announcements import (
    ANNOUNCEMENT,
    SPEECH,
    NoSuchPhraseError,
    as_announcement,
    as_speech,
    heard,
)
from transcribe_api.stt.audio_storage import (
    AUDIO_EXTENSIONS,
    get_audio_storage,
    source_blob_name,
)
from transcribe_api.stt.batch_client import BatchSubmissionError, delete_batch_job
from transcribe_api.stt.part_submission import delete_job_and_parts
from transcribe_api.stt.preprocessing import (
    AudioDecodeError,
    normalize_to_wav,
    probe_audio_duration,
)
from transcribe_api.stt.preprocessing import wav_duration_seconds as _wav_duration_seconds
from transcribe_api.stt.recording_limits import current_limit_seconds, header_shows_too_long
from transcribe_api.stt.recording_limits import format_duration as _format_duration  # noqa: F401  (tests import it from here)
from transcribe_api.stt.recording_limits import too_long_detail as _too_long_detail
from transcribe_api.stt.speech_auth import SpeechAuthError
from transcribe_api.stt.submission import defer_batch_job, submit_and_queue_batch_job

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1")

_LOCALE_RE = re.compile(r"^[a-z]{2}-[A-Z]{2}$")
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
_METADATA_MAX_BYTES = 4096
_IDEMPOTENCY_KEY_MAX_CHARACTERS = 256
# What POST /jobs and GET /jobs both take, so a job can be found by any key it was given (DIAAT-460).
# Postgres cannot store a NUL.
IdempotencyKey = Annotated[
    str, StringConstraints(min_length=1, max_length=_IDEMPOTENCY_KEY_MAX_CHARACTERS, pattern=r"^[^\x00]+$")
]
# DIAAT-408: the backstop on the size of what is uploaded is the MAX_UPLOAD_BYTES setting (1 GiB
# by default), not the limit on how long a recording may be (stt/recording_limits.py, checked
# once the upload is probed or decoded). transcribe-web's app/api/upload/route.ts reads the
# same figure from its own MAX_UPLOAD_BYTES environment variable: the two must match.
_TOO_LARGE_DETAIL_TEMPLATE = (
    "The audio file is too large (the limit is {limit}). "
    "Uncompressed audio such as WAV is much larger for the same length: "
    "save long recordings as MP3 or M4A."
)
_UPLOAD_CHUNK_BYTES = 1024 * 1024
_ALLOWED_AUDIO_EXTENSIONS = set(AUDIO_EXTENSIONS)
_VIDEO_EXTENSIONS = {".mp4"}
# DIAAT-280: the frontend sends one X-Hearing-Id for every file of a hearing, and the
# number of files, so multi-file uploads can be related in telemetry.
_MAX_HEARING_FILES = 50
_FILE_COUNT_RE = re.compile(r"^[0-9]{1,2}$")
_UNSAFE_FILENAME_CHARS_RE = re.compile(r"[^A-Za-z0-9_.-]+")
# A plain-text reference transcript for even a multi-hour hearing is at most
# a few hundred KB; 5MB is generous headroom without allowing an abusive upload.
_MAX_BASELINE_BYTES = 5 * 1024 * 1024
_ALLOWED_BASELINE_EXTENSIONS = {".txt"}


def _sanitize_filename(filename: str) -> str:
    """Collapse anything outside [A-Za-z0-9_.-] to "_".

    Keeps blob names uniformly safe for both storage backends: predictable
    for the local dev backend's path-traversal allowlist, and free of
    characters that would need URL-escaping in the returned audio_url.
    """
    name = PurePosixPath(filename).name or "audio"
    return _UNSAFE_FILENAME_CHARS_RE.sub("_", name)


# Rate limiter — keyed on the verified user (the token's ``sub``) so limits are per-caller, not
# per-IP and not per-token: a BenchNotes token is replaced every few minutes (and on demand by
# PUT /api/me/context), so a key on the raw token would give every new token an empty bucket.
# Falls back to the remote address when the request carries no valid token.
def _caller_key(request: Request) -> str:
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        try:
            return f"user:{app_token.verify(auth[7:].strip()).user_id}"
        except AppTokenError:
            pass
    return get_remote_address(request)


limiter = Limiter(key_func=_caller_key)


def _reject_private_url(url: str, field: str = "url") -> None:
    """Raise ValueError if url resolves to a private/internal address.

    Prevents SSRF: an attacker with valid credentials cannot point the
    service at the Azure metadata service (169.254.169.254), internal
    Postgres, or other VNet-internal hosts.
    Allowed in local environment to support docker-compose development.
    Allowed on this service's own storage account, whose URLs the upload
    endpoint issues: a PR preview's account is Azurite, under a name that
    resolves nowhere.
    """
    settings = get_settings()
    if settings.ENVIRONMENT in ("local", "test"):
        return
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"{field} must use http or https")
    host = parsed.hostname or ""
    own_storage = f"{settings.AZURE_STORAGE_ACCOUNT_NAME.lower()}.blob.core.windows.net"
    if settings.AZURE_STORAGE_ACCOUNT_NAME and parsed.scheme == "https" and parsed.port is None and host == own_storage:
        return
    try:
        # getaddrinfo returns all A/AAAA records; reject if any resolves to a restricted range.
        results = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise ValueError(f"{field} hostname could not be resolved: {host}") from exc
    for _family, _type, _proto, _canonname, sockaddr in results:
        ip = ipaddress.ip_address(sockaddr[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise ValueError(f"{field} resolves to a private/internal address: {ip}")


def _parse_range(range_header: str | None, total_size: int) -> tuple[int, int, bool]:
    """Parse a single-range HTTP Range header per RFC 9110.

    Returns (start, end, is_partial). Only a single "bytes=start-end" range
    is supported (including the suffix form "bytes=-N" for the last N
    bytes) — anything else we can't safely satisfy (malformed syntax,
    multi-range requests, an out-of-bounds range) is rejected with a 416
    rather than silently guessed at, since guessing wrong can otherwise
    produce a 206 with an empty or misaligned body that breaks <audio>
    seeking.
    """
    if total_size == 0:
        # Explicit branch rather than relying on total_size - 1 incidentally
        # producing a length-zero range — a zero-byte file has no bytes to
        # satisfy any Range request against.
        if range_header:
            raise HTTPException(
                status_code=416,
                detail="Range not satisfiable",
                headers={"Content-Range": "bytes */0"},
            )
        return 0, -1, False

    if not range_header:
        return 0, total_size - 1, False

    match = _RANGE_RE.match(range_header)
    if not match or not (match.group(1) or match.group(2)):
        raise HTTPException(
            status_code=416,
            detail="Invalid Range header",
            headers={"Content-Range": f"bytes */{total_size}"},
        )

    range_start, range_end = match.group(1), match.group(2)
    if range_start:
        start = int(range_start)
        end = int(range_end) if range_end else total_size - 1
    else:
        # Suffix range, e.g. "bytes=-500" means "the last 500 bytes".
        start = max(0, total_size - int(range_end))
        end = total_size - 1

    end = min(end, total_size - 1)
    if start < 0 or start > end or start >= total_size:
        raise HTTPException(
            status_code=416,
            detail="Range not satisfiable",
            headers={"Content-Range": f"bytes */{total_size}"},
        )
    return start, end, True


# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------


class SubmitJobRequest(BaseModel):
    audio_url: str
    # Blob name (as returned by POST /uploads) for the job's own audio, used
    # to serve it back for playback via GET /jobs/{id}/audio. Optional since
    # audio_url may point at storage this service doesn't own (e.g. a caller
    # submitting an already-public URL) — playback is simply unavailable then.
    blob_name: str | None = None
    locale: str = "en-GB"
    enable_diarization: bool = True
    idempotency_key: IdempotencyKey | None = None
    # Total duration of the source audio, in seconds — supplied by the caller
    # (the frontend reads it client-side from the file before upload) since
    # Azure only reports it back once the batch job has already succeeded,
    # too late to show "Transcribing 2h 36m of audio" while still PROCESSING.
    audio_duration_seconds: float | None = None
    metadata: dict = Field(default_factory=dict)
    # DIAAT-428: the hearing to add this recording to (one of the caller's, with the multi_day_hearings
    # flag on); without it the job is a new one-day hearing. The day defaults to today in London.
    hearing_id: UUID | None = None
    hearing_date: date | None = None

    @field_validator("audio_duration_seconds")
    @classmethod
    def validate_audio_duration_seconds(cls, v: float | None) -> float | None:
        # Reject non-finite values (NaN/±Infinity) as well as negatives: Postgres
        # would store them but they can't be serialised back in a JSON response,
        # so they must not cross the API boundary in the first place.
        if v is not None and (not math.isfinite(v) or v < 0):
            raise ValueError("audio_duration_seconds must be a finite, non-negative number")
        return v

    @field_validator("audio_url")
    @classmethod
    def validate_audio_url(cls, v: str) -> str:
        _reject_private_url(v, "audio_url")
        return v

    @field_validator("locale")
    @classmethod
    def validate_locale(cls, v: str) -> str:
        if not _LOCALE_RE.match(v):
            raise ValueError("locale must be in the format 'en-GB'")
        return v

    @field_validator("metadata")
    @classmethod
    def validate_metadata_size(cls, v: dict) -> dict:
        if len(json.dumps(v, ensure_ascii=False).encode("utf-8")) > _METADATA_MAX_BYTES:
            raise ValueError(
                f"metadata must not exceed {_METADATA_MAX_BYTES} bytes when serialised"
            )
        return v


class WordInfoResponse(BaseModel):
    text: str
    start_time: float
    end_time: float
    confidence: float


class WordCorrectionResponse(BaseModel):
    start_word_index: int
    end_word_index: int
    text: str


class NBestCandidateResponse(BaseModel):
    text: str
    confidence: float | None = None
    lexical: str | None = None


class PhraseAlternativesResponse(BaseModel):
    start_word_index: int | None = None
    end_word_index: int | None = None
    candidates: list[NBestCandidateResponse]


class CorrectionEntryResponse(BaseModel):
    timestamp: str
    kind: str
    previous_text: str
    new_text: str
    start_word_index: int | None = None
    end_word_index: int | None = None
    previous_phrase: str | None = None
    new_phrase: str | None = None


class AnnouncementLineResponse(BaseModel):
    """One time an announcement section's message was heard (DIAAT-458)."""

    text: str
    start_time: float
    end_time: float
    # False for wording the rule does not recognise: it is there because a person marked it.
    known: bool = True


class DialogueEntryResponse(BaseModel):
    id: str
    speaker: str
    text: str
    start_time: float
    end_time: float
    confidence: float | None = None
    corrected_text: str | None = None
    word_corrections: list[WordCorrectionResponse] | None = None
    correction_history: list[CorrectionEntryResponse] | None = None
    words: list[WordInfoResponse] | None = None
    alternatives: list[PhraseAlternativesResponse] | None = None
    accepted: bool = False
    # DIAAT-458: "announcement" for an automated announcement, which comes without words and
    # alternatives and with each time it was heard instead (repeats, repeat_count); "speech" for a
    # section a person has said is speech; null otherwise, and always while the flag
    # transcript_announcements is off.
    kind: str | None = None
    repeat_count: int | None = None
    repeats: list[AnnouncementLineResponse] | None = None


class NeedsReviewItemResponse(BaseModel):
    speaker: str
    start_time: float
    confidence: float
    job_id: UUID | None = None


class AccuracyResponse(BaseModel):
    confidence_score: float
    words_transcribed: int
    low_confidence_count: int
    confidence_threshold: float
    has_corrections: bool
    word_error_rate: float | None = None
    corrected_percent: float | None = None
    has_baseline: bool = False
    baseline_word_error_rate: float | None = None


class JobProgressResponse(BaseModel):
    """DIAAT-435: how far the job has got (domain/job_progress.py). parts_total is 1 for a recording
    transcribed in one piece and null while the worker has not yet measured it; parts_done counts the
    parts transcribed; submitted_at is when the job went to Azure Speech (null before, and for jobs
    from before DIAAT-435)."""

    stage: Stage
    parts_total: int | None = None
    parts_done: int = 0
    submitted_at: str | None = None


class JobSummaryResponse(BaseModel):
    """A job as a list shows it: no transcript, nor anything worked out from one."""

    job_id: UUID
    status: str
    created_at: str
    updated_at: str | None = None
    error_message: str | None = None
    metadata: dict = Field(default_factory=dict)
    # Run metadata (DIAAT-227): audio length, how long the transcription
    # itself took, and which model/engine produced it. audio_duration is
    # known from submission; the other two only once the job succeeds.
    audio_duration_seconds: float | None = None
    transcription_duration_seconds: float | None = None
    model_identifier: str | None = None
    # Human-readable model name resolved server-side (DIAAT-243) from the
    # Azure model.self URL. Null for historical jobs or when resolution
    # failed; the dashboard falls back to model_identifier. Contains only the
    # non-sensitive display name — never the Speech subscription key.
    model_display_name: str | None = None
    # DIAAT-428: the hearing this job is a recording day of, and the day.
    hearing_id: UUID | None = None
    hearing_date: date | None = None
    progress: JobProgressResponse | None = None
    # DIAAT-459: null unless the file is named as HMCTS's recorders name one; UTC, and the file index from 0.
    recording_started_at: str | None = None
    recording_file_index: int | None = None
    # DIAAT-460: lets a client that listed by its key see that the filter was applied.
    idempotency_key: str | None = None


class JobResponse(JobSummaryResponse):
    dialogue_entries: list[DialogueEntryResponse] | None = None
    accuracy: AccuracyResponse | None = None
    needs_review: list[NeedsReviewItemResponse] | None = None


class ListJobsResponse(BaseModel):
    jobs: list[JobSummaryResponse]
    total: int
    limit: int
    offset: int


class UploadResponse(BaseModel):
    audio_url: str
    blob_name: str


def _validate_not_blank(v: str) -> str:
    if not v.strip():
        raise ValueError("corrected_text must not be blank")
    return v


class CorrectSegmentRequest(BaseModel):
    corrected_text: str = Field(min_length=1, max_length=10_000)

    @field_validator("corrected_text")
    @classmethod
    def validate_corrected_text(cls, v: str) -> str:
        return _validate_not_blank(v)


class CorrectWordRangeRequest(BaseModel):
    start_word_index: int = Field(ge=0)
    end_word_index: int = Field(ge=0)
    corrected_text: str = Field(min_length=1, max_length=10_000)

    @field_validator("corrected_text")
    @classmethod
    def validate_corrected_text(cls, v: str) -> str:
        return _validate_not_blank(v)


class RenameSpeakerRequest(BaseModel):
    speaker: str = Field(min_length=1, max_length=200)
    apply_to_all: bool = False

    @field_validator("speaker", mode="before")
    @classmethod
    def strip_speaker(cls, v: object) -> object:
        return v.strip() if isinstance(v, str) else v


class MergeNextRequest(BaseModel):
    # The segment the caller expects to follow; another must not be combined in its place.
    next_segment_id: str | None = None


class RollbackHistoryRequest(BaseModel):
    history_index: int = Field(ge=0)


class SegmentKindRequest(BaseModel):
    kind: Literal["announcement", "speech"]
    # Marking as speech only: which time the announcement was heard (a position in the section's
    # repeats). Without it, the whole section.
    phrase_index: int | None = Field(default=None, ge=0)


async def _announcements_on() -> bool:
    """Whether automated announcements are recognised (DIAAT-458, the flag transcript_announcements).
    The lookup is a database read on a cache miss, so it runs off the event loop."""
    return await asyncio.to_thread(feature_flags.is_transcript_announcements_enabled)


def _progress(job: SpeechBatchJob, parts: dict[UUID, PartCounts] | None) -> JobProgressResponse:
    """``parts``: the part counts of a page of jobs, read at once (part_counts); None for one job, whose
    parts are read here."""
    if parts is None:
        session = object_session(job)
        parts = part_counts(session, [job.id]) if session is not None else {}
    progress = job_progress(job, parts.get(job.id))
    return JobProgressResponse(
        stage=progress.stage,
        parts_total=progress.parts_total,
        parts_done=progress.parts_done,
        submitted_at=_iso(progress.submitted_at),
    )


def _review_threshold() -> float:
    # The cutoff lives in domain/review_counts.py, which the passages-to-check count reads too, so the page and the
    # list can never use different ones.
    return low_confidence_threshold()


def _to_response(
    job: SpeechBatchJob,
    *,
    announcements: bool,
    with_transcript: bool = True,
    parts: dict[UUID, PartCounts] | None = None,
) -> JobResponse:
    entries = _to_dialogue_entries(job, announcements=announcements) if with_transcript else None
    accuracy = None
    needs_review = None
    if entries is not None:
        summary = compute_accuracy(
            entries,
            confidence_threshold=_review_threshold(),
            baseline_transcript=job.baseline_transcript,
        )
        accuracy = AccuracyResponse(
            confidence_score=summary.confidence_score,
            words_transcribed=summary.words_transcribed,
            low_confidence_count=summary.low_confidence_count,
            confidence_threshold=summary.confidence_threshold,
            has_corrections=summary.has_corrections,
            word_error_rate=summary.word_error_rate,
            corrected_percent=summary.corrected_percent,
            has_baseline=summary.has_baseline,
            baseline_word_error_rate=summary.baseline_word_error_rate,
        )
        needs_review = [
            NeedsReviewItemResponse(
                speaker=item.speaker, start_time=item.start_time, confidence=item.confidence, job_id=job.id
            )
            for item in summary.needs_review
        ]

    return JobResponse(
        **dict(_to_summary(job, parts=parts)),
        dialogue_entries=[
            DialogueEntryResponse(
                id=e.id,
                speaker=e.speaker,
                text=e.text,
                start_time=e.start_time,
                end_time=e.end_time,
                confidence=e.confidence,
                corrected_text=e.corrected_text,
                word_corrections=[
                    WordCorrectionResponse(
                        start_word_index=wc.start_word_index,
                        end_word_index=wc.end_word_index,
                        text=wc.text,
                    )
                    for wc in e.word_corrections
                ]
                if e.word_corrections
                else None,
                correction_history=[
                    CorrectionEntryResponse(
                        timestamp=h.timestamp,
                        kind=h.kind,
                        previous_text=h.previous_text,
                        new_text=h.new_text,
                        start_word_index=h.start_word_index,
                        end_word_index=h.end_word_index,
                        previous_phrase=h.previous_phrase,
                        new_phrase=h.new_phrase,
                    )
                    for h in e.correction_history
                ]
                if e.correction_history
                else None,
                words=[
                    WordInfoResponse(
                        text=w.text,
                        start_time=w.start_time,
                        end_time=w.end_time,
                        confidence=w.confidence,
                    )
                    for w in e.words
                ]
                if e.words and e.kind != ANNOUNCEMENT
                else None,
                alternatives=[
                    PhraseAlternativesResponse(
                        start_word_index=pa.start_word_index,
                        end_word_index=pa.end_word_index,
                        candidates=[
                            NBestCandidateResponse(
                                text=c.text, confidence=c.confidence, lexical=c.lexical
                            )
                            for c in pa.candidates
                        ],
                    )
                    for pa in e.alternatives
                ]
                if e.alternatives and e.kind != ANNOUNCEMENT
                else None,
                accepted=e.accepted,
                kind=e.kind,
                repeat_count=e.repeat_count,
                repeats=[
                    AnnouncementLineResponse(
                        text=line.text, start_time=line.start_time, end_time=line.end_time, known=line.known
                    )
                    for line in heard(e)
                ]
                if e.kind == ANNOUNCEMENT
                else None,
            )
            for e in entries
        ]
        if entries is not None
        else None,
        accuracy=accuracy,
        needs_review=needs_review,
    )


def _name_fields(job: SpeechBatchJob) -> dict[str, object]:
    named = recording_name(job)
    return {
        "recording_started_at": _iso(named.started_at) if named else None,
        "recording_file_index": named.file_index if named else None,
    }


def _to_summary(job: SpeechBatchJob, *, parts: dict[UUID, PartCounts] | None = None) -> JobSummaryResponse:
    return JobSummaryResponse(
        job_id=job.id,
        status=job.status.value,
        created_at=job.created_datetime.isoformat(),
        updated_at=job.updated_datetime.isoformat() if job.updated_datetime else None,
        error_message=job.error_message,
        metadata=job_metadata_shown(job.metadata_),
        audio_duration_seconds=job.audio_duration_seconds,
        transcription_duration_seconds=job.transcription_duration_seconds,
        model_identifier=job.model_identifier,
        model_display_name=job.model_display_name,
        hearing_id=hearing_of(job),
        hearing_date=day_date(job),
        progress=_progress(job, parts),
        idempotency_key=job.idempotency_key,
        **_name_fields(job),
    )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


def _recording_jurisdiction(
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
) -> ActiveJurisdiction:
    """The request's jurisdiction, which must use hearing recordings (DIAAT-334): the
    area answers 404 to any other, as if it were not there."""
    if not jurisdiction.settings.features.hearing_recordings:
        raise HTTPException(status_code=404, detail="Not available in this jurisdiction")
    return jurisdiction


def _job_in_jurisdiction(resource_type: str, permission: str = "recording.own"):
    """A route dependency for a route naming a job: a job of the caller's but of another
    jurisdiction is refused with the 404 of an unknown job, and recorded (DIAAT-334); a job
    that is not theirs is left to _check_job_access. The caller holds ``permission`` (the route's
    own, ``recording.own`` unless it says otherwise; checked first, as this depends on it).
    ``resource_type`` is the route's, as it passes to _check_job_access. A plain def:
    the lookup is synchronous, so FastAPI runs it in the threadpool."""

    def check(
        request: Request,
        job_id: UUID,
        current_user: AuthenticatedUser = Depends(require_permission(permission)),
        jurisdiction: ActiveJurisdiction = Depends(_recording_jurisdiction),
    ) -> None:
        exists, owner_id, job_jurisdiction = job_owner_and_jurisdiction(job_id)
        if not exists or owner_id != current_user.id:
            return
        if job_jurisdiction != jurisdiction.id:
            record_jurisdiction_blocked(
                resource_type, action_for_method(request.method), actor_id=current_user.id, object_id=job_id
            )
            raise HTTPException(status_code=404, detail="Job not found")

    return Depends(check)


@router.get("/health", dependencies=[Depends(public_endpoint)])
async def health() -> dict:
    return {"status": "ok"}


@router.get("/version", dependencies=[Depends(public_endpoint)])
async def version() -> dict:
    """Return the build version (see runtime/version.py), as /api/health does."""
    return {"version": APP_VERSION}


async def _read_upload_capped(
    file: UploadFile,
    max_bytes: int,
    *,
    error_detail: str = "Audio file exceeds the maximum upload size",
) -> bytes:
    """Read in chunks, aborting as soon as max_bytes is exceeded.

    Bounds worst-case memory use to roughly max_bytes rather than reading an
    arbitrarily oversized upload in a single call before checking its length.
    """
    chunks: list[bytes] = []
    total = 0
    while chunk := await file.read(_UPLOAD_CHUNK_BYTES):
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(status_code=413, detail=error_detail)
        chunks.append(chunk)
    return b"".join(chunks)


def _format_bytes(size: int) -> str:
    """A size for a user-facing message: "1 GB", "512 MB" (binary units, as the web app words it)."""
    gib = 1024**3
    if size >= gib:
        value, unit = size / gib, "GB"
    else:
        value, unit = size / 1024**2, "MB"
    text = f"{value:.1f}".rstrip("0").rstrip(".")
    return f"{text} {unit}"


def _too_large_detail(max_bytes: int) -> str:
    return _TOO_LARGE_DETAIL_TEMPLATE.format(limit=_format_bytes(max_bytes))


async def _save_upload_capped(file: StarletteUploadFile, max_bytes: int, target: Path) -> int:
    """Write the upload to ``target`` in chunks, aborting once max_bytes is exceeded.

    The audio upload goes to disk rather than memory: ffmpeg reads it from a
    file anyway, and up to 1 GiB per request would otherwise sit in the API's
    memory alongside the decoded WAV. Returns the number of bytes written.
    """
    total = 0
    async with aiofiles.open(target, "wb") as out:
        while chunk := await file.read(_UPLOAD_CHUNK_BYTES):
            total += len(chunk)
            if total > max_bytes:
                raise HTTPException(status_code=413, detail=_too_large_detail(max_bytes))
            await out.write(chunk)
    return total


def _hearing_id(raw: str | None) -> str | None:
    """A UUID from X-Hearing-Id, normalised; anything else is ignored (never exported)."""
    raw = (raw or "").strip()
    if not raw or len(raw) > 64:
        return None
    try:
        return str(UUID(raw))
    except ValueError:
        return None


def _hearing_file_count(raw: str | None) -> int | None:
    """X-Hearing-File-Count when it is an integer in 1..50, else None (not recorded)."""
    if raw and _FILE_COUNT_RE.fullmatch(raw) and 1 <= int(raw) <= _MAX_HEARING_FILES:
        return int(raw)
    return None


def _upload_metadata(file: StarletteUploadFile, extension: str, file_count: int | None) -> dict[str, object]:
    """Safe technical metadata for the upload stage events. Never the file name."""
    attributes: dict[str, object] = {}
    if file_count is not None:
        attributes["upload.file_count"] = file_count
    if isinstance(file.size, int):
        attributes["file.size_bytes"] = file.size  # bytes received
    if extension in _ALLOWED_AUDIO_EXTENSIONS:
        attributes["audio.format"] = extension.lstrip(".")
        attributes["audio.format_category"] = "video" if extension in _VIDEO_EXTENSIONS else "audio"
    return attributes


_UNDECODABLE_DETAIL = "The audio file could not be decoded. It may be corrupt or in an unsupported format."
_TRANSCODER_UNAVAILABLE_DETAIL = (
    "Audio conversion is unavailable on the server. Please try again later or contact support."
)


def _reject(upload_stage: StageHandle, error_code: str) -> None:
    """Record a validation failure: its own event, then the stage's upload.failed."""
    upload_stage.fail(error_code)
    record_event(
        EVENT_UPLOAD_VALIDATION_FAILED,
        # The stage's validated code, so this event and upload.failed always agree.
        {
            c.STAGE: upload_stage.name,
            c.ERROR_CODE: upload_stage.error_code,
            **upload_stage.attributes,
        },
    )


# The body FastAPI described while the file was a parameter of upload_audio (see _uploaded_file), now inline
# rather than as a named schema.
_UPLOAD_REQUEST_BODY = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file"],
                    "properties": {
                        "file": {"type": "string", "contentMediaType": "application/octet-stream", "title": "File"}
                    },
                }
            }
        },
    }
}


@asynccontextmanager
async def _uploaded_file(request: Request) -> AsyncIterator[StarletteUploadFile]:
    """The multipart body's ``file``, as FastAPI gave it to a ``File()`` parameter, but read by the route.

    DIAAT-460: FastAPI reads a parameter's body before the route's dependencies, so sign-in was checked
    only once the whole recording had arrived, when a token valid as the upload began may have expired."""
    try:
        form = await request.form()
    except StarletteHTTPException:
        raise
    except OSError:  # the server's own fault, such as a full temporary disk: a 500, logged
        raise
    except Exception as exc:  # FastAPI's answer, e.g. to a client that goes away mid-upload
        raise StarletteHTTPException(status_code=400, detail="There was an error parsing the body") from exc
    try:
        file = form.get("file")
        if not isinstance(file, StarletteUploadFile):
            raise RequestValidationError(
                [{"type": "missing", "loc": ("body", "file"), "msg": "Field required", "input": None}]
            )
        yield file
    finally:
        await form.close()


@router.post("/uploads", status_code=201, response_model=UploadResponse, openapi_extra=_UPLOAD_REQUEST_BODY)
@limiter.limit("50/hour")
async def upload_audio(
    request: Request,
    current_user: AuthenticatedUser = Depends(require_permission("recording.upload")),
    jurisdiction: ActiveJurisdiction = Depends(_recording_jurisdiction),
    x_hearing_id: Annotated[str | None, Header()] = None,
    x_hearing_file_count: Annotated[str | None, Header()] = None,
) -> UploadResponse:
    async with _uploaded_file(request) as file:
        # DIAAT-276: the upload is its own journey, identified by the UUID that also goes
        # into the blob name; the job created from it carries that ID as its parent.
        # DIAAT-280: the hearing (X-Hearing-Id) is the upload's parent, relating the files
        # of a multi-file hearing.
        upload_id = uuid4()
        # DIAAT-334: its job is accepted only in the jurisdiction it was uploaded in.
        await asyncio.to_thread(record_upload_jurisdiction, upload_id, jurisdiction.id)
        extension = PurePosixPath(file.filename or "").suffix.lower()
        metadata = _upload_metadata(file, extension, _hearing_file_count(x_hearing_file_count))
        with (
            journey(JOURNEY_UPLOAD, str(upload_id), parent_id=_hearing_id(x_hearing_id)),
            stage("upload", attributes=metadata) as upload_stage,
        ):
            return await _upload_audio(file, extension, current_user, upload_id, upload_stage)


async def _upload_audio(
    file: StarletteUploadFile,
    extension: str,
    current_user: AuthenticatedUser,
    upload_id: UUID,
    upload_stage: StageHandle,
) -> UploadResponse:
    if extension not in _ALLOWED_AUDIO_EXTENSIONS:
        _reject(upload_stage, "upload.unsupported_format")
        raise HTTPException(
            status_code=422,
            detail=f"Unsupported file type '{extension}'. "
            f"Allowed: {', '.join(sorted(_ALLOWED_AUDIO_EXTENSIONS))}",
        )

    safe_filename = _sanitize_filename(file.filename or "audio")
    wav_filename = f"{PurePosixPath(safe_filename).stem}.wav"
    blob_name = f"uploads/{current_user.id}/{upload_id}-{wav_filename}"
    # DIAAT-408: with the flag on the request stores the original and answers; the worker converts it.
    defer_preparation = await asyncio.to_thread(feature_flags.is_async_upload_preparation_enabled)

    # The upload and its WAV live in temp files and the WAV is streamed to
    # storage: the WAV is about 115 MB per hour of audio, and holding both in
    # memory could take a long recording past the pod's memory limit.
    with tempfile.TemporaryDirectory(prefix="upload-") as tmpdir:
        # The input keeps its extension so ffmpeg can sniff the source format.
        input_path = Path(tmpdir) / f"input{extension}"
        wav_path = Path(tmpdir) / "output.wav"
        try:
            size = await _save_upload_capped(file, get_settings().MAX_UPLOAD_BYTES, input_path)
        except HTTPException:  # _save_upload_capped raises only 413 (over the size limit)
            _reject(upload_stage, "upload.too_large")
            raise
        if "file.size_bytes" not in upload_stage.attributes:
            upload_stage.set_attribute("file.size_bytes", size)

        # DIAAT-408: the length in the file's header (ffprobe), whichever way the upload goes on: a file
        # that cannot be read or is over the limit is refused in seconds, before anything is converted or
        # stored. (No duration in the header: carried on, the exact check after the conversion decides.)
        await _refuse_from_header(input_path, upload_stage, converting_here=not defer_preparation)

        if defer_preparation:
            return await _accept_for_preparation(
                current_user, upload_id, input_path, extension, blob_name, upload_stage
            )

        # Transcode every accepted upload to 16 kHz mono PCM WAV — the format
        # Azure Speech handles most reliably — before storing. A file that
        # cannot be decoded is rejected here rather than creating a job doomed
        # to fail with a cryptic "The recordings URI contains invalid data"
        # from Speech.
        try:
            await normalize_to_wav(input_path, wav_path)
        except AudioDecodeError as exc:
            _reject(upload_stage, "upload.undecodable")
            raise HTTPException(
                status_code=422,
                detail=(
                    "The audio file could not be decoded. "
                    "It may be corrupt or in an unsupported format."
                ),
            ) from exc
        except FileNotFoundError as exc:
            # ffmpeg is not installed: the server is misconfigured, the upload
            # is fine. Deployed pods check for it at startup (api/app.py), so
            # this should not happen; if it does, say so rather than 500.
            upload_stage.error("upload.transcoder_unavailable")  # server-side: counts as an error
            logger.error("Cannot transcode upload, ffmpeg is not available: %s", exc)
            raise HTTPException(
                status_code=503,
                detail=(
                    "Audio conversion is unavailable on the server. "
                    "Please try again later or contact support."
                ),
            ) from exc
        duration = await asyncio.to_thread(_wav_duration_seconds, wav_path)
        if duration is not None:
            # DIAAT-408: Azure batch transcription with diarization fails a file longer
            # than 240 minutes, after the job was accepted. Refuse it here, with the
            # reason, before it is stored. The duration is that of the WAV ffmpeg just
            # wrote, so it is the length Azure will see. (None means the header could
            # not be read: the WAV is ffmpeg's own, so that is not expected, and it is
            # never a reason to fail the upload, as above.)
            max_seconds = await _upload_limit_seconds(converting_here=True)
            if duration > max_seconds:
                _reject(upload_stage, "upload.too_long")
                # After _reject: upload.validation_failed carries only the attributes
                # its schema allows (not the duration); upload.failed does carry it.
                upload_stage.set_attribute("audio.duration_seconds", duration)
                raise HTTPException(
                    status_code=422, detail=_too_long_detail(duration, max_seconds)
                )
            upload_stage.set_attribute("audio.duration_seconds", duration)

        async with AsyncAzureBlobManager() as blob_manager:
            uploaded = await blob_manager.create_blob_from_file(wav_path, blob_name)
            if not uploaded:
                upload_stage.error("storage.write_failed")  # server-side: counts as an error
                raise HTTPException(status_code=502, detail="Failed to store audio file")
            audio_url = blob_manager.build_blob_url(blob_name)

    return UploadResponse(audio_url=audio_url, blob_name=blob_name)


async def _upload_limit_seconds(*, converting_here: bool) -> float:
    """The longest recording this upload may be. An upload that converts inside the request (the flag was
    off when it began) stores ONE WAV for Azure, so it is capped at Azure's 240 minutes per file whatever
    the flags say by now: both flags may be turned on while it is in flight, and a 5 hour recording must
    not be stored as a single file Azure fails. An upload that is deferred is cut into parts by the
    worker, which applies the limit then."""
    limit = await asyncio.to_thread(current_limit_seconds)
    return min(limit, AZURE_BATCH_FILE_LIMIT_SECONDS) if converting_here else limit


async def _refuse_from_header(input_path: Path, upload_stage: StageHandle, *, converting_here: bool) -> None:
    """DIAAT-408: read the recording's length from the file header (``ffprobe``, seconds whatever the
    length) and refuse what cannot be read (422 undecodable; 503 if ffprobe is missing) or is certainly
    over the limit (422 too long, with the sentence), before the file is converted or stored.

    "Certainly": the header is not the length of the audio Azure will see. An exact figure is refused
    only beyond ``HEADER_TOLERANCE_SECONDS``, an estimate (an MP3 with no Xing header) only beyond
    ``ESTIMATE_MARGIN``, and a file that states no length (or a video longer than its audio) is not
    refused here at all (stt/recording_limits.py, stt/preprocessing.py). The exact check on the
    converted WAV, in the request or in the worker, decides everything else."""
    try:
        probed = await probe_audio_duration(input_path)
    except AudioDecodeError as exc:
        _reject(upload_stage, "upload.undecodable")
        raise HTTPException(status_code=422, detail=_UNDECODABLE_DETAIL) from exc
    except FileNotFoundError as exc:
        upload_stage.error("upload.transcoder_unavailable")  # server-side: counts as an error
        logger.error("Cannot read the upload, ffprobe is not available: %s", exc)
        raise HTTPException(status_code=503, detail=_TRANSCODER_UNAVAILABLE_DETAIL) from exc
    if probed is None:
        return
    max_seconds = await _upload_limit_seconds(converting_here=converting_here)
    if header_shows_too_long(probed.seconds, exact=probed.exact, limit=max_seconds):
        _reject(upload_stage, "upload.too_long")
        upload_stage.set_attribute("audio.duration_seconds", probed.seconds)
        raise HTTPException(status_code=422, detail=_too_long_detail(probed.seconds, max_seconds))
    if probed.exact:
        upload_stage.set_attribute("audio.duration_seconds", probed.seconds)


async def _accept_for_preparation(
    current_user: AuthenticatedUser,
    upload_id: UUID,
    input_path: Path,
    extension: str,
    blob_name: str,
    upload_stage: StageHandle,
) -> UploadResponse:
    """DIAAT-408: the upload with ``async_upload_preparation`` on, after the header check
    (``_refuse_from_header``). Answer within seconds, whatever the recording's length: store the
    original and leave the conversion to the worker (stt/preparation_service.py). The response is the
    one the converting upload gives: ``blob_name`` is the WAV's future name, so the ownership checks of
    POST /jobs are unchanged. The exact check on the converted WAV stays in the worker."""
    source_name = source_blob_name(current_user.id, upload_id, extension)
    storage = get_audio_storage()
    try:
        stored = await storage.upload(input_path, source_name, concurrency=get_settings().BLOB_UPLOAD_CONCURRENCY)
        audio_url = await storage.url(blob_name)
    except Exception as exc:
        logger.error("Could not store the upload's original (%s)", type(exc).__name__)
        stored = False
    if not stored:
        upload_stage.error("storage.write_failed")  # server-side: counts as an error
        raise HTTPException(status_code=502, detail="Failed to store audio file")
    return UploadResponse(audio_url=audio_url, blob_name=blob_name)


# DIAAT-285: the controlled security alert test is POST /api/security/alert-test
# (routes_dictation.py), one endpoint for both areas.


@router.post("/jobs", status_code=201, response_model=JobResponse)
@limiter.limit("100/hour")
async def submit_job(
    request: Request,
    body: Annotated[SubmitJobRequest, Body()],
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.upload")),
    jurisdiction: ActiveJurisdiction = Depends(_recording_jurisdiction),
    announcements: bool = Depends(_announcements_on),
) -> JobResponse:
    # DIAAT-286: "did X submit Y". An idempotent replay is recorded too (detail.replayed).
    with audited("job.submit", current_user.id) as audit:
        job = await _submit_job(body, session, current_user, jurisdiction, audit)
        audit.object_id = job.id
    # A replay can return a job that has its transcript already.
    return _to_response(job, announcements=announcements)


def _replay(
    existing: SpeechBatchJob, current_user: AuthenticatedUser, jurisdiction: ActiveJurisdiction, audit: AuditScope
) -> SpeechBatchJob:
    """The job an idempotent resubmission already made, if it is in this request's
    jurisdiction (DIAAT-334): a key reused from another jurisdiction is refused, and
    recorded, rather than handing back that jurisdiction's job."""
    if existing.jurisdiction_id != jurisdiction.id:
        record_jurisdiction_blocked(JOB, SUBMIT, actor_id=current_user.id, object_id=existing.id)
        audit.skip()
        raise HTTPException(status_code=409, detail="This idempotency key has already been used")
    audit.detail["replayed"] = True
    return existing


async def _submit_job(
    body: SubmitJobRequest,
    session: Session,
    current_user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    audit: AuditScope,
) -> SpeechBatchJob:
    if body.idempotency_key:
        existing = get_job_by_idempotency_key_for_user(
            session, body.idempotency_key, current_user.id
        )
        if existing:
            return _replay(existing, current_user, jurisdiction, audit)

    adding_to = None
    if body.hearing_id:
        adding_to = await _hearing_to_add_to(body.hearing_id, session, current_user, jurisdiction, audit)

    # blob_name is later trusted by GET /jobs/{id}/audio to read straight from
    # storage — without this check a caller could point it at another user's
    # blob (upload_audio issues names under uploads/{current_user.id}/...) and
    # read their audio back through this job.
    if body.blob_name is not None and not body.blob_name.startswith(f"uploads/{current_user.id}/"):
        # DIAAT-285: a security event (types only; never the blob name), same 422.
        record_ownership_violation(
            "upload", "submit", "blocked", journey=_upload_journey(body.blob_name)
        )
        # DIAAT-286: the refusal is the audit record (naming the targeted upload by its
        # ID, never the blob name), in place of a "failed" submission.
        upload_id = _upload_uuid(body.blob_name)
        write_audit(denied("job.submit", current_user.id, upload_id, "not_owner", "upload"))
        audit.skip()
        raise HTTPException(status_code=422, detail="blob_name does not belong to this user")

    # DIAAT-334: the user's own upload, but it must be from this jurisdiction. The
    # job takes the request's jurisdiction, and its audio is checked against the user
    # alone, so another jurisdiction's recording would be played here. An upload with
    # no record (made before this release) is refused too: upload it again.
    if body.blob_name is not None:
        upload_id = _upload_uuid(body.blob_name)
        started_in = await asyncio.to_thread(recorded_upload_jurisdiction, upload_id) if upload_id else None
        if started_in != jurisdiction.id:
            record_jurisdiction_blocked(UPLOAD, SUBMIT, actor_id=current_user.id, object_id=upload_id)
            audit.skip()
            raise HTTPException(
                status_code=422, detail="This recording was not uploaded in this jurisdiction. Upload it again here."
            )

    # DIAAT-408: one job at a time from an upload. Every blob a job uses is named from its upload, so a
    # second job would share them with the first (one's cleanup or delete would take the other's audio, and
    # the deferred ones would race for the one original). A job that FAILED does not count: submitting the
    # upload again is how a failed job is retried. (An idempotent resubmission returned above.)
    if body.blob_name is not None:
        upload_id = _upload_uuid(body.blob_name)
        if upload_id:
            # The lock is held until this session's transaction ends: the job row's commit (create_job). It is taken
            # in a thread because it may wait for another request that is itself waiting on this event loop.
            try:
                await asyncio.to_thread(lock_upload_for_submission, session, current_user.id, upload_id)
            except OperationalError as exc:
                if getattr(exc.orig, "pgcode", None) != "55P03":  # lock_not_available: any other error is not ours
                    raise
                session.rollback()
                raise HTTPException(status_code=409, detail="Concurrent submission conflict; retry") from exc
        if upload_id and has_live_job_for_upload(session, current_user.id, upload_id):
            audit.skip()
            raise HTTPException(
                status_code=409,
                detail="A job has already been made from this upload. Upload the recording again to transcribe it again.",
            )

    # DIAAT-408: an upload whose original is waiting in storage (POST /uploads did not convert it)
    # becomes a PENDING job that the worker prepares and submits, whatever the flag says now: turning
    # async_upload_preparation off must not fail the jobs of uploads made while it was on. The original
    # is found by the user's and the upload's ids, so nothing the client sent names a blob; no original
    # (an upload that was converted in the request) is submitted as before.
    source_blob = await _waiting_source(body, current_user)
    job_id = uuid4()
    hearing_id = adding_to.id if adding_to else job_id
    if adding_to is None:
        new_hearing(
            session, hearing_id=job_id, user_id=current_user.id, jurisdiction_id=jurisdiction.id, metadata=body.metadata
        )
    else:
        touch_hearing(session, hearing_id)
    audit.detail["hearing_id"] = str(hearing_id)
    hearing_date = body.hearing_date or date_named_in(body.metadata) or today_in_london()
    day = {"job_id": job_id, "hearing_id": hearing_id, "hearing_date": hearing_date}
    added = audited("hearing.add_recording", current_user.id, hearing_id, "hearing") if adding_to else nullcontext(None)
    with added as added_audit:
        job = await _create_job(body, session, current_user, jurisdiction, audit, source_blob, day)
        if job.id != job_id:  # an idempotent replay: nothing was added, and its hearing is the job's own
            audit.detail["hearing_id"] = str(hearing_of(job))
            if added_audit is not None:
                added_audit.skip()
        elif added_audit is not None:
            added_audit.detail["job_id"] = str(job.id)
    return job


async def _create_job(
    body: SubmitJobRequest,
    session: Session,
    current_user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    audit: AuditScope,
    source_blob: str | None,
    day: dict,
) -> SpeechBatchJob:
    try:
        if source_blob is not None:
            job = defer_batch_job(
                session,
                body.audio_url,
                source_blob,
                locale=body.locale,
                enable_diarization=body.enable_diarization,
                idempotency_key=body.idempotency_key,
                metadata=body.metadata,
                audio_duration_seconds=body.audio_duration_seconds,
                audio_blob_path=body.blob_name,
                user_id=current_user.id,
                jurisdiction_id=jurisdiction.id,  # DIAAT-334
                **day,
            )
        else:
            job = await submit_and_queue_batch_job(
                session=session,
                audio_url=body.audio_url,
                locale=body.locale,
                enable_diarization=body.enable_diarization,
                idempotency_key=body.idempotency_key,
                metadata=body.metadata,
                audio_duration_seconds=body.audio_duration_seconds,
                audio_blob_path=body.blob_name,
                user_id=current_user.id,
                jurisdiction_id=jurisdiction.id,  # DIAAT-334
                **day,
            )
    except IntegrityError:
        # Two concurrent requests with the same idempotency_key both passed the
        # check-then-act above; the second insert hit the unique constraint.
        # Roll back the failed transaction and return whatever the winner created.
        session.rollback()
        if body.idempotency_key:
            existing = get_job_by_idempotency_key_for_user(
                session, body.idempotency_key, current_user.id
            )
            if existing:
                return _replay(existing, current_user, jurisdiction, audit)
        raise HTTPException(
            status_code=409, detail="Concurrent submission conflict; retry"
        ) from None
    except (BatchSubmissionError, SpeechAuthError):
        # Speech rejected the job or could not be authenticated to. The job is
        # already FAILED with its idempotency key released, and the cause is
        # logged with its stack (stt/submission.py), so no traceback here.
        raise HTTPException(
            status_code=503,
            detail="The transcription service is unavailable. Please try again later.",
        ) from None

    return job


_HEARING_NOT_FOUND = "Hearing not found"
_MULTI_DAY_OFF = "Hearings with recordings of several days are not switched on"


async def _hearing_to_add_to(
    hearing_id: UUID,
    session: Session,
    current_user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    audit: AuditScope,
) -> HearingRecord:
    """DIAAT-428: the caller's own hearing in this jurisdiction, held until the new day is committed so it
    cannot be deleted meanwhile. Anyone else's, or another jurisdiction's, is the 404 of an unknown one.

    Without ``multi_day_hearings`` a hearing can have one recording only, and only one made by New hearing
    (DIAAT-554, D30: durable, with no day yet): its first recording is allowed, and anything else is the 403 it
    always was, whoever's the hearing is (the answer does not say whether it exists)."""
    multi_day = await asyncio.to_thread(feature_flags.is_multi_day_hearings_enabled)
    hearing = await asyncio.to_thread(find_hearing, session, hearing_id, lock=True)
    if not multi_day:
        first_recording = (
            hearing is not None
            and hearing.stored
            and hearing.durable
            and hearing_access(hearing, current_user.id, jurisdiction.id) == "ok"
            and not await asyncio.to_thread(day_count, session, hearing_id)
        )
        if not first_recording:
            audit.skip()
            raise HTTPException(status_code=403, detail=_MULTI_DAY_OFF)
    try:
        _check_hearing_access(hearing, hearing_id, current_user, jurisdiction, "hearing.add_recording", JOB, SUBMIT)
    except HTTPException:
        audit.skip()
        raise
    if not hearing.stored:
        await asyncio.to_thread(store_unstored_hearing, session, hearing)
        hearing = await asyncio.to_thread(find_hearing, session, hearing_id, lock=True)
    return hearing


def _check_hearing_access(
    hearing: HearingRecord | None,
    hearing_id: UUID,
    current_user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    action: AuditAction,
    resource_type: str,
    security_action: str,
    audit_detail: dict[str, object] | None = None,
) -> None:
    """404 unless the hearing is the caller's and in the jurisdiction they work in; a refusal is recorded
    as for a job (_check_job_access, _job_in_jurisdiction), with ``audit_detail`` (what was refused)."""
    access = hearing_access(hearing, current_user.id, jurisdiction.id)  # the check both routers share (R3)
    if access == "missing":
        raise HTTPException(status_code=404, detail=_HEARING_NOT_FOUND)
    if access in ("legacy_job", "not_owner"):
        record_ownership_violation(resource_type, security_action, "blocked")
        reason: DenialReason = "legacy_job" if access == "legacy_job" else "not_owner"
        write_audit(denied(action, current_user.id, hearing_id, reason, "hearing", audit_detail))
        raise HTTPException(status_code=404, detail=_HEARING_NOT_FOUND)
    if access == "other_jurisdiction":
        record_jurisdiction_blocked(resource_type, security_action, actor_id=current_user.id, object_id=hearing_id)
        raise HTTPException(status_code=404, detail=_HEARING_NOT_FOUND)


async def _waiting_source(body: SubmitJobRequest, current_user: AuthenticatedUser) -> str | None:
    """The original an upload left for the worker, if there is one (DIAAT-408).

    Looked up whatever the flag now says: an upload made with ``async_upload_preparation`` on has no
    WAV yet, so a job made after the flag was turned off must still wait for the worker to prepare it
    (the worker does so whatever the flag) instead of being sent to Azure with a WAV that is not there.
    Only a lookup that SUCCEEDS and finds nothing selects the immediate submission. A lookup that fails
    is a 502 with the flag on or off: it does not say there is no original, and after a rollback the
    WAV does not exist, so submitting would send Azure a missing blob."""
    if body.blob_name is None:
        return None
    upload_id = _upload_uuid(body.blob_name)
    if upload_id is None:
        return None
    try:
        return await get_audio_storage().find_source(current_user.id, upload_id)
    except Exception as exc:
        logger.error("Could not look for the upload's original (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=502, detail="The uploaded recording could not be checked. Please try again."
        ) from exc


@router.get("/jobs", response_model=ListJobsResponse)
async def list_jobs(
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.own")),
    jurisdiction: ActiveJurisdiction = Depends(_recording_jurisdiction),
    status: str | None = Query(default=None, description="Filter by job status"),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    idempotency_key: IdempotencyKey | None = Query(
        default=None,
        description=(
            "Only the job submitted with this idempotency key. A job not stored yet, or one whose key was"
            " released when it failed, is not found: submit it again with the same key."
        ),
    ),
) -> ListJobsResponse:
    parsed_status: JobStatus | None = None
    if status is not None:
        try:
            parsed_status = JobStatus(status)
        except ValueError:
            valid = ", ".join(s.value for s in JobStatus)
            raise HTTPException(
                status_code=400, detail=f"Invalid status '{status}'. Valid values: {valid}"
            ) from None

    # Only the caller's own jobs, in the jurisdiction they are working in (DIAAT-334). Nobody
    # sees anyone else's, a SystemAdministrator included (DIAAT-389); pre-migration jobs with
    # no owner (user_id NULL) are seen by nobody now (DIAAT-397).
    jobs, total = list_jobs_paginated(
        session,
        current_user.id,
        parsed_status,
        limit,
        offset,
        jurisdiction_id=jurisdiction.id,
        idempotency_key=idempotency_key,
    )
    audit_records: list[AuditRecord] = []
    # DIAAT-285: defence in depth. The query is already filtered by user, so a
    # foreign row here is a defect: drop it rather than return it.
    owned = []
    for job in jobs:
        refusal = _ownership_refusal(job, current_user, "transcript", "read")
        if refusal is None:
            owned.append(job)
        else:
            audit_records.append(refusal)
    jobs = owned
    parts = part_counts(session, [j.id for j in jobs])
    response = ListJobsResponse(
        jobs=[_to_summary(j, parts=parts) for j in jobs],
        total=total,
        limit=limit,
        offset=offset,
    )
    # DIAAT-286: only the refusals above are audited here (rare, and important). A list
    # is not recorded as a view of each transcript: the dashboard polls it every 5 s
    # while a job is in flight, which would bury the real events (see audit.py).
    write_audit(*audit_records)
    return response


@router.get("/jobs/{job_id}", dependencies=[_job_in_jurisdiction(TRANSCRIPT)], response_model=JobResponse)
async def get_job(
    job_id: UUID,
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.own")),
    announcements: bool = Depends(_announcements_on),
) -> JobResponse:
    job = get_job_by_id(session, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _check_job_access(job, current_user, "transcript", "read")
    _assert_job_owner(job, current_user, "transcript", "read")
    # DIAAT-286: a view only when the transcript is returned (not while processing).
    with audited("transcript.view", current_user.id, job.id) as audit:
        response = _to_response(job, announcements=announcements)
        if response.dialogue_entries is None:
            audit.skip()
    return response


@router.post("/jobs/{job_id}/baseline", dependencies=[_job_in_jurisdiction(TRANSCRIPT)], response_model=JobResponse)
async def upload_baseline_transcript(
    job_id: UUID,
    file: UploadFile = File(...),
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.own")),
    announcements: bool = Depends(_announcements_on),
) -> JobResponse:
    """Store a clerk-supplied reference transcript to compute a real WER against.

    Distinct from the correction-based WER (audio/accuracy.py), which only
    measures the segments a clerk has actually corrected in this app: this
    compares the *entire* auto-generated transcription against an
    independent reference transcript the clerk already has (e.g. a court
    reporter's transcript), so it stays meaningful even for segments nobody
    has reviewed yet, and is completely unaffected by corrections made here.
    Uploading again replaces any previously stored baseline.
    """
    job = get_job_by_id(session, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _check_job_access(job, current_user, "transcript", "write")
    if job.status != JobStatus.SUCCEEDED or not job.dialogue_entries:
        raise HTTPException(
            status_code=422, detail="Job has no transcript to compare a baseline against"
        )

    # Require a recognised extension (matching the audio upload endpoint):
    # a missing extension is rejected too, rather than silently accepted.
    extension = PurePosixPath(file.filename or "").suffix.lower()
    if extension not in _ALLOWED_BASELINE_EXTENSIONS:
        allowed = ", ".join(sorted(_ALLOWED_BASELINE_EXTENSIONS))
        detail = (
            f"File has no extension. Allowed: {allowed}"
            if not extension
            else f"Unsupported file type '{extension}'. Allowed: {allowed}"
        )
        raise HTTPException(status_code=422, detail=detail)

    content = await _read_upload_capped(
        file,
        _MAX_BASELINE_BYTES,
        error_detail="Baseline transcript exceeds the maximum upload size",
    )
    try:
        # utf-8-sig strips a leading BOM if present (common in Windows-exported
        # .txt files) so it isn't glued onto the first token and skewing the WER;
        # it decodes plain UTF-8 without a BOM identically.
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(
            status_code=422, detail="Baseline transcript must be UTF-8 encoded text"
        ) from None
    if not text.strip():
        raise HTTPException(status_code=422, detail="Baseline transcript file is empty")

    with audited("transcript.edit", current_user.id, job.id) as audit:
        audit.detail.update({"kind": "baseline"})
        job.baseline_transcript = text
        job.updated_datetime = datetime.now(UTC)
        session.add(job)
        session.commit()
        session.refresh(job)
    return _to_response(job, announcements=announcements)


def _job_journey(job: SpeechBatchJob) -> Journey | None:
    try:
        return Journey(JOURNEY_JOB, str(job.id))
    except ValueError:  # not a valid identifier: record the event without it
        return None


def _upload_uuid(blob_name: str) -> UUID | None:
    """The upload ID in a blob name, if it has one (DIAAT-286 audit; never the name)."""
    upload_id = upload_id_from_blob(blob_name)
    try:
        return UUID(upload_id) if upload_id else None
    except ValueError:
        return None


def _upload_journey(blob_name: str) -> Journey | None:
    """The upload a rejected blob_name points at, if it has an upload ID (never the name)."""
    upload_id = upload_id_from_blob(blob_name)
    try:
        return Journey(JOURNEY_UPLOAD, upload_id) if upload_id else None
    except ValueError:
        return None


def _check_job_access(
    job: SpeechBatchJob,
    current_user: AuthenticatedUser,
    resource_type: str,
    action: str,
) -> None:
    """Raise 404 unless current_user owns the job. Nobody else can reach it: not a
    SystemAdministrator, an administrator or a LegalTextManager (DIAAT-389).

    404 is intentional: returning 403 would reveal that a job with this UUID
    exists, allowing enumeration. Callers already raised 404 for a missing job,
    so both cases look identical to the requester.

    Pre-migration jobs (user_id is None) were created by API-key callers before
    per-user auth existed. They have no owner, so nobody can reach them now: the
    SystemAdministrator's access to them went with the bypass (DIAAT-389). What becomes
    of them (assign an owner, or delete) is DIAAT-397; nothing is changed in the data here.

    DIAAT-285: a refusal of an existing job is a security event
    (security.ownership_violation, outcome "blocked"). The job was already loaded
    by ID, so telling "not yours" from "not found" costs no extra query, and the
    response (404 "Job not found") is unchanged.
    """
    if job.user_id is None or job.user_id != current_user.id:
        reason: DenialReason = "legacy_job" if job.user_id is None else "not_owner"
        write_audit(_violation(job, current_user, resource_type, action, "blocked", reason))
        raise HTTPException(status_code=404, detail="Job not found")


def _violation(
    job: SpeechBatchJob,
    current_user: AuthenticatedUser,
    resource_type: str,
    action: str,
    outcome: str,
    reason: DenialReason,
) -> AuditRecord:
    """DIAAT-285's security event, and the DIAAT-286 audit record for the caller to write.

    The event carries no identifiers; the audit record (in the database) names the
    caller and the job, and shares the event's hmcts.request.id.
    """
    record_ownership_violation(resource_type, action, outcome, journey=_job_journey(job))
    return denied(action_for_violation(resource_type, action), current_user.id, job.id, reason)


def _ownership_refusal(
    job: SpeechBatchJob,
    current_user: AuthenticatedUser,
    resource_type: str,
    action: str,
) -> AuditRecord | None:
    """DIAAT-285: post-authorisation ownership assertion. None if the caller may have it.

    Independent of _check_job_access on purpose: it runs after authorisation has
    already passed, so it should never fail. If it does, an authorisation check
    is broken: record outcome "detected" (logged at ERROR) and return the audit
    record of the refusal (DIAAT-286) for the caller to write.
    """
    if job.user_id is not None and job.user_id == current_user.id:
        return None
    return _violation(
        job, current_user, resource_type, action, "detected", "ownership_assertion_failed"
    )


def _assert_job_owner(
    job: SpeechBatchJob,
    current_user: AuthenticatedUser,
    resource_type: str,
    action: str,
) -> None:
    """Block with the usual 404 if the post-authorisation ownership assertion fails."""
    refusal = _ownership_refusal(job, current_user, resource_type, action)
    if refusal is not None:
        write_audit(refusal)
        raise HTTPException(status_code=404, detail="Job not found")


_ANNOUNCEMENT_NOT_EDITABLE = "This is an automated announcement: mark it as speech to change it"


def _load_entry_for_correction(
    session: Session,
    job_id: UUID,
    segment: str,
    current_user: AuthenticatedUser,
    *,
    announcements: bool,
    marking: bool = False,
) -> tuple[SpeechBatchJob, int, DialogueEntry]:
    """Load the job and the segment whose id is `segment`.

    An announcement section (DIAAT-458) is refused unless the caller is ``marking`` it as speech.
    Switched off, a section stored with that mark is returned without it: it is shown and changed as
    an ordinary section, and a caller that saves the entry (a correction, an acceptance, a rollback)
    saves it unmarked, so that switching back on does not put a person's work out of sight. Marking
    is then refused (403), after the access check, so that a mark on someone else's job is still
    recorded as an ownership violation.
    """
    job = get_job_by_id(session, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _check_job_access(job, current_user, "transcript", "write")
    if marking and not announcements:
        raise HTTPException(status_code=403, detail="Automated announcements are not switched on")
    if job.status != JobStatus.SUCCEEDED or not job.dialogue_entries:
        raise HTTPException(status_code=422, detail="Job has no transcript to correct")

    job.dialogue_entries = _entries_with_ids(job, announcements=announcements)
    index = next((i for i, raw in enumerate(job.dialogue_entries) if _entry_field(raw, "id") == segment), -1)
    if index < 0:
        raise HTTPException(
            status_code=409,
            detail=(
                "This segment no longer exists: it may have been combined with another. "
                "Reload the transcript and try again."
            ),
        )
    entry = _to_dialogue_entry(job.dialogue_entries[index])
    if announcements and entry.kind == ANNOUNCEMENT and not marking:
        raise HTTPException(status_code=422, detail=_ANNOUNCEMENT_NOT_EDITABLE)
    if not announcements and entry.kind == ANNOUNCEMENT:
        entry.kind = None
        entry.repeat_count = None
    return job, index, entry


def _save_corrected_entry(
    session: Session, job: SpeechBatchJob, index: int, entry: DialogueEntry
) -> None:
    # Reassign the whole list (rather than mutating in place) since the
    # dialogue_entries column isn't wrapped in sqlalchemy.ext.mutable —
    # in-place changes wouldn't be detected as dirty by the ORM.
    entries = list(job.dialogue_entries)
    entries[index] = entry.model_dump()
    _save_entries(session, job, entries)


def _save_entries(session: Session, job: SpeechBatchJob, entries: list) -> None:
    job.dialogue_entries = entries
    job.updated_datetime = datetime.now(UTC)
    session.add(job)
    if job.hearing_id:
        touch_activity(session, job.hearing_id)  # a correction is activity in the hearing (the summary's sort); 30 s guard
    session.commit()
    session.refresh(job)


def _actor_fields(current_user: AuthenticatedUser) -> dict[str, str | None]:
    """Who made a change and acting as which role, for the correction history entry (DIAAT-395)."""
    # The role that authorised the correction: with ``union_roles`` on, a Judge who is also an administrator is
    # recorded as Judge, the only role with recording.own.
    return {"actor_id": str(current_user.id), "actor_role": authorising_role(current_user, ("recording.own",))}


@router.patch("/jobs/{job_id}/segments/{segment}", dependencies=[_job_in_jurisdiction(TRANSCRIPT)], response_model=JobResponse)
async def correct_segment(
    job_id: UUID,
    segment: str,
    body: CorrectSegmentRequest,
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.own")),
    announcements: bool = Depends(_announcements_on),
) -> JobResponse:
    """Record a clerk's whole-segment correction.

    The original text is never overwritten — corrected_text/history is
    stored alongside it so a real word error rate can be computed against
    what Speech Batch actually produced (see audio/accuracy.py). A
    whole-segment override takes full precedence over any prior word-range
    corrections, so those are cleared.
    """
    job, index, entry = _load_entry_for_correction(
        session, job_id, segment, current_user, announcements=announcements
    )

    previous_text = entry.effective_text()
    entry.settle_parts()
    entry.corrected_text = body.corrected_text
    entry.word_corrections = None
    entry.unreviewed_confidence = None
    entry.correction_history = [
        *(entry.correction_history or []),
        CorrectionEntry(
            timestamp=datetime.now(UTC).isoformat(),
            **_actor_fields(current_user),
            kind="segment",
            previous_text=previous_text,
            new_text=body.corrected_text,
        ),
    ]

    # Dataset copy for future model training/eval (DIAAT-231) — gated behind
    # CORRECTIONS_DATASET_EXPORT_ENABLED, see record_correction_dataset_entry.
    # original_text is entry.text (the never-mutated ASR output), not
    # previous_text, so the training pair is always (ASR text, clerk text)
    # rather than (previous correction, latest correction).
    record_correction_dataset_entry(
        session,
        job=job,
        segment_index=index,
        correction_kind="segment",
        original_text=entry.text,
        corrected_text=body.corrected_text,
        confidence=entry.confidence,
        speaker=entry.speaker,
    )

    with audited("transcript.edit", current_user.id, job.id) as audit:
        audit.detail.update({"kind": "segment", "segment": segment})
        _save_corrected_entry(session, job, index, entry)
    return _to_response(job, announcements=announcements)


@router.patch("/jobs/{job_id}/segments/{segment}/words", dependencies=[_job_in_jurisdiction(TRANSCRIPT)], response_model=JobResponse)
async def correct_word_range(
    job_id: UUID,
    segment: str,
    body: CorrectWordRangeRequest,
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.own")),
    announcements: bool = Depends(_announcements_on),
) -> JobResponse:
    """Record a clerk's correction for just a run of words within a segment.

    Unlike a whole-segment correction, this keeps confidence highlighting
    and playback-sync intact for every word outside the corrected range.
    """
    job, index, entry = _load_entry_for_correction(
        session, job_id, segment, current_user, announcements=announcements
    )

    if not entry.words:
        raise HTTPException(status_code=422, detail="Segment has no word-level data to correct")
    if body.start_word_index > body.end_word_index or body.end_word_index >= len(entry.words):
        raise HTTPException(status_code=422, detail="Invalid word range")
    if entry.corrected_text is not None:
        raise HTTPException(
            status_code=422,
            detail=(
                "Segment has a whole-segment correction; roll it back before "
                "correcting an individual phrase"
            ),
        )

    previous_text = entry.effective_text()

    # What currently occupies exactly this range — an existing correction
    # over the identical range if the clerk is re-editing it, otherwise the
    # original words — captured before it's superseded below so the history
    # entry can show a concise "what changed" phrase instead of replaying
    # the whole (possibly very long) segment.
    existing_match = next(
        (
            wc
            for wc in (entry.word_corrections or [])
            if wc.start_word_index == body.start_word_index
            and wc.end_word_index == body.end_word_index
        ),
        None,
    )
    previous_phrase = (
        existing_match.text
        if existing_match
        else " ".join(w.text for w in entry.words[body.start_word_index : body.end_word_index + 1])
    )

    # Any existing correction overlapping the new range is superseded by it.
    non_overlapping = [
        wc
        for wc in (entry.word_corrections or [])
        if wc.end_word_index < body.start_word_index or wc.start_word_index > body.end_word_index
    ]
    non_overlapping.append(
        WordCorrection(
            start_word_index=body.start_word_index,
            end_word_index=body.end_word_index,
            text=body.corrected_text,
        )
    )
    entry.word_corrections = non_overlapping
    entry.unreviewed_confidence = None

    entry.correction_history = [
        *(entry.correction_history or []),
        CorrectionEntry(
            timestamp=datetime.now(UTC).isoformat(),
            **_actor_fields(current_user),
            kind="word_range",
            previous_text=previous_text,
            new_text=entry.effective_text(),
            start_word_index=body.start_word_index,
            end_word_index=body.end_word_index,
            previous_phrase=previous_phrase,
            new_phrase=body.corrected_text,
        ),
    ]

    # Dataset copy for future model training/eval (DIAAT-231) — gated behind
    # CORRECTIONS_DATASET_EXPORT_ENABLED, see record_correction_dataset_entry.
    # original_lexical_phrase is recomputed from entry.words (the never-
    # mutated original words) rather than reusing previous_phrase, which may
    # itself be a prior correction when the clerk is re-editing the same
    # range — the dataset always wants (ASR text, latest clerk text).
    original_lexical_phrase = " ".join(
        w.text for w in entry.words[body.start_word_index : body.end_word_index + 1]
    )
    range_confidences = [
        w.confidence
        for w in entry.words[body.start_word_index : body.end_word_index + 1]
        if w.confidence is not None
    ]
    range_confidence = (
        sum(range_confidences) / len(range_confidences) if range_confidences else entry.confidence
    )
    record_correction_dataset_entry(
        session,
        job=job,
        segment_index=index,
        correction_kind="word_range",
        original_text=original_lexical_phrase,
        corrected_text=body.corrected_text,
        confidence=range_confidence,
        speaker=entry.speaker,
        start_word_index=body.start_word_index,
        end_word_index=body.end_word_index,
    )

    with audited("transcript.edit", current_user.id, job.id) as audit:
        audit.detail.update(
            {
                "kind": "word_range",
                "segment": segment,
                "start_word_index": body.start_word_index,
                "end_word_index": body.end_word_index,
            }
        )
        _save_corrected_entry(session, job, index, entry)
    return _to_response(job, announcements=announcements)


@router.post(
    "/jobs/{job_id}/segments/{segment}/merge-next", dependencies=[_job_in_jurisdiction(TRANSCRIPT)],
    response_model=JobResponse,
)
async def merge_segment_with_next(
    job_id: UUID,
    segment: str,
    body: MergeNextRequest | None = None,
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.own")),
    announcements: bool = Depends(_announcements_on),
) -> JobResponse:
    """Combine a segment with the one after it, e.g. to rejoin a sentence split across two.

    Segments after the pair move up one index. See merge_dialogue_entries for how
    corrections, history and per-word data are carried over.
    """
    job, index, entry = _load_entry_for_correction(
        session, job_id, segment, current_user, announcements=announcements
    )
    if index + 1 >= len(job.dialogue_entries):
        raise HTTPException(status_code=422, detail="Segment has no next segment to combine with")
    next_raw = job.dialogue_entries[index + 1]
    if body and body.next_segment_id and _entry_field(next_raw, "id") != body.next_segment_id:
        raise HTTPException(
            status_code=409,
            detail=(
                "The segment after this one has changed: it may have been combined with another. "
                "Reload the transcript and try again."
            ),
        )
    if announcements and _entry_field(next_raw, "kind") == ANNOUNCEMENT:
        raise HTTPException(status_code=422, detail="A segment cannot be combined with an automated announcement")

    merged = merge_dialogue_entries(entry, _to_dialogue_entry(next_raw))
    entries = list(job.dialogue_entries)
    entries[index : index + 2] = [merged.model_dump()]
    with audited("transcript.edit", current_user.id, job.id) as audit:
        audit.detail.update({"kind": "merge", "segment": segment})
        _save_entries(session, job, entries)
    return _to_response(job, announcements=announcements)


@router.post("/jobs/{job_id}/segments/{segment}/rollback", dependencies=[_job_in_jurisdiction(TRANSCRIPT)], response_model=JobResponse)
async def rollback_segment(
    job_id: UUID,
    segment: str,
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.own")),
    announcements: bool = Depends(_announcements_on),
) -> JobResponse:
    """Revert a segment entirely back to its original Speech Batch output.

    Unlike rolling back to a specific history entry, this is a hard reset —
    every correction AND the history log itself are cleared, restoring
    original per-word confidence/timing highlighting exactly as Speech
    Batch produced it. It's a deliberate "start over" action, not one more
    logged change.
    """
    job, index, entry = _load_entry_for_correction(
        session, job_id, segment, current_user, announcements=announcements
    )

    previous_text = entry.effective_text()
    if previous_text == entry.text and not entry.accepted:
        raise HTTPException(status_code=422, detail="Segment has no corrections to roll back")

    entry.corrected_text = None
    entry.word_corrections = None
    entry.correction_history = None
    entry.accepted = False
    if entry.parts:
        # A part with no recorded correction state (None) is left that way, as stored.
        entry.parts = [
            p.model_copy(update={"current_text": p.text, "corrected": None if p.corrected is None else False})
            for p in entry.parts
        ]
    if entry.merged:
        entry.unreviewed_confidence = entry.confidence

    with audited("transcript.rollback", current_user.id, job.id) as audit:
        audit.detail.update({"kind": "reset", "segment": segment})
        _save_corrected_entry(session, job, index, entry)
    return _to_response(job, announcements=announcements)


@router.post("/jobs/{job_id}/segments/{segment}/accept", dependencies=[_job_in_jurisdiction(TRANSCRIPT)], response_model=JobResponse)
async def accept_segment(
    job_id: UUID,
    segment: str,
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.own")),
    announcements: bool = Depends(_announcements_on),
) -> JobResponse:
    """Mark a segment as reviewed/accepted without editing its text.

    Lets a clerk clear a low-confidence segment's "needs review" status by
    confirming the transcribed text is correct as spoken, instead of having
    to retype it verbatim just to satisfy has_corrections(). Recorded via
    the same correction_history audit trail as a real edit — kind=
    "accept_all" distinguishes it from an actual correction ("segment" /
    "word_range") or a rollback. previous_text/new_text are identical since
    nothing about the text changes.

    Unlike correct_segment/correct_word_range, this never sets
    corrected_text/word_corrections, so it never contributes to the
    word-error-rate calculation in audio/accuracy.py (there is nothing to
    compare against — no correction was made). needs_review filtering
    additionally excludes entries with accepted=True (see compute_accuracy).
    """
    job, index, entry = _load_entry_for_correction(
        session, job_id, segment, current_user, announcements=announcements
    )

    if entry.accepted:
        raise HTTPException(status_code=422, detail="Segment has already been accepted")

    current_text = entry.effective_text()
    entry.accepted = True
    entry.correction_history = [
        *(entry.correction_history or []),
        CorrectionEntry(
            timestamp=datetime.now(UTC).isoformat(),
            **_actor_fields(current_user),
            kind="accept_all",
            previous_text=current_text,
            new_text=current_text,
        ),
    ]

    with audited("transcript.accept", current_user.id, job.id) as audit:
        audit.detail.update({"segment": segment})
        _save_corrected_entry(session, job, index, entry)
    return _to_response(job, announcements=announcements)


@router.patch(
    "/jobs/{job_id}/segments/{segment}/speaker",
    dependencies=[_job_in_jurisdiction(TRANSCRIPT)],
    response_model=JobResponse,
)
async def rename_speaker(
    job_id: UUID,
    segment: str,
    body: RenameSpeakerRequest,
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.own")),
    announcements: bool = Depends(_announcements_on),
) -> JobResponse:
    """Rename the speaker of one segment, or of every segment that shares its speaker.

    With apply_to_all, segments are matched on the exact current speaker
    label: the label is the only participant identity a transcript holds.
    A speaker name is not a text correction, so it is not recorded in
    correction_history and a segment rollback leaves it alone.

    An announcement section (DIAAT-458) is left out of apply_to_all: nothing
    changes it until it is marked as speech, and it then has the label it had.
    """
    job, index, entry = _load_entry_for_correction(
        session, job_id, segment, current_user, announcements=announcements
    )

    if body.speaker == entry.speaker:
        return _to_response(job, announcements=announcements)

    entries = list(job.dialogue_entries)
    targets = (
        [
            i
            for i, raw in enumerate(entries)
            if _entry_field(raw, "speaker", "") == entry.speaker
            and not (announcements and _entry_field(raw, "kind") == ANNOUNCEMENT)
        ]
        if body.apply_to_all
        else [index]
    )
    for i in targets:
        raw = entries[i]
        updated = dict(raw) if isinstance(raw, dict) else raw.model_dump()
        updated["speaker"] = body.speaker
        entries[i] = updated

    with audited("transcript.rename_speaker", current_user.id, job.id) as audit:
        audit.detail.update({"segment": segment, "apply_to_all": body.apply_to_all, "segments_changed": len(targets)})
        _save_entries(session, job, entries)
    return _to_response(job, announcements=announcements)


@router.patch(
    "/jobs/{job_id}/segments/{segment}/kind",
    dependencies=[_job_in_jurisdiction(TRANSCRIPT)],
    response_model=JobResponse,
)
async def set_segment_kind(
    job_id: UUID,
    segment: str,
    body: SegmentKindRequest,
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.own")),
    announcements: bool = Depends(_announcements_on),
) -> JobResponse:
    """Say that a section is speech, or an automated announcement (DIAAT-458).

    The rule that recognises announcements (stt/announcements.py) can be wrong both ways: this is
    how a person overrules it, and takes it back. Marking as speech an announcement section, or
    one time it was heard (``phrase_index``, which divides the section round that phrase), brings
    the text back as an ordinary section, which the rule then leaves alone. Marking a section as
    an announcement covers a message the rule missed. Nothing is removed either way, and like a
    speaker name it is not a text correction, so it is not in correction_history.
    """
    job, index, entry = _load_entry_for_correction(
        session, job_id, segment, current_user, announcements=announcements, marking=True
    )
    if body.kind == ANNOUNCEMENT and entry.kind == ANNOUNCEMENT:
        raise HTTPException(status_code=422, detail="Segment is already marked as an announcement")
    if body.kind == SPEECH and entry.kind != ANNOUNCEMENT:
        raise HTTPException(status_code=422, detail="Segment is not an automated announcement")
    if body.phrase_index is not None and body.kind != SPEECH:
        raise HTTPException(status_code=422, detail="phrase_index applies only when marking as speech")

    entries = list(job.dialogue_entries)
    if body.kind == ANNOUNCEMENT:
        replacement = [as_announcement(entries[index])]
    else:
        try:
            replacement = as_speech(entries[index], body.phrase_index)
        except NoSuchPhraseError:
            raise HTTPException(status_code=422, detail="No such phrase in this section") from None
    entries[index : index + 1] = replacement

    with audited("transcript.edit", current_user.id, job.id) as audit:
        audit.detail.update(
            {
                "kind": f"mark_{body.kind}",
                "segment": segment,
                "phrase_index": body.phrase_index,
                "segments": [section["id"] for section in replacement],
            }
        )
        _save_entries(session, job, entries)
    return _to_response(job, announcements=announcements)


@router.post(
    "/jobs/{job_id}/segments/{segment}/history/{history_index}/rollback", dependencies=[_job_in_jurisdiction(TRANSCRIPT)],
    response_model=JobResponse,
)
async def rollback_to_history_entry(
    job_id: UUID,
    segment: str,
    history_index: int,
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.own")),
    announcements: bool = Depends(_announcements_on),
) -> JobResponse:
    """Revert a segment to how it looked immediately before one specific past edit.

    If the targeted entry was scoped to a specific word range (and nothing
    since has replaced that exact range or overridden the whole segment),
    this surgically undoes just that one correction — leaving every other
    correction and the per-word rendering for untouched words intact, and
    keeping this rollback's own history entry a concise phrase-level diff
    rather than a whole-segment wall of text. Anything less clean-cut
    (a later edit already touched this range, or a whole-segment freeform
    override is in effect) falls back to restoring a flat text snapshot,
    since reverting to an arbitrary point in time no longer has a clean
    correspondence to the original word positions in that case.
    """
    job, index, entry = _load_entry_for_correction(
        session, job_id, segment, current_user, announcements=announcements
    )

    history = entry.correction_history or []
    if history_index < 0 or history_index >= len(history):
        raise HTTPException(status_code=404, detail="History entry not found")

    target = history[history_index]
    previous_text = entry.effective_text()
    if entry.merged:
        entry.accepted = False
        entry.unreviewed_confidence = entry.confidence

    # Anything currently overlapping the targeted range at all — not just an
    # exact match. An empty overlap means the range is presently untouched
    # (e.g. a previous rollback already reverted it to the original words,
    # and this is "undo that undo"), which is just as revertible as an
    # exact match; anything else (a *different*, only partially-overlapping
    # correction now covers part of this range) is genuinely ambiguous.
    overlapping = (
        [
            wc
            for wc in (entry.word_corrections or [])
            if not (
                wc.end_word_index < target.start_word_index
                or wc.start_word_index > target.end_word_index
            )
        ]
        if target.start_word_index is not None and target.end_word_index is not None
        else []
    )
    exact_match = next(
        (
            wc
            for wc in overlapping
            if wc.start_word_index == target.start_word_index
            and wc.end_word_index == target.end_word_index
        ),
        None,
    )
    can_revert_surgically = (
        target.start_word_index is not None
        and target.end_word_index is not None
        and target.previous_phrase is not None
        and entry.corrected_text is None
        and entry.words is not None
        and (not overlapping or exact_match is not None)
    )

    if can_revert_surgically:
        assert target.start_word_index is not None
        assert target.end_word_index is not None
        original_phrase = " ".join(
            w.text for w in entry.words[target.start_word_index : target.end_word_index + 1]
        )
        current_phrase = exact_match.text if exact_match else original_phrase
        remaining = [wc for wc in (entry.word_corrections or []) if wc is not exact_match]
        if target.previous_phrase != original_phrase:
            remaining.append(
                WordCorrection(
                    start_word_index=target.start_word_index,
                    end_word_index=target.end_word_index,
                    text=target.previous_phrase,
                )
            )
        entry.word_corrections = remaining or None
        entry.correction_history = [
            *history,
            CorrectionEntry(
                timestamp=datetime.now(UTC).isoformat(),
                **_actor_fields(current_user),
                kind="rollback",
                previous_text=previous_text,
                new_text=entry.effective_text(),
                start_word_index=target.start_word_index,
                end_word_index=target.end_word_index,
                previous_phrase=current_phrase,
                new_phrase=target.previous_phrase,
            ),
        ]
    else:
        restored_text = target.previous_text
        entry.settle_parts()
        entry.corrected_text = None if restored_text == entry.text else restored_text
        entry.word_corrections = None
        entry.correction_history = [
            *history,
            CorrectionEntry(
                timestamp=datetime.now(UTC).isoformat(),
                **_actor_fields(current_user),
                kind="rollback",
                previous_text=previous_text,
                new_text=restored_text,
            ),
        ]

    with audited("transcript.rollback", current_user.id, job.id) as audit:
        audit.detail.update({"kind": "history_entry", "segment": segment, "history_index": history_index})
        _save_corrected_entry(session, job, index, entry)
    return _to_response(job, announcements=announcements)


class HistoryItemResponse(BaseModel):
    id: UUID
    timestamp: datetime
    action: str
    # The owner's name for their own actions; "Another user" (and no role) for anyone else's.
    actor_label: str
    actor_role: str | None
    outcome: str
    # DIAAT-428: the recording day the row is about, if it is about one.
    job_id: UUID | None = None
    # DIAAT-459: what a hearing.edit changed, "hearing_date" or "case_reference".
    kind: str | None = None


class JobHistoryResponse(BaseModel):
    items: list[HistoryItemResponse]
    total: int


@router.get(
    "/jobs/{job_id}/history",
    dependencies=[_job_in_jurisdiction(TRANSCRIPT, "recording.audit.read")],
    response_model=JobHistoryResponse,
)
async def get_job_history(
    job_id: UUID,
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.audit.read")),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
) -> JobHistoryResponse:
    """The recording's audit history (DIAAT-395), newest first and paged: what was done to it
    (viewed, edited, rolled back, accepted, speaker renamed, audio played, deleted), when, by whom
    and how it ended. For its owner acting as a Judge only (``recording.audit.read``): anyone else
    gets the 404 of a recording they cannot see. No transcript text is in the answer."""
    job = get_job_by_id(session, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _check_job_access(job, current_user, "transcript", "read")
    items, total = job_history(
        session, job.id, current_user.id, current_user.name or current_user.email, page=page, page_size=page_size
    )
    return JobHistoryResponse(items=[HistoryItemResponse(**item.__dict__) for item in items], total=total)


@router.get("/jobs/{job_id}/audio", dependencies=[_job_in_jurisdiction(AUDIO)])
async def get_job_audio(
    job_id: UUID,
    request: Request,
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.own")),
) -> Response:
    """Stream a job's source audio back for playback.

    The browser never talks to blob storage directly — it's deny-by-default
    outside this service's own managed identity — so this proxies the bytes
    through the same auth the rest of the API uses. Honours HTTP Range
    requests (returning 206 Partial Content) since browsers issue them when
    a user seeks to an unbuffered position — without this, seeking on an
    <audio> element that hasn't downloaded the whole file silently no-ops.
    """
    job = get_job_by_id(session, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _check_job_access(job, current_user, "audio", "read")
    _assert_job_owner(job, current_user, "audio", "read")
    # DIAAT-286: one record per request (a seek is its own Range request: partial).
    # A streamed (Azure) response is recorded when its body ends: success once sent,
    # failed on a storage error or a client disconnect.
    with audited("audio.export", current_user.id, job.id) as audit:
        return await _job_audio_response(job, request, audit)


# DIAAT-408: the audio of a job whose recording the worker has not prepared yet is not stored: still a 404
# (the page never asks for it: it shows no player until the transcript is ready), but saying why.
_AUDIO_BEING_PREPARED = "The audio is not ready yet: the recording is still being prepared"


def _audio_missing(job: SpeechBatchJob) -> HTTPException:
    waiting = job.status == JobStatus.PENDING and job.source_blob_path is not None
    return HTTPException(status_code=404, detail=_AUDIO_BEING_PREPARED if waiting else "Audio file not found")


async def _job_audio_response(job: SpeechBatchJob, request: Request, audit: AuditScope) -> Response:
    if not job.audio_blob_path:
        raise HTTPException(status_code=404, detail="Audio not available for this job")

    async with AsyncAzureBlobManager() as blob_manager:
        total_size = await blob_manager.get_blob_size(job.audio_blob_path)
    if total_size is None:
        raise _audio_missing(job)

    start, end, is_partial = _parse_range(request.headers.get("range"), total_size)
    audit.detail["partial"] = is_partial
    length = end - start + 1
    status_code = 206 if is_partial else 200

    media_type = mimetypes.guess_type(job.audio_blob_path)[0] or "application/octet-stream"
    headers = {"Accept-Ranges": "bytes", "Content-Length": str(length)}
    if is_partial:
        headers["Content-Range"] = f"bytes {start}-{end}/{total_size}"

    if length == 0:  # storage refuses a range of no bytes: an empty recording has nothing to stream
        return Response(content=b"", media_type=media_type, status_code=status_code, headers=headers)

    # Streamed rather than buffered whole — a multi-hour recording served
    # via download_blob_range()'s readall() would otherwise spike memory
    # per concurrent playback request. Existence was already confirmed via
    # get_blob_size() above; a not-found error surfacing after this point
    # can no longer be turned into a clean 404 (headers are already sent),
    # same limitation any streaming file server has.
    #
    # The audited response closes the stream when the body ends, including after a
    # client disconnect left it suspended mid-body (Starlette stops iterating but
    # never closes it), rather than leaving its blob client and credential to the
    # garbage collector.
    return audit.streaming_response(
        _stream_blob_range(job.audio_blob_path, start, length),
        media_type=media_type,
        status_code=status_code,
        headers=headers,
    )


async def _stream_blob_range(blob_name: str, start: int, length: int) -> AsyncGenerator[bytes]:
    # The blob manager (and so its credential) is opened here rather than in
    # the handler, which returns before the body streams, so it lives exactly
    # as long as the stream. aclosing() closes stream_blob_range's own blob
    # client when this generator is closed early, since `async for` doesn't.
    async with (
        AsyncAzureBlobManager() as blob_manager,
        aclosing(blob_manager.stream_blob_range(blob_name, start, length)) as chunks,
    ):
        async for chunk in chunks:
            yield chunk


@router.delete("/jobs/{job_id}", dependencies=[_job_in_jurisdiction(JOB)], status_code=204)
async def delete_job(
    job_id: UUID,
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.own")),
) -> Response:
    """Permanently delete a job: its transcript (the DB row) and audio blob.

    Ownership is enforced by _check_job_access (404 for anyone but the owner). The audio blob is removed before the row so a
    genuine storage failure surfaces as a 502 with the record left intact,
    rather than orphaning audio behind a deleted row. A blob that's already
    gone is treated as success (idempotent). An in-flight Azure batch job is
    cleaned up best-effort so deleting a still-processing job doesn't leave it
    running.
    """
    job = get_job_by_id(session, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _check_job_access(job, current_user, "job", "delete")
    # DIAAT-428: the job is one day of its hearing; the hearing goes with its last day. A job with no
    # hearing_id (written by the previous release) is a one-day hearing of its own, with no row to delete
    # unless one was stored while it was being deleted (a day added to it, its case reference changed).
    hearing_id = job.hearing_id
    if (
        hearing_id is not None
        and not await asyncio.to_thread(feature_flags.is_multi_day_hearings_enabled)
        and await asyncio.to_thread(day_count, session, hearing_id) > 1
    ):
        raise HTTPException(status_code=403, detail=_MULTI_DAY_OFF)
    # DIAAT-286: success once the row is deleted; failed (http_502) if the audio could
    # not be deleted and the job was kept.
    with audited("job.delete", current_user.id, job.id) as audit:
        if hearing_id is not None:
            audit.detail["hearing_id"] = str(hearing_id)
        await _delete_job(session, job)
    its_hearing = hearing_id or job_id
    if not await asyncio.to_thread(delete_hearing_if_empty, session, its_hearing):
        touch_hearing(session, its_hearing)
        session.commit()
    return Response(status_code=204)


async def _delete_own_batch_job(job: SpeechBatchJob) -> None:
    """Best-effort: an in-flight batch job would otherwise keep running on Azure after its DB row is
    gone. Never blocks the delete."""
    if job.batch_job_url:
        try:
            await delete_batch_job(job.batch_job_url)
        except Exception as exc:
            logger.warning("Could not delete batch job %s: %s", job.batch_job_url, exc)


async def _delete_job(session: Session, job: SpeechBatchJob) -> None:
    # A blob another job still records is not this job's to delete (a failed job and its retry from one
    # converted upload share the WAV).
    audio_in_use = bool(job.audio_blob_path) and blob_used_by_another_job(
        session, job.id, audio_blob_path=job.audio_blob_path
    )
    if job.audio_blob_path and not audio_in_use:
        try:
            async with AsyncAzureBlobManager() as blob_manager:
                await blob_manager.delete_blob(job.audio_blob_path)
        except Exception as exc:
            logger.error("Failed to delete audio blob %s: %s", job.audio_blob_path, exc)
            raise HTTPException(
                status_code=502, detail="Failed to delete the audio file; job not deleted"
            ) from exc

    # DIAAT-408: a job deleted before the worker prepared it leaves its original in storage; one
    # prepared in parts leaves the part blobs and their Azure jobs. As for the audio blob, a genuine
    # failure to delete any of them is a 502 and the job is kept, with the part rows that record what
    # is left, so the delete can be repeated: nothing is orphaned behind a deleted row.
    if job.source_blob_path:
        try:
            if not blob_used_by_another_job(session, job.id, source_blob_path=job.source_blob_path):
                await get_audio_storage().delete(job.source_blob_path)
        except Exception as exc:
            logger.error("Could not delete the original of job %s (%s)", job.id, type(exc).__name__)
            raise HTTPException(status_code=502, detail="Failed to delete the audio file; job not deleted") from exc
        # Best-effort, and only the job's own Azure job (single-file jobs): it never blocks the delete.
        await _delete_own_batch_job(job)
        try:
            deleted = await delete_job_and_parts(job.id, engine=session.get_bind())
        except Exception as exc:
            logger.error("Could not delete the parts of job %s (%s)", job.id, type(exc).__name__)
            deleted = False
        if not deleted:
            raise HTTPException(status_code=502, detail="Failed to delete the audio file; job not deleted")
        session.expire_all()
        return

    await _delete_own_batch_job(job)
    session.delete(job)
    session.commit()


# ---------------------------------------------------------------------------
# Hearings (DIAAT-428): what a Judge sees as one recording, made of recording days
# ---------------------------------------------------------------------------


class _DayPlaceFields(BaseModel):
    # DIAAT-459: the number of the day's date among the hearing's dates, and its number among that date's
    # recordings. day_number stays the day's place among all the hearing's recordings.
    hearing_day_number: int
    recording_number: int
    recordings_on_day: int


class HearingDaySummaryResponse(_DayPlaceFields):
    job_id: UUID
    day_number: int
    hearing_date: date
    audio_file_name: str | None = None
    # The day's job status, as JobResponse.status: pending, submitted, running, succeeded or failed.
    status: str
    created_at: str
    audio_duration_seconds: float | None = None
    transcription_duration_seconds: float | None = None
    model_identifier: str | None = None
    model_display_name: str | None = None
    error_message: str | None = None
    progress: JobProgressResponse | None = None
    recording_started_at: str | None = None
    recording_file_index: int | None = None


class _HearingFields(BaseModel):
    hearing_id: UUID
    created_at: str | None = None
    updated_at: str | None = None
    case_reference: str | None = None
    tribunal: str | None = None
    # processing while any day is; completed once every day is; failed if every day failed; else partial.
    status: str
    day_count: int
    days_complete: int
    days_failed: int


class HearingSummaryResponse(_HearingFields):
    days: list[HearingDaySummaryResponse]


class ListHearingsResponse(BaseModel):
    hearings: list[HearingSummaryResponse]
    total: int
    limit: int
    offset: int


class HearingDayResponse(JobResponse, _DayPlaceFields):
    day_number: int


class HearingResponse(_HearingFields):
    days: list[HearingDayResponse]


class HearingDateRequest(BaseModel):
    hearing_date: date


class CaseReferenceRequest(BaseModel):
    case_reference: str

    @field_validator("case_reference")
    @classmethod
    def validate_case_reference(cls, v: str) -> str:
        return validate_case_reference(v)  # the one set of rules (domain/hearings.py), also the hearing records'


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment else None


def _hearing_fields(hearing: HearingRecord, days: list[SpeechBatchJob]) -> dict[str, object]:
    first = days[0].metadata_ if days else {}
    states = [day.status for day in days]
    return {
        "hearing_id": hearing.id,
        "created_at": _iso(hearing.created_datetime),
        "updated_at": _iso(hearing.updated_datetime),
        "case_reference": hearing_case_reference(
            hearing.metadata.get("case_reference") or (first or {}).get("case_reference"), days
        ),
        "tribunal": hearing.metadata.get("tribunal") or (first or {}).get("tribunal"),
        "status": hearing_status(days),
        "day_count": len(days),
        "days_complete": states.count(JobStatus.SUCCEEDED),
        "days_failed": states.count(JobStatus.FAILED),
    }


def _hearing_summary(
    hearing: HearingRecord, days: list[SpeechBatchJob], parts: dict[UUID, PartCounts]
) -> HearingSummaryResponse:
    days_with_places = zip(days, places_of(days), strict=True)
    return HearingSummaryResponse(
        **_hearing_fields(hearing, days),
        days=[
            HearingDaySummaryResponse(
                job_id=day.id,
                day_number=number,
                hearing_date=day_date(day),
                audio_file_name=(day.metadata_ or {}).get("audio_file_name"),
                status=day.status.value,
                created_at=day.created_datetime.isoformat(),
                audio_duration_seconds=day.audio_duration_seconds,
                transcription_duration_seconds=day.transcription_duration_seconds,
                model_identifier=day.model_identifier,
                model_display_name=day.model_display_name,
                error_message=day.error_message,
                progress=_progress(day, parts),
                **_name_fields(day),
                **asdict(place),
            )
            for number, (day, place) in enumerate(days_with_places, start=1)
        ],
    )


def _own_hearing(
    session: Session,
    hearing_id: UUID,
    current_user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    action: AuditAction,
    resource_type: str,
    security_action: str,
    audit_detail: dict[str, object] | None = None,
) -> HearingRecord:
    hearing = find_hearing(session, hearing_id)
    _check_hearing_access(
        hearing, hearing_id, current_user, jurisdiction, action, resource_type, security_action, audit_detail
    )
    return hearing


def _edited_hearing(session: Session, hearing_id: UUID) -> HearingSummaryResponse:
    """The hearing an edit returns: 404 if it has been deleted since the edit was committed."""
    hearing = find_hearing(session, hearing_id)
    if hearing is None:
        raise HTTPException(status_code=404, detail=_HEARING_NOT_FOUND)
    days = days_of(session, hearing_id, transcripts=False)
    return _hearing_summary(hearing, days, part_counts(session, [d.id for d in days]))


@router.get("/hearings", response_model=ListHearingsResponse)
async def list_hearings(
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.own")),
    jurisdiction: ActiveJurisdiction = Depends(_recording_jurisdiction),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> ListHearingsResponse:
    """The caller's hearings in the jurisdiction they work in, the one with the latest upload first: a
    summary of each and of its days, never a transcript. Not audited as a view (as GET /jobs)."""
    entries, total = list_hearings_paginated(session, current_user.id, jurisdiction.id, limit=limit, offset=offset)
    parts = part_counts(session, [day.id for entry in entries for day in entry.days])
    return ListHearingsResponse(
        hearings=[_hearing_summary(entry.hearing, entry.days, parts) for entry in entries],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/hearings/{hearing_id}", response_model=HearingResponse)
async def get_hearing(
    hearing_id: UUID,
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.own")),
    jurisdiction: ActiveJurisdiction = Depends(_recording_jurisdiction),
    day: UUID | None = Query(default=None, description="Only this day's transcript (a job_id of the hearing)"),
    transcripts: bool = Query(default=True, description="false: no day's transcript, whatever ``day`` says"),
    announcements: bool = Depends(_announcements_on),
) -> HearingResponse:
    """The hearing and every day in order, each with its transcript (with ``day``, only that day's; with
    ``transcripts=false``, none: a page loads each day's on its own, as a multi-day hearing's transcripts
    together can be too big for one response). One ``transcript.view`` of the hearing names the days whose
    transcript was returned; none while no day has one yet."""
    hearing = _own_hearing(session, hearing_id, current_user, jurisdiction, "transcript.view", TRANSCRIPT, READ)
    days = days_of(session, hearing_id, transcripts=transcripts and day is None)
    if day is not None and day not in {d.id for d in days}:
        raise HTTPException(status_code=404, detail="Day not found")
    for each in days:
        _assert_job_owner(each, current_user, "transcript", "read")
    parts = part_counts(session, [each.id for each in days])
    with audited("transcript.view", current_user.id, hearing_id, "hearing") as audit:
        responses = [
            HearingDayResponse(
                **dict(
                    _to_response(
                        each,
                        announcements=announcements,
                        with_transcript=transcripts and day in (None, each.id),
                        parts=parts,
                    )
                ),
                day_number=number,
                **asdict(place),
            )
            for number, (each, place) in enumerate(zip(days, places_of(days), strict=True), start=1)
        ]
        shown = [str(r.job_id) for r in responses if r.dialogue_entries is not None]
        if shown:
            audit.detail["job_ids"] = shown
        else:
            audit.skip()
    return HearingResponse(**_hearing_fields(hearing, days), days=responses)


_EXPORT_CHUNK_BYTES = 64 * 1024


def _export_refusal(status_code: int, code: str, message: str, headers: dict[str, str] | None = None) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message}, headers=headers)


async def _export_chunks(content: bytes) -> AsyncGenerator[bytes]:
    # The file is made before the response starts (a 413 or 503 must still be possible), so the audit row, written
    # when the body has been sent, says the file reached the client, not only that it was made.
    for start in range(0, len(content), _EXPORT_CHUNK_BYTES):
        yield content[start : start + _EXPORT_CHUNK_BYTES]


def _export_transcript(
    session: Session,
    jobs: list[SpeechBatchJob],
    places: list,
    *,
    announcements: bool,
    request: transcript_export.ExportRequest,
    export_format: transcript_export.ExportFormat,
    hearing_date: date | None,
    exported: list[str],
) -> bytes:
    """Make the file in a worker thread, one day's transcript in memory at a time (a hearing's transcripts together
    can be too big). ``exported`` gets the id of each day that had a transcript, for the audit row."""
    deadline = time.monotonic() + transcript_export.TIME_LIMIT_SECONDS

    def days() -> Iterator[transcript_export.ExportDay]:
        for each, place in zip(jobs, places, strict=True):
            job = session.get(SpeechBatchJob, each.id)
            entries = _to_dialogue_entries(job, announcements=announcements) if job is not None else None
            if not entries:
                continue
            exported.append(str(each.id))
            yield transcript_export.ExportDay(
                day_date(job),
                place.hearing_day_number,
                place.recording_number,
                place.recordings_on_day,
                entries,
            )
            # Release the transcript before the next day's is read.
            session.expire(job, ["dialogue_entries"])

    return transcript_export.build(
        export_format,
        request,
        days(),
        hearing_date,
        deadline=deadline,
        max_passages=transcript_export.MAX_PASSAGES,
    )


@router.get(
    "/hearings/{hearing_id}/transcript-export",
    response_class=Response,
    responses={200: {"content": {transcript_export.DOCX_MEDIA_TYPE: {}, "text/plain": {}}}},
)
async def export_hearing_transcript(
    hearing_id: UUID,
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.own")),
    jurisdiction: ActiveJurisdiction = Depends(_recording_jurisdiction),
    export_format: Literal["docx", "txt"] = Query(default="docx", alias="format"),
    day: str = Query(default="all", description="all, or one day's job_id"),
    announcements: bool = Depends(_announcements_on),
) -> Response:
    """The hearing's transcript as a Word (or text) file: every day, or one (DIAAT-561, D8). The corrected text and
    the speakers' current names, a separator before each date of a hearing with several, times from the start of
    each recording. Switched on by ``transcript_export``. One ``transcript.export`` row says who, which hearing and
    days, the format and the outcome, written when the file has been sent; never the reference or any text."""
    if not await asyncio.to_thread(feature_flags.is_transcript_export_enabled):
        raise _export_refusal(404, "transcript_export_off", "Transcript export is not switched on.")
    hearing = _own_hearing(session, hearing_id, current_user, jurisdiction, "transcript.export", TRANSCRIPT, READ)
    days = days_of(session, hearing_id, transcripts=False)
    for each in days:
        refusal = _ownership_refusal(each, current_user, "transcript", "read")
        if refusal is not None:
            write_audit(replace(refusal, action="transcript.export", object_id=hearing_id, object_type="hearing"))
            raise HTTPException(status_code=404, detail=_HEARING_NOT_FOUND)
    places = places_of(days)

    exported: list[str] = []
    scope = "all" if day == "all" else "day"
    with audited("transcript.export", current_user.id, hearing_id, "hearing") as audit:
        audit.detail.update({"format": export_format, "scope": scope, "days": exported})
        wanted = list(zip(days, places, strict=True))
        if scope == "day":
            wanted = [(each, place) for each, place in wanted if str(each.id) == day.lower()]
            if not wanted:
                raise _export_refusal(404, "day_not_found", "That day is not a day of this hearing.")
        shown = hearing_case_reference(
            hearing.metadata.get("case_reference")
            or ((days[0].metadata_ or {}).get("case_reference") if days else None),
            days,
        )
        reference = shown.strip() if isinstance(shown, str) and shown.strip() else None
        if not transcript_export.party_names_visible(jurisdiction):
            reference = None
        dates = {day_date(each) for each, _ in wanted}
        try:
            content = await asyncio.to_thread(
                _export_transcript,
                session,
                [each for each, _ in wanted],
                [place for _, place in wanted],
                announcements=announcements,
                request=transcript_export.ExportRequest(
                    reference=reference,
                    multi_date=len({day_date(each) for each in days}) > 1,
                    threshold=_review_threshold(),
                ),
                export_format=export_format,
                hearing_date=next(iter(dates)) if len(dates) == 1 else None,
                exported=exported,
            )
        except transcript_export.NothingToExport:
            exported.clear()
            raise _export_refusal(409, "no_transcript", "There is no transcript to export yet.") from None
        except transcript_export.ExportTooLarge:
            exported.clear()  # days read before the refusal were not exported
            raise _export_refusal(
                413,
                "export_too_large",
                "This transcript is too large to export in one go. Export one day at a time.",
            ) from None
        except transcript_export.ExportTimeout:
            exported.clear()
            raise _export_refusal(
                503,
                "export_timeout",
                "The transcript could not be exported in time. Please try again, or export one day at a time.",
                {"Retry-After": str(transcript_export.RETRY_AFTER_SECONDS)},
            ) from None
        except Exception:
            exported.clear()
            raise
        headers = {
            "Content-Disposition": transcript_export.content_disposition(
                transcript_export.file_name(reference, export_format)
            ),
            "Content-Length": str(len(content)),
            "Cache-Control": "no-store",
        }
        return audit.streaming_response(
            _export_chunks(content), media_type=transcript_export.media_type(export_format), headers=headers
        )


HEARING_ASSISTANT_DISABLED = "hearing_assistant_disabled"
ASK_CONTENT_TYPE = "application/octet-stream"
_ASK_CONTENT_TYPES = (ASK_CONTENT_TYPE, "application/json")
MAX_ASK_BODY_BYTES = 4 * 1024
QUESTION_TOO_LONG = "The question is too long."


class AskRequest(BaseModel):
    question: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=hearing_assistant.MAX_QUESTION_CHARS)
    ]


# The route reads the body itself, so FastAPI can't describe it.
_ASK_BODY = {
    "requestBody": {
        "required": True,
        "description": "The question as JSON.",
        "content": {content_type: {"schema": AskRequest.model_json_schema()} for content_type in _ASK_CONTENT_TYPES},
    }
}


async def _asking(
    current_user: AuthenticatedUser = Depends(require_permission("recording.own")),
) -> AuthenticatedUser:
    if not await asyncio.to_thread(feature_flags.is_hearing_assistant_enabled):
        raise HTTPException(
            status_code=403,
            detail={"code": HEARING_ASSISTANT_DISABLED, "message": "Ask about this hearing is switched off."},
        )
    return current_user


async def _question_in(request: Request) -> str:
    content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if content_type not in _ASK_CONTENT_TYPES:
        raise HTTPException(status_code=415, detail=f"Send the question as {ASK_CONTENT_TYPE}.")
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_ASK_BODY_BYTES:
        raise HTTPException(status_code=413, detail=QUESTION_TOO_LONG)
    body = bytearray()
    try:
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_ASK_BODY_BYTES:
                raise HTTPException(status_code=413, detail=QUESTION_TOO_LONG)
    except ClientDisconnect:
        raise HTTPException(status_code=400, detail="The question was not received in full.") from None
    try:
        return AskRequest.model_validate_json(bytes(body)).question
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False, include_context=False)
        raise RequestValidationError([{**error, "loc": ("body", *error["loc"])} for error in errors]) from None


def _day_name(place: DayPlace) -> str:
    """As the page names it."""
    name = f"Day {place.hearing_day_number}"
    return f"{name}, recording {place.recording_number}" if place.recordings_on_day > 1 else name


def _hearing_to_ask_about(
    session: Session,
    hearing_id: UUID,
    current_user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    announcements: bool,
    abandoned: threading.Event,
) -> hearing_assistant.Transcript:
    _own_hearing(session, hearing_id, current_user, jurisdiction, "transcript.view", TRANSCRIPT, READ)
    days = days_of(session, hearing_id, transcripts=False)
    for each in days:
        _assert_job_owner(each, current_user, "transcript", "read")
    segments: list[hearing_assistant.Segment] = []
    missing: list[str] = []
    threshold = _review_threshold()
    with audited("transcript.view", current_user.id, hearing_id, "hearing") as audit:
        read: list[str] = []
        for each, place in zip(days, places_of(days), strict=True):
            name = _day_name(place)
            entries = _to_dialogue_entries(each, announcements=announcements)
            # Let go before the next day is read: together they can be large.
            session.expire(each, ["dialogue_entries"])
            if entries is None:
                missing.append(name)
                continue
            read.append(str(each.id))
            segments += [
                segment
                for entry in entries
                if entry.kind != ANNOUNCEMENT
                and (segment := _segment_to_ask_about(each.id, name, entry, threshold)).text
            ]
        if read:
            audit.detail.update({"via": "ask", "job_ids": read})
        else:
            audit.skip()
        # So that it's audited as cancelled, not as a view.
        if abandoned.is_set():
            raise asyncio.CancelledError
    return hearing_assistant.Transcript(segments, tuple(missing))


def _segment_to_ask_about(
    day_id: UUID, day: str, entry: DialogueEntry, threshold: float
) -> hearing_assistant.Segment:
    runs = shown_runs(entry, threshold)
    first_at: dict[str, int] = {}
    at = 0
    for run in runs:
        if run.unsure and (named := run.text.strip(".,?!;:")):
            first_at.setdefault(named, at)
        at += len(run.text) + 1
    needs_review = (confidence := entry.review_confidence()) is not None and confidence < threshold
    return hearing_assistant.Segment(
        day_id,
        day,
        entry.id,
        entry.start_time,
        entry.speaker,
        " ".join(run.text for run in runs),
        check_words=any(run.unsure for run in runs) or needs_review,
        unsure_words=tuple(first_at),
        first_unsure_at=next(iter(first_at.values()), 0),
    )


def _read_to_ask_about(
    hearing_id: UUID,
    current_user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    announcements: bool,
    abandoned: threading.Event,
) -> hearing_assistant.Transcript:
    # Not the request's session: that closes under this thread if the request is cancelled, and would hold a
    # connection for as long as the answer streams.
    try:
        with Session(get_engine()) as session:
            return _hearing_to_ask_about(session, hearing_id, current_user, jurisdiction, announcements, abandoned)
    except Exception as exc:
        if abandoned.is_set():
            logger.warning("Ask about this hearing: a read no one was waiting for failed (%s)", type(exc).__name__)
        raise


async def _ndjson(events: AsyncIterator[dict[str, object]]) -> AsyncGenerator[bytes]:
    async with aclosing(events):
        async for event in events:
            yield json.dumps(event, ensure_ascii=False).encode() + b"\n"


class _AnswerStream(StreamingResponse):
    def __init__(self, body: AsyncGenerator[bytes]) -> None:
        super().__init__(body, media_type="application/x-ndjson", headers={"Cache-Control": "no-store"})
        self._body = body

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Shielded: a cancelled response must still close the call to the model.
            with anyio.CancelScope(shield=True):
                await self._body.aclose()


_ASK_LIMITS = (RateLimit("ask_hour", 20, timedelta(hours=1)), RateLimit("ask_day", 100, timedelta(days=1)))


def _count_question(user_id: UUID) -> None:
    with Session(get_engine()) as session:
        if reached := limit_reached(session, user_id, _ASK_LIMITS):
            logger.warning("Ask about this hearing: over the limit %s", reached.name)
            raise HTTPException(status_code=429, detail="Too many questions: up to 20 an hour and 100 a day.")


@router.post("/hearings/{hearing_id}/ask", response_class=StreamingResponse, openapi_extra=_ASK_BODY)
async def ask_about_hearing(
    request: Request,
    hearing_id: UUID,
    current_user: AuthenticatedUser = Depends(_asking),
    jurisdiction: ActiveJurisdiction = Depends(_recording_jurisdiction),
    announcements: bool = Depends(_announcements_on),
) -> StreamingResponse:
    """Answers a question about one of the caller's hearings, as newline-delimited JSON events: ``text`` pieces that
    cite passages as [n], then ``sources``, then ``done``; or ``error``. A ``tag`` says an answer is for the judge to
    decide, outside the hearing or not found, and ``replace`` gives the text to show instead of what was sent.

    Send the body as application/octet-stream: Front Door's WAF blocks JSON whose free text looks like code."""
    await asyncio.to_thread(_count_question, current_user.id)
    question = await _question_in(request)
    abandoned = threading.Event()
    try:
        transcript = await asyncio.to_thread(
            _read_to_ask_about, hearing_id, current_user, jurisdiction, announcements, abandoned
        )
    except asyncio.CancelledError:
        abandoned.set()
        raise
    return _AnswerStream(_ndjson(hearing_assistant.answer(question, transcript)))


@router.get("/ask/speech-token")
async def ask_speech_token(
    current_user: AuthenticatedUser = Depends(_asking),
    jurisdiction: ActiveJurisdiction = Depends(_recording_jurisdiction),
) -> dict[str, str]:
    """Dictation's speech token, for a Judge whether or not dictation is on."""
    return await get_speech_token(current_user=current_user)


@router.patch(
    "/jobs/{job_id}/hearing-date", dependencies=[_job_in_jurisdiction(JOB)], response_model=HearingSummaryResponse
)
async def set_hearing_date(
    job_id: UUID,
    body: HearingDateRequest,
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.own")),
) -> HearingSummaryResponse:
    """Change the date of one day of a hearing (any date); the days are ordered by it. Returns the hearing."""
    job = get_job_by_id(session, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _check_job_access(job, current_user, "transcript", "write")
    if not await asyncio.to_thread(feature_flags.is_multi_day_hearings_enabled):
        raise HTTPException(status_code=403, detail=_MULTI_DAY_OFF)
    hearing_id = hearing_of(job)
    with audited("hearing.edit", current_user.id, hearing_id, "hearing") as audit:
        audit.detail.update({"kind": "hearing_date", "job_id": str(job.id)})
        job.hearing_date = body.hearing_date
        job.updated_datetime = datetime.now(UTC)
        session.add(job)
        touch_hearing(session, hearing_id)
        session.commit()
    return _edited_hearing(session, hearing_id)


@router.patch("/hearings/{hearing_id}/case-reference", response_model=HearingSummaryResponse)
async def set_case_reference(
    hearing_id: UUID,
    body: CaseReferenceRequest,
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.own")),
    jurisdiction: ActiveJurisdiction = Depends(_recording_jurisdiction),
) -> HearingSummaryResponse:
    """Change the case reference the hearing goes by in its judge's list and on its page (DIAAT-459), with
    or without ``multi_day_hearings``. The audit row says what changed, never the reference. Returns the hearing."""
    edit: dict[str, object] = {"kind": "case_reference"}
    hearing = _own_hearing(session, hearing_id, current_user, jurisdiction, "hearing.edit", JOB, WRITE, edit)
    with audited("hearing.edit", current_user.id, hearing_id, "hearing") as audit:
        audit.detail.update(edit)
        # In a thread, as _hearing_to_add_to's lock: it may wait for a request that is waiting on this event loop.
        if not await asyncio.to_thread(name_hearing, session, hearing, body.case_reference):
            raise HTTPException(status_code=404, detail=_HEARING_NOT_FOUND)
    return _edited_hearing(session, hearing_id)


@router.delete("/hearings/{hearing_id}", status_code=204)
async def delete_hearing(
    hearing_id: UUID,
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.own")),
    jurisdiction: ActiveJurisdiction = Depends(_recording_jurisdiction),
) -> Response:
    """Delete the hearing and every day of it, as DELETE /jobs/{id} deletes one. A day that cannot be
    deleted is kept, with the hearing: 502, and the delete can be repeated for what is left."""
    _own_hearing(session, hearing_id, current_user, jurisdiction, "hearing.delete", JOB, DELETE)
    with audited("hearing.delete", current_user.id, hearing_id, "hearing") as audit:
        kept = await delete_hearing_days(session, hearing_id, current_user)
        if kept:
            audit.detail["days_kept"] = kept
            raise HTTPException(status_code=502, detail=_HEARING_NOT_DELETED)
        # Every day is gone: the workspace goes, dictations are unlinked (kept), then the hearing (backend-18, D4). A
        # day added meanwhile keeps the hearing: say so, as for a day that could not be deleted.
        deleted = await asyncio.to_thread(delete_hearing_records, session, hearing_id)
        if deleted is None:
            raise HTTPException(status_code=502, detail=_HEARING_NOT_DELETED)
        audit.detail.update(deleted.as_detail())
    return Response(status_code=204)


_HEARING_NOT_DELETED = "Not every recording of this hearing could be deleted. Please try again."


async def delete_hearing_days(session: Session, hearing_id: UUID, current_user: AuthenticatedUser) -> int:
    """Delete every day of the hearing, each as ``DELETE /jobs/{id}`` does (``job.delete`` row per day), and say how
    many were kept (a recording that is not the caller's, or whose audio could not be deleted). Days first, the
    hearing's own records after: the caller goes on to ``delete_hearing_records`` only if this returns 0. Shared with
    ``DELETE /api/hearing-records/{id}``, which only needs ``id`` of the caller."""
    kept = 0
    for each in days_of(session, hearing_id, transcripts=False):
        job = get_job_by_id(session, each.id)
        if job is None:
            continue
        refusal = _ownership_refusal(job, current_user, "job", "delete")
        if refusal is not None:
            write_audit(refusal)
            kept += 1
            continue
        try:
            with audited("job.delete", current_user.id, job.id) as day_audit:
                day_audit.detail["hearing_id"] = str(hearing_id)
                await _delete_job(session, job)
        except HTTPException:
            kept += 1
    return kept


@router.get("/hearings/{hearing_id}/history", response_model=JobHistoryResponse)
async def get_hearing_history(
    hearing_id: UUID,
    session: Session = Depends(get_session),
    current_user: AuthenticatedUser = Depends(require_permission("recording.audit.read")),
    jurisdiction: ActiveJurisdiction = Depends(_recording_jurisdiction),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
) -> JobHistoryResponse:
    """The hearing's audit history, as GET /jobs/{id}/history for one recording: the hearing's own rows,
    its days', and those of days deleted from it, newest first; ``job_id`` says which day a row is about."""
    _own_hearing(session, hearing_id, current_user, jurisdiction, "transcript.view", TRANSCRIPT, READ)
    days = days_of(session, hearing_id, transcripts=False)
    items, total = hearing_history(
        session,
        hearing_id,
        [d.id for d in days],
        current_user.id,
        current_user.name or current_user.email,
        page=page,
        page_size=page_size,
    )
    return JobHistoryResponse(items=[HistoryItemResponse(**item.__dict__) for item in items], total=total)

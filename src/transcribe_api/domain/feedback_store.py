"""Feedback reports kept in BenchNotes (DIAAT-461), for a SystemAdministrator to read in Admin.

A report is a ``feedback_report`` row, and its screen recording the blob ``feedback/<report id>.webm`` (or
``.mp4``) in the audio container. Both are kept FEEDBACK_RETENTION_DAYS after the report was received: every
hour the worker deletes older reports, and any recording under ``feedback/`` older than that, its report's or
one left behind by a report that could not be kept (``RetentionSweep``).

Nothing here logs a report's description, or the text of a database error, which can quote it: the logs
reach a workspace shared across HMCTS (DIAAT-298).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import IO
from uuid import UUID

from sqlalchemy import delete, func
from sqlmodel import Session, col, select

from transcribe_api.domain import feedback
from transcribe_api.domain.models_dictation import StoredFeedbackReport, User
from transcribe_api.runtime import db_connection
from transcribe_api.runtime.blob_recording import AsyncAzureBlobManager
from transcribe_api.runtime.settings_dictation import get_settings

log = logging.getLogger(__name__)

RECORDING_PREFIX = "feedback/"
SWEEP_INTERVAL_SECONDS = 60 * 60
_EXTENSIONS = {"video/webm": "webm", "video/mp4": "mp4"}
_READ_BYTES = 1024 * 1024


class NotKeptError(Exception):
    """A report could not be kept, and nothing of it is."""


def recording_blob_name(report_id: UUID, mime_type: str) -> str:
    return f"{RECORDING_PREFIX}{report_id}.{_EXTENSIONS[mime_type]}"


async def keep(report: feedback.FeedbackReport, recording: IO[bytes] | None) -> None:
    """Keep a report and its recording, the recording first, so a report never names a recording that is
    not kept; a recording whose report cannot be kept is deleted again, as is one whose storing seemed to
    fail (it may have been stored even so). ``recording`` is read from its start and left there.
    NotKeptError if either cannot be kept."""
    blob_name = size = None
    if recording is not None and report.recording is not None:
        blob_name = recording_blob_name(report.id, report.recording.mime_type)
        size = recording.seek(0, 2)
        recording.seek(0)
        try:
            async with AsyncAzureBlobManager() as blobs:
                stored = await blobs.create_blob_from_chunks(
                    _chunks_of(recording), size, blob_name, report.recording.mime_type
                )
        except Exception as exc:
            log.error("The recording of feedback report %s was not kept: %s", report.id, type(exc).__name__)
            stored = False
        finally:
            recording.seek(0)
        if not stored:
            await _delete_left_behind(blob_name)
            raise NotKeptError(report.id)
    try:
        await asyncio.to_thread(_insert, _row(report, blob_name, size))
    except Exception as exc:
        log.error("Feedback report %s was not kept: %s", report.id, type(exc).__name__)
        if blob_name is not None:
            await _delete_left_behind(blob_name)
        raise NotKeptError(report.id) from None


async def _chunks_of(recording: IO[bytes]) -> AsyncIterator[bytes]:
    # Past its first MiB the recording is on disk: read off the event loop.
    while chunk := await asyncio.to_thread(recording.read, _READ_BYTES):
        yield chunk


def _row(report: feedback.FeedbackReport, blob_name: str | None, size: int | None) -> StoredFeedbackReport:
    hearing = report.hearing
    recording = report.recording if blob_name is not None else None
    return StoredFeedbackReport(
        id=report.id,
        received_at=report.received_at,
        sender_id=report.sender_id,
        may_contact=report.may_contact,
        jurisdiction=report.jurisdiction,
        role=report.role,
        kind=report.kind.value,
        impact=None if report.impact is None else report.impact.value,
        description=report.description,
        hearing_id=None if hearing is None else hearing.hearing_id,
        day_id=None if hearing is None else hearing.day_id,
        day_date=None if hearing is None else hearing.day_date,
        day_status=None if hearing is None else hearing.day_status,
        technical=None if report.technical is None else report.technical.model_dump(mode="json"),
        recording_blob=blob_name,
        recording_mime_type=None if recording is None else recording.mime_type,
        recording_seconds=None if recording is None else recording.duration_seconds,
        recording_with_voice=None if recording is None else recording.with_voice,
        recording_bytes=size,
        api_version=report.api_version,
        request_id=report.request_id,
    )


def _insert(row: StoredFeedbackReport) -> None:
    with Session(db_connection.get_engine()) as session:
        session.add(row)
        session.commit()


async def _delete_left_behind(blob_name: str) -> None:
    try:
        async with AsyncAzureBlobManager() as blobs:
            await blobs.delete_blob(blob_name)
    except Exception as exc:
        # Deleted with the expired recordings instead, once it is older than the retention period.
        log.error("A feedback recording was left behind: %s", type(exc).__name__)


def retention_days() -> int:
    return get_settings().FEEDBACK_RETENTION_DAYS


def _kept_since(now: datetime):
    return col(StoredFeedbackReport.received_at) >= now - timedelta(days=retention_days())


@dataclass(frozen=True)
class KeptReports:
    """A page of the reports kept, each with its sender, and how many are kept of each kind."""

    page: list[tuple[StoredFeedbackReport, User]]
    counts: dict[str, int]


def kept_reports(session: Session, *, kind: str | None, page: int, page_size: int, now: datetime) -> KeptReports:
    """The reports kept, newest first, of ``kind`` only if it is given. A report past the retention period is
    not kept, whether or not it has been deleted yet."""
    query = select(StoredFeedbackReport, User).join(User, col(User.id) == col(StoredFeedbackReport.sender_id))
    query = query.where(_kept_since(now))
    if kind is not None:
        query = query.where(col(StoredFeedbackReport.kind) == kind)
    query = query.order_by(col(StoredFeedbackReport.received_at).desc(), col(StoredFeedbackReport.id))
    rows = session.exec(query.offset((page - 1) * page_size).limit(page_size)).all()
    counted = select(StoredFeedbackReport.kind, func.count()).where(_kept_since(now))
    counts = dict(session.exec(counted.group_by(col(StoredFeedbackReport.kind))).all())
    return KeptReports(page=[(report, sender) for report, sender in rows], counts=counts)


def kept_recording(session: Session, report_id: UUID, *, now: datetime) -> tuple[str, str] | None:
    """A kept report's recording: its blob's name and its type. None if there is no such report kept, or it
    has no recording."""
    report = session.exec(
        select(StoredFeedbackReport).where(col(StoredFeedbackReport.id) == report_id, _kept_since(now))
    ).first()
    if report is None or report.recording_blob is None or report.recording_mime_type is None:
        return None
    return report.recording_blob, report.recording_mime_type


async def recording_size(blob_name: str) -> int | None:
    async with AsyncAzureBlobManager() as blobs:
        return await blobs.get_blob_size(blob_name)


async def recording_chunks(blob_name: str, start: int, length: int) -> AsyncIterator[bytes]:
    # The blob manager is opened here, not by the route, which returns before the body streams; aclosing()
    # closes its stream if this one is closed early.
    async with (
        AsyncAzureBlobManager() as blobs,
        aclosing(blobs.stream_blob_range(blob_name, start, length)) as chunks,
    ):
        async for chunk in chunks:
            yield chunk


async def delete_expired(now: datetime) -> tuple[int, int]:
    """Delete the reports received more than the retention period before ``now``, then every recording under
    ``feedback/`` last written before then. How many of each were deleted. A recording that cannot be deleted
    is left for the next time."""
    cutoff = now - timedelta(days=retention_days())
    reports = await asyncio.to_thread(_delete_reports_before, cutoff)
    recordings = 0
    async with AsyncAzureBlobManager() as blobs:
        for blob in await blobs.list_blobs_in_prefix(RECORDING_PREFIX, include_metadata=False):
            if blob["last_modified"] >= cutoff:
                continue
            try:
                if await blobs.delete_blob(blob["name"]):
                    recordings += 1
            except Exception as exc:
                log.error("An expired feedback recording was not deleted: %s", type(exc).__name__)
    if reports or recordings:
        log.info("Deleted %d expired feedback reports and %d recordings", reports, recordings)
    return reports, recordings


def _delete_reports_before(cutoff: datetime) -> int:
    with Session(db_connection.get_engine()) as session:
        deleted = session.exec(delete(StoredFeedbackReport).where(col(StoredFeedbackReport.received_at) < cutoff))
        session.commit()
        return deleted.rowcount


class RetentionSweep:
    """Deletes the expired feedback reports and recordings every hour, in the worker."""

    async def run_polling_loop(self) -> None:
        while True:
            try:
                await delete_expired(datetime.now(UTC))
            except Exception as exc:
                log.error("Expired feedback reports were not deleted: %s", type(exc).__name__)
            await asyncio.sleep(SWEEP_INTERVAL_SECONDS)

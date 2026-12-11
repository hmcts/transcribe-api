"""Feedback reports, for a SystemAdministrator (DIAAT-461), under ``/api/admin``.

``GET /api/admin/feedback`` lists the reports kept, newest first, and ``GET /api/admin/feedback/{id}/recording``
plays one's screen recording, whole or a byte range at a time. Both need ``feedback.read`` (acting as
SystemAdministrator). A report can quote case details and a recording can show them, so every read is
audited: ``feedback.view`` (the kind asked for, and how many reports were shown) and ``feedback.play``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlmodel import Session

from transcribe_api.api.routes_recording import _parse_range
from transcribe_api.domain import feedback, feedback_store
from transcribe_api.domain.audit import (
    FAILED,
    SUCCESS,
    audited_streaming_response,
    deferred_audit,
    record_audit,
)
from transcribe_api.domain.auth.dependencies_dictation import require_permission
from transcribe_api.domain.models_dictation import StoredFeedbackReport, User, judge_display_name
from transcribe_api.runtime import db_connection

router = APIRouter(prefix="/admin", tags=["admin"])

_RECORDING_NOT_FOUND = "Recording not found"


class FeedbackSender(BaseModel):
    """Who sent a report: their name (null if their account has none), and their email address only if they
    may be contacted about it."""

    name: str | None
    email: str | None


class FeedbackRecording(BaseModel):
    mime_type: str
    duration_seconds: float
    with_voice: bool


class FeedbackReportOut(BaseModel):
    """A report as it was sent. ``jurisdiction``, ``role`` and ``technical`` (the browser's details, its
    ``page`` among them) are null if the sender chose not to send the page's details."""

    id: UUID
    received_at: datetime
    sender: FeedbackSender
    may_contact: bool
    kind: feedback.FeedbackKind
    impact: feedback.Impact | None
    description: str
    jurisdiction: str | None
    role: str | None
    hearing_id: UUID | None
    day_id: UUID | None
    recording: FeedbackRecording | None
    technical: dict[str, Any] | None


class FeedbackCounts(BaseModel):
    all: int
    problem: int
    idea: int
    praise: int


class FeedbackReportsOut(BaseModel):
    reports: list[FeedbackReportOut]
    counts: FeedbackCounts
    page: int
    page_size: int
    retention_days: int


def _report_out(report: StoredFeedbackReport, sender: User) -> FeedbackReportOut:
    recording = None
    if report.recording_blob is not None:
        recording = FeedbackRecording(
            mime_type=report.recording_mime_type,
            duration_seconds=report.recording_seconds,
            with_voice=report.recording_with_voice,
        )
    return FeedbackReportOut(
        id=report.id,
        received_at=report.received_at,
        sender=FeedbackSender(
            name=judge_display_name(sender) or None,
            email=sender.email if report.may_contact else None,
        ),
        may_contact=report.may_contact,
        kind=report.kind,
        impact=report.impact,
        description=report.description,
        jurisdiction=report.jurisdiction,
        role=report.role,
        hearing_id=report.hearing_id,
        day_id=report.day_id,
        recording=recording,
        technical=report.technical,
    )


@router.get("/feedback", response_model=FeedbackReportsOut)
def list_feedback(
    response: Response,
    kind: feedback.FeedbackKind | None = Query(default=None),
    page: int = Query(default=1, ge=1, le=10_000),
    page_size: int = Query(default=50, ge=1, le=200),
    user: User = Depends(require_permission("feedback.read")),
) -> FeedbackReportsOut:
    """The reports kept (``retention_days`` after each was received), newest first, of ``kind`` only if it
    is given, a page at a time; and how many are kept of each kind."""
    response.headers["Cache-Control"] = "no-store"
    with Session(db_connection.get_engine()) as session:
        kept = feedback_store.kept_reports(session, kind=kind, page=page, page_size=page_size, now=datetime.now(UTC))
        reports = [_report_out(report, sender) for report, sender in kept.page]
    record_audit(
        "feedback.view",
        actor_id=user.id,
        outcome=SUCCESS,
        object_type="feedback",
        detail={"kind": kind.value if kind else "all", "page": page, "shown": len(reports)},
    )
    counts = {each.value: kept.counts.get(each.value, 0) for each in feedback.FeedbackKind}
    return FeedbackReportsOut(
        reports=reports,
        counts=FeedbackCounts(all=sum(counts.values()), **counts),
        page=page,
        page_size=page_size,
        retention_days=feedback_store.retention_days(),
    )


def _kept_recording(report_id: UUID) -> tuple[str, str] | None:
    with Session(db_connection.get_engine()) as session:
        return feedback_store.kept_recording(session, report_id, now=datetime.now(UTC))


@router.get("/feedback/{report_id}/recording")
async def play_feedback_recording(
    report_id: UUID,
    request: Request,
    user: User = Depends(require_permission("feedback.read")),
) -> Response:
    """A kept report's screen recording, as its type: whole, or the byte range a ``Range`` header asks for
    (206). 404 if no such report is kept or it has no recording. One audit row a request: written when the
    body ends, or failed (``http_<status>`` or ``error``) if none is sent."""

    async def conclude(reason: str | None, partial: bool | None = None) -> None:
        detail: dict[str, object] = {} if partial is None else {"partial": partial}
        if reason is not None:
            detail["reason"] = reason
        async with deferred_audit():
            record_audit(
                "feedback.play",
                actor_id=user.id,
                outcome=SUCCESS if reason is None else FAILED,
                object_type="feedback",
                object_id=report_id,
                detail=detail,
            )

    try:
        found = await asyncio.to_thread(_kept_recording, report_id)
        total = None if found is None else await feedback_store.recording_size(found[0])
        if found is None or total is None:
            raise HTTPException(status_code=404, detail=_RECORDING_NOT_FOUND)
        start, end, partial = _parse_range(request.headers.get("range"), total)
    except HTTPException as exc:
        await conclude(f"http_{exc.status_code}")
        raise
    except Exception:
        await conclude("error")
        raise
    blob_name, mime_type = found
    length = end - start + 1
    headers = {"Accept-Ranges": "bytes", "Content-Length": str(length), "Cache-Control": "no-store"}
    if partial:
        headers["Content-Range"] = f"bytes {start}-{end}/{total}"

    return audited_streaming_response(
        feedback_store.recording_chunks(blob_name, start, length),
        lambda reason: conclude(reason, partial),
        status_code=206 if partial else 200,
        headers=headers,
        media_type=mime_type,
    )

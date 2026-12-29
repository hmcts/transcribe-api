"""Reports of a problem, or feedback, from inside BenchNotes (DIAAT-461), under ``/api``.

``POST /api/feedback`` is for anyone signed in, with or without a context, while the flag
``feedback_reports`` is on (403 ``feedback_reports_disabled`` otherwise), checked before the rate limit
counts the call. A report naming a hearing from a tab whose X-Jurisdiction or X-Role no longer match the
token gets 409 ``context_changed``, as the recording routes do: the hearing is read in the token's
context. Without a hearing nothing depends on the context, so a stale tab's report is accepted, stamped
with the token's.

The body is JSON sent as application/octet-stream, as a template save's is: Front Door's firewall reads
a JSON body and blocks free text that looks like code. A screen recording follows the report in the same
body: the report's JSON, a newline, then the recording's bytes. JSON holds no raw newline, so the first one
ends the report. One request, so a report is never handed on without the recording it describes; and not
the report in headers beside a recording, because the firewall reads headers too. Plain JSON is accepted
for tests and tools, without a recording. Any other type is 415; a report over 16 KiB, or a recording over
64 MiB, 413. A sender may send 10 reports an hour and 30 a day (429); a refused report counts too. What a
report may hold, and which hearing it may name, is domain/feedback.py. An accepted report is kept with its
recording (domain/feedback_store.py), or refused with 503 if it cannot be.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from tempfile import SpooledTemporaryFile
from typing import IO, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from hmcts_otel import get_request_id
from pydantic import BaseModel, ValidationError
from sqlmodel import Session
from starlette.requests import ClientDisconnect

from transcribe_api.api.request_body import inlined_schema as _inlined_schema
from transcribe_api.api.routes_recording import limiter
from transcribe_api.domain import feature_flags, feedback, feedback_store
from transcribe_api.domain.audit import DENIED, FAILED, SUCCESS, deferred_audit, record_audit
from transcribe_api.domain.auth.auth_models_dictation import AuthenticatedUser
from transcribe_api.domain.auth.context import acting_roles, check_advisory_headers, context_of
from transcribe_api.domain.auth.dependencies_dictation import signed_in_endpoint
from transcribe_api.domain.auth.permissions import primary_role
from transcribe_api.runtime import db_connection
from transcribe_api.runtime.security_events import (
    BLOCKED,
    JOB,
    READ,
    record_jurisdiction_blocked,
    record_ownership_violation,
)
from transcribe_api.runtime.version import APP_VERSION

router = APIRouter(tags=["feedback"])

FEEDBACK_CONTENT_TYPE = "application/octet-stream"
_CONTENT_TYPES = (FEEDBACK_CONTENT_TYPE, "application/json")
MAX_REPORT_BYTES = 16 * 1024
# A recording is kept in memory up to this size, then in a temporary file.
_RECORDING_IN_MEMORY_BYTES = 1024 * 1024
FEEDBACK_REPORTS_DISABLED = "feedback_reports_disabled"
_HEARING_NOT_FOUND = "Hearing not found"

# The body is read by hand (its type and size first), so FastAPI is told what it is.
_FEEDBACK_BODY = {
    "requestBody": {
        "required": True,
        "description": (
            "The report as JSON. As application/octet-stream, a screen recording may follow it: the JSON, a "
            "newline, then the recording's bytes."
        ),
        "content": {content_type: {"schema": _inlined_schema(feedback.FeedbackIn)} for content_type in _CONTENT_TYPES},
    }
}

# Pydantic's message for a malformed UUID quotes a character of it.
_MESSAGES_WITHOUT_INPUT = {"uuid_parsing": "Input should be a valid UUID"}


class FeedbackAccepted(BaseModel):
    """The report's id, the ticket's type and priority, and the ticket and alert once reports go somewhere."""

    id: UUID
    issue_type: feedback.IssueType
    priority: feedback.Priority | None
    ticket: str | None
    team_alerted: bool


def _accepting_reports(sender: AuthenticatedUser = Depends(signed_in_endpoint)) -> AuthenticatedUser:
    """The sender, once reports are switched on."""
    if not feature_flags.is_feedback_reports_enabled():
        raise HTTPException(
            status_code=403,
            detail={"code": FEEDBACK_REPORTS_DISABLED, "message": "Reports from inside BenchNotes are switched off."},
        )
    return sender


def _too_large(what: str) -> HTTPException:
    return HTTPException(status_code=413, detail=f"The {what} is too large.")


def _refused(field: str, message: str) -> RequestValidationError:
    return RequestValidationError([{"type": "value_error", "loc": ("body", field), "msg": message}])


async def _body_parts(request: Request, recording: IO[bytes], *, framed: bool) -> tuple[bytes, int]:
    """The report's bytes, and the size of the recording written to ``recording``: when ``framed``, what
    follows the first newline. Each is refused with 413 as soon as it is known to be over its limit, without
    reading the rest. If the sender goes before the end, the request is logged as a 400, a refusal, not an error."""
    limit = MAX_REPORT_BYTES + 1 + feedback.MAX_RECORDING_BYTES if framed else MAX_REPORT_BYTES
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise _too_large("recording" if framed else "report")
    report = bytearray()
    in_recording = False
    recorded = 0
    try:
        async for chunk in request.stream():
            if not in_recording:
                report.extend(chunk)
                end = report.find(b"\n") if framed else -1
                if end == -1:
                    if len(report) > MAX_REPORT_BYTES:
                        raise _too_large("report")
                    continue
                chunk = bytes(report[end + 1 :])
                del report[end:]
                if len(report) > MAX_REPORT_BYTES:
                    raise _too_large("report")
                in_recording = True
            recorded += len(chunk)
            if recorded > feedback.MAX_RECORDING_BYTES:
                raise _too_large("recording")
            # Past its first MiB the recording is on disk: written off the event loop.
            await asyncio.to_thread(recording.write, chunk)
    except ClientDisconnect:
        raise HTTPException(status_code=400, detail="The report was not received in full.") from None
    return bytes(report), recorded


def _without_input(error: Any) -> dict[str, Any]:
    """A validation error that repeats nothing the sender sent: an unknown key is named by where it was."""
    loc = error["loc"][:-1] if error["type"] == "extra_forbidden" else error["loc"]
    return {
        "type": error["type"],
        "loc": ("body", *loc),
        "msg": _MESSAGES_WITHOUT_INPUT.get(error["type"], error["msg"]),
    }


async def _report_in(request: Request, recording: IO[bytes]) -> tuple[feedback.FeedbackIn, bool]:
    """The report, and whether ``recording`` now holds the recording it describes, ready to read."""
    content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if content_type not in _CONTENT_TYPES:
        raise HTTPException(status_code=415, detail=f"Send the report as {FEEDBACK_CONTENT_TYPE}.")
    raw, recorded = await _body_parts(request, recording, framed=content_type == FEEDBACK_CONTENT_TYPE)
    try:
        sent = feedback.FeedbackIn.model_validate_json(raw)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False, include_context=False)
        raise RequestValidationError([_without_input(error) for error in errors]) from None
    if sent.recording is None:
        if recorded:
            raise _refused("recording", "Bytes followed a report that describes no recording")
        return sent, False
    if not recorded:
        raise _refused("recording", "The recording's bytes are missing")
    recording.seek(0)
    if not feedback.is_recording_of(sent.recording.mime_type, recording.read(8)):
        raise _refused("recording", "The recording is not of the type it gives")
    recording.seek(0)
    return sent, True


def _route_words(app: FastAPI) -> frozenset[str]:
    """The words of the API's own routes (``/api/transcriptions/{transcription_id}/tags/{tag_name}``: api,
    transcriptions and tags), from its description: ``app.routes`` does not list the included routers'."""
    return frozenset(
        part.lower() for path in app.openapi()["paths"] for part in path.split("/") if part and "{" not in part
    )


def _attached_hearing(sender: AuthenticatedUser, reference: feedback.HearingReference) -> feedback.AttachedHearing:
    """The hearing as the sender may read it, or a 404 recorded as the recording routes record theirs."""
    with Session(db_connection.get_engine()) as session:
        try:
            return feedback.attach_hearing(session, sender, reference)
        except feedback.HearingNotReadableError as exc:
            reason = exc.reason
    if reason == "not_owner":
        record_ownership_violation(JOB, READ, BLOCKED)
    elif reason == "other_jurisdiction":
        record_jurisdiction_blocked(JOB, READ)
    record_audit(
        "feedback.submit",
        actor_id=sender.id,
        outcome=DENIED,
        object_type="hearing",
        object_id=reference.hearing_id,
        detail={"reason": reason},
    )
    raise HTTPException(status_code=404, detail=_HEARING_NOT_FOUND)


@router.post("/feedback", status_code=201, response_model=FeedbackAccepted, openapi_extra=_FEEDBACK_BODY)
@limiter.limit("10/hour;30/day")
async def send_feedback(
    request: Request,
    response: Response,
    sender: AuthenticatedUser = Depends(_accepting_reports),
) -> FeedbackAccepted:
    """Accept a report: its kind, a description of at most 1,000 characters, whether the sender may be
    contacted, for a problem whether they can carry on, and unless they chose not to send them the page's
    details (the browser's technical details, and a hearing of the sender's by its ids). A problem or an
    idea may bring a screen recording. 404 for a hearing the sender cannot read, 409 (``context_changed``)
    for one named from a tab still showing another context, 422 for anything else the body may not hold,
    503 if the report could not be kept."""
    response.headers["Cache-Control"] = "no-store"
    recording = await asyncio.to_thread(SpooledTemporaryFile, max_size=_RECORDING_IN_MEMORY_BYTES)
    with recording:
        sent, recorded = await _report_in(request, recording)
        hearing = None
        if sent.hearing is not None:
            check_advisory_headers(
                request,
                context_of(sender),
                assignments=sender.assignments,
                union_roles=sender.union_roles,
            )
            hearing = await asyncio.to_thread(_attached_hearing, sender, sent.hearing)
        technical = None
        if sent.technical is not None:
            # The first call builds the API's description.
            words = await asyncio.to_thread(_route_words, request.app)
            technical = feedback.with_route_words_only(sent.technical, words)
        ctx = context_of(sender) if sent.technical is not None else None
        report = feedback.FeedbackReport(
            id=uuid4(),
            received_at=datetime.now(UTC),
            sender_id=sender.id,
            may_contact=sent.may_contact,
            jurisdiction=ctx.jurisdiction if ctx else None,
            role=primary_role(acting_roles(sender)) if ctx else None,
            kind=sent.kind,
            impact=sent.impact,
            description=sent.description,
            recording=sent.recording,
            hearing=hearing,
            technical=technical,
            api_version=APP_VERSION,
            request_id=get_request_id(),
        )
        try:
            await feedback_store.keep(report, recording if recorded else None)
        except feedback_store.NotKeptError:
            async with deferred_audit():
                record_audit(
                    "feedback.submit",
                    actor_id=sender.id,
                    outcome=FAILED,
                    object_type="feedback",
                    object_id=report.id,
                    detail={**feedback.audit_detail(report), "reason": "not_kept"},
                )
            raise HTTPException(status_code=503, detail="The report could not be sent. Try again.") from None
        handed = await asyncio.to_thread(feedback.hand_on, report, recording if recorded else None)
    # Awaited, so the row is written before the 201.
    async with deferred_audit():
        record_audit(
            "feedback.submit",
            actor_id=sender.id,
            outcome=SUCCESS,
            object_type="feedback",
            object_id=report.id,
            detail=feedback.audit_detail(report),
        )
    return FeedbackAccepted(
        id=report.id,
        issue_type=report.issue_type,
        priority=report.priority,
        ticket=handed.ticket,
        team_alerted=handed.team_alerted,
    )

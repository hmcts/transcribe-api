"""Hearing records (DIAAT-554 part b, D30, D41): a hearing a judge makes before it has a recording or a dictation.

``POST /api/hearing-records`` makes one (idempotent), ``GET`` reads it, ``PATCH`` changes its case reference, date
or template, ``GET /api/hearing-records/last-template`` says which template New hearing preselects. The hearing is
the ``hearing`` table the recording area already has (domain/hearings.py): a recording or a dictation attaches to it
later.

A dictation-area router (``hearing.own`` from ``dependencies_dictation``, audit through ``domain/audit.py``), so it
works in a jurisdiction that has no recordings, and never reads the dictation switch (D34). It is not under
``/api/v1`` (the recording router answers 404 unless the jurisdiction has ``hearing_recordings``) nor under
``/api/hearings`` (the web's Caddy sends that to Next). Literal paths are declared before ``/{hearing_id}``.

``POST``, ``PATCH`` and ``GET /last-template`` need the flag ``hearing_records`` (404 ``hearing_records_off`` without
it, nothing written); ``GET`` of a hearing needs only the permission, so a judge can always read what is there. Their bodies are read by the
shared helper (api/request_body.py, R2) so they can travel as ``application/octet-stream`` through the WAF. Someone
else's hearing, or another jurisdiction's, is the 404 of an unknown one (R3) and is recorded as a refusal.

The audit rows carry controlled values only, never a reference: ``hearing.create`` (``source``), ``hearing.edit``
(``kind``: ``case_reference``, ``hearing_date`` or ``template``, one row for each that changed), ``hearing.link`` and
``hearing.unlink`` (a dictation linked to the hearing or unlinked from it; UUIDs only).

DIAAT-554 part c (D2, D20, BD-G): ``PUT`` and ``DELETE /api/hearing-records/{id}/dictations/{transcription_id}`` link
and unlink one of the caller's dictations (the judge confirms; nothing is ever linked automatically). ``PUT`` needs
the flag, ``DELETE`` does not (a judge can always undo what was linked). A hearing may have several dictations;
``GET`` lists their ids, newest first.

DIAAT-554 part d (D30, D38): ``GET``, ``PUT`` and ``DELETE /api/hearing-records/{id}/workspace`` keep a hearing's
notes, My notes and Details answers (the live draft's shape: ``transcript`` and ``form_data``, stored as given) for
good instead of 24 hours. ``GET`` and ``PUT`` need the flag (and so the retention guard: nothing is written in
production until the retention rule is agreed); ``DELETE`` does not, a judge can always clear what is there. A save
without ``base_revision`` is last write wins, as ``PUT /live-draft``; with one it is refused (409
``workspace_changed``) unless it is the stored revision. Bodies are read as octet-stream or JSON (R2), up to 8 MB.

DIAAT-554 part e (D5, S-2.8): ``POST /api/hearing-records/matches`` with ``{case_reference, exclude_hearing}`` suggests
up to ten of the caller's own hearings in the active jurisdiction whose normalised case reference equals the one typed,
newest first, with their day count and dates. It is a POST only because of where the reference travels: in a body (read
as octet-stream or JSON, R2, up to 16 KB), never in a query string, so it stays out of Front Door and access logs (the
web asks on every pause in typing) as it does for the other judge-text routes. It only suggests: nothing is written or
audited and nothing is ever merged (D2). Needs the flag.

DIAAT-549b part e (D29, DIAAT-548, DIAAT-552, DIAAT-556): ``GET /api/hearing-summary`` is one list of the caller's
hearings and dictations, each with its status, the passages to check, the decision state and its last activity, so
the list, Today and the header badge make no request per row (``domain/hearing_summary.py``). It needs ``hearing.own``
only and no flag (read-only, nothing stored); dictation rows are left out while ``dictation_enabled`` is off (R4).

DIAAT-554 part f (D4, backend-18): ``DELETE /api/hearing-records/{id}`` deletes a hearing and what belongs to it: every
recording day first (as ``DELETE /api/v1/hearings/{id}``; 502 ``Not every recording of this hearing could be deleted``
while one cannot be, and then nothing else is touched), then, once no day is left, its workspace and the hearing row;
its dictations are unlinked and kept (BD-F). 204; the 404 of an unknown hearing for someone else's or another
jurisdiction's (R3). It works for a hearing with no days and in a jurisdiction without recordings, and whatever the flag
says (a judge can always delete what exists). One ``hearing.delete`` row says what went (``workspace``, ``decision``,
``dictations_unlinked``) or that it failed.

Gate B5 (BD-backend-17-gate-1, BD-backend-13-gate-2): the reads follow the jurisdiction's ``hearing_recordings`` switch as
the recording area does. With it off, ``GET /hearing-summary`` leaves out hearings that have a recording day and the
recording jobs from before hearings, and ``GET /hearing-records/{id}`` answers the 404 of an unknown hearing for one that
has a day; a hearing made without a recording works as before. With ``dictation_enabled`` off, ``dictation_ids`` of a
hearing is empty, as in the summary (R4). Every ``GET`` answers ``Cache-Control: no-store`` (the body is the judge's own
case data).
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import UTC, date, datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator
from sqlmodel import Session

from transcribe_api.api.request_body import body_openapi, json_body, read_json_body
from transcribe_api.domain import feature_flags, hearing_summary, hearings
from transcribe_api.domain.audit import FAILED, SUCCESS, audited, record_audit
from transcribe_api.domain.auth.auth_models_dictation import AuthenticatedUser
from transcribe_api.domain.auth.dependencies_dictation import get_active_jurisdiction, require_permission
from transcribe_api.domain.hearings import HearingRecord
from transcribe_api.domain.jurisdictions import ActiveJurisdiction
from transcribe_api.runtime.db_connection import get_engine
from transcribe_api.runtime.security_events import (
    DELETE,
    JOB,
    READ,
    SUBMIT,
    WRITE,
    record_jurisdiction_blocked,
)

router = APIRouter(tags=["hearing-records"])

HEARING_RECORDS_OFF = hearings.HEARING_RECORDS_OFF
TEMPLATE_NOT_AVAILABLE = "template_not_available"
TEMPLATE_REVISION_NOT_AVAILABLE = "template_revision_not_available"
TEMPLATE_REQUIRED = "template_required"
IDEMPOTENCY_KEY_USED = "idempotency_key_used"
HEARING_NOT_FOUND = "Hearing not found"
NOT_EVERY_RECORDING_DELETED = "Not every recording of this hearing could be deleted. Please try again."

# A body is a few short fields: nothing near this is a real request.
MAX_BODY_BYTES = 16 * 1024
# A workspace body (dictation, notes and answers) is the most a judge's save can be: 413 ``workspace_too_large``.
MAX_WORKSPACE_BYTES = hearings.MAX_WORKSPACE_BYTES
# A case reference is at most 200 characters; a longer one in a match request is not one.
MAX_MATCH_REFERENCE_LENGTH = 1000
NO_WORKSPACE = "no_workspace"
WORKSPACE_CHANGED = "workspace_changed"
WORKSPACE_TOO_LARGE = "workspace_too_large"

_OWN_HEARINGS = require_permission("hearing.own")


def _coded(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


NO_STORE = "no-store"


def _recordings_on(jurisdiction: ActiveJurisdiction) -> bool:
    """Whether the jurisdiction uses hearing recordings: the switch that makes ``/api/v1`` answer 404 (DIAAT-334)."""
    return jurisdiction.settings.features.hearing_recordings


def _hearing_records_on() -> None:
    """404 unless the flag is on, and the retention guard of D38 lets it be (``is_hearing_records_enabled``)."""
    if not feature_flags.is_hearing_records_enabled():
        raise _coded(404, HEARING_RECORDS_OFF, "Hearing records are not switched on.")


# --- what comes in ---------------------------------------------------------------------------------------------


class HearingRecordCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_reference: str
    hearing_date: date | None = None
    template_id: UUID | None = None
    # Left out: the template's current version. A pin to a version the judge may use otherwise.
    template_revision: str | None = Field(default=None, min_length=1, max_length=32)
    # The key a retry repeats: the same user and key give back the hearing already made. ``hearing.create_key`` is 64.
    idempotency_key: str | None = Field(
        default=None, min_length=1, max_length=hearings.CREATE_KEY_MAX_LENGTH, pattern=r"^[^\x00]+$"
    )

    @field_validator("case_reference")
    @classmethod
    def _case_reference(cls, value: str) -> str:
        return hearings.validate_case_reference(value)

    @model_validator(mode="after")
    def _revision_needs_a_template(self) -> HearingRecordCreate:
        if self.template_revision is not None and self.template_id is None:
            raise ValueError("template_revision needs template_id")
        return self


class HearingMatchRequest(BaseModel):
    """What the match search is asked. Not validated as a case reference: one that is empty or has nothing left after
    normalising is a question with the answer ``[]``, not an error (the web asks while the judge types)."""

    model_config = ConfigDict(extra="forbid")

    case_reference: str = Field(max_length=MAX_MATCH_REFERENCE_LENGTH)
    # The hearing being edited, left out of the answer.
    exclude_hearing: UUID | None = None


class HearingRecordPatch(BaseModel):
    """Any of the four. A field left out is not touched; ``hearing_date`` or ``template_id`` sent as null clears it
    (No template)."""

    model_config = ConfigDict(extra="forbid")

    case_reference: str | None = None
    hearing_date: date | None = None
    template_id: UUID | None = None
    template_revision: str | None = Field(default=None, min_length=1, max_length=32)

    @field_validator("case_reference")
    @classmethod
    def _case_reference(cls, value: str | None) -> str | None:
        if value is None:
            raise ValueError("case_reference must not be empty")
        return hearings.validate_case_reference(value)

    @model_validator(mode="after")
    def _something_to_change(self) -> HearingRecordPatch:
        if not self.model_fields_set:
            raise ValueError("send at least one of case_reference, hearing_date, template_id, template_revision")
        if self.template_revision is None and "template_revision" in self.model_fields_set:
            raise ValueError("template_revision must be a revision")
        if self.template_revision is not None and "template_id" in self.model_fields_set and self.template_id is None:
            raise ValueError("template_revision needs template_id")
        return self


# --- what goes out ---------------------------------------------------------------------------------------------


class PinnedTemplateResponse(BaseModel):
    id: UUID
    # None when this version can no longer be read (its template was deleted and the history cannot be used).
    name: str | None
    revision: str | None
    # The number of the saved version of the template that has this revision; None when there is none.
    version: int | None


class DecisionState(BaseModel):
    status: str
    version: int


class HearingRecordResponse(BaseModel):
    hearing_id: UUID
    case_reference: str | None
    hearing_date: date | None
    template: PinnedTemplateResponse | None
    # "current": the pin is the template's live revision. "newer_available": a newer one exists (only new hearings
    # use it; the Details page says so). "no_longer_offered": the template was switched off or deleted. None: no template.
    template_state: Literal["current", "newer_available", "no_longer_offered"] | None
    durable: bool
    created_at: str | None
    updated_at: str | None
    last_activity_at: str | None
    day_count: int
    dictation_ids: list[UUID]
    has_workspace: bool
    decision: DecisionState | None


class LastTemplateResponse(BaseModel):
    template_id: UUID | None


class HearingMatchResponse(BaseModel):
    hearing_id: UUID
    case_reference: str | None
    day_count: int
    day_dates: list[date]
    recording_state: Literal["none", "processing", "completed", "failed", "partial"]
    has_dictation: bool
    created_at: datetime


class DictationLinkResponse(BaseModel):
    hearing_id: UUID
    transcription_id: UUID


class WorkspaceSave(BaseModel):
    """What a save sends: the live draft's two bodies, as the web serialises them (``lib/record-draft.ts``), kept as
    given. ``base_revision``, when sent, makes the save refuse to overwrite a revision the client has not seen."""

    model_config = ConfigDict(extra="forbid")

    transcript: dict[str, Any]
    form_data: dict[str, Any]
    # A whole number as sent: not the text "1", not 1.5, not true.
    base_revision: StrictInt | None = Field(default=None, ge=0)


class WorkspaceResponse(BaseModel):
    hearing_id: UUID
    transcript: dict[str, Any]
    form_data: dict[str, Any]
    revision: int
    saved_at: datetime


class WorkspaceSavedResponse(BaseModel):
    revision: int
    saved_at: datetime


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment else None


def _response(session: Session, record: HearingRecord, user_id: UUID, jurisdiction_id: UUID) -> HearingRecordResponse:
    days = hearings.days_of(session, record.id, transcripts=False)
    first = days[0].metadata_ if days else {}
    template, state = hearings.hearing_template_state(session, record, user_id, jurisdiction_id)
    shown = hearings.hearing_case_reference(
        record.metadata.get("case_reference") or (first or {}).get("case_reference"), days
    )
    return HearingRecordResponse(
        hearing_id=record.id,
        case_reference=shown if isinstance(shown, str) else None,
        # The hearing's own date, else the date of its first recording day, as the judge sees it.
        hearing_date=record.hearing_date or (hearings.day_date(days[0]) if days else None),
        template=PinnedTemplateResponse(**vars(template)) if template else None,
        template_state=state,
        durable=record.durable,
        created_at=_iso(record.created_datetime),
        updated_at=_iso(record.updated_datetime),
        last_activity_at=_iso(record.last_activity_at or record.updated_datetime or record.created_datetime),
        day_count=len(days),
        # Empty while dictation is off, as the summary's (R4, DIAAT-388): the id of a dictation the judge cannot open.
        dictation_ids=hearings.dictation_ids_of(session, record.id, user_id)
        if feature_flags.is_dictation_enabled()
        else [],
        has_workspace=hearings.has_workspace(session, record.id),
        decision=None,  # a decision unit
    )


_CREATE_BODY = json_body(HearingRecordCreate, what="hearing", max_bytes=MAX_BODY_BYTES)
_PATCH_BODY = json_body(HearingRecordPatch, what="hearing", max_bytes=MAX_BODY_BYTES)
_MATCH_BODY = json_body(HearingMatchRequest, what="search", max_bytes=MAX_BODY_BYTES)


# --- the own-record check (R3) ---------------------------------------------------------------------------------


def _own(
    session: Session, hearing_id: UUID, user_id: UUID, jurisdiction: ActiveJurisdiction, security_action: str
) -> HearingRecord:
    """The caller's hearing, or the 404 of an unknown one. Someone else's, a job from before owners, and another
    jurisdiction's are refused the same way and recorded (an ``ACCESS_DENIED`` row with the actor and the record)."""
    record = hearings.own_hearing_recorded(session, hearing_id, user_id, jurisdiction.id, security_action)
    if record is None:
        raise HTTPException(status_code=404, detail=HEARING_NOT_FOUND)
    return record


def _pin(
    session: Session, jurisdiction: ActiveJurisdiction, user_id: UUID, template_id: UUID, revision: str | None
) -> str:
    """The revision to pin, or the 400 that says why not."""
    try:
        return hearings.resolve_pin(session, jurisdiction.id, user_id, template_id, revision)
    except hearings.TemplateNotAvailable:
        raise _coded(400, TEMPLATE_NOT_AVAILABLE, "That template is not available. Choose another one.") from None
    except hearings.RevisionNotAvailable:
        raise _coded(
            400, TEMPLATE_REVISION_NOT_AVAILABLE, "That version of the template is not available. Choose another one."
        ) from None


# --- routes ----------------------------------------------------------------------------------------------------


@router.post(
    "/hearing-records",
    response_model=HearingRecordResponse,
    status_code=201,
    openapi_extra=body_openapi(HearingRecordCreate),
    responses={200: {"description": "The hearing this idempotency key already made."}},
)
def create_hearing_record(
    response: Response,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    _on: None = Depends(_hearing_records_on),
    body: HearingRecordCreate = Depends(_CREATE_BODY),
) -> HearingRecordResponse:
    """Make a hearing with its case reference (and date, and the template it starts with): durable, with no recording
    or dictation yet. 201; the same ``idempotency_key`` again gives the hearing already made (200), and a key already
    used in another jurisdiction is 409. A template must be one the judge can choose now (400 ``template_not_available``);
    with no ``template_revision`` the hearing is pinned to its current version (DIAAT-539 AC 1.3.2)."""
    with Session(get_engine()) as session:
        try:
            existing = (
                hearings.hearing_for_create_key(session, user.id, jurisdiction.id, body.idempotency_key)
                if body.idempotency_key
                else None
            )
        except hearings.IdempotencyKeyUsed:
            # As a job's key (DIAAT-460): refused, and recorded, rather than handing back another jurisdiction's hearing.
            with audited("hearing.create", actor_id=user.id, object_type="hearing", object_id=None):
                record_jurisdiction_blocked(JOB, SUBMIT)  # marks the row denied
                raise _coded(409, IDEMPOTENCY_KEY_USED, "This idempotency key has already been used.") from None
        if existing is not None:
            with audited(
                "hearing.create",
                actor_id=user.id,
                object_type="hearing",
                object_id=existing.id,
                detail={"source": "new_hearing", "replayed": True},
            ):
                response.status_code = 200
                return _response(session, existing, user.id, jurisdiction.id)

        revision = (
            _pin(session, jurisdiction, user.id, body.template_id, body.template_revision) if body.template_id else None
        )
        with audited(
            "hearing.create", actor_id=user.id, object_type="hearing", object_id=None, detail={"source": "new_hearing"}
        ) as audit:
            try:
                record, created = hearings.create_hearing(
                    session,
                    user_id=user.id,
                    jurisdiction_id=jurisdiction.id,
                    case_reference=body.case_reference,
                    hearing_date=body.hearing_date,
                    template_id=body.template_id,
                    template_revision=revision,
                    create_key=body.idempotency_key,
                )
            except hearings.IdempotencyKeyUsed:
                record_jurisdiction_blocked(JOB, SUBMIT)  # marks the row denied
                raise _coded(409, IDEMPOTENCY_KEY_USED, "This idempotency key has already been used.") from None
            audit.object_id = record.id
            if not created:  # two requests with one key together: this one lost
                audit.detail["replayed"] = True
                response.status_code = 200
            return _response(session, record, user.id, jurisdiction.id)


@router.get("/hearing-records/last-template", response_model=LastTemplateResponse)
def get_last_template(
    response: Response,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    _on: None = Depends(_hearing_records_on),
) -> LastTemplateResponse:
    """The template of the caller's most recently made hearing that has one, in this jurisdiction: the one New
    hearing preselects. ``null`` for none (a template since switched off is still named: the page offers only what
    it can choose). Needs the flag, as New hearing, its only reader, does."""
    response.headers["Cache-Control"] = NO_STORE
    with Session(get_engine()) as session:
        return LastTemplateResponse(template_id=hearings.last_template_id(session, user.id, jurisdiction.id))


@router.post(
    "/hearing-records/matches",
    response_model=list[HearingMatchResponse],
    openapi_extra=body_openapi(HearingMatchRequest),
    responses={
        422: {"description": "The body is not valid (case_reference missing or too long, exclude_hearing not a UUID)."}
    },
)
def find_hearing_matches(
    response: Response,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    _on: None = Depends(_hearing_records_on),
    body: HearingMatchRequest = Depends(_MATCH_BODY),
) -> list[HearingMatchResponse]:
    """Up to ten of the caller's own hearings in the jurisdiction they work in whose case reference equals
    ``body.case_reference`` once both are normalised (D5: trimmed, case-folded, spacing and punctuation ignored), newest
    first, each with its day count and day dates so the web can offer "add as the next day". Never a merge: the judge
    chooses, and the web decides how to word one match or several. Another judge's hearing and another jurisdiction's
    are never returned or counted (S-2.8). ``exclude_hearing`` leaves out the hearing being edited. A reference with
    nothing left after normalising gives ``[]``. The reference travels in the body, never the URL (a POST that changes
    nothing). Read-only: nothing is written and no audit row is made (a search over the caller's own list). Needs the
    flag, as its only reader, the upload and New hearing flows, does. Declared before ``/hearing-records/{hearing_id}``
    so ``matches`` is not read as an id."""
    response.headers["Cache-Control"] = NO_STORE
    with Session(get_engine()) as session:
        found = hearings.find_matches(
            session,
            user.id,
            jurisdiction.id,
            body.case_reference,
            exclude=body.exclude_hearing,
            recordings_enabled=_recordings_on(jurisdiction),
            dictation_enabled=feature_flags.is_dictation_enabled(),
        )
    return [HearingMatchResponse.model_validate(asdict(match)) for match in found]


@router.get("/hearing-records/{hearing_id}", response_model=HearingRecordResponse)
def get_hearing_record(
    hearing_id: UUID,
    response: Response,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
) -> HearingRecordResponse:
    """The hearing, with the template version it started with and how that stands. Works whatever the flag
    ``hearing_records`` says. A recording that has no hearing row (from before hearings) is a one-day hearing with its
    own id. In a jurisdiction without ``hearing_recordings`` a hearing that has a recording day is not there: the 404 of
    an unknown hearing, as the recording area's (BD-backend-13-gate-2); one made without a recording is. Not audited as a
    view (as the hearing list); a refusal of someone else's is."""
    response.headers["Cache-Control"] = NO_STORE
    with Session(get_engine()) as session:
        record = _own(session, hearing_id, user.id, jurisdiction, READ)
        if not _recordings_on(jurisdiction) and hearings.day_count(session, record.id):
            raise HTTPException(status_code=404, detail=HEARING_NOT_FOUND)
        return _response(session, record, user.id, jurisdiction.id)


@router.patch(
    "/hearing-records/{hearing_id}",
    response_model=HearingRecordResponse,
    openapi_extra=body_openapi(HearingRecordPatch),
)
def patch_hearing_record(
    hearing_id: UUID,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    _on: None = Depends(_hearing_records_on),
    body: HearingRecordPatch = Depends(_PATCH_BODY),
) -> HearingRecordResponse:
    """Change any of the case reference, the date and the template. The case reference is the one stored field
    (D41), changed by the same ``name_hearing`` as ``PATCH /api/v1/hearings/{id}/case-reference``, so the header, the
    Details answer and match suggestions read one value. Changing the template re-points the pin and nothing else:
    no answer is touched or deleted (S-4.3). Each kind that changed is one ``hearing.edit`` row."""
    sent = body.model_fields_set
    with Session(get_engine()) as session:
        record = _own(session, hearing_id, user.id, jurisdiction, WRITE)

        changes: dict[str, object] = {}
        if "hearing_date" in sent:
            changes["hearing_date"] = body.hearing_date
        if "template_id" in sent or "template_revision" in sent:
            template_id = body.template_id if "template_id" in sent else record.template_id
            if template_id is None:
                if "template_id" not in sent:  # only a revision, and no template to apply it to
                    raise _coded(400, TEMPLATE_REQUIRED, "Choose a template before choosing a version of it.")
                changes.update(template_id=None, template_revision=None)
            else:
                changes.update(
                    template_id=template_id,
                    template_revision=_pin(session, jurisdiction, user.id, template_id, body.template_revision),
                )

        changed: list[str] | None = hearings.edit_hearing(session, record, **changes) if changes else []
        if changed is None:
            raise HTTPException(status_code=404, detail=HEARING_NOT_FOUND)
        if "case_reference" in sent and body.case_reference is not None:
            # In the audited block as the live route's: one row, whatever came of it.
            with audited(
                "hearing.edit",
                actor_id=user.id,
                object_type="hearing",
                object_id=hearing_id,
                detail={"kind": "case_reference"},
            ) as audit:
                audit.authorised()
                if not hearings.name_hearing(session, record, body.case_reference):
                    raise HTTPException(status_code=404, detail=HEARING_NOT_FOUND)
        for kind in changed:
            record_audit(
                "hearing.edit",
                actor_id=user.id,
                outcome=SUCCESS,
                object_type="hearing",
                object_id=hearing_id,
                detail={"kind": kind},
            )
        edited = hearings.find_hearing(session, hearing_id)
        if edited is None:  # deleted since
            raise HTTPException(status_code=404, detail=HEARING_NOT_FOUND)
        return _response(session, edited, user.id, jurisdiction.id)


# --- dictations: link and unlink (part c) ------------------------------------------------------------------------

TRANSCRIPTION_NOT_FOUND = "Transcription not found"
ALREADY_LINKED = "already_linked"
NOT_LINKED = "not_linked"


def _own_transcription(
    session: Session, transcription_id: UUID, user_id: UUID, jurisdiction: ActiveJurisdiction
) -> None:
    """404 unless the dictation is the caller's and was made in the jurisdiction they work in (R3). Someone else's,
    or another jurisdiction's, is recorded as a refusal on ``transcription`` / ``write``; an unknown id is only the
    404. The same answer for all three."""
    access = hearings.transcription_access(session, transcription_id, user_id, jurisdiction.id)
    if access != "ok":
        hearings.refuse_transcription(access, transcription_id, user_id, WRITE)
        raise HTTPException(status_code=404, detail=TRANSCRIPTION_NOT_FOUND)


@router.put(
    "/hearing-records/{hearing_id}/dictations/{transcription_id}",
    response_model=DictationLinkResponse,
    responses={409: {"description": "The dictation is linked to another hearing (code already_linked, hearing_id)."}},
)
def link_dictation(
    hearing_id: UUID,
    transcription_id: UUID,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    _on: None = Depends(_hearing_records_on),
) -> DictationLinkResponse:
    """The judge confirms that one of their dictations belongs to one of their hearings. Both must be the caller's, in the
    jurisdiction they work in (404 otherwise, R3). A dictation linked to **another** hearing is not moved: 409
    ``already_linked`` with that hearing's id (unlink it first). One already linked to this hearing is 200 and
    nothing changes, and no audit row is written. Otherwise it is linked, the hearing becomes durable, and a
    ``hearing.link`` row records the dictation and the hearing it was linked to. A job from before hearings is
    stored as a hearing first."""
    with Session(get_engine()) as session:
        record = _own(session, hearing_id, user.id, jurisdiction, WRITE)
        _own_transcription(session, transcription_id, user.id, jurisdiction)
        outcome = hearings.link_dictation(session, record, transcription_id, user.id, jurisdiction.id)
    if outcome.status == "gone":
        raise HTTPException(status_code=404, detail=TRANSCRIPTION_NOT_FOUND)
    if outcome.status == "elsewhere":
        assert outcome.other_hearing_id is not None
        raise HTTPException(
            status_code=409,
            detail={
                "code": ALREADY_LINKED,
                "message": "This dictation is already linked to another hearing. Unlink it there first.",
                "hearing_id": str(outcome.other_hearing_id),
            },
        )
    if outcome.status == "linked":
        record_audit(
            "hearing.link",
            actor_id=user.id,
            outcome=SUCCESS,
            object_type="hearing",
            object_id=hearing_id,
            detail={
                "kind": "dictation",
                "transcription_id": str(transcription_id),
                "from_hearing": None,
                "to_hearing": str(hearing_id),
            },
        )
    return DictationLinkResponse(hearing_id=hearing_id, transcription_id=transcription_id)


@router.delete("/hearing-records/{hearing_id}/dictations/{transcription_id}", status_code=204)
def unlink_dictation(
    hearing_id: UUID,
    transcription_id: UUID,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
) -> Response:
    """Unlink a dictation from the hearing. The dictation stays, as its own row in the list (D20). 404 for one that
    is not linked to this hearing (nothing is written), and, as for the link, for a hearing or a dictation that is
    not the caller's. Works whatever the flag says. A ``hearing.unlink`` row records it."""
    with Session(get_engine()) as session:
        record = _own(session, hearing_id, user.id, jurisdiction, WRITE)
        _own_transcription(session, transcription_id, user.id, jurisdiction)
        unlinked = hearings.unlink_dictation(session, record, transcription_id, user.id)
    if not unlinked:
        raise _coded(404, NOT_LINKED, "That dictation is not linked to this hearing.")
    record_audit(
        "hearing.unlink",
        actor_id=user.id,
        outcome=SUCCESS,
        object_type="hearing",
        object_id=hearing_id,
        detail={
            "kind": "dictation",
            "transcription_id": str(transcription_id),
            "from_hearing": str(hearing_id),
            "to_hearing": None,
        },
    )
    return Response(status_code=204)


@router.delete(
    "/hearing-records/{hearing_id}",
    status_code=204,
    responses={502: {"description": "A recording day could not be deleted: nothing else was."}},
)
async def delete_hearing_record(
    hearing_id: UUID,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
) -> Response:
    """Delete the hearing and what belongs to it (the web names it plainly in its confirm: the transcript, the notes and
    the decision draft are permanently deleted). Days first, records after: every recording day is deleted as the
    recording area does it, and only when none is left are the workspace and the hearing deleted and the dictations
    unlinked (kept, as their own rows). A day that cannot be deleted is 502 with workspace and hearing as they were:
    the delete can be repeated. A bulk delete is one call per hearing, each answering 204 or 502 for itself. Works whatever
    the flag says. In a jurisdiction without ``hearing_recordings`` a hearing that has a recording day is not there (the
    404 of an unknown one, as ``GET``)."""
    # Imported here: the recording router carries the day delete (storage, parts, batch jobs) this one shares.
    from transcribe_api.api.routes_recording import delete_hearing_days

    with Session(get_engine()) as session:
        record = await asyncio.to_thread(_own, session, hearing_id, user.id, jurisdiction, DELETE)
        if not _recordings_on(jurisdiction) and await asyncio.to_thread(hearings.day_count, session, record.id):
            raise HTTPException(status_code=404, detail=HEARING_NOT_FOUND)
        kept = await delete_hearing_days(session, record.id, user)
        deleted = None if kept else await asyncio.to_thread(hearings.delete_hearing_records, session, record.id)
    # In a thread: on the event loop a row is only handed to a worker, and the row must be written before the answer.
    if deleted is None:
        await asyncio.to_thread(
            record_audit,
            "hearing.delete",
            actor_id=user.id,
            outcome=FAILED,
            object_type="hearing",
            object_id=hearing_id,
            detail={"reason": "http_502", **({"days_kept": kept} if kept else {})},
        )
        raise HTTPException(status_code=502, detail=NOT_EVERY_RECORDING_DELETED)
    await asyncio.to_thread(
        record_audit,
        "hearing.delete",
        actor_id=user.id,
        outcome=SUCCESS,
        object_type="hearing",
        object_id=hearing_id,
        detail=deleted.as_detail(),
    )
    return Response(status_code=204)


# --- the workspace: notes, My notes and Details answers kept with the hearing (part d) ---------------------------


async def _workspace_body(request: Request) -> WorkspaceSave:
    # The limit is read when the request comes (not when the module loads), so a test can lower it.
    return await read_json_body(
        request, WorkspaceSave, what="workspace", max_bytes=MAX_WORKSPACE_BYTES, too_large_code=WORKSPACE_TOO_LARGE
    )


def _aware(moment: datetime) -> datetime:
    # SQLite hands back naive datetimes (as ``get_live_draft`` copes with); the value is UTC either way.
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


@router.get(
    "/hearing-records/{hearing_id}/workspace",
    response_model=WorkspaceResponse,
    responses={404: {"description": "No workspace yet (code no_workspace), or the hearing is not the caller's."}},
)
def get_workspace(
    hearing_id: UUID,
    response: Response,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    _on: None = Depends(_hearing_records_on),
) -> WorkspaceResponse:
    """The hearing's notes, My notes and Details answers as last saved, with the revision a later save can name as its
    ``base_revision``. 404 ``no_workspace`` before the first save (as ``GET /live-draft`` answers "No draft found"); a
    workspace has no age limit. Needs the flag. Not audited as a view (as the live draft)."""
    response.headers["Cache-Control"] = NO_STORE
    with Session(get_engine()) as session:
        record = _own(session, hearing_id, user.id, jurisdiction, READ)
        workspace = hearings.get_workspace(session, record.id)
        if workspace is None:
            raise _coded(404, NO_WORKSPACE, "This hearing has no saved notes or answers yet.")
        return WorkspaceResponse(
            hearing_id=record.id,
            transcript=workspace.transcript,
            form_data=workspace.form_data,
            revision=workspace.revision,
            saved_at=_aware(workspace.updated_datetime),
        )


@router.put(
    "/hearing-records/{hearing_id}/workspace",
    response_model=WorkspaceSavedResponse,
    openapi_extra=body_openapi(WorkspaceSave),
    responses={
        409: {"description": "base_revision is not the stored revision (code workspace_changed, revision)."},
        413: {"description": "The body is over 8 MB (code workspace_too_large)."},
    },
)
def put_workspace(
    hearing_id: UUID,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    _on: None = Depends(_hearing_records_on),
    body: WorkspaceSave = Depends(_workspace_body),
) -> WorkspaceSavedResponse:
    """Create or replace the hearing's workspace (200 with the new ``revision``, 0 at the first save, and ``saved_at``). Without
    ``base_revision`` the last write wins, exactly as ``PUT /live-draft`` does (autosave is unchanged); with one, a
    stored revision that differs is 409 ``workspace_changed`` with the stored ``revision`` and nothing is written.
    The save is held back while a Legal Text Manager deletes a list item (the same lock as a live draft's), makes
    the hearing durable and counts as activity. The first save is audited (``hearing.edit`` kind
    ``workspace_created``), later ones are not. Nothing needs to be answered: an empty ``form_data`` with a
    transcript, or the reverse, is valid."""
    with Session(get_engine()) as session:
        record = _own(session, hearing_id, user.id, jurisdiction, WRITE)
        saved = hearings.save_workspace(
            session, record, user.id, jurisdiction.id, body.transcript, body.form_data, body.base_revision
        )
    if saved.status == "gone":
        raise HTTPException(status_code=404, detail=HEARING_NOT_FOUND)
    if saved.status == "conflict":
        raise HTTPException(
            status_code=409,
            detail={
                "code": WORKSPACE_CHANGED,
                "message": "This hearing was saved somewhere else since you opened it.",
                "revision": saved.revision,
            },
        )
    assert saved.revision is not None
    assert saved.saved_at is not None
    if saved.created:
        record_audit(
            "hearing.edit",
            actor_id=user.id,
            outcome=SUCCESS,
            object_type="hearing",
            object_id=hearing_id,
            detail={"kind": "workspace_created"},
        )
    return WorkspaceSavedResponse(revision=saved.revision, saved_at=_aware(saved.saved_at))


@router.delete("/hearing-records/{hearing_id}/workspace", status_code=204)
def delete_workspace(
    hearing_id: UUID,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
) -> Response:
    """The judge's own clear of the hearing's notes, My notes and answers (the web asks for a named confirm first).
    204 whether or not there was one (idempotent). Works whatever the flag says: a judge can always clear what is
    there. The hearing, its recordings and its dictations are not touched. A clear that deleted something is audited
    (``hearing.edit`` kind ``workspace_cleared``)."""
    with Session(get_engine()) as session:
        record = _own(session, hearing_id, user.id, jurisdiction, WRITE)
        cleared = hearings.delete_workspace(session, record.id)
    if cleared:
        record_audit(
            "hearing.edit",
            actor_id=user.id,
            outcome=SUCCESS,
            object_type="hearing",
            object_id=hearing_id,
            detail={"kind": "workspace_cleared"},
        )
    return Response(status_code=204)


# --- the hearing summary (DIAAT-549b part e, D29) --------------------------------------------------------------


class SummaryTemplate(BaseModel):
    id: UUID | None
    # None when the template has been deleted (the row still says which one it was started with).
    name: str | None


class SummaryRecording(BaseModel):
    state: Literal["none", "processing", "ready", "failed", "partial"]
    days: int
    days_complete: int
    days_failed: int
    days_processing: int
    failed_day_ids: list[UUID]
    # The rounded share of finished parts over the days still processing; None when there is none or it is not known.
    progress_percent: int | None
    duration_seconds: float | None
    # None until the count is known (a cold cache); never "0" for "not known".
    passages_to_check: int | None


class SummaryNotes(BaseModel):
    words: int
    sections: int


class SummaryDecision(BaseModel):
    state: Literal["none", "draft", "ready", "issued"]
    missing: int | None
    source: Literal["decision", "dictation"] | None
    # DIAAT-542: a version was issued, also after a reopen, so the delete confirm can say the issued decision goes too.
    has_issued_version: bool = False


class SummaryItem(BaseModel):
    id: UUID
    kind: Literal["hearing", "dictation"]
    case_reference: str | None
    created_at: str | None
    updated_at: str | None
    last_activity_at: str | None
    hearing_date: str | None
    template: SummaryTemplate | None
    recording: SummaryRecording
    notes: SummaryNotes | None
    decision: SummaryDecision
    dictation_ids: list[UUID]
    status: Literal["draft", "transcribing", "review", "drafting", "ready", "issued", "attention"]
    status_label: Literal[
        "Draft", "Transcribing", "Needs review", "Drafting decision", "Ready to issue", "Issued", "Needs attention"
    ]


class HearingSummaryResponse(BaseModel):
    items: list[SummaryItem]
    total: int
    limit: int
    offset: int


async def _announcements_on() -> bool:
    """Whether automated announcements are recognised (the flag ``transcript_announcements``): the passage count
    is made as the Transcript page makes it."""
    return await asyncio.to_thread(feature_flags.is_transcript_announcements_enabled)


@router.get(
    "/hearing-summary",
    response_model=HearingSummaryResponse,
    responses={422: {"description": "A query value is out of range, or created_from is after created_to."}},
)
def get_hearing_summary(
    response: Response,
    limit: int = Query(hearing_summary.DEFAULT_LIMIT, ge=1, le=hearing_summary.MAX_LIMIT),
    offset: int = Query(0, ge=0),
    kind: Literal["hearing", "dictation"] | None = None,
    q: str | None = Query(None, max_length=hearing_summary.MAX_QUERY_LENGTH),
    created_from: date | None = None,
    created_to: date | None = None,
    sort: Literal["activity", "created", "reference", "hearing_date"] = "activity",
    direction: Literal["asc", "desc"] = "desc",
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    announcements: bool = Depends(_announcements_on),
) -> HearingSummaryResponse:
    """One page of the caller's hearings and dictations in the jurisdiction they work in, as separate rows (D20: no merge
    by case number), each with its one status (``status``, ``status_label``), the passages to check, the decision state
    and its last activity. Only the caller's own rows, whatever role they hold (DIAAT-389). Filters: ``kind``, ``q`` (the
    case reference or a dictation's title, punctuation and case ignored), ``created_from`` and ``created_to`` (London
    dates, both inclusive); ``sort`` ``activity`` (default), ``created``, ``reference`` or ``hearing_date``, with
    ``direction``. Works whatever the flag ``hearing_records`` says. Dictation rows are left out while dictation is
    switched off (DIAAT-388). ``passages_to_check`` is ``null`` for a recording whose count is not known yet (the first
    reads work it out, a few at a time); that is never "Needs review". Not audited as a view (as the hearing list).
    In a jurisdiction without ``hearing_recordings`` the recording rows are left out: hearings that have a recording day
    and recording jobs from before hearings (BD-backend-17-gate-1)."""
    response.headers["Cache-Control"] = NO_STORE
    if created_from is not None and created_to is not None and created_from > created_to:
        raise HTTPException(status_code=422, detail="created_from must not be after created_to")
    query = hearing_summary.SummaryQuery(
        limit=limit,
        offset=offset,
        kind=kind,
        q=(q or "").strip() or None,
        created_from=created_from,
        created_to=created_to,
        sort=sort,
        direction=direction,
    )
    with Session(get_engine()) as session:
        page = hearing_summary.hearing_summary(
            session,
            user.id,
            jurisdiction.id,
            query,
            dictation_enabled=feature_flags.is_dictation_enabled(),
            recordings_enabled=_recordings_on(jurisdiction),
            announcements=announcements,
        )
    return HearingSummaryResponse(
        items=[SummaryItem.model_validate(asdict(item)) for item in page.items],
        total=page.total,
        limit=limit,
        offset=offset,
    )

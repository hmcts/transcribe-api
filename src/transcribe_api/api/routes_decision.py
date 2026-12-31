"""The judge's decision (DIAAT-547, DIAAT-562, DIAAT-539, DIAAT-540, DIAAT-541, D33, D10): ``/api/decisions``.

``POST /api/decisions/preview`` builds the decision document (``documents/decision_model.DecisionDocument``) from the
inputs the judge's page holds (the template and its version, the Details answers, the dictation by section, the notes)
**without storing anything and without failing on missing answers**: a required answer that is missing, an answer that
does not fit and a dictated box with no words come back as ``gaps`` and as markers in the document, under a ``DRAFT –
incomplete`` line. A complete draft prints exactly what the submission prints (the same ``box_text``). The stored
decision (``decision-5`` onward) uses the same engine (``documents/decision_preview.py``).

Under ``/api/decisions``, not ``/api/hearings/...``: the web's Caddy sends that to Next (spec 2.0.4 item 3). The body
is read as ``application/octet-stream`` or ``application/json`` (judge text must not travel as ``application/json``:
DIAAT-322, ``api/decision_common.read_body``). The gate order is the area's (decision_common): ``hearing.own``, then
the flag ``decision_tab`` (404 ``decision_tab_off``; this route stores nothing, so not ``require_decision_store``), then
the body. The answer is ``Cache-Control: no-store`` (it is the judge's case data), and nothing the judge wrote is logged
or audited: a preview writes no audit row.

Errors, as ``{"detail": {"code", "message", "problems"?}}``: 404 ``template_not_available`` (a template the judge cannot
choose, another jurisdiction's, or one with no file); 400 ``template_values_invalid`` (a tag that is not a field: a client
bug; a missing answer is not an error), 400 ``template_sections_changed`` and ``template_sections_mismatch`` (as the
submission route); 409 ``template_file_missing`` (the stored file cannot be read); 422 ``template_too_large_to_show``.

``POST /api/decisions/document`` (``decision-4``) takes the same body and answers the Word file, made from the decision
document's block contents (``documents/decision_docx``), for a hearing with no stored decision (``/hearing/current``).
It needs ``hearing.own`` (its one declared permission) **and** ``documents.export`` (``require_document_export``: the
permission matrix allows one declaration per route, and ``require_permission(*names)`` means any one of its names), is audited as ``decision.export`` (``incomplete`` only: no text, no name, no case reference), is made off the
event loop so a cancelled request leaves no file, and a render that fails is a 500 ``document_render_failed`` and no
file. An incomplete draft downloads with its markers and a ``DRAFT – incomplete`` first line (D10); a template too
large to show (422 on the preview) can still be downloaded.

The stored decision (``decision-5``, ``decision-5b``): ``GET`` and ``PUT /api/decisions/{hearing_id}``, ``GET
/{hearing_id}/document`` and ``POST /{hearing_id}/status``, all of the caller's own hearing in the active jurisdiction
(anything else is the same 404 ``hearing_not_found``, never 403, and a refusal is recorded as for the hearing records),
all behind ``decision_tab`` **and** ``hearing_records`` (``require_decision_store``: in production nothing is stored
until ``HEARING_RETENTION_AGREED``, D38). ``GET`` reads and never writes (DA-7): a hearing with no stored decision reads as
the live-derived document with ``state`` ``none``; ``PUT`` is the explicit, idempotent create (201 when it makes the row,
200 when it was there) and makes the hearing durable. ``POST /status`` ``{to, version}`` is the one server-side rule for
draft, ready, issued and reopen (``domain/decisions.set_status``). The rules and the refusals are in ``domain/decisions``.

The judge's edits (``decision-6``): ``PUT /{hearing_id}/blocks/{tag}`` ``{paragraphs, version}`` saves one box's words (the
first edit creates the stored decision; a save within 60 seconds of the last edit by the same person is the same version;
a stale ``version`` is 409 ``decision_changed`` with the current document) and ``DELETE /{hearing_id}/blocks/{tag}/edit``
(``?version=`` optional) makes the box follow its sources again. Both answer the document; neither writes an audit row, and
nothing the judge wrote is logged. The body is read as the others are (``application/octet-stream``).

The quotes (``decision-8``): ``POST /{hearing_id}/quotes`` ``{job_id, segment_id}`` (**ids only**: the server reads the passage
itself and keeps its corrected words as a snapshot; a repeat of a quoted passage is answered as it is) and ``DELETE
/{hearing_id}/quotes/{quote_id}``. Both answer the document; neither writes an audit row (D40), nothing the judge or the
speakers said is logged, and an issued decision refuses both (409 ``decision_issued``).

The versions (``decision-7``): ``GET /{hearing_id}/versions`` (newest first, 50 a page, ``?before=<number>&limit=``),
``GET /{hearing_id}/versions/{number}`` (a version as it was, read only, ``view`` set) and ``POST
/{hearing_id}/versions/{number}/restore`` ``{version}`` (puts back the version's text and answers, DIAAT-543 AC 5.1.3: the
answers in Details and the version's words in its boxes, never the notes; refused for an issued decision; a new version
and a ``decision.restore`` audit row). Only the owner reads them.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr
from sqlmodel import Session

from transcribe_api import jurisdiction_templates
from transcribe_api.api.decision_common import (
    DecisionRefusal,
    read_body,
    require_decision_store,
    require_decision_tab,
    require_document_export,
)
from transcribe_api.api.request_body import body_openapi
from transcribe_api.api.routes_dictation import _render_hearing_document_off_loop
from transcribe_api.documents import decision_docx, decision_preview
from transcribe_api.documents.content_lists import ContentList
from transcribe_api.documents.decision_model import DecisionDocument, DecisionInputs
from transcribe_api.documents.template_layout import LayoutTooLarge
from transcribe_api.documents.uploaded_templates import TemplateFileError, modernise
from transcribe_api.domain import decisions, hearings
from transcribe_api.domain.audit import DECISION_EXPORTED, audited
from transcribe_api.domain.auth.auth_models_dictation import AuthenticatedUser
from transcribe_api.domain.auth.dependencies_dictation import get_active_jurisdiction, require_permission
from transcribe_api.domain.jurisdictions import ActiveJurisdiction
from transcribe_api.domain.models_dictation import judge_display_name
from transcribe_api.runtime.db_connection import get_engine
from transcribe_api.runtime.security_events import READ, WRITE

router = APIRouter(prefix="/decisions", tags=["decisions"])

TEMPLATE_NOT_AVAILABLE = "template_not_available"
TEMPLATE_NOT_AVAILABLE_MESSAGE = "This template is not available in this jurisdiction."
TEMPLATE_FILE_MISSING = "template_file_missing"
TEMPLATE_TOO_LARGE_TO_SHOW = "template_too_large_to_show"
NO_STORE = "no-store"

logger = logging.getLogger(__name__)

DOCUMENT_RENDER_FAILED = "document_render_failed"
HEARING = "hearing"

_OWN_HEARINGS = require_permission("hearing.own")

# Where a decision's Word file is made, until it is read and deleted (the submission route's directory is its own).
_DECISION_DOCUMENTS_DIR = Path(tempfile.gettempdir()) / "decision_documents"


async def _preview_body(request: Request) -> DecisionInputs:
    return await read_body(request, DecisionInputs)


def _lists_for(jurisdiction: ActiveJurisdiction, fields: list[Any]) -> dict[str, ContentList]:
    """The jurisdiction's content lists, read only when the template has a question or box that reads one (as
    ``template_texts`` does): ``decisions.lists_for``, which the stored decision builds with too."""
    return decisions.lists_for(jurisdiction, fields)


@dataclass(frozen=True)
class _Loaded:
    document: DecisionDocument
    template_file: bytes
    case_reference: str | None


def _load(
    inputs: DecisionInputs, user: AuthenticatedUser, jurisdiction: ActiveJurisdiction, *, with_layout: bool = True
) -> _Loaded:
    """The document built from the inputs, in a worker thread (a database read, a Word file read and a fill), with the
    template file it was built from and the case reference (the first text answer)."""
    with Session(get_engine()) as session:
        template = jurisdiction_templates.template_version(
            session, jurisdiction.id, inputs.template_id, user.id, inputs.template_revision
        )
        if template is None or template.content is None:
            raise DecisionRefusal(404, TEMPLATE_NOT_AVAILABLE, TEMPLATE_NOT_AVAILABLE_MESSAGE)
        version_number = jurisdiction_templates.template_version_number(
            session, jurisdiction.id, template.id, template.revision
        )
    try:
        document = decision_preview.build_document(
            template,
            inputs,
            _lists_for(jurisdiction, template.fields),
            jurisdiction.current.shown_name,
            judge_display_name(user),
            version_number=version_number,
            with_layout=with_layout,
        )
    except decision_preview.InputsRefused as refused:
        raise DecisionRefusal(400, refused.code, refused.message, problems=refused.problems) from None
    except LayoutTooLarge:
        raise DecisionRefusal(
            422, TEMPLATE_TOO_LARGE_TO_SHOW, "This template is too large to show here. It can still be downloaded."
        ) from None
    except TemplateFileError:
        raise DecisionRefusal(409, TEMPLATE_FILE_MISSING, "The template file could not be read.") from None
    return _Loaded(
        document=document,
        template_file=template.content,
        case_reference=decision_docx.case_reference_of(modernise(template.fields), inputs.values),
    )


def _preview(inputs: DecisionInputs, user: AuthenticatedUser, jurisdiction: ActiveJurisdiction) -> DecisionDocument:
    return _load(inputs, user, jurisdiction).document


@router.post(
    "/preview",
    response_model=DecisionDocument,
    openapi_extra=body_openapi(DecisionInputs),
    responses={
        400: {"description": "template_values_invalid, template_sections_changed or template_sections_mismatch."},
        404: {"description": "decision_tab_off, or template_not_available."},
        409: {"description": "template_file_missing."},
        422: {"description": "The body is not valid, or template_too_large_to_show."},
    },
)
async def preview_decision(
    response: Response,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    _on: None = Depends(require_decision_tab),
    inputs: DecisionInputs = Depends(_preview_body),
) -> DecisionDocument:
    """The decision document from the template and the judge's inputs: stateless (``state`` ``none``, ``version`` null),
    built from the template version the hearing started with, never failing on missing answers (they are ``gaps``).
    Needs ``hearing.own`` and the flag ``decision_tab``."""
    response.headers["Cache-Control"] = NO_STORE
    return await asyncio.to_thread(_preview, inputs, user, jurisdiction)


@router.post(
    "/document",
    response_class=Response,
    openapi_extra=body_openapi(DecisionInputs),
    responses={
        200: {"description": "The Word file.", "content": {decision_docx.DOCX_MEDIA_TYPE: {}}},
        400: {"description": "template_values_invalid, template_sections_changed or template_sections_mismatch."},
        404: {"description": "decision_tab_off, or template_not_available."},
        409: {"description": "template_file_missing."},
        422: {"description": "The body is not valid."},
        500: {"description": "document_render_failed: no file is returned."},
    },
)
async def download_decision_document(
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    _may_export: AuthenticatedUser = Depends(require_document_export),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    _on: None = Depends(require_decision_tab),
    inputs: DecisionInputs = Depends(_preview_body),
) -> Response:
    """The decision as a Word file, from the same body as the preview and made from the same block contents, for a hearing
    with no stored decision (stateless: nothing is stored). Always available, complete or not (DIAAT-544 AC 6.1.1): an
    incomplete draft has its gap markers and a ``DRAFT – incomplete`` first line (D10). Named from the case reference
    (the first text answer). Needs ``hearing.own`` and ``documents.export``, and the flag ``decision_tab``. Audited as
    ``decision.export`` with whether it was incomplete and nothing else. A failed render is 500 and no file."""
    async with audited(DECISION_EXPORTED, actor_id=user.id, object_type=HEARING, object_id=None) as audit:
        loaded = await asyncio.to_thread(_load, inputs, user, jurisdiction, with_layout=False)
        audit.authorised()
        audit.detail["incomplete"] = loaded.document.incomplete
        body = await _render_to_bytes(loaded)
    name = decision_docx.decision_file_name(loaded.case_reference, loaded.document.incomplete)
    return Response(
        content=body,
        media_type=decision_docx.DOCX_MEDIA_TYPE,
        headers={"Cache-Control": NO_STORE, "Content-Disposition": decision_docx.content_disposition(name)},
    )


async def _render_to_bytes(loaded: _Loaded) -> bytes:
    """The file's bytes. The file is made off the event loop with the hand-off the submission route uses (a cancelled
    request leaves none), read, and always deleted: a half-made file of judge text is never left in the temp
    directory, and a render that fails is an error and no file (DIAAT-544 AC 6.1.4). Nothing the judge wrote is logged:
    only the kind of error."""
    path: Path | None = None
    try:
        path = await _render_hearing_document_off_loop(
            renderer=decision_docx.render_decision_docx,
            content=loaded.template_file,
            document=loaded.document,
            output_dir=_DECISION_DOCUMENTS_DIR,
        )
        return await asyncio.to_thread(path.read_bytes)
    except Exception as exc:
        logger.error("A decision document could not be made (%s).", type(exc).__name__)
        raise DecisionRefusal(500, DOCUMENT_RENDER_FAILED, "The document could not be made. Try again.") from None
    finally:
        if path is not None:
            path.unlink(missing_ok=True)


# --- the stored decision (decision-5, decision-5b) -------------------------------------------------------------------

HEARING_NOT_FOUND = "hearing_not_found"


class StatusRequest(BaseModel):
    """``POST /{hearing_id}/status``: the status to move to and the ``version`` of the decision the caller read (the
    concurrency token; a stale one is 409 ``decision_changed``). No text of the judge's is in it."""

    model_config = ConfigDict(extra="forbid")

    to: Literal["draft", "ready", "issued"]
    version: StrictInt


async def _status_body(request: Request) -> StatusRequest:
    return await read_body(request, StatusRequest)


class EditRequest(BaseModel):
    """``PUT /{hearing_id}/blocks/{tag}``: the box's paragraphs as plain text (never read as markup) and the ``version`` of
    the decision the caller read (null only while nothing is stored yet). The limits are checked by the domain
    (422 ``too_long``), not here, so the refusal has the area's code."""

    model_config = ConfigDict(extra="forbid")

    paragraphs: list[StrictStr]
    version: StrictInt | None = None


async def _edit_body(request: Request) -> EditRequest:
    return await read_body(request, EditRequest)


def _refusal(refused: decisions.Refused) -> DecisionRefusal:
    """The API's answer to a refusal of the decision domain: its ``gaps`` (a ``decision_not_ready``) and its current
    ``document`` (a ``decision_changed``) go in the detail beside the code and message."""
    extra: dict[str, Any] = {}
    if refused.gaps is not None:
        extra["gaps"] = [gap.model_dump(mode="json") for gap in refused.gaps]
    if refused.document is not None:
        extra["document"] = refused.document.model_dump(mode="json")
    return DecisionRefusal(refused.status, refused.code, refused.message, problems=refused.problems, extra=extra)


@contextmanager
def _answers() -> Iterator[None]:
    try:
        yield
    except decisions.Refused as refused:
        raise _refusal(refused) from None


def _own(
    session: Session, hearing_id: UUID, user: AuthenticatedUser, jurisdiction: ActiveJurisdiction, action: str
) -> hearings.HearingRecord:
    """The caller's hearing in the active jurisdiction, or the 404 of an unknown one. Someone else's, a job from before
    owners and another jurisdiction's are refused the same way and recorded (``own_hearing_recorded``: R3, DIAAT-334).
    A job from before hearings (no ``hearing`` row) resolves too; it has no template, so it has no decision (409
    ``no_template``) and is not stored here."""
    record = hearings.own_hearing_recorded(session, hearing_id, user.id, jurisdiction.id, action)
    if record is None:
        raise DecisionRefusal(404, HEARING_NOT_FOUND, "Hearing not found")
    return record


def _read(hearing_id: UUID, user: AuthenticatedUser, jurisdiction: ActiveJurisdiction) -> DecisionDocument:
    with Session(get_engine()) as session, _answers():
        record = _own(session, hearing_id, user, jurisdiction, READ)
        return decisions.read_decision(session, record, user, jurisdiction)


def _create(
    hearing_id: UUID, user: AuthenticatedUser, jurisdiction: ActiveJurisdiction
) -> tuple[DecisionDocument, bool]:
    with Session(get_engine()) as session, _answers():
        record = _own(session, hearing_id, user, jurisdiction, WRITE)
        return decisions.start_decision(session, record, user, jurisdiction)


def _change_status(
    hearing_id: UUID, user: AuthenticatedUser, jurisdiction: ActiveJurisdiction, body: StatusRequest
) -> DecisionDocument:
    with Session(get_engine()) as session, _answers():
        record = _own(session, hearing_id, user, jurisdiction, WRITE)
        change = decisions.set_status(session, record, user, jurisdiction, body.to, body.version)
    decisions.audit_status(user, hearing_id, change)
    return change.document


@router.get(
    "/{hearing_id}",
    response_model=DecisionDocument,
    responses={
        404: {"description": "decision_tab_off, or hearing_not_found, or template_not_available."},
        409: {"description": "no_template, or template_file_missing."},
        422: {"description": "template_too_large_to_show or notes_too_long."},
    },
)
def get_decision(
    hearing_id: UUID,
    response: Response,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    _on: None = Depends(require_decision_store),
) -> DecisionDocument:
    """The hearing's decision as the page draws it, and nothing written (DA-7). With no stored decision it is the
    live-derived document of the hearing's template, ``state`` ``none`` and ``version`` null; stored and not issued, it is
    built from the hearing's data with the stored edits and quotes under the template version it started with, with the
    effective state (``ready`` only while nothing has changed since it was marked); issued, it is its locked snapshot.
    Needs ``hearing.own``, ``decision_tab`` and ``hearing_records``."""
    response.headers["Cache-Control"] = NO_STORE
    return _read(hearing_id, user, jurisdiction)


@router.put(
    "/{hearing_id}",
    response_model=DecisionDocument,
    status_code=200,
    responses={
        201: {"description": "The decision was started now."},
        404: {"description": "decision_tab_off, or hearing_not_found, or template_not_available."},
        409: {"description": "no_template: a hearing with no template has no decision."},
    },
)
def start_decision(
    hearing_id: UUID,
    response: Response,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    _on: None = Depends(require_decision_store),
) -> DecisionDocument:
    """Start the hearing's decision from the live document: idempotent (201 when it makes the row, version 1, 200 when
    there already was one), an explicit action and never a side effect of a read. Needs a template (409 ``no_template``).
    The first one makes the hearing durable (deleting its last recording day then never deletes the decision). Not audited."""
    response.headers["Cache-Control"] = NO_STORE
    document, created = _create(hearing_id, user, jurisdiction)
    if created:
        response.status_code = 201
    return document


@router.post(
    "/{hearing_id}/status",
    response_model=DecisionDocument,
    openapi_extra=body_openapi(StatusRequest),
    responses={
        404: {"description": "decision_tab_off, hearing_not_found, no_decision or template_not_available."},
        409: {
            "description": "decision_changed (with the current document), decision_not_ready (with the gaps), "
            "decision_issued or template_file_missing."
        },
    },
)
def set_decision_status(
    hearing_id: UUID,
    response: Response,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    _on: None = Depends(require_decision_store),
    body: StatusRequest = Depends(_status_body),
) -> DecisionDocument:
    """Move the decision to ``draft``, ``ready`` or ``issued`` by the one server-side rule (``decisions.set_status``): ready
    needs no gaps, issued needs ready (and the template file still retrievable) and locks the version, draft from issued
    is the reopen (a new version; the issued one is kept). ``version`` is the one the caller read. Ready, issue and reopen
    write one audit row each (ids, states and counts only)."""
    response.headers["Cache-Control"] = NO_STORE
    return _change_status(hearing_id, user, jurisdiction, body)


def _save_edit(
    hearing_id: UUID, tag: str, user: AuthenticatedUser, jurisdiction: ActiveJurisdiction, body: EditRequest
) -> DecisionDocument:
    with Session(get_engine()) as session, _answers():
        record = _own(session, hearing_id, user, jurisdiction, WRITE)
        return decisions.save_edit(session, record, user, jurisdiction, tag, body.paragraphs, body.version).document


def _reset_edit(
    hearing_id: UUID, tag: str, user: AuthenticatedUser, jurisdiction: ActiveJurisdiction, version: int | None
) -> DecisionDocument:
    with Session(get_engine()) as session, _answers():
        record = _own(session, hearing_id, user, jurisdiction, WRITE)
        return decisions.reset_edit(session, record, user, jurisdiction, tag, version).document


_EDIT_RESPONSES: dict[int | str, dict[str, Any]] = {
    404: {"description": "decision_tab_off, hearing_not_found, no_decision or template_not_available."},
    409: {
        "description": "decision_changed (with the current document), decision_issued, not_editable, no_template or "
        "template_file_missing."
    },
}


@router.put(
    "/{hearing_id}/blocks/{tag}",
    response_model=DecisionDocument,
    openapi_extra=body_openapi(EditRequest),
    responses={**_EDIT_RESPONSES, 422: {"description": "The body is not valid, too_long or invalid_text."}},
)
def save_block_edit(
    hearing_id: UUID,
    tag: str,
    response: Response,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    _on: None = Depends(require_decision_store),
    body: EditRequest = Depends(_edit_body),
) -> DecisionDocument:
    """Save one box's paragraphs (``decisions.save_edit``): paragraphs the judge did not change keep their formatting, a
    changed one becomes plain text, and every save is a version (saves by the same person within 60 seconds are one).
    ``version`` is the one the caller read; a stale one is 409 ``decision_changed`` with the current document. The first
    edit of a hearing starts its stored decision (``version`` null). Answers the document. Needs ``hearing.own``,
    ``decision_tab`` and ``hearing_records``."""
    response.headers["Cache-Control"] = NO_STORE
    return _save_edit(hearing_id, tag, user, jurisdiction, body)


@router.delete(
    "/{hearing_id}/blocks/{tag}/edit",
    response_model=DecisionDocument,
    responses=_EDIT_RESPONSES,
)
def reset_block_edit(
    hearing_id: UUID,
    tag: str,
    response: Response,
    version: int | None = Query(default=None, ge=1, description="The version the caller read (checked when sent)."),
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    _on: None = Depends(require_decision_store),
) -> DecisionDocument:
    """Remove a box's edit so it follows its sources again (``decisions.reset_edit``); a version "Reset “<label>” to the
    filled-in text". Answers the document. Needs ``hearing.own``, ``decision_tab`` and ``hearing_records``."""
    response.headers["Cache-Control"] = NO_STORE
    return _reset_edit(hearing_id, tag, user, jurisdiction, version)


class QuoteRequest(BaseModel):
    """``POST /{hearing_id}/quotes``: which passage, by ids alone. The words, the speaker and the time are read by the server
    (DA-15), so a body that carries any of them is refused (422) rather than believed."""

    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    segment_id: StrictStr = Field(min_length=1, max_length=200)


async def _quote_body(request: Request) -> QuoteRequest:
    return await read_body(request, QuoteRequest)


def _add_quote(
    hearing_id: UUID, user: AuthenticatedUser, jurisdiction: ActiveJurisdiction, body: QuoteRequest
) -> DecisionDocument:
    with Session(get_engine()) as session, _answers():
        record = _own(session, hearing_id, user, jurisdiction, WRITE)
        return decisions.add_quote(session, record, user, jurisdiction, body.job_id, body.segment_id).document


def _remove_quote(
    hearing_id: UUID, quote_id: str, user: AuthenticatedUser, jurisdiction: ActiveJurisdiction
) -> DecisionDocument:
    with Session(get_engine()) as session, _answers():
        record = _own(session, hearing_id, user, jurisdiction, WRITE)
        return decisions.remove_quote(session, record, user, jurisdiction, quote_id).document


_QUOTE_RESPONSES: dict[int | str, dict[str, Any]] = {
    404: {
        "description": "decision_tab_off, hearing_not_found, job_not_found, segment_not_found, quote_not_found or "
        "template_not_available."
    },
    409: {
        "description": "decision_issued, no_quote_target, decision_changed (with the current document), no_template or "
        "template_file_missing."
    },
}


@router.post(
    "/{hearing_id}/quotes",
    response_model=DecisionDocument,
    openapi_extra=body_openapi(QuoteRequest),
    responses={**_QUOTE_RESPONSES, 422: {"description": "The body is not valid, or not_speech (an announcement)."}},
)
def add_decision_quote(
    hearing_id: UUID,
    response: Response,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    _on: None = Depends(require_decision_store),
    body: QuoteRequest = Depends(_quote_body),
) -> DecisionDocument:
    """Quote a passage of one of the hearing's recordings (``decisions.add_quote``): ``{job_id, segment_id}`` only. The words
    kept are the passage's corrected words now; they go under the template's ``Evidence`` box, else its first dictated box.
    A passage already quoted is not quoted twice. The first quote of a hearing starts its stored decision. Answers the
    document. Needs ``hearing.own``, ``decision_tab`` and ``hearing_records``."""
    response.headers["Cache-Control"] = NO_STORE
    return _add_quote(hearing_id, user, jurisdiction, body)


@router.delete(
    "/{hearing_id}/quotes/{quote_id}",
    response_model=DecisionDocument,
    responses=_QUOTE_RESPONSES,
)
def remove_decision_quote(
    hearing_id: UUID,
    quote_id: str,
    response: Response,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    _on: None = Depends(require_decision_store),
) -> DecisionDocument:
    """Take a quote out of the decision (``decisions.remove_quote``); its paragraph goes with it. Answers the document. Needs
    ``hearing.own``, ``decision_tab`` and ``hearing_records``."""
    response.headers["Cache-Control"] = NO_STORE
    return _remove_quote(hearing_id, quote_id, user, jurisdiction)


class VersionOut(BaseModel):
    """One line of the version list. ``who`` is named as the recording history names the author; ``summary`` is plain-words
    lines that hold no judge-written text, only labels and speaker names (a quote's line names its speaker)."""

    number: int
    created_at: str
    who: str
    summary: list[str]
    current: bool
    locked: bool


class VersionPageOut(BaseModel):
    """A page of versions, newest first. ``next_before`` is the ``before`` for the next (older) page, null on the last."""

    versions: list[VersionOut]
    next_before: int | None = None


class RestoreRequest(BaseModel):
    """``POST /{hearing_id}/versions/{number}/restore``: the ``version`` of the decision the caller read (the concurrency
    token, as everywhere; a stale or missing one is 409 ``decision_changed``). Nothing else: what is put back is the old
    version's, and no text of the judge's travels."""

    model_config = ConfigDict(extra="forbid")

    version: StrictInt | None = None


async def _restore_body(request: Request) -> RestoreRequest:
    return await read_body(request, RestoreRequest)


def _list_versions(
    hearing_id: UUID, user: AuthenticatedUser, jurisdiction: ActiveJurisdiction, before: int | None, limit: int
) -> VersionPageOut:
    with Session(get_engine()) as session, _answers():
        record = _own(session, hearing_id, user, jurisdiction, READ)
        page = decisions.list_versions(session, record, user, before=before, limit=limit)
    return VersionPageOut(
        versions=[
            VersionOut(
                number=item.number,
                created_at=item.created_at.isoformat(),
                who=item.who,
                summary=item.summary,
                current=item.current,
                locked=item.locked,
            )
            for item in page.versions
        ],
        next_before=page.next_before,
    )


def _view_version(
    hearing_id: UUID, number: int, user: AuthenticatedUser, jurisdiction: ActiveJurisdiction
) -> DecisionDocument:
    with Session(get_engine()) as session, _answers():
        record = _own(session, hearing_id, user, jurisdiction, READ)
        return decisions.version_document(session, record, number)


class RestoredDocument(DecisionDocument):
    """The decision after a restore, and the Details answers the restore changed (tag to answer, ``null``: cleared), so the
    page shows them in Details without reading the hearing again (DIAAT-543 AC 5.1.3)."""

    restored_answers: dict[str, Any] = Field(default_factory=dict)


def _restore(
    hearing_id: UUID, number: int, user: AuthenticatedUser, jurisdiction: ActiveJurisdiction, body: RestoreRequest
) -> RestoredDocument:
    with Session(get_engine()) as session, _answers():
        record = _own(session, hearing_id, user, jurisdiction, WRITE)
        change = decisions.restore_version(session, record, user, jurisdiction, number, body.version)
    decisions.audit_restore(user, hearing_id, change)
    return RestoredDocument(**change.document.model_dump(), restored_answers=change.answers)


@router.get(
    "/{hearing_id}/versions",
    response_model=VersionPageOut,
    responses={404: {"description": "decision_tab_off, hearing_not_found or no_decision."}},
)
def list_decision_versions(
    hearing_id: UUID,
    response: Response,
    before: int | None = Query(default=None, ge=1, description="A version number: the page holds the lower ones."),
    limit: int = Query(default=decisions.VERSIONS_PAGE_SIZE, ge=1, description="At most 50 are ever returned."),
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    _on: None = Depends(require_decision_store),
) -> VersionPageOut:
    """The decision's versions, newest first, 50 to a page: ``number``, ``created_at``, ``who``, the plain-words
    ``summary`` lines, ``current`` (the newest) and ``locked`` (issued). ``next_before`` is the ``before`` of the next page.
    Reads no snapshot and writes nothing. Needs ``hearing.own``, ``decision_tab`` and ``hearing_records``."""
    response.headers["Cache-Control"] = NO_STORE
    return _list_versions(hearing_id, user, jurisdiction, before, limit)


@router.get(
    "/{hearing_id}/versions/{number}",
    response_model=DecisionDocument,
    responses={404: {"description": "decision_tab_off, hearing_not_found, no_decision or version_not_found."}},
)
def view_decision_version(
    hearing_id: UUID,
    number: int,
    response: Response,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    _on: None = Depends(require_decision_store),
) -> DecisionDocument:
    """A version as it was, read only: the document its snapshot holds, with the layout of the template it was pinned to
    (``decisions.version_document``). ``state`` is ``issued`` for a locked version, else ``draft``; ``view`` is ``{version,
    current}``; no box is editable. Reads nothing of the hearing's live data and writes nothing."""
    response.headers["Cache-Control"] = NO_STORE
    return _view_version(hearing_id, number, user, jurisdiction)


@router.post(
    "/{hearing_id}/versions/{number}/restore",
    response_model=RestoredDocument,
    openapi_extra=body_openapi(RestoreRequest),
    responses={
        404: {
            "description": "decision_tab_off, hearing_not_found, no_decision, version_not_found or template_not_available."
        },
        409: {"description": "decision_changed (with the current document), decision_issued or template_file_missing."},
    },
)
def restore_decision_version(
    hearing_id: UUID,
    number: int,
    response: Response,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    _on: None = Depends(require_decision_store),
    body: RestoreRequest = Depends(_restore_body),
) -> RestoredDocument:
    """Put version ``number``'s text and answers back as a new version (``decisions.restore_version``, DIAAT-543 AC 5.1.3):
    the answers in Details as they were, and the version's words in its boxes; the notes are not changed, and the
    hearing's current template is kept. ``version`` is the one the caller read. Refused for an issued decision (409
    ``decision_issued``: make a new version first). Answers the document and the answers it changed
    (``restored_answers``); writes one ``decision.restore`` audit row (the two version numbers, nothing else)."""
    response.headers["Cache-Control"] = NO_STORE
    return _restore(hearing_id, number, user, jurisdiction, body)


class CreatedVersionDocument(DecisionDocument):
    """The decision after "Create version": ``version_number`` is the version now kept, ``created`` whether this request
    kept it (false: nothing had changed since that version, so nothing was written)."""

    version_number: int
    created: bool


def _create_version(
    hearing_id: UUID, user: AuthenticatedUser, jurisdiction: ActiveJurisdiction
) -> CreatedVersionDocument:
    with Session(get_engine()) as session, _answers():
        record = _own(session, hearing_id, user, jurisdiction, WRITE)
        made = decisions.create_version(session, record, user, jurisdiction)
    return CreatedVersionDocument(**made.document.model_dump(), version_number=made.number, created=made.created)


@router.post(
    "/{hearing_id}/versions",
    response_model=CreatedVersionDocument,
    responses={404: {"description": "decision_tab_off or hearing_not_found."}, 409: {"description": "no_template."}},
)
def create_decision_version(
    hearing_id: UUID,
    response: Response,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    _on: None = Depends(require_decision_store),
) -> CreatedVersionDocument:
    """ "Create version" (``decisions.create_version``): the working version is kept as it is, and later saves go into a new
    one. Saving never makes a version by itself. With nothing stored, the decision is started (version 1). Answers the
    decision, the kept version's number and whether this request kept it. No body: nothing of the judge's travels."""
    response.headers["Cache-Control"] = NO_STORE
    return _create_version(hearing_id, user, jurisdiction)


def _file_source(hearing_id: UUID, user: AuthenticatedUser, jurisdiction: ActiveJurisdiction) -> decisions.FileSource:
    with Session(get_engine()) as session, _answers():
        record = _own(session, hearing_id, user, jurisdiction, READ)
        return decisions.file_source(session, record, user, jurisdiction)


@router.get(
    "/{hearing_id}/document",
    response_class=Response,
    responses={
        200: {"description": "The Word file.", "content": {decision_docx.DOCX_MEDIA_TYPE: {}}},
        404: {"description": "decision_tab_off, hearing_not_found or template_not_available."},
        409: {"description": "no_template or template_file_missing."},
        500: {"description": "document_render_failed: no file is returned."},
    },
)
async def download_stored_decision(
    hearing_id: UUID,
    user: AuthenticatedUser = Depends(_OWN_HEARINGS),
    _may_export: AuthenticatedUser = Depends(require_document_export),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
    _on: None = Depends(require_decision_store),
) -> Response:
    """The hearing's decision as a Word file, from the stored decision's contents (an issued one from its locked snapshot
    and the template file it was issued with) or, with none stored, from the live-derived document. Always available,
    complete or not; named from the hearing's case reference. Needs ``hearing.own`` and ``documents.export``, ``decision_tab``
    and ``hearing_records``. Audited as ``decision.export`` on the hearing with whether it was incomplete and the decision's
    version: nothing else. A failed render is 500 and no file."""
    async with audited(DECISION_EXPORTED, actor_id=user.id, object_type=HEARING, object_id=hearing_id) as audit:
        source = await asyncio.to_thread(_file_source, hearing_id, user, jurisdiction)
        audit.authorised()
        audit.detail["incomplete"] = source.document.incomplete
        audit.detail["version"] = source.document.version
        body = await _render_to_bytes(
            _Loaded(document=source.document, template_file=source.template_file, case_reference=source.case_reference)
        )
    name = decision_docx.decision_file_name(source.case_reference, source.document.incomplete)
    return Response(
        content=body,
        media_type=decision_docx.DOCX_MEDIA_TYPE,
        headers={"Cache-Control": NO_STORE, "Content-Disposition": decision_docx.content_disposition(name)},
    )

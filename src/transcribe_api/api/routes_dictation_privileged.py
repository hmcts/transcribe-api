"""Admin API routes: legal wording and jurisdictions (settings, wording).

Every route declares the permission it needs (DIAAT-376, domain/auth/authorisation.py,
docs/authz-permissions.md). ``/admin/transcriptions*`` (any user's dictation records, for a
SystemAdministrator), the user role and delete endpoints, the old-shape user list and the
jurisdiction members endpoints are gone (DIAAT-389, DIAAT-373): users and their roles are
``role_assignment`` rows, managed in api/routes_admin_users.py.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse
from pydantic import BaseModel, StringConstraints, ValidationError
from pydantic import Field as PydanticField
from sqlmodel import Session, select
from starlette.background import BackgroundTask

from transcribe_api import jurisdiction_templates, jurisdictions_admin, setting_history
from transcribe_api.api.document_content_models import (
    AdminDocumentContentResponse,
    AnonymityStatusPayload,
    HearingTypePayload,
    JurisdictionRef,
    LegalFrameworkPayload,
)
from transcribe_api.api.routes_jurisdictions import (
    AvailableTemplate,
    JurisdictionWording,
    WordingUpdate,
    template_forms,
)
from transcribe_api.documents import content_lists
from transcribe_api.documents.content_loader import (
    has_legal_wording,
    read_document_content_versioned,
    save_document_content,
    save_document_content_if_unchanged,
)
from transcribe_api.documents.uploaded_templates import MAX_TEMPLATE_BYTES, TemplateField
from transcribe_api.domain import content_list_locks
from transcribe_api.domain.audit import record_audit
from transcribe_api.domain.auth import context as auth_context
from transcribe_api.domain.auth.authorisation import (
    assert_jurisdiction_in_scope,
    ensure_permission,
    has_permission,
    jurisdiction_scope,
)
from transcribe_api.domain.auth.dependencies_dictation import (
    get_active_jurisdiction,
    require_permission,
)
from transcribe_api.domain.auth.permissions import assignable_roles
from transcribe_api.domain.jurisdictions import (
    STAGE_DRAFT,
    STAGE_LIVE,
    TEMPLATE_IAC_DECISION,
    WORDING_KEYS,
    ActiveJurisdiction,
)
from transcribe_api.domain.models_dictation import LIVE_DRAFT_MAX_AGE, Jurisdiction, JurisdictionTemplate
from transcribe_api.runtime.db_connection import get_engine
from transcribe_api.runtime.log_sanitization import sanitize_for_log

if TYPE_CHECKING:
    from transcribe_api.domain.models_dictation import User

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])


class AdminUserResponse(BaseModel):
    email: str
    # The stored role the caller acts as; null for a SystemAdministrator with no context.
    role: str | None
    user_id: str


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# When the wording a request read was last saved, so its write can check nobody has
# saved since (two editors at once would otherwise lose one's change).
_UNREAD = object()
_content_read_at: ContextVar[Any] = ContextVar("content_read_at", default=_UNREAD)


def _read_content(jurisdiction_id: UUID) -> dict[str, Any]:
    """A copy of the jurisdiction's legal wording, for the route to change and write."""
    try:
        data, saved_at = read_document_content_versioned(jurisdiction_id)
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Unable to load document content") from exc
    _content_read_at.set(saved_at)
    return data


def _write_content(data: dict[str, Any], jurisdiction_id: UUID) -> None:
    """Write what the route changed: 409 if someone saved the wording since it was read."""
    saved_at = _content_read_at.get()
    try:
        if saved_at is _UNREAD:
            save_document_content(jurisdiction_id, data)
            return
        written = save_document_content_if_unchanged(jurisdiction_id, data, saved_at)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Unable to persist document content: {exc}") from exc
    if not written:
        raise HTTPException(
            status_code=409,
            detail="Someone else changed this wording at the same time. Reload the page and make your change again.",
        )
    _content_read_at.set(_UNREAD)


def _frameworks_needed(
    jurisdiction_id: UUID, list_id: str = content_lists.LEGAL_FRAMEWORKS
) -> jurisdiction_templates.FrameworksNeeded:
    """What keeps the jurisdiction's last legal framework (DIAAT-415), or the last item
    of another list templates choose from."""
    with Session(get_engine()) as session:
        return jurisdiction_templates.frameworks_needed(session, jurisdiction_id, list_id)


def _items_chosen(jurisdiction_id: UUID, list_id: str) -> set[str]:
    with Session(get_engine()) as session:
        return jurisdiction_templates.items_chosen_in_drafts(session, jurisdiction_id, list_id)


def _refuse_if_chosen(jurisdiction_id: UUID, list_id: str, item_id: str, instead: str = "") -> None:
    """409 while a judge's unfinished decision chose the item: its document could not be
    made without it."""
    if item_id in _items_chosen(jurisdiction_id, list_id):
        hours = int(LIVE_DRAFT_MAX_AGE.total_seconds() // 3600)
        raise HTTPException(
            status_code=409,
            detail=(
                "A judge's unfinished decision has chosen this item, so it cannot be deleted yet. "
                f"{instead}It can be deleted once that decision is submitted or discarded, or after {hours} hours."
            ),
        )


def _last_framework_kept(
    needed: jurisdiction_templates.FrameworksNeeded,
    last: str = "This is the last legal framework.",
    question: str = "its Legal issues question",
) -> str:
    """Why the last legal framework (or the last item of a content list judges can
    choose) cannot go yet, and what lets it go."""
    reasons = [last]
    if needed.templates:
        names = ", ".join(f"“{name}”" for name in needed.templates)
        reasons.append(
            f"Judges must choose one in {names}: make {question} optional, or take it back to draft, first."
        )
    if needed.drafts:
        names = ", ".join(f"“{name}”" for name in needed.drafts)
        hours = int(LIVE_DRAFT_MAX_AGE.total_seconds() // 3600)
        reasons.append(
            f"A judge's unfinished decision made from {names} must have one chosen: it can be "
            f"deleted once that decision is submitted or discarded, or after {hours} hours."
        )
    return " ".join(reasons)


def _log_admin_content_change(*, admin_id: str, action: str, item_id: str) -> None:
    logger.info(
        "Admin admin_id=%s %s '%s'",
        sanitize_for_log(admin_id),
        action,
        sanitize_for_log(item_id),
    )


def _record_content_change(scope: LegalWordingScope, action: str, item_id: str) -> None:
    """Log and audit a legal wording change: which jurisdiction, what kind of change and
    which item, never the wording."""
    _log_admin_content_change(admin_id=str(scope.user.id), action=action, item_id=item_id)
    record_audit(
        "jurisdiction.edit",
        actor_id=scope.user.id,
        outcome="success",
        object_type="jurisdiction",
        detail={"code": scope.jurisdiction.code, "fields": ["legal_wording"], "change": action, "item": item_id},
    )


# ---------------------------------------------------------------------------
# Admin identity
# ---------------------------------------------------------------------------


@router.get("/me", response_model=AdminUserResponse)
async def admin_me(
    admin_user: User = Depends(require_permission("admin.access")),
) -> AdminUserResponse:
    """The admin landing page's identity check: who the caller is and the role they are acting
    as. Needs ``admin.access`` (LegalTextManager, JurisdictionAdministrator,
    JurisdictionSuperAdministrator in their context; SystemAdministrator for the system pages).
    ``role`` is the role of the caller's own context."""
    ctx = auth_context.context_of(admin_user)
    return AdminUserResponse(
        email=admin_user.email,
        role=ctx.role if ctx else None,
        user_id=str(admin_user.id),
    )


class RolesResponse(BaseModel):
    roles: list[str]


@router.get("/roles", response_model=RolesResponse)
async def get_admin_roles(
    admin_user: User = Depends(
        require_permission("users.manage", "jurisdiction_admin.assign", "jurisdiction_super_admin.assign")
    ),
) -> RolesResponse:
    """The roles the caller may assign (DIAAT-374: ``{"roles": [...]}``, which is what the Users
    tab reads), by the assignment rules for the role they act in (DIAAT-406): a
    JurisdictionAdministrator Judge and LegalTextManager; a JurisdictionSuperAdministrator
    JurisdictionAdministrator; acting as SystemAdministrator JurisdictionSuperAdministrator. Never
    SystemAdministrator, which nobody can grant."""
    ctx = auth_context.context_of(admin_user)
    return RolesResponse(roles=assignable_roles(ctx.role if ctx else None, auth_context.sysadmin_of(admin_user)))


# ---------------------------------------------------------------------------
# Legal wording access (DIAAT-342, DIAAT-376)
#
# The routes below edit the legal wording (hearing types, legal frameworks, anonymity
# text) of ONE jurisdiction: the one the request works in (the token's context, as for every
# route). Who may: whoever holds ``legal_text.manage`` in it, which is the LegalTextManager
# acting in that jurisdiction (DIAAT-373, DIAAT-406: no administrator edits legal text, and a
# SystemAdministrator reads no jurisdiction's material). Every jurisdiction has legal
# frameworks to edit, for its uploaded templates' legal issues questions and legal
# framework boxes (DIAAT-415). Hearing types and anonymity text are the IAC decision
# template's alone: a jurisdiction without it cannot change them (404, as for its judges).
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LegalWordingScope:
    """Who is editing which jurisdiction's legal wording."""

    user: User
    jurisdiction: ActiveJurisdiction


def _legal_wording_scope(
    response: Response,
    current_user: User = Depends(require_permission("legal_text.manage")),
    jurisdiction: ActiveJurisdiction = Depends(get_active_jurisdiction),
) -> LegalWordingScope:
    response.headers["Cache-Control"] = "no-store"
    return LegalWordingScope(user=current_user, jurisdiction=jurisdiction)


def _decision_wording_scope(scope: LegalWordingScope = Depends(_legal_wording_scope)) -> LegalWordingScope:
    if not _uses_decision_template(scope.jurisdiction):
        raise HTTPException(status_code=404, detail="Not available in this jurisdiction")
    return scope


def _uses_decision_template(jurisdiction: ActiveJurisdiction) -> bool:
    return jurisdiction.settings.template == TEMPLATE_IAC_DECISION


def _wording_change(scope: LegalWordingScope = Depends(_legal_wording_scope)) -> Iterator[LegalWordingScope]:
    """A change to the legal wording: template saves wait until it is written, so neither
    takes away what the other has just checked is there."""
    with content_list_locks.lists_held(scope.jurisdiction.id):
        yield scope


def _decision_wording_change(
    scope: LegalWordingScope = Depends(_decision_wording_scope),
) -> Iterator[LegalWordingScope]:
    with content_list_locks.lists_held(scope.jurisdiction.id):
        yield scope


_LEGAL_WORDING_READ = _legal_wording_scope
_FRAMEWORKS_WRITE = _wording_change
_DECISION_WORDING_WRITE = _decision_wording_change


# ---------------------------------------------------------------------------
# Read all
# ---------------------------------------------------------------------------


@router.get("/document-content", response_model=AdminDocumentContentResponse)
async def get_document_content(
    scope: LegalWordingScope = Depends(_LEGAL_WORDING_READ),
) -> AdminDocumentContentResponse:
    """Return the legal wording of the jurisdiction the admin is working in (and only
    that one), with ``has_legal_wording``, which jurisdiction it is and whether it uses
    the decision template (without it, only its legal frameworks are used)."""
    data = _read_content(scope.jurisdiction.id)
    return AdminDocumentContentResponse(
        hearing_types=data.get("hearing_types", []),
        legal_frameworks=data.get("legal_frameworks", []),
        anonymity=data.get("anonymity", {}),
        has_legal_wording=has_legal_wording(data),
        jurisdiction=JurisdictionRef(code=scope.jurisdiction.code, name=scope.jurisdiction.current.name),
        decision_template=_uses_decision_template(scope.jurisdiction),
    )


# ---------------------------------------------------------------------------
# Hearing types
# ---------------------------------------------------------------------------


@router.put("/document-content/hearing-types/{item_id}")
async def update_hearing_type(
    item_id: str,
    payload: HearingTypePayload,
    scope: LegalWordingScope = Depends(_DECISION_WORDING_WRITE),
) -> dict[str, Any]:
    """Update an existing hearing type by ID."""
    data = _read_content(scope.jurisdiction.id)
    items: list[dict] = data.get("hearing_types", [])
    for i, item in enumerate(items):
        if item.get("id") == item_id:
            items[i] = payload.model_dump()
            _write_content(data, scope.jurisdiction.id)
            _record_content_change(scope, "updated hearing type", item_id)
            return items[i]
    raise HTTPException(status_code=404, detail=f"Hearing type '{item_id}' not found")


@router.post("/document-content/hearing-types", status_code=201)
async def create_hearing_type(
    payload: HearingTypePayload,
    scope: LegalWordingScope = Depends(_DECISION_WORDING_WRITE),
) -> dict[str, Any]:
    """Create a new hearing type."""
    data = _read_content(scope.jurisdiction.id)
    items: list[dict] = data.setdefault("hearing_types", [])
    if any(item.get("id") == payload.id for item in items):
        raise HTTPException(status_code=409, detail=f"Hearing type with id '{payload.id}' already exists")
    new_item = payload.model_dump()
    items.append(new_item)
    _write_content(data, scope.jurisdiction.id)
    _record_content_change(scope, "created hearing type", payload.id)
    return new_item


@router.delete("/document-content/hearing-types/{item_id}", status_code=204)
async def delete_hearing_type(
    item_id: str,
    scope: LegalWordingScope = Depends(_DECISION_WORDING_WRITE),
) -> None:
    """Delete a hearing type by ID."""
    data = _read_content(scope.jurisdiction.id)
    items: list[dict] = data.get("hearing_types", [])
    original_len = len(items)
    data["hearing_types"] = [item for item in items if item.get("id") != item_id]
    if len(data["hearing_types"]) == original_len:
        raise HTTPException(status_code=404, detail=f"Hearing type '{item_id}' not found")
    # Templates can choose from the hearing types too (content lists).
    if not data["hearing_types"]:
        needed = _frameworks_needed(scope.jurisdiction.id, content_lists.HEARING_TYPES)
        if needed:
            detail = _last_framework_kept(needed, "This is the last hearing type.", "its hearing type question")
            raise HTTPException(status_code=409, detail=detail)
    _refuse_if_chosen(scope.jurisdiction.id, content_lists.HEARING_TYPES, item_id)
    _write_content(data, scope.jurisdiction.id)
    _record_content_change(scope, "deleted hearing type", item_id)


# ---------------------------------------------------------------------------
# Legal frameworks
# ---------------------------------------------------------------------------


@router.put("/document-content/legal-frameworks/{item_id}")
async def update_legal_framework(
    item_id: str,
    payload: LegalFrameworkPayload,
    scope: LegalWordingScope = Depends(_FRAMEWORKS_WRITE),
) -> dict[str, Any]:
    """Update an existing legal framework by ID."""
    data = _read_content(scope.jurisdiction.id)
    items: list[dict] = data.get("legal_frameworks", [])
    for i, item in enumerate(items):
        if item.get("id") == item_id:
            items[i] = payload.model_dump()
            _write_content(data, scope.jurisdiction.id)
            _record_content_change(scope, "updated legal framework", item_id)
            return items[i]
    raise HTTPException(status_code=404, detail=f"Legal framework '{item_id}' not found")


@router.post("/document-content/legal-frameworks", status_code=201)
async def create_legal_framework(
    payload: LegalFrameworkPayload,
    scope: LegalWordingScope = Depends(_FRAMEWORKS_WRITE),
) -> dict[str, Any]:
    """Create a new legal framework. A jurisdiction's first one turns its legal wording
    on: with the decision template, its form gets the legal issues step and its
    documents the Issues and Legal Framework sections; its uploaded templates' legal
    issues questions offer it either way."""
    data = _read_content(scope.jurisdiction.id)
    items: list[dict] = data.setdefault("legal_frameworks", [])
    if any(item.get("id") == payload.id for item in items):
        raise HTTPException(status_code=409, detail=f"Legal framework with id '{payload.id}' already exists")
    new_item = payload.model_dump()
    items.append(new_item)
    items.sort(key=lambda x: x.get("rank", 999))
    data["legal_frameworks"] = items
    _write_content(data, scope.jurisdiction.id)
    _record_content_change(scope, "created legal framework", payload.id)
    return new_item


@router.delete("/document-content/legal-frameworks/{item_id}", status_code=204)
async def delete_legal_framework(
    item_id: str,
    scope: LegalWordingScope = Depends(_FRAMEWORKS_WRITE),
) -> None:
    """Delete a legal framework by ID. Deleting the last one turns the jurisdiction's
    legal wording off, so it is refused (409) while a template judges can choose asks a
    required legal issues question (DIAAT-415): nobody could answer it."""
    data = _read_content(scope.jurisdiction.id)
    items: list[dict] = data.get("legal_frameworks", [])
    original_len = len(items)
    data["legal_frameworks"] = [item for item in items if item.get("id") != item_id]
    if len(data["legal_frameworks"]) == original_len:
        raise HTTPException(status_code=404, detail=f"Legal framework '{item_id}' not found")
    if not data["legal_frameworks"]:
        needed = _frameworks_needed(scope.jurisdiction.id)
        if needed:
            raise HTTPException(status_code=409, detail=_last_framework_kept(needed))
    _refuse_if_chosen(scope.jurisdiction.id, content_lists.LEGAL_FRAMEWORKS, item_id)
    _write_content(data, scope.jurisdiction.id)
    _record_content_change(scope, "deleted legal framework", item_id)


# ---------------------------------------------------------------------------
# Anonymity statuses
# ---------------------------------------------------------------------------


@router.put("/document-content/anonymity-statuses/{item_id}")
async def update_anonymity_status(
    item_id: str,
    payload: AnonymityStatusPayload,
    scope: LegalWordingScope = Depends(_DECISION_WORDING_WRITE),
) -> dict[str, Any]:
    """Update an existing anonymity status by ID."""
    data = _read_content(scope.jurisdiction.id)
    statuses: list[dict] = data.get("anonymity", {}).get("statuses", [])
    for i, item in enumerate(statuses):
        if item.get("id") == item_id:
            statuses[i] = payload.model_dump()
            data["anonymity"]["statuses"] = statuses
            _write_content(data, scope.jurisdiction.id)
            _record_content_change(scope, "updated anonymity status", item_id)
            return statuses[i]
    raise HTTPException(status_code=404, detail=f"Anonymity status '{item_id}' not found")


# ---------------------------------------------------------------------------
# Content lists: the jurisdiction's own lists of wording for its templates
# (documents/content_lists.py), with the built-in ones (legal frameworks; hearing types
# and anonymity with the decision template) shown alongside, edited in their sections.
# A list, part or item stays while something uses it: a part or list while a template
# prints it, an item while an unfinished decision chose it, and the last item judges
# can choose while a template judges can choose must have one chosen.
# ---------------------------------------------------------------------------


class ContentPartRecord(BaseModel):
    id: str
    name: str
    tag: str
    kind: Literal["short_text", "long_text", "lines"]


class ContentItemRecord(BaseModel):
    id: str
    title: str
    values: dict[str, str | list[str]] = PydanticField(default_factory=dict)
    retired: bool = False


class ContentListRecord(BaseModel):
    id: str
    name: str
    built_in: bool
    parts: list[ContentPartRecord]
    items: list[ContentItemRecord]
    # The templates of the jurisdiction that choose from it, and that print each part.
    used_by: list[str] = PydanticField(default_factory=list)
    parts_used_by: dict[str, list[str]] = PydanticField(default_factory=dict)


class ContentListsResponse(BaseModel):
    lists: list[ContentListRecord]


class ItemOrder(BaseModel):
    item_ids: list[str] = PydanticField(max_length=content_lists.MAX_ITEMS)


@contextmanager
def _list_errors():
    """A refused change to a list: 404 for no such list or item, 409 for one in use,
    400 for anything else, each in plain words."""
    try:
        yield
    except content_lists.ListNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except content_lists.ListInUseError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except content_lists.ListError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


def _list_usage(jurisdiction_id: UUID) -> jurisdiction_templates.ListUsage:
    with Session(get_engine()) as session:
        return jurisdiction_templates.list_usage(session, jurisdiction_id)


def _lists_response(scope: LegalWordingScope, data: dict[str, Any]) -> ContentListsResponse:
    usage = _list_usage(scope.jurisdiction.id)
    lists = content_lists.content_lists(data, decision_template=_uses_decision_template(scope.jurisdiction))
    return ContentListsResponse(
        lists=[
            ContentListRecord(
                **content_lists.list_record(lst),
                used_by=usage.lists.get(lst.id, []),
                parts_used_by=usage.parts.get(lst.id, {}),
            )
            for lst in lists
        ]
    )


def _list_kept(scope: LegalWordingScope, list_id: str, data: dict[str, Any]) -> None:
    """Refuse (409) a change that leaves the list with nothing judges can choose while a
    template they can choose, or an unfinished decision, must have one chosen from it."""
    lists = content_lists.by_id(
        content_lists.content_lists(data, decision_template=_uses_decision_template(scope.jurisdiction))
    )
    lst = lists.get(list_id)
    if lst is None or lst.offered:
        return
    with Session(get_engine()) as session:
        needed = jurisdiction_templates.frameworks_needed(session, scope.jurisdiction.id, list_id)
    if needed:
        detail = _last_framework_kept(
            needed, f"This is the last item judges can choose in “{lst.name}”.", "its question on this list"
        )
        raise HTTPException(status_code=409, detail=detail)


@router.get("/document-content/lists", response_model=ContentListsResponse)
def get_content_lists(scope: LegalWordingScope = Depends(_LEGAL_WORDING_READ)) -> ContentListsResponse:
    """The jurisdiction's content lists, built-in ones first, each with the templates
    that choose from it and print each of its parts."""
    return _lists_response(scope, _read_content(scope.jurisdiction.id))


@router.post("/document-content/lists", response_model=ContentListRecord, status_code=201)
def create_content_list(
    payload: content_lists.ListWrite, scope: LegalWordingScope = Depends(_FRAMEWORKS_WRITE)
) -> ContentListRecord:
    """A new list of the jurisdiction's, with its parts and no items yet."""
    data = _read_content(scope.jurisdiction.id)
    with _list_errors():
        raw = content_lists.add_list(
            data, payload, decision_template=_uses_decision_template(scope.jurisdiction)
        )
    _write_content(data, scope.jurisdiction.id)
    _record_content_change(scope, "created content list", raw["id"])
    return _one_list(scope, data, raw["id"])


def _one_list(scope: LegalWordingScope, data: dict[str, Any], list_id: str) -> ContentListRecord:
    return next(lst for lst in _lists_response(scope, data).lists if lst.id == list_id)


@router.put("/document-content/lists/{list_id}", response_model=ContentListRecord)
def update_content_list(
    list_id: str, payload: content_lists.ListWrite, scope: LegalWordingScope = Depends(_FRAMEWORKS_WRITE)
) -> ContentListRecord:
    """Rename a list or change its parts: a part a template prints is kept (409)."""
    data = _read_content(scope.jurisdiction.id)
    in_use = set(_list_usage(scope.jurisdiction.id).parts.get(list_id, {}))
    with _list_errors():
        content_lists.update_list(
            data,
            list_id,
            payload,
            parts_in_use=in_use,
            decision_template=_uses_decision_template(scope.jurisdiction),
        )
    _write_content(data, scope.jurisdiction.id)
    _record_content_change(scope, "updated content list", list_id)
    return _one_list(scope, data, list_id)


@router.delete("/document-content/lists/{list_id}", status_code=204)
def delete_content_list(list_id: str, scope: LegalWordingScope = Depends(_FRAMEWORKS_WRITE)) -> None:
    """Delete a list: refused (409) while a template chooses from it."""
    data = _read_content(scope.jurisdiction.id)
    users = _list_usage(scope.jurisdiction.id).lists.get(list_id)
    with _list_errors():
        if users:
            names = ", ".join(f"“{name}”" for name in users)
            msg = f"Templates choose from this list: {names}. Change them to stop using it first."
            raise content_lists.ListInUseError(msg)
        content_lists.delete_list(data, list_id)
    _write_content(data, scope.jurisdiction.id)
    _record_content_change(scope, "deleted content list", list_id)


@router.post("/document-content/lists/{list_id}/items", response_model=ContentItemRecord, status_code=201)
def create_content_item(
    list_id: str, payload: content_lists.ItemWrite, scope: LegalWordingScope = Depends(_FRAMEWORKS_WRITE)
) -> ContentItemRecord:
    data = _read_content(scope.jurisdiction.id)
    with _list_errors():
        item = content_lists.add_item(data, list_id, payload)
    _write_content(data, scope.jurisdiction.id)
    _record_content_change(scope, "created content list item", f"{list_id}/{item['id']}")
    return ContentItemRecord(**item)


@router.put("/document-content/lists/{list_id}/items/{item_id}", response_model=ContentItemRecord)
def update_content_item(
    list_id: str,
    item_id: str,
    payload: content_lists.ItemWrite,
    scope: LegalWordingScope = Depends(_FRAMEWORKS_WRITE),
) -> ContentItemRecord:
    """Change an item, or retire it: a retired item is no longer offered to judges, and
    decisions that chose it still make their document."""
    data = _read_content(scope.jurisdiction.id)
    with _list_errors():
        item = content_lists.update_item(data, list_id, item_id, payload)
    _list_kept(scope, list_id, data)
    _write_content(data, scope.jurisdiction.id)
    _record_content_change(scope, "updated content list item", f"{list_id}/{item_id}")
    return ContentItemRecord(**item)


@router.delete("/document-content/lists/{list_id}/items/{item_id}", status_code=204)
def delete_content_item(list_id: str, item_id: str, scope: LegalWordingScope = Depends(_FRAMEWORKS_WRITE)) -> None:
    """Delete an item: refused (409) while an unfinished decision chose it (retire it
    instead), or when it is the last one judges can choose and one must be chosen."""
    data = _read_content(scope.jurisdiction.id)
    with _list_errors():
        content_lists.delete_item(data, list_id, item_id)
    _refuse_if_chosen(
        scope.jurisdiction.id,
        list_id,
        item_id,
        "Retire it instead: judges are no longer offered it, and that decision can still be made. ",
    )
    _list_kept(scope, list_id, data)
    _write_content(data, scope.jurisdiction.id)
    _record_content_change(scope, "deleted content list item", f"{list_id}/{item_id}")


@router.put("/document-content/lists/{list_id}/order", status_code=204)
def order_content_items(
    list_id: str, payload: ItemOrder, scope: LegalWordingScope = Depends(_FRAMEWORKS_WRITE)
) -> None:
    """Put a list's items in a new order: the order judges see them in, and documents
    print them in."""
    data = _read_content(scope.jurisdiction.id)
    with _list_errors():
        content_lists.reorder_items(data, list_id, payload.item_ids)
    _write_content(data, scope.jurisdiction.id)
    _record_content_change(scope, "ordered content list items", list_id)


# ---------------------------------------------------------------------------
# Jurisdictions (DIAAT-356, DIAAT-376, DIAAT-391, DIAAT-394)
# ---------------------------------------------------------------------------
# What jurisdictions_admin does from a command line, from the admin area, so nobody
# runs anything on a cluster. Plain defs: the database work is synchronous, so
# FastAPI runs them in the threadpool. Each change is audited.
#
# ``jurisdictions.manage``: the JurisdictionSuperAdministrator's, for every jurisdiction (DIAAT-406).
# Creating one, renaming it or changing its stage also needs ``jurisdiction.create``. A
# JurisdictionAdministrator and a SystemAdministrator have none of these. Who holds a role in a
# jurisdiction is not here: it is the assignment endpoints' (api/routes_admin_users.py).

_JURISDICTION_ADMIN = require_permission("jurisdictions.manage")


class SignOffRecord(BaseModel):
    # DIAAT-347: the service lead who signed it off for everyone, and when.
    service_lead: str
    signed_off_at: str | None


class SignOffWrite(BaseModel):
    """The service lead's sign-off, needed to switch it on for everyone (DIAAT-347):
    their name, and the admin's confirmation that they have signed it off."""

    service_lead: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    confirmed: Literal[True]


class JurisdictionAdminRecord(BaseModel):
    code: str
    name: str
    display_name: str | None
    service: str | None
    # DIAAT-345: draft (its admins see it), test (its testers too) or live (everyone).
    stage: Literal["draft", "test", "live"]
    # DIAAT-347: the sign-off it went live with; None while not live, or live before.
    sign_off: SignOffRecord | None = None
    enabled: bool
    settings: dict[str, Any]
    member_count: int
    # What stops it being switched on, in plain words; empty when it is ready.
    problems: list[str]
    # Sent back with a save, so a change made meanwhile is not undone (409).
    version: str


class JurisdictionWrite(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    settings: dict[str, Any]
    # Left out: unchanged (a new jurisdiction is enabled, a draft).
    enabled: bool | None = None
    stage: Literal["draft", "test", "live"] | None = None
    # Needed when ``stage`` makes it live (DIAAT-347).
    sign_off: SignOffWrite | None = None
    # Left out: unchanged; blank: none (the name is shown).
    display_name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] | None = None
    service: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] | None = None
    # The version edited ("" when adding one); left out, no check (the command line).
    version: str | None = None


class WordingKeysResponse(BaseModel):
    keys: dict[str, str]


JURISDICTION_NOT_READY = "jurisdiction_not_ready"
TEMPLATE_NOT_READY = "template_not_ready"
SIGN_OFF_REQUIRED = "sign_off_required"
TEMPLATE_VALUES_INVALID = "template_values_invalid"


@contextmanager
def _admin_errors():
    """A jurisdictions_admin refusal is the caller's 400, an unknown jurisdiction 404, a
    change made meanwhile 409."""
    try:
        yield
    except jurisdiction_templates.TemplateProblemsError as exc:  # DIAAT-344: which box
        raise HTTPException(
            status_code=400,
            detail={"code": TEMPLATE_NOT_READY, "message": str(exc), "problems": exc.problems},
        ) from None
    except jurisdiction_templates.TemplateValuesError as exc:  # DIAAT-346: which value
        raise HTTPException(
            status_code=400,
            detail={"code": TEMPLATE_VALUES_INVALID, "message": str(exc), "problems": exc.problems},
        ) from None
    except jurisdictions_admin.NotReadyError as exc:  # DIAAT-345: what is missing
        raise HTTPException(
            status_code=400,
            detail={"code": JURISDICTION_NOT_READY, "message": str(exc), "problems": exc.problems},
        ) from None
    except jurisdictions_admin.NotSignedOffError as exc:  # DIAAT-347: who signed it off
        raise HTTPException(status_code=400, detail={"code": SIGN_OFF_REQUIRED, "message": str(exc)}) from None
    except jurisdictions_admin.NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except jurisdictions_admin.ConflictError as exc:
        # In the API's error shape; a save of a version that is stale is ``edit_conflict``.
        code = "already_exists" if str(exc).endswith("already exists") else "edit_conflict"
        raise auth_context.error(409, code, str(exc)) from None
    except jurisdictions_admin.AdminError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


def _admin_session_run(operation):
    """Run a jurisdictions_admin operation in a session, its errors mapped (_admin_errors)."""
    with _admin_errors(), Session(get_engine()) as session:
        return operation(session)


def _sign_off(body: SignOffWrite | None, admin_user: User) -> jurisdictions_admin.SignOff | None:
    """The sign-off sent with a save, recorded by the admin saving it (DIAAT-347)."""
    return None if body is None else jurisdictions_admin.SignOff(body.service_lead, admin_user.id)


def _audit_jurisdiction_change(action: str, admin_user: User, detail: dict[str, Any]) -> None:
    record_audit(action, actor_id=admin_user.id, outcome="success", object_type="jurisdiction", detail=detail)


def _refuse_name_or_enabled_change(admin_user: User, code: str, body: JurisdictionWrite) -> None:
    """403 ``permission_denied`` (audited) if ``body`` would rename the jurisdiction, enable or disable it, move
    it to another stage (DIAAT-345) or change its display name or service, for a caller without
    ``jurisdiction.create``. Sending what it already has is no change."""
    with Session(get_engine()) as session:
        row = session.exec(select(Jurisdiction).where(Jurisdiction.code == code.strip().upper())).first()
    if row is None:
        return
    changes_name = body.name != row.name
    changes_enabled = body.enabled is not None and body.enabled != row.enabled
    changes_stage = body.stage is not None and body.stage != row.stage
    changes_display_name = body.display_name is not None and (body.display_name or None) != row.display_name
    changes_service = body.service is not None and (body.service or None) != row.service
    if changes_name or changes_enabled or changes_stage or changes_display_name or changes_service:
        ensure_permission(admin_user, "jurisdiction.create")


def _jurisdiction_exists(code: str) -> bool:
    with Session(get_engine()) as session:
        return session.exec(select(Jurisdiction.id).where(Jurisdiction.code == code.strip().upper())).first() is not None


@router.get("/jurisdictions", response_model=list[JurisdictionAdminRecord])
def admin_list_jurisdictions(
    admin_user: User = Depends(_JURISDICTION_ADMIN),
) -> list[JurisdictionAdminRecord]:
    """Every jurisdiction, with its settings and member count (a JurisdictionSuperAdministrator's)."""
    scope = jurisdiction_scope(admin_user)
    return [
        JurisdictionAdminRecord(**row)
        for row in _admin_session_run(jurisdictions_admin.jurisdictions_overview)
        if scope is None or row["code"] in scope
    ]


@router.get("/jurisdictions/wording-keys", response_model=WordingKeysResponse)
def admin_jurisdiction_wording_keys(
    admin_user: User = Depends(_JURISDICTION_ADMIN),
) -> WordingKeysResponse:
    """The screen text a jurisdiction can set, with what each is for."""
    return WordingKeysResponse(keys=WORDING_KEYS)


@router.put("/jurisdictions/{code}", response_model=JurisdictionAdminRecord)
def admin_put_jurisdiction(
    code: str,
    body: JurisdictionWrite,
    admin_user: User = Depends(_JURISDICTION_ADMIN),
) -> JurisdictionAdminRecord:
    """Create or update a jurisdiction. Its settings are validated first (400); a
    stale ``version`` is refused (409). Updating needs the jurisdiction to be in the caller's
    scope; creating one, renaming one, enabling or disabling one, moving it between stages and changing its
    display name or service need ``jurisdiction.create`` too (403 ``permission_denied``)."""
    if _jurisdiction_exists(code):
        assert_jurisdiction_in_scope(admin_user, code)
        if not has_permission(admin_user, "jurisdiction.create"):
            _refuse_name_or_enabled_change(admin_user, code, body)
    else:
        ensure_permission(admin_user, "jurisdiction.create")
    created = False

    def put(session: Session) -> dict:
        nonlocal created
        outcome = jurisdictions_admin.put_jurisdiction(
            session,
            code,
            body.name,
            body.settings,
            enabled=body.enabled,
            expected_version=body.version,
            stage=body.stage,
            display_name=body.display_name,
            service=body.service,
            sign_off=_sign_off(body.sign_off, admin_user),
            saved_by=admin_user.id,
        )
        created = outcome.startswith("Created")
        return next(r for r in jurisdictions_admin.jurisdictions_overview(session) if r["code"] == code.strip().upper())

    record = _admin_session_run(put)
    settings = record["settings"]
    _audit_jurisdiction_change(
        "jurisdiction.edit",
        admin_user,
        {
            "code": record["code"],
            "created": created,
            "name": record["name"],
            "display_name": record["display_name"],
            "service": record["service"],
            "stage": record["stage"],
            "sign_off": record["sign_off"],
            "enabled": record["enabled"],
            "template": settings.get("template"),
            "features": settings.get("features"),
            "wording_keys": sorted(settings.get("wording", {})),
        },
    )
    return JurisdictionAdminRecord(**record)


# ---------------------------------------------------------------------------
# A jurisdiction's screen wording, by code (DIAAT-391, DIAAT-394)
# ---------------------------------------------------------------------------
# The same wording as ``/api/jurisdictions/wording`` (the jurisdiction the caller acts in), by
# the jurisdiction's code, for the Jurisdictions screen: ``jurisdiction.wording.edit``, which only the
# JurisdictionSuperAdministrator holds (any jurisdiction).


def _wording_view(code: str) -> JurisdictionWording:
    with Session(get_engine()) as session:
        row = session.exec(select(Jurisdiction).where(Jurisdiction.code == code.strip().upper())).first()
        if row is None:
            raise HTTPException(status_code=404, detail=f"No jurisdiction {code.strip().upper()}")
        wording, version = jurisdictions_admin.wording_and_version(session, row.code)
        return JurisdictionWording(code=row.code, name=row.name, keys=WORDING_KEYS, wording=wording, version=version)


@router.get("/jurisdictions/{code}/wording", response_model=JurisdictionWording)
def admin_get_jurisdiction_wording(
    code: str,
    response: Response,
    admin_user: User = Depends(require_permission("jurisdiction.wording.edit")),
) -> JurisdictionWording:
    """A jurisdiction's wording, with the keys it can set and the version to send back with a save."""
    response.headers["Cache-Control"] = "no-store"
    assert_jurisdiction_in_scope(admin_user, code)
    return _wording_view(code)


@router.put("/jurisdictions/{code}/wording", response_model=JurisdictionWording)
def admin_put_jurisdiction_wording(
    code: str,
    body: WordingUpdate,
    response: Response,
    admin_user: User = Depends(require_permission("jurisdiction.wording.edit")),
) -> JurisdictionWording:
    """Replace a jurisdiction's wording; blank text means the default. 400 for an unknown key or
    text that is too long, 404 for an unknown jurisdiction, 409 if it changed since ``version``."""
    response.headers["Cache-Control"] = "no-store"
    assert_jurisdiction_in_scope(admin_user, code)
    saved = _admin_session_run(
        lambda session: jurisdictions_admin.set_wording(
            session, code, body.wording, expected_version=body.version, saved_by=admin_user.id
        )
    )
    changed = sorted(key for key in set(saved.before) | set(saved.wording) if saved.before.get(key) != saved.wording.get(key))
    _audit_jurisdiction_change(
        "jurisdiction.edit",
        admin_user,
        {"code": code.strip().upper(), "fields": ["wording"], "wording_keys_changed": changed},
    )
    view = _wording_view(code)
    return view.model_copy(update={"wording": saved.wording, "version": saved.version})


# ---------------------------------------------------------------------------
# A jurisdiction's Word templates (DIAAT-344): ``templates.manage``, the JurisdictionAdministrator's, in
# the jurisdiction it acts in only (DIAAT-406)
# ---------------------------------------------------------------------------
# Uploaded as the raw request body with Content-Type exactly application/octet-stream,
# like the browser's other uploads: Front Door's WAF blocks multipart bodies, and lets
# this one through by a custom Allow rule (azure-platform-terraform). The file's name
# comes in X-Upload-Filename (URL-encoded).

UPLOAD_CONTENT_TYPE = "application/octet-stream"
_TEMPLATE_ADMIN = require_permission("templates.manage")


class StartedFrom(BaseModel):
    template_id: str
    name: str
    jurisdiction: str
    jurisdiction_name: str
    copied_at: datetime


class TemplateAdminRecord(BaseModel):
    id: str
    name: str
    service: str | None
    file_name: str
    # DIAAT-347: draft (no one chooses it), test (the test group and the jurisdiction's
    # admins) or live (all its judges), and the sign-off it went live with.
    stage: Literal["draft", "test", "live"]
    sign_off: SignOffRecord | None = None
    # Live: what the previous web release shows (DIAAT-344).
    enabled: bool
    boxes: list[dict[str, Any]]
    fields: list[dict[str, Any]]
    # What stops it being saved or enabled; empty when it is complete.
    problems: list[str]
    version: str
    # DIAAT-336: shared as a base for other jurisdictions, and the shared template it
    # was copied from, if it was.
    shared_as_base: bool = False
    started_from: StartedFrom | None = None


class SharedTemplateRecord(BaseModel):
    """A template shared as a base (DIAAT-336), for an admin to start one from."""

    id: str
    name: str
    service: str | None
    jurisdiction: str
    jurisdiction_name: str
    # How many fields it has.
    field_count: int


class FromBaseRequest(BaseModel):
    template_id: UUID


class TemplatePreviewRequest(BaseModel):
    # Sample hearing details, by box tag, as a judge's submission sends them.
    values: dict[str, str | bool | list[str] | None] = PydanticField(default_factory=dict, max_length=500)
    version: str


DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


class TemplateWrite(BaseModel):
    name: str = PydanticField(min_length=1, max_length=200)
    service: str | None = PydanticField(default=None, max_length=200)
    fields: list[TemplateField] = PydanticField(max_length=500)
    # DIAAT-347: who can choose it; live needs ``sign_off``.
    stage: Literal["draft", "test", "live"] | None = None
    sign_off: SignOffWrite | None = None
    # The previous web release's switch, read only without ``stage``: off is a draft,
    # on is live (and so is refused without a sign-off).
    enabled: bool = False
    # DIAAT-336: share it as a base, or stop; left out (the previous web release), kept.
    shared_as_base: bool | None = None
    version: str

    @property
    def chosen_stage(self) -> str:
        if self.stage is not None:
            return self.stage
        return STAGE_LIVE if self.enabled else STAGE_DRAFT


# A save's JSON comes as application/octet-stream too, like the uploads: Front Door's WAF
# reads a JSON body and blocks the admin's free text when it looks like code ("select
# the reason from", "--", <u>, {{Tag}}), and lets this one through (azure-platform-terraform).
_SAVE_CONTENT_TYPES = (UPLOAD_CONTENT_TYPE, "application/json")


async def _template_write(request: Request) -> TemplateWrite:
    """The save's body: JSON, as application/octet-stream or (the previous web release)
    application/json. 415 for another Content-Type, 422 as for any invalid body."""
    content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if content_type not in _SAVE_CONTENT_TYPES:
        raise HTTPException(status_code=415, detail=f"Send the template as {UPLOAD_CONTENT_TYPE}.")
    try:
        return TemplateWrite.model_validate_json(await request.body())
    except ValidationError as exc:
        # Without the input: raw bytes that are not UTF-8 cannot be put in the response.
        raise RequestValidationError(
            [{**e, "loc": ("body", *e["loc"])} for e in exc.errors(include_url=False, include_input=False)]
        ) from None


def _inlined_schema(model: type[BaseModel]) -> dict[str, Any]:
    """``model``'s JSON schema with its nested models written out in place, for an
    operation's own request body (its ``$defs`` would not resolve there)."""
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})

    def inline(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                return inline(defs[node["$ref"].rsplit("/", 1)[-1]])
            return {key: inline(value) for key, value in node.items()}
        if isinstance(node, list):
            return [inline(value) for value in node]
        return node

    return inline(schema)


# The body _template_write reads, which FastAPI cannot see in a dependency on Request.
_TEMPLATE_WRITE_BODY = {
    "requestBody": {
        "required": True,
        "content": {content_type: {"schema": _inlined_schema(TemplateWrite)} for content_type in _SAVE_CONTENT_TYPES},
    }
}


def _audit_template_change(action: str, admin_user: User, code: str, row_id: str, detail: dict[str, Any]) -> None:
    record_audit(
        action,
        actor_id=admin_user.id,
        outcome="success",
        object_type="template",
        object_id=row_id,
        detail={"code": code.strip().upper(), **detail},
    )


async def _read_template_upload(request: Request) -> tuple[str, bytes]:
    """The uploaded file's name and bytes: 415 for another Content-Type, 413 when too
    large, 400 for a file that is not a .docx by name."""
    content_type = (request.headers.get("content-type") or "").strip().lower()
    if content_type != UPLOAD_CONTENT_TYPE:
        raise HTTPException(status_code=415, detail=f"Send the file as {UPLOAD_CONTENT_TYPE}.")
    file_name = urllib.parse.unquote(request.headers.get("x-upload-filename") or "").strip()
    if not file_name.lower().endswith(".docx"):
        raise HTTPException(status_code=400, detail="Upload a Word document (.docx).")
    too_large = HTTPException(status_code=413, detail=f"The file is larger than {MAX_TEMPLATE_BYTES // (1024 * 1024)} MB.")
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_TEMPLATE_BYTES:
        raise too_large
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > MAX_TEMPLATE_BYTES:
            raise too_large
    return file_name, bytes(data)


@router.get("/jurisdictions/{code}/templates", response_model=list[TemplateAdminRecord])
def admin_list_templates(
    code: str,
    admin_user: User = Depends(_TEMPLATE_ADMIN),
) -> list[TemplateAdminRecord]:
    """A jurisdiction's templates, each with its boxes, fields and what is missing."""
    assert_jurisdiction_in_scope(admin_user, code)
    rows = _admin_session_run(
        lambda s: [jurisdiction_templates.template_record(r) for r in jurisdiction_templates.templates_of(s, code)]
    )
    return [TemplateAdminRecord(**row) for row in rows]


@router.post("/jurisdictions/{code}/templates", response_model=TemplateAdminRecord)
async def admin_upload_template(
    code: str,
    request: Request,
    response: Response,
    replace: UUID | None = Query(default=None),
    version: str | None = Query(default=None, max_length=64),
    admin_user: User = Depends(_TEMPLATE_ADMIN),
) -> TemplateAdminRecord:
    """Upload a Word template: a new one (201), with a field proposed for each box, or
    with ``replace`` and its ``version`` a new file for an existing one, keeping the
    fields of the boxes it still has. A file BenchNotes cannot use is refused (400)."""
    assert_jurisdiction_in_scope(admin_user, code)
    file_name, data = await _read_template_upload(request)

    def upload(session: Session) -> dict:
        if replace is None:
            row = jurisdiction_templates.add_template(session, code, file_name, data, saved_by=admin_user.id)
        else:
            row = jurisdiction_templates.replace_file(
                session, code, replace, file_name, data, version or "", saved_by=admin_user.id
            )
        return jurisdiction_templates.template_record(row)

    record = await asyncio.to_thread(_admin_session_run, upload)
    if replace is None:
        response.status_code = 201
    await asyncio.to_thread(
        _audit_template_change,
        "template.add" if replace is None else "template.edit",
        admin_user,
        code,
        record["id"],
        # A new file that leaves a box unlinked takes it back to draft (DIAAT-347).
        {
            "change": "uploaded" if replace is None else "file_replaced",
            "boxes": len(record["boxes"]),
            "stage": record["stage"],
            "sign_off": record["sign_off"],
        },
    )
    return TemplateAdminRecord(**record)


@router.put(
    "/jurisdictions/{code}/templates/{template_id}",
    response_model=TemplateAdminRecord,
    openapi_extra=_TEMPLATE_WRITE_BODY,
)
def admin_update_template(
    code: str,
    template_id: UUID,
    # The permission first: a caller without it is refused whatever it sent.
    admin_user: User = Depends(_TEMPLATE_ADMIN),
    body: TemplateWrite = Depends(_template_write),
) -> TemplateAdminRecord:
    """Save a template's name, fields and who can choose it (``stage``, DIAAT-347).
    Refused (400, ``template_not_ready``, with ``problems`` naming each box) unless
    every box has a complete field; (400, ``sign_off_required``) live without the
    service lead's sign-off; 409 if it changed since ``version``."""
    assert_jurisdiction_in_scope(admin_user, code)
    record = _admin_session_run(
        lambda s: jurisdiction_templates.template_record(
            jurisdiction_templates.update_template(
                s,
                code,
                template_id,
                name=body.name,
                service=body.service,
                fields=body.fields,
                stage=body.chosen_stage,
                expected_version=body.version,
                sign_off=_sign_off(body.sign_off, admin_user),
                shared_as_base=body.shared_as_base,
                saved_by=admin_user.id,
            )
        )
    )
    _audit_template_change(
        "template.edit",
        admin_user,
        code,
        record["id"],
        {
            "change": "fields",
            "stage": record["stage"],
            "sign_off": record["sign_off"],
            "shared_as_base": record["shared_as_base"],
        },
    )
    return TemplateAdminRecord(**record)


class TemplateListPart(BaseModel):
    id: str
    name: str
    tag: str
    kind: Literal["short_text", "long_text", "lines"]


class TemplateListItem(BaseModel):
    id: str
    title: str
    retired: bool


class TemplateContentList(BaseModel):
    """A content list as a template's administrator chooses from it: its parts and the
    titles of its items, not their wording."""

    id: str
    name: str
    built_in: bool
    parts: list[TemplateListPart]
    items: list[TemplateListItem]


@router.get("/jurisdictions/{code}/content-lists", response_model=list[TemplateContentList])
def admin_template_content_lists(
    code: str,
    admin_user: User = Depends(_TEMPLATE_ADMIN),
) -> list[TemplateContentList]:
    """The content lists of ``code`` its templates can choose from and print."""
    assert_jurisdiction_in_scope(admin_user, code)
    jurisdiction = _admin_session_run(lambda s: jurisdictions_admin._jurisdiction(s, code))
    return [
        TemplateContentList(
            id=lst.id,
            name=lst.name,
            built_in=lst.built_in,
            parts=[TemplateListPart(id=p.id, name=p.name, tag=p.tag, kind=p.kind) for p in lst.parts],
            items=[TemplateListItem(id=i.id, title=i.title, retired=i.retired) for i in lst.items],
        )
        for lst in jurisdiction_templates.lists_of(jurisdiction)
    ]


@router.get("/jurisdictions/{code}/base-templates", response_model=list[SharedTemplateRecord])
def admin_list_base_templates(
    code: str,
    admin_user: User = Depends(_TEMPLATE_ADMIN),
) -> list[SharedTemplateRecord]:
    """DIAAT-336: the templates any jurisdiction shares as a base, complete ones only,
    for the admin of ``code`` to start a template from."""
    assert_jurisdiction_in_scope(admin_user, code)
    rows = _admin_session_run(
        lambda s: [
            jurisdiction_templates.shared_template_record(*shared)
            for shared in jurisdiction_templates.shared_templates(s)
        ]
    )
    return [SharedTemplateRecord(**row) for row in rows]


@router.post("/jurisdictions/{code}/templates/from-base", response_model=TemplateAdminRecord, status_code=201)
def admin_add_template_from_base(
    code: str,
    body: FromBaseRequest,
    admin_user: User = Depends(_TEMPLATE_ADMIN),
) -> TemplateAdminRecord:
    """DIAAT-336: a new draft template of ``code`` from a copy of a shared one, for the
    admin to change there. 404 when it is no longer shared; later changes to it do not
    change the copy."""
    assert_jurisdiction_in_scope(admin_user, code)
    record = _admin_session_run(
        lambda s: jurisdiction_templates.template_record(
            jurisdiction_templates.add_from_base(s, code, body.template_id, saved_by=admin_user.id)
        )
    )
    _audit_template_change(
        "template.add",
        admin_user,
        code,
        record["id"],
        {"change": "from_base", "base": record["started_from"], "boxes": len(record["boxes"])},
    )
    return TemplateAdminRecord(**record)


@router.get("/jurisdictions/{code}/templates/{template_id}/form", response_model=AvailableTemplate)
def admin_template_form(
    code: str,
    template_id: UUID,
    admin_user: User = Depends(_TEMPLATE_ADMIN),
) -> AvailableTemplate:
    """DIAAT-346: the template's Hearing Details form as its judges will get it, for
    the admin to fill with sample details, whether or not judges can choose it yet."""
    assert_jurisdiction_in_scope(admin_user, code)
    row, jurisdiction = _admin_session_run(
        lambda s: (jurisdiction_templates.template_of(s, code, template_id), jurisdictions_admin._jurisdiction(s, code))
    )
    (result,) = template_forms(
        [jurisdiction_templates.TemplateVersion.of(row)],
        row.jurisdiction_id,
        decision_template=jurisdiction_templates.uses_decision_template(jurisdiction),
    )
    return result


@router.post("/jurisdictions/{code}/templates/{template_id}/preview")
def admin_preview_template(
    code: str,
    template_id: UUID,
    body: TemplatePreviewRequest,
    admin_user: User = Depends(_TEMPLATE_ADMIN),
) -> FileResponse:
    """DIAAT-346: the template filled with sample hearing details, as a judge would get
    it (a .docx), before judges can choose it. Refused in plain words (400, with
    ``problems``): ``template_not_ready`` while a box has no complete field,
    ``template_values_invalid`` for details that do not fit; 409 if it changed since
    ``version``."""
    assert_jurisdiction_in_scope(admin_user, code)
    row, jurisdiction = _admin_session_run(
        lambda s: jurisdiction_templates.preview_source(s, code, template_id, body.version)
    )
    # Filled once the session is closed, as a judge's submission is, and sent from the
    # file, whose folder is removed once it has been sent.
    directory = Path(tempfile.mkdtemp(prefix="template-preview-"))
    try:
        with _admin_errors():
            path = jurisdiction_templates.preview_template(
                row, jurisdiction, body.values, directory, judge_name=admin_user.name or ""
            )
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    # RFC 5987: every reserved character encoded, a slash in the name too.
    file_name = urllib.parse.quote(f"Preview - {row.name}.docx", safe="")
    return FileResponse(
        path,
        media_type=DOCX_MEDIA_TYPE,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{file_name}",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
        background=BackgroundTask(shutil.rmtree, directory, ignore_errors=True),
    )


@router.delete("/jurisdictions/{code}/templates/{template_id}", status_code=204)
def admin_delete_template(
    code: str,
    template_id: UUID,
    admin_user: User = Depends(_TEMPLATE_ADMIN),
) -> None:
    """Delete a template. Documents already made from it are kept."""
    assert_jurisdiction_in_scope(admin_user, code)
    _admin_session_run(lambda s: jurisdiction_templates.delete_template(s, code, template_id))
    _audit_template_change("template.delete", admin_user, code, str(template_id), {})


# ---------------------------------------------------------------------------
# History, and going back to an earlier version (DIAAT-348): of a jurisdiction's settings
# and of a template, for whoever may change them. Going back saves the earlier content
# again, as a new version, under the same rules as a save; who sees it stays as it is.
# ---------------------------------------------------------------------------


class HistorySaver(BaseModel):
    id: str
    email: str
    name: str | None


class HistoryChange(BaseModel):
    # What changed, as setting_history names it: "name", "settings.wording.home.intro",
    # "fields.JudgeTitle.required", "file"...
    setting: str
    before: Any
    after: Any


class HistoryVersion(BaseModel):
    number: int
    saved_at: datetime
    # None: no user saved it (the command line, or the previous release while this one
    # rolled out, found changed at the next save).
    saved_by: HistorySaver | None
    # The version whose content it put back, when it was saved by going back.
    restored_from: int | None
    # The first version kept: there is nothing before it to compare with.
    first: bool
    # Going back to it would change nothing.
    content_as_now: bool
    changes: list[HistoryChange]


class HistoryResponse(BaseModel):
    # Newest first.
    versions: list[HistoryVersion]


class RestoreRequest(BaseModel):
    # The version edited, as for a save: a change made meanwhile is not undone (409).
    version: str


def _history(session: Session, row: Jurisdiction | JurisdictionTemplate) -> HistoryResponse:
    return HistoryResponse(versions=[HistoryVersion(**v) for v in setting_history.history(session, row)])


@router.get("/jurisdictions/{code}/history", response_model=HistoryResponse)
def admin_jurisdiction_history(
    code: str,
    response: Response,
    admin_user: User = Depends(_JURISDICTION_ADMIN),
) -> HistoryResponse:
    """Who changed the jurisdiction's settings, when, and what each was before."""
    response.headers["Cache-Control"] = "no-store"
    assert_jurisdiction_in_scope(admin_user, code)
    return _admin_session_run(lambda s: _history(s, jurisdictions_admin._jurisdiction(s, code)))


@router.post("/jurisdictions/{code}/history/{number}/restore", response_model=JurisdictionAdminRecord)
def admin_restore_jurisdiction(
    code: str,
    number: int,
    body: RestoreRequest,
    admin_user: User = Depends(_JURISDICTION_ADMIN),
) -> JurisdictionAdminRecord:
    """Go back to version ``number``: its names, service and settings saved again; its
    stage, whether it is on and its sign-off stay as they are. Putting back a name, display
    name or service needs ``jurisdiction.create``, as changing them does (403)."""
    assert_jurisdiction_in_scope(admin_user, code)

    def names_change(session: Session) -> bool:
        row = jurisdictions_admin._jurisdiction(session, code)
        earlier = setting_history.version_of(session, setting_history.KIND_JURISDICTION, row.id, number)
        if earlier is None:
            return False  # restore_jurisdiction says so (404)
        snapshot = earlier.snapshot
        return (snapshot.get("name"), snapshot.get("display_name"), snapshot.get("service")) != (
            row.name,
            row.display_name,
            row.service,
        )

    if _admin_session_run(names_change):
        ensure_permission(admin_user, "jurisdiction.create")

    def restore(session: Session) -> dict:
        row = jurisdictions_admin.restore_jurisdiction(
            session, code, number, expected_version=body.version, saved_by=admin_user.id
        )
        return next(r for r in jurisdictions_admin.jurisdictions_overview(session) if r["code"] == row.code)

    record = _admin_session_run(restore)
    _audit_jurisdiction_change(
        "jurisdiction.edit", admin_user, {"code": record["code"], "change": "restored", "restored_from": number}
    )
    return JurisdictionAdminRecord(**record)


@router.get("/jurisdictions/{code}/templates/{template_id}/history", response_model=HistoryResponse)
def admin_template_history(
    code: str,
    template_id: UUID,
    response: Response,
    admin_user: User = Depends(_TEMPLATE_ADMIN),
) -> HistoryResponse:
    """Who changed the template, when, and what each setting was before."""
    response.headers["Cache-Control"] = "no-store"
    assert_jurisdiction_in_scope(admin_user, code)
    return _admin_session_run(lambda s: _history(s, jurisdiction_templates.template_of(s, code, template_id)))


@router.post(
    "/jurisdictions/{code}/templates/{template_id}/history/{number}/restore", response_model=TemplateAdminRecord
)
def admin_restore_template(
    code: str,
    template_id: UUID,
    number: int,
    body: RestoreRequest,
    admin_user: User = Depends(_TEMPLATE_ADMIN),
) -> TemplateAdminRecord:
    """Go back to version ``number``: its name, file and fields saved again; who can choose
    it stays as it is, so judges get the earlier version from then on. Refused (400,
    ``template_not_ready``) when that would leave a template past draft with a box unlinked."""
    assert_jurisdiction_in_scope(admin_user, code)
    record = _admin_session_run(
        lambda s: jurisdiction_templates.template_record(
            jurisdiction_templates.restore_template(
                s, code, template_id, number, expected_version=body.version, saved_by=admin_user.id
            )
        )
    )
    _audit_template_change(
        "template.edit",
        admin_user,
        code,
        record["id"],
        {"change": "restored", "restored_from": number, "stage": record["stage"], "sign_off": record["sign_off"]},
    )
    return TemplateAdminRecord(**record)

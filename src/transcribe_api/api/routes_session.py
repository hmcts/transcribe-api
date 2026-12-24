"""Sign-in and the user's own context (DIAAT-373, DIAAT-386, DIAAT-390), under ``/api``.

``POST /api/auth/session`` is the one route that accepts an Entra ID token (or, locally, a
dev persona): it returns the BenchNotes access token every other route then requires.
The rest work for any signed-in user, with or without a context chosen:

* ``GET /api/me/permissions``: who am I, what do I hold, what am I acting as and may do;
* ``PUT /api/me/context``: choose the (jurisdiction, role) to act as (403 for one not held); with ``union_roles`` on
  (D1) the jurisdiction alone, and a role that is sent is checked and then ignored;
* ``DELETE /api/me/jurisdictions/{code}``: leave a jurisdiction (audited ``membership.leave``);
* ``GET /api/jurisdictions/public``: the enabled, live jurisdictions, for the access request form.

Each token-returning route answers ``{token, expires_at, me}``: the web app keeps the token
in its server-side session, never in the browser. Plain defs: the database work is
synchronous, so FastAPI runs them in the threadpool.
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, StringConstraints
from sqlmodel import Session, select
from starlette.concurrency import run_in_threadpool

from transcribe_api.domain.assignments import leave_jurisdiction, load_assignments
from transcribe_api.domain.audit import stage_audit
from transcribe_api.domain.auth.app_token import Context
from transcribe_api.domain.auth.authorisation import sign_in_endpoint
from transcribe_api.domain.auth.context import (
    acting_roles,
    context_not_available,
    error,
    held_in_jurisdiction,
    parse_requested_context,
)
from transcribe_api.domain.auth.dependencies_dictation import signed_in_endpoint
from transcribe_api.domain.auth.dev_personas import PERSONAS
from transcribe_api.domain.auth.permissions import REQUESTABLE_ROLES, ROLE_SYSTEM_ADMIN, primary_role
from transcribe_api.domain.auth.sessions import (
    JurisdictionRef,
    MeResponse,
    SessionResponse,
    SignInIdentity,
    build_me,
    ensure_preview_assignments,
    held_pairs,
    mint_session,
    sign_in,
)
from transcribe_api.domain.auth.token_auth import (
    PREVIEW_USER_ID,
    _is_local_dev,
    get_entra_identity,
    preview_user_enabled,
)
from transcribe_api.domain.models_dictation import Jurisdiction, User
from transcribe_api.runtime.db_connection import get_engine
from transcribe_api.runtime.local_dev_database import UnsafeDatabaseURLError, local_dev_database_url

logger = logging.getLogger(__name__)

router = APIRouter(tags=["session"])


def _persona_disabled(message: str) -> HTTPException:
    return HTTPException(
        status_code=401,
        detail={"code": "dev_persona_disabled", "message": message},
        headers={"WWW-Authenticate": "Bearer"},
    )


async def get_sign_in_identity(
    request: Request,
    x_dev_persona: Annotated[str | None, Header()] = None,
) -> SignInIdentity:
    """Who is signing in: an Entra ID token, or, in local mode only, a dev persona.

    The persona header is refused (401) anywhere but ENVIRONMENT=local against a local database, whatever else the
    request carries: it names a user without proving anything."""
    if x_dev_persona is not None:
        if not _is_local_dev():
            raise _persona_disabled("Dev personas are only available locally.")
        # ... and only against a database of the developer's own (as the seed script insists): a persona names a
        # user, including a SystemAdministrator, without proving anything.
        try:
            local_dev_database_url()
        except UnsafeDatabaseURLError:
            logger.warning("Dev personas refused: the database is not a local one")
            raise _persona_disabled("Dev personas are only available against a local database.") from None
        persona = PERSONAS.get(x_dev_persona.strip())
        if persona is None:
            raise error(400, "unknown_persona", f"Unknown persona. Known: {', '.join(sorted(PERSONAS))}.")
        # The user must be there (tests/data/seed_local.py) for one with assignments: they
        # are the point of the persona, and read from the database like anyone's.
        if persona.assignments and not await run_in_threadpool(_persona_is_seeded, persona.azure_user_id):
            raise error(
                409,
                "persona_not_seeded",
                "Run tests/data/seed_local.py to create the dev personas and their assignments.",
            )
        return SignInIdentity(
            azure_user_id=persona.azure_user_id, email=persona.email, name=persona.display_name, sysadmin=persona.sysadmin
        )

    entra = await get_entra_identity(request, request.headers.get("authorization"))
    return SignInIdentity(
        azure_user_id=entra.user_id,
        email=entra.email,
        name=entra.name,
        # Only the Entra roles claim says so, at sign-in; ``user.sysadmin`` only records it. The role's
        # value in the token is its name (the library's configurable role map is not used).
        sysadmin=ROLE_SYSTEM_ADMIN in entra.roles,
        # No token sent, with the preview user on (ENVIRONMENT=preview only): the preview user.
        preview=entra.user_id == PREVIEW_USER_ID and not request.headers.get("authorization"),
    )


def _persona_is_seeded(azure_user_id: str) -> bool:
    with Session(get_engine()) as session:
        return session.exec(select(User.id).where(User.azure_user_id == azure_user_id)).first() is not None


def _no_store(response: Response) -> None:
    # A token, or what this user holds right now: never cached.
    response.headers["Cache-Control"] = "no-store"


@router.post("/auth/session", response_model=SessionResponse, dependencies=[Depends(sign_in_endpoint)])
def create_session(
    response: Response,
    identity: Annotated[SignInIdentity, Depends(get_sign_in_identity)],
    x_requested_context: Annotated[str | None, Header()] = None,
) -> SessionResponse:
    """Sign in with an Entra ID token (or a local dev persona) and get a BenchNotes access
    token. Also how the web app renews it before it expires: it sends the context its
    session chose as ``X-Requested-Context: <jurisdiction|->:<role>``, kept only if the
    user still holds it.

    The user is created at their first sign-in, with no role (what was assigned to their
    email beforehand is theirs). 403 ``user_deactivated`` for a deactivated user."""
    _no_store(response)
    with Session(get_engine()) as session:
        user = sign_in(
            session,
            azure_user_id=identity.azure_user_id,
            email=identity.email,
            name=identity.name,
            sysadmin=identity.sysadmin,
        )
        if identity.preview and preview_user_enabled():
            ensure_preview_assignments(session, user)
        return mint_session(
            session,
            user,
            sysadmin=identity.sysadmin,
            requested=parse_requested_context(x_requested_context),
            requested_given=x_requested_context is not None,
        )


@router.get("/me/permissions", response_model=MeResponse)
def my_permissions(response: Response, current_user: User = Depends(signed_in_endpoint)) -> MeResponse:
    """Who the signed-in user is, what they hold (read now), what they are acting as (the token's context) and
    the permissions of the roles that apply in it: that role only, or with ``union_roles`` on the union of the
    roles they hold in the active jurisdiction (``active_roles``; what the token authorises, so a role added or
    removed since is reflected at the next mint). Works with no context chosen, and for a user with no role."""
    _no_store(response)
    with Session(get_engine()) as session:
        return build_me(
            session,
            current_user.db_user,
            sysadmin=current_user.sysadmin,
            ctx=current_user.ctx,
            active_roles=acting_roles(current_user),
        )


class ContextBody(BaseModel):
    # null: the global JurisdictionSuperAdministrator, or SystemAdministrator. Required, so that
    # leaving it out is not taken to mean that.
    jurisdiction: Annotated[str, StringConstraints(strip_whitespace=True, max_length=16)] | None
    # With ``union_roles`` on a jurisdiction is chosen, not a role: for a jurisdiction it may be left out (an older
    # web sends it, and it is ignored for one release); it is required for ``jurisdiction: null``. Off, it is
    # required as it always was (422).
    role: Annotated[str, StringConstraints(strip_whitespace=True, max_length=64)] | None = None


@router.put("/me/context", response_model=SessionResponse)
def set_context(
    body: ContextBody, response: Response, current_user: User = Depends(signed_in_endpoint)
) -> SessionResponse:
    """Act in ``jurisdiction`` from now on: a new token with that context. 403 ``context_not_available`` for a
    jurisdiction the user holds no role in, or a ``role`` they do not hold there (SystemAdministrator, with no
    jurisdiction, only for a holder of the Entra role); nothing changes.

    ``union_roles`` on (D1, DIAAT-551): for a jurisdiction the context is the jurisdiction, with the primary role
    of the roles held there; a ``role`` that is sent is checked (403 if not held there) and then ignored, and may be
    left out. For ``jurisdiction: null`` the ``role`` is required (400 ``role_required``): the global
    JurisdictionSuperAdministrator, or SystemAdministrator for a holder of the Entra role. Off: the pair, as before
    (``role`` required: 422)."""
    _no_store(response)
    union_roles = bool(getattr(current_user, "union_roles", False))
    if body.role is None and not union_roles:
        # What the model did when the role was required.
        raise RequestValidationError(
            [{"type": "missing", "loc": ("body", "role"), "msg": "Field required", "input": body.model_dump()}]
        )
    jurisdiction = body.jurisdiction.upper() if body.jurisdiction else None
    if jurisdiction is None and body.role is None:
        raise error(400, "role_required", "Say which role you are working as when you name no jurisdiction.")
    with Session(get_engine()) as session:
        assignments = load_assignments(session, current_user.id)
        held = held_pairs(assignments, current_user.sysadmin)
        if union_roles and jurisdiction is not None:
            roles = held_in_jurisdiction(held, jurisdiction)
            if not roles or (body.role is not None and body.role not in roles):
                raise context_not_available()
            wanted = Context(jurisdiction=jurisdiction, role=primary_role(roles) or roles[0])
        else:
            wanted = Context(jurisdiction=jurisdiction, role=body.role or "")
            if wanted not in held:
                raise context_not_available()
        return mint_session(
            session,
            current_user.db_user,
            sysadmin=current_user.sysadmin,
            chosen=wanted,
            session_expires_at=current_user.session_expires_at,
            union_roles=union_roles,
        )


@router.delete("/me/jurisdictions/{code}", response_model=SessionResponse)
def leave(code: str, response: Response, current_user: User = Depends(signed_in_endpoint)) -> SessionResponse:
    """Leave a jurisdiction: the user's roles there are removed (and nobody else's), audited as
    ``membership.leave``. If they were acting in it they must choose again (or, with one pair
    left, it is selected); any other context is kept. 404 ``not_a_member`` if they held no role there."""
    _no_store(response)
    code = code.strip().upper()
    with Session(get_engine()) as session:
        left = leave_jurisdiction(session, current_user.id, code)
        if not left.roles:
            raise error(404, "not_a_member", "You do not hold a role in that jurisdiction.")
        # Audited in the context the user acted in when they left (the request's), in the same
        # transaction as the removal: if the row cannot be written, they have not left.
        stage_audit(
            session,
            "membership.leave",
            actor_id=current_user.id,
            outcome="success",
            object_type="jurisdiction",
            object_id=left.jurisdiction_id,
            detail={"code": code, "roles": left.roles},
        )
        session.commit()
        previous = current_user.ctx
        keep = previous is not None and previous.jurisdiction != code
        return mint_session(
            session,
            current_user.db_user,
            sysadmin=current_user.sysadmin,
            requested=previous if keep else None,
            requested_given=keep,
            session_expires_at=current_user.session_expires_at,
        )


class PublicJurisdiction(JurisdictionRef):
    # The roles a user may ask for there (never an administrator role): for the access request form.
    roles: list[str]


@router.get("/jurisdictions/public", response_model=list[PublicJurisdiction])
def public_jurisdictions(response: Response, _user: User = Depends(signed_in_endpoint)) -> list[PublicJurisdiction]:
    """Every enabled, live jurisdiction, by name, with the roles that can be requested in it: what a
    user with no role chooses from on the access request form. One in draft or test is not named
    to outsiders (DIAAT-345, DIAAT-357). Any signed-in user, with or without a role or a context."""
    response.headers["Cache-Control"] = "no-store"
    with Session(get_engine()) as session:
        rows = session.exec(select(Jurisdiction).where(Jurisdiction.enabled, Jurisdiction.stage == "live").order_by(Jurisdiction.name)).all()
    return [PublicJurisdiction(code=row.code, name=row.name, roles=list(REQUESTABLE_ROLES)) for row in rows]


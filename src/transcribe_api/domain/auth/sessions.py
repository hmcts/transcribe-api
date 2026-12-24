"""Sign-in and the BenchNotes session (DIAAT-373, DIAAT-382, DIAAT-386, DIAAT-390).

``sign_in`` finds or creates the user for a verified identity. ``mint_session`` reads their
assignments, picks the context they act in, signs the BenchNotes access token
(domain/auth/app_token.py) and builds the ``MeResponse`` that goes with it: who they are,
what they hold, what they are acting as, and what that lets them do.

Choosing the context (DIAAT-390): there is no default. Exactly one distinct
(jurisdiction, role) pair, and nothing else, is selected automatically; with several the
context stays null until the user chooses (``PUT /api/me/context``); with none the user has
"no access yet". A re-mint carries the session's context over (``X-Requested-Context``),
but only if the user still holds it: otherwise it is null and they choose again.

With ``union_roles`` on (DIAAT-555, DIAAT-551, D1, D22) a user chooses a jurisdiction, not a role: there is one
context per jurisdiction they hold a role in (its ``role`` is the primary one of the roles they hold there),
then one per global assignment, then SystemAdministrator. Exactly one context is selected automatically (a
user with one jurisdiction is not asked, whatever roles they hold there); a requested context is kept by its
jurisdiction. What the token's ``assignments`` claim lists does not change (every pair), so the previous
release reads a token minted by this one. Off, everything above is as before.
SystemAdministrator is never an assignment: it is the ``sysadmin`` flag, copied from the Entra
token at sign-in. Its holder is offered it as one more context (no jurisdiction, after their
assignments), and has the system-level permissions only while acting in it (DIAAT-403).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from sqlmodel import Session, select

from transcribe_api.domain import feature_flags
from transcribe_api.domain.assignments import (
    Assignment,
    distinct_contexts,
    ensure_assignment,
    load_assignments,
)
from transcribe_api.domain.auth import app_token
from transcribe_api.domain.auth.app_token import Context
from transcribe_api.domain.auth.context import roles_acted_in
from transcribe_api.domain.auth.permissions import (
    GLOBAL_ROLES,
    ROLE_JUDGE,
    ROLE_JURISDICTION_ADMIN,
    ROLE_JURISDICTION_SUPER_ADMIN,
    ROLE_LEGAL_TEXT_MANAGER,
    ROLE_SYSTEM_ADMIN,
    STORED_ROLES,
    permissions_for_roles,
    primary_role,
)
from transcribe_api.domain.auth.user_creation import insert_user_or_load_existing
from transcribe_api.domain.auth.user_loading import user_deactivated
from transcribe_api.domain.models_dictation import AccessRequest, AccessRequestRole, Jurisdiction, User

logger = logging.getLogger(__name__)


class JurisdictionRef(BaseModel):
    code: str
    name: str


class UserOut(BaseModel):
    id: UUID
    email: str
    name: str


class AssignedJurisdiction(JurisdictionRef):
    # draft, test or live (DIAAT-345): what the person sees it as, so the chooser can mark one that is not live yet.
    stage: str | None = None


class AssignmentOut(BaseModel):
    jurisdiction: AssignedJurisdiction | None
    role: str


class AccessRequestOut(BaseModel):
    id: UUID
    jurisdiction: JurisdictionRef
    roles: list[str]
    status: Literal["pending", "approved", "rejected", "withdrawn"]
    created_at: datetime
    decided_at: datetime | None
    reason: str | None


class MeResponse(BaseModel):
    user: UserOut
    # ready: acting in a context; choose: has contexts but has not chosen; no_access: nothing
    # to act as.
    status: Literal["ready", "choose", "no_access"]
    assignments: list[AssignmentOut]
    active: AssignmentOut | None
    permissions: list[str]
    # The roles that apply now (D1): with ``union_roles`` on, every role held in the active jurisdiction, and
    # ``permissions`` is their union; off, the one role of ``active``. Empty with no active context. ``active.role``
    # is the primary one. Always present: no other key is removed or renamed (an older web keeps working).
    active_roles: list[str] = []
    pending_requests: list[AccessRequestOut]


class SessionResponse(BaseModel):
    token: str
    expires_at: datetime
    me: MeResponse


# --- sign-in ---------------------------------------------------------------------------


def sign_in(session: Session, *, azure_user_id: str, email: str, name: str, sysadmin: bool = False) -> User:
    """The user for a verified identity, created at their first sign-in (with what was
    assigned to their email beforehand: domain/jurisdictions.enrol_new_user) and given no
    role of their own. ``user.sysadmin`` records the Entra claim of this sign-in (DIAAT-407),
    a deactivated user's included, so that nobody else can switch the account off or on.

    403 ``user_deactivated`` for a deactivated user: signing in never re-creates or re-enables
    them (their row is found by the same ID, and stays as it is)."""
    user = session.exec(select(User).where(User.azure_user_id == azure_user_id)).first()
    if user is None:
        user = insert_user_or_load_existing(
            session, User(email=email, azure_user_id=azure_user_id, name=name or None, sysadmin=sysadmin)
        )
    # Locked and read afresh: an overlapping sign-in with another claim must not be compared with a stale copy.
    user = session.exec(
        select(User).where(User.id == user.id).with_for_update().execution_options(populate_existing=True)
    ).one()
    if name and user.name != name:
        user.name = name
    user.sysadmin = sysadmin
    session.add(user)
    session.commit()
    session.refresh(user)
    if not user.is_active:
        raise user_deactivated()
    return user


# --- the context -----------------------------------------------------------------------

SYSTEM_ADMIN_CONTEXT = Context(jurisdiction=None, role=ROLE_SYSTEM_ADMIN)


def held_pairs(assignments: list[Assignment], sysadmin: bool) -> list[Context]:
    """Every (jurisdiction, role) pair the user holds, then SystemAdministrator for a holder of the Entra role:
    what the token's ``assignments`` claim lists, whatever ``union_roles`` says (so the previous release reads it,
    and ``context.acting_roles`` finds every role held in a jurisdiction)."""
    pairs = distinct_contexts(assignments)
    return [*pairs, SYSTEM_ADMIN_CONTEXT] if sysadmin else pairs


def contexts_of(assignments: list[Assignment], sysadmin: bool, *, union_roles: bool = False) -> list[Context]:
    """The contexts the user may act in: their assignments' pairs, then SystemAdministrator for a holder of the
    Entra role.

    ``union_roles`` on (D1): a jurisdiction is chosen, not a role. One context per jurisdiction the user holds a
    jurisdiction role in, with the primary role of the roles held there, in the order ``load_assignments`` gives
    (by jurisdiction name); then each global assignment as a context of its own (JurisdictionSuperAdministrator,
    "All jurisdictions": a global role is never mixed into a jurisdiction's); then SystemAdministrator."""
    if not union_roles:
        return held_pairs(assignments, sysadmin)
    roles_by_jurisdiction: dict[str, list[str]] = {}
    global_contexts: dict[Context, None] = {}
    for assignment in assignments:
        if assignment.jurisdiction_code is None or assignment.role in GLOBAL_ROLES:
            global_contexts.setdefault(assignment.context, None)
        else:
            roles_by_jurisdiction.setdefault(assignment.jurisdiction_code, []).append(assignment.role)
    contexts = [
        Context(jurisdiction=code, role=primary_role(roles) or roles[0]) for code, roles in roles_by_jurisdiction.items()
    ]
    contexts.extend(global_contexts)
    if sysadmin:
        contexts.append(SYSTEM_ADMIN_CONTEXT)
    return contexts


def select_context(
    contexts: list[Context],
    *,
    requested: Context | None,
    requested_given: bool,
    union_roles: bool = False,
) -> Context | None:
    """The context a minted token carries. ``requested_given``: the caller named one (even
    one that makes no sense): it is kept if the user holds it, and otherwise there is none.
    Not named: the single context, if there is exactly one.

    ``union_roles`` on: a requested context in a jurisdiction (a stored, non-global role) is held when the user
    holds the jurisdiction (it is matched by the jurisdiction: a session that chose ``ET:LegalTextManager``
    before the union keeps ``ET``, with whatever the primary role is now); a global or SystemAdministrator one is
    matched exactly, as before."""
    if requested_given:
        if requested is None:
            return None
        if (
            union_roles
            and requested.jurisdiction is not None
            and requested.role in STORED_ROLES
            and requested.role not in GLOBAL_ROLES
        ):
            return next(
                (
                    context
                    for context in contexts
                    if context.jurisdiction == requested.jurisdiction and context.role not in (*GLOBAL_ROLES, ROLE_SYSTEM_ADMIN)
                ),
                None,
            )
        return requested if requested in contexts else None
    return contexts[0] if len(contexts) == 1 else None


def _out(assignment: Assignment) -> AssignmentOut:
    return AssignmentOut(
        jurisdiction=(
            AssignedJurisdiction(
                code=assignment.jurisdiction_code,
                name=assignment.jurisdiction_name,
                stage=assignment.jurisdiction_stage,
            )
            if assignment.jurisdiction_code is not None
            else None
        ),
        role=assignment.role,
    )


def _active_out(ctx: Context | None, assignments: list[Assignment], session: Session) -> AssignmentOut | None:
    if ctx is None:
        return None
    for assignment in assignments:
        if assignment.context == ctx:
            return _out(assignment)
    if ctx.jurisdiction is None:
        return AssignmentOut(jurisdiction=None, role=ctx.role)
    # The token's context is no longer one of their assignments (removed since it was
    # minted): still what this token acts as, until it is replaced.
    row = session.exec(select(Jurisdiction.name, Jurisdiction.stage).where(Jurisdiction.code == ctx.jurisdiction)).first()
    name, stage = row if row else (None, None)
    return AssignmentOut(
        jurisdiction=AssignedJurisdiction(code=ctx.jurisdiction, name=name or ctx.jurisdiction, stage=stage),
        role=ctx.role,
    )


def pending_requests(session: Session, user_id: UUID) -> list[AccessRequestOut]:
    """The user's access requests that are still pending, oldest first."""
    rows = session.exec(
        select(AccessRequest, Jurisdiction)
        .join(Jurisdiction, Jurisdiction.id == AccessRequest.jurisdiction_id)
        .where(AccessRequest.user_id == user_id, AccessRequest.status == "pending")
        .order_by(AccessRequest.created_at)
    ).all()
    out = []
    for request, jurisdiction in rows:
        roles = sorted(
            session.exec(select(AccessRequestRole.role).where(AccessRequestRole.access_request_id == request.id)).all()
        )
        out.append(
            AccessRequestOut(
                id=request.id,
                jurisdiction=JurisdictionRef(code=jurisdiction.code, name=jurisdiction.name),
                roles=roles,
                status=request.status,
                created_at=request.created_at,
                decided_at=request.decided_at,
                reason=request.reason,
            )
        )
    return out


def build_me(
    session: Session,
    user: User,
    *,
    sysadmin: bool,
    ctx: Context | None,
    assignments: list[Assignment] | None = None,
    union_roles: bool = False,
    active_roles: tuple[str, ...] | None = None,
) -> MeResponse:
    """The ``MeResponse``: the pairs the user holds (their assignments, read now, and
    SystemAdministrator for a holder of the Entra role), the context given (the token's), and the
    permissions of the roles that apply in it: that context's role only, or with ``union_roles`` on the union
    of the roles held in its jurisdiction (``active_roles``, which is also answered).

    ``active_roles``: the roles that apply, when the caller knows them from the token (``GET /api/me/permissions``
    answers what the token authorises, so a role changed since is reflected at the next mint, BD-B). Left out
    they are derived from the assignments just read (a mint)."""
    if assignments is None:
        assignments = load_assignments(session, user.id)
    if ctx is not None:
        status = "ready"
    elif assignments or sysadmin:
        status = "choose"
    else:
        status = "no_access"
    listed = [_out(assignment) for assignment in assignments]
    if sysadmin:
        listed.append(AssignmentOut(jurisdiction=None, role=ROLE_SYSTEM_ADMIN))
    if active_roles is None:
        active_roles = roles_acted_in(ctx, [assignment.context for assignment in assignments], union_roles)
    return MeResponse(
        user=UserOut(id=user.id, email=user.email, name=user.name or user.email),
        status=status,
        assignments=listed,
        active=_active_out(ctx, assignments, session),
        permissions=permissions_for_roles(active_roles, sysadmin),
        active_roles=list(active_roles),
        pending_requests=pending_requests(session, user.id),
    )


def mint_session(
    session: Session,
    user: User,
    *,
    sysadmin: bool,
    requested: Context | None = None,
    requested_given: bool = False,
    chosen: Context | None = None,
    session_expires_at: datetime | None = None,
    union_roles: bool | None = None,
) -> SessionResponse:
    """Read the user's assignments, pick the context, sign a token, and say who they are.

    ``chosen``: a context the caller has already checked against the assignments (the user
    asked for it: PUT /api/me/context). Otherwise it is ``requested`` / the auto rule
    (``select_context``).

    ``session_expires_at``: set by every mint that is not a sign-in (a context change, leaving a
    jurisdiction), to the presenting token's: the new token never outlives it (``app_token.mint``).
    Only a sign-in, which verified an Entra token, starts a new session.

    ``union_roles``: the flag (D1); read here when the caller does not say. On, the contexts are one per
    jurisdiction (``contexts_of``), while the token's ``assignments`` still lists every pair."""
    if union_roles is None:
        union_roles = feature_flags.is_union_roles_enabled()
    assignments = load_assignments(session, user.id)
    contexts = contexts_of(assignments, sysadmin, union_roles=union_roles)
    ctx = (
        chosen
        if chosen is not None
        else select_context(
            contexts, requested=requested, requested_given=requested_given, union_roles=union_roles
        )
    )
    token, expires_at = app_token.mint(
        user.id,
        sysadmin=sysadmin,
        assignments=held_pairs(assignments, sysadmin),
        ctx=ctx,
        name=user.name or "",
        session_expires_at=session_expires_at,
    )
    return SessionResponse(
        token=token,
        expires_at=expires_at,
        me=build_me(session, user, sysadmin=sysadmin, ctx=ctx, assignments=assignments, union_roles=union_roles),
    )


@dataclass(frozen=True)
class SignInIdentity:
    """A verified identity at sign-in: from an Entra ID token, or a local dev persona."""

    azure_user_id: str
    email: str
    name: str
    sysadmin: bool
    # The fixed user of a PR preview (domain/auth/token_auth.py): given every role at sign-in.
    preview: bool = False


def ensure_preview_assignments(session: Session, user: User) -> None:
    """A PR preview has no Entra and no administrator to give anyone a role, so its fixed user
    is given every role (DIAAT-399, DIAAT-373): JurisdictionSuperAdministrator, and
    JurisdictionAdministrator, Judge and LegalTextManager in every jurisdiction.
    Idempotent: what is already held is left alone, and a jurisdiction created since is added
    at the next sign-in. Only ever called for the preview user (``SignInIdentity.preview``)."""
    ensure_assignment(session, role=ROLE_JURISDICTION_SUPER_ADMIN, jurisdiction_id=None, user_id=user.id)
    for jurisdiction_id in session.exec(select(Jurisdiction.id)).all():
        for role in (ROLE_JURISDICTION_ADMIN, ROLE_JUDGE, ROLE_LEGAL_TEXT_MANAGER):
            ensure_assignment(session, role=role, jurisdiction_id=jurisdiction_id, user_id=user.id)
    session.commit()

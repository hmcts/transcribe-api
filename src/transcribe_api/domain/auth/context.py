"""The context a request is made in (DIAAT-390): errors, advisory headers, audit stamping.

A user acts in one (jurisdiction, role) context at a time, chosen after sign-in and carried
in the BenchNotes token (domain/auth/app_token.py). Around it:

* ``context_required`` (403): a route that needs a context was reached with none chosen.
* ``context_changed`` (409): the browser sends ``X-Jurisdiction: <code|->`` and ``X-Role:
  <role>`` for the context its tab is in. They are advisory: absent is fine, but if present
  and different from the token's context, the tab is stale (another tab switched) and must
  not act: it reloads. With ``union_roles`` on (D1) an ``X-Role`` that is any role the user holds
  in the context's jurisdiction is not stale (the token's role is the primary one).
* ``X-Requested-Context: <jurisdiction|->:<role>``: sent when a new token is minted, so the
  session keeps the context it chose; honoured only if the user still holds it (with the union:
  if they hold the jurisdiction: the role is not part of the choice).
* the context an audit row is stamped with (``record_audit``): set per request by the auth
  dependency, read where the row is built.
"""

from __future__ import annotations

from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import dataclass, replace
from uuid import UUID

from fastapi import HTTPException, Request

from transcribe_api.domain.auth.app_token import Context
from transcribe_api.domain.auth.permissions import (
    CONTEXT_ROLES,
    GLOBAL_ROLES,
    PRIMARY_ROLE_ORDER,
    ROLE_PERMISSIONS,
    ROLE_SYSTEM_ADMIN,
    STORED_ROLES,
    SYSTEM_ADMIN_PERMISSIONS,
)

CONTEXT_REQUIRED = "context_required"
CONTEXT_CHANGED = "context_changed"
CONTEXT_NOT_AVAILABLE = "context_not_available"

HEADER_JURISDICTION = "X-Jurisdiction"
HEADER_ROLE = "X-Role"
HEADER_REQUESTED_CONTEXT = "X-Requested-Context"
# The header's spelling of "no jurisdiction" (a global role, or SystemAdministrator).
GLOBAL = "-"
# The roles by their lower-case spelling, for the header (X-Requested-Context is matched like the advisory
# X-Jurisdiction: without regard to case).
_ROLES_BY_LOWER_CASE = {role.lower(): role for role in CONTEXT_ROLES}


def error(status_code: int, code: str, message: str) -> HTTPException:
    """The API's error shape: ``{"detail": {"code": ..., "message": ...}}``."""
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


def context_required() -> HTTPException:
    return error(403, CONTEXT_REQUIRED, "Choose the jurisdiction and role you are working as first.")


def context_changed() -> HTTPException:
    return error(409, CONTEXT_CHANGED, "The jurisdiction or role you are working as has changed. Reload the page.")


def context_not_available() -> HTTPException:
    return error(403, CONTEXT_NOT_AVAILABLE, "You do not hold that role there.")


def format_context(ctx: Context) -> str:
    """``<jurisdiction|->:<role>``: the value of X-Requested-Context."""
    return f"{ctx.jurisdiction or GLOBAL}:{ctx.role}"


def parse_requested_context(value: str | None) -> Context | None:
    """The context named by X-Requested-Context, or None if the header is absent or not of
    the form ``<jurisdiction|->:<role>`` (the caller then treats it as not held). The jurisdiction code
    and the role are matched without regard to case."""
    if not value or ":" not in value:
        return None
    jurisdiction, _, role = value.strip().rpartition(":")
    jurisdiction, role = jurisdiction.strip(), role.strip()
    if not jurisdiction or not role:
        return None
    return Context(
        jurisdiction=None if jurisdiction == GLOBAL else jurisdiction.upper(),
        role=_ROLES_BY_LOWER_CASE.get(role.lower(), role),
    )


def _held_here(ctx: Context, assignments: Iterable[Context]) -> set[str]:
    """The stored, non-global roles in ``assignments`` held in ``ctx``'s jurisdiction (compared upper-case), and
    ``ctx.role`` itself. Only for a context in a jurisdiction whose role is a stored, non-global one."""
    jurisdiction = (ctx.jurisdiction or "").upper()
    held = {ctx.role}
    for assignment in assignments:
        if (
            (assignment.jurisdiction or "").upper() == jurisdiction
            and assignment.role in STORED_ROLES
            and assignment.role not in GLOBAL_ROLES
        ):
            held.add(assignment.role)
    return held


def _is_jurisdiction_context(ctx: Context) -> bool:
    return bool(ctx.jurisdiction) and ctx.role in STORED_ROLES and ctx.role not in GLOBAL_ROLES


def roles_acted_in(ctx: Context | None, assignments: Iterable[Context], union_roles: bool) -> tuple[str, ...]:
    """The roles that apply to someone acting in ``ctx`` who holds ``assignments``: ``()`` with no context;
    ``(ctx.role,)`` with ``union_roles`` off, or in a global or the SystemAdministrator context (a global role is
    never mixed into a jurisdiction's, nor a jurisdiction's into a global one); with it on and ``ctx`` in a
    jurisdiction, every stored, non-global role held in that jurisdiction, in ``STORED_ROLES`` order, once each.
    A pure function of its arguments: ``acting_roles`` (the token's assignments) and ``sessions.build_me`` (the
    assignments read just now) both come here."""
    if ctx is None:
        return ()
    if not union_roles or not _is_jurisdiction_context(ctx):
        return (ctx.role,)
    held = _held_here(ctx, assignments)
    return tuple(role for role in STORED_ROLES if role in held)


def held_in_jurisdiction(assignments: Iterable[Context], jurisdiction: str) -> tuple[str, ...]:
    """The stored, non-global roles held in ``jurisdiction`` (a code, any case), in ``STORED_ROLES`` order: empty
    when the user holds none there (the jurisdiction is not theirs)."""
    wanted = jurisdiction.upper()
    held = {
        assignment.role
        for assignment in assignments
        if (assignment.jurisdiction or "").upper() == wanted
        and assignment.role in STORED_ROLES
        and assignment.role not in GLOBAL_ROLES
    }
    return tuple(role for role in STORED_ROLES if role in held)


def role_header_is_another_held_role(request: Request, ctx: Context, assignments: Iterable[Context]) -> bool:
    """Whether the tab's ``X-Role`` names a role other than the token's context role that the user holds in the
    context's jurisdiction: the only case in which whether ``union_roles`` is on decides the answer of
    ``check_advisory_headers`` (the caller reads the flag only then)."""
    role = request.headers.get(HEADER_ROLE)
    if role is None or role.strip() == ctx.role or not _is_jurisdiction_context(ctx):
        return False
    return role.strip() in held_in_jurisdiction(assignments, ctx.jurisdiction or "")


def check_advisory_headers(
    request: Request,
    ctx: Context | None,
    *,
    assignments: Iterable[Context] = (),
    union_roles: bool = False,
) -> None:
    """409 ``context_changed`` if the tab's X-Jurisdiction or X-Role, when sent, differ
    from the token's context. Absent headers are fine; so is no context (nothing to
    differ from: the route refuses it, or does not need one).

    ``union_roles`` on (D1): the token's context role is the primary one of the roles the user holds in the
    jurisdiction, and a tab that chose another of them (before the union, or by an older web) is not stale: an
    ``X-Role`` that is any role held in the context's jurisdiction (``assignments``, the token's) is fine. A role
    not held there is still 409. Off, or in a global or the SystemAdministrator context: the role must be the
    context's."""
    if ctx is None:
        return
    jurisdiction = request.headers.get(HEADER_JURISDICTION)
    if jurisdiction is not None:
        wanted = None if jurisdiction.strip() == GLOBAL else jurisdiction.strip().upper()
        if wanted != ctx.jurisdiction:
            raise context_changed()
    role = request.headers.get(HEADER_ROLE)
    if role is not None and role.strip() != ctx.role:
        if union_roles and role_header_is_another_held_role(request, ctx, assignments):
            return
        raise context_changed()


def context_of(user: object) -> Context | None:
    """The (jurisdiction, role) the BenchNotes token says ``user`` acts in, as the auth dependency
    attached it (``AuthenticatedUser.ctx``); None until chosen. The one place that reads it:
    the permission checks (authorisation.py) and the jurisdiction lookup (jurisdictions.py) both
    come here, and tests replace it."""
    return getattr(user, "ctx", None)


def sysadmin_of(user: object) -> bool:
    """Whether ``user`` acts as SystemAdministrator: the token says they hold the Entra role
    (``AuthenticatedUser.sysadmin``) and its context is the SystemAdministrator one. Holding the
    role while acting in another context gives nothing of it (DIAAT-403)."""
    ctx = context_of(user)
    return bool(getattr(user, "sysadmin", False)) and ctx is not None and ctx.role == ROLE_SYSTEM_ADMIN


def acting_roles(user: object) -> tuple[str, ...]:
    """The roles whose permissions apply to ``user``'s request (``union_roles``, D1).

    Flag off (``user.union_roles`` false, the default), or no context: ``(ctx.role,)`` or ``()``: one role per
    request, as always. Flag on and the context is a jurisdiction and a stored, non-global role: every role of
    the token's ``assignments`` held in that jurisdiction (compared upper-case), plus ``ctx.role``, in
    ``STORED_ROLES`` order, once each. A global context (JurisdictionSuperAdministrator) or the
    SystemAdministrator context: ``(ctx.role,)``: a global role is never mixed into a jurisdiction's, nor a
    jurisdiction's into a global one. Reads the token's assignments only, never the database (the token design:
    no read to authorise a request)."""
    return roles_acted_in(
        context_of(user), getattr(user, "assignments", ()) or (), bool(getattr(user, "union_roles", False))
    )


def authorising_role(user: object, wanted: tuple[str, ...]) -> str | None:
    """Of the roles ``user`` acts in, the one that authorises a route that accepts one of the permissions
    ``wanted``: the first, in ``PRIMARY_ROLE_ORDER`` (Judge, JurisdictionAdministrator, LegalTextManager) and then
    any other in the order held, whose permissions contain one of them; None if none does. A single stored role
    so that the audit history and role history keep reading one role."""
    roles = acting_roles(user)
    ordered = [role for role in PRIMARY_ROLE_ORDER if role in roles] + [
        role for role in roles if role not in PRIMARY_ROLE_ORDER
    ]
    for role in ordered:
        if role == ROLE_SYSTEM_ADMIN:
            granted = SYSTEM_ADMIN_PERMISSIONS if sysadmin_of(user) else frozenset()
        else:
            granted = ROLE_PERMISSIONS.get(role, frozenset())
        if granted & set(wanted):
            return role
    return None


@dataclass(frozen=True)
class AuditContext:
    """The context a row is stamped with: the active jurisdiction (its ID: None for a
    global role or where it could not be resolved), the role that authorised the action
    (``role``: the primary role until a permission check names the one that authorised the route,
    ``restamp_authorising_role``) and the set of roles that applied (``roles``, D1 (2): one role with
    ``union_roles`` off; empty where the caller built the context without them, read as ``(role,)``)."""

    jurisdiction_id: UUID | None
    role: str | None
    roles: tuple[str, ...] = ()


_audit_context: ContextVar[AuditContext | None] = ContextVar("audit_context", default=None)


def set_audit_context(context: AuditContext | None) -> None:
    """Set by the auth dependency, for the rest of the request (and the audit rows
    written in it)."""
    _audit_context.set(context)


def restamp_authorising_role(role: str | None) -> None:
    """After a permission check passed: the rows written for the rest of the request carry ``role``, the role
    that authorised this route, as ``active_role`` (the set of roles and the jurisdiction are kept). Does nothing
    with no audit context (a worker, a test that stamped none): such rows keep their nulls, and with no role to
    name. Same ContextVar as ``set_audit_context``, so it is seen by the handler (async or threadpool) and by
    ``AuditedAction``, which reads the context when it is built."""
    current = _audit_context.get()
    if current is None or role is None:
        return
    _audit_context.set(replace(current, role=role))


def audit_context_fields() -> dict[str, object]:
    """``active_jurisdiction_id``, ``active_role`` and ``active_roles`` for an audit_log row: those of the
    request being served, or nulls (no request, no context chosen, a worker). ``active_roles`` is the list of
    roles that applied; for a context built without them, the one role of ``active_role``."""
    context = _audit_context.get()
    if context is None:
        return {"active_jurisdiction_id": None, "active_role": None, "active_roles": None}
    roles = list(context.roles) or ([context.role] if context.role else None)
    return {
        "active_jurisdiction_id": context.jurisdiction_id,
        "active_role": context.role,
        "active_roles": roles,
    }

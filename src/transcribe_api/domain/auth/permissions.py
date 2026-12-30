"""BenchNotes roles and permissions (DIAAT-373, DIAAT-376): the one role -> permission map.

Roles
-----
``Judge``, ``LegalTextManager``, ``JurisdictionAdministrator`` and
``JurisdictionSuperAdministrator`` are stored (``role_assignment``). A Judge, a
LegalTextManager and a JurisdictionAdministrator hold their role in one jurisdiction;
the JurisdictionSuperAdministrator is global.

``SystemAdministrator`` is never stored: it comes only from the Entra ``roles`` claim and is
copied into the BenchNotes token as ``sysadmin`` when the token is minted. A holder is offered
it as a context of its own (no jurisdiction), and has the system-level permissions only while
acting in it (DIAAT-403): acting as any other role, they have that role's permissions and no
more, like anyone else. It is invisible to everyone else (never assignable, never listed). Sign-in records
the claim in ``user.sysadmin`` (DIAAT-407) only so that nobody can deactivate the account; it grants nothing.

Responsibilities (DIAAT-406): the SystemAdministrator appoints JurisdictionSuperAdministrators; the
JurisdictionSuperAdministrator manages jurisdictions (their settings and screen wording), appoints their
JurisdictionAdministrators, deactivates and reactivates any user account (``accounts.manage``) and reads
the role history of every jurisdiction; a JurisdictionAdministrator manages its jurisdiction's users (Judge and
LegalTextManager), templates and access requests; a LegalTextManager its Document Content (hearing types,
legal frameworks, anonymity); a Judge dictates and transcribes. Every role a user acts in is one they were
given: none is derived from another. A user holds any combination of roles in any number of jurisdictions,
each assignment naming one jurisdiction (or none, for the global role).

``Normal`` is gone (merged into Judge).

Permissions are not in the token: they are derived here from the token's active role
(``permissions_for``), so the map has one home and a change to it
needs no re-issue of tokens. ``recording.any.*`` and ``dictation.any.read`` are granted
to no role; they exist so that a test can prove nobody has them.
"""

from __future__ import annotations

ROLE_JUDGE = "Judge"
ROLE_LEGAL_TEXT_MANAGER = "LegalTextManager"
ROLE_JURISDICTION_ADMIN = "JurisdictionAdministrator"
ROLE_JURISDICTION_SUPER_ADMIN = "JurisdictionSuperAdministrator"
ROLE_SYSTEM_ADMIN = "SystemAdministrator"

# The roles that can be stored, and so held in a context.
STORED_ROLES: tuple[str, ...] = (
    ROLE_JUDGE,
    ROLE_LEGAL_TEXT_MANAGER,
    ROLE_JURISDICTION_ADMIN,
    ROLE_JURISDICTION_SUPER_ADMIN,
)
# The roles a context can be acted in: the stored ones, and SystemAdministrator for a holder of
# the Entra role (with no jurisdiction).
CONTEXT_ROLES: tuple[str, ...] = (*STORED_ROLES, ROLE_SYSTEM_ADMIN)
# Stored roles that apply to every jurisdiction: held with no jurisdiction.
GLOBAL_ROLES: tuple[str, ...] = (ROLE_JURISDICTION_SUPER_ADMIN,)
# The roles that can be in a jurisdiction's test group (``role_assignment.tester``): its
# administrators see a jurisdiction and its templates in test anyway.
TESTER_ROLES: tuple[str, ...] = (ROLE_JUDGE, ROLE_LEGAL_TEXT_MANAGER)
# Roles a user may ask for (access requests): never an administrator role.
REQUESTABLE_ROLES: tuple[str, ...] = (ROLE_JUDGE, ROLE_LEGAL_TEXT_MANAGER)

# Every permission, in the order the API lists them.
PERMISSIONS: tuple[str, ...] = (
    "app.access",
    "context.switch",
    "access.request",
    "access.approve",
    "dictation.use",
    "recording.upload",
    "recording.own",
    "documents.export",
    "recording.audit.read",
    "hearing.own",
    "recording.any.read",
    "recording.any.edit",
    "recording.any.delete",
    "dictation.any.read",
    "admin.access",
    "legal_text.manage",
    "templates.manage",
    "document_content.read",
    "document_content.write",
    "users.manage",
    "accounts.manage",
    "jurisdiction_admin.assign",
    "jurisdiction_super_admin.assign",
    "role_audit.read",
    "jurisdiction.create",
    "jurisdictions.manage",
    "jurisdiction.wording.edit",
    "jurisdiction.features",
    "feature_flags.manage",
    "system.settings",
    "security.alert_test",
    "feedback.read",
    "translation.use",
)

_COMMON = {"app.access", "context.switch", "access.request"}

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    ROLE_JUDGE: frozenset(
        _COMMON
        | {
            "dictation.use",
            "recording.upload",
            "recording.own",
            "documents.export",
            "recording.audit.read",
            "hearing.own",
            "document_content.read",
            "translation.use",
        }
    ),
    ROLE_LEGAL_TEXT_MANAGER: frozenset(
        _COMMON
        | {
            "admin.access",
            "legal_text.manage",
            "document_content.read",
            "document_content.write",
        }
    ),
    ROLE_JURISDICTION_ADMIN: frozenset(
        _COMMON
        | {
            "admin.access",
            "users.manage",
            "access.approve",
            "role_audit.read",
            "templates.manage",
        }
    ),
    ROLE_JURISDICTION_SUPER_ADMIN: frozenset(
        _COMMON
        | {
            "admin.access",
            "accounts.manage",
            "role_audit.read",
            "jurisdiction.create",
            "jurisdictions.manage",
            "jurisdiction.wording.edit",
            "jurisdiction.features",
            "jurisdiction_admin.assign",
        }
    ),
}

# The SystemAdministrator context's: only while acting as SystemAdministrator.
SYSTEM_ADMIN_PERMISSIONS: frozenset[str] = frozenset(
    {
        "admin.access",
        "feature_flags.manage",
        "system.settings",
        "security.alert_test",
        "jurisdiction_super_admin.assign",
        "feedback.read",
    }
)

# Permissions that apply to a jurisdiction (DIAAT-391, DIAAT-394): held by a role of a jurisdiction
# only in the jurisdiction it is acting in, and by the global JurisdictionSuperAdministrator in every one.
# Checked by ``authorisation.assert_jurisdiction_in_scope`` wherever a route names the
# jurisdiction it works on.
JURISDICTION_SCOPED_PERMISSIONS: frozenset[str] = frozenset(
    {
        "users.manage",
        "jurisdictions.manage",
        "jurisdiction.wording.edit",
        "jurisdiction.features",
        "templates.manage",
        "access.approve",
        "role_audit.read",
    }
)

# Permissions no role has.
UNGRANTED_PERMISSIONS: frozenset[str] = frozenset(PERMISSIONS) - set().union(
    SYSTEM_ADMIN_PERMISSIONS, *ROLE_PERMISSIONS.values()
)


def permissions_for(role: str | None, sysadmin: bool = False) -> list[str]:
    """The permissions of the active ``role`` only (None: no active context, none). The
    SystemAdministrator role's need ``sysadmin``, the Entra role, as well. In ``PERMISSIONS``
    order; empty for a role that is not a context role (a token cannot make one up)."""
    if role == ROLE_SYSTEM_ADMIN:
        granted: frozenset[str] = SYSTEM_ADMIN_PERMISSIONS if sysadmin else frozenset()
    else:
        granted = ROLE_PERMISSIONS.get(role or "", frozenset())
    return [permission for permission in PERMISSIONS if permission in granted]


# The order in which one role is chosen out of several held in a jurisdiction, wherever a single role is still
# needed (union_roles, D1): the one shown as "the role", and the one recorded as having authorised an action
# (the first of these that holds a permission the route accepts). Roles not listed come after, in the order given.
PRIMARY_ROLE_ORDER: tuple[str, ...] = (ROLE_JUDGE, ROLE_JURISDICTION_ADMIN, ROLE_LEGAL_TEXT_MANAGER)


def permissions_for_roles(roles: tuple[str, ...] | list[str], sysadmin: bool = False) -> list[str]:
    """The union of the permissions of ``roles``, the roles one holds in the jurisdiction one acts in
    (``union_roles``, D1), in ``PERMISSIONS`` order. A role that is not a stored role contributes nothing (a token
    cannot make one up). SystemAdministrator contributes its own permissions only when it is the only role given
    and ``sysadmin`` (the Entra role) is true: it is a context of its own and never part of a union. With one
    role this is exactly ``permissions_for``."""
    held = set(roles)
    granted: set[str] = set()
    if held == {ROLE_SYSTEM_ADMIN}:
        if sysadmin:
            granted |= SYSTEM_ADMIN_PERMISSIONS
    else:
        for role in held:
            granted |= ROLE_PERMISSIONS.get(role, frozenset())
    return [permission for permission in PERMISSIONS if permission in granted]


def primary_role(roles: tuple[str, ...] | list[str]) -> str | None:
    """The one role to show or store where a single role is still needed: the first of ``roles`` in
    ``PRIMARY_ROLE_ORDER`` (Judge first), else the first given; None for none."""
    for role in PRIMARY_ROLE_ORDER:
        if role in roles:
            return role
    return roles[0] if roles else None


def role_needs_jurisdiction(role: str) -> bool:
    """Whether the stored role is held within a jurisdiction (all but the global one)."""
    return role in STORED_ROLES and role not in GLOBAL_ROLES


# Who may assign which stored roles (contract s1, "Assignment rules"): the roles a caller
# acting as ``role`` may give or take away, to others or to themselves (DIAAT-406): a
# JurisdictionAdministrator Judge and LegalTextManager, a JurisdictionSuperAdministrator
# JurisdictionAdministrator, a SystemAdministrator JurisdictionSuperAdministrator.
# Phase 4 enforces the rules per request; this is the list GET /admin/roles shows.
_ASSIGNABLE_BY_ROLE: dict[str, tuple[str, ...]] = {
    ROLE_JURISDICTION_ADMIN: (ROLE_JUDGE, ROLE_LEGAL_TEXT_MANAGER),
    ROLE_JURISDICTION_SUPER_ADMIN: (ROLE_JURISDICTION_ADMIN,),
}
_ASSIGNABLE_BY_SYSADMIN: tuple[str, ...] = (ROLE_JURISDICTION_SUPER_ADMIN,)


def assignable_roles(role: str | None, sysadmin: bool = False) -> list[str]:
    """The stored roles a caller acting as ``role`` may assign, in ``STORED_ROLES``
    order (acting as SystemAdministrator needs ``sysadmin`` too). Never SystemAdministrator:
    nobody can grant it, and it is not a stored role."""
    if role == ROLE_SYSTEM_ADMIN:
        granted: tuple[str, ...] = _ASSIGNABLE_BY_SYSADMIN if sysadmin else ()
    else:
        granted = _ASSIGNABLE_BY_ROLE.get(role or "", ())
    return [r for r in STORED_ROLES if r in granted]


def assignable_roles_for(roles: tuple[str, ...] | list[str], sysadmin: bool = False) -> list[str]:
    """The stored roles a caller acting as ``roles`` (the union, D1) may assign: the union of what each role may
    assign (``assignable_roles``), in ``STORED_ROLES`` order. With one role this is ``assignable_roles``."""
    granted: set[str] = set()
    for role in roles:
        granted.update(assignable_roles(role, sysadmin))
    return [role for role in STORED_ROLES if role in granted]

"""Users who hold several roles, and what they should be allowed (DIAAT-555, D1 (4); not a test module).

Fixtures for the union of roles. ``backend-10-union-evaluation`` builds the evaluation and its tests on
these; ``test_role_union_parity.py`` uses them first, with the union off, to prove they reproduce today's
answers before any code changes.

* ``SUBSETS``: the seven non-empty subsets of the three roles a user can hold in one jurisdiction. The
  matrix is over **three** roles, not four (BD-A): D1 names a "JudicialAssistant" that does not exist in
  code (JA is JurisdictionAdministrator), and the two global roles are never part of a union.
* ``expected_permissions(subset)``: what a user holding exactly that subset in the jurisdiction they act in
  should have. It is a plain set union of the contract's role map (``CONTRACT_ROLE_MAP``, the test suite's
  own copy of ``authz-contract.md``), **not** a call to ``permissions_for_roles`` or ``permissions_for``, so
  the implementation is checked by something that is not itself.
* ``build_user`` and the ``*_user`` helpers: authenticated users the auth dependencies would hand a route
  (the same classes ``test_permission_matrix.user_for`` builds), holding the assignments you give and acting
  in the context you give, for the dictation area or the recording area.
"""

from __future__ import annotations

import dataclasses
from itertools import combinations
from uuid import uuid4

from tests.unit.test_permissions import CONTRACT_PERMISSIONS, CONTRACT_ROLE_MAP, CONTRACT_SYSADMIN
from transcribe_api.domain.auth.app_token import Context
from transcribe_api.domain.auth.auth_models_dictation import AuthenticatedUser as DictationUser
from transcribe_api.domain.auth.auth_models_recording import AuthenticatedUser as RecordingUser
from transcribe_api.domain.models_dictation import User as DbUser

JUDGE = "Judge"
LEGAL_TEXT_MANAGER = "LegalTextManager"
JURISDICTION_ADMIN = "JurisdictionAdministrator"
SUPER_ADMIN = "JurisdictionSuperAdministrator"
SYSTEM_ADMIN = "SystemAdministrator"

# The roles a person can hold side by side in one jurisdiction, in the order the API lists stored roles.
UNION_ROLES: tuple[str, ...] = (JUDGE, LEGAL_TEXT_MANAGER, JURISDICTION_ADMIN)
GLOBAL_ROLES: tuple[str, ...] = (SUPER_ADMIN, SYSTEM_ADMIN)

# Every non-empty subset of UNION_ROLES: 3 singles, 3 pairs, 1 triple.
SUBSETS: tuple[tuple[str, ...], ...] = tuple(
    subset for size in range(1, len(UNION_ROLES) + 1) for subset in combinations(UNION_ROLES, size)
)

# The permissions that belong only to a Judge's own recordings and dictation (separation of duties: nobody
# gains them but through the Judge role).
OWN_DATA_PERMISSIONS = frozenset(
    {"dictation.use", "recording.upload", "recording.own", "documents.export", "recording.audit.read", "hearing.own"}
)
# Held by a global role only: never part of a jurisdiction's union.
GLOBAL_ONLY_PERMISSIONS = frozenset(
    {
        "accounts.manage",
        "jurisdiction.create",
        "jurisdictions.manage",
        "jurisdiction.wording.edit",
        "jurisdiction.features",
        "jurisdiction_admin.assign",
        "jurisdiction_super_admin.assign",
        "feature_flags.manage",
        "system.settings",
        "security.alert_test",
        "feedback.read",
    }
)

# The jurisdictions used by the fixtures.
ACTING = "ET"
OTHER = "IAC"


def subset_id(subset: tuple[str, ...]) -> str:
    """A readable test id: ``Judge+LegalTextManager``."""
    return "+".join(subset)


def expected_permissions(subset: tuple[str, ...] | frozenset[str], *, sysadmin: bool = False) -> frozenset[str]:
    """What holding exactly ``subset`` in the jurisdiction one acts in gives, by the contract's map.

    A union of the stored roles' permissions. A global role (JurisdictionSuperAdministrator,
    SystemAdministrator) is a context of its own and is never part of a union: it may be asked about alone
    only, and asking about it together with another role raises ``ValueError`` (a test that did so would be
    asserting a mix the policy forbids). SystemAdministrator's permissions need ``sysadmin``, the Entra role.
    An unknown role adds nothing.
    """
    roles = set(subset)
    if roles & set(GLOBAL_ROLES) and len(roles) > 1:
        msg = f"global roles are never part of a union: {sorted(roles)}"
        raise ValueError(msg)
    if roles == {SYSTEM_ADMIN}:
        return frozenset(CONTRACT_SYSADMIN) if sysadmin else frozenset()
    granted: set[str] = set()
    for role in roles:
        granted |= set(CONTRACT_ROLE_MAP.get(role, ()))
    return frozenset(granted)


def expected_allowed(
    subset: tuple[str, ...], route_permissions: frozenset[str] | set[str], *, sysadmin: bool = False
) -> bool:
    """Whether a route that accepts any one of ``route_permissions`` is reached by this subset."""
    return bool(expected_permissions(subset, sysadmin=sysadmin) & set(route_permissions))


def contract_permissions_in_order(permissions: frozenset[str] | set[str]) -> list[str]:
    """``permissions`` in the order the contract lists them (the order the API returns them in)."""
    return [permission for permission in CONTRACT_PERMISSIONS if permission in permissions]


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------


def holds(*pairs: tuple[str | None, str]) -> tuple[Context, ...]:
    """Assignments from ``(jurisdiction, role)`` pairs (jurisdiction None for a global role)."""
    return tuple(Context(jurisdiction, role) for jurisdiction, role in pairs)


def build_user(
    area: str,
    *,
    assignments: tuple[Context, ...],
    acting: Context | None,
    sysadmin: bool = False,
    name: str = "union-user",
    union_roles: bool = False,
):
    """The authenticated user the auth dependency would hand a route in ``area`` ("dictation" or "recording").

    ``union_roles`` sets the flag on the user once the field exists (``backend-10``: the dependency reads the
    flag once and sets it on the user). Until then it can only be False, and asking for True is an error, so
    a test of the union cannot silently run with the union off.
    """
    cls = DictationUser if area == "dictation" else RecordingUser
    db_user = DbUser(id=uuid4(), email=f"{name}@example.test", azure_user_id=str(uuid4()))
    user = cls(db_user=db_user, ctx=acting, sysadmin=sysadmin, assignments=assignments)
    if "union_roles" in {field.name for field in dataclasses.fields(cls)}:
        user.union_roles = union_roles
    elif union_roles:
        msg = "the user class has no union_roles field yet (backend-10 adds it)"
        raise AssertionError(msg)
    return user


def user_holding(
    subset: tuple[str, ...],
    area: str,
    *,
    acting_in: str = ACTING,
    acting_as: str | None = None,
    also: tuple[Context, ...] = (),
    union_roles: bool = False,
):
    """A user who holds every role of ``subset`` in ``acting_in`` (and ``also``, for example other
    jurisdictions), acting there.

    ``acting_as`` is the role in the token's context (``ctx.role``). It defaults to the first of the subset, in
    ``UNION_ROLES`` order; with the union off it is the only role whose permissions apply. With the union on
    ``ctx.role`` is the primary role (Judge first), which is the same default.
    """
    role = acting_as or subset[0]
    assert role in subset, (role, subset)
    assignments = tuple(Context(acting_in, held) for held in subset) + also
    return build_user(
        area,
        assignments=assignments,
        acting=Context(acting_in, role),
        name=f"holds-{subset_id(subset)}",
        union_roles=union_roles,
    )


def single_role_user(role: str, area: str, *, union_roles: bool = False):
    """A user who holds one role and acts in it: the callers of today's matrix.

    ``SystemAdministrator`` is the Entra role (``sysadmin``) acting in its own context; the
    JurisdictionSuperAdministrator holds the global role and acts in it (no jurisdiction).
    """
    if role == SYSTEM_ADMIN:
        ctx = Context(None, SYSTEM_ADMIN)
        return build_user(area, assignments=(), acting=ctx, sysadmin=True, name=role, union_roles=union_roles)
    ctx = Context(None, role) if role == SUPER_ADMIN else Context(ACTING, role)
    return build_user(area, assignments=(ctx,), acting=ctx, name=role, union_roles=union_roles)


def judge_and_ltm_in_one_judge_in_other(area: str, *, acting_in: str, union_roles: bool = False):
    """Judge + LegalTextManager in ``ACTING`` and only Judge in ``OTHER``, acting in ``acting_in``
    (the acceptance example of S-1.1 and analyst 9)."""
    held = holds((ACTING, JUDGE), (ACTING, LEGAL_TEXT_MANAGER), (OTHER, JUDGE))
    return build_user(area, assignments=held, acting=Context(acting_in, JUDGE), name="split", union_roles=union_roles)


def super_administrator_who_is_also_a_judge(area: str, *, acting: Context, union_roles: bool = False):
    """A JurisdictionSuperAdministrator (global) who also holds Judge in ``ACTING``, acting in ``acting``
    (either the global context or the ``ACTING`` jurisdiction)."""
    held = holds((None, SUPER_ADMIN), (ACTING, JUDGE))
    return build_user(area, assignments=held, acting=acting, name="super-and-judge", union_roles=union_roles)


def system_administrator_who_holds_every_stored_role(area: str, *, acting: Context, union_roles: bool = False):
    """The Entra SystemAdministrator who also holds every stored role, acting in ``acting``
    (DIAAT-403: the system permissions only in its own context)."""
    held = holds(
        (None, SUPER_ADMIN),
        *((ACTING, role) for role in UNION_ROLES),
    )
    return build_user(
        area, assignments=held, acting=acting, sysadmin=True, name="sysadmin-and-all", union_roles=union_roles
    )

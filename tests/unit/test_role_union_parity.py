"""The role-combination fixtures and the single-role parity gate (DIAAT-555 part a, D1 (4)).

Nothing here tests the union itself: that is ``backend-10-union-evaluation`` (``test_role_union.py``), built on
``tests/unit/union_fixtures.py``. This file does three things before any behaviour changes:

1. checks the fixtures: the seven subsets, and ``expected_permissions`` against hand-written expectations
   (so the thing the evaluation will be checked by is itself checked by something else);
2. the **parity gate** (analyst 9: "every endpoint x every role, before and after"): with ``union_roles`` off
   (the default), every route x every single role, built through the new fixtures, gives exactly the committed
   ``permission_matrix_roles_snapshot.json``, and a user who holds several roles still gets only the role they
   act in;
3. the global roles stay separate: a global role's permissions never reach a jurisdiction context.

Run it before and after ``backend-10`` and ``backend-11``: it must pass unchanged with the flag off.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.unit import union_fixtures as uf
from tests.unit.test_permission_matrix import (
    ACTIVE_ROLES,
    ROLE_SNAPSHOT,
    Route,
    area_of,
    call_dependency,
    guarded,
    routes_of,
)
from tests.unit.test_permissions import CONTRACT_ROLE_MAP, CONTRACT_SYSADMIN
from transcribe_api.domain import feature_flags
from transcribe_api.domain.auth import authorisation
from transcribe_api.domain.auth import permissions as p
from transcribe_api.domain.auth.app_token import Context

DOC = Path(__file__).resolve().parents[2] / "docs" / "authz-union-roles.md"


@pytest.fixture(scope="module")
def routes() -> list[Route]:
    from transcribe_api.api.app import create_app

    found, _plain = routes_of(create_app())
    assert len(found) > 80  # not vacuous
    return found


@pytest.fixture
def audit_rows(monkeypatch):
    """The ACCESS_DENIED rows written (no database here)."""
    rows: list = []
    monkeypatch.setattr(authorisation, "write_audit_event", rows.append)
    monkeypatch.setattr(authorisation, "record_audit", lambda *a, **k: rows.append((a, k)))
    return rows


def reached(routes: list[Route], user) -> set[tuple[str, str]]:
    """The guarded routes whose own permission dependency lets ``user`` through (the route's real check)."""
    found: set[tuple[str, str]] = set()
    for route in guarded(routes):
        try:
            call_dependency(route, user)
        except Exception as refused:
            assert getattr(refused, "status_code", None) == 403, (route.key, refused)
        else:
            found.add(route.key)
    return found


def committed_reach() -> dict[str, list[str]]:
    return json.loads(ROLE_SNAPSHOT.read_text())


def snapshot_reach(role: str, routes: list[Route]) -> set[tuple[str, str]]:
    """The routes the committed snapshot says ``role`` (acting in it) reaches."""
    snapshot = committed_reach()
    return {route.key for route in guarded(routes) if role in snapshot[f"{route.method} {route.path}"]}


def test_the_flag_that_turns_the_union_on_is_off_by_default():
    """The gate below is only the gate while the union is off, and it is off unless somebody turns it on."""
    assert feature_flags.UNION_ROLES == "union_roles"
    assert feature_flags.is_union_roles_enabled() is False


# ---------------------------------------------------------------------------
# The fixtures
# ---------------------------------------------------------------------------


def test_the_matrix_is_over_three_roles_and_so_seven_subsets():
    """BD-A: D1 names a JudicialAssistant that does not exist; JA is JurisdictionAdministrator."""
    assert uf.UNION_ROLES == ("Judge", "LegalTextManager", "JurisdictionAdministrator")
    assert set(uf.UNION_ROLES) <= set(p.STORED_ROLES)
    assert not set(uf.UNION_ROLES) & set(p.GLOBAL_ROLES)
    assert len(uf.SUBSETS) == 2 ** len(uf.UNION_ROLES) - 1 == 7
    assert len(set(uf.SUBSETS)) == 7
    assert all(subset and list(subset) == sorted(subset, key=uf.UNION_ROLES.index) for subset in uf.SUBSETS)
    assert sorted(len(subset) for subset in uf.SUBSETS) == [1, 1, 1, 2, 2, 2, 3]
    assert next(uf.subset_id(s) for s in uf.SUBSETS) == "Judge"


# What each subset must and must not have, written by hand from the contract (not computed), and how many
# permissions it holds in all. Judge: COMMON (3) + 8 own-data, content and translation. LegalTextManager: COMMON + 4.
# JurisdictionAdministrator: COMMON + 5. Overlaps (document_content.read, admin.access) count once.
HAND_WRITTEN = {
    ("Judge",): (
        11,
        {"dictation.use", "recording.own", "hearing.own", "document_content.read"},
        {"admin.access", "legal_text.manage", "templates.manage", "users.manage"},
    ),
    ("LegalTextManager",): (
        7,
        {"legal_text.manage", "document_content.write", "admin.access"},
        {"dictation.use", "recording.own", "templates.manage"},
    ),
    ("JurisdictionAdministrator",): (
        8,
        {"templates.manage", "users.manage", "access.approve", "role_audit.read"},
        {"dictation.use", "recording.own", "legal_text.manage", "document_content.read"},
    ),
    ("Judge", "LegalTextManager"): (
        14,
        {"dictation.use", "legal_text.manage", "document_content.write", "recording.own"},
        {"templates.manage", "users.manage", "access.approve"},
    ),
    ("Judge", "JurisdictionAdministrator"): (
        16,
        {"templates.manage", "recording.own", "users.manage", "dictation.use"},
        {"legal_text.manage", "document_content.write"},
    ),
    ("LegalTextManager", "JurisdictionAdministrator"): (
        11,
        {"legal_text.manage", "templates.manage", "users.manage", "document_content.read"},
        {"dictation.use", "recording.own", "recording.upload", "hearing.own"},
    ),
    ("Judge", "LegalTextManager", "JurisdictionAdministrator"): (
        18,
        {"dictation.use", "recording.own", "legal_text.manage", "templates.manage", "users.manage"},
        set(),
    ),
}


def test_every_subset_has_a_hand_written_expectation():
    assert set(HAND_WRITTEN) == set(uf.SUBSETS)


@pytest.mark.parametrize("subset", uf.SUBSETS, ids=uf.subset_id)
def test_expected_permissions_match_the_hand_written_expectations(subset):
    size, must_have, must_not_have = HAND_WRITTEN[subset]
    got = uf.expected_permissions(subset)
    assert len(got) == size
    assert must_have <= got
    assert not must_not_have & got
    # The common three, always.
    assert {"app.access", "context.switch", "access.request"} <= got


@pytest.mark.parametrize("subset", uf.SUBSETS, ids=uf.subset_id)
def test_no_subset_of_jurisdiction_roles_has_a_global_permission(subset):
    """None has ``accounts.manage`` or ``feature_flags.manage`` (or any other global-only permission), and
    the own-data permissions come with Judge only."""
    got = uf.expected_permissions(subset)
    assert not got & uf.GLOBAL_ONLY_PERMISSIONS
    assert not got & {"recording.any.read", "recording.any.edit", "recording.any.delete", "dictation.any.read"}
    assert bool(got & uf.OWN_DATA_PERMISSIONS) is ("Judge" in subset)


def test_the_two_examples_of_the_spec():
    judge_and_ltm = uf.expected_permissions(("Judge", "LegalTextManager"))
    assert {"dictation.use", "legal_text.manage"} <= judge_and_ltm
    judge_and_ja = uf.expected_permissions(("Judge", "JurisdictionAdministrator"))
    assert {"templates.manage", "recording.own"} <= judge_and_ja


@pytest.mark.parametrize("subset", uf.SUBSETS, ids=uf.subset_id)
def test_a_subset_is_the_plain_union_of_its_roles(subset):
    """Associativity of the independent computation: the union of the singles."""
    assert uf.expected_permissions(subset) == frozenset().union(*(uf.expected_permissions((role,)) for role in subset))


@pytest.mark.parametrize("role", uf.UNION_ROLES)
def test_a_single_role_subset_is_what_the_code_gives_that_role_today(role):
    """The fixtures' independent expectation and today's ``permissions_for`` agree for one role: the only
    case the code can answer before the union exists."""
    assert uf.expected_permissions((role,)) == frozenset(p.permissions_for(role))
    assert uf.expected_permissions((role,)) == frozenset(CONTRACT_ROLE_MAP[role])


def test_global_roles_are_asked_about_alone_and_never_mixed():
    assert uf.expected_permissions((uf.SUPER_ADMIN,)) == frozenset(CONTRACT_ROLE_MAP[uf.SUPER_ADMIN])
    assert uf.expected_permissions((uf.SYSTEM_ADMIN,), sysadmin=True) == frozenset(CONTRACT_SYSADMIN)
    assert uf.expected_permissions((uf.SYSTEM_ADMIN,)) == frozenset()  # the Entra role is needed
    for mixed in ((uf.SUPER_ADMIN, uf.JUDGE), (uf.SYSTEM_ADMIN, uf.JUDGE), (uf.SUPER_ADMIN, uf.SYSTEM_ADMIN)):
        with pytest.raises(ValueError, match="never part of a union"):
            uf.expected_permissions(mixed, sysadmin=True)
    assert uf.expected_permissions(("Nobody",)) == frozenset()  # a made-up role adds nothing


def test_expected_allowed_is_any_one_of_the_routes_permissions():
    assert uf.expected_allowed(("Judge", "LegalTextManager"), {"legal_text.manage"})
    assert uf.expected_allowed(("Judge",), {"templates.manage", "dictation.use"})
    assert not uf.expected_allowed(("LegalTextManager", "JurisdictionAdministrator"), {"dictation.use"})
    assert uf.contract_permissions_in_order({"hearing.own", "app.access", "dictation.use"}) == [
        "app.access",
        "dictation.use",
        "hearing.own",
    ]


@pytest.mark.parametrize("area", ["dictation", "recording"])
def test_the_users_the_fixtures_build_hold_and_act_as_they_say(area):
    user = uf.user_holding(
        ("Judge", "LegalTextManager"), area, also=uf.holds((uf.OTHER, "Judge")), acting_as="LegalTextManager"
    )
    assert user.ctx == Context(uf.ACTING, "LegalTextManager")
    assert set(user.assignments) == {Context("ET", "Judge"), Context("ET", "LegalTextManager"), Context("IAC", "Judge")}
    assert not user.sysadmin
    assert area_of_class(user) == area
    with pytest.raises(AssertionError):
        uf.user_holding(("Judge",), area, acting_as="LegalTextManager")  # cannot act as a role it does not hold

    sysadmin = uf.single_role_user(uf.SYSTEM_ADMIN, area)
    assert sysadmin.sysadmin and sysadmin.ctx == Context(None, "SystemAdministrator") and sysadmin.assignments == ()
    super_admin = uf.single_role_user(uf.SUPER_ADMIN, area)
    assert not super_admin.sysadmin and super_admin.ctx == Context(None, uf.SUPER_ADMIN)


def area_of_class(user) -> str:
    from transcribe_api.domain.auth.auth_models_dictation import AuthenticatedUser as DictationUser

    return "dictation" if isinstance(user, DictationUser) else "recording"


def test_the_union_flag_on_a_user_is_never_silently_ignored():
    """Until ``backend-10`` adds ``union_roles`` to the user classes a test cannot ask for the union (it
    would run with it off and pass for the wrong reason); afterwards the field is set."""
    from dataclasses import fields

    from transcribe_api.domain.auth.auth_models_dictation import AuthenticatedUser as DictationUser

    if "union_roles" in {f.name for f in fields(DictationUser)}:
        assert uf.user_holding(("Judge",), "dictation", union_roles=True).union_roles is True
        assert uf.user_holding(("Judge",), "dictation").union_roles is False
    else:
        with pytest.raises(AssertionError, match="no union_roles field"):
            uf.user_holding(("Judge",), "dictation", union_roles=True)


# ---------------------------------------------------------------------------
# The parity gate: today's answers, through the new fixtures
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", ACTIVE_ROLES)
def test_every_route_for_every_single_role_is_the_committed_snapshot(routes, audit_rows, role):
    """The golden test (analyst 9): with the union off, a user who holds one role and acts in it reaches
    exactly the routes ``permission_matrix_roles_snapshot.json`` says, for both areas' user classes, and a
    refused request is the 403 the route's own dependency gives. Two independent answers must agree with it:
    the code (the route's real permission dependency) and ``expected_permissions`` (the contract)."""
    snapshot = snapshot_reach(role, routes)
    assert snapshot  # not vacuous: every role reaches something
    for area in ("dictation", "recording"):
        user = uf.single_role_user(role, area)
        for route in guarded(routes):
            if area_of(route) != area:
                continue
            (wanted,) = route.permission_sets()
            sysadmin = role == uf.SYSTEM_ADMIN
            contract_says = uf.expected_allowed((role,), wanted, sysadmin=sysadmin)
            try:
                call_dependency(route, user)
                got = True
            except Exception as refused:
                assert getattr(refused, "status_code", None) == 403, (route.key, role, refused)
                assert refused.detail["code"] == "permission_denied", (route.key, role, refused.detail)
                got = False
            assert got == (route.key in snapshot) == contract_says, (route.key, role, got, contract_says)
    # And the snapshot lists no route this test did not look at.
    assert snapshot <= {route.key for route in guarded(routes)}


def test_the_snapshot_still_covers_every_guarded_route(routes):
    """A route added since the snapshot was written would be silently outside the gate."""
    committed = committed_reach()
    assert set(committed) == {f"{r.method} {r.path}" for r in guarded(routes)}


ROLE_OF_A_COMBINATION = [(s, role) for s in uf.SUBSETS if len(s) > 1 for role in s]


@pytest.mark.parametrize(
    ("subset", "role"), ROLE_OF_A_COMBINATION, ids=lambda v: v if isinstance(v, str) else uf.subset_id(v)
)
def test_with_the_union_off_a_user_who_holds_several_roles_gets_only_the_role_they_act_in(
    routes, audit_rows, subset, role
):
    """Today's rule (DIAAT-403), which the flag-off path must keep byte for byte: holding Judge and
    JurisdictionAdministrator and acting as one is that one alone. ``backend-10`` keeps this test as it is."""
    for area in ("dictation", "recording"):
        user = uf.user_holding(subset, area, acting_as=role, also=uf.holds((uf.OTHER, "Judge")))
        found = reached([r for r in routes if area_of(r) == area], user)
        assert found == {
            k for k in snapshot_reach(role, routes) if (k[1].startswith("/api/v1")) == (area == "recording")
        }


def test_a_user_holding_every_role_and_the_entra_role_is_each_context_alone(routes, audit_rows):
    """The existing every-role case, through the new fixtures: acting in each context, exactly that role's routes."""
    contexts = (
        *(Context(uf.ACTING, role) for role in uf.UNION_ROLES),
        Context(None, uf.SUPER_ADMIN),
        Context(None, uf.SYSTEM_ADMIN),
    )
    for ctx in contexts:
        user = uf.system_administrator_who_holds_every_stored_role("dictation", acting=ctx)
        dictation_routes = [r for r in routes if area_of(r) == "dictation"]
        expected = {k for k in snapshot_reach(ctx.role, routes) if not k[1].startswith("/api/v1")}
        assert reached(dictation_routes, user) == expected, ctx


# ---------------------------------------------------------------------------
# Global roles stay separate (D1 (3), DIAAT-406, DIAAT-403)
# ---------------------------------------------------------------------------


def test_a_super_administrator_who_is_also_a_judge_has_judge_in_et_and_no_accounts_there(routes, audit_rows):
    """Today (flag off) and, by the policy, with the union on: the global context has no Judge permissions,
    and the ET context has no ``accounts.manage`` (a global one)."""
    dictation_routes = [r for r in routes if area_of(r) == "dictation"]
    in_global = uf.super_administrator_who_is_also_a_judge("dictation", acting=Context(None, uf.SUPER_ADMIN))
    in_et = uf.super_administrator_who_is_also_a_judge("dictation", acting=Context(uf.ACTING, uf.JUDGE))
    global_reach = reached(dictation_routes, in_global)
    et_reach = reached(dictation_routes, in_et)
    judge_only = {k for k in snapshot_reach(uf.JUDGE, routes) if not k[1].startswith("/api/v1")}
    assert et_reach == judge_only
    assert global_reach == {k for k in snapshot_reach(uf.SUPER_ADMIN, routes) if not k[1].startswith("/api/v1")}
    by_key = {r.key: r for r in routes}
    accounts = [
        k
        for k, route in by_key.items()
        if declared_permissions_of(route) & {"accounts.manage"} and k in {r.key for r in dictation_routes}
    ]
    assert accounts  # not vacuous: there are routes that need accounts.manage
    assert not set(accounts) & et_reach
    assert set(accounts) & global_reach


def declared_permissions_of(route: Route) -> set[str]:
    sets = route.permission_sets()
    return set().union(*sets) if sets else set()


def test_the_system_administrator_context_has_no_recording_or_dictation_even_holding_every_role(routes, audit_rows):
    """DIAAT-389 and DIAAT-392 (acceptance criterion of unit 9): in its own context a SystemAdministrator
    reaches no recording or dictation route, however many other roles it holds."""
    own_data = {"dictation.use", "recording.upload", "recording.own", "documents.export", "hearing.own"}
    for area in ("dictation", "recording"):
        user = uf.system_administrator_who_holds_every_stored_role(area, acting=Context(None, uf.SYSTEM_ADMIN))
        found = reached([r for r in routes if area_of(r) == area], user)
        by_key = {r.key: r for r in routes}
        assert not [k for k in found if declared_permissions_of(by_key[k]) & own_data], area


def test_the_global_roles_are_the_only_ones_that_hold_the_global_only_permissions():
    for role, held in CONTRACT_ROLE_MAP.items():
        in_global = bool(set(held) & uf.GLOBAL_ONLY_PERMISSIONS)
        assert in_global is (role == uf.SUPER_ADMIN), role
    assert set(CONTRACT_SYSADMIN) & uf.GLOBAL_ONLY_PERMISSIONS


# ---------------------------------------------------------------------------
# The policy note
# ---------------------------------------------------------------------------


def test_the_policy_note_exists_is_provisional_and_says_the_audit_wording():
    text = DOC.read_text()
    flat = " ".join(line.removeprefix(">").strip() for line in text.splitlines())  # the quote wraps over lines
    assert "PROVISIONAL" in text
    assert (
        "Every audit record keeps the jurisdiction. It records the set of roles that applied (`active_roles`) "
        "and the role that authorised that action (`active_role`)."
    ) in flat
    for decision in ("BD-A", "BD-B", "BD-C"):
        assert decision in text
    assert "TODO(security)" in text  # the sign-off is a person's, and the note says so


def test_the_policy_note_lists_every_subset_with_the_permission_count_the_fixtures_compute():
    """The table in the note cannot drift from the fixtures: each subset's row names its permission count."""
    text = DOC.read_text()
    for subset in uf.SUBSETS:
        row = next((line for line in text.splitlines() if line.startswith(f"| {' + '.join(subset)} |")), None)
        assert row is not None, subset
        assert f"| {len(uf.expected_permissions(subset))} |" in row, row


def test_the_matrix_snapshot_names_only_the_roles_the_gate_runs():
    assert set(ACTIVE_ROLES) == {*p.STORED_ROLES, "SystemAdministrator"}

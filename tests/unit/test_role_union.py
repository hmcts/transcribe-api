"""Permissions as the union of the roles held in the active jurisdiction (DIAAT-555 part b, D1; backend-10).

Built on ``tests/unit/union_fixtures.py``, whose ``expected_permissions`` is a plain set union of the contract's role
map, so what the implementation answers is checked by something that does not call it. Four layers:

1. the pure functions (``permissions_for_roles``, ``primary_role``, ``assignable_roles_for``, ``acting_roles``,
   ``authorising_role``), flag off and on;
2. **the generated matrix**: every guarded route x every one of the seven subsets of the three roles one can hold in a
   jurisdiction, with the union on: allowed exactly when the union of the subset's permissions includes one the route
   declares, else a 403 ``permission_denied`` written to the audit log; with the union off, the same user acting as each
   of their roles gets exactly today's answer (the role they act in alone);
3. the cases the acceptance criteria name: another jurisdiction gets only that jurisdiction's roles, the global roles are
   never mixed in, the scope of a jurisdiction-scoped permission is the one acted in;
4. over HTTP, on the real application and a database: separation of duties by data (an administrator who is also a
   Judge sees only their own recordings and dictations), the assignment rules and self-removal under the union.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlmodel import Session, SQLModel

from tests.unit import auth_fixtures as af
from tests.unit import union_fixtures as uf
from tests.unit.admin_fixtures import ADMIN, JUDGE, LTM, SUPER, SYSTEM, make_world
from tests.unit.flag_helpers import flags_on
from tests.unit.test_permission_matrix import (
    Route,
    area_of,
    call_dependency,
    guarded,
    routes_of,
)
from tests.unit.test_permissions import CONTRACT_PERMISSIONS, CONTRACT_ROLE_MAP, CONTRACT_SYSADMIN
from transcribe_api.domain import feature_flags
from transcribe_api.domain.auth import authorisation, context
from transcribe_api.domain.auth import permissions as p
from transcribe_api.domain.auth.app_token import Context
from transcribe_api.domain.models_dictation import Jurisdiction, SystemFeatureFlag, Transcription
from transcribe_api.domain.models_recording import Hearing, SpeechBatchJob

# ---------------------------------------------------------------------------
# Pure functions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("subset", uf.SUBSETS, ids=uf.subset_id)
def test_permissions_for_roles_is_the_union_in_permissions_order(subset):
    got = p.permissions_for_roles(subset)
    assert set(got) == uf.expected_permissions(subset)
    assert got == uf.contract_permissions_in_order(set(got))  # PERMISSIONS order, no duplicates
    assert got == [x for x in p.PERMISSIONS if x in set(got)]
    assert len(got) == len(set(got))


@pytest.mark.parametrize("role", [*p.STORED_ROLES, p.ROLE_SYSTEM_ADMIN])
def test_with_one_role_the_union_is_exactly_the_single_role_answer(role):
    for sysadmin in (False, True):
        assert p.permissions_for_roles((role,), sysadmin) == p.permissions_for(role, sysadmin)


def test_the_order_and_repetition_of_the_roles_given_change_nothing():
    forward = p.permissions_for_roles(("Judge", "LegalTextManager"))
    assert p.permissions_for_roles(("LegalTextManager", "Judge", "Judge")) == forward
    assert p.permissions_for_roles(["Judge", "LegalTextManager"]) == forward


def test_an_unknown_role_contributes_nothing_and_no_roles_none():
    assert p.permissions_for_roles(("Wizard",)) == []
    assert p.permissions_for_roles(("Wizard", "Judge")) == p.permissions_for("Judge")
    assert p.permissions_for_roles(()) == []
    assert p.permissions_for_roles(("Judge",), sysadmin=True) == p.permissions_for("Judge")  # sysadmin adds nothing


def test_system_administrator_contributes_only_alone_and_only_with_the_entra_role():
    assert set(p.permissions_for_roles(("SystemAdministrator",), True)) == set(CONTRACT_SYSADMIN)
    assert p.permissions_for_roles(("SystemAdministrator",), False) == []
    # Never part of a union: next to another role it contributes nothing, sysadmin or not.
    for sysadmin in (False, True):
        mixed = p.permissions_for_roles(("Judge", "SystemAdministrator"), sysadmin)
        assert mixed == p.permissions_for("Judge")
        assert not set(mixed) & (set(CONTRACT_SYSADMIN) - set(CONTRACT_ROLE_MAP["Judge"]))


def test_no_union_of_the_jurisdiction_roles_has_a_global_or_system_permission():
    for subset in uf.SUBSETS:
        assert not set(p.permissions_for_roles(subset)) & uf.GLOBAL_ONLY_PERMISSIONS, subset
        assert not set(p.permissions_for_roles(subset)) & {"recording.any.read", "recording.any.edit"}


def test_the_primary_role_is_judge_then_administrator_then_legal_text_manager():
    assert p.PRIMARY_ROLE_ORDER == ("Judge", "JurisdictionAdministrator", "LegalTextManager")
    for subset in uf.SUBSETS:
        expected = next(r for r in p.PRIMARY_ROLE_ORDER if r in subset)
        assert p.primary_role(subset) == expected
        assert p.primary_role(tuple(reversed(subset))) == expected
    assert p.primary_role(()) is None
    assert p.primary_role(("JurisdictionSuperAdministrator",)) == "JurisdictionSuperAdministrator"
    assert p.primary_role(("SystemAdministrator",)) == "SystemAdministrator"
    assert p.primary_role(("Wizard", "LegalTextManager")) == "LegalTextManager"
    assert p.primary_role(("Wizard",)) == "Wizard"


def test_assignable_roles_for_is_the_union_of_what_each_role_may_assign():
    assert p.assignable_roles_for(("Judge",)) == []
    assert p.assignable_roles_for(("LegalTextManager",)) == []
    assert p.assignable_roles_for(("Judge", "LegalTextManager")) == []
    assert p.assignable_roles_for(("JurisdictionAdministrator",)) == ["Judge", "LegalTextManager"]
    assert p.assignable_roles_for(("Judge", "JurisdictionAdministrator")) == ["Judge", "LegalTextManager"]
    assert p.assignable_roles_for(()) == []
    # With one role: exactly the single-role answer, for every context role.
    for role in (*p.CONTEXT_ROLES, None):
        for sysadmin in (False, True):
            assert p.assignable_roles_for((role,) if role else (), sysadmin) == p.assignable_roles(role, sysadmin)
    # The SystemAdministrator's own needs the Entra role, and a union with it adds nothing of a jurisdiction.
    assert p.assignable_roles_for(("SystemAdministrator",), True) == ["JurisdictionSuperAdministrator"]
    assert p.assignable_roles_for(("SystemAdministrator",), False) == []


# ---------------------------------------------------------------------------
# acting_roles and authorising_role
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("subset", "acting_as"),
    [(subset, role) for subset in uf.SUBSETS for role in subset],
    ids=lambda value: uf.subset_id(value) if isinstance(value, tuple) else value,
)
def test_flag_on_the_acting_roles_are_every_role_held_in_the_jurisdiction_in_stored_order(subset, acting_as):
    user = uf.user_holding(subset, "dictation", acting_as=acting_as, union_roles=True)
    assert context.acting_roles(user) == tuple(r for r in p.STORED_ROLES if r in subset)


@pytest.mark.parametrize("subset", uf.SUBSETS, ids=uf.subset_id)
def test_flag_off_the_acting_role_is_the_context_role_alone(subset):
    for role in subset:
        user = uf.user_holding(subset, "dictation", acting_as=role, union_roles=False)
        assert context.acting_roles(user) == (role,)


def test_no_context_no_acting_roles_either_way():
    for flag in (False, True):
        user = uf.build_user(
            "dictation", assignments=uf.holds(("ET", "Judge")), acting=None, union_roles=flag
        )
        assert context.acting_roles(user) == ()
        assert p.permissions_for_roles(context.acting_roles(user)) == []
        assert authorisation.permissions_of(user) == []


def test_only_the_roles_held_in_the_context_jurisdiction_count_and_the_code_is_compared_in_upper_case():
    user = uf.judge_and_ltm_in_one_judge_in_other("dictation", acting_in="IAC", union_roles=True)
    assert context.acting_roles(user) == ("Judge",)
    et = uf.judge_and_ltm_in_one_judge_in_other("dictation", acting_in="ET", union_roles=True)
    assert context.acting_roles(et) == ("Judge", "LegalTextManager")
    lower = uf.build_user(
        "dictation",
        assignments=uf.holds(("ET", "Judge"), ("ET", "JurisdictionAdministrator")),
        acting=Context("et", "Judge"),
        union_roles=True,
    )
    assert context.acting_roles(lower) == ("Judge", "JurisdictionAdministrator")


def test_the_context_role_counts_even_if_the_token_assignments_do_not_list_it():
    user = uf.build_user(
        "dictation", assignments=(), acting=Context("ET", "LegalTextManager"), union_roles=True
    )
    assert context.acting_roles(user) == ("LegalTextManager",)


def test_a_role_in_the_token_that_is_not_a_jurisdiction_role_is_not_acted_in():
    held = (
        Context("ET", "Judge"),
        Context("ET", "Wizard"),
        Context("ET", "SystemAdministrator"),
        Context("ET", "JurisdictionSuperAdministrator"),
    )
    user = uf.build_user("dictation", assignments=held, acting=Context("ET", "Judge"), union_roles=True)
    assert context.acting_roles(user) == ("Judge",)
    assert p.permissions_for_roles(context.acting_roles(user)) == p.permissions_for("Judge")


def test_global_contexts_are_never_mixed_with_a_jurisdictions_roles():
    both = uf.super_administrator_who_is_also_a_judge("dictation", acting=Context(None, SUPER), union_roles=True)
    assert context.acting_roles(both) == (SUPER,)
    assert "recording.own" not in authorisation.permissions_of(both)
    in_et = uf.super_administrator_who_is_also_a_judge("dictation", acting=Context("ET", JUDGE), union_roles=True)
    assert context.acting_roles(in_et) == (JUDGE,)
    assert "accounts.manage" not in authorisation.permissions_of(in_et)
    system = uf.system_administrator_who_holds_every_stored_role(
        "dictation", acting=Context(None, SYSTEM), union_roles=True
    )
    assert context.acting_roles(system) == (SYSTEM,)
    assert set(authorisation.permissions_of(system)) == set(CONTRACT_SYSADMIN)
    assert "recording.own" not in authorisation.permissions_of(system)
    away = uf.system_administrator_who_holds_every_stored_role(
        "dictation", acting=Context("ET", JUDGE), union_roles=True
    )
    system_only = set(CONTRACT_SYSADMIN) - set().union(*(set(CONTRACT_ROLE_MAP[r]) for r in uf.UNION_ROLES))
    assert system_only and not set(authorisation.permissions_of(away)) & system_only
    assert set(authorisation.permissions_of(away)) == set(uf.expected_permissions(uf.UNION_ROLES))


def test_the_acting_roles_are_read_from_the_user_and_never_from_the_database():
    # A user object with no database behind it at all (a plain namespace) is enough.
    from types import SimpleNamespace

    user = SimpleNamespace(
        db_user=None,  # what marks an authenticated user to the suite's test-wide context stand-in
        ctx=Context("ET", "Judge"),
        assignments=(Context("ET", "Judge"), Context("ET", "LegalTextManager")),
        union_roles=True,
        sysadmin=False,
    )
    assert context.acting_roles(user) == ("Judge", "LegalTextManager")
    # An object without the flag (an older user type) is one role per request.
    del user.union_roles
    assert context.acting_roles(user) == ("Judge",)


def test_both_user_types_carry_the_flag_and_it_defaults_to_off():
    for area in ("dictation", "recording"):
        user = uf.build_user(area, assignments=(), acting=None)
        assert user.union_roles is False
        assert uf.build_user(area, assignments=(), acting=None, union_roles=True).union_roles is True


def test_the_authorising_role_is_judge_then_administrator_then_legal_text_manager():
    everything = uf.user_holding(uf.UNION_ROLES, "dictation", acting_as="Judge", union_roles=True)
    # document_content.read: a Judge and a LegalTextManager both grant it: Judge, deterministically.
    assert context.authorising_role(everything, ("document_content.read",)) == "Judge"
    assert context.authorising_role(everything, ("document_content.write",)) == "LegalTextManager"
    assert context.authorising_role(everything, ("users.manage",)) == "JurisdictionAdministrator"
    assert context.authorising_role(everything, ("recording.own",)) == "Judge"
    # admin.access: an administrator and a LegalTextManager both grant it: the administrator, before the manager.
    assert context.authorising_role(everything, ("admin.access",)) == "JurisdictionAdministrator"
    assert context.authorising_role(everything, ("legal_text.manage", "users.manage")) == "JurisdictionAdministrator"
    assert context.authorising_role(everything, ("accounts.manage",)) is None
    assert context.authorising_role(everything, ("feature_flags.manage",)) is None

    admin_and_judge = uf.user_holding(
        ("Judge", "JurisdictionAdministrator"), "dictation", acting_as="JurisdictionAdministrator", union_roles=True
    )
    assert context.authorising_role(admin_and_judge, ("recording.own",)) == "Judge"
    assert context.authorising_role(admin_and_judge, ("templates.manage",)) == "JurisdictionAdministrator"


def test_the_authorising_role_of_a_global_context_is_its_own_role():
    system = uf.single_role_user(SYSTEM, "dictation", union_roles=True)
    assert context.authorising_role(system, ("feature_flags.manage",)) == SYSTEM
    assert context.authorising_role(system, ("recording.own",)) is None
    no_entra = uf.build_user("dictation", assignments=(), acting=Context(None, SYSTEM), sysadmin=False, union_roles=True)
    assert context.authorising_role(no_entra, ("feature_flags.manage",)) is None
    super_admin = uf.single_role_user(SUPER, "dictation", union_roles=True)
    assert context.authorising_role(super_admin, ("accounts.manage",)) == SUPER


def test_flag_off_the_authorising_role_is_the_role_acted_in():
    user = uf.user_holding(uf.UNION_ROLES, "dictation", acting_as="JurisdictionAdministrator")
    assert context.authorising_role(user, ("users.manage",)) == "JurisdictionAdministrator"
    assert context.authorising_role(user, ("recording.own",)) is None  # the role acted in does not grant it


# ---------------------------------------------------------------------------
# The generated matrix
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def routes() -> list[Route]:
    from transcribe_api.api.app import create_app

    found, _plain = routes_of(create_app())
    assert len(found) > 80  # not vacuous
    return found


@pytest.fixture(autouse=True)
def audit_rows(request, monkeypatch):
    """The ACCESS_DENIED rows written, for every test that has no database of its own (the ``world`` and ``probe_world`` ones): a
    refusal writes an audit row, and with no database here it must never reach a real one."""
    rows: list = []
    if not {"world", "probe_world"} & set(request.fixturenames):
        monkeypatch.setattr(authorisation, "write_audit_event", rows.append)
        monkeypatch.setattr(authorisation, "record_audit", lambda *a, **k: rows.append((a, k)))
    return rows


def _refusal(route: Route, user) -> str | None:
    """None if the route's own permission dependency lets ``user`` through, else the 403's code."""
    try:
        call_dependency(route, user)
    except Exception as refused:
        assert getattr(refused, "status_code", None) == 403, (route.key, refused)
        return refused.detail["code"]
    return None


def test_with_the_union_on_every_route_is_allowed_exactly_to_the_union_of_the_subset(routes, audit_rows):
    wrong: list[str] = []
    denials = 0
    for route in guarded(routes):
        (wanted,) = route.permission_sets()
        for subset in uf.SUBSETS:
            user = uf.user_holding(subset, area_of(route), union_roles=True)
            audit_rows.clear()
            refusal = _refusal(route, user)
            expected = uf.expected_allowed(subset, wanted)
            if expected and refusal is not None:
                wrong.append(f"{route.key} as {uf.subset_id(subset)}: refused with {refusal}, the union allows it")
            elif not expected:
                if refusal != "permission_denied":
                    wrong.append(f"{route.key} as {uf.subset_id(subset)}: {refusal!r}, expected permission_denied")
                    continue
                denials += 1
                (event,) = audit_rows
                if list(event.held_roles) != [r for r in p.STORED_ROLES if r in subset]:
                    wrong.append(f"{route.key} as {uf.subset_id(subset)}: audited held roles {event.held_roles}")
    assert wrong == []
    assert denials > 200  # the matrix refuses a lot: not vacuous


def test_the_dictation_off_switch_still_applies_to_a_union_that_holds_dictation_use_alone(routes, monkeypatch, audit_rows):
    """P-1: holding dictation.use is not enough when dictation is off, union or not, and the refusal is audited."""
    monkeypatch.setattr(feature_flags, "is_dictation_enabled", lambda: False)
    judge_and_admin = ("Judge", "JurisdictionAdministrator")
    dictation_routes = [
        route
        for route in guarded(routes)
        if route.permission_sets() == {frozenset({"dictation.use"})}
    ]
    assert dictation_routes
    for route in dictation_routes:
        user = uf.user_holding(judge_and_admin, area_of(route), union_roles=True)
        audit_rows.clear()
        assert _refusal(route, user) == "dictation_disabled", route.key
        (event,) = audit_rows
        assert event.detail == {"reason": "dictation_disabled"}
        assert list(event.held_roles) == ["Judge", "JurisdictionAdministrator"]


@pytest.mark.parametrize("subset", [s for s in uf.SUBSETS if len(s) > 1], ids=uf.subset_id)
def test_with_the_union_off_a_user_of_several_roles_gets_today_answer_for_the_role_they_act_in(routes, subset):
    """The parity gate in the same fixtures: each role of the subset, acting as it, reaches what that role alone
    reaches (flag off), never what the others add."""
    for acting_as in subset:
        for route in guarded(routes):
            (wanted,) = route.permission_sets()
            user = uf.user_holding(subset, area_of(route), acting_as=acting_as, union_roles=False)
            alone = bool(set(CONTRACT_ROLE_MAP[acting_as]) & wanted)
            try:
                call_dependency(route, user)
            except Exception as refused:
                assert alone is False, (route.key, acting_as, refused)
            else:
                assert alone is True, (route.key, acting_as)


@pytest.mark.parametrize("area", ["dictation", "recording"])
def test_the_union_reaches_what_each_role_alone_reaches_and_no_more(routes, area):
    """Monotone, and nothing invented: a route a union reaches is reached by at least one of its roles alone."""
    for route in guarded(routes):
        if area_of(route) != area:
            continue
        (wanted,) = route.permission_sets()
        for subset in uf.SUBSETS:
            union = _refusal(route, uf.user_holding(subset, area, union_roles=True)) is None
            by_role = [
                _refusal(route, uf.user_holding(subset, area, acting_as=role, union_roles=False)) is None
                for role in subset
            ]
            assert union is any(by_role), (route.key, subset)
            assert union is bool(uf.expected_permissions(subset) & wanted)


# ---------------------------------------------------------------------------
# The acceptance criteria
# ---------------------------------------------------------------------------


def test_judge_and_legal_text_manager_in_one_jurisdiction_get_the_union_there_and_judge_alone_in_the_other(routes):
    """S-1.1 / analyst 9: the same user acting in B, where they hold only Judge, gets only Judge there."""
    in_a = uf.judge_and_ltm_in_one_judge_in_other("dictation", acting_in=uf.ACTING, union_roles=True)
    in_b = uf.judge_and_ltm_in_one_judge_in_other("dictation", acting_in=uf.OTHER, union_roles=True)
    assert set(authorisation.permissions_of(in_a)) == uf.expected_permissions(("Judge", "LegalTextManager"))
    assert set(authorisation.permissions_of(in_b)) == uf.expected_permissions(("Judge",))
    assert {"dictation.use", "legal_text.manage"} <= set(authorisation.permissions_of(in_a))
    assert "legal_text.manage" not in authorisation.permissions_of(in_b)
    for route in guarded(routes):
        (wanted,) = route.permission_sets()
        a = uf.judge_and_ltm_in_one_judge_in_other(area_of(route), acting_in=uf.ACTING, union_roles=True)
        b = uf.judge_and_ltm_in_one_judge_in_other(area_of(route), acting_in=uf.OTHER, union_roles=True)
        assert (_refusal(route, a) is None) is uf.expected_allowed(("Judge", "LegalTextManager"), wanted), route.key
        assert (_refusal(route, b) is None) is uf.expected_allowed(("Judge",), wanted), route.key


def test_a_global_role_is_never_mixed_into_a_jurisdiction_and_a_jurisdiction_role_never_into_a_global_context(routes):
    for route in guarded(routes):
        (wanted,) = route.permission_sets()
        area = area_of(route)
        super_global = uf.super_administrator_who_is_also_a_judge(area, acting=Context(None, SUPER), union_roles=True)
        super_in_et = uf.super_administrator_who_is_also_a_judge(area, acting=Context("ET", JUDGE), union_roles=True)
        assert (_refusal(route, super_global) is None) is bool(set(CONTRACT_ROLE_MAP[SUPER]) & wanted), route.key
        assert (_refusal(route, super_in_et) is None) is bool(set(CONTRACT_ROLE_MAP[JUDGE]) & wanted), route.key
        system_all = uf.system_administrator_who_holds_every_stored_role(
            area, acting=Context(None, SYSTEM), union_roles=True
        )
        assert (_refusal(route, system_all) is None) is bool(set(CONTRACT_SYSADMIN) & wanted), route.key


def test_the_scope_of_a_jurisdiction_scoped_permission_is_the_jurisdiction_acted_in(audit_rows):
    """A role in A only, a request naming B: 403 jurisdiction_not_in_scope, as today, union on or off."""
    for flag in (False, True):
        user = uf.user_holding(
            ("Judge", "JurisdictionAdministrator"), "dictation", acting_as="JurisdictionAdministrator", union_roles=flag
        )
        assert authorisation.jurisdiction_scope(user) == frozenset({"ET"})
        authorisation.assert_jurisdiction_in_scope(user, "et")
        with pytest.raises(Exception) as refused:
            authorisation.assert_jurisdiction_in_scope(user, "IAC")
        assert (refused.value.status_code, refused.value.detail["code"]) == (403, "jurisdiction_not_in_scope")
    # A holder in two jurisdictions is in scope of the one they act in, not of the other, even with the union on.
    held = uf.holds(("ET", ADMIN), ("ET", JUDGE), ("IAC", JUDGE))
    user = uf.build_user("dictation", assignments=held, acting=Context("ET", ADMIN), union_roles=True)
    assert authorisation.jurisdiction_scope(user) == frozenset({"ET"})
    assert not authorisation.jurisdiction_in_scope(user, "IAC")
    # A global role is in scope everywhere, and only while acting in it.
    super_global = uf.super_administrator_who_is_also_a_judge("dictation", acting=Context(None, SUPER), union_roles=True)
    assert authorisation.jurisdiction_scope(super_global) is None
    super_in_et = uf.super_administrator_who_is_also_a_judge("dictation", acting=Context("ET", JUDGE), union_roles=True)
    assert authorisation.jurisdiction_scope(super_in_et) == frozenset({"ET"})
    nothing = uf.build_user("dictation", assignments=held, acting=None, union_roles=True)
    assert authorisation.jurisdiction_scope(nothing) == frozenset()


def test_the_contract_permission_list_is_unchanged_by_the_union():
    assert tuple(p.PERMISSIONS) == tuple(CONTRACT_PERMISSIONS)
    assert {r: set(v) for r, v in p.ROLE_PERMISSIONS.items()} == {r: set(v) for r, v in CONTRACT_ROLE_MAP.items()}


# ---------------------------------------------------------------------------
# Over HTTP, on the real application
# ---------------------------------------------------------------------------

@pytest.fixture
def union_on(monkeypatch):
    """The flag on, as a SystemAdministrator would set it (the stored value; nothing else changes)."""
    flags_on(monkeypatch, "union_roles")
    assert feature_flags.is_union_roles_enabled() is True


@pytest.fixture
def world(jurisdiction_db, monkeypatch):
    from transcribe_api.api.routes_recording import limiter

    SQLModel.metadata.create_all(jurisdiction_db, tables=[Hearing.__table__])
    limiter.reset()
    yield make_world(jurisdiction_db, monkeypatch)
    af.unstub_entra()
    limiter.reset()


def _use_recordings(world, code: str = "IAC") -> None:
    with Session(world.engine) as session:
        row = session.get(Jurisdiction, world.jurisdiction(code).id)
        row.settings = {"features": {"hearing_recordings": True}}
        session.add(row)
        session.commit()


def _owns(world, person, code: str, title: str) -> tuple:
    """One recording job and one decision document of ``person``'s in ``code``."""
    jurisdiction_id = world.jurisdiction(code).id
    job_id, transcription_id = uuid4(), uuid4()
    with Session(world.engine) as session:
        session.add(
            SpeechBatchJob(id=job_id, user_id=person.user_id, jurisdiction_id=jurisdiction_id, audio_url="x.wav")
        )
        session.add(
            Transcription(
                id=transcription_id,
                user_id=person.user_id,
                jurisdiction_id=jurisdiction_id,
                title=title,
                created_datetime=datetime(2026, 12, 1, tzinfo=UTC).replace(tzinfo=None),
            )
        )
        session.commit()
    return job_id, transcription_id


@pytest.mark.real_jurisdictions
def test_an_administrator_who_is_also_a_judge_sees_only_their_own_recordings_and_dictations(world, union_on):
    _use_recordings(world)
    both = world.person("Both Roles", ("IAC", ADMIN), ("IAC", JUDGE))
    other = world.person("Other Judge", ("IAC", JUDGE))
    own_job, _own_t = _owns(world, both, "IAC", "Mine")
    other_job, _other_t = _owns(world, other, "IAC", "Theirs")

    # Acting as the administrator (the role in the token), the Judge's routes are open to them under the union.
    for acting_as in (ADMIN, JUDGE):
        jobs = both.get("/api/v1/jobs", role=acting_as, jurisdiction="IAC")
        assert jobs.status_code == 200, (acting_as, jobs.text)
        ids = {item["job_id"] for item in jobs.json()["jobs"]}
        assert ids == {str(own_job)}, acting_as
        assert str(other_job) not in ids
        metadata = both.get("/api/transcriptions-metadata", role=acting_as, jurisdiction="IAC")
        assert metadata.status_code == 200, metadata.text
        assert [row["title"] for row in metadata.json()] == ["Mine"]

    # Nothing of the other judge's is reached by id, either.
    assert both.get(f"/api/v1/jobs/{other_job}", role=ADMIN, jurisdiction="IAC").status_code in (403, 404)

    # The administrator pages never return another judge's data: the user list is people and roles, no recordings.
    users = both.get("/api/admin/users", role=JUDGE, jurisdiction="IAC")
    assert users.status_code == 200
    assert "audio_url" not in users.text and "Theirs" not in users.text


@pytest.mark.real_jurisdictions
def test_without_the_union_the_same_user_acting_as_administrator_has_no_recordings_or_dictations(world):
    _use_recordings(world)
    both = world.person("Both Roles", ("IAC", ADMIN), ("IAC", JUDGE))
    assert both.get("/api/v1/jobs", role=ADMIN, jurisdiction="IAC").status_code == 403
    assert both.get("/api/transcriptions-metadata", role=ADMIN, jurisdiction="IAC").status_code == 403
    assert both.get("/api/admin/users", role=JUDGE, jurisdiction="IAC").status_code == 403
    assert both.get("/api/v1/jobs", role=JUDGE, jurisdiction="IAC").status_code == 200


@pytest.mark.real_jurisdictions
def test_a_user_with_roles_in_two_jurisdictions_has_only_that_jurisdictions_roles_there(world, union_on):
    _use_recordings(world, "IAC")
    _use_recordings(world, "ET")
    split = world.person("Split Roles", ("ET", JUDGE), ("ET", ADMIN), ("IAC", JUDGE))
    in_et = split.get("/api/admin/roles", role=JUDGE, jurisdiction="ET")
    assert in_et.status_code == 200 and in_et.json()["roles"] == [JUDGE, LTM]
    in_iac = split.get("/api/admin/roles", role=JUDGE, jurisdiction="IAC")
    assert in_iac.status_code == 403 and in_iac.json()["detail"]["code"] == "permission_denied"
    assert split.get("/api/v1/jobs", role=JUDGE, jurisdiction="IAC").status_code == 200
    assert split.get("/api/v1/jobs", role=JUDGE, jurisdiction="ET").status_code == 200

    # A request naming the other jurisdiction is refused: not in scope (403, not 404).
    refused = split.post(
        "/api/admin/assignments",
        role=JUDGE,
        jurisdiction="ET",
        json={"user_id": str(split.user_id), "email": None, "jurisdiction": "IAC", "role": LTM},
    )
    assert refused.status_code == 403 and refused.json()["detail"]["code"] == "jurisdiction_not_in_scope"
    # A stale tab is a 409, as today.
    stale = world.client.get(
        "/api/admin/roles", headers={**split.headers(JUDGE, "ET"), "X-Jurisdiction": "IAC"}
    )
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "context_changed"


@pytest.mark.real_jurisdictions
def test_a_super_administrator_who_is_also_a_judge_has_no_judge_permissions_in_the_global_context(world, union_on):
    _use_recordings(world)
    both = world.person("Super And Judge", (None, SUPER), ("IAC", JUDGE))
    assert both.get("/api/v1/jobs", role=SUPER).status_code == 403
    assert both.get("/api/admin/users", role=SUPER).status_code == 200  # accounts.manage in the global context
    in_iac = both.get("/api/v1/jobs", role=JUDGE, jurisdiction="IAC")
    assert in_iac.status_code == 200
    # No accounts.manage in the IAC context: the accounts endpoint is the super administrator's.
    assert both.get("/api/admin/roles", role=JUDGE, jurisdiction="IAC").status_code == 403


@pytest.mark.real_jurisdictions
def test_the_system_administrator_context_has_no_recordings_even_for_a_holder_of_every_stored_role(world, union_on):
    SQLModel.metadata.create_all(world.engine, tables=[SystemFeatureFlag.__table__])
    _use_recordings(world)
    everything = world.person("System And All", ("IAC", JUDGE), ("IAC", ADMIN), ("IAC", LTM), sysadmin=True)
    assert everything.get("/api/v1/jobs").status_code == 403  # no role given: the SystemAdministrator context
    assert everything.get("/api/flags").status_code == 200
    assert everything.get("/api/admin/feature-flags").status_code == 200
    # Acting in IAC they have the three roles' union and nothing of the system's.
    assert everything.get("/api/v1/jobs", role=JUDGE, jurisdiction="IAC").status_code == 200
    assert everything.get("/api/admin/feature-flags", role=JUDGE, jurisdiction="IAC").status_code == 403


@pytest.mark.real_jurisdictions
def test_the_role_a_user_sees_as_theirs_is_the_primary_role(world, union_on):
    """GET /api/admin/me shows one role: the primary one of those that apply (Judge first)."""
    person = world.person("Show Me", ("IAC", ADMIN), ("IAC", LTM))
    me = person.get("/api/admin/me", role=LTM, jurisdiction="IAC")
    assert me.status_code == 200 and me.json()["role"] == ADMIN
    judge = world.person("Show Judge", ("IAC", JUDGE), ("IAC", LTM))
    assert judge.get("/api/admin/me", role=LTM, jurisdiction="IAC").json()["role"] == JUDGE


@pytest.mark.real_jurisdictions
def test_the_role_a_user_sees_as_theirs_is_the_role_they_act_in_with_the_union_off(world):
    person = world.person("Show Me", ("IAC", ADMIN), ("IAC", LTM))
    me = person.get("/api/admin/me", role=LTM, jurisdiction="IAC")
    assert me.status_code == 200 and me.json()["role"] == LTM


@pytest.mark.real_jurisdictions
def test_a_denial_under_the_union_is_audited_with_the_roles_that_applied(world, union_on):
    person = world.person("Denied Both", ("IAC", JUDGE), ("IAC", LTM))
    assert person.get("/api/admin/feature-flags", role=JUDGE, jurisdiction="IAC").status_code == 403
    (row,) = world.audit("ACCESS_DENIED")
    assert row.held_roles == [JUDGE, LTM]
    # A refusal has no authorising role: the primary role of the set, and the set (backend-12).
    assert row.active_role == JUDGE
    assert row.active_roles == [JUDGE, LTM]


# ---------------------------------------------------------------------------
# The audit rows: the set of roles that applied and the role that authorised the route (backend-12, DIAAT-555)
# ---------------------------------------------------------------------------

PROBE_STREAM_BODY = [b"one", b"two"]


def _probe_routes():
    """Routes of our own, behind the real token and permission dependencies of each area, that each write one audit
    row the way the real handlers do: ``audited`` in an async handler, ``record_audit`` in a plain ``def`` one (run
    in the threadpool), and a streamed response whose row is built when its handler runs."""
    from fastapi import APIRouter, Depends

    from transcribe_api.domain.audit import audited, record_audit
    from transcribe_api.domain.auth.dependencies_dictation import require_permission as dictation_permission
    from transcribe_api.domain.auth.dependencies_recording import require_permission as recording_permission

    router = APIRouter(prefix="/probe")

    @router.get("/judge-async")
    async def judge_async(user=Depends(dictation_permission("dictation.use"))):
        async with audited("probe.async", actor_id=user.id, object_type="probe", object_id=None):
            return {}

    @router.get("/judge-sync")
    def judge_sync(user=Depends(recording_permission("recording.own"))):
        record_audit("probe.sync", actor_id=user.id, outcome="success", object_type="probe")
        return {}

    @router.get("/admin")
    async def admin(user=Depends(dictation_permission("users.manage"))):
        async with audited("probe.admin", actor_id=user.id, object_type="probe", object_id=None):
            return {}

    @router.get("/shared-by-three")
    async def shared(user=Depends(dictation_permission("admin.access"))):
        async with audited("probe.admin_access", actor_id=user.id, object_type="probe", object_id=None):
            return {}

    @router.get("/content")
    async def content(user=Depends(dictation_permission("document_content.read"))):
        async with audited("probe.content", actor_id=user.id, object_type="probe", object_id=None):
            return {}

    @router.get("/stream")
    async def stream(user=Depends(dictation_permission("dictation.use"))):
        async def body():
            for chunk in PROBE_STREAM_BODY:
                yield chunk

        # The ``AuditedAction`` is built here, after the permission dependency ran, as a streamed export's is.
        async with audited("probe.stream", actor_id=user.id, object_type="probe", object_id=None) as action:
            return action.streaming_response(body())

    return router


@pytest.fixture
def probe_world(jurisdiction_db, monkeypatch):
    from tests.unit import admin_fixtures
    from transcribe_api.api.routes_recording import limiter
    from transcribe_api.domain import audit

    real_build_app = admin_fixtures.build_app

    def build_app_with_probes():
        app = real_build_app()
        app.include_router(_probe_routes())
        return app

    SQLModel.metadata.create_all(jurisdiction_db, tables=[Hearing.__table__])
    limiter.reset()
    monkeypatch.setattr(admin_fixtures, "build_app", build_app_with_probes)
    monkeypatch.setattr(audit, "get_engine", lambda: jurisdiction_db)  # where a refusal's row is written
    yield make_world(jurisdiction_db, monkeypatch)
    af.unstub_entra()
    limiter.reset()


def _only_row(world, event_type: str):
    (row,) = world.audit(event_type)
    return row


@pytest.mark.real_jurisdictions
def test_an_administrator_who_is_also_a_judge_is_audited_as_the_role_that_authorised_each_route(probe_world, union_on):
    world = probe_world
    both = world.person("Both Roles", ("IAC", ADMIN), ("IAC", JUDGE))
    iac = world.jurisdiction("IAC").id

    for path in ("/probe/judge-async", "/probe/judge-sync", "/probe/admin"):
        response = both.get(path, role=ADMIN, jurisdiction="IAC")
        assert response.status_code == 200, (path, response.text)

    for event_type, authorising in (
        ("probe.async", JUDGE),
        ("probe.sync", JUDGE),  # a plain def route: the threadpool copies the context the dependency set
        ("probe.admin", ADMIN),
    ):
        row = _only_row(world, event_type)
        assert row.active_role == authorising, event_type
        assert row.active_roles == [JUDGE, ADMIN], event_type  # the set, in the order the roles are stored
        assert row.active_jurisdiction_id == iac, event_type
        assert row.outcome == "success"


@pytest.mark.real_jurisdictions
def test_the_token_role_does_not_decide_which_role_a_row_names_the_route_does(probe_world, union_on):
    """Whichever role the tab names, the token's context role is the primary one; the row names the route's."""
    world = probe_world
    both = world.person("Both Roles", ("IAC", ADMIN), ("IAC", JUDGE))

    assert both.get("/probe/admin", role=JUDGE, jurisdiction="IAC").status_code == 200
    assert both.get("/probe/judge-async", role=ADMIN, jurisdiction="IAC").status_code == 200

    assert _only_row(world, "probe.admin").active_role == ADMIN
    assert _only_row(world, "probe.async").active_role == JUDGE


@pytest.mark.real_jurisdictions
def test_a_permission_two_held_roles_grant_picks_the_same_role_whatever_the_order_given(probe_world, union_on):
    world = probe_world
    judge_and_manager = world.person("Judge And Manager", ("IAC", LTM), ("IAC", JUDGE))  # given manager first
    admin_and_manager = world.person("Admin And Manager", ("IAC", LTM), ("IAC", ADMIN))

    assert judge_and_manager.get("/probe/content", role=LTM, jurisdiction="IAC").status_code == 200
    assert admin_and_manager.get("/probe/shared-by-three", role=LTM, jurisdiction="IAC").status_code == 200

    content = _only_row(world, "probe.content")
    assert (content.active_role, content.active_roles) == (JUDGE, [JUDGE, LTM])  # Judge, not LegalTextManager
    admin_access = _only_row(world, "probe.admin_access")
    assert (admin_access.active_role, admin_access.active_roles) == (ADMIN, [LTM, ADMIN])  # not LegalTextManager


@pytest.mark.real_jurisdictions
def test_a_streamed_response_carries_the_authorising_role_in_the_row_written_when_the_body_ends(probe_world, union_on):
    both = probe_world.person("Both Roles", ("IAC", ADMIN), ("IAC", JUDGE))

    response = both.get("/probe/stream", role=ADMIN, jurisdiction="IAC")

    assert response.status_code == 200 and response.content == b"".join(PROBE_STREAM_BODY)
    row = _only_row(probe_world, "probe.stream")
    assert (row.active_role, row.active_roles) == (JUDGE, [JUDGE, ADMIN])


@pytest.mark.real_jurisdictions
def test_a_refusal_is_audited_with_the_primary_role_and_the_set_of_roles(probe_world, union_on):
    world = probe_world
    person = world.person("Denied Both", ("IAC", JUDGE), ("IAC", LTM))

    assert person.get("/probe/admin", role=JUDGE, jurisdiction="IAC").status_code == 403

    row = _only_row(world, "ACCESS_DENIED")
    assert (row.active_role, row.active_roles) == (JUDGE, [JUDGE, LTM])
    assert row.held_roles == [JUDGE, LTM]
    assert row.active_jurisdiction_id == world.jurisdiction("IAC").id
    assert world.audit("probe.admin") == []


@pytest.mark.real_jurisdictions
def test_a_global_role_row_has_no_jurisdiction_and_the_role_alone_as_its_set(probe_world, union_on):
    world = probe_world
    # Also a Judge in a jurisdiction: a global context is never mixed with a jurisdiction's roles (D1 (3)).
    super_admin = world.person("Super Judge", (None, SUPER), ("IAC", JUDGE))
    assert super_admin.get("/probe/shared-by-three", role=SUPER, jurisdiction=None).status_code == 200

    row = _only_row(world, "probe.admin_access")
    assert row.active_jurisdiction_id is None
    assert (row.active_role, row.active_roles) == (SUPER, [SUPER])


@pytest.mark.real_jurisdictions
def test_with_the_union_off_a_row_has_the_role_acted_in_and_the_set_is_that_one_role(probe_world):
    world = probe_world
    both = world.person("Both Roles", ("IAC", ADMIN), ("IAC", JUDGE))

    assert both.get("/probe/admin", role=ADMIN, jurisdiction="IAC").status_code == 200
    assert both.get("/probe/judge-async", role=JUDGE, jurisdiction="IAC").status_code == 200
    assert both.get("/probe/judge-async", role=ADMIN, jurisdiction="IAC").status_code == 403

    admin_row = _only_row(world, "probe.admin")
    assert (admin_row.active_role, admin_row.active_roles) == (ADMIN, [ADMIN])
    judge_row = _only_row(world, "probe.async")
    assert (judge_row.active_role, judge_row.active_roles) == (JUDGE, [JUDGE])
    (denied,) = world.audit("ACCESS_DENIED")
    assert (denied.active_role, denied.active_roles, denied.held_roles) == (ADMIN, [ADMIN], [ADMIN])


@pytest.mark.real_jurisdictions
def test_the_audit_context_of_one_request_does_not_leak_into_the_next(probe_world, union_on):
    """The re-stamp lives in the request's own context: a Judge-route request that follows an administrator-route
    one by the same person is a Judge row, and a worker (no request) has none."""
    both = probe_world.person("Both Roles", ("IAC", ADMIN), ("IAC", JUDGE))
    assert both.get("/probe/admin", role=ADMIN, jurisdiction="IAC").status_code == 200
    assert both.get("/probe/judge-async", role=ADMIN, jurisdiction="IAC").status_code == 200
    assert context.audit_context_fields() == {"active_jurisdiction_id": None, "active_role": None, "active_roles": None}


# The pieces, without a request.


def test_no_audit_context_means_null_fields_and_a_restamp_does_nothing():
    context.set_audit_context(None)
    context.restamp_authorising_role(JUDGE)

    assert context.audit_context_fields() == {"active_jurisdiction_id": None, "active_role": None, "active_roles": None}


def test_the_audit_fields_are_the_jurisdiction_the_authorising_role_and_the_set_and_a_restamp_keeps_the_rest():
    jurisdiction_id = uuid4()
    try:
        context.set_audit_context(context.AuditContext(jurisdiction_id, JUDGE, (JUDGE, ADMIN)))
        context.restamp_authorising_role(ADMIN)
        fields = context.audit_context_fields()
    finally:
        context.set_audit_context(None)

    assert fields == {
        "active_jurisdiction_id": jurisdiction_id,
        "active_role": ADMIN,
        "active_roles": [JUDGE, ADMIN],
    }


def test_a_context_built_without_a_set_reads_as_its_one_role_and_one_with_no_role_as_no_set():
    try:
        context.set_audit_context(context.AuditContext(None, SUPER))
        assert context.audit_context_fields()["active_roles"] == [SUPER]
        context.set_audit_context(context.AuditContext(None, None))
        assert context.audit_context_fields()["active_roles"] is None
        context.restamp_authorising_role(None)  # nothing authorised: the stamp stays
        assert context.audit_context_fields()["active_role"] is None
    finally:
        context.set_audit_context(None)


@pytest.mark.parametrize(
    ("union", "expected_role", "expected_set"),
    [(True, JUDGE, (JUDGE, ADMIN)), (False, ADMIN, (ADMIN,))],
    ids=["union on", "union off"],
)
def test_the_token_stamp_is_the_primary_role_and_the_set_that_applies(monkeypatch, union, expected_role, expected_set):
    """``_stamp_audit_context`` (run when the token is resolved) stamps the set and its primary role; with the flag
    off the context's one role."""
    import asyncio

    from transcribe_api.domain import jurisdictions
    from transcribe_api.domain.auth import token_auth
    from transcribe_api.domain.auth.app_token import AppPrincipal

    jurisdiction_id = uuid4()
    monkeypatch.setattr(jurisdictions, "known_jurisdiction_id", lambda code: jurisdiction_id)
    ctx = Context("IAC", ADMIN)  # the context role is the one the token names
    now = datetime.now(UTC)
    principal = AppPrincipal(
        user_id=uuid4(),
        sysadmin=False,
        assignments=(Context("IAC", ADMIN), Context("IAC", JUDGE)),
        ctx=ctx,
        issued_at=now,
        expires_at=now,
    )
    user = type("U", (), {"union_roles": union})()

    async def stamp_and_read():  # asyncio.run copies the context: read where it was set, as a request does
        await token_auth._stamp_audit_context(principal, user)
        return context.audit_context_fields()

    fields = asyncio.run(stamp_and_read())

    assert fields == {
        "active_jurisdiction_id": jurisdiction_id,
        "active_role": expected_role,
        "active_roles": list(expected_set),
    }

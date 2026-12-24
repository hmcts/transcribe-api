"""Who may assign what, and the assignment endpoints (DIAAT-383, DIAAT-391, DIAAT-394).

Every case of the contract's section 1, as the real API answers it: allowed and each way of being
refused, with the 403 codes (``assignment_not_allowed``, ``jurisdiction_not_in_scope``), what is
written to the database and to the audit log, and the pending (email-only) assignments that are claimed
at a first sign-in and can be removed by the id the user list gave them.
"""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from sqlmodel import Session, select

from tests.unit import auth_fixtures as af
from tests.unit.admin_fixtures import ADMIN, JUDGE, LTM, SUPER, SYSTEM, Person, make_world
from tests.unit.flag_helpers import flags_on
from transcribe_api.domain.models_dictation import RoleAssignment

pytestmark = pytest.mark.real_jurisdictions


@pytest.fixture
def world(jurisdiction_db, monkeypatch):
    yield make_world(jurisdiction_db, monkeypatch)
    af.unstub_entra()


@pytest.fixture
def cast(world):
    """The people of the contract's table, plus a target with no role yet."""
    return type(
        "Cast",
        (),
        {
            "jadmin_iac": world.person("Admin IAC", ("IAC", ADMIN)),
            "jadmin_et": world.person("Admin ET", ("ET", ADMIN)),
            "jsuper": world.person("Super", (None, SUPER)),
            "sysadmin": world.person("Sysadmin", sysadmin=True),
            "judge": world.person("Judge IAC", ("IAC", JUDGE)),
            "ltm": world.person("LTM IAC", ("IAC", LTM)),
            "bob": world.person("Bob Target"),
        },
    )


def assign(
    actor: Person, target: Person | None, jurisdiction: str | None, role: str, *, as_role=None, at=None, **extra
):
    body = {
        "user_id": str(target.user_id) if target else None,
        "email": None,
        "jurisdiction": jurisdiction,
        "role": role,
    }
    body.update(extra)
    return actor.post("/api/admin/assignments", role=as_role, jurisdiction=at, json=body)


def code(response) -> str:
    return response.json()["detail"]["code"]


# --- JurisdictionAdministrator: Judge and LegalTextManager in its own jurisdiction only ----------------


@pytest.mark.parametrize("role", [JUDGE, LTM])
def test_a_jurisdiction_administrator_assigns_judge_and_legal_text_manager_in_its_jurisdiction(world, cast, role):
    response = assign(cast.jadmin_iac, cast.bob, "IAC", role, as_role=ADMIN, at="IAC")

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["id"] and body["role"] == role and body["user_id"] == str(cast.bob.user_id)
    assert body["jurisdiction"] == {"code": "IAC", "name": "Immigration and Asylum Chamber"}
    assert body["pending"] is False and body["email"] == cast.bob.email
    assert world.assignments_of(cast.bob) == {("IAC", role)}
    with Session(world.engine) as session:
        row = session.get(RoleAssignment, UUID(body["id"]))
        assert row.granted_by == cast.jadmin_iac.user_id


@pytest.mark.parametrize("role", [JUDGE, LTM])
def test_a_jurisdiction_administrator_cannot_assign_in_another_jurisdiction(world, cast, role):
    response = assign(cast.jadmin_iac, cast.bob, "ET", role, as_role=ADMIN, at="IAC")

    assert response.status_code == 403 and code(response) == "jurisdiction_not_in_scope"
    assert world.assignments_of(cast.bob) == set()


@pytest.mark.parametrize("jurisdiction", ["IAC", "ET"])
def test_a_jurisdiction_administrator_never_assigns_jurisdiction_administrator(world, cast, jurisdiction):
    response = assign(cast.jadmin_iac, cast.bob, jurisdiction, ADMIN, as_role=ADMIN, at="IAC")

    assert response.status_code == 403 and code(response) == "assignment_not_allowed"
    assert world.assignments_of(cast.bob) == set()


def test_a_jurisdiction_administrator_never_assigns_super_administrator_or_system_administrator(world, cast):
    for jurisdiction, role in ((None, SUPER), ("IAC", SUPER), ("IAC", SYSTEM), (None, SYSTEM)):
        response = assign(cast.jadmin_iac, cast.bob, jurisdiction, role, as_role=ADMIN, at="IAC")
        assert response.status_code == 403 and code(response) == "assignment_not_allowed", (jurisdiction, role)
    assert world.assignments_of(cast.bob) == set()


def test_a_jurisdiction_administrator_gives_judge_and_legal_text_manager_to_another_and_to_itself(world, cast):
    for target in (cast.bob, cast.jadmin_iac):
        for role in (JUDGE, LTM):
            response = assign(cast.jadmin_iac, target, "IAC", role, as_role=ADMIN, at="IAC")
            assert response.status_code == 201, (target.name, role, response.text)

    assert world.assignments_of(cast.bob) == {("IAC", JUDGE), ("IAC", LTM)}
    assert world.assignments_of(cast.jadmin_iac) == {("IAC", ADMIN), ("IAC", JUDGE), ("IAC", LTM)}
    me = cast.jadmin_iac.sign_in().json()["me"]
    assert sorted(a["role"] for a in me["assignments"]) == sorted([ADMIN, JUDGE, LTM])
    for role in (JUDGE, LTM):
        assert cast.jadmin_iac.get("/api/admin/roles", role=role, jurisdiction="IAC").status_code == 403


# --- JurisdictionSuperAdministrator: JurisdictionAdministrator in any jurisdiction, nothing else ---------


@pytest.mark.parametrize("jurisdiction", ["IAC", "ET"])
def test_a_super_administrator_assigns_jurisdiction_administrator_in_any_jurisdiction(world, cast, jurisdiction):
    response = assign(cast.jsuper, cast.bob, jurisdiction, ADMIN, as_role=SUPER)

    assert response.status_code == 201, response.text
    assert world.assignments_of(cast.bob) == {(jurisdiction, ADMIN)}


def test_a_super_administrator_gives_jurisdiction_administrator_in_two_jurisdictions_to_another_and_to_itself(
    world, cast
):
    for target in (cast.bob, cast.jsuper):
        for jurisdiction in ("IAC", "ET"):
            response = assign(cast.jsuper, target, jurisdiction, ADMIN, as_role=SUPER)
            assert response.status_code == 201, (target.name, jurisdiction, response.text)

    assert world.assignments_of(cast.bob) == {("IAC", ADMIN), ("ET", ADMIN)}
    assert world.assignments_of(cast.jsuper) == {(None, SUPER), ("IAC", ADMIN), ("ET", ADMIN)}
    assert cast.jsuper.get("/api/admin/users", role=ADMIN, jurisdiction="ET").status_code == 200


def test_a_super_administrator_removes_its_own_jurisdiction_administrator_role(world, cast):
    given = assign(cast.jsuper, cast.jsuper, "IAC", ADMIN, as_role=SUPER)
    assert given.status_code == 201

    removed = cast.jsuper.delete(f"/api/admin/assignments/{given.json()['id']}", role=SUPER)

    assert removed.status_code == 204
    assert world.assignments_of(cast.jsuper) == {(None, SUPER)}


@pytest.mark.parametrize("target", ["bob", "jsuper"])
@pytest.mark.parametrize("role", [JUDGE, LTM])
@pytest.mark.parametrize("jurisdiction", ["IAC", "ET"])
def test_a_super_administrator_is_refused_judge_and_legal_text_manager(world, cast, target, role, jurisdiction):
    person = getattr(cast, target)
    before = world.assignments_of(person)

    response = assign(cast.jsuper, person, jurisdiction, role, as_role=SUPER)

    assert response.status_code == 403 and code(response) == "assignment_not_allowed"
    assert world.assignments_of(person) == before


def test_only_a_system_administrator_assigns_the_super_administrator_role(world, cast):
    refused = assign(cast.jsuper, cast.bob, None, SUPER, as_role=SUPER)
    assert refused.status_code == 403 and code(refused) == "assignment_not_allowed"
    assert world.assignments_of(cast.bob) == set()

    allowed = assign(cast.sysadmin, cast.bob, None, SUPER)
    assert allowed.status_code == 201 and allowed.json()["jurisdiction"] is None
    assert world.assignments_of(cast.bob) == {(None, SUPER)}


def test_nobody_can_grant_system_administrator(world, cast):
    for actor, as_role, at in (
        (cast.jsuper, SUPER, None),
        (cast.sysadmin, None, None),
        (cast.jadmin_iac, ADMIN, "IAC"),
    ):
        for jurisdiction in (None, "IAC"):
            response = assign(actor, cast.bob, jurisdiction, SYSTEM, as_role=as_role, at=at)
            assert response.status_code == 403 and code(response) == "assignment_not_allowed"
    # Not even to themselves.
    response = assign(cast.sysadmin, cast.sysadmin, None, SYSTEM)
    assert response.status_code == 403 and code(response) == "assignment_not_allowed"
    with Session(world.engine) as session:
        assert session.exec(select(RoleAssignment).where(RoleAssignment.role == SYSTEM)).all() == []


@pytest.mark.parametrize("role", ["Normal", "Admin", "judge", ""])
def test_a_role_that_does_not_exist_is_a_400(world, cast, role):
    response = assign(cast.jsuper, cast.bob, "IAC", role, as_role=SUPER)
    assert response.status_code == 400 and code(response) == "invalid_role"


# --- SystemAdministrator: JurisdictionSuperAdministrator only, for others and for themselves (DIAAT-403) --


@pytest.mark.parametrize("target", ["bob", "sysadmin"])
@pytest.mark.parametrize("role", [ADMIN, JUDGE, LTM])
def test_a_system_administrator_gives_no_role_in_a_jurisdiction_to_anyone(world, cast, target, role):
    person = getattr(cast, target)
    response = assign(cast.sysadmin, person, "IAC", role)
    assert response.status_code == 403 and code(response) == "assignment_not_allowed"
    assert world.assignments_of(person) == set()


def test_a_system_administrator_can_give_themselves_super_administrator_and_take_it_away(world, cast):
    """How the first JurisdictionSuperAdministrator of an environment is set up (DIAAT-394)."""
    response = assign(cast.sysadmin, cast.sysadmin, None, SUPER)
    assert response.status_code == 201, response.text
    assert world.assignments_of(cast.sysadmin) == {(None, SUPER)}
    assert cast.sysadmin.delete(f"/api/admin/assignments/{response.json()['id']}").status_code == 204
    assert world.assignments_of(cast.sysadmin) == set()


# --- nobody takes away the role they are acting in ------------------------------------------------------


def test_a_jurisdiction_administrator_cannot_remove_the_administrator_role_it_acts_in(world, cast):
    assignment_id = _assignment_id(world, cast.jadmin_iac, "IAC", ADMIN)
    removal = cast.jadmin_iac.delete(f"/api/admin/assignments/{assignment_id}", role=ADMIN, jurisdiction="IAC")
    assert removal.status_code == 403 and code(removal) == "assignment_not_allowed"
    assert removal.json()["detail"]["message"] == "You cannot remove the role you are acting in."
    assert world.assignments_of(cast.jadmin_iac) == {("IAC", ADMIN)}


def test_a_super_administrator_cannot_remove_the_super_administrator_role_it_acts_in(world, cast):
    assignment_id = _assignment_id(world, cast.jsuper, None, SUPER)
    removal = cast.jsuper.delete(f"/api/admin/assignments/{assignment_id}", role=SUPER)
    assert removal.status_code == 403 and code(removal) == "assignment_not_allowed"
    assert removal.json()["detail"]["message"] == "You cannot remove the role you are acting in."
    assert world.assignments_of(cast.jsuper) == {(None, SUPER)}


@pytest.mark.parametrize("role", [JUDGE, LTM])
def test_a_jurisdiction_administrator_removes_its_own_judge_or_legal_text_manager_role(world, cast, role):
    given = assign(cast.jadmin_iac, cast.jadmin_iac, "IAC", role, as_role=ADMIN, at="IAC")
    assert given.status_code == 201
    removed = cast.jadmin_iac.delete(f"/api/admin/assignments/{given.json()['id']}", role=ADMIN, jurisdiction="IAC")
    assert removed.status_code == 204
    assert world.assignments_of(cast.jadmin_iac) == {("IAC", ADMIN)}


# --- the union of roles (DIAAT-555, D1): the same rules over every role held where you act ----------------


@pytest.fixture
def union_on(monkeypatch):
    from transcribe_api.domain import feature_flags

    flags_on(monkeypatch, "union_roles")
    assert feature_flags.is_union_roles_enabled() is True


def test_under_the_union_nobody_removes_any_role_they_act_in(world, cast, union_on):
    """BD-C: an administrator who is also a Judge and a LegalTextManager cannot remove any of the three."""
    for role in (JUDGE, LTM):
        assert assign(cast.jadmin_iac, cast.jadmin_iac, "IAC", role, as_role=ADMIN, at="IAC").status_code == 201
    for held in (ADMIN, JUDGE, LTM):
        assignment_id = _assignment_id(world, cast.jadmin_iac, "IAC", held)
        for acting_as in (ADMIN, JUDGE, LTM):
            removal = cast.jadmin_iac.delete(
                f"/api/admin/assignments/{assignment_id}", role=acting_as, jurisdiction="IAC"
            )
            assert removal.status_code == 403, (held, acting_as, removal.text)
            # Acting as the administrator or as another role of the union, the refusal is the self-removal rule
            # (acting as Judge or LegalTextManager the union gives them the administrator's rights too).
            assert code(removal) == "assignment_not_allowed"
            assert removal.json()["detail"]["message"] == "You cannot remove the role you are acting in."
    assert world.assignments_of(cast.jadmin_iac) == {("IAC", ADMIN), ("IAC", JUDGE), ("IAC", LTM)}


def test_under_the_union_another_administrator_removes_the_role_and_a_role_held_elsewhere_is_not_acted_in(
    world, cast, union_on
):
    assert assign(cast.jadmin_iac, cast.jadmin_iac, "IAC", JUDGE, as_role=ADMIN, at="IAC").status_code == 201
    judge_id = _assignment_id(world, cast.jadmin_iac, "IAC", JUDGE)
    other_admin = world.person("Second Admin", ("IAC", ADMIN))
    removed = other_admin.delete(f"/api/admin/assignments/{judge_id}", role=ADMIN, jurisdiction="IAC")
    assert removed.status_code == 204
    assert world.assignments_of(cast.jadmin_iac) == {("IAC", ADMIN)}

    # A role held in another jurisdiction is not one they act in, and not one they reach from here either.
    elsewhere = world.person("Admin Here Judge There", ("IAC", ADMIN), ("ET", JUDGE))
    et_judge = _assignment_id(world, elsewhere, "ET", JUDGE)
    refused = elsewhere.delete(f"/api/admin/assignments/{et_judge}", role=ADMIN, jurisdiction="IAC")
    assert refused.status_code == 403 and code(refused) == "jurisdiction_not_in_scope"
    assert world.assignments_of(elsewhere) == {("IAC", ADMIN), ("ET", JUDGE)}


def test_under_the_union_a_judge_who_is_also_an_administrator_assigns_and_lists_roles_as_an_administrator(
    world, cast, union_on
):
    person = world.person("Judge And Admin", ("IAC", JUDGE), ("IAC", ADMIN))
    listed = person.get("/api/admin/roles", role=JUDGE, jurisdiction="IAC")
    assert listed.status_code == 200 and listed.json() == {"roles": [JUDGE, LTM], "tester_roles": [JUDGE, LTM]}
    assert assign(person, cast.bob, "IAC", LTM, as_role=JUDGE, at="IAC").status_code == 201
    assert assign(person, cast.bob, "IAC", ADMIN, as_role=JUDGE, at="IAC").status_code == 403
    # A role in another jurisdiction gives nothing here.
    assert assign(person, cast.bob, "ET", LTM, as_role=JUDGE, at="IAC").json()["detail"]["code"] == (
        "jurisdiction_not_in_scope"
    )


def test_under_the_union_a_judge_and_legal_text_manager_without_the_administrator_role_assign_nothing(
    world, cast, union_on
):
    person = world.person("Judge And Manager", ("IAC", JUDGE), ("IAC", LTM))
    assert person.get("/api/admin/roles", role=JUDGE, jurisdiction="IAC").status_code == 403
    assert assign(person, cast.bob, "IAC", JUDGE, as_role=LTM, at="IAC").status_code == 403


def test_under_the_union_an_assignment_is_by_the_system_permission_only_in_the_system_context(union_on):
    from tests.unit import union_fixtures as uf
    from transcribe_api.domain import user_admin
    from transcribe_api.domain.auth.app_token import Context

    system = uf.system_administrator_who_holds_every_stored_role(
        "dictation", acting=Context(None, SYSTEM), union_roles=True
    )
    assert user_admin._by_system_permission(system, SUPER) is True
    in_iac = uf.system_administrator_who_holds_every_stored_role(
        "dictation", acting=Context(uf.ACTING, JUDGE), union_roles=True
    )
    # Acting in a jurisdiction they have none of the system's permissions, whatever the union holds.
    assert user_admin._by_system_permission(in_iac, JUDGE) is False
    assert user_admin._by_system_permission(in_iac, SUPER) is False


# --- giving yourself a role: the same rules as giving it to anyone else (DIAAT-406) ----------------------


def test_a_super_administrator_gives_itself_jurisdiction_administrator_in_any_jurisdiction(world, cast):
    for jurisdiction in ("IAC", "ET"):
        response = assign(cast.jsuper, cast.jsuper, jurisdiction, ADMIN, as_role=SUPER)
        assert response.status_code == 201, (jurisdiction, response.text)
    assert world.assignments_of(cast.jsuper) == {(None, SUPER), ("IAC", ADMIN), ("ET", ADMIN)}


@pytest.mark.parametrize("role", [JUDGE, LTM])
def test_a_jurisdiction_administrator_gives_itself_judge_or_legal_text_manager_in_its_jurisdiction_only(
    world, cast, role
):
    response = assign(cast.jadmin_iac, cast.jadmin_iac, "IAC", role, as_role=ADMIN, at="IAC")
    assert response.status_code == 201, response.text
    elsewhere = assign(cast.jadmin_iac, cast.jadmin_iac, "ET", role, as_role=ADMIN, at="IAC")
    assert elsewhere.status_code == 403 and code(elsewhere) == "jurisdiction_not_in_scope"
    assert world.assignments_of(cast.jadmin_iac) == {("IAC", ADMIN), ("IAC", role)}


@pytest.mark.parametrize(
    ("who", "as_role", "at", "given", "jurisdiction"),
    [
        ("jadmin_iac", ADMIN, "IAC", ADMIN, "IAC"),
        ("jadmin_iac", ADMIN, "IAC", SUPER, None),
        ("jsuper", SUPER, None, SUPER, None),
        ("jsuper", SUPER, None, JUDGE, "IAC"),
        ("jsuper", SUPER, None, LTM, "ET"),
    ],
)
def test_nobody_gives_themselves_a_role_they_may_not_give_others(world, cast, who, as_role, at, given, jurisdiction):
    person = getattr(cast, who)
    before = world.assignments_of(person)
    response = assign(person, person, jurisdiction, given, as_role=as_role, at=at)
    assert response.status_code == 403 and code(response) == "assignment_not_allowed"
    assert world.assignments_of(person) == before


@pytest.mark.parametrize(("who", "held"), [("judge", JUDGE), ("ltm", LTM)])
@pytest.mark.parametrize("given", [JUDGE, LTM, ADMIN])
def test_a_judge_or_legal_text_manager_gives_themselves_no_role(world, cast, who, held, given):
    """They raise an access request instead."""
    person = getattr(cast, who)
    response = assign(person, person, "IAC", given, as_role=held, at="IAC")
    assert response.status_code == 403 and code(response) == "permission_denied"
    assert world.assignments_of(person) == {("IAC", held)}


def test_the_email_of_your_own_account_is_still_you(world, cast):
    """Naming yourself by email is not a way round the rule."""
    response = cast.jadmin_iac.post(
        "/api/admin/assignments",
        role=ADMIN,
        jurisdiction="IAC",
        json={"email": cast.jadmin_iac.email.upper(), "jurisdiction": "ET", "role": ADMIN},
    )
    assert response.status_code == 403 and code(response) == "assignment_not_allowed"


# --- who may call at all ----------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["judge", "bob"])
def test_a_judge_or_a_user_with_no_role_may_not_assign(world, cast, who):
    person = getattr(cast, who)
    role = JUDGE if who == "judge" else None
    response = assign(person, cast.bob, "IAC", JUDGE, as_role=role, at="IAC" if role else None)
    assert response.status_code == 403
    assert code(response) == ("permission_denied" if who == "judge" else "context_required")
    assert world.assignments_of(cast.bob) == set()


# --- what is a valid assignment -----------------------------------------------------------------------


def test_the_target_is_a_user_or_an_email_not_both_and_not_neither(world, cast):
    both = cast.jsuper.post(
        "/api/admin/assignments",
        role=SUPER,
        json={"user_id": str(cast.bob.user_id), "email": "x@y.test", "jurisdiction": "IAC", "role": JUDGE},
    )
    neither = cast.jsuper.post("/api/admin/assignments", role=SUPER, json={"jurisdiction": "IAC", "role": JUDGE})
    assert both.status_code == neither.status_code == 400
    assert code(both) == code(neither) == "invalid_target"


def test_a_role_in_a_jurisdiction_needs_the_jurisdiction_and_the_global_role_has_none(world, cast):
    no_jurisdiction = assign(cast.jadmin_iac, cast.bob, None, JUDGE, as_role=ADMIN, at="IAC")
    assert no_jurisdiction.status_code == 400 and code(no_jurisdiction) == "invalid_assignment"
    admin_without = assign(cast.jsuper, cast.bob, None, ADMIN, as_role=SUPER)
    assert admin_without.status_code == 400 and code(admin_without) == "invalid_assignment"
    global_in_a_jurisdiction = assign(cast.sysadmin, cast.bob, "IAC", SUPER)
    assert global_in_a_jurisdiction.status_code == 400 and code(global_in_a_jurisdiction) == "invalid_assignment"


def test_a_jurisdiction_administrator_is_given_one_jurisdiction_per_assignment(world, cast):
    """DIAAT-403: never several jurisdictions at once; several separate assignments are fine."""
    several = cast.jsuper.post(
        "/api/admin/assignments",
        role=SUPER,
        json={"user_id": str(cast.bob.user_id), "jurisdiction": ["IAC", "ET"], "role": ADMIN},
    )
    assert several.status_code == 422
    for jurisdiction in ("IAC", "ET"):
        assert assign(cast.jsuper, cast.bob, jurisdiction, ADMIN, as_role=SUPER).status_code == 201
    assert world.assignments_of(cast.bob) == {("IAC", ADMIN), ("ET", ADMIN)}


def test_an_unknown_user_or_jurisdiction_is_a_404(world, cast):
    response = cast.jadmin_iac.post(
        "/api/admin/assignments",
        role=ADMIN,
        jurisdiction="IAC",
        json={"user_id": str(uuid4()), "jurisdiction": "IAC", "role": JUDGE},
    )
    assert response.status_code == 404 and code(response) == "user_not_found"
    response = assign(cast.jsuper, cast.bob, "NOPE", ADMIN, as_role=SUPER)
    assert response.status_code == 404 and code(response) == "jurisdiction_not_found"


def test_a_malformed_email_is_a_400(world, cast):
    response = cast.jsuper.post(
        "/api/admin/assignments", role=SUPER, json={"email": "not an email", "jurisdiction": "IAC", "role": JUDGE}
    )
    assert response.status_code == 400 and code(response) == "invalid_email"


def test_assigning_what_they_already_hold_is_a_409(world, cast):
    assert assign(cast.jadmin_iac, cast.bob, "IAC", JUDGE, as_role=ADMIN, at="IAC").status_code == 201
    again = assign(cast.jadmin_iac, cast.bob, "IAC", JUDGE, as_role=ADMIN, at="IAC")
    assert again.status_code == 409 and code(again) == "already_assigned"
    assert world.assignments_of(cast.bob) == {("IAC", JUDGE)}


def test_the_same_person_holds_several_roles_and_several_jurisdictions(world, cast):
    for admin, jurisdiction, role in (
        (cast.jadmin_iac, "IAC", JUDGE),
        (cast.jadmin_iac, "IAC", LTM),
        (cast.jadmin_et, "ET", JUDGE),
    ):
        assert assign(admin, cast.bob, jurisdiction, role, as_role=ADMIN, at=jurisdiction).status_code == 201
    assert world.assignments_of(cast.bob) == {("IAC", JUDGE), ("IAC", LTM), ("ET", JUDGE)}


# --- every change is audited -----------------------------------------------------------------------------


def test_an_assignment_is_audited_with_actor_active_context_target_and_change(world, cast):
    response = assign(cast.jadmin_iac, cast.bob, "IAC", JUDGE, as_role=ADMIN, at="IAC")
    assert response.status_code == 201

    (row,) = world.audit("assignment.added")
    assert row.user_id == str(cast.jadmin_iac.user_id) and row.outcome == "success"
    assert row.active_role == ADMIN and row.active_jurisdiction_id == world.iac.id
    assert row.detail["target_user_id"] == str(cast.bob.user_id)
    assert row.detail["jurisdiction"] == "IAC" and row.detail["role"] == JUDGE
    # No contact details of someone who has signed in.
    assert cast.bob.email not in str(row.detail)

    assert (
        cast.jadmin_iac.delete(
            f"/api/admin/assignments/{response.json()['id']}", role=ADMIN, jurisdiction="IAC"
        ).status_code
        == 204
    )
    (removed,) = world.audit("assignment.removed")
    assert removed.active_role == ADMIN and removed.detail["role"] == JUDGE
    assert removed.detail["target_user_id"] == str(cast.bob.user_id)


def test_a_system_administrator_is_audited_with_the_system_administrator_context(world, cast):
    assert assign(cast.sysadmin, cast.bob, None, SUPER).status_code == 201
    (row,) = world.audit("assignment.added")
    assert row.user_id == str(cast.sysadmin.user_id)
    assert row.active_role == "SystemAdministrator" and row.active_jurisdiction_id is None


def test_a_refused_change_is_audited_as_denied_and_writes_no_assignment(world, cast):
    assign(cast.jadmin_iac, cast.bob, "IAC", ADMIN, as_role=ADMIN, at="IAC")
    assign(cast.jadmin_iac, cast.bob, "ET", JUDGE, as_role=ADMIN, at="IAC")

    denied = world.audit("ACCESS_DENIED")
    assert sorted(row.detail["reason"] for row in denied) == ["assignment_not_allowed", "jurisdiction_not_in_scope"]
    assert all(row.outcome == "denied" and row.active_role == ADMIN for row in denied)
    assert world.audit("assignment.added") == []


# --- removing an assignment -----------------------------------------------------------------------------


def _assignment_id(world, person: Person, jurisdiction: str | None, role: str) -> str:
    with Session(world.engine) as session:
        for row in session.exec(select(RoleAssignment).where(RoleAssignment.user_id == person.user_id)).all():
            held_in = None
            if row.jurisdiction_id:
                held_in = next(code for code, j in world.jurisdictions.items() if j.id == row.jurisdiction_id)
            if (held_in, row.role) == (jurisdiction, role):
                return str(row.id)
    raise AssertionError("not assigned")


def test_removing_follows_the_same_rules_as_assigning(world, cast):
    world.give(cast.bob, "IAC", JUDGE)
    world.give(cast.bob, "ET", JUDGE)
    world.give(cast.bob, "IAC", ADMIN)
    iac_judge = _assignment_id(world, cast.bob, "IAC", JUDGE)
    et_judge = _assignment_id(world, cast.bob, "ET", JUDGE)
    iac_admin = _assignment_id(world, cast.bob, "IAC", ADMIN)

    # A JurisdictionAdministrator: Judge in its own jurisdiction only; never an administrator.
    other = cast.jadmin_iac.delete(f"/api/admin/assignments/{et_judge}", role=ADMIN, jurisdiction="IAC")
    assert other.status_code == 403 and code(other) == "jurisdiction_not_in_scope"
    admin = cast.jadmin_iac.delete(f"/api/admin/assignments/{iac_admin}", role=ADMIN, jurisdiction="IAC")
    assert admin.status_code == 403 and code(admin) == "assignment_not_allowed"
    assert world.assignments_of(cast.bob) == {("IAC", JUDGE), ("ET", JUDGE), ("IAC", ADMIN)}
    assert (
        cast.jadmin_iac.delete(f"/api/admin/assignments/{iac_judge}", role=ADMIN, jurisdiction="IAC").status_code == 204
    )

    # A system administrator removes only the global role: no judges, no jurisdiction administrators.
    for assignment_id in (et_judge, iac_admin):
        refused = cast.sysadmin.delete(f"/api/admin/assignments/{assignment_id}")
        assert refused.status_code == 403 and code(refused) == "assignment_not_allowed"

    # A super administrator removes jurisdiction administrators anywhere, and no judge.
    judge = cast.jsuper.delete(f"/api/admin/assignments/{et_judge}", role=SUPER)
    assert judge.status_code == 403 and code(judge) == "assignment_not_allowed"
    assert cast.jsuper.delete(f"/api/admin/assignments/{iac_admin}", role=SUPER).status_code == 204

    assert cast.jadmin_et.delete(f"/api/admin/assignments/{et_judge}", role=ADMIN, jurisdiction="ET").status_code == 204
    assert world.assignments_of(cast.bob) == set()


def test_only_a_system_administrator_removes_a_super_administrator(world, cast):
    world.give(cast.bob, None, SUPER)
    assignment = _assignment_id(world, cast.bob, None, SUPER)
    refused = cast.jsuper.delete(f"/api/admin/assignments/{assignment}", role=SUPER)
    assert refused.status_code == 403 and code(refused) == "assignment_not_allowed"
    assert cast.sysadmin.delete(f"/api/admin/assignments/{assignment}").status_code == 204
    assert world.assignments_of(cast.bob) == set()


def test_removing_an_unknown_assignment_is_a_404(world, cast):
    response = cast.jsuper.delete(f"/api/admin/assignments/{uuid4()}", role=SUPER)
    assert response.status_code == 404 and code(response) == "assignment_not_found"


# --- GET /api/admin/roles says what the rules allow ------------------------------------------------------


@pytest.mark.parametrize(
    ("who", "as_role", "at", "offered"),
    [
        ("jadmin_iac", ADMIN, "IAC", [JUDGE, LTM]),
        ("jsuper", SUPER, None, [ADMIN]),
        ("sysadmin", None, None, [SUPER]),
    ],
)
def test_the_roles_endpoint_offers_exactly_the_roles_the_rules_let_the_caller_assign(
    world, cast, who, as_role, at, offered
):
    actor = getattr(cast, who)
    listed = actor.get("/api/admin/roles", role=as_role, jurisdiction=at)
    testers = [role for role in offered if role in (JUDGE, LTM)]
    assert listed.status_code == 200 and listed.json() == {"roles": offered, "tester_roles": testers}
    assert SYSTEM not in listed.json()["roles"]

    # What it lists, the caller may assign to someone else (a fresh target each time) ...
    for role in offered:
        target = world.person(f"Target {role}")
        response = assign(actor, target, None if role == SUPER else "IAC", role, as_role=as_role, at=at)
        assert response.status_code == 201, (who, role, response.text)
    # ... and every other stored role they may not.
    for role in (JUDGE, LTM, ADMIN, SUPER):
        if role in offered:
            continue
        target = world.person(f"Not {role}")
        response = assign(actor, target, None if role == SUPER else "IAC", role, as_role=as_role, at=at)
        assert response.status_code == 403, (who, role)
        assert code(response) == "assignment_not_allowed"


def test_the_roles_endpoint_shape_is_pinned(world, cast):
    body = cast.jsuper.get("/api/admin/roles", role=SUPER).json()
    assert set(body) == {"roles", "tester_roles"} and isinstance(body["roles"], list)
    assert all(isinstance(role, str) for role in body["roles"])
    assert body["tester_roles"] == []  # a JurisdictionAdministrator is never in a test group
    admin = cast.jadmin_iac.get("/api/admin/roles", role=ADMIN, jurisdiction="IAC").json()
    assert admin["tester_roles"] == [r for r in admin["roles"] if r in (JUDGE, LTM)] and admin["tester_roles"]
    assert cast.judge.get("/api/admin/roles", role=JUDGE, jurisdiction="IAC").status_code == 403


# --- pending assignments, by email ------------------------------------------------------------------------


def test_an_assignment_by_email_is_pending_and_claimed_at_the_first_sign_in(world, cast):
    email = "New.Judge@Justice.gov.uk"
    response = cast.jadmin_iac.post(
        "/api/admin/assignments",
        role=ADMIN,
        jurisdiction="IAC",
        json={"email": f"  {email}  ", "jurisdiction": "IAC", "role": JUDGE},
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["pending"] is True and body["user_id"] is None and body["email"] == email.lower()
    assert body["id"] and body["jurisdiction"]["code"] == "IAC"
    assert world.pending_for(email) == {("IAC", JUDGE)}
    (row,) = world.audit("assignment.added")
    # Nobody to name by id: the address is kept, to say who it was for.
    assert row.detail["target_user_id"] is None and row.detail["target_email"] == email.lower()

    newcomer = Person(world, "New Judge", email=email)
    signed_in = newcomer.sign_in()
    me = signed_in.json()["me"]
    assert me["status"] == "ready"
    assert me["assignments"] == [
        {"jurisdiction": {"code": "IAC", "name": "Immigration and Asylum Chamber", "stage": "live"}, "role": JUDGE}
    ]
    assert world.pending_for(email) == set()
    assert world.assignments_of(newcomer) == {("IAC", JUDGE)}


def test_the_rules_apply_to_a_pending_assignment_too(world, cast):
    for jurisdiction, role, want in (
        ("ET", JUDGE, "jurisdiction_not_in_scope"),
        ("IAC", ADMIN, "assignment_not_allowed"),
    ):
        response = cast.jadmin_iac.post(
            "/api/admin/assignments",
            role=ADMIN,
            jurisdiction="IAC",
            json={"email": "later@justice.gov.uk", "jurisdiction": jurisdiction, "role": role},
        )
        assert response.status_code == 403 and code(response) == want
    assert world.pending_for("later@justice.gov.uk") == set()


def test_an_email_that_belongs_to_someone_who_has_signed_in_is_assigned_to_them(world, cast):
    response = cast.jadmin_iac.post(
        "/api/admin/assignments",
        role=ADMIN,
        jurisdiction="IAC",
        json={"email": cast.bob.email.upper(), "jurisdiction": "IAC", "role": JUDGE},
    )
    assert response.status_code == 201
    assert response.json()["pending"] is False and response.json()["user_id"] == str(cast.bob.user_id)
    assert world.assignments_of(cast.bob) == {("IAC", JUDGE)}
    assert world.pending_for(cast.bob.email) == set()


def test_a_pending_assignments_id_works_with_delete_and_nothing_is_claimed_afterwards(world, cast):
    email = "never@justice.gov.uk"
    created = cast.jadmin_iac.post(
        "/api/admin/assignments",
        role=ADMIN,
        jurisdiction="IAC",
        json={"email": email, "jurisdiction": "IAC", "role": LTM},
    ).json()

    # The user list shows it, with the id DELETE takes.
    listed = cast.jadmin_iac.get("/api/admin/users", role=ADMIN, jurisdiction="IAC", params={"search": "never"}).json()
    (row,) = [item for item in listed["items"] if item["email"] == email]
    assert row["pending"] is True and [a["id"] for a in row["assignments"]] == [created["id"]]

    assert (
        cast.jadmin_et.delete(f"/api/admin/assignments/{created['id']}", role=ADMIN, jurisdiction="ET").status_code
        == 403
    )
    assert (
        cast.jadmin_iac.delete(f"/api/admin/assignments/{created['id']}", role=ADMIN, jurisdiction="IAC").status_code
        == 204
    )
    assert world.pending_for(email) == set()
    (removed,) = world.audit("assignment.removed")
    assert removed.detail["target_email"] == email and removed.detail["target_user_id"] is None

    # They sign in later and get nothing.
    me = Person(world, "Never", email=email).sign_in().json()["me"]
    assert me["status"] == "no_access" and me["assignments"] == []
    assert (
        cast.jadmin_iac.delete(f"/api/admin/assignments/{created['id']}", role=ADMIN, jurisdiction="IAC").status_code
        == 404
    )


def test_assigning_the_same_email_twice_is_a_409(world, cast):
    body = {"email": "twice@justice.gov.uk", "jurisdiction": "IAC", "role": JUDGE}
    assert cast.jadmin_iac.post("/api/admin/assignments", role=ADMIN, jurisdiction="IAC", json=body).status_code == 201
    again = cast.jadmin_iac.post("/api/admin/assignments", role=ADMIN, jurisdiction="IAC", json=body)
    assert again.status_code == 409 and code(again) == "already_assigned"


# --- The jurisdiction's test group: the tester flag of a Judge or LegalTextManager role --------------------


def set_tester(actor: Person, assignment_id: UUID, tester: bool, **context):
    return actor.patch(f"/api/admin/assignments/{assignment_id}", json={"tester": tester}, **context)


def _tester(world, assignment_id: UUID) -> bool:
    with Session(world.engine) as session:
        return session.get(RoleAssignment, UUID(str(assignment_id))).tester


@pytest.mark.parametrize("role", [JUDGE, LTM])
def test_a_jurisdiction_administrator_puts_a_role_in_the_test_group_and_takes_it_out(world, cast, role):
    world.give(cast.bob, "IAC", role)
    assignment_id = _assignment_id(world, cast.bob, "IAC", role)

    added = set_tester(cast.jadmin_iac, assignment_id, True, role=ADMIN, jurisdiction="IAC")
    assert added.status_code == 200, added.text
    assert added.json() == {
        "id": str(assignment_id),
        "jurisdiction": {"code": "IAC", "name": "Immigration and Asylum Chamber"},
        "role": role,
        "tester": True,
    }
    assert _tester(world, assignment_id) is True
    (row,) = world.audit("test_group.added")
    assert row.active_role == ADMIN and row.detail["role"] == role
    assert row.detail["target_user_id"] == str(cast.bob.user_id)
    assert row.detail["assignment_id"] == str(assignment_id)

    # Again: nothing changes, nothing more is audited.
    assert set_tester(cast.jadmin_iac, assignment_id, True, role=ADMIN, jurisdiction="IAC").status_code == 200
    assert len(world.audit("test_group.added")) == 1

    removed = set_tester(cast.jadmin_iac, assignment_id, False, role=ADMIN, jurisdiction="IAC")
    assert removed.status_code == 200 and removed.json()["tester"] is False
    assert _tester(world, assignment_id) is False
    assert len(world.audit("test_group.removed")) == 1


def test_the_test_group_follows_the_same_rules_as_giving_the_role(world, cast):
    world.give(cast.bob, "ET", JUDGE)
    world.give(cast.bob, "IAC", ADMIN)
    et_judge = _assignment_id(world, cast.bob, "ET", JUDGE)
    iac_admin = _assignment_id(world, cast.bob, "IAC", ADMIN)

    other = set_tester(cast.jadmin_iac, et_judge, True, role=ADMIN, jurisdiction="IAC")
    assert other.status_code == 403 and code(other) == "jurisdiction_not_in_scope"
    for actor, context in ((cast.jsuper, {"role": SUPER}), (cast.sysadmin, {})):
        refused = set_tester(actor, et_judge, True, **context)
        assert refused.status_code == 403 and code(refused) == "assignment_not_allowed"
    judge = set_tester(cast.judge, et_judge, True, role=JUDGE, jurisdiction="IAC")
    assert judge.status_code == 403
    assert _tester(world, et_judge) is False

    # Only a Judge or LegalTextManager is in a test group: an administrator sees the jurisdiction anyway.
    admin = set_tester(cast.jsuper, iac_admin, True, role=SUPER)
    assert admin.status_code == 400 and code(admin) == "invalid_assignment"
    assert _tester(world, iac_admin) is False

    unknown = set_tester(cast.jadmin_et, uuid4(), True, role=ADMIN, jurisdiction="ET")
    assert unknown.status_code == 404 and code(unknown) == "assignment_not_found"
    assert world.audit("test_group.added") == []


def test_a_pending_assignment_can_be_put_in_the_test_group(world, cast):
    created = assign(cast.jadmin_iac, None, "IAC", JUDGE, as_role=ADMIN, at="IAC", email="new.judge@justice.gov.uk")
    assert created.status_code == 201, created.text
    assignment_id = UUID(created.json()["id"])

    assert set_tester(cast.jadmin_iac, assignment_id, True, role=ADMIN, jurisdiction="IAC").status_code == 200
    assert _tester(world, assignment_id) is True


def test_the_user_list_shows_the_test_group_and_lists_only_it_with_tester(world, cast):
    world.give(cast.bob, "IAC", JUDGE)
    assert assign(
        cast.jadmin_iac, None, "IAC", JUDGE, as_role=ADMIN, at="IAC", email="pending.tester@justice.gov.uk", tester=True
    ).json()["tester"] is True
    set_tester(cast.jadmin_iac, _assignment_id(world, cast.bob, "IAC", JUDGE), True, role=ADMIN, jurisdiction="IAC")

    everyone = cast.jadmin_iac.get("/api/admin/users", role=ADMIN, jurisdiction="IAC").json()["items"]
    shown = {u["email"]: [(a["role"], a["tester"]) for a in u["assignments"]] for u in everyone}
    assert shown[cast.bob.email] == [(JUDGE, True)]
    assert shown[cast.judge.email] == [(JUDGE, False)]

    group = cast.jadmin_iac.get(
        "/api/admin/users", params={"tester": "true"}, role=ADMIN, jurisdiction="IAC"
    ).json()
    assert sorted(u["email"] for u in group["items"]) == sorted([cast.bob.email, "pending.tester@justice.gov.uk"])
    assert group["total"] == 2


def test_the_test_group_changes_are_in_the_role_history(world, cast):
    world.give(cast.bob, "IAC", JUDGE)
    assignment_id = _assignment_id(world, cast.bob, "IAC", JUDGE)
    set_tester(cast.jadmin_iac, assignment_id, True, role=ADMIN, jurisdiction="IAC")
    set_tester(cast.jadmin_iac, assignment_id, False, role=ADMIN, jurisdiction="IAC")

    history = cast.jadmin_iac.get(
        "/api/admin/role-history", params={"user": str(cast.bob.user_id)}, role=ADMIN, jurisdiction="IAC"
    ).json()["items"]
    assert [(h["change"], h["role"], h["jurisdiction"]) for h in history] == [
        ("test_group.removed", JUDGE, "IAC"),
        ("test_group.added", JUDGE, "IAC"),
    ]

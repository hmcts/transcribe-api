"""DIAAT-332, DIAAT-390: a judge who sits in more than one jurisdiction works in the one their
context names.

They choose after signing in (PUT /api/me/context: tests/unit/test_session_api.py) and can
switch later: each token carries one context, and what a request does follows it. Each document
belongs to the jurisdiction it was produced in. Real lookups on SQLite.
"""

from __future__ import annotations

from uuid import uuid4

import jwt
import pytest
from fastapi import Request
from sqlmodel import Session, delete, select

from tests.unit import auth_fixtures as af
from tests.unit.admin_fixtures import ADMIN, JUDGE, LTM, SUPER, SYSTEM, make_world
from tests.unit.flag_helpers import flags_on
from tests.unit.jurisdiction_fixtures import (
    add_jurisdiction,
    add_member,
    add_user,
    client_as,
)
from transcribe_api.domain import feature_flags, interface_dictation
from transcribe_api.domain.assignments import Assignment
from transcribe_api.domain.auth import context as auth_context
from transcribe_api.domain.auth import permissions as p
from transcribe_api.domain.auth import sessions
from transcribe_api.domain.auth.app_token import Context
from transcribe_api.domain.models_dictation import RoleAssignment

pytestmark = pytest.mark.real_jurisdictions


@pytest.fixture
def judge_in_both(jurisdiction_db):
    iac = add_jurisdiction(jurisdiction_db, "IAC", settings={"template": "iac_decision"})
    et = add_jurisdiction(jurisdiction_db, "ET")
    judge = add_user(jurisdiction_db)
    add_member(jurisdiction_db, judge, iac)
    add_member(jurisdiction_db, judge, et)
    return judge, iac, et


def test_the_jurisdiction_follows_the_context_the_judge_switched_to(jurisdiction_db, judge_in_both, jurisdiction_app):
    judge, _iac, _et = judge_in_both
    et_client = client_as(jurisdiction_app, jurisdiction_db, judge, ctx=("ET", "Judge"))
    assert et_client.get("/api/jurisdictions/current").json()["code"] == "ET"
    # ...and the IAC once they have switched back (a new token, a new context).
    iac_client = client_as(jurisdiction_app, jurisdiction_db, judge, ctx=("IAC", "Judge"))
    assert iac_client.get("/api/jurisdictions/current").json()["code"] == "IAC"


def test_a_user_with_no_context_chosen_works_in_none(jurisdiction_db, judge_in_both, jurisdiction_app, mocker):
    judge, _iac, _et = judge_in_both
    fetch = mocker.patch("transcribe_api.api.routes_dictation.fetch_transcriptions_metadata", return_value=[])
    client = client_as(jurisdiction_app, jurisdiction_db, judge, ctx=None)

    for path in ("/api/transcriptions-metadata", "/api/jurisdictions/current"):
        response = client.get(path)
        assert response.status_code == 403, path
        assert response.json()["detail"]["code"] == "context_required", path
    fetch.assert_not_called()


def test_each_document_belongs_to_the_jurisdiction_it_was_produced_in(jurisdiction_db, judge_in_both, jurisdiction_app):
    """Two tabs, one in each jurisdiction (two contexts, one after the other: the context is the session's
    and a tab naming the other one is refused): each one's work goes to its own."""
    judge, iac, et = judge_in_both
    et_client = client_as(jurisdiction_app, jurisdiction_db, judge, ctx=("ET", "Judge"))
    et_tab = {"X-Jurisdiction": "ET"}
    saved = et_client.post("/api/transcriptions", json={"title": "ET claim"}, headers=et_tab)
    assert saved.status_code == 200
    # Their other tab, still saying IAC, is out of step with the ET context: nothing is saved.
    stale = et_client.post("/api/transcriptions", json={"title": "IAC appeal"}, headers={"X-Jurisdiction": "IAC"})
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "context_changed"

    iac_client = client_as(jurisdiction_app, jurisdiction_db, judge, ctx=("IAC", "Judge"))
    iac_client.post("/api/transcriptions", json={"title": "IAC appeal"})

    def titles(jurisdiction):
        return sorted(t.title for t in interface_dictation.fetch_transcriptions_metadata(judge.id, None, jurisdiction.id))

    assert titles(et) == ["ET claim"]
    assert titles(iac) == ["IAC appeal"]
    # (client_as signs every client of the app in as the latest: back to the ET context.)
    et_client = client_as(jurisdiction_app, jurisdiction_db, judge, ctx=("ET", "Judge"))
    assert [t["title"] for t in et_client.get("/api/transcriptions-metadata", headers=et_tab).json()] == ["ET claim"]


# --- choose a jurisdiction, not a role (DIAAT-555, DIAAT-551, D1, D22; backend-11) ---------------------------------
#
# With ``union_roles`` on a user chooses a jurisdiction: one context per jurisdiction (its role is the primary one of the
# roles held there), then the global ones, then SystemAdministrator. Off: the pairs of today.


@pytest.fixture
def union_on(monkeypatch):
    flags_on(monkeypatch, "union_roles")
    yield
    feature_flags.invalidate_cache()


@pytest.fixture
def world(jurisdiction_db, monkeypatch):
    yield make_world(jurisdiction_db, monkeypatch)
    af.unstub_entra()


def _bearer(token: str, **headers) -> dict:
    return {"Authorization": f"Bearer {token}", **headers}


def _claims(token: str) -> dict:
    return jwt.decode(token, af.APP_KEY, algorithms=["HS256"], audience="benchnotes")


def _put_context(world, token: str, body: dict, **headers):
    return world.client.put("/api/me/context", json=body, headers=_bearer(token, **headers))


def _assignment(code: str | None, role: str, name: str | None = None) -> Assignment:
    return Assignment(
        id=uuid4(), role=role, jurisdiction_id=uuid4() if code else None, jurisdiction_code=code, jurisdiction_name=name or code
    )


def _remove_role(world, person, code: str, role: str) -> None:
    with Session(world.engine) as session:
        row = session.exec(
            select(RoleAssignment).where(
                RoleAssignment.user_id == person.user_id,
                RoleAssignment.role == role,
                RoleAssignment.jurisdiction_id == world.jurisdiction(code).id,
            )
        ).one()
        session.exec(delete(RoleAssignment).where(RoleAssignment.id == row.id))
        session.commit()


# The contexts and the automatic choice, as pure functions.


def test_a_context_per_jurisdiction_then_each_global_assignment_then_the_system_administrator():
    assignments = [
        _assignment(None, SUPER),
        _assignment("ET", JUDGE, "Employment Tribunal"),
        _assignment("ET", ADMIN, "Employment Tribunal"),
        _assignment("IAC", LTM, "Immigration"),
    ]
    # Off: the pairs, in the order of the assignments, as always.
    assert sessions.contexts_of(assignments, True) == [
        Context(None, SUPER),
        Context("ET", JUDGE),
        Context("ET", ADMIN),
        Context("IAC", LTM),
        Context(None, SYSTEM),
    ]
    # On: one per jurisdiction (the primary role: Judge, then administrator, then legal text manager), the global
    # one after the jurisdictions (it is "All jurisdictions"), the system one last.
    assert sessions.contexts_of(assignments, True, union_roles=True) == [
        Context("ET", JUDGE),
        Context("IAC", LTM),
        Context(None, SUPER),
        Context(None, SYSTEM),
    ]
    assert sessions.contexts_of(assignments[:1], False, union_roles=True) == [Context(None, SUPER)]
    assert sessions.contexts_of([], True, union_roles=True) == [Context(None, SYSTEM)]
    assert sessions.contexts_of([], False, union_roles=True) == []
    # What the token lists does not depend on the flag: every pair, and the system one.
    assert sessions.held_pairs(assignments, True) == sessions.contexts_of(assignments, True)


def test_the_primary_role_of_a_jurisdiction_is_the_context_whatever_the_order_given():
    for roles in ([LTM, ADMIN, JUDGE], [ADMIN, LTM], [LTM]):
        assignments = [_assignment("ET", role) for role in roles]
        [context] = sessions.contexts_of(assignments, False, union_roles=True)
        assert context == Context("ET", p.primary_role(roles))


def test_exactly_one_context_is_selected_automatically_and_otherwise_the_user_chooses():
    one = [Context("ET", JUDGE)]
    two = [Context("ET", JUDGE), Context("IAC", JUDGE)]
    for union in (False, True):
        assert sessions.select_context(one, requested=None, requested_given=False, union_roles=union) == one[0]
        assert sessions.select_context(two, requested=None, requested_given=False, union_roles=union) is None
        assert sessions.select_context([], requested=None, requested_given=False, union_roles=union) is None


def test_a_requested_context_in_a_jurisdiction_is_kept_by_the_jurisdiction_only_with_the_union():
    contexts = [Context("ET", JUDGE), Context("IAC", ADMIN), Context(None, SUPER), Context(None, SYSTEM)]
    keep = Context("ET", LTM)  # chosen before the union, when a role was part of the choice
    assert sessions.select_context(contexts, requested=keep, requested_given=True) is None  # off: not a held pair
    assert sessions.select_context(contexts, requested=keep, requested_given=True, union_roles=True) == contexts[0]
    # A jurisdiction not held, a role that is no jurisdiction role, and a request that makes no sense: none.
    for requested in (Context("FTT", JUDGE), Context("ET", SUPER), Context("ET", SYSTEM), Context("ET", "Wizard"), None):
        assert sessions.select_context(contexts, requested=requested, requested_given=True, union_roles=True) is None
    # The global contexts are matched exactly, as before.
    for requested in (Context(None, SUPER), Context(None, SYSTEM)):
        assert sessions.select_context(contexts, requested=requested, requested_given=True, union_roles=True) == requested
    assert sessions.select_context(contexts[:1], requested=Context(None, SUPER), requested_given=True, union_roles=True) is None


# Signing in.


def test_one_jurisdiction_with_several_roles_is_not_asked_and_the_permissions_are_the_union(world, union_on):
    person = world.person("Three Roles", ("ET", JUDGE), ("ET", ADMIN), ("ET", LTM))
    signed_in = person.sign_in()
    me = signed_in.json()["me"]

    assert me["status"] == "ready"  # D22: one jurisdiction is not asked, whatever roles they hold there
    assert me["active"]["jurisdiction"]["code"] == "ET" and me["active"]["role"] == JUDGE  # the primary role
    assert me["active_roles"] == [JUDGE, LTM, ADMIN]
    assert me["permissions"] == p.permissions_for_roles((JUDGE, ADMIN, LTM))
    assert set(me["permissions"]) > set(p.permissions_for(JUDGE))
    # No key removed or renamed: assignments is every pair, as it was.
    assert [(a["jurisdiction"]["code"], a["role"]) for a in me["assignments"]] == [("ET", JUDGE), ("ET", LTM), ("ET", ADMIN)]
    claims = _claims(signed_in.json()["token"])
    assert claims["ctx"] == {"jurisdiction": "ET", "role": JUDGE}
    assert claims["assignments"] == [{"jurisdiction": "ET", "role": role} for role in (JUDGE, LTM, ADMIN)]  # every pair


def test_with_the_union_off_the_same_user_is_still_asked_for_a_role_and_active_roles_is_the_one_role(world):
    person = world.person("Three Roles", ("ET", JUDGE), ("ET", ADMIN), ("ET", LTM))
    me = person.sign_in().json()["me"]
    assert me["status"] == "choose" and me["active"] is None and me["permissions"] == [] and me["active_roles"] == []

    chosen = _put_context(world, person.sign_in().json()["token"], {"jurisdiction": "ET", "role": ADMIN}).json()["me"]
    assert chosen["active"]["role"] == ADMIN and chosen["active_roles"] == [ADMIN]
    assert chosen["permissions"] == p.permissions_for(ADMIN)  # the one role


def test_several_jurisdictions_are_chosen_by_jurisdiction_only(world, union_on):
    person = world.person("Two Places", ("ET", JUDGE), ("ET", LTM), ("IAC", JUDGE), ("IAC", ADMIN))
    first = person.sign_in()
    assert first.json()["me"]["status"] == "choose" and first.json()["me"]["active"] is None
    assert first.json()["me"]["active_roles"] == [] and first.json()["me"]["permissions"] == []
    assert _claims(first.json()["token"])["ctx"] is None

    chosen = _put_context(world, first.json()["token"], {"jurisdiction": "IAC"})  # no role
    assert chosen.status_code == 200, chosen.text
    me = chosen.json()["me"]
    assert me["status"] == "ready" and me["active"]["jurisdiction"]["code"] == "IAC" and me["active"]["role"] == JUDGE
    assert me["active_roles"] == [JUDGE, ADMIN]
    assert me["permissions"] == p.permissions_for_roles((JUDGE, ADMIN))
    assert _claims(chosen.json()["token"])["ctx"] == {"jurisdiction": "IAC", "role": JUDGE}
    # Any case of the code.
    assert _put_context(world, first.json()["token"], {"jurisdiction": "et"}).json()["me"]["active_roles"] == [JUDGE, LTM]


def test_a_service_wide_role_next_to_a_jurisdiction_role_is_two_contexts_never_mixed(world, union_on):
    person = world.person("Super Judge", (None, SUPER), ("ET", JUDGE), ("ET", LTM))
    first = person.sign_in()
    assert first.json()["me"]["status"] == "choose"  # ET and "All jurisdictions"
    token = first.json()["token"]

    in_et = _put_context(world, token, {"jurisdiction": "ET"}).json()["me"]
    assert in_et["active_roles"] == [JUDGE, LTM]
    assert not set(in_et["permissions"]) & set(p.permissions_for(SUPER)) - set(p.permissions_for_roles((JUDGE, LTM)))

    everywhere = _put_context(world, token, {"jurisdiction": None, "role": SUPER})
    assert everywhere.status_code == 200, everywhere.text
    me = everywhere.json()["me"]
    assert me["active"]["jurisdiction"] is None and me["active"]["role"] == SUPER and me["active_roles"] == [SUPER]
    assert me["permissions"] == p.permissions_for(SUPER)  # the service-wide role, no jurisdiction chosen first


def test_the_system_administrator_is_one_more_context_and_alone(world, union_on):
    person = world.person("Boss", ("ET", JUDGE), ("ET", ADMIN), sysadmin=True)
    first = person.sign_in()
    assert first.json()["me"]["status"] == "choose"
    token = first.json()["token"]

    assert _put_context(world, token, {"jurisdiction": "ET"}).json()["me"]["active_roles"] == [JUDGE, ADMIN]
    system = _put_context(world, token, {"jurisdiction": None, "role": SYSTEM})
    assert system.status_code == 200, system.text
    me = system.json()["me"]
    assert me["active_roles"] == [SYSTEM] and me["permissions"] == p.permissions_for(SYSTEM, True)
    assert [(a["jurisdiction"], a["role"]) for a in me["assignments"]][-1] == (None, SYSTEM)

    # Only a holder of the Entra role: someone else asking for it is refused.
    other = world.person("Other", ("ET", JUDGE), ("ET", ADMIN))
    refused = _put_context(world, other.sign_in().json()["token"], {"jurisdiction": None, "role": SYSTEM})
    assert refused.status_code == 403 and refused.json()["detail"]["code"] == "context_not_available"


def test_a_system_administrator_with_no_role_of_their_own_is_selected_automatically_as_before(world, union_on):
    person = world.person("Only System", sysadmin=True)
    me = person.sign_in().json()["me"]
    assert me["status"] == "ready" and me["active"]["role"] == SYSTEM and me["active_roles"] == [SYSTEM]


# PUT /api/me/context for an older web.


def test_an_old_client_sending_a_role_it_holds_is_accepted_and_the_role_is_ignored(world, union_on):
    person = world.person("Old Web", ("ET", JUDGE), ("ET", LTM), ("IAC", JUDGE))
    token = person.sign_in().json()["token"]

    response = _put_context(world, token, {"jurisdiction": "ET", "role": LTM})

    assert response.status_code == 200, response.text
    me = response.json()["me"]
    assert me["active"]["role"] == JUDGE and me["active_roles"] == [JUDGE, LTM]  # not the one it asked for
    assert _claims(response.json()["token"])["ctx"] == {"jurisdiction": "ET", "role": JUDGE}


@pytest.mark.parametrize(
    "body",
    [
        {"jurisdiction": "ET", "role": ADMIN},  # a role of the user, but not in ET
        {"jurisdiction": "ET", "role": "Wizard"},
        {"jurisdiction": "ET", "role": SUPER},  # global: never held in a jurisdiction
        {"jurisdiction": "ET", "role": SYSTEM},
        {"jurisdiction": "FTT", "role": JUDGE},  # a jurisdiction they hold nothing in
        {"jurisdiction": "FTT"},
        {"jurisdiction": None, "role": JUDGE},  # no jurisdiction: only a global role
        {"jurisdiction": None, "role": "Wizard"},
        {"jurisdiction": None, "role": SUPER},  # not theirs
        {"jurisdiction": None, "role": SYSTEM},  # not an Entra holder
    ],
)
def test_a_context_not_held_is_403_and_nothing_changes(world, union_on, body):
    world.jurisdiction("FTT")
    person = world.person("Judge Only", ("ET", JUDGE), ("IAC", ADMIN))
    token = person.sign_in().json()["token"]
    response = _put_context(world, token, body)
    assert response.status_code == 403 and response.json()["detail"]["code"] == "context_not_available"


def test_without_a_jurisdiction_the_role_is_required_and_a_jurisdiction_is_always_required(world, union_on):
    person = world.person("Super", (None, SUPER), ("ET", JUDGE))
    token = person.sign_in().json()["token"]

    missing = _put_context(world, token, {"jurisdiction": None})
    assert missing.status_code == 400 and missing.json()["detail"]["code"] == "role_required"
    assert _put_context(world, token, {"jurisdiction": ""}).json()["detail"]["code"] == "role_required"  # blank is none
    assert _put_context(world, token, {"role": JUDGE}).status_code == 422  # the key itself is required
    assert _put_context(world, token, {}).status_code == 422
    assert _put_context(world, token, {"jurisdiction": None, "role": SUPER}).status_code == 200


def test_with_the_union_off_the_role_is_still_required_and_must_be_held(world):
    person = world.person("Judge Two", ("ET", JUDGE), ("ET", LTM))
    token = person.sign_in().json()["token"]
    assert _put_context(world, token, {"jurisdiction": "ET"}).status_code == 422
    held = _put_context(world, token, {"jurisdiction": "ET", "role": LTM})
    assert held.status_code == 200 and held.json()["me"]["active"]["role"] == LTM  # the pair, as today
    assert held.json()["me"]["active_roles"] == [LTM]
    assert _put_context(world, token, {"jurisdiction": "ET", "role": ADMIN}).status_code == 403


# A session that chose before the release keeps its jurisdiction.


def test_a_session_that_chose_a_role_before_the_release_keeps_the_jurisdiction(world, union_on):
    person = world.person("Chose LTM", ("ET", JUDGE), ("ET", LTM), ("IAC", JUDGE))
    response = person.sign_in(("ET", LTM))  # X-Requested-Context: ET:LegalTextManager
    me = response.json()["me"]
    assert me["status"] == "ready" and me["active"]["jurisdiction"]["code"] == "ET"
    assert me["active"]["role"] == JUDGE and me["active_roles"] == [JUDGE, LTM]


def test_a_requested_jurisdiction_that_is_no_longer_held_or_makes_no_sense_means_choose(world, union_on):
    person = world.person("Moved", ("ET", JUDGE), ("IAC", JUDGE))
    for requested in (("FTT", JUDGE), (None, JUDGE), ("ET", SUPER), ("ET", "Wizard")):
        me = person.sign_in(requested).json()["me"]
        assert me["status"] == "choose" and me["active"] is None and me["active_roles"] == [], requested
    # A header that is not even a pair.
    headers = {"Authorization": f"Bearer {person._entra()}", "X-Requested-Context": "nonsense"}
    assert world.client.post("/api/auth/session", headers=headers).json()["me"]["status"] == "choose"


def test_a_role_removed_between_mints_leaves_the_next_token_without_it(world, union_on):
    person = world.person("Loses A Role", ("ET", JUDGE), ("ET", LTM))
    old = person.sign_in()
    assert old.json()["me"]["active_roles"] == [JUDGE, LTM]
    _remove_role(world, person, "ET", LTM)

    # The old token still says what it said (BD-B: at most one token lifetime), but who they are now is fresh.
    seen = world.client.get("/api/me/permissions", headers=_bearer(old.json()["token"])).json()
    assert [a["role"] for a in seen["assignments"]] == [JUDGE]
    assert seen["active_roles"] == [JUDGE, LTM] and seen["permissions"] == p.permissions_for_roles((JUDGE, LTM))

    fresh = person.sign_in(("ET", JUDGE))
    assert fresh.json()["me"]["active_roles"] == [JUDGE]
    assert fresh.json()["me"]["permissions"] == p.permissions_for(JUDGE)
    assert _claims(fresh.json()["token"])["assignments"] == [{"jurisdiction": "ET", "role": JUDGE}]


def test_a_context_in_a_jurisdiction_the_user_has_left_yields_choose_not_a_stale_context(world, union_on):
    person = world.person("Left Court", ("ET", JUDGE), ("IAC", JUDGE), ("IAC", LTM))
    in_et = person.sign_in(("ET", JUDGE))
    assert in_et.json()["me"]["status"] == "ready"
    with Session(world.engine) as session:
        session.exec(delete(RoleAssignment).where(RoleAssignment.user_id == person.user_id, RoleAssignment.jurisdiction_id == world.et.id))
        session.commit()

    again = person.sign_in(("ET", JUDGE))  # the web asks for the same context at the re-mint
    me = again.json()["me"]
    assert me["status"] == "choose" and me["active"] is None and me["active_roles"] == []
    assert _claims(again.json()["token"])["ctx"] is None


def test_leaving_another_jurisdiction_keeps_the_one_chosen_and_leaving_it_selects_the_only_one_left(world, union_on):
    person = world.person("Leaver", ("ET", JUDGE), ("ET", LTM), ("IAC", JUDGE))
    token = _put_context(world, person.sign_in().json()["token"], {"jurisdiction": "ET"}).json()["token"]

    left_iac = world.client.delete("/api/me/jurisdictions/IAC", headers=_bearer(token))
    assert left_iac.status_code == 200, left_iac.text
    assert left_iac.json()["me"]["active"]["jurisdiction"]["code"] == "ET"
    assert left_iac.json()["me"]["active_roles"] == [JUDGE, LTM]

    world.give(person, "IAC", JUDGE)
    token = _put_context(world, person.sign_in().json()["token"], {"jurisdiction": "ET"}).json()["token"]
    left_et = world.client.delete("/api/me/jurisdictions/ET", headers=_bearer(token))
    me = left_et.json()["me"]
    assert me["status"] == "ready" and me["active"]["jurisdiction"]["code"] == "IAC"  # one jurisdiction left: not asked


# The advisory headers.


def _headers_request(**headers) -> Request:
    return Request({"type": "http", "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]})


UNION_HELD = (Context("ET", JUDGE), Context("ET", LTM), Context("IAC", ADMIN), Context(None, SUPER))


@pytest.mark.parametrize(
    ("headers", "union", "stale"),
    [
        ({}, True, False),
        ({"X-Jurisdiction": "et", "X-Role": JUDGE}, True, False),
        ({"X-Jurisdiction": "ET", "X-Role": LTM}, True, False),  # another role held in ET: not stale under the union
        ({"X-Jurisdiction": "ET", "X-Role": LTM}, False, True),  # off: the one role of the context
        ({"X-Role": LTM}, True, False),
        ({"X-Role": ADMIN}, True, True),  # held, but in IAC
        ({"X-Role": SUPER}, True, True),  # a global role is never part of ET's union
        ({"X-Role": SYSTEM}, True, True),
        ({"X-Role": "Wizard"}, True, True),
        ({"X-Role": ""}, True, True),
        ({"X-Jurisdiction": "IAC", "X-Role": JUDGE}, True, True),  # the jurisdiction differs
        ({"X-Jurisdiction": "-", "X-Role": JUDGE}, True, True),
    ],
)
def test_the_advisory_role_header_is_any_role_held_in_the_jurisdiction_under_the_union(headers, union, stale):
    request = _headers_request(**headers)
    ctx = Context("ET", JUDGE)
    if stale:
        with pytest.raises(Exception) as caught:
            auth_context.check_advisory_headers(request, ctx, assignments=UNION_HELD, union_roles=union)
        assert caught.value.status_code == 409 and caught.value.detail["code"] == "context_changed"
    else:
        auth_context.check_advisory_headers(request, ctx, assignments=UNION_HELD, union_roles=union)


def test_a_global_or_system_context_takes_only_its_own_role_in_the_header():
    for ctx in (Context(None, SUPER), Context(None, SYSTEM)):
        auth_context.check_advisory_headers(
            _headers_request(**{"X-Jurisdiction": "-", "X-Role": ctx.role}), ctx, assignments=UNION_HELD, union_roles=True
        )
        with pytest.raises(Exception) as caught:
            auth_context.check_advisory_headers(
                _headers_request(**{"X-Role": JUDGE}), ctx, assignments=UNION_HELD, union_roles=True
            )
        assert caught.value.detail["code"] == "context_changed"


def test_over_http_a_tab_that_chose_another_role_in_the_jurisdiction_is_not_stale_only_with_the_union(world, monkeypatch):
    person = world.person("Two Tabs", ("ET", JUDGE), ("ET", LTM))
    token = person.sign_in().json()["token"]
    ET = _put_context(world, token, {"jurisdiction": "ET", "role": JUDGE}).json()["token"]
    path = "/api/jurisdictions/current"

    # Off (the default): ctx is the pair the token says, and a tab that says another role is stale.
    stale = world.client.get(path, headers=_bearer(ET, **{"X-Jurisdiction": "ET", "X-Role": LTM}))
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "context_changed"
    assert world.client.get(path, headers=_bearer(ET, **{"X-Jurisdiction": "ET", "X-Role": JUDGE})).status_code == 200

    flags_on(monkeypatch, "union_roles")
    try:
        ok = world.client.get(path, headers=_bearer(ET, **{"X-Jurisdiction": "ET", "X-Role": LTM}))
        assert ok.status_code == 200, ok.text
        for header in ({"X-Role": ADMIN}, {"X-Role": "Wizard"}, {"X-Jurisdiction": "IAC", "X-Role": JUDGE}):
            refused = world.client.get(path, headers=_bearer(ET, **header))
            assert refused.status_code == 409 and refused.json()["detail"]["code"] == "context_changed", header
    finally:
        feature_flags.invalidate_cache()

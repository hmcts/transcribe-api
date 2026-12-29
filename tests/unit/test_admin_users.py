"""The user list, deactivation and the role-change history (DIAAT-383, DIAAT-391, DIAAT-394).

Scope isolation between jurisdictions, the contract's list shape, the picker (every user who has
signed in can be found), pending rows, paging, deactivation with its refusals, and who reads which
part of the role-change history.
"""

from __future__ import annotations

import pytest
from sqlmodel import Session, select

from tests.unit import auth_fixtures as af
from tests.unit.admin_fixtures import ADMIN, JUDGE, LTM, SUPER, Person, make_world
from tests.unit.flag_helpers import flags_on
from transcribe_api.domain.models_dictation import RoleAssignment

pytestmark = pytest.mark.real_jurisdictions


@pytest.fixture
def world(jurisdiction_db, monkeypatch):
    yield make_world(jurisdiction_db, monkeypatch)
    af.unstub_entra()


@pytest.fixture
def cast(world):
    return type(
        "Cast",
        (),
        {
            "jadmin_iac": world.person("Admin IAC", ("IAC", ADMIN)),
            "jadmin_et": world.person("Admin ET", ("ET", ADMIN)),
            "jsuper": world.person("Super", (None, SUPER)),
            "sysadmin": world.person("Sysadmin", sysadmin=True),
            "judge_iac": world.person("Ivy Judge", ("IAC", JUDGE)),
            "judge_et": world.person("Eve Judge", ("ET", JUDGE)),
            "both": world.person("Bea Both", ("IAC", JUDGE), ("ET", LTM)),
            "nobody": world.person("Nora Nobody"),
        },
    )


def emails(page: dict) -> list[str]:
    return [item["email"] for item in page["items"]]


def code(response) -> str:
    return response.json()["detail"]["code"]


# --- the list -------------------------------------------------------------------------------------------


def test_the_list_has_the_contracts_shape(world, cast):
    page = cast.jadmin_iac.get("/api/admin/users", role=ADMIN, jurisdiction="IAC").json()

    assert set(page) == {"items", "total", "page", "page_size"}
    assert page["page"] == 1 and page["page_size"] == 25 and page["total"] == len(page["items"]) == 3
    for item in page["items"]:
        assert set(item) == {"id", "email", "name", "is_active", "assignments", "pending"}
        for assignment in item["assignments"]:
            assert set(assignment) == {"id", "jurisdiction", "role", "tester"}
    ivy = next(i for i in page["items"] if i["email"] == cast.judge_iac.email)
    assert ivy["id"] == str(cast.judge_iac.user_id) and ivy["name"] == "Ivy Judge"
    assert ivy["is_active"] is True and ivy["pending"] is False
    assert ivy["assignments"][0]["jurisdiction"] == {"code": "IAC", "name": "Immigration and Asylum Chamber"}
    assert ivy["assignments"][0]["role"] == JUDGE
    # The global role has no jurisdiction object.
    supers = cast.sysadmin.get("/api/admin/users", params={"search": cast.jsuper.email}).json()
    assert supers["items"][0]["assignments"][0]["jurisdiction"] is None


def test_a_jurisdiction_administrator_lists_only_the_users_of_the_jurisdiction_it_acts_in(world, cast):
    page = cast.jadmin_iac.get("/api/admin/users", role=ADMIN, jurisdiction="IAC").json()

    assert sorted(emails(page)) == sorted([cast.jadmin_iac.email, cast.judge_iac.email, cast.both.email])
    assert page["total"] == 3
    # Only what they hold in IAC: a user who also works in ET shows the IAC assignment alone.
    both = next(i for i in page["items"] if i["email"] == cast.both.email)
    assert [(a["jurisdiction"]["code"], a["role"]) for a in both["assignments"]] == [("IAC", JUDGE)]

    other = cast.jadmin_et.get("/api/admin/users", role=ADMIN, jurisdiction="ET").json()
    assert sorted(emails(other)) == sorted([cast.jadmin_et.email, cast.judge_et.email, cast.both.email])
    both_et = next(i for i in other["items"] if i["email"] == cast.both.email)
    assert [(a["jurisdiction"]["code"], a["role"]) for a in both_et["assignments"]] == [("ET", LTM)]


def test_a_jurisdiction_administrator_may_not_ask_for_another_jurisdiction(world, cast):
    refused = cast.jadmin_iac.get("/api/admin/users", role=ADMIN, jurisdiction="IAC", params={"jurisdiction": "ET"})
    assert refused.status_code == 403 and code(refused) == "jurisdiction_not_in_scope"
    unknown = cast.jadmin_iac.get("/api/admin/users", role=ADMIN, jurisdiction="IAC", params={"jurisdiction": "NOPE"})
    assert unknown.status_code == 404


def test_a_search_finds_any_user_who_has_signed_in_so_they_can_be_added_but_shows_only_the_callers_jurisdiction(
    world, cast
):
    """The picker: a user with no role, or a role only elsewhere, is found by their email."""
    found = cast.jadmin_iac.get(
        "/api/admin/users", role=ADMIN, jurisdiction="IAC", params={"search": cast.nobody.email[:12]}
    ).json()
    assert emails(found) == [cast.nobody.email] and found["items"][0]["assignments"] == []
    assert found["items"][0]["id"] == str(cast.nobody.user_id)

    elsewhere = cast.jadmin_iac.get(
        "/api/admin/users", role=ADMIN, jurisdiction="IAC", params={"search": "eve.judge"}
    ).json()
    (eve,) = elsewhere["items"]
    assert eve["email"] == cast.judge_et.email
    # Their ET role is not the IAC administrator's to see.
    assert eve["assignments"] == []

    # Case does not matter, and what is not there is not found.
    assert emails(
        cast.jadmin_iac.get("/api/admin/users", role=ADMIN, jurisdiction="IAC", params={"search": "NORA.NOBODY"}).json()
    ) == [cast.nobody.email]
    assert (
        cast.jadmin_iac.get("/api/admin/users", role=ADMIN, jurisdiction="IAC", params={"search": "zzzzzz"}).json()[
            "items"
        ]
        == []
    )


def test_a_very_short_search_stays_inside_the_callers_jurisdiction(world, cast):
    """Two characters would list half the directory: that is not the picker, it is a scrape."""
    page = cast.jadmin_iac.get("/api/admin/users", role=ADMIN, jurisdiction="IAC", params={"search": "ev"}).json()
    assert page["items"] == []  # Eve (ET only) is not found by two letters
    page = cast.jadmin_iac.get("/api/admin/users", role=ADMIN, jurisdiction="IAC", params={"search": "iv"}).json()
    assert emails(page) == [cast.judge_iac.email]  # Ivy is in the jurisdiction


def test_the_jurisdiction_and_role_filters_are_hard_filters_even_for_a_search(world, cast):
    page = cast.jadmin_iac.get(
        "/api/admin/users",
        role=ADMIN,
        jurisdiction="IAC",
        params={"jurisdiction": "IAC", "search": "nora.nobody"},
    ).json()
    assert page["items"] == []
    judges = cast.jadmin_iac.get("/api/admin/users", role=ADMIN, jurisdiction="IAC", params={"role": JUDGE}).json()
    assert sorted(emails(judges)) == sorted([cast.judge_iac.email, cast.both.email])


def test_a_super_administrator_lists_everyone_with_only_their_jurisdiction_administrator_roles(world, cast):
    everyone = cast.jsuper.get("/api/admin/users", role=SUPER).json()
    assert everyone["total"] == 8
    shown = {
        i["email"]: sorted((a["jurisdiction"]["code"], a["role"]) for a in i["assignments"]) for i in everyone["items"]
    }
    assert shown[cast.jadmin_iac.email] == [("IAC", ADMIN)]
    assert shown[cast.jadmin_et.email] == [("ET", ADMIN)]
    assert shown[cast.both.email] == shown[cast.judge_iac.email] == shown[cast.jsuper.email] == []

    admins = cast.jsuper.get("/api/admin/users", role=SUPER, params={"role": ADMIN}).json()
    assert sorted(emails(admins)) == sorted([cast.jadmin_et.email, cast.jadmin_iac.email])
    in_iac = cast.jsuper.get("/api/admin/users", role=SUPER, params={"jurisdiction": "IAC", "role": ADMIN}).json()
    assert emails(in_iac) == [cast.jadmin_iac.email]


@pytest.mark.parametrize("role", [JUDGE, LTM, SUPER])
def test_a_super_administrator_may_not_list_the_holders_of_a_role_it_does_not_appoint(world, cast, role):
    refused = cast.jsuper.get("/api/admin/users", role=SUPER, params={"role": role})
    assert refused.status_code == 403 and code(refused) == "assignment_not_allowed"


def test_a_system_administrator_lists_everyone_with_only_their_super_administrator_roles(world, cast):
    page = cast.sysadmin.get("/api/admin/users").json()
    assert page["total"] == 8
    # They themselves signed in, and have no assignment: nothing marks them as the SystemAdministrator.
    mine = next(i for i in page["items"] if i["email"] == cast.sysadmin.email)
    assert mine["assignments"] == [] and "SystemAdministrator" not in str(page)
    shown = {i["email"]: [(a["jurisdiction"], a["role"]) for a in i["assignments"]] for i in page["items"]}
    assert shown[cast.jsuper.email] == [(None, SUPER)]
    assert shown[cast.jadmin_iac.email] == shown[cast.both.email] == []

    holders = cast.sysadmin.get("/api/admin/users", params={"role": SUPER}).json()
    assert emails(holders) == [cast.jsuper.email]
    for role in (ADMIN, JUDGE, LTM):
        refused = cast.sysadmin.get("/api/admin/users", params={"jurisdiction": "IAC", "role": role})
        assert refused.status_code == 403 and code(refused) == "assignment_not_allowed"


@pytest.mark.parametrize("who", ["judge_iac", "nobody"])
def test_a_judge_or_a_user_with_no_role_cannot_list_users(world, cast, who):
    person = getattr(cast, who)
    response = person.get(
        "/api/admin/users",
        role=JUDGE if who == "judge_iac" else None,
        jurisdiction="IAC" if who == "judge_iac" else None,
    )
    assert response.status_code == 403


def test_the_list_is_paged_and_ordered_by_email(world, cast):
    first = cast.jsuper.get("/api/admin/users", role=SUPER, params={"page": 1, "page_size": 3}).json()
    second = cast.jsuper.get("/api/admin/users", role=SUPER, params={"page": 2, "page_size": 3}).json()
    third = cast.jsuper.get("/api/admin/users", role=SUPER, params={"page": 3, "page_size": 3}).json()
    assert [len(p["items"]) for p in (first, second, third)] == [3, 3, 2]
    assert first["total"] == second["total"] == third["total"] == 8
    everyone = emails(first) + emails(second) + emails(third)
    assert everyone == sorted(everyone, key=str.lower) and len(set(everyone)) == 8
    assert cast.jsuper.get("/api/admin/users", role=SUPER, params={"page_size": 201}).status_code == 422
    assert cast.jsuper.get("/api/admin/users", role=SUPER, params={"page": 0}).status_code == 422


def test_people_added_by_email_are_listed_as_pending_after_those_who_have_signed_in(world, cast):
    for email, role in (
        ("zed@justice.gov.uk", JUDGE),
        ("zed@justice.gov.uk", LTM),
        ("amy@justice.gov.uk", JUDGE),
    ):
        assert (
            cast.jadmin_iac.post(
                "/api/admin/assignments",
                role=ADMIN,
                jurisdiction="IAC",
                json={"email": email, "jurisdiction": "IAC", "role": role},
            ).status_code
            == 201
        )

    def listed(**params):
        return cast.jadmin_iac.get("/api/admin/users", role=ADMIN, jurisdiction="IAC", params=params).json()

    page = listed()
    assert page["total"] == 5
    pending = [i for i in page["items"] if i["pending"]]
    assert [i["email"] for i in pending] == ["amy@justice.gov.uk", "zed@justice.gov.uk"]
    assert page["items"][-2:] == pending  # after everyone who has signed in
    zed = pending[1]
    assert zed["name"] is None and zed["is_active"] is True
    assert sorted(a["role"] for a in zed["assignments"]) == [JUDGE, LTM]
    # The id of a pending row is its first assignment's: not a user, so it cannot be deactivated.
    assert zed["id"] in {a["id"] for a in zed["assignments"]}
    assert (
        cast.jadmin_iac.post(f"/api/admin/users/{zed['id']}/deactivate", role=ADMIN, jurisdiction="IAC").status_code
        == 404
    )

    # A page boundary can fall between the two kinds: 3 users then 2 pending, in pages of 2.
    boundary = listed(page=2, page_size=2)
    assert [i["pending"] for i in boundary["items"]] == [False, True]
    tail = listed(page=3, page_size=2)
    assert [i["email"] for i in tail["items"]] == ["zed@justice.gov.uk"]

    # Filters reach them too: a role, a jurisdiction, a search.
    only_amy = listed(jurisdiction="IAC", search="amy")
    assert emails(only_amy) == ["amy@justice.gov.uk"] and only_amy["items"][0]["pending"] is True
    ltms = listed(role=LTM)
    assert emails(ltms) == ["zed@justice.gov.uk"]


def test_a_jurisdiction_administrator_sees_only_its_jurisdictions_pending_rows(world, cast):
    for admin, email, jurisdiction in (
        (cast.jadmin_iac, "here@justice.gov.uk", "IAC"),
        (cast.jadmin_et, "there@justice.gov.uk", "ET"),
    ):
        assert (
            admin.post(
                "/api/admin/assignments",
                role=ADMIN,
                jurisdiction=jurisdiction,
                json={"email": email, "jurisdiction": jurisdiction, "role": JUDGE},
            ).status_code
            == 201
        )
    cast.sysadmin.post(
        "/api/admin/assignments", json={"email": "global@justice.gov.uk", "jurisdiction": None, "role": SUPER}
    )

    listed = cast.jadmin_iac.get("/api/admin/users", role=ADMIN, jurisdiction="IAC").json()
    assert [i["email"] for i in listed["items"] if i["pending"]] == ["here@justice.gov.uk"]
    # Not even by searching for them.
    for needle in ("there@", "global@"):
        assert (
            cast.jadmin_iac.get("/api/admin/users", role=ADMIN, jurisdiction="IAC", params={"search": needle}).json()[
                "items"
            ]
            == []
        )


def test_a_deactivated_user_is_listed_as_inactive(world, cast):
    assert (
        cast.jadmin_iac.post(
            f"/api/admin/users/{cast.judge_iac.user_id}/deactivate", role=ADMIN, jurisdiction="IAC"
        ).status_code
        == 204
    )
    page = cast.jadmin_iac.get("/api/admin/users", role=ADMIN, jurisdiction="IAC", params={"search": "ivy"}).json()
    assert page["items"][0]["is_active"] is False


# --- one user, roles in several jurisdictions (DIAAT-406) ------------------------------------------------


@pytest.fixture
def multi(world, cast):
    """Judge in IAC, Judge and LegalTextManager in ET, JurisdictionAdministrator in SSCS: each given by
    whoever appoints it."""
    person = world.person("Mo Multi")
    world.jurisdiction("SSCS")
    grants = (
        (cast.jadmin_iac, ADMIN, "IAC", "IAC", JUDGE),
        (cast.jadmin_et, ADMIN, "ET", "ET", JUDGE),
        (cast.jadmin_et, ADMIN, "ET", "ET", LTM),
        (cast.jsuper, SUPER, None, "SSCS", ADMIN),
    )
    for actor, as_role, at, jurisdiction, role in grants:
        response = actor.post(
            "/api/admin/assignments",
            role=as_role,
            jurisdiction=at,
            json={"user_id": str(person.user_id), "jurisdiction": jurisdiction, "role": role},
        )
        assert response.status_code == 201, response.text
    return person


def _held(item: dict) -> list[tuple[str | None, str]]:
    return sorted(((a["jurisdiction"] or {}).get("code"), a["role"]) for a in item["assignments"])


def _row(page: dict, person: Person) -> dict:
    (item,) = [i for i in page["items"] if i["email"] == person.email]
    return item


def test_a_user_holds_roles_in_several_jurisdictions_at_once_and_none_collapses(world, cast, multi):
    everything = {("IAC", JUDGE), ("ET", JUDGE), ("ET", LTM), ("SSCS", ADMIN)}
    assert world.assignments_of(multi) == everything
    me = multi.sign_in().json()["me"]
    assert {(a["jurisdiction"]["code"], a["role"]) for a in me["assignments"]} == everything
    for jurisdiction, role in everything:
        multi.headers(role, jurisdiction)

    by_iac = cast.jadmin_iac.get("/api/admin/users", role=ADMIN, jurisdiction="IAC").json()
    assert _held(_row(by_iac, multi)) == [("IAC", JUDGE)]
    by_et = cast.jadmin_et.get("/api/admin/users", role=ADMIN, jurisdiction="ET").json()
    assert _held(_row(by_et, multi)) == [("ET", JUDGE), ("ET", LTM)]
    by_sscs = multi.get("/api/admin/users", role=ADMIN, jurisdiction="SSCS").json()
    assert _held(_row(by_sscs, multi)) == [("SSCS", ADMIN)]


def test_the_super_administrator_and_system_administrator_see_only_the_roles_they_appoint(world, cast, multi):
    by_super = cast.jsuper.get("/api/admin/users", role=SUPER, params={"search": multi.email}).json()
    assert _held(_row(by_super, multi)) == [("SSCS", ADMIN)]
    admins = cast.jsuper.get("/api/admin/users", role=SUPER, params={"role": ADMIN}).json()
    assert sorted(emails(admins)) == sorted([cast.jadmin_iac.email, cast.jadmin_et.email, multi.email])
    by_system = cast.sysadmin.get("/api/admin/users", params={"search": multi.email}).json()
    assert _held(_row(by_system, multi)) == []


def test_a_jurisdiction_administrator_removes_only_the_assignments_in_its_jurisdiction(world, cast, multi):
    listed = cast.jadmin_et.get(
        "/api/admin/users", role=ADMIN, jurisdiction="ET", params={"search": multi.email}
    ).json()
    for assignment in _row(listed, multi)["assignments"]:
        removed = cast.jadmin_et.delete(f"/api/admin/assignments/{assignment['id']}", role=ADMIN, jurisdiction="ET")
        assert removed.status_code == 204

    with Session(world.engine) as session:
        rows = session.exec(select(RoleAssignment).where(RoleAssignment.user_id == multi.user_id)).all()
    elsewhere = {row.role: str(row.id) for row in rows}
    iac_judge = cast.jadmin_et.delete(f"/api/admin/assignments/{elsewhere[JUDGE]}", role=ADMIN, jurisdiction="ET")
    assert iac_judge.status_code == 403 and code(iac_judge) == "jurisdiction_not_in_scope"
    sscs_admin = cast.jadmin_et.delete(f"/api/admin/assignments/{elsewhere[ADMIN]}", role=ADMIN, jurisdiction="ET")
    assert sscs_admin.status_code == 403 and code(sscs_admin) == "assignment_not_allowed"
    assert world.assignments_of(multi) == {("IAC", JUDGE), ("SSCS", ADMIN)}


# --- deactivating and reactivating ---------------------------------------------------------------------------


def test_a_jurisdiction_administrator_deactivates_and_reactivates_a_user_of_its_jurisdiction(world, cast):
    deactivated = cast.jadmin_iac.post(
        f"/api/admin/users/{cast.judge_iac.user_id}/deactivate", role=ADMIN, jurisdiction="IAC"
    )
    assert deactivated.status_code == 204 and deactivated.content == b""
    assert world.user(cast.judge_iac).is_active is False

    # At once, a token they already hold is refused; and they cannot sign in.
    signed_in = cast.judge_iac.sign_in()
    assert signed_in.status_code == 403 and signed_in.json()["detail"]["code"] == "user_deactivated"

    (row,) = world.audit("user.deactivated")
    assert row.user_id == str(cast.jadmin_iac.user_id) and row.active_role == ADMIN
    assert row.active_jurisdiction_id == world.iac.id
    assert row.detail["target_user_id"] == str(cast.judge_iac.user_id) and row.detail["jurisdictions"] == ["IAC"]

    reactivated = cast.jadmin_iac.post(
        f"/api/admin/users/{cast.judge_iac.user_id}/reactivate", role=ADMIN, jurisdiction="IAC"
    )
    assert reactivated.status_code == 204
    assert world.user(cast.judge_iac).is_active is True
    assert cast.judge_iac.sign_in().status_code == 200
    assert len(world.audit("user.reactivated")) == 1


def test_a_token_minted_before_the_deactivation_is_refused_at_once(world, cast):
    token = cast.judge_iac.headers(JUDGE, "IAC")
    assert world.client.get("/api/user/onboarding-status", headers=token).status_code == 200
    cast.jadmin_iac.post(f"/api/admin/users/{cast.judge_iac.user_id}/deactivate", role=ADMIN, jurisdiction="IAC")
    refused = world.client.get("/api/user/onboarding-status", headers=token)
    assert refused.status_code == 403 and code(refused) == "user_deactivated"


def test_nobody_deactivates_themselves(world, cast):
    refused = cast.jadmin_iac.post(
        f"/api/admin/users/{cast.jadmin_iac.user_id}/deactivate", role=ADMIN, jurisdiction="IAC"
    )
    assert refused.status_code == 403 and code(refused) == "cannot_deactivate_self"
    assert world.user(cast.jadmin_iac).is_active is True
    assert world.audit("user.deactivated") == []


def test_deactivation_is_idempotent_and_audited_once(world, cast):
    for action in ("deactivate", "reactivate"):
        for _ in range(2):
            response = cast.jadmin_iac.post(
                f"/api/admin/users/{cast.judge_iac.user_id}/{action}", role=ADMIN, jurisdiction="IAC"
            )
            assert response.status_code == 204
    assert len(world.audit("user.deactivated")) == 1
    assert len(world.audit("user.reactivated")) == 1


def test_a_jurisdiction_administrator_cannot_reach_users_outside_its_jurisdiction(world, cast):
    # Someone who works only in ET is not in the IAC administrator's list: as if they did not exist.
    absent = cast.jadmin_iac.post(
        f"/api/admin/users/{cast.judge_et.user_id}/deactivate", role=ADMIN, jurisdiction="IAC"
    )
    assert absent.status_code == 404 and code(absent) == "user_not_found"
    assert world.user(cast.judge_et).is_active is True
    # So is someone with no role at all.
    none = cast.jadmin_iac.post(f"/api/admin/users/{cast.nobody.user_id}/deactivate", role=ADMIN, jurisdiction="IAC")
    assert none.status_code == 404
    # Someone who also works elsewhere is switched off everywhere: refused, remove their IAC role instead.
    both = cast.jadmin_iac.post(f"/api/admin/users/{cast.both.user_id}/deactivate", role=ADMIN, jurisdiction="IAC")
    assert both.status_code == 403 and code(both) == "assignment_not_allowed"
    assert world.user(cast.both).is_active is True


def test_a_jurisdiction_administrator_may_not_deactivate_another_administrator(world, cast):
    other_admin = world.person("Second Admin", ("IAC", ADMIN))
    refused = cast.jadmin_iac.post(f"/api/admin/users/{other_admin.user_id}/deactivate", role=ADMIN, jurisdiction="IAC")
    assert refused.status_code == 403 and code(refused) == "assignment_not_allowed"
    assert world.user(other_admin).is_active is True


def test_a_super_administrator_deactivates_and_reactivates_any_account(world, cast):
    """DIAAT-406: administrators and users of several jurisdictions included, which no
    JurisdictionAdministrator can reach."""
    other_super = world.person("Other Super", (None, SUPER))
    for target in (cast.judge_iac, cast.jadmin_iac, cast.both, cast.nobody, other_super):
        off = cast.jsuper.post(f"/api/admin/users/{target.user_id}/deactivate", role=SUPER)
        assert off.status_code == 204, (target.email, off.text)
        assert world.user(target).is_active is False
        on = cast.jsuper.post(f"/api/admin/users/{target.user_id}/reactivate", role=SUPER)
        assert on.status_code == 204
        assert world.user(target).is_active is True
    assert len(world.audit("user.deactivated")) == len(world.audit("user.reactivated")) == 5


def test_a_super_administrator_does_not_deactivate_itself(world, cast):
    refused = cast.jsuper.post(f"/api/admin/users/{cast.jsuper.user_id}/deactivate", role=SUPER)
    assert refused.status_code == 403 and code(refused) == "cannot_deactivate_self"
    assert world.user(cast.jsuper).is_active is True


def test_a_deactivated_account_is_refused_whichever_jurisdiction_it_works_in(world, cast):
    tokens = [cast.both.headers(JUDGE, "IAC"), cast.both.headers(LTM, "ET")]
    assert cast.jsuper.post(f"/api/admin/users/{cast.both.user_id}/deactivate", role=SUPER).status_code == 204
    for token in tokens:
        refused = world.client.get("/api/user/onboarding-status", headers=token)
        assert refused.status_code == 403 and code(refused) == "user_deactivated"


def test_nobody_deactivates_or_reactivates_an_account_that_holds_system_administrator(world, cast):
    """DIAAT-407: whatever else the account holds, and whoever asks."""
    holder = world.person("Sam Sysadmin Judge", ("IAC", JUDGE), sysadmin=True)
    for target in (cast.sysadmin, holder):
        assert world.user(target).sysadmin is True
        refused = cast.jsuper.post(f"/api/admin/users/{target.user_id}/deactivate", role=SUPER)
        assert refused.status_code == 403 and code(refused) == "assignment_not_allowed"
        assert world.user(target).is_active is True
    by_admin = cast.jadmin_iac.post(f"/api/admin/users/{holder.user_id}/deactivate", role=ADMIN, jurisdiction="IAC")
    assert by_admin.status_code == 403 and code(by_admin) == "assignment_not_allowed"
    assert world.user(holder).is_active is True

    _set_active(world, holder, False)
    still_off = cast.jsuper.post(f"/api/admin/users/{holder.user_id}/reactivate", role=SUPER)
    assert still_off.status_code == 403 and code(still_off) == "assignment_not_allowed"
    assert world.user(holder).is_active is False
    assert world.audit("user.deactivated") == world.audit("user.reactivated") == []


def test_a_super_administrator_still_deactivates_and_reactivates_a_jurisdiction_administrator(world, cast):
    off = cast.jsuper.post(f"/api/admin/users/{cast.jadmin_iac.user_id}/deactivate", role=SUPER)
    assert off.status_code == 204 and world.user(cast.jadmin_iac).is_active is False
    on = cast.jsuper.post(f"/api/admin/users/{cast.jadmin_iac.user_id}/reactivate", role=SUPER)
    assert on.status_code == 204 and world.user(cast.jadmin_iac).is_active is True


def test_the_system_administrator_claim_is_recorded_at_every_sign_in(world, cast):
    """The latest sign-in's claim: an account that no longer holds the Entra role can be deactivated again."""
    assert world.user(cast.jsuper).sysadmin is False
    cast.sysadmin.sysadmin = False
    assert cast.sysadmin.sign_in().status_code == 200
    assert world.user(cast.sysadmin).sysadmin is False
    assert cast.jsuper.post(f"/api/admin/users/{cast.sysadmin.user_id}/deactivate", role=SUPER).status_code == 204


def test_a_deactivated_holders_sign_in_still_records_the_claim(world, cast):
    former = world.person("Fay Former")
    _set_active(world, former, False)
    former.sysadmin = True
    assert former.sign_in().status_code == 403
    assert world.user(former).sysadmin is True
    refused = cast.jsuper.post(f"/api/admin/users/{former.user_id}/reactivate", role=SUPER)
    assert refused.status_code == 403 and code(refused) == "assignment_not_allowed"


def test_the_list_does_not_tell_a_system_administrators_account_from_anyone_elses(world, cast):
    """The protection is the API's alone: the list shows a holder as it shows anyone with the same roles (DIAAT-403)."""
    holder = world.person("Sam Sysadmin Judge", ("IAC", JUDGE), sysadmin=True)
    for page in (
        cast.jsuper.get("/api/admin/users", role=SUPER).json(),
        cast.jadmin_iac.get("/api/admin/users", role=ADMIN, jurisdiction="IAC").json(),
    ):
        rows = {i["email"]: i for i in page["items"]}
        mine, judge = rows[holder.email], rows[cast.judge_iac.email]
        assert set(mine) == set(judge)
        assert (mine["is_active"], mine["pending"]) == (judge["is_active"], judge["pending"])
        assert [a["role"] for a in mine["assignments"]] == [a["role"] for a in judge["assignments"]]
        assert "SystemAdministrator" not in str(page)


def _set_active(world, person: Person, active: bool) -> None:
    from transcribe_api.domain.models_dictation import User

    with Session(world.engine) as session:
        user = session.get(User, person.user_id)
        user.is_active = active
        session.add(user)
        session.commit()


def test_a_system_administrator_and_a_judge_cannot_deactivate(world, cast):
    system = cast.sysadmin.post(f"/api/admin/users/{cast.nobody.user_id}/deactivate")
    assert system.status_code == 403
    judge = cast.judge_iac.post(f"/api/admin/users/{cast.nobody.user_id}/deactivate", role=JUDGE, jurisdiction="IAC")
    assert judge.status_code == 403 and code(judge) == "permission_denied"
    assert world.user(cast.nobody).is_active is True


def test_an_unknown_user_is_a_404(world, cast):
    from uuid import uuid4

    for action in ("deactivate", "reactivate"):
        response = cast.jadmin_iac.post(f"/api/admin/users/{uuid4()}/{action}", role=ADMIN, jurisdiction="IAC")
        assert response.status_code == 404


# --- the role-change history ----------------------------------------------------------------------------------


def _history(person: Person, *, role, at=None, **params):
    return person.get("/api/admin/role-history", role=role, jurisdiction=at, params=params)


def test_a_change_appears_in_the_history_with_the_contracts_shape(world, cast):
    created = cast.jadmin_iac.post(
        "/api/admin/assignments",
        role=ADMIN,
        jurisdiction="IAC",
        json={"user_id": str(cast.nobody.user_id), "jurisdiction": "IAC", "role": JUDGE},
    ).json()
    assert created["id"]

    page = _history(cast.jadmin_iac, role=ADMIN, at="IAC").json()
    assert set(page) == {"items", "total"} and page["total"] == 1
    (entry,) = page["items"]
    assert set(entry) == {"id", "timestamp", "actor", "actor_context", "target", "change", "jurisdiction", "role"}
    assert entry["actor"] == {"id": str(cast.jadmin_iac.user_id), "email": cast.jadmin_iac.email}
    assert entry["actor_context"] == {"jurisdiction": "IAC", "role": ADMIN}
    assert entry["target"] == {"id": str(cast.nobody.user_id), "email": cast.nobody.email}
    assert entry["change"] == "assignment.added" and entry["jurisdiction"] == "IAC" and entry["role"] == JUDGE
    assert entry["timestamp"].startswith("20")


def test_the_history_is_newest_first_and_paged(world, cast):
    for role in (JUDGE, LTM):
        cast.jadmin_iac.post(
            "/api/admin/assignments",
            role=ADMIN,
            jurisdiction="IAC",
            json={"user_id": str(cast.nobody.user_id), "jurisdiction": "IAC", "role": role},
        )
    cast.jadmin_iac.post(f"/api/admin/users/{cast.judge_iac.user_id}/deactivate", role=ADMIN, jurisdiction="IAC")

    page = _history(cast.jadmin_iac, role=ADMIN, at="IAC").json()
    assert [e["change"] for e in page["items"]] == ["user.deactivated", "assignment.added", "assignment.added"]
    assert [e["role"] for e in page["items"]] == [None, LTM, JUDGE]
    first = _history(cast.jadmin_iac, role=ADMIN, at="IAC", page=1, page_size=2).json()
    second = _history(cast.jadmin_iac, role=ADMIN, at="IAC", page=2, page_size=2).json()
    assert first["total"] == second["total"] == 3 and (len(first["items"]), len(second["items"])) == (2, 1)
    assert second["items"][0]["role"] == JUDGE


def test_a_jurisdiction_administrator_reads_its_own_jurisdictions_history_only(world, cast):
    nobody = str(cast.nobody.user_id)
    cast.jsuper.post(
        "/api/admin/assignments", role=SUPER, json={"user_id": nobody, "jurisdiction": "IAC", "role": ADMIN}
    )
    cast.jadmin_et.post(
        "/api/admin/assignments",
        role=ADMIN,
        jurisdiction="ET",
        json={"user_id": nobody, "jurisdiction": "ET", "role": JUDGE},
    )
    cast.sysadmin.post("/api/admin/assignments", json={"user_id": nobody, "jurisdiction": None, "role": SUPER})

    mine = _history(cast.jadmin_iac, role=ADMIN, at="IAC").json()
    assert [(e["jurisdiction"], e["role"]) for e in mine["items"]] == [("IAC", ADMIN)]
    # Done by someone else, in a context that is not theirs: it is still their jurisdiction's.
    assert mine["items"][0]["actor_context"] == {"jurisdiction": None, "role": SUPER}

    refused = _history(cast.jadmin_iac, role=ADMIN, at="IAC", jurisdiction="ET")
    assert refused.status_code == 403 and code(refused) == "jurisdiction_not_in_scope"
    own = _history(cast.jadmin_iac, role=ADMIN, at="IAC", jurisdiction="IAC").json()
    assert own["total"] == 1
    theirs = _history(cast.jadmin_et, role=ADMIN, at="ET").json()
    assert [(e["jurisdiction"], e["role"]) for e in theirs["items"]] == [("ET", JUDGE)]


def test_a_super_administrator_reads_every_jurisdictions_history_and_the_global_changes(world, cast):
    cast.jadmin_iac.post(
        "/api/admin/assignments",
        role=ADMIN,
        jurisdiction="IAC",
        json={"user_id": str(cast.nobody.user_id), "role": JUDGE, "jurisdiction": "IAC"},
    )
    cast.jadmin_et.post(
        "/api/admin/assignments",
        role=ADMIN,
        jurisdiction="ET",
        json={"user_id": str(cast.nobody.user_id), "role": LTM, "jurisdiction": "ET"},
    )
    cast.jsuper.post(f"/api/admin/users/{cast.nobody.user_id}/deactivate", role=SUPER)
    everything = _history(cast.jsuper, role=SUPER).json()["items"]
    assert {(e["change"], e["jurisdiction"]) for e in everything} >= {
        ("assignment.added", "IAC"),
        ("assignment.added", "ET"),
        ("user.deactivated", None),
    }
    iac = _history(cast.jsuper, role=SUPER, jurisdiction="IAC").json()["items"]
    assert {e["jurisdiction"] for e in iac} == {"IAC"}


def test_one_users_history_is_across_jurisdictions_for_the_super_administrator_and_its_own_for_an_administrator(
    world, cast
):
    for admin, at, role in ((cast.jadmin_iac, "IAC", JUDGE), (cast.jadmin_et, "ET", LTM)):
        assert (
            admin.post(
                "/api/admin/assignments",
                role=ADMIN,
                jurisdiction=at,
                json={"user_id": str(cast.nobody.user_id), "role": role, "jurisdiction": at},
            ).status_code
            == 201
        )
    cast.jadmin_iac.post(
        "/api/admin/assignments",
        role=ADMIN,
        jurisdiction="IAC",
        json={"user_id": str(cast.judge_et.user_id), "role": JUDGE, "jurisdiction": "IAC"},
    )
    left = cast.nobody.delete("/api/me/jurisdictions/ET", role=LTM, jurisdiction="ET")
    assert left.status_code == 200

    theirs = _history(cast.jsuper, role=SUPER, user=str(cast.nobody.user_id)).json()
    assert theirs["total"] == 3
    assert sorted((e["change"], e["jurisdiction"]) for e in theirs["items"]) == [
        ("assignment.added", "ET"),
        ("assignment.added", "IAC"),
        ("membership.leave", "ET"),
    ]
    assert {e["target"]["id"] for e in theirs["items"]} == {str(cast.nobody.user_id)}

    in_iac = _history(cast.jadmin_iac, role=ADMIN, at="IAC", user=str(cast.nobody.user_id)).json()["items"]
    assert [(e["change"], e["jurisdiction"]) for e in in_iac] == [("assignment.added", "IAC")]
    refused = _history(cast.jadmin_iac, role=ADMIN, at="IAC", jurisdiction="ET", user=str(cast.nobody.user_id))
    assert refused.status_code == 403 and code(refused) == "jurisdiction_not_in_scope"


def test_a_user_leaving_a_jurisdiction_is_in_its_history(world, cast):
    left = cast.both.delete("/api/me/jurisdictions/ET", role=LTM, jurisdiction="ET")
    assert left.status_code == 200
    (entry,) = _history(cast.jadmin_et, role=ADMIN, at="ET").json()["items"]
    assert entry["change"] == "membership.leave" and entry["jurisdiction"] == "ET" and entry["role"] == LTM
    assert entry["actor"]["email"] == cast.both.email == entry["target"]["email"]
    assert entry["target"]["id"] == str(cast.both.user_id)
    assert _history(cast.jadmin_iac, role=ADMIN, at="IAC").json()["items"] == []


def test_deactivation_is_in_its_jurisdictions_history_and_no_jurisdiction_administrator_deactivates_a_user_of_several(
    world, cast
):
    cast.jadmin_iac.post(f"/api/admin/users/{cast.judge_iac.user_id}/deactivate", role=ADMIN, jurisdiction="IAC")
    cast.jadmin_iac.post(f"/api/admin/users/{cast.judge_iac.user_id}/reactivate", role=ADMIN, jurisdiction="IAC")
    for admin, at in ((cast.jadmin_iac, "IAC"), (cast.jadmin_et, "ET")):
        refused = admin.post(f"/api/admin/users/{cast.both.user_id}/deactivate", role=ADMIN, jurisdiction=at)
        assert refused.status_code == 403 and code(refused) == "assignment_not_allowed"
    assert world.user(cast.both).is_active is True

    mine = _history(cast.jadmin_iac, role=ADMIN, at="IAC").json()["items"]
    assert [(e["change"], e["jurisdiction"]) for e in mine] == [
        ("user.reactivated", "IAC"),
        ("user.deactivated", "IAC"),
    ]
    assert _history(cast.jadmin_et, role=ADMIN, at="ET").json()["items"] == []


@pytest.mark.parametrize("who", ["judge_iac", "nobody", "sysadmin"])
def test_nobody_else_reads_the_history(world, cast, who):
    person = getattr(cast, who)
    role = JUDGE if who == "judge_iac" else None
    response = _history(person, role=role, at="IAC" if role else None)
    assert response.status_code == 403


# --- the union of roles (DIAAT-555, D1) -----------------------------------------------------------------


@pytest.fixture
def union_on(monkeypatch):

    flags_on(monkeypatch, "union_roles")


def test_under_the_union_an_administrator_who_is_also_a_judge_lists_the_users_of_their_jurisdiction_only(
    world, cast, union_on
):
    person = world.person("Judge And Admin", ("IAC", JUDGE), ("IAC", ADMIN), ("ET", JUDGE))
    for acting_as in (JUDGE, ADMIN):
        page = person.get("/api/admin/users", role=acting_as, jurisdiction="IAC")
        assert page.status_code == 200, (acting_as, page.text)
        listed = emails(page.json())
        assert cast.judge_iac.email in listed and person.email in listed
        assert cast.judge_et.email not in listed  # an ET-only judge is not in their jurisdiction
    # In ET they hold Judge alone: no administration there.
    assert person.get("/api/admin/users", role=JUDGE, jurisdiction="ET").status_code == 403


def test_with_the_union_off_the_same_person_acting_as_a_judge_lists_no_users(world, cast):
    person = world.person("Judge And Admin", ("IAC", JUDGE), ("IAC", ADMIN))
    assert person.get("/api/admin/users", role=JUDGE, jurisdiction="IAC").status_code == 403
    assert person.get("/api/admin/users", role=ADMIN, jurisdiction="IAC").status_code == 200

"""The feature flag admin endpoints and the flag cache (DIAAT-392).

A SystemAdministrator lists and sets the system flags; nobody else reads or changes them; a change is
audited with from, to and the roles acted as; ``GET /api/flags`` and the dictation off-switch see it at
once in the process that took it, because the 5-second cache is cleared by the change; with no row a
flag has its configured default.
"""

from __future__ import annotations

import pytest
from sqlmodel import Session, SQLModel, select

from tests.unit import auth_fixtures as af
from tests.unit.admin_fixtures import ADMIN, JUDGE, SUPER, make_world
from transcribe_api.domain import feature_flags
from transcribe_api.domain.models_dictation import SystemFeatureFlag
from transcribe_api.runtime import settings_dictation

pytestmark = [pytest.mark.real_jurisdictions, pytest.mark.real_feature_flags]

# The admin list is exactly these nine: the eight other flags and ``redesign``. All but the first are off by default.
ALL_FLAGS = [
    "dictation_enabled",
    "async_upload_preparation",
    "long_recordings_enabled",
    "multi_day_hearings",
    "transcript_announcements",
    "feedback_reports",
    "hearing_assistant",
    "live_translation",
    "redesign",
]
# The 15 flags that follow ``redesign`` and cannot be set: the nine page flags and the six that need a sign-off.
PAGES = [
    "redesign_shell",
    "redesign_front_door",
    "redesign_hearings",
    "redesign_today",
    "redesign_add_recording",
    "redesign_new_hearing",
    "redesign_manage",
    "hearing_workspace",
    "templates_redesign",
]
SIGN_OFF = [
    "hearing_records",
    "union_roles",
    "hearing_draft_routes",
    "transcript_export",
    "decision_tab",
    "template_versioning",
]
FIFTEEN = [*PAGES, *SIGN_OFF]


@pytest.fixture
def world(jurisdiction_db, monkeypatch):
    SQLModel.metadata.create_all(jurisdiction_db, tables=[SystemFeatureFlag.__table__])
    monkeypatch.delenv("DICTATION_ENABLED", raising=False)
    settings_dictation.get_settings.cache_clear()
    yield make_world(jurisdiction_db, monkeypatch)
    af.unstub_entra()
    settings_dictation.get_settings.cache_clear()


@pytest.fixture
def cast(world):
    return type(
        "Cast",
        (),
        {
            "sysadmin": world.person("Sysadmin", sysadmin=True, email="sys@justice.gov.uk"),
            "jsuper": world.person("Super", (None, SUPER)),
            "jadmin": world.person("Admin", ("IAC", ADMIN)),
            "judge": world.person("Judge", ("IAC", JUDGE)),
            "nobody": world.person("Nobody"),
        },
    )


def flag(listing: dict, name: str = "dictation_enabled") -> dict:
    return next(f for f in listing["flags"] if f["name"] == name)


# --- reading ----------------------------------------------------------------------------------------------


def test_the_list_has_the_contracts_shape_and_the_default_when_nothing_is_stored(world, cast):
    response = cast.sysadmin.get("/api/admin/feature-flags")

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"flags"} and [f["name"] for f in body["flags"]] == ALL_FLAGS
    dictation = flag(body)
    assert set(dictation) == {"name", "value", "description", "updated_at", "updated_by", "requires", "in_effect"}
    assert dictation["value"] is True and dictation["description"]
    assert dictation["requires"] == [] and dictation["in_effect"] is True
    assert dictation["updated_at"] is None and dictation["updated_by"] is None


def test_the_default_comes_from_configuration(world, cast, monkeypatch):
    monkeypatch.setenv("DICTATION_ENABLED", "false")
    settings_dictation.get_settings.cache_clear()
    assert flag(cast.sysadmin.get("/api/admin/feature-flags").json())["value"] is False
    assert world.client.get("/api/flags", headers=cast.judge.headers(JUDGE, "IAC")).json()["dictation_enabled"] is False


def test_the_recording_flags_are_off_by_default_and_described(world, cast):
    listing = cast.sysadmin.get("/api/admin/feature-flags").json()
    for name in ("async_upload_preparation", "long_recordings_enabled"):
        assert flag(listing, name)["value"] is False and flag(listing, name)["description"]


def test_the_two_recording_flags_together_raise_the_recording_limit_at_once(world, cast, monkeypatch):
    """DIAAT-408: GET /api/flags says how long a recording may be: 4 hours, 20 hours only with both flags on."""
    monkeypatch.setattr(feature_flags, "CACHE_TTL_SECONDS", 60.0)  # a long one: only an invalidation can explain it
    headers = cast.judge.headers(JUDGE, "IAC")

    def limit() -> int:
        return world.client.get("/api/flags", headers=headers).json()["max_recording_seconds"]

    assert limit() == 4 * 3600
    cast.sysadmin.put("/api/admin/feature-flags/long_recordings_enabled", json={"value": True})
    assert limit() == 4 * 3600  # not on its own
    cast.sysadmin.put("/api/admin/feature-flags/async_upload_preparation", json={"value": True})
    assert limit() == 20 * 3600
    cast.sysadmin.put("/api/admin/feature-flags/long_recordings_enabled", json={"value": False})
    assert limit() == 4 * 3600
    (first, second, third) = world.audit("feature_flag.changed")[:3]
    assert [r.detail["flag"] for r in (first, second, third)] == [
        "long_recordings_enabled",
        "async_upload_preparation",
        "long_recordings_enabled",
    ]


def test_a_flag_with_no_requirements_is_in_effect_exactly_when_it_is_on(world, cast):
    assert flag(cast.sysadmin.get("/api/admin/feature-flags").json())["in_effect"] is True
    off = flag(cast.sysadmin.put("/api/admin/feature-flags/dictation_enabled", json={"value": False}).json())
    assert off["requires"] == [] and off["value"] is False and off["in_effect"] is False


@pytest.mark.parametrize(
    ("long_on", "async_on", "long_in_effect"),
    [(False, False, False), (True, False, False), (False, True, False), (True, True, True)],
)
def test_long_recordings_is_in_effect_only_with_async_preparation_on(world, cast, long_on, async_on, long_in_effect):
    """DIAAT-433: the list says long_recordings_enabled needs async_upload_preparation, and whether it has an effect.
    Setting it on alone is still allowed."""
    cast.sysadmin.put("/api/admin/feature-flags/long_recordings_enabled", json={"value": long_on})
    response = cast.sysadmin.put("/api/admin/feature-flags/async_upload_preparation", json={"value": async_on})

    assert response.status_code == 200
    long, prep = flag(response.json(), "long_recordings_enabled"), flag(response.json(), "async_upload_preparation")
    assert long["value"] is long_on and long["requires"] == ["async_upload_preparation"]
    assert long["in_effect"] is long_in_effect
    assert prep["requires"] == [] and prep["in_effect"] is async_on
    assert cast.sysadmin.get("/api/admin/feature-flags").json() == response.json()


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({"long_recordings_enabled": False, "async_upload_preparation": False}, False),
        ({"long_recordings_enabled": True, "async_upload_preparation": False}, False),
        ({"long_recordings_enabled": False, "async_upload_preparation": True}, False),
        ({"long_recordings_enabled": True, "async_upload_preparation": True}, True),
    ],
)
def test_in_effect_needs_the_flag_and_every_flag_it_requires(values, expected):
    assert feature_flags.FLAG_REQUIRES["long_recordings_enabled"] == ("async_upload_preparation",)
    assert feature_flags.in_effect("long_recordings_enabled", values) is expected


@pytest.mark.parametrize("value", [True, False])
def test_in_effect_of_a_flag_with_no_requirements_is_its_value(value):
    assert "dictation_enabled" not in feature_flags.FLAG_REQUIRES
    assert feature_flags.in_effect("dictation_enabled", {"dictation_enabled": value}) is value


def test_every_required_flag_is_a_flag():
    for name, required in feature_flags.FLAG_REQUIRES.items():
        assert name in feature_flags.FLAG_DEFAULTS and set(required) <= set(feature_flags.FLAG_DEFAULTS)
        assert name not in required


# --- setting ---------------------------------------------------------------------------------------------


def test_setting_a_flag_returns_the_list_as_the_get_gives_it(world, cast):
    response = cast.sysadmin.put("/api/admin/feature-flags/dictation_enabled", json={"value": False})

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"flags"}
    assert flag(body)["value"] is False
    assert flag(body)["updated_by"] == "sys@justice.gov.uk" and flag(body)["updated_at"]
    assert cast.sysadmin.get("/api/admin/feature-flags").json() == body

    # And back, as many times as they like.
    again = cast.sysadmin.put("/api/admin/feature-flags/dictation_enabled", json={"value": True}).json()
    assert flag(again)["value"] is True


def test_a_change_takes_effect_at_once_in_api_flags_despite_the_cache(world, cast, monkeypatch):
    monkeypatch.setattr(feature_flags, "CACHE_TTL_SECONDS", 60.0)  # a long one: only an invalidation can explain it
    headers = cast.judge.headers(JUDGE, "IAC")
    assert world.client.get("/api/flags", headers=headers).json()["dictation_enabled"] is True
    assert world.client.get("/api/flags", headers=headers).json()["dictation_enabled"] is True  # cached

    assert cast.sysadmin.put("/api/admin/feature-flags/dictation_enabled", json={"value": False}).status_code == 200
    assert world.client.get("/api/flags", headers=headers).json()["dictation_enabled"] is False
    assert feature_flags.is_dictation_enabled() is False

    cast.sysadmin.put("/api/admin/feature-flags/dictation_enabled", json={"value": True})
    assert world.client.get("/api/flags", headers=headers).json()["dictation_enabled"] is True


def test_a_changed_flag_switches_the_dictation_routes_off_and_on(world, cast, monkeypatch):
    """The off-switch (DIAAT-388) reads the same cached flag: a route only a Judge's dictation permission lets in."""
    monkeypatch.setattr(feature_flags, "CACHE_TTL_SECONDS", 60.0)
    headers = cast.judge.headers(JUDGE, "IAC")
    first = world.client.get("/api/get-speech-token", headers=headers)
    assert first.status_code != 403 or first.json()["detail"]["code"] != "dictation_disabled"

    cast.sysadmin.put("/api/admin/feature-flags/dictation_enabled", json={"value": False})
    refused = world.client.get("/api/get-speech-token", headers=headers)
    assert refused.status_code == 403 and refused.json()["detail"]["code"] == "dictation_disabled"

    cast.sysadmin.put("/api/admin/feature-flags/dictation_enabled", json={"value": True})
    again = world.client.get("/api/get-speech-token", headers=headers)
    assert again.status_code != 403 or again.json()["detail"]["code"] != "dictation_disabled"


def test_an_unknown_flag_is_a_404_and_nothing_is_stored(world, cast):
    response = cast.sysadmin.put("/api/admin/feature-flags/no_such_flag", json={"value": True})
    assert response.status_code == 404 and response.json()["detail"]["code"] == "flag_not_found"
    assert [f["name"] for f in cast.sysadmin.get("/api/admin/feature-flags").json()["flags"]] == ALL_FLAGS
    assert world.audit("feature_flag.changed") == []


@pytest.mark.parametrize(
    "body", [{"value": "true"}, {"value": 1}, {"value": 0}, {"value": None}, {"value": "no"}, {}, []]
)
def test_the_value_must_be_a_boolean(world, cast, body):
    response = cast.sysadmin.put("/api/admin/feature-flags/dictation_enabled", json=body)
    assert response.status_code == 422
    assert flag(cast.sysadmin.get("/api/admin/feature-flags").json())["value"] is True
    assert world.audit("feature_flag.changed") == []


# --- who ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("who", "role", "at"),
    [("jsuper", SUPER, None), ("jadmin", ADMIN, "IAC"), ("judge", JUDGE, "IAC"), ("nobody", None, None)],
)
def test_no_other_role_reads_or_changes_flags(world, cast, who, role, at):
    person = getattr(cast, who)
    assert person.get("/api/admin/feature-flags", role=role, jurisdiction=at).status_code == 403
    assert (
        person.put(
            "/api/admin/feature-flags/dictation_enabled", role=role, jurisdiction=at, json={"value": False}
        ).status_code
        == 403
    )
    assert flag(cast.sysadmin.get("/api/admin/feature-flags").json())["value"] is True
    assert world.audit("feature_flag.changed") == []


def test_a_system_administrator_acting_as_another_role_is_refused(world):
    """DIAAT-403: the system permissions are the SystemAdministrator context's only."""
    both = world.person("Sysadmin Judge", ("IAC", JUDGE), sysadmin=True)
    for response in (
        both.get("/api/admin/feature-flags", role=JUDGE, jurisdiction="IAC"),
        both.put("/api/admin/feature-flags/dictation_enabled", role=JUDGE, jurisdiction="IAC", json={"value": False}),
    ):
        assert response.status_code == 403 and response.json()["detail"]["code"] == "permission_denied"
    assert both.get("/api/admin/feature-flags", role="SystemAdministrator").status_code == 200


# --- audit --------------------------------------------------------------------------------------------------


def test_a_change_is_audited_with_from_to_and_the_roles_acted_as(world, cast):
    cast.sysadmin.put("/api/admin/feature-flags/dictation_enabled", json={"value": False})
    cast.sysadmin.put("/api/admin/feature-flags/dictation_enabled", json={"value": True})

    first, second = world.audit("feature_flag.changed")
    assert first.user_id == str(cast.sysadmin.user_id) and first.outcome == "success"
    assert first.detail == {"flag": "dictation_enabled", "from": True, "to": False, "acted_as": ["SystemAdministrator"]}
    assert second.detail["from"] is False and second.detail["to"] is True
    assert first.active_role == "SystemAdministrator"


def test_setting_the_value_it_already_has_is_audited_as_no_change_of_value(world, cast):
    cast.sysadmin.put("/api/admin/feature-flags/dictation_enabled", json={"value": True})
    (row,) = world.audit("feature_flag.changed")
    assert row.detail["from"] is True and row.detail["to"] is True


# --- the cache ------------------------------------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def reads(monkeypatch):
    """Count the database reads behind is_dictation_enabled(), with a clock the test moves."""
    clock = _Clock()
    monkeypatch.setattr(feature_flags.time, "monotonic", clock)
    monkeypatch.setattr(feature_flags, "CACHE_TTL_SECONDS", 5.0)
    monkeypatch.setattr(feature_flags, "_last_known", {})  # what an earlier test read is not known here
    feature_flags.invalidate_cache()
    seen = {"count": 0, "value": None, "readable": True}

    def stored(name):
        seen["count"] += 1
        return (seen["value"], seen["readable"])

    monkeypatch.setattr(feature_flags, "_stored_value", stored)
    seen["clock"] = clock
    return seen


def test_the_flag_is_read_from_the_database_once_per_ttl(reads):
    assert feature_flags.is_dictation_enabled() is True
    for _ in range(50):
        assert feature_flags.is_dictation_enabled() is True
    assert reads["count"] == 1

    reads["clock"].now += 4.9
    feature_flags.is_dictation_enabled()
    assert reads["count"] == 1
    reads["clock"].now += 0.2  # past the 5 seconds
    reads["value"] = False
    assert feature_flags.is_dictation_enabled() is False
    assert reads["count"] == 2


def test_a_change_made_here_clears_the_cache_at_once(reads, jurisdiction_db, monkeypatch):
    SQLModel.metadata.create_all(jurisdiction_db, tables=[SystemFeatureFlag.__table__])
    monkeypatch.setattr(feature_flags, "get_engine", lambda: jurisdiction_db)
    assert feature_flags.is_dictation_enabled() is True
    reads["value"] = False  # what the table will say
    assert feature_flags.is_dictation_enabled() is True  # still cached
    from sqlmodel import Session

    with Session(jurisdiction_db) as session:
        before = feature_flags.set_flag(session, "dictation_enabled", False, updated_by=None)
    assert before is True
    assert feature_flags.is_dictation_enabled() is False  # read again, not waited for
    assert reads["count"] == 2


def test_an_unreadable_database_gives_the_default_and_is_not_cached(reads):
    reads["readable"] = False
    assert feature_flags.is_dictation_enabled() is True
    assert feature_flags.is_dictation_enabled() is True
    assert reads["count"] == 2  # tried again each time

    reads["readable"] = True
    reads["value"] = False
    assert feature_flags.is_dictation_enabled() is False  # and picks the row up as soon as it can


def test_an_unreadable_database_keeps_the_last_value_known_not_the_default(reads):
    """The default is on. An administrator switched it off and it was read; then reads start failing."""
    reads["value"] = False
    assert feature_flags.is_dictation_enabled() is False
    reads["clock"].now += 10  # the cache expires
    reads["readable"] = False
    assert feature_flags.is_dictation_enabled() is False  # not back to the default
    assert feature_flags.is_dictation_enabled() is False
    assert reads["count"] == 3  # tried again each time, and the failures were not cached


def test_a_value_that_is_just_the_default_is_cached_too(reads):
    reads["value"] = None  # no row
    for _ in range(5):
        assert feature_flags.is_dictation_enabled() is True
    assert reads["count"] == 1


def test_the_cache_is_per_flag_name_and_unknown_names_are_an_error(reads):
    with pytest.raises(KeyError):
        feature_flags.flag_value("nope")
    assert reads["count"] == 0


# --- DIAAT-547: one redesign toggle ---------------------------------------------------------------------------------


def _served(world, cast) -> dict:
    return world.client.get("/api/flags", headers=cast.judge.headers(JUDGE, "IAC")).json()


def _listed(cast) -> list[str]:
    return [f["name"] for f in cast.sysadmin.get("/api/admin/feature-flags").json()["flags"]]


def test_the_admin_list_is_exactly_the_seven_other_flags_and_redesign_and_none_of_the_fifteen(world, cast):
    assert _listed(cast) == ALL_FLAGS
    assert not set(FIFTEEN) & set(_listed(cast))


def test_redesign_is_listed_off_with_a_plain_description_and_needs_nothing(world, cast):
    row = flag(cast.sysadmin.get("/api/admin/feature-flags").json(), "redesign")
    assert row["value"] is False and row["in_effect"] is False and row["requires"] == []
    assert row["updated_at"] is None and row["updated_by"] is None
    assert row["description"] == feature_flags.FLAG_DESCRIPTIONS["redesign"]
    assert "everyone gets the redesigned screens" in row["description"].lower()
    assert "nothing saved is deleted" in row["description"].lower()


def test_the_default_of_redesign_comes_from_configuration(world, cast, monkeypatch):
    monkeypatch.setenv("REDESIGN", "true")
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()
    assert flag(cast.sysadmin.get("/api/admin/feature-flags").json(), "redesign")["value"] is True
    served = _served(world, cast)
    assert served["redesign"] is True and all(served[name] is True for name in PAGES)


def test_only_a_system_administrator_sets_redesign_and_it_is_audited_like_the_others(world, cast):
    """403 for judge, jadmin, jsuper and nobody (no change, no audit); 422 for a non-boolean; audited."""
    url = "/api/admin/feature-flags/redesign"
    for who in (cast.judge, cast.jadmin, cast.jsuper, cast.nobody):
        assert who.put(url, json={"value": True}).status_code == 403
        assert who.get("/api/admin/feature-flags").status_code == 403
    assert world.audit("feature_flag.changed") == []
    for bad in ("true", 1, None, "on"):
        assert cast.sysadmin.put(url, json={"value": bad}).status_code == 422, bad
    assert world.audit("feature_flag.changed") == []

    response = cast.sysadmin.put(url, json={"value": True})
    assert response.status_code == 200, response.text
    row = flag(response.json(), "redesign")
    assert row["value"] is True and row["updated_by"] == "sys@justice.gov.uk"
    cast.sysadmin.put(url, json={"value": False})
    on, off = world.audit("feature_flag.changed")
    assert on.detail == {"flag": "redesign", "from": False, "to": True, "acted_as": ["SystemAdministrator"]}
    assert off.detail == {"flag": "redesign", "from": True, "to": False, "acted_as": ["SystemAdministrator"]}
    assert on.user_id == str(cast.sysadmin.user_id) and on.outcome == "success"


@pytest.mark.parametrize("name", FIFTEEN)
def test_a_put_on_any_of_the_fifteen_is_refused_as_an_unknown_flag_and_writes_and_audits_nothing(
    world, cast, jurisdiction_db, name
):
    before = cast.sysadmin.get("/api/admin/feature-flags").json()
    response = cast.sysadmin.put(f"/api/admin/feature-flags/{name}", json={"value": True})
    unknown = cast.sysadmin.put("/api/admin/feature-flags/no_such_flag", json={"value": True})
    assert response.status_code == 404 and response.json() == unknown.json()
    assert response.json()["detail"]["code"] == "flag_not_found"
    assert cast.sysadmin.get("/api/admin/feature-flags").json() == before
    assert world.audit("feature_flag.changed") == []
    served = _served(world, cast)
    assert served[name] is False  # nothing was stored, so the page flag and the sign-off flag both stay off
    with Session(jurisdiction_db) as session:
        assert session.exec(select(SystemFeatureFlag).where(SystemFeatureFlag.name == name)).first() is None


def test_get_flags_keeps_every_field_with_redesign_off_all_fifteen_false(world, cast):
    served = _served(world, cast)
    assert served["redesign"] is False
    assert {name: served[name] for name in FIFTEEN} == dict.fromkeys(FIFTEEN, False)


def test_turning_redesign_on_turns_the_nine_on_at_once_and_the_seven_only_by_their_settings(world, cast, monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("DECISION_TAB", "true")
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()
    assert not any(_served(world, cast)[name] for name in FIFTEEN)  # the setting alone does nothing
    response = cast.sysadmin.put("/api/admin/feature-flags/redesign", json={"value": True})
    assert response.status_code == 200
    served = _served(world, cast)
    assert {name: served[name] for name in PAGES} == dict.fromkeys(PAGES, True)
    assert {name: served[name] for name in SIGN_OFF} == {name: name == "decision_tab" for name in SIGN_OFF}
    cast.sysadmin.put("/api/admin/feature-flags/redesign", json={"value": False})
    assert not any(_served(world, cast)[name] for name in FIFTEEN)  # one step back; nothing was deleted
    assert _listed(cast) == ALL_FLAGS


@pytest.mark.parametrize("environment", ["prod", "ithc", "perftest", "demo", "a-made-up-name"])
def test_get_flags_says_hearing_records_is_off_in_production_even_with_the_setting_and_redesign_on(
    world, cast, monkeypatch, environment
):
    """D38: the guard is unchanged: ``GET /api/flags``, which the web reads, shows the guarded value."""
    monkeypatch.setenv("ENVIRONMENT", environment)
    monkeypatch.setenv("HEARING_RECORDS", "true")
    settings_dictation.get_settings.cache_clear()
    assert cast.sysadmin.put("/api/admin/feature-flags/redesign", json={"value": True}).status_code == 200
    assert _served(world, cast)["hearing_records"] is False
    monkeypatch.setenv("HEARING_RETENTION_AGREED", "true")
    settings_dictation.get_settings.cache_clear()
    assert _served(world, cast)["hearing_records"] is True


def test_a_change_to_redesign_reaches_get_flags_at_once_despite_the_cache(world, cast, monkeypatch):
    monkeypatch.setattr(feature_flags, "CACHE_TTL_SECONDS", 60.0)  # a long one: only an invalidation can explain it
    assert _served(world, cast)["redesign_manage"] is False
    cast.sysadmin.put("/api/admin/feature-flags/redesign", json={"value": True})
    assert _served(world, cast)["redesign_manage"] is True
    cast.sysadmin.put("/api/admin/feature-flags/redesign", json={"value": False})
    assert _served(world, cast)["redesign_manage"] is False

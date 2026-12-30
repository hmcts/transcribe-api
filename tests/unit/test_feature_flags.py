"""DIAAT-388: the dictation off-switch, enforced server-side as part of ``dictation.use``.

The flag layer (domain/feature_flags.py): the ``system_feature_flag`` row ``dictation_enabled`` if
there is one, else the ``DICTATION_ENABLED`` setting. With it off every dictation route refuses with
403 ``dictation_disabled`` and an audited denial; hearing recordings, documents and everything else
are unaffected. ``GET /api/flags`` says what is on.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel

from tests.unit.test_permission_matrix import Route, guarded, routes_of, sign_in_as
from transcribe_api.domain import feature_flags
from transcribe_api.domain.auth import authorisation
from transcribe_api.domain.auth.app_token import Context
from transcribe_api.domain.auth.auth_models_dictation import AuthenticatedUser as DictationUser
from transcribe_api.domain.auth.auth_models_recording import AuthenticatedUser as RecordingUser
from transcribe_api.domain.auth.authorisation import declared_permissions
from transcribe_api.domain.models_dictation import SystemFeatureFlag, User
from transcribe_api.runtime import settings_dictation


def _set_default(monkeypatch, enabled: bool | None) -> None:
    if enabled is None:
        monkeypatch.delenv("DICTATION_ENABLED", raising=False)
    else:
        monkeypatch.setenv("DICTATION_ENABLED", "true" if enabled else "false")
    settings_dictation.get_settings.cache_clear()


@pytest.fixture
def flag_table(jurisdiction_db, monkeypatch):
    """The system_feature_flag table on SQLite, read by the real flag layer."""
    SQLModel.metadata.create_all(jurisdiction_db, tables=[SystemFeatureFlag.__table__])
    monkeypatch.setattr(feature_flags, "get_engine", lambda: jurisdiction_db)

    def store(value: bool) -> None:
        with Session(jurisdiction_db) as session:
            session.merge(SystemFeatureFlag(name="dictation_enabled", value=value, updated_at=datetime.now(UTC)))
            session.commit()

    return store


# --- the flag layer ---------------------------------------------------------------------------


@pytest.mark.real_jurisdictions
@pytest.mark.real_feature_flags
def test_with_no_row_the_setting_decides_and_it_defaults_to_on(flag_table, monkeypatch):
    _set_default(monkeypatch, None)
    assert feature_flags.is_dictation_enabled() is True
    _set_default(monkeypatch, True)
    assert feature_flags.is_dictation_enabled() is True
    _set_default(monkeypatch, False)
    assert feature_flags.is_dictation_enabled() is False


@pytest.mark.real_jurisdictions
@pytest.mark.real_feature_flags
@pytest.mark.parametrize("setting", [True, False])
@pytest.mark.parametrize("row", [True, False])
def test_a_row_overrides_the_setting_either_way(flag_table, monkeypatch, setting, row):
    _set_default(monkeypatch, setting)
    flag_table(row)
    assert feature_flags.is_dictation_enabled() is row


@pytest.mark.real_jurisdictions
@pytest.mark.real_feature_flags
def test_a_change_to_the_row_applies_to_the_next_request_with_no_restart(flag_table, monkeypatch):
    _set_default(monkeypatch, True)
    flag_table(False)
    assert feature_flags.is_dictation_enabled() is False
    flag_table(True)
    assert feature_flags.is_dictation_enabled() is True


@pytest.mark.real_jurisdictions
@pytest.mark.real_feature_flags
def test_a_read_in_flight_when_the_flag_changed_is_not_cached_over_the_change(flag_table, monkeypatch):
    """A read that took the old value, then a change that committed and cleared the cache, must not leave
    the old value cached for the rest of the TTL (review finding: dictation stays on after switching it off)."""
    _set_default(monkeypatch, True)
    flag_table(True)
    feature_flags.invalidate_cache()
    read_row = feature_flags._stored_value

    def read_then_the_change_lands(name):
        old = read_row(name)  # the read has the old value ...
        flag_table(False)  # ... then the administrator's change commits ...
        feature_flags.invalidate_cache()  # ... and clears the cache
        return old

    monkeypatch.setattr(feature_flags, "_stored_value", read_then_the_change_lands)
    assert feature_flags.is_dictation_enabled() is True  # the in-flight request answers with what it read

    monkeypatch.setattr(feature_flags, "_stored_value", read_row)
    assert feature_flags.is_dictation_enabled() is False  # but it did not cache that: the next request sees the change


@pytest.mark.real_feature_flags
def test_changing_a_flag_takes_the_flags_lock_before_reading_the_old_value_on_postgresql():
    """The lock is what makes the audit's 'from' the value the change replaced (see the Postgres test below)."""
    calls: list[str] = []

    class Dialect:
        name = "postgresql"

    class Bind:
        dialect = Dialect()

    class FakeSession:
        def get_bind(self):
            return Bind()

        def execute(self, statement, params=None):
            calls.append(str(statement))

    feature_flags._lock_flag(FakeSession(), "dictation_enabled")
    assert calls == ["SELECT pg_advisory_xact_lock(hashtext(:key))"]


def test_two_changes_to_one_flag_run_one_after_the_other_on_postgresql(fresh_postgres):
    """A second change waits for the first to finish, so it reads the first's value as its 'from'."""
    import threading
    import time

    from sqlalchemy import text

    engine = fresh_postgres
    holder = Session(engine)
    holder.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": "system_feature_flag:dictation_enabled"}
    )
    finished = threading.Event()

    def second_change():
        with Session(engine) as session:
            feature_flags.set_flag(session, "dictation_enabled", False, updated_by=None)
        finished.set()

    worker = threading.Thread(target=second_change, daemon=True)
    worker.start()
    time.sleep(1.0)
    assert not finished.is_set()  # blocked on the first change's lock
    holder.commit()  # the first change finishes
    holder.close()
    assert finished.wait(10)
    worker.join(5)


@pytest.mark.real_jurisdictions
@pytest.mark.real_feature_flags
def test_if_the_database_cannot_be_read_the_last_known_value_applies_so_an_off_switch_stays_off(
    flag_table, monkeypatch
):
    """An unreadable database is not an absent row: with the default on and the stored value off, a read that
    fails after the cache expires must not switch dictation back on (review finding)."""
    _set_default(monkeypatch, True)
    monkeypatch.setattr(feature_flags, "_last_known", {})
    feature_flags.invalidate_cache()
    flag_table(False)
    assert feature_flags.is_dictation_enabled() is False  # read, now known

    def down():
        msg = "database down"
        raise RuntimeError(msg)

    feature_flags.invalidate_cache()  # the cache is gone (expired): the next read goes to the database
    monkeypatch.setattr(feature_flags, "get_engine", down)
    assert feature_flags.is_dictation_enabled() is False  # not the default
    assert feature_flags.is_dictation_enabled() is False  # and not cached as an answer either


@pytest.mark.real_feature_flags
@pytest.mark.parametrize("setting", [True, False])
def test_if_the_database_cannot_be_read_the_default_applies(monkeypatch, setting):
    def down():
        msg = "database down"
        raise RuntimeError(msg)

    monkeypatch.setattr(feature_flags, "get_engine", down)
    monkeypatch.setattr(feature_flags, "_last_known", {})  # a flag this process never read
    feature_flags.invalidate_cache()
    _set_default(monkeypatch, setting)
    assert feature_flags.is_dictation_enabled() is setting


def test_an_unknown_flag_is_an_error_not_an_off_switch():
    with pytest.raises(KeyError):
        feature_flags.flag_value("no_such_flag")


# --- every dictation route, off and on ----------------------------------------------------------


@pytest.fixture(scope="module")
def app():
    from transcribe_api.api.app import create_app

    return create_app()


@pytest.fixture(scope="module")
def routes(app) -> list[Route]:
    return routes_of(app)[0]


def _only_dictation_use(route: Route) -> bool:
    return route.permission_sets() == {frozenset({"dictation.use"})}


# D34: the live-draft and submission routes also declare hearing.own, so _only_dictation_use no longer matches them.
# With hearing_draft_routes off they are dictation routes as before (DIAAT-388) and must still be refused and audited.
_DRAFT_ROUTE_KEYS = {
    ("GET", "/api/live-draft"),
    ("PUT", "/api/live-draft"),
    ("DELETE", "/api/live-draft"),
    ("POST", "/api/live-transcription/submission"),
}


def _draft_route(route: Route) -> bool:
    return route.key in _DRAFT_ROUTE_KEYS and route.permission_sets() == {frozenset({"dictation.use", "hearing.own"})}


def _judge(cls):
    return cls(db_user=User(id=uuid4(), email="j@example.test", azure_user_id="oid"), ctx=Context("IAC", "Judge"))


@pytest.fixture
def audit_rows(monkeypatch):
    rows: list = []
    monkeypatch.setattr(authorisation, "write_audit_event", rows.append)
    return rows


def _as_judge(app, routes):
    sign_in_as(app, routes, {"dictation": _judge(DictationUser), "recording": _judge(RecordingUser)})
    return TestClient(app, raise_server_exceptions=False)


def _url(route: Route) -> str:
    return re.sub(r"\{\w+(:\w+)?\}", lambda _m: str(uuid4()), route.path)


def test_with_dictation_off_every_dictation_route_refuses_and_audits_the_refusal(app, routes, monkeypatch, audit_rows):
    _set_default(monkeypatch, False)
    monkeypatch.delenv("HEARING_DRAFT_ROUTES", raising=False)  # off: its default (D34)
    settings_dictation.get_settings.cache_clear()
    assert feature_flags.is_hearing_draft_routes_enabled() is False
    draft_routes = [r for r in guarded(routes) if _draft_route(r)]
    assert len(draft_routes) == len(_DRAFT_ROUTE_KEYS)  # the four are listed explicitly, not found by the selector
    dictation_routes = [r for r in guarded(routes) if _only_dictation_use(r)] + draft_routes
    assert len(dictation_routes) >= 25  # not vacuous: the dictation product's routes (21 alone, and the four)
    client = _as_judge(app, routes)
    try:
        wrong = []
        for route in dictation_routes:
            audit_rows.clear()
            response = client.request(route.method, _url(route))
            detail = response.json().get("detail")
            if response.status_code != 403 or detail.get("code") != "dictation_disabled":
                wrong.append((route.key, response.status_code, detail))
            elif len(audit_rows) != 1 or audit_rows[0].detail != {"reason": "dictation_disabled"}:
                wrong.append((route.key, "not audited once as dictation_disabled", audit_rows))
        assert wrong == []
    finally:
        app.dependency_overrides.clear()


def test_with_dictation_off_the_hearing_recordings_documents_and_everything_else_are_unaffected(
    routes, monkeypatch, audit_rows
):
    _set_default(monkeypatch, False)
    judge = {"dictation": _judge(DictationUser), "recording": _judge(RecordingUser)}
    for route in guarded(routes):
        if _only_dictation_use(route) or _draft_route(route):
            continue
        (dependency,) = {c for c in route.calls() if declared_permissions(c) is not None}
        area = "recording" if route.path.startswith("/api/v1") else "dictation"

        class _Request:
            method = route.method
            client = None

            class url:
                path = route.path

        try:
            asyncio.run(dependency(request=_Request(), current_user=judge[area]))
        except Exception as refused:
            assert getattr(refused, "detail", {}).get("code") != "dictation_disabled", route.key
    assert [r for r in audit_rows if getattr(r, "detail", None) == {"reason": "dictation_disabled"}] == []


def test_with_dictation_on_a_judge_gets_through_the_permission_check(app, routes, monkeypatch, audit_rows):
    """Both settings are covered: on is the default, and the same routes are refused with it off (above)."""
    _set_default(monkeypatch, True)
    route = next(r for r in guarded(routes) if r.path == "/api/get-speech-token")

    class _Request:
        method = "GET"
        client = None

        class url:
            path = "/api/get-speech-token"

    (dependency,) = {c for c in route.calls() if declared_permissions(c) is not None}
    judge = _judge(DictationUser)
    assert asyncio.run(dependency(request=_Request(), current_user=judge)) is judge
    assert audit_rows == []


def test_a_row_set_by_a_system_administrator_switches_it_off_in_the_running_api(routes, monkeypatch, audit_rows):
    """The table wins over the setting: on by default, off by the row, with no restart."""
    _set_default(monkeypatch, True)
    stored = {"value": None}
    monkeypatch.setattr(feature_flags, "_stored_value", lambda name: (stored["value"], True))
    route = next(r for r in guarded(routes) if r.path == "/api/get-speech-token")
    (dependency,) = {c for c in route.calls() if declared_permissions(c) is not None}
    judge = _judge(DictationUser)

    class _Request:
        method = "GET"
        client = None

        class url:
            path = "/api/get-speech-token"

    assert asyncio.run(dependency(request=_Request(), current_user=judge)) is judge
    stored["value"] = False
    with pytest.raises(Exception) as refused:
        asyncio.run(dependency(request=_Request(), current_user=judge))
    assert (refused.value.status_code, refused.value.detail["code"]) == (403, "dictation_disabled")
    stored["value"] = True
    assert asyncio.run(dependency(request=_Request(), current_user=judge)) is judge


def test_a_role_without_dictation_use_still_gets_permission_denied_not_the_switch(app, routes, monkeypatch, audit_rows):
    _set_default(monkeypatch, False)
    ltm = DictationUser(
        db_user=User(id=uuid4(), email="l@example.test", azure_user_id="oid"), ctx=Context("IAC", "LegalTextManager")
    )
    sign_in_as(app, routes, {"dictation": ltm, "recording": ltm})
    try:
        refused = TestClient(app, raise_server_exceptions=False).get("/api/get-speech-token")
    finally:
        app.dependency_overrides.clear()
    assert refused.json()["detail"]["code"] == "permission_denied"


# --- GET /api/flags -------------------------------------------------------------------------------


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("who", ["no-role", "sysadmin-only", "judge"])
def test_flags_are_visible_to_any_signed_in_user_with_no_context_needed(app, routes, monkeypatch, enabled, who):
    _set_default(monkeypatch, enabled)
    user = DictationUser(
        db_user=User(id=uuid4(), email="x@example.test", azure_user_id="oid"),
        ctx=Context("IAC", "Judge") if who == "judge" else None,
        sysadmin=who == "sysadmin-only",
    )
    sign_in_as(app, [r for r in routes if r.path == "/api/flags"], {"dictation": user})
    try:
        response = TestClient(app, raise_server_exceptions=False).get("/api/flags")
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 200
    assert response.json() == {
        "dictation_enabled": enabled,
        "max_recording_seconds": 4 * 60 * 60,
        "multi_day_hearings": False,
        "transcript_announcements": False,
        "feedback_reports": False,
        "redesign": False,
        "redesign_shell": False,
        "redesign_front_door": False,
        "redesign_manage": False,
        "redesign_hearings": False,
        "redesign_today": False,
        "redesign_add_recording": False,
        "redesign_new_hearing": False,
        "hearing_records": False,
        "union_roles": False,
        "hearing_draft_routes": False,
        "transcript_export": False,
        "hearing_workspace": False,
        "decision_tab": False,
        "hearing_assistant": False,
        "live_translation": False,
        "templates_redesign": False,
        "template_versioning": False,
    }
    assert response.headers["cache-control"] == "no-store"


def test_flags_need_a_sign_in(app):
    assert TestClient(app, raise_server_exceptions=False).get("/api/flags").status_code == 401


def test_the_default_is_on_without_any_configuration(monkeypatch):
    _set_default(monkeypatch, None)
    assert settings_dictation.get_settings().DICTATION_ENABLED is True


def test_multi_day_hearings_is_off_by_default_and_follows_its_setting(monkeypatch):
    """DIAAT-428: adding a recording day to a hearing, deleting one day, and changing a day's date."""
    from transcribe_api.runtime import settings_dictation

    assert feature_flags.is_multi_day_hearings_enabled() is False
    monkeypatch.setenv("MULTI_DAY_HEARINGS", "true")
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()
    assert feature_flags.is_multi_day_hearings_enabled() is True
    assert feature_flags.MULTI_DAY_HEARINGS in feature_flags.FLAG_DESCRIPTIONS


# --- DIAAT-547: one redesign toggle ---------------------------------------------------------------------------------

PAGES = {
    "redesign_shell": feature_flags.is_redesign_shell_enabled,
    "redesign_front_door": feature_flags.is_redesign_front_door_enabled,
    "redesign_hearings": feature_flags.is_redesign_hearings_enabled,
    "redesign_today": feature_flags.is_redesign_today_enabled,
    "redesign_add_recording": feature_flags.is_redesign_add_recording_enabled,
    "redesign_new_hearing": feature_flags.is_redesign_new_hearing_enabled,
    "redesign_manage": feature_flags.is_redesign_manage_enabled,
    "hearing_workspace": feature_flags.is_hearing_workspace_enabled,
    "templates_redesign": feature_flags.is_templates_redesign_enabled,
}
SIGN_OFF = {
    "hearing_records": ("HEARING_RECORDS", feature_flags.is_hearing_records_enabled),
    "union_roles": ("UNION_ROLES", feature_flags.is_union_roles_enabled),
    "hearing_draft_routes": ("HEARING_DRAFT_ROUTES", feature_flags.is_hearing_draft_routes_enabled),
    "transcript_export": ("TRANSCRIPT_EXPORT", feature_flags.is_transcript_export_enabled),
    "decision_tab": ("DECISION_TAB", feature_flags.is_decision_tab_enabled),
    "template_versioning": ("TEMPLATE_VERSIONING", feature_flags.is_template_versioning_enabled),
}
FIFTEEN = [*PAGES, *SIGN_OFF]
OTHER_EIGHT = [
    "dictation_enabled",
    "async_upload_preparation",
    "long_recordings_enabled",
    "multi_day_hearings",
    "transcript_announcements",
    "feedback_reports",
    "hearing_assistant",
    "live_translation",
]


def _environment(monkeypatch, environment: str | None, *, agreed: bool | None = None) -> None:
    """Make the settings say ``ENVIRONMENT`` (None: never set), ``HEARING_RETENTION_AGREED`` and a clean cache."""
    if environment is None:
        monkeypatch.delenv("ENVIRONMENT", raising=False)
    else:
        monkeypatch.setenv("ENVIRONMENT", environment)
    if agreed is None:
        monkeypatch.delenv("HEARING_RETENTION_AGREED", raising=False)
    else:
        monkeypatch.setenv("HEARING_RETENTION_AGREED", "true" if agreed else "false")
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()


def _settings(monkeypatch, *on: str, redesign: bool | None = None) -> None:
    """Each sign-off flag named in ``on`` has its setting true, the others false; ``REDESIGN`` as given (None: unset)."""
    for name, (setting, _reader) in SIGN_OFF.items():
        monkeypatch.setenv(setting, "true" if name in on else "false")
    if redesign is None:
        monkeypatch.delenv("REDESIGN", raising=False)
    else:
        monkeypatch.setenv("REDESIGN", "true" if redesign else "false")
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()


@pytest.fixture
def clean_settings():
    """Leave the settings cache and the flag cache as they were found."""
    yield
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()


@pytest.fixture
def flag_rows(jurisdiction_db, monkeypatch, clean_settings):
    """Rows of the system_feature_flag table (SQLite), read by the real flag layer: ``set_row(name, value)``."""
    SQLModel.metadata.create_all(jurisdiction_db, tables=[SystemFeatureFlag.__table__])
    monkeypatch.setattr(feature_flags, "get_engine", lambda: jurisdiction_db)

    def set_row(name: str, value: bool) -> None:
        with Session(jurisdiction_db) as session:
            session.merge(SystemFeatureFlag(name=name, value=value, updated_at=datetime.now(UTC)))
            session.commit()
        feature_flags.invalidate_cache()

    return set_row


def _readings() -> dict[str, bool]:
    readers = {**PAGES, **{name: reader for name, (_s, reader) in SIGN_OFF.items()}}
    return {name: reader() for name, reader in readers.items()}


def test_the_sets_are_nine_pages_six_sign_offs_and_nine_settable_flags():
    assert set(feature_flags.REDESIGN_PAGES) == set(PAGES) and len(feature_flags.REDESIGN_PAGES) == 9
    assert set(feature_flags.SIGN_OFF_FLAGS) == set(SIGN_OFF) and len(feature_flags.SIGN_OFF_FLAGS) == 6
    assert {name: setting for name, (setting, _r) in SIGN_OFF.items()} == feature_flags.SIGN_OFF_SETTINGS
    assert list(feature_flags.FLAG_DEFAULTS) == [*OTHER_EIGHT, "redesign"]
    assert not set(FIFTEEN) & set(feature_flags.FLAG_DEFAULTS)
    assert not set(FIFTEEN) & set(feature_flags.FLAG_DESCRIPTIONS)
    assert set(feature_flags.FLAG_DESCRIPTIONS) == set(feature_flags.FLAG_DEFAULTS)


def test_flag_requires_is_the_one_real_dependency_of_the_listed_flags():
    assert feature_flags.FLAG_REQUIRES == {"long_recordings_enabled": ("async_upload_preparation",)}


def test_the_nine_have_no_setting_and_the_six_have_one_that_defaults_off():
    fields = settings_dictation.Settings.model_fields
    for name in PAGES:
        assert name.upper() not in fields, name
    for setting, _reader in SIGN_OFF.values():
        assert fields[setting].default is False
    assert fields["REDESIGN"].default is False


def test_the_redesign_description_is_plain_words_for_an_administrator():
    description = feature_flags.FLAG_DESCRIPTIONS["redesign"]
    assert description.count(".") <= 4
    assert "everyone gets the redesigned screens" in description.lower()
    assert "nothing saved is deleted" in description.lower()
    for internal in ("404", "403", "HTTP", "_enabled", "hearing_records", "FLAG_", "master", "group"):
        assert internal not in description, internal


def test_redesign_is_off_by_default_and_follows_its_setting(monkeypatch, clean_settings):
    _settings(monkeypatch, redesign=None)
    _environment(monkeypatch, "test")
    assert feature_flags.is_redesign_enabled() is False
    assert feature_flags.FLAG_DEFAULTS["redesign"] == "REDESIGN"
    _settings(monkeypatch, redesign=True)
    assert feature_flags.is_redesign_enabled() is True


@pytest.mark.real_jurisdictions
@pytest.mark.real_feature_flags
@pytest.mark.parametrize("stored", [None, False])
def test_with_redesign_off_all_fifteen_are_false_even_with_every_setting_true_and_every_row_true(
    flag_rows, monkeypatch, stored
):
    _environment(monkeypatch, "test", agreed=True)
    _settings(monkeypatch, *SIGN_OFF, redesign=False)
    for name in FIFTEEN:
        flag_rows(name, True)  # a stored row of one of them is ignored
    if stored is not None:
        flag_rows("redesign", stored)
    assert _readings() == dict.fromkeys(FIFTEEN, False)
    for name in FIFTEEN:
        assert feature_flags.flag_value(name) is False, name


@pytest.mark.real_jurisdictions
@pytest.mark.real_feature_flags
def test_with_redesign_on_the_nine_are_true_and_each_of_the_six_follows_its_setting(flag_rows, monkeypatch):
    _environment(monkeypatch, "test")
    _settings(monkeypatch, redesign=False)
    flag_rows("redesign", True)
    assert _readings() == {**dict.fromkeys(PAGES, True), **dict.fromkeys(SIGN_OFF, False)}
    for name, (setting, _reader) in SIGN_OFF.items():
        _settings(monkeypatch, name, redesign=False)
        flag_rows("redesign", True)
        expected = {**dict.fromkeys(PAGES, True), **dict.fromkeys(SIGN_OFF, False), name: True}
        assert _readings() == expected, f"{name} ({setting}) follows its setting and nothing else"
    _settings(monkeypatch, *SIGN_OFF, redesign=False)
    flag_rows("redesign", True)
    assert _readings() == dict.fromkeys(FIFTEEN, True)


@pytest.mark.real_jurisdictions
@pytest.mark.real_feature_flags
def test_the_redesign_setting_alone_turns_it_on_and_a_row_beats_it(flag_rows, monkeypatch):
    _environment(monkeypatch, "test")
    _settings(monkeypatch, "transcript_export", redesign=True)
    assert feature_flags.is_redesign_enabled() is True
    assert _readings() == {**dict.fromkeys(PAGES, True), **dict.fromkeys(SIGN_OFF, False), "transcript_export": True}
    flag_rows("redesign", False)
    assert _readings() == dict.fromkeys(FIFTEEN, False)


@pytest.mark.real_jurisdictions
@pytest.mark.real_feature_flags
def test_a_stored_row_of_one_of_the_fifteen_changes_nothing_either_way(flag_rows, monkeypatch):
    _environment(monkeypatch, "test")
    _settings(monkeypatch, "decision_tab", redesign=False)
    flag_rows("redesign", True)
    before = _readings()
    for name in FIFTEEN:
        flag_rows(name, name not in PAGES and name != "decision_tab")  # rows that disagree with the rule
    assert _readings() == before
    for name in FIFTEEN:
        flag_rows(name, name in PAGES or name == "decision_tab")  # rows that agree
    assert _readings() == before


@pytest.mark.real_jurisdictions
@pytest.mark.real_feature_flags
def test_turning_redesign_off_again_is_the_rollback_in_one_step(flag_rows, monkeypatch):
    _environment(monkeypatch, "test")
    _settings(monkeypatch, "hearing_records", "decision_tab", redesign=False)
    flag_rows("redesign", True)
    assert all(_readings()[n] for n in [*PAGES, "hearing_records", "decision_tab"])
    flag_rows("redesign", False)
    assert _readings() == dict.fromkeys(FIFTEEN, False)
    flag_rows("redesign", True)  # nothing was stored or lost: the same set comes back
    assert [n for n, v in _readings().items() if v] == [*PAGES, "hearing_records", "decision_tab"]


@pytest.mark.real_jurisdictions
@pytest.mark.real_feature_flags
@pytest.mark.parametrize("environment", ["aat", "preview", "local", "dev", "test", "AAT", " Dev "])
def test_hearing_records_works_in_a_known_non_production_environment_only_with_the_setting_and_redesign(
    flag_rows, monkeypatch, environment
):
    _environment(monkeypatch, environment)
    _settings(monkeypatch, redesign=False)
    flag_rows("redesign", True)
    assert feature_flags.is_hearing_records_enabled() is False  # redesign on, no setting
    _settings(monkeypatch, "hearing_records", redesign=False)
    flag_rows("redesign", True)
    assert feature_flags.is_hearing_records_enabled() is True
    flag_rows("redesign", False)
    assert feature_flags.is_hearing_records_enabled() is False  # the setting alone does nothing


@pytest.mark.real_jurisdictions
@pytest.mark.real_feature_flags
@pytest.mark.parametrize(
    "environment",
    ["prod", "production", "ithc", "perftest", "demo", "staging", "pre-prod", "aat2", "a-made-up-name", "", None],
)
def test_hearing_records_does_nothing_in_production_or_any_other_name_the_d38_guard_is_unchanged(
    flag_rows, monkeypatch, environment
):
    """D38: an allow-list. Anything not listed counts as production, including names nobody thought of and none at all."""
    _environment(monkeypatch, environment)
    _settings(monkeypatch, "hearing_records", redesign=False)
    flag_rows("redesign", True)
    assert feature_flags.flag_value("hearing_records") is True  # the setting and the redesign are on ...
    assert feature_flags.is_hearing_records_enabled() is False  # ... and the guard keeps it off


@pytest.mark.real_jurisdictions
@pytest.mark.real_feature_flags
@pytest.mark.parametrize("environment", ["prod", "production", "ithc", "perftest", "demo", "a-made-up-name", None])
def test_hearing_records_works_anywhere_once_the_retention_rule_is_agreed_but_still_needs_redesign(
    flag_rows, monkeypatch, environment
):
    _environment(monkeypatch, environment, agreed=True)
    _settings(monkeypatch, "hearing_records", redesign=False)
    flag_rows("redesign", False)
    assert feature_flags.is_hearing_records_enabled() is False
    flag_rows("redesign", True)
    assert feature_flags.is_hearing_records_enabled() is True
    _settings(monkeypatch, redesign=False)  # agreement alone switches nothing on
    assert feature_flags.is_hearing_records_enabled() is False


def test_the_non_production_environments_are_the_five_the_spec_lists():
    assert feature_flags.NON_PRODUCTION_ENVIRONMENTS == {"local", "dev", "test", "preview", "aat"}
    assert settings_dictation.Settings.model_fields["HEARING_RETENTION_AGREED"].default is False


@pytest.mark.real_jurisdictions
@pytest.mark.real_feature_flags
def test_the_older_flags_are_not_touched_by_redesign(flag_rows, monkeypatch):
    _environment(monkeypatch, "test")
    readers = {
        "dictation_enabled": feature_flags.is_dictation_enabled,
        "async_upload_preparation": feature_flags.is_async_upload_preparation_enabled,
        "long_recordings_enabled": feature_flags.is_long_recordings_enabled,
        "multi_day_hearings": feature_flags.is_multi_day_hearings_enabled,
        "transcript_announcements": feature_flags.is_transcript_announcements_enabled,
        "feedback_reports": feature_flags.is_feedback_reports_enabled,
    }
    _settings(monkeypatch, redesign=False)
    monkeypatch.setenv("DICTATION_ENABLED", "false")
    settings_dictation.get_settings.cache_clear()
    flag_rows("multi_day_hearings", True)
    flag_rows("redesign", False)
    off = {name: reader() for name, reader in readers.items()}
    flag_rows("redesign", True)
    assert {name: reader() for name, reader in readers.items()} == off
    assert off["multi_day_hearings"] is True and off["dictation_enabled"] is False


@pytest.mark.real_jurisdictions
@pytest.mark.real_feature_flags
def test_an_unreadable_database_keeps_the_last_known_redesign_and_never_turns_anything_on(flag_rows, monkeypatch):
    _environment(monkeypatch, "test")
    _settings(monkeypatch, "decision_tab", redesign=False)
    flag_rows("redesign", True)
    assert all(_readings()[n] for n in [*PAGES, "decision_tab"])

    def broken():
        raise RuntimeError("down")

    engine = feature_flags.get_engine()
    monkeypatch.setattr(feature_flags, "get_engine", broken)
    feature_flags.invalidate_cache()
    assert all(_readings()[n] for n in [*PAGES, "decision_tab"])  # the last value this process knew
    assert _readings()["hearing_records"] is False

    # a stored "off" stays off when the database cannot be read, even when the setting says on
    monkeypatch.setattr(feature_flags, "get_engine", lambda: engine)
    flag_rows("redesign", False)
    _settings(monkeypatch, "decision_tab", redesign=True)
    flag_rows("redesign", False)
    assert not any(_readings().values())
    monkeypatch.setattr(feature_flags, "get_engine", broken)
    feature_flags.invalidate_cache()
    assert not any(_readings().values())


@pytest.mark.real_feature_flags
@pytest.mark.parametrize("setting", [True, False])
def test_if_nothing_is_known_and_the_database_cannot_be_read_redesign_is_its_setting(
    monkeypatch, clean_settings, setting
):
    def broken():
        raise RuntimeError("down")

    monkeypatch.setattr(feature_flags, "get_engine", broken)
    monkeypatch.setattr(feature_flags, "_last_known", {})
    monkeypatch.setattr(
        feature_flags, "_stored_value", feature_flags._stored_value
    )  # the real reader, on a broken engine
    _settings(monkeypatch, "decision_tab", redesign=setting)
    expected = {**dict.fromkeys(PAGES, setting), **dict.fromkeys(SIGN_OFF, False), "decision_tab": setting}
    assert _readings() == expected


def test_an_unknown_flag_is_an_error_not_an_off_switch_and_the_fifteen_are_not_settable():
    with pytest.raises(feature_flags.UnknownFlagError):
        feature_flags.flag_value("not_a_flag")
    for name in FIFTEEN:
        with pytest.raises(feature_flags.UnknownFlagError):
            feature_flags.current_value(None, name)  # type: ignore[arg-type]
        with pytest.raises(feature_flags.UnknownFlagError):
            feature_flags.set_flag(None, name, True, updated_by=None)  # type: ignore[arg-type]


@pytest.mark.real_jurisdictions
@pytest.mark.real_feature_flags
@pytest.mark.parametrize("redesign", [False, True])
def test_get_flags_keeps_its_shape_with_effective_values(flag_rows, monkeypatch, app, routes, redesign):
    _environment(monkeypatch, "test")
    _settings(monkeypatch, "decision_tab", "transcript_export", redesign=False)
    flag_rows("redesign", redesign)
    for name in FIFTEEN:
        flag_rows(name, True)
    user = DictationUser(
        db_user=User(id=uuid4(), email="x@example.test", azure_user_id="oid"), ctx=Context("IAC", "Judge")
    )
    sign_in_as(app, [r for r in routes if r.path == "/api/flags"], {"dictation": user})
    try:
        body = TestClient(app, raise_server_exceptions=False).get("/api/flags").json()
    finally:
        app.dependency_overrides.clear()
    assert body["redesign"] is redesign
    assert {name: body[name] for name in PAGES} == dict.fromkeys(PAGES, redesign)
    on = {"decision_tab", "transcript_export"} if redesign else set()
    assert {name: body[name] for name in SIGN_OFF} == {name: name in on for name in SIGN_OFF}
    assert set(body) == {
        "dictation_enabled",
        "max_recording_seconds",
        "multi_day_hearings",
        "transcript_announcements",
        "feedback_reports",
        "hearing_assistant",
        "live_translation",
        "redesign",
        *FIFTEEN,
    }

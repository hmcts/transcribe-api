"""Live translation in the API (DIAAT-573): the languages, starting a session and its ticket, through the real routes
with real tokens."""

from __future__ import annotations

from uuid import UUID

import pytest

from tests.unit import auth_fixtures as af
from tests.unit.admin_fixtures import JUDGE, LTM, make_world
from transcribe_api.domain.auth import translation_ticket
from transcribe_api.runtime import settings_dictation

pytestmark = pytest.mark.real_jurisdictions

ALBANIAN = {
    "code": "sq",
    "name": "Albanian",
    "nativeName": "Shqip",
    "speechLocale": "sq-AL",
    "textCode": "sq",
    "rtl": False,
    "speechInput": True,
}


@pytest.fixture
def world(jurisdiction_db, monkeypatch):
    yield make_world(jurisdiction_db, monkeypatch)
    af.unstub_entra()


@pytest.fixture
def judge(world):
    return world.person("Ivy Judge", ("IAC", JUDGE))


@pytest.fixture
def switched_on(monkeypatch):
    monkeypatch.setenv("LIVE_TRANSLATION", "true")
    settings_dictation.get_settings.cache_clear()
    yield
    settings_dictation.get_settings.cache_clear()


def test_a_judge_lists_the_five_languages_in_the_contracts_shape(world, judge, switched_on):
    response = judge.get("/api/translation/languages", role=JUDGE, jurisdiction="IAC")

    assert response.status_code == 200
    languages = response.json()["languages"]
    assert [language["code"] for language in languages] == ["sq", "ro", "pl", "ar", "ku"]
    assert languages[0] == ALBANIAN
    sorani = languages[-1]
    assert (sorani["speechLocale"], sorani["textCode"], sorani["rtl"], sorani["speechInput"]) == (
        None,
        "ku",
        True,
        False,
    )


def test_only_a_judge_may_list_them_or_start_a_session(world, switched_on):
    ltm = world.person("Lena Text", ("IAC", LTM))

    listed = ltm.get("/api/translation/languages", role=LTM, jurisdiction="IAC")
    started = ltm.post("/api/translation/sessions", role=LTM, jurisdiction="IAC", json={"language": "sq"})

    assert (listed.status_code, started.status_code) == (403, 403)
    assert started.json()["detail"]["code"] == "permission_denied"
    assert world.audit("translation.session_started") == []


def test_with_the_flag_off_no_session_starts_and_no_languages_are_listed(world, judge):
    response = judge.post("/api/translation/sessions", role=JUDGE, jurisdiction="IAC", json={"language": "sq"})
    listed = judge.get("/api/translation/languages", role=JUDGE, jurisdiction="IAC")

    assert (response.status_code, listed.status_code) == (403, 403)
    assert response.json()["detail"]["code"] == listed.json()["detail"]["code"] == "translation_disabled"
    assert world.audit("translation.session_started") == []


def test_a_judge_gets_a_ticket_for_the_language_and_the_start_is_audited(world, judge, switched_on):
    response = judge.post("/api/translation/sessions", role=JUDGE, jurisdiction="IAC", json={"language": "sq"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"sessionId", "ticket", "websocketPath", "language"}
    assert body["websocketPath"] == "/translation/ws"
    assert body["language"] == ALBANIAN
    assert response.headers["cache-control"] == "no-store"
    ticket = translation_ticket.verify(body["ticket"])
    assert (ticket.user_id, ticket.session_id, ticket.language.code) == (judge.user_id, UUID(body["sessionId"]), "sq")
    (row,) = world.audit("translation.session_started")
    assert row.outcome == "success"
    assert (row.user_id, row.object_type, row.object_id) == (
        str(judge.user_id),
        "translation_session",
        body["sessionId"],
    )
    assert row.detail == {"language": "sq"}


def test_an_unknown_language_is_a_422(world, judge, switched_on):
    response = judge.post("/api/translation/sessions", role=JUDGE, jurisdiction="IAC", json={"language": "xx"})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "language"]
    assert world.audit("translation.session_started") == []


def test_the_flags_tell_the_web_app_whether_live_translation_is_on(world, judge, switched_on):
    assert judge.get("/api/flags", role=JUDGE, jurisdiction="IAC").json()["live_translation"] is True

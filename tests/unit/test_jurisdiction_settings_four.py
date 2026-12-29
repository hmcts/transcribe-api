"""DIAAT-547, DIAAT-564 (D36): the four settings that replace the 16 screen-wording keys, as the API
holds them while both exist: the new keys (``case_reference``, ``dictation_stop_guidance``) beside the
old wording keys they replace (``records.column_title``, ``alerts.speech_lost_guidance``).

Dual-read (``resolved_settings``), mirror-write (``mirror_pairs``, on every save), a save from a page
or pod of the previous release that does not know the new keys, going back to a version from before
them, the go-live rule, and the history in words. Party names and Welsh are not stored (D11, D12).
Real lookups on SQLite.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from sqlmodel import Session, select

from tests.unit.jurisdiction_fixtures import add_jurisdiction, add_member, add_user, client_as
from transcribe_api import jurisdictions_admin as admin
from transcribe_api import setting_history
from transcribe_api.domain import jurisdictions
from transcribe_api.domain.assignments import add_assignment
from transcribe_api.domain.jurisdictions import (
    CaseReference,
    JurisdictionSettings,
    mirror_pairs,
    parse_settings,
    readiness_problems,
    resolved_settings,
)
from transcribe_api.domain.models_dictation import Jurisdiction

pytestmark = pytest.mark.real_jurisdictions

TITLE = "records.column_title"
GUIDANCE = "alerts.speech_lost_guidance"
READY_WORDING = {
    "home.intro": "Hello",
    "help.subtitle": "Help",
    "records.column_type": "Type",
    "autosave.record_name": "case record",
}


def _settings(wording=None, name="", example="", guidance="") -> JurisdictionSettings:
    return JurisdictionSettings(
        wording=wording or {}, case_reference={"name": name, "example": example}, dictation_stop_guidance=guidance
    )


@pytest.fixture
def session(jurisdiction_db):
    with Session(jurisdiction_db) as session:
        yield session


def _stored(session: Session, code: str = "ET") -> dict:
    session.expire_all()
    return session.exec(select(Jurisdiction).where(Jurisdiction.code == code)).one().settings


# The schema ------------------------------------------------------------------------------


def test_the_new_settings_have_the_agreed_names_and_limits():
    settings = JurisdictionSettings.model_validate(
        {
            "case_reference": {"name": "  Appeal number ", "example": "PA/01234/2026"},
            "dictation_stop_guidance": "Use the Tascam.",
        }
    )
    assert (settings.case_reference.name, settings.case_reference.example) == ("Appeal number", "PA/01234/2026")
    assert settings.dictation_stop_guidance == "Use the Tascam."
    JurisdictionSettings.model_validate({"case_reference": {"name": "x" * 40}, "dictation_stop_guidance": "y" * 500})
    for too_long in (
        {"case_reference": {"name": "x" * 41}},
        {"case_reference": {"example": "x" * 41}},
        {"dictation_stop_guidance": "y" * 501},
    ):
        with pytest.raises(ValueError, match="at most"):
            JurisdictionSettings.model_validate(too_long)


def test_party_names_and_welsh_are_not_settings_yet():
    """D11, D12: no storage until they work, so a body that sends them is refused, not kept."""
    assert set(JurisdictionSettings.model_fields) == {
        "wording",
        "features",
        "case_reference",
        "dictation_stop_guidance",
    }
    for hidden in ({"show_party_names": False}, {"welsh": {"enabled": True}}, {"case_reference": {"welsh": "x"}}):
        with pytest.raises(ValueError, match="Extra inputs"):
            JurisdictionSettings.model_validate(hidden)


def test_an_old_wording_key_stays_valid():
    """Nothing is renamed or removed in this release: the old keys are still the stored ones."""
    assert {TITLE, GUIDANCE} <= set(jurisdictions.WORDING_KEYS)
    JurisdictionSettings.model_validate({"wording": {TITLE: "Title", GUIDANCE: "Do this"}})


# Dual-read -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        # only the old keys
        (_settings({TITLE: "Hearing", GUIDANCE: "Restart"}), ("Hearing", "", "Restart")),
        # only the new keys
        (
            _settings(name="Appeal number", example="PA/1", guidance="Ask the clerk"),
            ("Appeal number", "PA/1", "Ask the clerk"),
        ),
        # both: the new one
        (_settings({TITLE: "Hearing", GUIDANCE: "Restart"}, "Claim", "C/1", "Ask"), ("Claim", "C/1", "Ask")),
        # a blank new one falls back to the old
        (_settings({TITLE: "Hearing"}, name="  ", guidance=""), ("Hearing", "", "")),
        # neither: blank (the web app has the neutral default)
        (_settings(), ("", "", "")),
    ],
)
def test_resolved_settings_read_the_new_key_else_the_old(settings, expected):
    resolved = resolved_settings(settings)
    assert (resolved.case_reference_name, resolved.case_reference_example, resolved.dictation_stop_guidance) == expected


def _current(jurisdiction_db, jurisdiction_app, monkeypatch, settings: dict) -> dict:
    from transcribe_api.api import routes_jurisdictions

    monkeypatch.setattr(routes_jurisdictions, "get_engine", lambda: jurisdiction_db)
    row = add_jurisdiction(jurisdiction_db, "ET", settings=settings)
    judge = add_user(jurisdiction_db)
    add_member(jurisdiction_db, judge, row)
    response = client_as(jurisdiction_app, jurisdiction_db, judge).get("/api/jurisdictions/current")
    assert response.status_code == 200
    return response.json()


def test_current_resolves_from_a_row_with_only_the_old_keys(jurisdiction_db, jurisdiction_app, monkeypatch):
    body = _current(
        jurisdiction_db, jurisdiction_app, monkeypatch, {"wording": {TITLE: "Hearing", GUIDANCE: "Restart"}}
    )
    assert body["settings"] == {
        "case_reference_name": "Hearing",
        "case_reference_example": "",
        "dictation_stop_guidance": "Restart",
    }
    assert body["wording"] == {TITLE: "Hearing", GUIDANCE: "Restart"}  # unchanged, for pages from before


def test_current_resolves_from_a_row_with_only_the_new_keys(jurisdiction_db, jurisdiction_app, monkeypatch):
    body = _current(
        jurisdiction_db,
        jurisdiction_app,
        monkeypatch,
        {
            "case_reference": {"name": "Appeal number", "example": "PA/01234/2026"},
            "dictation_stop_guidance": "Use the Tascam.",
        },
    )
    assert body["settings"] == {
        "case_reference_name": "Appeal number",
        "case_reference_example": "PA/01234/2026",
        "dictation_stop_guidance": "Use the Tascam.",
    }
    assert body["wording"] == {}


def test_current_prefers_the_new_keys_when_they_differ(jurisdiction_db, jurisdiction_app, monkeypatch):
    body = _current(
        jurisdiction_db,
        jurisdiction_app,
        monkeypatch,
        {"wording": {TITLE: "Title"}, "case_reference": {"name": "Appeal number"}},
    )
    assert body["settings"]["case_reference_name"] == "Appeal number"


def test_current_has_neutral_blanks_for_a_row_with_neither(jurisdiction_db, jurisdiction_app, monkeypatch):
    body = _current(jurisdiction_db, jurisdiction_app, monkeypatch, {})
    assert body["settings"] == {"case_reference_name": "", "case_reference_example": "", "dictation_stop_guidance": ""}


# A pod of the previous release reads leniently, and loses nothing it knows ---------------


def test_a_row_with_the_new_keys_still_reads_as_before_for_a_pod_that_does_not_know_them():
    """The previous release's parse_settings keeps ``wording`` and ``features`` and ignores any other
    top-level key: modelled here by what it reads from a row that has the new keys."""
    row = {
        "wording": {TITLE: "Hearing"},
        "features": {"hearing_recordings": True},
        "case_reference": {"name": "Appeal number", "example": "PA/1"},
        "dictation_stop_guidance": "Ask the clerk",
        "something_a_later_release_adds": {"x": 1},
    }
    parsed = parse_settings(row, "ET")
    assert parsed.wording == {TITLE: "Hearing"}
    assert parsed.features.hearing_recordings is True
    # ...and this release keeps the new ones.
    assert (parsed.case_reference.name, parsed.case_reference.example) == ("Appeal number", "PA/1")
    assert parsed.dictation_stop_guidance == "Ask the clerk"


def test_a_new_key_of_the_wrong_type_is_dropped_not_an_error(caplog):
    parsed = parse_settings(
        {"wording": {TITLE: "Hearing"}, "case_reference": "Appeal", "dictation_stop_guidance": 5}, "BAD1"
    )
    assert parsed.wording == {TITLE: "Hearing"}
    assert (parsed.case_reference.name, parsed.dictation_stop_guidance) == ("", "")
    assert "BAD1" in caplog.text
    assert resolved_settings(parsed).case_reference_name == "Hearing"


# Mirror-write ----------------------------------------------------------------------------


def test_only_the_old_key_changed_is_copied_to_the_new():
    stored = _settings({TITLE: "Title", GUIDANCE: "Old"}, name="Title", guidance="Old")
    incoming = _settings({TITLE: "Hearing", GUIDANCE: "Restart"}, name="Title", guidance="Old")
    mirrored = mirror_pairs(stored, incoming)
    assert (mirrored.case_reference.name, mirrored.dictation_stop_guidance) == ("Hearing", "Restart")
    assert mirrored.wording == {TITLE: "Hearing", GUIDANCE: "Restart"}


def test_only_the_new_key_changed_is_copied_to_the_old():
    stored = _settings({TITLE: "Title"}, name="Title", example="x")
    incoming = _settings({TITLE: "Title"}, name="Appeal number", example="PA/1", guidance="Ask the clerk")
    mirrored = mirror_pairs(stored, incoming)
    assert mirrored.wording == {TITLE: "Appeal number", GUIDANCE: "Ask the clerk"}
    assert mirrored.case_reference.example == "PA/1"


def test_when_both_changed_the_new_wins_and_the_old_is_rewritten():
    stored = _settings({TITLE: "Title"}, name="Title")
    incoming = _settings({TITLE: "From the old editor"}, name="From the new editor")
    mirrored = mirror_pairs(stored, incoming)
    assert mirrored.case_reference.name == "From the new editor"
    assert mirrored.wording[TITLE] == "From the new editor"


def test_a_save_that_changes_neither_leaves_both_as_stored():
    """Even where they had drifted apart (a row written by hand): nobody's save made them differ."""
    stored = _settings({TITLE: "Old name"}, name="New name")
    mirrored = mirror_pairs(stored, _settings({TITLE: "Old name"}, name="New name"))
    assert (mirrored.case_reference.name, mirrored.wording) == ("New name", {TITLE: "Old name"})
    # and a row that has only the old keys does not grow new ones from a save that did not touch them
    only_old = _settings({TITLE: "Hearing"})
    assert mirror_pairs(only_old, only_old).case_reference.name == ""


def test_a_blank_new_value_clears_the_mirrored_old_key():
    stored = _settings({TITLE: "Hearing", GUIDANCE: "Restart"}, name="Hearing", guidance="Restart")
    mirrored = mirror_pairs(stored, _settings({TITLE: "Hearing", GUIDANCE: "Restart"}, name="", guidance="  "))
    assert mirrored.wording == {}
    assert resolved_settings(mirrored).case_reference_name == ""  # the neutral default shows


def test_a_blank_old_value_clears_the_new_one():
    stored = _settings({TITLE: "Hearing"}, name="Hearing")
    mirrored = mirror_pairs(stored, _settings({}, name="Hearing"))
    assert (mirrored.case_reference.name, mirrored.wording) == ("", {})


def test_an_old_value_too_long_for_the_new_setting_leaves_the_old_as_the_source():
    stored = _settings({TITLE: "Title"}, name="Title")
    long_title = "A title that the old editor allowed, which is more than forty characters long"
    mirrored = mirror_pairs(stored, _settings({TITLE: long_title}, name="Title"))
    assert mirrored.case_reference.name == ""
    assert resolved_settings(mirrored).case_reference_name == long_title


def test_the_mirror_never_touches_the_other_keys():
    stored = _settings({"home.intro": "Hello"})
    mirrored = mirror_pairs(stored, _settings({"home.intro": "Hi", "help.subtitle": "Help"}, name="Appeal number"))
    assert mirrored.wording == {"home.intro": "Hi", "help.subtitle": "Help", TITLE: "Appeal number"}


# Mirror-write through the saves ----------------------------------------------------------


def test_put_jurisdiction_mirrors_a_new_key_to_the_old(session):
    admin.put_jurisdiction(
        session,
        "ET",
        "Employment Tribunal",
        {
            "case_reference": {"name": "Claim number", "example": "6000123/2026"},
            "dictation_stop_guidance": "Ask the clerk",
        },
    )
    stored = _stored(session)
    assert stored["wording"] == {TITLE: "Claim number", GUIDANCE: "Ask the clerk"}
    assert stored["case_reference"] == {"name": "Claim number", "example": "6000123/2026"}
    assert stored["dictation_stop_guidance"] == "Ask the clerk"


def test_put_jurisdiction_mirrors_an_old_key_to_the_new(session):
    admin.put_jurisdiction(session, "ET", "Employment Tribunal", {"wording": {TITLE: "Hearing", GUIDANCE: "Restart"}})
    stored = _stored(session)
    assert stored["case_reference"] == {"name": "Hearing"}
    assert stored["dictation_stop_guidance"] == "Restart"
    assert stored["wording"] == {TITLE: "Hearing", GUIDANCE: "Restart"}


def test_put_jurisdiction_new_wins_when_both_change(session):
    admin.put_jurisdiction(session, "ET", "ET", {"wording": {TITLE: "Title"}})
    admin.put_jurisdiction(
        session, "ET", "ET", {"wording": {TITLE: "Old editor"}, "case_reference": {"name": "New editor"}}
    )
    stored = _stored(session)
    assert stored["case_reference"]["name"] == "New editor"
    assert stored["wording"][TITLE] == "New editor"


def test_put_jurisdiction_stores_nothing_for_blank_new_settings(session):
    """A row that never had them and one that cleared them read the same, and the history shows no noise."""
    admin.put_jurisdiction(
        session,
        "ET",
        "ET",
        {"wording": {"home.intro": "Hi"}, "case_reference": {"name": "", "example": ""}, "dictation_stop_guidance": ""},
    )
    assert _stored(session) == {"wording": {"home.intro": "Hi"}, "features": {"hearing_recordings": False}}


def test_a_save_from_a_page_from_before_keeps_the_stored_new_settings(session):
    """5a(a): the previous release's page sends only wording and features."""
    admin.put_jurisdiction(
        session,
        "ET",
        "ET",
        {"case_reference": {"name": "Appeal number", "example": "PA/1"}, "dictation_stop_guidance": "Ask the clerk"},
    )
    admin.put_jurisdiction(
        session,
        "ET",
        "ET",
        {"wording": {TITLE: "Appeal number", GUIDANCE: "Ask the clerk", "home.intro": "Hello"}, "features": {}},
    )
    stored = _stored(session)
    assert stored["case_reference"] == {"name": "Appeal number", "example": "PA/1"}
    assert stored["dictation_stop_guidance"] == "Ask the clerk"
    assert stored["wording"]["home.intro"] == "Hello"


def test_saving_the_same_new_settings_twice_keeps_them(session):
    """A body that sends a new setting and no wording says nothing about the old key: it is not a deletion of it."""
    body = {
        "case_reference": {"name": "Claim number", "example": "6000123/2026"},
        "dictation_stop_guidance": "Ask the clerk",
    }
    admin.put_jurisdiction(session, "ET", "ET", body)
    admin.put_jurisdiction(session, "ET", "ET", body)
    stored = _stored(session)
    assert stored["case_reference"] == {"name": "Claim number", "example": "6000123/2026"}
    assert stored["dictation_stop_guidance"] == "Ask the clerk"
    assert stored["wording"] == {TITLE: "Claim number", GUIDANCE: "Ask the clerk"}


def test_a_body_that_sends_a_new_setting_and_other_wording_keeps_the_old_key_it_leaves_out(session):
    body = {
        "wording": {"home.intro": "Hello"},
        "case_reference": {"name": "Claim number"},
        "dictation_stop_guidance": "Ask the clerk",
    }
    admin.put_jurisdiction(session, "ET", "ET", body)
    admin.put_jurisdiction(session, "ET", "ET", body)
    stored = _stored(session)
    assert (stored["case_reference"], stored["dictation_stop_guidance"]) == (
        {"name": "Claim number"},
        "Ask the clerk",
    )
    assert stored["wording"] == {"home.intro": "Hello", TITLE: "Claim number", GUIDANCE: "Ask the clerk"}


def test_a_new_setting_sent_blank_with_its_old_key_left_out_clears_both(session):
    """What the web editor sends for a cleared setting: the old key is left out beside the blank."""
    admin.put_jurisdiction(session, "ET", "ET", {})
    row = session.exec(select(Jurisdiction)).one()  # as a row the old release's pods wrote: only the old keys
    row.settings = {"wording": {TITLE: "Hearing", GUIDANCE: "Restart"}, "features": {"hearing_recordings": False}}
    session.add(row)
    session.commit()
    admin.put_jurisdiction(
        session,
        "ET",
        "ET",
        {"wording": {}, "case_reference": {"name": "", "example": ""}, "dictation_stop_guidance": ""},
    )
    stored = _stored(session)
    assert stored["wording"] == {}
    assert "case_reference" not in stored and "dictation_stop_guidance" not in stored


def test_an_old_key_sent_blank_beside_an_unchanged_new_setting_still_clears_it(session):
    admin.put_jurisdiction(session, "ET", "ET", {"case_reference": {"name": "Claim number"}})
    admin.put_jurisdiction(session, "ET", "ET", {"wording": {TITLE: ""}, "case_reference": {"name": "Claim number"}})
    stored = _stored(session)
    assert "case_reference" not in stored
    assert TITLE not in stored["wording"]


def test_a_page_from_before_that_changes_the_old_key_moves_the_new_one_too(session):
    admin.put_jurisdiction(session, "ET", "ET", {"case_reference": {"name": "Appeal number", "example": "PA/1"}})
    admin.put_jurisdiction(session, "ET", "ET", {"wording": {TITLE: "Claim number"}})
    stored = _stored(session)
    assert stored["case_reference"] == {"name": "Claim number", "example": "PA/1"}


def test_only_an_explicit_blank_clears_a_new_setting(session):
    admin.put_jurisdiction(
        session,
        "ET",
        "ET",
        {"case_reference": {"name": "Appeal number", "example": "PA/1"}, "dictation_stop_guidance": "Ask"},
    )
    # the example sent blank (a key present) clears it; the name, not sent, stays
    admin.put_jurisdiction(
        session, "ET", "ET", {"wording": {TITLE: "Appeal number", GUIDANCE: "Ask"}, "case_reference": {"example": ""}}
    )
    stored = _stored(session)
    assert stored["case_reference"] == {"name": "Appeal number"}
    assert stored["dictation_stop_guidance"] == "Ask"
    # the guidance sent blank clears it, and its old key with it
    admin.put_jurisdiction(
        session, "ET", "ET", {"wording": {TITLE: "Appeal number", GUIDANCE: "Ask"}, "dictation_stop_guidance": ""}
    )
    stored = _stored(session)
    assert "dictation_stop_guidance" not in stored and GUIDANCE not in stored["wording"]


def test_set_wording_mirrors_to_the_new_settings_and_keeps_the_rest(session):
    admin.put_jurisdiction(session, "ET", "ET", {"case_reference": {"name": "Appeal number", "example": "PA/1"}})
    saved = admin.set_wording(session, "ET", {TITLE: "Claim number", GUIDANCE: " Restart ", "home.intro": "Hi"})
    stored = _stored(session)
    assert saved.wording == {TITLE: "Claim number", GUIDANCE: "Restart", "home.intro": "Hi"}
    assert stored["case_reference"] == {"name": "Claim number", "example": "PA/1"}
    assert stored["dictation_stop_guidance"] == "Restart"


def test_set_wording_that_leaves_the_pair_alone_keeps_the_new_setting(session):
    """The new editor's wording save sends the old keys back unchanged."""
    admin.put_jurisdiction(session, "ET", "ET", {"case_reference": {"name": "Appeal number"}})
    admin.set_wording(session, "ET", {TITLE: "Appeal number", "home.intro": "Hi"})
    assert _stored(session)["case_reference"] == {"name": "Appeal number"}


def test_set_wording_with_the_pair_removed_clears_the_new_setting(session):
    admin.put_jurisdiction(session, "ET", "ET", {"case_reference": {"name": "Appeal number", "example": "PA/1"}})
    admin.set_wording(session, "ET", {"home.intro": "Hi"})
    stored = _stored(session)
    assert stored["case_reference"] == {"example": "PA/1"}
    assert TITLE not in stored["wording"]


def test_set_wording_keeps_settings_this_release_does_not_know(session):
    admin.put_jurisdiction(session, "ET", "ET", {})
    row = session.exec(select(Jurisdiction).where(Jurisdiction.code == "ET")).one()
    row.settings = {**row.settings, "from_a_later_release": {"x": 1}}
    session.add(row)
    session.commit()
    admin.set_wording(session, "ET", {TITLE: "Appeal number"})
    assert _stored(session)["from_a_later_release"] == {"x": 1}


# Going back to a version from before the new settings ------------------------------------


def test_going_back_to_a_version_from_before_the_new_settings_leaves_the_old_keys_as_the_source(session):
    """5a(c): the snapshot has no new keys; they are not invented, and the old ones are read."""
    add_jurisdiction(
        session.get_bind(), "ET", settings={"wording": {TITLE: "Hearing", GUIDANCE: "Restart"}}, stage="draft"
    )
    version = admin.version(session.exec(select(Jurisdiction)).one())
    admin.put_jurisdiction(
        session,
        "ET",
        "ET name",
        {"case_reference": {"name": "Appeal number", "example": "PA/1"}},
        expected_version=version,
    )
    assert _stored(session)["case_reference"]["name"] == "Appeal number"
    assert _stored(session)["wording"][TITLE] == "Appeal number"
    # version 1 is the row as the first save found it (history catch-up): only the old keys
    row = session.exec(select(Jurisdiction)).one()
    restored = admin.restore_jurisdiction(session, "ET", 1, expected_version=admin.version(row))
    assert restored.settings["wording"] == {TITLE: "Hearing", GUIDANCE: "Restart"}
    assert "case_reference" not in restored.settings
    assert "dictation_stop_guidance" not in restored.settings
    assert resolved_settings(parse_settings(restored.settings, "ET")).case_reference_name == "Hearing"


def test_going_back_to_a_version_whose_new_setting_disagrees_with_its_old_key_makes_the_new_win(session):
    add_jurisdiction(
        session.get_bind(),
        "ET",
        settings={"wording": {TITLE: "Title"}, "case_reference": {"name": "Appeal number"}},
        stage="draft",
    )
    version = admin.version(session.exec(select(Jurisdiction)).one())
    admin.put_jurisdiction(
        session, "ET", "ET name", {"case_reference": {"name": "Claim number"}}, expected_version=version
    )
    row = session.exec(select(Jurisdiction)).one()
    restored = admin.restore_jurisdiction(session, "ET", 1, expected_version=admin.version(row))
    assert restored.settings["case_reference"] == {"name": "Appeal number"}
    assert restored.settings["wording"][TITLE] == "Appeal number"


# The go-live rule ------------------------------------------------------------------------


def test_the_resolved_case_reference_name_is_required_to_leave_draft():
    ready = _settings(READY_WORDING | {TITLE: "Hearing"})
    assert readiness_problems(ready, admin_count=1) == []
    # the case reference name is one requirement: the new setting meets it without the old key, and
    # the old key is not named in the wording line on top of it (the other required keys stay required)
    assert readiness_problems(_settings(READY_WORDING, name="Appeal number"), admin_count=1) == []
    blank = readiness_problems(_settings(READY_WORDING), admin_count=0)
    assert blank == ["Add what a case reference is called.", "Assign at least one jurisdiction admin."]


def test_one_gap_gives_one_message_and_readiness_does_not_read_the_flags():
    # Nothing set: the case reference name is blank in both its places, and the old key
    # (records.column_title) is also a required wording key. The wording line must not name it too.
    # No flag is read here (flags off, as in a plain unit test): readiness is the same either way.
    assert readiness_problems(_settings(), admin_count=0) == [
        (
            "Add the screen wording for: Introduction under the welcome heading; Subtitle of the help page; "
            "Type column of the documents list, and its filter; What dictation is saved to, e.g. 'case record'."
        ),
        "Add what a case reference is called.",
        "Assign at least one jurisdiction admin.",
    ]


def test_the_case_reference_name_may_come_from_the_new_setting_or_the_old_key():
    only_old = _settings(READY_WORDING | {TITLE: "Hearing"})
    only_new = mirror_pairs(_settings(), _settings(READY_WORDING, name="Appeal number"))  # as a save would store it
    for settings in (only_old, only_new):
        assert "Add what a case reference is called." not in readiness_problems(settings, admin_count=1)
        assert readiness_problems(settings, admin_count=1) == []


def test_leaving_draft_without_a_case_reference_name_is_refused_naming_it(session):
    wording = {**READY_WORDING}
    admin.put_jurisdiction(session, "ET", "ET", {"wording": wording})
    row = session.exec(select(Jurisdiction)).one()
    add_assignment(session, role="JurisdictionAdministrator", jurisdiction_id=row.id, email="lead@example.test")
    session.commit()

    with pytest.raises(admin.NotReadyError) as refused:
        admin.put_jurisdiction(session, "ET", "ET", {"wording": wording}, stage="test")
    assert "Add what a case reference is called." in refused.value.problems
    assert "Add what a case reference is called." in str(refused.value)
    assert session.exec(select(Jurisdiction)).one().stage == "draft"  # nothing was saved

    admin.put_jurisdiction(
        session, "ET", "ET", {"wording": wording, "case_reference": {"name": "Claim number"}}, stage="test"
    )
    assert session.exec(select(Jurisdiction)).one().stage == "test"


def test_a_jurisdiction_already_live_is_never_forced_out_for_a_blank_name(session):
    add_jurisdiction(session.get_bind(), "OLD", settings={}, stage="live")
    admin.put_jurisdiction(session, "OLD", "Old", {}, stage="live")
    assert _stored(session, "OLD")["wording"] == {}


def test_the_list_says_the_case_reference_name_is_missing(session):
    admin.put_jurisdiction(session, "ET", "ET", {})
    [record] = admin.jurisdictions_overview(session)
    assert "Add what a case reference is called." in record["problems"]
    assert record["resolved_settings"] == {
        "case_reference_name": "",
        "case_reference_example": "",
        "dictation_stop_guidance": "",
    }


# History in words ------------------------------------------------------------------------


def test_the_history_names_the_new_settings_in_words(session):
    admin.put_jurisdiction(session, "ET", "ET", {"case_reference": {"name": "Title"}})
    admin.put_jurisdiction(
        session,
        "ET",
        "ET",
        {
            "case_reference": {"name": "Appeal number", "example": "PA/01234/2026"},
            "dictation_stop_guidance": "Ask the clerk",
        },
    )
    row = session.exec(select(Jurisdiction)).one()
    newest = setting_history.history(session, row)[0]
    by_setting = {c["setting"]: c for c in newest["changes"]}
    name = by_setting["settings.case_reference.name"]
    assert name["label"] == "Case reference name"
    assert name["summary"] == "Case reference name: was “Title”, now “Appeal number”"
    assert by_setting["settings.case_reference.example"]["summary"] == (
        "Example case reference: was none, now “PA/01234/2026”"
    )
    assert by_setting["settings.dictation_stop_guidance"]["label"] == "What to do if dictation stops"
    # the old keys keep the phrase the admin area has for them: no label of ours
    assert "label" not in by_setting["settings.wording." + TITLE]


def test_the_history_api_carries_the_words(jurisdiction_db, monkeypatch):
    from transcribe_api.api import routes_dictation_privileged

    monkeypatch.setattr(routes_dictation_privileged, "get_engine", lambda: jurisdiction_db)
    app = FastAPI()
    app.include_router(routes_dictation_privileged.router, prefix="/api")
    jsuper = add_user(jurisdiction_db, roles=("JurisdictionSuperAdministrator",))
    with Session(jurisdiction_db) as session:
        add_assignment(session, role="JurisdictionSuperAdministrator", jurisdiction_id=None, user_id=jsuper.id)
        session.commit()
    client = client_as(app, jurisdiction_db, jsuper)

    body = {"name": "ET", "settings": {"case_reference": {"name": "Appeal number"}}}
    created = client.put("/api/admin/jurisdictions/ET", json=body)
    assert created.status_code == 200, created.json()
    assert created.json()["resolved_settings"]["case_reference_name"] == "Appeal number"
    assert created.json()["settings"]["wording"][TITLE] == "Appeal number"  # mirrored for the old editor
    edited = client.put(
        "/api/admin/jurisdictions/ET",
        json={**body, "settings": {"case_reference": {"name": "Claim number"}}, "version": created.json()["version"]},
    )
    assert edited.status_code == 200, edited.json()

    versions = client.get("/api/admin/jurisdictions/ET/history").json()["versions"]
    summaries = [c["summary"] for c in versions[0]["changes"] if "summary" in c]
    # a change to any other setting reads as it always did: no label of ours
    assert {"setting": "settings.wording.records.column_title", "before": "Appeal number", "after": "Claim number"} in (
        versions[0]["changes"]
    )
    assert summaries == ["Case reference name: was “Appeal number”, now “Claim number”"]


def test_unrelated_settings_have_no_words_of_ours():
    [change] = setting_history.changes("jurisdiction", {"name": "A"}, {"name": "B"})
    assert change == {"setting": "name", "before": "A", "after": "B"}


def test_the_audit_says_which_new_settings_are_set_never_their_text(jurisdiction_db, monkeypatch):
    from transcribe_api.api import routes_dictation_privileged
    from transcribe_api.domain.models_dictation import AuditLog

    monkeypatch.setattr(routes_dictation_privileged, "get_engine", lambda: jurisdiction_db)
    app = FastAPI()
    app.include_router(routes_dictation_privileged.router, prefix="/api")
    jsuper = add_user(jurisdiction_db, roles=("JurisdictionSuperAdministrator",))
    with Session(jurisdiction_db) as session:
        add_assignment(session, role="JurisdictionSuperAdministrator", jurisdiction_id=None, user_id=jsuper.id)
        session.commit()
    client = client_as(app, jurisdiction_db, jsuper)
    put = client.put(
        "/api/admin/jurisdictions/ET",
        json={
            "name": "ET",
            "settings": {"case_reference": {"name": "Secret-ish name"}, "dictation_stop_guidance": "Do x"},
        },
    )
    assert put.status_code == 200
    with Session(jurisdiction_db) as session:
        [audit] = session.exec(select(AuditLog).where(AuditLog.event_type == "jurisdiction.edit")).all()
    assert "Secret-ish name" not in str(audit.detail) and "Do x" not in str(audit.detail)
    assert audit.detail["settings_set"] == ["case_reference", "dictation_stop_guidance"]


def test_case_reference_is_a_model_with_the_two_fields():
    assert set(CaseReference.model_fields) == {"name", "example"}

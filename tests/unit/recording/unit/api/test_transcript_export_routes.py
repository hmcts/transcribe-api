"""DIAAT-561 backend, D8: GET /api/v1/hearings/{id}/transcript-export, through the real recording routes on SQLite.

The route is behind the ``transcript_export`` flag, answers 404 for another judge's or jurisdiction's hearing, builds
the file one day at a time in a worker thread, and writes one ``transcript.export`` audit row when the body has been
sent. Every transcript is made up.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import pytest
from docx import Document
from fastapi.testclient import TestClient
from sqlmodel import Session

from tests.unit.jurisdiction_fixtures import IAC_JURISDICTION_ID
from tests.unit.recording.blob_stores import install_memory_blob_storage
from tests.unit.recording.unit.api.test_hearing_routes import OTHER_JURISDICTION, OTHER_USER, _day, _hearing
from tests.unit.recording.unit.async_upload_helpers import USER_ID, new_engine
from tests.unit.recording.unit.audio.announcement_helpers import CLERK, JUDGE, azure_phrase, stored, waiting_room
from transcribe_api.api import routes_recording
from transcribe_api.api.app import create_app
from transcribe_api.documents import transcript_export
from transcribe_api.domain import feature_flags
from transcribe_api.domain.auth import authorisation
from transcribe_api.domain.auth.app_token import Context
from transcribe_api.domain.auth.auth_models_recording import AuthenticatedUser
from transcribe_api.domain.auth.dependencies_recording import get_active_jurisdiction, get_current_user
from transcribe_api.domain.jurisdictions import (
    ActiveJurisdiction,
    JurisdictionFeatures,
    JurisdictionSettings,
    Membership,
)
from transcribe_api.domain.models_recording import JobStatus, User
from transcribe_api.runtime.db_recording import get_session

REFERENCE = "PA/12345/2026"
DOCX = transcript_export.DOCX_MEDIA_TYPE
NOT_OFFICIAL = "Generated automatically. This is not the official record."
EXPLANATION = "Passages marked [to check] had low recognition confidence and have not been checked."
SPOKEN = "the appellant said something confidential"


@pytest.fixture
def engine(tmp_path):
    engine = new_engine(tmp_path / "export.db")
    yield engine
    engine.dispose()


@pytest.fixture
def announcements_on():
    """The announcements flag the route reads (a mutable cell: a test sets it to False)."""
    return {"on": True}


@pytest.fixture
def client(engine, monkeypatch, announcements_on):
    install_memory_blob_storage(monkeypatch)
    monkeypatch.setattr(feature_flags, "is_transcript_export_enabled", lambda: True)
    app = create_app()
    user = AuthenticatedUser(
        db_user=User(id=USER_ID, azure_user_id="oid", email="judge@example.test", role="Judge", name="Ivy Judge"),
        ctx=Context("IAC", "Judge"),
    )
    app.dependency_overrides[get_current_user] = lambda: user

    def session():
        with Session(engine) as s:
            yield s

    app.dependency_overrides[get_session] = session
    app.dependency_overrides[routes_recording._announcements_on] = lambda: announcements_on["on"]
    return TestClient(app, raise_server_exceptions=False)


def _passage(text: str, *, start: float = 5.0, speaker: str = "Judge", confidence: float = 0.9, **fields) -> dict:
    return {
        "id": f"seg_{uuid4().hex}",
        "speaker": speaker,
        "text": text,
        "start_time": start,
        "end_time": start + 2,
        "confidence": confidence,
        **fields,
    }


def _export(client, hearing_id, **query):
    return client.get(f"/api/v1/hearings/{hearing_id}/transcript-export", params=query)


def _paragraphs(response) -> list[str]:
    assert response.status_code == 200, response.text
    return [p.text for p in Document(BytesIO(response.content)).paragraphs]


def _lines(response) -> list[str]:
    assert response.status_code == 200, response.text
    return response.text.split("\n")


def _rows(audit_capture) -> list[dict]:
    return [row for row in audit_capture.rows if row["action"] == "transcript.export"]


def _hearing_with_day(engine, entries=None, *, reference: str | None = REFERENCE, **day_fields):
    hearing_id = _hearing(engine, **({"case_reference": reference} if reference else {}))
    day = _day(
        engine,
        hearing_id,
        day=day_fields.pop("day", date(2026, 11, 2)),
        **({"dialogue_entries": entries} if entries is not None else {}),
        **day_fields,
    )
    return hearing_id, day


# The file -------------------------------------------------------------------------------------------------


def test_a_hearing_is_exported_as_a_word_file_named_for_its_reference(client, engine, audit_capture):
    hearing_id, day = _hearing_with_day(
        engine, [_passage("Good morning.", start=5.0), _passage("Thank you.", start=3725.0, speaker="Clerk")]
    )

    response = _export(client, hearing_id)

    assert response.status_code == 200
    assert response.headers["content-type"] == DOCX
    assert response.headers["content-disposition"] == (
        "attachment; filename=\"PA-12345-2026 transcript.docx\"; filename*=UTF-8''PA-12345-2026%20transcript.docx"
    )
    assert response.headers["content-length"] == str(len(response.content))
    assert response.headers["cache-control"] == "no-store"
    document = Document(BytesIO(response.content))
    assert [(p.text, p.style.name) for p in document.paragraphs] == [
        ("Transcript", "Title"),
        (f"Hearing reference: {REFERENCE}", "Normal"),
        ("Hearing date: 2 November 2026", "Normal"),
        ("[0:00:05] Judge: Good morning.", "Normal"),
        ("[1:02:05] Clerk: Thank you.", "Normal"),
        (NOT_OFFICIAL, "Normal"),
    ]
    (row,) = _rows(audit_capture)
    assert (row["outcome"], row["object_type"], row["object_id"]) == ("success", "hearing", hearing_id)
    assert row["detail"] == {"format": "docx", "scope": "all", "days": [str(day.id)]}


def test_the_text_file_has_the_same_content(client, engine, audit_capture):
    hearing_id, day = _hearing_with_day(engine, [_passage("Good morning."), _passage("Thank you.", speaker="Clerk")])

    response = _export(client, hearing_id, format="txt")

    assert response.headers["content-type"] == "text/plain; charset=utf-8"
    assert response.headers["content-disposition"].startswith('attachment; filename="PA-12345-2026 transcript.txt"')
    assert _lines(response) == [
        "Transcript",
        "",
        f"Hearing reference: {REFERENCE}",
        "Hearing date: 2 November 2026",
        "[0:00:05] Judge: Good morning.",
        "[0:00:05] Clerk: Thank you.",
        "",
        NOT_OFFICIAL,
        "",
    ]
    (row,) = _rows(audit_capture)
    assert row["detail"] == {"format": "txt", "scope": "all", "days": [str(day.id)]}


def test_an_unknown_format_is_refused(client, engine):
    hearing_id, _ = _hearing_with_day(engine)
    assert _export(client, hearing_id, format="pdf").status_code == 422


def test_the_file_has_the_corrected_text_and_the_current_speaker_name(client, engine):
    hearing_id, _ = _hearing_with_day(
        engine,
        [
            _passage("the original wording", speaker="Judge Ivy Judge", corrected_text="the corrected wording"),
            _passage("unchanged", speaker="Ms Clerk"),
        ],
    )

    lines = _lines(_export(client, hearing_id, format="txt"))

    assert "[0:00:05] Judge Ivy Judge: the corrected wording" in lines
    assert "[0:00:05] Ms Clerk: unchanged" in lines
    assert "original" not in "\n".join(lines)


def test_a_passage_without_an_id_is_exported_as_the_page_shows_it(client, engine):
    entry = {k: v for k, v in _passage("no id yet").items() if k != "id"}
    hearing_id, _ = _hearing_with_day(engine, [entry])

    assert "[0:00:05] Judge: no id yet" in _lines(_export(client, hearing_id, format="txt"))


def test_the_reference_is_the_one_shown_not_the_one_made_from_a_recorders_file_name(client, engine):
    hearing_id = _hearing(engine, case_reference="2024-01-02-10-30-00")
    _day(
        engine,
        hearing_id,
        day=date(2026, 11, 2),
        metadata_={"audio_file_name": "2024-01-02-10-30-00.mp3"},
        dialogue_entries=[_passage("Hello.")],
    )

    response = _export(client, hearing_id, format="txt")

    assert response.status_code == 200
    assert "Hearing reference: " in response.text


def test_no_reference_means_no_reference_line_and_a_plain_file_name(client, engine):
    hearing_id, _ = _hearing_with_day(engine, [_passage("Hello.")], reference=None)

    response = _export(client, hearing_id)

    assert [p for p in _paragraphs(response) if p.startswith("Hearing reference")] == []
    assert response.headers["content-disposition"].startswith('attachment; filename="Hearing transcript.docx"')


def test_a_hostile_reference_cannot_change_the_file_name_or_the_header(client, engine):
    hearing_id, _ = _hearing_with_day(engine, [_passage("Hello.")], reference='../..\\x:y*z?"<q>|\r\nSet-Cookie: a=b')

    response = _export(client, hearing_id)

    assert response.status_code == 200
    disposition = response.headers["content-disposition"]
    name = transcript_export.file_name('../..\\x:y*z?"<q>|\r\nSet-Cookie: a=b', "docx")
    assert name == "-..-x-y-z---q----Set-Cookie- a=b transcript.docx"
    assert disposition.startswith(f'attachment; filename="{name}"')
    assert not set("/\\:*?<>|\r\n") & set(name)
    assert "Set-Cookie" not in response.headers


def test_a_reference_with_non_ascii_letters_has_an_ascii_fallback_and_the_real_name(client, engine):
    hearing_id, _ = _hearing_with_day(engine, [_passage("Hello.")], reference="Ré 1")

    disposition = _export(client, hearing_id).headers["content-disposition"]

    assert (
        disposition == "attachment; filename=\"R_ 1 transcript.docx\"; filename*=UTF-8''R%C3%A9%201%20transcript.docx"
    )


# Days -----------------------------------------------------------------------------------------------------


def _two_days(engine):
    hearing_id = _hearing(engine, case_reference=REFERENCE)
    first = _day(
        engine, hearing_id, day=date(2026, 11, 2), dialogue_entries=[_passage("First day, late.", start=3600.0)]
    )
    second = _day(
        engine, hearing_id, day=date(2026, 11, 3), dialogue_entries=[_passage("Second day, early.", start=7.0)]
    )
    return hearing_id, first, second


def test_a_hearing_of_two_dates_has_a_separator_before_each_and_the_times_restart(client, engine, audit_capture):
    hearing_id, first, second = _two_days(engine)

    response = _export(client, hearing_id)

    document = Document(BytesIO(response.content))
    assert [(p.text, p.style.name) for p in document.paragraphs] == [
        ("Transcript", "Title"),
        (f"Hearing reference: {REFERENCE}", "Normal"),
        ("Day 1: Monday 2 November 2026", "Heading 2"),
        ("[1:00:00] Judge: First day, late.", "Normal"),
        ("Day 2: Tuesday 3 November 2026", "Heading 2"),
        ("[0:00:07] Judge: Second day, early.", "Normal"),
        (NOT_OFFICIAL, "Normal"),
    ]
    (row,) = _rows(audit_capture)
    assert row["detail"] == {"format": "docx", "scope": "all", "days": [str(first.id), str(second.id)]}


def test_one_day_can_be_exported_and_keeps_its_number(client, engine, audit_capture):
    hearing_id, _, second = _two_days(engine)

    lines = _lines(_export(client, hearing_id, format="txt", day=str(second.id)))

    assert "Day 2: Tuesday 3 November 2026" in lines
    assert "Hearing date: 3 November 2026" in lines
    assert "[0:00:07] Judge: Second day, early." in lines
    assert "First day, late." not in "\n".join(lines)
    (row,) = _rows(audit_capture)
    assert row["detail"] == {"format": "txt", "scope": "day", "days": [str(second.id)]}


def test_two_recordings_of_one_date_are_one_day_and_each_is_named(client, engine):
    hearing_id = _hearing(engine, case_reference=REFERENCE)
    _day(engine, hearing_id, day=date(2026, 11, 2), dialogue_entries=[_passage("Morning.", start=5.0)])
    _day(
        engine,
        hearing_id,
        day=date(2026, 11, 2),
        created=datetime(2026, 11, 2, 13, 0, tzinfo=UTC),
        dialogue_entries=[_passage("Afternoon.", start=9.0)],
    )
    _day(engine, hearing_id, day=date(2026, 11, 3), dialogue_entries=[_passage("Next day.", start=1.0)])

    lines = _lines(_export(client, hearing_id, format="txt"))

    body = [line for line in lines if line]
    assert body[body.index("Day 1: Monday 2 November 2026") :][:8] == [
        "Day 1: Monday 2 November 2026",
        "Recording 1 of 2",
        "[0:00:05] Judge: Morning.",
        "Recording 2 of 2",
        "[0:00:09] Judge: Afternoon.",
        "Day 2: Tuesday 3 November 2026",
        "[0:00:01] Judge: Next day.",
        NOT_OFFICIAL,
    ]


def _one_date_two_recordings(engine):
    hearing_id = _hearing(engine, case_reference=REFERENCE)
    _day(engine, hearing_id, day=date(2026, 11, 2), dialogue_entries=[_passage("Morning.", start=5.0)])
    _day(
        engine,
        hearing_id,
        day=date(2026, 11, 2),
        created=datetime(2026, 11, 2, 13, 0, tzinfo=UTC),
        dialogue_entries=[_passage("Afternoon.", start=9.0)],
    )
    return hearing_id


def test_one_date_with_two_recordings_names_each_in_the_text_file_without_a_day_separator(client, engine):
    hearing_id = _one_date_two_recordings(engine)

    lines = [line for line in _lines(_export(client, hearing_id, format="txt")) if line]

    assert lines[lines.index("Hearing date: 2 November 2026") :] == [
        "Hearing date: 2 November 2026",
        "Recording 1 of 2",
        "[0:00:05] Judge: Morning.",
        "Recording 2 of 2",
        "[0:00:09] Judge: Afternoon.",
        NOT_OFFICIAL,
    ]


def test_one_date_with_two_recordings_names_each_in_the_word_file_as_a_heading(client, engine):
    hearing_id = _one_date_two_recordings(engine)

    document = Document(BytesIO(_export(client, hearing_id).content))

    assert [(p.text, p.style.name) for p in document.paragraphs] == [
        ("Transcript", "Title"),
        (f"Hearing reference: {REFERENCE}", "Normal"),
        ("Hearing date: 2 November 2026", "Normal"),
        ("Recording 1 of 2", "Heading 3"),
        ("[0:00:05] Judge: Morning.", "Normal"),
        ("Recording 2 of 2", "Heading 3"),
        ("[0:00:09] Judge: Afternoon.", "Normal"),
        (NOT_OFFICIAL, "Normal"),
    ]


def test_one_recording_of_a_date_with_two_keeps_its_place(client, engine):
    hearing_id = _one_date_two_recordings(engine)
    with Session(engine) as session:
        second = routes_recording.days_of(session, hearing_id, transcripts=False)[1]

    lines = [line for line in _lines(_export(client, hearing_id, format="txt", day=str(second.id))) if line]

    assert "Recording 2 of 2" in lines
    assert "Morning." not in "\n".join(lines)


def test_a_day_that_has_no_transcript_yet_is_left_out_of_an_export_of_all_days(client, engine, audit_capture):
    hearing_id, first, second = _two_days(engine)
    waiting = _day(engine, hearing_id, day=date(2026, 11, 4), status=JobStatus.RUNNING)

    response = _export(client, hearing_id, format="txt")

    assert "Day 3" not in response.text
    (row,) = _rows(audit_capture)
    assert row["detail"]["days"] == [str(first.id), str(second.id)]
    assert str(waiting.id) not in json.dumps(row["detail"])


def test_a_day_that_is_not_a_day_of_the_hearing_is_not_found(client, engine, audit_capture):
    hearing_id, _ = _hearing_with_day(engine)
    _, other_day = _hearing_with_day(engine)

    for wrong in (str(other_day.id), str(uuid4()), "tomorrow"):
        response = _export(client, hearing_id, day=wrong)
        assert response.status_code == 404
        assert response.json()["detail"] == {
            "code": "day_not_found",
            "message": "That day is not a day of this hearing.",
        }
    assert {row["outcome"] for row in _rows(audit_capture)} == {"failed"}
    assert {row["detail"]["reason"] for row in _rows(audit_capture)} == {"http_404"}
    assert all(row["detail"]["days"] == [] for row in _rows(audit_capture))


# Announcements and passages to check ----------------------------------------------------------------------


def _with_waiting_room() -> list[dict]:
    return stored(
        *waiting_room(3),
        azure_phrase("Good morning, this is the hearing.", 60.0, JUDGE, confidence=0.9),
        azure_phrase("Thank you.", 65.0, CLERK, confidence=0.9),
    )


def test_an_announcement_is_one_line_when_announcements_are_recognised(client, engine):
    hearing_id, _ = _hearing_with_day(engine, _with_waiting_room())

    lines = _lines(_export(client, hearing_id, format="txt"))

    assert "[0:00:05] [Automated announcement, heard 3 times]" in lines
    assert not any("Waiting for the conference host" in line for line in lines)
    assert any("Good morning, this is the hearing." in line for line in lines)


def test_an_announcement_is_exported_as_transcribed_with_the_flag_off(client, engine, announcements_on):
    announcements_on["on"] = False
    hearing_id, _ = _hearing_with_day(engine, _with_waiting_room())

    text = _export(client, hearing_id, format="txt").text

    assert "Automated announcement" not in text
    assert "Waiting for the conference host to join." in text


def test_a_passage_still_to_check_is_marked_and_the_footer_says_so(client, engine):
    hearing_id, _ = _hearing_with_day(
        engine, [_passage("Sure of this.", confidence=0.95), _passage("Not sure of this.", confidence=0.4)]
    )

    lines = _lines(_export(client, hearing_id, format="txt"))

    assert "[0:00:05] Judge: Not sure of this. [to check]" in lines
    assert "[0:00:05] Judge: Sure of this." in lines
    assert f"{NOT_OFFICIAL} {EXPLANATION}" in lines


def test_the_configured_threshold_decides_what_is_to_check(client, engine, monkeypatch):
    hearing_id, _ = _hearing_with_day(engine, [_passage("Fairly sure.", confidence=0.7)])
    assert "[to check]" not in _export(client, hearing_id, format="txt").text

    monkeypatch.setattr(routes_recording, "_review_threshold", lambda: 0.9)

    assert "[0:00:05] Judge: Fairly sure. [to check]" in _lines(_export(client, hearing_id, format="txt"))


def test_a_passage_is_not_marked_once_it_is_accepted_or_corrected(client, engine):
    hearing_id, _ = _hearing_with_day(
        engine,
        [
            _passage("Accepted.", confidence=0.4, accepted=True),
            _passage("Corrected.", confidence=0.4, corrected_text="Corrected, properly."),
        ],
    )

    text = _export(client, hearing_id, format="txt").text

    assert "[to check]" not in text
    assert EXPLANATION not in text
    assert NOT_OFFICIAL in text


# Refusals -------------------------------------------------------------------------------------------------


def test_the_export_is_not_found_while_the_flag_is_off(client, engine, audit_capture, monkeypatch):
    monkeypatch.setattr(feature_flags, "is_transcript_export_enabled", lambda: False)
    hearing_id, _ = _hearing_with_day(engine)

    response = _export(client, hearing_id)

    assert response.status_code == 404
    assert response.json()["detail"] == {
        "code": "transcript_export_off",
        "message": "Transcript export is not switched on.",
    }
    assert audit_capture.rows == []


def test_another_judges_hearing_is_not_found_and_the_refusal_is_audited_once(client, engine, audit_capture):
    hearing_id = _hearing(engine, user_id=OTHER_USER, case_reference=REFERENCE)
    _day(engine, hearing_id, user_id=OTHER_USER, dialogue_entries=[_passage(SPOKEN)])

    response = _export(client, hearing_id)

    assert response.status_code == 404
    assert response.json()["detail"] == "Hearing not found"
    assert SPOKEN not in response.text and REFERENCE not in response.text
    (refused,) = _rows(audit_capture)
    assert (refused["outcome"], refused["object_type"], refused["object_id"]) == ("denied", "hearing", hearing_id)
    assert refused["detail"] == {"reason": "not_owner"}


def test_a_day_of_my_hearing_that_is_not_mine_is_not_found_and_the_refusal_is_audited_on_the_hearing(
    client, engine, audit_capture
):
    hearing_id = _hearing(engine, case_reference=REFERENCE)
    _day(engine, hearing_id, day=date(2026, 11, 2), dialogue_entries=[_passage("Mine.")])
    _day(engine, hearing_id, day=date(2026, 11, 3), user_id=OTHER_USER, dialogue_entries=[_passage(SPOKEN)])

    response = _export(client, hearing_id)

    assert response.status_code == 404
    assert response.json()["detail"] == "Hearing not found"
    assert SPOKEN not in response.text and "Mine." not in response.text
    (refused,) = _rows(audit_capture)
    assert (refused["outcome"], refused["object_type"], refused["object_id"]) == ("denied", "hearing", hearing_id)


def test_a_hearing_of_another_jurisdiction_is_not_found_and_the_refusal_is_recorded(client, engine, monkeypatch):
    # The shared writer's own ACCESS_DENIED row (domain/audit.py) is captured: it would open a database connection.
    recorded: list[tuple] = []
    monkeypatch.setattr(
        "transcribe_api.domain.audit.record_audit", lambda event, **fields: recorded.append((event, fields))
    )
    hearing_id = _hearing(engine, jurisdiction_id=OTHER_JURISDICTION, case_reference=REFERENCE)
    _day(engine, hearing_id, jurisdiction_id=OTHER_JURISDICTION, dialogue_entries=[_passage(SPOKEN)])

    response = _export(client, hearing_id)

    assert response.status_code == 404
    assert SPOKEN not in response.text
    ((event, fields),) = recorded
    assert (event, fields["outcome"], fields["object_id"]) == ("ACCESS_DENIED", "denied", hearing_id)
    assert fields["detail"] == {"action": "read", "jurisdiction_blocked": True}


def test_an_unknown_hearing_is_not_found(client, audit_capture):
    assert _export(client, uuid4()).status_code == 404
    assert _rows(audit_capture) == []


def test_a_jurisdiction_without_hearing_recordings_is_not_found(client, engine, audit_capture):
    hearing_id, _ = _hearing_with_day(engine)
    off = ActiveJurisdiction(
        Membership(
            jurisdiction_id=IAC_JURISDICTION_ID,
            code="IAC",
            name="Immigration and Asylum Chamber",
            role="Judge",
            settings=JurisdictionSettings(features=JurisdictionFeatures(hearing_recordings=False)),
        )
    )
    client.app.dependency_overrides[get_active_jurisdiction] = lambda: off

    assert _export(client, hearing_id).status_code == 404
    assert audit_capture.rows == []


def test_a_user_without_recording_own_is_refused(client, engine, monkeypatch):
    # The permission refusal's own ACCESS_DENIED row (no database here), as test_permission_matrix captures it.
    denied: list = []
    monkeypatch.setattr(authorisation, "write_audit_event", denied.append)
    monkeypatch.setattr(authorisation, "record_audit", lambda *a, **k: denied.append((a, k)))
    hearing_id, _ = _hearing_with_day(engine)
    administrator = AuthenticatedUser(
        db_user=User(id=USER_ID, azure_user_id="oid", email="admin@example.test", role="JurisdictionAdministrator"),
        ctx=Context("IAC", "JurisdictionAdministrator"),
    )
    client.app.dependency_overrides[get_current_user] = lambda: administrator

    assert _export(client, hearing_id).status_code == 403
    assert len(denied) == 1


def test_a_hearing_with_no_transcript_yet_is_a_conflict(client, engine, audit_capture):
    hearing_id = _hearing(engine, case_reference=REFERENCE)
    _day(engine, hearing_id, status=JobStatus.RUNNING)

    response = _export(client, hearing_id)

    assert response.status_code == 409
    assert response.json()["detail"] == {"code": "no_transcript", "message": "There is no transcript to export yet."}
    (row,) = _rows(audit_capture)
    assert (row["outcome"], row["detail"]) == (
        "failed",
        {"format": "docx", "scope": "all", "days": [], "reason": "http_409"},
    )


def test_a_day_with_no_transcript_yet_is_a_conflict_for_that_day(client, engine):
    hearing_id, first, _ = _two_days(engine)
    waiting = _day(engine, hearing_id, day=date(2026, 11, 4), status=JobStatus.RUNNING)

    assert _export(client, hearing_id, day=str(waiting.id)).status_code == 409
    assert _export(client, hearing_id, day=str(first.id)).status_code == 200


def test_a_hearing_with_too_many_passages_is_too_large(client, engine, audit_capture, monkeypatch):
    hearing_id, _ = _hearing_with_day(engine, [_passage("One."), _passage("Two."), _passage("Three.")])
    monkeypatch.setattr(transcript_export, "MAX_PASSAGES", 2)

    response = _export(client, hearing_id)

    assert response.status_code == 413
    assert response.json()["detail"] == {
        "code": "export_too_large",
        "message": "This transcript is too large to export in one go. Export one day at a time.",
    }
    (row,) = _rows(audit_capture)
    assert (row["outcome"], row["detail"]["reason"]) == ("failed", "http_413")


def test_a_refusal_after_some_days_were_read_does_not_list_them_as_exported(client, engine, audit_capture, monkeypatch):
    hearing_id, _, _ = _two_days(engine)
    monkeypatch.setattr(transcript_export, "MAX_PASSAGES", 1)

    assert _export(client, hearing_id).status_code == 413

    (row,) = _rows(audit_capture)
    assert (row["outcome"], row["detail"]["reason"]) == ("failed", "http_413")
    assert row["detail"] == {"format": "docx", "scope": "all", "days": [], "reason": "http_413"}


def test_a_hearing_too_large_for_all_days_can_be_exported_a_day_at_a_time(client, engine, monkeypatch):
    hearing_id = _hearing(engine, case_reference=REFERENCE)
    days = [
        _day(engine, hearing_id, day=date(2026, 11, n), dialogue_entries=[_passage("One."), _passage("Two.")])
        for n in (2, 3)
    ]
    monkeypatch.setattr(transcript_export, "MAX_PASSAGES", 3)

    assert _export(client, hearing_id).status_code == 413
    assert _export(client, hearing_id, day=str(days[1].id)).status_code == 200


def test_an_export_that_takes_too_long_is_a_503_that_can_be_retried(client, engine, audit_capture, monkeypatch):
    hearing_id, _ = _hearing_with_day(engine)
    monkeypatch.setattr(transcript_export, "TIME_LIMIT_SECONDS", -1.0)

    response = _export(client, hearing_id)

    assert response.status_code == 503
    assert response.headers["retry-after"] == "30"
    assert response.json()["detail"]["code"] == "export_timeout"
    (row,) = _rows(audit_capture)
    assert (row["outcome"], row["detail"]["reason"]) == ("failed", "http_503")
    assert row["detail"]["days"] == []


# Memory and the audit row ---------------------------------------------------------------------------------


def test_a_days_transcript_is_released_before_the_next_is_read(client, engine, monkeypatch):
    hearing_id, _, _ = _two_days(engine)
    loaded_together: list[int] = []
    real = routes_recording._to_dialogue_entries

    def watching(job, *, announcements):
        entries = real(job, announcements=announcements)
        session = routes_recording.object_session(job)
        loaded_together.append(sum(1 for each in session.identity_map.values() if "dialogue_entries" in each.__dict__))
        return entries

    monkeypatch.setattr(routes_recording, "_to_dialogue_entries", watching)

    assert _export(client, hearing_id).status_code == 200
    # Each day's transcript is loaded when it is read, and the first is expired by the time the second is.
    assert loaded_together == [1, 1]


def test_the_hearing_is_never_loaded_with_every_days_transcript_at_once(client, engine, monkeypatch):
    hearing_id, _, _ = _two_days(engine)
    seen: list[bool] = []
    real = routes_recording.days_of

    def days_of(session, hearing_id, *, transcripts=True):
        seen.append(transcripts)
        return real(session, hearing_id, transcripts=transcripts)

    monkeypatch.setattr(routes_recording, "days_of", days_of)

    assert _export(client, hearing_id).status_code == 200
    assert seen == [False]


def test_the_audit_row_is_written_when_the_body_has_been_sent_not_before(client, engine, audit_capture, monkeypatch):
    hearing_id, _ = _hearing_with_day(engine)
    rows_before_each_chunk: list[int] = []

    async def chunks(content: bytes):
        for start in range(0, len(content), 1024):
            rows_before_each_chunk.append(len(_rows(audit_capture)))
            yield content[start : start + 1024]

    monkeypatch.setattr(routes_recording, "_export_chunks", chunks)

    response = _export(client, hearing_id)

    assert response.status_code == 200
    assert rows_before_each_chunk and set(rows_before_each_chunk) == {0}
    (row,) = _rows(audit_capture)
    assert row["outcome"] == "success"


def test_a_body_that_fails_while_it_is_sent_is_recorded_as_failed(client, engine, audit_capture, monkeypatch):
    hearing_id, _ = _hearing_with_day(engine)

    async def broken(content: bytes):
        yield content[:10]
        raise RuntimeError("the stream broke")

    monkeypatch.setattr(routes_recording, "_export_chunks", broken)

    _export(client, hearing_id)

    (row,) = _rows(audit_capture)
    assert (row["outcome"], row["detail"]["reason"]) == ("failed", "stream_error")


def test_a_failure_while_the_file_is_made_is_recorded_as_failed_with_a_reason(
    client, engine, audit_capture, monkeypatch
):
    hearing_id, _ = _hearing_with_day(engine)

    def broken(*args, **kwargs):
        raise ValueError(f"cannot make it for {REFERENCE}")

    monkeypatch.setattr(transcript_export, "build", broken)

    response = _export(client, hearing_id)

    assert response.status_code == 500
    (row,) = _rows(audit_capture)
    assert (row["outcome"], row["detail"]["reason"]) == ("failed", "error")
    assert REFERENCE not in json.dumps(row["detail"], default=str)


def test_the_audit_row_has_only_the_controlled_keys_and_none_of_the_hearing_s_words(client, engine, audit_capture):
    hearing_id, day = _hearing_with_day(
        engine, [_passage(SPOKEN, speaker="Ms Secret Name", confidence=0.3)], reference="SECRET/REF/1"
    )

    assert _export(client, hearing_id).status_code == 200
    assert _export(client, hearing_id, format="txt").status_code == 200

    rows = _rows(audit_capture)
    assert len(rows) == 2
    for row in rows:
        assert set(row["detail"]) == {"format", "scope", "days"}
        assert row["detail"]["days"] == [str(day.id)]
        everything = json.dumps({k: str(v) for k, v in row.items()})
        for secret in ("SECRET", "Secret", "confidential", "appellant"):
            assert secret not in everything


# D12 hook -------------------------------------------------------------------------------------------------


def test_party_names_can_be_withheld_from_the_file_and_its_name_when_d12_says_so(client, engine, monkeypatch):
    hearing_id, _ = _hearing_with_day(engine, [_passage("Hello.")], reference="Smith v Jones")
    monkeypatch.setattr(transcript_export, "party_names_visible", lambda jurisdiction: False)

    response = _export(client, hearing_id)

    assert not [p for p in _paragraphs(response) if "Smith" in p or p.startswith("Hearing reference")]
    assert "Smith" not in response.headers["content-disposition"]
    assert response.headers["content-disposition"].startswith('attachment; filename="Hearing transcript.docx"')


# Permission -----------------------------------------------------------------------------------------------


def test_recording_own_is_the_permission_the_route_declares():
    snapshot = json.loads(Path("tests/unit/permission_matrix_snapshot.json").read_text())
    assert snapshot["GET /api/v1/hearings/{hearing_id}/transcript-export"] == ["recording.own"]

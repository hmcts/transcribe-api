"""Reports of a problem or feedback (DIAAT-461): POST /api/feedback through the real routes with real tokens.

Who may send one (anyone signed in, with or without a context), the flag that switches it off, the body's
type and size, what each field may hold, the hearing a report may name (the sender's own, in the
jurisdiction they act in, with ``recording.own`` there), the limits, and what is audited. The description is
the only free text: it never comes back in an error and never reaches a log or an audit row. An accepted
report is kept, with its recording, or refused.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import time
from datetime import date
from types import SimpleNamespace
from uuid import UUID, uuid4

import limits.storage.memory
import pytest
from fastapi import HTTPException
from hmcts_otel.testing import capture_telemetry
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, SQLModel, select
from starlette.requests import ClientDisconnect

from tests.unit import auth_fixtures as af
from tests.unit.admin_fixtures import JUDGE, LTM, SYSTEM, make_world
from tests.unit.feedback_fixtures import fake_recordings
from tests.unit.recording.unit import async_upload_helpers  # noqa: F401 -- stores JSONB as JSON on SQLite
from transcribe_api.api import routes_feedback
from transcribe_api.api.routes_feedback import MAX_REPORT_BYTES
from transcribe_api.api.routes_recording import limiter
from transcribe_api.domain import audit, feedback, feedback_store, hearings
from transcribe_api.domain.models_dictation import Jurisdiction, StoredFeedbackReport
from transcribe_api.domain.models_recording import Hearing, JobStatus, SpeechBatchJob
from transcribe_api.runtime import settings_dictation
from transcribe_api.runtime.security_events import (
    ATTR_ACTION,
    ATTR_OUTCOME,
    ATTR_RESOURCE_TYPE,
    EVENT_JURISDICTION_BLOCKED,
    EVENT_OWNERSHIP_VIOLATION,
)
from transcribe_api.runtime.telemetry import configure_telemetry
from transcribe_api.runtime.version import APP_VERSION

pytestmark = pytest.mark.real_jurisdictions

TEXT = "The audio stopped at 10:42; select the reason from -- <u>again</u>"
OCTET = "application/octet-stream"
REQUEST_ID = "3f2a9c1b-0d4e-4f6a-9b8c-7d6e5f4a3b2c"


@pytest.fixture
def recordings(monkeypatch):
    return fake_recordings(monkeypatch)


@pytest.fixture
def world(jurisdiction_db, monkeypatch, recordings):
    SQLModel.metadata.create_all(
        jurisdiction_db, tables=[Hearing.__table__, SpeechBatchJob.__table__, StoredFeedbackReport.__table__]
    )
    limiter.reset()
    yield make_world(jurisdiction_db, monkeypatch)
    af.unstub_entra()
    limiter.reset()


@pytest.fixture
def switched_on(monkeypatch):
    monkeypatch.setenv("FEEDBACK_REPORTS", "true")
    settings_dictation.get_settings.cache_clear()
    yield
    settings_dictation.get_settings.cache_clear()


@pytest.fixture
def tel():
    with capture_telemetry() as capture:
        configure_telemetry()
        yield capture


@pytest.fixture
def clock(monkeypatch):
    """The rate limiter's clock, to be moved on by ``clock.hours``."""
    moved = SimpleNamespace(hours=0)
    monkeypatch.setattr(limits.storage.memory, "time", SimpleNamespace(time=lambda: time.time() + moved.hours * 3600))
    return moved


@pytest.fixture
def cast(world):
    return type(
        "Cast",
        (),
        {
            "judge": world.person("Ivy Judge", ("IAC", JUDGE)),
            "other_judge": world.person("Otto Judge", ("IAC", JUDGE)),
            "two_places": world.person("Tess Judge", ("IAC", JUDGE), ("ET", JUDGE)),
            "ltm": world.person("Lena Text", ("IAC", LTM)),
            "nobody": world.person("Nora Nobody"),
            "admin": world.person("Sam Admin", sysadmin=True),
        },
    )


def failed_call(**overrides) -> dict:
    return {
        "method": "GET",
        "route": "/api/v1/hearings/:id",
        "status": 502,
        "request_id": REQUEST_ID,
        "at": "2026-12-10T09:59:00Z",
        **overrides,
    }


def technical(**overrides) -> dict:
    return {
        "page": "/hearings/:id",
        "opened_at": "2026-12-10T10:00:00Z",
        "web_version": "a4002ba",
        "browser": {"name": "Edge", "major": 131},
        "os": "Windows",
        "window_width": 1280,
        "window_height": 800,
        "appearance": "light",
        "online": True,
        "failed_calls": [failed_call()],
        **overrides,
    }


def report(**overrides) -> dict:
    return {"kind": "problem", "description": TEXT, "may_contact": True, "technical": technical(), **overrides}


def recording(**overrides) -> dict:
    return {"mime_type": "video/webm", "duration_seconds": 48.2, "with_voice": True, **overrides}


# The first bytes of each type, then filler: enough for the API's check, not a real video.
WEBM = b"\x1a\x45\xdf\xa3" + bytes(60)
MP4 = b"\x00\x00\x00\x18ftypmp42" + bytes(52)


def with_recording(body: dict | str, data: bytes) -> bytes:
    """The report, then a newline and the recording's bytes, as the web sends them."""
    text = body if isinstance(body, str) else json.dumps(body)
    return text.encode() + b"\n" + data


def send(person, body, *, content_type: str | None = OCTET, role=None, jurisdiction=None):
    headers = person.headers(role, jurisdiction)
    if content_type is not None:
        headers["Content-Type"] = content_type
    content = body if isinstance(body, bytes | str) else json.dumps(body)
    return person.world.client.post("/api/feedback", content=content, headers=headers)


def as_judge(person, body, **kwargs):
    return send(person, body, role=JUDGE, jurisdiction="IAC", **kwargs)


def reasons(world) -> list[str]:
    return [row.detail["reason"] for row in world.audit("feedback.submit") if row.outcome == "denied"]


def keep_what_is_handed_on(monkeypatch) -> list[tuple[feedback.FeedbackReport, bytes | None]]:
    """Each report handed on, with its recording's bytes."""
    handed_on: list[tuple[feedback.FeedbackReport, bytes | None]] = []

    def keep(report, recording):
        handed_on.append((report, None if recording is None else recording.read()))
        return feedback.HandedOn()

    monkeypatch.setattr(feedback, "hand_on", keep)
    return handed_on


def set_jurisdiction(world, code: str, *, recordings: bool = True, enabled: bool = True) -> None:
    with Session(world.engine) as session:
        row = session.get(Jurisdiction, world.jurisdiction(code).id)
        row.settings = {"features": {"hearing_recordings": recordings}}
        row.enabled = enabled
        session.add(row)
        session.commit()


def hearing_of(world, person, *, code: str = "IAC", hearing_date: date | None = date(2026, 12, 3)) -> tuple[UUID, UUID]:
    """A one-day hearing of ``person``'s in the jurisdiction ``code``, which uses hearing recordings, its day
    failed: (hearing id, day id)."""
    hearing_id, day_id = uuid4(), uuid4()
    set_jurisdiction(world, code)
    jurisdiction_id = world.jurisdiction(code).id
    with Session(world.engine) as session:
        session.add(Hearing(id=hearing_id, user_id=person.user_id, jurisdiction_id=jurisdiction_id))
        session.add(
            SpeechBatchJob(
                id=day_id,
                hearing_id=hearing_id,
                hearing_date=hearing_date,
                user_id=person.user_id,
                jurisdiction_id=jurisdiction_id,
                status=JobStatus.FAILED,
                audio_url="https://client.example/ignored.wav",
            )
        )
        session.commit()
    return hearing_id, day_id


# --- who may send, and when ---------------------------------------------------------------------------


def test_with_the_flag_off_a_report_is_refused_and_nothing_is_audited(world, cast):
    response = as_judge(cast.judge, report())

    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "feedback_reports_disabled"
    assert world.audit("feedback.submit") == []


def test_a_report_needs_someone_signed_in(world, switched_on):
    response = world.client.post("/api/feedback", content=json.dumps(report()), headers={"Content-Type": OCTET})

    assert response.status_code == 401


def test_someone_with_no_role_can_send_one_and_only_its_kind_is_audited(world, cast, switched_on):
    response = send(cast.nobody, report())

    assert response.status_code == 201, response.text
    assert response.json() == {
        "id": response.json()["id"],
        "issue_type": "Bug",
        "priority": None,
        "ticket": None,
        "team_alerted": False,
    }
    assert response.headers["Cache-Control"] == "no-store"
    (row,) = world.audit("feedback.submit")
    assert row.outcome == "success" and row.user_id == str(cast.nobody.user_id)
    assert row.object_type == "feedback" and row.object_id == response.json()["id"]
    assert row.detail == {"kind": "problem", "failed_calls": 1}
    assert row.active_jurisdiction_id is None and row.active_role is None


def test_the_audit_row_has_the_context_a_report_was_sent_in_even_without_the_pages_details(world, cast, switched_on):
    response = as_judge(cast.judge, report(kind="praise", technical=None))

    assert response.status_code == 201, response.text
    (row,) = world.audit("feedback.submit")
    assert row.detail == {"kind": "praise"}
    assert row.active_role == JUDGE and row.active_jurisdiction_id == world.iac.id


def test_a_system_administrator_can_send_one_but_names_no_hearing(world, cast, switched_on):
    hearing_id, _ = hearing_of(world, cast.judge)

    assert send(cast.admin, report()).status_code == 201
    assert send(cast.admin, report(hearing={"hearing_id": str(hearing_id)})).status_code == 404
    sent, refused = world.audit("feedback.submit")
    assert sent.active_role == SYSTEM and sent.active_jurisdiction_id is None
    assert refused.detail == {"reason": "not_permitted"}


def test_a_tab_still_working_in_another_context_is_told_to_reload_before_it_names_a_hearing(world, cast, switched_on):
    """As the recording routes do: the token says ET, the tab's headers still say IAC. The hearing would be
    read in ET; without one nothing depends on the context."""
    in_iac = {"hearing_id": str(hearing_of(world, cast.two_places)[0])}
    headers = {**cast.two_places.headers(JUDGE, "ET"), "Content-Type": OCTET}

    def post(body, **stale):
        return world.client.post("/api/feedback", content=json.dumps(body), headers={**headers, **stale})

    stale_place = post(report(hearing=in_iac), **{"X-Jurisdiction": "IAC"})
    stale_role = post(report(hearing=in_iac), **{"X-Role": LTM})
    without_hearing = post(report(), **{"X-Jurisdiction": "IAC"})

    assert stale_place.status_code == 409 and stale_place.json()["detail"]["code"] == "context_changed"
    assert stale_role.status_code == 409
    assert without_hearing.status_code == 201, without_hearing.text
    (row,) = world.audit("feedback.submit")
    assert row.outcome == "success" and row.active_jurisdiction_id == world.jurisdiction("ET").id


def test_refusals_while_the_flag_is_off_do_not_use_up_the_limit(world, cast, monkeypatch):
    for _ in range(11):
        assert as_judge(cast.judge, report()).status_code == 403

    monkeypatch.setenv("FEEDBACK_REPORTS", "true")
    settings_dictation.get_settings.cache_clear()
    try:
        assert as_judge(cast.judge, report()).status_code == 201
    finally:
        settings_dictation.get_settings.cache_clear()


# --- the body's type and size -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content_type", "status"),
    [
        (OCTET, 201),
        ("application/octet-stream; charset=utf-8", 201),
        ("Application/Octet-Stream", 201),
        ("application/json", 201),
        ("text/plain", 415),
        ("application/x-www-form-urlencoded", 415),
        ("multipart/form-data; boundary=x", 415),
        (None, 415),
    ],
)
def test_only_octet_stream_or_json_is_read(world, cast, switched_on, content_type, status):
    response = as_judge(cast.judge, report(), content_type=content_type)

    assert response.status_code == status, response.text
    assert len(world.audit("feedback.submit")) == (status == 201)


def test_a_body_at_the_limit_is_read_and_one_byte_more_is_refused(world, cast, switched_on):
    body = json.dumps(report())
    at_limit = body + " " * (MAX_REPORT_BYTES - len(body.encode()))

    assert as_judge(cast.judge, at_limit).status_code == 201
    too_large = as_judge(cast.judge, at_limit + " ")
    assert too_large.status_code == 413, too_large.text


def test_a_body_sent_in_chunks_without_a_length_is_still_cut_off(world, cast, switched_on):
    headers = {**cast.judge.headers(JUDGE, "IAC"), "Content-Type": OCTET}

    def chunks():
        yield json.dumps(report())[:-1].encode() + b', "padding": "'
        for _ in range(MAX_REPORT_BYTES // 1024 + 1):
            yield b"x" * 1024
        yield b'"}'

    response = world.client.post("/api/feedback", content=chunks(), headers=headers)

    assert response.status_code == 413, response.text
    assert world.audit("feedback.submit") == []


# --- what a report may hold ---------------------------------------------------------------------------


def _without(key: str) -> dict:
    body = report()
    del body[key]
    return body


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(report(kind="upload_problem"), id="unknown kind"),
        pytest.param(_without("kind"), id="no kind"),
        pytest.param(_without("description"), id="no description"),
        pytest.param(report(kind="praise", description=""), id="praise without a description"),
        pytest.param(_without("may_contact"), id="no answer about contact"),
        pytest.param(report(impact="blocked"), id="unknown answer about carrying on"),
        pytest.param(report(kind="idea", impact="stuck"), id="an idea says whether they can carry on"),
        pytest.param(report(kind="praise", impact="minor"), id="praise says whether they can carry on"),
        pytest.param(
            report(hearing={"hearing_id": str(uuid4())}, technical=None), id="a hearing without the page's details"
        ),
        pytest.param(with_recording(report(kind="praise", recording=recording()), WEBM), id="praise with a recording"),
        pytest.param(report(recording=recording(mime_type="video/quicktime")), id="unknown recording type"),
        pytest.param(report(recording=recording(duration_seconds=0)), id="recording of no length"),
        pytest.param(report(recording=recording(duration_seconds=305.1)), id="recording over 5 minutes"),
        pytest.param(report(recording=recording(with_voice="maybe")), id="recording's voice"),
        pytest.param(report(recording=recording(name="screen.webm")), id="recording with a name"),
        pytest.param(report(description=" \n\t "), id="only spaces"),
        pytest.param(report(description="x" * 1001), id="1001 characters"),
        pytest.param(report(description=TEXT + "\x00"), id="NUL"),
        pytest.param(report(description=TEXT + "\x1b[31m"), id="escape character"),
        pytest.param(report(description=TEXT + "\x7f"), id="DEL"),
        pytest.param(report(description=TEXT + "\x85"), id="C1 next line at the end"),
        pytest.param(report(description="Line one\x85Line two"), id="C1 next line inside"),
        pytest.param(report(description=TEXT + "\x9b31m"), id="C1 escape"),
        pytest.param(report(description="\u200b\ufeff \u2060\u200e"), id="only invisible characters"),
        pytest.param(report(description="\ufe0f"), id="only a variation selector"),
        pytest.param(report(description=" \u034f\u200b "), id="only the grapheme joiner and spaces"),
        pytest.param(report(description="\u0301\u20dd"), id="only marks with nothing to mark"),
        pytest.param(report(description="\u3164\u115f\uffa0"), id="only Hangul fillers"),
        pytest.param(report(description="\u2800 \u2800"), id="only blank braille cells"),
        pytest.param(report(description="\u2065\ufff0\U000e0002"), id="only unassigned invisible code points"),
        pytest.param(report(description=TEXT + "\ud800"), id="lone surrogate"),
        pytest.param(report(email="judge@example.test"), id="extra field"),
        pytest.param(report(technical=technical(user_agent="Mozilla/5.0 (Windows NT 10.0)")), id="extra detail"),
        pytest.param(report(technical=technical(page="/hearings/:id?case=PA/05217/2025")), id="page with a query"),
        pytest.param(report(technical=technical(page="https://benchnotes.example/hearings")), id="full address"),
        pytest.param(report(technical=technical(page="/Hearings/PA 05217")), id="page not normalised"),
        pytest.param(report(technical=technical(web_version="a4002ba; select")), id="version with text"),
        pytest.param(report(technical=technical(browser={"name": "Netscape"})), id="unknown browser"),
        pytest.param(report(technical=technical(browser={"name": "Edge", "major": 1000})), id="browser major"),
        pytest.param(report(technical=technical(os="BeOS")), id="unknown system"),
        pytest.param(report(technical=technical(window_width=-1)), id="window width"),
        pytest.param(report(technical=technical(window_height=20_001)), id="window height"),
        pytest.param(report(technical=technical(appearance="sepia")), id="unknown appearance"),
        pytest.param(report(technical=technical(opened_at="2026-12-10T10:00:00")), id="time without zone"),
        pytest.param(report(technical=technical(failed_calls=[failed_call()] * 6)), id="six failed calls"),
        pytest.param(report(technical=technical(failed_calls=[failed_call(method="OPTIONS")])), id="method"),
        pytest.param(report(technical=technical(failed_calls=[failed_call(status=99)])), id="status 99"),
        pytest.param(report(technical=technical(failed_calls=[failed_call(status=600)])), id="status 600"),
        pytest.param(report(technical=technical(failed_calls=[failed_call(request_id="an id!")])), id="request id"),
        pytest.param(report(technical=technical(failed_calls=[failed_call(error="Timeout")])), id="error text"),
        pytest.param(report(hearing={"hearing_id": "PA/05217/2025"}), id="hearing not an id"),
        pytest.param(
            report(hearing={"hearing_id": str(uuid4()), "case_reference": "PA/05217/2025"}), id="hearing extra"
        ),
        pytest.param("kind=audio_problem&description=x", id="not JSON"),
        pytest.param([], id="a list"),
    ],
)
def test_anything_else_is_refused_without_repeating_what_was_sent(world, cast, switched_on, body):
    response = as_judge(cast.judge, body)

    assert response.status_code == 422, response.text
    assert "select the reason" not in response.text and "PA/05217" not in response.text
    assert world.audit("feedback.submit") == []


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(report(description="x" * 1000), id="1000 characters"),
        pytest.param(report(description="\U0001f399" * 1000), id="1000 characters outside the BMP"),
        pytest.param(report(description="Line one\r\n\tLine two"), id="new lines and tabs"),
        pytest.param(report(description="\U0001f469\u200d\u2696\ufe0f The judge's audio"), id="emoji with a joiner"),
        pytest.param(report(description="Re\u0301sume\u0301 page froze"), id="letters with combining accents"),
        pytest.param(report(technical=None), id="no technical details"),
        pytest.param(_without("technical"), id="technical details left out"),
        pytest.param(report(technical=technical(web_version=None, failed_calls=[])), id="no version, no calls"),
        pytest.param(
            report(technical=technical(failed_calls=[failed_call(status=None, request_id=None)] * 5)),
            id="five calls with no answer",
        ),
        pytest.param(report(technical=technical(browser={"name": "Other", "major": None})), id="unknown browser"),
        pytest.param(report(kind="idea"), id="an idea"),
        pytest.param(report(kind="praise"), id="praise"),
        pytest.param(report(impact="stuck"), id="a problem that has the sender stuck"),
        pytest.param(report(may_contact=False), id="not to be contacted"),
    ],
)
def test_these_are_accepted(world, cast, switched_on, body):
    response = as_judge(cast.judge, body)

    assert response.status_code == 201, response.text


def test_the_model_itself_refuses_a_lone_surrogate_the_json_reader_would_stop_first():
    with pytest.raises(ValidationError):
        feedback.FeedbackIn.model_validate({"kind": "idea", "description": "x\ud800", "may_contact": False})


def test_a_422_says_where_the_problem_is_without_repeating_a_key_or_an_id(world, cast, switched_on):
    unknown_key = as_judge(cast.judge, report(technical=technical(**{"PA/05217/2025": "x"})))
    bad_id = as_judge(cast.judge, report(hearing={"hearing_id": "PA-05217-2025"}))

    assert unknown_key.json()["detail"] == [
        {"type": "extra_forbidden", "loc": ["body", "technical"], "msg": "Extra inputs are not permitted"}
    ]
    assert bad_id.json()["detail"] == [
        {"type": "uuid_parsing", "loc": ["body", "hearing", "hearing_id"], "msg": "Input should be a valid UUID"}
    ]


def test_the_api_description_gives_the_reports_body_in_both_forms(world):
    """The body is read by hand, so FastAPI is told what it is."""
    body = world.client.app.openapi()["paths"]["/api/feedback"]["post"]["requestBody"]

    assert body["required"] is True
    assert set(body["content"]) == {"application/octet-stream", "application/json"}
    schema = body["content"]["application/octet-stream"]["schema"]
    assert {"kind", "may_contact"} <= set(schema["required"])
    assert "newline" in body["description"]
    assert "$ref" not in json.dumps(schema)


# --- the hearing --------------------------------------------------------------------------------------


def test_the_senders_own_hearing_and_day_are_named_in_the_audit_row(world, cast, switched_on):
    hearing_id, day_id = hearing_of(world, cast.judge)

    response = as_judge(cast.judge, report(hearing={"hearing_id": str(hearing_id), "day_id": str(day_id)}))

    assert response.status_code == 201, response.text
    (row,) = world.audit("feedback.submit")
    assert row.detail == {
        "kind": "problem",
        "hearing_id": str(hearing_id),
        "day_id": str(day_id),
        "failed_calls": 1,
    }


def test_what_is_handed_on_is_the_report_as_the_api_knows_it(world, cast, switched_on, monkeypatch):
    """The sender's context and the day's date and status from the database; a failed call's route keeps
    only the words of the API's own routes, so a tag's name is not kept."""
    handed_on = keep_what_is_handed_on(monkeypatch)
    hearing_id, day_id = hearing_of(world, cast.judge)
    calls = [
        failed_call(route="/api/transcriptions/:id/tags/smith20v20jones"),
        failed_call(route="/api/transcriptions/:id"),
        failed_call(route="/api/no-such-route/:id"),
    ]
    body = report(
        description=f"  {TEXT}\n",
        hearing={"hearing_id": str(hearing_id), "day_id": str(day_id)},
        technical=technical(failed_calls=calls),
    )

    assert as_judge(cast.judge, body).status_code == 201

    ((sent, recorded),) = handed_on
    assert recorded is None
    assert (sent.kind, sent.impact, sent.may_contact, sent.recording) == (
        feedback.FeedbackKind.PROBLEM,
        None,
        True,
        None,
    )
    assert [call.route for call in sent.technical.failed_calls] == [
        "/api/transcriptions/:id/tags/:id",
        "/api/transcriptions/:id",
        "/api/:id/:id",
    ]
    assert sent.description == TEXT
    assert (sent.sender_id, sent.jurisdiction, sent.role) == (cast.judge.user_id, "IAC", JUDGE)
    assert sent.hearing == feedback.AttachedHearing(hearing_id, day_id, date(2026, 12, 3), "failed")


def test_a_hearing_can_be_named_without_a_day(world, cast, switched_on):
    hearing_id, _ = hearing_of(world, cast.judge)

    response = as_judge(cast.judge, report(hearing={"hearing_id": str(hearing_id)}))

    assert response.status_code == 201, response.text
    (row,) = world.audit("feedback.submit")
    assert row.detail["hearing_id"] == str(hearing_id) and "day_id" not in row.detail


def test_someone_elses_hearing_is_the_404_of_an_unknown_one_and_the_refusal_is_audited(world, cast, switched_on):
    hearing_id, day_id = hearing_of(world, cast.other_judge)

    response = as_judge(cast.judge, report(hearing={"hearing_id": str(hearing_id), "day_id": str(day_id)}))

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "Hearing not found"
    (row,) = world.audit("feedback.submit")
    assert row.outcome == "denied" and row.object_type == "hearing" and row.object_id == str(hearing_id)
    assert row.detail == {"reason": "not_owner"}


def test_someone_elses_hearing_is_a_security_event_as_on_the_recording_routes(world, cast, switched_on, tel):
    hearing_id, _ = hearing_of(world, cast.other_judge)

    assert as_judge(cast.judge, report(hearing={"hearing_id": str(hearing_id)})).status_code == 404

    (event,) = tel.events(EVENT_OWNERSHIP_VIOLATION)
    assert (event[ATTR_RESOURCE_TYPE], event[ATTR_ACTION], event[ATTR_OUTCOME]) == ("job", "read", "blocked")
    assert str(hearing_id) not in json.dumps(event) and str(cast.judge.user_id) not in json.dumps(event)


def test_a_hearing_is_not_readable_from_another_jurisdiction_or_without_recording_own(world, cast, switched_on, tel):
    in_et = {"hearing_id": str(hearing_of(world, cast.two_places, code="ET")[0])}
    ltms = {"hearing_id": str(hearing_of(world, cast.ltm)[0])}
    assert cast.two_places.sign_in().json()["me"]["active"] is None  # two places: no context until chosen

    assert as_judge(cast.two_places, report(hearing=in_et)).status_code == 404
    assert send(cast.two_places, report(hearing=in_et)).status_code == 404
    assert send(cast.ltm, report(hearing=ltms), role=LTM, jurisdiction="IAC").status_code == 404
    assert send(cast.two_places, report(hearing=in_et), role=JUDGE, jurisdiction="ET").status_code == 201
    assert reasons(world) == ["other_jurisdiction", "not_permitted", "not_permitted"]
    (event,) = tel.events(EVENT_JURISDICTION_BLOCKED)
    assert (event[ATTR_RESOURCE_TYPE], event[ATTR_ACTION]) == ("job", "read")


def test_where_recordings_or_the_jurisdiction_are_switched_off_any_hearing_is_the_404_of_an_unknown_one(
    world, cast, switched_on, tel
):
    named = [str(hearing_of(world, person)[0]) for person in (cast.judge, cast.other_judge)] + [str(uuid4())]
    headers = {**cast.judge.headers(JUDGE, "IAC"), "Content-Type": OCTET}

    def sent():
        return [
            world.client.post("/api/feedback", content=json.dumps(report(hearing={"hearing_id": i})), headers=headers)
            for i in named
        ]

    set_jurisdiction(world, "IAC", recordings=False)
    without_recordings = sent()
    set_jurisdiction(world, "IAC", enabled=False)
    switched_off = sent()

    answers = {(r.status_code, r.json()["detail"]) for r in without_recordings + switched_off}
    assert answers == {(404, "Hearing not found")}
    assert reasons(world) == ["not_available"] * 6
    assert sorted(row.object_id for row in world.audit("feedback.submit")) == sorted(named * 2)
    assert not list(tel.events(EVENT_OWNERSHIP_VIOLATION)) and not list(tel.events(EVENT_JURISDICTION_BLOCKED))


def test_a_day_without_a_hearing_date_is_dated_as_its_page_dates_it(world, cast, switched_on, monkeypatch):
    handed_on = keep_what_is_handed_on(monkeypatch)
    hearing_id, day_id = hearing_of(world, cast.judge, hearing_date=None)

    response = as_judge(cast.judge, report(hearing={"hearing_id": str(hearing_id), "day_id": str(day_id)}))

    assert response.status_code == 201, response.text
    with Session(world.engine) as session:
        day = session.get(SpeechBatchJob, day_id)
    ((sent, _),) = handed_on
    assert sent.hearing.day_date == hearings.day_date(day) == hearings.london_date(day.created_datetime)


def test_an_unknown_hearing_or_a_day_of_another_hearing_is_not_found(world, cast, switched_on):
    hearing_id, _ = hearing_of(world, cast.judge)
    _, other_day = hearing_of(world, cast.judge)

    unknown = as_judge(cast.judge, report(hearing={"hearing_id": str(uuid4())}))
    wrong_day = as_judge(cast.judge, report(hearing={"hearing_id": str(hearing_id), "day_id": str(other_day)}))

    assert unknown.status_code == 404 and wrong_day.status_code == 404
    assert reasons(world) == ["not_found", "day_not_found"]


def test_a_job_from_before_hearings_is_named_as_its_own_one_day_hearing(world, cast, switched_on):
    own, nobodys = uuid4(), uuid4()
    with Session(world.engine) as session:
        for job_id, user_id in ((own, cast.judge.user_id), (nobodys, None)):
            session.add(
                SpeechBatchJob(
                    id=job_id,
                    hearing_date=date(2025, 6, 2),
                    user_id=user_id,
                    jurisdiction_id=world.iac.id,
                    status=JobStatus.FAILED,
                    audio_url="https://client.example/ignored.wav",
                )
            )
        session.commit()

    named = as_judge(cast.judge, report(hearing={"hearing_id": str(own), "day_id": str(own)}))
    unowned = as_judge(cast.judge, report(hearing={"hearing_id": str(nobodys)}))

    assert named.status_code == 201, named.text
    assert unowned.status_code == 404
    sent, refused = world.audit("feedback.submit")
    assert (sent.detail["hearing_id"], sent.detail["day_id"]) == (str(own), str(own))
    assert refused.detail == {"reason": "not_owner"}


# --- limits and leaks ---------------------------------------------------------------------------------


def test_ten_reports_an_hour_then_429_for_that_sender_only(world, cast, switched_on):
    for _ in range(10):
        assert as_judge(cast.judge, report()).status_code == 201

    assert as_judge(cast.judge, report()).status_code == 429
    assert as_judge(cast.other_judge, report()).status_code == 201


def test_thirty_reports_a_day_however_they_are_spread(world, cast, switched_on, clock):
    for hour in range(3):
        clock.hours = hour * 1.01
        for _ in range(10):
            assert as_judge(cast.judge, report()).status_code == 201

    clock.hours = 3.1
    assert as_judge(cast.judge, report()).status_code == 429
    clock.hours = 24.5
    assert as_judge(cast.judge, report()).status_code == 201


def test_the_success_row_is_written_before_the_answer(world, cast, switched_on, monkeypatch):
    """Async routes wait for the insert (domain/audit.py): a row handed to a background task could be lost."""
    waited_for = []

    def submit(row):
        waited_for.append(audit._deferred.get() is not None)
        return audit._persist(row)

    monkeypatch.setattr(audit, "_submit", submit)

    assert as_judge(cast.judge, report()).status_code == 201
    assert waited_for == [True]


def test_the_description_never_reaches_a_log_or_an_audit_row(world, cast, switched_on, caplog):
    hearing_id, _ = hearing_of(world, cast.other_judge)
    caplog.set_level(logging.DEBUG)

    assert as_judge(cast.judge, report()).status_code == 201
    assert as_judge(cast.judge, report(hearing={"hearing_id": str(hearing_id)})).status_code == 404
    assert as_judge(cast.judge, report(description=TEXT + "\x00")).status_code == 422

    assert "select the reason" not in caplog.text
    assert all("select the reason" not in json.dumps(row.detail) for row in world.audit("feedback.submit"))


# --- the answer ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "impact", "issue_type", "priority"),
    [
        ("problem", "stuck", "Bug", "Highest"),
        ("problem", "slowed_down", "Bug", "High"),
        ("problem", "minor", "Bug", "Low"),
        ("problem", None, "Bug", None),
        ("idea", None, "Story", None),
        ("praise", None, "Task", None),
    ],
)
def test_the_answer_gives_the_tickets_type_and_priority_and_claims_no_ticket_or_alert_yet(
    world, cast, switched_on, kind, impact, issue_type, priority
):
    response = as_judge(cast.judge, report(kind=kind, impact=impact))

    assert response.status_code == 201, response.text
    assert response.json() == {
        "id": response.json()["id"],
        "issue_type": issue_type,
        "priority": priority,
        "ticket": None,
        "team_alerted": False,
    }
    (row,) = world.audit("feedback.submit")
    assert row.detail.get("impact") == impact


def test_without_the_pages_details_the_report_names_no_context(world, cast, switched_on, monkeypatch):
    handed_on = keep_what_is_handed_on(monkeypatch)

    assert as_judge(cast.judge, report(technical=None, may_contact=False)).status_code == 201

    ((sent, _),) = handed_on
    assert (sent.jurisdiction, sent.role, sent.technical, sent.hearing) == (None, None, None, None)
    assert sent.sender_id == cast.judge.user_id and sent.may_contact is False


# --- a screen recording -------------------------------------------------------------------------------


@pytest.mark.parametrize(("mime_type", "data"), [("video/webm", WEBM), ("video/mp4", MP4)])
def test_a_recording_follows_the_report_and_is_handed_on_with_it(
    world, cast, switched_on, monkeypatch, mime_type, data
):
    handed_on = keep_what_is_handed_on(monkeypatch)
    body = report(recording=recording(mime_type=mime_type))

    response = as_judge(cast.judge, with_recording(body, data))

    assert response.status_code == 201, response.text
    ((sent, recorded),) = handed_on
    assert recorded == data
    assert sent.recording == feedback.RecordingIn(mime_type=mime_type, duration_seconds=48.2, with_voice=True)
    (row,) = world.audit("feedback.submit")
    assert row.detail == {
        "kind": "problem",
        "recording": True,
        "duration_seconds": 48.2,
        "with_voice": True,
        "failed_calls": 1,
    }


def test_a_recording_too_big_to_keep_in_memory_is_handed_on_whole_from_disk(world, cast, switched_on, monkeypatch):
    monkeypatch.setattr(routes_feedback, "_RECORDING_IN_MEMORY_BYTES", 16)
    handed_on: list[tuple[bool, bytes]] = []

    def keep(report, recording):
        handed_on.append((recording._rolled, recording.read()))
        return feedback.HandedOn()

    monkeypatch.setattr(feedback, "hand_on", keep)
    data = WEBM + bytes(range(256)) * 4

    response = as_judge(cast.judge, with_recording(report(recording=recording()), data))

    assert response.status_code == 201, response.text
    assert handed_on == [(True, data)]


@pytest.mark.parametrize("kind", ["problem", "idea"])
def test_a_recording_alone_is_enough_for_a_problem_or_an_idea(world, cast, switched_on, monkeypatch, kind):
    handed_on = keep_what_is_handed_on(monkeypatch)
    body = report(kind=kind, description=" \u200b ", recording=recording(with_voice=False))

    assert as_judge(cast.judge, with_recording(body, WEBM)).status_code == 201

    ((sent, recorded),) = handed_on
    assert sent.description == "" and recorded == WEBM


@pytest.mark.parametrize(
    ("content", "content_type"),
    [
        pytest.param(json.dumps(report(recording=recording())), OCTET, id="described, without its bytes"),
        pytest.param(with_recording(report(recording=recording()), b"not a video at all"), OCTET, id="not a video"),
        pytest.param(
            with_recording(report(recording=recording(mime_type="video/mp4")), WEBM), OCTET, id="of another type"
        ),
        pytest.param(with_recording(report(), WEBM), OCTET, id="bytes no report describes"),
        pytest.param(json.dumps(report(recording=recording())), "application/json", id="described, in plain JSON"),
        pytest.param(
            with_recording(report(recording=recording()), WEBM), "application/json", id="bytes after plain JSON"
        ),
    ],
)
def test_a_recording_is_what_its_report_says_or_the_report_is_refused(world, cast, switched_on, content, content_type):
    response = as_judge(cast.judge, content, content_type=content_type)

    assert response.status_code == 422, response.text
    assert "select the reason" not in response.text and "not a video at all" not in response.text
    assert world.audit("feedback.submit") == []


def test_a_recording_over_its_limit_is_refused_as_soon_as_it_is_known(world, cast, switched_on, monkeypatch):
    monkeypatch.setattr(feedback, "MAX_RECORDING_BYTES", len(WEBM))
    body = report(recording=recording())
    headers = {**cast.judge.headers(JUDGE, "IAC"), "Content-Type": OCTET}

    def chunks():
        yield with_recording(body, WEBM)
        yield b"\x00"

    assert as_judge(cast.judge, with_recording(body, WEBM)).status_code == 201
    too_large = as_judge(cast.judge, with_recording(body, WEBM + b"\x00"))
    assert too_large.status_code == 413, too_large.text
    assert too_large.json()["detail"] == "The recording is too large."
    chunked = world.client.post("/api/feedback", content=chunks(), headers=headers)
    assert chunked.status_code == 413, chunked.text
    assert len(world.audit("feedback.submit")) == 1


def test_a_body_declared_over_the_limit_is_refused_by_its_recording_before_it_is_read(
    world, cast, switched_on, monkeypatch
):
    monkeypatch.setattr(feedback, "MAX_RECORDING_BYTES", len(WEBM))

    response = as_judge(cast.judge, with_recording(report(recording=recording()), WEBM + bytes(MAX_REPORT_BYTES + 2)))

    assert response.status_code == 413, response.text
    assert response.json()["detail"] == "The recording is too large."


def test_a_sender_who_goes_mid_recording_ends_the_request_as_a_refusal_not_an_error():
    async def stream():
        yield with_recording(report(recording=recording()), WEBM[:10])
        raise ClientDisconnect()

    gone = SimpleNamespace(headers={}, stream=stream)
    with pytest.raises(HTTPException) as refused:
        asyncio.run(routes_feedback._body_parts(gone, io.BytesIO(), framed=True))

    assert refused.value.status_code == 400


def test_a_report_over_its_limit_is_refused_though_a_recording_follows_it(world, cast, switched_on):
    text = json.dumps(report(recording=recording()))
    over = text + " " * (MAX_REPORT_BYTES - len(text.encode()) + 1)

    response = as_judge(cast.judge, with_recording(over, WEBM))

    assert response.status_code == 413, response.text
    assert response.json()["detail"] == "The report is too large."


def test_plain_json_is_read_whole_new_lines_and_all(world, cast, switched_on):
    response = as_judge(cast.judge, json.dumps(report(), indent=2), content_type="application/json")

    assert response.status_code == 201, response.text


# --- kept in BenchNotes -------------------------------------------------------------------------------


def kept(world) -> list[StoredFeedbackReport]:
    with Session(world.engine) as session:
        return list(session.exec(select(StoredFeedbackReport)))


def test_a_report_is_kept_as_the_api_knows_it(world, cast, switched_on, recordings):
    hearing_id, day_id = hearing_of(world, cast.judge)
    body = report(impact="stuck", hearing={"hearing_id": str(hearing_id), "day_id": str(day_id)})

    response = as_judge(cast.judge, body)

    assert response.status_code == 201, response.text
    (row,) = kept(world)
    assert row.id == UUID(response.json()["id"])
    assert (row.sender_id, row.may_contact, row.jurisdiction, row.role) == (cast.judge.user_id, True, "IAC", JUDGE)
    assert (row.kind, row.impact, row.description) == ("problem", "stuck", TEXT)
    assert (row.hearing_id, row.day_id, row.day_date, row.day_status) == (
        hearing_id,
        day_id,
        date(2026, 12, 3),
        "failed",
    )
    assert row.technical == technical()
    assert row.api_version == APP_VERSION
    assert row.recording_blob is None and row.recording_bytes is None and row.recording_seconds is None
    assert recordings.blobs == {}


def test_without_the_pages_details_a_report_is_kept_without_a_context(world, cast, switched_on):
    assert as_judge(cast.judge, report(kind="idea", technical=None, may_contact=False)).status_code == 201

    (row,) = kept(world)
    assert (row.kind, row.impact, row.may_contact) == ("idea", None, False)
    assert (row.jurisdiction, row.role, row.technical, row.hearing_id) == (None, None, None, None)


@pytest.mark.parametrize(("mime_type", "data", "extension"), [("video/webm", WEBM, "webm"), ("video/mp4", MP4, "mp4")])
def test_a_recording_is_kept_beside_its_report(world, cast, switched_on, recordings, mime_type, data, extension):
    body = report(recording=recording(mime_type=mime_type, with_voice=False))

    response = as_judge(cast.judge, with_recording(body, data))

    assert response.status_code == 201, response.text
    name = f"feedback/{response.json()['id']}.{extension}"
    (row,) = kept(world)
    assert (row.recording_blob, row.recording_mime_type, row.recording_seconds, row.recording_with_voice) == (
        name,
        mime_type,
        48.2,
        False,
    )
    assert row.recording_bytes == len(data)
    assert (recordings.blobs[name].data, recordings.blobs[name].content_type) == (data, mime_type)


def test_a_recording_on_disk_is_kept_whole_and_handed_on_whole_after(world, cast, switched_on, recordings, monkeypatch):
    monkeypatch.setattr(routes_feedback, "_RECORDING_IN_MEMORY_BYTES", 16)
    monkeypatch.setattr(feedback_store, "_READ_BYTES", 100)
    handed_on = keep_what_is_handed_on(monkeypatch)
    data = WEBM + bytes(range(256)) * 4

    response = as_judge(cast.judge, with_recording(report(recording=recording()), data))

    assert response.status_code == 201, response.text
    (stored,) = recordings.blobs.values()
    assert stored.data == data
    ((_, recorded),) = handed_on
    assert recorded == data


def test_a_report_whose_recording_cannot_be_kept_is_refused_and_nothing_of_it_is_kept(
    world, cast, switched_on, recordings, monkeypatch
):
    handed_on = keep_what_is_handed_on(monkeypatch)
    recordings.refuse_writes = True

    response = as_judge(cast.judge, with_recording(report(recording=recording()), WEBM))

    assert response.status_code == 503, response.text
    assert response.json()["detail"] == "The report could not be sent. Try again."
    assert (kept(world), recordings.blobs, handed_on) == ([], {}, [])
    (row,) = world.audit("feedback.submit")
    assert (row.outcome, row.object_type, row.detail["reason"]) == ("failed", "feedback", "not_kept")


def test_a_recording_stored_though_storing_it_seemed_to_fail_is_deleted_again(
    world, cast, switched_on, recordings, monkeypatch
):
    handed_on = keep_what_is_handed_on(monkeypatch)
    recordings.fail_after_writing = True

    response = as_judge(cast.judge, with_recording(report(recording=recording()), WEBM))

    assert response.status_code == 503, response.text
    assert (kept(world), recordings.blobs, handed_on) == ([], {}, [])


def test_a_report_that_cannot_be_kept_takes_its_recording_with_it_and_logs_none_of_its_text(
    world, cast, switched_on, recordings, monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)

    def refuse(row):
        raise IntegrityError(f"INSERT INTO feedback_report VALUES ({row.description!r})", None, Exception())

    monkeypatch.setattr(feedback_store, "_insert", refuse)

    response = as_judge(cast.judge, with_recording(report(recording=recording()), WEBM))

    assert response.status_code == 503, response.text
    assert recordings.blobs == {}
    assert "select the reason" not in caplog.text
    (row,) = world.audit("feedback.submit")
    assert row.outcome == "failed"
    assert row.detail == {
        "kind": "problem",
        "recording": True,
        "duration_seconds": 48.2,
        "with_voice": True,
        "failed_calls": 1,
        "reason": "not_kept",
    }


def test_a_recording_left_behind_by_a_report_that_was_not_kept_is_logged_without_its_text(
    world, cast, switched_on, recordings, monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)

    def refuse(row):
        raise OSError(row.description)

    monkeypatch.setattr(feedback_store, "_insert", refuse)
    recordings.refuse_deletes = True

    response = as_judge(cast.judge, with_recording(report(recording=recording()), WEBM))

    assert response.status_code == 503, response.text
    assert len(recordings.blobs) == 1
    assert "A feedback recording was left behind" in caplog.text
    assert "select the reason" not in caplog.text

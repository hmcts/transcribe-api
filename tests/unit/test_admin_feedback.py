"""Feedback reports in Admin (DIAAT-461): GET /api/admin/feedback and a report's recording, through the real
routes with real tokens.

Only a SystemAdministrator, acting as one, may read them. The reports kept are listed newest first, a kind at
a time if asked, with how many are kept of each kind; a report past the retention period is not kept, whether
or not the worker has deleted it yet. A recording is played whole or a byte range at a time. Every read is
audited, with what was asked for and never what a report says.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlmodel import Session, SQLModel

from tests.unit import auth_fixtures as af
from tests.unit.admin_fixtures import JUDGE, SYSTEM, make_world
from tests.unit.feedback_fixtures import fake_recordings
from tests.unit.recording.unit import async_upload_helpers  # noqa: F401 -- stores JSONB as JSON on SQLite
from transcribe_api.domain import feedback_store
from transcribe_api.domain.models_dictation import StoredFeedbackReport, User
from transcribe_api.runtime import settings_dictation

pytestmark = pytest.mark.real_jurisdictions

NOW = datetime.now(UTC)
TEXT = "The transcript stopped at 10:42 -- <b>again</b>"
WEBM = b"\x1a\x45\xdf\xa3" + bytes(range(60))
TECHNICAL = {"page": "/hearings/:id", "browser": {"name": "Edge", "major": 131}, "failed_calls": []}


@pytest.fixture
def recordings(monkeypatch):
    return fake_recordings(monkeypatch)


@pytest.fixture
def world(jurisdiction_db, monkeypatch, recordings):
    SQLModel.metadata.create_all(jurisdiction_db, tables=[StoredFeedbackReport.__table__])
    yield make_world(jurisdiction_db, monkeypatch)
    af.unstub_entra()


@pytest.fixture
def retention(monkeypatch):
    def keep_for(days: int) -> None:
        monkeypatch.setenv("FEEDBACK_RETENTION_DAYS", str(days))
        settings_dictation.get_settings.cache_clear()

    yield keep_for
    settings_dictation.get_settings.cache_clear()


@pytest.fixture
def cast(world):
    return type(
        "Cast",
        (),
        {
            "judge": world.person("Ivy Judge", ("IAC", JUDGE), email="ivy.judge@example.test"),
            "admin": world.person("Sam Admin", sysadmin=True, email="sam.admin@example.test"),
            "both": world.person("Bea Both", ("IAC", JUDGE), sysadmin=True, email="bea.both@example.test"),
        },
    )


def keep(world, sender, *, received_at: datetime = NOW, recording: bytes | None = None, **fields) -> UUID:
    """A report kept as POST /api/feedback keeps one: a problem from ``sender``, and ``recording`` stored."""
    report_id = uuid4()
    blob = None
    if recording is not None:
        blob = f"feedback/{report_id}.webm"
        world.recordings.add(blob, recording, last_modified=received_at)
    row = StoredFeedbackReport(
        id=report_id,
        received_at=received_at,
        sender_id=sender.user_id,
        may_contact=fields.pop("may_contact", True),
        kind=fields.pop("kind", "problem"),
        description=fields.pop("description", TEXT),
        recording_blob=blob,
        recording_mime_type=None if blob is None else "video/webm",
        recording_seconds=None if blob is None else 48.2,
        recording_with_voice=None if blob is None else True,
        recording_bytes=None if blob is None else len(recording),
        api_version="0.0.999",
        **fields,
    )
    with Session(world.engine) as session:
        session.add(row)
        session.commit()
    return report_id


@pytest.fixture(autouse=True)
def _recordings_in_world(world, recordings):
    world.recordings = recordings


def read(person, **params):
    return person.get("/api/admin/feedback", params=params)


def play(person, report_id, **headers):
    return person.world.client.get(
        f"/api/admin/feedback/{report_id}/recording", headers={**person.headers(None, None), **headers}
    )


# --- who may read them --------------------------------------------------------------------------------


def test_only_a_system_administrator_acting_as_one_may_read_reports_or_play_a_recording(world, cast):
    report_id = keep(world, cast.judge, recording=WEBM)

    assert read(cast.admin).status_code == 200
    assert read(cast.both).status_code == 200
    assert play(cast.admin, report_id).status_code == 200
    for refused in (
        read(cast.judge),
        cast.both.get("/api/admin/feedback", role=JUDGE, jurisdiction="IAC"),
        cast.judge.get(f"/api/admin/feedback/{report_id}/recording", role=JUDGE, jurisdiction="IAC"),
    ):
        assert refused.status_code == 403, refused.text
        assert refused.json()["detail"]["code"] == "permission_denied"
    assert world.client.get("/api/admin/feedback").status_code == 401


# --- the list -----------------------------------------------------------------------------------------


def test_the_reports_kept_are_listed_newest_first_with_how_many_of_each_kind(world, cast, retention):
    retention(30)
    older = keep(world, cast.judge, received_at=NOW - timedelta(days=2), kind="praise", description="Thank you")
    newest = keep(
        world,
        cast.judge,
        received_at=NOW - timedelta(minutes=1),
        impact="stuck",
        jurisdiction="IAC",
        role=JUDGE,
        hearing_id=UUID(int=7),
        day_id=UUID(int=8),
        day_date=date(2026, 12, 3),
        day_status="failed",
        technical=TECHNICAL,
        recording=WEBM,
    )
    middle = keep(world, cast.admin, received_at=NOW - timedelta(hours=3), kind="idea", may_contact=False)

    response = read(cast.admin)

    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    body = response.json()
    assert [report["id"] for report in body["reports"]] == [str(newest), str(middle), str(older)]
    assert body["counts"] == {"all": 3, "problem": 1, "idea": 1, "praise": 1}
    assert (body["page"], body["page_size"], body["retention_days"]) == (1, 50, 30)
    first = body["reports"][0]
    assert first == {
        "id": str(newest),
        "received_at": first["received_at"],
        "sender": {"name": cast.judge.name, "email": "ivy.judge@example.test"},
        "may_contact": True,
        "kind": "problem",
        "impact": "stuck",
        "description": TEXT,
        "jurisdiction": "IAC",
        "role": JUDGE,
        "hearing_id": str(UUID(int=7)),
        "day_id": str(UUID(int=8)),
        "recording": {"mime_type": "video/webm", "duration_seconds": 48.2, "with_voice": True},
        "technical": TECHNICAL,
    }
    assert body["reports"][2]["recording"] is None and body["reports"][2]["technical"] is None


def test_a_senders_email_is_given_only_if_they_may_be_contacted(world, cast):
    keep(world, cast.judge, may_contact=False)

    (report,) = read(cast.admin).json()["reports"]

    assert report["sender"] == {"name": cast.judge.name, "email": None}
    assert report["may_contact"] is False


def test_a_sender_without_a_name_is_not_named_by_their_email(world, cast):
    with Session(world.engine) as session:
        sender = session.get(User, cast.judge.user_id)
        sender.name = sender.preferred_name = None
        session.add(sender)
        session.commit()
    keep(world, cast.judge, may_contact=False)
    keep(world, cast.judge, received_at=NOW - timedelta(minutes=1))

    not_to_contact, to_contact = read(cast.admin).json()["reports"]

    assert not_to_contact["sender"] == {"name": None, "email": None}
    assert to_contact["sender"] == {"name": None, "email": "ivy.judge@example.test"}


def test_a_kind_lists_only_that_kind_and_the_counts_are_of_every_kind(world, cast):
    problem = keep(world, cast.judge)
    keep(world, cast.judge, kind="idea")

    body = read(cast.admin, kind="problem").json()

    assert [report["id"] for report in body["reports"]] == [str(problem)]
    assert body["counts"] == {"all": 2, "problem": 1, "idea": 1, "praise": 0}
    assert read(cast.admin, kind="complaint").status_code == 422


def test_reports_are_read_a_page_at_a_time(world, cast):
    ids = [keep(world, cast.judge, received_at=NOW - timedelta(minutes=minutes)) for minutes in range(5)]

    second = read(cast.admin, page=2, page_size=2).json()

    assert [report["id"] for report in second["reports"]] == [str(ids[2]), str(ids[3])]
    assert second["counts"]["all"] == 5
    assert read(cast.admin, page=0).status_code == 422
    assert read(cast.admin, page=10_001).status_code == 422
    assert read(cast.admin, page_size=201).status_code == 422


def test_a_report_past_the_retention_period_is_not_kept_though_not_deleted_yet(world, cast, retention):
    retention(7)
    kept = keep(world, cast.judge, received_at=NOW - timedelta(days=6, hours=23))
    expired = keep(world, cast.judge, received_at=NOW - timedelta(days=7, minutes=1), recording=WEBM)

    body = read(cast.admin).json()

    assert [report["id"] for report in body["reports"]] == [str(kept)]
    assert (body["counts"]["all"], body["retention_days"]) == (1, 7)
    assert play(cast.admin, expired).status_code == 404


def test_each_read_is_audited_with_what_was_asked_and_never_what_a_report_says(world, cast):
    keep(world, cast.judge)
    keep(world, cast.judge, kind="idea")

    read(cast.admin)
    read(cast.admin, kind="idea", page=1)

    first, second = world.audit("feedback.view")
    assert (first.outcome, first.user_id, first.object_type) == ("success", str(cast.admin.user_id), "feedback")
    assert first.detail == {"kind": "all", "page": 1, "shown": 2}
    assert second.detail == {"kind": "idea", "page": 1, "shown": 1}
    assert first.active_role == SYSTEM
    assert "10:42" not in json.dumps([first.detail, second.detail])


# --- a recording --------------------------------------------------------------------------------------


def test_a_recording_is_played_whole_as_its_type_and_the_play_is_audited(world, cast):
    report_id = keep(world, cast.judge, recording=WEBM)

    response = play(cast.admin, report_id)

    assert response.status_code == 200, response.text
    assert response.content == WEBM
    assert response.headers["content-type"] == "video/webm"
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["cache-control"] == "no-store"
    (row,) = world.audit("feedback.play")
    assert (row.outcome, row.object_type, row.object_id) == ("success", "feedback", str(report_id))
    assert row.detail == {"partial": False}


def test_a_recording_is_played_a_byte_range_at_a_time(world, cast):
    report_id = keep(world, cast.judge, recording=WEBM)

    response = play(cast.admin, report_id, Range="bytes=4-13")

    assert response.status_code == 206, response.text
    assert response.content == WEBM[4:14]
    assert response.headers["content-range"] == f"bytes 4-13/{len(WEBM)}"
    assert response.headers["content-length"] == "10"
    (row,) = world.audit("feedback.play")
    assert row.detail == {"partial": True}


def test_a_range_outside_the_recording_is_refused(world, cast):
    report_id = keep(world, cast.judge, recording=WEBM)

    response = play(cast.admin, report_id, Range=f"bytes={len(WEBM)}-")

    assert response.status_code == 416
    assert response.headers["content-range"] == f"bytes */{len(WEBM)}"
    (row,) = world.audit("feedback.play")
    assert (row.outcome, row.object_id, row.detail) == ("failed", str(report_id), {"reason": "http_416"})


def test_there_is_no_recording_to_play_for_an_unknown_report_one_without_or_one_whose_blob_is_gone(world, cast):
    unknown = uuid4()
    without = keep(world, cast.judge)
    gone = keep(world, cast.judge, recording=WEBM)
    world.recordings.blobs.clear()

    for report_id in (unknown, without, gone):
        response = play(cast.admin, report_id)
        assert response.status_code == 404, response.text
        assert response.json()["detail"] == "Recording not found"
    assert [(row.outcome, row.object_id, row.detail) for row in world.audit("feedback.play")] == [
        ("failed", str(report_id), {"reason": "http_404"}) for report_id in (unknown, without, gone)
    ]


def test_a_play_the_storage_fails_is_audited_as_failed(world, cast, monkeypatch):
    report_id = keep(world, cast.judge, recording=WEBM)

    async def storage_down(_blob_name):
        raise OSError("The storage is unavailable")

    monkeypatch.setattr(feedback_store, "recording_size", storage_down)

    assert play(cast.admin, report_id).status_code == 500
    (row,) = world.audit("feedback.play")
    assert (row.outcome, row.detail) == ("failed", {"reason": "error"})

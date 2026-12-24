"""DIAAT-554 part d (D30, D38): a hearing's workspace, the notes, My notes and Details answers kept with it.

``GET``, ``PUT`` and ``DELETE /api/hearing-records/{id}/workspace`` through the real application on SQLite: the first
save makes the row (revision 0), each later one adds 1; without ``base_revision`` the last write wins (autosave is as
the live draft's), with one a stale revision is refused and nothing is written; the body is read as octet-stream or
JSON and refused over the limit; the hearing must be the caller's (R3); the flag and the retention guard of D38 hold
the reading and writing off (a clear is always possible); the share lock on the jurisdiction's document content is
taken; the three counts and ``has_content`` are written by every save; the hearing becomes durable; a hearing deleted
takes its workspace; the live draft is untouched.

The part of the unit that protects what a stored answer needs (a content-list item, a template version) is in
tests/unit/test_jurisdiction_templates_api.py; the migration is tests/unit/test_migration_hearing_workspace.py.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete as sa_delete
from sqlmodel import Session, select

from tests.unit.jurisdiction_fixtures import IAC_JURISDICTION_ID
from tests.unit.recording.blob_stores import install_memory_blob_storage
from tests.unit.recording.unit.async_upload_helpers import USER_ID, add_job, new_engine
from transcribe_api.documents import content_loader
from transcribe_api.domain import audit, audit_recording, hearings
from transcribe_api.domain.auth import dependencies_dictation, dependencies_recording
from transcribe_api.domain.auth.app_token import Context
from transcribe_api.domain.auth.auth_models_dictation import AuthenticatedUser as DictationUser
from transcribe_api.domain.auth.auth_models_recording import AuthenticatedUser as RecordingUser
from transcribe_api.domain.models_dictation import AuditLog, LiveTranscriptDraft
from transcribe_api.domain.models_recording import Hearing, HearingWorkspace, JobStatus, SpeechBatchJob, User
from transcribe_api.runtime import settings_dictation
from transcribe_api.runtime.db_recording import get_session

OTHER_USER = UUID("00000000-0000-4000-8000-0000000000b2")
OTHER_JURISDICTION = UUID("00000000-0000-4000-8000-0000000000c3")
T0 = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
OCTET = {"Content-Type": "application/octet-stream"}
JSON_TYPE = {"Content-Type": "application/json"}

ENTRY = {"speaker": "Judge", "text": "The appellant gave evidence", "timestamp": "10:01:02"}
TRANSCRIPT = {"background": [ENTRY], "facts": []}
FORM = {"notes": "<p>My note</p>", "template": {"id": str(uuid4()), "values": {"Reference": "PA/1"}}}


# --- the application, a database and what is in it ---------------------------------------------------------------


@pytest.fixture
def engine(tmp_path):
    engine = new_engine(tmp_path / "hearing-workspace.db")
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def records_on(monkeypatch):
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("HEARING_RECORDS", "true")
    settings_dictation.get_settings.cache_clear()
    yield
    settings_dictation.get_settings.cache_clear()


@pytest.fixture
def app(engine, monkeypatch):
    from transcribe_api.api import routes_hearing_records
    from transcribe_api.api.app import create_app
    from transcribe_api.api.routes_recording import limiter
    from transcribe_api.runtime import db_connection

    install_memory_blob_storage(monkeypatch)
    limiter.reset()
    monkeypatch.setattr(audit, "get_engine", lambda: engine)
    monkeypatch.setattr(audit_recording, "_insert", lambda rows: None)
    monkeypatch.setattr(routes_hearing_records, "get_engine", lambda: engine)
    monkeypatch.setattr(db_connection, "get_engine", lambda: engine)

    def session():
        with Session(engine) as s:
            yield s

    application = create_app()
    application.dependency_overrides[get_session] = session
    _act_as(application)
    return application


def _act_as(application, role: str = "Judge") -> None:
    db_user = User(id=USER_ID, azure_user_id=f"oid-{USER_ID}", email="judge@example.test", role=role, name="Ivy Judge")
    ctx = Context("IAC", role)
    application.dependency_overrides[dependencies_dictation.get_current_user] = lambda: DictationUser(
        db_user=db_user, ctx=ctx
    )
    application.dependency_overrides[dependencies_recording.get_current_user] = lambda: RecordingUser(
        db_user=db_user, ctx=ctx
    )


@pytest.fixture
def client(app) -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


def _hearing(engine, *, user_id: UUID = USER_ID, jurisdiction_id: UUID = IAC_JURISDICTION_ID, **columns) -> UUID:
    hearing = Hearing(
        user_id=user_id,
        jurisdiction_id=jurisdiction_id,
        metadata_={"case_reference": "PA/01234/2026"},
        created_datetime=T0,
        last_activity_at=T0,
        updated_datetime=T0,
        **columns,
    )
    with Session(engine) as session:
        session.add(hearing)
        session.commit()
        return hearing.id


def _url(hearing_id) -> str:
    return f"/api/hearing-records/{hearing_id}/workspace"


def _put(client, hearing_id, *, transcript=None, form_data=None, headers=OCTET, **extra):
    body = {
        "transcript": TRANSCRIPT if transcript is None else transcript,
        "form_data": FORM if form_data is None else form_data,
        **extra,
    }
    return client.put(_url(hearing_id), content=json.dumps(body), headers=headers)


def _workspace(engine, hearing_id) -> HearingWorkspace | None:
    with Session(engine) as session:
        return session.get(HearingWorkspace, UUID(str(hearing_id)))


def _workspaces(engine) -> list[HearingWorkspace]:
    with Session(engine) as session:
        return list(session.exec(select(HearingWorkspace)).all())


def _hearing_row(engine, hearing_id) -> Hearing | None:
    with Session(engine) as session:
        return session.get(Hearing, UUID(str(hearing_id)))


def _audit(engine, *events: str) -> list[AuditLog]:
    with Session(engine) as session:
        rows = session.exec(select(AuditLog).order_by(AuditLog.timestamp)).all()
    return [row for row in rows if not events or row.event_type in events]


def _everything(engine) -> list:
    """Every workspace and hearing, for 'nothing was written'."""
    with Session(engine) as session:
        return [
            *sorted(
                (str(w.hearing_id), w.revision, w.transcript, w.form_data, w.updated_datetime)
                for w in session.exec(select(HearingWorkspace)).all()
            ),
            *sorted(
                (str(h.id), h.durable, h.last_activity_at, h.updated_datetime)
                for h in session.exec(select(Hearing)).all()
            ),
        ]


# --- the first save, a read, a replacement ------------------------------------------------------------------------


def test_there_is_nothing_before_the_first_save(client, engine):
    hearing_id = _hearing(engine)

    response = client.get(_url(hearing_id))

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "no_workspace"
    assert _workspaces(engine) == []


def test_the_first_save_makes_the_workspace_at_revision_0_and_it_reads_back_as_given(client, engine):
    hearing_id = _hearing(engine)

    saved = _put(client, hearing_id)

    assert saved.status_code == 200, saved.text
    assert saved.json()["revision"] == 0
    assert datetime.fromisoformat(saved.json()["saved_at"]).tzinfo is not None
    read = client.get(_url(hearing_id))
    assert read.status_code == 200
    assert read.json() == {
        "hearing_id": str(hearing_id),
        "transcript": TRANSCRIPT,
        "form_data": FORM,
        "revision": 0,
        "saved_at": saved.json()["saved_at"],
    }
    row = _workspace(engine, hearing_id)
    assert (row.updated_by, row.revision) == (USER_ID, 0)


def test_a_save_replaces_what_was_there_and_the_revision_goes_up_by_one(client, engine):
    hearing_id = _hearing(engine)
    assert _put(client, hearing_id).json()["revision"] == 0

    second = _put(client, hearing_id, transcript={"background": []}, form_data={"notes": "<p>Changed</p>"})
    third = _put(client, hearing_id, transcript={}, form_data={})

    assert (second.status_code, second.json()["revision"]) == (200, 1)
    assert (third.status_code, third.json()["revision"]) == (200, 2)
    read = client.get(_url(hearing_id)).json()
    assert (read["transcript"], read["form_data"], read["revision"]) == ({}, {}, 2)
    assert len(_workspaces(engine)) == 1  # one row per hearing


def test_the_stored_bodies_are_exactly_what_was_sent_text_and_all(client, engine):
    hearing_id = _hearing(engine)
    transcript = {
        "box:Facts": [
            {"speaker": "Judge", "text": "select the reason from — <u>why</u> {{Tag}} café", "timestamp": "1"}
        ]
    }
    form = {"notes": "<p>--</p>", "keptAnswers": {"Old": ["a", "b"]}, "unknown_key": {"nested": [1, 2.5, None, True]}}

    assert _put(client, hearing_id, transcript=transcript, form_data=form).status_code == 200

    read = client.get(_url(hearing_id)).json()
    assert (read["transcript"], read["form_data"]) == (transcript, form)


def test_nothing_has_to_be_answered_to_save_a_transcript_or_the_reverse(client, engine):
    """S-4.1: a judge who has not filled Details can still dictate; and answers can be saved with no dictation."""
    dictating = _hearing(engine)
    answering = _hearing(engine)

    assert _put(client, dictating, form_data={}).status_code == 200
    assert (
        _put(
            client, answering, transcript={}, form_data={"template": {"id": str(uuid4()), "values": {"A": "x"}}}
        ).status_code
        == 200
    )

    assert _workspace(engine, dictating).has_content is True
    assert _workspace(engine, answering).has_content is True
    assert _workspace(engine, dictating).form_data == {}


def test_a_save_has_no_age_limit_unlike_the_live_draft(client, engine):
    hearing_id = _hearing(engine)
    _put(client, hearing_id)
    with Session(engine) as session:
        old = datetime.now(UTC) - timedelta(days=400)
        row = session.get(HearingWorkspace, hearing_id)
        row.updated_datetime = old
        row.created_datetime = old
        session.add(row)
        session.commit()

    read = client.get(_url(hearing_id))

    assert read.status_code == 200 and read.json()["transcript"] == TRANSCRIPT
    assert _workspace(engine, hearing_id) is not None


# --- base_revision -----------------------------------------------------------------------------------------------


def test_a_save_that_names_the_stored_revision_is_made(client, engine):
    hearing_id = _hearing(engine)
    _put(client, hearing_id)

    response = _put(client, hearing_id, form_data={"notes": "<p>b</p>"}, base_revision=0)

    assert (response.status_code, response.json()["revision"]) == (200, 1)
    assert _workspace(engine, hearing_id).form_data == {"notes": "<p>b</p>"}


def test_a_stale_base_revision_is_refused_with_the_stored_one_and_nothing_is_written(client, engine):
    hearing_id = _hearing(engine)
    _put(client, hearing_id)
    _put(client, hearing_id, form_data={"notes": "<p>other tab</p>"})
    before = _everything(engine)

    response = _put(client, hearing_id, form_data={"notes": "<p>mine</p>"}, base_revision=0)

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "workspace_changed",
        "message": "This hearing was saved somewhere else since you opened it.",
        "revision": 1,
    }
    assert _everything(engine) == before
    assert len(_audit(engine, "hearing.edit")) == 1  # the creation only: a refusal writes no row


def test_a_base_revision_ahead_of_the_stored_one_is_refused_too(client, engine):
    hearing_id = _hearing(engine)
    _put(client, hearing_id)

    response = _put(client, hearing_id, base_revision=5)

    assert (response.status_code, response.json()["detail"]["revision"]) == (409, 0)


def test_a_base_revision_with_no_stored_row_is_refused_the_row_was_cleared_elsewhere(client, engine):
    hearing_id = _hearing(engine)

    response = _put(client, hearing_id, base_revision=0)

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "workspace_changed" and response.json()["detail"]["revision"] is None
    assert _workspaces(engine) == []


def test_a_second_save_with_the_same_base_revision_loses(client, engine):
    """Two tabs read revision 0; the first to save wins and the second is told."""
    hearing_id = _hearing(engine)
    _put(client, hearing_id)

    first = _put(client, hearing_id, form_data={"notes": "<p>tab one</p>"}, base_revision=0)
    second = _put(client, hearing_id, form_data={"notes": "<p>tab two</p>"}, base_revision=0)

    assert (first.status_code, second.status_code) == (200, 409)
    assert _workspace(engine, hearing_id).form_data == {"notes": "<p>tab one</p>"}


def test_without_base_revision_the_last_write_wins_as_the_live_draft_does(client, engine):
    hearing_id = _hearing(engine)
    _put(client, hearing_id)
    _put(client, hearing_id, form_data={"notes": "<p>one</p>"})

    last = _put(client, hearing_id, form_data={"notes": "<p>two</p>"})  # knows nothing of the revision

    assert last.status_code == 200
    assert _workspace(engine, hearing_id).form_data == {"notes": "<p>two</p>"}


def test_a_negative_or_non_integer_base_revision_is_422(client, engine):
    hearing_id = _hearing(engine)

    assert _put(client, hearing_id, base_revision=-1).status_code == 422
    assert _put(client, hearing_id, base_revision="1").status_code == 422
    assert _put(client, hearing_id, base_revision=1.5).status_code == 422
    assert _put(client, hearing_id, base_revision=True).status_code == 422
    assert _workspaces(engine) == []


# --- the body ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("headers", [OCTET, JSON_TYPE], ids=["octet-stream", "json"])
def test_the_body_is_read_as_octet_stream_for_the_waf_or_as_json(client, engine, headers):
    hearing_id = _hearing(engine)

    assert _put(client, hearing_id, headers=headers).status_code == 200
    assert _workspace(engine, hearing_id).transcript == TRANSCRIPT


def test_another_content_type_is_415(client, engine):
    hearing_id = _hearing(engine)

    response = client.put(_url(hearing_id), content="x", headers={"Content-Type": "text/plain"})

    assert response.status_code == 415
    assert _workspaces(engine) == []


@pytest.mark.parametrize(
    "body",
    [
        {"transcript": [], "form_data": {}},
        {"transcript": {}, "form_data": "<p>"},
        {"transcript": {}},
        {"form_data": {}},
        {"transcript": {}, "form_data": {}, "extra": 1},
    ],
    ids=["transcript-list", "form-string", "no-form", "no-transcript", "extra-key"],
)
def test_a_body_that_is_not_a_workspace_is_422_and_does_not_echo_what_was_sent(client, engine, body):
    hearing_id = _hearing(engine)
    body = {**body, "marker": "secret words"} if "extra" in body else body

    response = client.put(_url(hearing_id), content=json.dumps(body), headers=OCTET)

    assert response.status_code == 422
    assert "secret words" not in response.text
    assert _workspaces(engine) == []


def test_a_body_over_the_limit_is_413_workspace_too_large_and_nothing_is_written(client, engine, monkeypatch):
    from transcribe_api.api import routes_hearing_records

    hearing_id = _hearing(engine)
    _put(client, hearing_id)
    before = _everything(engine)
    monkeypatch.setattr(routes_hearing_records, "MAX_WORKSPACE_BYTES", 200)

    over = _put(
        client, hearing_id, transcript={"background": [{"speaker": "Judge", "text": "word " * 100, "timestamp": "1"}]}
    )

    assert over.status_code == 413
    assert over.json()["detail"]["code"] == "workspace_too_large"
    assert _everything(engine) == before
    # A small one still goes through.
    assert (
        client.put(_url(hearing_id), content=json.dumps({"transcript": {}, "form_data": {}}), headers=OCTET).status_code
        == 200
    )


def test_the_limit_is_8_megabytes():
    from transcribe_api.api import routes_hearing_records

    assert hearings.MAX_WORKSPACE_BYTES == routes_hearing_records.MAX_WORKSPACE_BYTES == 8 * 1024 * 1024


def test_a_body_of_nearly_the_limit_is_saved(client, engine):
    hearing_id = _hearing(engine)
    big = {"background": [{"speaker": "Judge", "text": "word " * 800_000, "timestamp": "1"}]}  # about 4 MB

    response = _put(client, hearing_id, transcript=big, form_data={})

    assert response.status_code == 200, response.text[:200]
    assert _workspace(engine, hearing_id).notes_words == 800_000


# --- delete ------------------------------------------------------------------------------------------------------


def test_a_clear_deletes_the_workspace_and_is_audited_and_the_hearing_stays(client, engine):
    hearing_id = _hearing(engine)
    _put(client, hearing_id)

    response = client.delete(_url(hearing_id))

    assert response.status_code == 204 and response.content == b""
    assert _workspace(engine, hearing_id) is None
    assert client.get(_url(hearing_id)).json()["detail"]["code"] == "no_workspace"
    row = _hearing_row(engine, hearing_id)
    assert row is not None and row.durable is True  # the hearing is the judge's still; durable never reverts
    cleared = [r for r in _audit(engine, "hearing.edit") if r.detail == {"kind": "workspace_cleared"}]
    assert len(cleared) == 1
    assert (cleared[0].outcome, cleared[0].user_id, cleared[0].object_type, cleared[0].object_id) == (
        "success",
        str(USER_ID),
        "hearing",
        str(hearing_id),
    )


def test_clearing_is_idempotent_and_a_clear_with_nothing_to_clear_writes_no_audit_row(client, engine):
    hearing_id = _hearing(engine)
    before = _everything(engine)

    first = client.delete(_url(hearing_id))
    second = client.delete(_url(hearing_id))

    assert (first.status_code, second.status_code) == (204, 204)
    assert _everything(engine) == before
    assert _audit(engine, "hearing.edit") == []


def test_after_a_clear_the_next_save_goes_on_from_the_cleared_revision(client, engine):
    hearing_id = _hearing(engine)
    _put(client, hearing_id)
    _put(client, hearing_id)
    client.delete(_url(hearing_id))

    assert _put(client, hearing_id).json()["revision"] == 2
    created = [r for r in _audit(engine, "hearing.edit") if r.detail == {"kind": "workspace_created"}]
    assert len(created) == 2  # made, cleared, made again


def test_a_tab_that_still_holds_cleared_work_cannot_write_over_the_work_saved_since(client, engine):
    """Every revision is used once in a hearing: were the new workspace to start at 0 again, the old tab's 0 would match."""
    hearing_id = _hearing(engine)
    held = _put(client, hearing_id, form_data={"notes": "<p>old</p>"}).json()["revision"]
    for _ in range(2):  # a second clear does not start again either
        client.delete(_url(hearing_id))
        _put(client, hearing_id, form_data={"notes": "<p>new</p>"})

    stale = _put(client, hearing_id, form_data={"notes": "<p>old, edited</p>"}, base_revision=held)

    assert (stale.status_code, stale.json()["detail"]["code"]) == (409, "workspace_changed")
    assert _workspace(engine, hearing_id).form_data == {"notes": "<p>new</p>"}


# --- audit -------------------------------------------------------------------------------------------------------


def test_the_first_save_is_audited_and_autosaves_are_not(client, engine):
    hearing_id = _hearing(engine)
    for text in ("<p>a</p>", "<p>b</p>", "<p>c secret words</p>"):
        _put(client, hearing_id, form_data={"notes": text})

    (row,) = _audit(engine, "hearing.edit")
    assert row.detail == {"kind": "workspace_created"}
    assert (row.outcome, row.user_id, row.object_type, row.object_id) == (
        "success",
        str(USER_ID),
        "hearing",
        str(hearing_id),
    )
    assert "secret" not in json.dumps(row.detail)  # controlled values only: never a word of it
    assert _audit(engine, "hearing.create") == []


def test_a_refused_save_is_not_audited_as_a_creation(client, engine):
    hearing_id = _hearing(engine)

    _put(client, hearing_id, base_revision=3)

    assert _audit(engine, "hearing.edit") == []


# --- the three counts, and the hearing -----------------------------------------------------------------------------


def test_every_save_writes_the_counts_and_has_content(client, engine):
    hearing_id = _hearing(engine)
    transcript = {
        "background": [{"speaker": "Judge", "text": "one two three", "timestamp": "1"}],
        "facts": [
            {"speaker": "Judge", "text": "four five", "timestamp": "2"},
            {"speaker": "J", "text": "", "timestamp": "3"},
        ],
        "evidence": [],
    }

    _put(client, hearing_id, transcript=transcript, form_data={"notes": "<p>six <b>seven</b></p><p>eight</p>"})

    row = _workspace(engine, hearing_id)
    assert (row.notes_words, row.notes_sections, row.has_content) == (8, 2, True)
    _put(client, hearing_id, transcript={}, form_data={})
    row = _workspace(engine, hearing_id)
    assert (row.notes_words, row.notes_sections, row.has_content) == (0, 0, False)  # a save with nothing in it


def test_the_table_holds_bodies_and_counts_only_no_text_of_its_own():
    columns = {c.name for c in HearingWorkspace.__table__.columns}
    assert columns == {
        "hearing_id",
        "transcript",
        "form_data",
        "revision",
        "notes_words",
        "notes_sections",
        "has_content",
        "created_datetime",
        "updated_datetime",
        "updated_by",
    }


def test_a_save_makes_the_hearing_durable_and_counts_as_activity(client, engine):
    hearing_id = _hearing(engine)
    assert _hearing_row(engine, hearing_id).durable is False

    _put(client, hearing_id)

    row = _hearing_row(engine, hearing_id)
    assert row.durable is True
    assert row.last_activity_at.replace(tzinfo=UTC) > T0 + timedelta(days=30)


def test_an_autosave_does_not_rewrite_the_hearing_row_every_few_seconds(client, engine):
    hearing_id = _hearing(engine)
    _put(client, hearing_id)
    first = _hearing_row(engine, hearing_id).last_activity_at

    _put(client, hearing_id)

    assert _hearing_row(engine, hearing_id).last_activity_at == first  # touch_activity: once in 30 seconds


def test_the_hearing_record_says_it_has_a_workspace(client, engine):
    hearing_id = _hearing(engine)
    assert client.get(f"/api/hearing-records/{hearing_id}").json()["has_workspace"] is False

    _put(client, hearing_id)
    assert client.get(f"/api/hearing-records/{hearing_id}").json()["has_workspace"] is True

    client.delete(_url(hearing_id))
    assert client.get(f"/api/hearing-records/{hearing_id}").json()["has_workspace"] is False


def test_a_job_from_before_hearings_is_stored_as_a_hearing_first(client, engine):
    day = add_job(
        engine,
        hearing_id=None,
        hearing_date=None,
        status=JobStatus.SUCCEEDED,
        created_datetime=T0,
        source_blob_path=None,
        jurisdiction_id=IAC_JURISDICTION_ID,
        metadata_={"case_reference": "PA/legacy"},
    )
    assert _hearing_row(engine, day.id) is None

    response = _put(client, day.id)

    assert response.status_code == 200, response.text
    hearing = _hearing_row(engine, day.id)
    assert (hearing.user_id, hearing.jurisdiction_id, hearing.metadata_, hearing.durable) == (
        USER_ID,
        IAC_JURISDICTION_ID,
        {"case_reference": "PA/legacy"},
        True,
    )
    with Session(engine) as session:
        assert session.get(SpeechBatchJob, day.id).hearing_id == day.id  # the day belongs to the stored hearing
    assert _workspace(engine, day.id).revision == 0
    assert client.get(_url(day.id)).json()["transcript"] == TRANSCRIPT


def test_a_legacy_job_with_nothing_saved_is_not_stored_by_a_read_or_a_clear(client, engine):
    day = add_job(engine, hearing_id=None, source_blob_path=None, jurisdiction_id=IAC_JURISDICTION_ID)

    assert client.get(_url(day.id)).json()["detail"]["code"] == "no_workspace"
    assert client.delete(_url(day.id)).status_code == 204
    assert _hearing_row(engine, day.id) is None


# --- workspace_counts ----------------------------------------------------------------------------------------------


def _entry(text, **more):
    return {"speaker": "Judge", "text": text, "timestamp": "1", **more}


@pytest.mark.parametrize(
    ("transcript", "form_data", "expected"),
    [
        ({}, {}, (0, 0, False)),
        ({"background": []}, {"notes": "", "template": {"id": "x", "values": {}}}, (0, 0, False)),
        # dictated entries: words in every entry, sections with at least one entry that has text
        ({"background": [_entry("one two")]}, {}, (2, 1, True)),
        ({"background": [_entry("one two")], "facts": [_entry("three")]}, {}, (3, 2, True)),
        ({"background": [_entry("one"), _entry("  two   three  ")], "facts": [_entry("")]}, {}, (3, 1, True)),
        ({"background": [_entry("   ")], "facts": [_entry("\n")]}, {}, (0, 0, False)),
        ({"box:Facts": [_entry("four words are here")]}, {}, (4, 1, True)),
        # notes: tags removed, entities decoded, blocks and line breaks separate words
        ({}, {"notes": "<p>one two</p>"}, (2, 0, True)),
        ({}, {"notes": "<p>one</p><p>two</p>"}, (2, 0, True)),
        ({}, {"notes": "one<br>two<br/>three"}, (3, 0, True)),
        ({}, {"notes": "<ul><li>a</li><li>b</li></ul>"}, (2, 0, True)),
        ({}, {"notes": "wor<b>d</b> <em>and</em>&nbsp;more&amp;more"}, (3, 0, True)),
        ({}, {"notes": '<p class="a b">  </p><p><br></p>'}, (0, 0, False)),
        ({}, {"notes": "<script>alert(1)</script>"}, (1, 0, True)),
        # both add up, the notes are not a section
        ({"background": [_entry("one two")]}, {"notes": "<p>three</p>"}, (3, 1, True)),
        # answers alone: has content, no words
        ({}, {"template": {"id": "x", "values": {"Reference": "PA/1"}}}, (0, 0, True)),
        ({}, {"template": {"id": "x", "values": {"Reference": "   ", "Issues": []}}}, (0, 0, False)),
        ({}, {"template": {"id": "x", "values": {"Issues": ["a"]}}}, (0, 0, True)),
        ({}, {"template": {"id": "x", "values": {"Attended": True}}}, (0, 0, True)),
        ({}, {"template": {"id": "x", "values": {"Attended": False}}}, (0, 0, True)),
        ({}, {"template": {"id": "x", "values": {"Reference": None}}}, (0, 0, False)),
        ({}, {"keptAnswers": {"Old": "kept from another template"}}, (0, 0, True)),
        ({}, {"keptAnswers": {"Old": ""}}, (0, 0, False)),
        # shapes it does not know count for nothing and never fail a save
        ({"background": "text"}, {}, (0, 0, False)),
        ({"background": [None, 3, "x", {"no": "text"}, {"text": 5}]}, {}, (0, 0, False)),
        ({}, {"notes": 5, "template": "x"}, (0, 0, False)),
        ({}, {"template": {"values": "x"}}, (0, 0, False)),
        ([], [], (0, 0, False)),
    ],
)
def test_the_counts_of_a_workspace(transcript, form_data, expected):
    counts = hearings.workspace_counts(transcript, form_data)

    assert (counts.words, counts.sections, counts.has_content) == expected


def test_counting_a_large_dictation_is_one_pass_over_its_text():
    transcript = {"background": [_entry("word " * 1000) for _ in range(500)]}

    counts = hearings.workspace_counts(transcript, {"notes": "<p>" + "note " * 1000 + "</p>"})

    assert (counts.words, counts.sections) == (500 * 1000 + 1000, 1)


@pytest.mark.parametrize("payload", ["<" * 1_000_000, "<p" * 500_000, "<a " * 300_000, "<p>" + "<" * 1_000_000])
def test_counting_notes_of_unclosed_tags_is_linear(payload):
    """``[^>]*`` made "<" * n quadratic (40k characters took a second, so one 8 MB note pinned a worker for hours)."""
    started = time.perf_counter()
    hearings.workspace_counts({}, {"notes": payload})

    assert time.perf_counter() - started < 1.0


def test_the_words_of_notes_with_stray_angle_brackets_are_still_counted():
    assert hearings.workspace_counts({}, {"notes": "<p>a < b</p><p>c <i>d</i> <</p>"}).words == 6
    assert hearings.workspace_counts({}, {"notes": "x <b y <i>z</i>"}).words >= 2


def test_a_save_of_a_million_angle_brackets_is_fast(client, engine):
    hearing_id = _hearing(engine)
    started = time.perf_counter()

    assert _put(client, hearing_id, form_data={"notes": "<" * 1_000_000}).status_code == 200
    assert _put(client, hearing_id, form_data={"notes": "<p" * 500_000}).status_code == 200

    assert time.perf_counter() - started < 5.0


def test_the_counts_are_worked_out_before_the_share_lock_is_taken(client, engine, monkeypatch):
    hearing_id = _hearing(engine)
    order = []
    real = hearings.workspace_counts
    monkeypatch.setattr(hearings, "workspace_counts", lambda *a: order.append("counts") or real(*a))
    monkeypatch.setattr(content_loader, "share_document_content", lambda session, jid: order.append("lock"))

    assert _put(client, hearing_id).status_code == 200

    assert order == ["counts", "lock"]


# --- the lock on the jurisdiction's document content ---------------------------------------------------------------


def test_a_save_takes_the_share_lock_on_the_jurisdictions_document_content_before_it_writes(
    client, engine, monkeypatch
):
    """As ``upsert_live_draft`` does: a Legal Text Manager deleting a list item checks no unfinished decision chose it,
    and a save that is not serialised against that check could record a choice the deletion has just removed."""
    hearing_id = _hearing(engine)
    calls = []

    def share(session, jurisdiction_id):
        calls.append((jurisdiction_id, _workspace(engine, hearing_id)))  # nothing is written yet

    monkeypatch.setattr(content_loader, "share_document_content", share)

    assert _put(client, hearing_id).status_code == 200

    assert calls == [(IAC_JURISDICTION_ID, None)]
    assert _workspace(engine, hearing_id) is not None


def test_a_save_that_is_refused_for_a_stale_revision_still_took_the_lock_and_released_it(client, engine, monkeypatch):
    hearing_id = _hearing(engine)
    _put(client, hearing_id)
    calls = []
    monkeypatch.setattr(content_loader, "share_document_content", lambda session, jid: calls.append(jid))

    assert _put(client, hearing_id, base_revision=9).status_code == 409

    assert calls == [IAC_JURISDICTION_ID]  # rolled back: the lock goes with the transaction


# --- the flag and the retention guard (D38) ----------------------------------------------------------------------


def test_with_the_flag_off_nothing_is_read_or_written_and_a_clear_still_works(client, engine, monkeypatch):
    hearing_id = _hearing(engine)
    _put(client, hearing_id)
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("HEARING_RECORDS", "false")
    settings_dictation.get_settings.cache_clear()
    before = _everything(engine)

    put = _put(client, hearing_id, form_data={"notes": "<p>x</p>"})
    get = client.get(_url(hearing_id))

    for response in (put, get):
        assert (response.status_code, response.json()["detail"]["code"]) == (404, "hearing_records_off")
    assert _everything(engine) == before
    assert client.delete(_url(hearing_id)).status_code == 204  # a judge can always clear what is there
    assert _workspace(engine, hearing_id) is None


def test_with_the_flag_off_a_first_save_writes_nothing(client, engine, monkeypatch):
    hearing_id = _hearing(engine)
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("HEARING_RECORDS", "false")
    settings_dictation.get_settings.cache_clear()

    response = _put(client, hearing_id)

    assert (response.status_code, response.json()["detail"]["code"]) == (404, "hearing_records_off")
    assert _workspaces(engine) == []
    assert _hearing_row(engine, hearing_id).durable is False
    assert _audit(engine) == []


@pytest.mark.parametrize("environment", ["prod", "ithc", "perftest", "demo"])
def test_in_a_simulated_production_environment_without_the_agreement_a_save_writes_nothing(
    client, engine, monkeypatch, environment
):
    """D38: the flag is on, but the environment counts as production and the retention rule has not been agreed."""
    hearing_id = _hearing(engine)
    monkeypatch.setenv("ENVIRONMENT", environment)
    monkeypatch.delenv("HEARING_RETENTION_AGREED", raising=False)
    settings_dictation.get_settings.cache_clear()
    before = _everything(engine)

    response = _put(client, hearing_id)

    assert (response.status_code, response.json()["detail"]["code"]) == (404, "hearing_records_off")
    assert _workspaces(engine) == []
    assert _everything(engine) == before
    assert _audit(engine) == []
    assert client.get(_url(hearing_id)).json()["detail"]["code"] == "hearing_records_off"


def test_production_with_the_retention_rule_agreed_saves(client, engine, monkeypatch):
    hearing_id = _hearing(engine)
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("HEARING_RETENTION_AGREED", "true")
    settings_dictation.get_settings.cache_clear()

    assert _put(client, hearing_id).status_code == 200
    assert _workspace(engine, hearing_id) is not None


# --- whose records (R3) ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["get", "put", "delete"])
@pytest.mark.parametrize("whose", ["another_user", "another_jurisdiction", "unknown"])
def test_someone_elses_hearing_is_not_found_and_the_refusal_is_recorded(client, engine, method, whose):
    hearing_id = {
        "another_user": lambda: _hearing(engine, user_id=OTHER_USER),
        "another_jurisdiction": lambda: _hearing(engine, jurisdiction_id=OTHER_JURISDICTION),
        "unknown": uuid4,
    }[whose]()
    mine = _hearing(engine)
    _put(client, mine)
    before = _everything(engine)

    if method == "put":
        response = _put(client, hearing_id)
    else:
        response = getattr(client, method)(_url(hearing_id))

    assert response.status_code == 404
    assert response.json()["detail"] == "Hearing not found"  # not "no_workspace": it does not say what exists
    assert _everything(engine) == before
    assert len(_audit(engine, "ACCESS_DENIED")) == (0 if whose == "unknown" else 1)
    answers = {response.json()["detail"], client.get(_url(uuid4())).json()["detail"]}
    assert len(answers) == 1  # the same answer, to the word, for all three


def test_someone_elses_workspace_is_never_read_or_cleared_even_when_it_exists(client, engine):
    theirs = _hearing(engine, user_id=OTHER_USER)
    with Session(engine) as session:
        session.add(
            HearingWorkspace(
                hearing_id=theirs,
                transcript={"a": []},
                form_data={"notes": "private"},
                revision=4,
                updated_by=OTHER_USER,
            )
        )
        session.commit()

    assert client.get(_url(theirs)).status_code == 404
    assert client.delete(_url(theirs)).status_code == 404
    assert _put(client, theirs, base_revision=4).status_code == 404
    row = _workspace(engine, theirs)
    assert (row.revision, row.form_data) == (4, {"notes": "private"})


def test_a_job_from_before_owners_is_not_a_hearing_to_save_into(client, engine):
    legacy = add_job(engine, hearing_id=None, user_id=None, source_blob_path=None, jurisdiction_id=IAC_JURISDICTION_ID)

    assert _put(client, legacy.id).status_code == 404
    assert _hearing_row(engine, legacy.id) is None
    assert _workspaces(engine) == []


@pytest.mark.parametrize("role", ["LegalTextManager", "JurisdictionAdministrator"])
def test_the_permission_is_hearing_own_so_an_administrator_cannot_reach_a_judges_notes(client, engine, app, role):
    hearing_id = _hearing(engine)
    _put(client, hearing_id)
    _act_as(app, role)

    for response in (client.get(_url(hearing_id)), _put(client, hearing_id), client.delete(_url(hearing_id))):
        assert (response.status_code, response.json()["detail"]["code"]) == (403, "permission_denied")
    _act_as(app)
    assert client.get(_url(hearing_id)).json()["revision"] == 0


def test_a_malformed_id_is_422(client):
    assert client.get("/api/hearing-records/not-a-uuid/workspace").status_code == 422
    assert client.delete("/api/hearing-records/not-a-uuid/workspace").status_code == 422


def test_the_dictation_switch_does_not_matter(client, engine, monkeypatch):
    """D34: the hearing-record routes have their own permission and never read ``dictation_enabled``."""
    hearing_id = _hearing(engine)
    monkeypatch.setenv("DICTATION_ENABLED", "false")
    settings_dictation.get_settings.cache_clear()

    assert _put(client, hearing_id).status_code == 200
    assert client.get(_url(hearing_id)).status_code == 200


# --- the hearing's deletion, and the live draft --------------------------------------------------------------------


def test_deleting_a_hearing_deletes_its_workspace(tmp_path):
    """``ON DELETE CASCADE`` (backend-18 relies on it): with foreign keys enforced, as Postgres does."""
    engine = new_engine(tmp_path / "cascade.db", foreign_keys=True)
    try:
        hearing_id = _hearing(engine, jurisdiction_id=None)
        other = _hearing(engine, jurisdiction_id=None)
        with Session(engine) as session:
            for key in (hearing_id, other):
                session.add(
                    HearingWorkspace(hearing_id=key, transcript={}, form_data={}, revision=0, updated_by=USER_ID)
                )
            session.commit()

        with Session(engine) as session:
            session.execute(sa_delete(Hearing).where(Hearing.id == hearing_id))
            session.commit()

        assert [w.hearing_id for w in _workspaces(engine)] == [other]
    finally:
        engine.dispose()


def test_a_workspace_needs_its_hearing(tmp_path):
    from sqlalchemy.exc import IntegrityError

    engine = new_engine(tmp_path / "fk.db", foreign_keys=True)
    try:
        with Session(engine) as session:
            session.add(
                HearingWorkspace(hearing_id=uuid4(), transcript={}, form_data={}, revision=0, updated_by=USER_ID)
            )
            with pytest.raises(IntegrityError):
                session.commit()
    finally:
        engine.dispose()


def test_the_live_draft_routes_are_untouched_by_a_workspace(client, engine, app, monkeypatch):
    """Nothing about the live draft changes (P-10): a workspace save writes no ``live_transcript_draft`` row."""
    hearing_id = _hearing(engine)

    _put(client, hearing_id)

    with Session(engine) as session:
        assert session.exec(select(LiveTranscriptDraft)).all() == []


# --- the routes --------------------------------------------------------------------------------------------------


def test_the_workspace_routes_declare_hearing_own_alone(app):
    from tests.unit.test_permission_matrix import guarded, routes_of

    routes = [r for r in guarded(routes_of(app)[0]) if r.path.endswith("/workspace")]

    assert sorted((r.method, r.path) for r in routes) == [
        ("DELETE", "/api/hearing-records/{hearing_id}/workspace"),
        ("GET", "/api/hearing-records/{hearing_id}/workspace"),
        ("PUT", "/api/hearing-records/{hearing_id}/workspace"),
    ]
    assert all(r.permission_sets() == {frozenset({"hearing.own"})} for r in routes)


# --- on a real PostgreSQL ------------------------------------------------------------------------------------------


def test_a_save_naming_no_revision_is_never_a_conflict_when_another_first_save_lands_between_its_update_and_its_read(
    engine,
):
    """Two first saves overlap: this one's ``UPDATE`` matched nothing, then the other committed its row, so the read that
    follows finds a row. With no ``base_revision`` the last write wins: the save goes round and replaces it, it is not
    answered 409 (AC-X15: autosave loses nothing). Simulated by letting the first read of the workspace say a row is there."""
    hearing_id = _hearing(engine)
    with Session(engine) as session:
        real_exec = session.exec
        fakes = []

        def exec_(statement, *args, **kwargs):
            if not fakes and "hearing_workspace" in str(statement) and str(statement).lstrip().startswith("SELECT"):
                fakes.append(statement)

                class _Row:
                    def first(self):
                        return 7

                return _Row()
            return real_exec(statement, *args, **kwargs)

        session.exec = exec_  # type: ignore[method-assign]
        record = hearings.find_hearing(session, hearing_id)
        saved = hearings.save_workspace(session, record, USER_ID, IAC_JURISDICTION_ID, TRANSCRIPT, FORM)
    assert fakes, "the read between the update and the insert did not happen"
    assert (saved.status, saved.created, saved.revision) == ("saved", True, 0)
    assert _workspace(engine, hearing_id).revision == 0


def test_a_save_naming_a_revision_is_still_a_conflict_when_the_row_is_not_that_revision(engine):
    hearing_id = _hearing(engine)
    with Session(engine) as session:
        hearings.save_workspace(
            session, hearings.find_hearing(session, hearing_id), USER_ID, IAC_JURISDICTION_ID, TRANSCRIPT, FORM
        )
    with Session(engine) as session:
        saved = hearings.save_workspace(
            session, hearings.find_hearing(session, hearing_id), USER_ID, IAC_JURISDICTION_ID, TRANSCRIPT, FORM, 5
        )
    assert (saved.status, saved.revision) == ("conflict", 0)


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="needs TEST_POSTGRES_URL (a throwaway Postgres)")
def test_on_postgres_saves_are_compare_and_set_and_two_saves_never_share_a_revision():
    """The real database: ``UPDATE ... RETURNING``, the ``ON CONFLICT DO NOTHING`` insert of the first save, JSONB,
    the share lock on the jurisdiction's document content and the cascading key, with saves from threads (each its own
    connection, as two tabs or two pods are): two saves naming one revision cannot both succeed, and saves with none
    each get a revision of their own."""
    from sqlalchemy import create_engine, text

    from alembic import command
    from transcribe_api.domain.models_dictation import Jurisdiction
    from transcribe_api.runtime import migrations

    engine = create_engine(os.environ["TEST_POSTGRES_URL"], pool_size=12)
    with engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    try:
        with engine.begin() as connection:
            config = migrations.alembic_config()
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
        with Session(engine) as session:
            judge = User(email="judge@example.test", azure_user_id="oid-judge")
            jurisdiction = Jurisdiction(code="PG", name="Postgres test", settings={})
            session.add_all([judge, jurisdiction])
            session.commit()
            judge_id, jurisdiction_id = judge.id, jurisdiction.id
            first, second = (Hearing(user_id=judge_id, jurisdiction_id=jurisdiction_id, metadata_={}) for _ in range(2))
            session.add_all([first, second])
            session.commit()
            first_id, second_id = first.id, second.id

        def save(hearing_id, base_revision, results, index, text_="x"):
            with Session(engine) as session:
                record = hearings.find_hearing(session, hearing_id)
                results[index] = hearings.save_workspace(
                    session,
                    record,
                    judge_id,
                    jurisdiction_id,
                    {"background": [{"speaker": "Judge", "text": text_, "timestamp": "1"}]},
                    {"notes": "<p>a b</p>"},
                    base_revision,
                )

        def together(hearing_id, bases):
            results = [None] * len(bases)
            threads = [
                threading.Thread(target=save, args=(hearing_id, base, results, i)) for i, base in enumerate(bases)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            return results

        # The first save, then a replacement, with the counts and the stored JSON as sent.
        created = together(first_id, [None])[0]
        assert (created.status, created.created, created.revision) == ("saved", True, 0)
        replaced = together(first_id, [0])[0]
        assert (replaced.status, replaced.created, replaced.revision) == ("saved", False, 1)
        with Session(engine) as session:
            row = hearings.get_workspace(session, first_id)
            assert (row.revision, row.notes_words, row.notes_sections, row.has_content) == (1, 3, 1, True)
            assert row.transcript == {"background": [{"speaker": "Judge", "text": "x", "timestamp": "1"}]}
            assert session.get(Hearing, first_id).durable is True

        # Six tabs read revision 1 and save: exactly one wins, five are told the new revision.
        results = together(first_id, [1] * 6)
        assert sorted(r.status for r in results) == ["conflict"] * 5 + ["saved"]
        assert {r.revision for r in results if r.status == "conflict"} == {2}
        assert [r.revision for r in results if r.status == "saved"] == [2]

        # Six saves of a hearing with no workspace yet, none naming a revision: all succeed (last write wins), one
        # makes the row, and no two share a revision.
        results = together(second_id, [None] * 6)
        assert all(r.status == "saved" for r in results)
        assert sorted(r.revision for r in results) == [0, 1, 2, 3, 4, 5]
        assert sum(r.created for r in results) == 1

        # The hearing's deletion takes its workspace (ON DELETE CASCADE).
        with Session(engine) as session:
            session.execute(sa_delete(Hearing).where(Hearing.id == second_id))
            session.commit()
            assert hearings.get_workspace(session, second_id) is None
            assert hearings.get_workspace(session, first_id) is not None
    finally:
        engine.dispose()


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="needs TEST_POSTGRES_URL (a throwaway Postgres)")
def test_on_postgres_deleting_the_last_day_waits_for_a_save_under_way_and_keeps_its_hearing(monkeypatch):
    """The last recording is deleted while the first save of the hearing's notes is between its writes and its commit:
    the deletion waits, sees the notes and keeps the hearing. It once read the hearing as empty and deleted it, and the
    notes went with it although the judge was told they were saved."""
    from sqlalchemy import create_engine, text

    from alembic import command
    from transcribe_api.domain.models_dictation import Jurisdiction
    from transcribe_api.runtime import migrations

    engine = create_engine(os.environ["TEST_POSTGRES_URL"], pool_size=4)
    with engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    try:
        with engine.begin() as connection:
            config = migrations.alembic_config()
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
        with Session(engine) as session:
            judge = User(email="judge@example.test", azure_user_id="oid-judge")
            jurisdiction = Jurisdiction(code="PG", name="Postgres test", settings={})
            session.add_all([judge, jurisdiction])
            session.commit()
            judge_id, jurisdiction_id = judge.id, jurisdiction.id
            hearing = Hearing(user_id=judge_id, jurisdiction_id=jurisdiction_id, metadata_={})
            session.add(hearing)
            session.commit()
            hearing_id = hearing.id

        written, may_commit = threading.Event(), threading.Event()
        touch = hearings.touch_activity

        def touch_then_wait(*args, **kwargs):
            done = touch(*args, **kwargs)
            written.set()
            assert may_commit.wait(20)
            return done

        monkeypatch.setattr(hearings, "touch_activity", touch_then_wait)
        results = {}

        def save():
            with Session(engine) as session:
                record = hearings.find_hearing(session, hearing_id)
                results["save"] = hearings.save_workspace(
                    session, record, judge_id, jurisdiction_id, TRANSCRIPT, FORM
                ).status

        def delete():
            with Session(engine) as session:
                results["deleted"] = hearings.delete_hearing_if_empty(session, hearing_id)

        saving, deleting = threading.Thread(target=save), threading.Thread(target=delete)
        saving.start()
        assert written.wait(20)
        deleting.start()
        deleting.join(0.5)
        assert deleting.is_alive(), "the deletion did not wait for the save"
        may_commit.set()
        saving.join(20)
        deleting.join(20)

        assert results == {"save": "saved", "deleted": False}
        with Session(engine) as session:
            assert hearings.get_workspace(session, hearing_id).form_data == FORM
    finally:
        engine.dispose()

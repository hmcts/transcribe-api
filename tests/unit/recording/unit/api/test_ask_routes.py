"""DIAAT-531: POST /api/v1/hearings/{id}/ask, Ask about this hearing, through the real recording routes on
SQLite with the model replaced.

Refused while the flag hearing_assistant is off. The question is JSON sent as application/octet-stream (plain
JSON too); any other type, an oversized body or an unreadable question is refused before the hearing is read,
without echoing it. A hearing that isn't the caller's is not found. The answer streams as newline-delimited
JSON from the transcript as the Judge sees it, and the read is one ``transcript.view`` of the hearing.

DIAAT-536: GET /api/v1/ask/speech-token gives a Judge dictation's speech token while the flag is on, whether
or not dictation is.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from tests.unit.jurisdiction_fixtures import IAC_JURISDICTION_ID
from tests.unit.recording.unit.async_upload_helpers import USER_ID, add_job, new_engine
from tests.unit.recording.unit.model_stream_helpers import LONG_PIECE, SPOKEN, FakeStream, fake_model
from transcribe_api.api import routes_recording
from transcribe_api.api.app import create_app
from transcribe_api.api.routes_recording import _announcements_on, limiter
from transcribe_api.domain import feature_flags, hearing_assistant
from transcribe_api.domain.auth import app_token
from transcribe_api.domain.auth.app_token import Context
from transcribe_api.domain.auth.auth_models_recording import AuthenticatedUser
from transcribe_api.domain.auth.dependencies_recording import get_current_user
from transcribe_api.domain.models_recording import DialogueEntry, Hearing, JobStatus, User, WordCorrection, WordInfo
from transcribe_api.runtime import settings_dictation
from transcribe_api.runtime.settings_recording import get_settings

OTHER_USER = UUID("00000000-0000-4000-8000-0000000000b2")
OTHER_JURISDICTION = UUID("00000000-0000-4000-8000-0000000000c3")
T0 = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
OCTET = {"Content-Type": "application/octet-stream"}
QUESTION = "What did the appellant say?"


@pytest.fixture
def engine(tmp_path):
    engine = new_engine(tmp_path / "ask.db")
    yield engine
    engine.dispose()


@pytest.fixture
def switched_on(monkeypatch):
    monkeypatch.setenv("HEARING_ASSISTANT", "true")
    settings_dictation.get_settings.cache_clear()
    yield
    settings_dictation.get_settings.cache_clear()


@pytest.fixture
def model(monkeypatch):
    return fake_model(monkeypatch)


@pytest.fixture
def client(engine, monkeypatch):
    limiter.reset()
    app = create_app()
    user = AuthenticatedUser(
        db_user=User(id=USER_ID, azure_user_id="oid", email="judge@example.test", role="Judge", name="Ivy Judge"),
        ctx=Context("IAC", "Judge"),
    )
    app.dependency_overrides[get_current_user] = lambda: user
    monkeypatch.setattr(routes_recording, "get_engine", lambda: engine)
    return TestClient(app, raise_server_exceptions=False)


def _hearing(engine, *, user_id: UUID = USER_ID, jurisdiction_id: UUID = IAC_JURISDICTION_ID) -> UUID:
    hearing = Hearing(user_id=user_id, jurisdiction_id=jurisdiction_id, metadata_={})
    with Session(engine) as session:
        session.add(hearing)
        session.commit()
        return hearing.id


def _day(engine, hearing_id: UUID, entries: list[dict] | None, *, created: datetime = T0, **fields):
    fields.setdefault("status", JobStatus.SUCCEEDED if entries else JobStatus.SUBMITTED)
    fields.setdefault("jurisdiction_id", IAC_JURISDICTION_ID)
    return add_job(engine, hearing_id=hearing_id, created_datetime=created, dialogue_entries=entries, **fields)


def _entry(n: int, text: str, **fields) -> dict:
    return {
        "id": f"seg_{n}",
        "speaker": "Speaker 1",
        "text": text,
        "start_time": float(n),
        "end_time": float(n) + 1,
        "confidence": 0.9,
        **fields,
    }


def _ask(client, hearing_id, question: str = QUESTION, headers: dict = OCTET):
    body = json.dumps({"question": question}).encode()
    return client.post(f"/api/v1/hearings/{hearing_id}/ask", content=body, headers=headers)


def _bearer(user_id: UUID) -> dict:
    judge = Context("IAC", "Judge")
    token = app_token.mint(user_id, sysadmin=False, assignments=[judge], ctx=judge)[0]
    return OCTET | {"Authorization": f"Bearer {token}"}


def _events(response) -> list[dict]:
    return [json.loads(line) for line in response.text.splitlines()]


def _rows(audit_capture, action: str) -> list[dict]:
    return [row for row in audit_capture.rows if row["action"] == action]


async def _served(
    app,
    hearing_id: UUID,
    request: list[dict],
    *,
    gone_after_a_piece: bool = False,
    stalled: bool = False,
    send_fails: bool = False,
    cancelled: bool = False,
    cancelled_once: threading.Event | None = None,
    headers: tuple[tuple[bytes, bytes], ...] = (),
) -> list[dict]:
    """What ``app`` sends when called as uvicorn calls it (ASGI 2.3): ``request`` arrives, then the caller
    goes away, at once or once a piece of the answer has been sent. ``stalled``: the caller stops reading
    then, so sending the piece never finishes. With ``send_fails`` or ``cancelled`` the caller stays, and
    sending the piece fails, as a send through middleware can (uvicorn's own returns quietly once the caller
    has gone), or the server cancels the request while the piece is being sent. ``cancelled_once``: the server
    cancels the request once this is set."""
    sent: list[dict] = []
    a_piece = asyncio.Event()
    path = f"/api/v1/hearings/{hearing_id}/ask"

    async def receive() -> dict:
        if request:
            return request.pop(0)
        if send_fails or cancelled:
            await asyncio.Event().wait()
        if gone_after_a_piece:
            await a_piece.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        a_piece_of_body = message["type"] == "http.response.body" and bool(message.get("body"))
        if a_piece_of_body and send_fails:
            raise OSError("the connection broke")
        sent.append(message)
        if a_piece_of_body:
            a_piece.set()
            if stalled or cancelled:
                await asyncio.Event().wait()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("testclient", 50000),
        "root_path": "",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"host", b"testserver"), (b"content-type", b"application/octet-stream"), *headers],
        "state": {},
    }
    served = asyncio.ensure_future(app(scope, receive, send))
    if cancelled:
        await a_piece.wait()
        served.cancel()
    if cancelled_once is not None:
        await asyncio.to_thread(cancelled_once.wait, 5)
        served.cancel()
    await asyncio.wait_for(served, timeout=10)
    return sent


def _body(sent: list[dict]) -> bytes:
    return b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")


def test_asking_is_refused_while_the_flag_is_off(client, engine, model, audit_capture):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, [_entry(1, SPOKEN)])

    response = _ask(client, hearing_id)

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "hearing_assistant_disabled"
    assert model.calls == []
    assert _rows(audit_capture, "transcript.view") == []


@pytest.mark.parametrize("content_type", ["application/octet-stream", "application/json; charset=utf-8"])
def test_the_answer_streams_from_every_day_of_the_hearing(
    client, engine, model, switched_on, audit_capture, content_type
):
    hearing_id = _hearing(engine)
    day_1 = _day(engine, hearing_id, [_entry(1, "Good morning."), _entry(2, SPOKEN)])
    day_2 = _day(engine, hearing_id, [_entry(1, "Day two begins.")], created=T0 + timedelta(days=1))
    model.stream = FakeStream([LONG_PIECE, "on the night [2]."])

    response = _ask(client, hearing_id, headers={"Content-Type": content_type})

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/x-ndjson"
    assert response.headers["cache-control"] == "no-store"
    assert _events(response) == [
        {"type": "text", "text": LONG_PIECE},
        {"type": "text", "text": "on the night [2]."},
        {
            "type": "sources",
            "sources": [
                {
                    "n": 2,
                    "kind": "segment",
                    "day_id": str(day_1.id),
                    "day": "Day 1",
                    "segment_id": "seg_2",
                    "start_time": 2.0,
                    "speaker": "Speaker 1",
                    "text": SPOKEN,
                    "check_words": False,
                }
            ],
        },
        {"type": "done"},
    ]
    (call,) = model.calls
    told = call["messages"][1]["content"]
    assert "[1] Day 1, 0:01, Speaker 1: Good morning.\n" in told
    assert "[3] Day 2, 0:01, Speaker 1: Day two begins.\n" in told
    assert told.endswith(f"Question: {QUESTION}")
    (view,) = _rows(audit_capture, "transcript.view")
    assert (view["outcome"], view["object_type"], view["object_id"]) == ("success", "hearing", hearing_id)
    assert view["detail"] == {"via": "ask", "job_ids": [str(day_1.id), str(day_2.id)]}


def test_the_database_connection_is_given_back_before_the_answer_streams(client, engine, model, switched_on):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, [_entry(1, SPOKEN)])
    checked_out: list[int] = []
    model.on_call = lambda: checked_out.append(engine.pool.checkedout())

    assert _ask(client, hearing_id).status_code == 200
    assert checked_out == [0]


def test_the_model_reads_the_transcript_as_the_judge_sees_it(client, engine, model, switched_on, audit_capture):
    client.app.dependency_overrides[_announcements_on] = lambda: True
    hearing_id = _hearing(engine)
    words = [{"text": w, "start_time": 1.0, "end_time": 1.1, "confidence": 0.9} for w in ["the", "rain", "fell"]]
    read = _day(
        engine,
        hearing_id,
        [
            _entry(1, "the recorder heard this", corrected_text="the Judge corrected this"),
            _entry(2, "Ms Okafor's words", speaker="Ms Okafor"),
            _entry(3, "the court will now rise", kind="announcement", repeat_count=1),
            _entry(
                4,
                "the rain fell",
                words=words,
                word_corrections=[{"start_word_index": 1, "end_word_index": 1, "text": "snow"}],
            ),
            _entry(5, "a section the Judge emptied", corrected_text="  "),
        ],
    )
    _day(engine, hearing_id, None, created=T0 + timedelta(days=1))

    _ask(client, hearing_id)

    told = model.calls[0]["messages"][1]["content"]
    assert "the Judge corrected this" in told
    assert "the recorder heard this" not in told
    assert "Ms Okafor: Ms Okafor's words" in told
    assert "the court will now rise" not in told
    assert "the snow fell" in told
    assert "emptied" not in told
    assert told.startswith(
        f"{hearing_assistant.ALL} There is no transcript of Day 2, so this is not the whole hearing.\n"
    )
    assert "] Day 2," not in told
    (view,) = _rows(audit_capture, "transcript.view")
    assert view["detail"] == {"via": "ask", "job_ids": [str(read.id)]}


def test_days_are_named_as_the_page_names_them(client, engine, model, switched_on):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, [_entry(1, "Good morning.")])
    _day(engine, hearing_id, [_entry(1, "Good afternoon.")], created=T0 + timedelta(hours=4))
    _day(engine, hearing_id, [_entry(1, "Day two begins.")], created=T0 + timedelta(days=1))

    _ask(client, hearing_id)

    told = model.calls[0]["messages"][1]["content"]
    assert "[1] Day 1, recording 1, 0:01, Speaker 1: Good morning.\n" in told
    assert "[2] Day 1, recording 2, 0:01, Speaker 1: Good afternoon.\n" in told
    assert "[3] Day 2, 0:01, Speaker 1: Day two begins.\n" in told


def test_each_source_names_its_day_and_says_whether_its_words_still_need_checking(client, engine, model, switched_on):
    hearing_id = _hearing(engine)
    _day(
        engine,
        hearing_id,
        [
            _entry(1, "Heard clearly."),
            _entry(2, "Heard faintly.", confidence=0.4),
            _entry(3, "Heard faintly, then accepted.", confidence=0.4, accepted=True),
            _entry(4, "Heard faintly.", confidence=0.4, corrected_text="Heard faintly, then corrected."),
        ],
    )
    _day(engine, hearing_id, [_entry(1, "Heard faintly on day two.", confidence=0.4)], created=T0 + timedelta(days=1))
    model.stream = FakeStream(["All of it [1][2][3][4][5]."])

    (sources,) = [event["sources"] for event in _events(_ask(client, hearing_id)) if event["type"] == "sources"]

    assert [(source["day"], source["segment_id"], source["check_words"]) for source in sources] == [
        ("Day 1", "seg_1", False),
        ("Day 1", "seg_2", True),
        ("Day 1", "seg_3", False),
        ("Day 1", "seg_4", False),
        ("Day 2", "seg_1", True),
    ]


def test_words_need_checking_below_the_threshold_set_for_the_environment(
    client, engine, model, switched_on, monkeypatch
):
    monkeypatch.setenv("LOW_CONFIDENCE_THRESHOLD", "0.95")
    get_settings.cache_clear()
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, [_entry(1, "Heard well enough.", confidence=0.95), _entry(2, "Heard less well.")])
    model.stream = FakeStream(["It was [1][2]."])

    try:
        (sources,) = [event["sources"] for event in _events(_ask(client, hearing_id)) if event["type"] == "sources"]
    finally:
        get_settings.cache_clear()

    assert [source["check_words"] for source in sources] == [False, True]


def test_which_words_need_checking_names_the_words_recognised_with_low_confidence(client, engine, model, switched_on):
    hearing_id = _hearing(engine)
    words = [
        {"text": text, "start_time": 1.0 + n / 10, "end_time": 1.1 + n / 10, "confidence": confidence}
        for n, (text, confidence) in enumerate([("ms", 0.9), ("rowan", 0.38), ("is", 0.65), ("here", 0.6)])
    ]
    _day(
        engine,
        hearing_id,
        [
            _entry(1, "Ms Rowan is here.", confidence=0.5, words=words),
            _entry(2, "Ms Rowan is here.", confidence=0.5, words=words, accepted=True),
        ],
    )

    events = _events(_ask(client, hearing_id, "Which words need checking?"))

    assert events[0] == {
        "type": "text",
        "text": '1 passage has words we weren\'t sure about:\n- "Rowan", "here": Speaker 1 at 0:01 [1]',
    }
    assert model.calls == []


@pytest.mark.parametrize(
    ("recognised", "text", "named"),
    [
        (["rowan", "hale"], "Ms Rowan and Mr Hale, sir.", ("Rowan", "Hale")),
        (["the", "rota", "the"], "The rota and the pay.", ("The", "rota")),
        (["color"], "The colour of the van.", ("colour",)),
        (["twenty", "three"], "It was 23 minutes.", ("twenty", "three")),
        (["mar"], "Ms Marsh is here.", ("mar",)),
    ],
)
def test_the_words_to_check_are_named_as_the_text_shows_them_where_it_does_each_once(recognised, text, named):
    words = [WordInfo(text=word, start_time=1.0, end_time=1.5, confidence=0.3) for word in recognised]
    entry = DialogueEntry(
        id="seg_1", speaker="Judge", text=text, start_time=1.0, end_time=1.5, confidence=0.3, words=words
    )

    segment = routes_recording._segment_to_ask_about(USER_ID, "Day 1", entry, text, 0.65)

    assert segment.unsure_words == named


def test_a_section_reviewed_since_has_no_words_to_check_whatever_their_confidence():
    words = [WordInfo(text="Rowan", start_time=1.0, end_time=1.5, confidence=0.38)]
    reviewed = DialogueEntry(
        id="seg_1", speaker="Judge", text="Rowan", start_time=1.0, end_time=1.5, confidence=0.38, words=words
    )

    for entry in (
        reviewed.model_copy(update={"accepted": True}),
        reviewed.model_copy(update={"corrected_text": "Rowan"}),
    ):
        segment = routes_recording._segment_to_ask_about(USER_ID, "Day 1", entry, "Rowan", 0.65)
        assert (segment.check_words, segment.unsure_words) == (False, ())


def test_a_section_still_to_review_names_only_the_words_the_page_marks_as_unsure():
    words = [WordInfo(text=word, start_time=1.0, end_time=1.5, confidence=0.3) for word in ("kestrel", "lane")]
    merged = DialogueEntry(
        id="seg_1",
        speaker="Judge",
        text="kestrel lane",
        start_time=1.0,
        end_time=1.5,
        confidence=0.3,
        words=words,
        merged=True,
        unreviewed_confidence=0.3,
    )
    word_corrected = merged.model_copy(
        update={"word_corrections": [WordCorrection(start_word_index=0, end_word_index=0, text="Kessel")]}
    )
    text_corrected = merged.model_copy(update={"corrected_text": "Kessel lane"})

    for entry, named in ((merged, ("kestrel", "lane")), (word_corrected, ("lane",)), (text_corrected, ())):
        segment = routes_recording._segment_to_ask_about(USER_ID, "Day 1", entry, entry.effective_text(), 0.65)
        assert (segment.check_words, segment.unsure_words) == (True, named)


def test_announcements_are_read_as_speech_while_they_are_not_recognised(client, engine, model, switched_on):
    client.app.dependency_overrides[_announcements_on] = lambda: False
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, [_entry(1, "the court will now rise", kind="announcement", repeat_count=1)])

    _ask(client, hearing_id)

    assert "the court will now rise" in model.calls[0]["messages"][1]["content"]


def test_a_hearing_with_no_transcript_yet_is_answered_without_the_model_or_an_audit(
    client, engine, model, switched_on, audit_capture
):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, None)

    response = _ask(client, hearing_id)

    assert response.status_code == 200
    assert _events(response)[0] == {"type": "text", "text": hearing_assistant.NOTHING_TO_SEARCH}
    assert model.calls == []
    assert _rows(audit_capture, "transcript.view") == []


@pytest.mark.parametrize("owner", ["another user", "another jurisdiction", "nobody"])
def test_a_hearing_that_is_not_the_callers_is_not_found(client, engine, model, switched_on, audit_capture, owner):
    if owner == "another user":
        hearing_id = _hearing(engine, user_id=OTHER_USER)
        _day(engine, hearing_id, [_entry(1, SPOKEN)], user_id=OTHER_USER)
    elif owner == "another jurisdiction":
        hearing_id = _hearing(engine, jurisdiction_id=OTHER_JURISDICTION)
        _day(engine, hearing_id, [_entry(1, SPOKEN)], jurisdiction_id=OTHER_JURISDICTION)
    else:
        hearing_id = uuid4()

    response = _ask(client, hearing_id)

    assert response.status_code == 404
    assert SPOKEN not in response.text
    assert model.calls == []
    if owner == "another user":
        (refused,) = _rows(audit_capture, "transcript.view")
        assert (refused["outcome"], refused["object_type"], refused["object_id"]) == ("denied", "hearing", hearing_id)


def test_a_hearing_with_a_day_that_is_someone_elses_is_not_found(client, engine, model, switched_on):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, [_entry(1, "Good morning.")])
    _day(engine, hearing_id, [_entry(1, SPOKEN)], user_id=OTHER_USER, created=T0 + timedelta(days=1))

    response = _ask(client, hearing_id)

    assert response.status_code == 404
    assert SPOKEN not in response.text
    assert model.calls == []


async def test_a_caller_who_goes_away_stops_the_answer_and_the_model(client, engine, model, switched_on):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, [_entry(1, SPOKEN)])
    model.stream = FakeStream([LONG_PIECE, "spoke [1]."], hold_after=1)
    question = {"type": "http.request", "body": json.dumps({"question": QUESTION}).encode(), "more_body": False}

    sent = await _served(client.app, hearing_id, [question], gone_after_a_piece=True)

    assert sent[0]["status"] == 200
    assert [json.loads(line) for line in _body(sent).splitlines()] == [{"type": "text", "text": LONG_PIECE}]
    assert model.stream.closed


@pytest.mark.parametrize(
    ("ending", "raised"),
    [
        pytest.param({"gone_after_a_piece": True, "stalled": True}, None, id="the caller stops reading and goes"),
        pytest.param({"send_fails": True}, OSError, id="sending a piece fails"),
        pytest.param({"cancelled": True}, asyncio.CancelledError, id="the server cancels the request"),
    ],
)
async def test_however_the_response_ends_the_call_to_the_model_is_closed(
    client, engine, model, switched_on, monkeypatch, ending, raised
):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, [_entry(1, SPOKEN)])
    model.stream = FakeStream([LONG_PIECE, "spoke [1]."])
    answers = []
    answer = hearing_assistant.answer

    def kept(*args):
        # Held here, an answer is ended only by being closed, never by being collected.
        answers.append(answer(*args))
        return answers[-1]

    monkeypatch.setattr(hearing_assistant, "answer", kept)
    question = {"type": "http.request", "body": json.dumps({"question": QUESTION}).encode(), "more_body": False}

    with pytest.raises(raised) if raised else nullcontext():
        await _served(client.app, hearing_id, [question], **ending)

    assert model.stream.closed


async def test_a_request_cancelled_while_the_hearing_is_read_leaves_the_read_its_session(
    client, engine, model, switched_on, monkeypatch
):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, [_entry(1, SPOKEN)])
    reading, go_on, closed = threading.Event(), threading.Event(), threading.Event()
    in_use: list[bool] = []
    read = routes_recording._hearing_to_ask_about

    def held(session, *args):
        close = session.close

        def recorded_close() -> None:
            in_use.append(reading.is_set())
            close()
            closed.set()

        session.close = recorded_close
        reading.set()
        go_on.wait(5)
        try:
            return read(session, *args)
        finally:
            reading.clear()

    monkeypatch.setattr(routes_recording, "_hearing_to_ask_about", held)
    question = {"type": "http.request", "body": json.dumps({"question": QUESTION}).encode(), "more_body": False}

    with pytest.raises(asyncio.CancelledError):
        await _served(client.app, hearing_id, [question], cancelled_once=reading)
    go_on.set()
    await asyncio.to_thread(closed.wait, 5)

    assert in_use == [False]
    assert engine.pool.checkedout() == 0
    assert model.calls == []


def _held_reads(monkeypatch, *, fails: bool = False):
    """The read held inside its audit, once it has begun, until ``go_on``; ``done`` once it has ended."""
    reading, go_on, done = threading.Event(), threading.Event(), threading.Event()
    entries = routes_recording._to_dialogue_entries
    read = routes_recording._read_to_ask_about

    def held(*args, **kwargs):
        reading.set()
        go_on.wait(5)
        if fails:
            raise RuntimeError("the database went away")
        return entries(*args, **kwargs)

    def then_done(*args):
        try:
            return read(*args)
        finally:
            done.set()

    monkeypatch.setattr(routes_recording, "_to_dialogue_entries", held)
    monkeypatch.setattr(routes_recording, "_read_to_ask_about", then_done)
    return reading, go_on, done


async def test_a_read_the_caller_leaves_is_audited_as_cancelled_not_as_a_view(
    client, engine, model, switched_on, audit_capture, monkeypatch
):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, [_entry(1, SPOKEN)])
    reading, go_on, done = _held_reads(monkeypatch)
    question = {"type": "http.request", "body": json.dumps({"question": QUESTION}).encode(), "more_body": False}

    with pytest.raises(asyncio.CancelledError):
        await _served(client.app, hearing_id, [question], cancelled_once=reading)
    go_on.set()
    await asyncio.to_thread(done.wait, 5)

    (view,) = _rows(audit_capture, "transcript.view")
    assert (view["outcome"], view["object_id"], view["detail"]["reason"]) == ("failed", hearing_id, "cancelled")
    assert model.calls == []


async def test_a_read_that_fails_once_the_caller_has_left_is_logged(
    client, engine, model, switched_on, monkeypatch, caplog
):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, [_entry(1, SPOKEN)])
    reading, go_on, done = _held_reads(monkeypatch, fails=True)
    question = {"type": "http.request", "body": json.dumps({"question": QUESTION}).encode(), "more_body": False}

    with caplog.at_level(logging.WARNING, logger=routes_recording.__name__):
        with pytest.raises(asyncio.CancelledError):
            await _served(client.app, hearing_id, [question], cancelled_once=reading)
        go_on.set()
        await asyncio.to_thread(done.wait, 5)

    assert [record.getMessage() for record in caplog.records if record.name == routes_recording.__name__] == [
        "Ask about this hearing: a read no one was waiting for failed (RuntimeError)"
    ]
    assert engine.pool.checkedout() == 0


async def test_a_question_not_received_in_full_is_refused(client, engine, model, switched_on):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, [_entry(1, SPOKEN)])
    part = {"type": "http.request", "body": b'{"question": "What did', "more_body": True}

    sent = await _served(client.app, hearing_id, [part])

    assert sent[0]["status"] == 400
    assert json.loads(_body(sent))["detail"] == "The question was not received in full."
    assert model.calls == []


async def test_a_body_said_to_be_too_long_is_refused_before_it_is_read(client, engine, model, switched_on):
    hearing_id = _hearing(engine)
    request = [{"type": "http.request", "body": b'{"question": "', "more_body": True}]
    unread = list(request)

    sent = await _served(client.app, hearing_id, request, headers=((b"content-length", b"4097"),))

    assert sent[0]["status"] == 413
    assert request == unread
    assert model.calls == []


@pytest.mark.parametrize(
    ("content_type", "body", "status"),
    [
        ("text/plain", json.dumps({"question": "Why x?"}), 415),
        (None, json.dumps({"question": "Why x?"}), 415),
        ("application/octet-stream", json.dumps({"question": "x" * 5000}), 413),
        ("application/octet-stream", json.dumps({"question": "x" * 501}), 422),
        ("application/octet-stream", json.dumps({"question": "   "}), 422),
        ("application/octet-stream", json.dumps({"words": "Why x?"}), 422),
        ("application/octet-stream", "Why xxxxxxxx?", 422),
    ],
)
def test_a_question_that_cannot_be_read_is_refused_before_the_hearing_is_read(
    client, engine, model, switched_on, audit_capture, content_type, body, status
):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, [_entry(1, SPOKEN)])
    headers = {"Content-Type": content_type} if content_type else {}

    response = client.post(f"/api/v1/hearings/{hearing_id}/ask", content=body.encode(), headers=headers)

    assert response.status_code == status
    assert "xxxxxxxx" not in response.text
    assert model.calls == []
    assert _rows(audit_capture, "transcript.view") == []


def test_a_refused_question_is_named_as_the_body_without_repeating_it(client, engine, model, switched_on):
    response = _ask(client, _hearing(engine), question="x" * 501)

    assert response.status_code == 422
    (error,) = response.json()["detail"]
    assert error["loc"] == ["body", "question"]
    assert "xxxxxxxx" not in response.text


def test_the_api_description_gives_the_questions_body(client):
    """The body is read by hand, so FastAPI is told what it is."""
    body = client.app.openapi()["paths"]["/api/v1/hearings/{hearing_id}/ask"]["post"]["requestBody"]

    assert body["required"] is True
    assert set(body["content"]) == {"application/octet-stream", "application/json"}
    assert body["content"]["application/octet-stream"]["schema"]["required"] == ["question"]
    assert "$ref" not in json.dumps(body)


def test_a_judge_may_ask_twenty_questions_an_hour(client, engine, model, switched_on):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, [_entry(1, SPOKEN)])

    assert [_ask(client, hearing_id).status_code for _ in range(20)] == [200] * 20
    assert _ask(client, hearing_id).status_code == 429


def test_a_judges_questions_are_counted_across_all_their_hearings(client, engine, model, switched_on):
    first, second = _hearing(engine), _hearing(engine)
    for hearing_id in (first, second):
        _day(engine, hearing_id, [_entry(1, SPOKEN)])
    # Every request is signed in as the same Judge; the limit counts by the user in the token.
    judge, another_judge = _bearer(USER_ID), _bearer(uuid4())

    assert [_ask(client, first, headers=judge).status_code for _ in range(10)] == [200] * 10
    assert [_ask(client, second, headers=judge).status_code for _ in range(10)] == [200] * 10
    assert [_ask(client, hearing_id, headers=judge).status_code for hearing_id in (first, second)] == [429, 429]
    assert _ask(client, first, headers=another_judge).status_code == 200


def test_a_model_that_fails_part_way_ends_the_answer_with_an_error(client, engine, model, switched_on):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, [_entry(1, SPOKEN)])
    model.stream = FakeStream(["They spoke ", "of it [1]."], fail_after=1)

    response = _ask(client, hearing_id)

    assert response.status_code == 200
    assert _events(response) == [
        {"type": "text", "text": "They spoke "},
        {"type": "error", "message": hearing_assistant.COULD_NOT_FINISH},
    ]
    assert SPOKEN not in response.text


SPEECH_SECRET = "key=" + "speech" + "SECRET"


@pytest.fixture
def dictation_off(monkeypatch):
    monkeypatch.setenv("DICTATION_ENABLED", "false")
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()
    yield
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()


def _speech(mocker, *, fails: bool = False):
    settings = MagicMock(
        AZURE_SPEECH_ENDPOINT="https://speech.example",
        AZURE_SPEECH_RESOURCE_ID=None,
        AZURE_SPEECH_KEY="k",
        DIRECT_SDK_ACCESS=False,
        APP_URL="https://benchnotes.example",
    )
    mocker.patch("transcribe_api.api.routes_dictation.get_settings", return_value=settings)
    if fails:
        return mocker.patch(
            "transcribe_api.api.routes_dictation.httpx.AsyncClient", side_effect=RuntimeError(SPEECH_SECRET)
        )
    http = mocker.AsyncMock()
    http.post = mocker.AsyncMock(return_value=MagicMock(text="speech-token"))
    http.__aenter__ = mocker.AsyncMock(return_value=http)
    http.__aexit__ = mocker.AsyncMock(return_value=False)
    return mocker.patch("transcribe_api.api.routes_dictation.httpx.AsyncClient", return_value=http)


def test_a_speech_token_is_refused_while_the_flag_is_off(client, mocker):
    minting = _speech(mocker)

    response = client.get("/api/v1/ask/speech-token")

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "hearing_assistant_disabled"
    minting.assert_not_called()


def test_asking_by_voice_gets_dictations_speech_token_with_dictation_off(client, switched_on, dictation_off, mocker):
    minting = _speech(mocker)

    response = client.get("/api/v1/ask/speech-token")

    assert feature_flags.is_dictation_enabled() is False
    assert response.status_code == 200
    assert response.json() == {"token": "speech-token", "endpoint": "https://benchnotes.example"}
    (call,) = minting.return_value.post.await_args_list
    assert call.args == ("https://speech.example/sts/v1.0/issueToken",)


def test_a_speech_token_that_cannot_be_had_is_a_500_without_its_message(client, switched_on, mocker):
    _speech(mocker, fails=True)

    response = client.get("/api/v1/ask/speech-token")

    assert response.status_code == 500
    assert response.json()["detail"] == "Failed to fetch speech token"
    assert SPEECH_SECRET not in response.text

"""The live translation service (DIAAT-575, transcribe_api/translation/app.py): the WebSocket's ticket and flag
checks, and whole sessions on the simulated backend, through Starlette's TestClient."""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from transcribe_api.domain import feature_flags
from transcribe_api.domain.auth import translation_ticket
from transcribe_api.realtime.translation import session as session_module
from transcribe_api.realtime.translation.backend import Status, Utterance
from transcribe_api.realtime.translation.languages import language_for
from transcribe_api.realtime.translation.simulated import SimulatedBackend, script_for
from transcribe_api.runtime import settings_dictation
from transcribe_api.translation import app as service

PROTOCOL = "benchnotes.translation.v1"
FRAME = b"\x00\x00" * 1600


def fast(language):
    # Not zero: with no pause the script fills the queue faster than the socket drains it, on a busy CI runner too.
    return SimulatedBackend(language, word_seconds=0.002, gap_seconds=0.005)


@pytest.fixture
def flag(monkeypatch):
    state = {"on": True}
    monkeypatch.setattr(feature_flags, "is_live_translation_enabled", lambda: state["on"])
    return state


@pytest.fixture
def audits(monkeypatch):
    rows = []
    monkeypatch.setattr(service, "record_audit", lambda action, **row: rows.append((action, row)))
    return rows


@pytest.fixture
def client(flag, audits):
    with TestClient(service.create_app(backend=fast)) as test_client:
        yield test_client


def ticket(code="sq", user=None, session=None):
    return translation_ticket.mint(user or uuid4(), session or uuid4(), language_for(code))


def closed_with(client, subprotocols) -> tuple[int, str | None]:
    with client.websocket_connect("/translation/ws", subprotocols=subprotocols) as ws:
        accepted = ws.accepted_subprotocol
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    return closed.value.code, accepted


def until(ws, predicate, limit=500):
    seen = []
    for _ in range(limit):
        message = ws.receive_json()
        seen.append(message)
        if predicate(message):
            return seen
    raise AssertionError(f"not seen in {limit} messages: {seen[-5:]}")


def test_health_says_ok_and_the_version(client):
    body = client.get("/health").json()

    assert body["status"] == "ok" and body["version"]


@pytest.mark.parametrize(
    "subprotocols",
    [[PROTOCOL], [PROTOCOL, "not-a-jwt"], [PROTOCOL, "a", "b"], ["something-else"]],
    ids=["no-ticket", "garbage", "two-tickets", "other-protocol"],
)
def test_without_a_good_ticket_the_socket_closes_with_4401(client, subprotocols):
    assert closed_with(client, subprotocols)[0] == 4401


def test_the_protocol_is_accepted_before_a_refusal_so_the_browser_sees_the_close_code(client):
    assert closed_with(client, [PROTOCOL, "not-a-jwt"]) == (4401, PROTOCOL)


def test_an_expired_ticket_closes_with_4401(client):
    old = translation_ticket.mint(uuid4(), uuid4(), language_for("sq"), now=0)

    assert closed_with(client, [PROTOCOL, old])[0] == 4401


def test_a_benchnotes_access_token_is_not_a_ticket(client):
    from transcribe_api.domain.auth import app_token

    access, _ = app_token.mint(uuid4(), sysadmin=False, assignments=[], ctx=None)

    assert closed_with(client, [PROTOCOL, access])[0] == 4401


def test_a_ticket_opens_one_session_only(client):
    once = ticket()
    with client.websocket_connect("/translation/ws", subprotocols=[PROTOCOL, once]) as ws:
        assert ws.receive_json()["type"] == "ready"
        ws.send_text(json.dumps({"type": "end"}))
        until(ws, lambda m: m["type"] == "ended")

    assert closed_with(client, [PROTOCOL, once])[0] == 4401


def test_with_the_flag_off_the_socket_closes_with_4403(client, flag, audits):
    flag["on"] = False

    assert closed_with(client, [PROTOCOL, ticket()])[0] == 4403
    assert audits == []


def test_a_session_streams_partials_and_finals_once_audio_arrives_and_ends_when_asked(client, audits):
    user, session = uuid4(), uuid4()
    with client.websocket_connect("/translation/ws", subprotocols=[PROTOCOL, ticket("sq", user, session)]) as ws:
        assert ws.accepted_subprotocol == PROTOCOL
        assert ws.receive_json() == {"type": "ready", "language": "sq", "speechInput": True}
        assert ws.receive_json() == {"type": "status", "state": "listening", "message": ""}
        ws.send_bytes(FRAME)
        messages = until(ws, lambda m: m["type"] == "final" and m["detectedLanguage"] == "sq")
        ws.send_text(json.dumps({"type": "end"}))
        rest = until(ws, lambda m: m["type"] == "ended")
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()

    assert closed.value.code == 1000
    first, second = script_for(language_for("sq"))[:2]
    partials = [m for m in messages if m["type"] == "partial" and m["id"] == "u1"]
    assert partials and all(first.source.startswith(m["source"]) for m in partials)
    assert set(partials[0]) == {"type", "id", "detectedLanguage", "source", "translation"}
    finals = [m for m in messages if m["type"] == "final"]
    assert finals[0] | {"offsetMs": 0, "durationMs": 0} == {
        "type": "final",
        "id": "u1",
        "detectedLanguage": "en",
        "source": first.source,
        "translation": first.translation,
        "offsetMs": 0,
        "durationMs": 0,
    }
    assert (finals[1]["id"], finals[1]["source"], finals[1]["translation"]) == ("u2", second.source, second.translation)
    assert rest[-1] == {"type": "ended"}
    ((action, row),) = audits
    assert action == "translation.session_ended"
    assert (row["actor_id"], row["object_id"], row["outcome"]) == (user, session, "success")
    assert row["detail"]["language"] == "sq" and row["detail"]["ending"] == "ended"
    assert isinstance(row["detail"]["duration_seconds"], int)
    assert set(row["detail"]) == {"language", "duration_seconds", "ending"}


def test_nothing_is_said_before_the_first_audio_frame(flag, audits):
    backend = SimulatedBackend(language_for("ro"), word_seconds=0, gap_seconds=0)
    with (
        TestClient(service.create_app(backend=lambda _language: backend)) as client,
        client.websocket_connect("/translation/ws", subprotocols=[PROTOCOL, ticket("ro")]) as ws,
    ):
        ws.receive_json()
        ws.receive_json()
        ws.send_text(json.dumps({"type": "end"}))
        assert until(ws, lambda m: m["type"] == "ended") == [{"type": "ended"}]
    assert backend.audio_bytes == 0


def test_for_kurdish_sorani_only_english_is_heard_and_translated_into_sorani(client):
    with client.websocket_connect("/translation/ws", subprotocols=[PROTOCOL, ticket("ku")]) as ws:
        assert ws.receive_json() == {"type": "ready", "language": "ku", "speechInput": False}
        ws.send_bytes(FRAME)
        finals = [m for m in until(ws, lambda m: m["type"] == "final" and m["id"] == "u4") if m["type"] == "final"]
        ws.send_text(json.dumps({"type": "end"}))

    assert {m["detectedLanguage"] for m in finals} == {"en"}
    assert all(m["translation"] and not m["translation"].isascii() for m in finals)


def test_pause_and_resume_are_acknowledged(client):
    with client.websocket_connect("/translation/ws", subprotocols=[PROTOCOL, ticket()]) as ws:
        ws.receive_json()
        ws.receive_json()
        ws.send_text(json.dumps({"type": "pause"}))
        until(ws, lambda m: m == {"type": "status", "state": "paused", "message": ""})
        ws.send_text(json.dumps({"type": "resume"}))
        until(ws, lambda m: m == {"type": "status", "state": "listening", "message": ""})
        ws.send_text("not json")
        ws.send_text(json.dumps({"type": "end"}))
        until(ws, lambda m: m["type"] == "ended")


def test_no_audio_is_reported_and_cleared_when_frames_come_again(client, monkeypatch):
    monkeypatch.setattr(session_module, "NO_AUDIO_SECONDS", 0.05)
    with client.websocket_connect("/translation/ws", subprotocols=[PROTOCOL, ticket()]) as ws:
        until(ws, lambda m: m.get("state") == "no_audio")
        ws.send_bytes(FRAME)
        until(ws, lambda m: m.get("state") == "listening")
        ws.send_text(json.dumps({"type": "end"}))
        until(ws, lambda m: m["type"] == "ended")


def test_switching_the_flag_off_ends_a_session_in_progress_with_4403(client, flag, audits, monkeypatch):
    monkeypatch.setattr(session_module, "RECHECK_SECONDS", 0.05)
    with client.websocket_connect("/translation/ws", subprotocols=[PROTOCOL, ticket()]) as ws:
        ws.receive_json()
        flag["on"] = False
        until(ws, lambda m: m.get("state") == "error")
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()

    assert closed.value.code == 4403
    assert audits[0][1]["detail"]["ending"] == "switched_off"


def test_a_frame_far_bigger_than_the_browser_sends_closes_the_socket(client, audits):
    with client.websocket_connect("/translation/ws", subprotocols=[PROTOCOL, ticket()]) as ws:
        ws.receive_json()
        ws.send_bytes(b"\x00" * (session_module.MAX_FRAME_BYTES + 1))
        with pytest.raises(WebSocketDisconnect) as closed:
            until(ws, lambda _m: False)

    assert closed.value.code == 1009


def test_a_backend_that_cannot_start_ends_the_session_as_an_error(flag, audits):
    class Broken(SimulatedBackend):
        async def start(self):
            raise ConnectionError("no speech")

    with (
        TestClient(service.create_app(backend=Broken)) as client,
        client.websocket_connect("/translation/ws", subprotocols=[PROTOCOL, ticket()]) as ws,
    ):
        assert ws.receive_json()["state"] == "error"
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()

    assert closed.value.code == 1011
    assert audits[0][1]["outcome"] == "failed"


def test_a_backend_that_stops_with_an_error_mid_session_ends_it_as_an_error(flag, audits):
    class FailsMidway(SimulatedBackend):
        def push_audio(self, pcm):
            self.events.put_nowait(Status("error", "Live translation stopped. Start it again."))

    with (
        TestClient(service.create_app(backend=FailsMidway)) as client,
        client.websocket_connect("/translation/ws", subprotocols=[PROTOCOL, ticket()]) as ws,
    ):
        ws.receive_json()
        ws.send_bytes(FRAME)
        until(ws, lambda m: m.get("state") == "error")
        with pytest.raises(WebSocketDisconnect) as closed:
            until(ws, lambda _m: False)

    assert closed.value.code == 1011
    assert audits[0][1]["outcome"] == "failed" and audits[0][1]["detail"]["ending"] == "error"


def test_the_backend_follows_the_setting(monkeypatch):
    from transcribe_api.realtime.translation.azure_speech import AzureSpeechBackend, SpeechNotConfigured

    monkeypatch.setenv("TRANSLATION_BACKEND", "simulated")
    settings_dictation.get_settings.cache_clear()
    assert isinstance(service.backend_factory(settings_dictation.get_settings())(language_for("sq")), SimulatedBackend)

    monkeypatch.setenv("TRANSLATION_BACKEND", "azure")
    settings_dictation.get_settings.cache_clear()
    assert isinstance(
        service.backend_factory(settings_dictation.get_settings())(language_for("sq")), AzureSpeechBackend
    )

    monkeypatch.setenv("AZURE_SPEECH_KEY", "")
    monkeypatch.setenv("AZURE_SPEECH_ENDPOINT", "http://127.0.0.1:5100")
    settings_dictation.get_settings.cache_clear()
    with pytest.raises(SpeechNotConfigured):
        service.backend_factory(settings_dictation.get_settings())


def test_the_service_will_not_start_without_the_key_that_signs_tickets(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "aat")
    monkeypatch.setenv("APP_JWT_SIGNING_KEY", "")
    settings_dictation.get_settings.cache_clear()

    with pytest.raises(RuntimeError, match="APP_JWT_SIGNING_KEY"), TestClient(service.create_app(backend=fast)):
        pass


def test_resuming_after_a_no_audio_warning_warns_again_if_audio_stays_away(client, monkeypatch):
    monkeypatch.setattr(session_module, "NO_AUDIO_SECONDS", 0.05)
    with client.websocket_connect("/translation/ws", subprotocols=[PROTOCOL, ticket()]) as ws:
        until(ws, lambda m: m.get("state") == "no_audio")
        ws.send_text(json.dumps({"type": "pause"}))
        until(ws, lambda m: m.get("state") == "paused")
        ws.send_text(json.dumps({"type": "resume"}))
        until(ws, lambda m: m.get("state") == "listening")
        until(ws, lambda m: m.get("state") == "no_audio")
        ws.send_text(json.dumps({"type": "end"}))
        until(ws, lambda m: m["type"] == "ended")


class SlowSocket:
    """A client on a slow link: each write takes a while. It says end once what came first has been written."""

    application_state = session_module.WebSocketState.CONNECTED

    def __init__(self):
        self.sent: list[dict] = []
        self.closed_with: int | None = None
        self._said_end = False

    async def receive(self):
        if self._said_end:
            await asyncio.Event().wait()
        self._said_end = True
        await asyncio.sleep(0.2)
        return {"type": "websocket.receive", "text": json.dumps({"type": "end"})}

    async def send_json(self, message):
        await asyncio.sleep(0.05)
        self.sent.append(message)

    async def close(self, code):
        self.closed_with = code


async def test_the_last_final_result_is_written_before_ended_even_on_a_slow_link():
    class FlushesAtStop(SimulatedBackend):
        async def stop(self):
            await super().stop()
            self.events.put_nowait(Utterance(True, "u9", "en", "Last words.", "Fjalët e fundit."))
            await asyncio.sleep(0.01)

    ws = SlowSocket()
    ending = await session_module.TranslationSession(
        ws, FlushesAtStop(language_for("sq")), language_for("sq"), still_allowed=_allowed
    ).run()

    assert ending is session_module.Ending.ENDED
    types = [m["type"] for m in ws.sent]
    assert types[-2:] == ["final", "ended"] and ws.sent[-2]["id"] == "u9"
    assert ws.closed_with == 1000


async def _allowed() -> bool:
    return True


def test_an_error_while_the_session_shuts_down_is_not_reported_as_ended(flag, audits):
    class FailsAtStop(SimulatedBackend):
        async def stop(self):
            await super().stop()
            self.events.put_nowait(Status("error", "Live translation stopped. Start it again."))

    with (
        TestClient(service.create_app(backend=FailsAtStop)) as client,
        client.websocket_connect("/translation/ws", subprotocols=[PROTOCOL, ticket()]) as ws,
    ):
        ws.receive_json()
        ws.send_text(json.dumps({"type": "end"}))
        until(ws, lambda m: m.get("state") == "error")
        with pytest.raises(WebSocketDisconnect) as closed:
            until(ws, lambda m: m["type"] == "ended" and pytest.fail("ended after an error"))

    assert closed.value.code == 1011
    assert audits[0][1]["detail"]["ending"] == "error"


async def test_a_failure_wins_over_an_end_that_finishes_at_the_same_time():
    async def returns(value):
        return value

    async def raises():
        raise RuntimeError("boom")

    async def finished(*coros):
        tasks = {asyncio.create_task(c) for c in coros}
        await asyncio.wait(tasks)
        return tasks

    Ending = session_module.Ending
    first_to_end = session_module._first_to_end
    assert first_to_end(await finished(returns(Ending.ENDED), returns(Ending.ERROR))) is Ending.ERROR
    assert first_to_end(await finished(returns(Ending.ENDED), raises())) is Ending.ERROR
    assert first_to_end(await finished(returns(Ending.SWITCHED_OFF))) is Ending.SWITCHED_OFF


class StalledSocket:
    """A client that took the ready message and then stopped reading: later writes never complete."""

    application_state = session_module.WebSocketState.CONNECTED

    def __init__(self):
        self.closed_with: int | None = None
        self._ready_sent = False

    async def receive(self):
        await asyncio.Event().wait()

    async def send_json(self, message):
        if self._ready_sent:
            await asyncio.Event().wait()
        self._ready_sent = True

    async def close(self, code):
        self.closed_with = code


async def test_a_client_that_stops_reading_does_not_make_the_service_buffer_without_bound(monkeypatch):
    monkeypatch.setattr(session_module, "MAX_QUEUED_EVENTS", 50)
    monkeypatch.setattr(session_module, "DRAIN_SECONDS", 0.05)

    class Floods(SimulatedBackend):
        async def start(self):
            for _ in range(200):
                self.events.put_nowait(Status("listening"))

    language, ws = language_for("sq"), StalledSocket()
    session = session_module.TranslationSession(ws, Floods(language), language, still_allowed=_allowed)

    assert await asyncio.wait_for(session.run(), 5) is session_module.Ending.ERROR
    assert ws.closed_with == 1011

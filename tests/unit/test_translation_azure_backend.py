"""The Azure Speech translation backend (DIAAT-575, realtime/translation/azure_speech.py) on a fake recogniser:
how results map to the contract, that SDK callbacks from other threads reach the event loop, and that a session
leaves nothing running. No real Speech."""

from __future__ import annotations

import asyncio
import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest

from transcribe_api.realtime.translation import azure_speech
from transcribe_api.realtime.translation.azure_speech import (
    AzureSpeechBackend,
    Heard,
    SpeechConnection,
    SpeechNotConfigured,
    detected_language,
    speech_connection,
    translation_of,
)
from transcribe_api.realtime.translation.backend import Status, Utterance
from transcribe_api.realtime.translation.languages import language_for

ALBANIAN = language_for("sq")
SORANI = language_for("ku")
CONNECTION = SpeechConnection("wss://uksouth.stt.speech.microsoft.com/speech/universal/v2", "key")
TICKS_PER_MS = 10_000


class Signal:
    def __init__(self):
        self.handlers = []

    def connect(self, handler):
        self.handlers.append(handler)

    def disconnect_all(self):
        self.handlers.clear()

    def fire(self, evt):
        for handler in list(self.handlers):
            handler(evt)


class Done:
    def __init__(self, action):
        self.action = action

    def get(self):
        self.action()


class FakeRecognizer:
    def __init__(self):
        self.recognizing, self.recognized, self.canceled, self.session_stopped = Signal(), Signal(), Signal(), Signal()
        self.calls = []
        self.threads = set()

    def start_continuous_recognition_async(self):
        return Done(lambda: self.calls.append("start"))

    def stop_continuous_recognition_async(self):
        return Done(lambda: self.calls.append("stop"))

    def from_sdk_thread(self, signal, evt):
        """Fire as the SDK does: on a thread of its own."""
        thread = threading.Thread(target=signal.fire, args=(evt,))
        thread.start()
        thread.join()


class FakeStream:
    def __init__(self, recognizer):
        self.recognizer = recognizer
        self.written = bytearray()
        self.closed = False

    def write(self, data):
        self.written.extend(data)

    def close(self):
        self.closed = True
        # Speech returns what it heard, then stops the session, once the stream ends.
        self.recognizer.from_sdk_thread(self.recognizer.session_stopped, SimpleNamespace())


def heard(text, locale="en-GB", final=False, translations=None, offset_ms=0, duration_ms=0):
    return SimpleNamespace(
        result=Heard(
            final=final,
            text=text,
            translations=translations or {},
            detected_locale=locale,
            offset_ticks=offset_ms * TICKS_PER_MS,
            duration_ticks=duration_ms * TICKS_PER_MS,
        )
    )


@pytest.fixture
def fake():
    recognizer = FakeRecognizer()
    stream = FakeStream(recognizer)
    made = []

    def factory(language, connection):
        made.append((language, connection))
        return stream, recognizer

    return SimpleNamespace(recognizer=recognizer, stream=stream, factory=factory, made=made)


def backend_on(fake, language=ALBANIAN):
    return AzureSpeechBackend(
        language,
        CONNECTION,
        recognizer_factory=fake.factory,
        read_result=lambda result, final: replace(result, final=final),
    )


async def drained(backend):
    await asyncio.sleep(0)
    events = []
    while not backend.events.empty():
        events.append(backend.events.get_nowait())
    return events


# --- mapping ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("locale", "previous", "expected"),
    [("en-GB", "sq", "en"), ("en-US", "sq", "en"), ("sq-AL", "en", "sq"), ("", "sq", "sq"), ("fr-FR", "en", "en")],
)
def test_the_detected_locale_says_which_language_was_spoken(locale, previous, expected):
    assert detected_language(ALBANIAN, locale, previous) == expected


def test_kurdish_sorani_is_always_english_heard():
    assert detected_language(SORANI, "", "en") == "en"
    assert detected_language(SORANI, "ckb-IQ", "en") == "en"


def test_the_translation_is_the_other_language_of_the_pair():
    translations = {"en": "Good morning", "sq": "Mirëmëngjes"}

    assert translation_of(ALBANIAN, "en", translations) == "Mirëmëngjes"
    assert translation_of(ALBANIAN, "sq", translations) == "Good morning"
    assert translation_of(ALBANIAN, "sq", {}) == ""


# --- connection ------------------------------------------------------------------------------------------------


def test_a_key_and_region_use_the_regional_universal_endpoint():
    assert speech_connection(endpoint="", key="k", region="uksouth") == SpeechConnection(
        "wss://uksouth.stt.speech.microsoft.com/speech/universal/v2", "k"
    )


def test_deployed_speech_is_its_custom_subdomain_with_the_workload_identity():
    connection = speech_connection(endpoint="https://transcribe-aat.cognitiveservices.azure.com/", key="", region=None)

    assert connection == SpeechConnection(
        "wss://transcribe-aat.cognitiveservices.azure.com/stt/speech/universal/v2", None
    )


@pytest.mark.parametrize("endpoint", ["", "http://127.0.0.1:5100"])
def test_without_a_way_to_reach_speech_it_says_so(endpoint):
    with pytest.raises(SpeechNotConfigured):
        speech_connection(endpoint=endpoint, key="speech-stub", region=None)


def test_the_real_recognizer_is_built_for_continuous_language_identification():
    import azure.cognitiveservices.speech as speechsdk

    stream, recognizer = azure_speech.build_recognizer(ALBANIAN, CONNECTION)
    try:
        assert sorted(recognizer.target_languages) == ["en", "sq"]
        assert (
            recognizer.properties.get_property(speechsdk.PropertyId.SpeechServiceConnection_LanguageIdMode)
            == "Continuous"
        )
    finally:
        stream.close()


def test_the_real_recognizer_for_sorani_recognises_english_only():
    import azure.cognitiveservices.speech as speechsdk

    stream, recognizer = azure_speech.build_recognizer(SORANI, CONNECTION)
    try:
        assert sorted(recognizer.target_languages) == ["en", "ku"]
        assert recognizer.properties.get_property(speechsdk.PropertyId.SpeechServiceConnection_RecoLanguage) == "en-GB"
    finally:
        stream.close()


# --- a session -------------------------------------------------------------------------------------------------


async def test_results_from_sdk_threads_arrive_on_the_loop_as_partials_and_finals(fake):
    backend = backend_on(fake)
    await backend.start()
    recognizer = fake.recognizer

    recognizer.from_sdk_thread(recognizer.recognizing, heard("Good", translations={"en": "Good", "sq": "Mirë"}))
    recognizer.from_sdk_thread(
        recognizer.recognized,
        heard(
            "Good morning.", translations={"en": "Good morning.", "sq": "Mirëmëngjes."}, offset_ms=1200, duration_ms=900
        ),
    )
    recognizer.from_sdk_thread(recognizer.recognizing, heard("Faleminderit", "sq-AL", translations={"en": "Thank you"}))
    recognizer.from_sdk_thread(recognizer.recognizing, heard("", "sq-AL"))

    assert await drained(backend) == [
        Utterance(False, "u1", "en", "Good", "Mirë"),
        Utterance(True, "u1", "en", "Good morning.", "Mirëmëngjes.", offset_ms=1200, duration_ms=900),
        Utterance(False, "u2", "sq", "Faleminderit", "Thank you"),
    ]
    assert fake.made == [(ALBANIAN, CONNECTION)]
    await backend.stop()


async def test_audio_goes_to_the_push_stream_and_stop_flushes_and_releases_everything(fake):
    backend = backend_on(fake)
    await backend.start()
    backend.push_audio(b"\x01\x02" * 1600)

    await backend.stop()
    await backend.stop()
    backend.push_audio(b"\x00\x00")

    assert bytes(fake.stream.written) == b"\x01\x02" * 1600
    assert fake.stream.closed
    assert fake.recognizer.calls == ["start", "stop"]
    for signal in ("recognizing", "recognized", "canceled", "session_stopped"):
        assert getattr(fake.recognizer, signal).handlers == []


async def test_pause_stops_recognition_and_resume_starts_it_again(fake):
    backend = backend_on(fake)
    await backend.start()

    await backend.pause()
    await backend.pause()
    await backend.resume()
    await backend.stop()

    assert fake.recognizer.calls == ["start", "stop", "start", "stop"]


async def test_a_cancellation_for_an_error_is_an_error_status_and_the_end_of_the_stream_is_not(fake):
    backend = backend_on(fake)
    await backend.start()
    error = SimpleNamespace(reason=SimpleNamespace(name="Error"), error_code=SimpleNamespace(name="ConnectionFailure"))
    end = SimpleNamespace(reason=SimpleNamespace(name="EndOfStream"), error_code=SimpleNamespace(name="NoError"))

    fake.recognizer.from_sdk_thread(fake.recognizer.canceled, end)
    fake.recognizer.from_sdk_thread(fake.recognizer.canceled, error)

    (status,) = await drained(backend)
    assert isinstance(status, Status) and status.state == "error"
    await backend.stop()


async def test_falling_behind_the_audio_is_reported_and_so_is_catching_up(fake):
    backend = backend_on(fake)
    await backend.start()
    backend.push_audio(b"\x00" * 32 * 8000)

    fake.recognizer.from_sdk_thread(fake.recognizer.recognized, heard("One.", offset_ms=0, duration_ms=1000))
    fake.recognizer.from_sdk_thread(fake.recognizer.recognized, heard("Two.", offset_ms=1000, duration_ms=6000))

    states = [event.state for event in await drained(backend) if isinstance(event, Status)]
    assert states == ["translation_slow", "listening"]
    await backend.stop()


async def test_a_callback_after_the_loop_has_closed_is_dropped(fake):
    backend = backend_on(fake)
    backend._loop = SimpleNamespace(call_soon_threadsafe=lambda *_a: (_ for _ in ()).throw(RuntimeError("closed")))

    backend._sdk_result(heard("Late"), True)

    assert backend.events.empty()

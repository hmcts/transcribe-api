"""The Azure Speech backend (``TRANSLATION_BACKEND=azure``): one ``TranslationRecognizer`` per session.

The candidates are en-GB and the session's locale, with continuous language identification, which needs the
universal v2 endpoint; the targets are ``en`` and the language's text code. Whichever language Speech detects,
its text is the source and the other target the translation. Kurdish Sorani has no real-time recognition, so
its sessions recognise en-GB only and translate into Sorani.
https://learn.microsoft.com/azure/ai-services/speech-service/language-identification?pivots=programming-language-python

Deployed, Speech is reached at its custom subdomain (``AZURE_SPEECH_ENDPOINT``) with the workload identity: the
SDK takes the credential and refreshes the token itself through a long session. A key (``AZURE_SPEECH_KEY``) with
``AZURE_SPEECH_REGION`` is for local runs against a key-enabled account.

The SDK calls back on its own threads: every callback only hands its result to the event loop
(``call_soon_threadsafe``), where ids are given and events queued.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from typing import Any
from urllib.parse import urlsplit

from transcribe_api.realtime.translation.backend import (
    BITS_PER_SAMPLE,
    CHANNELS,
    SAMPLE_RATE,
    Event,
    Status,
    Utterance,
    UtteranceIds,
)
from transcribe_api.realtime.translation.languages import ENGLISH, Language

logger = logging.getLogger(__name__)

# Behind the audio by more than this, the browser is told the translation is slow.
SLOW_AFTER_MS = 5_000
# How long a stop waits for Speech to return what it heard before the stream ended: the web app waits 2 s for
# "ended" after sending "end".
FLUSH_SECONDS = 1.5
_TICKS_PER_MS = 10_000
_BYTES_PER_MS = SAMPLE_RATE * BITS_PER_SAMPLE // 8 * CHANNELS // 1000


class SpeechNotConfigured(Exception):
    """Neither a custom-subdomain endpoint nor a key and region to reach Azure Speech."""


@dataclass(frozen=True)
class SpeechConnection:
    endpoint: str
    # None: the workload identity.
    key: str | None


def speech_connection(*, endpoint: str, key: str, region: str | None) -> SpeechConnection:
    if key and region:
        return SpeechConnection(f"wss://{region}.stt.speech.microsoft.com/speech/universal/v2", key)
    parts = urlsplit(endpoint or "")
    if parts.scheme == "https" and parts.hostname:
        return SpeechConnection(f"wss://{parts.hostname}/stt/speech/universal/v2", key or None)
    raise SpeechNotConfigured(
        "Live translation needs AZURE_SPEECH_ENDPOINT (an https custom subdomain) or AZURE_SPEECH_KEY with "
        "AZURE_SPEECH_REGION"
    )


@cache
def _credential():
    from azure.identity import DefaultAzureCredential

    return DefaultAzureCredential()


def build_recognizer(language: Language, connection: SpeechConnection) -> tuple[Any, Any]:
    """The push stream and the recogniser that reads it."""
    import azure.cognitiveservices.speech as speechsdk

    if connection.key:
        config = speechsdk.translation.SpeechTranslationConfig(
            subscription=connection.key, endpoint=connection.endpoint
        )
    else:
        config = speechsdk.translation.SpeechTranslationConfig(
            token_credential=_credential(), endpoint=connection.endpoint
        )
    for target in language.target_languages:
        config.add_target_language(target)
    stream = speechsdk.audio.PushAudioInputStream(
        speechsdk.audio.AudioStreamFormat(
            samples_per_second=SAMPLE_RATE, bits_per_sample=BITS_PER_SAMPLE, channels=CHANNELS
        )
    )
    audio = speechsdk.audio.AudioConfig(stream=stream)
    if not language.speech_input:
        config.speech_recognition_language = language.candidate_locales[0]
        return stream, speechsdk.translation.TranslationRecognizer(translation_config=config, audio_config=audio)
    config.set_property(speechsdk.PropertyId.SpeechServiceConnection_LanguageIdMode, "Continuous")
    detect = speechsdk.languageconfig.AutoDetectSourceLanguageConfig(languages=list(language.candidate_locales))
    recognizer = speechsdk.translation.TranslationRecognizer(
        translation_config=config, audio_config=audio, auto_detect_source_language_config=detect
    )
    return stream, recognizer


@dataclass(frozen=True)
class Heard:
    """What one SDK result says, read on the SDK's thread."""

    final: bool
    text: str
    translations: dict[str, str]
    detected_locale: str
    offset_ticks: int = 0
    duration_ticks: int = 0


def detected_language(language: Language, locale: str, previous: str) -> str:
    """``en`` or the language's text code; the previous one when Speech did not say."""
    if not language.speech_input:
        return ENGLISH
    primary = locale.split("-")[0].lower()
    if primary == ENGLISH:
        return ENGLISH
    if language.speech_locale and primary == language.speech_locale.split("-")[0].lower():
        return language.text_code
    return previous


def translation_of(language: Language, detected: str, translations: dict[str, str]) -> str:
    target = language.text_code if detected == ENGLISH else ENGLISH
    return translations.get(target, "")


def _heard(result: Any, final: bool) -> Heard:
    import azure.cognitiveservices.speech as speechsdk

    return Heard(
        final=final,
        text=result.text or "",
        translations=dict(result.translations or {}),
        detected_locale=result.properties.get(
            speechsdk.PropertyId.SpeechServiceConnection_AutoDetectSourceLanguageResult, ""
        )
        or "",
        offset_ticks=int(result.offset or 0),
        duration_ticks=int(result.duration or 0),
    )


def _cancellation(evt: Any) -> tuple[str, str]:
    """The reason and error code of a cancellation, by name (never its error text)."""
    details = getattr(evt, "cancellation_details", None)
    reason, code = getattr(details, "reason", None), getattr(details, "code", None)
    return getattr(reason, "name", str(reason)), getattr(code, "name", str(code))


class AzureSpeechBackend:
    def __init__(
        self,
        language: Language,
        connection: SpeechConnection,
        *,
        recognizer_factory: Callable[[Language, SpeechConnection], tuple[Any, Any]] = build_recognizer,
        read_result: Callable[[Any, bool], Heard] = _heard,
    ) -> None:
        self.events: asyncio.Queue[Event] = asyncio.Queue()
        self._language = language
        self._connection = connection
        self._factory = recognizer_factory
        self._read = read_result
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stream: Any = None
        self._recognizer: Any = None
        self._ids = UtteranceIds()
        self._last_language = ENGLISH
        self._recognising = False
        self._stopped = False
        self._session_stopped = threading.Event()
        self._audio_ms = 0
        self._slow = False

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stream, self._recognizer = await asyncio.to_thread(self._factory, self._language, self._connection)
        self._recognizer.recognizing.connect(lambda evt: self._sdk_result(evt, False))
        self._recognizer.recognized.connect(lambda evt: self._sdk_result(evt, True))
        self._recognizer.canceled.connect(lambda evt: self._to_loop(self._on_canceled, _cancellation(evt)))
        self._recognizer.session_stopped.connect(lambda _evt: self._session_stopped.set())
        await self._start_recognition()

    def push_audio(self, pcm: bytes) -> None:
        if self._stream is None or self._stopped:
            return
        self._audio_ms += len(pcm) // _BYTES_PER_MS
        self._stream.write(pcm)

    async def pause(self) -> None:
        if self._recognising:
            self._recognising = False
            await asyncio.to_thread(lambda: self._recognizer.stop_continuous_recognition_async().get())

    async def resume(self) -> None:
        if not self._recognising and not self._stopped:
            await self._start_recognition()

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        if self._stream is not None:
            self._stream.close()
        if self._recognizer is None:
            return
        try:
            if self._recognising:
                await asyncio.to_thread(self._session_stopped.wait, FLUSH_SECONDS)
                await asyncio.to_thread(lambda: self._recognizer.stop_continuous_recognition_async().get())
        except Exception as exc:
            logger.warning("Stopping the translation recogniser failed (%s)", type(exc).__name__)
        finally:
            self._recognising = False
            for signal in ("recognizing", "recognized", "canceled", "session_stopped"):
                getattr(self._recognizer, signal).disconnect_all()
            self._recognizer = None
            self._stream = None

    async def _start_recognition(self) -> None:
        self._session_stopped.clear()
        await asyncio.to_thread(lambda: self._recognizer.start_continuous_recognition_async().get())
        self._recognising = True

    def _sdk_result(self, evt: Any, final: bool) -> None:
        try:
            heard = self._read(evt.result, final)
        except Exception as exc:
            logger.warning("A translation result could not be read (%s)", type(exc).__name__)
            return
        self._to_loop(self._on_result, heard)

    def _to_loop(self, handler: Callable[[Any], None], payload: Any) -> None:
        if self._loop is None:
            return
        try:
            self._loop.call_soon_threadsafe(handler, payload)
        except RuntimeError:
            logger.debug("A translation event arrived after its session's event loop closed")

    def _on_result(self, heard: Heard) -> None:
        if not heard.text:
            return
        detected = detected_language(self._language, heard.detected_locale, self._last_language)
        self._last_language = detected
        translation = translation_of(self._language, detected, heard.translations)
        if heard.final:
            self.events.put_nowait(
                Utterance(
                    True,
                    self._ids.close(),
                    detected,
                    heard.text,
                    translation,
                    offset_ms=heard.offset_ticks // _TICKS_PER_MS,
                    duration_ms=heard.duration_ticks // _TICKS_PER_MS,
                )
            )
            self._note_lag((heard.offset_ticks + heard.duration_ticks) // _TICKS_PER_MS)
        else:
            self.events.put_nowait(Utterance(False, self._ids.current(), detected, heard.text, translation))

    def _note_lag(self, heard_up_to_ms: int) -> None:
        slow = self._audio_ms - heard_up_to_ms > SLOW_AFTER_MS
        if slow != self._slow:
            self._slow = slow
            self.events.put_nowait(
                Status("translation_slow", "Translation is running behind.") if slow else Status("listening")
            )

    def _on_canceled(self, cancellation: tuple[str, str]) -> None:
        reason, code = cancellation
        if reason == "EndOfStream":
            return
        logger.error("Translation recogniser cancelled: reason=%s code=%s", reason, code)
        self.events.put_nowait(Status("error", "The translation service stopped. End the session and start again."))

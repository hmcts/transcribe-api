"""One live translation session over an accepted WebSocket (protocol ``benchnotes.translation.v1``).

In: binary frames of PCM (16 kHz, 16-bit little-endian, mono, about 100 ms each), and the text messages
``{"type": "pause"}``, ``{"type": "resume"}`` and ``{"type": "end"}``. Out: ``ready``, then the backend's
``partial``, ``final`` and ``status`` messages, and ``ended`` after an ``end``. Every message out goes through
one sender task, in order.

``no_audio`` is sent when no frame has arrived for ``NO_AUDIO_SECONDS`` while listening (the microphone is muted
or the browser stopped sending), and ``listening`` when frames come again. Whether the session may go on is asked
every ``RECHECK_SECONDS`` (the flag can be switched off mid-session): if not, it ends with close code 4403.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from enum import StrEnum

from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

from transcribe_api.realtime.translation.backend import Status, TranslationBackend
from transcribe_api.realtime.translation.languages import Language

logger = logging.getLogger(__name__)

NO_AUDIO_SECONDS = 5.0
RECHECK_SECONDS = 30.0
TICK_SECONDS = 0.5
# About ten times a 100 ms frame: anything bigger is not what the browser sends.
MAX_FRAME_BYTES = 64 * 1024
CLOSE_FORBIDDEN = 4403
# How long the end of a session waits for the sender to write what is still queued (the web app waits 2 s for "ended").
DRAIN_SECONDS = 1.0
# A client that reads this far behind (minutes of speech at a few messages a second) is not keeping up: the session
# ends rather than buffer without bound.
MAX_QUEUED_EVENTS = 2000
_DRAINED = object()


class Ending(StrEnum):
    ENDED = "ended"
    DISCONNECTED = "disconnected"
    SWITCHED_OFF = "switched_off"
    ERROR = "error"


async def _cancel(*tasks: asyncio.Task) -> None:
    for task in tasks:
        task.cancel()
    for task in tasks:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task


def _first_to_end(done: set[asyncio.Task]) -> Ending:
    """How the session ended, from the tasks that finished together: a failure wins over an ``end`` at the same time."""
    endings = []
    for task in done:
        if task.cancelled():
            continue
        if (exc := task.exception()) is not None:
            logger.error("Translation session failed (%s)", type(exc).__name__)
            return Ending.ERROR
        if (ending := task.result()) is not None:
            endings.append(ending)
    if not endings or Ending.ERROR in endings:
        return Ending.ERROR
    return endings[0]


class TranslationSession:
    def __init__(
        self,
        websocket: WebSocket,
        backend: TranslationBackend,
        language: Language,
        *,
        still_allowed: Callable[[], Awaitable[bool]],
        no_audio_seconds: float | None = None,
        recheck_seconds: float | None = None,
    ) -> None:
        self._ws = websocket
        self._backend = backend
        self._language = language
        self._still_allowed = still_allowed
        self._no_audio_seconds = NO_AUDIO_SECONDS if no_audio_seconds is None else no_audio_seconds
        self._recheck_seconds = RECHECK_SECONDS if recheck_seconds is None else recheck_seconds
        self._tick_seconds = min(TICK_SECONDS, self._no_audio_seconds, self._recheck_seconds)
        self._paused = False
        self._last_audio = time.monotonic()
        self._silent = False

    async def run(self) -> Ending:
        try:
            await self._backend.start()
        except Exception as exc:
            logger.error("The translation backend did not start (%s)", type(exc).__name__)
            await self._send({"type": "status", "state": "error", "message": "Live translation could not start."})
            await self._close(1011)
            await self._backend.stop()
            return Ending.ERROR
        await self._send({"type": "ready", "language": self._language.code, "speechInput": self._language.speech_input})
        self._status(Status("listening"))
        sender = asyncio.create_task(self._sender())
        receiver = asyncio.create_task(self._receiver())
        watchdog = asyncio.create_task(self._watchdog())
        ending = Ending.ERROR
        try:
            done, _pending = await asyncio.wait({receiver, watchdog, sender}, return_when=asyncio.FIRST_COMPLETED)
            ending = _first_to_end(done)
        finally:
            # Also on cancellation (shutdown): the recogniser must not outlive the socket.
            await _cancel(receiver, watchdog)
            await self._backend.stop()
            if await self._drain(sender) is Ending.ERROR and ending is not Ending.DISCONNECTED:
                ending = Ending.ERROR
        if ending is Ending.DISCONNECTED:
            return ending
        if ending is Ending.ENDED:
            await self._send({"type": "ended"})
            await self._close(1000)
        elif ending is Ending.SWITCHED_OFF:
            await self._send({"type": "status", "state": "error", "message": "Live translation has been switched off."})
            await self._close(CLOSE_FORBIDDEN)
        else:
            await self._close(1011)
        return ending

    def _status(self, status: Status) -> None:
        self._backend.events.put_nowait(status)

    async def _sender(self) -> Ending | None:
        while True:
            event = await self._backend.events.get()
            if event is _DRAINED:
                return None
            if not await self._send(event.to_message()):
                return Ending.DISCONNECTED
            # A backend reports an error only once it can no longer translate.
            if isinstance(event, Status) and event.state == "error":
                return Ending.ERROR

    async def _drain(self, sender: asyncio.Task) -> Ending | None:
        """Let the sender finish what is queued and in flight (bounded), so no final result is cut off; how it ended."""
        if sender.done():
            return None
        self._backend.events.put_nowait(_DRAINED)
        with contextlib.suppress(TimeoutError, asyncio.CancelledError, Exception):
            await asyncio.wait_for(asyncio.shield(sender), DRAIN_SECONDS)
        ended = sender.done() and not sender.cancelled() and sender.exception() is None
        result = sender.result() if ended else None
        await _cancel(sender)
        return result

    async def _receiver(self) -> Ending:
        while True:
            try:
                message = await self._ws.receive()
            except (WebSocketDisconnect, RuntimeError):
                return Ending.DISCONNECTED
            if message["type"] == "websocket.disconnect":
                return Ending.DISCONNECTED
            if (pcm := message.get("bytes")) is not None:
                if len(pcm) > MAX_FRAME_BYTES:
                    await self._close(1009)
                    return Ending.DISCONNECTED
                self._heard(pcm)
            elif (text := message.get("text")) is not None and await self._control(text):
                return Ending.ENDED

    def _heard(self, pcm: bytes) -> None:
        if self._paused:
            return
        self._last_audio = time.monotonic()
        if self._silent:
            self._silent = False
            self._status(Status("listening"))
        self._backend.push_audio(pcm)

    async def _control(self, text: str) -> bool:
        """Act on a control message; True for ``end``."""
        try:
            kind = json.loads(text).get("type")
        except (ValueError, AttributeError):
            return False
        if kind == "end":
            return True
        if kind == "pause" and not self._paused:
            self._paused = True
            await self._backend.pause()
            self._status(Status("paused"))
        elif kind == "resume" and self._paused:
            self._paused = False
            self._silent = False
            self._last_audio = time.monotonic()
            await self._backend.resume()
            self._status(Status("listening"))
        return False

    async def _watchdog(self) -> Ending:
        next_check = time.monotonic() + self._recheck_seconds
        while True:
            await asyncio.sleep(self._tick_seconds)
            if self._backend.events.qsize() > MAX_QUEUED_EVENTS:
                logger.warning("Translation client too far behind; ending the session")
                return Ending.ERROR
            now = time.monotonic()
            if not self._paused and not self._silent and now - self._last_audio > self._no_audio_seconds:
                self._silent = True
                self._status(Status("no_audio", "No audio is reaching live translation. Check the microphone."))
            if now >= next_check:
                next_check = now + self._recheck_seconds
                if not await self._still_allowed():
                    return Ending.SWITCHED_OFF

    async def _send(self, message: dict[str, object]) -> bool:
        if self._ws.application_state != WebSocketState.CONNECTED:
            return False
        try:
            await self._ws.send_json(message)
        except (WebSocketDisconnect, RuntimeError):
            return False
        return True

    async def _close(self, code: int) -> None:
        if self._ws.application_state == WebSocketState.CONNECTED:
            with contextlib.suppress(WebSocketDisconnect, RuntimeError):
                await self._ws.close(code)

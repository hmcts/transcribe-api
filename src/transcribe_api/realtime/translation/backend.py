"""What a translation backend is, and what it sends: the server-to-client messages of the
``benchnotes.translation.v1`` WebSocket protocol (transcribe_api/translation)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Literal, Protocol

SAMPLE_RATE = 16_000
BITS_PER_SAMPLE = 16
CHANNELS = 1

StatusState = Literal["listening", "paused", "no_audio", "translation_slow", "error"]


@dataclass(frozen=True)
class Utterance:
    """A partial or final result. ``source`` is in ``detected_language``; ``translation`` in the other language."""

    final: bool
    id: str
    detected_language: str
    source: str
    translation: str
    offset_ms: int = 0
    duration_ms: int = 0

    def to_message(self) -> dict[str, object]:
        body: dict[str, object] = {
            "type": "final" if self.final else "partial",
            "id": self.id,
            "detectedLanguage": self.detected_language,
            "source": self.source,
            "translation": self.translation,
        }
        if self.final:
            body |= {"offsetMs": self.offset_ms, "durationMs": self.duration_ms}
        return body


@dataclass(frozen=True)
class Status:
    state: StatusState
    message: str = ""

    def to_message(self) -> dict[str, object]:
        return {"type": "status", "state": self.state, "message": self.message}


Event = Utterance | Status


class TranslationBackend(Protocol):
    """One session's recogniser. Results go to ``events``; ``push_audio`` takes raw PCM
    (``SAMPLE_RATE`` Hz, 16-bit little-endian, mono) and must not block the event loop."""

    events: asyncio.Queue[Event]

    async def start(self) -> None: ...

    def push_audio(self, pcm: bytes) -> None: ...

    async def pause(self) -> None: ...

    async def resume(self) -> None: ...

    async def stop(self) -> None:
        """Flush what has been heard, then release everything. Safe to call more than once."""
        ...


class UtteranceIds:
    """``u1``, ``u2``, ...: one id for the partials of an utterance and its final."""

    def __init__(self) -> None:
        self._count = 0
        self._open = False

    def current(self) -> str:
        if not self._open:
            self._count += 1
            self._open = True
        return f"u{self._count}"

    def close(self) -> str:
        current = self.current()
        self._open = False
        return current

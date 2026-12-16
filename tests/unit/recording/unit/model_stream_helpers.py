"""A stand-in for gpt-4o's streamed answer in Ask about this hearing (DIAAT-531): litellm's chunks, and the
call that returns them."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from hmcts_otel import current_ai_feature

from transcribe_api.domain import hearing_assistant

SPOKEN = "the appellant said something confidential"
# At least MIN_PIECE_CHARS long, so it goes out as it comes.
LONG_PIECE = "The appellant said they were at home "


def _chunk(content: str | None, finish: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=content), finish_reason=finish)])


class FakeStream:
    """The model's answer in ``pieces``, as litellm streams it: a chunk a piece, a last one saying why it
    ``finish``-ed, then the usage, with no choices. With ``fail_after``, it raises after that many chunks,
    with a message that quotes the hearing; with ``hold_after``, it waits after that many until it is
    cancelled. ``features`` holds the usage feature each chunk was read under."""

    def __init__(
        self, pieces: list[str], *, finish: str = "stop", fail_after: int | None = None, hold_after: int | None = None
    ) -> None:
        self.chunks = [_chunk(p) for p in pieces]
        self.chunks.append(_chunk(None, finish))
        self.chunks.append(SimpleNamespace(choices=[], usage=SimpleNamespace(prompt_tokens=9, completion_tokens=3)))
        self.fail_after = fail_after
        self.hold_after = hold_after
        self.features: list[str] = []
        self.sent = 0
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        self.features.append(current_ai_feature())
        if self.hold_after is not None and self.sent == self.hold_after:
            await asyncio.Event().wait()
        if self.fail_after is not None and self.sent == self.fail_after:
            raise RuntimeError(f"upstream quoted: {SPOKEN}")
        if self.sent == len(self.chunks):
            raise StopAsyncIteration
        self.sent += 1
        return self.chunks[self.sent - 1]

    async def aclose(self) -> None:
        self.closed = True


def fake_model(monkeypatch) -> SimpleNamespace:
    """Replaces the model Ask calls: ``calls`` holds each call's arguments and ``features`` the usage feature
    it was made under; ``stream`` is what the next call returns, and ``on_call``, if set, runs first."""
    model = SimpleNamespace(calls=[], features=[], stream=FakeStream([]), on_call=None)

    async def completion(**kwargs):
        if model.on_call is not None:
            model.on_call()
        model.calls.append(kwargs)
        model.features.append(current_ai_feature())
        return model.stream

    monkeypatch.setattr(hearing_assistant, "azure_acompletion", completion)
    return model

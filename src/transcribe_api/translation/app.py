"""The live translation service: ``GET /health`` and ``WS /translation/ws``.

The browser opens the WebSocket with the subprotocols ``["benchnotes.translation.v1", "<ticket>"]``, the ticket
from ``POST /api/translation/sessions`` (domain/auth/translation_ticket.py). The connection is accepted with
``benchnotes.translation.v1`` and then closed with 4401 if the ticket is not good (signature, expiry, purpose, or
already used) or 4403 if the flag ``live_translation`` is off. Otherwise the session runs
(realtime/translation/session.py) on the backend ``TRANSLATION_BACKEND`` names, and its end is audited as
``translation.session_ended`` with its language, how long it ran and how it ended.

Run with ``uvicorn transcribe_api.translation.app:create_app --factory``; locally on 127.0.0.1:8001 (run-local.sh).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, WebSocket
from starlette.concurrency import run_in_threadpool

from transcribe_api.domain import feature_flags
from transcribe_api.domain.audit import FAILED, SUCCESS, drain_pending_writes, record_audit
from transcribe_api.domain.auth.app_token import effective_environment, signing_key_problem
from transcribe_api.domain.auth.authorisation import public_endpoint
from transcribe_api.domain.auth.translation_ticket import TicketError, UsedTickets, verify
from transcribe_api.realtime.translation.backend import TranslationBackend
from transcribe_api.realtime.translation.languages import Language
from transcribe_api.realtime.translation.session import CLOSE_FORBIDDEN, Ending, TranslationSession
from transcribe_api.runtime.settings_dictation import get_settings
from transcribe_api.runtime.version import APP_VERSION

log = logging.getLogger(__name__)

PROTOCOL = "benchnotes.translation.v1"
WEBSOCKET_PATH = "/translation/ws"
CLOSE_BAD_TICKET = 4401
SESSION_ENDED = "translation.session_ended"

BackendFactory = Callable[[Language], TranslationBackend]


def backend_factory(settings) -> BackendFactory:
    """The backend for each session, from ``TRANSLATION_BACKEND``. Azure without a way to reach Speech raises."""
    if settings.TRANSLATION_BACKEND == "simulated":
        from transcribe_api.realtime.translation.simulated import SimulatedBackend

        return SimulatedBackend
    # Loads the SDK's native libraries now, so an image without them fails at startup, not at the first session.
    import azure.cognitiveservices.speech  # noqa: F401

    from transcribe_api.realtime.translation.azure_speech import AzureSpeechBackend, speech_connection

    connection = speech_connection(
        endpoint=settings.AZURE_SPEECH_ENDPOINT, key=settings.AZURE_SPEECH_KEY, region=settings.AZURE_SPEECH_REGION
    )
    return lambda language: AzureSpeechBackend(language, connection)


async def _flag_on() -> bool:
    return await run_in_threadpool(feature_flags.is_live_translation_enabled)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    # The tickets are signed by the API: without its key, none can be checked.
    problem = signing_key_problem(effective_environment(settings), settings.APP_JWT_SIGNING_KEY)
    if problem:
        log.error(problem)
        raise RuntimeError(problem)
    if getattr(app.state, "backend_factory", None) is None:
        app.state.backend_factory = backend_factory(settings)
    log.info("Live translation backend: %s", settings.TRANSLATION_BACKEND)
    try:
        yield
    finally:
        await drain_pending_writes()


def _ticket_from(websocket: WebSocket) -> str | None:
    offered = list(websocket.scope.get("subprotocols") or [])
    if PROTOCOL not in offered:
        return None
    others = [protocol for protocol in offered if protocol != PROTOCOL]
    return others[0] if len(others) == 1 else None


def create_app(*, backend: BackendFactory | None = None) -> FastAPI:
    from transcribe_api.runtime.telemetry import SERVICE_NAME_TRANSLATION, configure_telemetry

    configure_telemetry(SERVICE_NAME_TRANSLATION)
    app = FastAPI(
        title="HMCTS Transcribe live translation",
        version=APP_VERSION,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.backend_factory = backend
    app.state.used_tickets = UsedTickets()

    @app.get("/health", dependencies=[Depends(public_endpoint)])
    async def health() -> dict[str, str]:
        return {"status": "ok", "version": APP_VERSION}

    @app.websocket(WEBSOCKET_PATH)
    async def translate(websocket: WebSocket) -> None:
        token = _ticket_from(websocket)
        await websocket.accept(
            subprotocol=PROTOCOL if PROTOCOL in (websocket.scope.get("subprotocols") or []) else None
        )
        if token is None:
            await websocket.close(CLOSE_BAD_TICKET)
            return
        try:
            ticket = verify(token)
        except TicketError as exc:
            log.info("Translation session refused: %s", exc)
            await websocket.close(CLOSE_BAD_TICKET)
            return
        if not app.state.used_tickets.claim(ticket):
            log.info("Translation session refused: its ticket was already used")
            await websocket.close(CLOSE_BAD_TICKET)
            return
        if not await _flag_on():
            await websocket.close(CLOSE_FORBIDDEN)
            return
        started = time.monotonic()
        session = TranslationSession(
            websocket, app.state.backend_factory(ticket.language), ticket.language, still_allowed=_flag_on
        )
        ending = Ending.ERROR
        try:
            ending = await session.run()
        finally:
            await asyncio.to_thread(
                record_audit,
                SESSION_ENDED,
                actor_id=ticket.user_id,
                outcome=FAILED if ending is Ending.ERROR else SUCCESS,
                object_type="translation_session",
                object_id=ticket.session_id,
                detail={
                    "language": ticket.language.code,
                    "duration_seconds": round(time.monotonic() - started),
                    "ending": ending.value,
                },
            )

    return app

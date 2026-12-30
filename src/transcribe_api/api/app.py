"""Merged application factory for the HMCTS Transcribe backend.

Composes the two upstream FastAPI applications into one CNP component:

- dictation routers (product surface, ~40 routes) mounted at root
- recording router (transcription jobs, uploads) mounted at root
- one lifespan, with background pollers OFF in the web process by default

On the pollers: architecture 4.3 requires that batch/queue work does not
contend with request serving, because real-time Speech token minting sits on
the interactive path of a judge dictating. Both upstream services started their
pollers in-process. Here they are opt-in via RUN_WORKERS so the web deployment
serves requests only, and `worker.py` runs them as a separate workload.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
from collections.abc import Callable, Coroutine
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import HTTPException as FastAPIHTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from transcribe_api.runtime.settings_dictation import get_settings
from transcribe_api.stt.preprocessing import FFMPEG_TOOLS, missing_ffmpeg_tools

log = logging.getLogger("uvicorn")

LOCAL_DEV_ORIGINS = ["http://localhost:3000", "http://127.0.0.1:3000"]


def _run_workers_in_web_process() -> bool:
    """Whether this process should also run background pollers.

    Default false: the web deployment serves requests only. The worker
    deployment sets RUN_WORKERS=true. See architecture 4.3.
    """
    return os.environ.get("RUN_WORKERS", "").lower() in ("1", "true", "yes")


def _run_migrations_at_startup() -> bool:
    """Whether to bring the database schema up to date before serving.

    Default false: local runs and tests create their schema themselves. The
    deployed chart sets RUN_MIGRATIONS=true. See runtime/migrations.py.
    """
    return os.environ.get("RUN_MIGRATIONS", "").lower() in ("1", "true", "yes")


async def ensure_ffmpeg_tools(environment: str) -> None:
    """Refuse to start a deployed process without ffmpeg and ffprobe.

    The API transcodes every recording upload with ffmpeg and the worker probes
    audio with ffprobe. Without them the pod looks healthy and every upload
    fails, so fail at startup instead. Not checked locally or in tests, where
    developers may not have ffmpeg installed.
    """
    if environment in ("local", "test"):
        return
    missing = await missing_ffmpeg_tools()
    if missing:
        message = (
            f"Required audio tools not found on PATH: {', '.join(missing)}. "
            "They are installed in the container image (Dockerfile); this image was built without them."
        )
        log.error(message)
        raise RuntimeError(message)
    log.info("%s are available", " and ".join(FFMPEG_TOOLS))


def _json_safe(obj: Any) -> Any:
    """Replace non-finite floats with their string form, and each lone surrogate in a string with "?".

    Carried over from the recording service: FastAPI echoes offending input in
    422 responses and Starlette serialises with allow_nan=False, so a body
    carrying NaN/Infinity would make the 422 itself crash with a 500. A lone
    surrogate (``"\\ud800"``, which Python's json accepts) cannot be written as UTF-8,
    with the same result.
    """
    if isinstance(obj, float) and not math.isfinite(obj):
        return str(obj)
    if isinstance(obj, str):
        return obj.encode("utf-8", "replace").decode("utf-8")
    if isinstance(obj, dict):
        return {_json_safe(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return obj


# Shared paths under /api: no hmcts.area (every page sends to the relay; the OpenAPI
# document describes both areas).
_SHARED_API_PATHS = frozenset({"/api/telemetry", "/api/openapi.json"})


def area_for_path(path: str) -> str | None:
    """The hmcts.area of a request path: the recording router is mounted at /api/v1,
    the dictation routers at /api. The top-level /health and the shared paths have
    none."""
    from transcribe_api.runtime.telemetry import AREA_DICTATION, AREA_RECORDING

    if path in _SHARED_API_PATHS:
        return None
    if path == "/api/v1" or path.startswith("/api/v1/"):
        return AREA_RECORDING
    if path.startswith("/api/"):
        return AREA_DICTATION
    return None


class AreaMiddleware:
    """Sets hmcts.area (decision 1) for the whole request, from its path.

    A middleware rather than a router dependency: FastAPI parses and validates the
    body before dependencies run, so a malformed request (a 422), a 404 or a 405
    would otherwise carry no area. Covers the streamed body and background tasks
    (both run inside the app call), and stamps the request span, which the
    instrumentation started outside. An unhandled exception's 500 handler runs in
    Starlette's outermost middleware, after this: it sets the area again itself.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        name = area_for_path(scope.get("path", "")) if scope.get("type") in ("http", "websocket") else None
        if name is None:
            await self.app(scope, receive, send)
            return
        from hmcts_otel import area
        from hmcts_otel import conventions as c
        from opentelemetry import trace

        with area(name):
            try:
                trace.get_current_span().set_attribute(c.AREA, name)
            except Exception:
                log.debug("Could not stamp the request span with its area")
            await self.app(scope, receive, send)


async def _validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": _json_safe(jsonable_encoder(exc.errors()))})


def build_cors_origins(settings: Any) -> list[str]:
    """Derive allowed CORS origins with safe fallbacks (from the dictation service)."""
    from transcribe_api.runtime.cors_utils import parse_origins

    if settings.ENVIRONMENT == "local":
        return LOCAL_DEV_ORIGINS
    origins = parse_origins(settings.CORS_ALLOWED_ORIGINS)
    if origins:
        return origins
    app_url_origins = parse_origins(settings.APP_URL)
    if app_url_origins:
        log.warning(
            "CORS_ALLOWED_ORIGINS not configured for %s; falling back to APP_URL",
            settings.ENVIRONMENT,
        )
        return app_url_origins
    log.warning("CORS configuration missing for %s; defaulting to local dev origins.", settings.ENVIRONMENT)
    return LOCAL_DEV_ORIGINS


async def _in_area(name: str, start: Callable[[], Coroutine[Any, Any, None]]) -> None:
    """Build and run a poller loop in its hmcts.area: its construction, its loop and
    the tasks it starts all carry it."""
    from hmcts_otel import area

    with area(name):
        await start()


async def start_background_workers() -> list[asyncio.Task]:
    """Start the pollers, the upload preparation service and the feedback retention sweep. Used by the
    worker entrypoint and, optionally, the web process."""
    from transcribe_api.domain.feedback_store import RetentionSweep
    from transcribe_api.runtime.telemetry import AREA_DICTATION, AREA_RECORDING
    from transcribe_api.stt.job_telemetry import register_job_gauges
    from transcribe_api.stt.polling_service import BatchPollingService
    from transcribe_api.stt.preparation_service import PreparationService
    from transcribe_api.stt.work_poller import TranscriptionPollingService

    # DIAAT-281: waiting/running/stuck recording job gauges, read from the database on
    # export. With the pollers, so the process that polls also reports the queue.
    register_job_gauges()
    tasks = [
        asyncio.create_task(_in_area(AREA_RECORDING, lambda: BatchPollingService().run_polling_loop())),
        asyncio.create_task(_in_area(AREA_DICTATION, lambda: TranscriptionPollingService().run_polling_loop())),
        # DIAAT-408: converts and submits the uploads POST /uploads accepted without converting.
        # Always running, harmless with none waiting: only the flag changes what the API does.
        asyncio.create_task(_in_area(AREA_RECORDING, lambda: PreparationService().run_polling_loop())),
        # DIAAT-461: deletes the feedback reports and recordings kept longer than FEEDBACK_RETENTION_DAYS.
        asyncio.create_task(_in_area(AREA_DICTATION, lambda: RetentionSweep().run_polling_loop())),
    ]
    log.info("Started %d background task(s)", len(tasks))
    return tasks


async def stop_background_workers(tasks: list[asyncio.Task]) -> None:
    for task in tasks:
        task.cancel()
    for task in tasks:
        try:
            await task
        except asyncio.CancelledError:
            pass
    if tasks:
        log.info("Background pollers stopped")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()

    # DIAAT-373: without the key no request after sign-in can be authenticated.
    from transcribe_api.domain.auth.app_token import effective_environment, signing_key_problem

    key_problem = signing_key_problem(effective_environment(settings), settings.APP_JWT_SIGNING_KEY)
    if key_problem:
        log.error(key_problem)
        raise RuntimeError(key_problem)

    # Before serving: without these every recording upload fails.
    await ensure_ffmpeg_tools(settings.ENVIRONMENT)

    # Before anything touches the database. A failed migration stops startup,
    # so the pod never serves against a schema it does not match.
    if _run_migrations_at_startup():
        from starlette.concurrency import run_in_threadpool

        from transcribe_api.runtime import migrations

        await run_in_threadpool(migrations.run_migrations)

        # DIAAT-343: a deployment never writes the live jurisdiction settings. Tell the
        # product team where they differ from the shipped defaults. The check never raises.
        from transcribe_api.domain.jurisdiction_settings_drift import check_settings_drift

        await run_in_threadpool(check_settings_drift)

    tasks: list[asyncio.Task] = []
    if settings.ENVIRONMENT != "test":
        # DIAAT-277: database, storage and Azure Speech health, checked in the
        # background of each API pod and read from cache by /api/health/dependencies.
        # Not in tests: the checks would reach for real dependencies.
        from transcribe_api.runtime.dependency_health import (
            get_dependency_checker,
            register_dependency_gauge,
        )

        register_dependency_gauge()
        tasks.append(asyncio.create_task(get_dependency_checker().run()))
    if settings.ENVIRONMENT != "test" and _run_workers_in_web_process():
        tasks += await start_background_workers()

    try:
        yield
    finally:
        await stop_background_workers(tasks)
        # Audit rows handed to worker threads from the event loop (DIAAT-286): not lost.
        from transcribe_api.domain.audit import drain_pending_writes

        await drain_pending_writes()


def create_app() -> FastAPI:
    settings = get_settings()

    # Before the app exists, so its instrumentation finds the providers.
    from transcribe_api.runtime.telemetry import SERVICE_NAME_API, configure_telemetry

    configure_telemetry(SERVICE_NAME_API)
    if not os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING"):
        log.warning("APPLICATIONINSIGHTS_CONNECTION_STRING not configured; telemetry goes to stdout only")

    from transcribe_api.domain.auth.token_auth import preview_user_enabled

    if preview_user_enabled():
        log.warning(
            "AUTH_PREVIEW_USER_ENABLED: requests without a token authenticate as the preview user. "
            "Sign-in is bypassed; this must only ever run in a PR preview."
        )

    from transcribe_api.runtime.version import APP_VERSION

    app = FastAPI(
        title="HMCTS Transcribe API",
        description="Transcription (recording and dictation), document generation and judicial domain.",
        version=APP_VERSION,
        lifespan=lifespan,
        openapi_url="/api/openapi.json",
        docs_url="/docs" if settings.ENVIRONMENT in ("local", "dev") else None,
        redoc_url=None,
    )

    from hmcts_otel.fastapi import RequestIdMiddleware, UvicornLoggingGuard, instrument_fastapi, request_id_for

    if settings.DISABLE_FASTAPI_INSTRUMENTATION:
        # instrument_fastapi would have added this: keep uvicorn's loggers routed
        # through the redacting handlers even when uvicorn reconfigures logging.
        app.add_middleware(UvicornLoggingGuard)
    else:
        # request_id=False: RequestIdMiddleware is added below even when instrumentation
        # is disabled (tests), because responses and error bodies carry the ID.
        instrument_fastapi(app, request_id=False)

    # --- middleware ---
    origins = build_cors_origins(settings)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        # The headers the web app sends, for local development, which calls the API
        # cross-origin: X-Jurisdiction and X-Role (the tab's context, advisory: a mismatch with
        # the token's is 409 context_changed), X-Requested-Context (the context to keep when
        # a new token is minted), X-Dev-Persona (local only), X-Dictation-Session-Id,
        # X-Upload-Filename (a template's, DIAAT-344), X-Template-Name and X-Template-Service
        # (the name and service a new template is given on upload).
        allow_headers=[
            "Authorization",
            "Content-Type",
            "X-Jurisdiction",
            "X-Role",
            "X-Requested-Context",
            "X-Dev-Persona",
            "X-Dictation-Session-Id",
            "X-Upload-Filename",
            "X-Template-Name",
            "X-Template-Service",
        ],
    )

    # hmcts.area from the path, before routing and body parsing (AreaMiddleware).
    app.add_middleware(AreaMiddleware)

    # Added last, so outermost.
    app.add_middleware(RequestIdMiddleware)

    # --- exception handlers ---
    # MERGE NOTE: these two handlers take (exc, request_id), not (request, exc). The
    # dictation app wrapped them so it could record the exception on the current
    # OpenTelemetry span before delegating. Registering them bare gives
    # "takes 1 positional argument but 2 were given" on every error path.
    from opentelemetry import trace

    from transcribe_api.runtime.exception_handlers import (
        http_exception_handler,
        unhandled_exception_handler,
    )

    async def _http_exception_wrapper(request: Request, exc: FastAPIHTTPException):
        # 4xx are expected outcomes (not found, forbidden, validation); only server
        # errors fail the span. The status carries the type only: messages can
        # include content.
        if exc.status_code >= 500:
            span = trace.get_current_span()
            span.record_exception(exc)
            span.set_status(trace.StatusCode.ERROR, type(exc).__name__)
        return await http_exception_handler(exc, request_id_for(request))

    async def _unhandled_exception_wrapper(request: Request, exc: Exception):
        span = trace.get_current_span()
        span.record_exception(exc)
        span.set_status(trace.StatusCode.ERROR, type(exc).__name__)
        # Runs in Starlette's ServerErrorMiddleware, outside the request-ID
        # middleware: request_id_for reads the ID from the request scope. Outside
        # AreaMiddleware too: the request's area is set again for the error's log.
        name = area_for_path(request.url.path)
        if name is None:
            return await unhandled_exception_handler(exc, request_id_for(request))
        from hmcts_otel import area

        with area(name):
            return await unhandled_exception_handler(exc, request_id_for(request))

    app.add_exception_handler(FastAPIHTTPException, _http_exception_wrapper)
    app.add_exception_handler(Exception, _unhandled_exception_wrapper)
    app.add_exception_handler(RequestValidationError, _validation_exception_handler)

    # --- routers ---
    from transcribe_api.api.routes_access_requests import admin_router as access_requests_admin_router
    from transcribe_api.api.routes_access_requests import router as access_requests_router
    from transcribe_api.api.routes_admin_feedback import router as admin_feedback_router
    from transcribe_api.api.routes_admin_flags import router as admin_flags_router
    from transcribe_api.api.routes_admin_users import router as admin_users_router
    from transcribe_api.api.routes_decision import router as decisions_router
    from transcribe_api.api.routes_dictation import router as dictation_router
    from transcribe_api.api.routes_dictation import telemetry_router
    from transcribe_api.api.routes_dictation_privileged import router as dictation_admin_router
    from transcribe_api.api.routes_feedback import router as feedback_router
    from transcribe_api.api.routes_flags import router as flags_router
    from transcribe_api.api.routes_hearing_records import router as hearing_records_router
    from transcribe_api.api.routes_jurisdictions import router as jurisdictions_router
    from transcribe_api.api.routes_recording import limiter
    from transcribe_api.api.routes_recording import router as recording_router
    from transcribe_api.api.routes_session import router as session_router
    from transcribe_api.api.routes_translation import router as translation_router
    from transcribe_api.domain.auth.authorisation import public_endpoint

    # Prefixes matter and differ between the two upstream apps:
    #   recording router declares its own prefix="/api/v1"  -> mount bare
    #   dictation router has no prefix, upstream mounted at prefix="/api"
    #   dictation admin declares prefix="/admin", also under "/api"
    # So the surfaces are /api/v1/* and /api/* (+ /api/admin/*) and do NOT
    # collide — including /health, which exists in both but at different paths.
    #
    # hmcts.area comes from these mount points (area_for_path, AreaMiddleware):
    # /api/v1 is recording, the rest of /api dictation (each area's own health and
    # version routes, and dictation's security alert test, included). The browser
    # relay is shared (every page sends to it), as is the top-level /health.
    app.include_router(dictation_router, prefix="/api")
    app.include_router(dictation_admin_router, prefix="/api")
    app.include_router(telemetry_router, prefix="/api")
    app.include_router(jurisdictions_router, prefix="/api")
    app.include_router(session_router, prefix="/api")
    app.include_router(flags_router, prefix="/api")
    app.include_router(admin_users_router, prefix="/api")
    app.include_router(admin_flags_router, prefix="/api")
    app.include_router(admin_feedback_router, prefix="/api")
    app.include_router(access_requests_router, prefix="/api")
    app.include_router(access_requests_admin_router, prefix="/api")
    app.include_router(feedback_router, prefix="/api")
    app.include_router(hearing_records_router, prefix="/api")
    app.include_router(decisions_router, prefix="/api")
    app.include_router(translation_router, prefix="/api")
    app.include_router(recording_router)

    # Polled by the CNP pipeline's startup check.
    @app.get("/health", include_in_schema=False, dependencies=[Depends(public_endpoint)])
    async def root_health() -> dict[str, str]:
        return {"status": "ok"}

    # slowapi rate limiting (recording service)
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    return app

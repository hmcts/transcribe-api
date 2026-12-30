"""Live translation of a hearing (DIAAT-573), under ``/api/translation``.

``GET /api/translation/languages`` lists the languages offered. ``POST /api/translation/sessions`` starts a session:
it returns the single-use ticket with which the browser opens the translation service's WebSocket
(transcribe_api/translation, ``/translation/ws``), and audits ``translation.session_started``. Both need
``translation.use`` and the flag ``live_translation`` (403 ``translation_disabled`` while it is off). Plain
defs: the flag read and the audit insert are synchronous, so FastAPI runs them in the threadpool.
"""

from __future__ import annotations

from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from transcribe_api.domain import feature_flags
from transcribe_api.domain.audit import SUCCESS, record_audit
from transcribe_api.domain.auth import translation_ticket
from transcribe_api.domain.auth.context import error
from transcribe_api.domain.auth.dependencies_dictation import require_permission
from transcribe_api.domain.models_dictation import User
from transcribe_api.realtime.translation.languages import LANGUAGES, Language, language_for

router = APIRouter(prefix="/translation", tags=["translation"])

TRANSLATION_DISABLED = "translation_disabled"
SESSION_STARTED = "translation.session_started"
WEBSOCKET_PATH = "/translation/ws"


class _Camel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class LanguageOut(_Camel):
    code: str
    name: str
    native_name: str
    speech_locale: str | None
    text_code: str
    rtl: bool
    speech_input: bool

    @classmethod
    def of(cls, language: Language) -> LanguageOut:
        return cls.model_validate(language.as_contract())


class LanguagesOut(BaseModel):
    languages: list[LanguageOut]


class SessionIn(BaseModel):
    language: str


class SessionOut(_Camel):
    session_id: UUID
    ticket: str
    websocket_path: str
    language: LanguageOut


def _switched_on() -> None:
    if not feature_flags.is_live_translation_enabled():
        raise error(403, TRANSLATION_DISABLED, "Live translation is switched off.")


@router.get("/languages", response_model=LanguagesOut)
def list_languages(_user: User = Depends(require_permission("translation.use"))) -> LanguagesOut:
    _switched_on()
    return LanguagesOut(languages=[LanguageOut.of(language) for language in LANGUAGES])


@router.post("/sessions", response_model=SessionOut)
def start_session(
    body: SessionIn,
    response: Response,
    user: User = Depends(require_permission("translation.use")),
) -> SessionOut:
    """A new session in ``language`` and the ticket that opens it (60 seconds, once)."""
    response.headers["Cache-Control"] = "no-store"
    _switched_on()
    language = language_for(body.language)
    if language is None:
        raise HTTPException(
            status_code=422,
            detail=[{"type": "value_error", "loc": ["body", "language"], "msg": "Unknown language"}],
        )
    session_id = uuid4()
    ticket = translation_ticket.mint(user.id, session_id, language)
    record_audit(
        SESSION_STARTED,
        actor_id=user.id,
        outcome=SUCCESS,
        object_type="translation_session",
        object_id=session_id,
        detail={"language": language.code},
    )
    return SessionOut(
        session_id=session_id, ticket=ticket, websocket_path=WEBSOCKET_PATH, language=LanguageOut.of(language)
    )

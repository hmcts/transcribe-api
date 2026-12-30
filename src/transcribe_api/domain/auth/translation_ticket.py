"""The ticket that opens one live translation session (DIAAT-573).

``POST /api/translation/sessions`` mints it; the translation service checks it when the browser opens the
WebSocket, where no ``Authorization`` header can be sent (it comes as the second WebSocket subprotocol).

HS256 with the BenchNotes token's key (``app_token``), but its own audience and a ``purpose`` claim: a ticket is
refused as a BenchNotes access token (wrong audience) and an access token is refused as a ticket (wrong audience,
no purpose). It lives ``TICKET_TTL_SECONDS`` and opens one session: the service remembers each ``sid`` it has
accepted until the ticket would have expired anyway (``UsedTickets``).

Claims: ``iss``, ``aud``, ``iat``, ``exp``, ``sub`` (the user's UUID), ``sid`` (the session's UUID), ``lang`` (a
code of ``realtime.translation.languages``) and ``purpose`` (``translation``).
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from uuid import UUID

import jwt

from transcribe_api.domain.auth.app_token import ALGORITHM, ISSUER, _signing_key
from transcribe_api.realtime.translation.languages import Language, language_for

AUDIENCE = "benchnotes-translation"
PURPOSE = "translation"
TICKET_TTL_SECONDS = 60


class TicketError(Exception):
    """Not a ticket that opens a session (the service closes with 4401)."""


@dataclass(frozen=True)
class Ticket:
    user_id: UUID
    session_id: UUID
    language: Language
    expires_at: float


def mint(user_id: UUID | str, session_id: UUID | str, language: Language, *, now: float | None = None) -> str:
    issued = int(now if now is not None else time.time())
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": issued,
        "exp": issued + TICKET_TTL_SECONDS,
        "sub": str(user_id),
        "sid": str(session_id),
        "lang": language.code,
        "purpose": PURPOSE,
    }
    return jwt.encode(claims, _signing_key(), algorithm=ALGORITHM)


def verify(token: str) -> Ticket:
    try:
        claims = jwt.decode(
            token,
            _signing_key(),
            algorithms=[ALGORITHM],
            audience=AUDIENCE,
            issuer=ISSUER,
            options={"require": ["exp", "iat", "sub", "sid", "lang", "purpose", "iss", "aud"]},
        )
    except jwt.PyJWTError as exc:
        raise TicketError(f"not a valid translation ticket: {type(exc).__name__}") from None
    if claims["purpose"] != PURPOSE:
        raise TicketError("not a translation ticket")
    language = language_for(str(claims["lang"]))
    if language is None:
        raise TicketError("unknown language")
    try:
        return Ticket(
            user_id=UUID(str(claims["sub"])),
            session_id=UUID(str(claims["sid"])),
            language=language,
            expires_at=float(claims["exp"]),
        )
    except (TypeError, ValueError):
        raise TicketError("malformed translation ticket claims") from None


class UsedTickets:
    """The sessions this process has opened, each kept until its ticket expires.

    In process memory: single use holds per replica, which is why the chart runs one translation replica."""

    def __init__(self) -> None:
        self._used: dict[UUID, float] = {}
        self._lock = threading.Lock()

    def claim(self, ticket: Ticket, *, now: float | None = None) -> bool:
        """True the first time a session's ticket is presented, False after."""
        current = now if now is not None else time.time()
        with self._lock:
            for sid in [sid for sid, expires in self._used.items() if expires < current]:
                del self._used[sid]
            if ticket.session_id in self._used:
                return False
            self._used[ticket.session_id] = ticket.expires_at
            return True

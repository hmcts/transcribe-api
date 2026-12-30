"""The ticket that opens one live translation session (DIAAT-573, domain/auth/translation_ticket.py)."""

from __future__ import annotations

import time
from uuid import uuid4

import jwt
import pytest

from tests.unit import auth_fixtures as af
from transcribe_api.domain.auth import app_token, translation_ticket
from transcribe_api.domain.auth.app_token import AppTokenError, Context
from transcribe_api.domain.auth.translation_ticket import TicketError, UsedTickets
from transcribe_api.realtime.translation.languages import language_for

ALBANIAN = language_for("sq")


def claims(**overrides):
    now = int(time.time())
    base = {
        "iss": "benchnotes-api",
        "aud": "benchnotes-translation",
        "iat": now,
        "exp": now + 60,
        "sub": str(uuid4()),
        "sid": str(uuid4()),
        "lang": "sq",
        "purpose": "translation",
    }
    base.update(overrides)
    return {name: value for name, value in base.items() if value is not None}


def signed(payload, key=af.APP_KEY):
    return jwt.encode(payload, key, algorithm="HS256")


def test_a_minted_ticket_says_who_which_session_and_which_language_for_sixty_seconds():
    user, session = uuid4(), uuid4()
    now = time.time()

    ticket = translation_ticket.verify(translation_ticket.mint(user, session, ALBANIAN, now=now))

    assert (ticket.user_id, ticket.session_id, ticket.language) == (user, session, ALBANIAN)
    assert ticket.expires_at == int(now) + 60


def test_an_expired_ticket_is_refused():
    old = time.time() - 61

    with pytest.raises(TicketError):
        translation_ticket.verify(translation_ticket.mint(uuid4(), uuid4(), ALBANIAN, now=old))


@pytest.mark.parametrize(
    "payload",
    [
        claims(purpose="access"),
        claims(purpose=None),
        claims(aud="benchnotes"),
        claims(iss="someone-else"),
        claims(lang="xx"),
        claims(sid=None),
        claims(sid="not-a-uuid"),
        claims(sub=None),
    ],
    ids=[
        "other-purpose",
        "no-purpose",
        "app-audience",
        "other-issuer",
        "unknown-language",
        "no-sid",
        "bad-sid",
        "no-sub",
    ],
)
def test_anything_but_a_translation_ticket_is_refused(payload):
    with pytest.raises(TicketError):
        translation_ticket.verify(signed(payload))


def test_a_ticket_signed_with_another_key_or_algorithm_is_refused():
    with pytest.raises(TicketError):
        translation_ticket.verify(signed(claims(), key="another-key-of-at-least-thirty-two-chars"))
    with pytest.raises(TicketError):
        translation_ticket.verify(jwt.encode(claims(), af.OTHER_KEY, algorithm="RS256"))


def test_a_benchnotes_access_token_is_not_a_ticket_and_a_ticket_is_not_an_access_token():
    access, _ = app_token.mint(
        uuid4(), sysadmin=False, assignments=[Context("IAC", "Judge")], ctx=Context("IAC", "Judge")
    )
    ticket = translation_ticket.mint(uuid4(), uuid4(), ALBANIAN)

    with pytest.raises(TicketError):
        translation_ticket.verify(access)
    with pytest.raises(AppTokenError):
        app_token.verify(ticket)


def test_a_ticket_opens_one_session_only():
    used = UsedTickets()
    ticket = translation_ticket.verify(translation_ticket.mint(uuid4(), uuid4(), ALBANIAN))
    another = translation_ticket.verify(translation_ticket.mint(uuid4(), uuid4(), ALBANIAN))

    assert used.claim(ticket) is True
    assert used.claim(ticket) is False
    assert used.claim(another) is True


def test_a_used_ticket_is_forgotten_once_it_has_expired():
    used = UsedTickets()
    now = time.time()
    ticket = translation_ticket.verify(translation_ticket.mint(uuid4(), uuid4(), ALBANIAN, now=now))
    used.claim(ticket, now=now)

    used.claim(translation_ticket.verify(translation_ticket.mint(uuid4(), uuid4(), ALBANIAN)), now=now + 61)

    assert ticket.session_id not in used._used

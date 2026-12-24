"""The BenchNotes access token (DIAAT-373, DIAAT-382, DIAAT-390).

``POST /api/auth/session`` verifies an Entra ID token (or, locally only, a dev persona),
finds the user and their role assignments, and returns this short-lived token. Every
other route accepts only this token: its signature, audience, issuer and expiry are
checked locally, and what it says (who the user is, whether they are a
SystemAdministrator, which (jurisdiction, role) pairs they hold, which one they are
acting in) is trusted for the lifetime of the token. No database read is needed to
authorise a request, so a change to a user's assignments reaches them at the next mint
(``APP_JWT_TTL_SECONDS``, 300 by default).

HS256, signed with ``APP_JWT_SIGNING_KEY``. ``iss`` is ``benchnotes-api`` and ``aud`` is
``benchnotes``, so an Entra token (RS256, another issuer and audience) can never pass
as one, nor this as an Entra token.

Claims::

    sub          the user's UUID
    iat, exp     issued at, expires (seconds)
    sess_exp     when the Entra-verified sign-in this token descends from stops being good
                 (seconds): sign-in time + one lifetime. A token minted at sign-in has
                 ``exp == sess_exp``; one minted without Entra (``PUT /api/me/context``,
                 ``DELETE /api/me/jurisdictions/{code}``) carries the presenting token's
                 ``sess_exp`` and expires no later than it, so re-minting never extends the
                 ``sysadmin`` claim beyond one lifetime after the last Entra verification
    sysadmin     true when the Entra ``roles`` claim held SystemAdministrator at mint
                 time; never read from the database. Needed for a SystemAdministrator context
    assignments  [{"jurisdiction": "ET" | null, "role": "Judge"}, ...]: every pair the user holds
                 (also with ``union_roles``, so the previous release reads the token, and the roles that
                 apply in a jurisdiction are known without a database read)
    ctx          {"jurisdiction": "ET" | null, "role": "Judge"}, or null until chosen. With ``union_roles``
                 on the role is the primary one of those held in the jurisdiction (Judge, then
                 JurisdictionAdministrator, then LegalTextManager): no claim was added for the others
    name         display name (informational; never used to authorise)

Permissions are not in the token: they are derived from ``ctx.role`` (and, for a
SystemAdministrator context, ``sysadmin``: domain/auth/permissions.py), or, with ``union_roles`` on,
from every role of ``assignments`` held in ``ctx.jurisdiction`` (domain/auth/context.py ``acting_roles``).
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

import jwt

from transcribe_api.domain.auth.permissions import CONTEXT_ROLES, ROLE_SYSTEM_ADMIN
from transcribe_api.runtime.settings_dictation import get_settings

logger = logging.getLogger(__name__)

ISSUER = "benchnotes-api"
AUDIENCE = "benchnotes"
ALGORITHM = "HS256"
DEFAULT_TTL_SECONDS = 300
# HS256 wants a key as long as its hash (RFC 7518 3.2).
MIN_KEY_LENGTH = 32

# local and test have no key unless they set one; preview (a PR preview) gets one of its own per process:
# a committed key would let anyone forge a token for any user of a preview, which also takes real Entra
# sign-ins. A preview runs one API pod, so one key per process is one key per preview; its tokens end
# with the pod, and the web signs the preview user in again.
_ENVIRONMENTS_WITHOUT_A_REQUIRED_KEY = ("local", "test", "preview")
# What an ENVIRONMENT that was never set counts as: not local (the settings default of "local" is not a
# decision), so a deployed pod that lost the variable is refused at startup, not given a key of its own.
UNSET_ENVIRONMENT = "unset"


def effective_environment(settings) -> str:
    """The environment for the signing-key rule: ``settings.ENVIRONMENT`` (lower case), or ``unset``
    when nothing set it (it would otherwise read as ``local``)."""
    return settings.ENVIRONMENT if settings.environment_is_set() else UNSET_ENVIRONMENT


class AppTokenError(Exception):
    """The token is not a valid BenchNotes access token (the caller answers 401)."""


@dataclass(frozen=True)
class Context:
    """A (jurisdiction code, role) pair: an assignment, or the context a user acts in.
    ``jurisdiction`` is None for the global JurisdictionSuperAdministrator and for SystemAdministrator."""

    jurisdiction: str | None
    role: str

    def to_claim(self) -> dict[str, str | None]:
        return {"jurisdiction": self.jurisdiction, "role": self.role}

    @classmethod
    def from_claim(cls, claim: object) -> Context:
        if not isinstance(claim, dict):
            msg = "a context is an object"
            raise AppTokenError(msg)
        jurisdiction, role = claim.get("jurisdiction"), claim.get("role")
        if jurisdiction is not None and not isinstance(jurisdiction, str):
            msg = "context.jurisdiction must be a string or null"
            raise AppTokenError(msg)
        if role not in CONTEXT_ROLES:
            msg = "context.role is not a context role"
            raise AppTokenError(msg)
        if role == ROLE_SYSTEM_ADMIN and jurisdiction is not None:
            msg = "the SystemAdministrator context has no jurisdiction"
            raise AppTokenError(msg)
        return cls(jurisdiction=jurisdiction, role=role)


@dataclass(frozen=True)
class AppPrincipal:
    """What a verified BenchNotes token says about the caller."""

    user_id: UUID
    sysadmin: bool
    assignments: tuple[Context, ...]
    ctx: Context | None
    issued_at: datetime
    expires_at: datetime
    name: str = ""
    # Where the chain of re-mints back to the last Entra-verified sign-in ends (see ``mint``).
    session_expires_at: datetime | None = None


_ephemeral_key: str | None = None
# The first requests of a preview arrive together: without the lock two threads could each make a key,
# and a token signed with one would be refused by the other at once.
_ephemeral_lock = threading.Lock()


def signing_key_problem(environment: str, key: str | None) -> str | None:
    """Why ``key`` is unusable in ``environment`` (None if it is fine). Outside local, test
    and preview it is required, and long enough for HS256."""
    if environment.strip().lower() in _ENVIRONMENTS_WITHOUT_A_REQUIRED_KEY:
        return None
    if not key:
        return "APP_JWT_SIGNING_KEY is not set"
    if len(key) < MIN_KEY_LENGTH:
        return f"APP_JWT_SIGNING_KEY must be at least {MIN_KEY_LENGTH} characters"
    return None


def _signing_key() -> str:
    settings = get_settings()
    key = settings.APP_JWT_SIGNING_KEY
    if key:
        return key
    if effective_environment(settings) not in _ENVIRONMENTS_WITHOUT_A_REQUIRED_KEY:
        msg = "APP_JWT_SIGNING_KEY is not set"
        raise RuntimeError(msg)
    # Local runs without a key in .env, and a preview never has one: a key for this process, so
    # sign-in still works. Tokens do not survive a restart.
    global _ephemeral_key
    with _ephemeral_lock:
        if _ephemeral_key is None:
            _ephemeral_key = secrets.token_urlsafe(48)
            logger.warning("APP_JWT_SIGNING_KEY is not set: using a key for this process only (local or preview)")
        return _ephemeral_key


def ttl_seconds() -> int:
    ttl = get_settings().APP_JWT_TTL_SECONDS
    return ttl if ttl > 0 else DEFAULT_TTL_SECONDS


def mint(
    user_id: UUID | str,
    *,
    sysadmin: bool,
    assignments: list[Context] | tuple[Context, ...],
    ctx: Context | None,
    name: str = "",
    now: float | None = None,
    session_expires_at: datetime | None = None,
) -> tuple[str, datetime]:
    """Sign a token. Returns it with its expiry.

    ``session_expires_at``: given when the token is minted from another BenchNotes token and not
    from a verified Entra token (a context change): the presenting token's ``sess_exp``. The new
    token never outlives it, so a chain of re-mints is over one lifetime after the Entra
    verification it started from (and the ``sysadmin`` claim with it). Left out (a sign-in), the
    session starts now."""
    issued = int(now if now is not None else time.time())
    expires = issued + ttl_seconds()
    sess_exp = expires if session_expires_at is None else int(session_expires_at.timestamp())
    expires = min(expires, sess_exp)
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": str(user_id),
        "iat": issued,
        "exp": expires,
        "sess_exp": sess_exp,
        "sysadmin": bool(sysadmin),
        "assignments": [assignment.to_claim() for assignment in assignments],
        "ctx": ctx.to_claim() if ctx is not None else None,
        "name": name,
    }
    token = jwt.encode(claims, _signing_key(), algorithm=ALGORITHM)
    return token, datetime.fromtimestamp(expires, tz=UTC)


def verify(token: str) -> AppPrincipal:
    """Check a token's signature, algorithm, issuer, audience and expiry, and read its
    claims. Raises AppTokenError for anything else."""
    try:
        claims = jwt.decode(
            token,
            _signing_key(),
            algorithms=[ALGORITHM],  # pinned: never the token's own say
            audience=AUDIENCE,
            issuer=ISSUER,
            options={"require": ["exp", "iat", "sub", "iss", "aud"]},
        )
    except jwt.PyJWTError as exc:
        msg = f"not a valid BenchNotes token: {type(exc).__name__}"
        raise AppTokenError(msg) from None
    try:
        user_id = UUID(str(claims["sub"]))
        sysadmin = claims.get("sysadmin")
        if not isinstance(sysadmin, bool):
            msg = "sysadmin must be a boolean"
            raise AppTokenError(msg)
        raw_assignments = claims.get("assignments")
        if not isinstance(raw_assignments, list):
            msg = "assignments must be a list"
            raise AppTokenError(msg)
        assignments = tuple(Context.from_claim(item) for item in raw_assignments)
        raw_ctx = claims.get("ctx")
        ctx = Context.from_claim(raw_ctx) if raw_ctx is not None else None
        if not sysadmin and any(c.role == ROLE_SYSTEM_ADMIN for c in (*assignments, ctx) if c is not None):
            msg = "a SystemAdministrator context needs the sysadmin claim"
            raise AppTokenError(msg)
        name = claims.get("name") or ""
        expires = int(claims["exp"])
        # A token without it (minted before it existed) is its own session: never longer than itself.
        sess_exp = claims.get("sess_exp", expires)
        if isinstance(sess_exp, bool) or not isinstance(sess_exp, int):
            msg = "sess_exp must be an integer"
            raise AppTokenError(msg)
        return AppPrincipal(
            user_id=user_id,
            sysadmin=sysadmin,
            assignments=assignments,
            ctx=ctx,
            issued_at=datetime.fromtimestamp(int(claims["iat"]), tz=UTC),
            expires_at=datetime.fromtimestamp(expires, tz=UTC),
            session_expires_at=datetime.fromtimestamp(sess_exp, tz=UTC),
            name=name if isinstance(name, str) else "",
        )
    except (ValueError, TypeError, KeyError) as exc:
        msg = f"malformed BenchNotes token claims: {type(exc).__name__}"
        raise AppTokenError(msg) from None

"""A jurisdiction's content lists, and what uses them, change in turn.

A change to the lists (a list, part or item taken away) first checks nothing needs what
it takes away: no template prints it, no judge's unfinished decision chose it. Saving a
template, and a judge's draft, checks or records what it uses of the lists. Neither may
slip in between the other's check and write, so, by jurisdiction:

- a list change holds the lock alone (lists_held), from its checks to its write;
- template saves and judges' drafts share it (share_lists), for their transaction: they
  never wait for each other, only for a list change.

PostgreSQL advisory locks; any other database (the SQLite of the unit tests) goes
without. A list change waits for the lock on a connection of its own, outside the
application's pool, which its checks and write draw on: requests waiting for the lock
never hold the connections the one holding it needs to finish.
"""

from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING

from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

if TYPE_CHECKING:
    from collections.abc import Iterator
    from uuid import UUID

    from sqlalchemy.engine import Engine
    from sqlmodel import Session

logger = logging.getLogger(__name__)

_KEY = "jurisdiction_lists:{}"
_HASHED = "hashtextextended(:key, 0)"
# How long a judge's draft waits for a list change before it is saved anyway.
DRAFT_WAIT_SECONDS = 2.0
_RETRY_SECONDS = 0.05

_lock_engines: dict[str, Engine] = {}


def _key(jurisdiction_id: UUID) -> dict[str, str]:
    return {"key": _KEY.format(jurisdiction_id)}


def _postgres(session: Session) -> bool:
    return session.get_bind().dialect.name == "postgresql"


def share_lists(session: Session, jurisdiction_id: UUID, *, wait_seconds: float | None = None) -> bool:
    """Wait for any change to the jurisdiction's lists, then hold others off until
    ``session``'s transaction ends: a template save before it checks the lists, a draft
    before it is written. ``wait_seconds``: give up after that long (False), without
    holding anything meanwhile but the session's own connection."""
    if not _postgres(session):
        return True
    if wait_seconds is None:
        session.execute(text(f"SELECT pg_advisory_xact_lock_shared({_HASHED})"), _key(jurisdiction_id))
        return True
    deadline = time.monotonic() + wait_seconds
    while not session.execute(
        text(f"SELECT pg_try_advisory_xact_lock_shared({_HASHED})"), _key(jurisdiction_id)
    ).scalar():
        if time.monotonic() >= deadline:
            return False
        time.sleep(_RETRY_SECONDS)
    return True


def _lock_engine(engine: Engine) -> Engine:
    """The application's database, through connections of their own (not pooled)."""
    url = engine.url.render_as_string(hide_password=False)
    if url not in _lock_engines:
        _lock_engines[url] = create_engine(engine.url, poolclass=NullPool)
    return _lock_engines[url]


@contextmanager
def lists_held(jurisdiction_id: UUID) -> Iterator[None]:
    """Hold template saves, judges' drafts and other list changes of the jurisdiction
    off while a list change is checked and written, which takes several transactions."""
    from transcribe_api.runtime.db_connection import get_engine

    engine = get_engine()
    if engine.dialect.name != "postgresql":
        yield
        return
    with _lock_engine(engine).connect() as connection:
        connection.execute(text(f"SELECT pg_advisory_lock({_HASHED})"), _key(jurisdiction_id))
        connection.commit()
        try:
            yield
        finally:
            connection.execute(text(f"SELECT pg_advisory_unlock({_HASHED})"), _key(jurisdiction_id))
            connection.commit()

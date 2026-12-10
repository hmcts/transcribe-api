"""A jurisdiction's document content: its content lists (DIAAT-342, documents/content_lists.py).

Each jurisdiction has its own (``document_content.jurisdiction_id``), as JSON, and no row
until its first save: until then it has none. Every read names the jurisdiction. Reads are
cached per instance, keyed on the row's ``updated_at``, so every instance sees a save on its
next request. Text is stored as Markdown.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import logging
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from transcribe_api.documents.content_lists import with_wording_kept_apart
from transcribe_api.domain.jurisdictions import IAC_JURISDICTION_ID

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlmodel import Session


class ContentLoadError(Exception):
    """Raised when content cannot be loaded."""


# The IAC's row has always been id 1; other jurisdictions' ids are generated from 2
# (migration 0006), so id 1 stays the IAC's.
IAC_ROW_ID = 1


def _insert_if_absent(session: Any, jurisdiction_id: UUID, content: dict[str, Any], updated_at: datetime) -> None:
    """Insert a jurisdiction's row unless it has one: two instances doing this at once
    (the first saves of a jurisdiction's) both succeed, and the second changes nothing.
    The IAC's row always takes id 1; another jurisdiction's id is generated."""
    from transcribe_api.domain.models_dictation import DocumentContent

    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    elif dialect == "sqlite":  # the unit tests' database
        from sqlalchemy.dialects.sqlite import insert
    else:  # pragma: no cover - only PostgreSQL is deployed
        msg = f"unsupported database: {dialect}"
        raise RuntimeError(msg)
    values: dict[str, Any] = {"jurisdiction_id": jurisdiction_id, "content": content, "updated_at": updated_at}
    if jurisdiction_id == IAC_JURISDICTION_ID:
        values["id"] = IAC_ROW_ID
    session.execute(insert(DocumentContent.__table__).values(**values).on_conflict_do_nothing())


# Per jurisdiction: (the row's updated_at, its content).
_cache: dict[UUID, tuple[datetime, dict[str, Any]]] = {}
# The content object last digested, with its digest: the cached copy is handed out on
# every call, so it is hashed once per load, not on every cache hit.
_digested: tuple[dict[str, Any], str | None] | None = None
# DIAAT-286: the digests of the content used within one render (track_content_used).
_content_used: ContextVar[set[str] | None] = ContextVar("document_content_used", default=None)


def _used(content: dict[str, Any]) -> dict[str, Any]:
    """Remember a fingerprint of the content handed to the renderer (DIAAT-279), for
    the render in progress (track_content_used)."""
    global _digested
    if _digested is not None and _digested[0] is content:
        digest = _digested[1]
    else:
        try:
            digest = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
        except (TypeError, ValueError):
            digest = None
        _digested = (content, digest)
    used = _content_used.get()
    if used is not None:
        used.add(digest or "-")
    return content


@contextlib.contextmanager
def track_content_used() -> Iterator[set[str]]:
    """Collect the digests of the content used by the enclosed render, and only it.

    Context-local, so concurrent requests do not see each other's content. It
    follows the render into ``asyncio.to_thread`` (which runs in a copy of the
    context: the copy holds the same set). More than one digest means the content
    changed during the render.
    """
    used: set[str] = set()
    token = _content_used.set(used)
    try:
        yield used
    finally:
        _content_used.reset(token)


def save_document_content(jurisdiction_id: UUID, content: dict[str, Any]) -> None:
    """Replace a jurisdiction's legal wording, creating its row on its first save
    (race-safe: see _insert_if_absent). Raises on a database error."""
    from sqlalchemy import update
    from sqlmodel import Session

    from transcribe_api.domain.models_dictation import DocumentContent
    from transcribe_api.runtime.db_connection import get_engine

    now = datetime.now(UTC)
    with Session(get_engine()) as session:
        _insert_if_absent(session, jurisdiction_id, content, now)
        session.execute(
            update(DocumentContent)
            .where(DocumentContent.jurisdiction_id == jurisdiction_id)
            .values(content=content, updated_at=now)
        )
        session.commit()
    clear_cache(jurisdiction_id)


# Who reads a jurisdiction's wording to check something against its lists, and who
# changes the wording (or what its lists depend on), take turns on its row, in their own
# transaction: a change locks it alone ("update"), from its checks to its write; a
# template save or a judge's draft shares it ("share"), so they never wait for each
# other, only for a change. Each does all of it on its one session, so nobody holding
# the lock ever needs another connection to finish. PostgreSQL row locks; SQLite (the
# unit tests' database) takes none.
WordingLock = Literal["share", "update"]


def _locked_row(session: Session, jurisdiction_id: UUID, lock: WordingLock, *, wording: bool) -> Any:
    """The jurisdiction's row (or its id alone, without ``wording``), locked as ``lock``
    says, added first (empty) if it has none, so there is a row to lock: added once only,
    by whoever finds none."""
    from sqlmodel import select

    from transcribe_api.domain.models_dictation import DocumentContent

    query = (
        select(DocumentContent if wording else DocumentContent.id)
        .where(DocumentContent.jurisdiction_id == jurisdiction_id)
        .with_for_update(read=lock == "share")
        .execution_options(populate_existing=True)
    )
    row = session.exec(query).first()
    if row is None:
        _insert_if_absent(session, jurisdiction_id, {}, datetime.now(UTC))
        row = session.exec(query).one()
    return row


def document_content_in(session: Session, jurisdiction_id: UUID, *, lock: WordingLock | None = None) -> dict[str, Any]:
    """A copy of a jurisdiction's legal wording, read in ``session``'s transaction.

    ``lock="share"``: nobody changes it until the transaction ends, though others may
    share it. ``lock="update"``: nobody else changes or shares it until then (and it can
    be written with save_document_content_in). Locked, a jurisdiction without a row of its
    own gets an empty one: there is then always a row to lock."""
    from sqlmodel import select

    from transcribe_api.domain.models_dictation import DocumentContent

    if lock is not None:
        content = _locked_row(session, jurisdiction_id, lock, wording=True).content
    else:
        row = session.exec(select(DocumentContent).where(DocumentContent.jurisdiction_id == jurisdiction_id)).first()
        content = row.content if row is not None else {}
    # Wording an instance of the previous release saved the old way meanwhile is kept.
    return copy.deepcopy(with_wording_kept_apart(content))


def share_document_content(session: Session, jurisdiction_id: UUID) -> None:
    """document_content_in's ``lock="share"`` without reading the wording: for a judge's
    draft, which records items chosen from the lists but does not read them."""
    _locked_row(session, jurisdiction_id, "share", wording=False)


def save_document_content_in(session: Session, jurisdiction_id: UUID, content: dict[str, Any]) -> None:
    """Replace the wording read with ``lock="update"`` in ``session``, and commit (which
    ends the lock)."""
    from sqlalchemy import update

    from transcribe_api.domain.models_dictation import DocumentContent

    session.execute(
        update(DocumentContent)
        .where(DocumentContent.jurisdiction_id == jurisdiction_id)
        .values(content=content, updated_at=datetime.now(UTC))
    )
    session.commit()
    clear_cache(jurisdiction_id)


def get_document_content(jurisdiction_id: UUID) -> dict[str, Any]:
    """A jurisdiction's document content (``{}`` before its first save), cached.

    Every call does a cheap SELECT of the row's updated_at and compares it to the cached
    value: the cached copy is returned if they match, else the row is read again. So
    every instance sees a save on its very next request. Not to be changed: copy it first.
    """
    from sqlmodel import Session, select

    from transcribe_api.domain.models_dictation import DocumentContent
    from transcribe_api.runtime.db_connection import get_engine

    try:
        with Session(get_engine()) as session:
            saved_at = session.exec(
                select(DocumentContent.updated_at).where(DocumentContent.jurisdiction_id == jurisdiction_id)
            ).first()
            cached = _cache.get(jurisdiction_id)
            if saved_at is not None and cached is not None and cached[0] == saved_at:
                return _used(cached[1])
            row = session.exec(
                select(DocumentContent).where(DocumentContent.jurisdiction_id == jurisdiction_id)
            ).first()
    except Exception as exc:
        logger.exception("Database unavailable for document content of jurisdiction %s", jurisdiction_id)
        msg = "Document content is unavailable"
        raise ContentLoadError(msg) from exc
    if row is None:
        _cache.pop(jurisdiction_id, None)
        return _used({})
    content = with_wording_kept_apart(row.content)  # see document_content_in
    _cache[jurisdiction_id] = (row.updated_at, content)
    return _used(content)


def clear_cache(jurisdiction_id: UUID | None = None) -> None:
    """Forget the cached content (one jurisdiction's, or all) so the next read
    re-checks the database."""
    if jurisdiction_id is None:
        _cache.clear()
    else:
        _cache.pop(jurisdiction_id, None)

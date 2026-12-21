"""Limits on how often a user may do something, counted in the database (DIAAT-531). Counted in memory, as slowapi
does, every copy of the API would allow the full number."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import NamedTuple
from uuid import UUID

from sqlalchemy import case
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Session, col

from transcribe_api.domain.models_recording import RateLimitCount


class RateLimit(NamedTuple):
    name: str
    most: int
    per: timedelta


def limit_reached(session: Session, user_id: UUID, limits: Iterable[RateLimit]) -> RateLimit | None:
    """Counts one use against each limit in turn, as far as the first it goes over, which is returned."""
    now = datetime.now(UTC)
    reached = next((limit for limit in limits if _count(session, user_id, limit, now) > limit.most), None)
    session.commit()
    return reached


def _count(session: Session, user_id: UUID, limit: RateLimit, now: datetime) -> int:
    ended = col(RateLimitCount.resets_at) <= now
    return session.execute(
        insert(RateLimitCount)
        .values(user_id=user_id, name=limit.name, used=1, resets_at=now + limit.per)
        .on_conflict_do_update(
            index_elements=["user_id", "name"],
            set_={
                "used": case((ended, 1), else_=RateLimitCount.used + 1),
                "resets_at": case((ended, now + limit.per), else_=RateLimitCount.resets_at),
            },
        )
        .returning(RateLimitCount.used)
    ).scalar_one()

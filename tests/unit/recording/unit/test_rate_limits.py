"""DIAAT-531: a limit holds however many copies of the API count against it."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlmodel import Session

from tests.unit.recording.unit.async_upload_helpers import USER_ID, new_engine
from transcribe_api.domain import rate_limits
from transcribe_api.domain.models_recording import User
from transcribe_api.domain.rate_limits import RateLimit, limit_reached

OTHER_USER = UUID("00000000-0000-4000-8000-0000000000b2")
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
HOUR = RateLimit("ask_hour", 2, timedelta(hours=1))
DAY = RateLimit("ask_day", 3, timedelta(days=1))


@pytest.fixture
def engine(tmp_path):
    engine = new_engine(tmp_path / "limits.db")
    yield engine
    engine.dispose()


@pytest.fixture
def at(monkeypatch):
    def set_to(moment: datetime) -> None:
        monkeypatch.setattr(rate_limits, "datetime", type("Clock", (), {"now": lambda _: moment}))

    set_to(NOW)
    return set_to


def _use(engine, user_id: UUID = USER_ID, limits: tuple[RateLimit, ...] = (HOUR,)) -> RateLimit | None:
    with Session(engine) as session:
        return limit_reached(session, user_id, limits)


def test_a_user_is_stopped_once_over_a_limit_and_no_one_else_is(engine, at):
    assert [_use(engine) for _ in range(4)] == [None, None, HOUR, HOUR]
    assert _use(engine, OTHER_USER) is None


def test_the_count_starts_again_a_full_period_after_its_first_use(engine, at):
    _use(engine)
    at(NOW + timedelta(minutes=59, seconds=59))
    assert [_use(engine) for _ in range(2)] == [None, HOUR]

    at(NOW + timedelta(hours=1))
    assert [_use(engine) for _ in range(3)] == [None, None, HOUR]


def test_a_use_over_one_limit_is_not_counted_against_the_next(engine, at):
    limits = (HOUR, DAY)
    assert [_use(engine, limits=limits) for _ in range(9)] == [None, None] + [HOUR] * 7

    at(NOW + timedelta(hours=1))
    assert [_use(engine, limits=limits) for _ in range(2)] == [None, DAY]


def test_uses_at_the_same_moment_are_each_counted(fresh_postgres):
    limit = RateLimit("ask_hour", 20, timedelta(hours=1))
    with Session(fresh_postgres) as session:
        session.add(User(id=USER_ID, azure_user_id="oid", email="judge@example.test", role="Judge"))
        session.commit()

    with ThreadPoolExecutor(12) as copies:
        reached = list(copies.map(lambda _: _use(fresh_postgres, limits=(limit,)), range(60)))

    assert reached.count(None) == 20

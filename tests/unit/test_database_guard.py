"""The guard in tests/unit/conftest.py: a test cannot reach the developer's Postgres (port 5432) or any
database it did not set up itself. Nothing here connects anywhere: the guard refuses before the DBAPI connect."""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text

from tests.unit import database_guard as guard


@pytest.fixture
def refusals_are_expected():
    """These tests provoke the guard on purpose: its teardown failure is what they are not testing."""
    yield
    guard.database_refusals.clear()


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://test:test@localhost:5432/test_db",  # the URL conftest pins as DATABASE_CONNECTION_STRING
        "postgresql://u:p@127.0.0.1/db",  # no port: Postgres's default, 5432
        "postgresql://u:p@db.internal:6543/db",  # a Postgres nobody set up
    ],
)
def test_a_connection_to_a_postgres_the_test_did_not_set_up_is_refused(url, refusals_are_expected):
    engine = create_engine(url)  # creating is harmless
    with pytest.raises(guard.DatabaseNotSetUpByTest), engine.connect():
        pytest.fail("connected")
    assert len(guard.database_refusals) == 1


def test_the_application_engine_aimed_at_the_pinned_dev_port_is_refused(refusals_are_expected):
    from transcribe_api.runtime import db_connection

    db_connection._sync_engine_singleton = None
    try:
        with pytest.raises(guard.DatabaseNotSetUpByTest), db_connection.get_engine().connect():
            pytest.fail("connected")
    finally:
        db_connection._sync_engine_singleton = None


def test_the_refusal_cannot_be_swallowed_by_the_code_under_test(refusals_are_expected):
    engine = create_engine("postgresql://u:p@localhost:5432/db")
    try:
        with engine.connect():
            pass
    except Exception:  # what a health check or an audit writer does
        pytest.fail("the refusal was an ordinary Exception")
    except guard.DatabaseNotSetUpByTest:
        pass


def _connect_as(dialect_name, host, port, **database):
    from types import SimpleNamespace

    return guard.refuse_unplanned_database_connection(
        SimpleNamespace(name=dialect_name),
        None,
        (),
        {"host": host, "port": port, **(database or {"dbname": "transcribe_test"})},
    )


def test_the_throwaway_postgres_on_the_conventions_port_is_not_refused(monkeypatch):
    monkeypatch.setenv("TEST_POSTGRES_URL", "postgresql://postgres@127.0.0.1:55432/transcribe_test")
    assert _connect_as("postgresql", "127.0.0.1", 55432) is None
    assert guard.database_refusals == []


@pytest.mark.parametrize("named", [{"dbname": "developer_data"}, {"database": "developer_data"}, {"user": "postgres"}])
def test_another_database_on_the_throwaway_server_is_refused(named, monkeypatch, refusals_are_expected):
    monkeypatch.setenv("TEST_POSTGRES_URL", "postgresql://postgres@127.0.0.1:55432/transcribe_test")
    with pytest.raises(guard.DatabaseNotSetUpByTest):
        _connect_as("postgresql", "127.0.0.1", 55432, **named)


def test_a_throwaway_postgres_on_5432_is_no_exception(monkeypatch, refusals_are_expected):
    monkeypatch.setenv("TEST_POSTGRES_URL", "postgresql://postgres@127.0.0.1:5432/transcribe_test")
    with pytest.raises(guard.DatabaseNotSetUpByTest):
        _connect_as("postgresql", "127.0.0.1", 5432)


def test_another_host_than_the_throwaway_postgres_is_refused(monkeypatch, refusals_are_expected):
    monkeypatch.setenv("TEST_POSTGRES_URL", "postgresql://postgres@127.0.0.1:55432/transcribe_test")
    with pytest.raises(guard.DatabaseNotSetUpByTest):
        _connect_as("postgresql", "127.0.0.1", 55433)


def test_sqlite_is_always_allowed():
    with create_engine("sqlite://").connect() as connection:
        assert connection.execute(text("select 1")).scalar() == 1

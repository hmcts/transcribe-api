"""Migration 0025 (DIAAT-531), run on SQLite so that it is part of every run: the Postgres checks are in
tests/unit/test_migrations.py."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from transcribe_api.domain.models_recording import RateLimitCount

MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0025_rate_limit_count.py"


def _load():
    spec = importlib.util.spec_from_file_location("migration_0025", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def connection():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE "user" (id CHAR(32) PRIMARY KEY)'))
        yield connection
    engine.dispose()


def _run(connection, step: str) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        getattr(_load(), step)()


def test_it_follows_0024():
    module = _load()
    assert (module.revision, module.down_revision) == ("0025", "0024")


def test_upgrade_creates_the_table_the_model_declares(connection):
    _run(connection, "upgrade")

    columns = {column["name"]: column for column in inspect(connection).get_columns("rate_limit_count")}
    declared = RateLimitCount.__table__.columns
    assert {name: column["nullable"] for name, column in columns.items()} == {
        name: column.nullable for name, column in declared.items()
    }
    assert inspect(connection).get_pk_constraint("rate_limit_count")["constrained_columns"] == ["user_id", "name"]
    (user,) = inspect(connection).get_foreign_keys("rate_limit_count")
    assert (user["constrained_columns"], user["referred_table"]) == (["user_id"], "user")


def test_downgrade_drops_it(connection):
    _run(connection, "upgrade")
    _run(connection, "downgrade")

    assert inspect(connection).get_table_names() == ["user"]

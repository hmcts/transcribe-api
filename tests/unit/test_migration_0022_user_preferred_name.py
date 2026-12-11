"""Migration 0022: ``user.preferred_name``.

Runs the migration's own upgrade() and downgrade() through Alembic's operations on SQLite, so it is
part of every run (the Postgres checks are in tests/unit/test_migrations.py): a nullable column, empty
for everyone who signed in before, dropped again by the downgrade, and declared by the model.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from transcribe_api.domain.models_dictation import User

MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0022_user_preferred_name.py"


def _load():
    spec = importlib.util.spec_from_file_location("migration_0022", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def connection():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE "user" (id TEXT PRIMARY KEY, email TEXT, name TEXT)'))
        connection.execute(text("""INSERT INTO "user" VALUES ('a', 'a@example.test', 'Smith, Alice')"""))
        yield connection
    engine.dispose()


def _run(connection, step: str) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        getattr(_load(), step)()


def _columns(connection) -> dict[str, dict]:
    return {column["name"]: column for column in inspect(connection).get_columns("user")}


def test_it_follows_0021():
    module = _load()
    assert (module.revision, module.down_revision) == ("0022", "0021")


def test_upgrade_adds_a_nullable_name_and_users_from_before_have_none(connection):
    _run(connection, "upgrade")

    column = _columns(connection)["preferred_name"]
    assert column["nullable"] is True and column["type"].length == 200
    assert connection.execute(text('SELECT id, name, preferred_name FROM "user"')).all() == [
        ("a", "Smith, Alice", None)
    ]


def test_downgrade_drops_exactly_that_column(connection):
    _run(connection, "upgrade")
    _run(connection, "downgrade")

    assert set(_columns(connection)) == {"id", "email", "name"}


def test_the_model_declares_it():
    column = User.__table__.columns["preferred_name"]
    assert column.nullable is True and column.type.length == 200

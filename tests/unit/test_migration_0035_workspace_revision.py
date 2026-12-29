"""Migration 0035 (DIAAT-554): ``hearing.workspace_revision``, the revision a hearing's next workspace starts at.

Runs its own upgrade() and downgrade() on SQLite: existing hearings and one made without a value (the previous release's
pods) get 0, the column is the one the model declares, and the downgrade drops only that column.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from tests.unit.recording.unit import async_upload_helpers  # noqa: F401 -- stores JSONB as JSON on SQLite
from transcribe_api.domain.models_recording import Hearing

MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0035_hearing_workspace_revision.py"


def _load():
    spec = importlib.util.spec_from_file_location("migration_0035", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(connection, step: str) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        getattr(_load(), step)()


@pytest.fixture
def connection():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE hearing (id CHAR(32) NOT NULL PRIMARY KEY, durable BOOLEAN)"))
        connection.execute(text("INSERT INTO hearing (id, durable) VALUES ('h1', 1)"))
        yield connection
    engine.dispose()


def test_it_follows_0034():
    module = _load()
    assert (module.revision, module.down_revision) == ("0035", "0034")


def test_every_hearing_starts_at_0_and_one_made_without_a_value_does_too(connection):
    _run(connection, "upgrade")
    connection.execute(text("INSERT INTO hearing (id, durable) VALUES ('h2', 0)"))
    rows = connection.execute(text("SELECT id, durable, workspace_revision FROM hearing ORDER BY id")).all()
    assert [tuple(row) for row in rows] == [("h1", 1, 0), ("h2", 0, 0)]


def test_the_column_is_the_one_the_model_declares(connection):
    _run(connection, "upgrade")
    (made,) = [c for c in inspect(connection).get_columns("hearing") if c["name"] == "workspace_revision"]
    declared = Hearing.__table__.c.workspace_revision
    assert (str(made["type"]), made["nullable"]) == (str(declared.type), declared.nullable)
    assert made["default"].strip("'") == declared.server_default.arg


def test_the_downgrade_drops_only_that_column(connection):
    _run(connection, "upgrade")
    _run(connection, "downgrade")
    assert [c["name"] for c in inspect(connection).get_columns("hearing")] == ["id", "durable"]

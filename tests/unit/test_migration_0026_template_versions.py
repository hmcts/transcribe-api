"""Migration 0026: ``jurisdiction_template.live_version`` and ``revision_stage`` (DIAAT-563, D32, SD-3).

Runs the migration's own upgrade() and downgrade() through Alembic's operations on SQLite, so it is
part of every run (the Postgres checks are in tests/unit/test_migrations.py): two nullable columns,
empty for every template that exists, a check on the stage of a version in progress, both dropped
again by the downgrade, and declared by the model.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from transcribe_api.domain.models_dictation import JurisdictionTemplate

MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0026_template_versions.py"
BEFORE = {"id", "name", "stage"}


def _load():
    spec = importlib.util.spec_from_file_location("migration_0026", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def connection():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE jurisdiction_template (id TEXT PRIMARY KEY, name TEXT, stage TEXT)"))
        connection.execute(text("INSERT INTO jurisdiction_template VALUES ('a', 'Judgment', 'live')"))
        yield connection
    engine.dispose()


def _run(connection, step: str) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        getattr(_load(), step)()


def _columns(connection) -> dict[str, dict]:
    return {column["name"]: column for column in inspect(connection).get_columns("jurisdiction_template")}


def test_it_follows_0025():
    module = _load()
    assert (module.revision, module.down_revision) == ("0026", "0025")


def test_upgrade_adds_two_nullable_columns_and_every_template_from_before_has_none_in_progress(connection):
    _run(connection, "upgrade")

    columns = _columns(connection)
    assert columns["live_version"]["nullable"] is True
    assert columns["revision_stage"]["nullable"] is True and columns["revision_stage"]["type"].length == 8
    assert connection.execute(
        text("SELECT id, name, stage, live_version, revision_stage FROM jurisdiction_template")
    ).all() == [("a", "Judgment", "live", None, None)]


def test_upgrade_allows_only_draft_or_test_as_the_stage_of_a_version_in_progress(connection):
    _run(connection, "upgrade")

    for stage in ("draft", "test"):
        connection.execute(text("UPDATE jurisdiction_template SET live_version = 2, revision_stage = :s"), {"s": stage})
    with pytest.raises(IntegrityError):
        connection.execute(text("UPDATE jurisdiction_template SET revision_stage = 'live'"))


def test_downgrade_drops_exactly_those_columns_and_the_check(connection):
    _run(connection, "upgrade")
    _run(connection, "downgrade")

    assert set(_columns(connection)) == BEFORE
    connection.execute(text("INSERT INTO jurisdiction_template VALUES ('b', 'Other', 'draft')"))  # no check left


def test_the_model_declares_them():
    columns = JurisdictionTemplate.__table__.columns
    assert columns["live_version"].nullable is True and columns["live_version"].server_default is None
    assert columns["revision_stage"].nullable is True and columns["revision_stage"].type.length == 8
    names = {c.name for c in JurisdictionTemplate.__table__.constraints}
    assert "ck_jurisdiction_template_revision_stage" in names

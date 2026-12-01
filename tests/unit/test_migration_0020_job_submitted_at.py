"""Migration 0020 (DIAAT-435): ``transcription_job.submitted_at``.

Runs the migration's own upgrade() and downgrade() through Alembic's operations on SQLite, so it is
part of every run (the Postgres checks are in tests/unit/test_migrations.py, which needs
TEST_POSTGRES_URL): the column and its nullability, that rows from before and rows the previous release
writes are valid, that the downgrade drops exactly this column, and that the model declares it.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from transcribe_api.domain.models_recording import SpeechBatchJob

MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0020_job_submitted_at.py"


def _load():
    spec = importlib.util.spec_from_file_location("migration_0020", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def connection():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE transcription_job (id TEXT PRIMARY KEY, status TEXT)"))
        connection.execute(text("INSERT INTO transcription_job VALUES ('a', 'running')"))
        yield connection
    engine.dispose()


def _run(connection, step: str) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        getattr(_load(), step)()


def _columns(connection) -> dict[str, dict]:
    return {column["name"]: column for column in inspect(connection).get_columns("transcription_job")}


def test_it_follows_0019():
    module = _load()
    assert (module.revision, module.down_revision) == ("0020", "0019")


def test_upgrade_adds_a_nullable_timestamp_and_rows_from_before_have_none(connection):
    _run(connection, "upgrade")

    assert _columns(connection)["submitted_at"]["nullable"] is True
    assert connection.execute(text("SELECT id, status, submitted_at FROM transcription_job")).all() == [
        ("a", "running", None)
    ]


def test_a_row_written_by_the_previous_release_is_valid(connection):
    _run(connection, "upgrade")
    connection.execute(text("INSERT INTO transcription_job (id, status) VALUES ('b', 'pending')"))
    assert connection.execute(text("SELECT submitted_at FROM transcription_job WHERE id = 'b'")).scalar() is None


def test_downgrade_drops_exactly_the_column_and_keeps_every_row(connection):
    _run(connection, "upgrade")
    connection.execute(text("UPDATE transcription_job SET submitted_at = '2026-12-01 10:00:00'"))

    _run(connection, "downgrade")

    assert set(_columns(connection)) == {"id", "status"}
    assert connection.execute(text("SELECT id, status FROM transcription_job")).all() == [("a", "running")]


def test_it_can_be_applied_again_after_a_downgrade(connection):
    _run(connection, "upgrade")
    _run(connection, "downgrade")
    _run(connection, "upgrade")
    assert "submitted_at" in _columns(connection)


def test_the_model_declares_what_the_migration_adds():
    column = SpeechBatchJob.__table__.c.submitted_at
    assert column.nullable is True
    assert column.type.timezone is True

"""Migration 0029 (DIAAT-549b): ``transcription_job.review_counts``, the passages-to-check cache.

Runs the migration's own upgrade() and downgrade() through Alembic's operations on SQLite, so it is part of every
run (the Postgres chain, to head and back, is tests/unit/test_migrations.py's and needs TEST_POSTGRES_URL): the
column and its nullability, that rows from before and rows the previous release writes stay valid, that a cache is
stored and read back as JSON, that the downgrade drops exactly this column, and that the model declares it.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import JSON, create_engine, inspect, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles

from transcribe_api.domain.models_recording import SpeechBatchJob


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(_type, _compiler, **_kw):  # the unit suite has no Postgres (the same as async_upload_helpers)
    return "JSON"


MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0029_job_review_counts.py"
BEFORE = {"id", "status", "audio_url"}


def _load():
    spec = importlib.util.spec_from_file_location("migration_0029", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def connection():
    """A minimal transcription_job as 0028 left it, with one job in it."""
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(
            text("CREATE TABLE transcription_job (id CHAR(32) NOT NULL PRIMARY KEY, status VARCHAR, audio_url VARCHAR)")
        )
        connection.execute(text("INSERT INTO transcription_job VALUES ('a', 'succeeded', 'https://x/a.wav')"))
        yield connection
    engine.dispose()


def _run(connection, step: str) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        getattr(_load(), step)()


def _columns(connection) -> dict:
    return {c["name"]: c for c in inspect(connection).get_columns("transcription_job")}


def test_it_follows_0028():
    module = _load()
    assert (module.revision, module.down_revision) == ("0029", "0028")


def test_upgrade_adds_one_nullable_json_column(connection):
    _run(connection, "upgrade")

    columns = _columns(connection)
    assert set(columns) == BEFORE | {"review_counts"}
    assert columns["review_counts"]["nullable"] is True
    assert isinstance(columns["review_counts"]["type"], JSON)  # JSONB is JSON on SQLite; JSONB itself on Postgres


def test_a_job_from_before_keeps_its_data_and_has_no_count(connection):
    _run(connection, "upgrade")

    row = connection.execute(text("SELECT id, status, audio_url, review_counts FROM transcription_job")).one()
    assert tuple(row) == ("a", "succeeded", "https://x/a.wav", None)


def test_the_previous_release_can_still_insert_a_job(connection):
    _run(connection, "upgrade")

    connection.execute(
        text("INSERT INTO transcription_job (id, status, audio_url) VALUES ('b', 'pending', 'https://x/b')")
    )

    assert connection.execute(text("SELECT review_counts FROM transcription_job WHERE id = 'b'")).scalar_one() is None


def test_a_count_is_stored_and_read_back_as_json(connection):
    _run(connection, "upgrade")
    stored = {"passages_to_check": 6, "threshold": 0.65, "announcements": False, "basis": "", "computed_at": "t"}

    connection.execute(
        text("UPDATE transcription_job SET review_counts = :v WHERE id = 'a'"), {"v": json.dumps(stored)}
    )

    raw = connection.execute(text("SELECT review_counts FROM transcription_job WHERE id = 'a'")).scalar_one()
    assert json.loads(raw) == stored


def test_downgrade_removes_exactly_the_column_and_keeps_the_jobs(connection):
    _run(connection, "upgrade")

    _run(connection, "downgrade")

    assert set(_columns(connection)) == BEFORE
    assert tuple(connection.execute(text("SELECT id, status FROM transcription_job")).one()) == ("a", "succeeded")


def test_it_can_be_applied_again_after_a_downgrade(connection):
    _run(connection, "upgrade")
    _run(connection, "downgrade")
    _run(connection, "upgrade")

    assert set(_columns(connection)) == BEFORE | {"review_counts"}


def test_the_model_declares_what_the_migration_creates(connection):
    _run(connection, "upgrade")
    migrated = _columns(connection)["review_counts"]

    declared = SpeechBatchJob.__table__.c.review_counts
    assert declared.nullable is migrated["nullable"] is True
    assert isinstance(declared.type, JSONB)
    assert declared.type.none_as_null is True  # SQL NULL, not a JSON null, as ``provenance``
    assert not declared.foreign_keys
    assert not declared.index
    assert declared.server_default is None
    assert not [i for i in SpeechBatchJob.__table__.indexes if "review_counts" in {c.name for c in i.columns}]

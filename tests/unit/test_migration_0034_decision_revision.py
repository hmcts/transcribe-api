"""Migration 0034 (DIAAT-562): ``hearing_decision.revision``, the concurrency token that changes on every write.

Runs 0033's and 0034's own upgrade() and downgrade() on SQLite: the column as the model declares it, existing rows take their
current ``version`` as the first token (a token a client already holds stays valid), a row made without a value gets 1, and
the downgrade drops only that column.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, event, inspect, text

from tests.unit.recording.unit import async_upload_helpers  # noqa: F401 -- stores JSONB as JSON on SQLite
from transcribe_api.domain.models_recording import HearingDecision

VERSIONS = Path(__file__).resolve().parents[2] / "alembic" / "versions"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, VERSIONS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(connection, name: str, step: str) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        getattr(_load(name), step)()


@pytest.fixture
def connection():
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def _foreign_keys_on(dbapi_connection, _record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE hearing (id CHAR(32) NOT NULL PRIMARY KEY, durable BOOLEAN)"))
        connection.execute(text("INSERT INTO hearing (id, durable) VALUES ('h1', 0), ('h2', 0)"))
        _run(connection, "0033_hearing_decision", "upgrade")
        yield connection
    engine.dispose()


def _decision(connection, key: str, hearing_id: str, version: int) -> None:
    connection.execute(
        text(
            "INSERT INTO hearing_decision (id, created_datetime, hearing_id, user_id, jurisdiction_id, template_id, "
            "template_revision, status, version, edits, quotes) VALUES (:id, '2026-12-20 09:00:00', :h, 'u1', 'j1', "
            "'t1', 'rev-1', 'draft', :v, '{}', '[]')"
        ),
        {"id": key, "h": hearing_id, "v": version},
    )


def test_it_follows_0033():
    module = _load("0034_hearing_decision_revision")
    assert (module.revision, module.down_revision) == ("0034", "0033")


def test_the_column_is_the_one_the_model_declares(connection):
    _run(connection, "0034_hearing_decision_revision", "upgrade")

    columns = {c["name"]: c for c in inspect(connection).get_columns("hearing_decision")}
    declared = HearingDecision.__table__.columns
    # ``ready_workspace_revision`` is 0036's (tests/unit/test_migration_0036_ready_workspace_revision.py).
    assert set(columns) == set(declared.keys()) - {"ready_workspace_revision"}
    assert columns["revision"]["nullable"] is False
    assert declared["revision"].nullable is False


def test_existing_rows_start_from_their_version_so_a_held_token_stays_valid(connection):
    _decision(connection, "d1", "h1", 4)
    _decision(connection, "d2", "h2", 1)

    _run(connection, "0034_hearing_decision_revision", "upgrade")

    rows = connection.execute(text("SELECT id, version, revision FROM hearing_decision ORDER BY id")).all()
    assert rows == [("d1", 4, 4), ("d2", 1, 1)]


def test_a_row_made_without_a_revision_gets_one(connection):
    _run(connection, "0034_hearing_decision_revision", "upgrade")
    connection.execute(
        text(
            "INSERT INTO hearing_decision (id, created_datetime, hearing_id, user_id, jurisdiction_id, template_id, "
            "template_revision, status, version, edits, quotes) VALUES ('d1', '2026-12-20 09:00:00', 'h1', 'u1', 'j1', "
            "'t1', 'rev-1', 'draft', 1, '{}', '[]')"
        )
    )
    assert connection.execute(text("SELECT revision FROM hearing_decision")).scalar_one() == 1


def test_the_downgrade_drops_only_that_column(connection):
    _decision(connection, "d1", "h1", 2)
    _run(connection, "0034_hearing_decision_revision", "upgrade")
    _run(connection, "0034_hearing_decision_revision", "downgrade")

    names = {c["name"] for c in inspect(connection).get_columns("hearing_decision")}
    assert "revision" not in names and {"version", "edits", "quotes", "status"} <= names
    assert connection.execute(text("SELECT version FROM hearing_decision")).scalar_one() == 2

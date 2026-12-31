"""Migration 0037 (DIAAT-542): ``hearing_decision.ready_workspace_mark``, the decision ``revision`` the write that
recorded the workspace revision left (a later write, by a pod from before 0036 too, moves it on: the list reads the
mark by the times).

Runs 0033's, 0036's and 0037's own upgrade() and downgrade() on SQLite: the column as the model declares it, existing rows
and one made without a value (the previous release's pods) get none, and the downgrade drops only that column.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from tests.unit.recording.unit import async_upload_helpers  # noqa: F401 -- stores JSONB as JSON on SQLite
from transcribe_api.domain.models_recording import HearingDecision

VERSIONS = Path(__file__).resolve().parents[2] / "alembic" / "versions"
MIGRATION = "0037_hearing_decision_ready_workspace_mark"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, VERSIONS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(connection, name: str, step: str) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        getattr(_load(name), step)()


def _decision(connection, key: str, hearing_id: str) -> None:
    connection.execute(
        text(
            "INSERT INTO hearing_decision (id, created_datetime, hearing_id, user_id, jurisdiction_id, template_id, "
            "template_revision, status, version, edits, quotes) VALUES (:id, '2026-12-20 09:00:00', :h, 'u1', 'j1', "
            "'t1', 'rev-1', 'ready', 2, '{}', '[]')"
        ),
        {"id": key, "h": hearing_id},
    )


@pytest.fixture
def connection():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE hearing (id CHAR(32) NOT NULL PRIMARY KEY, durable BOOLEAN)"))
        connection.execute(text("INSERT INTO hearing (id, durable) VALUES ('h1', 0), ('h2', 0)"))
        _run(connection, "0033_hearing_decision", "upgrade")
        _run(connection, "0036_hearing_decision_ready_workspace_revision", "upgrade")
        _decision(connection, "d1", "h1")
        yield connection
    engine.dispose()


def test_it_follows_0036():
    module = _load(MIGRATION)
    assert (module.revision, module.down_revision) == ("0037", "0036")


def test_existing_decisions_and_one_made_without_a_value_have_none(connection):
    _run(connection, MIGRATION, "upgrade")
    _decision(connection, "d2", "h2")
    rows = connection.execute(text("SELECT id, ready_workspace_mark FROM hearing_decision ORDER BY id")).all()
    assert [tuple(row) for row in rows] == [("d1", None), ("d2", None)]


def test_the_column_is_the_one_the_model_declares(connection):
    _run(connection, MIGRATION, "upgrade")
    (made,) = [c for c in inspect(connection).get_columns("hearing_decision") if c["name"] == "ready_workspace_mark"]
    declared = HearingDecision.__table__.c.ready_workspace_mark
    assert (str(made["type"]), made["nullable"], made["default"]) == (str(declared.type), declared.nullable, None)


def test_the_downgrade_drops_only_that_column(connection):
    before = {c["name"] for c in inspect(connection).get_columns("hearing_decision")}
    _run(connection, MIGRATION, "upgrade")
    _run(connection, MIGRATION, "downgrade")
    assert {c["name"] for c in inspect(connection).get_columns("hearing_decision")} == before
    assert connection.execute(text("SELECT status FROM hearing_decision")).scalar_one() == "ready"

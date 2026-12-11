"""Migration 0023: the ``feedback_report`` table (DIAAT-461).

Runs the migration's own upgrade() and downgrade() through Alembic's operations on SQLite, so it is part of
every run (the Postgres checks are in tests/unit/test_migrations.py): the table as the model declares it,
its index on when a report was received, its checks on a report's kind and impact, and the downgrade.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from tests.unit.recording.unit import async_upload_helpers  # noqa: F401 -- stores JSONB as JSON on SQLite
from transcribe_api.domain.models_dictation import StoredFeedbackReport

MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0023_feedback_report.py"


def _load():
    spec = importlib.util.spec_from_file_location("migration_0023", MIGRATION)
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


def _insert(connection, *, kind: str = "problem", impact: str | None = None) -> None:
    connection.execute(
        text(
            "INSERT INTO feedback_report (id, received_at, sender_id, may_contact, kind, impact, description,"
            " api_version) VALUES (:id, '2026-12-11 10:00:00', 'a', 1, :kind, :impact, '', '0.0.999')"
        ),
        {"id": f"{kind}-{impact}", "kind": kind, "impact": impact},
    )


def test_it_follows_0022():
    module = _load()
    assert (module.revision, module.down_revision) == ("0023", "0022")


def test_upgrade_creates_the_table_the_model_declares(connection):
    _run(connection, "upgrade")

    columns = {column["name"]: column for column in inspect(connection).get_columns("feedback_report")}
    declared = StoredFeedbackReport.__table__.columns
    assert set(columns) == set(declared.keys())
    assert {name: column["nullable"] for name, column in columns.items()} == {
        name: column.nullable for name, column in declared.items()
    }
    assert [index["column_names"] for index in inspect(connection).get_indexes("feedback_report")] == [["received_at"]]
    (sender,) = inspect(connection).get_foreign_keys("feedback_report")
    assert (sender["constrained_columns"], sender["referred_table"]) == (["sender_id"], "user")


def test_a_report_of_a_kind_or_impact_outside_the_lists_is_refused(connection):
    _run(connection, "upgrade")

    for kind, impact in [("problem", "stuck"), ("problem", "slowed_down"), ("problem", "minor"), ("idea", None)]:
        _insert(connection, kind=kind, impact=impact)
    for kind, impact in [("complaint", None), ("problem", "urgent")]:
        with pytest.raises(IntegrityError), connection.begin_nested():
            _insert(connection, kind=kind, impact=impact)


def test_downgrade_drops_it(connection):
    _run(connection, "upgrade")
    _run(connection, "downgrade")

    assert inspect(connection).get_table_names() == ["user"]

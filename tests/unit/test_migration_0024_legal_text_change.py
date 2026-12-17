"""Migration 0024: the ``legal_text_change`` table (DIAAT-527).

Runs the migration's own upgrade() and downgrade() through Alembic's operations on SQLite, so it is part of
every run (the Postgres checks are in tests/unit/test_migrations.py): the table as the model declares it,
its index on the jurisdiction, one number per save of each jurisdiction's wording, and the downgrade.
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
from transcribe_api.domain.models_dictation import LegalTextChange

MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0024_legal_text_change.py"


def _load():
    spec = importlib.util.spec_from_file_location("migration_0024", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def connection():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE jurisdiction (id CHAR(32) PRIMARY KEY)"))
        yield connection
    engine.dispose()


def _run(connection, step: str) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        getattr(_load(), step)()


def _insert(connection, row_id: str, jurisdiction: str, number: int) -> None:
    connection.execute(
        text(
            "INSERT INTO legal_text_change (id, jurisdiction_id, number, changes, saved_at)"
            " VALUES (:id, :jurisdiction, :number, '[]', '2026-12-17 10:00:00')"
        ),
        {"id": row_id, "jurisdiction": jurisdiction, "number": number},
    )


def test_it_follows_0023():
    module = _load()
    assert (module.revision, module.down_revision) == ("0024", "0023")


def test_upgrade_creates_the_table_the_model_declares(connection):
    _run(connection, "upgrade")

    columns = {column["name"]: column for column in inspect(connection).get_columns("legal_text_change")}
    declared = LegalTextChange.__table__.columns
    assert set(columns) == set(declared.keys())
    assert {name: column["nullable"] for name, column in columns.items()} == {
        name: column.nullable for name, column in declared.items()
    }
    assert [index["column_names"] for index in inspect(connection).get_indexes("legal_text_change")] == [
        ["jurisdiction_id"]
    ]
    (jurisdiction,) = inspect(connection).get_foreign_keys("legal_text_change")
    assert (jurisdiction["constrained_columns"], jurisdiction["referred_table"]) == (
        ["jurisdiction_id"],
        "jurisdiction",
    )


def test_each_jurisdictions_saves_have_their_own_numbers(connection):
    _run(connection, "upgrade")

    _insert(connection, "a", "iac", 1)
    _insert(connection, "b", "et", 1)
    with pytest.raises(IntegrityError), connection.begin_nested():
        _insert(connection, "c", "iac", 1)


def test_downgrade_drops_it(connection):
    _run(connection, "upgrade")
    _run(connection, "downgrade")

    assert inspect(connection).get_table_names() == ["jurisdiction"]
